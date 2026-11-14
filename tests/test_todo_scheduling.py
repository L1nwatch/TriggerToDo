import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.models import TodoTaskCache, TriggerRule
from app.routes_todo import (
    ScheduledTaskUpdate,
    complete_task,
    create_task,
    delete_task,
    update_task,
)
from app.schemas import GraphTaskCreate
from app.todo_contract import DEFAULT_LIST_ID, DateScheduleChanges, schedule_patch
from app.todo_recurrence import next_due_datetime
from app.trigger_engine import TriggerEngine


def create_scheduled(db, trigger_type="date", due_at="2099-02-08T19:00:00-05:00"):
    schedule = schedule_patch(DateScheduleChanges(
        due_at=due_at, timezone="America/Toronto", trigger_type=trigger_type,
    ))
    schedule["extensions"].update(wfStatus="wait-for-trigger", pool="review")
    return create_task(
        DEFAULT_LIST_ID, GraphTaskCreate(title="Scheduled task", **schedule), request=None, db=db,
    )


def test_one_time_date_survives_rules_and_completes_without_successor(db_session):
    task = create_scheduled(db_session)
    row = db_session.query(TodoTaskCache).one()
    assert task["dueDateTime"] == {"dateTime": "2099-02-09T00:00:00Z", "timeZone": "America/Toronto"}
    db_session.add(TriggerRule(name="Rule", source_pool="review", target_wf_status="todo", enabled=True))
    db_session.commit()
    assert TriggerEngine(interval_seconds=60).run_once_for_user(db_session)["moved"] == 0
    assert (row.wf_status, row.trigger_ref) == ("wait-for-trigger", "date")

    result = complete_task(DEFAULT_LIST_ID, task["id"], request=None, db=db_session)
    assert result["status"] == "completed"
    assert result["nextTask"] is None
    assert not result["alreadyCompleted"]
    assert complete_task(DEFAULT_LIST_ID, task["id"], request=None, db=db_session)["alreadyCompleted"]
    assert db_session.query(TodoTaskCache).count() == 1

    delete_task(DEFAULT_LIST_ID, task["id"], request=None, db=db_session)
    with pytest.raises(HTTPException, match="Task not found") as error:
        complete_task(DEFAULT_LIST_ID, task["id"], request=None, db=db_session)
    assert error.value.status_code == 404


def test_schedule_patch_preserves_values_and_clears_only_requested_fields(db_session):
    task = create_scheduled(db_session, "date:weekly")
    task_id = task["id"]
    result = update_task(
        DEFAULT_LIST_ID, task_id, ScheduledTaskUpdate(
            title="Rescheduled", date_schedule={"due_at": "2099-02-09T20:00:00-05:00"},
        ), request=None, db=db_session,
    )
    assert result["dueDateTime"] == {"dateTime": "2099-02-10T01:00:00Z", "timeZone": "America/Toronto"}
    assert result["recurrence"] == task["recurrence"]
    assert result["extensions"] == task["extensions"]
    result = update_task(
        DEFAULT_LIST_ID, task_id, ScheduledTaskUpdate(
            extensions={"pool": None}, date_schedule={"recurrence_interval": 2},
        ), request=None, db=db_session,
    )
    assert result["recurrence"]["pattern"] == {"type": "weekly", "interval": 2}
    assert result["recurrence"]["range"] == task["recurrence"]["range"]
    assert result["extensions"][0]["pool"] is None
    assert result["extensions"][0]["triggerRef"] == "date:weekly"

    with pytest.raises(HTTPException, match="Date triggers require due_at"):
        update_task(
            DEFAULT_LIST_ID, task_id, ScheduledTaskUpdate(date_schedule={"due_at": None}),
            request=None, db=db_session,
        )
    db_session.rollback()

    cleared = update_task(
        DEFAULT_LIST_ID, task_id, ScheduledTaskUpdate(date_schedule={"trigger_type": "none"}),
        request=None, db=db_session,
    )
    assert cleared["extensions"][0]["triggerRef"] is None
    assert cleared["recurrence"] is None
    assert cleared["dueDateTime"] == result["dueDateTime"]

    cleared = update_task(
        DEFAULT_LIST_ID, task_id, ScheduledTaskUpdate(date_schedule={"due_at": None}),
        request=None, db=db_session,
    )
    assert cleared["dueDateTime"] is None


def test_concurrent_create_and_complete_use_single_occurrence(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'todo.sqlite3'}")
    Base.metadata.create_all(engine)
    payload = GraphTaskCreate(
        title="Weekly", dueDateTime={"dateTime": "2099-02-09T00:00:00Z", "timeZone": "America/Toronto"},
        recurrence={"pattern": {"type": "weekly", "interval": 2}, "range": {"type": "noEnd"}},
        extensions={"triggerRef": "date:weekly", "wfStatus": "wait-for-trigger"},
    )

    def create(_):
        with Session(engine) as db:
            return create_task(DEFAULT_LIST_ID, payload, request=None, db=db, idempotency_key="request-1")

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(create, range(2))
    assert first == second

    with Session(engine) as db:
        with pytest.raises(HTTPException) as error:
            create_task("missing", payload, request=None, db=db, strict_list=True)
        assert error.value.status_code == 404
        db.rollback()
        with pytest.raises(HTTPException) as error:
            create_task(DEFAULT_LIST_ID, GraphTaskCreate(title="Different"), request=None, db=db, idempotency_key="request-1")
        assert error.value.status_code == 409

    def complete(_):
        with Session(engine) as db:
            return complete_task(DEFAULT_LIST_ID, first["id"], request=None, db=db)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first_result, second_result = workers.map(complete, range(2))
    assert {first_result["alreadyCompleted"], second_result["alreadyCompleted"]} == {True, False}
    assert first_result["nextTask"] == second_result["nextTask"]
    next_task = first_result["nextTask"]
    assert next_task["dueDateTime"]["dateTime"] == "2099-02-23T00:00:00Z"
    assert next_task["extensions"][0]["wfStatus"] == "wait-for-trigger"
    with Session(engine) as db:
        assert db.query(TodoTaskCache).count() == 2
    engine.dispose()


def test_patch_completion_uses_same_recurrence_transition(db_session):
    task = create_scheduled(db_session, "date:weekly")
    result = update_task(
        DEFAULT_LIST_ID, task["id"], ScheduledTaskUpdate(status="completed"), request=None, db=db_session,
    )
    assert result["status"] == "completed"
    replay = complete_task(DEFAULT_LIST_ID, task["id"], request=None, db=db_session)
    assert replay["alreadyCompleted"]
    assert replay["nextTask"]["dueDateTime"]["dateTime"] == "2099-02-16T00:00:00Z"
    assert db_session.query(TodoTaskCache).count() == 2


@pytest.mark.parametrize(("period", "due", "anchor", "now", "expected"), [
    ("weekly", "2027-03-07T00:00:00Z", None, "2027-03-14T15:00:00Z", "2027-03-20T23:00:00Z"),
    ("daily", "2027-03-13T07:30:00Z", None, "2027-03-13T09:00:00Z", "2027-03-14T07:30:00Z"),
    ("daily", "2027-03-14T07:30:00Z", "2027-03-13T07:30:00Z", "2027-03-14T09:00:00Z", "2027-03-15T06:30:00Z"),
    ("monthly", "2027-02-28T15:00:00Z", "2027-01-31T15:00:00Z", "2027-02-28T16:00:00Z", "2027-03-31T14:00:00Z"),
    ("yearly", "2027-02-28T15:00:00Z", "2024-02-29T15:00:00Z", "2027-02-28T16:00:00Z", "2028-02-29T15:00:00Z"),
])
def test_date_recurrence_uses_local_calendar(period, due, anchor, now, expected):
    recurrence = json.dumps({"pattern": {"type": period, "interval": 1}})
    assert next_due_datetime(
        due, "America/Toronto", recurrence, f"date:{period}", anchor, now=datetime.fromisoformat(now),
    ) == expected
