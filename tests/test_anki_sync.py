from datetime import date, datetime, timezone

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from app import routes_anki as sync, routes_todo
from app.config import Settings
from app.models import AnkiCompletion, TodoTaskCache
from app.routes_todo import complete_task, create_task
from app.schemas import GraphTaskCreate
from app.todo_contract import DEFAULT_LIST_ID, DateScheduleChanges, schedule_patch

DAY = date(2026, 12, 6)


class Clock(datetime):
    instant = datetime(2026, 12, 7, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


def daily(db, title="English", due="2026-12-02T02:00:00Z"):
    schedule = schedule_patch(DateScheduleChanges(due_at=due, timezone="UTC", trigger_type="date:daily"))
    return create_task(DEFAULT_LIST_ID, GraphTaskCreate(title=title, **schedule), None, db)["id"]


@pytest.fixture
def settings(db_session, monkeypatch):
    monkeypatch.setattr(sync, "datetime", Clock)
    monkeypatch.setattr(routes_todo, "datetime", Clock)
    cfg = Settings(anki_deck_id="42", anki_daily_list_id=DEFAULT_LIST_ID,
                   anki_daily_series_id=daily(db_session), anki_sync_token="secret")
    monkeypatch.setattr(routes_todo, "get_settings", lambda: cfg)
    return cfg


def payload(**changes):
    return sync.Completion.model_validate({"event_id": "round-1", "deck_id": "42",
        "finished_at": "2026-12-07T08:50:00+08:00", "reviewed_count": 12, **changes})


def read(db, cfg, day=DAY, zone=None):
    return sync.list_completions(day, day, zone, db, cfg)["items"][0]


def test_real_finish_time_overdue_and_multiple_devices(db_session, settings, monkeypatch):
    db = db_session
    daily(db, "French")
    daily(db, "English")
    assert read(db, settings)["sync_status"] == "no_receipt"
    first = sync.record_completion(payload(), db, settings)
    assert first == read(db, settings) == {
        "date": "2026-12-06", "watch0_date": "2026-12-06", "deck_id": "42",
        "finished_at": "2026-12-07T00:50:00Z", "reviewed_count": 12, "sync_status": "synced",
        "daily_status": "auto", "task_id": settings.anki_daily_series_id,
    }
    for key in ("round-1", "device-2"):
        assert sync.record_completion(payload(event_id=key), db, settings) == first
    assert db.query(AnkiCompletion).count() == 1
    assert db.query(TodoTaskCache).count() == 4
    completed = db.query(TodoTaskCache).filter_by(status="completed").one()
    assert routes_todo._raw_task(completed)["completedDateTime"]["dateTime"] == first["finished_at"]
    successor = db.query(TodoTaskCache).filter_by(due_datetime="2026-12-08T02:00:00Z").one()
    assert read(db, settings, date(2026, 12, 7), "Asia/Shanghai") == {**first, "date": "2026-12-07"}
    assert read(db, settings, DAY, "UTC")["daily_status"] == "unknown"
    monkeypatch.setattr(Clock, "instant", datetime(2026, 12, 8, 1, tzinfo=timezone.utc))
    successor.title = "Renamed"
    db.commit()
    with pytest.raises(HTTPException) as exc:
        sync.record_completion(payload(event_id="device-2", finished_at="2026-12-08T00:30:00Z"), db, settings)
    assert exc.value.status_code == 409
    db.rollback()
    assert sync.record_completion(payload(event_id="tomorrow", finished_at="2026-12-08T00:30:00Z"),
                                  db, settings)["task_id"] == successor.graph_task_id


def test_manual_first_even_when_next_due_time_is_later_today(db_session, settings):
    done = complete_task(DEFAULT_LIST_ID, settings.anki_daily_series_id, None, db_session)
    assert done["nextTask"]["dueDateTime"]["dateTime"] == "2026-12-08T02:00:00Z"
    before = read(db_session, settings)
    assert (before["sync_status"], before["daily_status"]) == ("no_receipt", "manual")
    receipt = sync.record_completion(payload(), db_session, settings)
    assert receipt["daily_status"] == "manual" and receipt["task_id"] == done["id"]
    assert db_session.query(TodoTaskCache).count() == 2


def test_failed_write_is_rolled_back_and_retried(db_session, settings, monkeypatch):
    db = db_session
    original = sync._complete_occurrence

    def broken(*args, **kwargs):
        original(*args, **kwargs)
        db.flush()
        raise RuntimeError("commit interrupted")

    monkeypatch.setattr(sync, "_complete_occurrence", broken)
    assert sync.record_completion(payload(), db, settings)["daily_status"] == "failed"
    assert read(db, settings)["sync_status"] == "synced"
    assert db.query(TodoTaskCache).one().status == "notStarted"
    monkeypatch.setattr(sync, "_complete_occurrence", original)
    assert sync.record_completion(payload(), db, settings)["daily_status"] == "auto"
    assert db.query(TodoTaskCache).count() == 2


def test_late_delivery_or_retry_never_advances_current_task(db_session, settings, monkeypatch):
    db = db_session
    db.query(TodoTaskCache).one().due_datetime = "2026-12-08T02:00:00Z"
    db.commit()
    assert sync.record_completion(payload(), db, settings)["daily_status"] == "pending"
    monkeypatch.setattr(Clock, "instant", datetime(2026, 12, 8, 1, tzinfo=timezone.utc))
    assert sync.record_completion(payload(), db, settings)["daily_status"] == "past_date"
    old = payload(event_id="offline", finished_at="2026-12-05T23:30:00-05:00")
    assert sync.record_completion(old, db, settings)["daily_status"] == "past_date"
    assert db.query(TodoTaskCache).one().status == "notStarted"


@pytest.mark.parametrize("change", [{"reviewed_count": 0}, {"reviewed_count": True}, {"card": "x"},
                                    {"finished_at": "2026-12-07T00:50:00"}, {"event_id": ""}])
def test_only_minimal_verified_rounds(change):
    with pytest.raises(ValidationError):
        payload(**change)


def test_auth_deck_and_future(db_session, settings):
    with pytest.raises(HTTPException):
        sync.require_reviewer(Request({"type": "http", "headers": []}), settings)
    sync.require_reviewer(Request({"type": "http", "headers": [(b"authorization", b"Bearer secret")]}), settings)
    for invalid in (payload(deck_id="French"), payload(finished_at="2026-12-07T01:01:00Z")):
        with pytest.raises(HTTPException):
            sync.record_completion(invalid, db_session, settings)
    assert db_session.query(AnkiCompletion).count() == 0


def test_periodic_recovery_after_receipt_commit(db_session, settings, monkeypatch):
    db = db_session
    root = settings.anki_daily_series_id
    settings.anki_daily_series_id = "unbound"
    assert sync.record_completion(payload(), db, settings)["daily_status"] == "pending"
    assert db.query(TodoTaskCache).one().status == "notStarted"
    settings.anki_daily_series_id = root
    monkeypatch.setattr(sync, "get_settings", lambda: settings)
    monkeypatch.setattr(sync, "SessionLocal", lambda: db)
    sync.retry_pending()
    sync.retry_pending()
    assert read(db, settings)["daily_status"] == "auto"
    assert db.query(TodoTaskCache).count() == 2
