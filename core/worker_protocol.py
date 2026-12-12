"""Typed role results and the side-effect-free M2 role simulation."""

from hashlib import sha256
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.workflow_options import workflow
from core.task_constraints import forbidden_paths


class RoleResult(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Finding(RoleResult):
    finding: str = Field(min_length=1, max_length=2000)
    sources: list[str] = Field(min_length=1, max_length=20)


class ResearchResult(RoleResult):
    kind: Literal["findings"] = "findings"
    source_file: str = Field(min_length=1, max_length=260)
    finding: str = Field(min_length=1, max_length=4000)
    findings: list[Finding] = Field(default_factory=list, max_length=20)
    coverage: dict | None = None


class TestEvidence(RoleResult):
    command: str = Field(min_length=1, max_length=500)
    baseline_exit: int
    candidate_exit: int


class CodingResult(RoleResult):
    kind: Literal["candidate"] = "candidate"
    source_file: str = Field(min_length=1, max_length=260)
    change: str = Field(min_length=1, max_length=2000)
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    evidence: TestEvidence | None = None


class ReviewDefect(RoleResult):
    id: str = Field(min_length=1, max_length=64)
    severity: Literal["blocker", "major", "minor"] = "major"
    file: str | None = Field(default=None, max_length=260)
    summary: str = Field(min_length=1, max_length=400)
    fix_hint: str | None = Field(default=None, max_length=400)


class RequirementCheck(RoleResult):
    id: str = Field(min_length=1, max_length=64)
    status: Literal["pass", "fail", "unverified"]
    evidence: str = Field(max_length=1000)


class ReviewResult(RoleResult):
    kind: Literal["review"] = "review"
    candidate_id: str
    verdict: Literal["pass", "revise"]
    reason: str = Field(min_length=1, max_length=1000)
    defects: list[ReviewDefect] = Field(default_factory=list, max_length=20)
    checks: list[RequirementCheck] = Field(default_factory=list, max_length=100)


def review_contract(task: dict) -> dict:
    plan = task.get("plan") or {}
    snapshot = plan.get("execution_snapshot") or {}
    goals = [line.strip() for line in re.split(r"[\n；;。]+", task["goal"]) if line.strip()]
    if len(goals) > 80:
        goals = goals[:79] + ["；".join(goals[79:])]
    denied = forbidden_paths(task["goal"], snapshot.get("read_files", []))
    requirements = [{"id": f"goal-{i}", "text": text} for i, text in enumerate(goals, 1)]
    requirements.extend({"id": "node-" + node["id"], "text": node["acceptance"]}
                        for node in plan.get("nodes", []) if node.get("acceptance") and node["role"] != "Research")
    operations = workflow(plan).describe()
    if operations:
        requirements.append({"id": "file-operations", "text": "核对文件操作 " + "、".join(operations)})
    return {
        "goal": task["goal"],
        "requirements": requirements,
        "write_files": snapshot.get("write_files", plan.get("target_files", ["csv_import.py"])),
        "forbidden": ["禁止越界写入和未授权的增删或重命名", "禁止修改原工作区和基线分支", "禁止跳过回归测试",
                      *["禁止修改 " + path for path in denied]],
        "require_failing_baseline": plan.get("require_failing_baseline", True),
    }


def review_problem(review: ReviewResult, requirements: list[dict]) -> str | None:
    if any(d.severity == "blocker" for d in review.defects):
        return "审查仍存在阻断缺陷，请修复后重新验证。"
    expected = {r["id"] for r in requirements}
    received = {check.id for check in review.checks}
    if len(received) != len(review.checks) or received - expected:
        return "验收项重复或与任务不匹配，请按原始清单重新审查。"
    passed = {check.id for check in review.checks if check.status == "pass" and check.evidence.strip()}
    if expected - passed:
        return "验收项未通过或缺少证据：" + ", ".join(sorted(expected - passed))[:800]
    return None


def defect_signature(defect: dict | ReviewDefect) -> str:
    """Stable normalized key for tracking whether a review defect persists across rounds."""
    if isinstance(defect, ReviewDefect):
        file_part = (defect.file or "").strip().lower()
        summary_part = " ".join(defect.summary.strip().lower().split())[:120]
        id_part = defect.id.strip().lower()
    else:
        file_part = str(defect.get("file") or "").strip().lower()
        summary_part = " ".join(str(defect.get("summary") or "").strip().lower().split())[:120]
        id_part = str(defect.get("id") or "").strip().lower()
    return f"{file_part}|{id_part or summary_part}|{summary_part}"


RESULT_TYPES = {"research": ResearchResult, "coding": CodingResult, "review": ReviewResult}


def candidate_digest(change: str) -> str:
    return sha256(change.encode()).hexdigest()


def evidence_problem(candidate: CodingResult) -> str | None:
    if candidate.digest != candidate_digest(candidate.change):
        return "Candidate digest does not match the simulated change"
    if candidate.evidence is None:
        return "Candidate is missing runtime test evidence"
    if candidate.evidence.baseline_exit != 1 or candidate.evidence.candidate_exit != 0:
        return "Candidate lacks a failing baseline and a passing regression"
    return None


def simulate_role(node_id: str, previous: dict | None) -> RoleResult:
    if node_id == "research":
        return ResearchResult(source_file="csv_import.py", finding="Empty record from CSV reader")
    if node_id == "coding":
        findings = ResearchResult.model_validate(previous["payload"])
        change = "Simulated CSV importer skips empty records"
        return CodingResult(
            source_file=findings.source_file, change=change, digest=candidate_digest(change),
            evidence=TestEvidence(command="python -B -m unittest -v", baseline_exit=1, candidate_exit=0),
        )
    candidate = CodingResult.model_validate(previous["payload"])
    problem = evidence_problem(candidate)
    return ReviewResult(candidate_id=previous["attempt_id"], verdict="revise" if problem else "pass",
                        reason=problem or "Simulated candidate matches runtime test evidence")
