# Dashboard setup (stage 3)

1. Set `POSTGRES_PASSWORD`, `GRAFANA_ADMIN_PASSWORD`, and `DASHBOARD_DB_PASSWORD` in the root `.env` file.
2. Start the gateway stack first so database migrations create the reporting views and `gateway_dashboard_ro` role:

```bash
docker compose up -d --build
```

3. Start Grafana (`dashboard-db-init` automatically runs `scripts/init_dashboard_role.sql` to configure the read-only `gateway_grafana` login role with `app.team_id = 'all'`):

```bash
docker compose --profile stage3 up -d grafana
```

4. Open `http://127.0.0.1:3000` and log in as `admin` using `GRAFANA_ADMIN_PASSWORD`.
5. Datasource (`dashboard/provisioning/datasources/postgres.yaml`), dashboard (`dashboard/dashboards/gatewise-overview.json`), and alert rules (`dashboard/provisioning/alerting/alerts.yaml`) are loaded automatically from provisioning files without hard-coded passwords.
