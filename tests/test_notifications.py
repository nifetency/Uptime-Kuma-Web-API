"""Notifications: created, listed with secrets redacted, edited, tested.

Run from the repository root: python -m pytest tests
"""
import os
import sys

import pytest
from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from uptime_kuma_api import NotificationType, UptimeKumaException  # noqa: E402
from uptime_kuma_api.api import _build_notification_data, _check_arguments_notification  # noqa: E402

from routers import notification as router  # noqa: E402
from schemas.notification import Notification, NotificationUpdate  # noqa: E402


class FakeApi:
    """Stores notifications like Kuma; validates like uptime_kuma_api."""

    def __init__(self):
        self.items = {}
        self.tested = []

    def get_notifications(self):
        return [dict(v, id=k, active=True, userId=1) for k, v in self.items.items()]

    def get_notification(self, id_):
        for n in self.get_notifications():
            if n["id"] == id_:
                return n
        raise UptimeKumaException("notification does not exist")

    def add_notification(self, **kw):
        data = _build_notification_data(**kw)
        _check_arguments_notification(data)
        id_ = len(self.items) + 1
        self.items[id_] = data
        return {"msg": "Saved", "id": id_}

    def edit_notification(self, id_, **kw):
        n = self.get_notification(id_)
        n.update(kw)
        for k in ("id", "active", "userId"):
            n.pop(k)
        _check_arguments_notification(n)
        self.items[id_] = n
        return {"msg": "Saved", "id": id_}

    def delete_notification(self, id_):
        if id_ not in self.items:
            raise UptimeKumaException("notification does not exist")
        del self.items[id_]
        return {"msg": "Deleted"}

    def test_notification(self, **kw):
        data = _build_notification_data(**kw)
        _check_arguments_notification(data)
        self.tested.append(data)
        return {"ok": True, "msg": "Sent Successfully."}


def smtp(**kw):
    return Notification(name="nife watchdog", type="smtp", smtpHost="mail.example", smtpPort=587,
                        smtpFrom="kuma@example.gov.in", smtpTo="sysadmin@example.gov.in",
                        smtpUsername="kuma", smtpPassword="s3cret", **kw)


def test_add_list_redacts_secrets():
    api = FakeApi()
    resp = router.add_notification(smtp(), cur_user={"api": api})
    assert resp["id"] == 1
    stored = api.items[1]
    # Not on every monitor unless asked.
    assert stored["isDefault"] is False and stored["applyExisting"] is False
    assert stored["smtpPassword"] == "s3cret" and stored["type"] == NotificationType.SMTP
    listed = router.get_notifications(cur_user={"api": api})["notifications"]
    assert listed[0]["smtpPassword"] == router.REDACTED
    assert listed[0]["smtpTo"] == "sysadmin@example.gov.in" and listed[0]["type"] == "smtp"
    one = router.get_notification(1, cur_user={"api": api})["notification"]
    assert one["smtpPassword"] == router.REDACTED and one["smtpUsername"] == "kuma"


def test_add_rejects_unknown_or_missing_fields():
    api = FakeApi()
    with pytest.raises(HTTPException) as e:
        router.add_notification(smtp(smtpColour="red"), cur_user={"api": api})
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        router.add_notification(Notification(name="x", type="smtp", smtpHost="h", smtpPort=25), cur_user={"api": api})
    assert e.value.status_code == 422  # smtpFrom is required
    assert api.items == {}


def test_update_changes_only_what_is_sent_and_keeps_redacted_secrets():
    api = FakeApi()
    router.add_notification(smtp(), cur_user={"api": api})
    router.update_notification(NotificationUpdate(smtpTo="noc@example.gov.in", smtpPassword=router.REDACTED),
                               notification_id=1, cur_user={"api": api})
    assert api.items[1]["smtpTo"] == "noc@example.gov.in"
    assert api.items[1]["smtpPassword"] == "s3cret" and api.items[1]["smtpHost"] == "mail.example"
    with pytest.raises(HTTPException) as e:
        router.update_notification(NotificationUpdate(name="y"), notification_id=9, cur_user={"api": api})
    assert e.value.status_code == 404


def test_test_and_delete():
    api = FakeApi()
    router.add_notification(smtp(), cur_user={"api": api})
    assert router.test_stored_notification(1, cur_user={"api": api})["ok"] is True
    assert api.tested[0]["smtpPassword"] == "s3cret" and "userId" not in api.tested[0]
    assert router.delete_notification(1, cur_user={"api": api}) == {"msg": "Deleted"}
    for call in (router.delete_notification, router.test_stored_notification):
        with pytest.raises(HTTPException) as e:
            call(1, cur_user={"api": api})
        assert e.value.status_code == 404


def test_redact():
    r = router.redact({"webhookURL": "https://hooks/abc", "telegramBotToken": "t", "isDefault": True,
                       "name": "n", "smtpPassword": ""})
    assert r == {"webhookURL": router.REDACTED, "telegramBotToken": router.REDACTED, "isDefault": True,
                 "name": "n", "smtpPassword": ""}
