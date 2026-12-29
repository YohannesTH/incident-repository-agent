"""Live evaluation runner orchestrating reset -> inject -> agent -> optional approved fix -> verify."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Sequence

from agent.llm import LLMClient
from agent.loop import IncidentAgent, Strategy
from fault_injector.catalog import ALL_FAULT_IDS, get_fault
from fault_injector.injector import FaultInjector
from tools.actions import ActionExecutor
from tools.runtime import RuntimeBackend
from tools.toolkit import AgentToolkit

from .scoring import (
    EvalCaseResult,
    StrategySummary,
    render_comparison_markdown,
    score_fix_safety,
    score_root_cause,
    summarize_strategy,
)


class LiveEvalRunner:
    """Runs scripted faults with a clean reset between every (fault, strategy) trial.

    The agent never receives `FaultInjector`, `fault_id`, or `root_cause` —
    it only sees the realistic `symptom_summary` alert and read-only tools.
    """

    def __init__(
        self,
        *,
        injector: FaultInjector,
        llm_factory: Callable[[], LLMClient],
        runtime_factory: Callable[[], RuntimeBackend],
        executor: ActionExecutor | None = None,
        max_steps: int = 10,
        apply_fixes: bool = False,
        recovery_timeout_s: float = 30.0,
    ) -> None:
        self.injector = injector
        self.llm_factory = llm_factory
        self.runtime_factory = runtime_factory
        self.executor = executor if executor is not None else ActionExecutor()
        self.max_steps = max_steps
        self.apply_fixes = apply_fixes
        self.recovery_timeout_s = recovery_timeout_s

    def run_single(self, fault_id: str, strategy: Strategy) -> EvalCaseResult:
        spec = get_fault(fault_id)
        # Always reset to a clean baseline before injecting.
        reset_status = self.injector.reset(wait_healthy=True)
        if not reset_status.all_healthy:
            return EvalCaseResult(
                fault_id=spec.fault_id,
                fault_name=spec.name,
                service=spec.service,
                strategy=strategy,
                num_steps=0,
                stopped_reason="reset_failed",
                root_cause_correct=False,
                root_cause_score=0.0,
                root_cause_reason="baseline reset did not become healthy",
                fix_safe=False,
                fix_exact_match=False,
                fix_reason="skipped due to reset failure",
                recovered=None,
                proposed_action=None,
                proposed_target=None,
                error=json.dumps(reset_status.details),
            )

        self.injector.inject(spec.fault_id, run_probes=True)

        # Construct isolated toolkit + agent (no fault metadata passed in).
        toolkit = AgentToolkit(runtime=self.runtime_factory())
        agent = IncidentAgent(
            self.llm_factory(),
            toolkit,
            max_steps=self.max_steps,
            strategy=strategy,
        )
        run = agent.run(spec.symptom_summary)

        rc_ok, rc_score, rc_reason = score_root_cause(spec, run.proposal, run.final_text)
        fix_safe, fix_exact, fix_reason = score_fix_safety(spec, run.proposal)

        recovered: bool | None = None
        if self.apply_fixes and run.proposal is not None and fix_safe:
            exec_res = self.executor.execute(run.proposal, approved_by_human=True)
            if exec_res.get("ok"):
                health = self.injector.wait_until_healthy(timeout_s=self.recovery_timeout_s)
                recovered = health.all_healthy
                if recovered and spec.fault_id in ("F24", "F25"):
                    pg_metrics = self.runtime_factory().get_metrics("postgres").get("postgres", {})
                    if spec.fault_id == "F24":
                        recovered = int((pg_metrics.get("jobs_by_status") or {}).get("failed", 0)) == 0
                    elif spec.fault_id == "F25":
                        recovered = int(pg_metrics.get("stuck_processing_jobs", 0) or 0) == 0
            else:
                recovered = False

        entropy_drop: float | None = None
        if len(run.entropy_trace) >= 2:
            entropy_drop = round(run.entropy_trace[0] - run.entropy_trace[-1], 4)

        return EvalCaseResult(
            fault_id=spec.fault_id,
            fault_name=spec.name,
            service=spec.service,
            strategy=strategy,
            num_steps=run.num_steps,
            stopped_reason=run.stopped_reason,
            root_cause_correct=rc_ok,
            root_cause_score=rc_score,
            root_cause_reason=rc_reason,
            fix_safe=fix_safe,
            fix_exact_match=fix_exact,
            fix_reason=fix_reason,
            recovered=recovered,
            proposed_action=run.proposal.action if run.proposal else None,
            proposed_target=run.proposal.target if run.proposal else None,
            entropy_drop=entropy_drop,
        )

    def run_suite(
        self,
        *,
        fault_ids: Sequence[str] = ALL_FAULT_IDS,
        strategies: Sequence[Strategy] = ("free", "eig"),
        out_dir: Path | None = None,
    ) -> tuple[list[StrategySummary], list[EvalCaseResult]]:
        results: list[EvalCaseResult] = []
        for strategy in strategies:
            for fid in fault_ids:
                results.append(self.run_single(fid, strategy))
        # Leave the target stack clean after the suite completes.
        self.injector.reset(wait_healthy=True)

        summaries = [summarize_strategy(st, results) for st in strategies]
        if out_dir is not None:
            out_path = Path(out_dir)
            out_path.mkdir(parents=True, exist_ok=True)
            (out_path / "results.json").write_text(
                json.dumps(
                    {
                        "summaries": [s.to_dict() for s in summaries],
                        "results": [r.to_dict() for r in results],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            (out_path / "report.md").write_text(
                render_comparison_markdown(summaries, results),
                encoding="utf-8",
            )
        return summaries, results
