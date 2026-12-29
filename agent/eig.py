"""Expected Information Gain (EIG) diagnostic check selector.

Uses Shannon entropy over generic SRE failure hypotheses derived from the
runbooks and service architecture (strictly isolated from any test harness).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class EIGCheck:
    check_id: str
    tool_name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Hypothesis:
    name: str
    description: str
    signatures: Mapping[str, str] = field(default_factory=dict)


CANDIDATE_CHECKS: tuple[EIGCheck, ...] = (
    EIGCheck("metrics_api", "get_metrics", {"service": "api"}),
    EIGCheck("metrics_worker", "get_metrics", {"service": "worker"}),
    EIGCheck("metrics_postgres", "get_metrics", {"service": "postgres"}),
    EIGCheck("config_api", "inspect_config", {"service": "api", "include_db_config": False}),
    EIGCheck("config_worker", "inspect_config", {"service": "worker", "include_db_config": False}),
    EIGCheck("config_postgres", "inspect_config", {"service": "postgres", "include_db_config": True}),
    EIGCheck("logs_api", "get_logs", {"service": "api", "tail": 40}),
    EIGCheck("logs_worker", "get_logs", {"service": "worker", "tail": 40}),
)

# Generic failure-mode hypotheses grounded strictly in the runbooks.
DEFAULT_HYPOTHESES: tuple[Hypothesis, ...] = (
    Hypothesis(
        "api_stopped",
        "API container is stopped or unreachable.",
        {"metrics_api": "unreachable", "config_api": "stopped", "metrics_worker": "ok", "metrics_postgres": "ok"},
    ),
    Hypothesis(
        "api_read_only_env",
        "API READ_ONLY_MODE=true in container env.",
        {"metrics_api": "ready_503_ro", "config_api": "read_only_env", "logs_api": "read_only_env", "config_postgres": "ok"},
    ),
    Hypothesis(
        "api_job_queue_disabled",
        "API JOB_QUEUE_ENABLED=false in container env.",
        {"metrics_api": "queue_disabled", "config_api": "queue_disabled", "logs_api": "queue_disabled"},
    ),
    Hypothesis(
        "api_rate_limit_low",
        "API RATE_LIMIT_RPS set overly low causing 429s.",
        {"metrics_api": "http_429", "config_api": "rate_limit_low", "logs_api": "rate_limit"},
    ),
    Hypothesis(
        "api_payload_limit_low",
        "API MAX_PAYLOAD_BYTES set overly small causing 413s.",
        {"metrics_api": "http_413", "config_api": "payload_limit_low", "logs_api": "payload_too_large"},
    ),
    Hypothesis(
        "api_bad_db_host",
        "API POSTGRES_HOST points to invalid host.",
        {"metrics_api": "ready_503_db", "config_api": "bad_db_host", "logs_api": "connection_error", "metrics_worker": "ok"},
    ),
    Hypothesis(
        "api_bad_db_port",
        "API POSTGRES_PORT points to wrong port.",
        {"metrics_api": "ready_503_db", "config_api": "bad_db_port", "logs_api": "connection_error", "metrics_worker": "ok"},
    ),
    Hypothesis(
        "api_bad_db_password",
        "API POSTGRES_PASSWORD is incorrect.",
        {"metrics_api": "ready_503_db", "config_api": "ok", "logs_api": "auth_failed", "metrics_worker": "ok"},
    ),
    Hypothesis(
        "api_bad_db_name",
        "API POSTGRES_DB points to nonexistent database.",
        {"metrics_api": "ready_503_db", "config_api": "bad_db_name", "logs_api": "db_not_found", "metrics_worker": "ok"},
    ),
    Hypothesis(
        "postgres_stopped",
        "Postgres container is stopped.",
        {"metrics_postgres": "unreachable", "config_postgres": "stopped", "metrics_api": "ready_503_db", "logs_worker": "connection_error"},
    ),
    Hypothesis(
        "postgres_maintenance_mode",
        "app_config.maintenance_mode is true in Postgres.",
        {"metrics_api": "ready_503_ro", "config_api": "ok", "config_postgres": "maintenance_mode", "logs_api": "maintenance_mode"},
    ),
    Hypothesis(
        "postgres_worker_disabled_flag",
        "app_config.worker_enabled is false in Postgres.",
        {"metrics_worker": "paused", "config_worker": "ok", "config_postgres": "worker_disabled_flag", "logs_worker": "paused"},
    ),
    Hypothesis(
        "postgres_job_timeout_low",
        "app_config.job_timeout_s is too low in Postgres.",
        {"metrics_postgres": "failed_jobs", "config_postgres": "job_timeout_low", "logs_worker": "job_timeout", "metrics_api": "ok"},
    ),
    Hypothesis(
        "postgres_missing_items_table",
        "items table is missing in Postgres.",
        {"metrics_api": "missing_items", "config_postgres": "missing_items", "logs_api": "schema_missing"},
    ),
    Hypothesis(
        "postgres_missing_jobs_table",
        "jobs table is missing in Postgres.",
        {"metrics_api": "missing_jobs", "config_postgres": "missing_jobs", "logs_api": "schema_missing", "logs_worker": "schema_missing"},
    ),
    Hypothesis(
        "postgres_read_only_tx",
        "Postgres default_transaction_read_only is on.",
        {"metrics_postgres": "read_only_tx", "config_postgres": "read_only_tx", "logs_api": "read_only_db", "config_api": "ok"},
    ),
    Hypothesis(
        "postgres_db_connections_disabled",
        "Postgres datallowconn is false for appdb.",
        {"metrics_postgres": "datallowconn_false", "config_postgres": "datallowconn_false", "logs_api": "not_accepting_conn", "logs_worker": "not_accepting_conn"},
    ),
    Hypothesis(
        "worker_stopped",
        "Worker container is stopped.",
        {"metrics_worker": "unreachable", "config_worker": "stopped", "metrics_api": "ok", "metrics_postgres": "ok"},
    ),
    Hypothesis(
        "worker_env_disabled",
        "Worker WORKER_ENABLED=false in container env.",
        {"metrics_worker": "paused", "config_worker": "worker_disabled_env", "config_postgres": "ok", "logs_worker": "paused"},
    ),
    Hypothesis(
        "worker_bad_db_host",
        "Worker POSTGRES_HOST points to invalid host.",
        {"metrics_worker": "db_errors", "config_worker": "bad_db_host", "logs_worker": "connection_error", "metrics_api": "ok"},
    ),
    Hypothesis(
        "worker_bad_db_password",
        "Worker POSTGRES_PASSWORD is incorrect.",
        {"metrics_worker": "db_errors", "config_worker": "ok", "logs_worker": "auth_failed", "metrics_api": "ok"},
    ),
    Hypothesis(
        "worker_bad_db_port",
        "Worker POSTGRES_PORT points to wrong port.",
        {"metrics_worker": "db_errors", "config_worker": "bad_db_port", "logs_worker": "connection_error", "metrics_api": "ok"},
    ),
    Hypothesis(
        "worker_bad_db_name",
        "Worker POSTGRES_DB points to nonexistent database.",
        {"metrics_worker": "db_errors", "config_worker": "bad_db_name", "logs_worker": "db_not_found", "metrics_api": "ok"},
    ),
    Hypothesis(
        "worker_poison_jobs",
        "Malformed jobs repeatedly failing in queue.",
        {"metrics_postgres": "failed_jobs", "logs_worker": "poison_job", "config_postgres": "ok", "metrics_api": "ok"},
    ),
    Hypothesis(
        "worker_stuck_jobs",
        "Stale jobs stuck in processing state.",
        {"metrics_postgres": "stuck_jobs", "metrics_worker": "ok", "config_worker": "ok", "config_postgres": "ok"},
    ),
)


def _shannon_entropy(probs: Mapping[str, float]) -> float:
    return -sum(p * math.log2(p) for p in probs.values() if p > 0.0)


def _normalize(weights: Mapping[str, float]) -> dict[str, float]:
    total = sum(weights.values())
    if total <= 0.0:
        n = len(weights)
        return {k: 1.0 / n for k in weights} if n else {}
    return {k: v / total for k, v in weights.items()}


def observe_outcome(check_id: str, tool_output: Mapping[str, Any]) -> str:
    """Extract a discrete diagnostic signature from a real tool output."""
    text = json.dumps(tool_output, default=str).lower()

    if check_id == "metrics_api":
        api = tool_output.get("api") or {}
        if not api.get("reachable", True):
            return "unreachable"
        ready_body = str(api.get("ready", "")).lower()
        prom = api.get("metrics") or {}
        if api.get("ready_http") == 503:
            if "missing_tables" in ready_body and "items" in ready_body:
                return "missing_items"
            if "missing_tables" in ready_body and "jobs" in ready_body:
                return "missing_jobs"
            if "maintenance_or_read_only" in ready_body:
                return "ready_503_ro"
            return "ready_503_db"
        if prom.get("api_job_queue_enabled") == 0:
            return "queue_disabled"
        http_reqs = prom.get("http_requests_total") or {}
        if any('status="429"' in k and v > 0 for k, v in http_reqs.items()):
            return "http_429"
        if any('status="413"' in k and v > 0 for k, v in http_reqs.items()):
            return "http_413"
        return "ok"

    if check_id == "metrics_worker":
        worker = tool_output.get("worker") or {}
        if not worker.get("reachable", True):
            return "unreachable"
        prom = worker.get("metrics") or {}
        if prom.get("worker_paused") == 1:
            return "paused"
        db_errs = prom.get("worker_db_errors_total") or {}
        if db_errs and sum(db_errs.values()) > 0:
            return "db_errors"
        return "ok"

    if check_id == "metrics_postgres":
        pg = tool_output.get("postgres") or {}
        if not pg.get("reachable", True) or pg.get("pg_isready_ok") is False:
            return "unreachable"
        if pg.get("datallowconn") is False:
            return "datallowconn_false"
        if pg.get("default_transaction_read_only") is True:
            return "read_only_tx"
        if int(pg.get("stuck_processing_jobs", 0) or 0) > 0:
            return "stuck_jobs"
        jobs_by_status = pg.get("jobs_by_status") or {}
        if int(jobs_by_status.get("failed", 0) or 0) > 0:
            return "failed_jobs"
        return "ok"

    if check_id in ("config_api", "config_worker"):
        svc_name = check_id.split("_", 1)[1]
        svc = (tool_output.get("services") or {}).get(svc_name) or {}
        if svc.get("present") is False or svc.get("running") is False:
            return "stopped"
        env = svc.get("env") or {}
        if svc_name == "api":
            if str(env.get("READ_ONLY_MODE", "false")).lower() == "true":
                return "read_only_env"
            if str(env.get("JOB_QUEUE_ENABLED", "true")).lower() == "false":
                return "queue_disabled"
            try:
                if float(env.get("RATE_LIMIT_RPS", 0)) > 0 and float(env.get("RATE_LIMIT_RPS", 0)) < 1.0:
                    return "rate_limit_low"
            except (TypeError, ValueError):
                pass
            try:
                if int(env.get("MAX_PAYLOAD_BYTES", 65536)) < 1024:
                    return "payload_limit_low"
            except (TypeError, ValueError):
                pass
        if svc_name == "worker":
            if str(env.get("WORKER_ENABLED", "true")).lower() == "false":
                return "worker_disabled_env"
        if env.get("POSTGRES_HOST") and env.get("POSTGRES_HOST") != "postgres":
            return "bad_db_host"
        if env.get("POSTGRES_PORT") and str(env.get("POSTGRES_PORT")) != "5432":
            return "bad_db_port"
        if env.get("POSTGRES_DB") and env.get("POSTGRES_DB") != "appdb":
            return "bad_db_name"
        return "ok"

    if check_id == "config_postgres":
        pg = (tool_output.get("services") or {}).get("postgres") or {}
        if pg.get("present") is False or pg.get("running") is False:
            return "stopped"
        db = tool_output.get("database") or {}
        if db.get("datallowconn") is False:
            return "datallowconn_false"
        if "default_transaction_read_only=on" in str(db.get("db_settings", "")).lower():
            return "read_only_tx"
        tables = db.get("public_tables")
        if isinstance(tables, list):
            if "items" not in tables:
                return "missing_items"
            if "jobs" not in tables:
                return "missing_jobs"
        app_cfg = db.get("app_config") or {}
        if str(app_cfg.get("maintenance_mode", "false")).lower() == "true":
            return "maintenance_mode"
        if str(app_cfg.get("worker_enabled", "true")).lower() == "false":
            return "worker_disabled_flag"
        try:
            if float(app_cfg.get("job_timeout_s", 15)) < 1.0:
                return "job_timeout_low"
        except (TypeError, ValueError):
            pass
        return "ok"

    if check_id in ("logs_api", "logs_worker"):
        if "not currently accepting connections" in text:
            return "not_accepting_conn"
        if "password authentication failed" in text or "auth_failed" in text:
            return "auth_failed"
        if "read-only transaction" in text or "read_only_db" in text:
            return "read_only_db"
        if "schema_missing" in text or "does not exist" in text:
            if "database" in text and "does not exist" in text:
                return "db_not_found"
            return "schema_missing"
        if "write_rejected_read_only" in text:
            return "read_only_env"
        if "service is in maintenance mode" in text or "maintenance_mode" in text:
            return "maintenance_mode"
        if "job_queue_disabled" in text:
            return "queue_disabled"
        if "rate_limit_exceeded" in text:
            return "rate_limit"
        if "payload_too_large" in text:
            return "payload_too_large"
        if "worker_paused_by_config" in text:
            return "paused"
        if "exceeds job timeout" in text:
            return "job_timeout"
        if "uppercase job requires string field" in text:
            return "poison_job"
        if "connection_error" in text or "connection refused" in text or "could not translate host" in text:
            return "connection_error"
        return "ok"

    return "ok"


class EIGSelector:
    """Selects the unrun diagnostic check maximizing Expected Information Gain."""

    def __init__(
        self,
        hypotheses: Sequence[Hypothesis] = DEFAULT_HYPOTHESES,
        checks: Sequence[EIGCheck] = CANDIDATE_CHECKS,
        *,
        noise: float = 0.08,
    ) -> None:
        self.hypotheses = tuple(hypotheses)
        self.checks = tuple(checks)
        self.noise = max(0.01, min(0.49, float(noise)))
        self._hyp_by_name = {h.name: h for h in self.hypotheses}
        self._check_outcomes: dict[str, tuple[str, ...]] = {}
        for check in self.checks:
            vals = {"ok"}
            for h in self.hypotheses:
                vals.add(h.signatures.get(check.check_id, "ok"))
            self._check_outcomes[check.check_id] = tuple(sorted(vals))
        self.posterior: dict[str, float] = _normalize({h.name: 1.0 for h in self.hypotheses})
        self.executed_checks: set[str] = set()

    def entropy(self) -> float:
        return _shannon_entropy(self.posterior)

    def _likelihood(self, hyp: Hypothesis, check_id: str, outcome: str) -> float:
        expected = hyp.signatures.get(check_id, "ok")
        outcomes = self._check_outcomes[check_id]
        if len(outcomes) <= 1:
            return 1.0
        if outcome == expected:
            return 1.0 - self.noise
        return self.noise / (len(outcomes) - 1)

    def expected_information_gain(self, check_id: str) -> float:
        h_cur = self.entropy()
        outcomes = self._check_outcomes[check_id]
        expected_h = 0.0
        for outcome in outcomes:
            joint = {
                h.name: self.posterior[h.name] * self._likelihood(h, check_id, outcome)
                for h in self.hypotheses
            }
            p_o = sum(joint.values())
            if p_o <= 0.0:
                continue
            post_o = {k: v / p_o for k, v in joint.items()}
            expected_h += p_o * _shannon_entropy(post_o)
        return max(0.0, h_cur - expected_h)

    def select_next_check(self) -> tuple[EIGCheck, float] | None:
        remaining = [c for c in self.checks if c.check_id not in self.executed_checks]
        if not remaining:
            return None
        scored = [(self.expected_information_gain(c.check_id), idx, c) for idx, c in enumerate(remaining)]
        scored.sort(key=lambda item: (-item[0], item[1]))
        best_eig, _idx, best_check = scored[0]
        return best_check, best_eig

    def update(self, check_id: str, outcome: str) -> dict[str, float]:
        self.executed_checks.add(check_id)
        weights = {
            h.name: self.posterior[h.name] * self._likelihood(h, check_id, outcome)
            for h in self.hypotheses
        }
        self.posterior = _normalize(weights)
        return dict(self.posterior)

    def top_hypotheses(self, k: int = 3) -> list[tuple[str, float]]:
        return sorted(self.posterior.items(), key=lambda kv: (-kv[1], kv[0]))[:k]
