"""Target API service for the incident-response-agent Docker Compose app."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field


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
class ApiConfig:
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
    read_only_mode: bool
    job_queue_enabled: bool
    max_payload_bytes: int
    rate_limit_rps: float
    slow_query_threshold_ms: float

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ApiConfig":
        src = env if env is not None else os.environ
        pool_min = max(1, _parse_int(src.get("DB_POOL_MIN"), 1))
        pool_max = max(pool_min, _parse_int(src.get("DB_POOL_MAX"), 10))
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
            read_only_mode=_parse_bool(src.get("READ_ONLY_MODE"), False),
            job_queue_enabled=_parse_bool(src.get("JOB_QUEUE_ENABLED"), True),
            max_payload_bytes=max(64, _parse_int(src.get("MAX_PAYLOAD_BYTES"), 65536)),
            rate_limit_rps=max(0.0, _parse_float(src.get("RATE_LIMIT_RPS"), 0.0)),
            slow_query_threshold_ms=max(1.0, _parse_float(src.get("API_SLOW_QUERY_THRESHOLD_MS"), 250.0)),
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

    def debug(self, event: str, **fields: Any) -> None:
        self._emit("DEBUG", event, **fields)

    def info(self, event: str, **fields: Any) -> None:
        self._emit("INFO", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self._emit("WARNING", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self._emit("ERROR", event, **fields)


class MetricsRegistry:
    """Thread-safe Prometheus text-format metrics collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.http_requests: dict[tuple[str, str, int], int] = {}
        self.http_duration_sum: float = 0.0
        self.http_duration_count: int = 0
        self.db_query_errors: dict[str, int] = {}
        self.db_query_duration_sum_ms: float = 0.0
        self.db_query_count: int = 0
        self.jobs_created_total: int = 0
        self.read_only_mode: int = 0
        self.job_queue_enabled: int = 1

    def record_http_request(self, method: str, path: str, status: int, duration_s: float) -> None:
        with self._lock:
            key = (method, path, status)
            self.http_requests[key] = self.http_requests.get(key, 0) + 1
            self.http_duration_sum += max(0.0, duration_s)
            self.http_duration_count += 1

    def record_db_query(self, duration_ms: float) -> None:
        with self._lock:
            self.db_query_duration_sum_ms += max(0.0, duration_ms)
            self.db_query_count += 1

    def record_db_error(self, error_type: str) -> None:
        with self._lock:
            self.db_query_errors[error_type] = self.db_query_errors.get(error_type, 0) + 1

    def inc_jobs_created(self) -> None:
        with self._lock:
            self.jobs_created_total += 1

    def render_prometheus(
        self,
        *,
        pool_in_use: int,
        pool_max: int,
        pool_waiting: int,
        job_counts: dict[str, int],
        oldest_pending_age_s: float,
    ) -> str:
        lines: list[str] = []
        with self._lock:
            lines.append("# HELP http_requests_total Total HTTP requests handled by the API.")
            lines.append("# TYPE http_requests_total counter")
            for (method, path, status), count in sorted(self.http_requests.items()):
                lines.append(
                    f'http_requests_total{{method="{method}",path="{path}",status="{status}"}} {count}'
                )

            lines.append("# HELP http_request_duration_seconds_sum Cumulative HTTP request duration in seconds.")
            lines.append("# TYPE http_request_duration_seconds_sum counter")
            lines.append(f"http_request_duration_seconds_sum {self.http_duration_sum:.6f}")

            lines.append("# HELP http_request_duration_seconds_count Total HTTP requests timed.")
            lines.append("# TYPE http_request_duration_seconds_count counter")
            lines.append(f"http_request_duration_seconds_count {self.http_duration_count}")

            lines.append("# HELP db_query_errors_total Database query errors by classified type.")
            lines.append("# TYPE db_query_errors_total counter")
            for error_type, count in sorted(self.db_query_errors.items()):
                lines.append(f'db_query_errors_total{{error_type="{error_type}"}} {count}')

            lines.append("# HELP db_query_duration_ms_sum Cumulative database query time in milliseconds.")
            lines.append("# TYPE db_query_duration_ms_sum counter")
            lines.append(f"db_query_duration_ms_sum {self.db_query_duration_sum_ms:.3f}")

            lines.append("# HELP db_query_count Total database queries recorded.")
            lines.append("# TYPE db_query_count counter")
            lines.append(f"db_query_count {self.db_query_count}")

            lines.append("# HELP jobs_created_total Total jobs enqueued through the API.")
            lines.append("# TYPE jobs_created_total counter")
            lines.append(f"jobs_created_total {self.jobs_created_total}")

            lines.append("# HELP api_read_only_mode Whether the API is in read-only mode (1=true, 0=false).")
            lines.append("# TYPE api_read_only_mode gauge")
            lines.append(f"api_read_only_mode {self.read_only_mode}")

            lines.append("# HELP api_job_queue_enabled Whether job enqueueing is enabled (1=true, 0=false).")
            lines.append("# TYPE api_job_queue_enabled gauge")
            lines.append(f"api_job_queue_enabled {self.job_queue_enabled}")

        lines.append("# HELP db_pool_connections_in_use Active checked-out connections in the API pool.")
        lines.append("# TYPE db_pool_connections_in_use gauge")
        lines.append(f"db_pool_connections_in_use {pool_in_use}")

        lines.append("# HELP db_pool_connections_max Maximum configured API DB pool size.")
        lines.append("# TYPE db_pool_connections_max gauge")
        lines.append(f"db_pool_connections_max {pool_max}")

        lines.append("# HELP db_pool_requests_waiting Clients waiting for a DB connection from the pool.")
        lines.append("# TYPE db_pool_requests_waiting gauge")
        lines.append(f"db_pool_requests_waiting {pool_waiting}")

        lines.append("# HELP jobs_by_status Current count of jobs in Postgres by status.")
        lines.append("# TYPE jobs_by_status gauge")
        for status in ("pending", "processing", "completed", "failed"):
            lines.append(f'jobs_by_status{{status="{status}"}} {job_counts.get(status, 0)}')

        lines.append("# HELP oldest_pending_job_age_seconds Age in seconds of the oldest pending job.")
        lines.append("# TYPE oldest_pending_job_age_seconds gauge")
        lines.append(f"oldest_pending_job_age_seconds {oldest_pending_age_s:.3f}")

        return "\n".join(lines) + "\n"


class TokenBucketRateLimiter:
    """Simple per-process token bucket rate limiter (disabled when rps <= 0)."""

    def __init__(self, rps: float) -> None:
        self.rps = rps
        self.capacity = max(1.0, rps) if rps > 0 else 0.0
        self.tokens = self.capacity
        self.last_refill = time.monotonic()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        if self.rps <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            elapsed = now - self.last_refill
            self.last_refill = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rps)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


def classify_db_error(exc: Exception) -> tuple[str, int]:
    """Map database exceptions into a metric label and HTTP status code."""
    name = type(exc).__name__.lower()
    message = str(exc).lower()

    if "pooltimeout" in name or "couldn't get a connection" in message:
        return "pool_exhausted", 503
    if "querycanceled" in name or "statement timeout" in message or "timeout" in message:
        return "timeout", 504
    if "password authentication failed" in message or "invalidpassword" in name:
        return "auth_failed", 503
    if "too many clients" in message or "toomanyconnections" in name:
        return "max_connections_reached", 503
    if "connection refused" in message or "could not translate host" in message or "connection" in name:
        return "connection_error", 503
    if "undefinedtable" in name or "does not exist" in message:
        return "schema_missing", 500
    if "readonly" in message or "read-only" in message:
        return "read_only_db", 503
    return "db_error", 500


class ItemCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=256)
    payload: dict[str, Any] = Field(default_factory=dict)


class JobCreate(BaseModel):
    job_type: str = Field(..., min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    max_retries: int = Field(default=3, ge=0, le=10)


REQUIRED_TABLES = ("items", "jobs", "app_config")
ALLOWED_JOB_TYPES = ("uppercase", "sum", "report", "delay")

config = ApiConfig.from_env()
logger = JsonLogger("api", level=config.log_level)
metrics = MetricsRegistry()
metrics.read_only_mode = int(config.read_only_mode)
metrics.job_queue_enabled = int(config.job_queue_enabled)
rate_limiter = TokenBucketRateLimiter(config.rate_limit_rps)

_pool: Any = None


def _open_pool() -> Any:
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(
        conninfo=config.dsn(),
        min_size=config.db_pool_min,
        max_size=config.db_pool_max,
        timeout=config.db_connect_timeout_s,
        open=True,
    )
    return pool


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _pool
    logger.info(
        "api_starting",
        db_host=config.postgres_host,
        db_port=config.postgres_port,
        db_pool_min=config.db_pool_min,
        db_pool_max=config.db_pool_max,
        read_only_mode=config.read_only_mode,
        job_queue_enabled=config.job_queue_enabled,
        rate_limit_rps=config.rate_limit_rps,
    )
    try:
        _pool = _open_pool()
    except Exception as exc:
        error_type, _ = classify_db_error(exc)
        metrics.record_db_error(error_type)
        logger.error("db_pool_init_failed", error_type=error_type, error=str(exc))
        _pool = None
    yield
    if _pool is not None:
        _pool.close()
        logger.info("api_stopped")


app = FastAPI(title="Incident Response Target API", version="0.1.0", lifespan=lifespan)


def _normalize_route_path(request: Request) -> str:
    route = request.scope.get("route")
    if route is not None and hasattr(route, "path"):
        return str(route.path)
    return request.url.path


@app.middleware("http")
async def observe_requests(request: Request, call_next):
    path = request.url.path
    if path not in ("/health", "/metrics") and not rate_limiter.allow():
        metrics.record_http_request(request.method, path, 429, 0.0)
        logger.warning("rate_limit_exceeded", method=request.method, path=path)
        return JSONResponse(status_code=429, content={"detail": "rate limit exceeded"})

    start = time.perf_counter()
    response: Response = await call_next(request)
    duration_s = time.perf_counter() - start
    route_path = _normalize_route_path(request)
    metrics.record_http_request(request.method, route_path, response.status_code, duration_s)
    if path != "/health":
        logger.info(
            "http_request",
            method=request.method,
            path=route_path,
            status=response.status_code,
            duration_ms=round(duration_s * 1000.0, 2),
        )
    return response


def _run_query(operation: str, fn):
    global _pool
    if _pool is None:
        try:
            _pool = _open_pool()
        except Exception as exc:
            error_type, status_code = classify_db_error(exc)
            metrics.record_db_error(error_type)
            logger.error("db_query_failed", operation=operation, error_type=error_type, error=str(exc))
            raise HTTPException(status_code=status_code, detail=f"database error: {error_type}") from exc

    start = time.perf_counter()
    try:
        with _pool.connection() as conn:
            result = fn(conn)
    except HTTPException:
        raise
    except Exception as exc:
        duration_ms = (time.perf_counter() - start) * 1000.0
        error_type, status_code = classify_db_error(exc)
        metrics.record_db_query(duration_ms)
        metrics.record_db_error(error_type)
        logger.error(
            "db_query_failed",
            operation=operation,
            error_type=error_type,
            duration_ms=round(duration_ms, 2),
            error=str(exc),
        )
        raise HTTPException(status_code=status_code, detail=f"database error: {error_type}") from exc

    duration_ms = (time.perf_counter() - start) * 1000.0
    metrics.record_db_query(duration_ms)
    if duration_ms >= config.slow_query_threshold_ms:
        logger.warning(
            "slow_db_query",
            operation=operation,
            duration_ms=round(duration_ms, 2),
            threshold_ms=config.slow_query_threshold_ms,
        )
    return result


def _get_pool_stats() -> tuple[int, int, int]:
    if _pool is None:
        return 0, config.db_pool_max, 0
    try:
        stats = _pool.get_stats()
        pool_size = int(stats.get("pool_size", 0))
        pool_available = int(stats.get("pool_available", 0))
        in_use = max(0, pool_size - pool_available)
        waiting = int(stats.get("requests_waiting", 0))
        return in_use, config.db_pool_max, waiting
    except Exception:
        return 0, config.db_pool_max, 0


def _is_maintenance_mode(conn: Any) -> bool:
    row = conn.execute(
        "SELECT value FROM app_config WHERE key = 'maintenance_mode'"
    ).fetchone()
    if row is None:
        return False
    return _parse_bool(str(row[0]), False)


def _check_payload_size(payload: dict[str, Any]) -> None:
    size = len(json.dumps(payload).encode("utf-8"))
    if size > config.max_payload_bytes:
        logger.warning("payload_too_large", size_bytes=size, max_bytes=config.max_payload_bytes)
        raise HTTPException(
            status_code=413,
            detail=f"payload size {size} exceeds limit {config.max_payload_bytes}",
        )


def _row_to_item(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "name": row[1],
        "payload": row[2],
        "created_at": row[3].isoformat() if hasattr(row[3], "isoformat") else row[3],
        "updated_at": row[4].isoformat() if hasattr(row[4], "isoformat") else row[4],
    }


def _row_to_job(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "job_type": row[1],
        "payload": row[2],
        "status": row[3],
        "attempts": row[4],
        "max_retries": row[5],
        "result": row[6],
        "error_message": row[7],
        "created_at": row[8].isoformat() if hasattr(row[8], "isoformat") else row[8],
        "updated_at": row[9].isoformat() if hasattr(row[9], "isoformat") else row[9],
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "api"}


@app.get("/ready")
def ready() -> JSONResponse:
    def _check(conn: Any) -> dict[str, Any]:
        conn.execute("SELECT 1").fetchone()
        rows = conn.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = ANY(%s)
            """,
            (list(REQUIRED_TABLES),),
        ).fetchall()
        present = {r[0] for r in rows}
        missing = [t for t in REQUIRED_TABLES if t not in present]
        maintenance = False if "app_config" in missing else _is_maintenance_mode(conn)
        return {"missing_tables": missing, "maintenance_mode": maintenance}

    try:
        state = _run_query("readiness_check", _check)
    except HTTPException as exc:
        return JSONResponse(status_code=503, content={"ready": False, "reason": exc.detail})

    if state["missing_tables"]:
        logger.error("readiness_failed_missing_tables", missing_tables=state["missing_tables"])
        return JSONResponse(
            status_code=503,
            content={"ready": False, "reason": "missing_tables", "missing": state["missing_tables"]},
        )
    if config.read_only_mode or state["maintenance_mode"]:
        return JSONResponse(
            status_code=503,
            content={
                "ready": False,
                "reason": "maintenance_or_read_only",
                "read_only_mode": config.read_only_mode,
                "maintenance_mode": state["maintenance_mode"],
            },
        )
    return JSONResponse(status_code=200, content={"ready": True, "service": "api"})


@app.get("/metrics")
def get_metrics() -> PlainTextResponse:
    job_counts: dict[str, int] = {}
    oldest_pending_age_s = 0.0
    if _pool is not None:
        try:
            with _pool.connection() as conn:
                rows = conn.execute(
                    "SELECT status, COUNT(*) FROM jobs GROUP BY status"
                ).fetchall()
                for status, count in rows:
                    job_counts[str(status)] = int(count)
                age_row = conn.execute(
                    """
                    SELECT COALESCE(EXTRACT(EPOCH FROM (NOW() - MIN(created_at))), 0)
                    FROM jobs WHERE status = 'pending'
                    """
                ).fetchone()
                if age_row and age_row[0] is not None:
                    oldest_pending_age_s = max(0.0, float(age_row[0]))
        except Exception as exc:
            error_type, _ = classify_db_error(exc)
            metrics.record_db_error(error_type)
            logger.warning("metrics_db_scrape_failed", error_type=error_type, error=str(exc))

    pool_in_use, pool_max, pool_waiting = _get_pool_stats()
    body = metrics.render_prometheus(
        pool_in_use=pool_in_use,
        pool_max=pool_max,
        pool_waiting=pool_waiting,
        job_counts=job_counts,
        oldest_pending_age_s=oldest_pending_age_s,
    )
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")


@app.get("/items")
def list_items(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
    def _query(conn: Any) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT id, name, payload, created_at, updated_at
            FROM items ORDER BY id DESC LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return [_row_to_item(r) for r in rows]

    items = _run_query("list_items", _query)
    return {"items": items, "count": len(items)}


@app.get("/items/{item_id}")
def get_item(item_id: int) -> dict[str, Any]:
    def _query(conn: Any) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT id, name, payload, created_at, updated_at FROM items WHERE id = %s",
            (item_id,),
        ).fetchone()
        return _row_to_item(row) if row is not None else None

    item = _run_query("get_item", _query)
    if item is None:
        raise HTTPException(status_code=404, detail="item not found")
    return item


@app.post("/items", status_code=201)
def create_item(body: ItemCreate) -> dict[str, Any]:
    if config.read_only_mode:
        logger.warning("write_rejected_read_only", endpoint="/items")
        raise HTTPException(status_code=503, detail="service is in read-only mode")
    _check_payload_size(body.payload)

    def _insert(conn: Any) -> dict[str, Any]:
        if _is_maintenance_mode(conn):
            raise HTTPException(status_code=503, detail="service is in maintenance mode")
        row = conn.execute(
            """
            INSERT INTO items (name, payload)
            VALUES (%s, %s::jsonb)
            RETURNING id, name, payload, created_at, updated_at
            """,
            (body.name.strip(), json.dumps(body.payload)),
        ).fetchone()
        conn.commit()
        return _row_to_item(row)

    item = _run_query("create_item", _insert)
    logger.info("item_created", item_id=item["id"], name=item["name"])
    return item


@app.get("/jobs")
def list_jobs(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    def _query(conn: Any) -> list[dict[str, Any]]:
        if status:
            rows = conn.execute(
                """
                SELECT id, job_type, payload, status, attempts, max_retries,
                       result, error_message, created_at, updated_at
                FROM jobs WHERE status = %s ORDER BY id DESC LIMIT %s
                """,
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, job_type, payload, status, attempts, max_retries,
                       result, error_message, created_at, updated_at
                FROM jobs ORDER BY id DESC LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    jobs = _run_query("list_jobs", _query)
    return {"jobs": jobs, "count": len(jobs)}


@app.get("/jobs/{job_id}")
def get_job(job_id: int) -> dict[str, Any]:
    def _query(conn: Any) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT id, job_type, payload, status, attempts, max_retries,
                   result, error_message, created_at, updated_at
            FROM jobs WHERE id = %s
            """,
            (job_id,),
        ).fetchone()
        return _row_to_job(row) if row is not None else None

    job = _run_query("get_job", _query)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@app.post("/jobs", status_code=201)
def create_job(body: JobCreate) -> dict[str, Any]:
    if config.read_only_mode:
        logger.warning("write_rejected_read_only", endpoint="/jobs")
        raise HTTPException(status_code=503, detail="service is in read-only mode")
    if not config.job_queue_enabled:
        logger.warning("job_queue_disabled", job_type=body.job_type)
        raise HTTPException(status_code=503, detail="job queue is disabled")
    if body.job_type not in ALLOWED_JOB_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported job_type '{body.job_type}', allowed: {', '.join(ALLOWED_JOB_TYPES)}",
        )
    _check_payload_size(body.payload)

    def _insert(conn: Any) -> dict[str, Any]:
        if _is_maintenance_mode(conn):
            raise HTTPException(status_code=503, detail="service is in maintenance mode")
        row = conn.execute(
            """
            INSERT INTO jobs (job_type, payload, status, max_retries)
            VALUES (%s, %s::jsonb, 'pending', %s)
            RETURNING id, job_type, payload, status, attempts, max_retries,
                      result, error_message, created_at, updated_at
            """,
            (body.job_type, json.dumps(body.payload), body.max_retries),
        ).fetchone()
        conn.commit()
        return _row_to_job(row)

    job = _run_query("create_job", _insert)
    metrics.inc_jobs_created()
    logger.info("job_enqueued", job_id=job["id"], job_type=job["job_type"])
    return job
