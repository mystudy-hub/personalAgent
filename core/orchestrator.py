"""Build validated execution plans for V1.0 CSV, V1.1 repo_change, and V1.2 editable multi-step DAGs."""

from collections import deque
import re
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.project_inspector import validate_repo_relative_path


NODE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")
ENGINE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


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
    target_files: list[str] = Field(default_factory=list, max_length=20)
    preferred_engine: str | None = None
    effort: Literal["low", "medium", "high"] | None = None
    merge_candidates: bool = False

    @field_validator("preferred_engine")
    @classmethod
    def _clean_engine(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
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
        cleaned = [validate_repo_relative_path(item) for item in values]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("Duplicate paths in node target_files")
        return cleaned


class CustomPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=200)
    template: Literal["multi_step"] = "multi_step"
    target_files: list[str] = Field(default_factory=list, max_length=20)
    require_failing_baseline: bool = False
    nodes: list[PlanNodeInput] = Field(min_length=1, max_length=12)

    @field_validator("target_files")
    @classmethod
    def _clean_plan_paths(cls, values: list[str]) -> list[str]:
        cleaned = [validate_repo_relative_path(item) for item in values]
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
        raise ValueError("Custom plan must reference the task's registered project")

    nodes_by_id: dict[str, PlanNodeInput] = {}
    input_index: dict[str, int] = {}
    for idx, node in enumerate(plan.nodes):
        if node.id in nodes_by_id:
            raise ValueError(f"Duplicate node id in plan: {node.id}")
        nodes_by_id[node.id] = node
        input_index[node.id] = idx

    deps_map: dict[str, list[str]] = {}
    dependents: dict[str, list[str]] = {nid: [] for nid in nodes_by_id}
    in_degree: dict[str, int] = {nid: 0 for nid in nodes_by_id}
    for node in plan.nodes:
        for dep in node.depends_on:
            if dep == node.id:
                raise ValueError(f"Node {node.id!r} cannot depend on itself")
            if dep not in nodes_by_id:
                raise ValueError(f"Node {node.id!r} depends on unknown node {dep!r}")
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
        raise ValueError("Plan contains a dependency cycle")

    # Collect target files across plan & coding nodes and enforce allowed_paths.
    coding_ids = [nid for nid in ordered_ids if nodes_by_id[nid].role == "Coding"]
    review_ids = [nid for nid in ordered_ids if nodes_by_id[nid].role == "Review"]

    effective_targets = list(plan.target_files)
    for nid in ordered_ids:
        for path in nodes_by_id[nid].target_files:
            if path not in effective_targets:
                effective_targets.append(path)

    if coding_ids and not effective_targets:
        raise ValueError("Plans containing Coding nodes must declare at least one target_file")

    if allowed_paths is not None:
        allowed_set = set(allowed_paths)
        unauthorized = [p for p in effective_targets if p not in allowed_set]
        if unauthorized:
            raise ValueError(f"Target files outside project allowed_paths: {unauthorized}")

    # Enforce review governance: every Review must cover at least one Coding node,
    # and every Coding node must be covered by a downstream Review node.
    reviewed_coding: set[str] = set()
    for rid in review_ids:
        anc = _ancestors(rid, deps_map)
        covered = [cid for cid in coding_ids if cid in anc]
        if not covered:
            raise ValueError(f"Review node {rid!r} must depend on at least one Coding node")
        reviewed_coding.update(covered)

    unreviewed = [cid for cid in coding_ids if cid not in reviewed_coding]
    if unreviewed:
        raise ValueError(f"Coding nodes missing downstream Review coverage: {unreviewed}")

    integrations = [node for node in plan.nodes if node.merge_candidates]
    if integrations:
        merge = integrations[0]
        sources = set(coding_ids) - {merge.id}
        if (len(integrations) != 1 or merge.role != "Coding" or len(sources) < 2
                or set(merge.depends_on) != sources or len(review_ids) != 1
                or ordered_ids[-2:] != [merge.id, review_ids[0]] or deps_map[review_ids[0]] != [merge.id]):
            raise ValueError("Integration requires independent Coding sources and one final Review")
        if merge.target_files or merge.preferred_engine or merge.effort:
            raise ValueError("Integration is performed by the host and takes no Coding options")
        seen_paths = set()
        for source in sources:
            paths = {path.casefold() for path in nodes_by_id[source].target_files}
            if (_ancestors(source, deps_map) & sources or not paths
                    or len(paths) != len(nodes_by_id[source].target_files) or seen_paths & paths):
                raise ValueError("Each Coding source requires independent, disjoint write scopes")
            seen_paths.update(paths)

    ordered_nodes = []
    for nid in ordered_ids:
        node = nodes_by_id[nid]
        node_targets = list(node.target_files) or (
            list(effective_targets) if node.role == "Coding" and not node.merge_candidates else []
        )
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
        return [validate_repo_relative_path(p) for p in explicit_targets]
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
) -> dict:
    """Generate an editable multi-step DAG plan from user goal (via model output or deterministic planner)."""
    if model_answer is not None:
        text = model_answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        parsed = CustomPlanInput.model_validate_json(text)
        return validate_and_order_plan(project_id, parsed, allowed_paths=allowed_paths)

    selected = _select_candidate_files(goal, allowed_paths, target_files)
    if not selected:
        raise ValueError("Project has no allowed_paths to build a multi-step plan")

    test_files = [p for p in allowed_paths if "test" in p.lower()]
    files_label = ", ".join(selected)
    nodes: list[PlanNodeInput] = [
        PlanNodeInput(
            id="research_scope",
            role="Research",
            depends_on=[],
            input=files_label,
            artifact="scope_findings",
            acceptance=f"Inspect {files_label} and pinpoint exact change points for: {goal[:160]}",
            target_files=selected,
        ),
    ]
    coding_deps = ["research_scope"]
    if test_files:
        tests_label = ", ".join(test_files[:5])
        nodes.append(PlanNodeInput(
            id="research_tests",
            role="Research",
            depends_on=["research_scope"],
            input=tests_label,
            artifact="test_findings",
            acceptance=f"Inspect existing tests ({tests_label}) to confirm regression expectations.",
            target_files=test_files[:5],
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
    ))
    nodes.append(PlanNodeInput(
        id="review_verify",
        role="Review",
        depends_on=["coding_impl"],
        input="candidate",
        artifact="review",
        acceptance="Verify candidate diff, host regression exit codes, and requirement coverage.",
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
