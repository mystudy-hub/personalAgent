"""Canonical execution target options (runtime + CLI family) and backward-compatible normalization."""

from dataclasses import dataclass
import re


RUNTIMES = ("wsl", "windows")
REGRESSION_RUNTIMES = ("wsl", "windows")

_CLI_DISPLAY_NAMES = {
    "codex": "Codex",
    "claude_code": "Claude Code",
    "pi": "Pi",
    "agy": "Agy",
    "host_model": "宿主模型",
    "host_merge": "宿主合并",
}

_RUNTIME_DISPLAY_NAMES = {
    "wsl": "WSL",
    "windows": "Windows",
    "host": "宿主",
}

_ALIASES = {
    "wsl-codex": "codex",
    "wsl_codex": "codex",
    "wsl-claude-code": "claude_code",
    "wsl-claude_code": "claude_code",
    "wsl_claude_code": "claude_code",
    "wsl-claude": "claude_code",
    "wsl_claude": "claude_code",
    "wsl-pi": "pi",
    "wsl_pi": "pi",
    "wsl-agy": "agy",
    "wsl_agy": "agy",
    "win-claude_code": "win-claude-code",
    "win_claude_code": "win-claude-code",
    "win-claude": "win-claude-code",
    "win_claude": "win-claude-code",
    "windows-claude-code": "win-claude-code",
    "windows-claude_code": "win-claude-code",
    "windows_claude_code": "win-claude-code",
    "win_pi": "win-pi",
    "windows-pi": "win-pi",
    "windows_pi": "win-pi",
    "win_codex": "win-codex",
    "windows-codex": "win-codex",
    "windows_codex": "win-codex",
    "win_agy": "win-agy",
    "windows-agy": "win-agy",
    "windows_agy": "win-agy",
}


def normalize_target_id(raw: str | None) -> str | None:
    """Normalize runtime/CLI aliases into path-safe canonical target IDs."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    return _ALIASES.get(text.lower(), text)


def infer_runtime(target_id: str | None) -> str | None:
    """Infer execution runtime ('wsl', 'windows', or 'host') from a target ID."""
    canonical = normalize_target_id(target_id)
    if canonical is None:
        return None
    lowered = canonical.lower()
    if lowered in {"host_model", "host_merge"}:
        return "host"
    if lowered.startswith(("win-", "win_", "windows-", "windows_")):
        return "windows"
    return "wsl"


def infer_cli_family(target_id: str | None) -> str | None:
    """Extract the underlying CLI family (e.g. codex, claude_code, pi, agy) for cross-review checks."""
    canonical = normalize_target_id(target_id)
    if canonical is None:
        return None
    lowered = canonical.lower()
    if lowered in {"host_model", "host_merge"}:
        return lowered
    for prefix in ("windows-", "windows_", "win-", "win_", "wsl-", "wsl_"):
        if lowered.startswith(prefix):
            lowered = lowered[len(prefix):]
            break
    if lowered in {"claude-code", "claude"}:
        return "claude_code"
    return lowered


def display_target_label(
    target_id: str | None,
    *,
    runtime: str | None = None,
    cli_family: str | None = None,
) -> str:
    """Format a user-facing label such as 'WSL · Codex' or 'Windows · Pi'."""
    canonical = normalize_target_id(target_id)
    if canonical in {"host_model", "host_merge"} or runtime == "host":
        return _CLI_DISPLAY_NAMES.get(canonical or "", canonical or "宿主")
    rt = runtime or infer_runtime(canonical)
    fam = cli_family or infer_cli_family(canonical)
    if not rt and not fam:
        return "-"
    rt_label = _RUNTIME_DISPLAY_NAMES.get(rt or "", (rt or "").upper())
    fam_label = _CLI_DISPLAY_NAMES.get(fam or "", fam or canonical or "")
    if rt_label and fam_label:
        return f"{rt_label} · {fam_label}"
    return fam_label or rt_label or (canonical or "-")


def sanitize_path_segment(value: str) -> str:
    """Replace any non-path-safe character with '_' for candidate bare repo naming."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", value.strip())
    return cleaned or "engine"


@dataclass(frozen=True)
class ExecutionOption:
    id: str
    runtime: str
    cli_family: str
    display_name: str
    roles: tuple[str, ...]
    version: str | None = None
    execution_mode: str = "sandboxed_agent"
    available: bool = True
    unavailable_reason: str | None = None
    authorized_projects: tuple[str, ...] | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "runtime": self.runtime,
            "cli_family": self.cli_family,
            "display_name": self.display_name,
            "roles": list(self.roles),
            "version": self.version,
            "execution_mode": self.execution_mode,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "authorized_projects": (
                list(self.authorized_projects) if self.authorized_projects is not None else None
            ),
        }
