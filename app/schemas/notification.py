from typing import Optional
from pydantic import BaseModel, Extra

from uptime_kuma_api import NotificationType


class Notification(BaseModel):
    """A notification: its name and provider type, and the provider's own
    fields (smtpHost, smtpTo, webhookURL, ...) as extra keys, which
    uptime_kuma_api checks against the provider's options."""
    name: str
    type: NotificationType
    # Off by default: on, Kuma ticks the notification on every new monitor
    # (isDefault) or on every existing one (applyExisting).
    isDefault: bool = False
    applyExisting: bool = False

    class Config:
        extra = Extra.allow


class NotificationUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[NotificationType] = None
    isDefault: Optional[bool] = None
    applyExisting: Optional[bool] = None

    class Config:
        extra = Extra.allow
