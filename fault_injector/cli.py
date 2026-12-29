"""Command-line interface for the isolated fault injector."""

from __future__ import annotations

import argparse
import json
import sys

from .catalog import FAULT_CATALOG
from .injector import FaultInjector


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fault injector for the target Docker Compose app.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List all 25 scripted faults.")

    inject_p = sub.add_parser("inject", help="Inject a specific fault by ID (e.g. F01).")
    inject_p.add_argument("fault_id")
    inject_p.add_argument("--no-probes", action="store_true", help="Skip post-injection traffic probes.")

    sub.add_parser("reset", help="Reset the target app back to its clean healthy baseline.")
    sub.add_parser("health", help="Check current health of API, worker, and Postgres.")

    args = parser.parse_args(argv)
    injector = FaultInjector()

    if args.command == "list":
        for f in FAULT_CATALOG:
            print(f"{f.fault_id}  [{f.service:<8}]  ({f.category:<13})  {f.name}")
        return 0

    if args.command == "inject":
        result = injector.inject(args.fault_id, run_probes=not args.no_probes)
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "reset":
        status = injector.reset(wait_healthy=True)
        print(json.dumps({"all_healthy": status.all_healthy, **status.details}, indent=2))
        return 0 if status.all_healthy else 1

    if args.command == "health":
        status = injector.check_health()
        print(json.dumps({"all_healthy": status.all_healthy, **status.details}, indent=2))
        return 0 if status.all_healthy else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
