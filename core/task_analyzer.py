"""Intelligent pre-dispatch task analyzer for concise Web orchestration."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.execution_options import display_target_label, infer_cli_family, infer_runtime
from core.task_constraints import forbidden_paths, is_readonly_goal, named_files, requires_failure, restricted_files
from core.project_inspector import normalize_allowed_path, path_matches_scope


TASK_KIND_LABELS: dict[str, str] = {
    "bugfix": "缺陷修复",
    "feature": "功能开发",
    "refactor": "重构优化",
    "parallel_change": "多目录并行改造",
    "research": "只读调研分析",
}

PRESET_LABELS: dict[str, str] = {
    "standard": "单路编码 → 独立审查",
    "research_standard": "先只读调研 → 编码 → 独立审查",
    "parallel": "多目录并行编码 → 宿主汇聚 → 独立审查",
    "research_only": "仅只读调研（不修改代码）",
}

_BUGFIX_RE = re.compile(
    r"修复|修正|排查|解决|报错|失败|异常|崩溃|缺陷|回归|空行|错位|卡死|超时|\b(?:fix|bug|error|fail|crash|broken|issue|regression)\b",
    re.IGNORECASE,
)
_REFACTOR_RE = re.compile(
    r"重构|优化|简化|清理|解耦|梳理结构|架构升级|迁移|\b(?:refactor|optimi[sz]e|simplify|cleanup|migrate|architecture)\b",
    re.IGNORECASE,
)
_PARALLEL_RE = re.compile(
    r"并行|并发|同时修改|分两路|多路|拆分子任务|分别修改|前后端同时|\b(?:parallel|concurrently|split into)\b",
    re.IGNORECASE,
)
_AREA_DIR_KEYWORDS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("前端", "页面", "界面", "web", "ui", "样式", "组件", "按钮", "抽屉", "编排图"), ("frontend/src/", "frontend/", "web/", "ui/", "client/")),
    (("后端", "接口", "路由", "api", "服务", "调度", "适配器", "adapter", "worker"), ("core/", "backend/", "server/", "src/")),
    (("测试", "单测", "用例", "unittest", "pytest", "test"), ("tests/", "test/", "frontend/tests/")),
    (("文档", "手册", "规划", "readme", "doc"), ("docs/", "doc/")),
    (("脚本", "构建", "部署", "script"), ("scripts/", "bin/")),
)


class ModelAnalysisSuggestion(BaseModel):
    """Strict schema for optional LLM-assisted task analysis."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=120)
    task_kind: Literal["bugfix", "feature", "refactor", "parallel_change", "research"] | None = None
    preset: Literal["standard", "research_standard", "parallel", "research_only"] | None = None
    target_files: list[str] | None = Field(default=None, max_length=20)
    parallel_groups: list[list[str]] | None = Field(default=None, max_length=6)
    require_failing_baseline: bool | None = None
    summary: str | None = Field(default=None, max_length=500)
    reasons: list[str] | None = Field(default=None, max_length=6)


def derive_suggested_title(title: str | None, goal: str) -> str:
    clean = (title or "").strip()
    if clean:
        return clean[:60]
    first_line = next((line.strip() for line in goal.splitlines() if line.strip()), "")
    if not first_line:
        return "代码修改任务"
    # Trim trailing sentence punctuation for cleaner task list titles.
    first_clause = re.split(r"[。；;!！\?？]", first_line, maxsplit=1)[0].strip() or first_line
    return first_clause[:48]


def _collapse_redundant_scopes(scopes: list[str]) -> list[str]:
    normalized: list[str] = []
    for raw in scopes:
        try:
            item = normalize_allowed_path(raw)
        except ValueError:
            continue
        if item == "./":
            return ["./"]
        if item not in normalized:
            normalized.append(item)
    dirs = [s for s in normalized if s.endswith("/")]
    result: list[str] = []
    for item in normalized:
        if any(d != item and item.startswith(d) for d in dirs):
            continue
        result.append(item)
    return result


def _validate_scope_against_repo(raw_scope: str, files: list[str], directories: list[str]) -> str | None:
    try:
        scope = normalize_allowed_path(raw_scope)
    except ValueError:
        return None
    if scope == "./":
        return "./"
    file_set = {f.lower(): f for f in files}
    dir_set = {d.lower(): d for d in directories}
    if scope.endswith("/"):
        if scope.lower() in dir_set:
            return dir_set[scope.lower()]
        if any(f.lower().startswith(scope.lower()) for f in files):
            return scope
        return None
    if scope.lower() in file_set:
        return file_set[scope.lower()]
    if (scope + "/").lower() in dir_set:
        return dir_set[(scope + "/").lower()]
    return None


def _scopes_overlap(a: str, b: str) -> bool:
    al, bl = a.casefold(), b.casefold()
    if al == bl or al == "./" or bl == "./":
        return True
    if al.endswith("/") and bl.startswith(al):
        return True
    if bl.endswith("/") and al.startswith(bl):
        return True
    return False


def _match_repo_scopes(goal: str, files: list[str], directories: list[str]) -> tuple[list[str], list[str]]:
    """Match repository files/directories mentioned or strongly implied by the goal."""
    goal_norm = goal.replace("\\", "/")
    goal_lower = goal_norm.lower()
    reasons: list[str] = []

    # 1. Exact relative path or directory path mentioned in goal.
    exact_matches = named_files(goal, files)
    # A directory is a scope only when the user mentioned it independently.
    for directory in directories:
        if re.search(r"(?<![a-z0-9_./-])" + re.escape(directory.lower()) + r"(?=$|[\s，。；、,;])", goal_lower):
            exact_matches.append(directory)

    if exact_matches:
        collapsed = _collapse_redundant_scopes(exact_matches)[:8]
        reasons.append(f"根据需求中提及的路径，定位作用范围：{', '.join(collapsed)}")
        return collapsed, reasons

    # 2. Stem match on small/focused repositories (e.g. "csv" -> csv_import.py).
    if 0 < len(files) <= 15:
        goal_tokens = {tok for tok in re.findall(r"[a-z0-9_]{3,}", goal_lower)}
        stem_matches: list[str] = []
        for path in files:
            name = path.rsplit("/", 1)[-1].lower()
            stem = name.rsplit(".", 1)[0]
            if "test" in name or name.endswith((".csv", ".txt", ".md", ".json")):
                continue
            stem_parts = {p for p in re.split(r"[_\-.]+", stem) if len(p) >= 3}
            if stem in goal_lower or (stem_parts & goal_tokens):
                stem_matches.append(path)
        if stem_matches:
            collapsed = _collapse_redundant_scopes(stem_matches)[:6]
            reasons.append(f"结合仓库结构与关键词，定位核心实现文件：{', '.join(collapsed)}")
            return collapsed, reasons

    # 3. Domain/area directory hints (frontend, backend/core, tests, docs, scripts).
    dir_lookup = {d.lower(): d for d in directories}
    area_matches: list[str] = []
    for keywords, candidates in _AREA_DIR_KEYWORDS:
        if any(kw in goal_lower for kw in keywords):
            for cand in candidates:
                if cand.lower() in dir_lookup:
                    area_matches.append(dir_lookup[cand.lower()])
                    break
    if area_matches:
        collapsed = _collapse_redundant_scopes(area_matches)[:4]
        reasons.append(f"按功能模块关键词匹配到目录范围：{', '.join(collapsed)}")
        return collapsed, reasons

    reasons.append("需求未限定单一路径，建议复核本次任务范围")
    return ["./"], reasons


def _pick_recommended_engines(
    *,
    execution_options: list[dict],
    coding_engines: list[str],
    review_engines: list[str],
    project_config: dict | None,
    project_id: str,
) -> tuple[str | None, str | None, list[str]]:
    """Recommend a ready Coding CLI and an independent cross-family Review CLI."""
    allowed_runtimes = set(project_config.get("allowed_runtimes") or ()) if project_config else set()
    options_by_id = {opt.get("id"): opt for opt in execution_options if isinstance(opt, dict) and opt.get("id")}

    def _usable(engine_id: str, role: Literal["coding", "review"]) -> bool:
        opt = options_by_id.get(engine_id)
        if opt is None:
            return True
        if not opt.get("available"):
            return False
        if allowed_runtimes and opt.get("runtime") not in allowed_runtimes:
            return False
        if role == "coding" and opt.get("coding_cooling_down"):
            return False
        if role == "review" and opt.get("review_cooling_down"):
            return False
        auth_key = "coding_authorized_projects" if role == "coding" else "review_authorized_projects"
        grants = opt.get(auth_key)
        if grants is None:
            grants = opt.get("authorized_projects")
        if grants is not None and project_id not in grants:
            return False
        return True

    ready_coding = [eng for eng in coding_engines if _usable(eng, "coding")]
    ready_review = [eng for eng in review_engines if _usable(eng, "review")]
    notes: list[str] = []

    cfg_coding = project_config.get("coding_engine") if project_config else None
    cfg_review = project_config.get("review_engine") if project_config else None

    rec_coding = cfg_coding if (cfg_coding and cfg_coding in ready_coding) else (ready_coding[0] if ready_coding else None)
    coding_family = infer_cli_family(rec_coding) if rec_coding else None

    # Prefer project configured reviewer if it is ready and independent from coding family.
    rec_review: str | None = None
    if cfg_review and cfg_review in ready_review:
        if not coding_family or infer_cli_family(cfg_review) != coding_family:
            rec_review = cfg_review
    if rec_review is None:
        cross_candidates = [
            eng for eng in ready_review
            if not coding_family or infer_cli_family(eng) != coding_family
        ]
        if cross_candidates:
            rec_review = cross_candidates[0]
        elif ready_review:
            rec_review = ready_review[0]

    if rec_coding and rec_review:
        c_label = display_target_label(rec_coding)
        r_label = display_target_label(rec_review)
        if infer_cli_family(rec_coding) != infer_cli_family(rec_review):
            notes.append(f"推荐异构 CLI 组合：{c_label} 负责编码，{r_label} 负责独立审查")
        else:
            notes.append(f"当前仅单一 CLI 家族可用：{c_label}，建议补充第二个 CLI 以启用异构审查")
    elif rec_coding:
        notes.append(f"推荐编码引擎：{display_target_label(rec_coding)}（尚未发现可用的独立审查 CLI）")
    else:
        notes.append("当前未检测到就绪的编码 CLI，请先在设置中检查 CLI / Worker 配置")

    return rec_coding, rec_review, notes


def _build_steps_preview(
    *,
    preset: str,
    target_files: list[str],
    parallel_groups: list[list[str]],
    coding_engine: str | None,
    review_engine: str | None,
) -> list[dict]:
    coding_label = display_target_label(coding_engine) if coding_engine else "自动路由"
    review_label = display_target_label(review_engine) if review_engine else "自动异构"
    scope_text = ", ".join(target_files) if target_files else "./"

    if preset == "research_only":
        return [
            {
                "id": "research_analysis",
                "role": "Research",
                "label": "只读调研分析",
                "engine": None,
                "engine_label": "宿主只读调研",
                "scope": target_files or ["./"],
                "description": f"只读检查 {scope_text} 并输出分析与建议，不修改代码、不创建分支",
            }
        ]

    steps: list[dict] = []
    if preset == "research_standard":
        steps.append({
            "id": "research_scope",
            "role": "Research",
            "label": "只读调研",
            "engine": None,
            "engine_label": "宿主只读调研",
            "scope": target_files or ["./"],
            "description": f"先梳理 {scope_text} 上下文与约束，再交给编码节点",
        })

    if preset == "parallel" and len(parallel_groups) >= 2:
        for idx, grp in enumerate(parallel_groups, start=1):
            steps.append({
                "id": f"coding_part_{idx}",
                "role": "Coding",
                "label": f"并行编码 #{idx}",
                "engine": coding_engine,
                "engine_label": coding_label,
                "scope": grp,
                "description": f"独立修改 {', '.join(grp)} 并验证",
            })
        steps.append({
            "id": "coding_merge",
            "role": "Coding",
            "label": "宿主汇聚回归",
            "engine": None,
            "engine_label": "宿主 Git 合并 + 回归测试",
            "scope": [],
            "description": "合并并行候选提交并执行完整基线/候选回归测试",
        })
    else:
        steps.append({
            "id": "coding_apply",
            "role": "Coding",
            "label": "编码与回归验证",
            "engine": coding_engine,
            "engine_label": coding_label,
            "scope": target_files or ["./"],
            "description": f"在隔离副本中修改 {scope_text} 并收集基线/候选测试证据",
        })

    steps.append({
        "id": "review_diff",
        "role": "Review",
        "label": "独立审查",
        "engine": review_engine,
        "engine_label": review_label,
        "scope": [],
        "description": "基于真实 Diff 与回归测试证据做独立异构审查",
    })
    steps.append({
        "id": "human_approval",
        "role": "Approval",
        "label": "人工审批交付",
        "engine": None,
        "engine_label": "人工确认 → 新建本地分支",
        "scope": [],
        "description": "审批通过后仅创建新本地分支，不修改当前工作区与主分支",
    })
    return steps


def _default_test_command(files: list[str], regression_runtime: str, targets: list[str]) -> list[str]:
    py = "python" if regression_runtime == "windows" else "python3"
    if "frontend/package.json" in files and targets and all(p.startswith("frontend/") for p in targets):
        return ["npm", "--prefix", "frontend", "run", "build"]
    if any(f in files for f in ("pytest.ini", "conftest.py", "tests/conftest.py", ".pytest.ini")):
        return [py, "-B", "-m", "pytest", "-q"]
    if any(f.startswith("tests/") and f.endswith(".py") for f in files):
        return [py, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]
    if not any(f.endswith(".py") for f in files):
        if "package.json" in files:
            return ["npm", "test"]
        if "frontend/package.json" in files:
            return ["npm", "--prefix", "frontend", "run", "build"]
    return [py, "-B", "-m", "unittest", "-v"]


def build_analysis_model_prompt(
    *,
    project_name: str,
    goal: str,
    structure: dict | None,
    coding_engines: list[str],
    review_engines: list[str],
) -> tuple[str, str]:
    """Build compact prompt for optional LLM-enhanced task analysis."""
    dirs = (structure or {}).get("directories", [])[:40]
    files = (structure or {}).get("files", [])[:80]
    instructions = (
        "You are a concise software task planner. Analyze the user's request against the repository tree and return ONLY strict JSON: "
        '{"title":"short Chinese title <=40 chars",'
        '"task_kind":"bugfix"|"feature"|"refactor"|"parallel_change"|"research",'
        '"preset":"standard"|"research_standard"|"parallel"|"research_only",'
        '"target_files":["path_or_dir/"],'
        '"parallel_groups":[["dir1/"],["dir2/"]],'
        '"require_failing_baseline":false,'
        '"summary":"1 concise Chinese sentence explaining the recommended plan",'
        '"reasons":["2-3 short Chinese bullet points"]}. '
        "Only cite real files or directories from the supplied repository list (or './' for repo-wide). "
        "Only use preset='parallel' when there are >=2 genuinely disjoint directories/files that benefit from parallel edits. "
        "Use preset='research_only' ONLY when the user asks to analyze/explain without modifying code. Return JSON only."
    )
    payload = json.dumps({
        "project_name": project_name,
        "goal": goal,
        "directories": dirs,
        "files": files,
        "available_coding_clis": coding_engines,
        "available_review_clis": review_engines,
    }, ensure_ascii=False)
    return instructions, payload


def analyze_task_request(
    *,
    project_id: str,
    project_name: str,
    goal: str,
    title: str | None = None,
    structure: dict | None = None,
    project_config: dict | None = None,
    execution_options: list[dict] | None = None,
    coding_engines: list[str] | None = None,
    review_engines: list[str] | None = None,
    regression_runtimes: list[str] | None = None,
    windows_trusted_direct: bool = False,
    review_limit: int = 2,
    recalled_memories: list[dict] | None = None,
    guard_hints: list[dict] | None = None,
    model_answer: str | None = None,
    model_fallback_reason: str | None = None,
    readonly: bool = False,
    write_limit: list[str] | None = None,
    require_failure: bool = False,
) -> dict:
    """Analyze a task goal and produce concise, actionable orchestration recommendations."""
    files = list((structure or {}).get("files") or [])
    directories = list((structure or {}).get("directories") or [])
    file_count = int((structure or {}).get("file_count") or len(files))
    exec_opts = list(execution_options or [])
    c_engines = list(coding_engines or [])
    r_engines = list(review_engines or [])
    reg_runtimes = list(regression_runtimes or [])

    suggested_title = derive_suggested_title(title, goal)
    matched_scopes, scope_reasons = _match_repo_scopes(goal, files, directories)

    readonly = readonly or is_readonly_goal(goal) or write_limit == []
    wants_parallel = bool(_PARALLEL_RE.search(goal))
    is_bugfix = bool(_BUGFIX_RE.search(goal))
    is_refactor = bool(_REFACTOR_RE.search(goal))
    required = require_failure or requires_failure(goal)
    require_failing_baseline = required or "csv_import" in goal.lower()
    conflicts: list[str] = []
    limited = restricted_files(goal, files)
    if write_limit:
        matched_scopes = write_limit
        scope_reasons = ["使用指定的文件范围。"]
        if limited and any(not any(path_matches_scope(path, rule) for rule in write_limit) for path in limited):
            conflicts.append("指定的可写范围与任务描述冲突，请复核。")
    if limited:
        matched_scopes = limited
        scope_reasons = ["仅允许修改：" + ", ".join(limited)]
    elif limited == []:
        conflicts.append("请明确唯一可写文件。")

    denied = forbidden_paths(goal, files)
    if denied and not readonly:
        permitted = [scope for scope in matched_scopes if not any(_scopes_overlap(scope, rule) for rule in denied)]
        if not permitted or (limited and permitted != matched_scopes):
            conflicts.append("文件范围与禁止修改的路径冲突，请明确可写文件。")
        else:
            matched_scopes = permitted
        scope_reasons.append("禁止修改 " + ", ".join(denied))

    parallel_groups: list[list[str]] = []
    if readonly:
        task_kind = "research"
        preset: Literal["standard", "research_standard", "parallel", "research_only"] = "research_only"
        target_files = matched_scopes
    else:
        # Check if disjoint multi-module scopes support parallel orchestration.
        disjoint_scopes: list[str] = []
        for sc in matched_scopes:
            if sc != "./" and not any(_scopes_overlap(sc, prev) for prev in disjoint_scopes):
                disjoint_scopes.append(sc)
        if wants_parallel and len(disjoint_scopes) >= 2:
            task_kind = "parallel_change"
            preset = "parallel"
            parallel_groups = [[sc] for sc in disjoint_scopes[:4]]
            target_files = [sc for grp in parallel_groups for sc in grp]
        elif is_refactor or re.search(r"先(?:分析|调研|研究).*?再", goal) or (matched_scopes == ["./"] and file_count > 25):
            task_kind = "refactor" if is_refactor else ("bugfix" if is_bugfix else "feature")
            preset = "research_standard"
            target_files = matched_scopes
        else:
            task_kind = "bugfix" if is_bugfix else "feature"
            preset = "standard"
            target_files = matched_scopes

    rec_coding, rec_review, engine_notes = _pick_recommended_engines(
        execution_options=exec_opts,
        coding_engines=c_engines,
        review_engines=r_engines,
        project_config=project_config,
        project_id=project_id,
    )

    reasons: list[str] = [*scope_reasons, *engine_notes]
    if windows_trusted_direct:
        reasons.append("当前为 Windows 本机直连模式（非沙箱）：在隔离临时副本中运行本机已登录 CLI 与本地测试命令，交付仍需人工审批")
    if require_failing_baseline:
        reasons.append("需求涉及基线失败用例验证，已建议开启「要求基线测试先失败」")
    if guard_hints:
        reasons.append(f"命中 {len(guard_hints)} 条项目证据守护规则，审查阶段将自动校验")

    summary = (
        f"识别为「{TASK_KIND_LABELS[task_kind]}」，建议采用「{PRESET_LABELS[preset]}」流程"
        + (f"，作用范围 {', '.join(target_files)}" if preset != "parallel" else f"，拆分为 {len(parallel_groups)} 路并行目录")
        + "。"
    )

    analysis_source: Literal["model", "heuristic"] = "heuristic"
    fallback_reason = model_fallback_reason

    if model_answer is not None:
        cleaned = model_answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            suggestion = ModelAnalysisSuggestion.model_validate_json(cleaned)
            # Safely overlay validated fields onto the repo-grounded defaults.
            if suggestion.title and not (title or "").strip():
                suggested_title = suggestion.title.strip()[:60]
            if readonly and (suggestion.preset not in (None, "research_only") or suggestion.task_kind not in (None, "research")):
                conflicts.append("模型建议执行开发，需求限定为只读。")
            if required and suggestion.require_failing_baseline is False:
                conflicts.append("模型建议关闭基线失败验证，已保留用户要求。")
            if suggestion.task_kind:
                task_kind = suggestion.task_kind
            if suggestion.preset and not readonly:
                preset = suggestion.preset
            if suggestion.target_files and files:
                validated_targets = [
                    v for item in suggestion.target_files
                    if (v := _validate_scope_against_repo(item, files, directories)) is not None
                ]
                if validated_targets:
                    target_files = _collapse_redundant_scopes(validated_targets)[:8]
            if preset == "parallel":
                valid_groups: list[list[str]] = []
                used: list[str] = []
                for grp in (suggestion.parallel_groups or []):
                    valid_grp: list[str] = []
                    for item in grp:
                        v = _validate_scope_against_repo(item, files, directories) if files else None
                        if v and v != "./" and not any(_scopes_overlap(v, prev) for prev in used):
                            valid_grp.append(v)
                            used.append(v)
                    if valid_grp:
                        valid_groups.append(valid_grp)
                if len(valid_groups) >= 2:
                    parallel_groups = valid_groups[:4]
                    target_files = [sc for grp in parallel_groups for sc in grp]
                elif len(parallel_groups) < 2:
                    preset = "standard"
            if suggestion.require_failing_baseline is not None and preset != "research_only":
                require_failing_baseline = required or suggestion.require_failing_baseline
            if suggestion.summary and suggestion.summary.strip():
                summary = suggestion.summary.strip()
            if suggestion.reasons:
                model_reasons = [r.strip() for r in suggestion.reasons if r and r.strip()][:4]
                if model_reasons:
                    reasons = [*model_reasons, *engine_notes]
            analysis_source = "model"
            fallback_reason = None
        except (ValidationError, ValueError):
            fallback_reason = "模型返回格式不符合结构化要求，已自动回退至本地仓库智能分析"

    if any(not any(path_matches_scope(path, scope) for scope in matched_scopes) for path in target_files):
        conflicts.append("模型建议扩大文件范围，需确认后才能修改。")
    if conflicts:
        target_files = matched_scopes
        preset = "research_only"
        summary = "任务约束与建议冲突，当前计划仅做只读调研。"
        reasons = [*conflicts, *scope_reasons]
    if preset == "research_only":
        task_kind = "research"
        rec_coding = rec_review = None
        parallel_groups = []

    prefer_win = "windows" in reg_runtimes and "wsl" not in reg_runtimes
    default_reg = (project_config or {}).get("regression_runtime") or ("windows" if prefer_win or windows_trusted_direct else "wsl")
    branch = (structure or {}).get("branch")
    default_base_ref = (
        project_config["base_ref"]
        if project_config
        else (branch if branch and branch != "HEAD" else "refs/heads/main")
    )
    default_test_cmd = (
        list(project_config["test_command"])
        if project_config
        else _default_test_command(files, default_reg, target_files)
    )
    if (
        project_config
        and project_config.get("regression_runtime") == "wsl"
        and "wsl" not in reg_runtimes
        and "windows" in reg_runtimes
        and default_test_cmd == ["python3", "-B", "-m", "unittest", "-v"]
    ):
        default_test_cmd = ["python", "-B", "-m", "unittest", "-v"]

    suggested_tests = []
    if preset != "research_only":
        frontend = "frontend/package.json" in files and any(
            p == "./" or p.startswith("frontend/") for p in target_files)
        backend = any(p == "./" or not p.startswith("frontend/") for p in target_files)
        if frontend and "frontend" not in default_test_cmd:
            suggested_tests.append(["npm", "--prefix", "frontend", "run", "build"])
        if backend and "frontend" in default_test_cmd and any(f.endswith(".py") for f in files):
            suggested_tests.append(_default_test_command(files, default_reg, ["./"]))
    test_inputs = []
    if "frontend" in default_test_cmd:
        test_inputs.append("frontend/")
    elif "pytest" in default_test_cmd or "unittest" in default_test_cmd:
        test_inputs = [p for p in ("tests/", "pytest.ini", ".pytest.ini", "conftest.py", "pyproject.toml")
                       if p in directories or p in files]
    elif "npm" in default_test_cmd:
        test_inputs = [p for p in ("package.json", "package-lock.json") if p in files]

    steps = _build_steps_preview(
        preset=preset,
        target_files=target_files,
        parallel_groups=parallel_groups,
        coding_engine=rec_coding,
        review_engine=rec_review,
    )

    ui_preset: Literal["standard", "parallel", "research_only"] = (
        "parallel" if preset == "parallel" else ("research_only" if preset == "research_only" else "standard")
    )

    if preset == "research_only":
        contract = {
            "objective": goal,
            "allowed_scope": target_files or ["./"],
            "forbidden": [
                "禁止修改任何仓库文件或创建提交",
                "禁止创建或修改本地分支与工作区",
            ],
            "verification_command": "仅只读分析（无需执行回归测试）",
            "require_failing_baseline": required,
            "max_review_rounds": 0,
            "delivery_policy": "输出带文件引用的只读调研报告，不触发交付分支",
        }
    else:
        contract = {
            "objective": goal,
            "allowed_scope": target_files or ["./"],
            "forbidden": [
                "禁止修改授权范围之外的只读文件",
                "禁止修改当前工作区与基线主分支",
                "禁止创建符号链接或跳过宿主回归测试",
                *["禁止修改 " + path for path in denied],
            ],
            "verification_command": " ".join(default_test_cmd),
            "require_failing_baseline": require_failing_baseline,
            "max_review_rounds": max(1, int(review_limit)),
            "delivery_policy": "独立异构审查通过且人工审批后，仅新建本地分支交付",
        }

    return {
        "analysis_source": analysis_source,
        "conflicts": conflicts,
        "model_fallback_reason": fallback_reason,
        "suggested_title": suggested_title,
        "task_kind": task_kind,
        "task_kind_label": TASK_KIND_LABELS.get(task_kind, "任务执行"),
        "preset": preset,
        "ui_preset": ui_preset,
        "preset_label": PRESET_LABELS.get(preset, preset),
        "include_research": preset == "research_standard",
        "target_files": target_files,
        "parallel_groups": parallel_groups,
        "require_failing_baseline": require_failing_baseline,
        "recommended_coding_engine": rec_coding,
        "recommended_coding_label": display_target_label(rec_coding) if rec_coding else None,
        "recommended_coding_runtime": infer_runtime(rec_coding) if rec_coding else None,
        "recommended_review_engine": rec_review,
        "recommended_review_label": display_target_label(rec_review) if rec_review else None,
        "recommended_review_runtime": infer_runtime(rec_review) if rec_review else None,
        "windows_trusted_direct": windows_trusted_direct,
        "summary": summary,
        "reasons": reasons[:6],
        "steps": steps,
        "contract": contract,
        "config_suggestions": {
            "needs_config": project_config is None,
            "base_ref": default_base_ref,
            "test_command": default_test_cmd,
            "command_source": "项目配置" if project_config else "根据仓库文件推断",
            "test_inputs": test_inputs if preset != "research_only" else [],
            "additional_tests": suggested_tests,
            "regression_runtime": default_reg,
        },
        "recalled_memories": list(recalled_memories or []),
        "guard_hints": list(guard_hints or []),
    }
