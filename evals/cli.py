"""CLI to run the 25-fault evaluation suite comparing free vs. EIG tool choice."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from agent.llm import GeminiClient
from fault_injector.catalog import ALL_FAULT_IDS
from fault_injector.injector import FaultInjector
from tools.runtime import DockerComposeRuntime

from .runner import LiveEvalRunner
from .scoring import render_comparison_markdown


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate incident response agent across scripted faults.")
    parser.add_argument(
        "--faults",
        default=",".join(ALL_FAULT_IDS),
        help="Comma-separated fault IDs (default: all F01..F25).",
    )
    parser.add_argument(
        "--strategies",
        nargs="+",
        choices=("free", "eig"),
        default=["free", "eig"],
        help="Strategies to compare (default: free eig).",
    )
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--model", default=None, help="Override GEMINI_MODEL.")
    parser.add_argument(
        "--apply-fixes",
        action="store_true",
        help="Explicitly approve allowlisted proposed fixes during eval to measure live app recovery.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("evals/results"),
        help="Directory for results.json and report.md.",
    )
    args = parser.parse_args(argv)

    fault_ids = [f.strip().upper() for f in args.faults.split(",") if f.strip()]
    runner = LiveEvalRunner(
        injector=FaultInjector(),
        llm_factory=lambda: GeminiClient(model=args.model),
        runtime_factory=DockerComposeRuntime,
        max_steps=args.max_steps,
        apply_fixes=args.apply_fixes,
    )
    summaries, results = runner.run_suite(
        fault_ids=fault_ids,
        strategies=args.strategies,
        out_dir=args.out_dir,
    )
    print(render_comparison_markdown(summaries, results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
