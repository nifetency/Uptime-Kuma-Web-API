"""Traceroutes to the monitors' hosts: parsing, the cache, and the endpoints.

traceroute itself is replaced by a fake; the monitor list goes in through
uptime_kuma_api's own handler, as Kuma's push would put it there.

Run from the repository root: python -m pytest tests
"""
import os
import sys
import threading
import time

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from fastapi import HTTPException  # noqa: E402
from uptime_kuma_api import Event, UptimeKumaApi  # noqa: E402

OUTPUT = """traceroute to example.gov.in (203.0.113.7), 30 hops max, 60 byte packets
 1  172.17.0.1  0.119 ms
 2  10.0.0.1  4.210 ms
 3  *
 4  198.51.100.9  180.500 ms !H
 5  203.0.113.7  181.002 ms
"""


def test_parse_reads_hops_losses_and_the_destination():
    from utils.traceroute import parse

    dest, hops = parse(OUTPUT)
    assert dest == "203.0.113.7"
    assert [h["hop"] for h in hops] == [1, 2, 3, 4, 5]
    assert hops[0] == {"hop": 1, "ip": "172.17.0.1", "rtt_ms": 0.119, "loss": 0.0}
    assert hops[2] == {"hop": 3, "ip": None, "rtt_ms": None, "loss": 1.0}
    assert hops[3]["rtt_ms"] == 180.5


def test_problem_hop_is_the_first_silent_or_much_slower_hop():
    from utils.traceroute import parse, problem_hop

    assert problem_hop(parse(OUTPUT)[1]) == 3
    jump = parse(" 1  10.0.0.1  2.0 ms\n 2  10.0.0.2  3.0 ms\n 3  10.0.0.3  120.0 ms\n")[1]
    assert problem_hop(jump) == 3
    clean = parse(" 1  10.0.0.1  2.0 ms\n 2  10.0.0.2  30.0 ms\n")[1]
    assert problem_hop(clean) is None


def test_silent_hops_after_the_last_answer_are_not_a_problem():
    # Many hosts drop traceroute probes and still serve: no answer from
    # anything after hop 2 says nothing about the path.
    from utils.traceroute import parse, problem_hop

    hops = parse(" 1  10.0.0.1  2.0 ms\n 2  10.0.0.2  3.0 ms\n 3  *\n 4  *\n")[1]
    assert problem_hop(hops) is None


@pytest.mark.parametrize("monitor,host", [
    ({"type": "http", "url": "https://sevasindhu.karnataka.gov.in/path?q=1"}, "sevasindhu.karnataka.gov.in"),
    ({"type": "keyword", "url": "http://10.1.2.3:8080/health"}, "10.1.2.3"),
    ({"type": "http", "url": "http://[2001:db8::1]:80/"}, "2001:db8::1"),
    ({"type": "port", "hostname": "db.internal", "port": 5432}, "db.internal"),
    ({"type": "ping", "hostname": "8.8.8.8"}, "8.8.8.8"),
    ({"type": "push"}, None),
    ({"type": "group"}, None),
    ({"type": "ping", "hostname": "-f"}, None),
    ({"type": "ping", "hostname": "a b; rm -rf /"}, None),
])
def test_monitor_host(monitor, host):
    from utils.traceroute import monitor_host

    assert monitor_host(monitor) == host


@pytest.fixture
def settings(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "TRACEROUTE_INTERVAL", 300)
    monkeypatch.setattr(settings, "TRACEROUTE_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "TRACEROUTE_MAX_HOPS", 3)
    monkeypatch.setattr(settings, "TRACEROUTE_WAIT", 1)
    monkeypatch.setattr(settings, "KUMA_CALL_TIMEOUT", 0.3)
    return settings


class FakeRunner:
    def __init__(self, block=False):
        self.calls = []
        self.release = threading.Event()
        if not block:
            self.release.set()

    def __call__(self, host):
        self.calls.append(host)
        self.release.wait(5)
        return {"host": host, "sampled_at": "2026-12-11T12:00:00Z", "reached": True,
                "problem_hop": None, "hops": [{"hop": 1, "ip": "10.0.0.1", "rtt_ms": 1.0, "loss": 0.0}],
                "error": None}


def wait_until(cond, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_refresh_traces_each_stale_host_once(settings):
    from utils.traceroute import Tracer

    runner = FakeRunner(block=True)
    t = Tracer(runner)
    assert sorted(t.refresh(["a", "b", "a"])) == ["a", "b"]
    # Already running: not started again.
    assert t.refresh(["a", "b"]) == []
    runner.release.set()
    assert wait_until(lambda: t.latest("a") and t.latest("b"))
    # Fresh: not traced again until TRACEROUTE_INTERVAL has passed.
    assert t.refresh(["a"]) == []
    settings.TRACEROUTE_INTERVAL = 0.01
    time.sleep(0.02)
    assert t.refresh(["a"]) == ["a"]
    assert wait_until(lambda: runner.calls.count("a") == 2)


def test_interval_zero_turns_traces_off(settings):
    from utils.traceroute import Tracer

    settings.TRACEROUTE_INTERVAL = 0
    runner = FakeRunner()
    assert Tracer(runner).refresh(["a"]) == []
    assert runner.calls == []


def test_a_runner_that_raises_is_recorded_and_retried(settings):
    from utils.traceroute import Tracer

    def broken(host):
        raise RuntimeError("boom")

    t = Tracer(broken)
    assert t.trace_now("a")["error"] == "boom"
    assert not t.running("a")


def test_trace_now_waits_for_a_trace_already_running(settings):
    from utils.traceroute import Tracer

    runner = FakeRunner(block=True)
    t = Tracer(runner)
    t.refresh(["a"])
    threading.Timer(0.2, runner.release.set).start()
    assert t.trace_now("a")["host"] == "a"
    assert runner.calls == ["a"]


def test_forget_except_drops_hosts_no_monitor_checks(settings):
    from utils.traceroute import Tracer

    t = Tracer(FakeRunner())
    t.trace_now("a")
    t.trace_now("b")
    t.forget_except(["a"])
    assert t.latest("a") and t.latest("b") is None


def test_run_reads_real_traceroute_output(settings, monkeypatch):
    import subprocess

    from utils import traceroute

    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, OUTPUT, "")

    monkeypatch.setattr(traceroute.subprocess, "run", fake_run)
    r = traceroute.run("example.gov.in")
    assert seen["cmd"][-2:] == ["--", "example.gov.in"]  # the host can't be read as an option
    assert r["ip"] == "203.0.113.7" and r["reached"] is True and r["problem_hop"] == 3
    assert r["error"] is None and len(r["hops"]) == 5


def test_run_reports_a_missing_binary(settings, monkeypatch):
    from utils import traceroute

    def missing(cmd, **kw):
        raise FileNotFoundError("traceroute")

    monkeypatch.setattr(traceroute.subprocess, "run", missing)
    r = traceroute.run("example.gov.in")
    assert r["error"] == "traceroute is not installed" and r["hops"] == []


# --- endpoints ---------------------------------------------------------------

class FakeSio:
    connected = True
    reconnection = True

    def call(self, event, data=None, namespace=None, timeout=60):
        raise AssertionError(f"called Kuma: {event}")


def user_with(monitors):
    import utils.kuma as kuma

    api = UptimeKumaApi.__new__(UptimeKumaApi)
    api.sio = FakeSio()
    api._event_data = {e: None for e in Event}
    kuma._settle_in(api)
    api._event_monitor_list({str(m["id"]): m for m in monitors})
    return {"api": api}


MONITORS = [
    {"id": 1, "name": "seva", "type": "http", "url": "https://seva.example/", "active": True},
    {"id": 2, "name": "push", "type": "push", "active": True},
    {"id": 3, "name": "paused", "type": "http", "url": "https://paused.example/", "active": False},
]


@pytest.fixture
def router(settings, monkeypatch):
    from routers import monitor
    from utils.traceroute import Tracer

    runner = FakeRunner()
    t = Tracer(runner)
    monkeypatch.setattr(monitor, "tracer", t)
    monitor.runner = runner
    return monitor


def test_traceroutes_starts_stale_hosts_and_answers_on_the_next_poll(router):
    user = user_with(MONITORS)
    first = router.monitors_traceroutes(ids=None, cur_user=user)
    assert first["enabled"] and first["started"] == 1  # the paused monitor isn't traced
    by_id = {e["monitor_id"]: e for e in first["traceroutes"]}
    assert by_id[2]["status"] == "no_host"
    assert by_id[3]["status"] == "pending"
    assert wait_until(lambda: router.tracer.latest("seva.example"))
    second = router.monitors_traceroutes(ids=None, cur_user=user)
    seva = {e["monitor_id"]: e for e in second["traceroutes"]}[1]
    assert seva["status"] == "done" and seva["host"] == "seva.example"
    assert seva["trace"]["hops"][0]["ip"] == "10.0.0.1"
    assert second["started"] == 0
    assert router.runner.calls == ["seva.example"]


def test_traceroutes_ids_filter_and_unknown_ids(router):
    r = router.monitors_traceroutes(ids="1,99", cur_user=user_with(MONITORS))
    assert [e["monitor_id"] for e in r["traceroutes"]] == [1]
    assert r["not_found"] == [99]
    with pytest.raises(HTTPException) as e:
        router.monitors_traceroutes(ids="x", cur_user=user_with(MONITORS))
    assert e.value.status_code == 422


def test_one_monitor_fresh_traces_now(router):
    r = router.monitor_traceroute(monitor_id=1, fresh=True, cur_user=user_with(MONITORS))
    assert r["status"] == "done" and r["trace"]["host"] == "seva.example"
    with pytest.raises(HTTPException) as e:
        router.monitor_traceroute(monitor_id=2, fresh=False, cur_user=user_with(MONITORS))
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        router.monitor_traceroute(monitor_id=42, fresh=False, cur_user=user_with(MONITORS))
    assert e.value.status_code == 404


def test_fresh_is_refused_when_traces_are_off(router, settings):
    settings.TRACEROUTE_INTERVAL = 0
    with pytest.raises(HTTPException) as e:
        router.monitor_traceroute(monitor_id=1, fresh=True, cur_user=user_with(MONITORS))
    assert e.value.status_code == 503
