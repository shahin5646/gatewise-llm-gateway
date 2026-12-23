# Dashboard setup (stage 3)

1. Set `GRAFANA_ADMIN_PASSWORD` in the root `.env`.
2. `docker compose --profile stage3 up -d`
3. Open `http://localhost:3000`.
4. Add PostgreSQL as a data source with a **read-only** database user that can read only the reporting views.
5. Save data sources and dashboards as files in `dashboard/provisioning/`, without passwords.
