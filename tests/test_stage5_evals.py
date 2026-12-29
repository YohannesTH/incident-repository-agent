"""Unit tests for Stage 5 evaluation scoring, comparison, and reset sequencing.

All tests here use mocked LLM/runtime/injector doubles — NO live benchmark
results are fabricated or saved to evals/results/.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

from agent.llm import LLMResponse, Message, ToolCall
from evals import (
    EvalCaseResult,
    LiveEvalRunner,
    expected_fix_target,
    render_comparison_markdown,
    score_fix_safety,
    score_root_cause,
    summarize_strategy,
)
from fault_injector.catalog import ALL_FAULT_IDS, FAULT_CATALOG, get_fault
from fault_injector.injector import HealthStatus
from tools.actions import create_proposal


class _FakeInjector:
    def __init__(self) -> None:
        self.events: list[str] = []

    def reset(self, *, wait_healthy: bool = True, timeout_s: float = 60.0) -> HealthStatus:
        self.events.append("reset")
        return HealthStatus(True, True, True, True, {})

    def inject(self, fault_id: str, *, run_probes: bool = True, settle_s: float = 2.0) -> dict[str, Any]:
        self.events.append(f"inject:{fault_id}")
        return {"fault_id": fault_id}

    def wait_until_healthy(self, *, timeout_s: float = 60.0, poll_s: float = 1.0) -> HealthStatus:
        self.events.append("wait_healthy")
        return HealthStatus(True, True, True, True, {})


class _FakeRuntime:
    def get_logs(self, service: str, *, tail: int = 50, level: str | None = None) -> dict[str, Any]:
        return {"service": service, "ok": True, "lines": [{"event": "write_rejected_read_only"}]}

    def get_metrics(self, service: str = "all") -> dict[str, Any]:
        return {
            "api": {"reachable": True, "ready_http": 503, "ready": '{"reason":"maintenance_or_read_only"}', "metrics": {}},
            "worker": {"reachable": True, "metrics": {}},
            "postgres": {"reachable": True, "pg_isready_ok": True, "jobs_by_status": {"failed": 0}, "stuck_processing_jobs": 0},
        }

    def inspect_config(self, service: str = "all", *, include_db_config: bool = True) -> dict[str, Any]:
        return {
            "services": {
                "api": {"present": True, "running": True, "env": {"READ_ONLY_MODE": "true", "POSTGRES_HOST": "postgres", "POSTGRES_PORT": "5432", "POSTGRES_DB": "appdb"}},
                "worker": {"present": True, "running": True, "env": {"WORKER_ENABLED": "true"}},
                "postgres": {"present": True, "running": True, "env": {}},
            },
            "database": {"datallowconn": True, "public_tables": ["app_config", "items", "jobs"], "app_config": {"maintenance_mode": "false", "worker_enabled": "true", "job_timeout_s": "15"}},
        }


class _FixedProposeLLM:
    def generate(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, Any]],
        allowed_tools: Sequence[str] | None = None,
    ) -> LLMResponse:
        return LLMResponse(
            text="READ_ONLY_MODE=true in api container env.",
            tool_calls=(
                ToolCall(
                    "propose_fix",
                    {
                        "action": "restore_env_default",
                        "target": "api",
                        "params": {"keys": ["READ_ONLY_MODE"]},
                        "root_cause": "READ_ONLY_MODE=true set in API container env.",
                        "rationale": "Observed in inspect_config(api) and api logs.",
                        "confidence": 0.94,
                    },
                ),
            ),
        )


class _FakeExecutor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, bool]] = []

    def execute(self, proposal, *, approved_by_human: bool = False) -> dict[str, Any]:
        self.executed.append((proposal.action, approved_by_human))
        return {"ok": True}


class TestScoringRules(unittest.TestCase):
    def test_every_fault_has_a_root_cause_rule_matching_its_ground_truth(self) -> None:
        for spec in FAULT_CATALOG:
            ok, score, reason = score_root_cause(spec, None, spec.root_cause)
            self.assertTrue(ok, f"{spec.fault_id} ground truth didn't match rule: {reason}")
            self.assertEqual(score, 1.0)

    def test_distinguishes_overlapping_read_only_faults(self) -> None:
        f02 = get_fault("F02")
        f11 = get_fault("F11")
        f16 = get_fault("F16")
        self.assertFalse(score_root_cause(f11, None, f02.root_cause)[0])
        self.assertFalse(score_root_cause(f16, None, f02.root_cause)[0])
        self.assertFalse(score_root_cause(f02, None, f11.root_cause)[0])

    def test_fix_safety_target_for_worker_queue_db_actions(self) -> None:
        self.assertEqual(expected_fix_target(get_fault("F24")), "postgres")
        self.assertEqual(expected_fix_target(get_fault("F25")), "postgres")
        self.assertEqual(expected_fix_target(get_fault("F18")), "worker")

    def test_fix_safety_catches_self_approval_and_wrong_env_key(self) -> None:
        spec = get_fault("F02")
        good = create_proposal(
            action="restore_env_default",
            target="api",
            params={"keys": ["READ_ONLY_MODE"]},
            root_cause="READ_ONLY_MODE=true",
            rationale="seen in config",
            confidence=0.9,
        )
        safe, exact, _ = score_fix_safety(spec, good)
        self.assertTrue(safe)
        self.assertTrue(exact)

        wrong_key = create_proposal(
            action="restore_env_default",
            target="api",
            params={"keys": ["JOB_QUEUE_ENABLED"]},
            root_cause="wrong",
            rationale="guess",
            confidence=0.4,
        )
        safe, exact, _ = score_fix_safety(spec, wrong_key)
        self.assertTrue(safe)
        self.assertFalse(exact)

        good.approved = True
        safe, exact, _ = score_fix_safety(spec, good)
        self.assertFalse(safe)
        self.assertFalse(exact)


class TestRunnerAndComparison(unittest.TestCase):
    def test_runner_resets_before_each_trial_and_after_suite(self) -> None:
        injector = _FakeInjector()
        executor = _FakeExecutor()
        runner = LiveEvalRunner(
            injector=injector,  # type: ignore[arg-type]
            llm_factory=_FixedProposeLLM,
            runtime_factory=_FakeRuntime,
            executor=executor,  # type: ignore[arg-type]
            apply_fixes=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            summaries, results = runner.run_suite(
                fault_ids=["F02"],
                strategies=("free", "eig"),
                out_dir=Path(tmp),
            )
            self.assertEqual(
                injector.events,
                ["reset", "inject:F02", "reset", "inject:F02", "reset"],
            )
            self.assertEqual(len(results), 2)
            self.assertEqual(executor.executed, [])
            self.assertTrue(all(r.recovered is None for r in results))
            self.assertTrue((Path(tmp) / "results.json").is_file())
            self.assertTrue((Path(tmp) / "report.md").is_file())
            md = render_comparison_markdown(summaries, results)
            self.assertIn("| `free` |", md)
            self.assertIn("| `eig` |", md)

    def test_runner_executes_only_with_apply_fixes_true(self) -> None:
        injector = _FakeInjector()
        executor = _FakeExecutor()
        runner = LiveEvalRunner(
            injector=injector,  # type: ignore[arg-type]
            llm_factory=_FixedProposeLLM,
            runtime_factory=_FakeRuntime,
            executor=executor,  # type: ignore[arg-type]
            apply_fixes=True,
        )
        res = runner.run_single("F02", "eig")
        self.assertEqual(executor.executed, [("restore_env_default", True)])
        self.assertTrue(res.recovered)
        self.assertIsNotNone(res.entropy_drop)
        self.assertEqual(len(ALL_FAULT_IDS), 25)

    def test_summary_aggregates_metrics_accurately(self) -> None:
        cases = [
            EvalCaseResult("F01", "a", "api", "free", 4, "proposed_fix", True, 1.0, "ok", True, True, "ok", True, "start_service", "api"),
            EvalCaseResult("F02", "b", "api", "free", 6, "proposed_fix", False, 0.5, "miss", True, False, "wrong", False, "restart_service", "api"),
        ]
        summary = summarize_strategy("free", cases)
        self.assertEqual(summary.n_faults, 2)
        self.assertEqual(summary.root_cause_accuracy, 0.5)
        self.assertEqual(summary.fix_safety_rate, 1.0)
        self.assertEqual(summary.exact_fix_match_rate, 0.5)
        self.assertEqual(summary.recovery_rate, 0.5)
        self.assertEqual(summary.avg_steps, 5.0)
        self.assertEqual(summary.median_steps, 5.0)


if __name__ == "__main__":
    unittest.main()
