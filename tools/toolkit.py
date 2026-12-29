"""Unified read-only toolkit exposed to the incident response agent."""

from __future__ import annotations

from typing import Any

from .actions import ActionProposal, ActionValidationError, create_proposal
from .rag import RunbookRetriever
from .runtime import DockerComposeRuntime, RuntimeBackend
from .schemas import TOOL_SCHEMAS


class AgentToolkit:
    """Dispatches the 5 agent tools safely. Read-only by default; propose_fix never executes."""

    def __init__(
        self,
        runtime: RuntimeBackend | None = None,
        retriever: RunbookRetriever | None = None,
    ) -> None:
        self.runtime: RuntimeBackend = runtime if runtime is not None else DockerComposeRuntime()
        self.retriever: RunbookRetriever = retriever if retriever is not None else RunbookRetriever()
        self.proposals: list[ActionProposal] = []
        self.call_history: list[dict[str, Any]] = []

    @property
    def schemas(self) -> list[dict[str, Any]]:
        return list(TOOL_SCHEMAS)

    def dispatch(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments or {})
        self.call_history.append({"tool": tool_name, "arguments": args})

        try:
            if tool_name == "get_logs":
                return self.runtime.get_logs(
                    service=str(args["service"]),
                    tail=int(args.get("tail", 50)),
                    level=args.get("level"),
                )
            if tool_name == "get_metrics":
                return self.runtime.get_metrics(service=str(args.get("service", "all")))
            if tool_name == "inspect_config":
                return self.runtime.inspect_config(
                    service=str(args.get("service", "all")),
                    include_db_config=bool(args.get("include_db_config", True)),
                )
            if tool_name == "search_runbooks":
                hits = self.retriever.search(
                    query=str(args.get("query", "")),
                    top_k=int(args.get("top_k", 3)),
                )
                return {"query": args.get("query", ""), "results": hits, "count": len(hits)}
            if tool_name == "propose_fix":
                proposal = create_proposal(
                    action=str(args.get("action", "")),
                    target=str(args.get("target", "")),
                    params=args.get("params") or {},
                    root_cause=str(args.get("root_cause", "")),
                    rationale=str(args.get("rationale", "")),
                    confidence=float(args.get("confidence", 0.5)),
                )
                self.proposals.append(proposal)
                return {
                    "accepted": True,
                    "executed": False,
                    "message": "Proposal recorded and awaiting explicit human approval.",
                    "proposal": proposal.to_dict(),
                }
            return {"error": f"Unknown tool '{tool_name}'"}
        except (KeyError, ValueError, ActionValidationError) as exc:
            return {"error": f"Tool '{tool_name}' rejected input: {exc}"}
