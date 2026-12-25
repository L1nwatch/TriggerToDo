"""Identify the English Daily by list and immutable root task, including legacy occurrences."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import TodoTaskCache


def series_query(db: Session, settings: Settings):
    # nextTaskId is written in the same transaction as each successor. Follow
    # only that chain, including through soft-deleted ancestors. UNION stops cycles.
    task = TodoTaskCache
    links = select(task.graph_task_id, func.json_extract(task.raw_json, "$.nextTaskId").label("successor")).where(
        task.graph_list_id == settings.anki_daily_list_id,
    )
    chain = links.where(task.graph_task_id == settings.anki_daily_series_id).cte(recursive=True)
    chain = chain.union(links.join(chain, task.graph_task_id == chain.c.successor))
    return db.query(task).filter(
        task.graph_list_id == settings.anki_daily_list_id,
        task.graph_task_id.in_(select(chain.c.graph_task_id)),
        task.deleted.is_(False),
    )


def end_of_day(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.max, tzinfo=zone)
