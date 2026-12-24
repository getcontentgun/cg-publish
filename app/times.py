from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import BeforeValidator
from pydantic_core import PydanticCustomError

Clock = Callable[[], float]

DAY_S = 24 * 60 * 60
EXAMPLE = "2026-12-24T18:00:00+01:00"
LOCAL_ZONE = ZoneInfo("Europe/Berlin")


def _seconds(value: object) -> int:
    try:
        moment = datetime.fromisoformat(value.strip()) if isinstance(value, str) else None
        if moment is not None and moment.tzinfo is not None:
            return int(moment.timestamp())
    except (ValueError, OverflowError):
        moment = None
    if moment is None:
        raise PydanticCustomError("moment", f"must be an ISO 8601 time such as {EXAMPLE}")
    raise PydanticCustomError("moment", f"needs the offset from UTC, as in {EXAMPLE}")


# A time of a request, as ISO 8601 with an offset, in Unix seconds.
Moment = Annotated[int, BeforeValidator(_seconds)]


def timestamp(seconds: int | None) -> str | None:
    """A time for an answer, as ISO 8601 in UTC."""
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local(seconds: int) -> datetime:
    """A time for people, in the zone of ContentGun's customers."""
    return datetime.fromtimestamp(seconds, LOCAL_ZONE)
