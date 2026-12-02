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
from core.memory_gateway import MemoryGateway
from core.memory_guard import evaluate_plan_guards
from core.model_adapter import ModelError, ResponsesModel
from core.codex_adapter import DEFAULT_CODEX_VERSION, CleanupUnconfirmed, CodexAdapter
from core.external_review_adapter import ExternalReviewAdapter
from core.github_metadata import GitHubMetadata, MetadataUnavailable
from core.orchestrator import (
    AnyPlanParameters,
    CustomPlanInput,
    PlanParameters,
    PlanValidationError,
    RepoChangeParameters,
    build_plan,
    generate_editable_plan,
    validate_and_order_plan,
)
from core.plan_preflight import preflight_plan
from core.project_inspector import inspect_project_structure, validate_repo_relative_path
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


class TaskFields(BaseModel):
    project_id: ShortText
    title: ShortText
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20000)]


class DraftInput(TaskFields):
    plan_parameters: AnyPlanParameters


class PlanGenerateInput(TaskFields):
    model_config = ConfigDict(extra="forbid")

    target_files: list[ShortText] | None = None
    require_failing_baseline: bool = False
    use_model: bool = False
    preset: Literal["standard", "parallel", "research_standard"] = "standard"
    parallel_groups: list[list[ShortText]] | None = None
    coding_engine: ShortText | None = None
    coding_engine_mode: Literal["auto", "prefer", "lock"] | None = None
    review_engine: ShortText | None = None
    review_engine_mode: Literal["auto", "prefer", "lock"] | None = None


class TaskInput(TaskFields):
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
    token = os.environ.get("PA_SESSION_TOKEN", "")
    if not token:
        raise RuntimeError("PA_SESSION_TOKEN is required")
    mcp_token = os.environ.get("PA_MCP_TOKEN", "").strip()
    if mcp_token and hmac.compare_digest(mcp_token.encode(), token.encode()):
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
                          project_max_active=project_max_active)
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
    extra_reviewers: list[ExternalReviewAdapter] = []
    review_cli_projects = object_setting("PA_REVIEW_CLI_PROJECTS")
    if (review_cli_projects.keys() - {"agy", "pi"} or not all(
        isinstance(projects, list) and all(isinstance(item, str) and bool(item.strip()) for item in projects)
        for projects in review_cli_projects.values()
    )):
        raise ValueError("PA_REVIEW_CLI_PROJECTS must map agy or pi to lists of authorized project IDs")
    review_project_grants = {engine: frozenset(item.strip() for item in ids) for engine, ids in review_cli_projects.items()}
    review_probe_timeout = integer_setting("PA_REVIEW_PROBE_TIMEOUT_SECONDS", 20, 2)
    coding_engines, review_engines = [], []
    cross_engine_review = True
    worker_distro = os.environ.get("PA_WSL_WORKER_DISTRO")
    worker_user = os.environ.get("PA_WSL_WORKER_USER")
    worker_projects = object_setting("PA_CSV_WORKER_PROJECTS")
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
                ))
        if os.environ.get("PA_WSL_CLAUDE_ENABLED") == "1":
            claude_version = os.environ.get("PA_WSL_CLAUDE_VERSION", DEFAULT_CLAUDE_VERSION)
            adapters.append(ClaudeCodeAdapter(worker_distro, worker_user, expected_version=claude_version))
        default_review_order = ",".join(["claude_code", "codex", *(item.engine_id for item in extra_reviewers)])
        coding_order = tuple(e.strip() for e in os.environ.get("PA_CODING_ENGINES", "codex,claude_code").split(",") if e.strip())
        review_order = tuple(e.strip() for e in os.environ.get("PA_REVIEW_ENGINES", default_review_order).split(",") if e.strip())
        extra_reviewers = [item for item in extra_reviewers if item.engine_id in review_order]
        policy = RoutePolicy(coding_order=coding_order, review_order=review_order)
        if len(adapters) > 1:
            router = AgentRouter(
                adapters, policy=policy,
            )
            csv_worker = (router, worker_distro, worker_user, worker_projects)
            coding_engines, review_engines = router.configured_role_engines()
            cross_engine_review = router.policy.require_cross_engine_review
        else:
            csv_worker = (codex_adapter, worker_distro, worker_user, worker_projects)
            coding_engines = ["codex"]
    default_worker = csv_worker
    default_role_engines = coding_engines, review_engines

    async def verify_reviewer(adapter):
        await adapter.probe()
        await adapter.verify_synthetic_review()

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal csv_worker, coding_engines, review_engines
        signal.bind()
        manager.migrate()
        try:
            if extra_reviewers:
                csv_worker = default_worker
                coding_engines, review_engines = default_role_engines
                probes = await asyncio.gather(
                    *(asyncio.wait_for(verify_reviewer(item), timeout=review_probe_timeout) for item in extra_reviewers),
                    return_exceptions=True,
                )
                verified = {}
                for item, result in zip(extra_reviewers, probes, strict=True):
                    if isinstance(result, CleanupUnconfirmed):
                        logger.error("Review CLI %s startup verification left unconfirmed cleanup", item.engine_id)
                        raise result
                    if isinstance(result, (OSError, RuntimeError, TimeoutError, ValueError)):
                        logger.warning("Review CLI %s did not pass startup verification (%s)",
                                       item.engine_id, type(result).__name__)
                        continue
                    if isinstance(result, BaseException):
                        raise result
                    verified[item.engine_id] = item
                if verified:
                    router = AgentRouter(adapters, policy=policy, review_adapters=verified,
                                         review_project_grants=review_project_grants)
                    csv_worker = (router, worker_distro, worker_user, worker_projects)
                    coding_engines, review_engines = router.configured_role_engines()
            async with asyncio.TaskGroup() as group:
                pool = WorkerPool(group, manager, signal, step_seconds=step_seconds,
                                  lease_seconds=lease_seconds, model=model, review_grants=review_grants,
                                  model_call_limit=model_call_limit, memory_grants=memory_grants,
                                  csv_worker=csv_worker)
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
        if not hmac.compare_digest(supplied, f"Bearer {token}".encode()):
            return JSONResponse({"detail": "Invalid session token"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/system/capabilities")
    def system_capabilities():
        return {
            "worker_configured": csv_worker is not None,
            "available_engines": list(dict.fromkeys(coding_engines + review_engines)),
            "coding_engines": coding_engines,
            "review_engines": review_engines,
            "review_cli_projects": {engine: sorted(review_project_grants[engine]) for engine in review_engines
                                    if engine in review_project_grants},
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
        if body.review_engine in {"agy", "pi"} and project_id not in review_project_grants.get(body.review_engine, frozenset()):
            raise HTTPException(422, f"Review CLI {body.review_engine!r} is not authorized for project {project_id!r}")
        try:
            clean_paths = [validate_repo_relative_path(p) for p in body.allowed_paths]
            return manager.set_project_config(
                project_id,
                base_ref=body.base_ref,
                test_command=body.test_command,
                allowed_paths=clean_paths,
                coding_engine=body.coding_engine,
                review_engine=body.review_engine,
            )
        except KeyError as error:
            raise HTTPException(404, "Project not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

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

    def _resolve_plan(project_id: str, parameters: PlanParameters | RepoChangeParameters) -> dict:
        allowed_paths = None
        if isinstance(parameters, RepoChangeParameters):
            cfg = manager.get_project_config(project_id)
            if cfg is None:
                raise HTTPException(422, "Configure project base_ref, test_command, and allowed_paths first")
            allowed_paths = cfg["allowed_paths"]
        return validated_plan(project_id, parameters, allowed_paths=allowed_paths)

    def _run_preflight(request: Request, project_id: str, custom_plan: CustomPlanInput) -> dict:
        project = manager.get_project(project_id)
        cfg = manager.get_project_config(project_id)
        pool = getattr(request.app.state, "worker_pool", None)
        worker_slots = [slot.view() for slot in pool.slots.values()] if pool is not None else []
        router_or_adapter = csv_worker[0] if csv_worker is not None else None
        host_review_available = model is not None and review_grants.get(project_id) == model.endpoint
        return preflight_plan(
            project_id,
            custom_plan,
            project_path=Path(project["path"]),
            project_config=cfg,
            router_or_adapter=router_or_adapter,
            worker_configured=csv_worker is not None,
            host_review_available=host_review_available,
            worker_slots=worker_slots,
            review_limit=review_limit,
        )

    def _resolve_custom_plan(request: Request, project_id: str, custom_plan: CustomPlanInput) -> tuple[dict, dict]:
        cfg = manager.get_project_config(project_id)
        if cfg is None:
            raise HTTPException(422, "Configure project base_ref, test_command, and allowed_paths first")
        report = _run_preflight(request, project_id, custom_plan)
        if report["blocking"] or report["plan"] is None:
            detail = "; ".join(item["message"] for item in report["issues"]) or "Plan preflight failed"
            raise HTTPException(422, detail)
        return report["plan"], report

    @app.post("/plans/preflight")
    def preflight_plan_endpoint(body: CustomPlanInput, request: Request):
        if not manager.project_exists(body.project_id):
            raise HTTPException(404, "Project not found")
        return _run_preflight(request, body.project_id, body)

    @app.post("/plans/generate")
    async def generate_plan(body: PlanGenerateInput, request: Request):
        if not await asyncio.to_thread(manager.project_exists, body.project_id):
            raise HTTPException(404, "Project not found")
        cfg = await asyncio.to_thread(manager.get_project_config, body.project_id)
        if cfg is None:
            raise HTTPException(422, "Configure project base_ref, test_command, and allowed_paths first")
        model_answer = None
        if body.use_model and model is not None:
            project = await asyncio.to_thread(manager.get_project, body.project_id)
            try:
                structure = await asyncio.to_thread(inspect_project_structure, Path(project["path"]))
                files_preview = structure["files"][:60]
            except Exception:
                files_preview = cfg["allowed_paths"]
            prompt_payload = json.dumps({
                "project_id": body.project_id,
                "title": body.title,
                "goal": body.goal,
                "allowed_paths": cfg["allowed_paths"],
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
                allowed_paths=cfg["allowed_paths"],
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
                        allowed_paths=cfg["allowed_paths"],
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
        preflight = await asyncio.to_thread(_run_preflight, request, body.project_id, custom_plan_obj)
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
        if body.custom_plan is not None:
            plan, _ = _resolve_custom_plan(request, body.project_id, body.custom_plan)
        elif body.plan_parameters is not None:
            plan = _resolve_plan(body.project_id, body.plan_parameters)
        else:
            plan = None
        try:
            task, created = manager.submit(body.project_id, body.submission_key, body.title, body.goal,
                                           plan=plan, model_plan=body.model_plan)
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
            return manager.decide_approval(task_id, approval_id, body.decision, body.comment)
        except KeyError as error:
            raise HTTPException(404, "Task or approval not found") from error
        except Conflict as error:
            raise HTTPException(409, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.post("/tasks/{task_id}/{action}")
    def control_task(task_id: str, action: Literal["pause", "resume", "cancel"]):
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
