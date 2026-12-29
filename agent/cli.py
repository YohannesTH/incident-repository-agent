"""Interactive CLI for running the incident response agent with human approval."""

from __future__ import annotations

import argparse
import json
import sys

from tools import ActionExecutor, AgentToolkit

from .llm import GeminiClient
from .loop import IncidentAgent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only incident response agent (Gemini).")
    parser.add_argument("symptom", help="Incident symptom description to investigate.")
    parser.add_argument("--strategy", choices=("free", "eig"), default="free")
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--model", default=None, help="Override GEMINI_MODEL (default gemini-2.5-flash).")
    parser.add_argument(
        "--approve",
        action="store_true",
        help="Prompt interactively for human approval before running the proposed fix.",
    )
    args = parser.parse_args(argv)

    llm = GeminiClient(model=args.model)
    toolkit = AgentToolkit()
    agent = IncidentAgent(llm, toolkit, max_steps=args.max_steps, strategy=args.strategy)
    result = agent.run(args.symptom)

    print(f"Strategy: {result.strategy} | Steps: {result.num_steps} | Stopped: {result.stopped_reason}")
    for step in result.steps:
        extra = f" | EIG={step.eig_score}" if step.eig_score is not None else ""
        print(f"  [{step.step}] {step.tool_name}({step.arguments}) -> {step.observation[:120]}{extra}")

    if result.proposal is None:
        print(f"\nNo fix proposed. Final message: {result.final_text}")
        return 1

    print("\nProposed fix (NOT executed):")
    print(json.dumps(result.proposal.to_dict(), indent=2))

    if not args.approve:
        print("\nRe-run with --approve to review and execute this proposal.")
        return 0

    answer = input("\nApprove and execute this allowlisted action? [y/N]: ").strip().lower()
    if answer not in ("y", "yes"):
        print("Execution declined by human operator.")
        return 0

    executor = ActionExecutor()
    outcome = executor.execute(result.proposal, approved_by_human=True)
    print(json.dumps(outcome, indent=2))
    return 0 if outcome["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
