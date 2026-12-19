"""Credentials as apps send them. A pasted API token often brings a space or a
line break along, and `requests` refuses such a header with the value, the
token, quoted in its message; Radicale logs that message and its traceback at
ERROR, and answers 500. QuestSync drops whitespace around the token, refuses
what still can't be a User ID or token before any call to Habitica, and its
client never puts such a value in a header (README: tokens are never logged).
A header the server builds itself (x-client) still fails loudly."""
import base64
import io
import logging
import socket
import sys
import traceback

import pytest
from radicale import Application, config

import fake_habitica as fh
from questsync import credstore, radicale_auth
from questsync.habitica import HabiticaClient, HabiticaError, credential_ok

USER, TOKEN = fh.USER, fh.TOKEN
TODOS = "/%s/todos/" % USER
# For credentials no call may carry: two distinctive halves, so a log line that
# quotes the value with a character between them still shows up.
HEAD, TAIL = "QSTOKENHEAD7f3a", "QSTOKENTAIL9c1e"


@pytest.fixture
def habitica(monkeypatch):
    server = fh.serve(0)
    base = "http://127.0.0.1:%d/api/v3" % server.server_address[1]
    monkeypatch.setenv("HABITICA_BASE_URL", base)
    monkeypatch.setenv("QUESTSYNC_CACHE_TTL", "0")
    monkeypatch.delenv("QUESTSYNC_START_DAY_USERS", raising=False)
    monkeypatch.setattr(radicale_auth, "_BASE", base)
    radicale_auth._cache.clear()
    radicale_auth._ok.clear()
    credstore._reset_day_state()
    yield base
    server.shutdown()


@pytest.fixture
def login(habitica):
    """PROPFIND with these Basic credentials through Radicale's real app;
    returns the status. No failed-login delay: nothing here times it."""
    conf = config.load()
    conf.update({"auth": {"type": "questsync.radicale_auth", "delay": "0"},
                 "storage": {"type": "questsync.radicale_storage"},
                 "rights": {"type": "owner_only"}, "web": {"type": "none"}},
                "test", privileged=True)
    app = Application(conf)

    def call(user, password, path="/", depth="0"):
        creds = base64.b64encode(("%s:%s" % (user, password)).encode()).decode()
        env = {"REQUEST_METHOD": "PROPFIND", "PATH_INFO": path, "SCRIPT_NAME": "",
               "QUERY_STRING": "", "SERVER_NAME": "localhost", "SERVER_PORT": "5232",
               "SERVER_PROTOCOL": "HTTP/1.1", "REMOTE_ADDR": "127.0.0.1",
               "wsgi.url_scheme": "http", "wsgi.input": io.BytesIO(b""),
               "wsgi.errors": sys.stderr, "CONTENT_LENGTH": "0", "HTTP_DEPTH": depth,
               "HTTP_AUTHORIZATION": "Basic " + creds}
        out = {}
        b"".join(app(env, lambda status, hdrs, *a: out.update(
            status=int(status.split()[0]))))
        return out["status"]

    return call


@pytest.fixture
def spies(monkeypatch):
    """The logins Radicale passed on to QuestSync, and the User IDs a
    HabiticaClient was built for: none means nothing was sent."""
    seen = {"login": [], "client": []}
    real_login, real_client = radicale_auth.Auth._login, radicale_auth.HabiticaClient

    def spy_login(self, login, password):
        seen["login"].append(login)
        return real_login(self, login, password)

    def spy_client(*args, **kwargs):
        seen["client"].append(args[0] if args else kwargs.get("user_id"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(radicale_auth.Auth, "_login", spy_login)
    monkeypatch.setattr(radicale_auth, "HabiticaClient", spy_client)
    return seen


@pytest.fixture
def logs(caplog):
    """Everything logged, at any level, whatever level Radicale's own logging
    setup left its logger at."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="radicale")
    return caplog


def logged(caplog):
    """Every captured line, tracebacks included."""
    return caplog.text + "".join(
        "".join(traceback.format_exception(*r.exc_info))
        for r in caplog.records if r.exc_info)


def errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def auth_checks():
    return [e for e in fh.LOG if e["path"] == "/user" and e["query"].get("userFields") == "_id"]


def test_what_a_user_id_or_token_can_be():
    assert credential_ok("0b1c2d3e-aaaa-4bbb-8ccc-0123456789ab")
    assert credential_ok("0B1C2D3E-AAAA-4BBB-8CCC-0123456789AB")
    for bad in ("", None, " x", "x ", "a b", "x\n", "x\x00", "x\x7f", "x\u00e9", "\u200bx"):
        assert not credential_ok(bad)


@pytest.mark.parametrize("pasted", [
    " " + TOKEN, TOKEN + "\n", TOKEN + "\r\n", "\n" + TOKEN, "\t" + TOKEN + " ",
    "\u00a0" + TOKEN + "\u00a0",                    # no-break spaces, from a web page
])
def test_whitespace_around_a_pasted_token_is_dropped(login, logs, pasted):
    # One request that logs in and syncs: the fake takes the bare token only.
    assert login(USER, pasted, TODOS, "1") == 207
    assert len(auth_checks()) == 1
    assert any(e["path"] == "/tasks/user" for e in fh.LOG)
    assert TOKEN not in logged(logs)
    assert not errors(logs)


def test_a_pasted_token_shares_the_cached_login_of_the_bare_one(login):
    assert login(USER, TOKEN) == 207
    assert login(USER, TOKEN + "\n", TODOS, "1") == 207     # and syncs with it
    assert len(auth_checks()) == 1              # the second one came from the cache


@pytest.mark.parametrize("token", [
    HEAD + "\n" + TAIL, HEAD + "\r\n" + TAIL, HEAD + " " + TAIL, HEAD + "\t" + TAIL,
    HEAD + "\x00" + TAIL, HEAD + "\x7f" + TAIL, "\u200b" + HEAD + TAIL,
    HEAD + "\u2603" + TAIL, HEAD + "\u00e9" + TAIL,
])
def test_a_token_that_cant_be_one_is_refused_without_a_call(login, logs, spies, token):
    assert login(USER, token) == 401
    assert spies["login"] == [USER]             # QuestSync saw it,
    assert spies["client"] == []                # and sent nothing
    text = logged(logs)
    assert HEAD not in text and TAIL not in text
    assert not errors(logs)


@pytest.mark.parametrize("user", [
    " " + USER, USER[:4] + " " + USER[4:], USER + "\u00a0", USER + "\u00e9",
])
def test_a_user_id_that_cant_be_one_is_refused_without_a_call(login, logs, spies, user):
    assert login(user, TOKEN) == 401            # (a leading space used to answer 500)
    assert spies["login"] == [user]             # Radicale passed it on as is,
    assert spies["client"] == []                # QuestSync sent nothing
    assert not errors(logs)


def test_a_bad_client_author_fails_loudly_not_as_a_wrong_token(login, logs, monkeypatch):
    # x-client is the server's own header (QUESTSYNC_CLIENT_AUTHOR): if it
    # can't be sent, logins fail as a server error, not as everyone's wrong token.
    monkeypatch.setattr(radicale_auth, "_AUTHOR", "author-id\n")
    assert login(USER, TOKEN) == 500
    assert errors(logs)
    assert TOKEN not in logged(logs)
    assert USER not in radicale_auth._cache     # no failed login cached


def test_an_unreachable_habitica_answers_500_not_401(login, monkeypatch):
    with socket.socket() as s:                  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(radicale_auth, "_BASE", "http://127.0.0.1:%d/api/v3" % port)
    assert login(USER, TOKEN) == 500            # an outage, not a wrong token
    assert USER not in radicale_auth._cache


@pytest.mark.parametrize("token", [
    " " + HEAD + TAIL, HEAD + TAIL + "\n", HEAD + "\r\n" + TAIL, HEAD + " " + TAIL,
    HEAD + "\x00" + TAIL, HEAD + "\u2603" + TAIL,
])
def test_the_client_never_puts_such_a_token_in_a_header(habitica, token):
    # Whoever builds the client (radicale_auth refuses these first): nothing is
    # sent, and the error names the call, never the value.
    client = HabiticaClient(USER, token, base_url=habitica, max_retries=0)
    with pytest.raises(HabiticaError) as info:
        client.list_tasks("todos")
    err = info.value
    shown = "".join(traceback.format_exception(err)) + repr(err)
    assert HEAD not in shown and TAIL not in shown
    assert err.__cause__ is None and err.__context__ is None
    assert "GET /tasks/user" in str(err)
    assert client.validate() is False           # a token that can't be sent is no login
    assert fh.LOG == []                         # (requests would send an inner space or NUL)
