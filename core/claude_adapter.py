"""Host client for the dedicated WSL2 Claude Code worker (Coding and tool-free Review)."""

import base64
from dataclasses import dataclass
import json

from core.cli_adapter import AdapterCapabilities
from core.codex_adapter import CodexOutput
from core.csv_scope import CSV_INPUTS, CSV_SOURCE
from core.git_snapshot import SourceFile
from core.wsl_framed_adapter import WslFramedAdapter

DEFAULT_CLAUDE_VERSION = "2.1.227 (Claude Code)"


@dataclass(frozen=True)
class ReviewOutput:
    text: str
    events: bytes
    usage: dict[str, int]


class ClaudeCodeAdapter(WslFramedAdapter):
    engine_id = "claude_code"
    worker_protocol = "pa-claude-v1"

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id,
            protocol="stream_json",
            readonly_supported=True,
            usage_reporting=True,
            builtin_subprocess_network_isolation=False,
        )

    @staticmethod
    def extract_usage(events: bytes) -> dict[str, int]:
        counters: dict[str, int] = {}
        mapping = {
            "input_tokens": "input_tokens",
            "cache_read_input_tokens": "cached_input_tokens",
            "output_tokens": "output_tokens",
        }
        for line in events.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") != "result":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                continue
            for src, dst in mapping.items():
                val = usage.get(src)
                if type(val) is int and val >= 0:
                    counters[dst] = counters.get(dst, 0) + val
        return counters

    async def execute_attempt(self, files: list[SourceFile]) -> CodexOutput:
        modes = {item.path: item.mode for item in files}
        if len(files) != len(CSV_INPUTS) or set(modes) != CSV_INPUTS:
            raise ValueError("unexpected CSV input manifest")
        frame = json.dumps({item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode()}
                            for item in files}).encode("ascii")
        report, diagnostics = await self._run_framed((), frame, timeout=120.0)
        source = base64.b64decode(report["source"], validate=True)
        events = base64.b64decode(report["events"], validate=True)
        if len(source) > 1 << 20 or len(events) > 8 << 20:
            raise ValueError("Claude artifact too large")
        return CodexOutput(SourceFile(CSV_SOURCE, modes[CSV_SOURCE], source), events, diagnostics)

    async def review_candidate(self, evidence: dict) -> ReviewOutput:
        frame = json.dumps(evidence, ensure_ascii=False).encode("utf-8")
        report, _ = await self._run_framed(("--review",), frame, timeout=90.0)
        events = base64.b64decode(report["events"], validate=True)
        return ReviewOutput(text=report["text"], events=events, usage=self.extract_usage(events))
