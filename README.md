# Incident Response Agent

A small, self-contained incident response system built around a Docker Compose app (`api`, `postgres`, `worker`), an isolated 25-fault injector, five read-only/proposal tools (including local BM25 runbook RAG), a plain Python tool-calling loop backed by Gemini, and an evaluation harness comparing **free tool choice** against **highest Expected Information Gain (EIG)**.

## Design Rules

- **Read-only by default:** Diagnostic tools never mutate state. `propose_fix` validates and records a proposal with `approved=False` and never executes it.
- **Allowlisted human-approved remediation:** Only 9 structured, parameterized actions in `ALLOWED_ACTIONS` can be proposed. `ActionExecutor.execute()` raises `PermissionError` unless `approved_by_human=True` and logs every attempt in `audit_log`.
- **Strict isolation:** `agent/` and `tools/` never import or reference `fault_injector/` (enforced by AST + substring tests). During evaluation, the agent only sees the alert `symptom_summary` and live read-only observations.
- **Secret redaction:** `inspect_config` masks secret-looking env vars (e.g., `POSTGRES_PASSWORD`, `GEMINI_API_KEY`) as `<redacted>`.
- **No fabricated results:** Real failures observed during development are logged in [FAILURES.md](FAILURES.md). Live Docker/Gemini eval results are generated only when you run `evals.cli` in your environment.

## Architecture

```text
  [fault_injector/]  --inject/reset-->  [app/ Docker Compose: api, postgres, worker]
   (isolated from                             ^                 ^
    agent & tools)                            | read-only       | approved only
                                              |                 | (human gate)
                                          [tools/]         [ActionExecutor]
                                   get_logs, get_metrics,       ^
                                   inspect_config,              |
                                   search_runbooks (BM25)       | proposal
                                              ^                 |
                                              +--- [agent/] ----+
                                              plain loop + GeminiClient
                                              (strategy: free | eig)
```

## Layout

| Path | Stage | Purpose |
|---|---|---|
| `app/` | 1 | Docker Compose target app (`api` FastAPI + `psycopg` pool, `postgres:16-alpine`, `worker` polling loop + Prometheus metrics server, `init.sql`, `.env.example`). |
| `fault_injector/` | 2 | Isolated catalog of 25 deterministic, resettable faults (`F01`–`F25`) and Compose/`psql`/HTTP execution engine + CLI. |
| `runbooks/` | 3 | Five operational markdown runbooks indexed by the local BM25 RAG retriever. |
| `tools/` | 3 | Gemini-compatible tool schemas, BM25 `RunbookRetriever`, read-only `DockerComposeRuntime`, `ALLOWED_ACTIONS` validator + `ActionExecutor`, and `AgentToolkit`. |
| `agent/` | 4 | Stdlib REST `GeminiClient`, Shannon-entropy `EIGSelector` over generic runbook-derived hypotheses, plain `IncidentAgent` loop (`free` / `eig`), and interactive CLI. |
| `evals/` | 5 | Root-cause / fix-safety / recovery scorer, `LiveEvalRunner` (resets before every trial), side-by-side Markdown/JSON report generator, and CLI. |
| `tests/` | 1–5 | Unit tests covering all five stages, including static isolation checks. |
| `FAILURES.md` | All | Log of real bugs and sandbox/environment issues encountered. |

## Requirements

- Python `3.11+` (core `agent/`, `tools/`, `fault_injector/`, and `evals/` use only the Python standard library).
- Docker and Docker Compose (`docker-compose` or `docker compose`).
- A Google Gemini API key (`GEMINI_API_KEY`) for live agent and eval runs.
- Optional: `pytest` (or use `python3.11 -m unittest`).

Note: In this macOS environment, `/usr/local/bin/docker-compose` (v5.8.1) is available standalone; replace `docker-compose` with `docker compose` if the Compose CLI plugin is wired on your machine.

## Quickstart

### 1. Start the target app

```bash
cp app/.env.example app/.env   # optional
docker-compose -f app/docker-compose.yml up -d --build
```

Localhost-only ports:
- API: `http://127.0.0.1:8000` (`/health`, `/ready`, `/metrics`, `/items`, `/jobs`)
- Worker: `http://127.0.0.1:8001` (`/health`, `/metrics`)
- Postgres: `127.0.0.1:5433` (mapped to container port `5432`)

### 2. Inject and reset faults (manual)

```bash
python3.11 -m fault_injector.cli list
python3.11 -m fault_injector.cli inject F02
python3.11 -m fault_injector.cli health
python3.11 -m fault_injector.cli reset
```

### 3. Run the incident response agent

```bash
export GEMINI_API_KEY="your-key-here"
# Optional: override default model (gemini-2.5-flash)
# export GEMINI_MODEL="gemini-2.5-flash"

# Read-only diagnosis (prints trace and unexecuted proposal)
python3.11 -m agent.cli \
  "GET requests succeed, but POST /items and POST /jobs return 503." \
  --strategy free

# EIG-guided check selection + interactive human-approval prompt
python3.11 -m agent.cli \
  "Jobs remain pending even though the worker container is running." \
  --strategy eig \
  --approve
```

With `--approve`, the CLI prints the proposal and executes it only if you enter `y` or `yes`.

### 4. Run the 25-fault evaluation suite

```bash
export GEMINI_API_KEY="your-key-here"

# Safe mode (no fixes executed; recovery reported as N/A)
python3.11 -m evals.cli --strategies free eig --out-dir evals/results

# Full recovery evaluation (explicitly approves allowlisted proposals during eval)
python3.11 -m evals.cli --strategies free eig --apply-fixes --out-dir evals/results

# Subset smoke run
python3.11 -m evals.cli --faults F02,F11,F12,F19 --strategies free eig --apply-fixes
```

Between every `(fault, strategy)` trial, `LiveEvalRunner` resets the Compose stack to a healthy baseline, injects the next fault with traffic probes, runs an isolated `IncidentAgent`, and writes `evals/results/results.json` and `evals/results/report.md`.

## Tools & Allowlisted Actions

**Agent tools (`tools/schemas.py`):**
1. `get_logs(service, tail=50, level=None)`
2. `get_metrics(service="all")`
3. `inspect_config(service="all", include_db_config=True)`
4. `search_runbooks(query, top_k=3)` (local BM25 RAG over `runbooks/*.md`)
5. `propose_fix(action, target, params, root_cause, rationale, confidence)`

**Allowlisted remediation actions (`tools/actions.py`):**
- `start_service`, `restart_service` (`api` | `postgres` | `worker`)
- `restore_env_default` (`api` | `worker`, allowlisted `keys` only)
- `set_app_config` (`postgres`, allowlisted keys & validated value ranges)
- `restore_schema_table` (`postgres`, `items` | `jobs`)
- `reset_db_read_only` (`postgres`)
- `enable_db_connections` (`postgres`)
- `purge_poison_failed_jobs` (`postgres`, deletes only `status = 'failed'`)
- `requeue_stuck_jobs` (`postgres`, `older_than_minutes` in `1..1440`)

Raw SQL, arbitrary shell commands, non-allowlisted env keys, container deletion, and self-approval are rejected.

## Free Tool Choice vs. EIG

Both strategies run the same `IncidentAgent`, `LLMClient`, `AgentToolkit`, and `max_steps` budget:
- **`free`:** The LLM chooses which tool call to issue at every step.
- **`eig`:** `EIGSelector` maintains a smoothed Bayesian posterior over 25 generic failure hypotheses grounded in the runbooks and selects the unrun read-only check maximizing Shannon-entropy reduction (Expected Information Gain) until confidence crosses `eig_confidence_threshold` (default `0.85`). It then calls `search_runbooks` and invokes Gemini once with `allowed_tools=("propose_fix",)`.

## Tests & Current Verification Status

Run unit tests (with `pytest` if installed, or stdlib `unittest`):

```bash
python3.11 -m unittest discover -s tests -v
```

What **has** been verified in this workspace (Python 3.11.15):
- `docker-compose -f app/docker-compose.yml config --quiet` passed.
- Full unit test suite passed outside the sandbox: **51/51 tests** (`python3.11 -m unittest discover -s tests -v`), including the live loopback HTTP test for the worker metrics server (`test_metrics_server_serves_health_and_prometheus`).
- Real bugs caught and fixed along the way are recorded in [FAILURES.md](FAILURES.md).

What has **not** yet been run in this environment:
- Live `docker-compose up --build` and live fault injection/reset cycles (Docker daemon was not running at `unix:///Users/test/.docker/run/docker.sock` during verification).
- Live Gemini API calls and the live 25-fault `free` vs. `eig` benchmark (requires your `GEMINI_API_KEY`, network access, and Docker).
