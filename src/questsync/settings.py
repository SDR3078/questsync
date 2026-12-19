"""Runtime settings for QuestSync, including the build-time-gated demo switch."""
import logging
import os

# Demo mode (accept ANY credentials + serve fixtures) is enabled ONLY when the
# runtime flag is set AND the image was built with the demo marker (the `dev`
# Docker target creates it). A single prod env var therefore cannot turn it on.
_MARKER = "/etc/questsync/demo-allowed"
DEMO = os.environ.get("QUESTSYNC_DEMO") == "1" and os.path.exists(_MARKER)

_log = logging.getLogger("radicale")
if DEMO:
    _log.warning("QUESTSYNC DEMO MODE: accepting ANY credentials and serving "
                 "fixture data — never use this in production.")
elif os.environ.get("QUESTSYNC_DEMO") == "1":
    _log.warning("QUESTSYNC_DEMO=1 ignored: this image lacks the demo marker "
                 "(%s); demo is a build-time-gated dev feature." % _MARKER)

# Who gets the virtual "Start My Day" item in the dailies list (newday.py).
# Off unless set: it is the only code path that calls Habitica's POST /cron,
# which deals damage, so an operator opts their instance in on purpose.
START_DAY_USERS_ENV = "QUESTSYNC_START_DAY_USERS"


class StartDayUsers:
    """QUESTSYNC_START_DAY_USERS: empty = nobody (the default), "*" = every
    user of this instance, else a comma-separated list of Habitica User IDs."""

    def __init__(self, raw=""):
        entries = [e.strip() for e in (raw or "").split(",") if e.strip()]
        self.everyone = "*" in entries
        self.ids = frozenset(e for e in entries if e != "*")

    def includes(self, user):
        return bool(user) and (self.everyone or user in self.ids)

    def enabled(self):
        return self.everyone or bool(self.ids)

    def describe(self):
        if self.everyone:
            return "on for every user"
        if self.ids:
            return "on for %d user(s)" % len(self.ids)
        return "off"


def start_day_users(env=None):
    env = env if env is not None else os.environ
    return StartDayUsers(env.get(START_DAY_USERS_ENV, ""))
