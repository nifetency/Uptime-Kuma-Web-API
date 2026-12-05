"""The API stays up while Uptime Kuma calls are slow.

uptime_kuma_api blocks while it waits for Kuma. When the routes were async,
that stalled the event loop: gunicorn's heartbeat stopped and the worker was
killed under load (a beats request per monitored app). These tests run the app
in uvicorn with a fake, slow Kuma client and check that:

- slow Kuma calls run side by side and don't hold up other requests,
- each request's Kuma connection is closed afterwards,
- no more than KUMA_MAX_CONNECTIONS connections are open at once.

Run from the repository root: python -m pytest tests
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ["KUMA_MAX_CONNECTIONS"] = "3"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import uvicorn  # noqa: E402

KUMA_CALL = 0.5  # seconds each fake Kuma call blocks


class FakeKuma:
    lock = threading.Lock()
    open = 0
    most_open = 0
    connected = 0
    disconnected = 0

    def __init__(self, url):
        with FakeKuma.lock:
            FakeKuma.open += 1
            FakeKuma.connected += 1
            FakeKuma.most_open = max(FakeKuma.most_open, FakeKuma.open)

    def login_by_token(self, token):
        time.sleep(0.05)

    def get_monitor_beats(self, monitor_id, hours):
        time.sleep(KUMA_CALL)  # blocks, like the real client
        return [{"monitor_id": monitor_id, "status": 1}]

    def disconnect(self):
        with FakeKuma.lock:
            FakeKuma.open -= 1
            FakeKuma.disconnected += 1

    @classmethod
    def reset(cls):
        cls.open = cls.most_open = cls.connected = cls.disconnected = 0


@pytest.fixture(scope="module")
def server():
    import utils.deps as deps

    deps.UptimeKumaApi = FakeKuma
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
    token = create_access_token("kuma-token")
    if isinstance(token, bytes):  # PyJWT 1.x
        token = token.decode()
    yield f"http://127.0.0.1:{port}", token
    srv.should_exit = True
    t.join(5)


def get(url, token=None):
    req = urllib.request.Request(url, headers={"X-Forwarded-Proto": "https"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, json.loads(resp.read() or b"null")


def test_slow_kuma_calls_run_side_by_side_and_close(server):
    base, token = server
    FakeKuma.reset()
    start = time.monotonic()
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda i: get(f"{base}/monitors/{i}/beats", token), range(1, 4)))
    took = time.monotonic() - start

    assert [s for s, _ in results] == [200, 200, 200]
    assert results[1][1] == {"monitor_beats": [{"monitor_id": 2, "status": 1}]}
    # Side by side: about one call's time, not three.
    assert took < 2 * KUMA_CALL, took
    assert FakeKuma.connected == FakeKuma.disconnected == 3
    assert FakeKuma.open == 0


def test_other_requests_are_answered_while_kuma_is_slow(server):
    base, token = server
    FakeKuma.reset()
    with ThreadPoolExecutor(4) as pool:
        busy = [pool.submit(get, f"{base}/monitors/{i}/beats", token) for i in range(1, 4)]
        time.sleep(0.15)  # the beats requests are now waiting on Kuma
        start = time.monotonic()
        req = urllib.request.Request(f"{base}/openapi.json", headers={"X-Forwarded-Proto": "https"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        # The event loop is free: answered well before the Kuma calls end.
        assert time.monotonic() - start < KUMA_CALL / 2
        for f in busy:
            assert f.result()[0] == 200


def test_connections_are_capped(server):
    base, token = server
    FakeKuma.reset()
    start = time.monotonic()
    with ThreadPoolExecutor(9) as pool:
        results = list(pool.map(lambda i: get(f"{base}/monitors/{i}/beats", token), range(1, 10)))
    took = time.monotonic() - start

    assert all(s == 200 for s, _ in results)
    # KUMA_MAX_CONNECTIONS=3: never more than 3 open; 9 requests take 3 rounds.
    assert FakeKuma.most_open == 3
    assert took >= 3 * KUMA_CALL
    assert FakeKuma.connected == FakeKuma.disconnected == 9
