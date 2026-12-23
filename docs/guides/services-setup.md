# Services setup

Needs Docker with Compose.

```bash
export POSTGRES_PASSWORD='choose-a-local-password'
docker compose up -d postgres redis                  # stage 1
docker compose --profile stage2 up -d                # adds Qdrant
docker compose --profile stage3 up -d                # adds Grafana
docker compose ps
```

Ports are open only on your own machine. Image tags in `docker-compose.yml` have not been run or checked for updates: check and pin them during initial setup.

Compose also reads `POSTGRES_PASSWORD` from a `.env` file next to `docker-compose.yml`. That file is gitignored.
