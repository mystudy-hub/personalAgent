"""Declarative host-enforced memory guard rules for V1.3."""

from fnmatch import fnmatch
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GuardSpec(BaseModel):
    """Declarative, host-evaluated evidence guard bound to an active project memory."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["require_evidence"] = "require_evidence"
    when_path_matches: list[str] = Field(min_length=1, max_length=20)
    when_diff_contains: list[str] = Field(default_factory=list, max_length=10)
    require_test_log_contains: list[str] = Field(default_factory=list, max_length=10)
    require_diff_path_matches: list[str] = Field(default_factory=list, max_length=10)
    require_failing_baseline: bool = False
    message: str = Field(min_length=1, max_length=500)

    @field_validator("when_path_matches", "when_diff_contains", "require_test_log_contains", "require_diff_path_matches")
    @classmethod
    def _clean_terms(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in values:
            text = item.strip()
            if not text or "\x00" in text:
                raise ValueError("Guard rule patterns and terms must be non-empty")
            if text not in cleaned:
                cleaned.append(text)
        return cleaned

    @field_validator("when_path_matches")
    @classmethod
    def _require_path_patterns(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("when_path_matches requires at least one path pattern")
        return values

    @field_validator("message")
    @classmethod
    def _clean_message(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("Guard message must not be empty")
        return text


def validate_guard_spec(raw: dict | None) -> dict | None:
    """Validate and normalize a guard specification dictionary."""
    if raw is None:
        return None
    return GuardSpec.model_validate(raw).model_dump()


def _matches_any(paths: list[str], patterns: list[str]) -> bool:
    return any(fnmatch(path, pattern) for path in paths for pattern in patterns)


def evaluate_plan_guards(guard_memories: list[dict], target_files: list[str]) -> list[dict]:
    """Return soft plan-stage guard hints whose path patterns overlap plan target_files."""
    if not guard_memories or not target_files:
        return []
    hints: list[dict] = []
    for mem in guard_memories:
        spec = mem.get("guard_spec")
        if not isinstance(spec, dict):
            continue
        patterns = spec.get("when_path_matches") or []
        if patterns and _matches_any(target_files, patterns):
            hints.append({
                "memory_id": mem["id"],
                "version": mem["version"],
                "title": mem["title"],
                "message": spec["message"],
                "guard_spec": spec,
            })
    return hints


def evaluate_delivery_guards(
    guard_memories: list[dict],
    *,
    changed_paths: list[str],
    diff_text: str,
    baseline_exit: int,
    candidate_exit: int,
    candidate_log_text: str,
) -> list[dict]:
    """Evaluate active host delivery guards deterministically before approval creation."""
    violations: list[dict] = []
    for mem in guard_memories:
        spec = mem.get("guard_spec")
        if not isinstance(spec, dict):
            continue
        when_paths = spec.get("when_path_matches") or []
        if not when_paths or not _matches_any(changed_paths, when_paths):
            continue
        diff_terms = spec.get("when_diff_contains") or []
        if diff_terms and not all(term in diff_text for term in diff_terms):
            continue

        missing: list[str] = []
        log_terms = spec.get("require_test_log_contains") or []
        if candidate_exit != 0:
            missing.append(f"candidate_exit==0 (got {candidate_exit})")
        if log_terms:
            for term in log_terms:
                if term not in candidate_log_text:
                    missing.append(f"test_log:{term}")

        for req_pattern in spec.get("require_diff_path_matches") or []:
            if not any(fnmatch(path, req_pattern) for path in changed_paths):
                missing.append(f"diff_path:{req_pattern}")

        if spec.get("require_failing_baseline") and baseline_exit == 0:
            missing.append("failing_baseline(baseline_exit!=0)")

        if missing:
            violations.append({
                "memory_id": mem["id"],
                "version": mem["version"],
                "title": mem["title"],
                "message": spec["message"],
                "missing": missing,
            })
    return violations
