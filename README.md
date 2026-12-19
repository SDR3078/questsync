# QuestSync

A **Habitica ⇄ CalDAV** bridge: it makes Habitica tasks readable — and tickable —
from any DAV-capable app (Tasks.org, Apple Reminders, Nextcloud Tasks,
Thunderbird…) by exposing them through an embedded [Radicale](https://radicale.org)
CalDAV server.

**Multi-user:** one QuestSync instance serves many people. Each person logs in
with **their own Habitica User ID + API token** as their CalDAV credentials and
sees only their own tasks. The server stores no accounts.

## How it works

QuestSync is a custom Radicale **storage + auth plugin** — not a copy of your data:

- **Auth** (`radicale_auth.py`): DAV username = Habitica User ID, DAV password =
  Habitica API token, validated live against Habitica; the User ID becomes the
  DAV principal so `owner_only` rights isolate each user.
- **Storage** (`radicale_storage.py`): per request it fetches that user's tasks
  and renders them as `VTODO`s (read-through); a client `PUT`/`DELETE` is
  translated into Habitica API calls (write-through).
- One source of truth (Habitica) ⇒ no database, no sync conflicts, no state store.

Supported today: **todos** (full bidirectional) and **dailies** (materialized —
shown while due; completing one scores it). Habits/rewards are out of scope.
Optionally, a **Start My Day** item lets CalDAV users start Habitica's new day
themselves ([below](#start-my-day-optional)).

## Quick start (Docker)

```bash
git clone https://github.com/SDR3078/questsync && cd questsync
docker compose up -d --build
```

Add a CalDAV account in your app:

| Field | Value |
|-------|-------|
| Server / URL | `http://<host>:5232/` |
| Username | your **Habitica User ID** |
| Password | your **Habitica API Token** |

Both are at <https://habitica.com/user/settings/api>. You'll get two task lists:
**Habitica To-Dos** and **Habitica Dailies**.

> ⚠️ **Use HTTPS in production.** Credentials travel in HTTP Basic auth on every
> request — never expose QuestSync without TLS. See [Security](#security).

## Configuration (env)

| Var | Default | Meaning |
|-----|---------|---------|
| `QUESTSYNC_TASK_TYPES` | `todos,dailys` | Which lists to expose |
| `QUESTSYNC_CACHE_TTL` | `30` | Seconds to cache each user's task snapshot |
| `QUESTSYNC_LOGIN_TTL` | `300` | Seconds to trust a validated login before re-checking |
| `QUESTSYNC_CLIENT_AUTHOR` | *(user's id)* | Fixed `x-client` author id |
| `QUESTSYNC_DEMO` | *(off)* | `1` = offline fixture + accept any login (dev/CI) |
| `QUESTSYNC_ACCESS_POLICY` | `allowall` | Who may log in: `allowall` / `allowlist` / `http` |
| `QUESTSYNC_ALLOWLIST` | — | *(allowlist)* comma-separated allowed Habitica User IDs |
| `QUESTSYNC_ALLOWLIST_FILE` | — | *(allowlist)* file of IDs, one per line, re-read live |
| `QUESTSYNC_ACCESS_HTTP_URL` | — | *(http)* endpoint asked `GET ?user=<id>` (`200`=allow) |
| `QUESTSYNC_START_DAY_USERS` | *(off)* | Who gets the [Start My Day](#start-my-day-optional) item: `*` = everyone, or comma-separated Habitica User IDs |
| `QUESTSYNC_START_DAY_DELAY` | `30` | Seconds with no Daily changes before a completed Start My Day starts the day (0–3600; anything else logs a warning and uses 30) |

The server needs **no Habitica credentials of its own** — users bring theirs.

### Access control

By default (`allowall`) anyone with valid Habitica credentials may log in. To
restrict an instance, set `QUESTSYNC_ACCESS_POLICY`:

- **`allowlist`** — a static set of Habitica User IDs from `QUESTSYNC_ALLOWLIST`
  and/or `QUESTSYNC_ALLOWLIST_FILE` (one id per line, **re-read live** — a mounted
  ConfigMap edit applies without a restart).
- **`http`** — delegate to an external endpoint (`GET <url>?user=<id>`; `200` =
  allow, `403`/`404` = deny) — the hook for a hosted/paid control plane.

The gate runs on the **User ID, before** the Habitica credential check, so a denied
user never triggers a Habitica call. Policies can only *deny*, never grant.

### Start My Day (optional)

Habitica only moves to a new day when a client asks: its apps show "Record
Yesterday's Activity" and then start the day. A CalDAV client never does, so
without the Habitica app your Dailies stay on yesterday. With
`QUESTSYNC_START_DAY_USERS` set (`*`, or a list of User IDs), a new day that
hasn't started yet looks like this in the **Habitica Dailies** list:

- **Yesterday's Dailies**, exactly the set Habitica is about to judge. Tick the
  ones you did; they still count for yesterday.
- A **Start My Day** item (high priority, due today). Tick it, and once no Daily
  has changed for `QUESTSYNC_START_DAY_DELAY` seconds, QuestSync checks with
  Habitica that the day is still pending and starts it, once (`POST /cron`, the
  same call as the app's button). Then today's Dailies appear at the next sync.

Starting the day is real: **every Daily that was due yesterday and is still
unticked damages you** (and your party on a boss quest), unless you rest in the
Inn. The item's notes say so. So QuestSync is careful about when it starts:

- It waits while a Daily change is still on its way to Habitica, and the delay
  restarts after each one.
- If a Daily change **fails** to reach Habitica (your app will send it again
  later), the start is cancelled: the item comes back unticked with a note
  naming the Daily. Let your app sync, then tick it again. A failed change that
  can't alter what's judged doesn't count: a rename, or a Daily from a team
  board (Habitica judges those for the team).
- While a start is pending, your login isn't checked again (for up to 10
  minutes after its last check), so a change of yours can't fail there unseen.
  If a login fails anyway, before your tick or while the start is pending, a
  change may have failed with it: the start is stopped, or your tick refused
  once, with a note. That covers Habitica or the access check being
  unreachable, and an app still using an old API token, once, if that token
  has worked since QuestSync last restarted (otherwise it can't be told from a
  wrong password: one that someone else sends with your User ID changes
  nothing). Changing your Habitica password replaces your API token, so update
  every app afterwards.
- It waits while a change of yours is still uploading, and, under Radicale's
  built-in server (the image's), while the server is busy with as many
  requests as it takes at once (a change of yours may be queued behind them).
  Under another server it can't see that queue, and says so at startup.
- It never starts in the last minute before your next day boundary, nor after
  it has passed: the item comes back unticked with a note, and a tick after the
  boundary starts the day.
- If Habitica asks it to slow down, it waits as told and checks everything
  again, at most three times, then gives up with a note. Starting uses
  Habitica's v4 API, whose rate limit syncing doesn't touch.

Unticking it cancels until QuestSync makes the call, also while it shows
"Starting your new day in Habitica now" (some apps refuse that untick because
the item just changed on the server: untick it again). Editing or deleting it
changes nothing; if you never tick it, the Habitica app asks you as usual. If
Habitica doesn't confirm the new day, the item comes back unticked with a note.

A Daily you add while the day is pending stays listed and counts from the new
day: a tick on it isn't recorded (it comes back unticked), so tick it again
once the day has started. It's off by default because it is the only feature
that can cost a user HP; it assumes a single replica (the timer lives in the
process), and it can't see a change still queued in a proxy or in your app.

## Security

- **TLS is mandatory in production** — Basic-auth credentials (incl. the API
  token) are sent on every request.
- **Tokens are in-memory only:** validated against Habitica, cached in process,
  **never logged or persisted**. The login cache keys on a SHA-256 of the
  password, not the plaintext. Spaces and line breaks around a pasted token are
  dropped; a User ID or token that still has a space, a control character or a
  non-ASCII character is refused (401) without a call to Habitica. What
  QuestSync can't hide is whatever is typed as the User ID: Radicale's log line
  for a failed login quotes it, and the `http` access policy sends it to its
  endpoint as `?user=`, which that service's access log may keep, so a token
  typed there by mistake ends up in those logs. Keep Radicale's request-header
  logging (`request_header_on_debug`, `request_header_on_notice_condition`) off
  in production: it masks the credentials only when the client spells the
  scheme `Basic`. A user who ticks **Start My Day** has their token
  kept in memory until that start ends (the day starts, or it is cancelled or
  fails; Daily changes and Habitica's rate limits keep it pending), not just for
  the request. Meanwhile that token logs them in without a new check with
  Habitica or the access policy, for up to 10 minutes after its last check.
- **Isolation:** `owner_only` scopes each user to `/<their-id>/…`; cross-user
  access returns `403` (tested).
- **Trust model:** like any CalDAV bridge, the operator's server handles each
  user's token in memory while they're connected. Run it where you and your
  users trust the operator.

## Deploy to Kubernetes

See [`deploy/`](deploy/) for the Kustomize manifests (Deployment, Service, Ingress,
NetworkPolicy) and [`deploy/README.md`](deploy/README.md) for the runbook. No app secret
is required (users bring their own creds) — you only need to route **HTTPS** to the
Service (an ingress + cert, or a Cloudflare Tunnel). The reference deployment is
GitOps-managed by ArgoCD and fronted by a Cloudflare Tunnel.

## Development

```bash
# offline demo: fixture data, any login accepted
QUESTSYNC_DEMO=1 docker compose up -d
bash scripts/build-verify.sh          # todos read+write
bash scripts/dailys-verify.sh         # dailies

# unit tests (installs the image's runtime requirements + pytest, like CI)
docker run --rm -v "$PWD:/repo:ro" -w /repo -e PYTHONPATH=/repo/src \
  -e PYTHONDONTWRITEBYTECODE=1 python:3.12-slim \
  sh -lc "pip install -q -r requirements-dev.txt && python -m pytest -q -p no:cacheprovider"

# live checks against a real account (creds read from .env, never printed)
docker compose up -d && bash scripts/live-multiuser-verify.sh
```

## Roadmap
- ✅ Multi-user, bidirectional todos + dailies — live-verified.
- ✅ CI builds & publishes to GHCR and auto-rolls the deploy via ArgoCD.
- ✅ Optional access gate (allowlist / external `http` policy).
- ⬜ Real subtasks (`RELATED-TO`), tag sync, per-request rate limiting.
