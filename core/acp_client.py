"""Lightweight ACP (Agent Client Protocol) JSON-RPC 2.0 stdio client for CLI adapters."""

import asyncio
from dataclasses import dataclass
import json
from typing import Any, BinaryIO, Callable


MAX_ACP_LINE_BYTES = 4 << 20
MAX_ACP_NOTIFICATIONS = 4096


class ACPError(RuntimeError):
    pass


@dataclass(frozen=True)
class ACPPromptResult:
    session_id: str
    stop_reason: str
    text: str
    notifications: list[dict[str, Any]]
    usage: dict[str, int]


def extract_acp_usage(result: dict[str, Any]) -> dict[str, int]:
    """Extract normalized token counters from snake_case or camelCase ACP usage objects."""
    raw_usage = result.get("usage")
    if not isinstance(raw_usage, dict):
        return {}
    mapping = (
        ("input_tokens", "input_tokens"),
        ("inputTokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("outputTokens", "output_tokens"),
        ("cached_input_tokens", "cached_input_tokens"),
        ("cachedReadTokens", "cached_input_tokens"),
    )
    usage: dict[str, int] = {}
    for src, dst in mapping:
        val = raw_usage.get(src)
        if type(val) is int and val >= 0 and dst not in usage:
            usage[dst] = val
    return usage


def extract_acp_text(notifications: list[dict[str, Any]]) -> str:
    """Collect assistant text chunks emitted via ACP session/update notifications."""
    chunks: list[str] = []
    for note in notifications:
        params = note.get("params") or {}
        if not isinstance(params, dict):
            continue
        update = params.get("update") or {}
        if not isinstance(update, dict):
            continue
        update_kind = update.get("sessionUpdate")
        if update_kind is not None and update_kind not in {"agent_message_chunk", "message_chunk"}:
            continue
        content = update.get("content")
        if isinstance(content, dict):
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                chunks.append(content["text"])
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    chunks.append(block["text"])
    return "".join(chunks)


def default_deny_permission(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed default responder for server-initiated ACP permission requests."""
    return {"outcome": {"outcome": "cancelled"}}


def _read_json_line(stdout: BinaryIO, method: str) -> dict[str, Any]:
    raw = stdout.readline(MAX_ACP_LINE_BYTES + 1)
    if not raw:
        raise ACPError(f"ACP server closed stdout while waiting for {method}")
    if len(raw) > MAX_ACP_LINE_BYTES:
        raise ACPError(f"ACP message exceeded line limit while waiting for {method}")
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ACPError(f"Invalid JSON from ACP server while waiting for {method}") from exc
    if not isinstance(message, dict):
        raise ACPError("ACP server returned non-object JSON-RPC frame")
    return message


def _write_json_line(stdin: BinaryIO, payload: dict[str, Any]) -> None:
    frame = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    stdin.write(frame)
    stdin.flush()


def _sync_request(
    stdin: BinaryIO,
    stdout: BinaryIO,
    req_id: int,
    method: str,
    params: dict[str, Any],
    *,
    notifications: list[dict[str, Any]],
    permission_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _write_json_line(stdin, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
    handler = permission_handler or default_deny_permission
    while True:
        message = _read_json_line(stdout, method)
        # Server-initiated JSON-RPC notification (no id)
        if "id" not in message:
            if len(notifications) >= MAX_ACP_NOTIFICATIONS:
                raise ACPError("ACP server exceeded notification budget")
            notifications.append(message)
            continue
        # Server-initiated JSON-RPC request (has both id and method, e.g. session/request_permission)
        if "method" in message:
            srv_id = message["id"]
            srv_method = str(message.get("method", ""))
            srv_params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if len(notifications) < MAX_ACP_NOTIFICATIONS:
                notifications.append({
                    "method": srv_method,
                    "params": srv_params,
                    "_server_request": True,
                })
            try:
                reply_result = handler(srv_method, srv_params)
                _write_json_line(stdin, {"jsonrpc": "2.0", "id": srv_id, "result": reply_result})
            except Exception as err:
                _write_json_line(stdin, {
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "error": {"code": -32000, "message": str(err)[:200]},
                })
            continue
        if message["id"] != req_id:
            continue
        if "error" in message:
            raise ACPError(f"ACP {method} error: {message['error']}")
        result = message.get("result", {})
        return result if isinstance(result, dict) else {}


def probe_acp_stdio(stdin: BinaryIO, stdout: BinaryIO) -> dict[str, Any]:
    """Perform an offline ACP initialize handshake and return server capabilities/info."""
    notifications: list[dict[str, Any]] = []
    return _sync_request(
        stdin,
        stdout,
        1,
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "personal-agent", "version": "1.0"},
        },
        notifications=notifications,
    )


def run_acp_stdio_session(
    stdin: BinaryIO,
    stdout: BinaryIO,
    *,
    cwd: str,
    prompt: str,
    auth_method: str | None = None,
    model_id: str | None = None,
    mode_id: str | None = None,
    permission_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> ACPPromptResult:
    """Run one complete isolated ACP session over synchronous binary stdin/stdout streams."""
    notifications: list[dict[str, Any]] = []
    req_id = 0

    def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal req_id
        req_id += 1
        return _sync_request(
            stdin,
            stdout,
            req_id,
            method,
            params,
            notifications=notifications,
            permission_handler=permission_handler,
        )

    call("initialize", {
        "protocolVersion": 1,
        "clientCapabilities": {},
        "clientInfo": {"name": "personal-agent", "version": "1.0"},
    })
    if auth_method:
        call("authenticate", {"methodId": auth_method})
    session = call("session/new", {"cwd": cwd, "mcpServers": []})
    session_id = session.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ACPError("ACP session/new did not return a valid sessionId")
    if model_id:
        call("session/set_model", {"sessionId": session_id, "modelId": model_id})
    if mode_id:
        modes_info = session.get("modes")
        available_modes = (
            {m.get("id") for m in modes_info.get("availableModes", []) if isinstance(m, dict)}
            if isinstance(modes_info, dict)
            else set()
        )
        if not available_modes or mode_id in available_modes:
            call("session/set_mode", {"sessionId": session_id, "modeId": mode_id})
    result = call("session/prompt", {
        "sessionId": session_id,
        "prompt": [{"type": "text", "text": prompt}],
    })
    return ACPPromptResult(
        session_id=session_id,
        stop_reason=str(result.get("stopReason", "end_turn")),
        text=extract_acp_text(notifications),
        notifications=list(notifications),
        usage=extract_acp_usage(result),
    )


class ACPStdioClient:
    """Single-attempt async ACP stdio driver for agy, Qoder CLI, DSH, and other ACP backends."""

    def __init__(self, command: tuple[str, ...], *, env: dict[str, str] | None = None,
                 cwd: str | None = None, timeout_seconds: float = 120.0):
        self.command = command
        self.env = env
        self.cwd = cwd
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
            cwd=self.cwd,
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

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._process is None or self._process.stdin is None:
            raise ACPError("ACP process is not running")
        frame = json.dumps(payload, ensure_ascii=False) + "\n"
        self._process.stdin.write(frame.encode("utf-8"))
        await self._process.stdin.drain()

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        permission_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if self._process is None or self._process.stdin is None or self._process.stdout is None:
            raise ACPError("ACP process is not running")
        self._next_id += 1
        req_id = self._next_id
        await self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        handler = permission_handler or default_deny_permission
        while True:
            raw = await self._process.stdout.readline()
            if not raw:
                raise ACPError(f"ACP server closed stdout while waiting for {method}")
            message = json.loads(raw.decode("utf-8"))
            if "id" not in message:
                if len(self._notifications) >= MAX_ACP_NOTIFICATIONS:
                    raise ACPError("ACP server exceeded notification budget")
                self._notifications.append(message)
                continue
            if "method" in message:
                srv_id = message["id"]
                srv_method = str(message.get("method", ""))
                srv_params = message.get("params") if isinstance(message.get("params"), dict) else {}
                if len(self._notifications) < MAX_ACP_NOTIFICATIONS:
                    self._notifications.append({
                        "method": srv_method,
                        "params": srv_params,
                        "_server_request": True,
                    })
                try:
                    reply = handler(srv_method, srv_params)
                    await self._send({"jsonrpc": "2.0", "id": srv_id, "result": reply})
                except Exception as err:
                    await self._send({
                        "jsonrpc": "2.0",
                        "id": srv_id,
                        "error": {"code": -32000, "message": str(err)[:200]},
                    })
                continue
            if message["id"] != req_id:
                continue
            if "error" in message:
                raise ACPError(f"ACP {method} error: {message['error']}")
            return message.get("result", {})

    async def run_prompt(
        self,
        *,
        cwd: str,
        prompt: str,
        auth_method: str | None = None,
        model_id: str | None = None,
        mode_id: str | None = None,
        permission_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> ACPPromptResult:
        """Execute one isolated ACP session lifecycle and tear down the process."""
        await self.start()
        try:
            async with asyncio.timeout(self.timeout_seconds):
                await self._request("initialize", {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "personal-agent", "version": "1.0"},
                }, permission_handler=permission_handler)
                if auth_method:
                    await self._request("authenticate", {"methodId": auth_method}, permission_handler=permission_handler)
                session = await self._request("session/new", {"cwd": cwd, "mcpServers": []},
                                              permission_handler=permission_handler)
                session_id = session.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise ACPError("ACP session/new did not return a valid sessionId")
                if model_id:
                    await self._request("session/set_model", {"sessionId": session_id, "modelId": model_id},
                                        permission_handler=permission_handler)
                if mode_id:
                    await self._request("session/set_mode", {"sessionId": session_id, "modeId": mode_id},
                                        permission_handler=permission_handler)
                result = await self._request("session/prompt", {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                }, permission_handler=permission_handler)
                return ACPPromptResult(
                    session_id=session_id,
                    stop_reason=str(result.get("stopReason", "end_turn")),
                    text=extract_acp_text(self._notifications),
                    notifications=list(self._notifications),
                    usage=extract_acp_usage(result),
                )
        finally:
            await self.close()
