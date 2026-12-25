import json
from datetime import datetime, timezone
from hashlib import sha256
from typing import Annotated, Any
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.anki_daily import end_of_day, series_query
from app.config import get_settings
from app.db import get_db
from app.graph import OPEN_EXTENSION_NAME, build_extension_payload
from app.models import TodoListCache, TodoTaskCache, TriggerEpic
from app.schemas import GraphListCreate, GraphListUpdate, GraphTaskCreate, GraphTaskUpdate
from app.todo_contract import DEFAULT_LIST_ID, DATE_TRIGGER_REFS, DateScheduleChanges, IdempotencyKey, schedule_patch
from app.todo_recurrence import next_due_datetime

router = APIRouter(prefix="/api/todo", tags=["todo"])

DEFAULT_LIST_NAME = "Inbox"


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ScheduledTaskUpdate(GraphTaskUpdate):
    date_schedule: DateScheduleChanges | None = None


def _lock_task_writes(db: Session) -> None:
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))


def _task_payload_from_create(payload: GraphTaskCreate) -> dict[str, Any]:
    body = payload.model_dump(exclude_none=True)
    ext_fields = body.pop("extensions", None)
    if ext_fields and any(ext_fields.get(k) is not None for k in ["pool", "wfStatus", "triggerRef", "source", "epicKey"]):
        body["extensions"] = [build_extension_payload(ext_fields)]
    return body


def _task_payload_from_update(payload: GraphTaskUpdate) -> dict[str, Any]:
    body = payload.model_dump(exclude_unset=True)
    ext_fields = body.pop("extensions", None)
    if ext_fields and any(ext_fields.get(k) is not None for k in ["pool", "wfStatus", "triggerRef", "source", "epicKey"]):
        body["extensions"] = [build_extension_payload(ext_fields)]
    return body


def _source_from_raw_json(raw_json: str | None) -> str:
    if not raw_json:
        return "microsoft-todo"
    try:
        raw = json.loads(raw_json)
    except json.JSONDecodeError:
        return "microsoft-todo"
    for ext in raw.get("extensions") or []:
        if ext.get("extensionName") == OPEN_EXTENSION_NAME and ext.get("source"):
            return str(ext.get("source"))
    return "microsoft-todo"


def _epic_key_from_raw_json(raw_json: str | None) -> str | None:
    if not raw_json:
        return None
    try:
        raw = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    for ext in raw.get("extensions") or []:
        if ext.get("extensionName") == OPEN_EXTENSION_NAME and ext.get("epicKey"):
            return str(ext.get("epicKey"))
    return None


def _is_completed_epic_status(status: str | None) -> bool:
    value = str(status or "").lower()
    return any(marker in value for marker in ("done", "closed", "resolved", "complete"))


def _active_epic_key_or_none(db: Session, epic_key: str | None) -> str | None:
    key = str(epic_key or "").strip().upper()
    if not key:
        return None

    row = db.query(TriggerEpic).filter(TriggerEpic.epic_key == key).first()
    if row and _is_completed_epic_status(row.status):
        return None
    return key


def _raw_task(row: TodoTaskCache) -> dict[str, Any]:
    try:
        raw = json.loads(row.raw_json or "{}")
    except json.JSONDecodeError:
        return {}
    return raw if isinstance(raw, dict) else {}


def _to_task_dict(row: TodoTaskCache) -> dict[str, Any]:
    raw = _raw_task(row)

    source = _source_from_raw_json(row.raw_json)
    extensions = [
        {
            "extensionName": OPEN_EXTENSION_NAME,
            "pool": row.pool,
            "wfStatus": row.wf_status,
            "triggerRef": row.trigger_ref,
            "source": source,
            "epicKey": _epic_key_from_raw_json(row.raw_json),
        }
    ]

    recurrence = None
    if row.recurrence_json:
        try:
            recurrence = json.loads(row.recurrence_json)
        except json.JSONDecodeError:
            recurrence = None

    return {
        "id": row.graph_task_id,
        "listId": row.graph_list_id,
        "title": row.title,
        "status": row.status,
        "importance": row.importance,
        "body": {"contentType": "text", "content": row.body_content or ""},
        "dueDateTime": {"dateTime": row.due_datetime, "timeZone": row.due_timezone or "UTC"}
        if row.due_datetime
        else None,
        "recurrence": recurrence,
        "createdDateTime": raw.get("createdDateTime"),
        "lastModifiedDateTime": raw.get("lastModifiedDateTime"),
        "completedDateTime": raw.get("completedDateTime") if row.status == "completed" else None,
        "extensions": extensions,
    }


def _upsert_raw_json_from_row(row: TodoTaskCache):
    now = _utc_iso_now()
    raw = _raw_task(row)
    created = raw.get("createdDateTime") or now
    ext_source = _source_from_raw_json(row.raw_json)
    ext_epic_key = _epic_key_from_raw_json(row.raw_json)

    raw.update(
        {
            "id": row.graph_task_id,
            "title": row.title,
            "status": row.status,
            "importance": row.importance,
            "body": {"contentType": "text", "content": row.body_content or ""},
            "dueDateTime": {"dateTime": row.due_datetime, "timeZone": row.due_timezone or "UTC"}
            if row.due_datetime
            else None,
            "recurrence": json.loads(row.recurrence_json) if row.recurrence_json else None,
            "createdDateTime": created,
            "lastModifiedDateTime": now,
            "extensions": [
                {
                    "extensionName": OPEN_EXTENSION_NAME,
                    "pool": row.pool,
                    "wfStatus": row.wf_status,
                    "triggerRef": row.trigger_ref,
                    "source": ext_source or "triggertodo",
                    "epicKey": ext_epic_key,
                }
            ],
        }
    )
    row.raw_json = json.dumps(raw)


def _ensure_default_list(db: Session) -> TodoListCache:
    existing = (
        db.query(TodoListCache)
        .filter(TodoListCache.graph_list_id == DEFAULT_LIST_ID)
        .first()
    )
    if existing:
        return existing

    row = TodoListCache(
        graph_list_id=DEFAULT_LIST_ID,
        display_name=DEFAULT_LIST_NAME,
        is_owner=True,
        is_shared=False,
        etag=None,
    )
    db.add(row)
    db.flush()
    return row


@router.get("/lists")
def list_lists(request: Request, db: Session = Depends(get_db)):
    _ = request
    if db.query(TodoListCache.id).first() is None:
        _ensure_default_list(db)
        db.commit()
    rows = db.query(TodoListCache).order_by(TodoListCache.display_name.asc()).all()
    return [{"id": row.graph_list_id, "displayName": row.display_name} for row in rows]


@router.post("/lists")
def create_list(payload: GraphListCreate, request: Request, db: Session = Depends(get_db)):
    _ = request
    list_id = f"local-list-{uuid4().hex}"
    row = TodoListCache(
        graph_list_id=list_id,
        display_name=payload.displayName,
        is_owner=True,
        is_shared=False,
        etag=None,
    )
    db.add(row)
    db.commit()
    return {"id": list_id, "displayName": row.display_name}


@router.patch("/lists/{list_id}")
def update_list(list_id: str, payload: GraphListUpdate, request: Request, db: Session = Depends(get_db)):
    _ = request
    row = (
        db.query(TodoListCache)
        .filter(TodoListCache.graph_list_id == list_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="List not found")
    row.display_name = payload.displayName
    db.commit()
    return {"id": row.graph_list_id, "displayName": row.display_name}


@router.delete("/lists/{list_id}")
def delete_list(list_id: str, request: Request, db: Session = Depends(get_db)):
    _ = request
    (
        db.query(TodoTaskCache)
        .filter(TodoTaskCache.graph_list_id == list_id)
        .delete()
    )
    (
        db.query(TodoListCache)
        .filter(TodoListCache.graph_list_id == list_id)
        .delete()
    )
    db.commit()
    return {"ok": True}


@router.get("/lists/{list_id}/tasks")
def list_tasks(list_id: str, request: Request, db: Session = Depends(get_db)):
    _ = request
    rows = (
        db.query(TodoTaskCache)
        .filter(
            TodoTaskCache.graph_list_id == list_id,
            TodoTaskCache.deleted.is_(False),
        )
        .order_by(TodoTaskCache.updated_at.desc())
        .all()
    )
    return {"value": [_to_task_dict(row) for row in rows]}


@router.post("/lists/{list_id}/tasks")
def create_task(
    list_id: str,
    payload: GraphTaskCreate,
    request: Request,
    db: Session = Depends(get_db),
    strict_list: bool = False,
    idempotency_key: Annotated[IdempotencyKey | None, Header()] = None,
):
    _ = request
    _lock_task_writes(db)
    list_row = _find_task_list(db, list_id, for_update=True)
    if not list_row:
        if strict_list:
            raise HTTPException(status_code=404, detail=f"List {list_id} not found")
        list_row = _ensure_default_list(db)
    resolved_id = list_row.graph_list_id

    if idempotency_key:
        task_id = f"local-task-{uuid5(NAMESPACE_URL, json.dumps([resolved_id, idempotency_key])).hex}"
        fingerprint = sha256(json.dumps(payload.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
        existing = _task_query(db, resolved_id, task_id).first()
        if existing:
            if existing.deleted or _raw_task(existing).get("createFingerprint") != fingerprint:
                raise HTTPException(status_code=409, detail="Idempotency key already used for a different or deleted task")
            return _to_task_dict(existing)
        row = _new_task(db, resolved_id, payload, task_id=task_id)
        row.raw_json = json.dumps({**_raw_task(row), "createFingerprint": fingerprint})
    else:
        row = _new_task(db, resolved_id, payload)
    db.commit()
    return _to_task_dict(row)


def _find_task_list(db: Session, list_id: str, *, for_update: bool = False) -> TodoListCache | None:
    query = db.query(TodoListCache).filter(TodoListCache.graph_list_id == list_id)
    return (query.with_for_update() if for_update else query).first()


def _new_task(
    db: Session, list_id: str, payload: GraphTaskCreate, *, task_id: str | None = None,
) -> TodoTaskCache:
    task_id = task_id or f"local-task-{uuid4().hex}"

    body = payload.body or {}
    due = payload.dueDateTime or {}
    ext = payload.extensions.model_dump(exclude_none=True)

    source = ext.get("source") or "triggertodo"
    epic_key = _active_epic_key_or_none(db, ext.get("epicKey"))

    row = TodoTaskCache(
        graph_list_id=list_id,
        graph_task_id=task_id,
        title=payload.title,
        body_content=body.get("content"),
        importance=payload.importance or "normal",
        status="notStarted",
        due_datetime=due.get("dateTime"),
        due_timezone=due.get("timeZone") or "UTC",
        recurrence_json=payload.recurrence.model_dump_json() if payload.recurrence else None,
        pool=ext.get("pool"),
        wf_status=ext.get("wfStatus"),
        trigger_ref=ext.get("triggerRef"),
        raw_json=json.dumps(
            {
                "extensions": [
                    {
                        "extensionName": OPEN_EXTENSION_NAME,
                        "pool": ext.get("pool"),
                        "wfStatus": ext.get("wfStatus"),
                        "triggerRef": ext.get("triggerRef"),
                        "source": source,
                        "epicKey": epic_key,
                    }
                ]
            }
        ),
        deleted=False,
    )
    _upsert_raw_json_from_row(row)
    db.add(row)
    return row


def _task_query(db: Session, list_id: str, task_id: str):
    return db.query(TodoTaskCache).filter(
        TodoTaskCache.graph_list_id == list_id, TodoTaskCache.graph_task_id == task_id,
    )


def _task_for_write(db: Session, list_id: str, task_id: str) -> TodoTaskCache:
    _lock_task_writes(db)
    row = _task_query(db, list_id, task_id).populate_existing().filter(TodoTaskCache.deleted.is_(False)).with_for_update().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Task not found in the specified list")
    return row


@router.patch("/lists/{list_id}/tasks/{task_id}")
def update_task(
    list_id: str, task_id: str, payload: ScheduledTaskUpdate, request: Request, db: Session = Depends(get_db),
):
    _ = request
    row = _task_for_write(db, list_id, task_id)
    changes = getattr(payload, "date_schedule", None)
    if changes is not None:
        fields = payload.model_dump(exclude_unset=True, exclude={"date_schedule"})
        current = _to_task_dict(row)
        try:
            schedule = schedule_patch(
                changes, due=current["dueDateTime"], trigger_ref=row.trigger_ref, recurrence=current["recurrence"],
            )
        except (ValueError, OverflowError, KeyError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if "extensions" in schedule:
            fields["extensions"] = {**(fields.get("extensions") or {}), **schedule.pop("extensions")}
        payload = GraphTaskUpdate.model_validate({**fields, **schedule})

    completing = payload.status == "completed"
    if completing:
        payload = GraphTaskUpdate.model_validate(payload.model_dump(exclude_unset=True, exclude={"status"}))
    _apply_task_update(db, row, payload)
    if completing:
        _complete_occurrence(db, row)
    db.commit()
    return _to_task_dict(row)


def _apply_task_update(db: Session, row: TodoTaskCache, payload: GraphTaskUpdate) -> None:
    body = payload.model_dump(exclude_unset=True)
    ext_fields = body.pop("extensions", None)
    previous_schedule = (row.due_datetime, row.due_timezone, row.trigger_ref)

    if "title" in body:
        row.title = str(body["title"])
    if "body" in body:
        row.body_content = (body.get("body") or {}).get("content")
    if "importance" in body:
        row.importance = body.get("importance")
    if "status" in body:
        row.status = body.get("status")
        if row.status != "completed":
            raw = _raw_task(row)
            raw.pop("completedDateTime", None)
            row.raw_json = json.dumps(raw)
    if "dueDateTime" in body:
        due = body.get("dueDateTime") or {}
        row.due_datetime = due.get("dateTime")
        row.due_timezone = due.get("timeZone") or "UTC"
    if "recurrence" in body:
        recurrence = body.get("recurrence")
        row.recurrence_json = json.dumps(recurrence) if recurrence else None

    if ext_fields:
        if "pool" in ext_fields:
            row.pool = ext_fields.get("pool")
        if "wfStatus" in ext_fields:
            row.wf_status = ext_fields.get("wfStatus")
        if "triggerRef" in ext_fields:
            row.trigger_ref = ext_fields.get("triggerRef")
        if "source" in ext_fields or "epicKey" in ext_fields:
            raw = _raw_task(row)
            extensions = raw.get("extensions") or []
            ext = None
            for item in extensions:
                if item.get("extensionName") == OPEN_EXTENSION_NAME:
                    ext = item
                    break
            if not ext:
                ext = {"extensionName": OPEN_EXTENSION_NAME}
                extensions = [ext]
            if "source" in ext_fields:
                ext["source"] = ext_fields.get("source")
            if "epicKey" in ext_fields:
                ext["epicKey"] = _active_epic_key_or_none(db, ext_fields.get("epicKey"))
            raw["extensions"] = extensions
            row.raw_json = json.dumps(raw)

    if previous_schedule != (row.due_datetime, row.due_timezone, row.trigger_ref):
        raw = _raw_task(row)
        raw.pop("recurrenceAnchor", None)
        row.raw_json = json.dumps(raw)
    _upsert_raw_json_from_row(row)


@router.patch("/tasks/{task_id}")
def update_task_by_id(task_id: str, payload: GraphTaskUpdate, request: Request, db: Session = Depends(get_db)):
    _ = request
    query = (
        db.query(TodoTaskCache)
        .filter(TodoTaskCache.graph_task_id == task_id, TodoTaskCache.deleted.is_(False))
        .order_by(TodoTaskCache.updated_at.desc())
    )
    matches = query.limit(2).all()
    if not matches:
        raise HTTPException(status_code=404, detail="Task not found")
    if len(matches) > 1:
        raise HTTPException(status_code=409, detail="Task ID exists in multiple lists; use list-scoped endpoint")

    row = matches[0]
    return update_task(row.graph_list_id, task_id, payload, request=request, db=db)


def _complete_occurrence(
    db: Session, row: TodoTaskCache, *, next_after: datetime | None = None, completed_at: str | None = None,
) -> TodoTaskCache | None:
    raw = _raw_task(row)
    next_task_id = raw.get("nextTaskId")
    next_row = None
    if next_task_id:
        next_row = _task_query(db, row.graph_list_id, next_task_id).filter(TodoTaskCache.deleted.is_(False)).first()
    elif row.status != "completed":
        # Manual completion of the configured Daily must skip any remaining
        # due time today too. Other series retain their original scheduling.
        settings = get_settings()
        if (next_after is None and row.trigger_ref == "date:daily" and settings.anki_daily_series_id
                and settings.anki_daily_list_id == row.graph_list_id
                and series_query(db, settings).filter_by(id=row.id).count()):
            zone = ZoneInfo(settings.watch0_timezone)
            next_after = end_of_day(datetime.now(zone).date(), zone)
        anchor = raw.get("recurrenceAnchor") or row.due_datetime
        try:
            next_due = next_due_datetime(
                row.due_datetime, row.due_timezone, row.recurrence_json, row.trigger_ref, anchor,
                now=next_after or datetime.now(timezone.utc),
            )
        except (OverflowError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Next recurrence falls outside the supported date range") from exc
        if next_due:
            wf_status = "wait-for-trigger" if row.trigger_ref in DATE_TRIGGER_REFS else "todo"
            next_row = TodoTaskCache(
                graph_list_id=row.graph_list_id,
                graph_task_id=f"local-task-{uuid4().hex}",
                title=row.title,
                body_content=row.body_content,
                importance=row.importance,
                status="notStarted",
                due_datetime=next_due,
                due_timezone=row.due_timezone or "UTC",
                recurrence_json=row.recurrence_json,
                pool=row.pool,
                wf_status=wf_status,
                trigger_ref=row.trigger_ref,
                raw_json=json.dumps({
                    "recurrenceAnchor": anchor,
                    "extensions": [{
                        "extensionName": OPEN_EXTENSION_NAME,
                        "source": _source_from_raw_json(row.raw_json),
                        "epicKey": _active_epic_key_or_none(db, _epic_key_from_raw_json(row.raw_json)),
                    }],
                }),
                deleted=False,
            )
            _upsert_raw_json_from_row(next_row)
            db.add(next_row)
            raw["nextTaskId"] = next_row.graph_task_id
            row.raw_json = json.dumps(raw)

    if row.status != "completed":
        row.status = "completed"
        raw = _raw_task(row)
        raw["completedDateTime"] = {"dateTime": completed_at or _utc_iso_now(), "timeZone": "UTC"}
        row.raw_json = json.dumps(raw)
        _upsert_raw_json_from_row(row)
    return next_row


@router.post("/lists/{list_id}/tasks/{task_id}/complete")
def complete_task(list_id: str, task_id: str, request: Request, db: Session = Depends(get_db)):
    _ = request
    row = _task_for_write(db, list_id, task_id)
    already_completed = row.status == "completed"
    next_row = _complete_occurrence(db, row)
    db.commit()
    return {
        **_to_task_dict(row),
        "alreadyCompleted": already_completed,
        "nextTask": _to_task_dict(next_row) if next_row else None,
    }


@router.delete("/lists/{list_id}/tasks/{task_id}")
def delete_task(list_id: str, task_id: str, request: Request, db: Session = Depends(get_db)):
    _ = request
    row = (
        db.query(TodoTaskCache)
        .filter(
            TodoTaskCache.graph_list_id == list_id,
            TodoTaskCache.graph_task_id == task_id,
        )
        .first()
    )
    if row:
        row.deleted = True
        _upsert_raw_json_from_row(row)
        db.commit()
    return {"ok": True}


@router.get("/cache/tasks")
def query_cached_tasks(
    request: Request,
    db: Session = Depends(get_db),
    pool: str | None = Query(default=None),
    wf_status: str | None = Query(default=None),
    include_deleted: bool = Query(default=False),
):
    _ = request
    query = db.query(TodoTaskCache)
    if not include_deleted:
        query = query.filter(TodoTaskCache.deleted.is_(False))
    if pool is not None:
        query = query.filter(TodoTaskCache.pool == pool)
    if wf_status is not None:
        query = query.filter(TodoTaskCache.wf_status == wf_status)

    rows = query.order_by(
        TodoTaskCache.updated_at.desc(), TodoTaskCache.graph_list_id, TodoTaskCache.graph_task_id,
    ).all()
    items = []
    for row in rows:
        created_dt = None
        last_modified_dt = None
        if row.raw_json:
            try:
                raw = json.loads(row.raw_json)
                created_dt = raw.get("createdDateTime")
                last_modified_dt = raw.get("lastModifiedDateTime")
            except Exception:
                pass

        items.append(
            {
                "listId": row.graph_list_id,
                "taskId": row.graph_task_id,
                "title": row.title,
                "source": _source_from_raw_json(row.raw_json),
                "status": row.status,
                "importance": row.importance,
                "bodyContent": row.body_content,
                "dueDateTime": row.due_datetime,
                "dueTimeZone": row.due_timezone,
                "recurrenceJson": row.recurrence_json,
                "pool": row.pool,
                "wfStatus": row.wf_status,
                "triggerRef": row.trigger_ref,
                "epicKey": _epic_key_from_raw_json(row.raw_json),
                "createdDateTime": created_dt,
                "lastModifiedDateTime": last_modified_dt,
                "completedDateTime": _raw_task(row).get("completedDateTime") if row.status == "completed" else None,
                "updatedAt": row.updated_at,
                "deleted": row.deleted,
            }
        )

    return {
        "count": len(rows), "items": items,
        "source": {
            "kind": "triggertodo-sqlite", "mode": "local-authoritative", "read_at": _utc_iso_now(),
            "latest_task_change_at": rows[0].updated_at.isoformat() if rows else None,
            "external_sync_enabled": False,
        },
    }
