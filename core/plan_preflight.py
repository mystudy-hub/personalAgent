"""Unified pre-submission route validation and delivery preview for multi-step DAG plans."""

from pathlib import Path
from typing import Any

from core.agent_router import AgentRouter, resolve_engine_mode
from core.git_delivery import read_delivery_ref
from core.orchestrator import CustomPlanInput, PlanValidationError, validate_and_order_plan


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
) -> dict[str, Any]:
    """Validate DAG topology, engine modes, cross-engine review feasibility, base_ref, and worker coverage."""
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

    ordered_plan: dict | None = None
    try:
        ordered_plan = validate_and_order_plan(project_id, raw_plan, allowed_paths=allowed_paths)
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

    nodes = ordered_plan["nodes"]
    write_coding_nodes = [n for n in nodes if n["role"] == "Coding" and not n.get("merge_candidates")]
    merge_nodes = [n for n in nodes if n.get("merge_candidates")]
    review_nodes = [n for n in nodes if n["role"] == "Review"]
    write_coding_ids = [n["id"] for n in write_coding_nodes]

    if merge_nodes and not worker_configured:
        issues.append(_issue(
            "integration_requires_worker",
            "error",
            "Parallel Coding integration requires a configured WSL2 Worker",
            node_ids=[n["id"] for n in merge_nodes],
        ))
    elif write_coding_nodes and not worker_configured:
        warnings.append(_issue(
            "worker_unconfigured_simulation",
            "warning",
            "WSL2 CLI Worker is not configured; unlocked Coding/Review nodes can only run in simulation",
            node_ids=write_coding_ids,
        ))

    is_router = isinstance(router_or_adapter, AgentRouter)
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
        node_pref = node.get("preferred_engine")
        if (not worker_configured and role in {"Coding", "Review"}
                and node.get("engine_mode") == "lock"):
            issues.append(_issue(
                "locked_engine_unavailable", "error",
                f"Node {nid!r} locks CLI engine {node_pref!r}, but no CLI Worker is configured",
                node_ids=[nid],
            ))

        if role == "Research":
            node_routes.append({
                "node_id": nid,
                "role": role,
                "merge_candidates": False,
                "engine_mode": "auto",
                "planned_engine": "host_model",
                "candidate_engines": ["host_model"],
                "model_label": "宿主模型/模拟",
                "effort_hint": None,
                "target_files": list(node.get("target_files") or []),
                "notes": [],
            })
            continue

        if is_merge:
            node_routes.append({
                "node_id": nid,
                "role": role,
                "merge_candidates": True,
                "engine_mode": "auto",
                "planned_engine": "host_merge",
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

            if not worker_configured:
                candidates = [] if mode == "lock" else ["simulation"]
                planned = candidates[0] if candidates else None
                model_label = "模拟执行" if planned else "无可用编码引擎"
            elif is_router:
                allowed_order = router_or_adapter.effective_coding_order(project_id)
                locked_unavailable = False
                if mode == "lock" and node_pref not in allowed_order:
                    locked_unavailable = True
                    issues.append(_issue(
                        "locked_engine_unavailable",
                        "error",
                        f"Coding node {nid!r} locks engine {node_pref!r}, which is not enabled/allowed for this project",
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
                        project_id, preferred_engine=effective_pref, engine_mode=mode,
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

            if planned and planned not in planned_authors and worker_configured:
                planned_authors.append(planned)

            route_entry = {
                "node_id": nid,
                "role": role,
                "merge_candidates": False,
                "engine_mode": mode,
                "planned_engine": planned,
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

            if not worker_configured:
                planned = None if mode == "lock" else "simulation"
                candidates = [planned] if planned else []
                model_label = "模拟执行" if planned else "无可用审查人"
            elif is_router:
                allowed_order = router_or_adapter.effective_review_order(project_id)
                locked_unavailable = False
                if mode == "lock" and node_pref not in allowed_order:
                    locked_unavailable = True
                    issues.append(_issue(
                        "locked_engine_unavailable",
                        "error",
                        f"Review node {nid!r} locks engine {node_pref!r}, which is not enabled/allowed for this project",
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
                    )
                ]
                planned = candidates[0] if candidates else ("host_model" if host_review_available and mode != "lock" else None)
                model_label = "继承 CLI 模型" if candidates else ("宿主 Responses 模型" if planned == "host_model" else "无可用审查人")

                review_edges = [{"from": dep, "to": nid} for dep in node.get("depends_on") or []]
                if not candidates:
                    if not locked_unavailable and (not host_review_available or mode == "lock"):
                        authors_label = ", ".join(planned_authors) if planned_authors else "none"
                        issues.append(_issue(
                            "no_eligible_reviewer",
                            "error",
                            f"No eligible heterogeneous reviewer remains for Review node {nid!r} when Coding uses [{authors_label}]",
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

            node_routes.append({
                "node_id": nid,
                "role": role,
                "merge_candidates": False,
                "engine_mode": mode,
                "planned_engine": planned,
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
            warnings.append(_issue(
                "missing_worker_role",
                "warning",
                f"No active worker covers required role(s): {', '.join(missing_roles)}",
            ))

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
            "write_scope": list(ordered_plan.get("target_files") or []),
            "base_ref": base_ref,
            "base_commit": base_commit,
            "review_limit": review_limit,
        }
        if final_candidate_node is not None
        else None
    )

    return {
        "valid": len(issues) == 0,
        "blocking": len(issues) > 0,
        "issues": issues,
        "warnings": warnings,
        "plan": ordered_plan,
        "node_routes": node_routes,
        "delivery_preview": delivery_preview,
    }
