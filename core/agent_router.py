"""Role-decoupled Agent Router with fallback ordering and cross-engine review selection."""

from dataclasses import dataclass, field
import time
from typing import Any

from core.cli_adapter import CLIAdapter


def resolve_engine_mode(node: dict, project_default: str | None) -> tuple[str, str | None]:
    """Apply the project default when an older plan omits routing options."""
    explicit_mode = node.get("engine_mode")
    if explicit_mode == "auto":
        return "auto", None
    preferred = node.get("preferred_engine") or project_default
    return explicit_mode or ("prefer" if preferred else "auto"), preferred


@dataclass(frozen=True)
class RoutePolicy:
    coding_order: tuple[str, ...] = ("codex", "claude_code")
    review_order: tuple[str, ...] = ("claude_code", "codex")
    project_coding_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    project_review_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    require_cross_engine_review: bool = True


class AgentRouter:
    """Resolve ordered Coding fallbacks and heterogeneous Review engines."""

    def __init__(self, adapters: list[CLIAdapter], *, policy: RoutePolicy | None = None,
                 review_adapters: dict[str, Any] | None = None,
                 review_project_grants: dict[str, frozenset[str]] | None = None, clock=time.monotonic):
        self._adapters: dict[str, CLIAdapter] = {adapter.engine_id: adapter for adapter in adapters}
        self._review_adapters: dict[str, Any] = dict(review_adapters or {})
        for adapter in adapters:
            if hasattr(adapter, "review_candidate"):
                self._review_adapters.setdefault(adapter.engine_id, adapter)
        self.policy = policy or RoutePolicy()
        self._review_project_grants = review_project_grants or {}
        self.clock = clock
        self._cooldown: dict[tuple[str, str], float] = {}

    def report(self, role: str, engine: str, *, available: bool):
        key = (role, engine)
        if available:
            self._cooldown.pop(key, None)
        else:
            self._cooldown[key] = self.clock() + 30

    def _available_first(self, role, order):
        now = self.clock()
        return sorted(order, key=lambda engine: self._cooldown.get((role, engine), 0) > now)

    def registered_engines(self) -> tuple[str, ...]:
        return tuple(self._adapters)

    def configured_role_engines(self) -> tuple[list[str], list[str]]:
        """Return policy-allowed CLI engines in configured order, independent of health."""
        coding = [engine for engine in dict.fromkeys(self.policy.coding_order) if engine in self._adapters]
        review = [engine for engine in dict.fromkeys(self.policy.review_order) if engine in self._review_adapters]
        return coding, review

    def effective_coding_order(self, project_id: str) -> list[str]:
        """Return project-scoped allowed coding engine order."""
        order = self.policy.project_coding_overrides.get(project_id, self.policy.coding_order)
        return [engine for engine in dict.fromkeys(order) if engine in self._adapters]

    def effective_review_order(self, project_id: str) -> list[str]:
        """Return project-scoped allowed review engine order."""
        order = self.policy.project_review_overrides.get(project_id, self.policy.review_order)
        return [engine for engine in dict.fromkeys(order)
                if engine in self._review_adapters and (engine not in self._review_project_grants
                                                       or project_id in self._review_project_grants[engine])]

    def is_cooling_down(self, role: str, engine_id: str) -> bool:
        return self._cooldown.get((role, engine_id), 0) > self.clock()

    def coding_candidates(
        self,
        project_id: str,
        *,
        preferred_engine: str | None = None,
        engine_mode: str = "prefer",
    ) -> list[CLIAdapter]:
        order = list(self.policy.project_coding_overrides.get(project_id, self.policy.coding_order))
        if engine_mode == "lock" and preferred_engine:
            if preferred_engine in order and preferred_engine in self._adapters:
                return [self._adapters[preferred_engine]]
            return []
        if engine_mode != "auto" and preferred_engine in order:
            order = [preferred_engine] + [e for e in order if e != preferred_engine]
        selected: list[CLIAdapter] = []
        seen: set[str] = set()
        for engine_id in self._available_first("coding", order):
            if engine_id in self._adapters and engine_id not in seen:
                selected.append(self._adapters[engine_id])
                seen.add(engine_id)
        return selected

    def select_reviewer(
        self,
        project_id: str,
        *,
        coding_executor: str | None = None,
        preferred_engine: str | None = None,
        coding_executors: tuple[str, ...] = (),
        engine_mode: str = "prefer",
    ) -> tuple[str, Any] | None:
        candidates = self.review_candidates(
            project_id,
            coding_executor=coding_executor,
            preferred_engine=preferred_engine,
            coding_executors=coding_executors,
            engine_mode=engine_mode,
        )
        return candidates[0] if candidates else None

    def review_candidates(
        self,
        project_id: str,
        *,
        coding_executor: str | None = None,
        preferred_engine: str | None = None,
        coding_executors: tuple[str, ...] = (),
        engine_mode: str = "prefer",
    ) -> list[tuple[str, Any]]:
        """Order eligible reviewers, with heterogeneous reviewers first."""
        order = self.effective_review_order(project_id)
        authors = set(coding_executors)
        if coding_executor:
            authors.add(coding_executor)
        if engine_mode == "lock" and preferred_engine:
            if preferred_engine not in order or preferred_engine not in self._review_adapters:
                return []
            if authors and self.policy.require_cross_engine_review and preferred_engine in authors:
                return []
            return [(preferred_engine, self._review_adapters[preferred_engine])]
        if engine_mode != "auto" and preferred_engine in order:
            order = [preferred_engine] + [e for e in order if e != preferred_engine]
        available = [e for e in dict.fromkeys(order) if e in self._review_adapters]
        available = self._available_first("review", available)
        if authors:
            heterogeneous = [e for e in available if e not in authors]
            available = heterogeneous if self.policy.require_cross_engine_review else (
                heterogeneous + [e for e in available if e in authors]
            )
        return [(e, self._review_adapters[e]) for e in available]

    def resolve_node_candidates(
        self,
        project_id: str,
        *,
        role: str,
        preferred_engine: str | None = None,
        coding_executor: str | None = None,
        coding_executors: tuple[str, ...] = (),
        engine_mode: str = "prefer",
    ) -> list[Any]:
        normalized = role.lower()
        if normalized == "coding":
            return self.coding_candidates(
                project_id, preferred_engine=preferred_engine, engine_mode=engine_mode,
            )
        if normalized == "review":
            return [
                adapter
                for _, adapter in self.review_candidates(
                    project_id,
                    coding_executor=coding_executor,
                    coding_executors=coding_executors,
                    preferred_engine=preferred_engine,
                    engine_mode=engine_mode,
                )
            ]
        return []
