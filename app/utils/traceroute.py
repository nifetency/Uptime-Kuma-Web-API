"""Traceroutes from this Kuma's network to the hosts of its monitors.

The checks of a monitor run from where its Uptime Kuma runs, and so does this
API. A traceroute from here shows the network path Kuma's checks take, and
where on it latency or loss begins: what nife's root-cause view shows next to a
slow or failing site, per region when nife has one Kuma per region.

GET /monitors/traceroutes answers from what is already traced and starts, in
the background, a new trace of every host whose last one is older than
TRACEROUTE_INTERVAL. So the caller's regular poll (nife reads it next to
/monitors/beats) keeps the traces fresh, and nothing runs while nobody asks.
GET /monitors/{id}/traceroute?fresh=true traces one monitor's host now.

Traces use the system's traceroute (UDP probes, which need no privileges), one
probe per hop, at most TRACEROUTE_CONCURRENCY at once. Results live in memory:
a restart loses them, and the next poll traces again.
"""
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from config import settings, logger

# Monitor types whose target is a URL, and those whose target is a hostname.
_URL_TYPES = {"http", "keyword", "json-query", "real-browser", "grpc-keyword"}
_HOST_TYPES = {"ping", "port", "dns", "tailscale-ping", "steam", "gamedig", "mqtt",
               "sqlserver", "postgres", "mysql", "mongodb", "radius", "redis"}

_HEADER = re.compile(r"^traceroute to \S+ \(([^)]+)\)")
# " 1  172.17.0.1  0.119 ms", " 2  *", " 3  10.0.0.1  4.2 ms !H"
_HOP = re.compile(r"^\s*(\d+)\s+(\*|[0-9a-fA-F.:]+)(?:\s+([\d.]+)\s*ms)?")
_HOST_OK = re.compile(r"^[A-Za-z0-9.:_-]{1,253}$")


def monitor_host(monitor: dict) -> Optional[str]:
    """The host a monitor checks, or None for types without one (push, group)."""
    kind = monitor.get("type")
    if kind in _URL_TYPES or (kind is None and monitor.get("url")):
        url = monitor.get("url") or ""
        if "://" not in url:
            url = "http://" + url
        host = urlsplit(url).hostname
    elif kind in _HOST_TYPES:
        host = monitor.get("hostname")
    else:
        host = None
    host = (host or "").strip().strip("[]")
    # Never hand anything else to the command line.
    if not host or host.startswith("-") or not _HOST_OK.match(host):
        return None
    return host


def parse(output: str) -> Tuple[Optional[str], List[dict]]:
    """traceroute -n -q 1 output: (the destination's address, hops)."""
    dest = None
    hops: List[dict] = []
    for line in output.splitlines():
        m = _HEADER.match(line)
        if m:
            dest = m.group(1)
            continue
        m = _HOP.match(line)
        if not m:
            continue
        num, ip, rtt = int(m.group(1)), m.group(2), m.group(3)
        if ip == "*" or rtt is None:
            hops.append({"hop": num, "ip": None, "rtt_ms": None, "loss": 1.0})
        else:
            hops.append({"hop": num, "ip": ip, "rtt_ms": float(rtt), "loss": 0.0})
    return dest, hops


def problem_hop(hops: List[dict]) -> Optional[int]:
    """The first hop where the path looks wrong: no answer, or a round trip
    more than three times the previous answering hop's and over 50 ms. Hops
    after the last answering one aren't counted: many routers and hosts drop
    traceroute probes and still forward traffic."""
    last_answer = max((h["hop"] for h in hops if h["ip"]), default=0)
    prev = None
    for h in hops:
        if h["hop"] > last_answer:
            break
        if h["ip"] is None:
            return h["hop"]
        if prev and h["rtt_ms"] > prev * 3 and h["rtt_ms"] > 50:
            return h["hop"]
        prev = h["rtt_ms"]
    return None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(host: str) -> dict:
    """Trace host now. Never raises: a failure is in the result's error."""
    started = time.monotonic()
    result = {"host": host, "sampled_at": _now(), "reached": False,
              "problem_hop": None, "hops": [], "error": None}
    cmd = ["traceroute", "-n", "-q", "1",
           "-m", str(settings.TRACEROUTE_MAX_HOPS),
           "-w", str(settings.TRACEROUTE_WAIT), "--", host]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=settings.TRACEROUTE_MAX_HOPS * settings.TRACEROUTE_WAIT + 10)
        out = proc.stdout
        if proc.returncode != 0 and not out.strip():
            result["error"] = (proc.stderr.strip().splitlines() or ["traceroute failed"])[0]
    except FileNotFoundError:
        result["error"] = "traceroute is not installed"
        out = ""
    except subprocess.TimeoutExpired as e:
        result["error"] = "traceroute took too long"
        out = e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
    dest, hops = parse(out)
    result["ip"] = dest
    result["hops"] = hops
    result["reached"] = bool(dest and hops and hops[-1]["ip"] == dest)
    result["problem_hop"] = problem_hop(hops)
    result["duration_s"] = round(time.monotonic() - started, 1)
    return result


class Tracer:
    """The latest trace of each host, and the traces running now."""

    def __init__(self, runner=run):
        self._run = runner
        self._lock = threading.Lock()
        self._results: Dict[str, dict] = {}
        self._done_at: Dict[str, float] = {}
        self._running: set = set()
        self._pool: Optional[ThreadPoolExecutor] = None

    def _executor(self) -> ThreadPoolExecutor:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=max(1, settings.TRACEROUTE_CONCURRENCY),
                                            thread_name_prefix="traceroute")
        return self._pool

    def _trace(self, host: str) -> dict:
        try:
            result = self._run(host)
        except Exception as e:  # a runner bug must not leave the host "running"
            logger.error(f"traceroute {host}: {e}")
            result = {"host": host, "sampled_at": _now(), "reached": False,
                      "problem_hop": None, "hops": [], "error": str(e)}
        with self._lock:
            self._results[host] = result
            self._done_at[host] = time.monotonic()
            self._running.discard(host)
        return result

    def _stale(self, host: str, now: float) -> bool:
        done = self._done_at.get(host)
        return done is None or now - done >= settings.TRACEROUTE_INTERVAL

    def refresh(self, hosts: Iterable[str]) -> List[str]:
        """Start tracing, in the background, each host not traced within
        TRACEROUTE_INTERVAL and not already being traced. Returns them."""
        if settings.TRACEROUTE_INTERVAL <= 0:
            return []
        now = time.monotonic()
        started = []
        with self._lock:
            for host in set(hosts):
                if host in self._running or not self._stale(host, now):
                    continue
                self._running.add(host)
                started.append(host)
        for host in started:
            self._executor().submit(self._trace, host)
        return started

    def trace_now(self, host: str) -> dict:
        """Trace host and wait for it (or for the trace already running)."""
        with self._lock:
            running = host in self._running
            if not running:
                self._running.add(host)
        if not running:
            return self._trace(host)
        deadline = time.monotonic() + settings.TRACEROUTE_MAX_HOPS * settings.TRACEROUTE_WAIT + 15
        while time.monotonic() < deadline:
            with self._lock:
                if host not in self._running:
                    return self._results[host]
            time.sleep(0.2)
        raise TimeoutError(f"traceroute to {host} is still running")

    def latest(self, host: str) -> Optional[dict]:
        with self._lock:
            return self._results.get(host)

    def running(self, host: str) -> bool:
        with self._lock:
            return host in self._running

    def forget_except(self, hosts: Iterable[str]) -> None:
        """Drop results of hosts no monitor checks any more."""
        keep = set(hosts)
        with self._lock:
            for host in list(self._results):
                if host not in keep and host not in self._running:
                    del self._results[host]
                    self._done_at.pop(host, None)


tracer = Tracer()
