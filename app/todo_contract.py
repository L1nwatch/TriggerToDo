"""Date scheduling inputs shared by TriggerToDo REST and FengDock MCP."""

import re
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictStr

DEFAULT_LIST_ID = "local-list-inbox"
REPEAT_TYPES = {
    "date:daily": "daily",
    "date:weekly": "weekly",
    "date:monthly": "monthly",
    "date:yearly": "yearly",
}
DATE_TRIGGER_REFS = ("date", *REPEAT_TYPES)

TriggerType = Literal["none", "date", "date:daily", "date:weekly", "date:monthly", "date:yearly"]
RecurrenceInterval = Annotated[int, Field(strict=True, ge=1)]
IdempotencyKey = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9._-]{1,128}$")]


def _validate_due_at(value: str) -> str:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ):
        raise ValueError("due_at must be RFC3339 with a UTC offset")
    try:
        parse_due_at(value).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("due_at must be a valid RFC3339 datetime") from None
    return value


def _validate_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("timezone must be a valid IANA timezone") from None
    return value


DueAt = Annotated[StrictStr, AfterValidator(_validate_due_at), Field(json_schema_extra={"format": "date-time"})]
IanaTimezone = Annotated[StrictStr, AfterValidator(_validate_timezone)]


def parse_due_at(value: str) -> datetime:
    dt = datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class DateScheduleChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    due_at: DueAt | None = None
    timezone: IanaTimezone | None = None
    trigger_type: TriggerType | None = None
    recurrence_interval: RecurrenceInterval | None = None


def schedule_patch(
    changes: DateScheduleChanges,
    *,
    due: dict[str, str] | None = None,
    trigger_ref: str | None = None,
    recurrence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a REST task patch using the current schedule for omitted values."""
    fields = changes.model_fields_set
    patch: dict[str, Any] = {}
    if "trigger_type" in fields:
        trigger_ref = None if changes.trigger_type in (None, "none") else changes.trigger_type
        patch["extensions"] = {"triggerRef": trigger_ref}

    if fields & {"due_at", "timezone"}:
        value = changes.due_at if "due_at" in fields else (due or {}).get("dateTime")
        zone = changes.timezone if "timezone" in fields else (due or {}).get("timeZone")
        if not value and changes.timezone:
            raise ValueError("timezone requires a due_at")
        patch["dueDateTime"] = {"dateTime": utc_iso(parse_due_at(value)), "timeZone": zone or "UTC"} if value else None
        due = patch["dueDateTime"]

    if trigger_ref in DATE_TRIGGER_REFS and not (due or {}).get("dateTime"):
        raise ValueError("Date triggers require due_at. To clear it, also set trigger_type to none.")

    if fields & {"trigger_type", "recurrence_interval"}:
        existing_pattern = (recurrence or {}).get("pattern") or {}
        repeat_type = REPEAT_TYPES.get(trigger_ref)
        if "trigger_type" not in fields and not repeat_type:
            repeat_type = existing_pattern.get("type")
        if repeat_type:
            interval = (changes.recurrence_interval if "recurrence_interval" in fields else existing_pattern.get("interval")) or 1
            if not due:
                raise ValueError("Recurrence requires due_at")
            start = parse_due_at(due["dateTime"]).astimezone(ZoneInfo(due["timeZone"])).date()
            pattern = existing_pattern if existing_pattern.get("type") == repeat_type else {}
            patch["recurrence"] = {
                "pattern": {**pattern, "type": repeat_type, "interval": interval},
                "range": (recurrence or {}).get("range") or {"type": "noEnd", "startDate": start.isoformat()},
            }
        elif changes.recurrence_interval is not None:
            raise ValueError("recurrence_interval requires a repeating date trigger")
        elif "trigger_type" in fields:
            patch["recurrence"] = None
    return patch
