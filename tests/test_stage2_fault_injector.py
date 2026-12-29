"""Unit tests for Stage 2 fault injector (catalog integrity and mocked execution)."""

from __future__ import annotations

import unittest
from collections import Counter
from typing import Mapping, Sequence

from fault_injector import (
    ALL_FAULT_IDS,
    BASELINE_ENV,
    FAULT_CATALOG,
    CommandResult,
    FaultInjector,
    get_fault,
)


class _RecordingRunner:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
        self.fail_on = fail_on

    def __call__(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 60.0,
    ) -> CommandResult:
        cmd = tuple(args)
        env_dict = dict(env or {})
        self.calls.append((cmd, env_dict))
        joined = " ".join(cmd)
        if self.fail_on and self.fail_on in joined:
            return CommandResult(cmd, 1, "", f"simulated failure on {self.fail_on}")
        return CommandResult(cmd, 0, "ok", "")


class TestFaultCatalog(unittest.TestCase):
    def test_exactly_25_unique_faults(self) -> None:
        self.assertEqual(len(FAULT_CATALOG), 25)
        self.assertEqual(len(set(ALL_FAULT_IDS)), 25)
        self.assertEqual(len({f.name for f in FAULT_CATALOG}), 25)
        expected_ids = tuple(f"F{i:02d}" for i in range(1, 26))
        self.assertEqual(ALL_FAULT_IDS, expected_ids)

    def test_covers_all_three_services(self) -> None:
        counts = Counter(f.service for f in FAULT_CATALOG)
        self.assertEqual(counts["api"], 9)
        self.assertEqual(counts["postgres"], 8)
        self.assertEqual(counts["worker"], 8)

    def test_every_fault_has_required_metadata(self) -> None:
        for spec in FAULT_CATALOG:
            self.assertTrue(spec.symptom_summary.strip(), spec.fault_id)
            self.assertTrue(spec.root_cause.strip(), spec.fault_id)
            self.assertTrue(len(spec.safe_fix_actions) >= 1, spec.fault_id)
            self.assertTrue(len(spec.expected_signals) >= 1, spec.fault_id)
            if spec.kind == "env_override":
                self.assertTrue(bool(spec.env_overrides), spec.fault_id)
                for key in spec.env_overrides:
                    self.assertIn(key, BASELINE_ENV, f"{spec.fault_id} overrides unknown env {key}")
            if spec.kind in ("sql_exec", "enqueue_poison_jobs", "insert_stuck_jobs"):
                self.assertTrue(bool(spec.sql.strip()), spec.fault_id)

    def test_symptom_summary_does_not_leak_fault_id(self) -> None:
        for spec in FAULT_CATALOG:
            self.assertNotIn(spec.fault_id, spec.symptom_summary)
            self.assertNotIn(spec.name, spec.symptom_summary)

    def test_get_fault_case_insensitive_and_validates(self) -> None:
        self.assertEqual(get_fault("f02").name, "api_read_only_mode")
        with self.assertRaises(KeyError):
            get_fault("F99")


class TestFaultInjectorExecution(unittest.TestCase):
    def _make_injector(self, runner: _RecordingRunner, probe_status: int = 200) -> FaultInjector:
        return FaultInjector(
            compose_cmd=("docker-compose",),
            runner=runner,
            http_probe=lambda _h, _p, _m, _path, _b: probe_status,
        )

    def test_inject_stop_service(self) -> None:
        runner = _RecordingRunner()
        injector = self._make_injector(runner)
        result = injector.inject("F01", run_probes=False)
        self.assertEqual(result["service"], "api")
        self.assertEqual(runner.calls[0][0][-2:], ("stop", "api"))

    def test_inject_env_override_sets_override_without_mutating_os(self) -> None:
        runner = _RecordingRunner()
        injector = self._make_injector(runner, probe_status=503)
        result = injector.inject("F02", run_probes=True, settle_s=0.0)
        self.assertEqual(result["probe_statuses"], [503, 503])
        cmd, env = runner.calls[0]
        self.assertIn("--force-recreate", cmd)
        self.assertEqual(cmd[-1], "api")
        self.assertEqual(env["READ_ONLY_MODE"], "true")

    def test_inject_alter_database_targets_maintenance_db_and_terminates_sessions(self) -> None:
        runner = _RecordingRunner()
        injector = self._make_injector(runner, probe_status=503)
        injector.inject("F17", run_probes=False)
        self.assertEqual(len(runner.calls), 2)
        first_cmd = runner.calls[0][0]
        second_cmd = runner.calls[1][0]
        self.assertIn("-d", first_cmd)
        self.assertEqual(first_cmd[first_cmd.index("-d") + 1], "postgres")
        self.assertIn("ALLOW_CONNECTIONS false", " ".join(first_cmd))
        self.assertIn("pg_terminate_backend", " ".join(second_cmd))

    def test_reset_restores_db_flags_via_postgres_then_appdb_then_recreates_services(self) -> None:
        runner = _RecordingRunner()
        injector = self._make_injector(runner, probe_status=200)
        status = injector.reset(wait_healthy=True, timeout_s=5.0)
        self.assertTrue(status.all_healthy)

        joined_calls = [" ".join(cmd) for cmd, _env in runner.calls]
        self.assertIn("up -d postgres", joined_calls[0])
        self.assertIn("-d postgres", joined_calls[1])
        self.assertIn("ALLOW_CONNECTIONS true", joined_calls[1])
        self.assertIn("default_transaction_read_only = off", joined_calls[1])
        self.assertIn("pg_terminate_backend", joined_calls[2])
        self.assertIn("-d appdb", joined_calls[3])
        self.assertIn("items_bak_incident", joined_calls[3])
        self.assertIn("DELETE FROM jobs WHERE payload ? '_fault_tag'", joined_calls[3])
        self.assertIn("up -d --force-recreate api worker", joined_calls[4])
        # Reset env for recreate must restore clean defaults.
        recreate_env = runner.calls[4][1]
        self.assertEqual(recreate_env["READ_ONLY_MODE"], "false")
        self.assertEqual(recreate_env["WORKER_ENABLED"], "true")

    def test_inject_raises_on_command_failure(self) -> None:
        runner = _RecordingRunner(fail_on="stop")
        injector = self._make_injector(runner)
        with self.assertRaises(RuntimeError):
            injector.inject("F01", run_probes=False)


if __name__ == "__main__":
    unittest.main()
