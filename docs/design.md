# QuestSync — Design

> Status: **Built** — v1.1 (todos + dailies) shipped, and now **multi-user**:
> each user authenticates with their own Habitica creds (`radicale_auth.py` +
> `credstore.py`), superseding §7's original "single-user" plan. This document
> remains the design record. Facts verified against the live API and Radicale 3.7.5.

## 1. Architecture (recap)

QuestSync is a **custom Radicale `storage` backend backed live by the Habitica
REST API** — a read-through / write-through **façade**, not a replica.

```
DAV client  ──CalDAV──▶  Radicale  ──plugin calls──▶  QuestSync Storage  ──HTTPS──▶  Habitica API
   (Tasks.org, …)         (core)      get_all/upload/…     (this repo)      /api/v3     (source of truth)
```

One source of truth (Habitica) ⇒ **no state store, no merge base, no conflict
resolution, no polling loop.** Reads happen on demand when a client syncs.

## 2. Collection layout

One Radicale collection per Habitica task type we expose, each advertised as a
**VTODO** calendar (`get_meta`: `tag=VCALENDAR`,
`supported-calendar-component-set=VTODO`):

| Path | Source | Notes |
|------|--------|-------|
| `/<user>/todos/`  | Habitica `?type=todos` (+ optionally last-30 `completedTodos`) | The clean case. |
| `/<user>/dailys/` | Habitica `?type=dailys`, **materialized** (see §5) | Recurrence handled by us, not RRULE. |
| ~~habits~~ / ~~rewards~~ | excluded | No completion semantics / not tasks. |

`discover()` synthesizes these collections in code (as Prove-1 already does), so
the "child collection isn't auto-created" problem that bites the replica model
**does not exist here** — the lists simply *are*.

## 3. Identity — derived, no store

- **Resource href:** `<id>.ics`  where `<id>` = the Habitica task `alias` if set,
  else its `_id` (a UUID).
- **VTODO `UID`:** the same `<id>`.

Correlation is *computed*, never remembered. Given a Habitica task we know its
href; given an href we recover the task by `GET /tasks/user/:idOrAlias`.

**Client-created tasks (bidirectional):** when a DAV client `PUT`s a brand-new
VTODO, `upload()` creates it in Habitica with **`alias` = the client's chosen
href-stem** (Habitica natively supports a unique per-user `alias`, charset
`[A-Za-z0-9_-]`). That binds the two identities *inside Habitica* — still no
state store. Caveat: if the client's UID isn't alias-safe (e.g. contains `@`),
we sanitize it; edge handling tracked in §7.

## 4. The mapping — Habitica ⇄ VTODO

### Read (Habitica task → VTODO)

| VTODO property | From Habitica | Notes |
|----------------|---------------|-------|
| `UID` / href | `alias` or `_id` | §3 |
| `SUMMARY` | `text` | title |
| `DESCRIPTION` | `notes` (+ checklist, see below) | |
| `DUE` | `date` (todos) / today from `nextDue` (dailys) | `VALUE=DATE` for date-only |
| `STATUS` | `completed` | `true`→`COMPLETED`, `false`→`NEEDS-ACTION` |
| `COMPLETED` | `dateCompleted` | only when done |
| `PERCENT-COMPLETE` | `completed` | `100` when done |
| `PRIORITY` | `priority` (difficulty) | **lossy** — see below |
| `CATEGORIES` | `tags` (resolved via `GET /tags`) | deferred in v1 (UUID→name costs a call) |
| `CREATED` | `createdAt` | |
| `LAST-MODIFIED` | `updatedAt` | also drives the ETag |
| `DTSTAMP` | now | required |
| `X-HABITICA-*` | `priority`, `type`, `streak`, … | **lossless round-trip** of Habitica-only fields |

**`priority` is difficulty, not urgency** (`0.1/1/1.5/2` = trivial/easy/medium/
hard). VTODO has no "difficulty" slot, so we approximate into `PRIORITY`
(hard→1, medium→5, easy→6, trivial→9) *and* keep the raw value in
`X-HABITICA-PRIORITY` so a client edit that doesn't touch priority round-trips
exactly.

**Checklists** (`checklist: [{id,text,completed}]`): v1 renders them as lines in
`DESCRIPTION` (read-mostly). v2 upgrades to real subtasks via
`RELATED-TO;RELTYPE=PARENT` child VTODOs once we've confirmed client support.

### Write (VTODO `PUT`/`DELETE` → Habitica)

| Client action | Habitica call |
|---------------|---------------|
| `PUT` to a **known** href (existing `_id`/alias) | `PUT /tasks/:id` for text/notes/date/priority changes |
| …and `STATUS` flipped to `COMPLETED` | `POST /tasks/:id/score/up` |
| …and `STATUS` flipped back to `NEEDS-ACTION` | `POST /tasks/:id/score/down` |
| `PUT` to a **new** href | `POST /tasks/user` with `alias=<href-stem>` (§3) |
| `DELETE` | `DELETE /tasks/:id` |

Scoring (`score/up`) returns *stats*, not the task, so after a write we
invalidate the cache and re-read on the next request.

## 5. Dailies — materialized, not RRULE

Recurring VTODOs are poorly supported across clients, so QuestSync **owns the
schedule** and renders Habitica's *current* state (the "let it reappear" model):

- Show a daily as a plain (non-recurring) VTODO **only when Habitica says it's
  due and not done** (`isDue == true && completed == false`); `DUE` = today.
- When `completed == true` or not due → present as `STATUS:COMPLETED` (or omit).
- Tomorrow Habitica's cron resets `completed` → it reappears automatically.

No `RRULE`, no occurrence bookkeeping. Habitica is the schedule source of truth.

While a new day is pending (Habitica's cron hasn't run yet), users opted in to
Start My Day see *yesterday's* Dailies instead, plus a synthetic item that
starts the day; see §9.

## 6. Request flow & rate limits

Every request passes through `acquire_lock(mode, user)` — our fetch/flush
boundary:

- **On entry:** ensure a fresh-enough Habitica snapshot. Habitica's limit is
  **30 requests / 60 s** (`X-RateLimit-*` headers; `429` + `Retry-After`), so we
  cache the task list for a short **TTL (default ~30 s)** and serve all reads in
  a sync burst from cache. This is a *cache*, not a state store.
- **`sync()`** is intentionally **not overridden** → Radicale's default forces a
  client full-resync (legal per RFC 6578), correct for a backend with no delta
  feed.
- Wrap the Habitica client in retry/backoff honoring `Retry-After`.

## 7. Auth & config (v1 = single-user)

QuestSync syncs **one** Habitica account, so credentials live in the container
env, and DAV auth is just a gate:

| Env var | Purpose |
|---------|---------|
| `HABITICA_USER_ID` | `x-api-user` header |
| `HABITICA_API_TOKEN` | `x-api-key` header (password-equivalent) |
| `HABITICA_CLIENT` | `x-client` header; default `${HABITICA_USER_ID}-questsync` (mandatory since 2025-07) |
| `QUESTSYNC_TASK_TYPES` | `todos` or `todos,dailys` |
| `QUESTSYNC_CACHE_TTL` | seconds (default 30) |
| `QUESTSYNC_DAV_*` | DAV Basic-auth gate (htpasswd or reuse) |

The plugin reads these from the environment (container-idiomatic), sidestepping
Radicale's config schema. A custom `BaseAuth` is optional in v1 (single user); it
becomes necessary only for multi-user, where the DAV password would carry the
Habitica token and the storage would key clients by user.

Open edges to resolve during Build:
- alias-safety of client-chosen UIDs (§3).
- tags resolution cost (§4) — batch `GET /tags` once per snapshot.
- cron-bumped `updatedAt` looking like a spurious edit (only matters if we ever
  add change-detection; the façade doesn't, so parked).

## 8. What Build actually changes

Everything structural is done (Prove-1). Build =
1. a `HabiticaClient` (auth headers, endpoints, retry) — new,
2. a `task ⇄ vtodo` converter (§4) — new,
3. rewrite `Collection.get_all`/`get_multi` to read via the client + cache,
4. implement `Collection.upload`/`delete` per §4,
5. read config from env; keep `discover`, `acquire_lock`, `get_meta` as-is.

## 9. Start My Day (opt-in, `QUESTSYNC_START_DAY_USERS`)

**Problem.** Habitica's day rollover ("cron": judge yesterday's Dailies, deal
damage, reset them) runs only on an explicit `POST /api/v3/cron`. The official
apps call it after "Record Yesterday's Activity"; QuestSync never did, so a
CalDAV-only user stayed on yesterday's Dailies until they opened an app.

**What it does.** For an opted-in user whose day is pending, the `dailys`
collection lists yesterday's Dailies plus one synthetic VTODO, "Start My Day".
Completing it starts the day after a quiet period. Code: `newday.py` (pure),
`radicale_storage.py` (I/O, cache, timer), `habitica.py` (calls).

Facts it relies on (HabitRPG/habitica@547758a8db):

- `needsCron` is computed only by `GET /user` **without** `userFields`. On v3
  that response carries up to 400 inbox messages; `GET /api/v4/user` is the
  same handler without them. `POST /api/v4/cron` is the v3 handler (the web
  client uses it). Rate limits are per user and per API version (v3: 30 per
  minute, the bucket syncing uses; v4: its own), so a start's calls all go to
  v4: a sync burst can't starve them. (With a `HABITICA_BASE_URL` that doesn't
  end in `/api/v3`, they fall back to it, with a warning at startup.) The
  limiter runs before Habitica's auth and keys on `x-api-user` alone.
  `GET /user?userFields=lastCron` is cheap and always includes `preferences`,
  so listings use it and compute the boundary locally: `newday.days_missed`, a
  port of `daysUserHasMissed` (Custom Day Start, the stored offset,
  `timezoneOffsetAtLastCron` for clock changes). Like moment.js, the port reads
  a stored offset with |n| < 16 as hours. A differential test against
  Habitica's own JavaScript (183k cases, DST, day starts, odd stored values)
  agrees everywhere except a 1 ms rounding window for offsets with
  sub-millisecond fractions, which no client stores.
- Cron judges the Dailies due on `now - 1 day`, not the stored `isDue`, which a
  `PUT` or a score recomputes for the *new* day. So while pending, Dailies are
  listed with `GET /tasks/user?type=dailys&dueDate=<now - 24h>` (never an exact
  UTC midnight: Habitica reads that as a bare date and shifts it).
- Scoring a Daily before cron counts for yesterday, as in the official dialog.
- A no-op `POST /cron` still locks cron for five minutes, a concurrent one
  answers a bare 500, and a 2xx doesn't say whether this call ran cron: right
  after a fresh `needsCron`, it means the day has started (here, or by another
  client in between).
- Cron judges only Dailies whose `userId` is the user: a team board's Daily
  (`group.id`, no `userId`) isn't, and a member can't update it (401). Cron
  resets `completed` on every Daily of the user, judged or not, so a tick on a
  Daily that starts today would be wiped.
- `startOfDay` compares the whole local hour with the day start, so with a
  fractional day start (4.5) the date changes at the next whole hour (05:00).
- `x-user-timezoneOffset` on `POST /cron` permanently rewrites the user's
  stored timezone. QuestSync never sends it.

**Identity.** UID = href stem = `questsync.newday.<lastCron>.<today>` (the
user's current Habitica date). No real task can render there (aliases are
`[A-Za-z0-9_-]`, ids are UUIDs). It changes with every cron and at every
boundary while pending, so a stale completion can never start a day the item
didn't list. Rendering is pure (no wall clock), so ETags are stable.

**Starting the day.** `COMPLETED` on the live item *arms* the user's one timer
and keeps their token in memory. `NEEDS-ACTION` disarms (cancelling the timer
and dropping the token). Ticks a client uploads after the item (clients sync
in any order) must still count for yesterday, so every Daily `PUT`/`DELETE` of
an opted-in user is bracketed in `Storage.acquire_lock`, Radicale's own lookups
included. The timer waits while one is in flight and the quiet period restarts
after each. A Daily write that doesn't apply (an error, a refused
precondition) is one the client will retry later, and cron must not judge a
tick that never arrived. So it cancels an armed start, or refuses the next
tick once, with a note on the item that names the Daily. The official dialog
likewise stops if its bulk score fails. Only failures that could change what
cron judges count: not a 404 or a stale copy (every judged Daily is listed),
not a team board's Daily or one that starts today, and not a write asking for
the tick Habitica already has (a failed rename). Notes belong to the pending
period (`lastCron`), not to an item, so one written after a day boundary shows
on the re-keyed item.

Radicale authenticates before storage sees a request, so a Daily write could
also stall or fail at login, unseen; `credstore` and `radicale_auth` bridge
that. While a start is pending, the token it holds logs its user in with no
call out, for at most 10 minutes after that token last passed a full check
(re-ticks don't extend it, so an access revocation still lands). Any other
check that may be one of the user's own requests holds the start while in
flight, and when it fails stops the start, or refuses the next tick once, with
a note: a check of a token that has logged the user in before (the last three
seen by this process), whatever went wrong; or a check that failed because the
access policy or Habitica couldn't answer (a policy error, a Habitica 5xx, no
connection, a timeout), whoever sent it. A wrong or malformed password, or a
429 for one (Habitica's limiter keys on the User ID alone, so anyone can drain
it), changes nothing: anyone can send those with a User ID. A failed check
doesn't evict another token's cached login, and a Habitica outage answers 500,
not 401. A login longer than a User ID (64 characters; they have 36) is refused
unchecked, and so is a User ID or token with anything but visible ASCII, once
whitespace around the token is dropped (a pasted token often brings a space or
a line break along): `requests` refuses some such headers and quotes the value,
the token, in its error, which Radicale logs at ERROR with a 500. The client
never sends such a User ID or token either (`habitica.credential_ok`): it
raises an error that names the call, never the value. A header the server
builds itself, `x-client` from `QUESTSYNC_CLIENT_AUTHOR`, still fails with a
500 if it can't be sent, so a bad setting shows as an error, not as everyone's
wrong token. The login and access caches are bounded (past 10000 entries,
expired answers and failures go first, and a failure isn't cached while they
stay full), so made-up User IDs can't grow memory without end.

A request can also be on its way before auth, and after it. Before: Radicale's
built-in server takes `max_connections` at once (the image sets 32), so the
start also waits while every slot is busy (it counts the server's request
threads, and warns once if they aren't named as expected). Under another
server (`[server] type` cheroot or hypercorn, a WSGI server) that queue is
invisible: QuestSync warns at startup. After: Radicale reads a request's body
before storage sees it (slow uploads, clients that wait for a `100 Continue`
the built-in HTTP/1.0 server never sends), so a request that logged the user in
holds the start until it takes the method's storage lock (the first lock after
login is Radicale's principal lookup and doesn't count), its thread ends, or
two minutes pass; a Daily write's own bracket begins before that ends.

At the deadline: fresh `GET /api/v4/user` → only if `needsCron` and the item
is still the pending day's (the same period on a new date: a note) → not when
the user's next day boundary is under 60 s away (Habitica judges `now - 1 day`
by its own clock when it handles the request: a note, naming the changeover
hour with the offset Habitica has stored, which only the official apps update,
so it can be an hour off the user's clock after a daylight-saving change; a
tick after the boundary starts the day) → right before the call, under the lock, the gate:
an untick; a Daily write or login check that started since the quiet period
ended, a request of the user's still on its way, or a full server (back to
waiting); or a write or login check that failed (a note) → one
`POST /api/v4/cron`. A 429
(refused before the handler, on the state read or the call) sends it back to
waiting for `Retry-After` (0.5–65 s) and every check runs again, at most three
times, then a note. It never repeats after a 5xx or a timeout. A 2xx counts as
started; otherwise it checks that `lastCron` moved (after 5 s if there was no
answer), and if not, the item comes back unticked with a note. Once started,
that period's items stay hidden even if Habitica can't be read for a while. If
Habitica says no day is pending while our maths says one is, the item is hidden
for that day instead of locking cron with a no-op call.

While the start runs, the item renders as "starting now", so a late untick
with If-Match carries a stale ETag and gets 412 (the client refetches; a second
untick counts). An untick that does arrive is kept, also when the run goes
back to waiting, and honoured unless `POST /cron` has been sent. A PUT of the
item that isn't carried out (refused, too late, an older day) answers the
client's own bytes, so its stored ETag differs from the listing and its next
sync fetches the real state.

**Guards.** A PUT carrying the item (by href, UID or the
`X-QUESTSYNC-VIRTUAL` marker, in any collection) never reaches the task API, so
a copy can't become a real Daily. `DELETE` of it is a no-op, also while armed (a
client's "clear completed" must not cancel). The live item's own GET/PUT/DELETE never
fetch the task list (a PUT to an item that isn't live, without If-Match, makes
Radicale look its UID up in the whole list), its PUT never answers 5xx, and odd stored values (an
absurd offset or `lastCron`) mean no item, never a failing list. An outage
keeps the newest day state seen (it never moves back, and the start's own
reads feed it) instead of hiding the item or bringing back a started day. A
per-user cache generation counter stops a listing that raced a cron from
caching the old day. A Daily created while the day is pending (start date
today: cron won't judge it, and the yesterday view calls it not due) stays
listed, so the client doesn't drop it and the user doesn't create it twice; a
tick on it isn't sent (cron would wipe it) and the client is answered with its
own bytes, so it refetches and shows it unticked. A Daily write is answered
with the rendering the listing has (the yesterday view), so the client's ETag
matches its next sync.

**Limits.** State (armed timers, failure notes) is per process: a restart drops
an armed start (the item comes back unticked), and more than one replica would
split it. The tokens trusted for login trouble are per process too: one that
hasn't passed a check since the process started is never trusted, so a Daily
write it sends that is rejected (an app still using a token replaced before
the restart) isn't noticed, for the life of the process; only failures of the
access policy or Habitica itself count for it. Such failures for a login no
token has passed for in this process are kept in a bounded table (1000 logins
of at most 64 characters) until a token passes for it, when they become that
user's, so a flood of made-up logins during an outage can push one out only
before the user's first login since the restart, never a known user's. A request still queued in a proxy, a tunnel or
the client is invisible. Off unless `QUESTSYNC_START_DAY_USERS` is set, because
it is the only path that can cost a user HP.

