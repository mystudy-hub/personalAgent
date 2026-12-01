"""Role-decoupled Agent Router with fallback ordering and cross-engine review selection."""

from dataclasses import dataclass, field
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
                 review_adapters: dict[str, Any] | None = None):
        self._adapters: dict[str, CLIAdapter] = {adapter.engine_id: adapter for adapter in adapters}
        self._review_adapters: dict[str, Any] = dict(review_adapters or {})
        for adapter in adapters:
            if hasattr(adapter, "review_candidate"):
                self._review_adapters.setdefault(adapter.engine_id, adapter)
        self.policy = policy or RoutePolicy()

    def registered_engines(self) -> tuple[str, ...]:
        return tuple(self._adapters)

    def coding_candidates(self, project_id: str, *, preferred_engine: str | None = None) -> list[CLIAdapter]:
        order = list(self.policy.project_coding_overrides.get(project_id, self.policy.coding_order))
        if preferred_engine in order:
            order = [preferred_engine] + [e for e in order if e != preferred_engine]
        selected: list[CLIAdapter] = []
        seen: set[str] = set()
        for engine_id in order:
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
                          preferred_engine: str | None = None) -> list[tuple[str, Any]]:
        """Order eligible reviewers, with heterogeneous reviewers first."""
        order = list(self.policy.project_review_overrides.get(project_id, self.policy.review_order))
        if preferred_engine in order:
            order = [preferred_engine] + [e for e in order if e != preferred_engine]
        available = [e for e in dict.fromkeys(order) if e in self._review_adapters]
        if coding_executor:
            heterogeneous = [e for e in available if e != coding_executor]
            available = heterogeneous if self.policy.require_cross_engine_review else (
                heterogeneous + [e for e in available if e == coding_executor]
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
