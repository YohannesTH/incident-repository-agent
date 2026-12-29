# Safe Remediation Actions Policy

## Allowed remediation actions
Only these structured, parameterized actions may be proposed via `propose_fix`. All fixes require explicit human approval before execution.

- `start_service` — target: `api`, `postgres`, or `worker`.
- `restart_service` — target: `api`, `postgres`, or `worker`.
- `restore_env_default` — target: `api` or `worker`; params: `{"keys": [...]}` from the safe config allowlist.
- `set_app_config` — target: `postgres`; params: `{"key": "...", "value": "..."}` for allowed keys (`maintenance_mode`, `worker_enabled`, `max_job_batch_size`, `job_timeout_s`).
- `restore_schema_table` — target: `postgres`; params: `{"table": "items" | "jobs"}`.
- `reset_db_read_only` — target: `postgres`; turns off `default_transaction_read_only`.
- `enable_db_connections` — target: `postgres`; restores `ALLOW_CONNECTIONS true` on `appdb`.
- `purge_poison_failed_jobs` — target: `postgres`; deletes only jobs in `status = 'failed'`.
- `requeue_stuck_jobs` — target: `postgres`; params: `{"older_than_minutes": 1..1440}`.

## Prohibited actions
Never propose raw SQL, arbitrary shell commands, container deletion, volume wiping, disabling authentication, or reading/printing plaintext passwords.
