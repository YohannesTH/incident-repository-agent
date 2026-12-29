"""Read-only diagnostic tools, runbook RAG, and allowlisted action runner.

IMPORTANT: This package is strictly isolated from any test/injection harness.
"""

from .actions import (
    ALLOWED_ACTIONS,
    SAFE_APP_CONFIG_KEYS,
    SAFE_ENV_KEYS,
    ActionAuditEntry,
    ActionExecutor,
    ActionProposal,
    ActionValidationError,
    validate_proposal,
)
from .rag import RunbookChunk, RunbookRetriever
from .runtime import DockerComposeRuntime, RuntimeBackend, parse_prometheus_text
from .schemas import TOOL_SCHEMAS
from .toolkit import AgentToolkit

__all__ = [
    "ALLOWED_ACTIONS",
    "SAFE_APP_CONFIG_KEYS",
    "SAFE_ENV_KEYS",
    "TOOL_SCHEMAS",
    "ActionAuditEntry",
    "ActionExecutor",
    "ActionProposal",
    "ActionValidationError",
    "AgentToolkit",
    "DockerComposeRuntime",
    "RunbookChunk",
    "RunbookRetriever",
    "RuntimeBackend",
    "parse_prometheus_text",
    "validate_proposal",
]
