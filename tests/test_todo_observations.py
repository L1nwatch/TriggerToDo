import json
from datetime import datetime, timezone

import pytest

from app import routes_todo
from app.models import TodoTaskCache
from app.routes_todo import ScheduledTaskUpdate, complete_task, create_task, list_tasks, query_cached_tasks, update_task
from app.schemas import GraphTaskCreate
from app.todo_contract import DEFAULT_LIST_ID, DateScheduleChanges, schedule_patch


class CompletionClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 6, 19, 45, tzinfo=timezone.utc).astimezone(tz)


@pytest.mark.parametrize("period,title,due,next_due", [
    ("daily", "[Daily] Test routine", "2026-11-09T13:00:00-05:00", "2026-12-07T18:00:00Z"),
    ("weekly", "[Weekly] Test routine", "2026-11-15T13:00:00-05:00", "2026-12-13T18:00:00Z"),
    ("monthly", "[Monthly] Test routine", "2026-11-09T13:00:00-05:00", "2026-12-09T18:00:00Z"),
])
def test_completion_records_actual_time_once_and_preserves_schedule(db_session, monkeypatch, period, title, due, next_due):
    monkeypatch.setattr(routes_todo, "datetime", CompletionClock)
    schedule = schedule_patch(DateScheduleChanges(
        due_at=due, timezone="America/Toronto", trigger_type=f"date:{period}",
    ))
    task = create_task(DEFAULT_LIST_ID, GraphTaskCreate(title=title, importance="high", **schedule), None, db_session)
    old = task["id"]
    assert task["completedDateTime"] is None
    result = complete_task(DEFAULT_LIST_ID, old, None, db_session)
    assert result["completedDateTime"] == {"dateTime": "2026-12-06T19:45:00Z", "timeZone": "UTC"}
    assert result["dueDateTime"] == task["dueDateTime"]
    assert result["recurrence"] == task["recurrence"]
    assert result["title"] == title and result["importance"] == "high"
    assert result["nextTask"]["dueDateTime"]["dateTime"] == next_due
    assert result["nextTask"]["completedDateTime"] is None
    for _ in range(2):
        replay = complete_task(DEFAULT_LIST_ID, old, None, db_session)
        assert replay["alreadyCompleted"]
        assert replay["nextTask"]["id"] == result["nextTask"]["id"]
        assert replay["completedDateTime"] == result["completedDateTime"]
    # Later metadata edits must not turn the modification time into a new completion time.
    edited = update_task(DEFAULT_LIST_ID, old, ScheduledTaskUpdate(body={"content": "Edited note"}), None, db_session)
    assert edited["completedDateTime"] == result["completedDateTime"]
    web = list_tasks(DEFAULT_LIST_ID, None, db_session)["value"]
    cached = query_cached_tasks(None, db_session, pool=None, wf_status=None, include_deleted=False)
    web_old = next(t for t in web if t["id"] == old)
    cache_old = next(t for t in cached["items"] if t["taskId"] == old)
    assert web_old["status"] == cache_old["status"] == "completed"
    assert web_old["completedDateTime"] == cache_old["completedDateTime"] == result["completedDateTime"]
    assert db_session.query(TodoTaskCache).count() == 2
    assert cached["source"]["mode"] == "local-authoritative"


def test_legacy_completion_time_stays_unknown_in_both_read_routes(db_session):
    db_session.add(TodoTaskCache(
        graph_list_id="legacy", graph_task_id="old", title="[Daily] Legacy", status="completed",
        due_datetime="2026-11-09T18:00:00Z", raw_json=json.dumps({"lastModifiedDateTime": "2026-12-06T23:00:00Z"}),
    ))
    db_session.commit()
    result = complete_task("legacy", "old", None, db_session)
    assert result["alreadyCompleted"] and result["completedDateTime"] is None
    assert result["nextTask"] is None
    cached = query_cached_tasks(None, db_session, pool=None, wf_status=None, include_deleted=False)
    assert cached["items"][0]["completedDateTime"] is None
    assert cached["items"][0]["lastModifiedDateTime"] == "2026-12-06T23:00:00Z"


def test_title_marker_never_invents_recurrence_and_reopening_clears_completion(db_session, monkeypatch):
    monkeypatch.setattr(routes_todo, "datetime", CompletionClock)
    task = create_task(DEFAULT_LIST_ID, GraphTaskCreate(title="[Daily] One-off"), None, db_session)
    result = complete_task(DEFAULT_LIST_ID, task["id"], None, db_session)
    assert result["nextTask"] is None
    assert result["completedDateTime"]
    reopened = update_task(DEFAULT_LIST_ID, task["id"], ScheduledTaskUpdate(status="notStarted"), None, db_session)
    assert reopened["completedDateTime"] is None
    assert "completedDateTime" not in json.loads(db_session.query(TodoTaskCache).one().raw_json)
