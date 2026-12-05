from typing import Any, Callable
from fastapi import HTTPException
from config import logger as logging
from uptime_kuma_api import UptimeKumaException


def handle_api_exceptions(func: Callable[..., Any], *args, **kwargs) -> Any:
    # Synchronous: the routes that call it are plain def functions, which
    # FastAPI runs in its thread pool (see utils/deps.py).
    try:
        return func(*args, **kwargs)
    except UptimeKumaException as e:
        logging.error(e)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(status_code=500, detail="Unexpected Error: " + str(e))
