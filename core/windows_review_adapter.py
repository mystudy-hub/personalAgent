"""Isolated Windows evidence-only Review adapter for Codex, Pi, and Claude Code."""

from pathlib import Path
from typing import Literal

from core.windows_appcontainer import _run_appcontainer
from core.windows_cli_adapter import (
    WindowsCLIAdapter,
    claude_review_result,
    load_windows_cli_config,
)


def load_windows_review_config(cli_family: str, config_path: Path) -> dict:
    """Load and strictly validate a dedicated Windows external review config file."""
    return load_windows_cli_config(cli_family, config_path)


class WindowsReviewAdapter(WindowsCLIAdapter):
    """Isolated evidence-only Windows CLI review adapter (win-codex / win-pi / win-claude-code)."""

    runtime = "windows"
    worker_protocol = "pa-win-review-v1"
    readonly_tools = False
    execution_mode = "evidence_review"

    def __init__(
        self,
        cli_family: Literal["codex", "pi", "claude_code"],
        executable: Path,
        config_path: Path | None = None,
        *,
        entry_script: Path | None = None,
        expected_version: str | None = None,
        extra_readonly_dirs: tuple[Path, ...] = (),
        readonly_tools: bool = False,
        use_appcontainer: bool = True,
        trusted_direct: bool = False,
    ):
        super().__init__(
            cli_family,
            executable,
            config_path,
            entry_script=entry_script,
            expected_version=expected_version,
            extra_readonly_dirs=extra_readonly_dirs,
            readonly_tools=readonly_tools,
            use_appcontainer=use_appcontainer,
            coding_enabled=False,
            review_enabled=True,
            trusted_direct=trusted_direct,
        )

    def _call_appcontainer(self, command, work, **kwargs):
        return _run_appcontainer(command, work, **kwargs)


__all__ = [
    "WindowsReviewAdapter",
    "claude_review_result",
    "load_windows_review_config",
    "_run_appcontainer",
]
