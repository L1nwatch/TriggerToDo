"""Record a minimal exercise receipt and complete the matching Daily atomically."""

from datetime import date, datetime, time
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool, field_validator
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import ExerciseCompletion, TodoTaskCache
from app.routes_todo import _complete_occurrence, _lock_task_writes, _raw_task
from app.todo_contract import parse_due_at

router = APIRouter(tags=["exercises"])
ZONE = ZoneInfo("America/Toronto")


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: date
    routine: Literal["back_rehab"]
    completed: StrictBool

    @field_validator("day", mode="before")
    @classmethod
    def check_day(cls, value):
        if not isinstance(value, str) or len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError("Expected YYYY-MM-DD")
        return value

    @field_validator("completed")
    @classmethod
    def check_completed(cls, value):
        if not value:
            raise ValueError("Only completed sessions can be recorded")
        return value


@lru_cache(maxsize=1)
def _access_keys(issuer: str):
    return jwt.PyJWKClient(f"{issuer}/cdn-cgi/access/certs", timeout=5)


def require_exercise_access(request: Request, settings: Settings = Depends(get_settings)):
    issuer = settings.exercise_access_issuer.rstrip("/")
    audience = settings.exercise_access_audience
    token = request.headers.get("cf-access-jwt-assertion")
    if not issuer or not audience:
        raise HTTPException(503, "Exercise sync is not configured")
    if not token or request.headers.get("origin") != f"https://{request.headers.get('host', '')}":
        raise HTTPException(403, "Exercise access required")
    try:
        key = _access_keys(issuer).get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], issuer=issuer, audience=audience,
                            options={"require": ["exp", "sub"]})
    except jwt.exceptions.PyJWKClientConnectionError:
        raise HTTPException(503, "Access verification unavailable") from None
    except jwt.PyJWTError:
        raise HTTPException(403, "Invalid exercise access") from None
    if claims.get("type") != "app" or not claims.get("sub"):
        raise HTTPException(403, "Application token required")


def _local_day(value) -> date | None:
    if isinstance(value, dict):
        value = value.get("dateTime")
    if not isinstance(value, str):
        return None
    try:
        return parse_due_at(value).astimezone(ZONE).date()
    except (ValueError, OverflowError):
        return None


def _check_daily(db: Session, settings: Settings, today: date) -> str:
    # Only the configured series can be changed. No task identifiers come from the browser.
    rows = db.query(TodoTaskCache).filter_by(
        graph_list_id=settings.exercise_daily_list_id, title=settings.exercise_daily_title,
        trigger_ref="date:daily", deleted=False,
    ).all()
    pending = []
    for row in rows:
        if row.status == "completed":
            if _local_day(_raw_task(row).get("completedDateTime")) == today:
                return "already_completed"
        elif row.status in ("notStarted", "inProgress", "waitingOnOthers", "deferred"):
            pending.append(row)
    if len(pending) != 1:
        return "ambiguous" if pending else "unmatched"
    task = pending[0]
    due = _local_day(task.due_datetime)
    if not due or due > today:
        return "not_due"
    # An overdue occurrence completed this morning must not generate another one this afternoon.
    _complete_occurrence(db, task, next_after=datetime.combine(today, time.max, tzinfo=ZONE))
    return "completed"


@router.post("/exercises/api/completions", dependencies=[Depends(require_exercise_access)])
def record_completion(payload: Completion, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    if not settings.exercise_daily_list_id or not settings.exercise_daily_title:
        raise HTTPException(503, "Exercise Daily is not configured")
    _lock_task_writes(db)
    today = datetime.now(ZONE).date()
    if payload.day > today:
        raise HTTPException(422, "Future exercise day")
    day = payload.day.isoformat()
    receipt = db.get(ExerciseCompletion, (day, payload.routine))
    if receipt is None:
        # A delayed upload is evidence for its original day only.
        status = _check_daily(db, settings, today) if payload.day == today else "past_date"
        receipt = ExerciseCompletion(day=day, routine=payload.routine, daily_status=status)
        db.add(receipt)
    result = {"day": day, "routine": payload.routine, "completed": True, "daily_status": receipt.daily_status}
    db.commit()
    return result


def require_local_reader(request: Request):
    # The MCP service shares this container. Never serve history through a frontend proxy.
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(403, "Local exercise reader required")


@router.get("/internal/exercise-completions", include_in_schema=False, dependencies=[Depends(require_local_reader)])
def list_completions(start_date: date, end_date: date, db: Session = Depends(get_db)):
    if not 0 <= (end_date - start_date).days < 366:
        raise HTTPException(422, "Expected an inclusive range of 1 to 366 days")
    rows = db.query(ExerciseCompletion).filter(
        ExerciseCompletion.day.between(start_date.isoformat(), end_date.isoformat())
    ).order_by(ExerciseCompletion.day.desc()).all()
    return {
        "timezone": ZONE.key, "count": len(rows),
        "items": [{"day": r.day, "routine": r.routine, "completed": True, "daily_status": r.daily_status} for r in rows],
    }
