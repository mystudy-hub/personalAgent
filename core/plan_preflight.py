"""Unified pre-submission route validation and delivery preview for multi-step DAG plans."""

import json
from pathlib import Path
import subprocess
from typing import Any

from core.agent_router import AgentRouter, resolve_engine_mode
from core.execution_options import infer_cli_family, infer_runtime, normalize_target_id
from core.git_delivery import read_delivery_ref
from core.git_snapshot import read_source_files
from core.orchestrator import CustomPlanInput, PlanValidationError, validate_and_order_plan
from core.project_inspector import expand_target_scope, inspect_project_structure
from core.workflow_options import WorkflowOptions
from core.task_constraints import check_task_constraints, write_scopes


def _issue(
    code: str,
    severity: str,
    message: str,
    *,
    node_ids: list[str] | None = None,
    edges: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "message": message,
        "node_ids": list(dict.fromkeys(node_ids or [])),
        "edges": list(edges or []),
    }


def _npm_script(command):
    """Resolve common npm invocations only. Workspace-specific routing belongs to npm."""
    if not command or command[0].replace("\\", "/").split("/")[-1].lower() not in {"npm", "npm.cmd", "npm.exe"}:
        return None
    args = command[1:]
    prefix = ""
    positional = []
    while args:
        word, *args = args
        if word == "--":
            break
        if word == "--prefix" and args:
            prefix, *args = args
        elif word.startswith("--prefix="):
            prefix = word.partition("=")[2]
        elif word in ("--offline", "--silent", "-s", "--if-present"):
            continue
        elif word.startswith("-"):
            return None
        else:
            positional.append(word)
    if positional[:1] in (["test"], ["t"], ["tst"]):
        script = "test"
    elif positional[:1] in (["run"], ["run-script"]) and len(positional) > 1:
        script = positional[1]
    else:
        return None
    prefix = prefix.replace("\\", "/").removeprefix("./").rstrip("/")
    return ("package.json" if prefix in ("", ".") else prefix + "/package.json", script)


def _npm_problem(repo, base_commit, allowed_paths, command):
    target = _npm_script(command)
    if not target:
        return None
    path, script = target
    if path not in allowed_paths:
        return f"npm 验证需要授权基线文件 {path}。"
    try:
        item, = read_source_files(repo, base_commit, {path})
        manifest = json.loads(item.data)
    except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
        return f"无法读取或解析基线中的 {path}。"
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    entry = scripts.get(script) if isinstance(scripts, dict) else None
    if not isinstance(entry, str) or not entry.strip():
        return f"基线中的 {path} 未定义脚本 {script}，请调整验证命令。"
    return None


def preflight_plan(
    project_id: str,
    raw_plan: CustomPlanInput,
    *,
    project_path: Path,
    project_config: dict | None,
    router_or_adapter: Any = None,
    worker_configured: bool = False,
    host_review_available: bool = False,
    worker_slots: list[dict] | None = None,
    review_limit: int = 2,
    windows_regression_available: bool = False,
    wsl_regression_available: bool | None = None,
    windows_trusted_direct: bool = False,
    goal: str = "",
    readonly: bool = False,
    write_limit: list[str] | None = None,
    require_failure: bool = False,
    workflow_options: WorkflowOptions | None = None,
) -> dict[str, Any]:
    """Validate DAG topology, engine modes, cross-engine review feasibility, base_ref, and worker coverage."""
    options = workflow_options or WorkflowOptions()
    issues: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    allowed_paths = project_config["allowed_paths"] if project_config is not None else None
    base_ref = project_config["base_ref"] if project_config is not None else None
    base_commit: str | None = None

    if project_config is None:
        issues.append(_issue(
            "project_config_missing",
            "error",
            "Project execution config (base_ref, test_command, allowed_paths) is not set",
        ))
    else:
        try:
            base_commit = read_delivery_ref(project_path, base_ref)
        except Exception:
            base_commit = None
        if not base_commit:
            issues.append(_issue(
                "missing_base_ref",
                "error",
                f"Configured base_ref {base_ref!r} does not exist in repository",
            ))

        elif allowed_paths is not None:
            try:
                tracked = inspect_project_structure(project_path, base_commit, limit=None)["files"]
                allowed_paths = expand_target_scope(allowed_paths, tracked)
            except Exception:
                allowed_paths = []
                issues.append(_issue("invalid_allowed_paths", "error",
                                     "基线读取清单包含不存在的文件或目录。新路径请在文件操作中单独授权。"))

    eligible = allowed_paths + options.additions if allowed_paths else allowed_paths
    ordered_plan: dict | None = None
    try:
        ordered_plan = validate_and_order_plan(project_id, raw_plan, allowed_paths=eligible)
    except PlanValidationError as error:
        for item in error.issues:
            issues.append(_issue(
                item.get("code", "plan_validation_error"),
                "error",
                item.get("message", str(error)),
                node_ids=item.get("node_ids"),
                edges=item.get("edges"),
            ))
    except ValueError as error:
        issues.append(_issue("plan_validation_error", "error", str(error)))

    if ordered_plan is None:
        return {
            "valid": False,
            "blocking": True,
            "issues": issues,
            "warnings": warnings,
            "plan": None,
            "node_routes": [],
            "delivery_preview": None,
        }

    if allowed_paths:
        try:
            if options != WorkflowOptions() and base_commit:
                options.validate_plan(project_path, base_commit, allowed_paths, ordered_plan)
                # Keep pre-upgrade submission keys idempotent when no new limit was specified.
                ordered_plan["workflow"] = options.model_dump(
                    exclude={"max_model_calls"} if options.max_model_calls is None else set(),
                )
            check_task_constraints(goal, ordered_plan, eligible, readonly=readonly,
                                   write_limit=write_limit, require_failure=require_failure)
        except ValueError as error:
            issues.append(_issue("task_constraint_conflict", "error", str(error)))
    nodes = ordered_plan["nodes"]
    write_coding_nodes = [n for n in nodes if n["role"] == "Coding" and not n.get("merge_candidates")]
    merge_nodes = [n for n in nodes if n.get("merge_candidates")]
    review_nodes = [n for n in nodes if n["role"] == "Review"]
    write_coding_ids = [n["id"] for n in write_coding_nodes]

    is_router = isinstance(router_or_adapter, AgentRouter)
    if is_router:
        router_coding_engines, router_review_engines = router_or_adapter.configured_role_engines()
    else:
        router_coding_engines, router_review_engines = ([], [])
    has_coding_backend = worker_configured or bool(router_coding_engines)
    has_review_backend = worker_configured or bool(router_review_engines)

    allow_cross_fallback = bool((project_config or {}).get("allow_cross_runtime_fallback", False))
    allowed_runtimes = (project_config or {}).get("allowed_runtimes")
    regression_runtime = (project_config or {}).get("regression_runtime") or "wsl"
    effective_wsl_regression = worker_configured if wsl_regression_available is None else bool(wsl_regression_available)

    if merge_nodes and not has_coding_backend:
        issues.append(_issue(
            "integration_requires_worker",
            "error",
            "Parallel Coding integration requires a configured CLI Worker (WSL2 or Windows)",
            node_ids=[n["id"] for n in merge_nodes],
        ))
    elif not has_coding_backend and any(n.get("engine_mode") != "lock" for n in write_coding_nodes):
        issues.append(_issue(
            "worker_unconfigured",
            "error",
            "缺少编码执行器，请在 Worker 设置中配置 Windows CLI 或 WSL2。",
            node_ids=write_coding_ids,
        ))

    if (write_coding_nodes or merge_nodes) and project_config is not None:
        if regression_runtime == "windows":
            test_cmd = project_config.get("test_command") or []
            cmd_bin = str(test_cmd[0]).lower() if test_cmd else ""
            if not windows_regression_available:
                issues.append(_issue(
                    "incompatible_regression_runtime",
                    "error",
                    "Project regression_runtime is 'windows', but Windows Python toolchain (PA_WIN_PYTHON_ROOT) is not configured",
                    node_ids=write_coding_ids or [n["id"] for n in merge_nodes],
                ))
            elif windows_trusted_direct:
                if not cmd_bin or cmd_bin.startswith("-"):
                    issues.append(_issue(
                        "incompatible_regression_runtime",
                        "error",
                        f"Windows trusted-direct regression requires a valid test_command executable, got {cmd_bin or 'empty'!r}",
                        node_ids=write_coding_ids or [n["id"] for n in merge_nodes],
                    ))
            elif cmd_bin not in {"python", "python3", "python.exe", "python3.exe"}:
                issues.append(_issue(
                    "incompatible_regression_runtime",
                    "error",
                    f"Windows regression requires a Python test_command, got {cmd_bin or 'empty'!r}",
                    node_ids=write_coding_ids or [n["id"] for n in merge_nodes],
                ))
        elif regression_runtime == "wsl" and has_coding_backend and not effective_wsl_regression:
            hint = " (switch project regression_runtime to 'windows')" if windows_regression_available else ""
            issues.append(_issue(
                "incompatible_regression_runtime",
                "error",
                f"Project regression_runtime is 'wsl', but no WSL2 Worker is configured{hint}",
                node_ids=write_coding_ids or [n["id"] for n in merge_nodes],
            ))

    single_engine = (
        getattr(router_or_adapter, "engine_id", "codex")
        if router_or_adapter is not None and not is_router
        else None
    )

    node_routes: list[dict[str, Any]] = []
    coding_route_map: dict[str, dict[str, Any]] = {}
    planned_authors: list[str] = []

    for node in nodes:
        nid = node["id"]
        role = node["role"]
        is_merge = bool(node.get("merge_candidates"))
        effort = node.get("effort")
        effort_hint = f"{effort} (prompt hint)" if effort else None
        node_pref = normalize_target_id(node.get("preferred_engine"))
        if (
            node.get("engine_mode") == "lock"
            and ((role == "Coding" and not has_coding_backend) or (role == "Review" and not has_review_backend))
        ):
            issues.append(_issue(
                "locked_engine_unavailable", "error",
                f"Node {nid!r} locks CLI engine {node_pref!r}, but no CLI Worker is configured",
                node_ids=[nid],
            ))

        if role == "Research":
            research_notes: list[str] = []
            if not host_review_available:
                issues.append(_issue(
                    "research_model_grant_missing",
                    "error",
                    f"调研节点 {nid} 需要宿主模型和当前项目的 PA_REVIEW_DIFF_ENDPOINTS 授权，请检查服务配置。",
                    node_ids=[nid],
                ))
                research_notes.append("Requires configured host model with project grant")
            node_routes.append({
                "node_id": nid,
                "role": role,
                "merge_candidates": False,
                "engine_mode": "auto",
                "planned_engine": "host_model",
                "planned_runtime": "host",
                "planned_cli": "host_model",
                "regression_runtime": None,
                "candidate_engines": ["host_model"] if host_review_available else [],
                "model_label": "宿主 Responses 模型" if host_review_available else "未授权宿主模型（无法派发）",
                "effort_hint": None,
                "target_files": list(node.get("target_files") or []),
                "notes": research_notes,
            })
            continue

        if is_merge:
            node_routes.append({
                "node_id": nid,
                "role": role,
                "merge_candidates": True,
                "engine_mode": "auto",
                "planned_engine": "host_merge",
                "planned_runtime": "host",
                "planned_cli": "host_merge",
                "regression_runtime": regression_runtime,
                "candidate_engines": ["host_merge"],
                "model_label": "宿主合并",
                "effort_hint": None,
                "target_files": [],
                "notes": ["Host merges disjoint partial candidates and runs full regression"],
            })
            continue

        if role == "Coding":
            default_coding = project_config.get("coding_engine") if project_config else None
            mode, effective_pref = resolve_engine_mode(node, default_coding)
            candidates: list[str] = []
            notes: list[str] = []

            if not has_coding_backend:
                candidates = []
                planned = None
                model_label = "无可用编码引擎"
                notes.append("Requires a configured CLI Worker (WSL2 or Windows); will block at runtime")
            elif is_router:
                allowed_order = router_or_adapter.effective_coding_order(project_id)
                rt_filter = router_or_adapter.allowed_runtimes(project_id, allowed_runtimes)
                if rt_filter is not None:
                    allowed_order = [e for e in allowed_order if router_or_adapter.option_runtime(e) in rt_filter]
                locked_unavailable = False
                if mode == "lock" and node_pref not in allowed_order:
                    locked_unavailable = True
                    reason = router_or_adapter.option_unavailable_reason(
                        node_pref, "coding", project_id, allowed_runtimes=allowed_runtimes,
                    )
                    issues.append(_issue(
                        "locked_engine_unavailable",
                        "error",
                        f"Coding node {nid!r} locks engine {node_pref!r}, which is unavailable ({reason})",
                        node_ids=[nid],
                    ))
                elif mode == "prefer" and effective_pref and effective_pref not in allowed_order:
                    warnings.append(_issue(
                        "preferred_engine_ignored",
                        "warning",
                        f"Coding node {nid!r} prefers {effective_pref!r}, which is outside project allowed order {allowed_order}",
                        node_ids=[nid],
                    ))
                candidates = [
                    adapter.engine_id
                    for adapter in router_or_adapter.coding_candidates(
                        project_id,
                        preferred_engine=effective_pref,
                        engine_mode=mode,
                        allow_cross_runtime_fallback=allow_cross_fallback,
                        allowed_runtimes=allowed_runtimes,
                    )
                ]
                planned = candidates[0] if candidates else None
                model_label = "继承 CLI 模型"
                if not candidates and not locked_unavailable:
                    issues.append(_issue(
                        "no_coding_engine",
                        "error",
                        f"Coding node {nid!r} has no eligible Coding CLI engine",
                        node_ids=[nid],
                    ))
                elif planned and router_or_adapter.is_cooling_down("coding", planned):
                    warnings.append(_issue(
                        "engine_cooling_down",
                        "warning",
                        f"Coding engine {planned!r} is currently in cooldown",
                        node_ids=[nid],
                    ))
            else:
                if mode == "lock" and node_pref != single_engine:
                    issues.append(_issue(
                        "locked_engine_unavailable",
                        "error",
                        f"Coding node {nid!r} locks engine {node_pref!r}, only {single_engine!r} is configured",
                        node_ids=[nid],
                    ))
                elif mode == "prefer" and effective_pref and effective_pref != single_engine:
                    warnings.append(_issue(
                        "preferred_engine_ignored",
                        "warning",
                        f"Coding node {nid!r} prefers {effective_pref!r}, falling back to {single_engine!r}",
                        node_ids=[nid],
                    ))
                candidates = [single_engine] if single_engine else []
                planned = candidates[0] if candidates else None
                model_label = "继承 CLI 模型"

            if planned and planned not in planned_authors and has_coding_backend:
                planned_authors.append(planned)

            planned_rt = (
                router_or_adapter.option_runtime(planned) if is_router and planned else infer_runtime(planned)
            )
            planned_cli = (
                router_or_adapter.option_cli_family(planned) if is_router and planned else infer_cli_family(planned)
            )
            route_entry = {
                "node_id": nid,
                "role": role,
                "merge_candidates": False,
                "engine_mode": mode,
                "planned_engine": planned,
                "planned_runtime": planned_rt,
                "planned_cli": planned_cli,
                "regression_runtime": regression_runtime,
                "candidate_engines": candidates,
                "model_label": model_label,
                "effort_hint": effort_hint,
                "target_files": list(node.get("target_files") or []),
                "notes": notes,
            }
            node_routes.append(route_entry)
            coding_route_map[nid] = route_entry
            continue

        if role == "Review":
            default_review = project_config.get("review_engine") if project_config else None
            mode, effective_pref = resolve_engine_mode(node, default_review)
            candidates = []
            notes = []

            if not has_review_backend:
                planned = "host_model" if (host_review_available and mode != "lock") else None
                candidates = [planned] if planned else []
                model_label = "宿主 Responses 模型" if planned else "无可用审查人"
                if not planned and mode != "lock":
                    issues.append(_issue("no_eligible_reviewer", "error",
                                         "需配置独立审查 CLI 或授权宿主模型。", node_ids=[nid]))
            elif is_router:
                allowed_order = router_or_adapter.effective_review_order(project_id)
                rt_filter = router_or_adapter.allowed_runtimes(project_id, allowed_runtimes)
                if rt_filter is not None:
                    allowed_order = [e for e in allowed_order if router_or_adapter.option_runtime(e) in rt_filter]
                locked_unavailable = False
                if mode == "lock" and node_pref not in allowed_order:
                    locked_unavailable = True
                    reason = router_or_adapter.option_unavailable_reason(
                        node_pref, "review", project_id, allowed_runtimes=allowed_runtimes,
                    )
                    issues.append(_issue(
                        "locked_engine_unavailable",
                        "error",
                        f"Review node {nid!r} locks engine {node_pref!r}, which is unavailable ({reason})",
                        node_ids=[nid],
                    ))
                elif mode == "prefer" and effective_pref and effective_pref not in allowed_order:
                    warnings.append(_issue(
                        "preferred_engine_ignored",
                        "warning",
                        f"Review node {nid!r} prefers {effective_pref!r}, which is outside project allowed order {allowed_order}",
                        node_ids=[nid],
                    ))
                candidates = [
                    engine
                    for engine, _ in router_or_adapter.review_candidates(
                        project_id,
                        coding_executors=tuple(planned_authors),
                        preferred_engine=effective_pref,
                        engine_mode=mode,
                        allow_cross_runtime_fallback=allow_cross_fallback,
                        allowed_runtimes=allowed_runtimes,
                    )
                ]
                planned = candidates[0] if candidates else ("host_model" if host_review_available and mode != "lock" else None)
                model_label = "继承 CLI 模型" if candidates else ("宿主 Responses 模型" if planned == "host_model" else "无可用审查人")

                review_edges = [{"from": dep, "to": nid} for dep in node.get("depends_on") or []]
                if not candidates:
                    if not locked_unavailable and (not host_review_available or mode == "lock"):
                        authors_label = ", ".join(planned_authors) if planned_authors else "none"
                        if (mode == "lock" and node_pref
                                and router_or_adapter.policy.require_cross_engine_review
                                and any(router_or_adapter.is_same_cli_family(node_pref, a) for a in planned_authors)):
                            msg = (
                                f"Locked review target {node_pref!r} shares CLI family "
                                f"{router_or_adapter.option_cli_family(node_pref)!r} with Coding [{authors_label}] "
                                "and violates cross-engine review"
                            )
                        else:
                            msg = (
                                f"No eligible heterogeneous reviewer remains for Review node {nid!r} "
                                f"when Coding uses [{authors_label}]"
                            )
                        issues.append(_issue(
                            "no_eligible_reviewer",
                            "error",
                            msg,
                            node_ids=[*write_coding_ids, nid],
                            edges=review_edges,
                        ))
                    elif not locked_unavailable:
                        warnings.append(_issue(
                            "host_review_fallback",
                            "warning",
                            f"No heterogeneous CLI reviewer remains for [{', '.join(planned_authors)}]; Review will fall back to host model",
                            node_ids=[nid],
                        ))
                elif router_or_adapter.is_cooling_down("review", candidates[0]):
                    warnings.append(_issue(
                        "engine_cooling_down",
                        "warning",
                        f"Review engine {candidates[0]!r} is currently in cooldown",
                        node_ids=[nid],
                    ))

                # Check whether Coding fallback could exhaust heterogeneous reviewers.
                if write_coding_nodes and candidates and (not host_review_available or mode == "lock"):
                    for cid in write_coding_ids:
                        c_route = coding_route_map.get(cid)
                        if not c_route or c_route["engine_mode"] == "lock":
                            continue
                        other_authors = [
                            coding_route_map[other]["planned_engine"]
                            for other in write_coding_ids
                            if other != cid and coding_route_map[other]["planned_engine"]
                        ]
                        for alt in c_route["candidate_engines"][1:]:
                            alt_authors = tuple(dict.fromkeys([*other_authors, alt]))
                            alt_reviewers = router_or_adapter.review_candidates(
                                project_id,
                                coding_executors=alt_authors,
                                preferred_engine=effective_pref,
                                engine_mode=mode,
                                allow_cross_runtime_fallback=allow_cross_fallback,
                                allowed_runtimes=allowed_runtimes,
                            )
                            if not alt_reviewers:
                                warnings.append(_issue(
                                    "fallback_exhausts_reviewer",
                                    "warning",
                                    f"If {cid!r} falls back to {alt!r}, no heterogeneous CLI reviewer will remain; runtime will block that fallback",
                                    node_ids=[cid, nid],
                                ))
            else:
                if mode == "lock":
                    issues.append(_issue(
                        "locked_engine_unavailable",
                        "error",
                        f"Review node {nid!r} locks CLI reviewer {node_pref!r}, but no CLI review adapter is enabled",
                        node_ids=[nid],
                    ))
                    planned = None
                    model_label = "无可用审查人"
                elif host_review_available:
                    planned = "host_model"
                    candidates = ["host_model"]
                    model_label = "宿主 Responses 模型"
                else:
                    planned = None
                    model_label = "无可用审查人"
                    issues.append(_issue(
                        "no_eligible_reviewer",
                        "error",
                        f"No CLI reviewer or host review grant is available for Review node {nid!r}",
                        node_ids=[*write_coding_ids, nid],
                    ))

            planned_rt = (
                "host"
                if planned == "host_model"
                else (router_or_adapter.option_runtime(planned) if is_router and planned else infer_runtime(planned))
            )
            planned_cli = (
                "host_model"
                if planned == "host_model"
                else (router_or_adapter.option_cli_family(planned) if is_router and planned else infer_cli_family(planned))
            )
            node_routes.append({
                "node_id": nid,
                "role": role,
                "merge_candidates": False,
                "engine_mode": mode,
                "planned_engine": planned,
                "planned_runtime": planned_rt,
                "planned_cli": planned_cli,
                "regression_runtime": None,
                "candidate_engines": candidates,
                "model_label": model_label,
                "effort_hint": None,
                "target_files": [],
                "notes": notes,
            })

    if worker_slots is not None:
        needed_roles = {n["role"].lower() for n in nodes}
        if any(n["role"] == "Coding" for n in nodes):
            needed_roles.add("delivery")
        active_slots = [
            slot for slot in worker_slots
            if slot.get("status") != "draining"
            and (slot.get("project_ids") is None or project_id in slot.get("project_ids", []))
        ]
        covered_roles = {role for slot in active_slots for role in slot.get("roles", [])}
        missing_roles = sorted(needed_roles - covered_roles)
        if missing_roles:
            issues.append(_issue(
                "missing_worker_role",
                "error",
                f"No active worker covers required role(s): {', '.join(missing_roles)}",
            ))

    command = list((project_config or {}).get("test_command") or [])
    commands = [command, *options.additional_tests] if write_coding_nodes and command else []
    for index, args in enumerate(commands):
        if args in commands[:index] or args[0].startswith("-") or any("\0" in part for part in args):
            issues.append(_issue("invalid_test_command", "error", "验证命令重复或参数无效。"))
        if index and regression_runtime == "windows" and not windows_trusted_direct and args[0].lower() not in {
            "python", "python3", "python.exe", "python3.exe",
        }:
            issues.append(_issue("incompatible_regression_runtime", "error", "Windows 隔离回归只接受 Python 命令。"))
    for command in commands if allowed_paths else []:
        if "unittest" in command and "-s" in command:
            start = command.index("-s") + 1
            directory = command[start].strip("/") if start < len(command) else ""
            if directory not in (".", "./") and not any(p.startswith(directory + "/") for p in allowed_paths):
                issues.append(_issue("missing_test_inputs", "error",
                                     f"测试目录 {directory}/ 未授权或不存在。请添加到只读依赖。", node_ids=write_coding_ids))
        elif "unittest" in command and not any("test" in p.rsplit("/", 1)[-1] and p.endswith(".py") for p in allowed_paths):
            warnings.append(_issue("test_discovery", "warning", "未发现已授权的 Python 测试，请检查只读依赖。"))
        if base_commit and (problem := _npm_problem(project_path, base_commit, allowed_paths, command)):
            issues.append(_issue("invalid_npm_script", "error", problem, node_ids=write_coding_ids))
        if "unittest" in command and not any("frontend" in c for c in commands) and any(scope.startswith("frontend/") for scope in write_scopes(ordered_plan)):
            warnings.append(_issue("frontend_validation", "warning", "Python 测试不覆盖前端，请核对前端构建或测试命令。"))
    command = commands[0] if commands else []
    for route in node_routes:
        if route["role"] == "Coding":
            route["test_command"] = command
            route["test_commands"] = commands
    final_candidate_node = (
        merge_nodes[0]["id"]
        if merge_nodes
        else (write_coding_ids[-1] if write_coding_ids else None)
    )
    final_review_node = review_nodes[0]["id"] if review_nodes else None
    delivery_preview = (
        {
            "final_candidate_node": final_candidate_node,
            "final_review_node": final_review_node,
            "write_scope": write_scopes(ordered_plan),
            "base_ref": base_ref,
            "base_commit": base_commit,
            "review_limit": review_limit,
            "regression_runtime": regression_runtime,
        }
        if final_candidate_node is not None
        else None
    )

    # One pass through the DAG, before any retries, fallbacks or review revisions.
    research = [n for n in nodes if n["role"] == "Research"]
    coding_calls = sum(not options.host_only(n.get("target_files") or ordered_plan.get("target_files") or [])
                       for n in write_coding_nodes)
    fixed = coding_calls + len(review_nodes)
    research_max = 0
    for node in research:
        targets = node.get("target_files") or [
            p for p in ordered_plan.get("target_files", []) if p not in options.additions
        ] or allowed_paths
        try:
            file_count = len(expand_target_scope(targets or [], allowed_paths or []))
        except ValueError:
            issues.append(_issue("invalid_research_scope", "error", "调研范围包含未授权文件。", node_ids=[node["id"]]))
            file_count = 0
        research_max += min(options.research_rounds, max(1, file_count))
    call_plan = {"minimum": fixed + len(research), "planned": fixed + research_max,
                 "research": research_max, "limit": options.max_model_calls}
    if options.max_model_calls is not None and options.max_model_calls < call_plan["minimum"]:
        issues.append(_issue("model_call_budget", "error",
                             f"完成本计划至少需要 {call_plan['minimum']} 次模型调用，请调整上限或减少节点。"))
    elif options.max_model_calls is not None and options.max_model_calls < call_plan["planned"]:
        warnings.append(_issue("model_call_budget", "warning", "完整调研可能用尽调用额度，请减少轮数或提高上限。"))

    impact = None
    if options.removals and not issues and base_commit:
        impact = options.impact(project_path, base_commit, allowed_paths)
    return {
        "operation_impact": impact,
        "call_plan": call_plan,
        "valid": len(issues) == 0,
        "base_commit": base_commit,
        "read_files": allowed_paths or [],
        "write_files": expand_target_scope(write_scopes(ordered_plan), eligible) if eligible else [],
        "file_operations": options.describe(),
        "test_commands": commands,
        "execution_mode": "trusted_direct" if windows_trusted_direct and regression_runtime == "windows" else regression_runtime,
        "test_command": command if write_coding_nodes else [],
        "blocking": len(issues) > 0,
        "issues": issues,
        "warnings": warnings,
        "plan": ordered_plan,
        "node_routes": node_routes,
        "delivery_preview": delivery_preview,
    }
