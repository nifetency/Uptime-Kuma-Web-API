"""GET /monitors/beats: recent beats of many monitors from what Kuma pushed.

The data goes in through uptime_kuma_api's own event handlers, as Kuma's
pushes would put it there, and no call may reach Kuma.

Run from the repository root: python -m pytest tests
"""
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from uptime_kuma_api import Event, UptimeKumaApi  # noqa: E402

NOW = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)


def at(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def row(mid, minutes_ago, status=1, **kw):
    """A heartbeatList row, as Kuma reads it from its database."""
    return {"id": int(minutes_ago * 10), "monitor_id": mid, "status": status, "msg": "200 - OK",
            "ping": 42, "time": at(minutes_ago), "duration": 60, "down_count": 0,
            "important": 0, **kw}


def live(mid, minutes_ago, status=1):
    """A heartbeat Kuma pushes as it happens: monitorID, no id."""
    return {"monitorID": mid, "status": status, "msg": "200 - OK", "ping": 40,
            "time": at(minutes_ago), "duration": 60, "important": False}


class FakeSio:
    connected = True
    reconnection = True

    def __init__(self):
        self.calls = []

    def call(self, event, data=None, namespace=None, timeout=60):
        self.calls.append(event)
        raise AssertionError(f"called Kuma: {event}")


@pytest.fixture(autouse=True)
def short_timeout(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KUMA_CALL_TIMEOUT", 0.3)


def connection(monitor_ids=(1, 2)):
    import utils.kuma as kuma

    api = UptimeKumaApi.__new__(UptimeKumaApi)
    api.sio = FakeSio()
    api._event_data = {e: None for e in Event}
    kuma._settle_in(api)
    # Kuma's dict of monitors, keyed by id as text.
    api._event_monitor_list({str(m): {"id": m, "name": f"app-{m}"} for m in monitor_ids})
    return api


def beats_of(api, hours=1, ids=None):
    from utils.beats import recent_beats

    return recent_beats(api, hours, ids, now=NOW)


def test_the_window_comes_from_pushed_history_without_asking_kuma():
    api = connection()
    api._event_heartbeat_list("1", [row(1, 90), row(1, 50), row(1, 20, status=0)], True)
    api._event_heartbeat_list("2", [row(2, 30)], True)

    beats, partial, unknown = beats_of(api, hours=1)

    assert [b["time"] for b in beats[1]] == [at(50), at(20)]  # 90 min ago is outside
    assert beats[1][1]["status"] is False and beats[1][0]["status"] is True
    assert beats[1][0]["monitor_id"] == 1 and beats[1][0]["important"] is False
    assert [b["time"] for b in beats[2]] == [at(30)]
    assert partial == [] and unknown == []
    assert api.sio.calls == []


def test_live_heartbeats_are_added_once_in_time_order():
    api = connection()
    api._event_heartbeat_list("1", [row(1, 10), row(1, 5)], True)
    api._event_heartbeat_list("2", [], True)
    api._event_heartbeat(live(1, 5))  # also in the history: counted once
    api._event_heartbeat(live(1, 1, status=0))
    api._event_heartbeat(live(2, 2))

    beats, partial, _ = beats_of(api)

    assert [b["time"] for b in beats[1]] == [at(10), at(5), at(1)]
    assert beats[1][-1] == {"id": None, "monitor_id": 1, "status": False, "msg": "200 - OK",
                            "ping": 40, "time": at(1), "duration": 60, "down_count": 0,
                            "important": False}
    assert [b["time"] for b in beats[2]] == [at(2)]
    assert partial == []


def test_a_list_sent_with_overwrite_replaces_the_earlier_one():
    api = connection()
    api._event_heartbeat_list("1", [row(1, 40)], True)
    api._event_heartbeat_list("1", [row(1, 30)], False)  # adds
    beats, _, _ = beats_of(api, ids=[1])
    assert [b["time"] for b in beats[1]] == [at(40), at(30)]

    api._event_heartbeat_list("1", [row(1, 20)], True)  # Kuma resent it
    beats, _, _ = beats_of(api, ids=[1])
    assert [b["time"] for b in beats[1]] == [at(20)]


def test_a_window_longer_than_the_history_is_partial():
    from utils.beats import KUMA_HISTORY_BEATS

    api = connection((1, 2, 3))
    # 1: a full history (100 beats, every 20 s) that doesn't reach back 1 h.
    api._event_heartbeat_list("1", [row(1, i / 3) for i in range(KUMA_HISTORY_BEATS)], True)
    # 2: a full history that does (a beat a minute).
    api._event_heartbeat_list("2", [row(2, i) for i in range(KUMA_HISTORY_BEATS)], True)
    # 3: fewer than 100 beats: Kuma had no more, so the window is complete.
    api._event_heartbeat_list("3", [row(3, 5)], True)

    beats, partial, _ = beats_of(api, hours=1)
    assert partial == [1]
    assert len(beats[1]) == KUMA_HISTORY_BEATS  # still the most recent ones
    assert len(beats[2]) == 60 and len(beats[3]) == 1

    _, partial, _ = beats_of(api, hours=3)
    assert partial == [1, 2]


def test_ids_pick_monitors_and_unknown_ids_are_reported():
    api = connection((1, 2))
    api._event_heartbeat_list("1", [row(1, 5)], True)
    api._event_heartbeat_list("2", [row(2, 5)], True)

    beats, partial, unknown = beats_of(api, ids=[2, 7])
    assert list(beats) == [2] and unknown == [7] and partial == []


def test_histories_that_arrive_after_login_are_waited_for():
    """Kuma sends the histories one monitor at a time after login."""
    api = connection((1, 2))
    api._event_heartbeat_list("1", [row(1, 5)], True)
    threading.Timer(0.1, api._event_heartbeat_list, ("2", [row(2, 3)], True)).start()

    beats, partial, _ = beats_of(api)
    assert [b["time"] for b in beats[2]] == [at(3)] and partial == []


def test_a_history_that_never_arrives_is_partial_not_an_error():
    api = connection((1, 2))
    api._event_heartbeat_list("1", [row(1, 5)], True)

    beats, partial, _ = beats_of(api)
    assert partial == [2] and beats[2] == [] and len(beats[1]) == 1


def test_a_monitor_list_that_never_arrives_times_out():
    from utils.kuma import KumaEventTimeout

    api = connection()
    api._event_data[Event.MONITOR_LIST] = None
    with pytest.raises(KumaEventTimeout):
        beats_of(api)
