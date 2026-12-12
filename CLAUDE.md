# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

@AGENTS.md

`AGENTS.md` (imported above) holds the shared mini-trellis memory rules. By default Claude Code stops loading `AGENTS.md` on its own once a `CLAUDE.md` exists, so keep the import. Project-local mini-trellis 0.4.2 is installed for **Codex, Claude Code, Pi, and Google Antigravity (`agy`)**: `.codex/` and the original `.agents/skills/` were preserved; Claude uses `.claude/settings.json`, `.claude/hooks/`, `.claude/commands/mini-trellis/`, and `.claude/skills/`; Pi uses `.pi/extensions/mini-trellis/index.ts`, `.pi/prompts/`, `.pi/settings.json`, and the shared `.agents/skills/`; Antigravity (`agy`) uses `.agents/hooks.json`, `.agents/hooks/mini-trellis/session-start.py`, and the shared `.agents/skills/`. This is developer-host memory wiring, not additional PA task Worker engines.

Use `/mini-trellis:remember` in a fresh Claude session, `/mini-trellis-remember` in Pi (after `/reload` or a fresh launch) or Antigravity (`agy`, after confirming `/hooks`), and `$mini-trellis-remember` in Codex. All four write to the existing `.trellis/workspace/keda/` journal through the shared recorder. The 2026-12-07 installer and synthetic hook checks passed; real Claude/Pi/Antigravity session loading still needs host startup confirmation. Installation, verification boundaries, and the official repository are documented in `.trellis/spec/guides/mini-memory.md`. If the host command is unavailable, follow `.agents/skills/mini-trellis-remember/SKILL.md` directly; it ends by running `.trellis/scripts/add_session.py`.

## Project

Personal Agent (PA) is a local-first, single-user multi-CLI agent workbench for Windows 11: a chat front door, a task manager that survives restarts, role-based workers (Research, Coding, Review) decoupled from underlying CLI engines through a unified CLI Adapter Layer and Agent Router, human approval, and delivery of an approved change as a new local Git branch. Codex delivery and Claude Code tool-free review have historical dedicated WSL2 validation. Pi and agy WSL2 Review adapters and opt-in read-only tool review are implemented but still need live CLI/model acceptance. Native Windows `win-codex`, `win-claude-code`, `win-pi`, and ACP-based `win-agy` adapters default on Windows to **Windows Trusted Direct mode** (`PA_WIN_TRUSTED_DIRECT=1` by default on Windows, `0` on non-Windows; non-sandboxed personal-workstation mode: auto-discovers installed CLIs and reuses host logins, defaults project regression to `windows` when no WSL worker is configured, runs full-tool Coding and arbitrary local test commands in isolated temporary copies under Windows Job Object supervision with host approval and new-branch delivery, clearly badged in API and UI) and support switching back to the AppContainer isolated mode via `PA_WIN_TRUSTED_DIRECT=0` (proposal/file-tool Coding, evidence-only Review, CPython AppContainer regression). Live credentialed model E2E acceptance for native Windows modes still needs execution; DSH and Qoder remain outside the enabled production route.

The current status is owned by the opening **当前项目状态** section of `docs/01-项目建设规划书.md`. Snapshot on 2026-12-09: `main` at `02af66f` plus uncommitted frontend workbench improvements and Windows Trusted Direct default-on mode (`PA_WIN_TRUSTED_DIRECT=1` default on Windows; `0` to switch back to AppContainer/WSL isolated mode); schema target v18. Do not conflate Trusted Direct mode with §6.6 isolated sandbox guarantees, and do not describe live production model flows as accepted until live credentialed acceptance is run.

`docs/01-项目建设规划书.md` (the plan, in Chinese) contains the architecture contracts, milestones and acceptance records. Read the relevant part before changing behaviour:

- 4.1 and 4.2: the task state transition table and the data model (task, node, attempt, artifact, operation, approval, event).
- 6.4 and 6.6: the approval and delivery flow, the trust boundary, and a dated log of isolation tests.
- 第十章: milestones M0–M5, with an "实现" subsection per finished milestone describing what the code does today. Work items are the `PAT-n` ids listed there (Linear).
- 15.1: the acceptance scenario, repairing a CSV importer that turns a blank line into an extra record.

The V2.0 local WSL2 implementation supports editable DAGs, parallel Research and disjoint Coding, host-side candidate integration, cross-engine review, human approval and local Git branch delivery. It includes scoped MCP tools, dynamic local worker registration, fair project scheduling, bounded observation and resumable task and project SSE. The React workbench includes project settings, DPAPI-protected Chat model configuration, model discovery and per-message selection. See the plan's V2.0 section and `docs/12-部署与运维手册.md` for deployment.

## Commands

Run everything from the repository root with the project virtualenv (Python 3.11+; the venv here is 3.14; Node 24 for the frontend). Runtime dependencies are `fastapi`, `httpx`, `pydantic` and `uvicorn`; tests use the standard library `unittest`. CI (`.github/workflows/verify.yml`) runs Ruff's undefined-name checks, the frontend TypeScript check and build, and the unittest suite on Windows.

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt

# lint (matches CI; Ruff is not included in requirements.txt)
.venv/Scripts/python.exe -m pip install ruff==0.14.14
.venv/Scripts/python.exe -m ruff check --select F821,F822,F823 core scripts tests

# whole suite, including subprocess lifecycle tests
.venv/Scripts/python.exe -B -m unittest discover -s tests -v
# one module, one test, or tests matching a name
.venv/Scripts/python.exe -B -m unittest tests.test_task_manager
.venv/Scripts/python.exe -B -m unittest tests.test_task_manager.TaskManagerTests.test_v1_migration_preserves_task_and_creation_event
.venv/Scripts/python.exe -B -m unittest discover -s tests -k test_v1_migration

# 5-scenario Harness/Loop/Graph regression eval suite
.venv/Scripts/python.exe -B scripts/run_agent_eval.py

# frontend workbench (React 19 + TypeScript + Vite)
npm ci --prefix frontend
npm run build --prefix frontend   # tsc --noEmit && vite build -> frontend/dist (served by core.api)
npm run dev --prefix frontend     # http://127.0.0.1:5173, proxies API paths to 127.0.0.1:8000

# build the Linux WSL2 worker zipapp (no config or credentials bundled)
.venv/Scripts/python.exe -B scripts/build_m3_worker.py worker.pyz

# run the service on http://127.0.0.1:8000 (PA_SESSION_TOKEN is optional; omit for tokenless loopback workbench)
.venv/Scripts/python.exe -B -m core.api
curl http://127.0.0.1:8000/health
```

PowerShell forms of the same commands are in 第十章 of the plan and `docs/12-部署与运维手册.md`.

- Run from the repository root so Python can import `core`. Lifecycle tests use the system temporary directory, isolated loopback ports and a synthetic Responses service.
- `tests/test_task_manager.py` uses an injected clock for lease tests. `tests/test_api_lifecycle.py` exercises the actual HTTP service and process restarts.
- `PA_SESSION_TOKEN` is optional: omitting it disables session-token auth for local loopback workbench use (Host/Origin checks still apply); setting `PA_SESSION_TOKEN` enables Bearer auth and the workbench token login screen. Optional `PA_MCP_TOKEN` (must differ from `PA_SESSION_TOKEN` when both are set) enables the scoped stdio MCP bridge (`core/mcp_server.py`). Set the port through `PA_PORT` because it also determines the permitted `Host` and `Origin`. `PA_DB_PATH` defaults to `data/database/pa.sqlite3` (online backup/restore via `scripts/backup_restore.py`).
- Chat can use the saved workbench settings or the startup `PA_MODEL_BASE_URL` and `PA_MODEL_NAME`. Background Main planning uses the startup model configuration.
- Call the API as `http://127.0.0.1:<port>`. A `localhost` Host header is rejected with 403.

### M0 scripts and the CSV sample

- `python -B scripts/init_csv_fixture.py <new-dir>` runs on Windows and creates the standalone sample repository used by the acceptance scenario. The destination must not exist yet.
- `tests/fixtures/csv_import/` is that sample's template and is broken on purpose: its baseline must fail exactly one of four tests (`test_skips_empty_line_between_records`). Do not fix `csv_import.py` there. Do not rename `test_csv_import.py.fixture`; the suffix keeps this repository's test discovery from collecting it. Keep its LF line endings (pinned by the directory's own `.gitattributes`), since the empty line in `records.csv` is the test case.
- `scripts/verify_m0.py`, `scripts/check_m0_worker_cleanup.py` and `scripts/check_wsl_command_sandbox.py` run inside the WSL2 Ubuntu distro, not on Windows. They call `/usr/local/bin/codex`, `bwrap`, `setpriv` and `unshare`, and work under `/var/tmp`. Invocations and expected results are in 6.6 and 15.1 of the plan. The first two make real model API calls through the WSL Codex configuration and need `python3.11`. The sandbox check uses synthetic fixtures and no credentials.

## Architecture

One process (`python -m core.api`) hosts the HTTP API and the worker loops, with SQLite migration target `PRAGMA user_version = 18`, host-owned Git candidate stores and a single DPAPI-protected Chat model settings file. The schema target is not a claim about the currently running user's database; the multi-provider design draft is not implemented. Key modules under `core/`:

| Module | Role |
|---|---|
| `api.py` | `create_app()` factory: environment config, auth middleware, preflight/task/approval/GitHub metadata endpoints, lifespan worker startup |
| `task_manager.py` / `delivery_service.py` | Task and DAG scheduling, fenced leases, bound artifact handoff, execution metadata, approval transactions, and out-of-lock leased Git delivery recovery |
| `db_migrations.py` | SQLite migration ladder through v19 |
| `service_config.py` / `chat_routes.py` / `chat_model_settings.py` | Startup env validation, authenticated Chat/model routes, and DPAPI-protected workbench Chat model settings |
| `mcp_server.py` / `task_observer.py` | Scoped stdio bridge and bounded task observation |
| `agent_router.py` / `execution_options.py` / `worker_pool.py` | Runtime + CLI-family options, `auto`/`prefer`/`lock` routing, explicit cross-runtime fallback, and local worker registration |
| `memory_gateway.py` / `memory_extractor.py` / `memory_guard.py` | Project-scoped memory recall/persistence, post-delivery memory draft extraction and declarative host-enforced evidence guards |
| `aisoulkeeper.py` / `cloud_memory.py` / `cloud_memory_routes.py` | Host-only AISoulKeeper client, scoped manual sync and optional backup of linked memories. Remote changes require review before import. |
| `worker_runtime.py` / `change_signal.py` | asyncio worker loops (claim, independent monotonic-clock lease renewal, Main planning, real CSV/repo Research/Coding/Review, bound handoff injection, delivery dispatch) and commit wakeup signals |
| `orchestrator.py` / `plan_preflight.py` / `task_analyzer.py` | Builds preset/template plans, validates editable DAGs (single final Review & required merge node for multi-Coding), runs unified pre-submission route preflight, and performs pre-dispatch intelligent task analysis (`POST /plans/analyze`) |
| `worker_protocol.py` | Typed role results, the evidence check, and the M2 simulated roles |
| `model_adapter.py` / `model_proxy.py` | Streaming OpenAI-style Responses API client (Chat, Main, Research, Review) and scoped credential-injecting local model proxy enforcing section 6.6 boundaries |
| `cli_adapter.py` / `acp_client.py` | Minimal `CLIAdapter` protocol / `AdapterCapabilities` and lightweight ACP JSON-RPC 2.0 stdio driver for future `--acp` backends |
| `wsl_framed_adapter.py` | Shared host transport for WSL framed control-pipe CLI workers (`probe`, `_run_framed`, `terminate_attempt`) |
| `codex_adapter.py` | Host client for the framed CSV stdio protocol, deployment `probe()`, control-pipe cancellation, and usage extraction |
| `claude_adapter.py` / `external_review_adapter.py` / `windows_cli_adapter.py` / `windows_acp_adapter.py` / `windows_review_adapter.py` | WSL Claude Code, opt-in project-scoped WSL `agy`/`pi` Review, and native Windows `win-codex`/`win-claude-code`/`win-pi`/`win-agy` (ACP) Coding and evidence-only Review (AppContainer + Job Object); live model acceptance is tracked separately from adapter wiring |
| `git_snapshot.py` / `git_candidate.py` / `git_delivery.py` | Host-side pinned Git blob export, isolated bare candidate store, and atomic `update-ref` local branch delivery |
| `csv_coding.py` / `csv_regression.py` / `csv_scope.py` / `repo_execution.py` / `project_inspector.py` | Fixed CSV and general-repo candidate generation, isolated baseline/candidate regression evidence collection, and read-only pinned Git tree inspection / path validation |
| `wsl_codex_worker.py` / `wsl_claude_worker.py` / `wsl_repo_worker.py` / `wsl_external_review.py` / `wsl_supervisor.py` / `wsl_artifacts.py` / `wsl_csv_tests.py` | Linux-side zipapp worker (`scripts/build_m3_worker.py`), `unshare` PID supervisor, `dir_fd` output verification, `bwrap` tool-free review, and test runner |
| `windows_job.py` / `windows_appcontainer.py` / `windows_regression.py` / `windows_cli_catalog.py` | Native Job Object supervision, offline AppContainer CPython regression connected to common candidate evidence and explicit project `regression_runtime`, and non-sandboxed local CLI catalog discovery; native Coding remains experimental and unrouted |
| `github_metadata.py` | Read-only GitHub API metadata client for administrator-registered repositories |

`TaskManager` is synchronous. The worker loops call it through `asyncio.to_thread`, and the endpoints are plain `def` handlers.

The workbench UI under `frontend/src/` is a React 19 + TypeScript + Vite SPA built into `frontend/dist` and served directly by `core/api.py` (when present) without auth on `/`, `/index.html`, `/favicon.ico`, and `/assets/*`. `api.ts` wraps the authenticated HTTP/SSE API; `App.tsx` coordinates projects, chat, tasks, and live streams alongside `PlanComposerDrawer.tsx`, `OrchestrationGraph.tsx`, `NodeDetailPanel.tsx`, `ApprovalPanel.tsx`, and `ChatModelSettings.tsx`.

### How a task moves

`POST /chat` in `task` mode and `POST /chat/drafts` only return an editable draft. Nothing is stored until the client posts it to `POST /tasks`, which inserts a `CREATED` row. Submission is idempotent on `(project_id, submission_key)`; reusing a key with different content is a 409.

Worker loops wake on committed events or timeout. `TaskManager.claim()` opens a leased attempt for an eligible node, respecting role, project scope and project scheduling limits. What runs depends on how the task was submitted:

- No plan: two simulated steps, then `SUCCEEDED`. This is the M1 path the lifecycle tests use.
- `plan_parameters`: the plan is built at submission and its nodes run in order (`research`, `coding`, `review`), ending in `WAITING_APPROVAL` when applicable. After operator approval, the delivery worker creates and reads back the approved local branch.
- `custom_plan`: independent eligible nodes may run concurrently. A Coding join publishes one integrated candidate to Review.
- `model_plan: true`: the task stays in `PLANNING` while Main asks the model for template parameters. It gets at most two calls, each reserved in the database before it is sent. A second invalid answer blocks the task.

`checkpoint` is the index of the next node. A Review verdict of `revise` sets it back to the Coding node and counts a round; at `PA_REVIEW_LIMIT` rounds the task becomes `BLOCKED`.

### Invariants the tests rely on

- **Single writer.** Every state change goes through a `TaskManager` method, inside one `BEGIN IMMEDIATE` transaction that updates the task and its attempt and appends the event. Task lifecycle transitions go through `_transition()`, which increments `version` and writes the event in the same transaction. New tasks and DAG scheduling fields are also written by the owning transaction. Reads use a separate read-only connection.
- **Leases fence stale workers.** `advance()` renews the lease and is also where a worker learns it must stop. A result must match a live task-scoped attempt or the active attempt for a parallel node (`_live_task`). There is no startup recovery routine. The next `claim()` closes expired attempts and re-queues their tasks at the last checkpoint, which is how a killed service resumes.
- **Pause and cancel are requests.** On a running task they are stored in `pending_action` and take effect at the worker's next `advance()`: cancel at the next heartbeat, pause when the current step ends. Terminal states win over late requests.
- **Model output is data.** Structured outputs are validated with pydantic models with `extra="forbid"` and `Literal` fields (`PlanParameters`, `ModelDraft`, `RESULT_TYPES`), Main template planning is restricted to template fields. The editable plan generator can suggest nodes, which are subject to server-side DAG and path validation. `evidence_problem()` downgrades a Review `pass` to `revise` when the candidate's digest or test evidence does not hold up.
- **Migrations are a ladder.** `TaskManager.migrate()` steps `PRAGMA user_version` from 0 to the current version. Add a new step instead of editing an old one; a test upgrades a version 1 database.
- **Loopback only.** The service binds `127.0.0.1`, optionally authenticates API requests with `PA_SESSION_TOKEN` when configured (and optionally `PA_MCP_TOKEN`, strictly scoped to project/approval reads, bounded task observation, plan generation, and task submission), serves the workbench entry and assets locally, validates `Host` and `Origin`, and serves no OpenAPI or docs routes.

## Decisions in the plan that later code must follow

The plan records these boundaries and the corresponding acceptance scenarios. See sections 6.4 and 6.6.

- CLI workers (Codex, Claude Code, Pi, DSH, Qoder) and every project test command are untrusted. They run inside an outer OS isolation boundary on a per-attempt copy of the source with a minimal isolated config root, and the Git metadata stays with the service. When a controlled model proxy is used, it must pass a paired gate (reachable by the CLI main process, unreachable by project/test subprocesses, scoped per project/attempt/model quota). Lease renewal stays driven by the runtime's monotonic clock rather than CLI output events. WSL2 with Codex is the M3a baseline; a second gated CLI unlocks fallback and cross-engine review in M3b (see 6.6, 7.2, and 第十章).
- Evidence comes from the runtime, not from the model. The runtime builds the candidate commit and diff and runs the registered test command on both the baseline and the candidate.
- Delivery creates a new local branch in the user's repository, guarded by "the ref must not exist", then reads the ref back and records a receipt. The working tree, index and current branch are never modified. Push is a separate approval.
- An approval binds the target repository and branch, the baseline commit, the candidate commit and the diff digest. It expires and is consumed once.

## Keeping the documents current

When code changes behaviour that the plan describes, update the matching section of the plan in the same change, in Chinese. That usually means the milestone's "实现" subsection in 第十章, and the dated log in 6.6 for isolation or sandbox results. Update the Commands and Architecture sections of this file when they stop being true.
