"""Uptime Kuma connections, kept open and shared between requests.

Opening a connection is the expensive part of a request: Kuma answers a new,
logged-in socket by sending its whole monitor list and the recent heartbeats,
uptime and average ping of every monitor. With one connection per request,
nife's beat refresh (a request per monitored app) made Kuma do that 127 times
in a row, and requests waited seconds for it.

So connections stay open after a request, logged in, and the next request for
the same Kuma user takes one instead of opening its own. Connections are shared
by Kuma user, not by token (pool_key): nife and express-backend each log in and
keep their own token, and with connections kept per token, KUMA_MAX_CONNECTIONS
(2 in production) made them take turns. Each request from one evicted the
other's idle connection and logged in again: 16 to 31 logins a minute in
bursts on 7 December, after the backoff below was deployed (eviction isn't a
Kuma failure, so it didn't back off). Kuma's tokens name the user and carry a
hash of their password (h); tokens from before a password change don't share
with newer ones, and are checked by Kuma when they open their own connection. Each connection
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

After Kuma fails, new connections wait before opening (backoff). Kuma drops
sockets and stops answering when it is overloaded, and every replacement
connection made it send its whole monitor list and heartbeats again, which
loaded it further: on 7 December 2026 the API went from 12 logins a minute to
over 200, Kuma's CPU sat at 97 % and its write-ahead log grew to 536 MB until
both were restarted. Now each failure in a row (a connection dropped, a request
that ended in a server error, a connect or login that failed) doubles the wait
before the next new connection, from KUMA_RECONNECT_BACKOFF up to
KUMA_RECONNECT_BACKOFF_MAX seconds. Idle connections that still work are used
meanwhile. A request that needs a new one waits out a short backoff (up to
_BACKOFF_SLEEP_MAX seconds) and otherwise answers 503 with Retry-After at once:
nife gives up after 15 s, and a request that slept most of that only to log in
and hang up helped nobody. A client hanging up on a slow request counts as a
failure: its connection is closed (its call may still be running), so each
hang-up cost Kuma another login, and that was the loop. Each request that
succeeds takes one failure off, so the backoff ends once Kuma answers more
requests than it fails.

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
import base64
import json
import logging as std_logging
import math
import random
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


# Longest a request sleeps for the backoff before it answers 503 instead.
_BACKOFF_SLEEP_MAX = 2.0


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


def pool_key(token: str) -> str:
    """Which connections a Kuma token may use: those of the same Kuma user
    and password hash (the "username" and "h" of Kuma's JWT).

    The token is not verified here: it reached us inside the API's own JWT,
    which get_current_user verified, and the API put it there after Kuma
    issued it. A token that isn't a Kuma JWT keeps connections of its own.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        user = claims["username"]
        if not isinstance(user, str) or not user:
            raise ValueError
        return f"user:{user}:{claims.get('h', '')}"
    except Exception:
        return f"token:{token}"


def _disconnect(api) -> None:
    try:
        api.disconnect()
    except Exception as e:  # already closed by Kuma
        logging.info(f"disconnect: {e}")


class KumaPool:
    def __init__(self, max_open: int, wait: float, idle_timeout: float, max_age: float, max_opening: int = 2,
                 backoff: float = 1.0, backoff_max: float = 30.0):
        self.max_open = max_open
        self.max_opening = max(1, min(max_opening, max_open))
        self.wait = wait
        self.idle_timeout = idle_timeout
        self.max_age = max_age
        self.open = 0  # connections open, in use or idle
        self.idle: Dict[str, List[_Conn]] = {}  # by pool_key, most recently used last
        self._slots: Optional[asyncio.Semaphore] = None
        self._opening: Optional[asyncio.Semaphore] = None
        self._reaper: Optional[asyncio.Task] = None
        # backoff after Kuma fails (see the module docstring)
        self.backoff = backoff
        self.backoff_max = backoff_max
        self.failures = 0  # in a row
        self.not_before = 0.0  # monotonic time before which nothing new opens
        # counters, for tests and logs
        self.opened = 0
        self.reused = 0

    # ------------------------------------------------------------ public

    @asynccontextmanager
    async def session(self, token: str):
        """A connection logged in as token's Kuma user: an idle one if there
        is one (see pool_key)."""
        key = pool_key(token)
        await self._acquire()
        conn = None
        reusable = False
        try:
            conn = await self._take_idle(key)
            if conn is None:
                conn = await self._open_for(key, token)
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
                    self._give_back(key, conn, reusable)
            finally:
                self._slots.release()

    @asynccontextmanager
    async def one_off(self):
        """A new connection, not logged in, closed afterwards (for login)."""
        await self._acquire()
        conn = None
        try:
            await self._wait_out_backoff()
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

    async def _open_for(self, key: str, token: str) -> _Conn:
        """A new connection logged in with token, opened at most max_opening
        at a time; or an idle one that came back while this one waited."""
        try:
            await asyncio.wait_for(self._opening.acquire(), self.wait)
        except asyncio.TimeoutError:
            raise HTTPException(503, {"error": "Uptime Kuma is busy, try again"})
        try:
            conn = await self._take_idle(key)
            if conn is None:
                await self._wait_out_backoff()
                conn = await self._take_idle(key)  # one may have come back meanwhile
            if conn is not None:
                self.reused += 1
                return conn
            conn = await self._connect()
            try:
                await run_in_threadpool(login_by_token, conn.api, token)
            except BaseException as e:
                await self._close([conn])
                if _is_kuma_trouble(e):
                    self._failed("login")
                raise
            return conn
        finally:
            self._opening.release()

    # ------------------------------------------------------------ backoff

    def _failed(self, what: str) -> None:
        """Kuma failed: hold back new connections for longer each time."""
        self.failures += 1
        if self.backoff <= 0:
            return
        delay = min(self.backoff_max, self.backoff * 2 ** min(self.failures - 1, 30))
        delay *= random.uniform(1.0, 1.25)  # so workers don't come back in step
        self.not_before = max(self.not_before, time.monotonic() + delay)
        logging.warning(f"Kuma {what} failed ({self.failures} in a row): "
                        f"no new connection for {delay:.1f} s")

    def _succeeded(self) -> None:
        """Kuma answered: one failure fewer; the backoff ends at none."""
        if not self.failures:
            return
        self.failures -= 1
        if not self.failures:
            logging.info("Kuma answering again: new connections may open")
            self.not_before = 0.0

    async def _wait_out_backoff(self) -> None:
        """Waits until new connections may open; 503 if that is too long."""
        delay = self.not_before - time.monotonic()
        if delay <= 0:
            return
        if delay > min(self.wait, _BACKOFF_SLEEP_MAX):
            raise HTTPException(503, {"error": "Uptime Kuma is recovering, try again"},
                                headers={"Retry-After": str(math.ceil(delay))})
        await asyncio.sleep(delay)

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

    async def _take_idle(self, key: str) -> Optional[_Conn]:
        """An idle connection for key that is still good; drops bad ones."""
        conns = self.idle.get(key, [])
        now = time.monotonic()
        stale = []
        found = None
        dropped = False
        while conns:
            c = conns.pop()
            if self._expired(c, now):
                stale.append(c)
                continue
            if _connected(c.api):
                found = c
                break
            dropped = True
            stale.append(c)
        if dropped:
            self._failed("connection (dropped while idle)")
        if not conns:
            self.idle.pop(key, None)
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
            # timeout: uptime_kuma_api 1.x passes its own (10 s by default) to
            # every call, which would override KUMA_CALL_TIMEOUT.
            api = await run_in_threadpool(UptimeKumaApi, settings.KUMA_SERVER, timeout=settings.KUMA_CALL_TIMEOUT)
        except UptimeKumaException as e:
            self.open -= 1
            logging.fatal(e)
            self._failed("connect")
            raise HTTPException(502, {"error": str(e)})
        except asyncio.CancelledError:
            self.open -= 1
            raise
        except BaseException:
            self.open -= 1
            self._failed("connect")
            raise
        _settle_in(api)
        self.opened += 1
        return _Conn(api)

    def _give_back(self, key: str, c: _Conn, reusable: bool) -> None:
        """Synchronous, so a cancelled request can't stop halfway: a broken
        connection is closed in the background."""
        now = time.monotonic()
        connected = _connected(c.api)
        if reusable and connected:
            self._succeeded()
        else:
            self._failed("request" if connected else "connection (dropped)")
        if reusable and now - c.opened < self.max_age and connected:
            c.used = now
            self.idle.setdefault(key, []).append(c)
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


def _is_kuma_trouble(e: BaseException) -> bool:
    """Whether a failed login means Kuma is in trouble, not that the token
    was wrong (UptimeKumaException) or the request was cancelled."""
    if isinstance(e, HTTPException):
        return e.status_code >= 500
    return not isinstance(e, (UptimeKumaException, asyncio.CancelledError))


pool = KumaPool(
    max_open=settings.KUMA_MAX_CONNECTIONS,
    wait=settings.KUMA_CONNECTION_WAIT,
    idle_timeout=settings.KUMA_IDLE_TIMEOUT,
    max_age=settings.KUMA_CONNECTION_MAX_AGE,
    max_opening=settings.KUMA_MAX_OPENING,
    backoff=settings.KUMA_RECONNECT_BACKOFF,
    backoff_max=settings.KUMA_RECONNECT_BACKOFF_MAX,
)
