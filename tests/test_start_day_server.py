"""Start My Day under Radicale's own (built-in) server. Two kinds of Daily
change are invisible to a pending start until it says otherwise: one waiting
for a connection slot ([server] max_connections), before auth; and one whose
body is still arriving, after auth but before storage."""
import base64
import http.client
import socket
import threading
import time

import pytest
import radicale.server
from radicale import config

import fake_habitica as fh
from questsync import credstore, radicale_auth, radicale_storage
from test_start_day import MEDITATE, NOW, TOKEN, USER, VHREF, vtodo

TODO = "t0000000-0000-4000-8000-000000000001"
DAILYS = "/%s/dailys/" % USER


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _auth():
    return "Basic " + base64.b64encode(("%s:%s" % (USER, TOKEN)).encode()).decode()


def _req(port, method, path, body="", **headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    hdrs = {"Authorization": _auth()}
    hdrs.update(headers)
    conn.request(method, path, body=body.encode(), headers=hdrs)
    resp = conn.getresponse()
    resp.read()
    conn.close()
    return resp.status


def _slow_body_put(port, path, body, pause):
    """A PUT whose body comes `pause` seconds after its headers: a client
    waiting for the 100-continue that the built-in (HTTP/1.0) server never
    sends, or a body segment delayed on a mobile link."""
    raw = body.encode()
    head = ("PUT %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAuthorization: %s\r\n"
            "Content-Type: text/calendar\r\nContent-Length: %d\r\n"
            "Expect: 100-continue\r\n\r\n" % (path, port, _auth(), len(raw)))
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(head.encode())
        time.sleep(pause)
        s.sendall(raw)
        resp = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            resp += chunk
    return int(resp.split(b" ", 2)[1])


@pytest.fixture
def server(monkeypatch, request):
    """Radicale's built-in server, with [server] max_connections = the param,
    against the fake Habitica; `server.seen_full` records _server_full()."""
    hab = fh.serve(0)
    base = "http://127.0.0.1:%d/api/v3" % hab.server_address[1]
    monkeypatch.setenv("HABITICA_BASE_URL", base)
    monkeypatch.setenv("QUESTSYNC_CACHE_TTL", "0")
    monkeypatch.setenv("QUESTSYNC_START_DAY_DELAY", "0.5")
    monkeypatch.setenv("QUESTSYNC_START_DAY_USERS", USER)
    monkeypatch.setattr(radicale_auth, "_BASE", base)
    monkeypatch.setattr(radicale_storage, "_utcnow", lambda: NOW)
    radicale_auth._cache.clear()
    radicale_auth._ok.clear()
    credstore._reset_day_state()
    seen_full = []
    real_full = radicale_storage.Storage._server_full

    def spy(self):
        full = real_full(self)
        seen_full.append(full)
        return full
    monkeypatch.setattr(radicale_storage.Storage, "_server_full", spy)
    port = _free_port()
    conf = config.load()
    conf.update({"server": {"hosts": "127.0.0.1:%d" % port,
                            "max_connections": request.param},
                 "auth": {"type": "questsync.radicale_auth"},
                 "storage": {"type": "questsync.radicale_storage"},
                 "rights": {"type": "owner_only"}, "web": {"type": "none"}},
                "test", privileged=True)
    stop_r, stop_w = socket.socketpair()
    srv = threading.Thread(target=radicale.server.serve, args=(conf, stop_r), daemon=True)
    srv.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)

    class Server:
        pass
    handle = Server()
    handle.port, handle.seen_full, handle.limit = port, seen_full, request.param
    yield handle
    stop_w.close()
    srv.join(10)
    hab.shutdown()


def _tick_the_item(port):
    st = _req(port, "PUT", DAILYS + VHREF, vtodo(VHREF[:-4], "Start My Day", "COMPLETED"),
              **{"Content-Type": "text/calendar"})
    assert st in (201, 204)


def _started_without_damage():
    deadline = time.time() + 10
    while fh.STATE["cron_calls"] == 0 and time.time() < deadline:
        time.sleep(0.1)
    time.sleep(0.5)
    assert fh.STATE["cron_calls"] == 1
    assert "Meditate" not in fh.STATE["damage"]              # it waited for the tick
    assert ("Meditate", "yesterday") in fh.STATE["credited"]


@pytest.mark.parametrize("server", ["2", "0"], indirect=True)   # 0 = no limit
def test_a_daily_tick_waiting_for_a_slot_holds_the_start(server):
    with fh._lock:                       # a To-Do on the same account
        fh.STATE["tasks"][TODO] = dict(type="todo", text="Pay rent", completed=False,
                                       _id=TODO, id=TODO, userId=USER, priority=1,
                                       checklist=[], tags=[], dueToday=False,
                                       createdAt="2026-12-01T08:00:00.000Z",
                                       updatedAt="2026-12-01T08:00:00.000Z")
    _tick_the_item(server.port)
    fh.STATE["score_delay"] = 3.0                            # slow To-Do ticks hold the slots
    slow = [threading.Thread(target=_req, args=(
        server.port, "PUT", "/%s/todos/%s.ics" % (USER, TODO),
        vtodo(TODO, "Pay rent", "COMPLETED")), kwargs={"Content-Type": "text/calendar"})
        for _ in range(2)]
    for t in slow:
        t.start()
    time.sleep(0.2)
    tick = threading.Thread(target=_req, args=(                 # then the Meditate tick
        server.port, "PUT", DAILYS + MEDITATE, vtodo(MEDITATE[:-4], "Meditate", "COMPLETED")),
        kwargs={"Content-Type": "text/calendar"})
    tick.start()
    for t in slow + [tick]:
        t.join(20)
    _started_without_damage()
    if server.limit != "0":
        assert any(server.seen_full)         # Radicale's own request threads were counted


@pytest.mark.parametrize("server", ["32"], indirect=True)
def test_a_daily_tick_whose_body_is_still_arriving_holds_the_start(server):
    _tick_the_item(server.port)
    time.sleep(0.3)                      # the quiet period (0.5 s) ends while it uploads
    status = _slow_body_put(server.port, DAILYS + MEDITATE,
                            vtodo(MEDITATE[:-4], "Meditate", "COMPLETED"), 1.5)
    assert status in (201, 204)
    _started_without_damage()


def test_the_image_config_leaves_connection_headroom():
    import configparser
    import pathlib
    conf = configparser.ConfigParser()
    conf.read(pathlib.Path(__file__).resolve().parent.parent / "radicale" / "config")
    assert conf.getint("server", "max_connections") >= 32
