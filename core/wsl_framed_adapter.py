"""Host transport for workers that supervise a CLI through a WSL control pipe."""

import asyncio
import json
import os
from tempfile import TemporaryFile

from core.codex_adapter import CleanupUnconfirmed


class WslFramedAdapter:
    engine_id: str
    worker_protocol: str
    max_frame_bytes: int = 4 << 20

    def __init__(self, distro: str, user: str, *, expected_version: str | None = None):
        self.expected_version = expected_version
        self.command = (
            "wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
            "/usr/bin/python3.11", "-I", "/opt/personal-agent/worker.pyz",
            "--engine", self.engine_id,
        )

    @staticmethod
    def _environment():
        return {key: value for key, value in os.environ.items() if key.upper() != "WSLENV"}

    async def probe(self):
        process = await asyncio.create_subprocess_exec(
            *self.command, "--probe", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self._environment(),
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 25)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            raise RuntimeError(f"{self.engine_id} Worker deployment probe failed (exit {process.returncode})")
        report = json.loads(output)
        if (not isinstance(report, dict) or report.get("protocol") != self.worker_protocol
                or type(report.get("uid")) is not int or report["uid"] <= 0
                or not isinstance(report.get("version"), str) or not report["version"]):
            raise ValueError(f"Invalid {self.engine_id} Worker deployment report")
        if self.expected_version is not None and report["version"] != self.expected_version:
            raise ValueError(f"Worker {self.engine_id} version does not match the configured version")
        return report

    async def _run_framed(self, extra_args: tuple[str, ...], frame: bytes, timeout: float = 120.0,
                          *, max_frame_bytes: int | None = None):
        limit = self.max_frame_bytes if max_frame_bytes is None else max_frame_bytes
        if len(frame) > limit:
            raise ValueError(f"{self.engine_id} input exceeds worker frame size")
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
                    try:
                        process.stdin.write(len(frame).to_bytes(8, "big") + frame)
                        await process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    code = await process.wait()
            finally:
                await self.terminate_attempt(process)
            if code:
                raise RuntimeError(f"{self.engine_id} worker exited with status {code}")
            stdout.seek(0)
            stderr.seek(0)
            raw = stdout.read((13 << 20) + 1)
            diagnostics = stderr.read((4 << 20) + 1)
            if len(raw) > 13 << 20 or len(diagnostics) > 4 << 20:
                raise ValueError(f"{self.engine_id} worker response too large")
            return json.loads(raw), diagnostics

    @staticmethod
    async def terminate_attempt(process):
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is not None:
            return
        try:
            code = await asyncio.wait_for(process.wait(), 10)
        except TimeoutError as error:
            raise CleanupUnconfirmed("WSL worker did not acknowledge control pipe closure") from error
        if code not in (0, 125):
            raise CleanupUnconfirmed(f"Unexpected WSL worker cleanup exit status {code}")
