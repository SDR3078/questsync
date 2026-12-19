"""Unit tests for the Start My Day item's pure part (no network, no Radicale)."""
from datetime import date, datetime, timezone

import pytest
import vobject

from questsync import newday
from questsync.settings import StartDayUsers, start_day_users


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def missed(last, now, **prefs):
    return newday.days_missed(utc(*last), utc(*now), prefs)


# --- Habitica's day maths (expected values worked out from cron.js / methods.js)

def test_days_missed_counts_whole_habitica_days():
    assert missed((2026, 12, 17, 6, 15), (2026, 12, 17, 22, 0)) == 0
    assert missed((2026, 12, 17, 6, 15), (2026, 12, 18, 0, 0)) == 1
    assert missed((2026, 12, 14, 6, 15), (2026, 12, 18, 8, 0)) == 4


def test_custom_day_start_moves_the_boundary():
    # Day start 04:00 (UTC user): 03:00 still belongs to the previous day.
    assert missed((2026, 12, 18, 3, 0), (2026, 12, 18, 3, 59), dayStart=4) == 0
    assert missed((2026, 12, 18, 3, 0), (2026, 12, 18, 4, 0), dayStart=4) == 1
    assert missed((2026, 12, 17, 5, 0), (2026, 12, 18, 3, 59), dayStart=4) == 0


def test_timezone_offset_is_minutes_west_of_utc():
    # UTC-5 stores timezoneOffset 300: 04:00Z is 23:00 the evening before.
    assert missed((2026, 12, 18, 4, 0), (2026, 12, 18, 4, 59), timezoneOffset=300) == 0
    assert missed((2026, 12, 18, 4, 0), (2026, 12, 18, 5, 0), timezoneOffset=300) == 1
    # UTC+1 stores -60.
    assert missed((2026, 12, 17, 22, 30), (2026, 12, 17, 23, 0), timezoneOffset=-60) == 1


def test_out_of_range_values_fall_back_like_habitica():
    # utcOffset +900 is outside -720..840: the server's own zone (UTC) is used.
    assert missed((2026, 12, 17, 23, 0), (2026, 12, 18, 0, 30), timezoneOffset=-900) == 1
    for bad in (30, -1, "x", None):
        assert missed((2026, 12, 17, 23, 0), (2026, 12, 18, 0, 30), dayStart=bad) == 1
    # A string offset is not a finite number to Habitica either.
    assert missed((2026, 12, 17, 23, 0), (2026, 12, 18, 0, 30), timezoneOffset="-60") == 1


def test_clock_going_forward_uses_the_new_zone():
    # UTC+1 at the last cron, UTC+2 now: the "safe" direction, new zone counts.
    assert missed((2026, 3, 28, 6, 0), (2026, 3, 29, 6, 0),
                  timezoneOffsetAtLastCron=-60, timezoneOffset=-120) == 1


def test_clock_going_back_needs_both_zones_to_agree():
    # UTC+2 at the last cron (00:30 local), UTC+1 now. The new zone alone says a
    # day passed, the old one doesn't: Habitica doesn't run cron.
    assert missed((2026, 10, 24, 22, 30), (2026, 10, 25, 6, 0),
                  timezoneOffsetAtLastCron=-120, timezoneOffset=-60) == 0
    # Both agree: the smaller count.
    assert missed((2026, 10, 24, 6, 0), (2026, 10, 25, 8, 0),
                  timezoneOffsetAtLastCron=-120, timezoneOffset=-60) == 1


# --- the pending day -----------------------------------------------------

STATE = {"lastCron": "2026-12-17T06:15:00.000Z",
         "preferences": {"timezoneOffset": -60, "dayStart": 0}}


def test_pending_day_identity_and_dates():
    day = newday.pending_day(STATE, utc(2026, 12, 18, 8, 0))
    assert day.stem == "questsync.newday.20261217T061500Z.20261218"
    assert (day.today, day.yesterday) == (date(2026, 12, 18), date(2026, 12, 17))
    assert day.sleep is False and day.last_cron == STATE["lastCron"]
    assert day.utc_offset == 60
    assert newday.href(day) == day.stem + ".ics"


def test_no_pending_day_before_the_boundary_or_without_state():
    assert newday.pending_day(STATE, utc(2026, 12, 17, 22, 59)) is None  # 23:59 local
    assert newday.pending_day({}, utc(2026, 12, 18, 8, 0)) is None
    assert newday.pending_day(None, utc(2026, 12, 18, 8, 0)) is None


def test_the_item_is_rekeyed_at_each_boundary_while_pending():
    a = newday.pending_day(STATE, utc(2026, 12, 18, 22, 0))     # 23:00 local, Dec 18
    b = newday.pending_day(STATE, utc(2026, 12, 18, 23, 30))    # 00:30 local, Dec 19
    assert a.stem != b.stem and b.stem.endswith(".20261219")
    assert b.yesterday == date(2026, 12, 18)


def test_inn_status_comes_from_preferences():
    state = {"lastCron": STATE["lastCron"],
             "preferences": dict(STATE["preferences"], sleep=True)}
    assert newday.pending_day(state, utc(2026, 12, 18, 8, 0)).sleep is True


def test_seconds_to_next_day():
    prefs = {"timezoneOffset": -60, "dayStart": 0}        # UTC+1: midnight is 23:00Z
    assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 8, 0)) == 15 * 3600
    assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 22, 59, 30)) == 30
    # Day start 04:00: at 02:00 local the next boundary is 04:00 the same morning.
    prefs = {"timezoneOffset": 0, "dayStart": 4}
    assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 2, 0)) == 2 * 3600


def test_a_fractional_day_start_changes_the_date_on_the_next_whole_hour():
    # startOfDay compares the whole hour: with a day start of 4.5 the Habitica
    # date changes at 05:00, as days_missed says.
    prefs = {"timezoneOffset": 0, "dayStart": 4.5}
    assert newday.days_missed(utc(2026, 12, 17, 6, 0), utc(2026, 12, 18, 4, 59), prefs) == 0
    assert newday.days_missed(utc(2026, 12, 17, 6, 0), utc(2026, 12, 18, 5, 0), prefs) == 1
    assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 4, 45)) == 15 * 60
    assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 5, 0)) == 24 * 3600
    # 23 < day start < 24 changes at midnight; 24 is midnight too.
    for ds in (23.5, 24):
        prefs = {"timezoneOffset": 0, "dayStart": ds}
        assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 23, 0)) == 3600


def test_a_stored_offset_under_16_is_hours_like_moment():
    # moment's utcOffset(n) reads |n| < 16 as hours, and Habitica hands it the
    # stored value: timezoneOffset -2 is UTC+2, not UTC+2 minutes.
    prefs = {"timezoneOffset": -2, "timezoneOffsetAtLastCron": -2}
    assert newday.days_missed(utc(2026, 12, 17, 21, 0), utc(2026, 12, 17, 22, 30),
                              prefs) == 1
    state = {"lastCron": "2026-12-17T21:00:00.000Z", "preferences": prefs}
    day = newday.pending_day(state, utc(2026, 12, 17, 22, 30))
    assert day.today == date(2026, 12, 18) and day.utc_offset == 120
    assert newday.seconds_to_next_day(prefs, utc(2026, 12, 18, 21, 59)) == 60
    assert newday.started_today({"startDate": "2026-12-17T22:00:00.000Z"}, day)


@pytest.mark.parametrize("now_off, last_off", [
    (2000000000, 0), (1070000000, 0), (1065553200, 600), (1e300, -60),
    (-60, -2000000000), (-60, -1e300), (1e20, 0),
])
def test_absurd_stored_offsets_count_no_missed_days_like_habitica(now_off, last_off):
    prefs = {"timezoneOffset": now_off, "timezoneOffsetAtLastCron": last_off}
    assert newday.days_missed(utc(2026, 12, 17, 6, 15), utc(2026, 12, 18, 8, 0),
                              prefs) == 0


def test_started_today():
    # Habitica stores a new Daily's start as the user's local midnight (UTC+1).
    assert newday.started_today({"startDate": "2026-12-17T23:00:00.000Z"}, DAY)
    assert not newday.started_today({"startDate": "2026-12-16T23:00:00.000Z"}, DAY)
    assert not newday.started_today({"startDate": "2026-12-18T23:00:00.000Z"}, DAY)
    assert not newday.started_today({}, DAY)
    assert not newday.started_today({"startDate": "not a date"}, DAY)


def test_due_date_param_is_24h_back_and_never_a_bare_midnight():
    assert newday.due_date_param(utc(2026, 12, 18, 8, 0)) == "2026-12-17T08:00:00.000Z"
    assert newday.due_date_param(utc(2026, 12, 19, 0, 0)) == "2026-12-18T00:00:00.001Z"


# --- rendering -------------------------------------------------------------

DAY = newday.pending_day(STATE, utc(2026, 12, 18, 8, 0))


def parse(text):
    return vobject.readOne(text).vtodo


def test_render_is_pure_and_parses():
    assert newday.render(DAY) == newday.render(DAY)
    vtodo = parse(newday.render(DAY))
    assert vtodo.uid.value == DAY.stem
    assert vtodo.summary.value == "Start My Day"
    assert vtodo.due.value == date(2026, 12, 18)
    assert vtodo.status.value == "NEEDS-ACTION"
    assert vtodo.contents["x-questsync-virtual"][0].value == "start-day"
    assert "Thursday 17 December" in vtodo.description.value


def test_render_states():
    armed = parse(newday.render(DAY, newday.ARMED))
    assert armed.status.value == "COMPLETED"
    firing = parse(newday.render(DAY, newday.FIRING))
    assert firing.status.value == "COMPLETED"
    assert firing.description.value.startswith("Starting your new day in Habitica now")
    failed = parse(newday.render(DAY, newday.FAILED, newday.CRON))
    assert failed.status.value == "NEEDS-ACTION"
    assert failed.description.value.startswith("Starting the day didn't go through")
    write = parse(newday.render(DAY, newday.FAILED, newday.WRITE)).description.value
    assert write.startswith("A change to a Daily didn't reach Habitica")
    # Every state renders differently, so each change moves the ETag.
    texts = {newday.render(DAY, *s) for s in [(None, None), (newday.ARMED, None),
             (newday.FIRING, None), (newday.FAILED, newday.CRON),
             (newday.FAILED, newday.WRITE)]}
    assert len(texts) == 5


def test_description_mentions_damage_or_the_inn_and_the_wait():
    text = newday.description(DAY, delay=30)
    assert "damages you" in text and "about 30 seconds" in text
    inn = newday.description(DAY._replace(sleep=True))
    assert "resting in the Inn" in inn and "damages you" not in inn
    assert "right after your last change" in newday.description(DAY, delay=0)
    assert "about 2 minutes" in newday.description(DAY, delay=120)


# --- the upload guard ------------------------------------------------------

def vtodo_with(uid, extra=""):
    return parse("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VTODO\r\nUID:%s\r\n"
                 "SUMMARY:x\r\n%sEND:VTODO\r\nEND:VCALENDAR\r\n" % (uid, extra))


def test_virtual_uploads_are_recognised_by_href_uid_or_marker():
    plain = vtodo_with("abc")
    assert newday.is_virtual_upload(DAY.stem, plain)                       # href
    assert newday.is_virtual_upload("copy", vtodo_with(DAY.stem))          # UID
    assert newday.is_virtual_upload("copy", vtodo_with(
        "new-uid", "X-QUESTSYNC-VIRTUAL:start-day\r\n"))                   # marker
    assert not newday.is_virtual_upload("abc", plain)
    assert not newday.is_virtual_upload("d0000000-0000-4000-8000-000000000001",
                                        vtodo_with("d0000000-0000-4000-8000-000000000001"))


# --- the opt-in setting ----------------------------------------------------

@pytest.mark.parametrize("raw, user, expected", [
    (None, "u-1", False), ("", "u-1", False), ("  ", "u-1", False),
    ("*", "u-1", True), ("u-1, u-2", "u-2", True), ("u-1", "u-3", False),
    ("u-1,*", "anyone", True), ("*", "", False), ("*", None, False),
])
def test_start_day_users(raw, user, expected):
    env = {} if raw is None else {"QUESTSYNC_START_DAY_USERS": raw}
    assert start_day_users(env).includes(user) is expected


def test_start_day_users_describe():
    assert StartDayUsers("").describe() == "off"
    assert StartDayUsers("*").describe() == "on for every user"
    assert StartDayUsers("a,b").describe() == "on for 2 user(s)"
