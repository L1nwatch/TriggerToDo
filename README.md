# TriggerToDo

FastAPI + SQLite backend for a SPA running in local-DB mode.

## Features

- `/api/*` backend routes + SPA fallback serving
- To Do lists/tasks CRUD via SQLite cache tables
- Task recurrence + complete endpoint
- Optional Exercise completion sync with a single configured Daily task
- Task custom fields via open extension `com.triggertodo.meta`
  - `pool`
  - `wfStatus`
  - `triggerRef`
- Trigger engine:
  - Background scheduler
  - Authenticated webhook endpoint
  - Moves tasks between `pool`/`wfStatus` in local DB

## Exercise integration

FengDock sends a same-origin POST to `/exercises/api/completions` with
`{"day":"2026-12-06","routine":"back_rehab","completed":true}`.
Set `EXERCISE_ACCESS_ISSUER` and `EXERCISE_ACCESS_AUDIENCE` from the Cloudflare Access
application protecting the page. Set `EXERCISE_DAILY_LIST_ID` and `EXERCISE_DAILY_TITLE`
to the exact list ID and title of the repeating Daily. The endpoint stays disabled
without this configuration. Keep `/internal/exercise-completions` inside the backend network.

Each Toronto day and routine has one receipt. A same-day upload completes the unique
open daily occurrence due today or earlier and schedules the next one after today.
Late uploads retain their original day and leave current tasks alone.

## English Anki Daily

Only the reviewer service may POST to `/internal/anki-completions` with a dedicated
Bearer `ANKI_SYNC_TOKEN`. Send `event_id`, the configured string `ANKI_DECK_ID` as
`deck_id`, RFC3339 `finished_at` and positive integer `reviewed_count` after the final
successful grade empties the queue. Keep this route off public proxies.

Set `ANKI_DAILY_LIST_ID` and `ANKI_DAILY_SERIES_ID` to the exact list and the root
task of its nextTaskId chain. `WATCH0_TIMEZONE` defaults to America/Toronto. The first
receipt for a local day wins. Pending or failed Daily writes retry every minute.
Past days are evidence only. GET on the same path is reserved for the local MCP reader.

## Quick start

1. Install dependencies + build frontend:

```bash
./initialize.sh
```

This script will:
- install backend/frontend dependencies
- build frontend assets
- create DB schema

2. Run server:

```bash
uv run uvicorn app.main:app --reload
```

3. Open `http://localhost:8000/api/health`

## Deploy With Existing DB

If you already have data, deploy the SQLite file directly:

1. Copy `triggertodo.db` to server.
2. Set `DATABASE_URL=sqlite:///./triggertodo.db`.
3. Start server.

`initialize_data.json` scripts are optional and no longer required for normal deployment.

## Testing

Run tests with coverage:

```bash
uv run pytest
```

Coverage is enforced from `pyproject.toml` with a minimum threshold of 35%.

## Core API

- To Do
  - `GET|POST /api/todo/lists`
  - `PATCH|DELETE /api/todo/lists/{list_id}`
  - `GET|POST /api/todo/lists/{list_id}/tasks`
  - `PATCH|DELETE /api/todo/lists/{list_id}/tasks/{task_id}`
  - `PATCH /api/todo/tasks/{task_id}` (list-agnostic task update)
  - `POST /api/todo/lists/{list_id}/tasks/{task_id}/complete`
  - `GET /api/todo/cache/tasks`
- Triggers
  - `GET|POST /api/triggers`
  - `PATCH|DELETE /api/triggers/{rule_id}`
  - `POST /api/triggers/run`
  - `POST /api/triggers/webhook` (`X-Trigger-Secret` header)

## Notes

- Scheduler interval is controlled by `TRIGGER_ENGINE_INTERVAL_SECONDS`.
- Trigger rules run by source matching (`source_pool`, `source_wf_status`) and write target fields in local metadata.
