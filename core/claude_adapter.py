"""Host client for the dedicated WSL2 Claude Code worker (Coding and tool-free Review)."""

import asyncio
import base64
from dataclasses import dataclass
import json
import os
from tempfile import TemporaryFile

from core.cli_adapter import AdapterCapabilities
from core.codex_adapter import CleanupUnconfirmed, CodexOutput
from core.csv_scope import CSV_INPUTS, CSV_SOURCE
from core.git_snapshot import SourceFile

DEFAULT_CLAUDE_VERSION = "2.1.227 (Claude Code)"


@dataclass(frozen=True)
class ReviewOutput:
    text: str
    events: bytes
    usage: dict[str, int]


class ClaudeCodeAdapter:
    engine_id = "claude_code"

    def __init__(self, distro: str, user: str, *, expected_version: str | None = None):
        self.expected_version = expected_version
        self.command = (
            "wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
            "/usr/bin/python3.11", "-I", "/opt/personal-agent/worker.pyz",
            "--engine", "claude_code",
        )

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id,
            protocol="stream_json",
            readonly_supported=True,
            usage_reporting=True,
            builtin_subprocess_network_isolation=False,
        )

    @staticmethod
    def _environment():
        return {key: value for key, value in os.environ.items() if key.upper() != "WSLENV"}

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

    async def probe(self):
        process = await asyncio.create_subprocess_exec(
            *self.command, "--probe", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self._environment(),
        )
        try:
            output, diagnostics = await asyncio.wait_for(process.communicate(), 25)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise RuntimeError(f"Claude Worker deployment probe failed (exit {process.returncode}): "
                               f"{diagnostics.decode('utf-8', errors='replace')[:200]}")
        report = json.loads(output)
        if (not isinstance(report, dict) or report.get("protocol") != "pa-claude-v1"
                or type(report.get("uid")) is not int or report["uid"] <= 0
                or not isinstance(report.get("version"), str) or not report["version"]):
            raise ValueError("Invalid Claude Worker deployment report")
        if self.expected_version is not None and report["version"] != self.expected_version:
            raise ValueError("Worker Claude version does not match the configured version")
        return report

    async def _run_framed(self, extra_args: tuple[str, ...], frame: bytes, timeout: float = 120.0):
        if len(frame) > 4 << 20:
            raise ValueError("Claude input exceeds worker frame size")
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            starting = asyncio.create_task(asyncio.create_subprocess_exec(
                *self.command, *extra_args, stdin=asyncio.subprocess.PIPE,
                stdout=stdout, stderr=stderr, env=self._environment(),
            ))
            try:
                process = await asyncio.shield(starting)
            except asyncio.CancelledError:
                process = await starting
                await self.terminate_attempt(process)
                raise
            try:
                async with asyncio.timeout(timeout):
                    process.stdin.write(len(frame).to_bytes(8, "big") + frame)
                    await process.stdin.drain()
                    code = await process.wait()
            finally:
                await self.terminate_attempt(process)
            if code:
                raise RuntimeError(f"Claude worker exited with status {code}")
            stdout.seek(0)
            stderr.seek(0)
            raw = stdout.read((13 << 20) + 1)
            diagnostics = stderr.read((4 << 20) + 1)
            if len(raw) > 13 << 20 or len(diagnostics) > 4 << 20:
                raise ValueError("Claude worker response too large")
            return json.loads(raw), diagnostics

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

    @staticmethod
    async def terminate_attempt(process):
        process.stdin.close()
        if process.returncode is not None:
            return
        try:
            code = await asyncio.wait_for(process.wait(), 10)
        except TimeoutError as error:
            raise CleanupUnconfirmed("WSL Claude worker did not acknowledge control pipe closure") from error
        if code not in (0, 125):
            raise CleanupUnconfirmed(f"Unexpected WSL Claude cleanup exit status {code}")
