"""Role-decoupled Agent Router with fallback ordering and cross-engine review selection."""

from dataclasses import dataclass, field
import time
from typing import Any

from core.cli_adapter import CLIAdapter
from core.execution_options import (
    ExecutionOption,
    display_target_label,
    infer_cli_family,
    infer_runtime,
    normalize_target_id,
)


def resolve_engine_mode(node: dict, project_default: str | None) -> tuple[str, str | None]:
    """Apply the project default when an older plan omits routing options."""
    explicit_mode = node.get("engine_mode")
    if explicit_mode == "auto":
        return "auto", None
    preferred = normalize_target_id(node.get("preferred_engine") or project_default)
    return explicit_mode or ("prefer" if preferred else "auto"), preferred


@dataclass(frozen=True)
class RoutePolicy:
    coding_order: tuple[str, ...] = ("codex", "claude_code")
    review_order: tuple[str, ...] = ("claude_code", "codex")
    project_coding_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    project_review_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    require_cross_engine_review: bool = True
    default_allow_cross_runtime_fallback: bool = False
    project_allow_cross_runtime_fallback: dict[str, bool] = field(default_factory=dict)
    project_allowed_runtimes: dict[str, tuple[str, ...]] = field(default_factory=dict)


class AgentRouter:
    """Resolve ordered Coding fallbacks and heterogeneous Review engines."""

    def __init__(
        self,
        adapters: list[CLIAdapter],
        *,
        policy: RoutePolicy | None = None,
        review_adapters: dict[str, Any] | None = None,
        coding_project_grants: dict[str, frozenset[str]] | None = None,
        review_project_grants: dict[str, frozenset[str]] | None = None,
        option_metadata: dict[str, ExecutionOption] | None = None,
        unavailable_options: list[ExecutionOption] | None = None,
        clock=time.monotonic,
    ):
        self._adapters: dict[str, CLIAdapter] = {}
        for adapter in adapters:
            canonical = normalize_target_id(adapter.engine_id) or adapter.engine_id
            self._adapters[canonical] = adapter
        self._review_adapters: dict[str, Any] = {}
        for key, adapter in (review_adapters or {}).items():
            canonical = normalize_target_id(key) or key
            self._review_adapters[canonical] = adapter
        for adapter in adapters:
            if hasattr(adapter, "review_candidate") and getattr(adapter, "review_enabled", True):
                canonical = normalize_target_id(adapter.engine_id) or adapter.engine_id
                self._review_adapters.setdefault(canonical, adapter)
        self.policy = policy or RoutePolicy()
        self._coding_project_grants = {
            (normalize_target_id(k) or k): v for k, v in (coding_project_grants or {}).items()
        }
        self._review_project_grants = {
            (normalize_target_id(k) or k): v for k, v in (review_project_grants or {}).items()
        }
        self._option_metadata: dict[str, ExecutionOption] = {
            (normalize_target_id(k) or k): v for k, v in (option_metadata or {}).items()
        }
        self._unavailable_options: dict[str, ExecutionOption] = {
            (normalize_target_id(opt.id) or opt.id): opt for opt in (unavailable_options or ())
        }
        self.clock = clock
        self._cooldown: dict[tuple[str, str], float] = {}

    def report(self, role: str, engine: str, *, available: bool):
        canonical = normalize_target_id(engine) or engine
        key = (role, canonical)
        if available:
            self._cooldown.pop(key, None)
        else:
            self._cooldown[key] = self.clock() + 30

    def _available_first(self, role, order, *, preferred_runtime: str | None = None):
        now = self.clock()
        if preferred_runtime is None:
            return sorted(order, key=lambda engine: self._cooldown.get((role, engine), 0) > now)
        return sorted(
            order,
            key=lambda engine: (
                self._cooldown.get((role, engine), 0) > now,
                self.option_runtime(engine) != preferred_runtime,
            ),
        )

    def option_runtime(self, target_id: str) -> str:
        canonical = normalize_target_id(target_id) or target_id
        adapter = self._adapters.get(canonical) or self._review_adapters.get(canonical)
        if adapter is not None:
            rt = getattr(adapter, "runtime", None)
            if isinstance(rt, str) and rt:
                return rt
        meta = self._option_metadata.get(canonical) or self._unavailable_options.get(canonical)
        if meta is not None and isinstance(meta.runtime, str) and meta.runtime:
            return meta.runtime
        return infer_runtime(canonical) or "wsl"

    def option_cli_family(self, target_id: str) -> str:
        canonical = normalize_target_id(target_id) or target_id
        adapter = self._adapters.get(canonical) or self._review_adapters.get(canonical)
        if adapter is not None:
            fam = getattr(adapter, "cli_family", None)
            if isinstance(fam, str) and fam:
                return fam
        meta = self._option_metadata.get(canonical) or self._unavailable_options.get(canonical)
        if meta is not None and isinstance(meta.cli_family, str) and meta.cli_family:
            return meta.cli_family
        return infer_cli_family(canonical) or canonical

    def is_same_cli_family(self, left: str, right: str) -> bool:
        return self.option_cli_family(left) == self.option_cli_family(right)

    def allow_cross_runtime_fallback(self, project_id: str, override: bool | None = None) -> bool:
        if override is not None:
            return bool(override)
        return bool(
            self.policy.project_allow_cross_runtime_fallback.get(
                project_id, self.policy.default_allow_cross_runtime_fallback,
            )
        )

    def allowed_runtimes(
        self,
        project_id: str,
        override: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> frozenset[str] | None:
        raw = override if override is not None else self.policy.project_allowed_runtimes.get(project_id)
        if raw is None:
            return None
        cleaned = frozenset(item for item in raw if isinstance(item, str) and item)
        return cleaned if cleaned else None

    def registered_engines(self) -> tuple[str, ...]:
        return tuple(self._adapters)

    def configured_role_engines(self) -> tuple[list[str], list[str]]:
        """Return policy-allowed CLI engines in configured order, independent of health."""
        coding = [
            canonical
            for raw in self.policy.coding_order
            for canonical in (normalize_target_id(raw) or raw,)
            if canonical in self._adapters
        ]
        review = [
            canonical
            for raw in self.policy.review_order
            for canonical in (normalize_target_id(raw) or raw,)
            if canonical in self._review_adapters
        ]
        return list(dict.fromkeys(coding)), list(dict.fromkeys(review))

    def effective_coding_order(self, project_id: str) -> list[str]:
        """Return project-scoped allowed coding engine order."""
        order = self.policy.project_coding_overrides.get(project_id, self.policy.coding_order)
        normalized = [normalize_target_id(engine) or engine for engine in order]
        return [
            engine for engine in dict.fromkeys(normalized)
            if engine in self._adapters and (
                engine not in self._coding_project_grants
                or project_id in self._coding_project_grants[engine]
            )
        ]

    def effective_review_order(self, project_id: str) -> list[str]:
        """Return project-scoped allowed review engine order."""
        order = self.policy.project_review_overrides.get(project_id, self.policy.review_order)
        normalized = [normalize_target_id(engine) or engine for engine in order]
        return [
            engine for engine in dict.fromkeys(normalized)
            if engine in self._review_adapters and (
                engine not in self._review_project_grants
                or project_id in self._review_project_grants[engine]
            )
        ]

    def is_cooling_down(self, role: str, engine_id: str) -> bool:
        canonical = normalize_target_id(engine_id) or engine_id
        return self._cooldown.get((role, canonical), 0) > self.clock()

    def cooldown_remaining(self, role: str, engine_id: str) -> float:
        canonical = normalize_target_id(engine_id) or engine_id
        remaining = self._cooldown.get((role, canonical), 0) - self.clock()
        return round(remaining, 1) if remaining > 0 else 0.0

    def all_adapters(self) -> dict[str, Any]:
        merged: dict[str, Any] = dict(self._adapters)
        for engine_id, adapter in self._review_adapters.items():
            merged.setdefault(engine_id, adapter)
        return merged

    def option_unavailable_reason(
        self,
        target_id: str | None,
        role: str,
        project_id: str,
        *,
        allowed_runtimes: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> str | None:
        if not target_id:
            return "未指定执行目标"
        canonical = normalize_target_id(target_id) or target_id
        normalized_role = role.lower()
        unavail = self._unavailable_options.get(canonical)
        if unavail is not None and (not unavail.roles or normalized_role in unavail.roles):
            if (normalized_role == "coding" and canonical not in self._adapters) or (
                normalized_role == "review" and canonical not in self._review_adapters
            ):
                return unavail.unavailable_reason or f"{unavail.display_name} 不可用"
        if normalized_role == "coding":
            if canonical not in self._adapters:
                if canonical in self._review_adapters:
                    return "仅支持 review 角色，不支持 coding"
                return f"未接入 {display_target_label(canonical)}"
            if canonical in self._coding_project_grants and project_id not in self._coding_project_grants[canonical]:
                return "项目未授权使用该编码 CLI"
            runtime = self.option_runtime(canonical)
            rt_filter = self.allowed_runtimes(project_id, allowed_runtimes)
            if rt_filter is not None and runtime not in rt_filter:
                return f"项目未允许 {runtime} 运行环境"
            if canonical not in self.effective_coding_order(project_id):
                return "未启用或不在项目允许顺序中"
            return None
        if normalized_role == "review":
            if canonical not in self._review_adapters:
                if canonical in self._adapters:
                    return "仅支持 coding 角色，不支持 review"
                return f"未接入 {display_target_label(canonical)}"
            if canonical in self._review_project_grants and project_id not in self._review_project_grants[canonical]:
                return "项目未授权使用该审查 CLI"
            runtime = self.option_runtime(canonical)
            rt_filter = self.allowed_runtimes(project_id, allowed_runtimes)
            if rt_filter is not None and runtime not in rt_filter:
                return f"项目未允许 {runtime} 运行环境"
            if canonical not in self.effective_review_order(project_id):
                return "未启用或不在项目允许顺序中"
            return None
        return "不支持该节点角色"

    def engine_health(self) -> dict[str, dict[str, Any]]:
        coding_engines, review_engines = self.configured_role_engines()
        all_ids = list(dict.fromkeys([*coding_engines, *review_engines]))
        health: dict[str, dict[str, Any]] = {}
        for engine_id in all_ids:
            roles: list[str] = []
            if engine_id in coding_engines:
                roles.append("coding")
            if engine_id in review_engines:
                roles.append("review")
            coding_rem = self.cooldown_remaining("coding", engine_id)
            review_rem = self.cooldown_remaining("review", engine_id)
            cooling = coding_rem > 0 or review_rem > 0
            runtime = self.option_runtime(engine_id)
            cli_family = self.option_cli_family(engine_id)
            health[engine_id] = {
                "roles": roles,
                "status": "cooling_down" if cooling else "ready",
                "coding_cooling_down": coding_rem > 0,
                "coding_cooldown_remaining": coding_rem,
                "review_cooling_down": review_rem > 0,
                "review_cooldown_remaining": review_rem,
                "runtime": runtime,
                "cli_family": cli_family,
                "display_name": display_target_label(engine_id, runtime=runtime, cli_family=cli_family),
            }
        return health

    def execution_options(self, project_id: str | None = None) -> list[dict[str, Any]]:
        """Return structured runtime + CLI options across ready, cooling, unauthorized, and unavailable items."""
        coding_engines, review_engines = self.configured_role_engines()
        all_adapters = self.all_adapters()
        ordered_ids = list(dict.fromkeys([
            *coding_engines,
            *review_engines,
            *all_adapters.keys(),
            *self._unavailable_options.keys(),
        ]))
        options: list[dict[str, Any]] = []
        for engine_id in ordered_ids:
            if engine_id in self._unavailable_options and engine_id not in all_adapters:
                unavail = self._unavailable_options[engine_id]
                entry = unavail.to_dict()
                entry.update({
                    "available": False,
                    "status": "unavailable",
                    "coding_cooling_down": False,
                    "coding_cooldown_remaining": 0.0,
                    "review_cooling_down": False,
                    "review_cooldown_remaining": 0.0,
                })
                options.append(entry)
                continue

            adapter = all_adapters.get(engine_id)
            meta = self._option_metadata.get(engine_id)
            roles: list[str] = []
            if engine_id in coding_engines or engine_id in self._adapters:
                roles.append("coding")
            if engine_id in review_engines or engine_id in self._review_adapters:
                roles.append("review")
            if not roles and meta is not None:
                roles = list(meta.roles)

            runtime = self.option_runtime(engine_id)
            cli_family = self.option_cli_family(engine_id)
            display_name = (
                meta.display_name
                if meta is not None
                else display_target_label(engine_id, runtime=runtime, cli_family=cli_family)
            )
            version = meta.version if meta is not None else None
            if version is None and adapter is not None:
                raw_ver = getattr(adapter, "expected_version", None)
                if isinstance(raw_ver, str) and raw_ver:
                    version = raw_ver

            exec_mode = meta.execution_mode if meta is not None else None
            if exec_mode is None and adapter is not None:
                raw_mode = getattr(adapter, "execution_mode", None)
                if isinstance(raw_mode, str) and raw_mode:
                    exec_mode = raw_mode
            if exec_mode is None:
                if "coding" in roles:
                    exec_mode = "sandboxed_agent"
                elif adapter is not None and getattr(adapter, "readonly_tools", False) is True:
                    exec_mode = "readonly_review"
                else:
                    exec_mode = "evidence_review"

            coding_grants = self._coding_project_grants.get(engine_id)
            review_grants = self._review_project_grants.get(engine_id)
            coding_authorized_projects = sorted(coding_grants) if coding_grants is not None else None
            review_authorized_projects = sorted(review_grants) if review_grants is not None else None
            if coding_grants is not None and review_grants is not None:
                authorized_projects = sorted(coding_grants | review_grants)
            elif review_grants is not None:
                authorized_projects = review_authorized_projects
            elif coding_grants is not None:
                authorized_projects = coding_authorized_projects
            else:
                authorized_projects = None
            coding_rem = self.cooldown_remaining("coding", engine_id)
            review_rem = self.cooldown_remaining("review", engine_id)
            cooling = coding_rem > 0 or review_rem > 0

            available = True
            status = "cooling_down" if cooling else "ready"
            unavailable_reason: str | None = None
            if project_id is not None:
                coding_ok = "coding" in roles and (coding_grants is None or project_id in coding_grants)
                review_ok = "review" in roles and (review_grants is None or project_id in review_grants)
                if not coding_ok and not review_ok:
                    available = False
                    status = "unauthorized"
                    if "coding" in roles and "review" not in roles:
                        unavailable_reason = "项目未授权使用该编码 CLI"
                    elif "review" in roles and "coding" not in roles:
                        unavailable_reason = "项目未授权使用该审查 CLI"
                    else:
                        unavailable_reason = "项目未授权使用该 CLI"

            options.append({
                "id": engine_id,
                "runtime": runtime,
                "cli_family": cli_family,
                "display_name": display_name,
                "roles": roles,
                "version": version,
                "execution_mode": exec_mode,
                "available": available,
                "status": status,
                "unavailable_reason": unavailable_reason,
                "authorized_projects": authorized_projects,
                "coding_authorized_projects": coding_authorized_projects,
                "review_authorized_projects": review_authorized_projects,
                "coding_cooling_down": coding_rem > 0,
                "coding_cooldown_remaining": coding_rem,
                "review_cooling_down": review_rem > 0,
                "review_cooldown_remaining": review_rem,
            })
        return options

    def coding_candidates(
        self,
        project_id: str,
        *,
        preferred_engine: str | None = None,
        engine_mode: str = "prefer",
        allow_cross_runtime_fallback: bool | None = None,
        allowed_runtimes: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> list[CLIAdapter]:
        preferred = normalize_target_id(preferred_engine)
        order = self.effective_coding_order(project_id)
        rt_filter = self.allowed_runtimes(project_id, allowed_runtimes)
        if rt_filter is not None:
            order = [e for e in order if self.option_runtime(e) in rt_filter]

        if engine_mode == "lock" and preferred:
            if preferred in order and preferred in self._adapters:
                return [self._adapters[preferred]]
            return []

        preferred_runtime: str | None = None
        if engine_mode != "auto" and preferred in order:
            preferred_runtime = self.option_runtime(preferred)
            if not self.allow_cross_runtime_fallback(project_id, allow_cross_runtime_fallback):
                order = [e for e in order if self.option_runtime(e) == preferred_runtime]
            order = [preferred] + [e for e in order if e != preferred]

        selected: list[CLIAdapter] = []
        seen: set[str] = set()
        for engine_id in self._available_first("coding", order, preferred_runtime=preferred_runtime):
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
        allow_cross_runtime_fallback: bool | None = None,
        allowed_runtimes: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> tuple[str, Any] | None:
        candidates = self.review_candidates(
            project_id,
            coding_executor=coding_executor,
            preferred_engine=preferred_engine,
            coding_executors=coding_executors,
            engine_mode=engine_mode,
            allow_cross_runtime_fallback=allow_cross_runtime_fallback,
            allowed_runtimes=allowed_runtimes,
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
        allow_cross_runtime_fallback: bool | None = None,
        allowed_runtimes: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> list[tuple[str, Any]]:
        """Order eligible reviewers, enforcing heterogeneous CLI-family independence."""
        preferred = normalize_target_id(preferred_engine)
        order = self.effective_review_order(project_id)
        rt_filter = self.allowed_runtimes(project_id, allowed_runtimes)
        if rt_filter is not None:
            order = [e for e in order if self.option_runtime(e) in rt_filter]

        authors = {normalize_target_id(a) or a for a in coding_executors if a}
        if coding_executor:
            authors.add(normalize_target_id(coding_executor) or coding_executor)
        author_families = {self.option_cli_family(author) for author in authors}

        if engine_mode == "lock" and preferred:
            if preferred not in order or preferred not in self._review_adapters:
                return []
            if (
                author_families
                and self.policy.require_cross_engine_review
                and self.option_cli_family(preferred) in author_families
            ):
                return []
            return [(preferred, self._review_adapters[preferred])]

        preferred_runtime: str | None = None
        if engine_mode != "auto" and preferred in order:
            preferred_runtime = self.option_runtime(preferred)
            if not self.allow_cross_runtime_fallback(project_id, allow_cross_runtime_fallback):
                order = [e for e in order if self.option_runtime(e) == preferred_runtime]
            order = [preferred] + [e for e in order if e != preferred]

        available = [e for e in dict.fromkeys(order) if e in self._review_adapters]
        available = self._available_first("review", available, preferred_runtime=preferred_runtime)
        if author_families:
            heterogeneous = [e for e in available if self.option_cli_family(e) not in author_families]
            available = (
                heterogeneous
                if self.policy.require_cross_engine_review
                else (heterogeneous + [e for e in available if self.option_cli_family(e) in author_families])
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
        allow_cross_runtime_fallback: bool | None = None,
        allowed_runtimes: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> list[Any]:
        normalized = role.lower()
        if normalized == "coding":
            return self.coding_candidates(
                project_id,
                preferred_engine=preferred_engine,
                engine_mode=engine_mode,
                allow_cross_runtime_fallback=allow_cross_runtime_fallback,
                allowed_runtimes=allowed_runtimes,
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
                    allow_cross_runtime_fallback=allow_cross_runtime_fallback,
                    allowed_runtimes=allowed_runtimes,
                )
            ]
        return []
