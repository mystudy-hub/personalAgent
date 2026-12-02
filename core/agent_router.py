"""Role-decoupled Agent Router with fallback ordering and cross-engine review selection."""

from dataclasses import dataclass, field
import time
from typing import Any

from core.cli_adapter import CLIAdapter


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
                 review_adapters: dict[str, Any] | None = None, clock=time.monotonic):
        self._adapters: dict[str, CLIAdapter] = {adapter.engine_id: adapter for adapter in adapters}
        self._review_adapters: dict[str, Any] = dict(review_adapters or {})
        for adapter in adapters:
            if hasattr(adapter, "review_candidate"):
                self._review_adapters.setdefault(adapter.engine_id, adapter)
        self.policy = policy or RoutePolicy()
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

    def coding_candidates(self, project_id: str, *, preferred_engine: str | None = None) -> list[CLIAdapter]:
        order = list(self.policy.project_coding_overrides.get(project_id, self.policy.coding_order))
        if preferred_engine in order:
            order = [preferred_engine] + [e for e in order if e != preferred_engine]
        selected: list[CLIAdapter] = []
        seen: set[str] = set()
        for engine_id in self._available_first("coding", order):
            if engine_id in self._adapters and engine_id not in seen:
                selected.append(self._adapters[engine_id])
                seen.add(engine_id)
        return selected

    def select_reviewer(self, project_id: str, *, coding_executor: str | None = None,
                        preferred_engine: str | None = None) -> tuple[str, Any] | None:
        candidates = self.review_candidates(project_id, coding_executor=coding_executor,
                                            preferred_engine=preferred_engine)
        return candidates[0] if candidates else None

    def review_candidates(self, project_id: str, *, coding_executor: str | None = None,
                          preferred_engine: str | None = None,
                          coding_executors: tuple[str, ...] = ()) -> list[tuple[str, Any]]:
        """Order eligible reviewers, with heterogeneous reviewers first."""
        order = list(self.policy.project_review_overrides.get(project_id, self.policy.review_order))
        if preferred_engine in order:
            order = [preferred_engine] + [e for e in order if e != preferred_engine]
        available = [e for e in dict.fromkeys(order) if e in self._review_adapters]
        available = self._available_first("review", available)
        authors = set(coding_executors)
        if coding_executor:
            authors.add(coding_executor)
        if authors:
            heterogeneous = [e for e in available if e not in authors]
            available = heterogeneous if self.policy.require_cross_engine_review else (
                heterogeneous + [e for e in available if e in authors]
            )
        return [(e, self._review_adapters[e]) for e in available]

    def resolve_node_candidates(self, project_id: str, *, role: str,
                                preferred_engine: str | None = None,
                                coding_executor: str | None = None) -> list[Any]:
        normalized = role.lower()
        if normalized == "coding":
            return self.coding_candidates(project_id, preferred_engine=preferred_engine)
        if normalized == "review":
            return [adapter for _, adapter in self.review_candidates(
                project_id, coding_executor=coding_executor, preferred_engine=preferred_engine)]
        return []
