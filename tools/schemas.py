"""JSON Schema tool declarations compatible with Gemini function calling."""

from __future__ import annotations

from typing import Any

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "get_logs",
        "description": (
            "Read recent structured logs from a target service container (read-only). "
            "Use this to inspect runtime errors, HTTP status codes, DB error types, and worker events."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service": {
                    "type": "string",
                    "enum": ["api", "postgres", "worker"],
                    "description": "Service whose logs to read.",
                },
                "tail": {
                    "type": "integer",
                    "description": "Number of recent log lines to retrieve (1-200, default 50).",
                },
                "level": {
                    "type": "string",
                    "enum": ["DEBUG", "INFO", "WARNING", "ERROR"],
                    "description": "Optional minimum log level filter for structured JSON logs.",
                },
            },
            "required": ["service"],
        },
    },
    {
        "name": "get_metrics",
        "description": (
            "Read live metrics and health summary for api, worker, postgres, or all services (read-only). "
            "Returns Prometheus metrics, HTTP status counts, DB errors, queue counts, and DB health indicators."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service": {
                    "type": "string",
                    "enum": ["all", "api", "postgres", "worker"],
                    "description": "Service scope to scrape (default 'all').",
                },
            },
            "required": [],
        },
    },
    {
        "name": "inspect_config",
        "description": (
            "Inspect live container status, redacted environment variables, Postgres DB flags "
            "(datallowconn, default_transaction_read_only), public table list, and app_config table (read-only). "
            "Secret values such as passwords are always redacted."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service": {
                    "type": "string",
                    "enum": ["all", "api", "postgres", "worker"],
                    "description": "Service scope to inspect (default 'all').",
                },
                "include_db_config": {
                    "type": "boolean",
                    "description": "Whether to query Postgres app_config, tables, and DB flags (default true).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "search_runbooks",
        "description": (
            "Search operational incident runbooks using keyword/BM25 retrieval (RAG) to identify "
            "diagnostic checks and safe allowlisted remediations."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language or error-keyword query (e.g. 'read only transaction', 'worker paused').",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Number of matching runbook sections to return (1-10, default 3).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "propose_fix",
        "description": (
            "Propose ONE safe, allowlisted remediation action with root-cause analysis. "
            "This tool NEVER executes the fix; a human must approve it first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "start_service",
                        "restart_service",
                        "restore_env_default",
                        "set_app_config",
                        "restore_schema_table",
                        "reset_db_read_only",
                        "enable_db_connections",
                        "purge_poison_failed_jobs",
                        "requeue_stuck_jobs",
                    ],
                    "description": "Allowlisted remediation action name.",
                },
                "target": {
                    "type": "string",
                    "enum": ["api", "postgres", "worker"],
                    "description": "Target service for the remediation action.",
                },
                "params": {
                    "type": "object",
                    "description": "Structured parameters required by the chosen action.",
                },
                "root_cause": {
                    "type": "string",
                    "description": "Concise statement of the diagnosed root cause.",
                },
                "rationale": {
                    "type": "string",
                    "description": "Evidence from logs, metrics, config, and runbooks supporting this fix.",
                },
                "confidence": {
                    "type": "number",
                    "description": "Self-reported confidence between 0.0 and 1.0.",
                },
            },
            "required": ["action", "target", "root_cause", "rationale"],
        },
    },
]
