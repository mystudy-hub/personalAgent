"""Bounded progressive observation and WaitAll batch aggregation for tasks (V2.0 Phase 1)."""

import json

from core.task_manager import TaskManager


DEFAULT_OBSERVE_MAX_BYTES = 8192
MIN_OBSERVE_MAX_BYTES = 512
MAX_OBSERVE_MAX_BYTES = 65536

_STATUS_EXIT_CODES = {
    "SUCCEEDED": 0,
    "FAILED": 3,
    "CANCELLED": 4,
    "WAITING_APPROVAL": 5,
    "BLOCKED": 5,
}


def task_exit_code(status: str) -> int:
    """Map task lifecycle status to Cospan-compatible structured exit code (0/2/3/4/5)."""
    return _STATUS_EXIT_CODES.get(status, 2)


def aggregate_exit_code(codes: list[int]) -> int:
    """Aggregate batch exit codes with priority: failed(3) > attention(5) > running(2) > cancelled(4) > done(0)."""
    if not codes:
        return 0
    for code in (3, 5, 2, 4, 0):
        if code in codes:
            return code
    return codes[0]


def _utf8_size(doc: dict) -> int:
    return len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _clip(text: str | None, limit: int) -> str | None:
    if text is None or len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _summarize_artifact(artifact: dict) -> dict:
    payload = artifact.get("payload") or {}
    kind = payload.get("kind") or "artifact"
    entry: dict = {
        "attempt_id": artifact.get("attempt_id"),
        "node_id": artifact.get("node_id"),
        "kind": kind,
    }
    if kind == "tested_git_candidate":
        diff_text = payload.get("diff") or ""
        entry["executor"] = payload.get("executor")
        entry["baseline_exit"] = payload.get("baseline_exit")
        entry["candidate_exit"] = payload.get("candidate_exit")
        entry["diff_bytes"] = len(diff_text.encode("utf-8", errors="replace"))
        entry["excerpt"] = _clip(diff_text, 600)
    else:
        raw_excerpt = payload.get("finding") or payload.get("reason") or payload.get("change") or ""
        if raw_excerpt:
            entry["excerpt"] = _clip(str(raw_excerpt), 300)
        if "verdict" in payload:
            entry["verdict"] = payload["verdict"]
    return entry


def _enforce_single_byte_budget(doc: dict, max_bytes: int) -> dict:
    if _utf8_size(doc) <= max_bytes:
        return doc
    doc["truncated"] = True

    for art in doc["artifacts"]:
        if "excerpt" in art and art["excerpt"]:
            art["excerpt"] = _clip(art["excerpt"], 120)
    if _utf8_size(doc) <= max_bytes:
        return doc

    for art in doc["artifacts"]:
        art.pop("excerpt", None)
    if _utf8_size(doc) <= max_bytes:
        return doc

    doc["recent_events"] = doc["recent_events"][-3:]
    if _utf8_size(doc) <= max_bytes:
        return doc

    doc["recent_events"] = []
    if _utf8_size(doc) <= max_bytes:
        return doc

    doc.pop("nodes", None)
    if _utf8_size(doc) <= max_bytes:
        return doc

    doc["artifacts"] = doc["artifacts"][-2:]
    if _utf8_size(doc) <= max_bytes:
        return doc

    doc["artifacts"] = []
    doc["blocked_reason"] = _clip(doc.get("blocked_reason"), 160)
    doc["title"] = _clip(doc.get("title"), 80)
    if _utf8_size(doc) <= max_bytes:
        return doc

    doc["latest_delivery"] = None
    doc["blocked_reason"] = _clip(doc.get("blocked_reason"), 60)
    doc["title"] = _clip(doc.get("title"), 40)
    if _utf8_size(doc) <= max_bytes:
        return doc
    doc["blocked_reason"] = None
    doc["title"] = ""
    if _utf8_size(doc) <= max_bytes:
        return doc
    return {key: doc[key] for key in ("task_id", "status", "exit_code", "needs_attention", "truncated")}


def observe_task(manager: TaskManager, task_id: str, *, max_bytes: int = DEFAULT_OBSERVE_MAX_BYTES) -> dict:
    """Build a bounded progressive-disclosure snapshot for a single task."""
    if not (MIN_OBSERVE_MAX_BYTES <= max_bytes <= MAX_OBSERVE_MAX_BYTES):
        raise ValueError(f"max_bytes must be between {MIN_OBSERVE_MAX_BYTES} and {MAX_OBSERVE_MAX_BYTES}")

    task = manager.get_task(task_id)
    summary = manager.summary(task_id)
    events = manager.recent_event_heads(task_id, 10)

    plan = summary.get("plan") if isinstance(summary.get("plan"), dict) else None
    nodes = plan.get("nodes") if plan else None
    total_nodes = len(nodes) if isinstance(nodes, list) else 0
    idx = task["checkpoint"]
    current_node = nodes[idx]["id"] if isinstance(nodes, list) and 0 <= idx < len(nodes) else None
    if task.get("parallel_nodes"):
        current_node = next((node["node_id"] for node in summary["nodes"] if node["status"] == "RUNNING"), None)

    deliveries = summary.get("deliveries") or []
    latest_delivery = None
    if deliveries:
        d = deliveries[-1]
        ev = d.get("evidence") or {}
        latest_delivery = {
            "id": d.get("id"),
            "target": d.get("target"),
            "decision": d.get("decision"),
            "receipt": d.get("receipt"),
            "coding_executor": ev.get("coding_executor"),
            "review_executor": ev.get("review_executor"),
            "baseline_exit": ev.get("baseline_exit"),
            "candidate_exit": ev.get("candidate_exit"),
        }

    exit_code = task_exit_code(task["status"])
    doc = {
        "task_id": task["id"],
        "project_id": task["project_id"],
        "title": task["title"],
        "status": task["status"],
        "exit_code": exit_code,
        "needs_attention": exit_code == 5,
        "progress": {
            "checkpoint": task["checkpoint"],
            "total_nodes": total_nodes,
            "current_node": current_node,
            "review_round": task["review_round"],
        },
        "blocked_reason": _clip(task.get("blocked_reason"), 400),
        "artifacts": [_summarize_artifact(art) for art in (summary.get("artifacts") or [])],
        "nodes": [{key: node[key] for key in (
            "node_id", "position", "role", "status", "attempt_id", "artifact_attempt_id",
        )} for node in summary["nodes"]],
        "latest_delivery": latest_delivery,
        "recalled_memories_count": len(summary.get("recalled_memories") or []),
        "recent_events": [{"sequence": ev["sequence"], "kind": ev["kind"]} for ev in events],
        "truncated": False,
    }
    return _enforce_single_byte_budget(doc, max_bytes)


def observe_batch(manager: TaskManager, task_ids: list[str], *, max_bytes: int = DEFAULT_OBSERVE_MAX_BYTES,
                  offset: int = 0) -> dict:
    """Observe a batch of tasks with WaitAll-style completion flags and aggregate exit code."""
    if not (MIN_OBSERVE_MAX_BYTES <= max_bytes <= MAX_OBSERVE_MAX_BYTES):
        raise ValueError(f"max_bytes must be between {MIN_OBSERVE_MAX_BYTES} and {MAX_OBSERVE_MAX_BYTES}")

    unique_ids: list[str] = []
    for tid in task_ids:
        cleaned = tid.strip()
        if cleaned and cleaned not in unique_ids:
            unique_ids.append(cleaned)
    if not 0 <= offset <= len(unique_ids):
        raise ValueError("offset is outside the batch")

    items: list[dict] = []
    codes: list[int] = []
    for tid in unique_ids:
        task = manager.get_task(tid)
        code = task_exit_code(task["status"])
        codes.append(code)
        items.append({
            "task_id": task["id"],
            "status": task["status"],
            "exit_code": code,
            "needs_attention": code == 5,
            "checkpoint": task["checkpoint"],
            "blocked_reason": _clip(task.get("blocked_reason"), 160),
        })

    agg = aggregate_exit_code(codes)
    doc = {
        "tasks": items[offset:],
        "all_settled": all(code in (0, 3, 4, 5) for code in codes),
        "all_terminal": all(code in (0, 3, 4) for code in codes),
        "any_attention": any(code == 5 for code in codes),
        "aggregate_exit_code": agg,
        "truncated": False,
        "next_offset": None,
    }

    if _utf8_size(doc) > max_bytes:
        doc["truncated"] = True
        for item in doc["tasks"]:
            item["blocked_reason"] = _clip(item.get("blocked_reason"), 40)
        while _utf8_size(doc) > max_bytes and doc["tasks"]:
            doc["tasks"].pop()
            doc["next_offset"] = offset + len(doc["tasks"])
    return doc
