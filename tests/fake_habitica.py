"""A fake Habitica API v3 for the Start My Day tests. Loopback only, fake creds.

It models the parts of HabitRPG/habitica (checked at 547758a8db) that the
feature depends on, including the ones a naive version gets wrong:

* GET /user computes needsCron only without userFields; with userFields it
  returns the projection plus preferences (always loaded). v3 adds the inbox,
  v4 (the same handler) doesn't. Every other route is served on v4 too, as
  Habitica does.
* A team board's Daily (group.id, not the user's) can't be updated by a
  member (401), and the user's cron never touches it.
* The dueDate view recomputes nextDue for yesterday; a write's answer has it
  for today, as Habitica's setNextDue does.
* POST /cron judges the Dailies due *yesterday* (shouldDo(now - 1 day)), not
  the stored isDue; deals no damage while resting in the Inn; resets ticks.
  With nothing to do it still answers 200 but leaves cron locked, so the next
  call gets a bare 500 (CRON_ALREADY_RUNNING), as a no-op cron does upstream.
* GET /tasks/user?type=dailys&dueDate=... computes isDue for that instant.
* PUT /tasks/:id and scoring recompute isDue for the current day.
* Scoring a Daily into the state it is already in -> 401 sessionOutdated.

Instead of real schedules, each Daily carries `dueYesterday` / `dueToday`
flags, and the server's "now" sits on the tests' fixed clock (NOW, below).

Test knobs in STATE: cron_mode ("ok", "fail", "concurrent", "ratelimit" once,
"ratelimit_always"), cron_delay, user_fail, user_full_fail, user_delay and
user_ratelimit (full GET /user: slow; 429 that many times),
user_fail_after_cron, auth_fail and auth_ratelimit (the login check, GET
/user?userFields=_id: 503; 429 that many times), auth_delay (seconds before a
wrong token's 401),
score_delay, score_fail and update_fail (task ids answered 400 / 500),
allow_create. cron_seen counts POST /cron on arrival.
"""
import copy
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

USER = "fake-user-0001"
TOKEN = "fake-token-not-real"

# The tests' clock: Friday 2026-12-18 08:00 UTC, 09:00 for the user (UTC+1).
NOW = "2026-12-18T08:00:00.000Z"
AFTER_CRON = "2026-12-18T07:59:00.000Z"   # lastCron once the day has started

_D = {"type": "daily", "priority": 1, "checklist": [], "tags": [], "streak": 3,
      "frequency": "daily", "everyX": 1, "yesterDaily": True,
      "createdAt": "2026-11-01T08:00:00.000Z", "updatedAt": "2026-12-17T06:15:00.000Z",
      "nextDue": ["2026-12-18T23:00:00.000Z"]}

FIXTURES = {
    # The usual morning: last cron yesterday, one day to judge.
    "oneday": {"lastCron": "2026-12-17T06:15:00.000Z", "tasks": {
        "d0000000-0000-4000-8000-000000000001": dict(
            _D, text="Meditate", completed=False, isDue=True,
            dueYesterday=True, dueToday=True),
        "d0000000-0000-4000-8000-000000000002": dict(
            _D, text="Laundry (yesterday only)", completed=False, isDue=True,
            dueYesterday=True, dueToday=False),
        "d0000000-0000-4000-8000-000000000003": dict(
            _D, text="Floss", completed=True, isDue=True,
            dueYesterday=True, dueToday=True),
        "d0000000-0000-4000-8000-000000000004": dict(
            _D, text="Weekly review (today only)", completed=False, isDue=False,
            dueYesterday=False, dueToday=True),
    }},
    # Last cron four days ago: cron judges only yesterday, whatever isDue says.
    "gap": {"lastCron": "2026-12-14T06:15:00.000Z", "tasks": {
        "d0000000-0000-4000-8000-000000000011": dict(
            _D, text="Gym (Mondays)", completed=False, isDue=True,
            dueYesterday=False, dueToday=False),
        "d0000000-0000-4000-8000-000000000012": dict(
            _D, text="Review (Thursdays)", completed=False, isDue=False,
            dueYesterday=True, dueToday=False),
    }},
}

_lock = threading.Lock()
STATE = {}
LOG = []


def reset(name="oneday", **prefs):
    with _lock:
        fx = copy.deepcopy(FIXTURES[name])
        STATE.clear()
        STATE.update(
            user={"lastCron": fx["lastCron"], "needsCron": True,
                  "preferences": dict({"dayStart": 0, "timezoneOffset": -60,
                                       "timezoneOffsetAtLastCron": -60,
                                       "sleep": False}, **prefs),
                  "stats": {"hp": 50.0}},
            tasks=fx["tasks"], damage=[], credited=[], creates=[],
            cron_calls=0, cron_seen=0, cron_locked=False, cron_mode="ok",
            cron_delay=0.0, user_fail=False, user_full_fail=False, user_delay=0.0,
            user_ratelimit=0, user_fail_after_cron=False, auth_fail=False,
            auth_ratelimit=0, auth_delay=0.0, due_dates=[],
            score_delay=0.0, score_fail=set(), update_fail=set(), allow_create=False)
        for tid, task in STATE["tasks"].items():
            task["_id"] = task["id"] = tid
            task["userId"] = USER
        del LOG[:]


def team_task(task):
    return bool((task.get("group") or {}).get("id")) and task.get("userId") != USER


def _run_cron():
    user = STATE["user"]
    for task in STATE["tasks"].values():
        if task["type"] != "daily" or team_task(task):
            continue                                  # cron loads tasks by userId
        if not task["completed"] and task["dueYesterday"] and not user["preferences"]["sleep"]:
            STATE["damage"].append(task["text"])
            user["stats"]["hp"] -= 5.0
        task["completed"] = False
        task["isDue"] = task["dueToday"]
        task["updatedAt"] = AFTER_CRON
    user["lastCron"] = AFTER_CRON
    user["needsCron"] = False


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, headers=None):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _ok(self, data):
        self._send(200, {"success": True, "data": data})

    def _fail(self, code, error, message):
        self._send(code, {"success": False, "error": error, "message": message})

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _handle(self, method):
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        version = parts.path[5:7] if parts.path[:8] in ("/api/v3/", "/api/v4/") else None
        api = parts.path[7:] if version else None
        with _lock:
            LOG.append({"method": method, "path": api, "query": query, "version": version,
                        "tz_header": self.headers.get("x-user-timezoneoffset") is not None})
        if api is None:
            return self._fail(404, "NotFound", "not found")
        if method == "GET" and api == "/user" and query.get("userFields") == "_id" \
                and STATE["auth_ratelimit"]:
            # Habitica's limiter runs before its auth, keyed on x-api-user alone.
            with _lock:
                STATE["auth_ratelimit"] -= 1
            return self._send(429, {"success": False, "error": "TooManyRequests",
                                    "message": "slow down"}, {"Retry-After": "0.1"})
        if self.headers.get("x-api-user") != USER or self.headers.get("x-api-key") != TOKEN:
            if STATE["auth_delay"]:
                time.sleep(STATE["auth_delay"])
            return self._fail(401, "NotAuthorized", "There is no account that uses those credentials.")
        if method == "POST" and api == "/cron":
            with _lock:
                STATE["cron_seen"] += 1
            if STATE["cron_delay"]:
                time.sleep(STATE["cron_delay"])      # a slow cron, outside the lock
        if method == "GET" and api == "/user" and "userFields" not in query \
                and STATE["user_delay"]:
            time.sleep(STATE["user_delay"])          # a slow full GET /user
        if method == "POST" and len(api.split("/")) == 5 and "/score/" in api \
                and STATE["score_delay"]:
            time.sleep(STATE["score_delay"])         # a slow tick, outside the lock
        with _lock:
            return self._route(method, api, query, version)

    def _route(self, method, api, query, version):
        tasks, user = STATE["tasks"], STATE["user"]
        if method == "GET" and api == "/user":
            if STATE["user_fail"] or (STATE["user_full_fail"] and "userFields" not in query) \
                    or (STATE["user_fail_after_cron"] and not user["needsCron"]) \
                    or (STATE["auth_fail"] and query.get("userFields") == "_id"):
                return self._fail(503, "ServiceUnavailable", "maintenance")
            if STATE["user_ratelimit"] and "userFields" not in query:
                STATE["user_ratelimit"] -= 1
                return self._send(429, {"success": False, "error": "TooManyRequests",
                                        "message": "slow down"}, {"Retry-After": "0.1"})
            if "userFields" in query:
                data = {"_id": USER, "preferences": copy.deepcopy(user["preferences"])}
                for field in query["userFields"].split(","):
                    if field in user and field != "needsCron":
                        data[field] = copy.deepcopy(user[field])
                return self._ok(data)
            full = dict(copy.deepcopy(user), _id=USER)
            if version == "v3":
                full["inbox"] = {"messages": {"m1": {"text": "a private message"}}}
            return self._ok(full)
        if method == "POST" and api == "/cron":
            STATE["cron_calls"] += 1
            mode = STATE["cron_mode"]
            if mode in ("ratelimit", "ratelimit_always"):
                if mode == "ratelimit":
                    STATE["cron_mode"] = "ok"
                return self._send(429, {"success": False, "error": "TooManyRequests",
                                        "message": "slow down"}, {"Retry-After": "0.1"})
            if STATE["cron_locked"] or mode == "fail":
                return self._fail(500, "InternalServerError", "An unexpected error occurred.")
            if mode == "concurrent":                  # another client's cron won the race
                if user["needsCron"]:
                    _run_cron()
                return self._fail(500, "InternalServerError", "An unexpected error occurred.")
            if user["needsCron"]:
                _run_cron()
            else:
                STATE["cron_locked"] = True           # a no-op cron keeps the lock (5 min)
            return self._ok({})
        if method == "GET" and api == "/tasks/user":
            kind = query.get("type", "")
            if kind == "dailys":
                due = query.get("dueDate")
                if due is not None:
                    STATE["due_dates"].append(due)
                out = []
                for task in tasks.values():
                    if task["type"] == "daily":
                        task = copy.deepcopy(task)
                        if due is not None:
                            task["isDue"] = task["dueYesterday"]
                            task["nextDue"] = ["2026-12-17T23:00:00.000Z"]
                        out.append(task)
                return self._ok(out)
            return self._ok([copy.deepcopy(t) for t in tasks.values()
                             if t["type"] == "todo"
                             and t.get("completed", False) == (kind == "completedTodos")])
        if method == "POST" and api == "/tasks/user":
            body = self._body()
            STATE["creates"].append(body)
            if not STATE["allow_create"]:
                return self._fail(500, "InternalServerError", "TEST: no task may be created here")
            tid = "c0000000-0000-4000-8000-%012d" % len(STATE["creates"])
            # Habitica: startDate = the user's local midnight today; isDue now.
            tasks[tid] = dict(_D, **body, _id=tid, id=tid, userId=USER, completed=False,
                              isDue=True, dueYesterday=False, dueToday=True,
                              startDate="2026-12-17T23:00:00.000Z",
                              createdAt=NOW, updatedAt=NOW)
            return self._send(201, {"success": True, "data": copy.deepcopy(tasks[tid])})
        seg = api.strip("/").split("/")
        if len(seg) >= 2 and seg[0] == "tasks" and seg[1] in tasks:
            task = tasks[seg[1]]
            if method == "PUT" and len(seg) == 2:
                if team_task(task):
                    return self._fail(401, "NotAuthorized", "onlyGroupLeaderCanEditTasks")
                if seg[1] in STATE["update_fail"]:
                    return self._fail(500, "InternalServerError", "TEST: this update fails")
                body = self._body()
                for key in ("text", "notes", "priority"):
                    if key in body:
                        task[key] = body[key]
                task["isDue"] = task["dueToday"]            # setNextDue(task, user): now
                task["updatedAt"] = "2026-12-18T08:30:00.000Z"
                return self._ok(copy.deepcopy(task))
            if method == "POST" and len(seg) == 4 and seg[2] == "score":
                if seg[1] in STATE["score_fail"]:
                    return self._fail(400, "BadRequest", "TEST: this score fails")
                up = seg[3] == "up"
                if task["completed"] == up:
                    return self._fail(401, "NotAuthorized", "sessionOutdated")
                task["completed"] = up
                task["isDue"] = task["dueToday"]
                task["updatedAt"] = "2026-12-18T08:31:00.000Z"
                if up:
                    STATE["credited"].append(
                        (task["text"], "yesterday" if user["needsCron"] else "today"))
                return self._ok({"delta": 1})
        return self._fail(404, "NotFound", api)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")


class _Server(ThreadingHTTPServer):
    """Its request threads are named apart from Radicale's built-in server's
    ("Thread-N (process_request_thread)"), which Start My Day counts."""

    def process_request(self, request, client_address):
        threading.Thread(target=self.process_request_thread, args=(request, client_address),
                         name="fake-habitica-request", daemon=True).start()


def serve(port=0):
    reset()
    server = _Server(("127.0.0.1", port), _Handler)
    # A short poll: shutdown() waits for it, once per test.
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    return server
