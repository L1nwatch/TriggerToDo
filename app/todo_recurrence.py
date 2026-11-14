"""Compute the next occurrence using TriggerToDo's calendar intervals."""

import json
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.todo_contract import DATE_TRIGGER_REFS, REPEAT_TYPES, parse_due_at, utc_iso

PERIODS = {
    "daily": "daily",
    "weekly": "weekly",
    "relativeweekly": "weekly",
    "monthly": "monthly",
    "absolutemonthly": "monthly",
    "relativemonthly": "monthly",
    "yearly": "yearly",
    "absoluteyearly": "yearly",
    "relativeyearly": "yearly",
}


def _advance(anchor: datetime, period: str, amount: int) -> datetime:
    if period == "daily":
        return anchor + timedelta(days=amount)
    if period == "weekly":
        return anchor + timedelta(weeks=amount)
    months = amount if period == "monthly" else 12 * amount
    year, month_index = divmod(anchor.year * 12 + anchor.month - 1 + months, 12)
    month = month_index + 1
    return anchor.replace(year=year, month=month, day=min(anchor.day, monthrange(year, month)[1]))


def _elapsed_periods(start: datetime, end: datetime, period: str) -> int:
    if period in {"daily", "weekly"}:
        days = (end.date() - start.date()).days
        return days if period == "daily" else days // 7
    months = (end.year - start.year) * 12 + end.month - start.month
    return months if period == "monthly" else months // 12


def next_due_datetime(
    due_at: str | None,
    due_timezone: str | None,
    recurrence_json: str | None,
    trigger_ref: str | None,
    anchor_at: str | None,
    *,
    now: datetime,
) -> str | None:
    ref = (trigger_ref or "").strip().lower()
    try:
        pattern = (json.loads(recurrence_json).get("pattern") or {}) if recurrence_json else {}
        interval = max(int(pattern.get("interval") or 1), 1)
        period = REPEAT_TYPES.get(ref) or PERIODS.get(str(pattern.get("type") or "").lower())
    except (AttributeError, TypeError, ValueError):
        return None
    if not period:
        return None

    # Keep existing completion-relative scheduling for recurrence without an explicit date trigger.
    if ref not in DATE_TRIGGER_REFS or not due_at:
        return utc_iso(_advance(now, period, interval))

    try:
        due = parse_due_at(due_at)
        anchor = parse_due_at(anchor_at or due_at)
    except ValueError:
        return utc_iso(_advance(now, period, interval))
    try:
        zone = ZoneInfo(due_timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc

    anchor = anchor.astimezone(zone)
    threshold = max(due, now)
    step = max(1, _elapsed_periods(anchor, threshold.astimezone(zone), period) // interval)
    while True:
        # Round-tripping through UTC shifts nonexistent wall times forward by the DST gap.
        candidate = _advance(anchor, period, interval * step).replace(fold=anchor.fold).astimezone(timezone.utc)
        if candidate > threshold:
            return utc_iso(candidate)
        step += 1
