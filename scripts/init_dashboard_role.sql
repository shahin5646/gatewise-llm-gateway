\getenv dash_pw DASHBOARD_DB_PASSWORD
SELECT :'dash_pw' = '' AS missing_pw \gset
\if :missing_pw
\echo 'DASHBOARD_DB_PASSWORD is required'
\quit 1
\endif
SELECT 'CREATE ROLE gateway_grafana NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gateway_grafana') \gexec
SELECT 'GRANT gateway_dashboard_ro TO gateway_grafana'
WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gateway_dashboard_ro') \gexec
SELECT format(
    'ALTER ROLE gateway_grafana WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT PASSWORD %L',
    :'dash_pw'
) \gexec
ALTER ROLE gateway_grafana SET app.team_id = 'all';
