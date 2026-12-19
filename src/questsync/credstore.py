"""Per-request credential bridge between the auth and storage plugins.

Radicale hands the DAV password (a user's Habitica API token) to Auth but not to
Storage. Since Radicale serves each request on a single thread (auth then storage
run on the same thread), we pass the token through THREAD-LOCAL storage: Auth
writes it, Storage reads it within the same request.

This keeps the token scoped to the in-flight request — at most one per worker
thread, overwritten on that thread's next request — so tokens are never logged,
never persisted, and never accumulate across users the way a process-global dict
would. (A pending Start My Day start keeps its user's token in its own record
until it ends; the bridge below keeps only digests and times.) (An earlier design evicted from a global dict at the end of acquire_lock,
but Radicale consumes discover() lazily *after* that context exits, so the token
had to outlive the lock; thread-local state does exactly that, safely.)
"""
import hashlib
import hmac
import threading
import time

_local = threading.local()


def put(user, token):
    _local.user = user
    _local.token = token


def get(user):
    if getattr(_local, "user", None) == user:
        return getattr(_local, "token", None)
    return None


def current_user():
    """The principal authenticated on this request's thread (or None)."""
    return getattr(_local, "user", None)


def forget(user):
    if getattr(_local, "user", None) == user:
        _local.user = None
        _local.token = None


# --- Start My Day: the login check, seen from a pending start ------------
# Auth checks a login (access policy, then Habitica) before storage sees the
# request, so a Daily change that stalled or failed there would be invisible
# to a pending Start My Day start (radicale_storage). Three things bridge that:
#   * hold: while a start is pending, the token it holds logs its user in with
#     no call out, for at most HOLD_MAX seconds after that token last passed a
#     full check (re-ticks don't extend it, so an access revocation lands);
#   * checking: a check in flight of a token that has logged the user in
#     before holds a start like a Daily write in flight;
#   * trouble: when such a check doesn't pass, the start or the next tick is
#     refused, with a note. A password that never logged the user in changes
#     nothing: anyone can send one with a User ID (radicale_auth decides);
#   * arriving: a request that logged the user in holds a start until it
#     reaches storage (Radicale reads a request's body first, so a Daily change
#     with a slow upload sits there unseen).
# User IDs, token digests and times only: never tokens.
HOLD_MAX = 600.0
_UNKNOWN_MAX = 1000   # trouble kept for logins no token has passed for yet
LOGIN_MAX = 64        # longer logins aren't Habitica User IDs (36 characters)
ARRIVING_MAX = 120.0  # a logged-in request counts as on its way at most this long
_day_lock = threading.Lock()
_held = {}            # user -> sha256 hex of the token a pending start holds
_checked = {}         # user -> (digest, monotonic time) of the last full check passed
_checking = {}        # user -> login checks in flight
_trouble = {}         # known user -> when (aware UTC) a check last didn't pass
_trouble_unknown = {} # other login -> when; bounded, and never evicts a known user
_arriving = {}        # thread ident -> (thread, user, monotonic time)


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hold(user, token):
    with _day_lock:
        _held[user] = _digest(token)


def release(user):
    with _day_lock:
        _held.pop(user, None)


def checked(user, token):
    """`token` just passed a full login check for `user`: from now on they're
    a known user, and trouble recorded for them before is kept as theirs."""
    with _day_lock:
        _checked[user] = (_digest(token), time.monotonic())
        when = _trouble_unknown.pop(user, None)
        if when is not None and (user not in _trouble or _trouble[user] < when):
            _trouble[user] = when


def held(user, token):
    """True if a pending start holds this very token for `user`, and it passed
    a full check less than HOLD_MAX seconds ago."""
    digest = _digest(token)
    with _day_lock:
        mine = _held.get(user)
        last = _checked.get(user)
    return (mine is not None and last is not None
            and hmac.compare_digest(mine, digest)
            and hmac.compare_digest(last[0], digest)
            and time.monotonic() - last[1] < HOLD_MAX)


def checking(user, delta):
    with _day_lock:
        count = _checking.get(user, 0) + delta
        if count > 0:
            _checking[user] = count
        else:
            _checking.pop(user, None)


def is_checking(user):
    with _day_lock:
        return user in _checking


def trouble(user, when, known=True):
    """A login check for `user` didn't pass. A known user's entry (a token
    has passed a check for this login in this process: `known`, or one did
    meanwhile) is kept; any other goes to a bounded table that only evicts
    its own oldest, until a token passes for that login (checked() moves it),
    so a flood of made-up logins can't erase a known user's."""
    with _day_lock:
        if known or user in _checked:
            _trouble[user] = when
            return
        if len(user) > LOGIN_MAX:
            return
        if user not in _trouble_unknown and len(_trouble_unknown) >= _UNKNOWN_MAX:
            del _trouble_unknown[min(_trouble_unknown, key=_trouble_unknown.get)]
        _trouble_unknown[user] = when


def arrived(user):
    """This request logged `user` in and is on its way to storage."""
    now = time.monotonic()
    thread = threading.current_thread()
    _local.lookup = True               # Radicale's principal lookup comes first
    with _day_lock:
        if len(_arriving) >= 64:
            _prune_arriving(now)
        _arriving[thread.ident] = (thread, user, now)


def reached_storage(request):
    """This request took a storage lock (`request`: the method, which Radicale
    names for writes only). The first after login is Radicale's principal
    lookup, before it reads the body: that one doesn't count."""
    if request is None and getattr(_local, "lookup", False):
        _local.lookup = False
        return
    _local.lookup = False
    with _day_lock:
        _arriving.pop(threading.get_ident(), None)


def is_arriving(user):
    """A request that logged `user` in hasn't reached storage yet. One whose
    thread ended (it never got there: an OPTIONS, a refused body) or that has
    been on its way for ARRIVING_MAX doesn't count."""
    now = time.monotonic()
    with _day_lock:
        _prune_arriving(now)
        return any(u == user for _, u, _ in _arriving.values())


def _prune_arriving(now):
    for ident in [i for i, (thread, _, at) in _arriving.items()
                  if not thread.is_alive() or now - at > ARRIVING_MAX]:
        del _arriving[ident]


def take_trouble(user, since):
    """True, once, if a login check for `user` didn't pass at or after
    `since` (aware UTC). Older trouble is dropped."""
    with _day_lock:
        whens = (_trouble.pop(user, None), _trouble_unknown.pop(user, None))
    return any(when is not None and when >= since for when in whens)


def _reset_day_state():
    """Tests only."""
    with _day_lock:
        _held.clear()
        _checked.clear()
        _checking.clear()
        _trouble.clear()
        _trouble_unknown.clear()
        _arriving.clear()
