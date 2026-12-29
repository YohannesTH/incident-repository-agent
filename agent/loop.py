"""Plain tool-calling loop supporting free tool choice and EIG-guided selection."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from tools.actions import ActionProposal
from tools.toolkit import AgentToolkit

from .eig import EIGSelector, observe_outcome
from .llm import LLMClient, Message

Strategy = Literal["free", "eig"]

SYSTEM_PROMPT = """You are a careful, read-only incident response agent for a Docker Compose app (api, postgres, worker).
Rules:
1. You are READ-ONLY by default. You can inspect logs, metrics, redacted config, and runbooks.
2. Never invent facts or claim a command ran. Base your diagnosis strictly on tool outputs.
3. Once you have sufficient evidence, consult `search_runbooks` if needed and call `propose_fix` ONCE with:
   - an allowlisted `action`
   - valid `target` and `params`
   - concise `root_cause`, evidence-backed `rationale`, and realistic `confidence` (0-1).
4. `propose_fix` does NOT execute anything; a human reviews and approves it."""


@dataclass(frozen=True)
class StepRecord:
    step: int
    tool_name: str
    arguments: dict[str, Any]
    observation: str
    eig_score: float | None = None
    entropy_before: float | None = None
    entropy_after: float | None = None
    top_hypothesis: str | None = None
    top_probability: float | None = None


@dataclass
class AgentRunResult:
    strategy: Strategy
    symptom: str
    steps: list[StepRecord] = field(default_factory=list)
    proposal: ActionProposal | None = None
    final_text: str = ""
    stopped_reason: str = "max_steps"
    entropy_trace: list[float] = field(default_factory=list)

    @property
    def num_steps(self) -> int:
        return len(self.steps)


class IncidentAgent:
    """Runs a bounded diagnostic loop ending with an unexecuted ActionProposal."""

    def __init__(
        self,
        llm: LLMClient,
        toolkit: AgentToolkit,
        *,
        max_steps: int = 10,
        strategy: Strategy = "free",
        eig_confidence_threshold: float = 0.85,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> None:
        if strategy not in ("free", "eig"):
            raise ValueError(f"Unsupported strategy '{strategy}'; expected 'free' or 'eig'")
        self.llm = llm
        self.toolkit = toolkit
        self.max_steps = max(1, int(max_steps))
        self.strategy: Strategy = strategy
        self.eig_confidence_threshold = eig_confidence_threshold
        self.system_prompt = system_prompt

    def run(self, symptom: str) -> AgentRunResult:
        if self.strategy == "eig":
            return self._run_eig(symptom)
        return self._run_free(symptom)

    def _run_free(self, symptom: str) -> AgentRunResult:
        result = AgentRunResult(strategy="free", symptom=symptom)
        messages: list[Message] = [
            Message(
                role="user",
                content=(
                    f"Incident alert:\n{symptom}\n\n"
                    "Investigate using the available read-only tools, find the root cause, "
                    "and call `propose_fix` when ready."
                ),
            )
        ]

        for step_idx in range(1, self.max_steps + 1):
            try:
                response = self.llm.generate(
                    system_prompt=self.system_prompt,
                    messages=messages,
                    tools=self.toolkit.schemas,
                )
            except Exception as exc:
                result.stopped_reason = "llm_error"
                result.final_text = str(exc)
                return result

            if not response.tool_calls:
                result.final_text = response.text
                result.stopped_reason = "llm_finished"
                return result

            messages.append(
                Message(
                    role="assistant",
                    content=response.text,
                    tool_calls=response.tool_calls,
                    raw_model_parts=response.raw_model_parts,
                )
            )

            # Execute tool calls requested in this turn (bounded by remaining step budget).
            for tc in response.tool_calls:
                if result.num_steps >= self.max_steps:
                    break
                output = self.toolkit.dispatch(tc.name, tc.arguments)
                result.steps.append(
                    StepRecord(
                        step=result.num_steps + 1,
                        tool_name=tc.name,
                        arguments=dict(tc.arguments),
                        observation=json.dumps(output, default=str)[:400],
                    )
                )
                messages.append(
                    Message(
                        role="tool",
                        tool_name=tc.name,
                        tool_response=output,
                    )
                )
                if tc.name == "propose_fix" and output.get("accepted"):
                    result.proposal = self.toolkit.proposals[-1]
                    result.final_text = response.text or result.proposal.root_cause
                    result.stopped_reason = "proposed_fix"
                    return result

        result.stopped_reason = "max_steps"
        return result

    def _run_eig(self, symptom: str) -> AgentRunResult:
        result = AgentRunResult(strategy="eig", symptom=symptom)
        selector = EIGSelector()
        result.entropy_trace.append(round(selector.entropy(), 4))

        evidence_log: list[dict[str, Any]] = []
        # Reserve up to 2 steps for runbook lookup + propose_fix when budget allows.
        diag_budget = max(1, self.max_steps - 2) if self.max_steps >= 3 else self.max_steps

        for _ in range(diag_budget):
            top_name, top_prob = selector.top_hypotheses(1)[0]
            if top_prob >= self.eig_confidence_threshold:
                break
            choice = selector.select_next_check()
            if choice is None:
                break
            check, eig_score = choice
            h_before = selector.entropy()
            output = self.toolkit.dispatch(check.tool_name, check.arguments)
            outcome = observe_outcome(check.check_id, output)
            selector.update(check.check_id, outcome)
            h_after = selector.entropy()
            top_name, top_prob = selector.top_hypotheses(1)[0]
            result.entropy_trace.append(round(h_after, 4))

            result.steps.append(
                StepRecord(
                    step=result.num_steps + 1,
                    tool_name=check.tool_name,
                    arguments=dict(check.arguments),
                    observation=outcome,
                    eig_score=round(eig_score, 4),
                    entropy_before=round(h_before, 4),
                    entropy_after=round(h_after, 4),
                    top_hypothesis=top_name,
                    top_probability=round(top_prob, 4),
                )
            )
            evidence_log.append(
                {
                    "check": check.check_id,
                    "tool": check.tool_name,
                    "args": check.arguments,
                    "outcome_signature": outcome,
                    "output_snippet": json.dumps(output, default=str)[:800],
                }
            )

        # Retrieve relevant runbook guidance for the leading hypothesis / observations if step budget allows.
        top_hyps = selector.top_hypotheses(3)
        runbook_hits: dict[str, Any] = {}
        if result.num_steps < self.max_steps - 1:
            query_terms = " ".join(
                [symptom, top_hyps[0][0].replace("_", " "), *(e["outcome_signature"].replace("_", " ") for e in evidence_log[-2:])]
            )
            runbook_hits = self.toolkit.dispatch("search_runbooks", {"query": query_terms, "top_k": 3})
            result.steps.append(
                StepRecord(
                    step=result.num_steps + 1,
                    tool_name="search_runbooks",
                    arguments={"query": query_terms, "top_k": 3},
                    observation=f"{runbook_hits.get('count', 0)} runbook hits",
                    top_hypothesis=top_hyps[0][0],
                    top_probability=round(top_hyps[0][1], 4),
                )
            )

        messages = [
            Message(
                role="user",
                content=(
                    f"Incident alert:\n{symptom}\n\n"
                    f"Checks selected by highest Expected Information Gain:\n"
                    f"{json.dumps(evidence_log, indent=2)}\n\n"
                    f"Top hypotheses (posterior): {json.dumps(top_hyps)}\n\n"
                    f"Matching runbooks:\n{json.dumps(runbook_hits, indent=2)[:2500]}\n\n"
                    "Call `propose_fix` with the single best allowlisted remediation."
                ),
            )
        ]

        try:
            response = self.llm.generate(
                system_prompt=self.system_prompt,
                messages=messages,
                tools=self.toolkit.schemas,
                allowed_tools=("propose_fix",),
            )
        except Exception as exc:
            result.stopped_reason = "llm_error"
            result.final_text = str(exc)
            return result

        for tc in response.tool_calls:
            if tc.name == "propose_fix" and result.num_steps < self.max_steps:
                output = self.toolkit.dispatch(tc.name, tc.arguments)
                result.steps.append(
                    StepRecord(
                        step=result.num_steps + 1,
                        tool_name=tc.name,
                        arguments=dict(tc.arguments),
                        observation=json.dumps(output, default=str)[:400],
                        top_hypothesis=top_hyps[0][0],
                        top_probability=round(top_hyps[0][1], 4),
                    )
                )
                if output.get("accepted"):
                    result.proposal = self.toolkit.proposals[-1]
                    result.final_text = response.text or result.proposal.root_cause
                    result.stopped_reason = "proposed_fix"
                    return result

        result.final_text = response.text
        result.stopped_reason = "max_steps" if result.num_steps >= self.max_steps else "llm_finished"
        return result
