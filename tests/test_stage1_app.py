"""Unit tests for Stage 1 target app (Docker Compose config, worker logic, SQL schema)."""

from __future__ import annotations

import ast
import http.client
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
WORKER_PATH = APP_DIR / "worker" / "worker.py"
API_PATH = APP_DIR / "api" / "main.py"
COMPOSE_PATH = APP_DIR / "docker-compose.yml"
INIT_SQL_PATH = APP_DIR / "postgres" / "init.sql"


def _load_worker_module():
    spec = importlib.util.spec_from_file_location("target_worker", WORKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestStage1AppStatic(unittest.TestCase):
    def test_required_files_exist(self) -> None:
        expected = [
            COMPOSE_PATH,
            APP_DIR / ".env.example",
            APP_DIR / "api" / "Dockerfile",
            APP_DIR / "api" / "requirements.txt",
            API_PATH,
            APP_DIR / "worker" / "Dockerfile",
            APP_DIR / "worker" / "requirements.txt",
            WORKER_PATH,
            INIT_SQL_PATH,
        ]
        for path in expected:
            self.assertTrue(path.is_file(), f"missing required file: {path}")

    def test_python_files_parse_cleanly(self) -> None:
        for path in (API_PATH, WORKER_PATH):
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path))

    def test_compose_declares_core_services(self) -> None:
        text = COMPOSE_PATH.read_text(encoding="utf-8")
        for needle in (
            "postgres:",
            "api:",
            "worker:",
            "127.0.0.1:",
            "healthcheck:",
            "init.sql:/docker-entrypoint-initdb.d/001_init.sql:ro",
        ):
            self.assertIn(needle, text)

    def test_init_sql_creates_expected_tables(self) -> None:
        sql = INIT_SQL_PATH.read_text(encoding="utf-8")
        for table in ("items", "jobs", "app_config"):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", sql)
        self.assertIn("idx_jobs_status_created_at", sql)

    def test_api_run_query_reraises_http_exception(self) -> None:
        source = API_PATH.read_text(encoding="utf-8")
        self.assertIn("except HTTPException:\n        raise", source)


class TestStage1WorkerLogic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.worker = _load_worker_module()

    def test_config_from_env_clamps_and_parses(self) -> None:
        cfg = self.worker.WorkerConfig.from_env(
            {
                "POSTGRES_HOST": "db",
                "POSTGRES_PORT": "5439",
                "DB_POOL_MIN": "4",
                "DB_POOL_MAX": "2",
                "WORKER_ENABLED": "false",
                "WORKER_BATCH_SIZE": "0",
                "WORKER_POLL_INTERVAL_S": "0.25",
            }
        )
        self.assertEqual(cfg.postgres_host, "db")
        self.assertEqual(cfg.postgres_port, 5439)
        self.assertEqual(cfg.db_pool_min, 4)
        self.assertEqual(cfg.db_pool_max, 4)
        self.assertFalse(cfg.worker_enabled)
        self.assertEqual(cfg.batch_size, 1)
        self.assertAlmostEqual(cfg.poll_interval_s, 0.25)
        self.assertIn("statement_timeout=", cfg.dsn())

    def test_execute_job_uppercase(self) -> None:
        result = self.worker.execute_job("uppercase", {"text": "hello world"}, timeout_s=5.0)
        self.assertEqual(result, {"text": "HELLO WORLD"})

    def test_execute_job_sum(self) -> None:
        result = self.worker.execute_job("sum", {"numbers": [2, 3.5, 4.5]}, timeout_s=5.0)
        self.assertEqual(result, {"total": 10.0})

    def test_execute_job_delay_respects_timeout(self) -> None:
        with self.assertRaises(TimeoutError):
            self.worker.execute_job("delay", {"seconds": 10.0}, timeout_s=0.5)

    def test_execute_job_rejects_unknown_type(self) -> None:
        with self.assertRaises(ValueError):
            self.worker.execute_job("nonexistent", {}, timeout_s=5.0)

    def test_classify_db_error_categories(self) -> None:
        self.assertEqual(
            self.worker.classify_db_error(RuntimeError("password authentication failed for user")),
            "auth_failed",
        )
        self.assertEqual(
            self.worker.classify_db_error(RuntimeError("FATAL: sorry, too many clients already")),
            "max_connections_reached",
        )
        self.assertEqual(
            self.worker.classify_db_error(RuntimeError("canceling statement due to statement timeout")),
            "timeout",
        )

    def test_metrics_render_prometheus(self) -> None:
        metrics = self.worker.WorkerMetrics()
        metrics.heartbeat(paused=False)
        metrics.record_job("uppercase", "completed", 0.012)
        metrics.record_db_error("timeout")
        text = metrics.render_prometheus()
        self.assertIn("worker_loop_iterations_total 1", text)
        self.assertIn('worker_jobs_processed_total{job_type="uppercase",status="completed"} 1', text)
        self.assertIn('worker_db_errors_total{error_type="timeout"} 1', text)

    def test_metrics_server_serves_health_and_prometheus(self) -> None:
        metrics = self.worker.WorkerMetrics()
        metrics.heartbeat(paused=False)
        metrics.record_job("uppercase", "completed", 0.012)
        metrics.record_db_error("timeout")
        logger = self.worker.JsonLogger("worker-test", level="ERROR")
        server = self.worker.start_metrics_server(0, metrics, logger)
        try:
            port = server.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.request("GET", "/health")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload, {"status": "ok", "service": "worker"})

                conn.request("GET", "/metrics")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                text = resp.read().decode("utf-8")
                self.assertIn("worker_loop_iterations_total 1", text)
                self.assertIn('worker_jobs_processed_total{job_type="uppercase",status="completed"} 1', text)
                self.assertIn('worker_db_errors_total{error_type="timeout"} 1', text)
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
