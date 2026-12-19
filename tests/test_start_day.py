"""End to end: Radicale + the QuestSync plugins, in process, against the fake
Habitica (fake_habitica.py) on loopback, with the tests' clock fixed at
fake_habitica.NOW. Covers the Start My Day item and the failure modes an
adversarial review found in a naive version: a multi-day gap, unticking a
yesterday-only Daily, a tick uploaded after the item, and a Habitica outage."""
import base64
import io
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from radicale import Application, config

import fake_habitica as fh
from questsync import access, credstore, newday, radicale_auth, radicale_storage

USER, TOKEN = fh.USER, fh.TOKEN
DAILYS = "/%s/dailys/" % USER
TODOS = "/%s/todos/" % USER
NOW = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
VSTEM = "questsync.newday.20261217T061500Z.20261218"
VHREF = VSTEM + ".ics"
DELAY = 0.3


def daily(n):
    return "d0000000-0000-4000-8000-%012d.ics" % n


MEDITATE, LAUNDRY, FLOSS, WEEKLY = daily(1), daily(2), daily(3), daily(4)
GYM, REVIEW = daily(11), daily(12)


@pytest.fixture
def dav(monkeypatch, request):
    users = getattr(request, "param", USER)
    server = fh.serve(0)
    base = "http://127.0.0.1:%d/api/v3" % server.server_address[1]
    monkeypatch.setenv("HABITICA_BASE_URL", base)
    monkeypatch.setenv("QUESTSYNC_CACHE_TTL", "0")
    monkeypatch.setenv("QUESTSYNC_START_DAY_DELAY", str(DELAY))
    if users is None:
        monkeypatch.delenv("QUESTSYNC_START_DAY_USERS", raising=False)
    else:
        monkeypatch.setenv("QUESTSYNC_START_DAY_USERS", users)
    monkeypatch.setattr(radicale_auth, "_BASE", base)
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: NOW)
    radicale_auth._cache.clear()
    radicale_auth._ok.clear()
    credstore._reset_day_state()
    conf = config.load()
    conf.update({"auth": {"type": "questsync.radicale_auth"},
                 "storage": {"type": "questsync.radicale_storage"},
                 "rights": {"type": "owner_only"}, "web": {"type": "none"}},
                "test", privileged=True)
    app = Application(conf)

    def call(method, path, body="", body_stream=None, **headers):
        raw = body.encode()
        env = {"REQUEST_METHOD": method, "PATH_INFO": path, "SCRIPT_NAME": "",
               "QUERY_STRING": "", "SERVER_NAME": "localhost", "SERVER_PORT": "5232",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "127.0.0.1",
               "wsgi.url_scheme": "http", "wsgi.input": body_stream or io.BytesIO(raw),
               "wsgi.errors": sys.stderr, "CONTENT_LENGTH": str(len(raw)),
               "HTTP_AUTHORIZATION": "Basic " + base64.b64encode(
                   ("%s:%s" % (USER, TOKEN)).encode()).decode()}
        for key, value in headers.items():
            key = key.upper()
            env[key if key == "CONTENT_TYPE" else "HTTP_" + key] = value
        out = {}
        chunks = app(env, lambda status, hdrs, *a: out.update(
            status=int(status.split()[0]), headers=dict(hdrs)))
        return out["status"], out["headers"], b"".join(chunks).decode()

    call.storage = app._storage
    yield call
    settle(call)
    server.shutdown()


# --- helpers -----------------------------------------------------------------

def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def settle(dav):
    """Wait until no day start is armed or running."""
    st = dav.storage
    busy = (newday.ARMED, newday.FIRING)
    assert wait_for(lambda: not any(r.status in busy for r in list(st._days.values())))


def listing(dav, coll=DAILYS):
    st, _, body = dav("PROPFIND", coll,
                      '<propfind xmlns="DAV:"><prop><getetag/></prop></propfind>',
                      DEPTH="1", CONTENT_TYPE="application/xml")
    assert st == 207
    return {r.find("{DAV:}href").text.rsplit("/", 1)[1]: r.find(".//{DAV:}getetag").text
            for r in ET.fromstring(body).findall("{DAV:}response")
            if r.find("{DAV:}href").text.endswith(".ics")}


def get(dav, href, coll=DAILYS):
    st, _, body = dav("GET", coll + href)
    assert st == 200
    return body.replace("\r\n ", "")            # unfold


def vtodo(uid, summary, status, extra=""):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VTODO\r\n"
            "UID:%s\r\nDTSTAMP:20261218T080000Z\r\nSUMMARY:%s\r\nSTATUS:%s\r\n%s"
            "END:VTODO\r\nEND:VCALENDAR\r\n" % (uid, summary, status, extra))


def put(dav, href, status, etag=None, coll=DAILYS, uid=None, summary=None, extra=""):
    headers = {"CONTENT_TYPE": "text/calendar"}
    if etag:
        headers["IF_MATCH"] = etag
    if summary is None:                 # a real task keeps its title (a PUT renames)
        summary = fh.STATE["tasks"].get(href[:-4], {}).get("text", "x")
    return dav("PUT", coll + href, vtodo(uid or href[:-4], summary, status, extra),
               **headers)


def notes(dav, href):
    """The item's text, unfolded and unescaped, for checking its notes."""
    body = get(dav, href).replace("\r\n ", "")
    return body.replace("\\,", ",").replace("\\;", ";").replace("\\n", "\n")


def complete_item(dav, etag=None):
    st, headers, _ = put(dav, VHREF, "COMPLETED", etag or listing(dav)[VHREF],
                         summary="Start My Day")
    assert st in (201, 204)
    return headers.get("ETag")


def writes():
    return [(e["method"], e["path"]) for e in fh.LOG if e["method"] != "GET"]


def assert_never_sent_timezone():
    assert not any(e["tz_header"] for e in fh.LOG)


# --- the happy path ------------------------------------------------------------

def test_pending_day_lists_yesterdays_dailies_and_the_item(dav):
    items = listing(dav)
    assert set(items) == {VHREF, MEDITATE, LAUNDRY, FLOSS}   # not "today only"
    body = get(dav, VHREF)
    for line in ("UID:" + VSTEM, "SUMMARY:Start My Day", "DUE;VALUE=DATE:20261218",
                 "X-QUESTSYNC-VIRTUAL:start-day", "STATUS:NEEDS-ACTION", "PRIORITY:1"):
        assert line in body
    assert "Thursday 17 December" in body
    assert fh.STATE["due_dates"] and set(fh.STATE["due_dates"]) == {"2026-12-17T08:00:00.000Z"}
    # Listing uses the cheap projection only; needsCron is asked when starting.
    assert {e["query"].get("userFields") for e in fh.LOG
            if e["path"] == "/user"} <= {"_id", "lastCron"}
    assert writes() == []
    assert_never_sent_timezone()


def test_completing_the_item_starts_the_day_once(dav):
    etag = listing(dav)[VHREF]
    new_etag = complete_item(dav, etag)
    assert new_etag and new_etag != etag
    assert fh.STATE["cron_calls"] == 0                          # the quiet period
    assert "STATUS:COMPLETED" in get(dav, VHREF)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert writes() == [("POST", "/cron")]
    # Habitica's own needsCron was checked right before, on v4 (no inbox).
    calls = [(e["method"], e["path"], e["query"].get("userFields"), e["version"])
             for e in fh.LOG]
    # A start's calls all go to v4, a rate-limit bucket syncing never uses.
    i = calls.index(("POST", "/cron", None, "v4"))
    assert calls[i - 1] == ("GET", "/user", None, "v4")
    assert calls[i + 1] == ("GET", "/user", "lastCron", "v4")   # did lastCron move?
    assert ("GET", "/user", None, "v3") not in calls            # never the inbox
    items = listing(dav)
    assert VHREF not in items and WEEKLY in items               # today's list now
    assert fh.STATE["damage"] == ["Meditate", "Laundry (yesterday only)"]
    assert_never_sent_timezone()


def test_ticks_before_the_item_count_for_yesterday(dav):
    items = listing(dav)
    assert put(dav, MEDITATE, "COMPLETED", items[MEDITATE])[0] in (201, 204)
    assert put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])[0] in (201, 204)
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert fh.STATE["damage"] == []
    assert fh.STATE["credited"] == [("Meditate", "yesterday"),
                                    ("Laundry (yesterday only)", "yesterday")]


# --- ordering: ticks after the item still count for yesterday -------------------

def test_a_tick_uploaded_after_the_item_still_counts_for_yesterday(dav):
    items = listing(dav)
    complete_item(dav, items[VHREF])
    assert put(dav, MEDITATE, "COMPLETED", items[MEDITATE])[0] in (201, 204)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert ("Meditate", "yesterday") in fh.STATE["credited"]
    assert fh.STATE["damage"] == ["Laundry (yesterday only)"]


def test_each_daily_write_pushes_the_start_back(dav):
    items = listing(dav)
    complete_item(dav, items[VHREF])
    time.sleep(DELAY * 0.6)
    put(dav, MEDITATE, "COMPLETED", items[MEDITATE])
    time.sleep(DELAY * 0.6)
    assert fh.STATE["cron_calls"] == 0          # 1.2 x DELAY after arming
    put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])
    time.sleep(DELAY * 0.6)
    assert fh.STATE["cron_calls"] == 0
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert fh.STATE["damage"] == []


def test_bulk_completion_in_any_order(dav):
    items = listing(dav)
    complete_item(dav, items[VHREF])            # the item first, then the Dailies
    for href in (LAUNDRY, MEDITATE):
        put(dav, href, "COMPLETED", items[href])
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert fh.STATE["damage"] == []


# --- the item itself -------------------------------------------------------------

def test_unticking_the_item_cancels_the_start(dav):
    etag = complete_item(dav)
    st, _, _ = put(dav, VHREF, "NEEDS-ACTION", etag, summary="Start My Day")
    assert st in (201, 204)
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    assert "STATUS:NEEDS-ACTION" in get(dav, VHREF)


def test_edits_and_deletes_of_the_item_change_nothing(dav):
    etag = listing(dav)[VHREF]
    st, headers, _ = put(dav, VHREF, "NEEDS-ACTION", etag, summary="renamed")
    assert st in (201, 204) and headers["ETag"] == etag       # canonical rendering
    assert dav("DELETE", DAILYS + VHREF, IF_MATCH=etag)[0] in (200, 204)
    time.sleep(DELAY * 2)
    assert writes() == [] and fh.STATE["cron_calls"] == 0
    assert listing(dav)[VHREF] == etag


def test_deleting_a_completed_item_does_not_cancel_the_start(dav):
    # e.g. a client's "clear completed" right after ticking it
    complete_item(dav)
    assert dav("DELETE", DAILYS + VHREF)[0] in (200, 204)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_completing_twice_starts_the_day_once(dav):
    etag = complete_item(dav)
    put(dav, VHREF, "COMPLETED", etag, summary="Start My Day")
    settle(dav)
    assert fh.STATE["cron_calls"] == 1


def test_concurrent_completions_start_the_day_once(dav):
    etag = listing(dav)[VHREF]
    threads = [threading.Thread(target=put, args=(dav, VHREF, "COMPLETED"),
                                kwargs={"summary": "Start My Day"}) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert etag
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    time.sleep(DELAY * 2)
    assert fh.STATE["cron_calls"] == 1


def test_stale_and_copied_items_never_reach_habitica(dav):
    listing(dav)
    stale = "questsync.newday.20261216T061500Z.20261217.ics"
    assert put(dav, stale, "COMPLETED")[0] in (201, 204)                  # replay
    assert put(dav, "copy-1.ics", "COMPLETED", uid="copy-1",
               extra="X-QUESTSYNC-VIRTUAL:start-day\r\n")[0] in (201, 204)  # marker
    assert put(dav, "copy-2.ics", "COMPLETED", coll=TODOS, uid=VSTEM)[0] in (201, 204)
    # Same UID next to the live item: Radicale refuses it (409), also fine.
    assert put(dav, "copy-3.ics", "COMPLETED", uid=VSTEM)[0] in (201, 204, 409)
    time.sleep(DELAY * 3)
    assert fh.STATE["creates"] == [] and writes() == []
    assert fh.STATE["cron_calls"] == 0


def test_an_internal_error_never_fails_the_items_put(dav, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(dav.storage, "day_arm", boom)
    assert put(dav, VHREF, "COMPLETED", summary="Start My Day")[0] in (201, 204)
    assert fh.STATE["cron_calls"] == 0


# --- the adversarial review's scenarios -----------------------------------------

def test_untick_keeps_a_yesterday_only_daily_listed(dav):
    items = listing(dav)
    put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])
    items = listing(dav)
    put(dav, LAUNDRY, "NEEDS-ACTION", items[LAUNDRY])
    items = listing(dav)
    assert LAUNDRY in items                       # still there, can be re-ticked
    put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])
    complete_item(dav)
    settle(dav)
    assert "Laundry (yesterday only)" not in fh.STATE["damage"]


def test_a_gap_of_days_lists_the_day_cron_will_judge(dav):
    fh.reset("gap")
    items = listing(dav)
    vhref = "questsync.newday.20261214T061500Z.20261218.ics"
    assert set(items) == {vhref, REVIEW}          # Thursday's, not Monday's
    assert "Thursday 17 December" in get(dav, vhref)
    put(dav, REVIEW, "COMPLETED", items[REVIEW])
    st, _, _ = put(dav, vhref, "COMPLETED", listing(dav)[vhref])
    assert st in (201, 204)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert fh.STATE["damage"] == []


def test_an_outage_keeps_the_item_and_a_failed_start_is_reported(dav):
    listing(dav)
    fh.STATE["user_fail"] = True                  # GET /user down, both forms
    assert VHREF in listing(dav)                  # last state read, not "started"
    complete_item(dav)
    settle(dav)
    assert fh.STATE["cron_calls"] == 0            # no fresh state: no cron
    body = get(dav, VHREF)
    assert "STATUS:NEEDS-ACTION" in body and "didn't go through" in body
    fh.STATE["user_fail"] = False                 # Habitica is back: retry
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert VHREF not in listing(dav)


# --- Habitica's answers when starting the day -----------------------------------

def test_a_cron_error_is_reported_and_never_retried(dav):
    fh.STATE["cron_mode"] = "fail"
    complete_item(dav)
    settle(dav)
    assert fh.STATE["cron_calls"] == 1
    body = get(dav, VHREF)
    assert "STATUS:NEEDS-ACTION" in body and "didn't go through" in body


def test_a_concurrent_cron_counts_as_started(dav):
    fh.STATE["cron_mode"] = "concurrent"          # the app won the race: bare 500
    complete_item(dav)
    settle(dav)
    assert fh.STATE["cron_calls"] == 1
    assert VHREF not in listing(dav)


def test_a_day_started_elsewhere_is_not_started_again(dav):
    complete_item(dav)
    with fh._lock:
        fh._run_cron()                            # the Habitica app, meanwhile
    settle(dav)
    assert fh.STATE["cron_calls"] == 0
    assert VHREF not in listing(dav)


def test_when_habitica_disagrees_the_item_is_hidden(dav):
    fh.STATE["user"]["needsCron"] = False         # our day maths says pending
    complete_item(dav)
    settle(dav)
    assert fh.STATE["cron_calls"] == 0            # a no-op cron would lock it
    assert VHREF not in listing(dav)


def test_a_rate_limited_cron_is_retried(dav):
    fh.STATE["cron_mode"] = "ratelimit"           # refused before the handler
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 2)
    settle(dav)
    assert VHREF not in listing(dav)
    # It went back to waiting and checked everything again before retrying.
    full = [i for i, e in enumerate(fh.LOG) if e["path"] == "/user" and not e["query"]]
    crons = [i for i, e in enumerate(fh.LOG) if e["path"] == "/cron"]
    assert len(full) == 2 and full[0] < crons[0] < full[1] < crons[1]


def test_a_rate_limited_needscron_read_waits_and_retries(dav):
    fh.STATE["user_ratelimit"] = 1
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert VHREF not in listing(dav)


def test_a_start_that_stays_rate_limited_gives_up_with_a_note(dav):
    fh.STATE["cron_mode"] = "ratelimit_always"
    complete_item(dav)
    assert wait_for(lambda: dav.storage._days[USER].status == newday.FAILED, timeout=10)
    assert fh.STATE["cron_calls"] == 1 + radicale_storage._MAX_WAITS
    assert "Starting the day didn't go through" in get(dav, VHREF)
    assert fh.STATE["user"]["needsCron"]


def test_untick_while_rate_limited_cancels(dav):
    fh.STATE["cron_mode"] = "ratelimit_always"
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.ARMED)   # back to waiting
    st, _, _ = put(dav, VHREF, "NEEDS-ACTION", summary="Start My Day")
    assert st in (201, 204)
    fh.STATE["cron_mode"] = "ok"
    time.sleep(1.5)
    assert fh.STATE["cron_calls"] == 1 and fh.STATE["user"]["needsCron"]
    assert "STATUS:NEEDS-ACTION" in get(dav, VHREF)


def test_a_cron_that_answered_counts_as_started_without_the_check(dav):
    fh.STATE["user_fail_after_cron"] = True        # Habitica unreadable after cron
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert dav.storage._days[USER].status is None   # no "didn't go through"
    assert VHREF not in listing(dav)                # the started day doesn't come back


def test_resting_in_the_inn_says_so(dav):
    fh.STATE["user"]["preferences"]["sleep"] = True
    assert "resting in the Inn" in get(dav, VHREF)


# --- the opt-in ------------------------------------------------------------------

@pytest.mark.parametrize("dav", [None, "", "someone-else"], indirect=True)
def test_users_not_opted_in_see_nothing_and_cost_nothing(dav):
    items = listing(dav)
    assert VHREF not in items and WEEKLY not in items      # stored isDue, as before
    assert {e["query"].get("userFields") for e in fh.LOG if e["path"] == "/user"} == {"_id"}
    assert fh.STATE["due_dates"] == []
    assert put(dav, VHREF, "COMPLETED")[0] in (201, 204)   # stale for them: no-op
    time.sleep(DELAY * 2)
    assert writes() == [] and fh.STATE["creates"] == []


@pytest.mark.parametrize("dav", ["*"], indirect=True)
def test_star_opts_in_every_user(dav):
    assert VHREF in listing(dav)



# --- writes that are slow, fail or never apply ----------------------------------

def test_a_slow_daily_write_holds_the_start(dav):
    items = listing(dav)
    fh.STATE["score_delay"] = DELAY * 4             # longer than the quiet period
    complete_item(dav, items[VHREF])
    tick = threading.Thread(target=put, args=(dav, MEDITATE, "COMPLETED", items[MEDITATE]))
    tick.start()
    time.sleep(DELAY * 2.5)                         # past the item's own deadline
    assert fh.STATE["cron_calls"] == 0              # the write is still running
    tick.join()
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert ("Meditate", "yesterday") in fh.STATE["credited"]
    assert "Meditate" not in fh.STATE["damage"]


def test_a_failed_daily_write_disarms_the_start(dav):
    items = listing(dav)
    complete_item(dav, items[VHREF])
    fh.STATE["score_fail"] = {LAUNDRY[:-4]}
    assert put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])[0] >= 500
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    body = get(dav, VHREF)
    assert "STATUS:NEEDS-ACTION" in body and "didn't reach Habitica" in body
    fh.STATE["score_fail"] = set()                  # the client syncs again
    assert put(dav, LAUNDRY, "COMPLETED", listing(dav)[LAUNDRY])[0] in (201, 204)
    complete_item(dav)                              # the user ticks it again
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert fh.STATE["damage"] == ["Meditate"]


def test_a_failed_daily_write_before_the_tick_refuses_it_once(dav):
    items = listing(dav)
    fh.STATE["score_fail"] = {LAUNDRY[:-4]}
    assert put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])[0] >= 500
    st, headers, _ = put(dav, VHREF, "COMPLETED", items[VHREF], summary="Start My Day")
    assert st in (201, 204)
    assert headers["ETag"] != listing(dav)[VHREF]   # its own bytes: it will refetch
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    assert "didn't reach Habitica" in get(dav, VHREF)
    complete_item(dav)                              # seen the note: tick again
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_refused_precondition_counts_as_a_failed_write(dav):
    items = listing(dav)
    assert put(dav, MEDITATE, "COMPLETED", '"stale-etag"')[0] == 412
    complete_item(dav, items[VHREF])
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    assert "didn't reach Habitica" in get(dav, VHREF)


def test_a_write_to_a_daily_that_isnt_listed_does_not_cancel(dav):
    items = listing(dav)
    complete_item(dav, items[VHREF])
    assert dav("DELETE", DAILYS + "no-such-daily.ics")[0] == 404
    assert put(dav, WEEKLY, "COMPLETED", '"stale-etag"')[0] == 412   # not due yesterday
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


# --- timing ------------------------------------------------------------------------

def test_no_start_right_before_the_next_day(dav, monkeypatch):
    late = datetime(2026, 12, 18, 22, 59, 30, tzinfo=timezone.utc)   # 23:59:30 local
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: late)
    complete_item(dav)
    settle(dav)
    assert fh.STATE["cron_calls"] == 0              # cron would judge Dec 18 instead
    body = notes(dav, VHREF)
    assert "STATUS:NEEDS-ACTION" in body and "changes over, at 00:00 in the time zone Habitica has for you (UTC+01:00)" in body
    # The note stays with the pending day after the boundary; a tick then starts it.
    after = datetime(2026, 12, 18, 23, 0, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: after)
    stem2 = "questsync.newday.20261217T061500Z.20261219"
    assert "changes over, at 00:00 in the time zone Habitica has for you (UTC+01:00)" in notes(dav, stem2 + ".ics")
    st, _, _ = put(dav, stem2 + ".ics", "COMPLETED", summary="Start My Day")
    assert st in (201, 204)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_an_untick_after_post_cron_is_too_late(dav):
    fh.STATE["cron_delay"] = 1.0
    etag = complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_seen"] == 1)  # POST /cron is on its way
    firing = listing(dav)[VHREF]
    assert firing != etag and "Starting your new day in Habitica now" in get(dav, VHREF)
    assert put(dav, VHREF, "NEEDS-ACTION", etag, summary="Start My Day")[0] == 412
    st, headers, _ = put(dav, VHREF, "NEEDS-ACTION", summary="Start My Day")
    assert st in (201, 204)
    assert headers["ETag"] not in (etag, firing)   # not carried out: its own bytes
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert VHREF not in listing(dav)


def test_an_untick_while_starting_but_before_post_cron_cancels(dav):
    fh.STATE["user_delay"] = 1.0                    # the needsCron read is slow
    complete_item(dav)
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    st, headers, _ = put(dav, VHREF, "NEEDS-ACTION", summary="Start My Day")
    assert st in (201, 204)
    settle(dav)
    assert fh.STATE["cron_seen"] == 0 and fh.STATE["user"]["needsCron"]
    assert "STATUS:NEEDS-ACTION" in get(dav, VHREF)
    assert rec.token is None


def test_an_untick_while_starting_survives_a_rearm(dav):
    fh.STATE["user_delay"] = 1.0
    items = listing(dav)
    complete_item(dav, items[VHREF])
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    put(dav, VHREF, "NEEDS-ACTION", summary="Start My Day")     # untick, then
    put(dav, MEDITATE, "COMPLETED", items[MEDITATE])            # one more tick
    settle(dav)
    time.sleep(DELAY * 2)
    assert fh.STATE["cron_seen"] == 0 and rec.token is None
    assert "STATUS:NEEDS-ACTION" in get(dav, VHREF)


def test_toggling_keeps_at_most_one_timer(dav):
    etag = listing(dav)[VHREF]
    for _ in range(100):
        put(dav, VHREF, "COMPLETED", summary="Start My Day")
        put(dav, VHREF, "NEEDS-ACTION", summary="Start My Day")
    time.sleep(0.1)
    timers = [t for t in threading.enumerate() if isinstance(t, threading.Timer)]
    assert len(timers) <= 1
    assert listing(dav)[VHREF] == etag and fh.STATE["cron_calls"] == 0


def test_after_a_start_an_outage_does_not_bring_the_day_back(dav):
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    fh.STATE["user_fail"] = True
    assert VHREF not in listing(dav)


# --- new Dailies ---------------------------------------------------------------------

def test_a_daily_created_while_pending_stays_listed(dav):
    fh.STATE["allow_create"] = True
    st, _, _ = put(dav, "new-daily.ics", "NEEDS-ACTION", summary="Stretch")
    assert st == 201
    items = listing(dav)
    assert "new-daily.ics" in items and VHREF in items
    assert "SUMMARY:Stretch" in get(dav, "new-daily.ics")


@pytest.mark.parametrize("prefs, last_cron", [
    ({"timezoneOffset": 1065553200, "timezoneOffsetAtLastCron": 600}, None),
    ({"timezoneOffset": 300, "timezoneOffsetAtLastCron": 300}, "0001-01-01T00:00:00.000Z"),
])
def test_odd_stored_values_never_break_the_list(dav, prefs, last_cron):
    fh.STATE["user"]["preferences"].update(prefs)
    if last_cron:
        fh.STATE["user"]["lastCron"] = last_cron
    items = listing(dav)
    assert VHREF not in items and MEDITATE in items
    assert dav("GET", DAILYS + MEDITATE)[0] == 200


def test_only_the_users_own_daily_writes_count(dav):
    st = dav.storage
    own = "/%s/dailys/%s" % (USER, MEDITATE)
    assert st._daily_write(USER, own, "PUT") == USER
    assert st._daily_write(USER, own, "DELETE") == USER
    assert st._daily_write("someone-else", own, "PUT") is None
    assert st._daily_write(USER, own, "MOVE") is None
    assert st._daily_write(USER, "/%s/dailys/%s" % (USER, VHREF), "PUT") is None
    assert st._daily_write(USER, "/%s/todos/x.ics" % USER, "PUT") is None
    assert st._daily_write(USER, DAILYS, "PUT") is None


@pytest.mark.parametrize("raw, expected", [
    (None, 30.0), ("", 30.0), (" ", 30.0), ("inf", 30.0), ("nan", 30.0), ("-1", 30.0),
    ("4000", 30.0), ("30s", 30.0), ("0", 0.0), ("12.5", 12.5),
])
def test_start_day_delay_parsing(raw, expected):
    assert radicale_storage._delay_from_env(raw) == expected



# --- round 2: failures that move with the day, and ones that can't matter ----------

def test_a_failed_write_after_the_boundary_is_noted_on_the_new_item(dav, monkeypatch):
    items = listing(dav)
    complete_item(dav, items[VHREF])                # ticked on Dec 18 (local)
    after = datetime(2026, 12, 18, 23, 0, 30, tzinfo=timezone.utc)   # Dec 19, 00:00:30
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: after)
    stem2 = "questsync.newday.20261217T061500Z.20261219"
    fh.STATE["score_fail"] = {LAUNDRY[:-4]}
    assert put(dav, LAUNDRY, "COMPLETED", listing(dav)[LAUNDRY])[0] >= 500
    body = get(dav, stem2 + ".ics")
    assert "STATUS:NEEDS-ACTION" in body
    assert "A change to \u201cLaundry (yesterday only)\u201d didn't reach" in body
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    assert dav.storage._days[USER].token is None


def test_a_failed_write_while_idle_refuses_the_next_days_item_too(dav, monkeypatch):
    fh.STATE["score_fail"] = {LAUNDRY[:-4]}
    assert put(dav, LAUNDRY, "COMPLETED", listing(dav)[LAUNDRY])[0] >= 500
    after = datetime(2026, 12, 18, 23, 0, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: after)
    stem2 = "questsync.newday.20261217T061500Z.20261219"
    put(dav, stem2 + ".ics", "COMPLETED", summary="Start My Day")
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    assert "didn't reach Habitica" in get(dav, stem2 + ".ics")


def test_a_team_boards_daily_that_cant_be_updated_does_not_stop_the_start(dav):
    team = "t0000000-0000-4000-8000-000000000001"
    fh.STATE["tasks"][team] = dict(
        fh._D, _id=team, id=team, text="Team standup", completed=False, isDue=True,
        dueYesterday=True, dueToday=True, group={"id": "g0000000-0000-4000-8000-000000000001"})
    items = listing(dav)
    assert team + ".ics" in items
    complete_item(dav, items[VHREF])
    assert put(dav, team + ".ics", "COMPLETED", items[team + ".ics"])[0] >= 500
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert "Team standup" not in fh.STATE["damage"]     # the team's, not the user's


def test_a_failed_write_that_changes_no_tick_does_not_stop_the_start(dav):
    items = listing(dav)
    complete_item(dav, items[VHREF])
    fh.STATE["update_fail"] = {FLOSS[:-4]}           # Floss is ticked already
    st, _, _ = put(dav, FLOSS, "COMPLETED", items[FLOSS], summary="Floss (renamed)")
    assert st >= 500
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_tick_on_a_daily_added_today_waits_for_the_new_day(dav):
    fh.STATE["allow_create"] = True
    st, headers, _ = put(dav, "new-daily.ics", "COMPLETED", summary="Stretch")
    assert st == 201
    tid = [t for t in fh.STATE["tasks"] if t.startswith("c0")][0]
    assert not fh.STATE["tasks"][tid]["completed"]          # created, not scored
    assert headers["ETag"] != listing(dav)["new-daily.ics"]  # so the client refetches
    assert "STATUS:NEEDS-ACTION" in get(dav, "new-daily.ics")
    st, _, _ = put(dav, "new-daily.ics", "COMPLETED", summary="Stretch")
    assert st in (201, 204) and not fh.STATE["tasks"][tid]["completed"]
    assert "A Daily you add now counts from the new day" in get(dav, VHREF)


def test_a_daily_write_answers_the_etag_the_listing_has(dav):
    items = listing(dav)
    st, headers, _ = put(dav, MEDITATE, "NEEDS-ACTION", items[MEDITATE],
                         summary="Meditate (10 min)")
    assert st == 204 and headers["ETag"] == listing(dav)[MEDITATE]
    st, headers, _ = put(dav, MEDITATE, "COMPLETED", headers["ETag"],
                         summary="Meditate (10 min)")
    assert st == 204 and headers["ETag"] == listing(dav)[MEDITATE]



# --- round 2: the login check, and guards that need their own test -----------------

class _Policy:
    """A stand-in access policy: allow, fail (WardStone down) or stall."""
    def __init__(self):
        self.mode, self.calls = "allow", 0
        self.release = threading.Event()

    def check(self, user_id):
        self.calls += 1
        if self.mode == "fail":
            raise access.TransientAccessError("access endpoint down")
        if self.mode == "stall":
            self.release.wait(10)
        return self.mode != "deny"


@pytest.fixture
def expiring_login(monkeypatch):
    """Logins and access answers that expire after 0.2 s, so the next request
    checks them again."""
    policy = _Policy()
    monkeypatch.setattr(radicale_auth, "_POLICY", policy)
    monkeypatch.setattr(radicale_auth, "_TTL", 0.2)
    return policy


def auth_checks():
    return [e for e in fh.LOG if e["path"] == "/user" and e["query"].get("userFields") == "_id"]


def test_a_pending_starts_login_is_not_checked_again(dav, expiring_login):
    dav.storage.start_day_delay = 1.0
    items = listing(dav)
    complete_item(dav, items[VHREF])
    time.sleep(0.3)                                 # the cached login has expired
    expiring_login.mode = "fail"                    # checking it now would fail
    fh.STATE["auth_fail"] = True
    checks, calls = len(auth_checks()), expiring_login.calls
    st, _, _ = put(dav, MEDITATE, "COMPLETED", items[MEDITATE])
    assert st in (201, 204)
    assert len(auth_checks()) == checks and expiring_login.calls == calls
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)
    assert ("Meditate", "yesterday") in fh.STATE["credited"]
    assert not credstore.held(USER, TOKEN)          # released once the start ended


def test_a_held_login_is_checked_again_after_hold_max(dav, expiring_login, monkeypatch):
    monkeypatch.setattr(credstore, "HOLD_MAX", 0.2)
    dav.storage.start_day_delay = 1.0
    items = listing(dav)
    complete_item(dav, items[VHREF])
    time.sleep(0.3)                                 # past the hold
    expiring_login.mode = "fail"                    # access withdrawn meanwhile
    assert put(dav, MEDITATE, "COMPLETED", items[MEDITATE])[0] >= 500
    expiring_login.mode = "allow"
    settle(dav)
    assert fh.STATE["cron_calls"] == 0
    assert "A login with your User ID failed" in notes(dav, VHREF)


def test_a_login_check_that_fails_refuses_the_next_tick_once(dav, expiring_login):
    items = listing(dav)
    time.sleep(0.3)
    expiring_login.mode = "fail"                    # the Laundry tick fails at login
    assert put(dav, LAUNDRY, "COMPLETED", items[LAUNDRY])[0] >= 500
    expiring_login.mode = "allow"
    put(dav, VHREF, "COMPLETED", summary="Start My Day")
    rec = dav.storage._days[USER]
    assert rec.status == newday.FAILED and rec.reason == newday.LOGIN   # refused at once
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    body = notes(dav, VHREF)
    assert "STATUS:NEEDS-ACTION" in body and "A login with your User ID failed" in body
    put(dav, VHREF, "COMPLETED", summary="Start My Day")      # once seen: starts
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_login_check_in_flight_holds_the_start_and_a_failed_one_stops_it(
        dav, expiring_login):
    dav.storage.start_day_delay = 1.0
    items = listing(dav)
    logged_in_before()
    complete_item(dav, items[VHREF])
    expiring_login.mode = "stall"                   # another device's request,
    other = threading.Thread(target=stale_put, args=(dav,))  # its token since replaced
    other.start()
    time.sleep(1.6)                                 # past the delay
    assert fh.STATE["cron_calls"] == 0              # waits for the check
    assert dav.storage._days[USER].status == newday.ARMED
    expiring_login.mode = "allow"
    expiring_login.release.set()
    other.join()
    time.sleep(DELAY * 3)
    assert fh.STATE["cron_calls"] == 0
    assert "A login with your User ID failed" in notes(dav, VHREF)
    assert dav.storage._days[USER].token is None and not credstore.held(USER, TOKEN)
    assert needscron_reads() == []                  # the start never began


def needscron_reads():
    return [e for e in fh.LOG if e["path"] == "/user" and not e["query"]]


def basic(token):
    return "Basic " + base64.b64encode(("%s:%s" % (USER, token)).encode()).decode()


def stale_put(dav, token="an-old-token"):
    """A Daily tick from another device, with a token since replaced."""
    return dav("PUT", DAILYS + LAUNDRY,
               vtodo(LAUNDRY[:-4], "Laundry (yesterday only)", "COMPLETED"),
               CONTENT_TYPE="text/calendar", AUTHORIZATION=basic(token))


def logged_in_before(token="an-old-token"):
    """As if `token` had logged USER in earlier (before it was replaced)."""
    radicale_auth._ok.setdefault(USER, []).insert(0, radicale_auth._hash(token))


def test_a_login_check_that_fails_during_the_start_stops_it(dav, expiring_login):
    fh.STATE["user_delay"] = 1.0                    # the needsCron read is slow
    complete_item(dav)
    logged_in_before()
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    expiring_login.mode = "fail"
    assert stale_put(dav)[0] >= 500                 # fails at login, fast
    expiring_login.mode = "allow"
    settle(dav)
    assert fh.STATE["cron_calls"] == 0 and len(needscron_reads()) == 1
    assert "A login with your User ID failed" in notes(dav, VHREF)


def test_a_login_check_in_flight_during_the_start_sends_it_back(dav, expiring_login):
    fh.STATE["user_delay"] = 1.0
    complete_item(dav)
    logged_in_before()
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    expiring_login.mode = "stall"
    other = threading.Thread(target=stale_put, args=(dav,))
    other.start()
    assert wait_for(lambda: rec.status == newday.ARMED)   # sent back to waiting
    assert fh.STATE["cron_calls"] == 0
    expiring_login.mode = "allow"
    expiring_login.release.set()
    other.join()
    settle(dav)
    assert fh.STATE["cron_calls"] == 0
    assert "A login with your User ID failed" in notes(dav, VHREF)


@pytest.mark.parametrize("dav", ["*"], indirect=True)
def test_another_users_write_never_counts_as_this_users(dav):
    own = "/%s/dailys/%s" % (USER, MEDITATE)
    assert dav.storage._daily_write("someone-else", own, "PUT") is None
    assert dav.storage._daily_write(USER, own, "PUT") == USER


def test_a_write_during_the_needscron_read_sends_the_start_back_to_waiting(dav):
    fh.STATE["user_delay"] = 1.0                    # the v4 needsCron read is slow
    fh.STATE["score_delay"] = 1.5                   # and so is the tick
    items = listing(dav)
    complete_item(dav, items[VHREF])
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    put(dav, MEDITATE, "COMPLETED", items[MEDITATE])
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1, timeout=10)
    settle(dav)
    assert ("Meditate", "yesterday") in fh.STATE["credited"]
    assert "Meditate" not in fh.STATE["damage"]


def test_a_retry_after_a_rate_limit_checks_the_boundary_again(dav, monkeypatch):
    clock = {"now": datetime(2026, 12, 18, 22, 58, 50, tzinfo=timezone.utc)}  # 70 s left
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: clock["now"])
    fh.STATE["cron_mode"] = "ratelimit"
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)            # the 429
    clock["now"] = datetime(2026, 12, 18, 22, 59, 5, tzinfo=timezone.utc)  # 55 s left
    settle(dav)
    time.sleep(0.3)
    assert fh.STATE["cron_calls"] == 1 and fh.STATE["user"]["needsCron"]
    assert "changes over, at 00:00 in the time zone Habitica has for you (UTC+01:00)" in notes(dav, VHREF)


def test_a_slow_stale_day_read_does_not_overwrite_a_newer_one(dav, monkeypatch):
    st = dav.storage
    listing(dav)
    late = {"on": True}
    orig = fh._Handler._handle

    def handle(self, method):
        query = parse_qs(urlsplit(self.path).query)
        if late["on"] and method == "GET" and urlsplit(self.path).path.endswith("/user") \
                and query.get("userFields") == ["lastCron"]:
            late["on"] = False
            real, self.wfile = self.wfile, io.BytesIO()
            try:
                orig(self, method)                  # read now (before the cron) ...
                data = self.wfile.getvalue()
            finally:
                self.wfile = real
            time.sleep(0.6)                         # ... answered late
            real.write(data)
            return None
        return orig(self, method)
    monkeypatch.setattr(fh._Handler, "_handle", handle)

    def load():
        credstore.put(USER, TOKEN)
        st._day_state(USER)
    slow = threading.Thread(target=load)
    slow.start()
    time.sleep(0.2)
    with fh._lock:
        fh._run_cron()                              # the day starts elsewhere
    load()                                          # a fresh read, after the cron
    slow.join()
    assert st._days[USER].known["lastCron"] == fh.AFTER_CRON
    fh.STATE["user_fail"] = True
    st.invalidate(USER)
    assert VHREF not in listing(dav)


def test_a_retry_that_finds_the_next_day_begun_is_noted(dav, monkeypatch):
    clock = {"now": datetime(2026, 12, 18, 22, 58, 50, tzinfo=timezone.utc)}  # 70 s left
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: clock["now"])
    fh.STATE["cron_mode"] = "ratelimit"
    complete_item(dav)
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)            # the 429
    clock["now"] = datetime(2026, 12, 18, 23, 0, 3, tzinfo=timezone.utc)  # it's Dec 19
    settle(dav)
    time.sleep(0.3)
    assert fh.STATE["cron_calls"] == 1 and fh.STATE["user"]["needsCron"]
    stem2 = "questsync.newday.20261217T061500Z.20261219"
    body = notes(dav, stem2 + ".ics")
    assert "STATUS:NEEDS-ACTION" in body and "changes over, at 00:00 in the time zone Habitica has for you (UTC+01:00)" in body




# --- round 3: whose login check counts -----------------------------------------------

def test_a_strangers_wrong_password_doesnt_refuse_a_tick(dav, expiring_login):
    listing(dav)
    assert stale_put(dav, "never-a-token")[0] == 401     # anyone with the User ID
    complete_item(dav)
    assert dav.storage._days[USER].status == newday.ARMED
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_strangers_wrong_password_doesnt_stop_a_pending_start(dav):
    dav.storage.start_day_delay = 1.0
    items = listing(dav)
    complete_item(dav, items[VHREF])
    for _ in range(3):
        assert stale_put(dav, "never-a-token")[0] == 401
        time.sleep(0.2)
    entry = radicale_auth._cache[USER]                  # the user's login stays cached
    assert entry[0] == radicale_auth._hash(TOKEN) and entry[1]
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_replaced_token_counts_once(dav, expiring_login):
    listing(dav)
    logged_in_before()
    assert stale_put(dav)[0] == 401                     # the old device: noted
    complete_item(dav)
    assert dav.storage._days[USER].reason == newday.LOGIN
    assert stale_put(dav)[0] == 401                     # again: not its own any more
    complete_item(dav)                                  # the note was seen: starts
    assert dav.storage._days[USER].status == newday.ARMED
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_after_a_restart_a_login_check_that_errors_counts(dav, expiring_login):
    # Nothing has logged in since the process started: a check that couldn't be
    # completed may be the user's own change, so the next tick is refused once.
    expiring_login.mode = "fail"
    assert put(dav, LAUNDRY, "COMPLETED")[0] >= 500
    expiring_login.mode = "allow"
    complete_item(dav)
    assert dav.storage._days[USER].reason == newday.LOGIN


def test_after_a_restart_a_rejected_password_counts_for_nothing(dav, expiring_login):
    assert stale_put(dav, "never-a-token")[0] == 401
    complete_item(dav)
    assert dav.storage._days[USER].status == newday.ARMED
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_re_ticking_doesnt_extend_the_hold(dav, expiring_login, monkeypatch):
    monkeypatch.setattr(credstore, "HOLD_MAX", 0.5)
    dav.storage.start_day_delay = 5.0
    complete_item(dav)
    expiring_login.mode = "deny"                        # access withdrawn
    answers = []
    for _ in range(8):
        answers.append(put(dav, VHREF, "COMPLETED", summary="Start My Day")[0])
        time.sleep(0.15)
    assert answers[0] in (201, 204) and answers[-1] == 401   # the hold ran out
    expiring_login.mode = "allow"
    dav.storage.invalidate(USER)


def test_the_v4_base_is_derived_from_a_v3_base():
    from questsync.habitica import v4_base
    assert v4_base("https://habitica.com/api/v3") == "https://habitica.com/api/v4"
    assert v4_base("https://habitica.com/api/v3/") == "https://habitica.com/api/v4"
    assert v4_base("https://proxy.example/x/api/v3") == "https://proxy.example/x/api/v4"
    assert v4_base("https://proxy.example/habitica") is None


def test_a_strangers_rate_limited_check_counts_for_nothing(dav):
    # Habitica's limiter runs before its auth, keyed on the User ID alone, so
    # anyone can drain it: a rate-limited check of a never-valid token is noise.
    listing(dav)
    fh.STATE["auth_ratelimit"] = 10
    assert stale_put(dav, "never-a-token")[0] >= 500
    fh.STATE["auth_ratelimit"] = 0
    complete_item(dav)
    assert dav.storage._days[USER].status == newday.ARMED
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_malformed_password_counts_for_nothing(dav):
    listing(dav)
    st, _, _ = dav("PROPFIND", "/%s/" % USER, AUTHORIZATION="Basic " + base64.b64encode(
        ("%s:\u2713\u2713" % USER).encode("utf-8")).decode(), DEPTH="0")
    assert st in (401, 500)
    complete_item(dav)
    assert dav.storage._days[USER].status == newday.ARMED
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_habitica_down_at_login_answers_500_and_counts(dav, expiring_login, monkeypatch):
    import functools
    from questsync import habitica
    monkeypatch.setattr(radicale_auth, "HabiticaClient",           # no backoff
                        functools.partial(habitica.HabiticaClient, max_retries=0))
    listing(dav)
    time.sleep(0.3)                                     # the cached login expired
    fh.STATE["auth_fail"] = True                        # Habitica answers 503
    assert put(dav, LAUNDRY, "COMPLETED")[0] == 500     # not "wrong password"
    fh.STATE["auth_fail"] = False
    complete_item(dav)
    assert dav.storage._days[USER].reason == newday.LOGIN


def test_a_full_server_holds_the_start(dav, monkeypatch):
    class _Busy:
        name = "Thread-9 (process_request_thread)"
    real = threading.enumerate
    full = {"on": False}
    monkeypatch.setattr(radicale_storage.threading, "enumerate",
                        lambda: real() + [_Busy()] * (8 if full["on"] else 0))
    complete_item(dav)
    full["on"] = True                                   # every slot busy (8, the default)
    time.sleep(DELAY * 4)
    assert fh.STATE["cron_calls"] == 0 and needscron_reads() == []
    assert dav.storage._days[USER].status == newday.ARMED
    full["on"] = False
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    settle(dav)


def test_a_server_that_fills_during_the_start_sends_it_back(dav, monkeypatch):
    class _Busy:
        name = "Thread-9 (process_request_thread)"
    real = threading.enumerate
    full = {"on": False}
    monkeypatch.setattr(radicale_storage.threading, "enumerate",
                        lambda: real() + [_Busy()] * (8 if full["on"] else 0))
    fh.STATE["user_delay"] = 1.0                        # the needsCron read is slow
    complete_item(dav)
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    full["on"] = True
    assert wait_for(lambda: rec.status == newday.ARMED)  # the gate sent it back
    assert fh.STATE["cron_seen"] == 0
    full["on"] = False
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1, timeout=10)
    settle(dav)


def test_a_strangers_slow_check_doesnt_hold_the_start(dav, expiring_login):
    dav.storage.start_day_delay = 1.0
    listing(dav)
    complete_item(dav)
    expiring_login.mode = "stall"                       # its check hangs in the policy
    other = threading.Thread(target=stale_put, args=(dav, "never-a-token"))
    other.start()
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1, timeout=5)
    expiring_login.mode = "allow"
    expiring_login.release.set()
    other.join()
    settle(dav)


def test_a_base_url_without_api_v3_warns(monkeypatch, caplog):
    from radicale import config
    monkeypatch.setenv("HABITICA_BASE_URL", "https://proxy.example/habitica")
    monkeypatch.setenv("QUESTSYNC_START_DAY_USERS", "*")
    with caplog.at_level("WARNING"):
        radicale_storage.Storage(config.load())
    assert any("uses API v3" in r.getMessage() for r in caplog.records)


def test_a_flood_of_made_up_logins_doesnt_erase_a_users_login_trouble(
        dav, expiring_login, monkeypatch):
    monkeypatch.setattr(credstore, "_UNKNOWN_MAX", 5)
    listing(dav)                                        # the user's token passed
    time.sleep(0.3)
    expiring_login.mode = "fail"                        # the access check is down
    assert put(dav, LAUNDRY, "COMPLETED")[0] >= 500     # the user's change: noted
    for n in range(20):                                 # anyone's, during the outage
        auth = base64.b64encode(("u%032d:x" % n).encode()).decode()
        assert dav("PROPFIND", "/", AUTHORIZATION="Basic " + auth, DEPTH="0")[0] >= 500
    auth = base64.b64encode(("u" * 200 + ":x").encode()).decode()
    assert dav("PROPFIND", "/", AUTHORIZATION="Basic " + auth, DEPTH="0")[0] == 401
    assert len(credstore._trouble_unknown) == 5         # bounded
    credstore.trouble("u" * 200, datetime.now(timezone.utc), known=False)
    assert all(len(login) <= credstore.LOGIN_MAX for login in credstore._trouble_unknown)
    expiring_login.mode = "allow"
    complete_item(dav)
    assert dav.storage._days[USER].reason == newday.LOGIN


def test_a_strangers_slow_failure_doesnt_evict_a_fresh_login(dav, expiring_login, monkeypatch):
    listing(dav)
    time.sleep(0.3)                                     # the user's login expired
    fh.STATE["auth_delay"] = 1.0                        # a wrong token's 401 is slow
    other = threading.Thread(target=stale_put, args=(dav, "never-a-token"))
    other.start()                                       # read the expired entry
    time.sleep(0.2)
    monkeypatch.setattr(radicale_auth, "_TTL", 30.0)
    listing(dav)                                        # the user logs in again
    other.join()                                        # then the stranger's 401
    phash, ok, _ = radicale_auth._cache[USER]
    assert ok and phash == radicale_auth._hash(fh.TOKEN)


def test_known_users_trouble_is_never_evicted(monkeypatch):
    credstore._reset_day_state()
    monkeypatch.setattr(credstore, "_UNKNOWN_MAX", 2)
    t0 = datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)
    credstore.trouble("real-user", t0)
    credstore.trouble("fresh-user", t0, known=False)
    for n in range(5):
        credstore.trouble("made-up-%d" % n, t0, known=False)
    assert credstore.take_trouble("real-user", t0)
    assert not credstore.take_trouble("real-user", t0)   # once
    assert not credstore.take_trouble("fresh-user", t0)  # evicted by the flood
    assert credstore.take_trouble("made-up-4", t0)
    assert not credstore.take_trouble("made-up-3", t0 + timedelta(hours=1))  # too old
    credstore._reset_day_state()


class _SlowBody:
    """A request body that arrives once `go` is set (a slow upload, or a
    client waiting for a 100-continue the built-in server never sends)."""
    def __init__(self, raw, go):
        self._raw, self._go = raw, go

    def read(self, size=-1):
        self._go.wait(10)
        data, self._raw = self._raw, b""
        return data


def slow_tick(dav, go):
    body = vtodo(MEDITATE[:-4], "Meditate", "COMPLETED")
    thread = threading.Thread(target=dav, args=("PUT", DAILYS + MEDITATE, body), kwargs=dict(
        CONTENT_TYPE="text/calendar", body_stream=_SlowBody(body.encode(), go)))
    thread.start()
    return thread


@pytest.mark.parametrize("held", [True, False])
def test_a_daily_tick_whose_body_is_still_arriving_holds_the_start(dav, monkeypatch, held):
    complete_item(dav)
    if not held:
        monkeypatch.setattr(credstore, "HOLD_MAX", 0.0)    # its login is checked
    go = threading.Event()
    tick = slow_tick(dav, go)                           # logged in; no body yet
    time.sleep(DELAY * 4)
    assert fh.STATE["cron_calls"] == 0 and needscron_reads() == []
    assert dav.storage._days[USER].status == newday.ARMED
    go.set()
    tick.join()
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1)
    assert "Meditate" not in fh.STATE["damage"]
    assert ("Meditate", "yesterday") in fh.STATE["credited"]
    settle(dav)


def test_a_daily_tick_arriving_during_the_start_sends_it_back(dav):
    fh.STATE["user_delay"] = 1.0                        # the needsCron read is slow
    complete_item(dav)
    rec = dav.storage._days[USER]
    assert wait_for(lambda: rec.status == newday.FIRING)
    go = threading.Event()
    tick = slow_tick(dav, go)
    assert wait_for(lambda: rec.status == newday.ARMED)  # the gate sent it back
    assert fh.STATE["cron_seen"] == 0
    go.set()
    tick.join()
    assert wait_for(lambda: fh.STATE["cron_calls"] == 1, timeout=10)
    assert ("Meditate", "yesterday") in fh.STATE["credited"]
    settle(dav)


def test_a_request_that_never_reaches_storage_stops_counting():
    credstore._reset_day_state()
    done = threading.Event()

    def request():
        credstore.arrived(USER)                         # then it ends: a 403, an OPTIONS
        done.set()
    worker = threading.Thread(target=request)
    worker.start()
    worker.join()
    assert done.is_set() and not credstore.is_arriving(USER)
    credstore.arrived(USER)                             # this thread, still alive
    assert credstore.is_arriving(USER)
    credstore.reached_storage(None)                     # the principal lookup
    assert credstore.is_arriving(USER)
    credstore.reached_storage(None)                     # the method's own lock
    assert not credstore.is_arriving(USER)
    credstore._reset_day_state()


def test_a_login_longer_than_a_user_id_is_refused_unchecked(dav):
    auth = base64.b64encode(("u" * 65 + ":" + TOKEN).encode()).decode()
    assert dav("PROPFIND", "/", AUTHORIZATION="Basic " + auth, DEPTH="0")[0] == 401
    assert auth_checks() == []


def test_the_login_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(radicale_auth, "_CACHE_MAX", 3)
    radicale_auth._cache.clear()
    now = time.monotonic()
    with radicale_auth._lock:
        radicale_auth._store("real", ("d", True, now + 300), now)
        for n in range(10):                             # made-up logins, failing
            radicale_auth._store("x%d" % n, ("d", False, now + 5), now)
        radicale_auth._store("real2", ("d", True, now + 300), now)
    assert len(radicale_auth._cache) <= 3
    assert radicale_auth._cache["real"][1] and radicale_auth._cache["real2"][1]
    with radicale_auth._lock:
        radicale_auth._store("real3", ("d", True, now + 300), now)   # full of real users
        radicale_auth._store("x99", ("d", False, now + 5), now)
    assert "x99" not in radicale_auth._cache and len(radicale_auth._cache) == 3
    radicale_auth._cache.clear()


def test_the_access_cache_is_bounded(monkeypatch):
    policy = access.HttpPolicy("http://127.0.0.1:9/")
    monkeypatch.setattr(policy, "CACHE_MAX", 3)
    answers = {"real": True}
    monkeypatch.setattr(policy, "_query", lambda user_id: answers.get(user_id, False))
    assert policy.check("real")
    for n in range(10):
        assert not policy.check("x%d" % n)
    assert policy.check("real2") is False and len(policy._cache) <= 3
    answers["real2"] = True
    policy._cache.pop("real2", None)
    assert policy.check("real2")
    assert policy._cache["real"][0] and policy._cache["real2"][0]
    answers["real3"] = True
    assert policy.check("real3")                        # full of entitled users
    assert not policy.check("x99")
    assert "x99" not in policy._cache and len(policy._cache) == 3


@pytest.mark.parametrize("internal, kind, warns", [
    (False, None, True), (True, None, False), (True, "builtin", False), (True, "cheroot", True)])
def test_a_server_whose_slots_cant_be_counted_warns(monkeypatch, caplog, internal, kind, warns):
    from radicale import config
    monkeypatch.setenv("QUESTSYNC_START_DAY_USERS", "*")
    conf = config.load()
    conf.update({"server": {"_internal_server": str(internal)}}, "test", privileged=True)
    if kind is not None:
        try:
            conf.update({"server": {"type": kind}}, "test", privileged=True)
        except Exception:
            pytest.skip("this Radicale has only the built-in server")
    with caplog.at_level("WARNING"):
        radicale_storage.Storage(conf)
    assert any("free connection" in r.getMessage() for r in caplog.records) == warns


def test_unexpected_request_thread_names_warn_once(dav, caplog):
    storage = dav.storage
    storage._builtin, storage._max_connections, storage._thread_checked = True, 8, False
    with caplog.at_level("WARNING"):
        listing(dav)                                    # served on "MainThread"
        listing(dav)
    assert sum("can't count the server's busy" in r.getMessage()
               for r in caplog.records) == 1


def test_a_check_still_running_when_the_user_logs_in_counts_as_known(
        dav, expiring_login, monkeypatch):
    # After a restart: device B's check is still running when device A's sync
    # logs the user in. B's failure is then a known user's, never evicted.
    import functools
    from questsync import habitica
    monkeypatch.setattr(radicale_auth, "HabiticaClient",           # no backoff
                        functools.partial(habitica.HabiticaClient, max_retries=0))
    expiring_login.mode = "stall"
    other = threading.Thread(target=put, args=(dav, LAUNDRY, "COMPLETED"))
    other.start()
    assert wait_for(lambda: expiring_login.calls >= 1)
    logged_in_before(fh.TOKEN)                          # device A, meanwhile
    fh.STATE["auth_fail"] = True                        # then B's check fails: 503
    expiring_login.mode = "allow"
    expiring_login.release.set()
    other.join()
    assert USER in credstore._trouble and USER not in credstore._trouble_unknown


def test_a_request_on_its_way_stops_counting_after_arriving_max(monkeypatch):
    credstore._reset_day_state()
    monkeypatch.setattr(credstore, "ARRIVING_MAX", 0.2)
    credstore.arrived(USER)             # on a thread that lives on (a pooled worker)
    assert credstore.is_arriving(USER)
    time.sleep(0.3)
    assert not credstore.is_arriving(USER)
    credstore._reset_day_state()


def test_a_start_held_by_a_pooled_request_fires_after_arriving_max(dav, monkeypatch):
    monkeypatch.setattr(credstore, "ARRIVING_MAX", 1.0)
    complete_item(dav)
    stop = threading.Event()

    def worker():                       # logged in, never reaches storage, lives on
        credstore.arrived(USER)
        stop.wait(10)
    pooled = threading.Thread(target=worker)
    pooled.start()
    try:
        time.sleep(0.6)
        assert fh.STATE["cron_calls"] == 0
        assert wait_for(lambda: fh.STATE["cron_calls"] == 1, timeout=5)
    finally:
        stop.set()
        pooled.join()
    settle(dav)


def test_trouble_before_the_first_login_becomes_the_users_when_they_log_in(
        dav, expiring_login, monkeypatch):
    monkeypatch.setattr(credstore, "_UNKNOWN_MAX", 5)
    expiring_login.mode = "fail"                        # after a restart, an outage
    assert put(dav, LAUNDRY, "COMPLETED")[0] >= 500     # filed as an unknown login's
    assert USER in credstore._trouble_unknown
    expiring_login.mode = "allow"
    listing(dav)                                        # the user's token passes
    assert USER in credstore._trouble and USER not in credstore._trouble_unknown
    expiring_login.mode = "fail"
    for n in range(20):                                 # a flood, still in the outage
        auth = base64.b64encode(("u%032d:x" % n).encode()).decode()
        dav("PROPFIND", "/", AUTHORIZATION="Basic " + auth, DEPTH="0")
    expiring_login.mode = "allow"
    complete_item(dav)
    assert dav.storage._days[USER].reason == newday.LOGIN


def test_a_rate_limited_check_of_a_token_that_passed_meanwhile_counts(
        dav, expiring_login, monkeypatch):
    listing(dav)
    time.sleep(0.3)
    radicale_auth._ok.clear()                           # as if fresh, then...
    real_check = radicale_auth.Auth._check

    def check(self, login, password, phash):            # ...it passes while this runs
        radicale_auth._ok[login] = [phash]
        raise RuntimeError("Habitica rate limited; retry shortly")
    monkeypatch.setattr(radicale_auth.Auth, "_check", check)
    radicale_auth._ok[USER] = []                        # known, this token not yet trusted
    assert put(dav, LAUNDRY, "COMPLETED")[0] >= 500
    monkeypatch.setattr(radicale_auth.Auth, "_check", real_check)
    complete_item(dav)
    assert dav.storage._days[USER].reason == newday.LOGIN


def test_trouble_for_a_login_that_passed_is_a_known_users():
    credstore._reset_day_state()
    t0 = datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)
    credstore.checked("real-user", "a-token")
    credstore.trouble("real-user", t0, known=False)     # the caller's view was stale
    assert "real-user" in credstore._trouble and not credstore._trouble_unknown
    credstore._reset_day_state()

