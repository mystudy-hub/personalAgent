"""Extract unconfirmed project memory and guard rule drafts from delivered task reports (V1.3)."""

from pathlib import PurePosixPath


def _extract_target_files(plan: dict | None, task: dict) -> list[str]:
    if not isinstance(plan, dict):
        return []
    files: list[str] = []
    for item in plan.get("target_files") or []:
        if isinstance(item, str) and item and item not in files:
            files.append(item)
    for node in plan.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        for item in node.get("target_files") or []:
            if isinstance(item, str) and item and item not in files:
                files.append(item)
    return files


def extract_memory_drafts(task: dict, summary: dict) -> list[dict]:
    """Generate editable memory/guard drafts from a SUCCEEDED task's latest delivered report."""
    deliveries = summary.get("deliveries") or []
    if task.get("status") != "SUCCEEDED" or not deliveries:
        raise ValueError("Only delivered tasks can extract memory drafts")

    delivery = deliveries[-1]
    plan = summary.get("plan") if isinstance(summary.get("plan"), dict) else {}
    evidence = delivery.get("evidence") if isinstance(delivery.get("evidence"), dict) else {}
    target_files = _extract_target_files(plan, task)
    evidence_ref = delivery.get("receipt") or delivery.get("id")
    template_name = plan.get("template") or "task"
    command = evidence.get("command") or "project tests"
    review_info = evidence.get("review") if isinstance(evidence.get("review"), dict) else {}
    review_reason = review_info.get("reason") or "已通过审查与人工交付"
    files_label = ", ".join(target_files) if target_files else "目标仓库文件"

    tags = [str(template_name)]
    for rel in target_files[:5]:
        name = PurePosixPath(rel).name
        if name and name not in tags:
            tags.append(name)

    lesson_content = (
        f"任务目标：{task.get('goal', '').strip()}。"
        f"涉及文件：{files_label}。"
        f"回归命令：{command}（baseline_exit={evidence.get('baseline_exit')}, "
        f"candidate_exit={evidence.get('candidate_exit')}）。"
        f"审查与交付结论：{review_reason}（目标分支 {delivery.get('target')}）。"
    )
    lesson_draft = {
        "category": "project",
        "project_id": task["project_id"],
        "memory_key": f"task-{task['id'][:8]}-lesson",
        "title": f"{task['title']}（交付经验）",
        "content": lesson_content,
        "source": "task_report",
        "credibility": "confirmed_fact",
        "task_id": task["id"],
        "evidence_ref": evidence_ref,
        "tags": tags,
        "trigger_events": ["plan", "coding", "review"],
        "path_patterns": list(target_files),
        "guard_spec": None,
    }
    drafts = [lesson_draft]

    if target_files and evidence.get("candidate_exit") is not None:
        guard_spec = {
            "kind": "require_evidence",
            "when_path_matches": list(target_files),
            "when_diff_contains": [],
            "require_test_log_contains": [],
            "require_diff_path_matches": [],
            "require_failing_baseline": bool(plan.get("require_failing_baseline", False)),
            "message": f"修改 {files_label} 时必须提供通过的回归测试证据（{command}）",
        }
        guard_draft = {
            "category": "project",
            "project_id": task["project_id"],
            "memory_key": f"task-{task['id'][:8]}-guard",
            "title": f"{task['title']}（交付守卫规则）",
            "content": f"修改 {files_label} 前需复核回归命令 `{command}` 的测试证据，防止遗漏兼容性或回归验证。",
            "source": "task_report",
            "credibility": "confirmed_fact",
            "task_id": task["id"],
            "evidence_ref": evidence_ref,
            "tags": tags + ["guard"],
            "trigger_events": ["plan", "coding", "review"],
            "path_patterns": list(target_files),
            "guard_spec": guard_spec,
        }
        drafts.append(guard_draft)

    return drafts
