"""The virtual "Start My Day" item: the pure part (opt-in, see settings.py).

Habitica moves to a new day (its "cron": it judges yesterday's Dailies, deals
damage for the missed ones and resets them) only when a client asks for it
with POST /cron. The official apps do that from their "Record Yesterday's
Activity" dialog; a CalDAV-only user never does, so their Dailies stay on
yesterday. While a new day is pending, QuestSync therefore lists:

* yesterday's Dailies, the set cron is about to judge, so they can still be
  ticked for yesterday (radicale_storage asks Habitica for
  `dueDate=<now - 24h>`, the day cron evaluates); and
* one synthetic VTODO, "Start My Day". Completing it arms a timer in
  radicale_storage: once no Daily has been written for a quiet period, it
  checks with Habitica that this day is still pending and calls POST /cron
  once. The quiet period lets ticks that a client uploads after the item
  (some sync in any order) still count for yesterday.

This module holds no state and does no I/O: the day maths (a port of
Habitica's daysUserHasMissed), the item's identity, its rendering, and the
check that keeps an upload of it away from Habitica's task API.

Identity: href stem == UID == PREFIX + lastCron + the user's current Habitica
date. A real task never renders at such a stem (Habitica aliases and the ones
QuestSync makes hold only [A-Za-z0-9_-], ids are UUIDs, and these contain
dots). It changes with every cron, and at every day boundary while the day
stays pending, so a completion of an older item can never start the wrong day.

Rendering is a pure function of that day and of QuestSync's own state for it
(armed, failed): no wall clock, so the ETag stays stable while nothing changes
and a client's If-Match on the completing PUT matches.
"""
import math
from collections import namedtuple
from datetime import datetime, timedelta, timezone

from dateutil import parser as dateparser

from questsync import convert

HOST_COLLECTION = "dailys"           # the only list the item appears in
PREFIX = "questsync.newday."
MARKER = "X-QUESTSYNC-VIRTUAL"
MARKER_VALUE = "start-day"
SUMMARY = "Start My Day"

# A pending day, as listed. `stem` is the item's href stem and UID; `today` is
# the user's current Habitica date and `yesterday` the day cron will judge;
# `utc_offset` is the user's offset in minutes east of UTC; `change_hour` the
# local hour at which their Habitica date changes.
Day = namedtuple("Day", "stem last_cron today yesterday sleep utc_offset change_hour")

# What QuestSync is doing with a day's item (radicale_storage), for rendering.
ARMED, FIRING, FAILED = "armed", "firing", "failed"
# Why a start didn't happen: Habitica didn't confirm it; a Daily change didn't
# reach Habitica (so starting could judge a tick that never arrived); or the
# user's next day was about to begin (Habitica would judge another day).
CRON, WRITE, LATE, LOGIN = "cron", "write", "late", "login"


# --- Habitica's day maths ------------------------------------------------
# Ported from HabitRPG/habitica (website/common/script/cron.js: sanitizeOptions,
# startOfDay, daysSince; website/server/models/user/methods.js:
# daysUserHasMissed). Offsets are Habitica "utcOffset" minutes (east of UTC
# positive); preferences.timezoneOffset stores the negation.

def _finite(value):
    """JS Number.isFinite: a real number, not a string, bool or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _in_range(utc_offset):
    # sanitizeOptions: outside UTC-12..UTC+14 falls back to the server's own
    # zone; Habitica's servers run on UTC.
    return utc_offset if -720 <= utc_offset <= 840 else 0.0


def _effective(utc_offset):
    """The offset moment.js actually applies: utcOffset(n) reads any |n| < 16 as
    HOURS (moment 2.30, getSetOffset), and Habitica passes the stored value
    straight to it. No official app stores such a value, but an API client can."""
    return utc_offset * 60 if abs(utc_offset) < 16 else utc_offset


def _day_start(prefs):
    """Custom Day Start in hours (0..24); anything else counts as 0."""
    value = prefs.get("dayStart")
    try:
        hours = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return hours if (math.isfinite(hours) and 0 <= hours <= 24) else 0.0


def _start_of_day(moment, utc_offset, day_start):
    """startOfDay: `moment`'s local date at Custom Day Start, a day earlier if
    `moment` is before the day start. A naive local datetime."""
    local = (moment.astimezone(timezone.utc)
             + timedelta(minutes=_effective(utc_offset))).replace(tzinfo=None)
    start = datetime(local.year, local.month, local.day) + timedelta(hours=day_start)
    if local.hour < day_start:
        start -= timedelta(days=1)
    return start


def _days_since(then, now, utc_offset, day_start):
    delta = (_start_of_day(now, utc_offset, day_start)
             - _start_of_day(then, utc_offset, day_start))
    return int(delta / timedelta(days=1))           # moment diff: toward zero


def days_missed(last_cron, now, prefs):
    """Habitica's daysUserHasMissed: whole days since the last cron, with its
    handling of a timezone change since then (travel, daylight saving). A
    request without x-user-timezoneOffset, which QuestSync never sends.

    Only lastCron counts: Habitica's code also compares
    auth.timestamps.loggedIn, but the stored field is `loggedin`, so that
    branch never runs.
    """
    stored = _finite(prefs.get("timezoneOffset"))
    off_prefs = -(stored or 0.0)
    at_last = _finite(prefs.get("timezoneOffsetAtLastCron"))
    off_last = -at_last if at_last is not None else off_prefs
    day_start = _day_start(prefs)

    missed = _days_since(last_cron, now, _in_range(off_prefs), day_start)
    if off_last == off_prefs:
        return missed
    if off_last < off_prefs:                         # the "safe" direction
        return missed
    # Local time stepped back (e.g. UTC+1 -> UTC+0): Habitica gives the user the
    # difference and only runs cron if both the old and the new zone agree.
    try:
        shifted_now = now - timedelta(minutes=off_last - off_prefs)
        old_zone = _days_since(last_cron, shifted_now, _in_range(off_last), day_start)
    except (OverflowError, ValueError):
        # An absurd stored offset moves "now" out of the calendar's range. It
        # only ever moves it back here, so Habitica's old-zone count is <= 0
        # (or NaN) and it answers 0.
        return 0
    if old_zone > 0 and missed > 0:
        return min(old_zone, missed)
    if old_zone > 0:
        return missed          # "should be impossible" upstream; it keeps the count
    return 0


def _utc(iso):
    return dateparser.isoparse(iso).astimezone(timezone.utc)


def pending_day(state, now):
    """The pending day for a day state ({"lastCron", "preferences"}, as from
    GET /user?userFields=lastCron) at `now`, or None if the day has started."""
    if not state or not state.get("lastCron"):
        return None
    prefs = state.get("preferences") or {}
    last = _utc(state["lastCron"])
    if days_missed(last, now, prefs) <= 0:
        return None
    off = _offset(prefs)
    today = _start_of_day(now, off, _day_start(prefs)).date()
    stem = "%s%s.%s" % (PREFIX, last.strftime("%Y%m%dT%H%M%SZ"),
                        today.strftime("%Y%m%d"))
    return Day(stem, state["lastCron"], today, today - timedelta(days=1),
               bool(prefs.get("sleep")), _effective(off), _change_hour(prefs))


def _zone(utc_offset):
    """`utc_offset` (minutes east) as UTC+hh:mm. It's Habitica's stored offset,
    which only the official apps update (QuestSync never does), so after a
    daylight-saving change it may be an hour off the user's clock."""
    minutes = int(round(utc_offset))
    if not minutes:
        return "UTC"
    return "UTC%s%02d:%02d" % ("+" if minutes > 0 else "-", abs(minutes) // 60,
                               abs(minutes) % 60)


def _change_hour(prefs):
    """The local hour at which the Habitica date changes: startOfDay compares
    the whole hour with the day start, so ceil(dayStart)."""
    return math.ceil(_day_start(prefs)) % 24


def _offset(prefs):
    return _in_range(-(_finite(prefs.get("timezoneOffset")) or 0.0))


def seconds_to_next_day(prefs, now):
    """Seconds from `now` until the user's Habitica date next changes.

    startOfDay compares the whole local hour with the day start (`hour() <
    dayStart`), so the date changes at the top of hour ceil(dayStart), not at
    dayStart itself: with a day start of 4.5 it changes at 05:00."""
    off = _effective(_offset(prefs))
    local = (now.astimezone(timezone.utc) + timedelta(minutes=off)).replace(tzinfo=None)
    change = datetime(local.year, local.month, local.day, _change_hour(prefs))
    if change <= local:
        change += timedelta(days=1)
    return (change - local).total_seconds()


def started_today(task, day):
    """A Daily whose start date is the pending day's `today` (typically one
    created since the boundary). Cron won't judge it, and the yesterday view
    calls it not due, but it must stay listed: a client drops a resource that
    vanishes, and its user would create it again."""
    start = task.get("startDate")
    if not start:
        return False
    try:
        local = _utc(start) + timedelta(minutes=day.utc_offset)
    except (TypeError, ValueError, OverflowError):
        return False
    return local.date() == day.today


def due_date_param(now):
    """`dueDate` for GET /tasks/user while a day is pending: the instant 24 h
    ago, which is how cron picks the day it judges (shouldDo(now - 1 day)).
    Habitica reads an exact UTC midnight as a bare date and shifts it by the
    user's offset and day start, so never send one."""
    then = now.astimezone(timezone.utc) - timedelta(days=1)
    if then.hour == then.minute == then.second == 0 and then.microsecond < 1000:
        then += timedelta(milliseconds=1)
    return then.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --- identity --------------------------------------------------------------

def is_virtual_stem(stem_or_href):
    return bool(stem_or_href) and str(stem_or_href).startswith(PREFIX)


def is_virtual_upload(stem, vtodo):
    """Whether a PUT carries the synthetic item, wherever it is put: by href,
    by UID, or by the marker (a copy a client saved under a new name). Such an
    upload must never reach Habitica's task API, or a copy of the item would
    become a real recurring Daily."""
    if is_virtual_stem(stem):
        return True
    uid = getattr(vtodo, "uid", None)
    if uid is not None and is_virtual_stem(uid.value):
        return True
    return MARKER.lower() in getattr(vtodo, "contents", {})


def href(day):
    return day.stem + ".ics"


# --- rendering ---------------------------------------------------------------

def _wait_text(delay):
    seconds = int(round(delay))
    if seconds < 2:
        return "right after your last change"
    if seconds < 90:
        return "about %d seconds after your last change" % seconds
    return "about %d minutes after your last change" % round(seconds / 60.0)


def description(day, status=None, reason=None, delay=30, detail=None):
    """The item's notes: what it does, and what starting the day costs.
    `detail` names the Daily whose change failed (reason WRITE), if known."""
    paragraphs = []
    if status == FIRING:
        paragraphs.append("Starting your new day in Habitica now.")
    elif status == FAILED and reason == WRITE:
        what = "a Daily" if not detail else "\u201c%s\u201d" % detail
        paragraphs.append(
            "A change to %s didn't reach Habitica, so your day wasn't started. "
            "Let your app sync, check yesterday's ticks, then tick this again."
            % what)
    elif status == FAILED and reason == LOGIN:
        paragraphs.append(
            "A login with your User ID failed since your Habitica day last "
            "started (an app with an old API token, or Habitica unreachable), so "
            "a change to a Daily may not have reached Habitica, and your day "
            "wasn't started. Let your apps sync, check yesterday's ticks, then "
            "tick this again.")
    elif status == FAILED and reason == LATE:
        paragraphs.append(
            "This was ticked too close to when your Habitica day changes over, at "
            "%02d:00 in the time zone Habitica has for you (%s), so the day wasn't "
            "started. Tick it again after that." % (day.change_hour, _zone(day.utc_offset)))
    elif status == FAILED:
        paragraphs.append(
            "Starting the day didn't go through: Habitica didn't confirm it. "
            "Tick this again to retry, or open Habitica.")
    paragraphs.append(
        "Your new Habitica day hasn't started yet. The Dailies in this list are "
        "yesterday's (%s): tick the ones you did and they still count for "
        "yesterday. A Daily you add now counts from the new day: tick it once "
        "the day has started." % day.yesterday.strftime("%A %d %B").replace(" 0", " "))
    paragraphs.append(
        "Then tick this item. QuestSync starts your new day in Habitica %s, "
        "like the app's Start My Day button." % _wait_text(delay))
    if day.sleep:
        paragraphs.append(
            "You're resting in the Inn, so unticked Dailies won't damage you.")
    else:
        paragraphs.append(
            "When the day starts, each Daily that was due yesterday and is still "
            "unticked damages you, and your party too on a boss quest.")
    return "\n\n".join(paragraphs)


def render(day, status=None, reason=None, delay=30, detail=None):
    """iCalendar text of the item in a status (None, ARMED, FIRING, FAILED).
    Pure: the same inputs give the same bytes. FIRING differs from ARMED, so a
    client's late untick carries a stale If-Match and gets 412, not a 204."""
    stamp = convert._ical_utc(day.last_cron)
    text = description(day, status, reason, delay, detail)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//questsync//v1//EN",
             "BEGIN:VTODO", "UID:" + day.stem, "DTSTAMP:" + stamp,
             "SUMMARY:" + convert._esc(SUMMARY),
             "DESCRIPTION:" + convert._esc(text),
             "DUE;VALUE=DATE:" + day.today.strftime("%Y%m%d"),
             "PRIORITY:1",
             "%s:%s" % (MARKER, MARKER_VALUE)]
    if status in (ARMED, FIRING):     # no COMPLETED: timestamp, it needs a clock
        lines += ["STATUS:COMPLETED", "PERCENT-COMPLETE:100"]
    else:
        lines.append("STATUS:NEEDS-ACTION")
    lines += ["CREATED:" + stamp, "LAST-MODIFIED:" + stamp,
              "END:VTODO", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def lastmod(day):
    return convert.http_date(day.last_cron)
