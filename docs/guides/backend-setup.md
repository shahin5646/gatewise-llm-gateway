# Backend setup

Needs Python 3.12 or newer and `uv`.

## First time

```bash
cd backend
cp .env.example .env
uv sync
uv run alembic upgrade head
```

`uv.lock` records exact pinned versions (TEST-02).

## Daily

```bash
uv run python scripts/serve.py
uv run python scripts/check.py
uv run pytest
uv run ruff check .
uv run pyright
uv run alembic upgrade head
```
