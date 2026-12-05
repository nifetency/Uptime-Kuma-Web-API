# authentication.py
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from uptime_kuma_api import UptimeKumaException
from typing import Optional
import jwt
from pydantic import ValidationError

from utils.security import verify_password
from schemas.jwt import JWTData
from models.user import UserCreate, UserResponse
from config import settings, logger as logging
from utils import security, kuma

oauth2_token = OAuth2PasswordBearer(tokenUrl="/login/access-token/")


async def get_current_user(token: str = Depends(oauth2_token)):
    """A Uptime Kuma connection for the request, logged in with the caller's
    Kuma token: one left open by an earlier request when there is one (see
    utils/kuma.py). It goes back to the pool when the request ends.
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

    try:
        async with kuma.pool.session(token_data.sub) as api:
            yield {"token": token_data.sub, "api": api}
    except UptimeKumaException as e:  # logging in with the token failed
        logging.fatal(e)
        raise HTTPException(400, {"error": str(e)})


def authenticate(user: UserCreate, password: str) -> Optional[UserResponse]:
    if not user:
        return None

    if not verify_password(password, user.password_hash):
        return None
    return user
