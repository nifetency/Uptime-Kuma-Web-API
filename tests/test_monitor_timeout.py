"""The monitor timeout: set on Uptime Kuma 1.23 and later, dropped before.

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
        assert "timeout" not in kw, "add_monitor takes no timeout"
        self.added = kw
        return {"msg": "Added Successfully.", "monitorID": 7}

    def edit_monitor(self, id_, **kw):
        self.edits.append((id_, kw))
        return {"msg": "Saved.", "monitorID": id_}


def new_monitor(**kw):
    return Monitor(type="keyword", name="seva", url="https://seva.example.gov", keyword="Seva", **kw)


def test_create_sets_the_timeout_on_new_kuma():
    api = FakeApi("1.23.16")
    resp = monitor_router.create_monitor(new_monitor(timeout=30), cur_user={"api": api})
    assert resp["monitorID"] == 7
    assert api.added["keyword"] == "Seva"
    assert api.edits == [(7, {"timeout": 30})]


def test_create_drops_the_timeout_on_old_kuma():
    api = FakeApi("1.21.2")
    monitor_router.create_monitor(new_monitor(timeout=30), cur_user={"api": api})
    assert api.edits == []


def test_create_without_a_timeout_edits_nothing():
    api = FakeApi("1.23.16")
    monitor_router.create_monitor(new_monitor(), cur_user={"api": api})
    assert api.edits == []


def test_update_passes_or_drops_the_timeout():
    new, old = FakeApi("1.23.0"), FakeApi("1.21.2")
    for api in (new, old):
        monitor_router.update_monitor(MonitorUpdate(type="keyword", keyword="Seva", timeout=30), monitor_id=3, cur_user={"api": api})
    assert new.edits == [(3, {"type": "keyword", "keyword": "Seva", "timeout": 30})]
    assert old.edits == [(3, {"type": "keyword", "keyword": "Seva"})]
