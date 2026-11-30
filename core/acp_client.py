"""Lightweight ACP (Agent Client Protocol) JSON-RPC 2.0 stdio client for CLI adapters."""

import asyncio
from dataclasses import dataclass
import json
from typing import Any


class ACPError(RuntimeError):
    pass


@dataclass(frozen=True)
class ACPPromptResult:
    session_id: str
    stop_reason: str
    text: str
    notifications: list[dict[str, Any]]
    usage: dict[str, int]


class ACPStdioClient:
    """Single-attempt ACP stdio driver for Qoder CLI, DSH, and other --acp backends."""

    def __init__(self, command: tuple[str, ...], *, env: dict[str, str] | None = None,
                 timeout_seconds: float = 120.0):
        self.command = command
        self.env = env
        self.timeout_seconds = timeout_seconds
        self._process: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._notifications: list[dict[str, Any]] = []

    async def start(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
        )

    async def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except TimeoutError:
                process.kill()
                await process.wait()

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._process is None or self._process.stdin is None or self._process.stdout is None:
            raise ACPError("ACP process is not running")
        self._next_id += 1
        req_id = self._next_id
        frame = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        self._process.stdin.write(frame.encode("utf-8"))
        await self._process.stdin.drain()
        while True:
            raw = await self._process.stdout.readline()
            if not raw:
                raise ACPError(f"ACP server closed stdout while waiting for {method}")
            message = json.loads(raw.decode("utf-8"))
            if "id" not in message:
                self._notifications.append(message)
                continue
            if message["id"] != req_id:
                continue
            if "error" in message:
                raise ACPError(f"ACP {method} error: {message['error']}")
            return message.get("result", {})

    async def run_prompt(self, *, cwd: str, prompt: str) -> ACPPromptResult:
        """Execute one isolated ACP session lifecycle and tear down the process."""
        await self.start()
        try:
            async with asyncio.timeout(self.timeout_seconds):
                await self._request("initialize", {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "personal-agent", "version": "1.0"},
                })
                session = await self._request("session/new", {"cwd": cwd, "mcpServers": []})
                session_id = session.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise ACPError("ACP session/new did not return a valid sessionId")
                result = await self._request("session/prompt", {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                })
                chunks: list[str] = []
                for note in self._notifications:
                    params = note.get("params") or {}
                    update = params.get("update") or {}
                    content = update.get("content") or {}
                    if content.get("type") == "text" and isinstance(content.get("text"), str):
                        chunks.append(content["text"])
                usage = {}
                raw_usage = result.get("usage")
                if isinstance(raw_usage, dict):
                    for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                        val = raw_usage.get(key)
                        if type(val) is int and val >= 0:
                            usage[key] = val
                return ACPPromptResult(
                    session_id=session_id,
                    stop_reason=str(result.get("stopReason", "end_turn")),
                    text="".join(chunks),
                    notifications=list(self._notifications),
                    usage=usage,
                )
        finally:
            await self.close()
