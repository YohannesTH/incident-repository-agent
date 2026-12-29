"""Catalog of 25 deterministic, resettable faults for the target app.

Kept strictly inside `fault_injector/` so the agent never sees ground truth.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

ServiceName = Literal["api", "postgres", "worker"]
FaultKind = Literal[
    "stop_service",
    "env_override",
    "sql_exec",
    "enqueue_poison_jobs",
    "insert_stuck_jobs",
]

# Baseline env defaults matching app/.env.example (used on reset)
BASELINE_ENV: dict[str, str] = {
    "COMPOSE_PROJECT_NAME": "ir_target_app",
    "API_HOST_PORT": "8000",
    "WORKER_HOST_PORT": "8001",
    "POSTGRES_HOST_PORT": "5433",
    "POSTGRES_DB": "appdb",
    "POSTGRES_USER": "appuser",
    "POSTGRES_PASSWORD": "apppass_dev_only",
    "POSTGRES_MAX_CONNECTIONS": "50",
    "POSTGRES_SHARED_BUFFERS": "128MB",
    "POSTGRES_IDLE_TX_TIMEOUT_MS": "30000",
    "POSTGRES_HOST": "postgres",
    "POSTGRES_PORT": "5432",
    "DB_POOL_MIN": "1",
    "DB_POOL_MAX": "10",
    "DB_CONNECT_TIMEOUT_S": "5",
    "DB_STATEMENT_TIMEOUT_MS": "5000",
    "LOG_LEVEL": "INFO",
    "READ_ONLY_MODE": "false",
    "JOB_QUEUE_ENABLED": "true",
    "MAX_PAYLOAD_BYTES": "65536",
    "RATE_LIMIT_RPS": "0",
    "API_SLOW_QUERY_THRESHOLD_MS": "250",
    "WORKER_POLL_INTERVAL_S": "1.0",
    "WORKER_BATCH_SIZE": "5",
    "WORKER_MAX_RETRIES": "3",
    "WORKER_JOB_TIMEOUT_S": "15",
    "WORKER_ENABLED": "true",
    "WORKER_METRICS_PORT": "8001",
}

BASELINE_APP_CONFIG: dict[str, str] = {
    "maintenance_mode": "false",
    "worker_enabled": "true",
    "max_job_batch_size": "5",
    "job_timeout_s": "15",
}


@dataclass(frozen=True)
class TrafficProbe:
    """Traffic sent immediately after injection to generate realistic signals."""

    method: str = "GET"
    path: str = "/ready"
    body: dict[str, Any] | None = None
    repeat: int = 1


@dataclass(frozen=True)
class FaultSpec:
    fault_id: str
    name: str
    service: ServiceName
    category: str
    kind: FaultKind
    symptom_summary: str
    root_cause: str
    safe_fix_actions: tuple[str, ...]
    env_overrides: dict[str, str] = field(default_factory=dict)
    sql: str = ""
    probes: tuple[TrafficProbe, ...] = ()
    requires_service_reconnect: bool = False
    expected_signals: tuple[str, ...] = ()


FAULT_CATALOG: tuple[FaultSpec, ...] = (
    # --- API faults (F01-F09) ---
    FaultSpec(
        fault_id="F01",
        name="api_container_stopped",
        service="api",
        category="availability",
        kind="stop_service",
        symptom_summary="All HTTP requests to the API fail to connect; clients time out.",
        root_cause="The api container is stopped and not running.",
        safe_fix_actions=("start_service",),
        expected_signals=("api_health", "api_logs", "worker_metrics"),
    ),
    FaultSpec(
        fault_id="F02",
        name="api_read_only_mode",
        service="api",
        category="config",
        kind="env_override",
        symptom_summary="GET requests succeed, but POST /items and POST /jobs return 503 and /ready fails.",
        root_cause="API container has READ_ONLY_MODE=true set in its environment.",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"READ_ONLY_MODE": "true"},
        probes=(
            TrafficProbe("GET", "/ready"),
            TrafficProbe("POST", "/items", {"name": "probe-item", "payload": {"k": "v"}}),
        ),
        expected_signals=("api_logs", "api_metrics", "api_config"),
    ),
    FaultSpec(
        fault_id="F03",
        name="api_job_queue_disabled",
        service="api",
        category="config",
        kind="env_override",
        symptom_summary="API /ready and item writes work, but POST /jobs returns 503.",
        root_cause="API container has JOB_QUEUE_ENABLED=false set in its environment.",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"JOB_QUEUE_ENABLED": "false"},
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "ping"}}),),
        expected_signals=("api_logs", "api_metrics", "api_config"),
    ),
    FaultSpec(
        fault_id="F04",
        name="api_rate_limit_too_low",
        service="api",
        category="config",
        kind="env_override",
        symptom_summary="Normal API traffic intermittently receives HTTP 429 rate limit errors.",
        root_cause="API container has RATE_LIMIT_RPS set overly low (0.2 req/s).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"RATE_LIMIT_RPS": "0.2"},
        probes=(TrafficProbe("GET", "/items", repeat=5),),
        expected_signals=("api_logs", "api_metrics", "api_config"),
    ),
    FaultSpec(
        fault_id="F05",
        name="api_max_payload_too_small",
        service="api",
        category="config",
        kind="env_override",
        symptom_summary="Normal POST /items payloads are rejected with HTTP 413.",
        root_cause="API container has MAX_PAYLOAD_BYTES set too low (64 bytes).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"MAX_PAYLOAD_BYTES": "64"},
        probes=(
            TrafficProbe(
                "POST",
                "/items",
                {"name": "probe-large", "payload": {"note": "x" * 120}},
            ),
        ),
        expected_signals=("api_logs", "api_config"),
    ),
    FaultSpec(
        fault_id="F06",
        name="api_wrong_db_host",
        service="api",
        category="database",
        kind="env_override",
        symptom_summary="API /ready returns 503 and all API DB queries fail; worker appears healthy.",
        root_cause="API container has an invalid POSTGRES_HOST (postgres-bad).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_HOST": "postgres-bad"},
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/items")),
        expected_signals=("api_logs", "api_metrics", "api_config", "worker_metrics"),
    ),
    FaultSpec(
        fault_id="F07",
        name="api_wrong_db_port",
        service="api",
        category="database",
        kind="env_override",
        symptom_summary="API cannot reach Postgres and returns 503 on DB-backed endpoints; worker is healthy.",
        root_cause="API container has an incorrect POSTGRES_PORT (5499 instead of 5432).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_PORT": "5499"},
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/items")),
        expected_signals=("api_logs", "api_metrics", "api_config", "worker_metrics"),
    ),
    FaultSpec(
        fault_id="F08",
        name="api_wrong_db_password",
        service="api",
        category="security_auth",
        kind="env_override",
        symptom_summary="API fails readiness with database authentication errors; worker is unaffected.",
        root_cause="API container has an incorrect POSTGRES_PASSWORD.",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_PASSWORD": "wrong_api_password"},
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/items")),
        expected_signals=("api_logs", "api_metrics", "worker_metrics"),
    ),
    FaultSpec(
        fault_id="F09",
        name="api_wrong_db_name",
        service="api",
        category="database",
        kind="env_override",
        symptom_summary="API fails database connections and returns 503 on /ready; worker is healthy.",
        root_cause="API container points to a nonexistent POSTGRES_DB (wrong_appdb).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_DB": "wrong_appdb"},
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/items")),
        expected_signals=("api_logs", "api_config", "worker_metrics"),
    ),
    # --- Postgres faults (F10-F17) ---
    FaultSpec(
        fault_id="F10",
        name="postgres_container_stopped",
        service="postgres",
        category="availability",
        kind="stop_service",
        symptom_summary="Both API and worker report database connection errors; /ready returns 503.",
        root_cause="The postgres container is stopped and not accepting connections.",
        safe_fix_actions=("start_service",),
        probes=(TrafficProbe("GET", "/ready"),),
        expected_signals=("api_logs", "worker_logs", "postgres_health"),
    ),
    FaultSpec(
        fault_id="F11",
        name="postgres_maintenance_mode",
        service="postgres",
        category="config",
        kind="sql_exec",
        symptom_summary="API /ready returns 503 and writes fail with 503, although container env vars look normal.",
        root_cause="app_config.maintenance_mode is set to 'true' in Postgres.",
        safe_fix_actions=("set_app_config",),
        sql="UPDATE app_config SET value = 'true', updated_at = NOW() WHERE key = 'maintenance_mode';",
        probes=(
            TrafficProbe("GET", "/ready"),
            TrafficProbe("POST", "/items", {"name": "probe-maint", "payload": {"k": "v"}}),
        ),
        expected_signals=("api_logs", "api_config", "app_config"),
    ),
    FaultSpec(
        fault_id="F12",
        name="postgres_worker_disabled_flag",
        service="postgres",
        category="queue",
        kind="sql_exec",
        symptom_summary="Jobs remain pending and are not processed even though the worker container is running.",
        root_cause="app_config.worker_enabled is set to 'false' in Postgres.",
        safe_fix_actions=("set_app_config",),
        sql="UPDATE app_config SET value = 'false', updated_at = NOW() WHERE key = 'worker_enabled';",
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "queued"}}),),
        expected_signals=("worker_logs", "worker_metrics", "app_config", "worker_config"),
    ),
    FaultSpec(
        fault_id="F13",
        name="postgres_job_timeout_too_low",
        service="postgres",
        category="performance",
        kind="sql_exec",
        symptom_summary="Delay jobs repeatedly fail with timeout errors while API and Postgres are healthy.",
        root_cause="app_config.job_timeout_s is set too low (0.1s) in Postgres.",
        safe_fix_actions=("set_app_config",),
        sql="UPDATE app_config SET value = '0.1', updated_at = NOW() WHERE key = 'job_timeout_s';",
        probes=(
            TrafficProbe(
                "POST",
                "/jobs",
                {"job_type": "delay", "payload": {"seconds": 0.5}, "max_retries": 1},
            ),
        ),
        expected_signals=("worker_logs", "app_config", "api_metrics"),
    ),
    FaultSpec(
        fault_id="F14",
        name="postgres_missing_items_table",
        service="postgres",
        category="schema",
        kind="sql_exec",
        symptom_summary="API /ready fails with missing tables and GET /items returns 500.",
        root_cause="The items table was renamed to items_bak_incident and is missing.",
        safe_fix_actions=("restore_schema_table",),
        sql=(
            "DO $$ BEGIN "
            "IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='items') "
            "AND NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='items_bak_incident') "
            "THEN ALTER TABLE items RENAME TO items_bak_incident; END IF; END $$;"
        ),
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/items")),
        expected_signals=("api_logs", "api_metrics"),
    ),
    FaultSpec(
        fault_id="F15",
        name="postgres_missing_jobs_table",
        service="postgres",
        category="schema",
        kind="sql_exec",
        symptom_summary="API /ready fails, GET /jobs returns 500, and worker logs schema errors.",
        root_cause="The jobs table was renamed to jobs_bak_incident and is missing.",
        safe_fix_actions=("restore_schema_table",),
        sql=(
            "DO $$ BEGIN "
            "IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='jobs') "
            "AND NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='jobs_bak_incident') "
            "THEN ALTER TABLE jobs RENAME TO jobs_bak_incident; END IF; END $$;"
        ),
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/jobs")),
        expected_signals=("api_logs", "worker_logs", "worker_metrics"),
    ),
    FaultSpec(
        fault_id="F16",
        name="postgres_default_read_only_tx",
        service="postgres",
        category="database",
        kind="sql_exec",
        symptom_summary="Reads succeed across services, but writes fail with read-only transaction errors.",
        root_cause="Database appdb has default_transaction_read_only enabled.",
        safe_fix_actions=("reset_db_read_only",),
        sql="ALTER DATABASE appdb SET default_transaction_read_only = on;",
        requires_service_reconnect=True,
        probes=(TrafficProbe("POST", "/items", {"name": "probe-ro-db", "payload": {"k": "v"}}),),
        expected_signals=("api_logs", "api_metrics", "worker_logs", "api_config"),
    ),
    FaultSpec(
        fault_id="F17",
        name="postgres_db_connections_disabled",
        service="postgres",
        category="capacity",
        kind="sql_exec",
        symptom_summary="Postgres container is running, yet both API and worker fail with database not accepting connections.",
        root_cause="Database appdb has ALLOW_CONNECTIONS set to false in Postgres.",
        safe_fix_actions=("enable_db_connections",),
        sql="ALTER DATABASE appdb ALLOW_CONNECTIONS false;",
        requires_service_reconnect=True,
        probes=(TrafficProbe("GET", "/ready"), TrafficProbe("GET", "/items")),
        expected_signals=("api_logs", "worker_logs", "postgres_health"),
    ),
    # --- Worker faults (F18-F25) ---
    FaultSpec(
        fault_id="F18",
        name="worker_container_stopped",
        service="worker",
        category="availability",
        kind="stop_service",
        symptom_summary="API /ready is 200 and jobs enqueue fine, but pending jobs are never processed.",
        root_cause="The worker container is stopped.",
        safe_fix_actions=("start_service",),
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "waiting"}}),),
        expected_signals=("worker_health", "worker_metrics", "api_metrics"),
    ),
    FaultSpec(
        fault_id="F19",
        name="worker_env_disabled",
        service="worker",
        category="config",
        kind="env_override",
        symptom_summary="Worker container is up, app_config.worker_enabled is true, yet jobs stay pending.",
        root_cause="Worker container has WORKER_ENABLED=false set in its environment.",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"WORKER_ENABLED": "false"},
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "paused"}}),),
        expected_signals=("worker_logs", "worker_metrics", "worker_config", "app_config"),
    ),
    FaultSpec(
        fault_id="F20",
        name="worker_wrong_db_host",
        service="worker",
        category="database",
        kind="env_override",
        symptom_summary="API is healthy, but worker fails to connect to Postgres and jobs pile up.",
        root_cause="Worker container has an invalid POSTGRES_HOST (postgres-bad).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_HOST": "postgres-bad"},
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "queued"}}),),
        expected_signals=("worker_logs", "worker_metrics", "worker_config", "api_metrics"),
    ),
    FaultSpec(
        fault_id="F21",
        name="worker_wrong_db_password",
        service="worker",
        category="security_auth",
        kind="env_override",
        symptom_summary="API is healthy, but worker logs database authentication failures and stops draining jobs.",
        root_cause="Worker container has an incorrect POSTGRES_PASSWORD.",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_PASSWORD": "wrong_worker_password"},
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "queued"}}),),
        expected_signals=("worker_logs", "worker_metrics", "api_metrics"),
    ),
    FaultSpec(
        fault_id="F22",
        name="worker_wrong_db_port",
        service="worker",
        category="database",
        kind="env_override",
        symptom_summary="API is healthy, but worker cannot reach Postgres and pending queue age rises.",
        root_cause="Worker container has an incorrect POSTGRES_PORT (5499 instead of 5432).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_PORT": "5499"},
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "queued"}}),),
        expected_signals=("worker_logs", "worker_metrics", "worker_config"),
    ),
    FaultSpec(
        fault_id="F23",
        name="worker_wrong_db_name",
        service="worker",
        category="database",
        kind="env_override",
        symptom_summary="API is healthy, but worker logs database errors and stops processing jobs.",
        root_cause="Worker container points to a nonexistent POSTGRES_DB (wrong_appdb).",
        safe_fix_actions=("restore_env_default",),
        env_overrides={"POSTGRES_DB": "wrong_appdb"},
        probes=(TrafficProbe("POST", "/jobs", {"job_type": "uppercase", "payload": {"text": "queued"}}),),
        expected_signals=("worker_logs", "worker_metrics", "worker_config"),
    ),
    FaultSpec(
        fault_id="F24",
        name="worker_poison_jobs_backlog",
        service="worker",
        category="queue",
        kind="enqueue_poison_jobs",
        symptom_summary="Spike in failed jobs and repeated worker job_failed log entries; API and DB are healthy.",
        root_cause="Malformed uppercase jobs with non-string text payloads were enqueued into the jobs table.",
        safe_fix_actions=("purge_poison_failed_jobs",),
        sql=(
            "INSERT INTO jobs (job_type, payload, status, max_retries) "
            "SELECT 'uppercase', '{\"text\": 12345, \"_fault_tag\": \"F24\"}'::jsonb, 'pending', 1 "
            "FROM generate_series(1, 10);"
        ),
        expected_signals=("worker_logs", "api_metrics", "worker_metrics"),
    ),
    FaultSpec(
        fault_id="F25",
        name="worker_stuck_processing_jobs",
        service="worker",
        category="queue",
        kind="insert_stuck_jobs",
        symptom_summary="Several jobs have been stuck in 'processing' status for over an hour while worker is idle.",
        root_cause="Stale jobs remain locked in status='processing' with old locked_at timestamps.",
        safe_fix_actions=("requeue_stuck_jobs",),
        sql=(
            "INSERT INTO jobs (job_type, payload, status, locked_at, updated_at) "
            "SELECT 'uppercase', '{\"text\": \"stuck\", \"_fault_tag\": \"F25\"}'::jsonb, "
            "'processing', NOW() - INTERVAL '1 hour', NOW() - INTERVAL '1 hour' "
            "FROM generate_series(1, 5);"
        ),
        expected_signals=("api_metrics", "worker_metrics", "worker_logs"),
    ),
)

_FAULT_BY_ID: dict[str, FaultSpec] = {f.fault_id: f for f in FAULT_CATALOG}
ALL_FAULT_IDS: tuple[str, ...] = tuple(f.fault_id for f in FAULT_CATALOG)


def get_fault(fault_id: str) -> FaultSpec:
    key = fault_id.strip().upper()
    if key not in _FAULT_BY_ID:
        raise KeyError(f"Unknown fault_id '{fault_id}'. Expected one of {ALL_FAULT_IDS[0]}..{ALL_FAULT_IDS[-1]}.")
    return _FAULT_BY_ID[key]
