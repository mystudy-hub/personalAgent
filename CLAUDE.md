# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

@AGENTS.md

`AGENTS.md` (imported above) holds the mini-trellis memory rules that Codex reads too. By default Claude Code stops loading `AGENTS.md` on its own once a `CLAUDE.md` exists, so keep the import. mini-trellis is wired for Codex only (`.codex/`, `.agents/skills/`). If `/mini-trellis:remember` is not available in a session, follow `.agents/skills/mini-trellis-remember/SKILL.md` directly; it ends by running `.trellis/scripts/add_session.py`.

## Project

Personal Agent (PA) is a local-first, single-user multi-CLI agent workbench for Windows 11: a chat front door, a task manager that survives restarts, role-based workers (Research, Coding, Review) decoupled from underlying CLI engines through a unified CLI Adapter Layer and Agent Router (Codex CLI validated in M0; Claude Code, Pi, DSH, and Qoder CLI planned behind the same 6.6 isolation gate), human approval, and delivery of an approved change as a new local Git branch.

`docs/01-项目建设规划书.md` (the plan, in Chinese) is the V1.0 contract and the only design document. Read the relevant part before changing behaviour:

- 4.1 and 4.2: the task state transition table and the data model (task, node, attempt, artifact, operation, approval, event).
- 6.4 and 6.6: the approval and delivery flow, the trust boundary, and a dated log of isolation tests.
- 第十章: milestones M0–M5, with an "实现" subsection per finished milestone describing what the code does today. Work items are the `PAT-n` ids listed there (Linear).
- 15.1: the acceptance scenario, repairing a CSV importer that turns a blank line into an extra record.

As of V1.1 (M0–M5 + general local repo support) the service runs the full task lifecycle, host-side Git snapshot/candidate/atomic local branch delivery, approval and delivery endpoints (`/approvals`, `/tasks/{id}/approval`, `/tasks/{id}/approvals/{approval_id}`), SSE event streaming with `Last-Event-ID` reconnect (`/tasks/{id}/events/stream`), read-only GitHub repository metadata (`/projects/{id}/github/metadata`), unified SQLite v9 Memory Gateway (`/api/memory/*`, `core/memory_gateway.py`) and per-project execution configs + read-only Git structure inspection (`/projects/{id}/config`, `/projects/{id}/structure`, `core/project_inspector.py`), general multi-file `repo_change` execution with custom isolated test commands (`core/repo_execution.py`, `core/wsl_repo_worker.py`), multi-CLI adapter/router stack (`core/cli_adapter.py`, `core/acp_client.py`, `core/model_proxy.py`, `core/agent_router.py`, `core/codex_adapter.py`, `core/claude_adapter.py`), the built React + TypeScript 3-page workbench (`frontend/`, served same-origin from `frontend/dist`), online SQLite backup/restore (`scripts/backup_restore.py`), automated M5 acceptance & performance runner (`scripts/run_m5_acceptance.py`), deployment guide (`docs/12-部署与运维手册.md`), and acceptance report (`docs/11-V1.0验收报告.md`). Dedicated WSL2 distro `pa-worker` passes M3a real Codex approve/reject e2e, dual-engine `probe()`, live isolated tool-free Claude Code cross-engine review (`scripts/verify_m3b_cross_review.py`), and general multi-directory isolated test execution.

## Commands

Run everything from the repository root with the project virtualenv (Python 3.11+; the venv here is 3.14). Runtime dependencies are `fastapi`, `httpx`, `pydantic` and `uvicorn`; tests use the standard library `unittest`. No linter, formatter, type checker or CI is configured.

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt

# whole suite (about 13 s at M2, most of it in test_api_lifecycle)
.venv/Scripts/python.exe -B -m unittest discover -s tests -v
# one module, one test, or tests matching a name
.venv/Scripts/python.exe -B -m unittest tests.test_task_manager
.venv/Scripts/python.exe -B -m unittest tests.test_task_manager.TaskManagerTests.test_v1_migration_preserves_task_and_creation_event
.venv/Scripts/python.exe -B -m unittest discover -s tests -k test_v1_migration

# run the service on http://127.0.0.1:8000
TOKEN=$(python -c "import secrets; print(secrets.token_hex(16))")
PA_SESSION_TOKEN=$TOKEN .venv/Scripts/python.exe -B -m core.api
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/health
```

PowerShell forms of the same commands are in 第十章 of the plan.

- Tests fail when started from another directory: they import `core` from the current directory and create their scratch directories there.
- `tests/test_task_manager.py` drives `TaskManager` in process with an injected clock, so lease expiry needs no sleeping. `tests/test_api_lifecycle.py` is black box: it starts the real service as a subprocess on a free port, kills and restarts it, and stands in a fake Responses API for Chat and Main.
- All configuration is `PA_*` environment variables read in `create_app()` (`core/api.py`) and `ResponsesModel.from_environment()` (`core/model_adapter.py`). `PA_SESSION_TOKEN` is required. Set the port with `PA_PORT`, not a uvicorn flag, because the Host and Origin allow-list is built from it. `PA_DB_PATH` defaults to `data/database/pa.sqlite3` (git-ignored).
- Without `PA_MODEL_BASE_URL` and `PA_MODEL_NAME`, `/chat` returns 503 and a task submitted with `model_plan: true` ends up `BLOCKED`.
- Call the API as `http://127.0.0.1:<port>`. A `localhost` Host header is rejected with 403.

### M0 scripts and the CSV sample

- `python -B scripts/init_csv_fixture.py <new-dir>` runs on Windows and creates the standalone sample repository used by the acceptance scenario. The destination must not exist yet.
- `tests/fixtures/csv_import/` is that sample's template and is broken on purpose: its baseline must fail exactly one of four tests (`test_skips_empty_line_between_records`). Do not fix `csv_import.py` there. Do not rename `test_csv_import.py.fixture`; the suffix keeps this repository's test discovery from collecting it. Keep its LF line endings (pinned by the directory's own `.gitattributes`), since the empty line in `records.csv` is the test case.
- `scripts/verify_m0.py`, `scripts/check_m0_worker_cleanup.py` and `scripts/check_wsl_command_sandbox.py` run inside the WSL2 Ubuntu distro, not on Windows. They call `/usr/local/bin/codex`, `bwrap`, `setpriv` and `unshare`, and work under `/var/tmp`. Invocations and expected results are in 6.6 and 15.1 of the plan. The first two make real model API calls through the WSL Codex configuration and need `python3.11`. The sandbox check uses synthetic fixtures and no credentials.

## Architecture

One process (`python -m core.api`) hosts the HTTP API and the worker loops, and SQLite is the only store (schema `PRAGMA user_version = 7`). Key modules under `core/`:

| Module | Role |
|---|---|
| `api.py` | `create_app()` factory: environment config, auth middleware, task/approval/GitHub metadata endpoints, lifespan worker startup |
| `task_manager.py` | `TaskManager`: the single-writer state machine, SQLite migrations (v1–v7), `delivery_approvals`, and two-phase `deliver_next()` recovery |
| `worker_runtime.py` | asyncio worker loops: claim, independent monotonic-clock lease renewal, Main planning, real CSV Research/Coding/Review, and delivery dispatch |
| `orchestrator.py` | Builds the fixed Research → Coding → Review plan from validated template parameters |
| `worker_protocol.py` | Typed role results, the evidence check, and the M2 simulated roles |
| `model_adapter.py` | Small streaming client for an OpenAI-style Responses API, shared by Chat, Main, Research, and Review |
| `cli_adapter.py` | Minimal `CLIAdapter` protocol and `AdapterCapabilities` shared by M3a Codex and M3b engines |
| `codex_adapter.py` | Host client for the framed CSV stdio protocol, deployment `probe()`, control-pipe cancellation, and usage extraction |
| `git_snapshot.py` / `git_candidate.py` / `git_delivery.py` | Host-side pinned Git blob export, isolated bare candidate store, and atomic `update-ref` local branch delivery |
| `csv_coding.py` / `csv_regression.py` / `csv_scope.py` | Fixed CSV candidate generation and isolated WSL2 baseline/candidate regression evidence collection |
| `wsl_codex_worker.py` / `wsl_supervisor.py` / `wsl_artifacts.py` / `wsl_csv_tests.py` | Linux-side zipapp worker (`scripts/build_m3_worker.py`), `unshare` PID supervisor, `dir_fd` output verification, and `bwrap` test runner |
| `github_metadata.py` | Read-only GitHub API metadata client for administrator-registered repositories |

`TaskManager` is synchronous. The worker loops call it through `asyncio.to_thread`, and the endpoints are plain `def` handlers.

### How a task moves

`POST /chat` in `task` mode and `POST /chat/drafts` only return an editable draft. Nothing is stored until the client posts it to `POST /tasks`, which inserts a `CREATED` row. Submission is idempotent on `(project_id, submission_key)`; reusing a key with different content is a 409.

Worker loops poll `TaskManager.claim()`, which takes the oldest `CREATED` or `READY` task and opens an attempt with a lease. What runs depends on how the task was submitted:

- No plan: two simulated steps, then `SUCCEEDED`. This is the M1 path the lifecycle tests use.
- `plan_parameters`: the plan is built at submission and its nodes run in order (`research`, `coding`, `review`), ending in `WAITING_APPROVAL`, which nothing consumes yet.
- `model_plan: true`: the task stays in `PLANNING` while Main asks the model for template parameters. It gets at most two calls, each reserved in the database before it is sent. A second invalid answer blocks the task.

`checkpoint` is the index of the next node. A Review verdict of `revise` sets it back to the Coding node and counts a round; at `PA_REVIEW_LIMIT` rounds the task becomes `BLOCKED`.

### Invariants the tests rely on

- **Single writer.** Every state change goes through a `TaskManager` method, inside one `BEGIN IMMEDIATE` transaction that updates the task and its attempt and appends the event. Change task rows only through `_transition()`: it bumps `version` and writes the event, and tests assert that event versions are contiguous. Reads use a separate read-only connection.
- **Leases fence stale workers.** `advance()` renews the lease and is also where a worker learns it must stop. A result is accepted only from the task's `active_attempt_id` while its lease is unexpired (`_live_task`). There is no startup recovery routine. The next `claim()` closes expired attempts and re-queues their tasks at the last checkpoint, which is how a killed service resumes.
- **Pause and cancel are requests.** On a running task they are stored in `pending_action` and take effect at the worker's next `advance()`: cancel at the next heartbeat, pause when the current step ends. Terminal states win over late requests.
- **Model output is data.** It is only ever parsed into pydantic models with `extra="forbid"` and `Literal` fields (`PlanParameters`, `ModelDraft`, `RESULT_TYPES`), so a model can fill template parameters but cannot add nodes, files or tools. `evidence_problem()` downgrades a Review `pass` to `revise` when the candidate's digest or test evidence does not hold up.
- **Migrations are a ladder.** `TaskManager.migrate()` steps `PRAGMA user_version` from 0 to the current version. Add a new step instead of editing an old one; a test upgrades a version 1 database.
- **Loopback only.** The service binds 127.0.0.1, requires the session token on every request, validates `Host` and `Origin`, and serves no OpenAPI or docs routes.

## Decisions in the plan that later code must follow

These are settled in the plan but not yet implemented in `core/` (M3 onward). `scripts/verify_m0.py` is the working prototype of this pipeline on throwaway repositories.

- CLI workers (Codex, Claude Code, Pi, DSH, Qoder) and every project test command are untrusted. They run inside an outer OS isolation boundary on a per-attempt copy of the source with a minimal isolated config root, and the Git metadata stays with the service. When a controlled model proxy is used, it must pass a paired gate (reachable by the CLI main process, unreachable by project/test subprocesses, scoped per project/attempt/model quota). Lease renewal stays driven by the runtime's monotonic clock rather than CLI output events. WSL2 with Codex is the M3a baseline; a second gated CLI unlocks fallback and cross-engine review in M3b (see 6.6, 7.2, and 第十章).
- Evidence comes from the runtime, not from the model. The runtime builds the candidate commit and diff and runs the registered test command on both the baseline and the candidate.
- Delivery creates a new local branch in the user's repository, guarded by "the ref must not exist", then reads the ref back and records a receipt. The working tree, index and current branch are never modified. Push is a separate approval.
- An approval binds the target repository and branch, the baseline commit, the candidate commit and the diff digest. It expires and is consumed once.

## Keeping the documents current

When code changes behaviour that the plan describes, update the matching section of the plan in the same change, in Chinese. That usually means the milestone's "实现" subsection in 第十章, and the dated log in 6.6 for isolation or sandbox results. Update the Commands and Architecture sections of this file when they stop being true.
