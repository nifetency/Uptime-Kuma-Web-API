"""Uptime Kuma connections, kept open and shared between requests.

Opening a connection is the expensive part of a request: Kuma answers a new,
logged-in socket by sending its whole monitor list and the recent heartbeats,
uptime and average ping of every monitor. With one connection per request,
nife's beat refresh (a request per monitored app) made Kuma do that 127 times
in a row, and requests waited seconds for it.

So connections stay open after a request, logged in, and the next request with
the same Kuma token takes one instead of opening its own. Each connection
serves one request at a time (uptime_kuma_api keeps its state on the
connection), and at most KUMA_MAX_CONNECTIONS are open at once, in use or idle.
Kuma pushes changes (monitor list, heartbeats) to every connection of the user,
so an idle connection's data stays current.

New connections are opened at most KUMA_MAX_OPENING at a time. Logging in is
the slow part for Kuma, and a burst of requests on a cold pool used to log in
KUMA_MAX_CONNECTIONS times at once, slowing every login past its time limit. A
request waiting to open a connection takes an idle one instead if one comes
back first. Logins have their own, longer limit (KUMA_LOGIN_TIMEOUT), and one
that runs out answers 504.

A connection is closed rather than reused when:
- it is no longer connected (Kuma drops sockets under load; they are not
  reconnected, see _settle_in),
- the request it served failed with a server error (5xx) or an unexpected
  exception, since it may be left half-way through a call,
- it has been idle for KUMA_IDLE_TIMEOUT seconds, or open for
  KUMA_CONNECTION_MAX_AGE seconds: uptime_kuma_api appends every heartbeat
  Kuma pushes, so a connection's memory grows while it is open.

uptime_kuma_api blocks (it waits on Socket.IO events), so connecting, logging
in and disconnecting run in FastAPI's thread pool, and the routes that use a
connection are plain def functions, which FastAPI runs there too. The pool's
own bookkeeping runs on the event loop, where waiting for a connection takes no
thread from the requests that hold one.
"""
import asyncio
import logging as std_logging
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Dict, List, Optional

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from socketio.exceptions import TimeoutError as KumaTimeout
from uptime_kuma_api import Event, UptimeKumaApi, UptimeKumaException

from config import settings, logger as logging

# engine.io says why a connection ended ("Server has stopped communicating",
# "WebSocket connection was closed") only as warnings, which it hides by
# default. Log them with the API's own handlers, so they have timestamps.
_eio_logger = std_logging.getLogger("engineio.client")
_eio_logger.setLevel(std_logging.WARNING)
_eio_logger.handlers = logging.handlers
_eio_logger.propagate = False


class _Conn:
    __slots__ = ("api", "opened", "used")

    def __init__(self, api):
        self.api = api
        self.opened = self.used = time.monotonic()


def _connected(api) -> bool:
    """Whether a connection can still be used.

    sio.connected stays True for up to 45 s after Kuma goes quiet: engine.io
    only notices when its read times out (ping interval + ping timeout). Its
    writer gives up on its own ("packet queue is empty, aborting"), and from
    then on every call is queued, never sent, and times out. So the
    engine.io state and both of its threads must be alive too.
    """
    sio = getattr(api, "sio", None)
    if sio is None:
        return True
    if not getattr(sio, "connected", True):
        return False
    eio = getattr(sio, "eio", None)
    if eio is None:
        return True
    if getattr(eio, "state", "connected") != "connected":
        return False
    for task in (getattr(eio, "write_loop_task", None), getattr(eio, "read_loop_task", None)):
        if task is not None and hasattr(task, "is_alive") and not task.is_alive():
            return False
    return True


def _settle_in(api) -> None:
    """Makes a connection safe to keep.

    - No automatic reconnect: Kuma drops sockets under load, and
      python-socketio would quietly reconnect a socket that is not logged in;
      its calls would then fail as if the monitor did not exist. A dropped
      connection is closed and replaced instead.
    - Calls give up after KUMA_CALL_TIMEOUT seconds rather than
      python-socketio's 60: a call on a socket that was dropped mid-way never
      gets an answer, and would hold its connection slot until then.
    - So do waits for data Kuma pushes (_bounded_event_data), which the
      library would otherwise wait for forever.
    """
    sio = getattr(api, "sio", None)
    if sio is None:
        return
    sio.reconnection = False
    call = sio.call

    def call_with_timeout(event, data=None, namespace=None, timeout=None):
        timeout = timeout or settings.KUMA_CALL_TIMEOUT
        try:
            return call(event, data, namespace=namespace, timeout=timeout)
        except KumaTimeout as e:
            if str(e):
                raise
            # python-socketio's has no message: routes logged a blank line.
            raise KumaTimeout(f"Uptime Kuma did not answer {event} within {timeout:g} s") from None

    sio.call = call_with_timeout
    if isinstance(getattr(api, "_event_data", None), dict):
        api._get_event_data = _bounded_event_data(api)


# Events Kuma only sends when the user has monitors (as in uptime_kuma_api).
_MONITOR_EVENTS = {Event.AVG_PING, Event.UPTIME, Event.HEARTBEAT_LIST,
                   Event.IMPORTANT_HEARTBEAT_LIST, Event.CERT_INFO, Event.HEARTBEAT}


class KumaEventTimeout(KumaTimeout):
    """Kuma did not send an event the client was waiting for."""


def _bounded_event_data(api):
    """uptime_kuma_api's _get_event_data, but it gives up.

    get_monitors, get_monitor, uptime, avg_ping, info and cert_info don't ask
    Kuma anything: they wait for data Kuma pushes after login (the monitor
    list, uptimes, ...). The library waits for it with no time limit, so when
    the push never comes (Kuma dropped the socket, or didn't send that event)
    the request's thread waits forever and keeps its connection slot. Once all
    KUMA_MAX_CONNECTIONS slots were held that way, every request, logins
    included, got 503 "Uptime Kuma is busy" until the API was restarted.

    Here the wait stops after KUMA_CALL_TIMEOUT seconds, or as soon as the
    socket is closed, with KumaEventTimeout. The route answers 5xx, so the
    connection is closed instead of reused, and its slot is free again.
    """
    def get_event_data(event):
        data = api._event_data
        deadline = time.monotonic() + settings.KUMA_CALL_TIMEOUT
        while data[event] is None:
            # do not wait for events that are not sent
            if data.get(Event.MONITOR_LIST) == {} and event in _MONITOR_EVENTS:
                return []
            if not _connected(api):
                raise KumaEventTimeout(f"Uptime Kuma closed the connection before sending {event}")
            if time.monotonic() >= deadline:
                raise KumaEventTimeout(
                    f"Uptime Kuma did not send {event} within {settings.KUMA_CALL_TIMEOUT:g} s")
            time.sleep(0.01)
        time.sleep(0.05)  # wait for multiple messages
        return deepcopy(data[event])

    return get_event_data


def _call(api, event, data, timeout):
    """uptime_kuma_api's _call, with a time limit of our choosing."""
    r = api.sio.call(event, data, timeout=timeout)
    if isinstance(r, dict) and "ok" in r:
        if not r["ok"]:
            raise UptimeKumaException(r.get("msg"))
        r.pop("ok")
    return r


def _timed_out(what: str) -> HTTPException:
    return HTTPException(504, {"error": f"Uptime Kuma did not answer the {what} in time, try again"})


def login(api, username: str, password: str) -> dict:
    """Logs in with Kuma's username and password (KUMA_LOGIN_TIMEOUT)."""
    try:
        return _call(api, "login", {"username": username, "password": password, "token": ""},
                     settings.KUMA_LOGIN_TIMEOUT)
    except KumaTimeout:
        raise _timed_out("login")


def login_by_token(api, token: str) -> dict:
    """Logs in with a Kuma token (KUMA_LOGIN_TIMEOUT)."""
    try:
        return _call(api, "loginByToken", token, settings.KUMA_LOGIN_TIMEOUT)
    except KumaTimeout:
        raise _timed_out("login")


def _disconnect(api) -> None:
    try:
        api.disconnect()
    except Exception as e:  # already closed by Kuma
        logging.info(f"disconnect: {e}")


class KumaPool:
    def __init__(self, max_open: int, wait: float, idle_timeout: float, max_age: float, max_opening: int = 2):
        self.max_open = max_open
        self.max_opening = max(1, min(max_opening, max_open))
        self.wait = wait
        self.idle_timeout = idle_timeout
        self.max_age = max_age
        self.open = 0  # connections open, in use or idle
        self.idle: Dict[str, List[_Conn]] = {}  # by token, most recently used last
        self._slots: Optional[asyncio.Semaphore] = None
        self._opening: Optional[asyncio.Semaphore] = None
        self._reaper: Optional[asyncio.Task] = None
        # counters, for tests and logs
        self.opened = 0
        self.reused = 0

    # ------------------------------------------------------------ public

    @asynccontextmanager
    async def session(self, token: str):
        """A connection logged in with token: an idle one if there is one."""
        await self._acquire()
        conn = None
        reusable = False
        try:
            conn = await self._take_idle(token)
            if conn is None:
                conn = await self._open_for(token)
            else:
                self.reused += 1
            try:
                yield conn.api
                reusable = True
            except HTTPException as e:
                reusable = e.status_code < 500
                raise
        finally:
            # No await from here on: when the client disconnects, the request
            # is cancelled (BaseHTTPMiddleware), and a cancelled await here
            # skipped the release. nife gives up after 15 s, before a Kuma
            # call's 20 s, so each slow call lost a slot, and after
            # KUMA_MAX_CONNECTIONS of them every request waited for a slot
            # until it got a 503, until the API was restarted.
            try:
                if conn is not None:
                    self._give_back(token, conn, reusable)
            finally:
                self._slots.release()

    @asynccontextmanager
    async def one_off(self):
        """A new connection, not logged in, closed afterwards (for login)."""
        await self._acquire()
        conn = None
        try:
            conn = await self._connect()
            yield conn.api
        finally:
            try:
                if conn is not None:
                    self._close_later([conn])  # not awaited: see session()
            finally:
                self._slots.release()

    async def close_all(self) -> None:
        conns = [c for cs in self.idle.values() for c in cs]
        self.idle.clear()
        await self._close(conns)

    # ------------------------------------------------------------ internals

    async def _open_for(self, token: str) -> _Conn:
        """A new connection logged in with token, opened at most max_opening
        at a time; or an idle one that came back while this one waited."""
        try:
            await asyncio.wait_for(self._opening.acquire(), self.wait)
        except asyncio.TimeoutError:
            raise HTTPException(503, {"error": "Uptime Kuma is busy, try again"})
        try:
            conn = await self._take_idle(token)
            if conn is not None:
                self.reused += 1
                return conn
            conn = await self._connect()
            try:
                await run_in_threadpool(login_by_token, conn.api, token)
            except BaseException:
                await self._close([conn])
                raise
            return conn
        finally:
            self._opening.release()

    async def _acquire(self) -> None:
        if self._slots is None:  # made in the worker's event loop
            self._slots = asyncio.Semaphore(self.max_open)
            self._opening = asyncio.Semaphore(self.max_opening)
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.get_running_loop().create_task(self._reap())
        try:
            await asyncio.wait_for(self._slots.acquire(), self.wait)
        except asyncio.TimeoutError:
            raise HTTPException(503, {"error": "Uptime Kuma is busy, try again"})

    def _expired(self, c: _Conn, now: float) -> bool:
        return now - c.used >= self.idle_timeout or now - c.opened >= self.max_age

    async def _take_idle(self, token: str) -> Optional[_Conn]:
        """An idle connection for token that is still good; drops bad ones."""
        conns = self.idle.get(token, [])
        now = time.monotonic()
        stale = []
        found = None
        while conns:
            c = conns.pop()
            if not self._expired(c, now) and _connected(c.api):
                found = c
                break
            stale.append(c)
        if not conns:
            self.idle.pop(token, None)
        if stale:
            await self._close(stale)
        return found

    async def _connect(self) -> _Conn:
        # Take a place among max_open before any await, so two requests can't
        # count the same one. A slot is held, so while all max_open are open,
        # one is idle: close the longest-idle connection (of any token) and
        # take its place.
        victim = None
        if self.open >= self.max_open:
            for t, cs in self.idle.items():
                if cs and (victim is None or cs[0].used < victim[1].used):
                    victim = (t, cs[0])
            if victim:
                t, c = victim
                self.idle[t].remove(c)
                if not self.idle[t]:
                    del self.idle[t]
        if victim is None:
            self.open += 1
        try:
            if victim:
                await run_in_threadpool(_disconnect, victim[1].api)
            api = await run_in_threadpool(UptimeKumaApi, settings.KUMA_SERVER)
        except UptimeKumaException as e:
            self.open -= 1
            logging.fatal(e)
            raise HTTPException(502, {"error": str(e)})
        except BaseException:
            self.open -= 1
            raise
        _settle_in(api)
        self.opened += 1
        return _Conn(api)

    def _give_back(self, token: str, c: _Conn, reusable: bool) -> None:
        """Synchronous, so a cancelled request can't stop halfway: a broken
        connection is closed in the background."""
        now = time.monotonic()
        if reusable and now - c.opened < self.max_age and _connected(c.api):
            c.used = now
            self.idle.setdefault(token, []).append(c)
        else:
            self._close_later([c])

    async def _close(self, conns: List[_Conn]) -> None:
        self.open -= len(conns)
        for c in conns:
            await run_in_threadpool(_disconnect, c.api)

    def _close_later(self, conns: List[_Conn]) -> None:
        self.open -= len(conns)
        for c in conns:
            asyncio.get_running_loop().create_task(run_in_threadpool(_disconnect, c.api))

    def sweep(self) -> None:
        """Closes idle connections that have expired."""
        now = time.monotonic()
        for t in list(self.idle):
            keep = [c for c in self.idle[t] if not self._expired(c, now)]
            gone = [c for c in self.idle[t] if self._expired(c, now)]
            if keep:
                self.idle[t] = keep
            else:
                del self.idle[t]
            if gone:
                self._close_later(gone)

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(max(1.0, min(self.idle_timeout, self.max_age) / 2))
            self.sweep()


pool = KumaPool(
    max_open=settings.KUMA_MAX_CONNECTIONS,
    wait=settings.KUMA_CONNECTION_WAIT,
    idle_timeout=settings.KUMA_IDLE_TIMEOUT,
    max_age=settings.KUMA_CONNECTION_MAX_AGE,
    max_opening=settings.KUMA_MAX_OPENING,
)
