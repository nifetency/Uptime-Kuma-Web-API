"""Recent beats of many monitors at once, from data Kuma already pushed.

Asking Kuma for one monitor's beats (getMonitorBeats) is a database query on
Kuma's side and a round trip on a pooled connection. nife asks for every
monitored app's recent beats on each patrol, one request per app: at a few
hundred apps that kept every connection busy, and it grows with every app.

But a logged-in connection already holds the answer for short windows: after
login Kuma sends each monitor's last KUMA_HISTORY_BEATS beats
("heartbeatList"), then pushes every new beat ("heartbeat") to every socket of
the user. recent_beats() reads that, with no call to Kuma at all.

A monitor's window is covered when the pushed history reaches back past its
start, or when Kuma sent fewer than KUMA_HISTORY_BEATS beats (it had no
more). Monitors whose window reaches further back (long windows, or monitors
that check very often) are listed as partial: ask GET /monitors/{id}/beats
for those.
"""
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Set, Tuple

from uptime_kuma_api import Event

from config import settings

# Beats per monitor Kuma sends after login (server.js sendHeartbeatList:
# "ORDER BY time DESC LIMIT 100", in 1.21 and 1.23).
KUMA_HISTORY_BEATS = 100

# Kuma's time format, UTC: "2026-12-07 18:51:12.345". It sorts as text.
_TIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _cutoff(hours: float, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(hours=hours)).strftime(_TIME_FORMAT)[:-3]


def _beat(b: dict, monitor_id: int) -> dict:
    """A beat as GET /monitors/{id}/beats returns it (getMonitorBeats rows,
    after uptime_kuma_api's int_to_bool), from either a heartbeatList row or a
    live heartbeat (which says monitorID, not monitor_id)."""
    return {
        "id": b.get("id"),
        "monitor_id": monitor_id,
        "status": b.get("status") in (1, True),
        "msg": b.get("msg"),
        "ping": b.get("ping"),
        "time": b.get("time"),
        "duration": b.get("duration"),
        "down_count": b.get("down_count", b.get("downCount", 0)),
        "important": b.get("important") in (1, True),
    }


def _histories(event_data: dict) -> Dict[int, List[dict]]:
    """Each monitor's pushed history. Kuma sends a monitor's list again with
    overwrite set (after login, or when it restarts the monitor); later lists
    without it add to the last one."""
    out: Dict[int, List[dict]] = {}
    pushed = event_data.get(Event.HEARTBEAT_LIST) or []
    if isinstance(pushed, dict):
        # uptime_kuma_api 1.x: monitor id -> its beats, live ones included. It
        # appends a later list as one item, so nested lists are flattened.
        for mid, rows in list(pushed.items()):
            flat: List[dict] = []
            for r in list(rows or []):
                flat.extend(r if isinstance(r, list) else [r])
            out[int(mid)] = flat
        return out
    # uptime_kuma_api 0.x: one entry per list Kuma sent.
    for entry in list(pushed):
        mid = int(entry["id"])
        rows = list(entry.get("data") or [])
        if entry.get("bool") or mid not in out:
            out[mid] = rows
        else:
            out[mid].extend(rows)
    return out


def _monitor_ids(event_data: dict) -> Set[int]:
    return {int(k) for k in (event_data.get(Event.MONITOR_LIST) or {})}


def wait_for_histories(api, ids: Iterable[int]) -> None:
    """A connection just logged in gets the histories one monitor at a time:
    wait (up to KUMA_CALL_TIMEOUT) until all of ids have arrived. Monitors
    still missing then are reported as partial, not waited for."""
    ids = set(ids)
    deadline = time.monotonic() + settings.KUMA_CALL_TIMEOUT
    while time.monotonic() < deadline:
        if ids <= set(_histories(api._event_data)):
            return
        time.sleep(0.02)


def recent_beats(api, hours: float, ids: Optional[Iterable[int]] = None,
                 now: Optional[datetime] = None) -> Tuple[Dict[int, List[dict]], List[int], List[int]]:
    """Beats of the last `hours` for ids (every monitor when None), oldest
    first, from what Kuma pushed to this connection.

    Returns (beats by monitor id, partial ids, unknown ids). A partial
    monitor's beats are only the most recent ones: its window reaches back
    past the history Kuma sent.
    """
    # Waits (up to KUMA_CALL_TIMEOUT, see utils.kuma) for the monitor list.
    # Not get_monitors(): that also converts every monitor's settings.
    api._get_event_data(Event.MONITOR_LIST)
    known = _monitor_ids(api._event_data)
    wanted = known if ids is None else set(ids)
    unknown = sorted(wanted - known)
    wanted &= known
    wait_for_histories(api, wanted)

    cutoff = _cutoff(hours, now)
    histories = _histories(api._event_data)
    live: Dict[int, List[dict]] = {}
    for b in list(api._event_data.get(Event.HEARTBEAT) or []):
        mid = b.get("monitorID", b.get("monitor_id"))
        if mid is not None and int(mid) in wanted:
            live.setdefault(int(mid), []).append(b)

    beats: Dict[int, List[dict]] = {}
    partial: List[int] = []
    for mid in sorted(wanted):
        history = histories.get(mid)
        if history is None:
            partial.append(mid)
            history = []
        elif len(history) >= KUMA_HISTORY_BEATS and min(b["time"] for b in history) > cutoff:
            partial.append(mid)
        by_time = {}
        for b in history + live.get(mid, []):
            if b.get("time") and b["time"] > cutoff:
                by_time[b["time"]] = _beat(b, mid)
        beats[mid] = [by_time[t] for t in sorted(by_time)]
    return beats, partial, unknown
