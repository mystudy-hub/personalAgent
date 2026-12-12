"""Bounded, redacted diagnostics suitable for durable task events."""

from contextlib import contextmanager
import os
import re


def redact_diagnostic(value: str | bytes, limit: int | None = 1500) -> str:
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
    secrets = [v for k, v in os.environ.items()
               if len(v) >= 4 and any(word in k.upper() for word in ("TOKEN", "KEY", "SECRET", "PASSWORD"))]
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)\bBearer\s+[^\s\"',;]+", "Bearer [REDACTED]", text)
    text = re.sub(
        r"(?i)((?:api[_-]?key|access[_-]?token|session[_-]?token|token|authorization|password|secret)"
        r"[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,;}]+", r"\1[REDACTED]", text,
    )
    text = re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1[REDACTED]@", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[REDACTED]", text)
    return text if limit is None else text[:limit]


FAILURE_LAYER_META: dict[str, tuple[str, str]] = {
    "harness": (
        "执行框架 (Harness)",
        "检查本机 CLI 探测/登录状态、授权目录边界、只读保护或超时设置。",
    ),
    "model": (
        "模型输出 (Model)",
        "检查模型返回格式、是否实际落盘修改文件，或切换更稳定的模型/CLI。",
    ),
    "loop": (
        "反馈循环 (Loop)",
        "检查审查缺陷清单、回归测试日志或记忆守卫要求，必要时补充需求约束后重投。",
    ),
    "graph": (
        "编排图 (Graph)",
        "检查并行分支目录是否互斥、上游产物是否匹配基线，或调整 DAG 拓扑后重试。",
    ),
}


def classify_failure_layer(
    *,
    phase: str | None = None,
    error_type: str | None = None,
    message: str | None = None,
) -> dict[str, str]:
    """Classify a task or engine failure into Harness / Model / Loop / Graph layers."""
    phase_l = (phase or "").strip().lower()
    err_l = (error_type or "").strip().lower()
    msg_l = (message or "").strip().lower()

    if any(tok in msg_l for tok in (
        "overlapping", "merge", "dependency cycle", "missing_merge", "parallel",
        "baseline changed", "coding source is missing", "integration", "combine_candidates",
        "汇聚", "冲突", "并行分支",
    )):
        layer = "graph"
    elif any(tok in msg_l for tok in (
        "review limit", "did not converge", "non-converg", "guard", "missing evidence",
        "failing baseline", "passing regression", "test_command", "review_verdict",
        "revise", "human_return", "基线测试", "回归测试", "未收敛", "守卫", "审查退回",
    )):
        layer = "loop"
    elif (
        "validationerror" in err_l
        or "jsondecodeerror" in err_l
        or any(tok in msg_l for tok in (
            "candidate contains no changes", "invalid json", "empty text",
            "did not produce an output", "did not identify the current candidate",
            "invalid review", "invalid draft", "invalid main", "model_validate",
            "unapproved tool", "tool call budget",
        ))
    ):
        layer = "model"
    elif (
        phase_l in {"probe", "budget"}
        or err_l in {"timeouterror", "oserror", "filenotfounderror", "permissionerror", "cleanupunconfirmed"}
        or any(tok in msg_l for tok in (
            "timeout", "timed out", "exited with status", "cleanup unconfirmed",
            "read-only file modified", "unexpected file size", "symlink", "reparse", "file inventory changed",
            "expired", "unavailable", "unauthorized", "worker", "lease", "appcontainer",
            "not found", "config", "sandbox", "bwrap", "wsl",
        ))
    ):
        layer = "harness"
    elif phase_l == "review":
        layer = "loop"
    else:
        layer = "harness"

    label, hint = FAILURE_LAYER_META[layer]
    if "基线已变更" in msg_l or "授权已" in msg_l or "已撤销" in msg_l:
        hint = "核对最新提交与可读文件，在修改后重投中重新预检。"
    elif any(item in msg_l for item in ("验证不足", "没有发现测试", "缺少具体用例", "测试环境", "测试报告")):
        hint = "核对测试命令、发现目录和只读依赖，在同一基线上验证失败用例后重投。"
    elif "cleanup unconfirmed" in msg_l:
        hint = "先确认上一进程已退出并检查执行器状态，再重新派发。"
    elif "no model grant" in msg_l:
        hint = "核对 PA_REVIEW_DIFF_ENDPOINTS 与宿主模型端点，重启服务后重试。"
    elif "task model call budget unavailable" in msg_l:
        hint = "剩余调用额度不足以完成调研。请减少调研轮数或调整调用上限后重新预检。"
    elif "budget unavailable" in msg_l or "budget exhausted" in msg_l:
        hint = "调用额度已用完，请核对失败记录与任务范围后重新预检。"
    return {"layer": layer, "label": label, "hint": hint}


@contextmanager
def capture_engine_diagnostics(stderr: bytes):
    try:
        yield
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        error.diagnostics = redact_diagnostic(stderr, limit=None)[-1500:]
        raise
