"""Check-history retention: read, and changed without resetting other settings.

Run from the repository root: python -m pytest tests
"""
import os
import sys

import pytest
from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from routers import settings as router  # noqa: E402
from schemas.settings import Retention  # noqa: E402


class FakeApi:
    def __init__(self, **settings):
        self.settings = settings
        self.calls = []

    def get_settings(self):
        return dict(self.settings)

    def _call(self, event, args):
        self.calls.append((event, args))
        data, _password = args
        self.settings = dict(data)


def user(api):
    return {"api": api}


def test_get_reads_the_setting_and_defaults_to_180():
    assert router.get_retention(user(FakeApi(keepDataPeriodDays="90")))["keepDataPeriodDays"] == 90
    assert router.get_retention(user(FakeApi()))["keepDataPeriodDays"] == 180


def test_put_changes_only_retention():
    api = FakeApi(keepDataPeriodDays=30, primaryBaseURL="https://kuma.example", serverTimezone="Asia/Kolkata", trustProxy=True)
    out = router.put_retention(Retention(keepDataPeriodDays=180), user(api))
    assert out["keepDataPeriodDays"] == 180
    assert api.calls[0][0] == "setSettings"
    assert api.settings == {"keepDataPeriodDays": 180, "primaryBaseURL": "https://kuma.example",
                            "serverTimezone": "Asia/Kolkata", "trustProxy": True}


@pytest.mark.parametrize("days", [-1, 3651])
def test_put_refuses_out_of_range(days):
    with pytest.raises(HTTPException) as e:
        router.put_retention(Retention(keepDataPeriodDays=days), user(FakeApi()))
    assert e.value.status_code == 422
