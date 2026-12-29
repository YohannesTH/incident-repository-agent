"""Target background worker service for the incident-response-agent app."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


def _parse_float(value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    return float(value.strip())


@dataclass(frozen=True)
class WorkerConfig:
    postgres_host: str
    postgres_port: int
    postgres_db: str
    postgres_user: str
    postgres_password: str
    db_pool_min: int
    db_pool_max: int
    db_connect_timeout_s: int
    db_statement_timeout_ms: int
    log_level: str
    poll_interval_s: float
    batch_size: int
    max_retries: int
    job_timeout_s: float
    worker_enabled: bool
    metrics_port: int

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WorkerConfig":
        src = env if env is not None else os.environ
        pool_min = max(1, _parse_int(src.get("DB_POOL_MIN"), 1))
        pool_max = max(pool_min, _parse_int(src.get("DB_POOL_MAX"), 5))
        return cls(
            postgres_host=src.get("POSTGRES_HOST", "postgres"),
            postgres_port=_parse_int(src.get("POSTGRES_PORT"), 5432),
            postgres_db=src.get("POSTGRES_DB", "appdb"),
            postgres_user=src.get("POSTGRES_USER", "appuser"),
            postgres_password=src.get("POSTGRES_PASSWORD", "apppass_dev_only"),
            db_pool_min=pool_min,
            db_pool_max=pool_max,
            db_connect_timeout_s=max(1, _parse_int(src.get("DB_CONNECT_TIMEOUT_S"), 5)),
            db_statement_timeout_ms=max(100, _parse_int(src.get("DB_STATEMENT_TIMEOUT_MS"), 5000)),
            log_level=src.get("LOG_LEVEL", "INFO").upper(),
            poll_interval_s=max(0.05, _parse_float(src.get("WORKER_POLL_INTERVAL_S"), 1.0)),
            batch_size=max(1, _parse_int(src.get("WORKER_BATCH_SIZE"), 5)),
            max_retries=max(0, _parse_int(src.get("WORKER_MAX_RETRIES"), 3)),
            job_timeout_s=max(0.1, _parse_float(src.get("WORKER_JOB_TIMEOUT_S"), 15.0)),
            worker_enabled=_parse_bool(src.get("WORKER_ENABLED"), True),
            metrics_port=_parse_int(src.get("WORKER_METRICS_PORT"), 8001),
        )

    def dsn(self) -> str:
        return (
            f"host={self.postgres_host} port={self.postgres_port} "
            f"dbname={self.postgres_db} user={self.postgres_user} "
            f"password={self.postgres_password} "
            f"connect_timeout={self.db_connect_timeout_s} "
            f"options='-c statement_timeout={self.db_statement_timeout_ms}'"
        )


class JsonLogger:
    """Minimal structured JSON logger writing one JSON object per line to stdout."""

    def __init__(self, service: str, level: str = "INFO") -> None:
        self.service = service
        self._level_num = getattr(logging, level.upper(), logging.INFO)
        self._lock = threading.Lock()

    def _emit(self, level: str, event: str, **fields: Any) -> None:
        if getattr(logging, level, logging.INFO) < self._level_num:
            return
        record: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "service": self.service,
            "event": event,
        }
        record.update(fields)
        line = json.dumps(record, default=str)
        with self._lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def info(self, event: str, **fields: Any) -> None:
        self._emit("INFO", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._emit("WARNING", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self._emit("ERROR", event, **fields)


class WorkerMetrics:
    """Thread-safe Prometheus text-format metrics for the worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.loop_iterations_total: int = 0
        self.jobs_processed: dict[tuple[str, str], int] = {}
        self.db_errors: dict[str, int] = {}
        self.job_duration_sum_s: float = 0.0
        self.job_duration_count: int = 0
        self.last_heartbeat_ts: float = time.time()
        self.active_jobs: int = 0
        self.paused: int = 0

    def heartbeat(self, *, paused: bool = False) -> None:
        with self._lock:
            self.loop_iterations_total += 1
            self.last_heartbeat_ts = time.time()
            self.paused = int(paused)

    def record_job(self, job_type: str, status: str, duration_s: float) -> None:
        with self._lock:
            key = (job_type, status)
            self.jobs_processed[key] = self.jobs_processed.get(key, 0) + 1
            self.job_duration_sum_s += max(0.0, duration_s)
            self.job_duration_count += 1

    def record_db_error(self, error_type: str) -> None:
        with self._lock:
            self.db_errors[error_type] = self.db_errors.get(error_type, 0) + 1

    def set_active_jobs(self, count: int) -> None:
        with self._lock:
            self.active_jobs = max(0, count)

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP worker_loop_iterations_total Total worker poll iterations.")
            lines.append("# TYPE worker_loop_iterations_total counter")
            lines.append(f"worker_loop_iterations_total {self.loop_iterations_total}")

            lines.append("# HELP worker_jobs_processed_total Jobs processed by type and outcome.")
            lines.append("# TYPE worker_jobs_processed_total counter")
            for (job_type, status), count in sorted(self.jobs_processed.items()):
                lines.append(
                    f'worker_jobs_processed_total{{job_type="{job_type}",status="{status}"}} {count}'
                )

            lines.append("# HELP worker_db_errors_total Database errors encountered by the worker.")
            lines.append("# TYPE worker_db_errors_total counter")
            for error_type, count in sorted(self.db_errors.items()):
                lines.append(f'worker_db_errors_total{{error_type="{error_type}"}} {count}')

            lines.append("# HELP worker_job_duration_seconds_sum Cumulative job execution time.")
            lines.append("# TYPE worker_job_duration_seconds_sum counter")
            lines.append(f"worker_job_duration_seconds_sum {self.job_duration_sum_s:.6f}")

            lines.append("# HELP worker_job_duration_seconds_count Total jobs timed.")
            lines.append("# TYPE worker_job_duration_seconds_count counter")
            lines.append(f"worker_job_duration_seconds_count {self.job_duration_count}")

            lines.append("# HELP worker_last_heartbeat_timestamp Unix timestamp of last poll loop.")
            lines.append("# TYPE worker_last_heartbeat_timestamp gauge")
            lines.append(f"worker_last_heartbeat_timestamp {self.last_heartbeat_ts:.3f}")

            lines.append("# HELP worker_active_jobs Number of jobs currently being executed.")
            lines.append("# TYPE worker_active_jobs gauge")
            lines.append(f"worker_active_jobs {self.active_jobs}")

            lines.append("# HELP worker_paused Whether job polling is currently paused (1=yes, 0=no).")
            lines.append("# TYPE worker_paused gauge")
            lines.append(f"worker_paused {self.paused}")

        return "\n".join(lines) + "\n"


def classify_db_error(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    message = str(exc).lower()
    if "pooltimeout" in name or "couldn't get a connection" in message:
        return "pool_exhausted"
    if "querycanceled" in name or "statement timeout" in message or "timeout" in message:
        return "timeout"
    if "password authentication failed" in message or "invalidpassword" in name:
        return "auth_failed"
    if "too many clients" in message or "toomanyconnections" in name:
        return "max_connections_reached"
    if "connection refused" in message or "could not translate host" in message or "connection" in name:
        return "connection_error"
    if "undefinedtable" in name or "does not exist" in message:
        return "schema_missing"
    return "db_error"


def execute_job(
    job_type: str,
    payload: dict[str, Any],
    *,
    timeout_s: float,
    conn: Any | None = None,
) -> dict[str, Any]:
    """Deterministic job execution handlers."""
    if job_type == "uppercase":
        text = payload.get("text")
        if not isinstance(text, str):
            raise ValueError("uppercase job requires string field 'text'")
        return {"text": text.upper()}

    if job_type == "sum":
        numbers = payload.get("numbers")
        if not isinstance(numbers, list) or not all(isinstance(n, (int, float)) for n in numbers):
            raise ValueError("sum job requires list of numbers in 'numbers'")
        return {"total": sum(numbers)}

    if job_type == "report":
        if conn is None:
            raise RuntimeError("report job requires a database connection")
        row = conn.execute("SELECT COUNT(*) FROM items").fetchone()
        return {"item_count": int(row[0]) if row else 0}

    if job_type == "delay":
        seconds = float(payload.get("seconds", 0.1))
        if seconds < 0:
            raise ValueError("delay 'seconds' must be non-negative")
        if seconds > timeout_s:
            raise TimeoutError(f"delay {seconds}s exceeds job timeout {timeout_s}s")
        time.sleep(seconds)
        return {"slept_s": seconds}

    raise ValueError(f"unsupported job_type: {job_type}")


def start_metrics_server(port: int, metrics: WorkerMetrics, logger: JsonLogger) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                body = b'{"status":"ok","service":"worker"}\n'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/metrics":
                body = metrics.render_prometheus().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("worker_metrics_server_started", port=port)
    return server


def _load_runtime_config(conn: Any, base: WorkerConfig) -> tuple[bool, int, float]:
    rows = conn.execute(
        "SELECT key, value FROM app_config WHERE key IN ('worker_enabled', 'max_job_batch_size', 'job_timeout_s')"
    ).fetchall()
    cfg = {str(k): str(v) for k, v in rows}
    enabled = base.worker_enabled and _parse_bool(cfg.get("worker_enabled"), True)
    batch_size = max(1, min(base.batch_size, _parse_int(cfg.get("max_job_batch_size"), base.batch_size)))
    timeout_s = max(0.1, _parse_float(cfg.get("job_timeout_s"), base.job_timeout_s))
    return enabled, batch_size, timeout_s


def _claim_jobs(conn: Any, batch_size: int) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        """
        WITH candidate AS (
            SELECT id FROM jobs
            WHERE status = 'pending'
            ORDER BY created_at ASC, id ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE jobs j
        SET status = 'processing',
            locked_at = NOW(),
            updated_at = NOW()
        FROM candidate
        WHERE j.id = candidate.id
        RETURNING j.id, j.job_type, j.payload, j.attempts, j.max_retries
        """,
        (batch_size,),
    ).fetchall()
    conn.commit()
    return rows


def run_worker() -> None:
    from psycopg_pool import ConnectionPool

    config = WorkerConfig.from_env()
    logger = JsonLogger("worker", level=config.log_level)
    metrics = WorkerMetrics()
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("worker_shutdown_signal", signum=signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    server = start_metrics_server(config.metrics_port, metrics, logger)
    logger.info(
        "worker_starting",
        db_host=config.postgres_host,
        db_port=config.postgres_port,
        poll_interval_s=config.poll_interval_s,
        batch_size=config.batch_size,
        worker_enabled=config.worker_enabled,
    )

    pool: ConnectionPool | None = None
    try:
        while not stop_event.is_set():
            if pool is None:
                try:
                    pool = ConnectionPool(
                        conninfo=config.dsn(),
                        min_size=config.db_pool_min,
                        max_size=config.db_pool_max,
                        timeout=config.db_connect_timeout_s,
                        open=True,
                    )
                except Exception as exc:
                    error_type = classify_db_error(exc)
                    metrics.record_db_error(error_type)
                    metrics.heartbeat(paused=True)
                    logger.error("worker_db_connect_failed", error_type=error_type, error=str(exc))
                    stop_event.wait(config.poll_interval_s)
                    continue

            try:
                with pool.connection() as conn:
                    enabled, batch_size, timeout_s = _load_runtime_config(conn, config)
                    if not enabled:
                        metrics.heartbeat(paused=True)
                        logger.warning("worker_paused_by_config")
                        stop_event.wait(config.poll_interval_s)
                        continue

                    claimed = _claim_jobs(conn, batch_size)
                    metrics.heartbeat(paused=False)
                    metrics.set_active_jobs(len(claimed))

                    for job_id, job_type, payload, attempts, max_retries in claimed:
                        start = time.perf_counter()
                        try:
                            payload_dict = payload if isinstance(payload, dict) else json.loads(payload)
                            result = execute_job(
                                str(job_type),
                                payload_dict,
                                timeout_s=timeout_s,
                                conn=conn,
                            )
                            duration_s = time.perf_counter() - start
                            conn.execute(
                                """
                                UPDATE jobs
                                SET status = 'completed',
                                    attempts = %s,
                                    result = %s::jsonb,
                                    error_message = NULL,
                                    locked_at = NULL,
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (int(attempts) + 1, json.dumps(result), job_id),
                            )
                            conn.commit()
                            metrics.record_job(str(job_type), "completed", duration_s)
                            logger.info(
                                "job_completed",
                                job_id=job_id,
                                job_type=str(job_type),
                                duration_ms=round(duration_s * 1000.0, 2),
                            )
                        except Exception as exc:
                            conn.rollback()
                            duration_s = time.perf_counter() - start
                            new_attempts = int(attempts) + 1
                            effective_max = min(int(max_retries), config.max_retries)
                            next_status = "failed" if new_attempts >= effective_max else "pending"
                            conn.execute(
                                """
                                UPDATE jobs
                                SET status = %s,
                                    attempts = %s,
                                    error_message = %s,
                                    locked_at = NULL,
                                    updated_at = NOW()
                                WHERE id = %s
                                """,
                                (next_status, new_attempts, str(exc)[:500], job_id),
                            )
                            conn.commit()
                            metrics.record_job(str(job_type), next_status, duration_s)
                            logger.error(
                                "job_failed",
                                job_id=job_id,
                                job_type=str(job_type),
                                attempts=new_attempts,
                                next_status=next_status,
                                error=str(exc),
                            )
                    metrics.set_active_jobs(0)
            except Exception as exc:
                error_type = classify_db_error(exc)
                metrics.set_active_jobs(0)
                metrics.record_db_error(error_type)
                metrics.heartbeat(paused=True)
                logger.error("worker_loop_error", error_type=error_type, error=str(exc))

            stop_event.wait(config.poll_interval_s)
    finally:
        if pool is not None:
            pool.close()
        server.shutdown()
        logger.info("worker_stopped")


if __name__ == "__main__":
    run_worker()
