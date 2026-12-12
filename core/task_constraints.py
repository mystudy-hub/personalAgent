"""Host-side task intent, independent of suggested or edited plan nodes."""

import re

from core.project_inspector import expand_target_scope, path_matches_scope


_DENY_PATHS = re.compile(
    r"(?:(?:不要|禁止|请勿|不得|不允许|不能)\s*(?:修改|改动|编辑|更改|写入|改)"
    r"|\b(?:do not|don't|never)\s+(?:modify|edit|change|touch)\b)"
    r"\s*[`'\"]?(?=(?:[\w.-]+/|[\w-]+\.\w+))([^，。；;！\n,]+)", re.I,
)


def forbidden_paths(goal: str, files: list[str]) -> list[str]:
    blocked = []
    for clause in _DENY_PATHS.findall(goal.replace("\\", "/")):
        blocked.extend(named_files(clause, files))
        for path in re.findall(r"(?<![\w./-])(?:[\w.-]+/)+(?=$|[\s、`'\"])", clause):
            blocked.append(path)
    return list(dict.fromkeys(blocked))


def is_readonly_goal(goal: str) -> bool:
    text = re.sub(r"^(?:(?:请|帮我|麻烦|please\b)\s*)+", "", goal.strip().lower())
    text = _DENY_PATHS.sub("", text)
    if re.search(
        r"(?:只读|(?:不要|无需|禁止|请勿|不得|不允许|不能|不做|不)\s*(?:任何)?(?:修改|改动|编辑|写入|改码|改代码|编码|更改|修复|实现)(?:任何)?(?:代码|文件|仓库|项目|源码|内容|[，。！\s]|$))"
        r"|\b(?:read[- ]only|(?:do not|don't|without|never)\s+(?:modify|modifying|edit|editing|change|changing|write|writing|touch)\b)", text,
    ):
        return True
    if re.search(r"(?:只|仅|仅需|只需)(?:做)?(?:分析|调研|研究|审查|评估|解释|梳理)|\bonly (?:analy[sz]e|review|inspect)\b", text):
        return True
    if not re.match(r"(?:先)?(?:分析|调研|研究|审查|评估|解释|梳理|了解|analy[sz]e\b|investigate\b|review\b|explain\b|assess\b)", text):
        return False
    text = re.sub(r"(?:给出|提供|提出|输出|讨论)?(?:修复|优化|重构)(?:方案|建议|思路|空间|机会|可行性)|(?:给出|提供|提出|输出)修改(?:方案|建议|思路)|实现(?:逻辑|方式|原理|细节|机制|结构)", "", text)
    return not re.search(
        r"修复|修改|改动|实现|重构|优化|新增|添加|删除|部署|落地|编码|创建|更新|替换|开发|"
        r"\b(?:fix|implement|modify|refactor|optimize|add|delete|deploy|build)\b", text,
    )


def requires_failure(goal: str) -> bool:
    return bool(re.search(r"基线(?:测试)?(?:必须|需要|应当|要)?(?:先)?失败|已有失败用例|回归用例失败|\btdd\b|failing baseline", goal, re.I))


def named_files(goal: str, files: list[str]) -> list[str]:
    """Match complete paths and unique basenames without matching their parent directories."""
    text = goal.replace("\\", "/").casefold()
    names: dict[str, list[str]] = {}
    for path in files:
        names.setdefault(path.rsplit("/", 1)[-1].casefold(), []).append(path)
    matches = []
    for name, paths in names.items():
        if name not in text:
            continue
        for path in paths:
            needle = name if len(paths) == 1 else path.casefold()
            if len(paths) == 1 and path.casefold() in text:
                needle = path.casefold()
            match = re.search(r"(?<![a-z0-9_./-])(?:\./)?" + re.escape(needle) + r"(?![a-z0-9_/-]|\.[a-z0-9])", text)
            if match:
                matches.append((match.start(), path))
    return [path for _, path in sorted(matches)]


def restricted_files(goal: str, files: list[str]) -> list[str] | None:
    restriction = re.search(
        r"(?:只|仅)(?:允许|能|可|能对|限于)?\s*(?:改动|更改|修改|编辑|改|写入)|(?:only\s+(?:modify|edit|change)|(?:modify|edit|change)\s+only)\b",
        goal, re.I,
    )
    if not restriction:
        return None
    clause = re.split(r"[，。；;！\n]|(?:测试|参考|读取|只读|不要|禁止)", goal[restriction.end():], 1)[0]
    explicit = named_files(clause, files)
    if explicit:
        return explicit
    if re.search(r"这个文件|该文件|这一个文件|this file", clause, re.I):
        preceding = named_files(goal[:restriction.start()], files)
        return preceding if len(preceding) == 1 else []
    # Unresolved paths must never silently become whole-project permission.
    directory = re.match(r"\s*[`'\"]?((?:[\w.-]+/)+)(?:[`'\"\s]|$)", clause)
    if directory and any(p.startswith(directory[1]) for p in files):
        return [directory[1]]
    return []


def write_scopes(plan: dict) -> list[str]:
    return list(dict.fromkeys(
        path for node in plan.get("nodes", [])
        if node["role"].lower() == "coding" and not node.get("merge_candidates")
        for path in (node.get("target_files") or plan.get("target_files") or [])
    ))


def check_task_constraints(goal: str, plan: dict, files: list[str], *, readonly=False,
                           write_limit: list[str] | None = None, require_failure=False) -> None:
    if not any(n["role"].lower() == "coding" for n in plan["nodes"]):
        return
    if readonly or is_readonly_goal(goal):
        raise ValueError("只读任务不能包含编码、审查交付或分支写入，请改为仅调研。")
    if (requires_failure(goal) or require_failure) and not plan.get("require_failing_baseline"):
        raise ValueError("任务要求基线测试先失败，不能在计划中关闭。")
    targets = expand_target_scope(write_scopes(plan), files)
    denied = forbidden_paths(goal, files)
    if any(path_matches_scope(path, rule) for path in targets for rule in denied):
        raise ValueError(f"编码范围包含禁止修改的路径，请复核：{denied[:5]}")
    for limit in (restricted_files(goal, files), write_limit):
        if limit is None:
            continue
        outside = [path for path in targets if not any(path_matches_scope(path, s) for s in limit)]
        if not limit or outside:
            raise ValueError(f"编码范围超出任务允许修改的文件，请复核：{outside[:5]}")
