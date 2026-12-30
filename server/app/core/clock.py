from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.core.config import get_settings

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

_override_now: datetime | None = None


def set_clock_override(dt: datetime | None) -> None:
    """Test-only/runtime clock override in UTC."""
    global _override_now
    if dt is None:
        _override_now = None
    elif dt.tzinfo is None:
        _override_now = dt.replace(tzinfo=UTC)
    else:
        _override_now = dt.astimezone(UTC)


def utc_now() -> datetime:
    """Return current UTC datetime, respecting override or FIXED_CLOCK_ISO."""
    if _override_now is not None:
        return _override_now
    settings = get_settings()
    if settings.fixed_clock_iso and settings.app_env.lower() != "production":
        parsed = datetime.fromisoformat(settings.fixed_clock_iso.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return datetime.now(UTC)


def shanghai_now() -> datetime:
    return utc_now().astimezone(SHANGHAI_TZ)


def shanghai_today() -> date:
    return shanghai_now().date()
