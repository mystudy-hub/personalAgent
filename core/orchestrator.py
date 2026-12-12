"""Build validated execution plans for V1.0 CSV, V1.1 repo_change, and V1.2 editable multi-step DAGs."""

from collections import deque
import re
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.execution_options import normalize_target_id
from core.task_constraints import check_task_constraints, forbidden_paths, is_readonly_goal, named_files, requires_failure, restricted_files
from core.project_inspector import (
    expand_target_scope,
    is_directory_scope,
    normalize_allowed_path,
    path_matches_scope,
    validate_repo_relative_path,
)


NODE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")
ENGINE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


class PlanValidationError(ValueError):
    """Structured plan validation error carrying node and edge references."""

    def __init__(self, message: str, *, issues: list[dict] | None = None):
        super().__init__(message)
        self.issues = issues or [
            {
                "code": "plan_validation_error",
                "severity": "error",
                "message": message,
                "node_ids": [],
                "edges": [],
            }
        ]


def _plan_error(
    code: str,
    message: str,
    *,
    node_ids: list[str] | None = None,
    edges: list[dict[str, str]] | None = None,
) -> PlanValidationError:
    return PlanValidationError(
        message,
        issues=[
            {
                "code": code,
                "severity": "error",
                "message": message,
                "node_ids": list(dict.fromkeys(node_ids or [])),
                "edges": list(edges or []),
            }
        ],
    )


class PlanParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    template: Literal["csv_blank_line"]
    source_file: Literal["csv_import.py"]
    test: Literal["unittest"]


class RepoChangeParameters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    template: Literal["repo_change"]
    target_files: list[str] = Field(min_length=1, max_length=20)
    require_failing_baseline: bool = False

    @field_validator("target_files")
    @classmethod
    def _clean_paths(cls, values: list[str]) -> list[str]:
        cleaned = [validate_repo_relative_path(item) for item in values]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Duplicate paths in target_files")
        return cleaned


class PlanNodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=48)
    role: Literal["Research", "Coding", "Review"]
    depends_on: list[str] = Field(default_factory=list, max_length=12)
    input: str = Field(min_length=1, max_length=500)
    artifact: str = Field(min_length=1, max_length=120)
    acceptance: str = Field(min_length=1, max_length=1000)
    target_files: list[str] = Field(default_factory=list, max_length=200)
    preferred_engine: str | None = None
    engine_mode: Literal["auto", "prefer", "lock"] | None = None
    effort: Literal["low", "medium", "high"] | None = None
    merge_candidates: bool = False

    @model_validator(mode="after")
    def _validate_engine_mode(self) -> "PlanNodeInput":
        if self.engine_mode == "auto" and self.preferred_engine is not None:
            raise ValueError("engine_mode='auto' cannot be combined with preferred_engine")
        if self.engine_mode in ("prefer", "lock") and self.preferred_engine is None:
            raise ValueError(f"engine_mode={self.engine_mode!r} requires preferred_engine")
        return self

    @field_validator("preferred_engine")
    @classmethod
    def _clean_engine(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = normalize_target_id(value)
        if not text:
            return None
        if not ENGINE_ID_PATTERN.fullmatch(text):
            raise ValueError(f"Invalid preferred_engine {value!r}")
        return text

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        text = value.strip()
        if not NODE_ID_PATTERN.fullmatch(text):
            raise ValueError(f"Invalid node id {value!r}; use lowercase letters, digits, '-' or '_'")
        return text

    @field_validator("depends_on")
    @classmethod
    def _clean_deps(cls, values: list[str]) -> list[str]:
        cleaned = [item.strip() for item in values if item.strip()]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Duplicate node ids in depends_on")
        return cleaned

    @field_validator("target_files")
    @classmethod
    def _clean_node_paths(cls, values: list[str]) -> list[str]:
        cleaned = [normalize_allowed_path(item) for item in values]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Duplicate paths in node target_files")
        return cleaned


class CustomPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    template: Literal["multi_step"] = "multi_step"
    target_files: list[str] = Field(default_factory=list, max_length=200)
    require_failing_baseline: bool = False
    nodes: list[PlanNodeInput] = Field(min_length=1, max_length=12)

    @field_validator("target_files")
    @classmethod
    def _clean_plan_paths(cls, values: list[str]) -> list[str]:
        cleaned = [normalize_allowed_path(item) for item in values]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Duplicate paths in target_files")
        return cleaned


AnyPlanParameters = Annotated[
    Union[PlanParameters, RepoChangeParameters],
    Field(discriminator="template"),
]


def _ancestors(node_id: str, deps_map: dict[str, list[str]]) -> set[str]:
    visited: set[str] = set()
    stack = list(deps_map.get(node_id, ()))
    while stack:
        current = stack.pop()
        if current not in visited:
            visited.add(current)
            stack.extend(deps_map.get(current, ()))
    return visited


def validate_and_order_plan(
    project_id: str,
    plan: CustomPlanInput,
    *,
    allowed_paths: list[str] | None = None,
) -> dict:
    """Validate an editable multi-step DAG plan, enforce safety/role rules, and topologically order nodes."""
    if plan.project_id != project_id:
        raise _plan_error("project_mismatch", "Custom plan must reference the task's registered project")

    nodes_by_id: dict[str, PlanNodeInput] = {}
    input_index: dict[str, int] = {}
    for idx, node in enumerate(plan.nodes):
        if node.id in nodes_by_id:
            raise _plan_error("duplicate_node_id", f"Duplicate node id in plan: {node.id}", node_ids=[node.id])
        nodes_by_id[node.id] = node
        input_index[node.id] = idx

    deps_map: dict[str, list[str]] = {}
    dependents: dict[str, list[str]] = {nid: [] for nid in nodes_by_id}
    in_degree: dict[str, int] = {nid: 0 for nid in nodes_by_id}
    for node in plan.nodes:
        for dep in node.depends_on:
            if dep == node.id:
                raise _plan_error(
                    "self_dependency",
                    f"Node {node.id!r} cannot depend on itself",
                    node_ids=[node.id],
                    edges=[{"from": node.id, "to": node.id}],
                )
            if dep not in nodes_by_id:
                raise _plan_error(
                    "unknown_dependency",
                    f"Node {node.id!r} depends on unknown node {dep!r}",
                    node_ids=[node.id],
                )
            dependents[dep].append(node.id)
            in_degree[node.id] += 1
        deps_map[node.id] = list(node.depends_on)

    # Kahn topological sort preserving user input order for ready nodes.
    ready = sorted((nid for nid, deg in in_degree.items() if deg == 0), key=lambda nid: input_index[nid])
    queue: deque[str] = deque(ready)
    ordered_ids: list[str] = []
    while queue:
        nid = queue.popleft()
        ordered_ids.append(nid)
        newly_ready: list[str] = []
        for child in dependents[nid]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                newly_ready.append(child)
        if newly_ready:
            merged = sorted(list(queue) + newly_ready, key=lambda item: input_index[item])
            queue = deque(merged)

    if len(ordered_ids) != len(plan.nodes):
        ordered_set = set(ordered_ids)
        cycle_nodes = [n.id for n in plan.nodes if n.id not in ordered_set]
        cycle_set = set(cycle_nodes)
        cycle_edges = [
            {"from": dep, "to": nid}
            for nid in cycle_nodes
            for dep in deps_map[nid]
            if dep in cycle_set
        ]
        raise _plan_error(
            "dependency_cycle",
            "Plan contains a dependency cycle",
            node_ids=cycle_nodes,
            edges=cycle_edges,
        )

    # Collect target files across plan & coding nodes and enforce allowed_paths.
    coding_ids = [nid for nid in ordered_ids if nodes_by_id[nid].role == "Coding"]
    review_ids = [nid for nid in ordered_ids if nodes_by_id[nid].role == "Review"]

    effective_targets = list(plan.target_files)
    for nid in ordered_ids:
        for path in nodes_by_id[nid].target_files:
            if path not in effective_targets:
                effective_targets.append(path)

    if coding_ids and not effective_targets:
        raise _plan_error(
            "missing_target_files",
            "Plans containing Coding nodes must declare at least one target_file",
            node_ids=coding_ids,
        )

    if allowed_paths is not None:
        allowed_set = set(allowed_paths)
        def _target_authorized(scope: str) -> bool:
            if is_directory_scope(scope):
                return any(path_matches_scope(path, scope) for path in allowed_paths)
            return scope in allowed_set

        unauthorized = [p for p in effective_targets if not _target_authorized(p)]
        if unauthorized:
            bad_nodes = [
                nid for nid in ordered_ids
                if any(not _target_authorized(p) for p in nodes_by_id[nid].target_files)
            ] or coding_ids
            raise _plan_error(
                "unauthorized_target_files",
                f"Target files outside project allowed_paths: {unauthorized}",
                node_ids=bad_nodes,
            )

    # Enforce review governance: every Review must cover at least one Coding node,
    # every Coding node must be covered by a downstream Review node, and only one final Review is allowed.
    if len(review_ids) > 1:
        raise _plan_error(
            "multiple_reviews",
            f"Only one final delivery Review node is allowed per plan (found: {review_ids}); parallel read-only reviewers are not enabled yet",
            node_ids=review_ids,
            edges=[{"from": dep, "to": rid} for rid in review_ids for dep in deps_map[rid]],
        )

    reviewed_coding: set[str] = set()
    for rid in review_ids:
        anc = _ancestors(rid, deps_map)
        covered = [cid for cid in coding_ids if cid in anc]
        if not covered:
            raise _plan_error(
                "review_missing_coding_dep",
                f"Review node {rid!r} must depend on at least one Coding node",
                node_ids=[rid],
                edges=[{"from": dep, "to": rid} for dep in deps_map[rid]],
            )
        reviewed_coding.update(covered)

    unreviewed = [cid for cid in coding_ids if cid not in reviewed_coding]
    if unreviewed:
        raise _plan_error(
            "missing_review_coverage",
            f"Coding nodes missing downstream Review coverage: {unreviewed}",
            node_ids=unreviewed,
        )

    integrations = [node for node in plan.nodes if node.merge_candidates]
    write_coding_ids = [nid for nid in coding_ids if not nodes_by_id[nid].merge_candidates]
    if len(write_coding_ids) > 1 and not integrations:
        coding_set = set(write_coding_ids)
        review_set = set(review_ids)
        edges = [
            {"from": dep, "to": nid}
            for nid in ordered_ids
            for dep in deps_map[nid]
            if dep in coding_set and (nid in coding_set or nid in review_set)
        ]
        if not edges:
            edges = [
                {"from": dep, "to": nid}
                for nid in ordered_ids
                for dep in deps_map[nid]
                if dep in coding_set or nid in review_set
            ]
        raise _plan_error(
            "missing_merge_node",
            "Multiple Coding nodes must converge into a single host integration (merge_candidates=True) node before Review",
            node_ids=write_coding_ids + review_ids,
            edges=edges,
        )

    if integrations:
        if len(integrations) != 1:
            raise _plan_error(
                "invalid_merge_count",
                "Only one host integration (merge_candidates=True) node is allowed per plan",
                node_ids=[node.id for node in integrations],
            )
        merge = integrations[0]
        if merge.role != "Coding":
            raise _plan_error(
                "invalid_merge_role",
                f"Integration node {merge.id!r} must have role='Coding'",
                node_ids=[merge.id],
            )
        sources = set(coding_ids) - {merge.id}
        if len(sources) < 2:
            raise _plan_error(
                "insufficient_merge_sources",
                "Integration requires independent Coding sources and one final Review",
                node_ids=[merge.id, *sorted(sources)],
            )
        if set(merge.depends_on) != sources:
            raise _plan_error(
                "invalid_merge_dependencies",
                "Integration requires independent Coding sources and one final Review",
                node_ids=[merge.id, *sorted(sources)],
                edges=[{"from": dep, "to": merge.id} for dep in merge.depends_on],
            )
        if (len(review_ids) != 1 or ordered_ids[-2:] != [merge.id, review_ids[0]]
                or deps_map[review_ids[0]] != [merge.id]):
            raise _plan_error(
                "invalid_post_merge_review",
                "Integration requires independent Coding sources and one final Review",
                node_ids=[merge.id, *review_ids],
                edges=[{"from": dep, "to": rid} for rid in review_ids for dep in deps_map[rid]],
            )
        if merge.target_files or merge.preferred_engine or merge.engine_mode or merge.effort:
            raise _plan_error(
                "invalid_merge_options",
                "Integration is performed by the host and takes no Coding options",
                node_ids=[merge.id],
            )
        def _scopes_overlap(a: str, b: str) -> bool:
            al, bl = a.casefold(), b.casefold()
            if al == bl or al == "./" or bl == "./":
                return True
            if al.endswith("/") and bl.startswith(al):
                return True
            if bl.endswith("/") and al.startswith(bl):
                return True
            return False

        seen_paths: dict[str, str] = {}
        seen_raw_scopes: list[tuple[str, str]] = []
        for source in [nid for nid in ordered_ids if nid in sources]:
            source_node = nodes_by_id[source]
            if _ancestors(source, deps_map) & sources:
                raise _plan_error(
                    "dependent_coding_sources",
                    "Each Coding source requires independent, disjoint write scopes",
                    node_ids=[source, *sorted(_ancestors(source, deps_map) & sources)],
                    edges=[{"from": dep, "to": source} for dep in deps_map[source] if dep in sources],
                )
            if not source_node.target_files or len({p.casefold() for p in source_node.target_files}) != len(source_node.target_files):
                raise _plan_error(
                    "missing_source_target_files",
                    "Each Coding source requires independent, disjoint write scopes",
                    node_ids=[source],
                )
            if allowed_paths is not None:
                expanded_source = expand_target_scope(source_node.target_files, allowed_paths)
                paths = {path.casefold() for path in expanded_source}
                overlap_owners = {seen_paths[p] for p in paths if p in seen_paths}
                if overlap_owners:
                    raise _plan_error(
                        "overlapping_write_scopes",
                        "Each Coding source requires independent, disjoint write scopes",
                        node_ids=[source, *sorted(overlap_owners)],
                    )
                for p in paths:
                    seen_paths[p] = source
            else:
                overlap_owners = {
                    owner
                    for prev_scope, owner in seen_raw_scopes
                    if any(_scopes_overlap(cur_scope, prev_scope) for cur_scope in source_node.target_files)
                }
                if overlap_owners:
                    raise _plan_error(
                        "overlapping_write_scopes",
                        "Each Coding source requires independent, disjoint write scopes",
                        node_ids=[source, *sorted(overlap_owners)],
                    )
                for cur_scope in source_node.target_files:
                    seen_raw_scopes.append((cur_scope, source))

    ordered_nodes = []
    for nid in ordered_ids:
        node = nodes_by_id[nid]
        node_targets = list(node.target_files) or (
            list(plan.target_files) if node.role == "Coding" and not node.merge_candidates else []
        )
        if node.role == "Coding" and not node.merge_candidates and not node_targets:
            raise _plan_error("missing_target_files", "Coding needs an explicit write scope", node_ids=[nid])
        entry = {
            "id": node.id,
            "role": node.role,
            "depends_on": list(node.depends_on),
            "input": node.input,
            "artifact": node.artifact,
            "acceptance": node.acceptance,
            "target_files": node_targets,
        }
        if node.preferred_engine is not None:
            entry["preferred_engine"] = node.preferred_engine
        if node.engine_mode is not None:
            entry["engine_mode"] = node.engine_mode
        if node.effort is not None:
            entry["effort"] = node.effort
        if node.merge_candidates:
            entry["merge_candidates"] = True
        ordered_nodes.append(entry)

    return {
        "template": "multi_step",
        "project_id": project_id,
        "target_files": effective_targets,
        "require_failing_baseline": plan.require_failing_baseline,
        "execution_order": ordered_ids,
        "nodes": ordered_nodes,
    }


def _select_candidate_files(goal: str, allowed_paths: list[str], explicit_targets: list[str] | None) -> list[str]:
    if explicit_targets:
        return [normalize_allowed_path(p) for p in explicit_targets]
    goal_lower = goal.lower()
    matched = [
        p for p in allowed_paths
        if p.lower() in goal_lower or p.rsplit("/", 1)[-1].lower() in goal_lower
    ]
    if matched:
        return matched[:10]
    non_tests = [p for p in allowed_paths if "test" not in p.lower()]
    return (non_tests[:3] or allowed_paths[:3])


def generate_editable_plan(
    project_id: str,
    goal: str,
    *,
    allowed_paths: list[str],
    target_files: list[str] | None = None,
    require_failing_baseline: bool = False,
    model_answer: str | None = None,
    preset: Literal["standard", "parallel", "research_standard", "research_only"] = "research_standard",
    parallel_groups: list[list[str]] | None = None,
    coding_engine: str | None = None,
    coding_engine_mode: Literal["auto", "prefer", "lock"] | None = None,
    review_engine: str | None = None,
    review_engine_mode: Literal["auto", "prefer", "lock"] | None = None,
) -> dict:
    """Generate an editable multi-step DAG plan from user goal (via model output or deterministic planner)."""
    named = named_files(goal, allowed_paths)
    if preset == "research_only" or is_readonly_goal(goal):
        selected = (named if target_files == ["./"] and named else target_files) or named or (["./"] if allowed_paths else [])
        if not selected:
            raise _plan_error("missing_target_files", "Research requires authorized repository files")
        return validate_and_order_plan(project_id, CustomPlanInput(
            project_id=project_id,
            target_files=selected,
            nodes=[PlanNodeInput(
                id="research_analysis", role="Research", input=goal[:500],
                artifact="findings",
                acceptance="Produce grounded analysis with source references and recommendations; do not modify files.",
                target_files=selected,
            )],
        ), allowed_paths=allowed_paths)

    denied = forbidden_paths(goal, allowed_paths)
    if denied:
        named = [p for p in named if not any(path_matches_scope(p, rule) for rule in denied)]
    require_failing_baseline = require_failing_baseline or requires_failure(goal)
    limited = restricted_files(goal, allowed_paths)
    if limited is not None:
        if not limited:
            raise _plan_error("ambiguous_write_scope", "无法唯一确定允许修改的文件，请提供完整相对路径。")
        if target_files == ["./"]:
            target_files = limited
        check_task_constraints(goal, {"nodes": [{"role": "Coding", "target_files":
            [p for group in (parallel_groups or []) for p in group] if preset == "parallel" else target_files or limited}],
            "require_failing_baseline": require_failing_baseline}, allowed_paths)
        target_files = limited
    if model_answer is not None:
        text = model_answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = CustomPlanInput.model_validate_json(text)
        proposed = validate_and_order_plan(project_id, parsed, allowed_paths=allowed_paths)
        try:
            check_task_constraints(goal, proposed, allowed_paths, write_limit=target_files or named or None,
                                   require_failure=require_failing_baseline)
        except ValueError as conflict:
            safe = generate_editable_plan(project_id, goal, allowed_paths=allowed_paths,
                                          target_files=target_files or named, preset="research_only")
            safe["conflicts"] = [str(conflict)]
            return safe
        return proposed

    if coding_engine_mode == "auto":
        coding_engine = None
    if review_engine_mode == "auto":
        review_engine = None

    def engine_kwargs(engine: str | None, mode: Literal["auto", "prefer", "lock"] | None) -> dict:
        kwargs: dict = {}
        if engine:
            kwargs["preferred_engine"] = engine
        if mode is not None:
            kwargs["engine_mode"] = mode
        return kwargs

    if preset == "parallel":
        groups = parallel_groups or []
        cleaned_groups: list[list[str]] = []
        seen_expanded_casefold: set[str] = set()
        for group in groups:
            cleaned = [normalize_allowed_path(path) for path in group if str(path).strip()]
            unique: list[str] = []
            for path in cleaned:
                if path not in unique:
                    unique.append(path)
            if not unique:
                continue
            try:
                expanded = expand_target_scope(unique, allowed_paths)
            except ValueError as err:
                raise _plan_error("unauthorized_target_files", str(err)) from err
            for p in expanded:
                folded = p.casefold()
                if folded in seen_expanded_casefold:
                    raise _plan_error(
                        "overlapping_write_scopes",
                        f"Parallel branches share overlapping target file: {p}",
                    )
                seen_expanded_casefold.add(folded)
            cleaned_groups.append(unique)
        if len(cleaned_groups) < 2:
            raise _plan_error(
                "parallel_groups_required",
                "Parallel preset requires at least two non-empty disjoint target file groups",
            )
        all_targets = [path for group in cleaned_groups for path in group]
        nodes: list[PlanNodeInput] = []
        source_ids: list[str] = []
        for idx, group in enumerate(cleaned_groups[:10], start=1):
            nid = f"coding_part_{idx}"
            source_ids.append(nid)
            label = ", ".join(group)
            nodes.append(PlanNodeInput(
                id=nid,
                role="Coding",
                depends_on=[],
                input=label,
                artifact=f"candidate_{idx}",
                acceptance=f"Modify only ({label}) for: {goal[:120]}",
                target_files=group,
                **engine_kwargs(coding_engine, coding_engine_mode),
            ))
        nodes.append(PlanNodeInput(
            id="coding_merge",
            role="Coding",
            depends_on=source_ids,
            input=", ".join(source_ids),
            artifact="merged_candidate",
            acceptance="Integrate parallel coding candidates on host and run full project tests.",
            merge_candidates=True,
            target_files=[],
        ))
        nodes.append(PlanNodeInput(
            id="review_verify",
            role="Review",
            depends_on=["coding_merge"],
            input="merged_candidate",
            artifact="review",
            acceptance="Verify merged diff, host regression exit codes, and requirement coverage.",
            **engine_kwargs(review_engine, review_engine_mode),
        ))
        draft_plan = CustomPlanInput(
            project_id=project_id,
            template="multi_step",
            target_files=all_targets,
            require_failing_baseline=require_failing_baseline,
            nodes=nodes,
        )
        return validate_and_order_plan(project_id, draft_plan, allowed_paths=allowed_paths)

    selected = _select_candidate_files(goal, allowed_paths, target_files or named)
    if not selected:
        raise _plan_error("missing_target_files", "Project has no allowed_paths to build a multi-step plan")

    files_label = ", ".join(selected)
    if preset == "standard":
        nodes = [
            PlanNodeInput(
                id="coding_impl",
                role="Coding",
                depends_on=[],
                input=files_label,
                artifact="candidate",
                acceptance=f"Implement requested changes in ({files_label}) and pass the project test command.",
                target_files=selected,
                **engine_kwargs(coding_engine, coding_engine_mode),
            ),
            PlanNodeInput(
                id="review_verify",
                role="Review",
                depends_on=["coding_impl"],
                input="candidate",
                artifact="review",
                acceptance="Verify candidate diff, host regression exit codes, and requirement coverage.",
                **engine_kwargs(review_engine, review_engine_mode),
            ),
        ]
        draft_plan = CustomPlanInput(
            project_id=project_id,
            template="multi_step",
            target_files=selected,
            require_failing_baseline=require_failing_baseline,
            nodes=nodes,
        )
        return validate_and_order_plan(project_id, draft_plan, allowed_paths=allowed_paths)

    test_files = [p for p in allowed_paths if "test" in p.lower()][:5]
    # A small, explicit set can cover both questions without sending the same tests twice.
    shared_tests = bool(test_files) and len(selected) <= 4 and set(test_files) <= set(selected)
    scope_goal = f"Inspect {files_label} and pinpoint exact change points for: {goal[:160]}"
    if shared_tests:
        scope_goal = f"Inspect regression expectations and exact change points for {goal[:160]} ({files_label})."
    nodes = [
        PlanNodeInput(
            id="research_scope",
            role="Research",
            depends_on=[],
            input=files_label,
            artifact="scope_findings",
            acceptance=scope_goal,
            target_files=selected,
        ),
    ]
    coding_deps = ["research_scope"]
    if test_files and not shared_tests:
        tests_label = ", ".join(test_files)
        nodes.append(PlanNodeInput(
            id="research_tests",
            role="Research",
            depends_on=["research_scope"],
            input=tests_label,
            artifact="test_findings",
            acceptance=f"Inspect existing tests ({tests_label}) to confirm regression expectations.",
            target_files=test_files,
        ))
        coding_deps.append("research_tests")

    nodes.append(PlanNodeInput(
        id="coding_impl",
        role="Coding",
        depends_on=coding_deps,
        input=", ".join(coding_deps),
        artifact="candidate",
        acceptance=f"Implement requested changes in ({files_label}) and pass the project test command.",
        target_files=selected,
        **engine_kwargs(coding_engine, coding_engine_mode),
    ))
    nodes.append(PlanNodeInput(
        id="review_verify",
        role="Review",
        depends_on=["coding_impl"],
        input="candidate",
        artifact="review",
        acceptance="Verify candidate diff, host regression exit codes, and requirement coverage.",
        **engine_kwargs(review_engine, review_engine_mode),
    ))

    draft_plan = CustomPlanInput(
        project_id=project_id,
        template="multi_step",
        target_files=selected,
        require_failing_baseline=require_failing_baseline,
        nodes=nodes,
    )
    return validate_and_order_plan(project_id, draft_plan, allowed_paths=allowed_paths)


def build_plan(project_id: str, parameters: PlanParameters | RepoChangeParameters,
               *, allowed_paths: list[str] | None = None) -> dict:
    if parameters.project_id != project_id:
        raise ValueError("Template parameters must reference the task's registered project")
    if isinstance(parameters, RepoChangeParameters):
        if allowed_paths is not None:
            allowed_set = set(allowed_paths)
            unauthorized = [p for p in parameters.target_files if p not in allowed_set]
            if unauthorized:
                raise ValueError(f"Target files outside project allowed_paths: {unauthorized}")
        files_label = ", ".join(parameters.target_files)
        return {
            "template": "repo_change",
            "project_id": project_id,
            "target_files": list(parameters.target_files),
            "require_failing_baseline": parameters.require_failing_baseline,
            "nodes": [
                {
                    "id": "research", "role": "Research", "depends_on": [],
                    "input": files_label, "artifact": "findings",
                    "acceptance": f"Inspect {files_label} and locate the exact change points.",
                },
                {
                    "id": "coding", "role": "Coding", "depends_on": ["research"],
                    "input": "findings", "artifact": "candidate",
                    "acceptance": f"Modify only authorized files ({files_label}) and pass the registered test command.",
                },
                {
                    "id": "review", "role": "Review", "depends_on": ["coding"],
                    "input": "candidate", "artifact": "review",
                    "acceptance": "Verify the candidate diff and host regression outcomes.",
                },
            ],
        }
    return {
        "template": parameters.template,
        "project_id": project_id,
        "nodes": [
            {
                "id": "research", "role": "Research", "depends_on": [],
                "input": parameters.source_file, "artifact": "findings",
                "acceptance": "Locate the CSV parsing code and confirm the blank-line failure.",
            },
            {
                "id": "coding", "role": "Coding", "depends_on": ["research"],
                "input": "findings", "artifact": "candidate",
                "acceptance": f"Modify only {parameters.source_file} and pass the registered {parameters.test} regression.",
            },
            {
                "id": "review", "role": "Review", "depends_on": ["coding"],
                "input": "candidate", "artifact": "review",
                "acceptance": "Check the candidate diff, failing baseline and passing regression.",
            },
        ],
    }


def parse_model_plan(project_id: str, answer: str) -> dict:
    text = answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    return build_plan(project_id, PlanParameters.model_validate_json(text))
