# Worker & Job Queue Incidents Runbook

## Worker container stopped
- **Symptoms:** API `GET /ready` is 200 and `POST /jobs` succeeds, but pending jobs accumulate, `oldest_pending_job_age_seconds` grows, and worker port `8001` is unreachable.
- **Checks:** Check `inspect_config(service="worker")` container status and `get_metrics(service="worker")`.
- **Safe fix:** Propose `start_service` on target `worker`.

## Worker paused via app_config.worker_enabled
- **Symptoms:** Worker container is running and healthy, `worker_paused` metric is `1`, logs emit `worker_paused_by_config`, and `WORKER_ENABLED` env var is `true`.
- **Checks:** Inspect `app_config` in `inspect_config(service="postgres")` for `worker_enabled = 'false'`. Always verify both env and `app_config`.
- **Safe fix:** Propose `set_app_config` on target `postgres` with `key: "worker_enabled"`, `value: "true"`.

## Worker disabled via environment variable
- **Symptoms:** Worker container is running, `worker_paused` metric is `1`, logs emit `worker_paused_by_config`, and `app_config.worker_enabled` is `true`.
- **Checks:** Inspect `WORKER_ENABLED` in `inspect_config(service="worker")`.
- **Safe fix:** Propose `restore_env_default` on target `worker` with `keys: ["WORKER_ENABLED"]`.

## Job timeout too low in app_config
- **Symptoms:** Delay or long-running jobs fail with `exceeds job timeout` in worker logs while API and Postgres are healthy.
- **Checks:** Inspect `job_timeout_s` in `app_config` via `inspect_config(service="postgres")`. Baseline default is `15`.
- **Safe fix:** Propose `set_app_config` on target `postgres` with `key: "job_timeout_s"`, `value: "15"`.

## Poison / malformed jobs failing repeatedly
- **Symptoms:** Spike in `jobs_by_status{status="failed"}` and repeated worker `job_failed` errors (for example `uppercase job requires string field 'text'`), while API and Postgres are healthy.
- **Checks:** Review `get_logs(service="worker", level="ERROR")` and `get_metrics(service="api")` job counts.
- **Safe fix:** Propose `purge_poison_failed_jobs` on target `postgres` (removes only `status = 'failed'` jobs).

## Jobs stuck in processing state
- **Symptoms:** Jobs remain in `status='processing'` with stale `locked_at` timestamps while worker is idle (`worker_active_jobs` is `0`) and healthy.
- **Checks:** Check `jobs_by_status{status="processing"}` and `stuck_processing_jobs` in `get_metrics(service="postgres")`. Confirm worker is healthy and not paused.
- **Safe fix:** Propose `requeue_stuck_jobs` on target `postgres` with `older_than_minutes: 15`.
