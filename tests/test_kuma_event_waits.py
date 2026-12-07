"""Waits for data Kuma pushes give up.

get_monitors, get_monitor, uptime, avg_ping, info and cert_info wait for an
event Kuma sends after login. uptime_kuma_api waits for it forever; these
tests check that the wait installed by utils.kuma._settle_in stops after
KUMA_CALL_TIMEOUT, or as soon as the socket closes, and still returns the
data when it does arrive.

Run from the repository root: python -m pytest tests
"""
import os
import sys
import threading
import time

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from uptime_kuma_api import Event, UptimeKumaApi  # noqa: E402

TIMEOUT = 0.3


class FakeSio:
    connected = True
    reconnection = True

    def call(self, event, data=None, namespace=None, timeout=60):
        return {}


def real_api():
    """The library's own client, not connected, as _settle_in leaves it."""
    import utils.kuma as kuma

    api = UptimeKumaApi.__new__(UptimeKumaApi)
    api.sio = FakeSio()
    api._event_data = {e: None for e in Event}
    kuma._settle_in(api)
    return api


@pytest.fixture(autouse=True)
def short_timeout(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KUMA_CALL_TIMEOUT", TIMEOUT)


def push_later(api, event, value, after=0.1):
    t = threading.Timer(after, lambda: api._event_data.__setitem__(event, value))
    t.start()
    return t


def test_data_that_arrives_is_returned():
    api = real_api()
    monitors = {1: {"id": 1, "name": "web", "type": "http", "tags": [],
                    "notificationIDList": {}, "accepted_statuscodes": ["200-299"]}}
    push_later(api, Event.MONITOR_LIST, monitors).join()
    got = api._get_event_data(Event.MONITOR_LIST)
    assert got == monitors and got is not monitors  # a copy, like the library's


def test_a_wait_kuma_never_answers_times_out():
    from utils.kuma import KumaEventTimeout

    api = real_api()
    start = time.monotonic()
    with pytest.raises(KumaEventTimeout, match="did not send"):
        api._get_event_data(Event.MONITOR_LIST)
    took = time.monotonic() - start
    assert TIMEOUT <= took < TIMEOUT + 0.5, took


def test_the_library_methods_use_the_bounded_wait():
    """get_monitors and uptime go through _get_event_data: they now give up
    instead of hanging."""
    from utils.kuma import KumaEventTimeout

    api = real_api()
    for method in (api.get_monitors, api.uptime, api.avg_ping):
        start = time.monotonic()
        with pytest.raises(KumaEventTimeout):
            method()
        assert time.monotonic() - start < TIMEOUT + 0.5


def test_a_closed_socket_stops_the_wait_at_once():
    from utils.kuma import KumaEventTimeout

    api = real_api()
    threading.Timer(0.05, lambda: setattr(api.sio, "connected", False)).start()
    start = time.monotonic()
    with pytest.raises(KumaEventTimeout, match="closed the connection"):
        api._get_event_data(Event.MONITOR_LIST)
    assert time.monotonic() - start < TIMEOUT


def test_monitor_events_are_not_waited_for_without_monitors():
    """Kuma sends no uptime or heartbeat data to a user with no monitors."""
    api = real_api()
    api._event_data[Event.MONITOR_LIST] = {}
    start = time.monotonic()
    assert api._get_event_data(Event.UPTIME) == []
    assert api._get_event_data(Event.HEARTBEAT_LIST) == []
    assert time.monotonic() - start < TIMEOUT


def test_the_timeout_is_a_kuma_timeout():
    """Code that already handles socketio's TimeoutError handles this too,
    and it is not an UptimeKumaException, which routes turn into a 4xx and
    which would let the pool keep the connection."""
    from socketio.exceptions import TimeoutError as KumaTimeout
    from uptime_kuma_api import UptimeKumaException
    from utils.kuma import KumaEventTimeout

    assert issubclass(KumaEventTimeout, KumaTimeout)
    assert not issubclass(KumaEventTimeout, UptimeKumaException)


def test_clients_without_event_data_are_left_alone():
    import utils.kuma as kuma

    class Other:
        sio = FakeSio()

        def _get_event_data(self, event):
            return "own"

    api = Other()
    kuma._settle_in(api)
    assert api._get_event_data(Event.MONITOR_LIST) == "own"


class FakeEio:
    """engine.io's client as far as _connected looks: its state and the
    reader and writer threads."""
    def __init__(self):
        self.state = "connected"
        self.stop_writer = threading.Event()
        self.write_loop_task = threading.Thread(target=self.stop_writer.wait, daemon=True)
        self.read_loop_task = threading.Thread(target=threading.Event().wait, daemon=True)
        self.write_loop_task.start()
        self.read_loop_task.start()


def test_a_connection_whose_writer_stopped_is_not_reused():
    """Kuma went quiet: engine.io's writer gave up ("packet queue is empty,
    aborting") while sio.connected still said True, so the pool handed the
    connection out again and every call on it timed out."""
    from utils.kuma import _connected

    api = real_api()
    api.sio.eio = FakeEio()
    assert _connected(api)

    api.sio.eio.stop_writer.set()  # the writer thread ends
    api.sio.eio.write_loop_task.join(1)
    assert api.sio.connected is True  # still says so
    assert not _connected(api)


def test_a_connection_engine_io_marked_disconnected_is_not_reused():
    from utils.kuma import _connected

    api = real_api()
    api.sio.eio = FakeEio()
    api.sio.eio.state = "disconnected"
    assert not _connected(api)


def test_call_timeouts_say_which_call():
    """python-socketio's TimeoutError has no message: routes logged blank
    CRITICAL lines."""
    import utils.kuma as kuma
    from socketio.exceptions import TimeoutError as KumaTimeout

    class SilentSio(FakeSio):
        def call(self, event, data=None, namespace=None, timeout=60):
            raise KumaTimeout()

    api = UptimeKumaApi.__new__(UptimeKumaApi)
    api.sio = SilentSio()
    kuma._settle_in(api)
    with pytest.raises(KumaTimeout, match=f"did not answer getMonitorBeats within {TIMEOUT:g} s"):
        api.sio.call("getMonitorBeats", (1, 1))
