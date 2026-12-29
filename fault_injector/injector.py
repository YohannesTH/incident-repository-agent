"""Docker Compose execution engine for injecting and resetting faults."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .catalog import BASELINE_APP_CONFIG, BASELINE_ENV, FaultSpec, TrafficProbe, get_fault

DEFAULT_COMPOSE_FILE = Path(__file__).resolve().parent.parent / "app" / "docker-compose.yml"


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True)
class HealthStatus:
    api_healthy: bool
    api_ready: bool
    worker_healthy: bool
    postgres_healthy: bool
    details: dict[str, str]

    @property
    def all_healthy(self) -> bool:
        return self.api_healthy and self.api_ready and self.worker_healthy and self.postgres_healthy


def detect_compose_cmd() -> tuple[str, ...]:
    """Resolve docker-compose standalone binary or `docker compose` plugin."""
    standalone = shutil.which("docker-compose")
    if standalone:
        return (standalone,)
    return ("docker", "compose")


def _default_runner(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 60.0,
) -> CommandResult:
    completed = subprocess.run(
        list(args),
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return CommandResult(
        args=tuple(args),
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _default_http_probe(host: str, port: int, method: str, path: str, body: dict | None) -> int:
    conn = http.client.HTTPConnection(host, port, timeout=3.0)
    try:
        headers: dict[str, str] = {}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status
    except OSError:
        return 0
    finally:
        conn.close()


CommandRunner = Callable[..., CommandResult]
HttpProbeFn = Callable[[str, int, str, str, dict | None], int]


class FaultInjector:
    """Injects scripted faults into the target Compose app and resets it cleanly."""

    def __init__(
        self,
        compose_file: Path = DEFAULT_COMPOSE_FILE,
        *,
        compose_cmd: Sequence[str] | None = None,
        runner: CommandRunner = _default_runner,
        http_probe: HttpProbeFn = _default_http_probe,
        api_host: str = "127.0.0.1",
        api_port: int = int(BASELINE_ENV["API_HOST_PORT"]),
        worker_port: int = int(BASELINE_ENV["WORKER_HOST_PORT"]),
    ) -> None:
        self.compose_file = Path(compose_file)
        self.compose_cmd = tuple(compose_cmd) if compose_cmd is not None else detect_compose_cmd()
        self._runner = runner
        self._http_probe = http_probe
        self.api_host = api_host
        self.api_port = api_port
        self.worker_port = worker_port

    def _compose_args(self, *subargs: str) -> list[str]:
        return [*self.compose_cmd, "-f", str(self.compose_file), *subargs]

    def _build_env(self, overrides: Mapping[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env.update(BASELINE_ENV)
        if overrides:
            env.update(overrides)
        return env

    def _run_compose(
        self,
        *subargs: str,
        env_overrides: Mapping[str, str] | None = None,
        timeout: float = 90.0,
    ) -> CommandResult:
        args = self._compose_args(*subargs)
        env = self._build_env(env_overrides)
        return self._runner(args, env=env, timeout=timeout)

    def _run_psql(self, sql: str, *, database: str | None = None, timeout: float = 30.0) -> CommandResult:
        target_db = database if database is not None else BASELINE_ENV["POSTGRES_DB"]
        return self._run_compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            BASELINE_ENV["POSTGRES_USER"],
            "-d",
            target_db,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
            timeout=timeout,
        )

    def _terminate_app_db_sessions(self) -> CommandResult:
        sql = (
            "SELECT pg_terminate_backend(pid) "
            "FROM pg_stat_activity "
            f"WHERE datname = '{BASELINE_ENV['POSTGRES_DB']}' AND pid <> pg_backend_pid();"
        )
        return self._run_psql(sql, database="postgres")

    def _run_probes(self, probes: Sequence[TrafficProbe], *, settle_s: float = 1.5) -> list[int]:
        if not probes:
            return []
        if settle_s > 0:
            time.sleep(settle_s)
        statuses: list[int] = []
        for probe in probes:
            for _ in range(probe.repeat):
                statuses.append(
                    self._http_probe(self.api_host, self.api_port, probe.method, probe.path, probe.body)
                )
        return statuses

    def inject(self, fault_id: str, *, run_probes: bool = True, settle_s: float = 2.0) -> dict[str, object]:
        """Apply a fault by ID. Raises RuntimeError if the underlying command fails."""
        spec: FaultSpec = get_fault(fault_id)
        results: list[CommandResult] = []

        if spec.kind == "stop_service":
            res = self._run_compose("stop", spec.service)
            results.append(res)
            if not res.ok:
                raise RuntimeError(f"Failed to stop {spec.service}: {res.stderr}")

        elif spec.kind == "env_override":
            res = self._run_compose(
                "up",
                "-d",
                "--no-deps",
                "--force-recreate",
                spec.service,
                env_overrides=spec.env_overrides,
            )
            results.append(res)
            if not res.ok:
                raise RuntimeError(f"Failed to recreate {spec.service}: {res.stderr}")

        elif spec.kind in ("sql_exec", "enqueue_poison_jobs", "insert_stuck_jobs"):
            admin_db = "postgres" if "ALTER DATABASE" in spec.sql.upper() else BASELINE_ENV["POSTGRES_DB"]
            res = self._run_psql(spec.sql, database=admin_db)
            results.append(res)
            if not res.ok:
                raise RuntimeError(f"Failed to execute SQL for {spec.fault_id}: {res.stderr}")
            if spec.requires_service_reconnect:
                results.append(self._terminate_app_db_sessions())

        else:
            raise ValueError(f"Unsupported fault kind: {spec.kind}")

        probe_statuses = self._run_probes(spec.probes, settle_s=settle_s) if run_probes else []
        return {
            "fault_id": spec.fault_id,
            "name": spec.name,
            "service": spec.service,
            "kind": spec.kind,
            "probe_statuses": probe_statuses,
            "commands_run": len(results),
        }

    def reset(self, *, wait_healthy: bool = True, timeout_s: float = 60.0) -> HealthStatus:
        """Restore the target Compose app to its clean healthy baseline."""
        # 1. Ensure postgres is running first so SQL cleanup succeeds.
        pg_up = self._run_compose("up", "-d", "postgres")
        if not pg_up.ok:
            raise RuntimeError(f"Failed to start postgres during reset: {pg_up.stderr}")

        # 2a. Undo DB-level flags via the maintenance database (`postgres`) so this works
        # even when `appdb` has ALLOW_CONNECTIONS=false or default_transaction_read_only=on.
        db_flag_sql = " ".join(
            [
                f"ALTER DATABASE {BASELINE_ENV['POSTGRES_DB']} ALLOW_CONNECTIONS true;",
                f"ALTER DATABASE {BASELINE_ENV['POSTGRES_DB']} SET default_transaction_read_only = off;",
            ]
        )
        deadline = time.monotonic() + timeout_s
        last_err = ""
        while time.monotonic() < deadline:
            res = self._run_psql(db_flag_sql, database="postgres")
            if res.ok:
                last_err = ""
                break
            last_err = res.stderr
            time.sleep(1.0)
        if last_err:
            raise RuntimeError(f"Failed to restore database flags during reset: {last_err}")

        # Terminate sessions so subsequent connections pick up default_transaction_read_only=off.
        self._terminate_app_db_sessions()

        # 2b. Undo schema mutations, app_config flags, and tagged synthetic fault jobs inside `appdb`.
        restore_sql = " ".join(
            [
                (
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='items') "
                    "AND EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='items_bak_incident') "
                    "THEN ALTER TABLE items_bak_incident RENAME TO items; END IF; "
                    "IF NOT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='jobs') "
                    "AND EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name='jobs_bak_incident') "
                    "THEN ALTER TABLE jobs_bak_incident RENAME TO jobs; END IF; "
                    "END $$;"
                ),
                *[
                    (
                        f"INSERT INTO app_config (key, value, updated_at) VALUES ('{k}', '{v}', NOW()) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();"
                    )
                    for k, v in BASELINE_APP_CONFIG.items()
                ],
                "DELETE FROM jobs WHERE payload ? '_fault_tag';",
            ]
        )
        res = self._run_psql(restore_sql, database=BASELINE_ENV["POSTGRES_DB"])
        if not res.ok:
            raise RuntimeError(f"Failed to restore Postgres tables/config during reset: {res.stderr}")

        # 3. Recreate api & worker with clean baseline environment so no overrides remain.
        recreate = self._run_compose("up", "-d", "--force-recreate", "api", "worker")
        if not recreate.ok:
            raise RuntimeError(f"Failed to recreate api/worker during reset: {recreate.stderr}")

        # 4. Drop any lingering connections holding stale GUCs (e.g. default_transaction_read_only).
        self._terminate_app_db_sessions()

        if wait_healthy:
            return self.wait_until_healthy(timeout_s=timeout_s)
        return self.check_health()

    def check_health(self) -> HealthStatus:
        """Check live health of api, worker, and postgres without revealing fault metadata."""
        pg_res = self._run_compose(
            "exec",
            "-T",
            "postgres",
            "pg_isready",
            "-U",
            BASELINE_ENV["POSTGRES_USER"],
            "-d",
            BASELINE_ENV["POSTGRES_DB"],
            timeout=10.0,
        )
        api_health_status = self._http_probe(self.api_host, self.api_port, "GET", "/health", None)
        api_ready_status = self._http_probe(self.api_host, self.api_port, "GET", "/ready", None)
        worker_health_status = self._http_probe(self.api_host, self.worker_port, "GET", "/health", None)
        return HealthStatus(
            api_healthy=(api_health_status == 200),
            api_ready=(api_ready_status == 200),
            worker_healthy=(worker_health_status == 200),
            postgres_healthy=pg_res.ok,
            details={
                "api_health_http": str(api_health_status),
                "api_ready_http": str(api_ready_status),
                "worker_health_http": str(worker_health_status),
                "postgres_rc": str(pg_res.returncode),
            },
        )

    def wait_until_healthy(self, *, timeout_s: float = 60.0, poll_s: float = 1.0) -> HealthStatus:
        deadline = time.monotonic() + timeout_s
        status = self.check_health()
        while not status.all_healthy and time.monotonic() < deadline:
            time.sleep(poll_s)
            status = self.check_health()
        return status
