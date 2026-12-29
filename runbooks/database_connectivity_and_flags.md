# Database Connectivity & Flags Runbook

## Service has wrong Postgres host
- **Symptoms:** One service (`api` or `worker`) logs `connection_error` / name resolution failures (`could not translate host`) while the other service stays healthy.
- **Checks:** Compare `POSTGRES_HOST` in `inspect_config(service="api")` and `inspect_config(service="worker")`. Baseline is `postgres`. Verify Postgres itself is healthy.
- **Safe fix:** Propose `restore_env_default` on the affected service with `keys: ["POSTGRES_HOST"]`.

## Service has wrong Postgres port
- **Symptoms:** One service fails DB connections (`connection refused` on non-5432 port) while Postgres and the sibling service are healthy.
- **Checks:** Check `POSTGRES_PORT` in `inspect_config` for the failing service. Baseline inside Compose network is `5432`.
- **Safe fix:** Propose `restore_env_default` on the affected service with `keys: ["POSTGRES_PORT"]`.

## Service has wrong Postgres password
- **Symptoms:** One service logs `password authentication failed` and increments `db_query_errors_total{error_type="auth_failed"}` or `worker_db_errors_total{error_type="auth_failed"}`.
- **Checks:** Check logs for `auth_failed` (password values are redacted in `inspect_config` for security). Confirm the sibling service connects fine to rule out a Postgres outage.
- **Safe fix:** Propose `restore_env_default` on the affected service with `keys: ["POSTGRES_PASSWORD"]`.

## Service points to nonexistent Postgres database name
- **Symptoms:** One service fails readiness or polling with `database "..." does not exist` while the other service succeeds.
- **Checks:** Compare `POSTGRES_DB` in `inspect_config` for `api` and `worker`. Baseline is `appdb`.
- **Safe fix:** Propose `restore_env_default` on the affected service with `keys: ["POSTGRES_DB"]`.

## Postgres container stopped
- **Symptoms:** Both `api` and `worker` simultaneously log DB connection errors, `GET /ready` returns 503, and Postgres health check fails.
- **Checks:** Check `inspect_config(service="postgres")` container state and `get_metrics(service="postgres")`.
- **Safe fix:** Propose `start_service` on target `postgres`.

## Database default_transaction_read_only enabled
- **Symptoms:** Reads succeed across services, but writes fail with `cannot execute ... in a read-only transaction` (`error_type="read_only_db"`). Container env `READ_ONLY_MODE` is `false` and `app_config.maintenance_mode` is `false`.
- **Checks:** Check `default_transaction_read_only` in `inspect_config(service="postgres")` or `get_metrics(service="postgres")`.
- **Safe fix:** Propose `reset_db_read_only` on target `postgres`.

## Database not accepting connections (datallowconn=false)
- **Symptoms:** Postgres container is running (`pg_isready` may still respond), yet both `api` and `worker` fail with `database "appdb" is not currently accepting connections`.
- **Checks:** Inspect `datallowconn` for `appdb` via `inspect_config(service="postgres")` or `get_metrics(service="postgres")`.
- **Safe fix:** Propose `enable_db_connections` on target `postgres`.
