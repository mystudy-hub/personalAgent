"""Minimal CLI Adapter protocol shared by M3a Codex and future M3b engines."""

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from core.git_snapshot import SourceFile


@dataclass(frozen=True)
class AdapterCapabilities:
    engine_id: str
    protocol: str
    readonly_supported: bool = False
    usage_reporting: bool = True
    builtin_subprocess_network_isolation: bool = False
    runtime: str = "wsl"
    cli_family: str | None = None
    execution_mode: str = "sandboxed_agent"


@runtime_checkable
class CLIAdapter(Protocol):
    engine_id: str

    def capabilities(self) -> AdapterCapabilities: ...

    async def probe(self) -> dict[str, Any]: ...

    async def execute_attempt(self, files: list[SourceFile]) -> Any: ...

    async def terminate_attempt(self, process: Any) -> None: ...

    @staticmethod
    def extract_usage(events: bytes) -> dict[str, int]: ...
