"""The monitor timeout: set on Uptime Kuma 1.23 and later, dropped before;
and beats in the shape callers read before uptime_kuma_api 1.0.

Run from the repository root: python -m pytest tests
"""
import os
import sys

os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from routers import monitor as monitor_router  # noqa: E402
from schemas.monitor import Monitor, MonitorUpdate  # noqa: E402


class FakeApi:
    def __init__(self, version):
        self.version = version
        self.added = None
        self.edits = []

    def add_monitor(self, **kw):
        self.added = kw
        return {"msg": "Added Successfully.", "monitorID": 7}

    def edit_monitor(self, id_, **kw):
        self.edits.append((id_, kw))
        return {"msg": "Saved.", "monitorID": id_}


def new_monitor(**kw):
    return Monitor(type="keyword", name="seva", url="https://seva.example.gov", keyword="Seva", **kw)


# uptime_kuma_api 1.x's add_monitor sends the timeout to Kuma 1.23+ only.
def test_create_passes_the_timeout():
    api = FakeApi("1.23.16")
    resp = monitor_router.create_monitor(new_monitor(timeout=30), cur_user={"api": api})
    assert resp["monitorID"] == 7
    assert api.added["keyword"] == "Seva" and api.added["timeout"] == 30
    assert api.edits == []


def test_create_without_a_timeout_leaves_it_to_the_client():
    api = FakeApi("1.23.16")
    monitor_router.create_monitor(new_monitor(), cur_user={"api": api})
    assert "timeout" not in api.added


def test_update_passes_or_drops_the_timeout():
    new, old = FakeApi("1.23.0"), FakeApi("1.21.2")
    for api in (new, old):
        monitor_router.update_monitor(MonitorUpdate(type="keyword", keyword="Seva", timeout=30), monitor_id=3, cur_user={"api": api})
    assert new.edits == [(3, {"type": "keyword", "keyword": "Seva", "timeout": 30})]
    assert old.edits == [(3, {"type": "keyword", "keyword": "Seva"})]


def test_beats_keep_a_bool_status():
    from enum import Enum

    class MonitorStatus(Enum):  # as uptime_kuma_api 1.x returns it
        DOWN, UP, PENDING, MAINTENANCE = 0, 1, 2, 3

    beats = [{"id": 1, "status": MonitorStatus.UP, "important": True}, {"id": 2, "status": MonitorStatus.PENDING, "important": False},
             {"id": 3, "status": MonitorStatus.DOWN, "important": True}, {"id": 4, "status": True, "important": 1}]
    out = [monitor_router.beat_compat(b) for b in beats]
    assert [(b["status"], b["status_code"]) for b in out] == [(True, 1), (False, 2), (False, 0), (True, 1)]
    assert [b["important"] for b in out] == [True, False, True, True]
