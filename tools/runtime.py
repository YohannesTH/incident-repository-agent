"""Read-only runtime backend for inspecting the target Docker Compose app."""

from __future__ import annotations

import http.client
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from .actions import DEFAULT_COMPOSE_FILE, DEFAULT_ENV_VALUES, VALID_SERVICES

_SECRET_KEY_RE = re.compile(r"(PASSWORD|SECRET|TOKEN|API_KEY|CREDENTIAL)", re.IGNORECASE)
_PROM_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)$"
)


def redact_env(env_list: Sequence[str] | Mapping[str, str]) -> dict[str, str]:
    """Redact secret-looking environment variables before exposing them to the agent."""
    items: dict[str, str] = {}
    if isinstance(env_list, Mapping):
        raw_pairs = env_list.items()
    else:
        raw_pairs = []
        for entry in env_list:
            if "=" in entry:
                k, v = entry.split("=", 1)
                raw_pairs.append((k, v))
    for key, val in sorted(raw_pairs):
        if _SECRET_KEY_RE.search(key):
            items[key] = "<redacted>"
        else:
            items[key] = val
    return items


def parse_prometheus_text(text: str) -> dict[str, Any]:
    """Parse Prometheus text exposition format into a compact structured dictionary."""
    samples: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PROM_LINE_RE.match(stripped)
        if not match:
            continue
        name, labels, value_str = match.groups()
        value: int | float = float(value_str)
        if value.is_integer() and "." not in value_str and "e" not in value_str.lower():
            value = int(value)
        if labels:
            samples.setdefault(name, {})[labels] = value
        else:
            samples[name] = value
    return samples


class RuntimeBackend(Protocol):
    """Protocol implemented by both live DockerComposeRuntime and mock eval backends."""

    def get_logs(self, service: str, *, tail: int = 50, level: str | None = None) -> dict[str, Any]: ...
    def get_metrics(self, service: str = "all") -> dict[str, Any]: ...
    def inspect_config(self, service: str = "all", *, include_db_config: bool = True) -> dict[str, Any]: ...


CommandRunner = Callable[[Sequence[str], float], tuple[int, str, str]]
HttpGetFn = Callable[[str, int, str], tuple[int, str]]


def _default_cmd_runner(args: Sequence[str], timeout: float = 15.0) -> tuple[int, str, str]:
    completed = subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return completed.returncode, completed.stdout, completed.stderr


def _default_http_get(host: str, port: int, path: str) -> tuple[int, str]:
    conn = http.client.HTTPConnection(host, port, timeout=3.0)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body
    except OSError as exc:
        return 0, str(exc)
    finally:
        conn.close()


def _detect_compose_cmd() -> tuple[str, ...]:
    standalone = shutil.which("docker-compose")
    if standalone:
        return (standalone,)
    return ("docker", "compose")


class DockerComposeRuntime:
    """Strictly read-only inspector for the running Docker Compose app."""

    def __init__(
        self,
        compose_file: Path = DEFAULT_COMPOSE_FILE,
        *,
        compose_cmd: Sequence[str] | None = None,
        runner: CommandRunner = _default_cmd_runner,
        http_get: HttpGetFn = _default_http_get,
        api_host: str = "127.0.0.1",
        api_port: int = int(DEFAULT_ENV_VALUES["API_HOST_PORT"]),
        worker_port: int = int(DEFAULT_ENV_VALUES["WORKER_HOST_PORT"]),
    ) -> None:
        self.compose_file = Path(compose_file)
        self.compose_cmd = tuple(compose_cmd) if compose_cmd is not None else _detect_compose_cmd()
        self._runner = runner
        self._http_get = http_get
        self.api_host = api_host
        self.api_port = api_port
        self.worker_port = worker_port

    def _compose(self, *subargs: str, timeout: float = 15.0) -> tuple[int, str, str]:
        return self._runner([*self.compose_cmd, "-f", str(self.compose_file), *subargs], timeout)

    def _psql_read(self, sql: str, *, database: str = "appdb") -> tuple[int, str, str]:
        return self._compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            DEFAULT_ENV_VALUES["POSTGRES_USER"],
            "-d",
            database,
            "-t",
            "-A",
            "-F",
            "\t",
            "-c",
            sql,
            timeout=10.0,
        )

    def _get_container_info(self, service: str) -> dict[str, Any]:
        rc, cid, err = self._compose("ps", "-a", "-q", service)
        cid = cid.strip().splitlines()[0] if rc == 0 and cid.strip() else ""
        if not cid:
            return {"service": service, "present": False, "state": "missing", "error": err.strip()}
        rc, out, err = self._runner(
            [
                "docker",
                "inspect",
                "--format",
                "{{json .State}}\t{{json .Config.Env}}",
                cid,
            ],
            10.0,
        )
        if rc != 0:
            return {"service": service, "present": True, "state": "unknown", "error": err.strip()}
        parts = out.strip().split("\t", 1)
        state = json.loads(parts[0]) if parts and parts[0] else {}
        raw_env = json.loads(parts[1]) if len(parts) > 1 and parts[1] else []
        env_redacted = redact_env(raw_env)
        # Expose only app-relevant non-secret env keys plus redacted secret markers
        return {
            "service": service,
            "present": True,
            "status": state.get("Status", "unknown"),
            "running": bool(state.get("Running", False)),
            "health": (state.get("Health") or {}).get("Status", "unknown"),
            "exit_code": state.get("ExitCode"),
            "env": env_redacted,
        }

    def get_logs(self, service: str, *, tail: int = 50, level: str | None = None) -> dict[str, Any]:
        if service not in VALID_SERVICES:
            raise ValueError(f"Unknown service '{service}'")
        n = max(1, min(200, int(tail)))
        min_level = getattr(logging, level.upper(), 0) if level else 0

        rc, out, err = self._compose("logs", "--no-color", "--no-log-prefix", "--tail", str(n), service)
        if rc != 0:
            return {"service": service, "ok": False, "error": err.strip(), "lines": []}

        entries: list[dict[str, Any] | str] = []
        for raw_line in out.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    lvl_name = str(parsed.get("level", "INFO")).upper()
                    if min_level and getattr(logging, lvl_name, logging.INFO) < min_level:
                        continue
                    entries.append(parsed)
                    continue
            except json.JSONDecodeError:
                pass
            if min_level:
                upper = line.upper()
                if level and level.upper() == "ERROR" and not any(
                    tok in upper for tok in ("ERROR", "FATAL", "PANIC", "EXCEPTION")
                ):
                    continue
            entries.append(line)

        return {"service": service, "ok": True, "count": len(entries), "lines": entries[-n:]}

    def get_metrics(self, service: str = "all") -> dict[str, Any]:
        if service not in (*VALID_SERVICES, "all"):
            raise ValueError(f"Unknown service scope '{service}'")
        targets = sorted(VALID_SERVICES) if service == "all" else [service]
        result: dict[str, Any] = {}

        if "api" in targets:
            health_status, health_body = self._http_get(self.api_host, self.api_port, "/health")
            ready_status, ready_body = self._http_get(self.api_host, self.api_port, "/ready")
            metrics_status, metrics_body = self._http_get(self.api_host, self.api_port, "/metrics")
            result["api"] = {
                "reachable": health_status != 0,
                "health_http": health_status,
                "health": health_body[:300],
                "ready_http": ready_status,
                "ready": ready_body[:300],
                "metrics": parse_prometheus_text(metrics_body) if metrics_status == 200 else {},
            }

        if "worker" in targets:
            health_status, health_body = self._http_get(self.api_host, self.worker_port, "/health")
            metrics_status, metrics_body = self._http_get(self.api_host, self.worker_port, "/metrics")
            result["worker"] = {
                "reachable": health_status != 0,
                "health_http": health_status,
                "health": health_body[:300],
                "metrics": parse_prometheus_text(metrics_body) if metrics_status == 200 else {},
            }

        if "postgres" in targets:
            result["postgres"] = self._collect_postgres_metrics()

        return result

    def _collect_postgres_metrics(self) -> dict[str, Any]:
        db = DEFAULT_ENV_VALUES["POSTGRES_DB"]
        pg_info: dict[str, Any] = {"reachable": False}
        rc, _out, err = self._compose(
            "exec",
            "-T",
            "postgres",
            "pg_isready",
            "-U",
            DEFAULT_ENV_VALUES["POSTGRES_USER"],
            "-d",
            db,
            timeout=10.0,
        )
        pg_info["pg_isready_ok"] = rc == 0
        if rc != 0:
            pg_info["error"] = err.strip()
            return pg_info

        pg_info["reachable"] = True
        rc, out, _ = self._psql_read(
            f"SELECT datallowconn, COALESCE(array_to_string(setconfig, ';'), '') "
            f"FROM pg_database d LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0 "
            f"WHERE d.datname = '{db}';",
            database="postgres",
        )
        if rc == 0 and out.strip():
            parts = out.strip().split("\t")
            pg_info["datallowconn"] = parts[0] == "t"
            settings = parts[1] if len(parts) > 1 else ""
            pg_info["default_transaction_read_only"] = "default_transaction_read_only=on" in settings

        rc, out, err = self._psql_read(
            "SELECT status, COUNT(*) FROM jobs GROUP BY status;",
            database=db,
        )
        if rc == 0:
            counts: dict[str, int] = {}
            for line in out.strip().splitlines():
                if "\t" in line:
                    st, cnt = line.split("\t", 1)
                    counts[st] = int(cnt)
            pg_info["jobs_by_status"] = counts
        else:
            pg_info["appdb_error"] = err.strip()

        rc, out, _ = self._psql_read(
            "SELECT COUNT(*) FROM jobs WHERE status = 'processing' "
            "AND locked_at < NOW() - INTERVAL '15 minutes';",
            database=db,
        )
        if rc == 0 and out.strip().isdigit():
            pg_info["stuck_processing_jobs"] = int(out.strip())

        return pg_info

    def inspect_config(self, service: str = "all", *, include_db_config: bool = True) -> dict[str, Any]:
        if service not in (*VALID_SERVICES, "all"):
            raise ValueError(f"Unknown service scope '{service}'")
        targets = sorted(VALID_SERVICES) if service == "all" else [service]
        report: dict[str, Any] = {
            "services": {svc: self._get_container_info(svc) for svc in targets},
        }
        if include_db_config and ("postgres" in targets or service == "all"):
            db = DEFAULT_ENV_VALUES["POSTGRES_DB"]
            db_state: dict[str, Any] = {}

            rc, out, err = self._psql_read(
                f"SELECT datallowconn, COALESCE(array_to_string(setconfig, ';'), '') "
                f"FROM pg_database d LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0 "
                f"WHERE d.datname = '{db}';",
                database="postgres",
            )
            if rc == 0 and out.strip():
                parts = out.strip().split("\t")
                db_state["datallowconn"] = parts[0] == "t"
                db_state["db_settings"] = parts[1] if len(parts) > 1 else ""
            else:
                db_state["maintenance_query_error"] = err.strip()

            rc, out, err = self._psql_read(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name;",
                database=db,
            )
            if rc == 0:
                db_state["public_tables"] = [ln.strip() for ln in out.splitlines() if ln.strip()]
            else:
                db_state["tables_error"] = err.strip()

            rc, out, err = self._psql_read(
                "SELECT key, value FROM app_config ORDER BY key;",
                database=db,
            )
            if rc == 0:
                cfg: dict[str, str] = {}
                for ln in out.splitlines():
                    if "\t" in ln:
                        k, v = ln.split("\t", 1)
                        cfg[k] = v
                db_state["app_config"] = cfg
            else:
                db_state["app_config_error"] = err.strip()

            report["database"] = db_state
        return report
