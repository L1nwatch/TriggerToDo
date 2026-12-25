"""Trusted Anki reviewer -> durable receipt -> one English Daily occurrence."""

import logging
from datetime import date, datetime, timedelta, timezone
from secrets import compare_digest
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from sqlalchemy.orm import Session

from app.anki_daily import end_of_day, series_query
from app.config import Settings, get_settings
from app.db import SessionLocal, get_db
from app.models import AnkiCompletion, AnkiEvent
from app.routes_exercises import require_local_reader
from app.routes_todo import _complete_occurrence, _lock_task_writes, _raw_task
from app.todo_contract import DueAt, IanaTimezone, IdempotencyKey, parse_due_at, utc_iso

router = APIRouter(tags=["anki"])
logger = logging.getLogger(__name__)
RETRYABLE = ("pending", "failed")


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: IdempotencyKey
    deck_id: Annotated[StrictStr, Field(min_length=1, max_length=64)]
    finished_at: DueAt
    reviewed_count: Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]


def require_reviewer(request: Request, settings: Settings = Depends(get_settings)):
    if not settings.anki_sync_token or not settings.anki_deck_id:
        raise HTTPException(503, "Anki sync is not configured")
    expected = f"Bearer {settings.anki_sync_token}".encode()
    if not compare_digest(request.headers.get("authorization", "").encode(), expected):
        raise HTTPException(403, "Anki reviewer authentication required")


def _local_date(value, zone: ZoneInfo) -> date | None:
    if isinstance(value, dict):
        value = value.get("dateTime")
    if isinstance(value, str):
        try:
            return parse_due_at(value).astimezone(zone).date()
        except (ValueError, OverflowError):
            return None
    return None


def _completed_day(row, zone: ZoneInfo) -> date | None:
    if row.status == "completed":
        return _local_date(_raw_task(row).get("completedDateTime"), zone)
    return None


def _check_daily(db: Session, receipt: AnkiCompletion, settings: Settings):
    zone = ZoneInfo(settings.watch0_timezone)
    day = date.fromisoformat(receipt.day)
    rows = series_query(db, settings).all()
    for row in rows:
        if _completed_day(row, zone) == day:
            return "manual", row.graph_task_id
    # A late delivery or retry may report history but must never move the live series.
    if day != datetime.now(zone).date():
        return "past_date", None
    pending = [row for row in rows if row.status != "completed"]
    if len(pending) != 1:
        return "pending", None
    task = pending[0]
    due = _local_date(task.due_datetime, zone)
    if (not due or due > day or task.trigger_ref != "date:daily" or _raw_task(task).get("nextTaskId")
            or task.status not in ("notStarted", "inProgress", "waitingOnOthers", "deferred")):
        return "pending", None
    successor = _complete_occurrence(db, task, next_after=end_of_day(day, zone), completed_at=receipt.finished_at)
    if not successor or (_local_date(successor.due_datetime, zone) or date.min) <= day:
        raise ValueError("Expected a later Daily occurrence")
    return "auto", task.graph_task_id


def _process(db: Session, day: str, settings: Settings) -> AnkiCompletion:
    # Serialize against both UI/MCP completion and other workers. Re-read the
    # receipt after acquiring the lock even on sessions with expire_on_commit=False.
    _lock_task_writes(db)
    receipt = db.get(AnkiCompletion, day, populate_existing=True)
    if receipt.daily_status in RETRYABLE:
        try:
            with db.begin_nested():
                receipt.daily_status, receipt.task_id = _check_daily(db, receipt, settings)
        except Exception:
            logger.exception("English Daily transaction failed for %s", day)
            receipt.daily_status = "failed"
    db.commit()
    return receipt


def retry_pending():
    settings = get_settings()
    with SessionLocal() as db:
        days = db.query(AnkiCompletion.day).filter(AnkiCompletion.daily_status.in_(RETRYABLE)).all()
        for (day,) in days:
            _process(db, day, settings)


@router.post("/internal/anki-completions", include_in_schema=False, dependencies=[Depends(require_reviewer)])
def record_completion(payload: Completion, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    if payload.deck_id != settings.anki_deck_id:
        raise HTTPException(422, "Unexpected deck")
    finished = parse_due_at(payload.finished_at)
    local = _local_date(payload.finished_at, ZoneInfo(settings.watch0_timezone))
    if local is None or finished > datetime.now(timezone.utc):
        raise HTTPException(422, "Invalid or future review time")
    day = local.isoformat()
    _lock_task_writes(db)
    event = db.get(AnkiEvent, payload.event_id)
    if event and event.day != day:
        raise HTTPException(409, "Event already recorded for another day")
    if not db.get(AnkiCompletion, day):
        db.add(AnkiCompletion(day=day, deck_id=payload.deck_id, finished_at=utc_iso(finished),
                              reviewed_count=payload.reviewed_count))
        db.flush()
    if not event:
        db.add(AnkiEvent(event_id=payload.event_id, day=day))
    db.commit()  # Never lose the evidence if the task transaction fails or the process exits.
    receipt = _process(db, day, settings)
    return _item(local, receipt)


def _item(day: date, receipt: AnkiCompletion | None, manual_id: str | None = None):
    return {
        "date": day.isoformat(), "watch0_date": receipt.day if receipt else None,
        "deck_id": receipt.deck_id if receipt else None,
        "finished_at": receipt.finished_at if receipt else None,
        "reviewed_count": receipt.reviewed_count if receipt else None,
        "sync_status": "synced" if receipt else "no_receipt",
        "daily_status": "manual" if manual_id else receipt.daily_status if receipt else "unknown",
        "task_id": manual_id or (receipt.task_id if receipt else None),
    }


@router.get("/internal/anki-completions", include_in_schema=False, dependencies=[Depends(require_local_reader)])
def list_completions(start_date: date, end_date: date, timezone: IanaTimezone | None = None,
                     db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    span = (end_date - start_date).days
    if not 0 <= span < 366:
        raise HTTPException(422, "Expected an inclusive range of 1 to 366 days")
    watch_zone = ZoneInfo(settings.watch0_timezone)
    zone = ZoneInfo(timezone) if timezone else watch_zone
    # UTC offsets can shift an instant by up to two calendar dates. Filter by
    # the actual instant, never reassign a Daily when a reader changes timezone.
    lower = start_date - timedelta(days=min(2, start_date.toordinal() - 1))
    upper = end_date + timedelta(days=min(2, (date.max - end_date).days))
    receipts = db.query(AnkiCompletion).filter(AnkiCompletion.day.between(
        lower.isoformat(), upper.isoformat())).order_by(AnkiCompletion.finished_at).all()
    linked = {r.task_id for r in receipts if r.task_id}
    manual = {}
    for task in series_query(db, settings).all():
        day = _completed_day(task, watch_zone)
        if day and task.graph_task_id not in linked:
            manual[day.isoformat()] = (task.graph_task_id, _completed_day(task, zone))
    by_date = {}
    for receipt in receipts:
        day = _local_date(receipt.finished_at, zone)
        manual_id, _ = manual.pop(receipt.day, (None, None))
        by_date.setdefault(day, []).append(_item(day, receipt, manual_id))
    manual_by_date = {day: task_id for task_id, day in manual.values()}
    items = []
    for offset in range(span + 1):
        day = end_date - timedelta(days=offset)
        items.extend(by_date.get(day) or [_item(day, None, manual_by_date.get(day))])
    return {"timezone": zone.key, "watch0_timezone": watch_zone.key, "count": len(items), "items": items}
