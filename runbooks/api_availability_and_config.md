# API Availability & Configuration Runbook

## API container stopped or unreachable
- **Symptoms:** HTTP requests to `127.0.0.1:8000` fail with connection refused or timeouts while `postgres` and `worker` are still running.
- **Checks:** Inspect `api` container status via `inspect_config(service="api")` and check `api` logs via `get_logs(service="api")`. Verify `worker` metrics show healthy DB access to distinguish from a Postgres outage.
- **Safe fix:** Propose `start_service` on target `api`.

## API read-only mode enabled (env)
- **Symptoms:** `GET` requests succeed, `POST /items` and `POST /jobs` return HTTP 503 with `write_rejected_read_only` in logs, and `GET /ready` returns 503 with `read_only_mode: true`.
- **Checks:** Inspect `inspect_config(service="api")` for `READ_ONLY_MODE=true`. Check `api_read_only_mode` metric. Compare against `app_config.maintenance_mode` and Postgres `default_transaction_read_only`.
- **Safe fix:** Propose `restore_env_default` on target `api` with `keys: ["READ_ONLY_MODE"]`.

## Job queue disabled on API
- **Symptoms:** `GET /ready` returns 200 and `POST /items` succeeds, but `POST /jobs` returns HTTP 503 with `job_queue_disabled` in logs.
- **Checks:** Check `api_job_queue_enabled` metric (0 means disabled) and `inspect_config(service="api")` for `JOB_QUEUE_ENABLED=false`.
- **Safe fix:** Propose `restore_env_default` on target `api` with `keys: ["JOB_QUEUE_ENABLED"]`.

## API rate limit set too low
- **Symptoms:** Normal traffic intermittently receives HTTP 429 and API logs show `rate_limit_exceeded`.
- **Checks:** Check `http_requests_total{status="429"}` in `get_metrics(service="api")` and `RATE_LIMIT_RPS` in `inspect_config(service="api")`. Baseline default is `0` (disabled).
- **Safe fix:** Propose `restore_env_default` on target `api` with `keys: ["RATE_LIMIT_RPS"]`.

## API max payload size too small
- **Symptoms:** Normal `POST /items` or `POST /jobs` requests are rejected with HTTP 413 and API logs show `payload_too_large`.
- **Checks:** Inspect `MAX_PAYLOAD_BYTES` in `inspect_config(service="api")`. Baseline default is `65536`.
- **Safe fix:** Propose `restore_env_default` on target `api` with `keys: ["MAX_PAYLOAD_BYTES"]`.
