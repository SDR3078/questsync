"""Minimal Habitica API v3 client for QuestSync (todos + dailies).

Real mode talks to https://habitica.com/api/v3 with the three required headers
(x-api-user, x-api-key, x-client). `demo=True` serves an in-memory fixture so the
plugin and full DAV flow work without any real account.
"""
import re
import time
from datetime import datetime, timedelta, timezone

import requests

DEFAULT_BASE_URL = "https://habitica.com/api/v3"

# Radicale collection id -> Habitica ?type= query value (note: "dailys" misspelled).
_LIST_QUERY = {"todos": "todos", "dailys": "dailys"}

_CREDENTIAL = re.compile(r"[!-~]+")


def credential_ok(value):
    """True if `value` can be a User ID or API token: visible ASCII, all they
    are made of. Nothing else is ever put in a header: requests quotes a value
    it refuses (the token) in its error, which Radicale logs, and some of its
    versions pass a final line feed on to http.client, which quotes it too."""
    return bool(value) and _CREDENTIAL.fullmatch(value) is not None


def _demo_fixture():
    return [
        {"_id": "11111111-1111-1111-1111-111111111111", "type": "todo",
         "text": "Buy milk", "notes": "2% please", "completed": False,
         "date": "2026-07-05T00:00:00.000Z", "priority": 1, "checklist": [],
         "tags": [], "createdAt": "2026-06-30T09:00:00.000Z",
         "updatedAt": "2026-06-30T09:00:00.000Z"},
        {"_id": "22222222-2222-2222-2222-222222222222", "type": "todo",
         "text": "Ship QuestSync v1", "notes": "Habitica <-> Radicale bridge",
         "completed": False, "date": None, "priority": 2,
         "checklist": [{"id": "c1", "text": "read path", "completed": True},
                       {"id": "c2", "text": "write path", "completed": False}],
         "tags": [], "createdAt": "2026-06-29T12:00:00.000Z",
         "updatedAt": "2026-07-01T07:00:00.000Z"},
        {"_id": "33333333-3333-3333-3333-333333333333", "type": "todo",
         "text": "Water the plants", "notes": "", "completed": True,
         "date": None, "priority": 0.1, "checklist": [], "tags": [],
         "dateCompleted": "2026-06-30T18:00:00.000Z",
         "createdAt": "2026-06-28T08:00:00.000Z",
         "updatedAt": "2026-06-30T18:00:00.000Z"},
        {"_id": "d1111111-1111-1111-1111-111111111111", "type": "daily",
         "text": "Meditate", "notes": "10 minutes", "completed": False,
         "isDue": True, "nextDue": ["2026-07-01T00:00:00.000Z"],
         "frequency": "weekly", "everyX": 1, "streak": 5, "priority": 1,
         "checklist": [], "tags": [], "createdAt": "2026-05-01T00:00:00.000Z",
         "updatedAt": "2026-07-01T06:00:00.000Z"},
        {"_id": "d2222222-2222-2222-2222-222222222222", "type": "daily",
         "text": "Floss", "notes": "", "completed": True, "isDue": True,
         "nextDue": ["2026-07-01T00:00:00.000Z"], "priority": 0.1, "streak": 20,
         "checklist": [], "tags": [], "createdAt": "2026-05-01T00:00:00.000Z",
         "updatedAt": "2026-07-01T07:30:00.000Z"},
        {"_id": "d3333333-3333-3333-3333-333333333333", "type": "daily",
         "text": "Weekly review", "notes": "", "completed": False,
         "isDue": False, "nextDue": ["2026-07-05T00:00:00.000Z"], "priority": 1,
         "checklist": [], "tags": [], "createdAt": "2026-05-01T00:00:00.000Z",
         "updatedAt": "2026-06-28T09:00:00.000Z"},
    ]


_demo_store = None
_demo_day = {}                   # demo account's lastCron (process-wide, like the store)


def _shared_demo_store():
    """Process-wide demo fixture, shared across (request-scoped) demo clients so
    demo writes persist even though real clients are rebuilt per request."""
    global _demo_store
    if _demo_store is None:
        _demo_store = {t["_id"]: t for t in _demo_fixture()}
    return _demo_store


def _iso(moment):
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _demo_day_state():
    """The demo account lives on UTC with no custom day start. It starts with a
    day pending (last cron a day before the server started) so the "Start My
    Day" item can be tried offline; a demo cron starts the day until midnight."""
    now = datetime.now(timezone.utc)
    last = _demo_day.setdefault("lastCron", _iso(now - timedelta(days=1)))
    needs = datetime.fromisoformat(last.replace("Z", "+00:00")).date() < now.date()
    return {"needsCron": needs, "lastCron": last,
            "preferences": {"dayStart": 0, "timezoneOffset": 0, "sleep": False}}


def _demo_cron(store):
    if not _demo_day_state()["needsCron"]:
        return
    for task in store.values():
        if task["type"] == "daily":
            task["completed"] = False
            task["isDue"] = True
    _demo_day["lastCron"] = _iso(datetime.now(timezone.utc))


class HabiticaError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status                       # HTTP status, if Habitica answered


class HabiticaUnavailable(HabiticaError):
    """Habitica couldn't answer: a 5xx after retries, no connection, a timeout.
    Says nothing about the credentials."""


def _retry_after(resp):
    """Retry-After in seconds (an HTTP-date or garbage counts as 2)."""
    try:
        return max(float(resp.headers.get("Retry-After", "2")), 0.0)
    except (TypeError, ValueError):
        return 2.0


class HabiticaRateLimited(HabiticaError):
    """Raised on HTTP 429 — a rate limit, NOT an invalid credential."""

    def __init__(self, message, retry_after=2.0):
        super().__init__(message, status=429)
        self.retry_after = retry_after


def v4_base(base_url):
    """The v4 twin of a v3 base URL (".../api/v3"), or None if it isn't one."""
    base = (base_url or "").rstrip("/")
    return base[:-len("/api/v3")] + "/api/v4" if base.endswith("/api/v3") else None


class HabiticaClient:
    def __init__(self, user_id="", api_token="", client_header="",
                 base_url=DEFAULT_BASE_URL, demo=False, max_retries=3):
        self.base_url = base_url.rstrip("/")
        # The v4 twin of the base URL, for Start My Day's calls (v4 has its own
        # rate-limit bucket, and its GET /user has no inbox). None if unknown.
        self.v4_url = v4_base(self.base_url)
        self.demo = demo
        self._max_retries = max_retries
        if demo:
            self._fixture = _shared_demo_store()
        else:
            self._sendable = credential_ok(user_id) and credential_ok(api_token)
            self._session = requests.Session()
            self._session.headers.update({
                "x-api-user": user_id, "x-api-key": api_token,
                "x-client": client_header or ("%s-questsync" % user_id),
                "content-type": "application/json"})

    def validate(self):
        """True iff these credentials authenticate. Re-raises a rate limit
        (HabiticaRateLimited), and raises HabiticaUnavailable when Habitica
        can't answer: neither says the token is wrong."""
        if self.demo:
            return True
        try:
            self._request("GET", "/user", params={"userFields": "_id"})
            return True
        except HabiticaRateLimited:
            raise                      # transient: do NOT report as invalid
        except HabiticaError as err:
            if err.status is not None and err.status >= 500:
                raise HabiticaUnavailable(str(err), status=err.status)
            return False
        except (requests.ConnectionError, requests.Timeout) as err:
            raise HabiticaUnavailable("GET /user: %s" % type(err).__name__)

    # ---- HTTP with retry/backoff (honors 429 Retry-After) ---------------
    def _request(self, method, path, retries=None, retry_5xx=True, max_wait=60,
                 timeout=30, base=None, **kwargs):
        if not self._sendable:                     # see credential_ok; nothing is sent
            raise HabiticaError("%s %s: the User ID or API token has a character "
                                "an HTTP header can't carry" % (method, path))
        url = (base or self.base_url) + path
        resp = None
        max_retries = self._max_retries if retries is None else retries
        for attempt in range(max_retries + 1):
            resp = self._session.request(method, url, timeout=timeout, **kwargs)
            if resp.status_code == 429 and attempt < max_retries:
                time.sleep(min(_retry_after(resp), max_wait))
                continue
            if retry_5xx and resp.status_code >= 500 and attempt < max_retries:
                time.sleep(2 ** attempt)
                continue
            break
        if resp.status_code == 429:
            raise HabiticaRateLimited("rate limited: %s %s" % (method, path),
                                      retry_after=_retry_after(resp))
        if not resp.ok:
            detail = ""
            try:                                   # surface Habitica's reason (no token in the body)
                detail = str(resp.json().get("message") or "")[:200]
            except Exception:
                detail = ""
            raise HabiticaError("%s %s -> %s %s" % (method, path, resp.status_code, detail),
                                status=resp.status_code)
        body = resp.json()
        if not body.get("success", True):
            raise HabiticaError(str(body.get("message") or "request failed"))
        return body.get("data")

    # ---- the day rollover ("cron"), for the Start My Day item (newday.py) --
    def get_day_state(self, start=False):
        """lastCron and preferences, from GET /user?userFields=lastCron: cheap,
        because Habitica always adds preferences and, with userFields, skips
        the inbox and needsCron. QuestSync computes the boundary itself
        (newday.days_missed). Inside a DAV listing it retries little; for a
        day start (`start`) it is one attempt on API v4, like the other calls
        of a start (see get_cron_state)."""
        if self.demo:
            state = _demo_day_state()
            return {"lastCron": state["lastCron"], "preferences": state["preferences"]}
        if start:
            data = self._request("GET", "/user", params={"userFields": "lastCron"},
                                 retries=0, timeout=10, base=self.v4_url) or {}
        else:
            data = self._request("GET", "/user", params={"userFields": "lastCron"},
                                 retries=1, max_wait=5, timeout=10) or {}
        return {"lastCron": data.get("lastCron"),
                "preferences": data.get("preferences") or {}}

    def get_cron_state(self):
        """Habitica's own verdict: GET /user without userFields is the only call
        that computes needsCron. It returns the whole user document, so it runs
        once, right before a day is started, and on API v4 where it is the same
        handler minus the inbox (v3 attaches up to 400 private messages).

        A day start's calls all go to API v4, like the official web client's
        POST /api/v4/cron: Habitica rate-limits v4 in its own bucket, which
        QuestSync's syncing (v3) never uses, so a morning's burst of ticks
        can't starve the start. One attempt; a 429 raises HabiticaRateLimited
        with retry_after, and the caller waits that long and checks again."""
        if self.demo:
            return _demo_day_state()
        data = self._request("GET", "/user", retries=0, timeout=20,
                             base=self.v4_url) or {}
        return {"needsCron": bool(data.get("needsCron")),
                "lastCron": data.get("lastCron"),
                "preferences": data.get("preferences") or {}}

    def run_cron(self):
        """POST /cron: judge yesterday and start the new day. One attempt.

        Never retried here: a cron that is already running answers a bare 500,
        a call with nothing to do locks cron for five minutes, and a timed-out
        one may still be running. A 429 is refused before the handler; it
        raises HabiticaRateLimited (with retry_after) so the caller can re-check
        its guards before trying again. On API v4 (see get_cron_state). Never
        sends x-user-timezoneOffset: on this call Habitica would store it as
        the user's timezone."""
        if self.demo:
            _demo_cron(self._fixture)
            return
        self._request("POST", "/cron", retries=0, retry_5xx=False, timeout=(5, 20),
                      base=self.v4_url)

    # ---- task operations (collection id = "todos" | "dailys") -----------
    def list_tasks(self, collection_id, due_date=None):
        """`due_date` (dailies only) asks Habitica to compute each Daily's
        isDue and nextDue for that instant instead of the current day."""
        if self.demo:
            want = "todo" if collection_id == "todos" else "daily"
            return [dict(t) for t in self._fixture.values() if t["type"] == want]
        query = _LIST_QUERY.get(collection_id, collection_id)
        params = {"type": query}
        if due_date and collection_id == "dailys":
            params["dueDate"] = due_date
        tasks = self._request("GET", "/tasks/user", params=params) or []
        if collection_id == "todos":
            tasks += self._request("GET", "/tasks/user",
                                    params={"type": "completedTodos"}) or []
        return tasks

    def get_task(self, id_or_alias):
        if self.demo:
            t = self._fixture.get(id_or_alias) or self._by_alias(id_or_alias)
            return dict(t) if t else None
        return self._request("GET", "/tasks/user/%s" % id_or_alias)

    def create_task(self, task_type, fields, alias=None):
        payload = dict(fields, type=task_type)
        if alias:
            payload["alias"] = alias
        if self.demo:
            new_id = alias or ("demo-%d" % (len(self._fixture) + 1))
            t = dict(payload, _id=new_id, completed=False, checklist=[],
                     tags=[], createdAt="2026-07-01T00:00:00.000Z",
                     updatedAt="2026-07-01T00:00:00.000Z")
            self._fixture[new_id] = t
            return dict(t)
        return self._request("POST", "/tasks/user", json=payload)

    def update_task(self, task_id, fields):
        if self.demo:
            t = self._fixture[task_id]
            t.update(fields)
            return dict(t)
        return self._request("PUT", "/tasks/%s" % task_id, json=fields)

    def score(self, task_id, direction):
        if self.demo:
            self._fixture[task_id]["completed"] = (direction == "up")
            return
        self._request("POST", "/tasks/%s/score/%s" % (task_id, direction))

    def delete_task(self, task_id):
        if self.demo:
            self._fixture.pop(task_id, None)
            return
        self._request("DELETE", "/tasks/%s" % task_id)

    def _by_alias(self, alias):
        for t in self._fixture.values():
            if t.get("alias") == alias:
                return t
        return None
