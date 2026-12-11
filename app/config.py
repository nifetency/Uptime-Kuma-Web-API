from pydantic import AnyHttpUrl, BaseSettings
from fastapi.logger import logger as fast_api_logger
from typing import List
import secrets
import logging
import os

logger = logging.getLogger("gunicorn.error")
fast_api_logger.handlers = logger.handlers


class Settings(BaseSettings):
    PROJECT_NAME: str = "Uptime-Kuma-API"
    BACKEND_CORS_ORIGINS: List[AnyHttpUrl] = []

    ACCESS_TOKEN_EXPIRE: int = os.environ.get(
        "ACCESS_TOKEN_EXPIRATION", 60 * 24 * 8
    )  # 8 days
    SECRET_KEY: str = os.environ.get("SECRET_KEY", secrets.token_urlsafe(32))

    KUMA_SERVER: str = os.environ.get("KUMA_SERVER")
    KUMA_USERNAME: str = os.environ.get("KUMA_USERNAME")
    KUMA_PASSWORD: str = os.environ.get("KUMA_PASSWORD")

    ADMIN_PASSWORD: str = os.environ.get("ADMIN_PASSWORD")

    # Uptime Kuma connections open at once, in use or idle (utils/kuma.py),
    # and how long a request waits for one before answering 503.
    KUMA_MAX_CONNECTIONS: int = int(os.environ.get("KUMA_MAX_CONNECTIONS", 10))
    KUMA_CONNECTION_WAIT: float = float(os.environ.get("KUMA_CONNECTION_WAIT", 60))
    # An idle connection is closed after this many seconds, and any connection
    # after it has been open this long (its memory grows with every heartbeat).
    KUMA_IDLE_TIMEOUT: float = float(os.environ.get("KUMA_IDLE_TIMEOUT", 60))
    KUMA_CONNECTION_MAX_AGE: float = float(os.environ.get("KUMA_CONNECTION_MAX_AGE", 600))
    # Seconds a call to Kuma waits for its answer (python-socketio's default is
    # 60), and a login, which is slower for Kuma.
    KUMA_CALL_TIMEOUT: float = float(os.environ.get("KUMA_CALL_TIMEOUT", 20))
    KUMA_LOGIN_TIMEOUT: float = float(os.environ.get("KUMA_LOGIN_TIMEOUT", 60))
    # New Kuma connections opened (connected and logged in) at once.
    KUMA_MAX_OPENING: int = int(os.environ.get("KUMA_MAX_OPENING", 2))
    # After Kuma fails (a connection drops, a call or login times out), new
    # connections wait this many seconds, doubling with each failure in a row
    # up to the maximum; a request that succeeds starts it over.
    KUMA_RECONNECT_BACKOFF: float = float(os.environ.get("KUMA_RECONNECT_BACKOFF", 1))
    KUMA_RECONNECT_BACKOFF_MAX: float = float(os.environ.get("KUMA_RECONNECT_BACKOFF_MAX", 30))

    # Traceroutes to the monitors' hosts (utils/traceroute.py, GET
    # /monitors/traceroutes): a host is traced again when its last trace is
    # older than TRACEROUTE_INTERVAL seconds (0 turns traceroutes off), with
    # at most TRACEROUTE_CONCURRENCY at once, up to TRACEROUTE_MAX_HOPS hops,
    # waiting TRACEROUTE_WAIT seconds for each hop's answer.
    TRACEROUTE_INTERVAL: float = float(os.environ.get("TRACEROUTE_INTERVAL", 300))
    TRACEROUTE_CONCURRENCY: int = int(os.environ.get("TRACEROUTE_CONCURRENCY", 4))
    TRACEROUTE_MAX_HOPS: int = int(os.environ.get("TRACEROUTE_MAX_HOPS", 30))
    TRACEROUTE_WAIT: int = int(os.environ.get("TRACEROUTE_WAIT", 2))

    class Config:
        case_sensitive = True
        env_file = ".env"


settings = Settings()
