from datetime import datetime, timezone
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from app import routes_exercises as sync, routes_todo
from app.config import Settings
from app.models import ExerciseCompletion, TodoTaskCache
from app.routes_todo import complete_task, create_task
from app.schemas import GraphTaskCreate
from app.todo_contract import DEFAULT_LIST_ID, DateScheduleChanges, schedule_patch


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 7, 12, tzinfo=timezone.utc).astimezone(tz)


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(sync, "datetime", Clock)
    monkeypatch.setattr(routes_todo, "datetime", Clock)
    return Settings(exercise_daily_list_id=DEFAULT_LIST_ID, exercise_daily_title="Daily rehab",
                    exercise_access_issuer="https://example.cloudflareaccess.com", exercise_access_audience="exercise")


def daily(db, due="2026-12-07", title="Daily rehab", trigger="date:daily"):
    schedule = schedule_patch(DateScheduleChanges(
        due_at=f"{due}T18:00:00Z", timezone="UTC", trigger_type=trigger,
    ))
    return create_task(DEFAULT_LIST_ID, GraphTaskCreate(title=title, **schedule), None, db)


def payload(day="2026-12-07"):
    return sync.Completion(day=day, routine="back_rehab", completed=True)


@pytest.mark.parametrize("due", ["2026-12-04", "2026-12-07"])
def test_sync_is_atomic_and_idempotent_even_before_overdue_tasks_clock_time(db_session, settings, due):
    db = db_session
    task = daily(db, due)
    daily(db, title="Daily rehab notes")
    daily(db, trigger="date:weekly")
    first = sync.record_completion(payload(), db, settings)
    assert first == {**payload().model_dump(mode="json"), "daily_status": "completed"}
    assert sync.record_completion(payload(), db, settings) == first
    assert db.query(ExerciseCompletion).count() == 1
    assert db.query(TodoTaskCache).filter_by(status="completed").one().graph_task_id == task["id"]
    assert db.query(TodoTaskCache).count() == 4
    assert db.query(TodoTaskCache).filter_by(title="Daily rehab", status="notStarted",
                                             trigger_ref="date:daily").one().due_datetime == "2026-12-08T18:00:00Z"
    assert sync.list_completions(payload().day, payload().day, db)["items"] == [first]


def test_no_double_check_after_manual_completion(db_session, settings):
    task = daily(db_session, "2026-12-06")
    complete_task(DEFAULT_LIST_ID, task["id"], None, db_session)
    assert sync.record_completion(payload(), db_session, settings)["daily_status"] == "already_completed"
    assert db_session.query(TodoTaskCache).filter_by(status="completed").count() == 1


@pytest.mark.parametrize(("dates", "status"), [
    ([], "unmatched"), (["2026-12-08"], "not_due"), (["2026-12-07", "2026-12-07"], "ambiguous"),
])
def test_never_guess_or_complete_a_future_task(db_session, settings, dates, status):
    for day in dates:
        daily(db_session, day)
    assert sync.record_completion(payload(), db_session, settings)["daily_status"] == status
    assert db_session.query(TodoTaskCache).filter_by(status="completed").count() == 0


def test_delayed_receipt_cannot_check_today_and_future_receipts_are_rejected(db_session, settings):
    daily(db_session)
    assert sync.record_completion(payload("2026-12-06"), db_session, settings)["daily_status"] == "past_date"
    with pytest.raises(HTTPException) as error:
        sync.record_completion(payload("2026-12-08"), db_session, settings)
    assert error.value.status_code == 422
    db_session.rollback()
    assert db_session.query(TodoTaskCache).one().status == "notStarted"
    assert db_session.query(ExerciseCompletion).one().day == "2026-12-06"


@pytest.mark.parametrize("change", [{"completed": False}, {"completed": 1}, {"routine": "arm"},
                                    {"feedback": "+"}, {"task_id": "other"}, {"day": "2026-02-30"}, {"day": 1}])
def test_accepts_only_daily_completion_payload(change):
    with pytest.raises(ValidationError):
        sync.Completion.model_validate({**payload().model_dump(mode="json"), **change})


def test_exercise_history_is_only_available_to_the_local_mcp_service():
    sync.require_local_reader(Request({"type": "http", "client": ("127.0.0.1", 8005)}))
    with pytest.raises(HTTPException) as error:
        sync.require_local_reader(Request({"type": "http", "client": ("192.0.2.1", 54321)}))
    assert error.value.status_code == 403


def test_verified_same_origin_application_token_required(settings, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(sync, "_access_keys", lambda _: SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=key.public_key())))
    claims = dict(iss=settings.exercise_access_issuer, aud="exercise", exp=4102444800, sub="user", type="app")

    def request(origin="https://example.org", **changes):
        token = jwt.encode({**claims, **changes}, key, algorithm="RS256")
        return Request({"type": "http", "headers": [
            (b"host", b"example.org"), (b"origin", origin.encode()), (b"cf-access-jwt-assertion", token.encode()),
        ]})

    sync.require_exercise_access(request(), settings)
    for invalid in [request(aud="other"), request(exp=1), request(type="meta"), request(origin="https://other.org"),
                    Request({"type": "http", "headers": []})]:
        with pytest.raises(HTTPException) as error:
            sync.require_exercise_access(invalid, settings)
        assert error.value.status_code == 403
