# Services setup

Needs Docker with Compose.

```bash
docker compose up -d postgres redis                  # core DB + Redis
docker compose up -d postgres redis qdrant           # adds Qdrant for hash-vector cache
docker compose --profile stage3 up -d grafana        # adds Grafana
docker compose ps
```

Ports are open only on `127.0.0.1`. Image tags in `docker-compose.yml` are pinned (`postgres:17`, `redis:7.4.2`, `qdrant/qdrant:v1.15.1`, `grafana/grafana:12.1.0`).

Compose reads `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `QDRANT_API_KEY`, and (for stage 3) `GRAFANA_ADMIN_PASSWORD` and `DASHBOARD_DB_PASSWORD` from a `.env` file next to `docker-compose.yml`. That file is gitignored.
