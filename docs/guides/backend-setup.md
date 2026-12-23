# Backend setup

Needs Python 3.12 or newer and `uv`.

## First time

```bash
cd backend
cp .env.example .env
uv sync
uv add fastapi uvicorn pydantic pydantic-settings httpx sqlalchemy alembic "psycopg[binary]" redis
uv add --dev pytest ruff pyright
uv run alembic init migrations/alembic
```

Add `qdrant-client` in stage 2. `uv.lock` records exact versions; commit it (TEST-02).

## Daily

```bash
uv run uvicorn app.main:app --reload --app-dir src
uv run pytest
uv run ruff check .
uv run pyright
uv run alembic upgrade head
```

These commands work once the app scaffold, the Alembic config and the first tests have been created.
