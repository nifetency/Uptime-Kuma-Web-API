"""Uptime Kuma connections: shared between requests, and the API stays up while
Kuma is slow.

These tests run the app in uvicorn with a fake, slow Kuma client and check
that:

- slow Kuma calls run side by side and don't hold up other requests,
- connections stay open, logged in, and later requests reuse them,
- no more than KUMA_MAX_CONNECTIONS are open at once,
- broken, failed and expired connections are closed, not reused.

Run from the repository root: python -m pytest tests
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ["KUMA_MAX_CONNECTIONS"] = "3"
os.environ["KUMA_MAX_OPENING"] = "2"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import uvicorn  # noqa: E402

KUMA_CALL = 0.5  # seconds each fake Kuma call blocks
BROKEN = 998  # monitor id whose call drops the connection
FAILS = 999  # monitor id whose call fails unexpectedly


class FakeSio:
    def __init__(self):
        self.connected = True
        self.reconnection = True
        self.timeouts = []
        self.login_timeouts = []

    def call(self, event, data=None, namespace=None, timeout=60):
        if event == "loginByToken":
            self.login_timeouts.append(timeout)
            return FakeKuma.login(data)
        self.timeouts.append(timeout)
        return {}


class FakeKuma:
    lock = threading.Lock()
    open = most_open = connected = disconnected = logins = 0
    logging_in = most_logging_in = 0

    @classmethod
    def login(cls, token):
        """Kuma's loginByToken. Token "slow" never gets an answer in time;
        "slowish" takes a while, so logins overlap."""
        from socketio.exceptions import TimeoutError as KumaTimeout

        if token == "slow":
            raise KumaTimeout()
        with cls.lock:
            cls.logins += 1
            cls.logging_in += 1
            cls.most_logging_in = max(cls.most_logging_in, cls.logging_in)
        time.sleep(0.3 if token == "slowish" else 0.05)
        with cls.lock:
            cls.logging_in -= 1
        return {"ok": True}

    def __init__(self, url, timeout=10):
        from uptime_kuma_api import Event

        self.sio = FakeSio()
        self._event_data = {e: None for e in Event}  # Kuma never pushes any
        with FakeKuma.lock:
            FakeKuma.open += 1
            FakeKuma.connected += 1
            FakeKuma.most_open = max(FakeKuma.most_open, FakeKuma.open)

    def get_monitor_beats(self, monitor_id, hours):
        if monitor_id == BROKEN:
            self.sio.connected = False
            raise ConnectionError("connection lost")
        if monitor_id == FAILS:
            raise TimeoutError("no answer")
        time.sleep(KUMA_CALL)  # blocks, like the real client
        return [{"monitor_id": monitor_id, "status": 1}]

    # The library's own wait, which never gives up; _settle_in replaces it.
    from uptime_kuma_api import UptimeKumaApi as _Real
    _get_event_data = _Real._get_event_data
    del _Real

    def get_monitors(self):
        """Like the library: waits for the monitor list Kuma pushes."""
        from uptime_kuma_api import Event

        return self._get_event_data(Event.MONITOR_LIST)

    def disconnect(self):
        with FakeKuma.lock:
            FakeKuma.open -= 1
            FakeKuma.disconnected += 1


@pytest.fixture(scope="module")
def server():
    import utils.kuma as kuma

    kuma.UptimeKumaApi = FakeKuma
    from main import app
    from utils.security import create_access_token

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    # lifespan off: no user database needed for these routes.
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)

    def token(sub):
        tok = create_access_token(sub)
        return tok.decode() if isinstance(tok, bytes) else tok  # PyJWT 1.x

    yield f"http://127.0.0.1:{port}", token
    srv.should_exit = True
    t.join(5)


@pytest.fixture
def pool(server):
    """The app's pool, emptied, with the fake's counters reset."""
    import utils.kuma as kuma

    p = kuma.pool
    for cs in p.idle.values():
        for c in cs:
            c.api.disconnect()
    p.open -= sum(len(cs) for cs in p.idle.values())
    p.idle.clear()
    p.opened = p.reused = 0
    p.idle_timeout, p.max_age = 60, 600
    # No backoff unless a test asks for it: several break connections on purpose.
    p.backoff, p.backoff_max, p.failures, p.not_before = 0, 30, 0, 0.0
    FakeKuma.open = FakeKuma.most_open = FakeKuma.connected = FakeKuma.disconnected = FakeKuma.logins = 0
    FakeKuma.logging_in = FakeKuma.most_logging_in = 0
    wait = p.wait
    yield p
    p.idle_timeout, p.max_age, p.wait = 60, 600, wait
    p.backoff, p.failures, p.not_before = 0, 0, 0.0


def get(url, token=None):
    req = urllib.request.Request(url, headers={"X-Forwarded-Proto": "https"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


def beats(base, token, ids, workers):
    with ThreadPoolExecutor(workers) as p:
        return list(p.map(lambda i: get(f"{base}/monitors/{i}/beats", token), ids))


def settle(cond, timeout=2.0):
    """A connection goes back to the pool (or is closed) just after the
    response is sent: wait for it."""
    end = time.monotonic() + timeout
    while not cond() and time.monotonic() < end:
        time.sleep(0.02)
    return cond()


def test_slow_kuma_calls_run_side_by_side(server, pool):
    base, token = server
    start = time.monotonic()
    results = beats(base, token("kuma-token"), range(1, 4), 3)
    took = time.monotonic() - start

    assert [s for s, _ in results] == [200, 200, 200]
    assert results[1][1] == {"monitor_beats": [{"monitor_id": 2, "status": True, "status_code": 1}]}
    # Side by side: about one call's time, not three.
    assert took < 2 * KUMA_CALL, took


def test_connections_are_kept_and_reused(server, pool):
    base, token = server
    tok = token("kuma-token")
    beats(base, tok, range(1, 4), 3)
    assert FakeKuma.connected == FakeKuma.logins == 3
    assert FakeKuma.disconnected == 0 and pool.open == 3

    # Later requests take the open connections: no new connection or login.
    results = beats(base, tok, range(1, 13), 3)
    assert all(s == 200 for s, _ in results)
    assert FakeKuma.connected == FakeKuma.logins == 3
    assert pool.reused == 12 and pool.open == 3


def test_other_requests_are_answered_while_kuma_is_slow(server, pool):
    base, token = server
    tok = token("kuma-token")
    assert get(f"{base}/openapi.json")[0] == 200  # built on first use
    with ThreadPoolExecutor(4) as ex:
        busy = [ex.submit(get, f"{base}/monitors/{i}/beats", tok) for i in range(1, 4)]
        time.sleep(0.15)  # the beats requests are now waiting on Kuma
        start = time.monotonic()
        status, _ = get(f"{base}/openapi.json")
        assert status == 200
        # The event loop is free: answered well before the Kuma calls end.
        assert time.monotonic() - start < KUMA_CALL / 2
        for f in busy:
            assert f.result()[0] == 200


def test_connections_are_capped(server, pool):
    base, token = server
    start = time.monotonic()
    results = beats(base, token("kuma-token"), range(1, 10), 9)
    took = time.monotonic() - start

    assert all(s == 200 for s, _ in results)
    # KUMA_MAX_CONNECTIONS=3: never more than 3 open; 9 requests take 3 rounds.
    assert FakeKuma.most_open == 3 and FakeKuma.connected == 3
    assert took >= 3 * KUMA_CALL


def test_broken_and_failed_connections_are_closed(server, pool):
    base, token = server
    tok = token("kuma-token")
    assert get(f"{base}/monitors/{BROKEN}/beats", tok)[0] == 500
    assert get(f"{base}/monitors/{FAILS}/beats", tok)[0] == 500
    # Neither connection went back to the pool.
    assert settle(lambda: FakeKuma.disconnected == 2)
    assert FakeKuma.connected == 2 and pool.open == 0 and not pool.idle

    # A connection Kuma dropped while idle is replaced.
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert settle(lambda: pool.idle)
    next(iter(pool.idle.values()))[0].api.sio.connected = False
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert FakeKuma.connected == 4 and pool.reused == 0
    assert settle(lambda: FakeKuma.disconnected == 3) and pool.open == 1


def test_idle_and_old_connections_are_closed(server, pool):
    base, token = server
    tok = token("kuma-token")
    pool.idle_timeout = 0.3
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    time.sleep(0.4)
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert FakeKuma.connected == 2 and pool.reused == 0
    assert settle(lambda: FakeKuma.disconnected == 1)

    # Open longer than max_age: the idle one is not taken, and the new one is
    # closed when it comes back, though it was busy all along.
    pool.idle_timeout, pool.max_age = 60, 0.2
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert FakeKuma.connected == 3
    assert settle(lambda: FakeKuma.disconnected == 3) and pool.open == 0


def test_idle_connections_make_room_for_other_tokens(server, pool):
    base, token = server
    beats(base, token("token-a"), range(1, 4), 3)
    assert pool.open == 3
    # Another Kuma token: its connections replace token-a's idle ones.
    results = beats(base, token("token-b"), range(1, 3), 2)
    assert all(s == 200 for s, _ in results)
    assert settle(lambda: len(pool.idle.get("token:token-b", [])) == 2)
    assert FakeKuma.most_open == 3 and pool.open == 3
    assert len(pool.idle["token:token-a"]) == 1


def test_connections_do_not_reconnect_and_calls_time_out(server, pool):
    """A socket python-socketio reconnects by itself is not logged in, and a
    call on a dropped socket would wait 60 s for an answer."""
    from config import settings

    base, token = server
    assert get(f"{base}/monitors/1/beats", token("kuma-token"))[0] == 200
    assert settle(lambda: pool.idle)
    api = next(iter(pool.idle.values()))[0].api
    assert api.sio.reconnection is False
    api.sio.call("getMonitorBeats", {})
    api.sio.call("getMonitorBeats", {}, timeout=5)
    assert api.sio.timeouts == [settings.KUMA_CALL_TIMEOUT, 5]


def test_logins_have_their_own_time_limit(server, pool):
    from config import settings

    base, token = server
    assert get(f"{base}/monitors/1/beats", token("kuma-token"))[0] == 200
    assert settle(lambda: pool.idle)
    api = next(iter(pool.idle.values()))[0].api
    assert api.sio.login_timeouts == [settings.KUMA_LOGIN_TIMEOUT]
    assert settings.KUMA_LOGIN_TIMEOUT > settings.KUMA_CALL_TIMEOUT


def test_a_login_kuma_does_not_answer_is_a_504(server, pool):
    base, token = server
    assert get(f"{base}/monitors/1/beats", token("slow"))[0] == 504
    assert settle(lambda: FakeKuma.disconnected == 1)
    assert pool.open == 0 and not pool.idle


def test_new_connections_open_two_at_a_time(server, pool):
    """A burst on a cold pool: KUMA_MAX_OPENING=2 logins at once, not 3."""
    base, token = server
    results = beats(base, token("slowish"), range(1, 4), 3)
    assert all(s == 200 for s, _ in results)
    assert FakeKuma.most_logging_in == 2
    assert FakeKuma.most_open <= 3


def test_waits_kuma_never_answers_give_back_their_slots(server, pool, monkeypatch):
    """The outage: get_monitors waited forever for a monitor list Kuma never
    sent, each such request kept its connection slot, and once all
    KUMA_MAX_CONNECTIONS were held every request got 503 until a restart."""
    from config import settings

    monkeypatch.setattr(settings, "KUMA_CALL_TIMEOUT", 0.3)
    base, token = server
    tok = token("kuma-token")
    start = time.monotonic()
    with ThreadPoolExecutor(3) as ex:
        results = list(ex.map(lambda _: get(f"{base}/monitors", tok), range(3)))
    assert [s for s, _ in results] == [500, 500, 500]
    assert time.monotonic() - start < 2, "the waits did not give up"
    # The stuck connections are closed, not kept: the slots are free again.
    assert settle(lambda: FakeKuma.disconnected == 3)
    assert pool.open == 0 and not pool.idle
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200


def test_batch_beats_answer_from_pushed_data_without_calling_kuma(server, pool):
    from datetime import datetime, timedelta, timezone

    base, token = server
    tok = token("kuma-token")
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert settle(lambda: pool.idle)
    api = next(iter(pool.idle.values()))[0].api
    recent = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    api._event_data.update({
        "monitorList": {"1": {"id": 1}, "2": {"id": 2}},
        "heartbeatList": [{"id": "1", "data": [{"status": 1, "time": recent}], "bool": True},
                          {"id": "2", "data": [], "bool": True}],
    })
    calls = len(api.sio.timeouts)

    status, body = get(f"{base}/monitors/beats?hours=1", tok)
    assert status == 200, body
    assert body["monitor_beats"]["1"][0]["time"] == recent
    assert body["monitor_beats"]["2"] == [] and body["partial"] == [] and body["not_found"] == []
    assert len(api.sio.timeouts) == calls  # nothing asked of Kuma
    assert pool.reused == 1

    assert get(f"{base}/monitors/beats?ids=1,x", tok)[0] == 422


def test_clients_that_hang_up_do_not_take_slots_with_them(server, pool):
    """The second outage: nife gives up on a request after 15 s, before a
    slow Kuma call's 20 s. The request is cancelled when the client hangs up,
    and the cancellation landed while its connection was being closed, so its
    slot was never given back. After KUMA_MAX_CONNECTIONS of them, every
    request waited for a slot until it got a 503."""
    base, token = server
    tok = token("kuma-token")

    def hang_up(i):
        req = urllib.request.Request(f"{base}/monitors/{i}/beats", headers={
            "X-Forwarded-Proto": "https", "Authorization": f"Bearer {tok}"})
        try:
            urllib.request.urlopen(req, timeout=KUMA_CALL / 5)  # gives up mid-call
        except Exception:
            pass

    for _ in range(2):  # more hang-ups than the pool has slots (3)
        with ThreadPoolExecutor(3) as ex:
            list(ex.map(hang_up, range(1, 4)))
        time.sleep(KUMA_CALL + 0.2)  # the calls end; the requests are cancelled

    assert settle(lambda: pool._slots._value == 3), pool._slots._value
    start = time.monotonic()
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert time.monotonic() - start < 2 * KUMA_CALL


def test_new_connections_back_off_after_kuma_fails(server, pool):
    """A dropped connection holds back the next new one; a success ends it."""
    base, token = server
    tok = token("kuma-token")
    pool.backoff = 0.4
    assert get(f"{base}/monitors/{BROKEN}/beats", tok)[0] == 500
    assert settle(lambda: pool.failures == 1)

    start = time.monotonic()
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert time.monotonic() - start >= 0.4 + KUMA_CALL
    assert settle(lambda: pool.failures == 0) and pool.not_before == 0


def test_each_success_takes_one_failure_off(pool):
    pool.backoff = 1
    for _ in range(3):
        pool._failed("test")
    pool._succeeded()
    assert pool.failures == 2 and pool.not_before > 0
    pool._succeeded()
    pool._succeeded()
    assert pool.failures == 0 and pool.not_before == 0


def test_backoff_doubles_up_to_its_maximum(pool):
    pool.backoff, pool.backoff_max = 1, 3
    for n, most in ((1, 1), (2, 2), (3, 3), (4, 3)):
        before = time.monotonic()
        pool.not_before = 0.0
        pool._failed("test")
        delay = pool.not_before - before
        assert pool.failures == n
        assert most <= delay <= most * 1.25 + 0.05, (n, delay)


def test_a_long_backoff_answers_503_without_opening_a_connection(server, pool):
    base, token = server
    tok = token("kuma-token")
    pool.backoff = 5  # more than a request sleeps for (2 s)
    pool._failed("test")
    req = urllib.request.Request(f"{base}/monitors/1/beats",
                                 headers={"X-Forwarded-Proto": "https", "Authorization": f"Bearer {tok}"})
    start = time.monotonic()
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 503
    assert 5 <= int(e.value.headers["Retry-After"]) <= 7
    assert time.monotonic() - start < 0.5  # at once, not after waiting
    assert FakeKuma.connected == FakeKuma.logins == 0


def test_working_idle_connections_serve_during_backoff(server, pool):
    base, token = server
    tok = token("kuma-token")
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert settle(lambda: pool.idle)
    pool.backoff = 5
    pool._failed("test")
    assert get(f"{base}/monitors/1/beats", tok)[0] == 200
    assert FakeKuma.connected == 1 and pool.reused == 1
    assert settle(lambda: pool.failures == 0)


def test_a_wrong_token_is_not_kuma_trouble():
    from fastapi import HTTPException
    from uptime_kuma_api import UptimeKumaException
    import utils.kuma as kuma

    assert not kuma._is_kuma_trouble(UptimeKumaException("Invalid token"))
    assert kuma._is_kuma_trouble(HTTPException(504))
    assert not kuma._is_kuma_trouble(HTTPException(401))
    assert kuma._is_kuma_trouble(ConnectionError())


def kuma_jwt(username, h="hash-1", nonce=0):
    """A token shaped like Uptime Kuma's (header.payload.signature)."""
    import base64

    def part(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'HS256'})}.{part({'username': username, 'h': h, 'iat': nonce})}.sig{nonce}"


def test_pool_key_is_the_kuma_user():
    import utils.kuma as kuma

    assert kuma.pool_key(kuma_jwt("admin", nonce=1)) == kuma.pool_key(kuma_jwt("admin", nonce=2))
    assert kuma.pool_key(kuma_jwt("admin")) != kuma.pool_key(kuma_jwt("other"))
    assert kuma.pool_key(kuma_jwt("admin", h="old")) != kuma.pool_key(kuma_jwt("admin", h="new"))
    assert kuma.pool_key("not-a-jwt") == "token:not-a-jwt"
    assert kuma.pool_key("a.!!!.c").startswith("token:")


def test_tokens_of_the_same_user_share_connections(server, pool):
    """nife and express-backend each keep a token of their own: taking turns
    must not log in again each time (7 December: 16-31 logins a minute)."""
    base, token = server
    nife, express = token(kuma_jwt("admin", nonce=1)), token(kuma_jwt("admin", nonce=2))
    for _ in range(4):
        assert get(f"{base}/monitors/1/beats", nife)[0] == 200
        assert get(f"{base}/monitors/1/beats", express)[0] == 200
    assert FakeKuma.connected == FakeKuma.logins == 1
    assert pool.reused == 7

    # Another user, or a token from before a password change, logs in itself.
    assert get(f"{base}/monitors/1/beats", token(kuma_jwt("other")))[0] == 200
    assert get(f"{base}/monitors/1/beats", token(kuma_jwt("admin", h="old-password")))[0] == 200
    assert FakeKuma.logins == 3
