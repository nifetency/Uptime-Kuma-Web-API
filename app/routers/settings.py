from fastapi import APIRouter, Depends, HTTPException
from uptime_kuma_api import UptimeKumaApi, UptimeKumaException

from config import logger as logging
from schemas.api import API
from schemas.settings import Backup, ImportHandleType, Retention
from utils.deps import get_current_user
 
router = APIRouter(redirect_slashes=True)


@router.post("/upload_backup", description="Upload a Backup")
def upload_backup(backup: Backup, import_handle: ImportHandleType, cur_user: API = Depends(get_current_user)):
    api : UptimeKumaApi = cur_user['api']
    try :
        return api.upload_backup(backup.json(), import_handle)
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


# Longest retention accepted (10 years); 0 means forever.
MAX_KEEP_DAYS = 3650


def _keep_days(settings: dict) -> int:
    try:
        return int(settings.get("keepDataPeriodDays"))
    except (TypeError, ValueError):
        return 180  # Uptime Kuma's default when it was never set


@router.get("/retention", response_model=Retention, description="How long check history is kept")
def get_retention(cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        return {"keepDataPeriodDays": _keep_days(api.get_settings())}
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(400, str(e))
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


@router.put("/retention", response_model=Retention, description="Set how long check history is kept")
def put_retention(retention: Retention, cur_user: API = Depends(get_current_user)):
    days = retention.keepDataPeriodDays
    if days < 0 or days > MAX_KEEP_DAYS:
        raise HTTPException(422, f"keepDataPeriodDays must be 0 (forever) to {MAX_KEEP_DAYS}")
    api: UptimeKumaApi = cur_user['api']
    try:
        # set_settings() sends every setting, with its own defaults for the
        # ones not given: that would reset the others. Send the current
        # settings back with only the retention changed.
        settings = dict(api.get_settings())
        settings["keepDataPeriodDays"] = days
        api._call('setSettings', (settings, None))
        return {"keepDataPeriodDays": _keep_days(api.get_settings())}
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(400, str(e))
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))
