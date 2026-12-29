# Schema & Maintenance Mode Runbook

## Maintenance mode enabled in app_config
- **Symptoms:** `GET /ready` returns 503 with `maintenance_mode: true` and writes return 503 (`service is in maintenance mode`), while API env `READ_ONLY_MODE` is `false`.
- **Checks:** Check `app_config` in `inspect_config(service="postgres")` for `maintenance_mode = 'true'`.
- **Safe fix:** Propose `set_app_config` on target `postgres` with `key: "maintenance_mode"`, `value: "false"`.

## Missing items table
- **Symptoms:** `GET /ready` returns 503 with `missing_tables: ["items"]`, `GET /items` returns 500 with `schema_missing`, and `report` jobs fail.
- **Checks:** Inspect public tables and backup tables in `inspect_config(service="postgres")`. Look for `items_bak_incident`.
- **Safe fix:** Propose `restore_schema_table` on target `postgres` with `table: "items"`.

## Missing jobs table
- **Symptoms:** `GET /ready` returns 503 with `missing_tables: ["jobs"]`, `GET /jobs` returns 500 with `schema_missing`, and worker logs `schema_missing`.
- **Checks:** Inspect public tables and backup tables in `inspect_config(service="postgres")`. Look for `jobs_bak_incident`.
- **Safe fix:** Propose `restore_schema_table` on target `postgres` with `table: "jobs"`.
