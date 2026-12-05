# authentication.py
from fastapi import Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.security import OAuth2PasswordBearer
from uptime_kuma_api import UptimeKumaApi, UptimeKumaException
from typing import Optional
from contextlib import asynccontextmanager
import asyncio
import jwt
from pydantic import ValidationError

from utils.security import verify_password
from schemas.jwt import JWTData
from models.user import UserCreate, UserResponse
from config import settings, logger as logging
from utils import security

oauth2_token = OAuth2PasswordBearer(tokenUrl="/login/access-token/")


async def get_current_user(token: str = Depends(oauth2_token)):
    """Opens a Uptime Kuma connection for the request and closes it after.

    uptime_kuma_api blocks (it waits on Socket.IO events). Connecting and
    disconnecting run in FastAPI's thread pool here, and the routes that use
    the connection are plain def functions, which FastAPI also runs there, so
    the event loop stays free. When the routes were async the loop stalled
    behind every Kuma call, gunicorn's heartbeat stopped, and under load (a
    request per monitored app) the worker was killed after its timeout,
    dropping every request in flight. The connections were never closed either.

    At most KUMA_MAX_CONNECTIONS connections are open at once; other requests
    wait here, on the event loop rather than in a thread, so waiting requests
    can't take the threads the open ones need to finish. Each connection makes
    Kuma send its monitor and heartbeat lists, so unbounded connections slow
    Kuma down for everyone.
    """
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[security.ALGORITHM]
        )
        token_data = JWTData(**payload)

    except (jwt.exceptions.InvalidSignatureError, ValidationError) as e:
        logging.info(e)
        raise HTTPException(status_code=403, detail="invalid credentials")

    except jwt.exceptions.ExpiredSignatureError as e:
        logging.info(e)
        raise HTTPException(status_code=403, detail="Token expired !!")

    async with kuma_connection() as api:
        try:
            await run_in_threadpool(api.login_by_token, token_data.sub)
        except UptimeKumaException as e:
            logging.fatal(e)
            raise HTTPException(400, {"error": str(e)})
        yield {"token": token_data.sub, "api": api}


_kuma_slots: Optional[asyncio.Semaphore] = None


def kuma_slots() -> asyncio.Semaphore:
    # Made on first use, in the worker's event loop.
    global _kuma_slots
    if _kuma_slots is None:
        _kuma_slots = asyncio.Semaphore(settings.KUMA_MAX_CONNECTIONS)
    return _kuma_slots


def _disconnect(api: UptimeKumaApi):
    try:
        api.disconnect()
    except Exception as e:  # already closed by Kuma
        logging.info(f"disconnect: {e}")


@asynccontextmanager
async def kuma_connection():
    """A Uptime Kuma connection, within the connection limit, closed on exit."""
    slots = kuma_slots()
    try:
        await asyncio.wait_for(slots.acquire(), settings.KUMA_CONNECTION_WAIT)
    except asyncio.TimeoutError:
        raise HTTPException(503, {"error": "Uptime Kuma is busy, try again"})
    api = None
    try:
        try:
            api = await run_in_threadpool(UptimeKumaApi, settings.KUMA_SERVER)
        except UptimeKumaException as e:
            logging.fatal(e)
            raise HTTPException(502, {"error": str(e)})
        yield api
    finally:
        if api is not None:
            await run_in_threadpool(_disconnect, api)
        slots.release()


def authenticate(user: UserCreate, password: str) -> Optional[UserResponse]:
    if not user:
        return None

    if not verify_password(password, user.password_hash):
        return None
    return user
