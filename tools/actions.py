"""Allowlisted remediation actions and human-approval enforcement gate."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

DEFAULT_COMPOSE_FILE = Path(__file__).resolve().parent.parent / "app" / "docker-compose.yml"

VALID_SERVICES: frozenset[str] = frozenset({"api", "postgres", "worker"})

ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {
        "start_service",
        "restart_service",
        "restore_env_default",
        "set_app_config",
        "restore_schema_table",
        "reset_db_read_only",
        "enable_db_connections",
        "purge_poison_failed_jobs",
        "requeue_stuck_jobs",
    }
)

# Clean defaults owned by the operations layer (kept independent of any test harness).
DEFAULT_ENV_VALUES: dict[str, str] = {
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

SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "READ_ONLY_MODE",
        "JOB_QUEUE_ENABLED",
        "RATE_LIMIT_RPS",
        "MAX_PAYLOAD_BYTES",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "WORKER_ENABLED",
        "DB_POOL_MIN",
        "DB_POOL_MAX",
        "DB_CONNECT_TIMEOUT_S",
        "DB_STATEMENT_TIMEOUT_MS",
        "WORKER_POLL_INTERVAL_S",
        "WORKER_BATCH_SIZE",
        "WORKER_MAX_RETRIES",
        "WORKER_JOB_TIMEOUT_S",
    }
)

SAFE_APP_CONFIG_KEYS: frozenset[str] = frozenset(
    {"maintenance_mode", "worker_enabled", "max_job_batch_size", "job_timeout_s"}
)

RESTORABLE_TABLES: frozenset[str] = frozenset({"items", "jobs"})


class ActionValidationError(ValueError):
    """Raised when a proposed remediation violates the allowlist or parameter schema."""


@dataclass
class ActionProposal:
    proposal_id: str
    action: str
    target: str
    params: dict[str, Any]
    root_cause: str
    rationale: str
    confidence: float
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    approved: bool = False
    status: str = "pending_approval"

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "action": self.action,
            "target": self.target,
            "params": self.params,
            "root_cause": self.root_cause,
            "rationale": self.rationale,
            "confidence": self.confidence,
            "created_at": self.created_at,
            "approved": self.approved,
            "status": self.status,
        }


@dataclass(frozen=True)
class ActionAuditEntry:
    proposal_id: str
    action: str
    target: str
    params: dict[str, Any]
    approved_by_human: bool
    executed: bool
    outcome: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def validate_proposal(
    *,
    action: str,
    target: str,
    params: Mapping[str, Any] | None = None,
    confidence: float = 0.5,
) -> dict[str, Any]:
    """Validate action, target, and parameters strictly against the allowlist."""
    if action not in ALLOWED_ACTIONS:
        raise ActionValidationError(
            f"Action '{action}' is not in ALLOWED_ACTIONS: {sorted(ALLOWED_ACTIONS)}"
        )
    if target not in VALID_SERVICES:
        raise ActionValidationError(
            f"Target '{target}' is not valid; expected one of {sorted(VALID_SERVICES)}"
        )
    if not (0.0 <= float(confidence) <= 1.0):
        raise ActionValidationError("confidence must be between 0.0 and 1.0")

    raw = dict(params or {})
    # Guard against smuggling raw SQL or shell fields.
    forbidden_param_names = {"sql", "command", "cmd", "shell", "script", "exec"}
    overlap = forbidden_param_names.intersection(k.lower() for k in raw)
    if overlap:
        raise ActionValidationError(f"Forbidden parameter(s): {sorted(overlap)}")

    if action in ("start_service", "restart_service"):
        if raw:
            raise ActionValidationError(f"{action} does not accept extra params")
        return {}

    if action == "restore_env_default":
        if target not in ("api", "worker"):
            raise ActionValidationError("restore_env_default target must be 'api' or 'worker'")
        keys = raw.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            raise ActionValidationError("restore_env_default requires non-empty string list 'keys'")
        unknown = [k for k in keys if k not in SAFE_ENV_KEYS]
        if unknown:
            raise ActionValidationError(f"Env key(s) not allowlisted: {unknown}")
        return {"keys": list(dict.fromkeys(keys))}

    if action == "set_app_config":
        if target != "postgres":
            raise ActionValidationError("set_app_config target must be 'postgres'")
        key = raw.get("key")
        value = raw.get("value")
        if key not in SAFE_APP_CONFIG_KEYS:
            raise ActionValidationError(f"app_config key '{key}' is not allowlisted")
        if not isinstance(value, (str, int, float, bool)):
            raise ActionValidationError("set_app_config 'value' must be a scalar")
        str_val = str(value).lower() if isinstance(value, bool) else str(value).strip()
        if key in ("maintenance_mode", "worker_enabled") and str_val not in ("true", "false"):
            raise ActionValidationError(f"'{key}' must be 'true' or 'false'")
        if key == "max_job_batch_size":
            ival = int(str_val)
            if not (1 <= ival <= 100):
                raise ActionValidationError("max_job_batch_size must be between 1 and 100")
            str_val = str(ival)
        if key == "job_timeout_s":
            fval = float(str_val)
            if not (0.5 <= fval <= 300.0):
                raise ActionValidationError("job_timeout_s must be between 0.5 and 300.0")
            str_val = str(int(fval)) if fval.is_integer() else str(fval)
        return {"key": key, "value": str_val}

    if action == "restore_schema_table":
        if target != "postgres":
            raise ActionValidationError("restore_schema_table target must be 'postgres'")
        table = raw.get("table")
        if table not in RESTORABLE_TABLES:
            raise ActionValidationError(f"table must be one of {sorted(RESTORABLE_TABLES)}")
        return {"table": table}

    if action in ("reset_db_read_only", "enable_db_connections", "purge_poison_failed_jobs"):
        if target != "postgres":
            raise ActionValidationError(f"{action} target must be 'postgres'")
        if raw:
            raise ActionValidationError(f"{action} does not accept extra params")
        return {}

    if action == "requeue_stuck_jobs":
        if target != "postgres":
            raise ActionValidationError("requeue_stuck_jobs target must be 'postgres'")
        older_than = raw.get("older_than_minutes", 15)
        if not isinstance(older_than, int) or isinstance(older_than, bool) or not (1 <= older_than <= 1440):
            raise ActionValidationError("older_than_minutes must be an integer between 1 and 1440")
        return {"older_than_minutes": older_than}

    raise ActionValidationError(f"Unhandled action: {action}")


def create_proposal(
    *,
    action: str,
    target: str,
    params: Mapping[str, Any] | None,
    root_cause: str,
    rationale: str,
    confidence: float = 0.5,
) -> ActionProposal:
    cleaned_params = validate_proposal(
        action=action,
        target=target,
        params=params,
        confidence=confidence,
    )
    if not root_cause.strip():
        raise ActionValidationError("root_cause must be non-empty")
    if not rationale.strip():
        raise ActionValidationError("rationale must be non-empty")
    return ActionProposal(
        proposal_id=f"prop-{uuid.uuid4().hex[:8]}",
        action=action,
        target=target,
        params=cleaned_params,
        root_cause=root_cause.strip(),
        rationale=rationale.strip(),
        confidence=round(float(confidence), 3),
    )


def _detect_compose_cmd() -> tuple[str, ...]:
    standalone = shutil.which("docker-compose")
    if standalone:
        return (standalone,)
    return ("docker", "compose")


CommandRunner = Callable[[Sequence[str], Mapping[str, str] | None, float], tuple[int, str, str]]


def _default_runner(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
) -> tuple[int, str, str]:
    completed = subprocess.run(
        list(args),
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


class ActionExecutor:
    """Executes ONLY explicitly human-approved, allowlisted ActionProposals."""

    def __init__(
        self,
        compose_file: Path = DEFAULT_COMPOSE_FILE,
        *,
        compose_cmd: Sequence[str] | None = None,
        runner: CommandRunner = _default_runner,
    ) -> None:
        self.compose_file = Path(compose_file)
        self.compose_cmd = tuple(compose_cmd) if compose_cmd is not None else _detect_compose_cmd()
        self._runner = runner
        self.audit_log: list[ActionAuditEntry] = []

    def _compose(
        self,
        *subargs: str,
        env_overrides: Mapping[str, str] | None = None,
        timeout: float = 90.0,
    ) -> tuple[int, str, str]:
        env = dict(os.environ)
        env.update(DEFAULT_ENV_VALUES)
        if env_overrides:
            env.update(env_overrides)
        args = [*self.compose_cmd, "-f", str(self.compose_file), *subargs]
        return self._runner(args, env, timeout)

    def _psql(self, sql: str, *, database: str = "appdb") -> tuple[int, str, str]:
        return self._compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            DEFAULT_ENV_VALUES["POSTGRES_USER"],
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
            timeout=30.0,
        )

    def execute(self, proposal: ActionProposal, *, approved_by_human: bool = False) -> dict[str, Any]:
        """Run an allowlisted proposal only when approved_by_human is True."""
        if not approved_by_human:
            entry = ActionAuditEntry(
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                params=dict(proposal.params),
                approved_by_human=False,
                executed=False,
                outcome="rejected_no_human_approval",
            )
            self.audit_log.append(entry)
            raise PermissionError(
                f"Refusing to execute proposal {proposal.proposal_id} without explicit human approval."
            )

        if proposal.status != "pending_approval":
            raise ActionValidationError(
                f"Proposal {proposal.proposal_id} has invalid status '{proposal.status}'"
            )

        # Re-validate at execution time (defense in depth).
        params = validate_proposal(
            action=proposal.action,
            target=proposal.target,
            params=proposal.params,
            confidence=proposal.confidence,
        )
        proposal.approved = True

        rc, out, err = self._dispatch(proposal.action, proposal.target, params)
        ok = rc == 0
        proposal.status = "executed" if ok else "failed"
        self.audit_log.append(
            ActionAuditEntry(
                proposal_id=proposal.proposal_id,
                action=proposal.action,
                target=proposal.target,
                params=dict(params),
                approved_by_human=True,
                executed=True,
                outcome="ok" if ok else f"error_rc_{rc}: {err.strip()[:200]}",
            )
        )
        return {
            "proposal_id": proposal.proposal_id,
            "action": proposal.action,
            "target": proposal.target,
            "ok": ok,
            "returncode": rc,
            "stdout": out.strip(),
            "stderr": err.strip(),
        }

    def _dispatch(self, action: str, target: str, params: dict[str, Any]) -> tuple[int, str, str]:
        if action == "start_service":
            return self._compose("up", "-d", target)

        if action == "restart_service":
            return self._compose("restart", target)

        if action == "restore_env_default":
            overrides = {k: DEFAULT_ENV_VALUES[k] for k in params["keys"]}
            return self._compose("up", "-d", "--no-deps", "--force-recreate", target, env_overrides=overrides)

        if action == "set_app_config":
            key = params["key"]
            value = params["value"]
            sql = (
                f"INSERT INTO app_config (key, value, updated_at) VALUES ('{key}', '{value}', NOW()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();"
            )
            return self._psql(sql, database="appdb")

        if action == "restore_schema_table":
            table = params["table"]
            bak = f"{table}_bak_incident"
            sql = (
                "DO $$ BEGIN "
                f"IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='{table}') "
                f"AND EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='{bak}') "
                f"THEN ALTER TABLE {bak} RENAME TO {table}; END IF; END $$;"
            )
            return self._psql(sql, database="appdb")

        if action == "reset_db_read_only":
            db = DEFAULT_ENV_VALUES["POSTGRES_DB"]
            rc, out, err = self._psql(
                f"ALTER DATABASE {db} SET default_transaction_read_only = off;",
                database="postgres",
            )
            if rc != 0:
                return rc, out, err
            term_sql = (
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{db}' AND pid <> pg_backend_pid();"
            )
            return self._psql(term_sql, database="postgres")

        if action == "enable_db_connections":
            db = DEFAULT_ENV_VALUES["POSTGRES_DB"]
            return self._psql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS true;", database="postgres")

        if action == "purge_poison_failed_jobs":
            return self._psql("DELETE FROM jobs WHERE status = 'failed';", database="appdb")

        if action == "requeue_stuck_jobs":
            mins = int(params["older_than_minutes"])
            sql = (
                "UPDATE jobs SET status = 'pending', locked_at = NULL, updated_at = NOW() "
                f"WHERE status = 'processing' AND locked_at < NOW() - INTERVAL '{mins} minutes';"
            )
            return self._psql(sql, database="appdb")

        raise ActionValidationError(f"Unsupported action: {action}")
