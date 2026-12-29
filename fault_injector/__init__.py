"""Isolated fault injector for the target Docker Compose app.

IMPORTANT: This package must never be imported by `agent/` or `tools/`.
"""

from .catalog import (
    ALL_FAULT_IDS,
    BASELINE_APP_CONFIG,
    BASELINE_ENV,
    FAULT_CATALOG,
    FaultSpec,
    get_fault,
)
from .injector import CommandResult, FaultInjector, HealthStatus

__all__ = [
    "ALL_FAULT_IDS",
    "BASELINE_APP_CONFIG",
    "BASELINE_ENV",
    "FAULT_CATALOG",
    "CommandResult",
    "FaultInjector",
    "FaultSpec",
    "HealthStatus",
    "get_fault",
]
