"""Host client for the framed CSV protocol of the dedicated WSL worker."""

import asyncio
import base64
from dataclasses import dataclass
import json
import os
from tempfile import TemporaryFile

from core.cli_adapter import AdapterCapabilities
from core.git_snapshot import SourceFile
from core.csv_scope import CSV_INPUTS, CSV_SOURCE

DEFAULT_CODEX_VERSION = "codex-cli 0.172.0"


class CleanupUnconfirmed(RuntimeError):
    pass


@dataclass(frozen=True)
class CodexOutput:
    source: SourceFile
    events: bytes
    stderr: bytes


class CodexAdapter:
    engine_id = "codex"

    def __init__(self, distro: str, user: str, *, expected_version: str | None = None):
        self.expected_version = expected_version
        self.command = ("wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
                        "/usr/bin/python3.11", "-I", "/opt/personal-agent/worker.pyz")

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine_id=self.engine_id,
            protocol="json_stream",
            readonly_supported=True,
            usage_reporting=True,
            builtin_subprocess_network_isolation=True,
        )

    @staticmethod
    def _environment():
        return {key: value for key, value in os.environ.items() if key.upper() != "WSLENV"}

    @staticmethod
    def extract_usage(events: bytes) -> dict[str, int]:
        """Return reported counters only, leaving missing counters unknown."""
        counters = {}
        for line in events.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") != "turn.completed":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                continue
            for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
                value = usage.get(key)
                if type(value) is int and value >= 0:
                    counters[key] = counters.get(key, 0) + value
        return counters

    async def probe(self):
        process = await asyncio.create_subprocess_exec(
            *self.command, "--probe", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self._environment(),
        )
        try:
            output, diagnostics = await asyncio.wait_for(process.communicate(), 20)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            hints = {
                b"No module named": "Worker package or a Python dependency is missing",
                b"can't open file '/opt/personal-agent/worker.pyz'": "Install the Worker zipapp at the deployment path",
                b"non-root worker required": "Worker user must be non-root",
                b"automount and interop disabled": "Disable WSL automount and Windows interop",
                b"host drives mounted": "Host drives are still mounted",
                b"Codex command network must be disabled": "Disable Codex command networking",
                b"filesystem profile differs": "Use the verified CSV Worker filesystem profile",
                b"Codex commands require a minimal environment": "Disable command environment inheritance",
                b"/etc/personal-agent/codex.toml": "Check the dedicated Codex configuration",
            }
            hint = next((message for marker, message in hints.items() if marker in diagnostics), None)
            raise RuntimeError(hint or f"Worker deployment probe failed (exit {process.returncode})")
        report = json.loads(output)
        if (not isinstance(report, dict) or report.get("protocol") != "pa-csv-v1"
                or type(report.get("uid")) is not int or report["uid"] <= 0
                or not isinstance(report.get("version"), str) or not report["version"]):
            raise ValueError("Invalid Worker deployment report")
        if self.expected_version is not None and report["version"] != self.expected_version:
            raise ValueError("Worker Codex version does not match the configured version")
        return report

    async def execute_attempt(self, files: list[SourceFile]) -> CodexOutput:
        modes = {item.path: item.mode for item in files}
        if len(files) != len(CSV_INPUTS) or set(modes) != CSV_INPUTS:
            raise ValueError("unexpected CSV input manifest")
        frame = json.dumps({item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode()}
                            for item in files}).encode("ascii")
        if len(frame) > 4 << 20:
            raise ValueError("CSV input exceeds worker frame size")
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            starting = asyncio.create_task(asyncio.create_subprocess_exec(
                *self.command, stdin=asyncio.subprocess.PIPE, stdout=stdout, stderr=stderr,
                env=self._environment()))
            try:
                process = await asyncio.shield(starting)
            except asyncio.CancelledError:
                process = await starting
                await self.terminate_attempt(process)
                raise
            try:
                async with asyncio.timeout(120):
                    process.stdin.write(len(frame).to_bytes(8, "big") + frame)
                    await process.stdin.drain()
                    code = await process.wait()
            finally:
                await self.terminate_attempt(process)
            if code:
                raise RuntimeError(f"Codex worker exited with status {code}")
            stdout.seek(0)
            stderr.seek(0)
            raw = stdout.read((13 << 20) + 1)
            diagnostics = stderr.read((4 << 20) + 1)
            if len(raw) > 13 << 20 or len(diagnostics) > 4 << 20:
                raise ValueError("Codex worker response too large")
            report = json.loads(raw)
            source = base64.b64decode(report["source"], validate=True)
            events = base64.b64decode(report["events"], validate=True)
            if len(source) > 1 << 20 or len(events) > 8 << 20:
                raise ValueError("Codex artifact too large")
            return CodexOutput(SourceFile(CSV_SOURCE, modes[CSV_SOURCE], source), events, diagnostics)

    @staticmethod
    async def terminate_attempt(process):
        process.stdin.close()
        if process.returncode is not None:
            return
        try:
            code = await asyncio.wait_for(process.wait(), 10)
        except TimeoutError as error:
            raise CleanupUnconfirmed("WSL worker did not acknowledge control pipe closure") from error
        if code not in (0, 125):
            raise CleanupUnconfirmed(f"Unexpected WSL cleanup exit status {code}")
