"""Notifications: how Uptime Kuma tells people a monitor went down or up
(email, webhook, Telegram, ...). Create one, then put its id in a monitor's
notificationIDList.

Secrets in the stored settings (passwords, tokens, keys, webhook URLs) are
never returned: they read as "********".
"""
from fastapi import APIRouter, Depends, HTTPException, Path
from uptime_kuma_api import UptimeKumaApi, UptimeKumaException

from config import logger as logging
from schemas.api import API
from schemas.notification import Notification, NotificationUpdate
from utils.deps import get_current_user

router = APIRouter(redirect_slashes=True)

REDACTED = "********"
_SECRET_PARTS = ("password", "secret", "token", "key", "webhook", "auth", "dsn")


def _is_secret(field: str) -> bool:
    f = field.lower()
    return f not in ("isdefault",) and any(p in f for p in _SECRET_PARTS)


def redact(notification: dict) -> dict:
    out = {}
    for k, v in notification.items():
        if _is_secret(k) and isinstance(v, str) and v:
            out[k] = REDACTED
        else:
            out[k] = v.value if hasattr(v, "value") else v
    return out


def _fields(model) -> dict:
    data = model.dict(exclude_unset=True)
    # A redacted value sent back unchanged keeps the stored secret.
    return {k: v for k, v in data.items() if v != REDACTED}


@router.get("", description="Get all notifications (secrets redacted)")
def get_notifications(cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        return {"notifications": [redact(n) for n in api.get_notifications()]}
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


@router.get("/{notification_id}", description="Get a notification by id (secrets redacted)")
def get_notification(notification_id: int = Path(...), cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        return {"notification": redact(api.get_notification(notification_id))}
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Notification not found !"})
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


@router.post("", description="Add a notification")
def add_notification(notification: Notification, cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    data = {k: v for k, v in notification.dict().items() if v != REDACTED}
    try:
        return api.add_notification(**data)
    except (TypeError, ValueError) as e:  # unknown or missing provider fields
        logging.error(e)
        raise HTTPException(422, str(e))
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


@router.patch("/{notification_id}", description="Update a notification: only the fields sent change")
def update_notification(notification: NotificationUpdate, notification_id: int = Path(...),
                        cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        return api.edit_notification(notification_id, **_fields(notification))
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Notification not found !"})
    except (TypeError, ValueError) as e:
        logging.error(e)
        raise HTTPException(422, str(e))
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


@router.delete("/{notification_id}", description="Delete a notification")
def delete_notification(notification_id: int = Path(...), cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        return api.delete_notification(notification_id)
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Notification not found !"})
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))


@router.post("/{notification_id}/test", description="Send a test message through a stored notification")
def test_stored_notification(notification_id: int = Path(...), cur_user: API = Depends(get_current_user)):
    api: UptimeKumaApi = cur_user['api']
    try:
        n = api.get_notification(notification_id)
    except UptimeKumaException as e:
        logging.info(e)
        raise HTTPException(404, {"message": "Notification not found !"})
    fields = {k: v for k, v in n.items() if k not in ("id", "active", "userId")}
    try:
        resp = api.test_notification(**fields)
    except (TypeError, ValueError) as e:
        raise HTTPException(422, str(e))
    except UptimeKumaException as e:  # Kuma tried and the provider refused
        raise HTTPException(502, str(e))
    except Exception as e:
        logging.fatal(e)
        raise HTTPException(500, str(e))
    return resp
