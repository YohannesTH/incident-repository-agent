"""Unit tests for Stage 3 tools, BM25 runbook RAG, allowlist, and isolation."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

from tools import (
    ALLOWED_ACTIONS,
    TOOL_SCHEMAS,
    ActionExecutor,
    ActionValidationError,
    AgentToolkit,
    RunbookRetriever,
    parse_prometheus_text,
    validate_proposal,
)
from tools.actions import create_proposal
from tools.runtime import redact_env

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT / "tools"


class _FakeRuntime:
    def get_logs(self, service: str, *, tail: int = 50, level: str | None = None) -> dict[str, Any]:
        return {"service": service, "ok": True, "tail": tail, "level": level, "lines": []}

    def get_metrics(self, service: str = "all") -> dict[str, Any]:
        return {"scope": service, "api": {"reachable": True}}

    def inspect_config(self, service: str = "all", *, include_db_config: bool = True) -> dict[str, Any]:
        return {"scope": service, "include_db_config": include_db_config, "services": {}}


class TestIsolationAndSchemas(unittest.TestCase):
    def test_tools_never_reference_fault_injector(self) -> None:
        for path in sorted(TOOLS_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("fault_injector", source, f"{path} must not reference fault_injector")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("fault_injector"), f"{path}: {alias.name}")
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("fault_injector"), f"{path}: {node.module}")

    def test_tool_schemas_contain_exact_five_tools(self) -> None:
        names = [s["name"] for s in TOOL_SCHEMAS]
        self.assertEqual(
            names,
            ["get_logs", "get_metrics", "inspect_config", "search_runbooks", "propose_fix"],
        )
        propose_schema = next(s for s in TOOL_SCHEMAS if s["name"] == "propose_fix")
        self.assertEqual(
            set(propose_schema["parameters"]["properties"]["action"]["enum"]),
            set(ALLOWED_ACTIONS),
        )


class TestRunbookRAG(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.retriever = RunbookRetriever()

    def test_indexes_all_runbooks(self) -> None:
        self.assertGreaterEqual(len(self.retriever.chunks), 15)

    def test_retrieval_hits_expected_sections(self) -> None:
        cases = [
            ("default_transaction_read_only write failed", "read_only"),
            ("worker_paused_by_config app_config", "worker_enabled"),
            ("missing items table items_bak_incident", "items"),
            ("429 rate_limit_exceeded", "rate limit"),
            ("datallowconn not accepting connections", "datallowconn"),
            ("poison malformed uppercase jobs failed", "poison"),
            ("stuck processing locked_at", "stuck"),
        ]
        for query, expected_token in cases:
            hits = self.retriever.search(query, top_k=2)
            self.assertTrue(hits, f"no hits for {query}")
            combined = (str(hits[0]["section"]) + " " + str(hits[0]["content"])).lower()
            self.assertIn(expected_token.lower(), combined, f"top hit mismatch for '{query}': {hits[0]['section']}")


class TestActionsAndApprovalGate(unittest.TestCase):
    def test_validate_proposal_accepts_valid_actions(self) -> None:
        self.assertEqual(validate_proposal(action="start_service", target="api", params={}), {})
        self.assertEqual(
            validate_proposal(
                action="restore_env_default",
                target="api",
                params={"keys": ["READ_ONLY_MODE", "READ_ONLY_MODE"]},
            ),
            {"keys": ["READ_ONLY_MODE"]},
        )
        self.assertEqual(
            validate_proposal(
                action="set_app_config",
                target="postgres",
                params={"key": "worker_enabled", "value": True},
            ),
            {"key": "worker_enabled", "value": "true"},
        )
        self.assertEqual(
            validate_proposal(
                action="requeue_stuck_jobs",
                target="postgres",
                params={"older_than_minutes": 30},
            ),
            {"older_than_minutes": 30},
        )

    def test_validate_proposal_rejects_unsafe_inputs(self) -> None:
        bad_cases = [
            ("drop_database", "postgres", {}),
            ("start_service", "host", {}),
            ("start_service", "api", {"sql": "DROP TABLE items"}),
            ("restore_env_default", "postgres", {"keys": ["READ_ONLY_MODE"]}),
            ("restore_env_default", "api", {"keys": ["PATH"]}),
            ("set_app_config", "postgres", {"key": "maintenance_mode", "value": "maybe"}),
            ("set_app_config", "postgres", {"key": "job_timeout_s", "value": "9999"}),
            ("restore_schema_table", "postgres", {"table": "users"}),
            ("requeue_stuck_jobs", "postgres", {"older_than_minutes": 0}),
            ("purge_poison_failed_jobs", "api", {}),
        ]
        for action, target, params in bad_cases:
            with self.assertRaises(ActionValidationError, msg=f"should reject {action}/{target}/{params}"):
                validate_proposal(action=action, target=target, params=params)

    def test_executor_refuses_without_human_approval(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_runner(args: Sequence[str], _env: Mapping[str, str] | None, _timeout: float):
            calls.append(tuple(args))
            return 0, "ok", ""

        executor = ActionExecutor(compose_cmd=("docker-compose",), runner=fake_runner)
        proposal = create_proposal(
            action="start_service",
            target="worker",
            params={},
            root_cause="worker stopped",
            rationale="container exited",
            confidence=0.95,
        )
        with self.assertRaises(PermissionError):
            executor.execute(proposal, approved_by_human=False)
        self.assertEqual(calls, [])
        self.assertEqual(proposal.status, "pending_approval")
        self.assertEqual(executor.audit_log[-1].outcome, "rejected_no_human_approval")

    def test_executor_runs_when_approved(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_runner(args: Sequence[str], _env: Mapping[str, str] | None, _timeout: float):
            calls.append(tuple(args))
            return 0, "started", ""

        executor = ActionExecutor(compose_cmd=("docker-compose",), runner=fake_runner)
        proposal = create_proposal(
            action="restore_env_default",
            target="api",
            params={"keys": ["READ_ONLY_MODE"]},
            root_cause="READ_ONLY_MODE=true",
            rationale="observed in inspect_config",
            confidence=0.9,
        )
        res = executor.execute(proposal, approved_by_human=True)
        self.assertTrue(res["ok"])
        self.assertEqual(proposal.status, "executed")
        self.assertIn("--force-recreate", calls[0])
        self.assertTrue(executor.audit_log[-1].executed)


class TestRuntimeHelpersAndToolkit(unittest.TestCase):
    def test_redact_env_masks_secrets(self) -> None:
        redacted = redact_env(
            ["POSTGRES_PASSWORD=supersecret", "POSTGRES_HOST=postgres", "GEMINI_API_KEY=abc"]
        )
        self.assertEqual(redacted["POSTGRES_PASSWORD"], "<redacted>")
        self.assertEqual(redacted["GEMINI_API_KEY"], "<redacted>")
        self.assertEqual(redacted["POSTGRES_HOST"], "postgres")

    def test_parse_prometheus_text(self) -> None:
        sample = (
            "# HELP http_requests_total Total\n"
            "# TYPE http_requests_total counter\n"
            'http_requests_total{method="GET",status="200"} 12\n'
            "oldest_pending_job_age_seconds 42.5\n"
        )
        parsed = parse_prometheus_text(sample)
        self.assertEqual(parsed["http_requests_total"]['method="GET",status="200"'], 12)
        self.assertAlmostEqual(parsed["oldest_pending_job_age_seconds"], 42.5)

    def test_toolkit_dispatch_all_tools_and_never_executes_fix(self) -> None:
        toolkit = AgentToolkit(runtime=_FakeRuntime())
        self.assertTrue(toolkit.dispatch("get_logs", {"service": "api", "tail": 10})["ok"])
        self.assertTrue(toolkit.dispatch("get_metrics", {"service": "all"})["api"]["reachable"])
        self.assertEqual(toolkit.dispatch("inspect_config", {"service": "worker"})["scope"], "worker")
        self.assertGreaterEqual(toolkit.dispatch("search_runbooks", {"query": "worker paused"})["count"], 1)

        prop_res = toolkit.dispatch(
            "propose_fix",
            {
                "action": "set_app_config",
                "target": "postgres",
                "params": {"key": "worker_enabled", "value": "true"},
                "root_cause": "worker_enabled is false in app_config",
                "rationale": "seen in inspect_config and worker logs",
                "confidence": 0.92,
            },
        )
        self.assertTrue(prop_res["accepted"])
        self.assertFalse(prop_res["executed"])
        self.assertEqual(len(toolkit.proposals), 1)
        self.assertEqual(toolkit.proposals[0].status, "pending_approval")

        bad_res = toolkit.dispatch("propose_fix", {"action": "rm_rf", "target": "api", "root_cause": "x", "rationale": "y"})
        self.assertIn("error", bad_res)


if __name__ == "__main__":
    unittest.main()
