"""Authenticated localhost API for the M1 task lifecycle."""

import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from core.agent_router import AgentRouter, RoutePolicy
from core.aisoulkeeper import AISoulKeeper, CloudMemoryError, CloudMemoryTimeout
from core.claude_adapter import DEFAULT_CLAUDE_VERSION, ClaudeCodeAdapter
from core.change_signal import ChangeSignal
from core.chat_model_settings import ChatModelSettings
from core.chat_routes import chat_router
from core.memory_extractor import extract_memory_drafts
from core.memory_gateway import MemoryConflict, MemoryGateway
from core.memory_guard import evaluate_plan_guards
from core.model_adapter import ModelError, ResponsesModel
from core.codex_adapter import DEFAULT_CODEX_VERSION, CleanupUnconfirmed, CodexAdapter
from core.execution_options import (
    ExecutionOption,
    display_target_label,
    infer_cli_family,
    infer_runtime,
    normalize_target_id,
)
from core.external_review_adapter import ExternalReviewAdapter
from core.windows_acp_adapter import WindowsACPAdapter
from core.windows_cli_adapter import WindowsCLIAdapter
from core.windows_cli_discovery import discover_windows_cli
from core.windows_review_adapter import WindowsReviewAdapter
from core.github_metadata import GitHubMetadata, MetadataUnavailable
from core.orchestrator import (
    AnyPlanParameters,
    CustomPlanInput,
    PlanParameters,
    PlanValidationError,
    RepoChangeParameters,
    build_plan,
    generate_editable_plan,
    is_readonly_goal,
)
from core.workflow_options import WorkflowOptions
from core.plan_preflight import preflight_plan
from core.task_analyzer import analyze_task_request, build_analysis_model_prompt
from core.project_inspector import (
    expand_allowed_paths, inspect_project_structure, normalize_allowed_path, path_matches_scope, validate_repo_relative_path,
)
from core.service_config import decimal_setting, integer_setting, object_setting, service_port
from core.task_manager import TERMINAL, Conflict, TaskManager
from core.task_observer import (
    DEFAULT_OBSERVE_MAX_BYTES, MAX_OBSERVE_MAX_BYTES, MIN_OBSERVE_MAX_BYTES, observe_batch, observe_task,
)
from core.worker_pool import MAX_WORKERS, ROLES, WorkerPool


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
logger = logging.getLogger(__name__)


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject", "return"]
    comment: Annotated[str, StringConstraints(max_length=2000)] = ""
    rerun_nodes: list[ShortText] | None = Field(default=None, max_length=12)


class ProjectInput(BaseModel):
    name: ShortText
    path: Annotated[str, StringConstraints(min_length=1, max_length=32767)]


class WorkerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[Literal["main", "research", "coding", "review", "simulation", "delivery"]] = Field(
        default_factory=lambda: list(ROLES), min_length=1, max_length=len(ROLES))
    project_ids: list[ShortText] | None = Field(default=None, min_length=1, max_length=100)


class ProjectConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_ref: ShortText = "refs/heads/main"
    test_command: list[ShortText] = Field(min_length=1, max_length=20)
    allowed_paths: list[ShortText] = Field(min_length=1, max_length=100)
    coding_engine: ShortText | None = None
    review_engine: ShortText | None = None
    allow_cross_runtime_fallback: bool = False
    allowed_runtimes: list[Literal["wsl", "windows"]] | None = None
    regression_runtime: Literal["wsl", "windows"] | None = None


class PlanProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ShortText
    preset: Literal["standard", "parallel"] = "standard"
    include_research: bool = False
    coding_engine: ShortText | None = None
    coding_mode: Literal["auto", "prefer", "lock"] = "auto"
    review_engine: ShortText | None = None
    review_mode: Literal["auto", "prefer", "lock"] = "auto"
    require_failing_baseline: bool = True
    default_target_files: list[ShortText] = Field(default_factory=list, max_length=100)
    default_parallel_groups: list[list[ShortText]] = Field(default_factory=list, max_length=10)


class TaskFields(BaseModel):
    project_id: ShortText
    title: ShortText
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


class DraftInput(TaskFields):
    plan_parameters: AnyPlanParameters


class TaskConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    readonly: bool = False
    write_limit: list[ShortText] | None = None
    require_failure: bool = False


class PreflightInput(CustomPlanInput):
    workflow: WorkflowOptions = Field(default_factory=WorkflowOptions)
    goal: str = ""
    execution_config: ProjectConfigInput | None = None
    constraints: TaskConstraints = Field(default_factory=TaskConstraints)


class PlanGenerateInput(TaskFields):
    workflow: WorkflowOptions = Field(default_factory=WorkflowOptions)
    execution_config: ProjectConfigInput | None = None
    model_config = ConfigDict(extra="forbid")

    target_files: list[ShortText] | None = None
    require_failing_baseline: bool = False
    use_model: bool = False
    preset: Literal["standard", "parallel", "research_standard", "research_only"] = "standard"
    parallel_groups: list[list[ShortText]] | None = None
    coding_engine: ShortText | None = None
    coding_engine_mode: Literal["auto", "prefer", "lock"] | None = None
    review_engine: ShortText | None = None
    review_engine_mode: Literal["auto", "prefer", "lock"] | None = None


class TaskAnalyzeInput(BaseModel):
    constraints: TaskConstraints = Field(default_factory=TaskConstraints)
    model_config = ConfigDict(extra="forbid")

    project_id: ShortText
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    use_model: bool = True


class TaskPruneInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: ShortText | None = None
    statuses: list[Literal["SUCCEEDED", "FAILED", "CANCELLED", "BLOCKED"]] = Field(
        default_factory=lambda: ["FAILED", "CANCELLED", "BLOCKED"],
        min_length=1,
        max_length=4,
    )


class TaskInput(TaskFields):
    confirm_removals: bool = False
    workflow: WorkflowOptions = Field(default_factory=WorkflowOptions)
    execution_config: ProjectConfigInput | None = None
    save_as_default: bool = False
    expected_base: str | None = None
    expected_defaults: str | None = None
    constraints: TaskConstraints = Field(default_factory=TaskConstraints)
    submission_key: ShortText
    plan_parameters: AnyPlanParameters | None = None
    custom_plan: CustomPlanInput | None = None
    model_plan: bool = False


class MemoryWriteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Literal["user", "project", "technical", "execution", "session"]
    title: ShortText
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]
    source: ShortText = "user"
    credibility: Literal["confirmed_fact", "current_design", "hypothesis", "deprecated"] = "confirmed_fact"
    memory_key: ShortText | None = None
    expected_version: int | None = Field(default=None, strict=True, ge=0)
    project_id: ShortText | None = None
    tags: list[ShortText] = []
    task_id: ShortText | None = None
    evidence_ref: Annotated[str, StringConstraints(max_length=1000)] | None = None
    trigger_events: list[Literal["plan", "coding", "review"]] | None = None
    path_patterns: list[ShortText] | None = None
    guard_spec: dict | None = None


class MemoryUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: ShortText
    title: ShortText | None = None
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)] | None = None
    tags: list[ShortText] | None = None
    credibility: Literal["confirmed_fact", "current_design", "hypothesis", "deprecated"] | None = None
    source: ShortText | None = None
    evidence_ref: Annotated[str, StringConstraints(max_length=1000)] | None = None
    trigger_events: list[Literal["plan", "coding", "review"]] | None = None
    path_patterns: list[ShortText] | None = None
    guard_spec: dict | None = None


class MemoryRecallInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: ShortText
    event: Literal["plan", "coding", "review"] = "plan"
    paths: list[ShortText] = []
    keywords: list[ShortText] = []
    limit: Annotated[int, Query(ge=1, le=50)] = 8


class BatchObserveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: list[ShortText] = Field(min_length=1, max_length=20)
    max_bytes: Annotated[int, Field(ge=512, le=65536)] = 8192
    offset: Annotated[int, Field(ge=0, le=20)] = 0


class MemoryArchiveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: ShortText


class MemorySearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: Annotated[str, StringConstraints(max_length=500)] = ""
    category: Literal["user", "project", "technical", "execution", "session"] | None = None
    project_id: ShortText | None = None
    authorized_project_id: ShortText | None = None
    tags: list[ShortText] = []
    include_archived: bool = False
    limit: Annotated[int, Query(ge=1, le=200)] = 50


def validated_plan(project_id: str, parameters: PlanParameters | RepoChangeParameters,
                   *, allowed_paths: list[str] | None = None) -> dict:
    try:
        return build_plan(project_id, parameters, allowed_paths=allowed_paths)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


def create_app() -> FastAPI:
    token = os.environ.get("PA_SESSION_TOKEN", "").strip()
    mcp_token = os.environ.get("PA_MCP_TOKEN", "").strip()
    if mcp_token and token and hmac.compare_digest(mcp_token.encode(), token.encode()):
        raise ValueError("PA_MCP_TOKEN must differ from PA_SESSION_TOKEN")
    port = service_port()
    workers = integer_setting("PA_SIM_WORKERS", 2, 1, MAX_WORKERS)
    project_max_active = integer_setting("PA_PROJECT_MAX_ACTIVE", MAX_WORKERS, 1, MAX_WORKERS)
    step_seconds = decimal_setting("PA_SIM_STEP_SECONDS", 0.75, 0.05, 60)
    lease_seconds = decimal_setting("PA_SIM_LEASE_SECONDS", 5, 0.5, 120)
    review_limit = integer_setting("PA_REVIEW_LIMIT", 2, 1, 10)
    origin = f"http://127.0.0.1:{port}"
    hosts = {"127.0.0.1", f"127.0.0.1:{port}"}
    db_path = Path(os.environ.get("PA_DB_PATH", "data/database/pa.sqlite3"))
    signal = ChangeSignal()
    manager = TaskManager(db_path, review_limit=review_limit, on_change=signal.notify,
                          model_prices=object_setting("PA_MODEL_PRICES_USD"),
                          project_max_active=project_max_active, retry_limit=integer_setting("PA_TASK_RETRY_LIMIT", 3, 0, 20))
    memory = MemoryGateway(db_path)
    model = ResponsesModel.from_environment()
    chat_settings = ChatModelSettings(db_path)
    cloud_memory = AISoulKeeper.from_environment()
    review_grants = object_setting("PA_REVIEW_DIFF_ENDPOINTS")
    memory_grants = object_setting("PA_MEMORY_EXPORT_GRANTS")
    if not all(
        isinstance(destinations, list) and all(isinstance(item, str) and item for item in destinations)
        for destinations in memory_grants.values()
    ):
        raise ValueError("PA_MEMORY_EXPORT_GRANTS must map project IDs to destination lists")
    if not all(
        isinstance(value, str) for value in review_grants.values()
    ):
        raise ValueError("PA_REVIEW_DIFF_ENDPOINTS must map project IDs to Responses endpoint URLs")
    model_call_limit = integer_setting("PA_TASK_MODEL_CALL_LIMIT", 6, 2)
    github = GitHubMetadata(object_setting("PA_GITHUB_REPOSITORIES"),
                            os.environ.get("PA_GITHUB_METADATA_TOKEN", ""))
    csv_worker = None
    win_coding_candidates: list[WindowsCLIAdapter | WindowsACPAdapter] = []
    extra_reviewers: list[ExternalReviewAdapter | WindowsReviewAdapter | WindowsACPAdapter] = []
    unavailable_options: list[ExecutionOption] = []
    review_cli_projects = object_setting("PA_REVIEW_CLI_PROJECTS")
    normalized_review_cli_projects: dict[str, list[str]] = {}
    for raw_engine, projects in review_cli_projects.items():
        norm_engine = normalize_target_id(raw_engine) or raw_engine
        if (
            norm_engine not in {"agy", "pi", "win-codex", "win-pi", "win-claude-code", "win-agy"}
            or not isinstance(projects, list)
            or not all(isinstance(item, str) and bool(item.strip()) for item in projects)
        ):
            raise ValueError(
                "PA_REVIEW_CLI_PROJECTS must map agy, pi, win-codex, win-pi, win-claude-code, or win-agy to lists of authorized project IDs"
            )
        normalized_review_cli_projects.setdefault(norm_engine, []).extend(item.strip() for item in projects)
    review_project_grants = {
        engine: frozenset(ids) for engine, ids in normalized_review_cli_projects.items()
    }
    coding_cli_projects = object_setting("PA_CODING_CLI_PROJECTS")
    normalized_coding_cli_projects: dict[str, list[str]] = {}
    for raw_engine, projects in coding_cli_projects.items():
        norm_engine = normalize_target_id(raw_engine) or raw_engine
        if (
            norm_engine not in {"win-codex", "win-pi", "win-claude-code", "win-agy"}
            or not isinstance(projects, list)
            or not all(isinstance(item, str) and bool(item.strip()) for item in projects)
        ):
            raise ValueError(
                "PA_CODING_CLI_PROJECTS must map win-codex, win-pi, win-claude-code, or win-agy to lists of authorized project IDs"
            )
        normalized_coding_cli_projects.setdefault(norm_engine, []).extend(item.strip() for item in projects)
    coding_project_grants = {
        engine: frozenset(ids) for engine, ids in normalized_coding_cli_projects.items()
    }
    win_ro_dirs: dict[str, list[str]] = {}
    for env_name in ("PA_WIN_REVIEW_READONLY_DIRS", "PA_WIN_CLI_READONLY_DIRS"):
        raw_map = object_setting(env_name)
        for raw_engine, dirs in raw_map.items():
            norm_engine = normalize_target_id(raw_engine) or raw_engine
            if (
                norm_engine not in {"win-codex", "win-pi", "win-claude-code", "win-agy"}
                or not isinstance(dirs, list)
                or not all(isinstance(d, str) and d.strip() for d in dirs)
            ):
                raise ValueError(
                    f"{env_name} must map win-codex, win-pi, win-claude-code, or win-agy to lists of directory paths"
                )
            win_ro_dirs.setdefault(norm_engine, []).extend(d.strip() for d in dirs)
    win_python_raw = os.environ.get("PA_WIN_PYTHON_ROOT", "").strip()
    windows_python: Path | None = None
    if win_python_raw:
        win_py_path = Path(win_python_raw)
        if (
            not win_py_path.is_absolute()
            or not (win_py_path / "python.exe").is_file()
            or not (win_py_path / "Lib").is_dir()
            or not (win_py_path / "DLLs").is_dir()
        ):
            raise ValueError("PA_WIN_PYTHON_ROOT must point to an absolute full Windows CPython installation")
        windows_python = win_py_path.resolve(strict=True)
    review_probe_timeout = integer_setting("PA_REVIEW_PROBE_TIMEOUT_SECONDS", 20, 2)
    coding_probe_timeout = integer_setting("PA_CODING_PROBE_TIMEOUT_SECONDS", 20, 2)
    raw_readonly_tools = os.environ.get("PA_REVIEW_READONLY_TOOLS", "0").strip()
    if raw_readonly_tools not in {"0", "1"}:
        raise ValueError("PA_REVIEW_READONLY_TOOLS must be '0' or '1'")
    review_readonly_tools = raw_readonly_tools == "1"
    default_win_trusted = "1" if os.name == "nt" else "0"
    raw_win_trusted = os.environ.get("PA_WIN_TRUSTED_DIRECT", default_win_trusted).strip()
    if raw_win_trusted not in {"0", "1"}:
        raise ValueError("PA_WIN_TRUSTED_DIRECT must be '0' or '1'")
    windows_trusted_direct = raw_win_trusted == "1"
    raw_win_trusted_verify = os.environ.get("PA_WIN_TRUSTED_VERIFY_REVIEW", "0").strip()
    if raw_win_trusted_verify not in {"0", "1"}:
        raise ValueError("PA_WIN_TRUSTED_VERIFY_REVIEW must be '0' or '1'")
    windows_trusted_verify_review = raw_win_trusted_verify == "1"
    coding_engines, review_engines = [], []
    cross_engine_review = True
    adapters = []
    worker_distro = os.environ.get("PA_WSL_WORKER_DISTRO")
    worker_user = os.environ.get("PA_WSL_WORKER_USER")
    worker_projects = object_setting("PA_CSV_WORKER_PROJECTS")
    codex_adapter = None
    if worker_distro or worker_user or worker_projects:
        if not worker_distro or not worker_user or not all(
            isinstance(binding, list) and len(binding) == 2
            and isinstance(binding[0], str) and binding[0].startswith("refs/heads/")
            and isinstance(binding[1], str) and re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", binding[1])
            for binding in worker_projects.values()
        ):
            raise ValueError("Configure PA_WSL_WORKER_DISTRO, PA_WSL_WORKER_USER, and PA_CSV_WORKER_PROJECTS (project to [full branch ref, full commit ID])")
        version = os.environ.get("PA_WSL_CODEX_VERSION", DEFAULT_CODEX_VERSION)
        codex_adapter = CodexAdapter(worker_distro, worker_user, expected_version=version)
        adapters = [codex_adapter]
        for engine in ("agy", "pi"):
            review_version = os.environ.get(f"PA_WSL_{engine.upper()}_VERSION", "").strip()
            if review_version and review_project_grants.get(engine):
                extra_reviewers.append(ExternalReviewAdapter(
                    engine, worker_distro, worker_user, expected_version=review_version,
                    readonly_tools=(review_readonly_tools and engine == "pi"),
                ))
        if os.environ.get("PA_WSL_CLAUDE_ENABLED") == "1":
            claude_version = os.environ.get("PA_WSL_CLAUDE_VERSION", DEFAULT_CLAUDE_VERSION)
            adapters.append(ClaudeCodeAdapter(
                worker_distro, worker_user, expected_version=claude_version,
                readonly_tools=review_readonly_tools,
            ))

    def _register_windows_cli(
        cli_family: Literal["codex", "pi", "claude_code", "agy"],
        target_id: str,
        display_name: str,
        exe_var: str,
        cfg_var: str,
        version_var: str,
        entry_var: str | None = None,
    ) -> None:
        exe_raw = os.environ.get(exe_var, "").strip()
        cfg_raw = os.environ.get(cfg_var, "").strip()
        ver_raw = os.environ.get(version_var, "").strip() or None
        entry_raw = os.environ.get(entry_var, "").strip() if entry_var else ""
        c_grants = coding_project_grants.get(target_id)
        r_grants = review_project_grants.get(target_id)
        explicitly_mentioned = bool(exe_raw or cfg_raw or entry_raw or c_grants or r_grants)

        discovered_exe: Path | None = None
        discovered_entry: Path | None = None
        if windows_trusted_direct and not exe_raw:
            found = discover_windows_cli(cli_family)
            if found is not None:
                discovered_exe, discovered_entry = found

        if not explicitly_mentioned and discovered_exe is None:
            return

        coding_requested = bool(c_grants) or (windows_trusted_direct and target_id not in coding_project_grants)
        review_requested = bool(r_grants) or (windows_trusted_direct and target_id not in review_project_grants)
        req_roles = tuple(r for r, enabled in (("coding", coding_requested), ("review", review_requested)) if enabled)
        auth_union = tuple(sorted((c_grants or frozenset()) | (r_grants or frozenset())))
        if windows_trusted_direct:
            if cli_family == "agy":
                default_exec_mode = "trusted_direct_acp_coding" if "coding" in req_roles else "trusted_direct_acp_review"
            else:
                default_exec_mode = "trusted_direct_coding" if "coding" in req_roles else "trusted_direct_review"
        elif cli_family == "agy":
            default_exec_mode = "acp_coding" if "coding" in req_roles else "acp_review"
        else:
            default_exec_mode = (
                ("proposal_coding" if cli_family == "codex" else "sandboxed_agent")
                if "coding" in req_roles
                else "evidence_review"
            )

        exe_path = Path(exe_raw) if exe_raw else discovered_exe
        cfg_path = Path(cfg_raw) if cfg_raw else None
        entry_path = Path(entry_raw) if entry_raw else discovered_entry

        if exe_path is None or (not windows_trusted_direct and cfg_path is None):
            unavailable_options.append(ExecutionOption(
                id=target_id, runtime="windows", cli_family=cli_family, display_name=display_name,
                roles=req_roles or ("coding", "review"), version=ver_raw, execution_mode=default_exec_mode,
                available=False, unavailable_reason=f"缺少 {exe_var} 或 {cfg_var} 配置",
                authorized_projects=auth_union if not windows_trusted_direct else None,
            ))
            return
        if not coding_requested and not review_requested:
            unavailable_options.append(ExecutionOption(
                id=target_id, runtime="windows", cli_family=cli_family, display_name=display_name,
                roles=("coding", "review"), version=ver_raw, execution_mode=default_exec_mode,
                available=False,
                unavailable_reason=f"PA_CODING_CLI_PROJECTS / PA_REVIEW_CLI_PROJECTS 未为 {target_id} 授权任何项目",
                authorized_projects=(),
            ))
            return
        try:
            extra_ro = tuple(Path(item) for item in dict.fromkeys(win_ro_dirs.get(target_id, ())))
            if cli_family == "agy":
                if coding_requested:
                    win_coding_candidates.append(WindowsACPAdapter(
                        "agy",
                        exe_path,
                        cfg_path,
                        entry_script=entry_path,
                        expected_version=ver_raw,
                        extra_readonly_dirs=extra_ro,
                        use_appcontainer=not windows_trusted_direct,
                        coding_enabled=True,
                        review_enabled=False,
                        trusted_direct=windows_trusted_direct,
                    ))
                if review_requested:
                    extra_reviewers.append(WindowsACPAdapter(
                        "agy",
                        exe_path,
                        cfg_path,
                        entry_script=entry_path,
                        expected_version=ver_raw,
                        extra_readonly_dirs=extra_ro,
                        use_appcontainer=not windows_trusted_direct,
                        coding_enabled=False,
                        review_enabled=True,
                        trusted_direct=windows_trusted_direct,
                    ))
            else:
                if coding_requested:
                    win_coding_candidates.append(WindowsCLIAdapter(
                        cli_family,
                        exe_path,
                        cfg_path,
                        entry_script=entry_path,
                        expected_version=ver_raw,
                        extra_readonly_dirs=extra_ro,
                        use_appcontainer=not windows_trusted_direct,
                        coding_enabled=True,
                        review_enabled=False,
                        trusted_direct=windows_trusted_direct,
                    ))
                if review_requested:
                    extra_reviewers.append(WindowsReviewAdapter(
                        cli_family,
                        exe_path,
                        cfg_path,
                        entry_script=entry_path,
                        expected_version=ver_raw,
                        extra_readonly_dirs=extra_ro,
                        use_appcontainer=not windows_trusted_direct,
                        trusted_direct=windows_trusted_direct,
                    ))
        except ValueError as err:
            unavailable_options.append(ExecutionOption(
                id=target_id, runtime="windows", cli_family=cli_family, display_name=display_name,
                roles=req_roles or ("coding", "review"), version=ver_raw, execution_mode=default_exec_mode,
                available=False, unavailable_reason=str(err),
                authorized_projects=auth_union if not windows_trusted_direct else None,
            ))

    _register_windows_cli(
        "codex", "win-codex", "Windows · Codex",
        "PA_WIN_CODEX_EXE", "PA_WIN_CODEX_CONFIG", "PA_WIN_CODEX_VERSION", entry_var="PA_WIN_CODEX_ENTRY_SCRIPT",
    )
    _register_windows_cli(
        "claude_code", "win-claude-code", "Windows · Claude Code",
        "PA_WIN_CLAUDE_EXE", "PA_WIN_CLAUDE_CONFIG", "PA_WIN_CLAUDE_VERSION", entry_var="PA_WIN_CLAUDE_ENTRY_SCRIPT",
    )
    _register_windows_cli(
        "pi", "win-pi", "Windows · Pi",
        "PA_WIN_PI_EXE", "PA_WIN_PI_CONFIG", "PA_WIN_PI_VERSION", entry_var="PA_WIN_PI_ENTRY_SCRIPT",
    )
    _register_windows_cli(
        "agy", "win-agy", "Windows · Agy",
        "PA_WIN_AGY_EXE", "PA_WIN_AGY_CONFIG", "PA_WIN_AGY_VERSION", entry_var="PA_WIN_AGY_ENTRY_SCRIPT",
    )

    default_coding_order = ",".join(["codex", "claude_code", *(item.engine_id for item in win_coding_candidates)])
    default_review_order = ",".join(["claude_code", "codex", *(item.engine_id for item in extra_reviewers)])
    coding_order = tuple(
        normalized
        for e in os.environ.get("PA_CODING_ENGINES", default_coding_order).split(",")
        if e.strip()
        for normalized in (normalize_target_id(e) or e.strip(),)
    )
    review_order = tuple(
        normalized
        for e in os.environ.get("PA_REVIEW_ENGINES", default_review_order).split(",")
        if e.strip()
        for normalized in (normalize_target_id(e) or e.strip(),)
    )
    win_coding_candidates = [item for item in win_coding_candidates if item.engine_id in coding_order]
    extra_reviewers = [item for item in extra_reviewers if item.engine_id in review_order]
    policy = RoutePolicy(coding_order=coding_order, review_order=review_order)
    active_router: AgentRouter | None = None
    if len(adapters) > 1 or (not adapters and (win_coding_candidates or extra_reviewers or unavailable_options)):
        active_router = AgentRouter(
            adapters, policy=policy,
            coding_project_grants=coding_project_grants,
            review_project_grants=review_project_grants,
            unavailable_options=unavailable_options,
        )
        coding_engines, review_engines = active_router.configured_role_engines()
        cross_engine_review = active_router.policy.require_cross_engine_review
        if codex_adapter is not None:
            csv_worker = (active_router, worker_distro, worker_user, worker_projects)
    elif codex_adapter is not None:
        if unavailable_options or win_coding_candidates:
            active_router = AgentRouter(
                adapters, policy=policy,
                coding_project_grants=coding_project_grants,
                review_project_grants=review_project_grants,
                unavailable_options=unavailable_options,
            )
            csv_worker = (active_router, worker_distro, worker_user, worker_projects)
            coding_engines, review_engines = active_router.configured_role_engines()
            cross_engine_review = active_router.policy.require_cross_engine_review
        else:
            csv_worker = (codex_adapter, worker_distro, worker_user, worker_projects)
            coding_engines = ["codex"]
    default_router = active_router
    default_worker = csv_worker
    default_role_engines = coding_engines, review_engines
    startup_unavailable = list(unavailable_options)

    async def verify_reviewer(adapter):
        await adapter.probe()
        if getattr(adapter, "trusted_direct", False) and not windows_trusted_verify_review:
            return
        await adapter.verify_synthetic_review()

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal csv_worker, coding_engines, review_engines, active_router, startup_unavailable, cross_engine_review
        signal.bind()
        manager.migrate()
        try:
            if win_coding_candidates or extra_reviewers:
                active_router = default_router
                csv_worker = default_worker
                coding_engines, review_engines = default_role_engines
                startup_unavailable = list(unavailable_options)
                coding_probes, review_probes = await asyncio.gather(
                    asyncio.gather(
                        *(asyncio.wait_for(item.probe(), timeout=coding_probe_timeout) for item in win_coding_candidates),
                        return_exceptions=True,
                    ),
                    asyncio.gather(
                        *(asyncio.wait_for(verify_reviewer(item), timeout=review_probe_timeout) for item in extra_reviewers),
                        return_exceptions=True,
                    ),
                )
                verified_coding: list[WindowsCLIAdapter] = []
                for item, result in zip(win_coding_candidates, coding_probes, strict=True):
                    if isinstance(result, CleanupUnconfirmed):
                        logger.error("Coding CLI %s startup verification left unconfirmed cleanup", item.engine_id)
                        raise result
                    if isinstance(result, (OSError, RuntimeError, TimeoutError, ValueError)):
                        logger.warning("Coding CLI %s did not pass startup verification (%s)",
                                       item.engine_id, type(result).__name__)
                        grants = coding_project_grants.get(item.engine_id)
                        startup_unavailable.append(ExecutionOption(
                            id=item.engine_id,
                            runtime=getattr(item, "runtime", None) if isinstance(getattr(item, "runtime", None), str) else (infer_runtime(item.engine_id) or "windows"),
                            cli_family=getattr(item, "cli_family", None) if isinstance(getattr(item, "cli_family", None), str) else (infer_cli_family(item.engine_id) or item.engine_id),
                            display_name=display_target_label(item.engine_id),
                            roles=("coding",),
                            version=getattr(item, "expected_version", None),
                            execution_mode=getattr(item, "execution_mode", "sandboxed_agent"),
                            available=False,
                            unavailable_reason=f"启动验证失败 ({type(result).__name__}): {str(result)[:160]}",
                            authorized_projects=tuple(sorted(grants)) if grants is not None else None,
                        ))
                        continue
                    if isinstance(result, BaseException):
                        raise result
                    verified_coding.append(item)

                verified_reviewers = {}
                for item, result in zip(extra_reviewers, review_probes, strict=True):
                    if isinstance(result, CleanupUnconfirmed):
                        logger.error("Review CLI %s startup verification left unconfirmed cleanup", item.engine_id)
                        raise result
                    if isinstance(result, (OSError, RuntimeError, TimeoutError, ValueError)):
                        logger.warning("Review CLI %s did not pass startup verification (%s)",
                                       item.engine_id, type(result).__name__)
                        grants = review_project_grants.get(item.engine_id)
                        startup_unavailable.append(ExecutionOption(
                            id=item.engine_id,
                            runtime=getattr(item, "runtime", None) if isinstance(getattr(item, "runtime", None), str) else (infer_runtime(item.engine_id) or "wsl"),
                            cli_family=getattr(item, "cli_family", None) if isinstance(getattr(item, "cli_family", None), str) else (infer_cli_family(item.engine_id) or item.engine_id),
                            display_name=display_target_label(item.engine_id),
                            roles=("review",),
                            version=getattr(item, "expected_version", None),
                            execution_mode="evidence_review",
                            available=False,
                            unavailable_reason=f"启动验证失败 ({type(result).__name__}): {str(result)[:160]}",
                            authorized_projects=tuple(sorted(grants)) if grants is not None else None,
                        ))
                        continue
                    if isinstance(result, BaseException):
                        raise result
                    verified_reviewers[item.engine_id] = item

                if verified_coding or verified_reviewers or startup_unavailable:
                    active_router = AgentRouter(
                        [*adapters, *verified_coding],
                        policy=policy,
                        review_adapters=verified_reviewers,
                        coding_project_grants=coding_project_grants,
                        review_project_grants=review_project_grants,
                        unavailable_options=startup_unavailable,
                    )
                    coding_engines, review_engines = active_router.configured_role_engines()
                    cross_engine_review = active_router.policy.require_cross_engine_review
                    if codex_adapter is not None:
                        csv_worker = (active_router, worker_distro, worker_user, worker_projects)
            async with asyncio.TaskGroup() as group:
                pool = WorkerPool(group, manager, signal, step_seconds=step_seconds,
                                  lease_seconds=lease_seconds, model=model, review_grants=review_grants,
                                  model_call_limit=model_call_limit, memory_grants=memory_grants,
                                  csv_worker=csv_worker, router=active_router,
                                  windows_python=windows_python,
                                  windows_trusted_direct=windows_trusted_direct)
                _app.state.worker_pool = pool
                for _ in range(workers):
                    pool.register()
                try:
                    yield
                finally:
                    pool.close()
        finally:
            await github.close()
            if model is not None:
                await model.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    app.include_router(chat_router(manager, memory, model, chat_settings))

    frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"

    @app.middleware("http")
    async def authorize(request: Request, call_next):
        supplied_origin = request.headers.get("origin")
        if request.headers.get("host") not in hosts or supplied_origin not in (None, origin):
            return JSONResponse({"detail": "Invalid host or origin"}, status_code=403)
        if request.method == "GET" and frontend_dist.is_dir() and (
            request.url.path in ("/", "/index.html", "/favicon.ico") or request.url.path.startswith("/assets/")
        ):
            return await call_next(request)
        supplied = request.headers.get("authorization", "").encode()
        if mcp_token and hmac.compare_digest(supplied, f"Bearer {mcp_token}".encode()):
            path = request.url.path
            allowed = (
                request.method == "GET" and (
                    path in {"/projects", "/approvals"} or re.fullmatch(r"/tasks/[0-9a-f]{32}/observe", path)
                )
                or request.method == "POST" and path in {"/plans/generate", "/tasks", "/tasks/observe-batch"}
            )
            if not allowed:
                return JSONResponse({"detail": "MCP token is not authorized for this operation"}, status_code=403)
            request.state.mcp = True
            return await call_next(request)
        if token and not hmac.compare_digest(supplied, f"Bearer {token}".encode()):
            return JSONResponse({"detail": "Invalid session token"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"status": "ok", "auth_required": bool(token)}

    @app.get("/system/capabilities")
    def system_capabilities():
        engine_health: dict[str, dict] = {}
        exec_options: list[dict] = []
        if active_router is not None:
            engine_health = active_router.engine_health()
            exec_options = active_router.execution_options()
        elif csv_worker is not None:
            router_or_adapter = csv_worker[0]
            if isinstance(router_or_adapter, AgentRouter):
                engine_health = router_or_adapter.engine_health()
                exec_options = router_or_adapter.execution_options()
            else:
                eng = getattr(router_or_adapter, "engine_id", "codex")
                rt = infer_runtime(eng) or "wsl"
                fam = infer_cli_family(eng) or eng
                engine_health = {
                    eng: {
                        "roles": ["coding"],
                        "status": "ready",
                        "coding_cooling_down": False,
                        "coding_cooldown_remaining": 0.0,
                        "review_cooling_down": False,
                        "review_cooldown_remaining": 0.0,
                        "runtime": rt,
                        "cli_family": fam,
                        "display_name": display_target_label(eng, runtime=rt, cli_family=fam),
                    }
                }
                exec_options = [
                    ExecutionOption(
                        id=eng,
                        runtime=rt,
                        cli_family=fam,
                        display_name=display_target_label(eng, runtime=rt, cli_family=fam),
                        roles=("coding",),
                        version=getattr(router_or_adapter, "expected_version", None),
                        execution_mode="sandboxed_agent",
                    ).to_dict()
                    | {
                        "status": "ready",
                        "coding_cooling_down": False,
                        "coding_cooldown_remaining": 0.0,
                        "review_cooling_down": False,
                        "review_cooldown_remaining": 0.0,
                    }
                ]
        elif startup_unavailable:
            exec_options = [
                opt.to_dict()
                | {
                    "available": False,
                    "status": "unavailable",
                    "coding_cooling_down": False,
                    "coding_cooldown_remaining": 0.0,
                    "review_cooling_down": False,
                    "review_cooldown_remaining": 0.0,
                }
                for opt in startup_unavailable
            ]
        supported_runtimes = [
            rt for rt in ("wsl", "windows")
            if any(opt.get("available") and opt.get("runtime") == rt for opt in exec_options)
        ]
        regression_runtimes = [
            *([ "wsl" ] if csv_worker is not None else []),
            *([ "windows" ] if (windows_python is not None or windows_trusted_direct) else []),
        ]
        return {
            "worker_configured": csv_worker is not None or bool(coding_engines) or bool(review_engines),
            "windows_trusted_direct": windows_trusted_direct,
            "available_engines": list(dict.fromkeys(coding_engines + review_engines)),
            "coding_engines": coding_engines,
            "review_engines": review_engines,
            "engine_health": engine_health,
            "execution_options": exec_options,
            "supported_runtimes": supported_runtimes,
            "regression_runtimes": regression_runtimes,
            "coding_cli_projects": {engine: sorted(coding_project_grants[engine]) for engine in coding_engines
                                    if engine in coding_project_grants},
            "review_cli_projects": {engine: sorted(review_project_grants[engine]) for engine in review_engines
                                    if engine in review_project_grants},
            "review_readonly_tools": review_readonly_tools,
            "review_readonly_engines": [
                engine for engine in review_engines
                if review_readonly_tools and engine in {"claude_code", "pi"}
            ],
            "default_coding_order": coding_engines,
            "default_review_order": review_engines,
            "require_cross_engine_review": cross_engine_review,
            "review_limit": review_limit,
            "model_configured": model is not None,
            "chat_model_configured": chat_settings.path.is_file() or model is not None,
            "mcp_enabled": bool(mcp_token),
            "cloud_memory_configured": cloud_memory is not None,
            "observe_defaults": {
                "default_max_bytes": DEFAULT_OBSERVE_MAX_BYTES,
                "min_max_bytes": MIN_OBSERVE_MAX_BYTES,
                "max_max_bytes": MAX_OBSERVE_MAX_BYTES,
            },
        }

    @app.post("/system/workers/probe")
    async def probe_workers():
        from core.repo_execution import WslRepoAdapter

        targets: list[tuple[str, object]] = []
        if csv_worker is not None:
            _router_or_adapter, distro, user, _projects = csv_worker
            targets.append(("repo", WslRepoAdapter(distro, user)))
        if active_router is not None:
            for eng, adapter in active_router.all_adapters().items():
                targets.append((eng, adapter))
        elif csv_worker is not None:
            router_or_adapter = csv_worker[0]
            if isinstance(router_or_adapter, AgentRouter):
                for eng, adapter in router_or_adapter.all_adapters().items():
                    targets.append((eng, adapter))
            else:
                eng = getattr(router_or_adapter, "engine_id", "codex")
                targets.append((eng, router_or_adapter))
        if not targets:
            return {"worker_configured": False, "results": []}

        async def _probe_one(name: str, adapter) -> dict:
            runtime = (
                "wsl"
                if name == "repo"
                else (active_router.option_runtime(name) if active_router else (infer_runtime(name) or "wsl"))
            )
            cli_family = (
                "repo"
                if name == "repo"
                else (active_router.option_cli_family(name) if active_router else (infer_cli_family(name) or name))
            )
            try:
                report = await asyncio.wait_for(adapter.probe(), timeout=30.0)
                if active_router is not None and name != "repo":
                    if name in coding_engines:
                        active_router.report("coding", name, available=True)
                    if name in review_engines:
                        active_router.report("review", name, available=True)
                elif csv_worker is not None and isinstance(csv_worker[0], AgentRouter) and name != "repo":
                    if name in coding_engines:
                        csv_worker[0].report("coding", name, available=True)
                    if name in review_engines:
                        csv_worker[0].report("review", name, available=True)
                return {
                    "engine": name,
                    "runtime": runtime,
                    "cli_family": cli_family,
                    "ok": True,
                    "uid": report.get("uid") if isinstance(report, dict) else None,
                    "version": report.get("version") if isinstance(report, dict) else None,
                    "protocol": report.get("protocol") if isinstance(report, dict) else None,
                    "error": None,
                }
            except Exception as exc:
                return {
                    "engine": name,
                    "runtime": runtime,
                    "cli_family": cli_family,
                    "ok": False,
                    "uid": None,
                    "version": None,
                    "protocol": None,
                    "error": str(exc)[:300],
                }

        results = await asyncio.gather(*[_probe_one(name, adapter) for name, adapter in targets])
        return {"worker_configured": True, "results": list(results)}

    catalog_inflight: dict[str, asyncio.Task] = {}

    @app.get("/system/windows-cli/{engine}/models")
    async def discover_windows_cli_models(engine: Literal["codex", "claude_code", "agy"]):
        from core.windows_cli_catalog import windows_cli_catalog

        task = catalog_inflight.get(engine)
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(windows_cli_catalog, engine))
            catalog_inflight[engine] = task
            task.add_done_callback(
                lambda done, key=engine: catalog_inflight.pop(key, None) if catalog_inflight.get(key) is done else None
            )
        return await asyncio.shield(task)

    @app.get("/workers")
    async def list_workers(request: Request):
        return [slot.view() for slot in request.app.state.worker_pool.slots.values()]

    @app.post("/workers", status_code=201)
    async def register_worker(body: WorkerInput, request: Request):
        if body.project_ids is not None:
            known = {project["id"] for project in await asyncio.to_thread(manager.list_projects)}
            if not set(body.project_ids) <= known:
                raise HTTPException(422, "Worker scope contains an unknown project")
        try:
            return request.app.state.worker_pool.register(body.roles, body.project_ids)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.delete("/workers/{worker_id}", status_code=202)
    async def drain_worker(worker_id: str, request: Request):
        try:
            return request.app.state.worker_pool.drain_worker(worker_id)
        except KeyError as error:
            raise HTTPException(404, "Worker is not registered") from error

    @app.post("/projects")
    def register_project(body: ProjectInput):
        path = Path(body.path)
        try:
            if not path.is_absolute() or not path.is_dir() or not (path / ".git").exists():
                raise HTTPException(422, "Path must be an absolute local Git working directory")
            return manager.register_project(body.name, path)
        except (OSError, ValueError) as error:
            raise HTTPException(422, "Project path is unavailable") from error

    @app.get("/projects")
    def list_projects():
        return manager.list_projects()

    @app.get("/projects/{project_id}/config")
    def get_project_config(project_id: str):
        try:
            config = manager.get_project_config(project_id)
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        if config is None:
            raise HTTPException(404, "Project execution config not set")
        return config

    @app.put("/projects/{project_id}/config")
    def set_project_config(project_id: str, body: ProjectConfigInput):
        try:
            return manager.set_project_config(project_id, **_config_values(project_id, body))
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    def _config_values(project_id: str, body: ProjectConfigInput):
        if not body.base_ref.startswith("refs/heads/") or body.test_command[0].startswith("-") or body.allowed_runtimes == []:
            raise HTTPException(422, "请检查基线分支、回归命令和运行环境。")
        norm_coding = normalize_target_id(body.coding_engine)
        norm_review = normalize_target_id(body.review_engine)
        win_cli_ids = {"win-codex", "win-pi", "win-claude-code", "win-agy"}
        if norm_coding in win_cli_ids:
            if (not windows_trusted_direct or norm_coding in coding_project_grants) and (
                project_id not in coding_project_grants.get(norm_coding, frozenset())
            ):
                raise HTTPException(422, f"Coding CLI {norm_coding!r} is not authorized for project {project_id!r}")
        if norm_review in {"agy", "pi"} | win_cli_ids:
            enforced_grant = (norm_review in {"agy", "pi"}) or (not windows_trusted_direct) or (norm_review in review_project_grants)
            if enforced_grant and project_id not in review_project_grants.get(norm_review, frozenset()):
                raise HTTPException(422, f"Review CLI {norm_review!r} is not authorized for project {project_id!r}")
        effective_reg_runtime = body.regression_runtime or (
            "windows" if (csv_worker is None and (windows_trusted_direct or windows_python is not None)) else "wsl"
        )
        if effective_reg_runtime == "windows":
            if windows_trusted_direct:
                if not body.test_command or not body.test_command[0].strip() or body.test_command[0].strip().startswith("-"):
                    raise HTTPException(422, "Windows trusted-direct regression requires a valid test_command executable")
            else:
                if windows_python is None:
                    raise HTTPException(422, "Windows regression requires PA_WIN_PYTHON_ROOT to be configured")
                if body.test_command[0].strip().lower() not in {"python", "python3", "python.exe", "python3.exe"}:
                    raise HTTPException(422, "Windows regression currently requires a Python test_command")
        try:
            clean_paths = list(dict.fromkeys(normalize_allowed_path(p) for p in body.allowed_paths))
            return dict(
                base_ref=body.base_ref,
                test_command=body.test_command,
                allowed_paths=clean_paths,
                coding_engine=norm_coding,
                review_engine=norm_review,
                allow_cross_runtime_fallback=body.allow_cross_runtime_fallback,
                allowed_runtimes=body.allowed_runtimes,
                regression_runtime=effective_reg_runtime,
            )
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/projects/{project_id}/plan-profiles")
    def list_project_plan_profiles(project_id: str):
        try:
            return manager.list_plan_profiles(project_id)
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error

    @app.post("/projects/{project_id}/plan-profiles", status_code=201)
    def save_project_plan_profile(project_id: str, body: PlanProfileInput):
        try:
            clean_targets = [validate_repo_relative_path(p) for p in body.default_target_files]
            clean_groups = [[validate_repo_relative_path(p) for p in grp] for grp in body.default_parallel_groups if grp]
            return manager.save_plan_profile(
                project_id,
                name=body.name,
                preset=body.preset,
                include_research=body.include_research,
                coding_engine=body.coding_engine,
                coding_mode=body.coding_mode,
                review_engine=body.review_engine,
                review_mode=body.review_mode,
                require_failing_baseline=body.require_failing_baseline,
                default_target_files=clean_targets,
                default_parallel_groups=clean_groups,
            )
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.delete("/projects/{project_id}/plan-profiles/{profile_id}")
    def delete_project_plan_profile(project_id: str, profile_id: str):
        try:
            manager.delete_plan_profile(project_id, profile_id)
            return {"deleted": True, "id": profile_id}
        except KeyError as error:
            raise HTTPException(404, str(error)) from error

    @app.get("/projects/{project_id}/structure")
    def project_structure(project_id: str, ref: str = "HEAD"):
        try:
            project = manager.get_project(project_id)
            return inspect_project_structure(Path(project["path"]), ref=ref)
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        except Exception as error:
            raise HTTPException(422, f"Unable to inspect Git structure: {error}") from error

    @app.get("/projects/{project_id}/github/metadata")
    async def github_metadata(project_id: str):
        if not await asyncio.to_thread(manager.project_exists, project_id):
            raise HTTPException(404, "Project not found")
        try:
            return await github.metadata(project_id)
        except KeyError as error:
            raise HTTPException(404, "No GitHub repository registered for project") from error
        except MetadataUnavailable as error:
            raise HTTPException(502, str(error)) from error

    def _authorized_files(project_id: str, cfg: dict) -> list[str]:
        try:
            repo = Path(manager.get_project(project_id)["path"])
            return expand_allowed_paths(repo, cfg["base_ref"], cfg["allowed_paths"])
        except Exception as error:
            raise HTTPException(422, "Unable to resolve authorized files at project base_ref") from error

    @app.get("/projects/{project_id}/authorized-files")
    def project_authorized_files(project_id: str):
        if not manager.project_exists(project_id):
            raise HTTPException(404, "Project not found")
        cfg = manager.get_project_config(project_id)
        if cfg is None:
            raise HTTPException(404, "Project execution config not set")
        return _authorized_files(project_id, cfg)

    def _resolve_plan(project_id: str, parameters: PlanParameters | RepoChangeParameters) -> dict:
        allowed_paths = None
        if isinstance(parameters, RepoChangeParameters):
            cfg = manager.get_project_config(project_id)
            if cfg is None:
                raise HTTPException(422, "Configure project base_ref, test_command, and allowed_paths first")
            allowed_paths = _authorized_files(project_id, cfg)
        return validated_plan(project_id, parameters, allowed_paths=allowed_paths)

    def _run_preflight(request: Request, project_id: str, custom_plan: CustomPlanInput,
                       cfg=None, goal="", constraints=None, workflow=None) -> dict:
        project = manager.get_project(project_id)
        defaults = manager.get_project_config(project_id)
        cfg = cfg or defaults
        pool = getattr(request.app.state, "worker_pool", None)
        worker_slots = [slot.view() for slot in pool.slots.values()] if pool is not None else []
        router_or_adapter = active_router if active_router is not None else (csv_worker[0] if csv_worker is not None else None)
        host_review_available = model is not None and review_grants.get(project_id) == model.endpoint
        report = preflight_plan(
            project_id,
            custom_plan,
            project_path=Path(project["path"]),
            project_config=cfg,
            router_or_adapter=router_or_adapter,
            worker_configured=(csv_worker is not None or bool(coding_engines)),
            host_review_available=host_review_available,
            worker_slots=worker_slots,
            review_limit=review_limit,
            windows_regression_available=(windows_python is not None or windows_trusted_direct),
            wsl_regression_available=(csv_worker is not None),
            windows_trusted_direct=windows_trusted_direct,
            goal=goal, workflow_options=workflow,
            **(constraints or TaskConstraints()).model_dump(),
        )
        host_calls = report.get("call_plan", {}).get("research", 0) + sum(
            route["role"] == "Review" and route["planned_engine"] == "host_model" for route in report["node_routes"]
        )
        if host_calls > model_call_limit:
            report["blocking"] = True
            report["valid"] = False
            report["issues"].append({"code": "research_budget", "severity": "error",
                                     "message": f"预计调研与宿主审查共需 {host_calls} 次宿主模型调用，超过上限 {model_call_limit}。请减少轮数或节点。",
                                     "node_ids": [], "edges": []})
        grants = (defaults or {}).get("allowed_paths") or []
        report["defaults_version"] = manager.config_version(defaults)
        report["additional_read_files"] = [
            path for path in report.get("read_files", []) if not any(path_matches_scope(path, rule) for rule in grants)
        ]
        return report

    def _resolve_custom_plan(request: Request, project_id: str, custom_plan: CustomPlanInput, **options) -> tuple[dict, dict]:
        report = _run_preflight(request, project_id, custom_plan, **options)
        if report["blocking"] or report["plan"] is None:
            detail = "; ".join(item["message"] for item in report["issues"]) or "Plan preflight failed"
            raise HTTPException(422, detail)
        return report["plan"], report

    @app.post("/plans/preflight")
    def preflight_plan_endpoint(body: PreflightInput, request: Request):
        if not manager.project_exists(body.project_id):
            raise HTTPException(404, "Project not found")
        cfg = _config_values(body.project_id, body.execution_config) if body.execution_config else None
        return _run_preflight(request, body.project_id, body, cfg=cfg, goal=body.goal, constraints=body.constraints, workflow=body.workflow)

    @app.post("/plans/analyze")
    async def analyze_task_endpoint(body: TaskAnalyzeInput):
        project = await asyncio.to_thread(manager.get_project, body.project_id)
        if project is None:
            raise HTTPException(404, "Project not found")
        cfg = await asyncio.to_thread(manager.get_project_config, body.project_id)
        ref = cfg["base_ref"] if cfg is not None else "HEAD"
        try:
            structure = await asyncio.to_thread(
                inspect_project_structure, Path(project["path"]), ref=ref, limit=300,
            )
        except Exception:
            structure = None

        caps = system_capabilities()
        recalled = await asyncio.to_thread(
            memory.recall_for_event,
            body.project_id,
            event="plan",
            paths=[],
            keywords=[body.title or "", body.goal],
        )
        guards = await asyncio.to_thread(memory.active_guards, body.project_id)

        model_answer: str | None = None
        model_fallback_reason: str | None = None
        if body.use_model:
            model_structure = None
            if cfg and structure:
                visible = [path for path in structure["files"]
                           if any(path_matches_scope(path, rule) for rule in cfg["allowed_paths"])]
                model_structure = {"files": visible, "directories": [
                    d for d in structure["directories"] if any(p.startswith(d) for p in visible)
                ]}
            instructions, payload = build_analysis_model_prompt(
                project_name=project["name"],
                goal=body.goal,
                structure=model_structure,
                coding_engines=caps["coding_engines"],
                review_engines=caps["review_engines"],
            )
            saved_chat = None
            try:
                saved_chat = await asyncio.to_thread(chat_settings.load)
            except Exception:
                saved_chat = None
            if saved_chat is not None:
                adapter = ResponsesModel(saved_chat.base_url, saved_chat.model_name, saved_chat.api_key)
                try:
                    model_answer = await asyncio.wait_for(adapter.ask(instructions, payload), timeout=12.0)
                except asyncio.TimeoutError:
                    model_fallback_reason = "对话模型响应超时，已使用本地仓库智能分析"
                except ModelError as err:
                    model_fallback_reason = f"对话模型暂不可用（{err}），已使用本地仓库智能分析"
                finally:
                    await adapter.close()
            elif model is not None:
                try:
                    model_answer = await asyncio.wait_for(model.ask(instructions, payload), timeout=12.0)
                except asyncio.TimeoutError:
                    model_fallback_reason = "宿主模型响应超时，已使用本地仓库智能分析"
                except ModelError as err:
                    model_fallback_reason = f"宿主模型暂不可用（{err}），已使用本地仓库智能分析"

        preliminary = analyze_task_request(
            project_id=body.project_id,
            project_name=project["name"],
            goal=body.goal,
            title=body.title,
            structure=structure,
            project_config=cfg,
            execution_options=caps["execution_options"],
            coding_engines=caps["coding_engines"],
            review_engines=caps["review_engines"],
            regression_runtimes=caps["regression_runtimes"],
            windows_trusted_direct=caps["windows_trusted_direct"],
            review_limit=review_limit,
            recalled_memories=recalled,
            guard_hints=evaluate_plan_guards(guards, (structure or {}).get("files", [])[:300]),
            model_answer=model_answer,
            model_fallback_reason=model_fallback_reason,
            **body.constraints.model_dump(),
        )
        # Re-evaluate guard hints strictly for the recommended target_files.
        preliminary["guard_hints"] = evaluate_plan_guards(guards, preliminary["target_files"])
        return preliminary

    @app.post("/plans/generate")
    async def generate_plan(body: PlanGenerateInput, request: Request):
        if not await asyncio.to_thread(manager.project_exists, body.project_id):
            raise HTTPException(404, "Project not found")
        if (body.execution_config or body.workflow != WorkflowOptions()) and getattr(request.state, "mcp", False):
            raise HTTPException(403, "MCP cannot grant task execution settings")
        cfg = (_config_values(body.project_id, body.execution_config) if body.execution_config
               else await asyncio.to_thread(manager.get_project_config, body.project_id))
        if cfg is None:
            raise HTTPException(422, "Configure project base_ref, test_command, and allowed_paths first")
        allowed_paths = await asyncio.to_thread(_authorized_files, body.project_id, cfg)
        if body.workflow.operations:
            allowed_paths = list(dict.fromkeys(allowed_paths + body.workflow.additions))
            targets = list(dict.fromkeys((body.target_files or []) + body.workflow.removals + body.workflow.additions))
            body = body.model_copy(update={"target_files": targets, "use_model": False})
        model_answer = None
        readonly_plan = body.preset == "research_only" or is_readonly_goal(body.goal)
        # A preview may propose extra grants. Do not send those paths to a planner.
        defaults = await asyncio.to_thread(manager.get_project_config, body.project_id)
        may_send_paths = defaults and cfg["base_ref"] == defaults["base_ref"] and all(
            any(path_matches_scope(p, scope) for scope in defaults["allowed_paths"])
            for p in allowed_paths + (body.target_files or [])
        )
        if body.use_model and model is not None and not readonly_plan and may_send_paths:
            project = await asyncio.to_thread(manager.get_project, body.project_id)
            allowed_set = set(allowed_paths)
            try:
                structure = await asyncio.to_thread(
                    inspect_project_structure, Path(project["path"]), ref=cfg["base_ref"],
                )
                files_preview = [path for path in structure["files"] if path in allowed_set][:60]
            except Exception:
                files_preview = allowed_paths[:60]
            prompt_payload = json.dumps({
                "project_id": body.project_id,
                "title": body.title,
                "goal": body.goal,
                "allowed_paths": allowed_paths,
                "target_files": body.target_files or [],
                "project_files": files_preview,
                "require_failing_baseline": body.require_failing_baseline,
            }, ensure_ascii=False)
            instructions = (
                "Generate an editable multi-step DAG execution plan as strict JSON matching CustomPlanInput: "
                "{project_id, template:'multi_step', target_files, require_failing_baseline, "
                "nodes:[{id, role:'Research'|'Coding'|'Review', depends_on:[], input, artifact, acceptance, target_files:[]}]}. "
                "Use only paths from allowed_paths. Allow at most one final Review node, and converge multiple Coding nodes through one merge_candidates=true node. "
                "Return only JSON without prose."
            )
            try:
                model_answer = await model.ask(instructions, prompt_payload)
            except ModelError:
                model_answer = None
        try:
            plan = generate_editable_plan(
                body.project_id,
                body.goal,
                allowed_paths=allowed_paths,
                target_files=body.target_files,
                require_failing_baseline=body.require_failing_baseline,
                model_answer=model_answer,
                preset=body.preset,
                parallel_groups=body.parallel_groups,
                coding_engine=body.coding_engine,
                coding_engine_mode=body.coding_engine_mode,
                review_engine=body.review_engine,
                review_engine_mode=body.review_engine_mode,
            )
        except (ValueError, ValidationError, PlanValidationError) as error:
            if model_answer is not None:
                try:
                    plan = generate_editable_plan(
                        body.project_id,
                        body.goal,
                        allowed_paths=allowed_paths,
                        target_files=body.target_files,
                        require_failing_baseline=body.require_failing_baseline,
                        preset=body.preset,
                        parallel_groups=body.parallel_groups,
                        coding_engine=body.coding_engine,
                        coding_engine_mode=body.coding_engine_mode,
                        review_engine=body.review_engine,
                        review_engine_mode=body.review_engine_mode,
                    )
                except (ValueError, ValidationError) as fallback_error:
                    raise HTTPException(422, str(fallback_error)) from fallback_error
            else:
                raise HTTPException(422, str(error)) from error
        custom_plan_obj = CustomPlanInput.model_validate({
            "project_id": plan["project_id"],
            "template": "multi_step",
            "target_files": plan["target_files"],
            "require_failing_baseline": plan["require_failing_baseline"],
            "nodes": plan["nodes"],
        })
        constraints = TaskConstraints(
            readonly=readonly_plan or bool(plan.get("conflicts")),
            write_limit=body.target_files or ([p for group in body.parallel_groups for p in group] if body.parallel_groups else None),
            require_failure=body.require_failing_baseline,
        )
        preflight = await asyncio.to_thread(_run_preflight, request, body.project_id, custom_plan_obj,
                                            cfg, body.goal, constraints, body.workflow)
        preflight["conflicts"] = plan.get("conflicts", [])
        recalled = await asyncio.to_thread(
            memory.recall_for_event,
            body.project_id,
            event="plan",
            paths=plan["target_files"],
            keywords=[body.title, body.goal],
        )
        guards = await asyncio.to_thread(memory.active_guards, body.project_id)
        guard_hints = evaluate_plan_guards(guards, plan["target_files"])
        return {
            "draft": {
                "project_id": body.project_id,
                "title": body.title,
                "goal": body.goal,
                "submission_key": uuid4().hex,
                "custom_plan": custom_plan_obj.model_dump(exclude_none=True),
                "constraints": constraints.model_dump(),
                "expected_base": preflight.get("base_commit"),
                "expected_defaults": preflight.get("defaults_version"),
                "execution_config": body.execution_config,
                "workflow": body.workflow.model_dump(),
            },
            "plan": plan,
            "preflight": preflight,
            "recalled_memories": recalled,
            "guard_hints": guard_hints,
        }

    @app.post("/plans/validate")
    def validate_plan_endpoint(body: CustomPlanInput, request: Request):
        if not manager.project_exists(body.project_id):
            raise HTTPException(404, "Project not found")
        plan, preflight = _resolve_custom_plan(request, body.project_id, body)
        return {"plan": plan, "preflight": preflight}

    @app.post("/chat/drafts")
    def create_draft(body: DraftInput):
        if not manager.project_exists(body.project_id):
            raise HTTPException(404, "Project not found")
        plan = _resolve_plan(body.project_id, body.plan_parameters)
        return {"draft": body.model_dump() | {"submission_key": uuid4().hex}, "plan": plan}

    @app.post("/tasks", status_code=201)
    def submit_task(body: TaskInput, response: Response, request: Request):
        modes = sum(bool(x) for x in (body.model_plan, body.plan_parameters is not None, body.custom_plan is not None))
        if modes > 1:
            raise HTTPException(422, "Choose at most one of plan_parameters, custom_plan, or model_plan")
        if (body.plan_parameters or body.custom_plan) and not manager.project_exists(body.project_id):
            raise HTTPException(404, "Project not found")
        if getattr(request.state, "mcp", False) and (body.execution_config or body.save_as_default or body.workflow != WorkflowOptions()):
            raise HTTPException(403, "MCP cannot grant task execution settings")
        if body.workflow != WorkflowOptions() and not body.custom_plan:
            raise HTTPException(422, "扩展设置需要编排计划。")
        if body.workflow.removals and not body.confirm_removals:
            raise HTTPException(422, "请复核原路径并明确确认删除或重命名。")
        override = _config_values(body.project_id, body.execution_config) if body.execution_config else None
        if body.save_as_default and not override:
            raise HTTPException(422, "保存项目默认配置需要提供任务配置。")
        report = {}
        if body.custom_plan is not None:
            plan, report = _resolve_custom_plan(request, body.project_id, body.custom_plan,
                                                 cfg=override, goal=body.goal, constraints=body.constraints, workflow=body.workflow)
        elif isinstance(body.plan_parameters, RepoChangeParameters):
            generated = validated_plan(body.project_id, body.plan_parameters)
            plan, report = _resolve_custom_plan(request, body.project_id,
                CustomPlanInput.model_validate({**generated, "template": "multi_step"}),
                cfg=override, goal=body.goal, constraints=body.constraints, workflow=body.workflow)
        elif body.plan_parameters is not None:
            plan = _resolve_plan(body.project_id, body.plan_parameters)
        else:
            plan = None
        if not report and (override or (body.constraints.readonly and (plan or body.model_plan))):
            raise HTTPException(422, "执行模板与任务约束不符。")
        try:
            task, created = manager.submit(body.project_id, body.submission_key, body.title, body.goal,
                                           plan=plan, model_plan=body.model_plan, execution_config=override,
                                           save_as_default=body.save_as_default, trusted_direct=windows_trusted_direct,
                                           expected_defaults=body.expected_defaults or report.get("defaults_version"),
                                           expected_base=body.expected_base or report.get("base_commit"))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        except Conflict as error:
            raise HTTPException(409, str(error)) from error
        if not created:
            response.status_code = 200
        return task

    @app.get("/tasks")
    def list_tasks(limit: Annotated[int, Query(ge=1, le=500)] = 100, project_id: ShortText | None = None):
        if project_id is not None and not manager.project_exists(project_id):
            raise HTTPException(404, "Project not found")
        return manager.list_tasks(limit, project_id)

    @app.post("/tasks/observe-batch")
    def observe_task_batch(body: BatchObserveInput):
        try:
            return observe_batch(manager, body.task_ids, max_bytes=body.max_bytes, offset=body.offset)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/tasks/{task_id}")
    def get_task(task_id: str):
        try:
            return manager.get_task(task_id)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error

    @app.get("/tasks/{task_id}/observe")
    def observe_single_task(task_id: str, max_bytes: Annotated[int, Query(ge=512, le=65536)] = 8192):
        try:
            return observe_task(manager, task_id, max_bytes=max_bytes)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/tasks/{task_id}/events")
    def get_events(task_id: str, after: Annotated[int, Query(ge=0, le=2**63-1)] = 0,
                   limit: Annotated[int, Query(ge=1, le=500)] = 100):
        try:
            return manager.events(task_id, after, limit)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error

    def event_stream(request, after, read_events, task_id=None):
        last_header = request.headers.get("last-event-id", "").strip()
        if last_header and (not re.fullmatch(r"[0-9]{1,19}", last_header) or int(last_header) > 2**63-1):
            raise HTTPException(422, "Invalid Last-Event-ID")
        cursor = max(after, int(last_header)) if last_header else after

        async def event_generator():
            nonlocal cursor
            while not await request.is_disconnected():
                changed = signal.event
                terminal = task_id is not None and (
                    await asyncio.to_thread(manager.get_task, task_id)
                )["status"] in TERMINAL
                batch = await asyncio.to_thread(read_events, cursor, 100)
                if batch:
                    for ev in batch:
                        cursor = ev["sequence"]
                        payload = json.dumps(ev, ensure_ascii=False)
                        yield f"id: {cursor}\nevent: {ev['kind']}\ndata: {payload}\n\n"
                    continue
                if terminal:
                    yield ": terminal\n\n"
                    break
                if not await signal.wait(changed, 1):
                    yield ": keepalive\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/tasks/{task_id}/events/stream")
    async def stream_events(task_id: str, request: Request,
                            after: Annotated[int, Query(ge=0, le=2**63-1)] = 0):
        try:
            await asyncio.to_thread(manager.get_task, task_id)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error
        return event_stream(request, after, lambda cursor, limit: manager.events(task_id, cursor, limit), task_id)

    @app.get("/projects/{project_id}/events")
    def list_project_events(project_id: str, after: Annotated[int, Query(ge=0, le=2**63-1)] = 0,
                            limit: Annotated[int, Query(ge=1, le=500)] = 100, latest: bool = False):
        if not manager.project_exists(project_id):
            raise HTTPException(404, "Project not found")
        return manager.project_events(project_id, after, limit, latest=latest)

    @app.get("/projects/{project_id}/events/stream")
    async def stream_project_events(project_id: str, request: Request,
                                    after: Annotated[int, Query(ge=0, le=2**63-1)] = 0):
        if not await asyncio.to_thread(manager.project_exists, project_id):
            raise HTTPException(404, "Project not found")
        return event_stream(request, after, lambda cursor, limit: manager.project_events(project_id, cursor, limit))

    @app.get("/approvals")
    def list_approvals(request: Request, limit: Annotated[int, Query(ge=1, le=500)] = 100,
                       include_evidence: bool = True):
        if not getattr(request.state, "mcp", False):
            return manager.list_approvals(limit, include_evidence=include_evidence)
        approvals = manager.list_approvals(limit)
        return [
            {key: item[key] for key in ("id", "task_id", "task_title", "task_status", "target", "decision", "receipt")}
            | {"evidence": {key: item["evidence"].get(key)
                            for key in ("coding_executor", "review_executor")}}
            for item in approvals
        ]

    @app.post("/api/memory/cloud/login")
    def cloud_memory_login():
        if cloud_memory is None:
            raise HTTPException(503, "AISoulKeeper is not configured")
        try:
            return {"output": cloud_memory.login()}
        except CloudMemoryTimeout as error:
            raise HTTPException(504, str(error)) from error
        except CloudMemoryError as error:
            raise HTTPException(502, str(error)) from error

    @app.post("/api/memory/write", status_code=201)
    def memory_write(body: MemoryWriteInput):
        try:
            return memory.write(**body.model_dump())
        except MemoryConflict as error:
            raise HTTPException(409, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.post("/api/memory/update")
    def memory_update(body: MemoryUpdateInput):
        try:
            return memory.update(
                body.id, title=body.title, content=body.content, tags=body.tags,
                credibility=body.credibility, source=body.source, evidence_ref=body.evidence_ref,
                trigger_events=body.trigger_events, path_patterns=body.path_patterns,
                guard_spec=body.guard_spec,
            )
        except KeyError as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/api/memory/archive")
    def memory_archive(body: MemoryArchiveInput):
        try:
            return memory.archive(body.id)
        except MemoryConflict as error:
            raise HTTPException(409, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, str(error)) from error

    @app.post("/api/memory/search")
    def memory_search(body: MemorySearchInput):
        try:
            return memory.search(**body.model_dump())
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.post("/api/memory/recall")
    def memory_recall(body: MemoryRecallInput):
        try:
            items = memory.recall_for_event(
                body.project_id,
                event=body.event,
                paths=body.paths,
                keywords=body.keywords,
                limit=body.limit,
            )
            guard_hints = evaluate_plan_guards(memory.active_guards(body.project_id), body.paths)
            return {"memories": items, "guard_hints": guard_hints}
        except KeyError as error:
            raise HTTPException(404, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/api/memory/project/{project_id}")
    def memory_by_project(project_id: str, include_archived: bool = False):
        try:
            return memory.list_by_project(project_id, include_archived=include_archived)
        except KeyError as error:
            raise HTTPException(404, str(error)) from error

    @app.get("/api/memory/{memory_id}")
    def memory_get(memory_id: str):
        try:
            return memory.get(memory_id)
        except KeyError as error:
            raise HTTPException(404, str(error)) from error

    @app.get("/tasks/{task_id}/summary")
    def task_summary(task_id: str, include_evidence: bool = True):
        try:
            return manager.summary(task_id, include_evidence=include_evidence)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error

    @app.get("/tasks/{task_id}/artifacts/{attempt_id}")
    def task_artifact(task_id: str, attempt_id: str):
        try:
            return manager.task_artifact(task_id, attempt_id)
        except KeyError as error:
            raise HTTPException(404, "Artifact not found") from error

    @app.post("/tasks/{task_id}/memory-drafts")
    def extract_task_memory_drafts(task_id: str):
        try:
            task = manager.get_task(task_id)
            summary = manager.summary(task_id)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error
        try:
            return {"drafts": extract_memory_drafts(task, summary)}
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/tasks/{task_id}/approval")
    def approval(task_id: str, approval_id: ShortText | None = None):
        try:
            return manager.approval(task_id, approval_id)
        except KeyError as error:
            raise HTTPException(404, "Task or approval not found") from error

    @app.post("/tasks/{task_id}/approvals/{approval_id}")
    def decide_approval(task_id: str, approval_id: str, body: ApprovalInput):
        try:
            return manager.decide_approval(
                task_id, approval_id, body.decision, body.comment,
                rerun_nodes=body.rerun_nodes,
            )
        except KeyError as error:
            raise HTTPException(404, "Task or approval not found") from error
        except Conflict as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.post("/tasks/prune")
    def prune_tasks(body: TaskPruneInput):
        try:
            return manager.prune_tasks(
                statuses=tuple(body.statuses),
                project_id=body.project_id,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.delete("/tasks/{task_id}")
    def delete_task(task_id: str):
        try:
            return manager.delete_task(task_id)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error
        except Conflict as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/tasks/{task_id}/{action}")
    def control_task(task_id: str, action: Literal["pause", "resume", "cancel", "retry"]):
        try:
            return manager.control(task_id, action)
        except KeyError as error:
            raise HTTPException(404, "Task not found") from error
        except Conflict as error:
            raise HTTPException(409, str(error)) from error

    if frontend_dist.is_dir():
        assets_dir = frontend_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/")
        @app.get("/index.html")
        def workbench_index():
            return FileResponse(str(frontend_dist / "index.html"))

    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("core.api:create_app", factory=True, host="127.0.0.1",
                port=service_port(), proxy_headers=False)
