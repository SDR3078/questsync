"""QuestSync — a multi-user Radicale storage backend backed live by Habitica.

Each DAV principal `<user>` is a Habitica User ID (see radicale_auth.py). For a
request under `/<user>/...`, storage builds that user's HabiticaClient from the
token cached in `credstore` and serves only their tasks. `[rights] owner_only`
isolates each user. One source of truth (Habitica) => no state store.

Credentials are request-scoped via thread-local state (see credstore); each
HabiticaClient is built fresh per call so none pins a token past its request
(this also picks up a rotated token immediately). The one exception is the
opt-in "Start My Day" item (newday.py): completing it keeps that user's token
in memory until the day is started, a quiet period later. See docs/design.md.
"""
import contextlib
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone

from dateutil import parser as dateparser
from radicale import item as radicale_item
from radicale.storage import BaseStorage, BaseCollection

from questsync import convert, credstore, habitica, newday
from questsync.habitica import HabiticaClient, HabiticaError, HabiticaRateLimited
from questsync.settings import DEMO, start_day_users

_DISPLAY = {"todos": "Habitica To-Dos", "dailys": "Habitica Dailies"}
_SINGULAR = {"todos": "todo", "dailys": "daily"}
_DAY = "@day"                    # cache kind for a user's day state (not a collection)

# Don't start a day this close to the user's next day boundary: Habitica picks
# the day it judges from its own clock when it handles POST /cron.
BOUNDARY_MARGIN = 60.0
_DEFAULT_DELAY = 30.0
_MAX_DELAY = 3600.0
# A rate-limited start goes back to waiting for Retry-After (clamped), at most
# this many times after a tick, then reports that it didn't go through.
_MAX_WAITS = 3
_WAIT_MIN, _WAIT_MAX = 0.5, 65.0

_log = logging.getLogger("radicale")
_write = threading.local()       # the Daily write the current request is making


_REQUEST_THREAD = "(process_request_thread)"     # socketserver's, Python >= 3.10


def _builtin_server(configuration):
    """Radicale serves requests itself, with its built-in server: the one whose
    connection slots _server_full counts."""
    try:
        if not configuration.get("server", "_internal_server"):
            return False
    except Exception:
        return False
    try:
        return configuration.get("server", "type") == "builtin"
    except Exception:
        return True                     # before 3.9 the built-in server was the only one


def _since(last_cron):
    """A pending period's start (its lastCron) as aware UTC; the distant past
    if it can't be read, so that any login trouble counts."""
    try:
        return dateparser.isoparse(last_cron).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _utcnow():
    return datetime.now(timezone.utc)


def _parts(path):
    return [p for p in path.strip("/").split("/") if p]


def _stem(href):
    return href[:-4] if href.endswith(".ics") else href


def _applied():
    """Mark the current request's Daily write as having reached its storage
    call successfully (see Storage.acquire_lock)."""
    ctx = getattr(_write, "ctx", None)
    if ctx is not None:
        ctx["applied"] = True


def _looked_up(storage, parts, found):
    """Record whether the current Daily write's own target is listed, and
    which task it is (for _judged)."""
    ctx = getattr(_write, "ctx", None)
    if ctx is None or parts != ctx["parts"]:
        return
    ctx["found"] = found
    if found and ctx["task"] is None:
        try:
            ctx["task"] = storage.find_task(parts[0], parts[1], _stem(parts[2]))
        except Exception:
            ctx["task"] = None


def _intent(task, matters):
    """Record, from upload()/delete(), whether a failure of this Daily write
    could change what a day start judges (see Storage._write_end)."""
    ctx = getattr(_write, "ctx", None)
    if ctx is not None:
        ctx["matters"] = matters
        if task is not None:
            ctx["task"] = task


def _judged(user, task, day):
    """Whether starting `day` judges this Daily: it was due on the day cron
    judges, and it is the user's own. A team board's Daily is the team's: the
    user's cron never loads it (cron.js loads tasks by userId)."""
    group = task.get("group") or {}
    if group.get("id") and task.get("userId") != user:
        return False
    return bool(task.get("isDue")) and not newday.started_today(task, day)


def _delay_from_env(raw):
    if raw is None or not raw.strip():
        return _DEFAULT_DELAY
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not math.isfinite(value) or not 0 <= value <= _MAX_DELAY:
        _log.warning("QuestSync: QUESTSYNC_START_DAY_DELAY=%r is not a number of "
                     "seconds from 0 to %d; using %d", raw, _MAX_DELAY, _DEFAULT_DELAY)
        return _DEFAULT_DELAY
    return value


class Collection(BaseCollection):
    def __init__(self, storage, path):
        self._storage = storage
        self._path = path.strip("/")

    @property
    def path(self):
        return self._path

    def _user(self):
        p = _parts(self._path)
        return p[0] if p else None

    def _coll_id(self):
        p = _parts(self._path)
        return p[1] if len(p) >= 2 else None

    @property
    def last_modified(self):
        # Deterministic: newest task updatedAt, else epoch (never wall-clock).
        user, cid = self._user(), self._coll_id()
        if cid in self._storage.collection_ids:
            day = self._storage.pending_day(user, cid)
            stamps = [t.get("updatedAt") for t in self._storage.tasks(user, cid, day)
                      if t.get("updatedAt")]
            return convert.http_date(max(stamps) if stamps else convert.EPOCH_ISO)
        return convert.http_date(convert.EPOCH_ISO)

    # --- read path --------------------------------------------------------
    def _virtual_item(self, day):
        st = self._storage
        status, reason, detail = st.day_status(self._user(), day)
        text = newday.render(day, status, reason, delay=st.start_day_delay, detail=detail)
        return radicale_item.Item(collection=self, href=newday.href(day), text=text,
                                  last_modified=newday.lastmod(day))

    def _items(self):
        user, cid = self._user(), self._coll_id()
        if cid not in self._storage.collection_ids:
            return []
        # While a new day is pending (opted-in users only), the dailies list
        # shows yesterday's Dailies, the set cron will judge, plus the item.
        day = self._storage.pending_day(user, cid)
        out = [self._virtual_item(day)] if day is not None else []
        for task in self._storage.tasks(user, cid, day):
            if cid == "dailys":
                if not (convert.daily_should_render(task)
                        or (day is not None and newday.started_today(task, day))):
                    continue
                text = convert.daily_to_ics(task)
            else:
                text = convert.todo_to_ics(task)
            href = convert.href_stem(task) + ".ics"
            out.append(radicale_item.Item(
                collection=self, href=href, text=text,
                last_modified=convert.task_lastmod(task)))
        return out

    def get_all(self):
        return iter(self._items())

    def get_multi(self, hrefs):
        hrefs = list(hrefs)
        if hrefs and all(newday.is_virtual_stem(h) for h in hrefs):
            # GET/PUT/DELETE of the item itself: no need for the task list.
            day = self._storage.pending_day(self._user(), self._coll_id())
            item = self._virtual_item(day) if day is not None else None
            for href in hrefs:
                yield href, (item if item is not None and item.href == href else None)
            return
        by_href = {i.href: i for i in self._items()}
        for href in hrefs:
            yield href, by_href.get(href)

    def get_meta(self, key=None):
        cid = self._coll_id()
        if cid in self._storage.collection_ids:
            meta = {"tag": "VCALENDAR",
                    "C:supported-calendar-component-set": "VTODO",
                    "D:displayname": _DISPLAY.get(cid, cid)}
        else:
            p = _parts(self._path)
            meta = {"D:displayname": p[-1] if p else "root"}
        return meta if key is None else meta.get(key)

    # --- write path -------------------------------------------------------
    def upload(self, href, item):
        user, cid = self._user(), self._coll_id()
        stem = _stem(href)
        vtodo = item.vobject_item.vtodo
        if newday.is_virtual_upload(stem, vtodo):
            result = self._upload_virtual(href, stem, item)
            _applied()
            return result
        fields, completed = convert.ics_to_habitica(vtodo)
        st = self._storage
        day = st.pending_day(user, cid)
        # While a day is pending, a tick on a Daily that starts today (new) is
        # not scored: cron never judges it but unticks every Daily, so the
        # start would wipe it. The answer is then the client's own bytes, so
        # its next sync shows the Daily unticked (the item's notes say why).
        bounced = False
        try:
            client = st.client_for(user)
            existing = st.find_task(user, cid, stem)
            _intent(existing, existing is not None and day is not None
                    and _judged(user, existing, day)
                    and completed != bool(existing.get("completed")))

            if existing is None:
                if not fields.get("text"):
                    fields["text"] = "Untitled"    # Habitica requires a title on create
                task = client.create_task(_SINGULAR.get(cid, "todo"), fields,
                                          alias=convert.client_alias(stem))
                if completed:
                    if day is not None:
                        bounced = True
                    else:
                        client.score(task["_id"], "up")
            else:
                task = client.update_task(existing["_id"], fields)
                if completed and not existing.get("completed"):
                    if day is not None and newday.started_today(existing, day):
                        bounced = True
                    else:
                        client.score(existing["_id"], "up")
                elif not completed and existing.get("completed"):
                    client.score(existing["_id"], "down")
            task["completed"] = completed and not bounced
        finally:
            st.invalidate(user, cid)
        _applied()
        if bounced:
            return radicale_item.Item(collection=self, href=href,
                                      text=item.serialize()), None
        task = self._as_listed(user, cid, day, task)
        text = convert.daily_to_ics(task) if cid == "dailys" else convert.todo_to_ics(task)
        return radicale_item.Item(collection=self, href=href, text=text,
                                  last_modified=convert.task_lastmod(task)), None

    def _as_listed(self, user, cid, day, task):
        """While a day is pending, the list renders Dailies as Habitica answers
        for yesterday (dueDate), which a write's own answer (computed for
        today) never matches. Answer a Daily write with the task as the next
        listing will show it, so the ETag the client keeps is the listed one.
        The fetch is the one the client's next sync would make (it is cached)."""
        if day is None or cid != newday.HOST_COLLECTION:
            return task
        try:
            for listed in self._storage.tasks(user, cid, day):
                if listed.get("_id") == task.get("_id"):
                    return listed
        except Exception as err:
            _log.info("QuestSync start-day: no fresh listing after a write (%s)",
                      type(err).__name__)
        return task

    def _upload_virtual(self, href, stem, item):
        """The Start My Day item. Never creates, edits, scores or deletes a
        Habitica task. Only the live item (this list, this pending day) does
        anything: COMPLETED arms the day start, anything else disarms it.

        When the client's request is carried out, the answer is the item's own
        rendering. When it isn't (a refused or too-late change, an older day, a
        copy), the answer is the client's own bytes, so the ETag it stores
        differs from the listed one and its next sync fetches the real state."""
        user, cid = self._user(), self._coll_id()
        st = self._storage
        try:
            day = st.pending_day(user, cid)
            if day is not None and day.stem == stem:
                _, completed = convert.ics_to_habitica(item.vobject_item.vtodo)
                if completed:
                    honored = st.day_arm(user, day)
                else:
                    honored = st.day_disarm(user, day.stem)
                if honored:
                    return self._virtual_item(day), None
        except Exception as err:          # never a 5xx for this item
            _log.warning("QuestSync start-day: upload ignored (%s)", type(err).__name__)
        return radicale_item.Item(collection=self, href=href,
                                  text=item.serialize()), None

    def delete(self, href=None):
        user, cid = self._user(), self._coll_id()
        if href is None:
            return
        stem = _stem(href)
        if newday.is_virtual_stem(stem):
            # A pending day can't be dismissed, and a client that clears its
            # completed items must not cancel an armed start: nothing happens.
            _applied()
            return
        st = self._storage
        try:
            existing = st.find_task(user, cid, stem)
            if existing is not None:
                day = st.pending_day(user, cid)
                _intent(existing, day is not None and _judged(user, existing, day)
                        and not existing.get("completed"))
                st.client_for(user).delete_task(existing["_id"])
        finally:
            st.invalidate(user, cid)
        _applied()

    def set_meta(self, props):
        pass


class _UserDay:
    """One user's Start My Day state. Guarded by Storage._day_lock.

    ARMED and FIRING are about one item (`stem`). FAILED is about the pending
    period (`last_cron`): a day boundary re-keys the item but not the note."""
    __slots__ = ("user", "stem", "last_cron", "status", "reason", "detail", "token",
                 "deadline", "gen", "timer", "waits", "cancel", "writes",
                 "write_seq", "write_failed", "hidden", "started", "known")

    def __init__(self, user):
        self.user = user
        self.stem = None            # the item ARMED/FIRING is about
        self.last_cron = None       # its pending period (the day's lastCron)
        self.status = None          # None, newday.ARMED / FIRING / FAILED
        self.reason = None          # for FAILED: newday.CRON, WRITE or LATE
        self.detail = None          # for WRITE: the Daily's title, if known
        self.token = None           # held only while ARMED/FIRING
        self.deadline = 0.0         # monotonic; ARMED fires at or after it
        self.gen = 0                # bumped on every (re)arm and clear
        self.timer = None           # the one live timer, if ARMED
        self.waits = 0              # rate-limited waits since the tick
        self.cancel = False         # an untick that came while FIRING
        self.writes = 0             # Daily writes in flight
        self.write_seq = 0          # Daily writes started, ever
        self.write_failed = None    # (lastCron, title): refuse the next start once
        self.hidden = None          # stem Habitica says isn't pending
        self.started = None         # lastCron of a period QuestSync saw end
        self.known = None           # newest day state read (outage fallback)


class Storage(BaseStorage):
    def __init__(self, configuration):
        super().__init__(configuration)
        self._cache_lock = threading.Lock()       # guards _cache and _gen only
        self._demo = DEMO
        self._base = os.environ.get("HABITICA_BASE_URL",
                                    "https://habitica.com/api/v3")
        self._author = os.environ.get("QUESTSYNC_CLIENT_AUTHOR", "")
        self.collection_ids = [t.strip() for t in
                               os.environ.get("QUESTSYNC_TASK_TYPES", "todos,dailys")
                               .split(",") if t.strip()]
        self._ttl = float(os.environ.get("QUESTSYNC_CACHE_TTL", "30"))
        self._cache = {}                 # (user, kind, variant) -> (data, at)
        self._gen = {}                   # user -> generation, bumped by invalidate()

        # Start My Day (newday.py). _day_lock guards _days and every _UserDay;
        # it is never held across network I/O.
        self._start_day = start_day_users()
        self.start_day_delay = _delay_from_env(os.environ.get("QUESTSYNC_START_DAY_DELAY"))
        self._day_lock = threading.Lock()
        self._days = {}                  # user -> _UserDay (opted-in users only)
        try:
            self._max_connections = int(configuration.get("server", "max_connections"))
        except Exception:
            self._max_connections = 0
        self._builtin = _builtin_server(configuration)
        self._thread_checked = False
        status = self._start_day.describe()
        if status != "off" and newday.HOST_COLLECTION not in self.collection_ids:
            status += ", but inactive: QUESTSYNC_TASK_TYPES has no dailys"
        _log.info("QuestSync: Start My Day item %s", status)
        if status != "off" and not self._demo and not self._builtin:
            _log.warning("QuestSync: Start My Day can't see a request waiting for a "
                         "free connection under this server, only under Radicale's "
                         "built-in one ([server] type = builtin)")
        if status != "off" and not self._demo and habitica.v4_base(self._base) is None:
            _log.warning("QuestSync: HABITICA_BASE_URL doesn't end in /api/v3, so "
                         "Start My Day uses API v3, whose rate limit syncing shares")

    def _assert_owner(self, user):
        # Defense-in-depth: tenant isolation must not hang solely on the
        # owner_only rights config. The path's user must equal the authenticated
        # principal (thread-local) before we ever touch that user's data.
        authed = credstore.current_user()
        if authed is None or authed != user:
            raise RuntimeError("tenant isolation: path user %r != authenticated %r"
                               % (user, authed))

    def _client(self, user, token):
        if self._demo:
            return HabiticaClient(user, demo=True)
        header = "%s-questsync" % (self._author or user)
        return HabiticaClient(user, token, client_header=header, base_url=self._base)

    def client_for(self, user):
        # Built fresh per call from the request's thread-local token, so a
        # rotated token is used immediately and no client pins one across requests.
        self._assert_owner(user)
        token = None if self._demo else credstore.get(user)
        if not self._demo and not token:
            raise RuntimeError("no cached credentials for %r" % user)
        return self._client(user, token)

    # --- cache ------------------------------------------------------------
    def _cached(self, user, kind, variant, load):
        self._assert_owner(user)
        key = (user, kind, variant)
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is not None and (time.monotonic() - hit[1]) <= self._ttl:
                return hit[0]
            gen = self._gen.get(user, 0)
        data = load()                                   # network I/O — no lock held
        with self._cache_lock:
            # An invalidate() during the load (a write, a day start) makes this
            # result stale: return it to this caller, but don't keep it.
            if self._gen.get(user, 0) == gen:
                for other in [k for k in self._cache
                              if k[:2] == (user, kind) and k != key]:
                    del self._cache[other]              # one variant per kind
                self._cache[key] = (data, time.monotonic())
        return data

    def tasks(self, user, cid, day=None):
        if day is not None and cid == newday.HOST_COLLECTION:
            due = newday.due_date_param(_utcnow())
            return self._cached(user, cid, day.stem,
                                lambda: self.client_for(user).list_tasks(cid, due_date=due))
        return self._cached(user, cid, None,
                            lambda: self.client_for(user).list_tasks(cid))

    def invalidate(self, user, cid=None):
        with self._cache_lock:
            self._gen[user] = self._gen.get(user, 0) + 1
            for key in [k for k in self._cache if k[0] == user
                        and (cid is None or k[1] == cid)]:
                self._cache.pop(key, None)

    def find_task(self, user, cid, id_or_alias):
        prefixed = convert.ALIAS_PREFIX + id_or_alias
        for t in self.tasks(user, cid, self.pending_day(user, cid)):
            alias = t.get("alias")
            if t.get("_id") == id_or_alias or alias == id_or_alias or alias == prefixed:
                return t
        return None

    # --- Start My Day: the pending day ------------------------------------
    def _rec(self, user):
        """The user's _UserDay, created on first use. Caller holds _day_lock."""
        rec = self._days.get(user)
        if rec is None:
            rec = self._days[user] = _UserDay(user)
        return rec

    def pending_day(self, user, cid):
        """The pending day to list for this user and collection, or None: off
        unless opted in, only in the dailies list, only while Habitica's day
        hasn't been started."""
        if not (cid == newday.HOST_COLLECTION and cid in self.collection_ids
                and self._start_day.includes(user)):
            return None
        state = self._day_state(user)
        try:
            day = newday.pending_day(state, _utcnow()) if state else None
        except Exception as err:          # odd stored values: no item, never a 500
            _log.warning("QuestSync start-day: can't read the day state (%s)",
                         type(err).__name__)
            day = None
        if day is None:
            return None
        with self._day_lock:
            rec = self._rec(user)
            if rec.hidden == day.stem or rec.started == day.last_cron:
                return None
        return day

    def _remember(self, user, state):
        """Keep the newest day state seen (lastCron never moves backwards), as
        the fallback for when Habitica can't answer."""
        try:
            new = dateparser.isoparse(state["lastCron"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        with self._day_lock:
            rec = self._rec(user)
            old = rec.known
            if old is None or dateparser.isoparse(old["lastCron"]) <= new:
                rec.known = state

    def _day_state(self, user):
        """lastCron + preferences, cached like the task lists. If Habitica can't
        answer, use the newest state seen: a pending day stays listed through an
        outage instead of vanishing as if it had been started, and a day that
        was started doesn't come back (its item is also hidden by stem)."""
        def load():
            try:
                state = self.client_for(user).get_day_state()
            except Exception as err:
                _log.warning("QuestSync start-day: day state unavailable (%s)",
                             type(err).__name__)
                state = None
            if state is not None:
                self._remember(user, state)
            with self._day_lock:
                return self._rec(user).known
        return self._cached(user, _DAY, None, load)

    def day_status(self, user, day):
        """(status, reason, detail) to render this user's item for `day`."""
        with self._day_lock:
            rec = self._days.get(user)
            if rec is not None:
                if rec.status in (newday.ARMED, newday.FIRING) and rec.stem == day.stem:
                    return rec.status, None, None
                if rec.status == newday.FAILED and rec.last_cron == day.last_cron:
                    return rec.status, rec.reason, rec.detail
            return None, None, None

    # --- Start My Day: arm, quiet period, fire -----------------------------
    def _clear(self, rec):
        """Back to no state: cancel the timer, drop the token, release the held
        login (credstore). Holds _day_lock."""
        if rec.timer is not None:
            rec.timer.cancel()
        rec.timer = None
        rec.token = None
        credstore.release(rec.user)
        rec.status = rec.reason = rec.detail = None
        rec.cancel = False
        rec.waits = 0
        rec.gen += 1

    def _fail(self, rec, stem, last_cron, reason, detail=None):
        """FAILED with a note for the pending period. Holds _day_lock."""
        self._clear(rec)
        rec.stem, rec.last_cron = stem, last_cron
        rec.status, rec.reason, rec.detail = newday.FAILED, reason, detail

    def _check_request_thread(self):
        """Once, on the first request: under the built-in server, warn if its
        request threads aren't named as _server_full expects."""
        self._thread_checked = True
        if (self._builtin and self._max_connections > 0 and self._start_day.enabled()
                and not threading.current_thread().name.endswith(_REQUEST_THREAD)):
            _log.warning("QuestSync: Start My Day can't count the server's busy "
                         "connections (request thread %r)", threading.current_thread().name)

    def _server_full(self):
        """True while Radicale's built-in server has every connection slot
        busy: new requests, a Daily change among them, then wait unseen before
        auth. It serves each connection on a socketserver request thread
        (Python names them "Thread-N (process_request_thread)"); under another
        server this counts none and changes nothing."""
        if self._max_connections <= 0:
            return False
        busy = sum(1 for thread in threading.enumerate()
                   if thread.name.endswith(_REQUEST_THREAD))
        return busy >= self._max_connections

    def _start_timer(self, user, rec, delay):
        """(Re)start the user's one timer. Holds _day_lock. False if no thread
        could be started, in which case the state is cleared (token dropped)."""
        if rec.timer is not None:
            rec.timer.cancel()
        timer = threading.Timer(max(delay, 0.0), self._on_timer, args=(user, rec.gen))
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError:                         # can't start a new thread
            self._fail(rec, rec.stem, rec.last_cron, newday.CRON)
            return False
        rec.timer = timer
        return True

    def day_arm(self, user, day):
        """The item was completed: start the day once no Daily has been written
        for start_day_delay seconds, keeping the token until then. False when
        refused: a Daily change, or a login check (credstore), failed in this
        pending period, so the item first says so (the next tick arms it)."""
        token = None if self._demo else credstore.get(user)
        if not self._demo and not token:
            raise RuntimeError("no cached credentials for %r" % user)
        with self._day_lock:
            rec = self._rec(user)
            if rec.stem == day.stem and rec.status == newday.FIRING:
                rec.cancel = False                   # a re-tick withdraws an untick
                return True
            failed = rec.write_failed
            if failed is not None and failed[0] == day.last_cron:
                rec.write_failed = None
                self._fail(rec, day.stem, day.last_cron, newday.WRITE, failed[1])
                _log.info("QuestSync start-day: refused for %s… after a failed "
                          "Daily change", user[:8])
                return False
            if credstore.take_trouble(user, _since(day.last_cron)):
                self._fail(rec, day.stem, day.last_cron, newday.LOGIN)
                _log.info("QuestSync start-day: refused for %s… after a failed "
                          "login check", user[:8])
                return False
            deadline = time.monotonic() + self.start_day_delay
            if rec.stem == day.stem and rec.status == newday.ARMED:
                rec.deadline = max(rec.deadline, deadline)
                rec.token = token
                if token:
                    credstore.hold(user, token)
                return True
            self._clear(rec)                         # an older item's state, if any
            rec.stem, rec.last_cron = day.stem, day.last_cron
            rec.status, rec.token, rec.deadline = newday.ARMED, token, deadline
            if token:
                credstore.hold(user, token)
            if not self._start_timer(user, rec, self.start_day_delay):
                return False
        _log.info("QuestSync start-day: armed for %s…", user[:8])
        return True

    def day_disarm(self, user, stem):
        """The item was un-completed (or edited). While the start runs, the
        untick is kept and honoured unless POST /cron has already been sent;
        the answer is then False (not carried out yet), so the client
        refetches and sees how it ended."""
        with self._day_lock:
            rec = self._days.get(user)
            if rec is None or rec.stem != stem:
                return True
            if rec.status == newday.FIRING:
                rec.cancel = True
                return False
            if rec.status == newday.ARMED:
                self._clear(rec)
                _log.info("QuestSync start-day: disarmed for %s…", user[:8])
            return True

    def _daily_write(self, user, path, request):
        """`user` if this request writes one of their own real Dailies (PUT or
        DELETE) and they're opted in, else None. Radicale checks rights before
        it takes the lock; matching the path to the login keeps another user's
        request from touching this user's state even so. MOVE isn't counted:
        QuestSync can't move a task, so it always fails and changes no tick."""
        if request not in ("PUT", "DELETE") or not path or not user:
            return None
        parts = _parts(path)
        if (len(parts) != 3 or parts[0] != user or parts[1] != newday.HOST_COLLECTION
                or newday.is_virtual_stem(_stem(parts[2]))
                or not self._start_day.includes(user)):
            return None
        return user

    def _write_begin(self, user):
        with self._day_lock:
            rec = self._rec(user)
            rec.writes += 1
            rec.write_seq += 1
            if rec.status == newday.ARMED:
                rec.deadline = max(rec.deadline, time.monotonic() + self.start_day_delay)

    def _failed_write(self, user, ctx):
        """For a Daily write that didn't apply: None if it can't change what a
        start judges, else (the pending day or None, the Daily's title).

        It can't when its target isn't listed (a 404, a stale copy: every Daily
        cron judges is listed), when the Daily isn't one the start judges (a
        team board's, one that starts today), or when what it wanted is what
        Habitica already has (upload/delete record that). Otherwise the client
        will send it again later, and the day must not start before the user
        has seen that."""
        if ctx["applied"] or ctx["found"] is False or ctx["matters"] is False:
            return None
        try:
            day = self.pending_day(user, newday.HOST_COLLECTION)
        except Exception:
            day = None
        task = ctx["task"]
        if (ctx["matters"] is None and task is not None and day is not None
                and not _judged(user, task, day)):
            return None
        return day, (task or {}).get("text") or None

    def _write_end(self, user, ctx):
        failure = self._failed_write(user, ctx)          # may read (cached) state
        with self._day_lock:
            rec = self._rec(user)
            rec.writes -= 1
            if rec.status == newday.ARMED:
                rec.deadline = max(rec.deadline, time.monotonic() + self.start_day_delay)
            if failure is None:
                return
            day, title = failure
            period = day.last_cron if day is not None else rec.last_cron
            if rec.status == newday.ARMED and period == rec.last_cron:
                # Disarm now, with the note on the item that is listed now
                # (a day boundary may have re-keyed it since the tick).
                stem = day.stem if day is not None else rec.stem
                self._fail(rec, stem, period, newday.WRITE, title)
                _log.info("QuestSync start-day: disarmed for %s… after a failed "
                          "Daily change", user[:8])
            elif period is not None:
                rec.write_failed = (period, title)   # the gate, or the next tick, refuses

    def _on_timer(self, user, gen):
        with self._day_lock:
            rec = self._days.get(user)
            if rec is None or rec.gen != gen or rec.status != newday.ARMED:
                return                               # disarmed or replaced
            now = time.monotonic()
            busy = (rec.writes > 0 or credstore.is_checking(user)
                    or credstore.is_arriving(user)
                    or self._server_full())
            if busy or rec.deadline > now:
                # A Daily write or a login check is still running (or may be
                # waiting for a connection slot), or a write pushed the
                # deadline back.
                wait = self.start_day_delay if busy else rec.deadline - now
                self._start_timer(user, rec, max(wait, 0.2))
                return
            if credstore.take_trouble(user, _since(rec.last_cron)):
                self._fail(rec, rec.stem, rec.last_cron, newday.LOGIN)
                return
            rec.status, rec.timer, rec.cancel = newday.FIRING, None, False
            stem, period, token, seq = rec.stem, rec.last_cron, rec.token, rec.write_seq
            rec.token = None
        try:
            outcome, arg = self._start_day_now(user, stem, period, token, seq)
        except Exception as err:                     # never let the thread die loudly
            _log.warning("QuestSync start-day: failed for %s… (%s)",
                         user[:8], type(err).__name__)
            outcome, arg = "failed", None
        with self._day_lock:
            rec = self._days.get(user)
            if rec is not None and rec.stem == stem and rec.status == newday.FIRING:
                if outcome in ("rearm", "wait") and not rec.cancel:
                    if outcome == "wait" and rec.waits >= _MAX_WAITS:
                        self._fail(rec, stem, period, newday.CRON)
                    else:
                        # Not started: back to waiting, with every check again.
                        delay = self.start_day_delay
                        if outcome == "wait":
                            rec.waits += 1
                            delay = min(max(arg, _WAIT_MIN), _WAIT_MAX)
                        rec.gen += 1
                        rec.status, rec.token = newday.ARMED, token
                        rec.deadline = time.monotonic() + delay
                        self._start_timer(user, rec, delay)
                elif outcome == "failed":
                    self._fail(rec, stem, period, newday.CRON)
                elif outcome == "write-failed":
                    self._fail(rec, stem, period, newday.WRITE, arg)
                elif outcome == "login-failed":
                    self._fail(rec, stem, period, newday.LOGIN)
                elif outcome == "late":
                    self._fail(rec, stem, period, newday.LATE)
                else:                                # done, cancelled, rearm/wait + untick
                    self._clear(rec)
        token = None
        if outcome in ("done", "failed"):
            self.invalidate(user)                    # cron changes every list

    def _gate(self, user, seq):
        """Right before POST /cron, under the lock: an untick, or a Daily write
        or login check that started or failed since the quiet period ended,
        stops it."""
        with self._day_lock:
            rec = self._rec(user)
            if rec.cancel:
                return "cancelled", None
            failed = rec.write_failed
            if failed is not None and failed[0] == rec.last_cron:
                rec.write_failed = None
                return "write-failed", failed[1]
            if credstore.take_trouble(user, _since(rec.last_cron)):
                return "login-failed", None
            if (rec.writes > 0 or rec.write_seq != seq or credstore.is_checking(user)
                    or credstore.is_arriving(user)
                    or self._server_full()):
                return "rearm", None
            return "ok", None

    def _hide(self, user, stem=None, period=None):
        """Stop offering an item: `stem` (Habitica says no day is pending for
        it) or every item of a pending `period` (its day has started; even if
        Habitica can't be read for a while, across a day boundary too)."""
        with self._day_lock:
            rec = self._rec(user)
            if stem is not None:
                rec.hidden = stem
            if period is not None:
                rec.started = period

    def _start_day_now(self, user, stem, period, token, seq):
        """Start the day if it is still the one the user completed. Returns
        (outcome, arg): 'done' (started, here or elsewhere, or nothing to do),
        'failed' (it may not have started), 'wait' (rate limited: arg seconds),
        'rearm' / 'cancelled' / 'write-failed' (arg: the Daily's title) /
        'login-failed' from the gate, or 'late' (the user's next day is about
        to begin, or began since the tick)."""
        client = self._client(user, token)
        who = user[:8] + "…"
        try:
            state = client.get_cron_state()
        except HabiticaRateLimited as err:
            return "wait", err.retry_after
        except Exception as err:
            _log.warning("QuestSync start-day: no fresh state for %s (%s)",
                         who, type(err).__name__)
            return "failed", None
        self._remember(user, state)
        day = newday.pending_day(state, _utcnow())
        if not state.get("needsCron"):
            if day is not None:
                # Habitica disagrees with our day maths: stop offering this day.
                self._hide(user, stem=day.stem)
                _log.warning("QuestSync start-day: Habitica says no new day is "
                             "pending for %s; hiding the item", who)
            else:
                _log.info("QuestSync start-day: day already started for %s", who)
            return "done", None
        if day is None or day.stem != stem:
            # The pending day moved on (a day boundary passed): cron would now
            # judge a day this item never listed. The new item asks again,
            # with the note when it's the same pending period.
            _log.info("QuestSync start-day: not starting a stale day for %s", who)
            if day is not None and day.last_cron == period:
                return "late", None
            return "done", None
        prefs = state.get("preferences") or {}
        if newday.seconds_to_next_day(prefs, _utcnow()) < BOUNDARY_MARGIN:
            # Habitica takes the day it judges from its own clock when it
            # handles the call: too close to the change, it could judge today.
            _log.info("QuestSync start-day: too close to the next day for %s", who)
            return "late", None
        gate = self._gate(user, seq)
        if gate[0] != "ok":
            return gate
        before = state.get("lastCron")
        answered = unanswered = False
        try:
            client.run_cron()
            answered = True
        except HabiticaRateLimited as err:           # refused before the handler
            return "wait", err.retry_after
        except HabiticaError as err:
            # An answer, e.g. the bare 500 of a concurrent cron. Never repeated.
            _log.warning("QuestSync start-day: POST /cron for %s: %s", who, err)
        except Exception as err:
            # No answer (timeout, dropped connection): it may still be running.
            unanswered = True
            _log.warning("QuestSync start-day: POST /cron for %s: %s",
                         who, type(err).__name__)
        if unanswered:
            time.sleep(5)
        try:
            after = client.get_day_state(start=True)
        except Exception:
            after = None
        moved = bool(after and after.get("lastCron") and after["lastCron"] != before)
        if moved:
            self._remember(user, after)
        if moved or answered:
            # A 2xx right after a fresh needsCron means the day has started
            # (here, or by another client in between).
            self._hide(user, period=before)
            _log.info("QuestSync start-day: started the day for %s", who)
            return "done", None
        _log.warning("QuestSync start-day: the day didn't start for %s", who)
        return "failed", None

    # --- Radicale storage API ----------------------------------------------
    def discover(self, path, depth="0", child_context_manager=None,
                 user_groups=set()):
        parts = _parts(path)
        if parts and parts[-1].endswith(".ics"):
            coll = Collection(self, "/".join(parts[:-1]))
            found = None
            for _href, item in coll.get_multi([parts[-1]]):
                found = item
            _looked_up(self, parts, found is not None)
            if found is not None:
                yield found
            return

        coll = Collection(self, "/".join(parts))
        yield coll
        if depth == "0":
            return
        if len(parts) == 1:
            for cid in self.collection_ids:
                yield Collection(self, parts[0] + "/" + cid)
        elif len(parts) == 2:
            yield from coll.get_all()

    def move(self, item, to_collection, to_href):
        raise NotImplementedError

    def create_collection(self, href, items=None, props=None):
        return Collection(self, href), {}, []

    @contextlib.contextmanager
    def acquire_lock(self, mode, user="", *args, **kwargs):
        # No global lock: the facade keeps no authoritative local state, so
        # tenants run concurrently (one slow Habitica call no longer stalls
        # everyone). The only shared mutable state — the task cache — is guarded
        # by a short lock in tasks()/invalidate(), never held across network I/O.
        #
        # For an opted-in user's Daily write (PUT/DELETE under dailys), this
        # brackets the whole request, Radicale's lookups included: an armed
        # day start waits while it runs, and learns if it didn't apply.
        request = kwargs.get("request")
        if user and not self._thread_checked:
            self._check_request_thread()
        writer = self._daily_write(user, kwargs.get("path"), request)
        if writer is None:
            credstore.reached_storage(request)
            yield
            return
        self._write_begin(writer)
        credstore.reached_storage(request)      # after: always counted as one or the other
        _write.ctx = ctx = {"applied": False, "found": None, "task": None,
                            "matters": None, "parts": _parts(kwargs["path"])}
        try:
            yield
        finally:
            _write.ctx = None
            self._write_end(writer, ctx)

    def verify(self):
        return True
