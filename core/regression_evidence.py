"""Parse host-captured regression output and validate it again before sign-off."""

from dataclasses import dataclass
import re


RESERVED_SUPERVISION_EXITS = frozenset({124, 125})


@dataclass(frozen=True)
class RepoTestResult:
    exit_code: int
    output: bytes
    status: str = "exited"


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SETUP = re.compile(
    r"ModuleNotFoundError:|ImportError:|Failed to import test module|cannot find module|"
    r"command not found|No module named |error collecting |can't open file |No such file or directory|"
    r"unrecognized arguments:|^npm (?:err!|error)\s+(?:missing script\b|code (?:ENOENT|EJSONPARSE)\b|"
    r"could not read package\.json)|^(?:sh|bash|/bin/sh):[^\n]*: not found\s*$|"
    r"is not recognized as an internal or external command|^Error: no test specified|^ERROR: (?:setUp|tearDown)(?:Class|Module)\b",
    re.I | re.M,
)
_FAILURE = re.compile(
    r"^(?:FAIL: |ERROR: |FAILED |✖ |not ok \d+ - |[ \t]*× )([^\n\r]{1,250})", re.M
)
_PYTEST = re.compile(
    r"^(?:=+\s*)?(\d+ (?:passed|failed|skipped|errors?|xfailed|xpassed|deselected|warnings?)"
    r"(?:, \d+ \w+)*) in \d+(?:\.\d+)?s\b", re.M
)


def _counts(text):
    """Return total, skipped or pending, and whether the runner reported failures."""
    unit = re.findall(r"^Ran (\d+) tests?\b", text, re.M)
    if unit:
        skipped = re.findall(r"^(?:OK|FAILED) \([^\n]*?skipped=(\d+)", text, re.M)
        return int(unit[-1]), int(skipped[-1]) if skipped else 0, bool(re.search(r"^FAILED \(", text, re.M))
    node = re.findall(r"^(?:ℹ|#) (tests|skipped|todo|fail) (\d+)\s*$", text, re.M)
    counts = {key: int(count) for key, count in node}
    if "tests" in counts:
        return counts["tests"], counts.get("skipped", 0) + counts.get("todo", 0), bool(counts.get("fail"))
    summaries = _PYTEST.findall(text)
    if not summaries:
        summaries = re.findall(r"^[ \t]*Tests:?[ \t]+(\d+ (?:passed|failed|skipped|todo|pending|total).*)$", text, re.M)
    if summaries:
        counts = {key: int(count) for count, key in re.findall(r"(\d+) (\w+)", summaries[-1])}
        skipped = sum(counts.get(k, 0) for k in ("skipped", "todo", "pending"))
        executed = sum(counts.get(k, 0) for k in ("passed", "failed", "xfailed", "xpassed", "error", "errors"))
        return counts.get("total", executed + skipped), skipped, any(counts.get(k) for k in ("failed", "error", "errors"))
    return None, 0, False


def summarize_test_run(result: RepoTestResult) -> dict:
    text = _ANSI.sub("", result.output.decode("utf-8", "replace")).replace("\r", "")
    total, skipped, failed = _counts(text)
    zero = bool(re.search(
        r"(?i)\b(?:ran 0 tests?|collected 0 items?|no (?:tests|test files) (?:ran|found|collected)|0 tests? collected)\b", text))
    failures = list(dict.fromkeys(_FAILURE.findall(text)))[:20]
    skipped_cases = re.findall(r"(?m)^([^\n]{1,250}) \.\.\. skipped(?: |$)", text)
    skipped_cases.extend(re.findall(r"(?m)^(\S+::\S+) SKIPPED\b", text))
    return {
        "status": result.status, "exit": result.exit_code, "tests": total, "skipped": skipped,
        "executed": max(0, total - skipped) if total is not None else None,
        "failed_cases": failures, "skipped_cases": skipped_cases[:100], "reported_failure": failed or bool(failures),
        "zero_tests": zero or total == 0, "setup_error": bool(_SETUP.search(text)),
    }


def _runner(command):
    words = [word.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe") for word in command]
    if not words:
        return None
    if words[0] in ("pytest", "py.test") or any(w == "-m" and n in ("pytest", "unittest")
                                               for w, n in zip(words, words[1:])):
        return "python"
    if words[0] == "node" and "--test" in words:
        return "node"
    return None


def _validate_discovery(result: RepoTestResult, command: list[str], *, baseline: bool, required: bool) -> dict:
    summary = summarize_test_run(result)
    runner = _runner(command)
    if summary["setup_error"] or result.exit_code in (126, 127):
        raise ValueError("测试环境或依赖缺失，请检查命令、脚本和只读依赖。")
    if summary["zero_tests"] or (runner == "python" and result.exit_code == 5):
        raise ValueError("验证不足：没有发现测试，请检查测试命令和只读依赖。")
    if summary["executed"] == 0:
        raise ValueError("验证不足：用例全部跳过或待办，请核对测试环境和筛选条件。")
    if result.exit_code == 0 and summary["reported_failure"]:
        raise ValueError("测试报告包含失败用例，但命令返回成功。请核对脚本退出码。")
    if runner and result.exit_code == 0 and summary["tests"] is None:
        raise ValueError("验证不足：无法识别测试结果，请使用标准测试报告。")
    if baseline and required and (runner or summary["tests"] is not None):
        if result.exit_code != 1 or not summary["failed_cases"]:
            raise ValueError("基线失败缺少具体用例，无法确认缺陷已复现。")
    return summary


def _baseline_summary(result: RepoTestResult, command: list[str], required: bool) -> dict:
    if result.status != "exited":
        raise ValueError(f"Baseline regression did not complete normally ({result.status}, exit {result.exit_code})")
    if result.exit_code in RESERVED_SUPERVISION_EXITS:
        raise ValueError(f"Baseline regression exited with reserved supervision status {result.exit_code}")
    summary = _validate_discovery(result, command, baseline=True, required=required and result.exit_code != 0)
    if required and result.exit_code == 0:
        raise ValueError("Baseline unexpectedly passed when require_failing_baseline=True")
    return summary


def skipped_regressions(baseline, candidate):
    failures = {case.split(" - ", 1)[0] for case in baseline.get("failed_cases", [])}
    return sorted(failures.intersection(candidate.get("skipped_cases", [])))


def regression_problem(evidence: dict, require_fail: bool, additional_tests: list, primary=None) -> str | None:
    """Validate the recorded evidence even if the reviewer said pass. Retain legacy single-command logs."""
    if evidence.get("baseline_status", "exited") != "exited" or evidence["baseline_exit"] in RESERVED_SUPERVISION_EXITS:
        return "Baseline regression timed out or failed supervision"
    if evidence.get("candidate_status", "exited") != "exited":
        return "Candidate regression timed out or failed supervision"
    if require_fail and evidence["baseline_exit"] == 0:
        return "Regression evidence failed"
    summary = evidence.get("test_summary") or {}
    suite = summary.get("runs") or ([summary] if summary else [])
    if additional_tests or summary.get("runs"):
        expected = [" ".join(primary) if primary else evidence["command"], *(" ".join(c) for c in additional_tests)]
        if [r.get("command") for r in suite] != expected:
            return "联合验证命令不匹配或缺少执行记录。"
    for index, run in enumerate(suite):
        base, candidate = run.get("baseline", {}), run.get("candidate", {})
        if index == 0 and base.get("exit") != evidence["baseline_exit"]:
            return "主命令的基线验证记录不一致。"
        for result in (base, candidate):
            if result.get("status") != "exited" or result.get("exit") in (None, 124, 125, 126, 127):
                return "验证记录缺失或进程未正常结束。"
            if (result.get("zero_tests") or result.get("setup_error") or result.get("executed") == 0
                    or result.get("tests") == 0 or (result["exit"] == 0 and result.get("reported_failure"))):
                return "测试未实际执行、环境不完整或退出码与报告矛盾。"
        if require_fail and index == 0 and skipped_regressions(base, candidate):
            return "复现缺陷的用例在候选提交中被跳过。"
        if candidate["exit"]:
            command = run.get("command") or evidence.get("command", "")
            cases = ", ".join(candidate.get("failed_cases", [])[:3])
            return f"Regression evidence failed · {command} · {cases}"[:1000].rstrip(" ·")
    if evidence["candidate_exit"] != 0:
        return "Regression evidence failed"
    return None
