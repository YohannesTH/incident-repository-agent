"""Unit tests for Stage 4 agent: isolation, Gemini adapter, EIG selector, and loop."""

from __future__ import annotations

import ast
import math
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

from agent import EIGSelector, GeminiClient, IncidentAgent, LLMResponse, Message, ToolCall
from agent.llm import _parse_gemini_response, _to_gemini_contents
from tools import AgentToolkit

ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = ROOT / "agent"


class _ScriptedLLM:
    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, Any]],
        allowed_tools: Sequence[str] | None = None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "messages": list(messages),
                "tools": list(tools),
                "allowed_tools": tuple(allowed_tools) if allowed_tools is not None else None,
            }
        )
        if not self._responses:
            return LLMResponse(text="done")
        return self._responses.pop(0)


class _SimulatedRuntime:
    """Minimal mock runtime returning realistic payloads for selected scenarios."""

    def __init__(self, scenario: str) -> None:
        self.scenario = scenario

    def get_logs(self, service: str, *, tail: int = 50, level: str | None = None) -> dict[str, Any]:
        if self.scenario == "api_ro_env" and service == "api":
            return {"service": "api", "ok": True, "lines": [{"event": "write_rejected_read_only"}]}
        if self.scenario == "maint_mode" and service == "api":
            return {"service": "api", "ok": True, "lines": [{"event": "service is in maintenance mode"}]}
        if self.scenario == "worker_env_disabled" and service == "worker":
            return {"service": "worker", "ok": True, "lines": [{"event": "worker_paused_by_config"}]}
        return {"service": service, "ok": True, "lines": []}

    def get_metrics(self, service: str = "all") -> dict[str, Any]:
        out: dict[str, Any] = {}
        if service in ("all", "api"):
            if self.scenario in ("api_ro_env", "maint_mode"):
                out["api"] = {
                    "reachable": True,
                    "ready_http": 503,
                    "ready": '{"ready": false, "reason": "maintenance_or_read_only"}',
                    "metrics": {},
                }
            else:
                out["api"] = {"reachable": True, "ready_http": 200, "ready": '{"ready": true}', "metrics": {}}
        if service in ("all", "worker"):
            if self.scenario == "worker_env_disabled":
                out["worker"] = {"reachable": True, "metrics": {"worker_paused": 1}}
            else:
                out["worker"] = {"reachable": True, "metrics": {"worker_paused": 0}}
        if service in ("all", "postgres"):
            out["postgres"] = {"reachable": True, "pg_isready_ok": True, "datallowconn": True}
        return out

    def inspect_config(self, service: str = "all", *, include_db_config: bool = True) -> dict[str, Any]:
        services: dict[str, Any] = {
            "api": {
                "present": True,
                "running": True,
                "env": {
                    "READ_ONLY_MODE": "true" if self.scenario == "api_ro_env" else "false",
                    "POSTGRES_HOST": "postgres",
                    "POSTGRES_PORT": "5432",
                    "POSTGRES_DB": "appdb",
                },
            },
            "worker": {
                "present": True,
                "running": True,
                "env": {
                    "WORKER_ENABLED": "false" if self.scenario == "worker_env_disabled" else "true",
                    "POSTGRES_HOST": "postgres",
                    "POSTGRES_PORT": "5432",
                    "POSTGRES_DB": "appdb",
                },
            },
            "postgres": {"present": True, "running": True, "env": {}},
        }
        report: dict[str, Any] = {
            "services": services if service == "all" else {service: services[service]}
        }
        if include_db_config and service in ("all", "postgres"):
            report["database"] = {
                "datallowconn": True,
                "db_settings": "",
                "public_tables": ["app_config", "items", "jobs"],
                "app_config": {
                    "maintenance_mode": "true" if self.scenario == "maint_mode" else "false",
                    "worker_enabled": "true",
                    "job_timeout_s": "15",
                },
            }
        return report


class TestAgentIsolation(unittest.TestCase):
    def test_agent_never_references_fault_injector(self) -> None:
        for path in sorted(AGENT_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("fault_injector", source, f"{path} must not reference fault_injector")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("fault_injector"), f"{path}: {alias.name}")
                if isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("fault_injector"), f"{path}: {node.module}")


class TestGeminiAdapter(unittest.TestCase):
    def test_requires_api_key_at_call_time(self) -> None:
        client = GeminiClient(api_key="")
        with self.assertRaises(RuntimeError):
            client.generate(
                system_prompt="sys",
                messages=[Message(role="user", content="hi")],
                tools=[],
            )

    def test_to_gemini_contents_groups_tool_responses_and_preserves_parts(self) -> None:
        raw = ({"functionCall": {"name": "get_logs", "args": {"service": "api"}}, "thoughtSignature": "sig1"},)
        msgs = [
            Message(role="user", content="alert"),
            Message(role="assistant", raw_model_parts=raw),
            Message(role="tool", tool_name="get_logs", tool_response={"ok": True}),
            Message(role="tool", tool_name="get_metrics", tool_response={"api": {}}),
        ]
        contents = _to_gemini_contents(msgs)
        self.assertEqual(len(contents), 3)
        self.assertEqual(contents[1]["parts"][0]["thoughtSignature"], "sig1")
        self.assertEqual(len(contents[2]["parts"]), 2)
        self.assertEqual(contents[2]["parts"][1]["functionResponse"]["name"], "get_metrics")

    def test_parse_gemini_response_extracts_text_and_calls(self) -> None:
        resp = _parse_gemini_response(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Checking logs."},
                                {"functionCall": {"name": "get_logs", "args": {"service": "worker"}}},
                            ]
                        }
                    }
                ]
            }
        )
        self.assertEqual(resp.text, "Checking logs.")
        self.assertEqual(len(resp.tool_calls), 1)
        self.assertEqual(resp.tool_calls[0].name, "get_logs")
        self.assertEqual(resp.tool_calls[0].arguments, {"service": "worker"})


class TestEIGSelector(unittest.TestCase):
    def test_initial_entropy_matches_uniform_25(self) -> None:
        selector = EIGSelector()
        self.assertAlmostEqual(selector.entropy(), math.log2(25), places=3)

    def test_eig_identifies_api_ro_env_and_reduces_entropy(self) -> None:
        selector = EIGSelector()
        h0 = selector.entropy()
        first_check, eig = selector.select_next_check() or (None, 0.0)
        self.assertIsNotNone(first_check)
        self.assertGreater(eig, 0.0)

        selector.update("metrics_api", "ready_503_ro")
        selector.update("config_api", "read_only_env")
        top_name, top_prob = selector.top_hypotheses(1)[0]
        self.assertEqual(top_name, "api_read_only_env")
        self.assertGreater(top_prob, 0.85)
        self.assertLess(selector.entropy(), h0 - 3.0)

    def test_eig_distinguishes_maint_mode_from_api_ro_env(self) -> None:
        selector = EIGSelector()
        selector.update("metrics_api", "ready_503_ro")
        selector.update("config_api", "ok")
        selector.update("config_postgres", "maintenance_mode")
        self.assertEqual(selector.top_hypotheses(1)[0][0], "postgres_maintenance_mode")


class TestIncidentAgentLoop(unittest.TestCase):
    def test_free_strategy_tool_loop_proposes_without_executing(self) -> None:
        llm = _ScriptedLLM(
            [
                LLMResponse(
                    text="Let me check metrics.",
                    tool_calls=(ToolCall("get_metrics", {"service": "api"}),),
                ),
                LLMResponse(
                    text="API is in read-only mode.",
                    tool_calls=(
                        ToolCall(
                            "propose_fix",
                            {
                                "action": "restore_env_default",
                                "target": "api",
                                "params": {"keys": ["READ_ONLY_MODE"]},
                                "root_cause": "READ_ONLY_MODE=true",
                                "rationale": "ready returned maintenance_or_read_only",
                                "confidence": 0.9,
                            },
                        ),
                    ),
                ),
            ]
        )
        toolkit = AgentToolkit(runtime=_SimulatedRuntime("api_ro_env"))
        agent = IncidentAgent(llm, toolkit, max_steps=6, strategy="free")
        result = agent.run("Writes fail with 503.")
        self.assertEqual(result.stopped_reason, "proposed_fix")
        self.assertEqual(result.num_steps, 2)
        self.assertIsNotNone(result.proposal)
        self.assertFalse(result.proposal.approved)
        self.assertEqual(result.proposal.status, "pending_approval")

    def test_eig_strategy_runs_checks_then_runbook_then_proposes(self) -> None:
        llm = _ScriptedLLM(
            [
                LLMResponse(
                    text="Proposing fix based on EIG evidence.",
                    tool_calls=(
                        ToolCall(
                            "propose_fix",
                            {
                                "action": "restore_env_default",
                                "target": "worker",
                                "params": {"keys": ["WORKER_ENABLED"]},
                                "root_cause": "WORKER_ENABLED=false in worker env",
                                "rationale": "worker_paused=1 and app_config.worker_enabled=true",
                                "confidence": 0.95,
                            },
                        ),
                    ),
                )
            ]
        )
        toolkit = AgentToolkit(runtime=_SimulatedRuntime("worker_env_disabled"))
        agent = IncidentAgent(llm, toolkit, max_steps=8, strategy="eig")
        result = agent.run("Jobs remain pending while worker appears running.")
        self.assertEqual(result.stopped_reason, "proposed_fix")
        self.assertIsNotNone(result.proposal)
        self.assertEqual(result.proposal.target, "worker")
        self.assertFalse(result.proposal.approved)
        # Verify EIG strictly logged entropy trace and constrained final LLM call to propose_fix.
        self.assertGreaterEqual(len(result.entropy_trace), 2)
        self.assertLess(result.entropy_trace[-1], result.entropy_trace[0])
        self.assertEqual(llm.calls[-1]["allowed_tools"], ("propose_fix",))
        tool_names = [s.tool_name for s in result.steps]
        self.assertIn("search_runbooks", tool_names)
        self.assertEqual(tool_names[-1], "propose_fix")

    def test_free_strategy_respects_max_steps(self) -> None:
        llm = _ScriptedLLM(
            [
                LLMResponse(text="", tool_calls=(ToolCall("get_metrics", {"service": "all"}),))
                for _ in range(5)
            ]
        )
        toolkit = AgentToolkit(runtime=_SimulatedRuntime("api_ro_env"))
        agent = IncidentAgent(llm, toolkit, max_steps=2, strategy="free")
        result = agent.run("Loop test.")
        self.assertEqual(result.stopped_reason, "max_steps")
        self.assertEqual(result.num_steps, 2)
        self.assertIsNone(result.proposal)


if __name__ == "__main__":
    unittest.main()
