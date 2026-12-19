"""QuestSync multi-user auth plugin.

DAV login = Habitica User ID, DAV password = Habitica API token. Credentials are
validated live against Habitica (GET /user); on success the token is cached in
`credstore` for the storage plugin and the User ID becomes the DAV principal, so
`[rights] owner_only` isolates each user to `/<user-id>/...`.

Radicale disables its own login cache for custom auth, so we cache validation
results here (keyed by login + a hash of the token). A rate limit (429) is never
treated as an invalid credential and is never cached as a failure.
"""
import hashlib
import os
import threading
import time
from datetime import datetime, timezone

from radicale.auth import BaseAuth

from questsync import credstore
from questsync.access import TransientAccessError, get_policy
from questsync.habitica import (HabiticaClient, HabiticaRateLimited, HabiticaUnavailable,
                                credential_ok)
from questsync.settings import DEMO

_BASE = os.environ.get("HABITICA_BASE_URL", "https://habitica.com/api/v3")
_AUTHOR = os.environ.get("QUESTSYNC_CLIENT_AUTHOR", "")
_TTL = float(os.environ.get("QUESTSYNC_LOGIN_TTL", "300"))

_lock = threading.Lock()
_cache = {}                       # login -> (password_hash, ok, expiry_monotonic)
_ok = {}                          # login -> digests of tokens that validated (newest last)
_OK_KEEP = 3
_CACHE_MAX = 10000                # past this, expired entries and failures go first

# Access gate (QUESTSYNC_ACCESS_POLICY): allowall (default) / allowlist / http.
_POLICY = get_policy()


def _hash(password):
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _store(login, entry, now):
    """Cache a check's result (holding _lock), bounded: when full, expired
    entries and failures make room, and a failure isn't cached while it stays
    full (anyone can send made-up User IDs)."""
    if login not in _cache and len(_cache) >= _CACHE_MAX:
        for key in [k for k, v in _cache.items() if v[2] <= now or not v[1]]:
            del _cache[key]
        if not entry[1] and len(_cache) >= _CACHE_MAX:
            return
    _cache[login] = entry


class Auth(BaseAuth):
    def _login(self, login, password):
        if DEMO:
            credstore.put(login, password or "demo")
            return login
        # Whitespace around a token is a paste artifact (a token has none):
        # drop it. Then refuse, before any call, a User ID longer than one
        # (they have 36 characters) and anything that can't be a User ID or
        # token (credential_ok), which would put the token in the log.
        password = (password or "").strip()
        if (not login or len(login) > credstore.LOGIN_MAX
                or not credential_ok(login) or not credential_ok(password)):
            return ""

        # Start My Day (see credstore). While a start is pending, the token it
        # holds logs its user in with no call out. Any other check that may be
        # one of the user's own requests (it may have been a Daily change that
        # storage never saw) holds a pending start while in flight, and when it
        # doesn't pass stops the start or refuses the next tick: a check of a
        # token that has logged them in before, whatever went wrong; or any
        # check that failed because the access policy or Habitica couldn't
        # answer. Nothing else: anyone can send a password with a User ID, a
        # malformed one, or drain the user's Habitica rate limit.
        if credstore.held(login, password):
            credstore.put(login, password)
            credstore.arrived(login)
            return login
        phash = _hash(password)
        with _lock:
            seen = _ok.get(login)
            trusted = seen is not None and phash in seen
        mine = trusted or seen is None          # none has logged them in yet
        if mine:
            credstore.checking(login, 1)
        try:
            user = self._check(login, password, phash)
            if user:
                credstore.arrived(login)        # before it stops counting as checking
        except (TransientAccessError, HabiticaUnavailable):
            with _lock:
                known = login in _ok            # now: a token may have passed meanwhile
            credstore.trouble(login, datetime.now(timezone.utc), known=known)
            raise
        except Exception:
            with _lock:                         # this token may have passed meanwhile
                trusted = trusted or phash in _ok.get(login, ())
            if trusted:
                credstore.trouble(login, datetime.now(timezone.utc))
            raise
        finally:
            if mine:
                credstore.checking(login, -1)
        if user:
            credstore.checked(login, password)
        elif trusted:
            credstore.trouble(login, datetime.now(timezone.utc))
        return user

    def _check(self, login, password, phash):
        # Gate on the User ID BEFORE any Habitica call: a denied user never
        # touches Habitica (no credential-testing oracle, no wasted egress). A
        # transient policy error propagates as retry, never caches as a deny.
        if not _POLICY.check(login):
            return ""

        now = time.monotonic()
        with _lock:
            hit = _cache.get(login)
        if hit and hit[0] == phash and hit[2] > now:
            if hit[1]:
                credstore.put(login, password)      # keep credstore warm
                return login
            return ""

        header = "%s-questsync" % (_AUTHOR or login)
        try:
            ok = HabiticaClient(login, password, client_header=header,
                                base_url=_BASE).validate()
        except HabiticaRateLimited:
            # A rate limit is NOT an invalid credential. Don't cache a negative,
            # don't return "" (which would be a 401); surface as transient.
            raise RuntimeError("Habitica rate limited; retry shortly")
        with _lock:
            if ok:
                _store(login, (phash, True, now + _TTL), now)
                _ok[login] = ([d for d in _ok.get(login, ()) if d != phash]
                              + [phash])[-_OK_KEEP:]
            else:
                # A failure doesn't evict another token's live entry (anyone can
                # send a wrong password with a User ID), and a token that stopped
                # working is no longer one of the user's own (radicale_auth._ok).
                cur, t = _cache.get(login), time.monotonic()   # as it is now
                if not (cur and cur[1] and cur[0] != phash and cur[2] > t):
                    _store(login, (phash, False, t + 5.0), t)
                if phash in _ok.get(login, ()):
                    _ok[login] = [d for d in _ok[login] if d != phash]
        if ok:
            credstore.put(login, password)          # in-memory, request-scoped
            return login
        return ""
