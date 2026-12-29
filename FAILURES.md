# Failures Log

Real bugs, environment issues, and agent/eval failures encountered during development and evaluation.
Entries are added only when actually observed — never fabricated.

## Format

- **Date / Stage:**
- **Symptom:**
- **Root cause:**
- **Fix / Status:**

## Entries

- **Date / Stage:** 2026-12-29 / Stage 1 (`tests/test_stage1_app.py`)
- **Symptom:** `test_metrics_server_serves_health_and_prometheus` failed first with `HTTP Error 400: Bad Request` (via `urllib.request.urlopen`) and then with `PermissionError: [Errno 1] Operation not permitted` on `sock.connect` (via `http.client.HTTPConnection`).
- **Root cause:** The execution sandbox sets `HTTP_PROXY` and blocks outbound TCP `connect()` calls including loopback `127.0.0.1` inside sandboxed commands.
- **Fix / Status:** Kept `http.client.HTTPConnection` so the test ignores proxy env vars in normal environments, and added a pure in-process `test_metrics_render_prometheus` test. Re-ran full suite outside the sandbox: `51/51` passed (including live loopback HTTP check).

- **Date / Stage:** 2026-12-29 / Stage 1 live smoke test
- **Symptom:** `docker info --format '{{.ServerVersion}}'` failed with `Cannot connect to the Docker daemon at unix:///Users/test/.docker/run/docker.sock. Is the docker daemon running?`
- **Root cause:** Docker Desktop / Docker daemon is not currently running on this machine.
- **Fix / Status:** Blocked until Docker Desktop is started. Live `docker-compose up --build` and fault injection/reset checks have not run yet.

- **Date / Stage:** 2026-12-29 / Stage 3 (`tests/test_stage3_tools.py`)
- **Symptom:** `test_tools_never_reference_fault_injector` failed on `tools/__init__.py`.
- **Root cause:** The docstring in `tools/__init__.py` literally contained the substring `fault_injector` ("never imports or references `fault_injector`"), tripping the strict substring isolation assertion.
- **Fix / Status:** Reworded the docstring in `tools/__init__.py` to avoid referencing the module name while keeping the strict AST + substring test. Re-ran `tests.test_stage3_tools`: 11/11 passed.

- **Date / Stage:** 2026-12-29 / Stage 5 (`tests/test_stage5_evals.py`)
- **Symptom:** `test_every_fault_has_a_root_cause_rule_matching_its_ground_truth` failed on `F03` (`missing concept(s): ['job_queue_disabled']`).
- **Root cause:** The `F03` rule in `evals/scoring.py` checked for `job_queue_disabled` / `job queue` instead of the actual env var name `job_queue_enabled` used in the ground truth and `inspect_config` output.
- **Fix / Status:** Added `job_queue_enabled` to the `F03` token group in `evals/scoring.py`. Re-ran `tests.test_stage5_evals`: 7/7 passed.

