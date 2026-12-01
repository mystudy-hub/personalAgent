"""Authenticated localhost-only MCP Stdio bridge for Personal Agent (V2.0 Phase 1).

Exposes task drafting, controlled submission, bounded observation, WaitAll batch
waiting, and read-only approval metadata inspection while keeping HITL approval
and Git write authority strictly in the Personal Agent web workbench / operator API.
"""

import json
import os
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse

import httpx


def validate_loopback_base_url(url: str) -> str:
    """Allow strictly http://127.0.0.1:<port> with no credentials, path, or query."""
    parsed = urlparse(url.strip())
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or not (1 <= parsed.port <= 65535)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params != ""
        or parsed.query != ""
        or parsed.fragment != ""
    ):
        raise ValueError("PA_BASE_URL must strictly match http://127.0.0.1:<port>")
    return f"http://127.0.0.1:{parsed.port}"


TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "pa_list_projects",
        "description": "List locally registered Git projects in Personal Agent.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "pa_generate_plan",
        "description": "Generate an editable multi-step DAG draft with recalled project memories and guard hints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "target_files": {"type": "array", "items": {"type": "string"}},
                "require_failing_baseline": {"type": "boolean"},
            },
            "required": ["project_id", "title", "goal"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pa_submit_task",
        "description": "Submit an idempotent task with a validated custom_plan or template plan_parameters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "submission_key": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "custom_plan": {"type": "object"},
                "plan_parameters": {"type": "object"},
            },
            "required": ["project_id", "submission_key", "title", "goal"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pa_observe_task",
        "description": "Fetch a bounded progressive-disclosure snapshot for a task (<= max_bytes, default 8 KiB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "max_bytes": {"type": "integer", "minimum": 512, "maximum": 65536},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pa_wait_tasks",
        "description": "WaitAll-style barrier polling until all specified tasks reach terminal or HITL attention states.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
                "timeout_seconds": {"type": "number", "minimum": 0, "maximum": 300},
                "poll_interval": {"type": "number", "minimum": 0.1, "maximum": 5},
                "max_bytes": {"type": "integer", "minimum": 512, "maximum": 65536},
            },
            "required": ["task_ids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "pa_list_approvals",
        "description": "Read-only listing of delivery approvals and review evidence (approvals happen in the UI).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            "additionalProperties": False,
        },
    },
)


class PAMcpBridge:
    """Thin JSON-RPC 2.0 MCP bridge forwarding controlled calls to Personal Agent API."""

    def __init__(self, client: Any, *, token: str, base_url: str,
                 sleep_fn=time.sleep, clock_fn=time.monotonic):
        if not token or not token.strip():
            raise ValueError("PA_MCP_TOKEN is required")
        self.client = client
        self._token = token.strip()
        self.base_url = validate_loopback_base_url(base_url)
        self._sleep = sleep_fn
        self._clock = clock_fn

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Origin": self.base_url,
        }

    def _request(self, method: str, path: str, *, json_body: dict | None = None,
                 params: dict | None = None) -> tuple[int, Any]:
        resp = self.client.request(
            method,
            path,
            headers=self._headers(),
            json=json_body,
            params=params,
        )
        try:
            payload = resp.json()
        except ValueError:
            payload = {"detail": getattr(resp, "text", "") or f"HTTP {resp.status_code}"}
        return resp.status_code, payload

    @staticmethod
    def _error_result(message: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": message}], "isError": True}

    @staticmethod
    def _ok_result(data: Any) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False}

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if name == "pa_list_projects":
            status, payload = self._request("GET", "/projects")
        elif name == "pa_generate_plan":
            status, payload = self._request("POST", "/plans/generate", json_body=args)
        elif name == "pa_submit_task":
            status, payload = self._request("POST", "/tasks", json_body=args)
        elif name == "pa_observe_task":
            task_id = args.get("task_id")
            if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{32}", task_id):
                return None
            max_bytes = args.get("max_bytes", 8192)
            status, payload = self._request(
                "GET", f"/tasks/{task_id.strip()}/observe", params={"max_bytes": max_bytes},
            )
        elif name == "pa_wait_tasks":
            task_ids = args.get("task_ids")
            if not isinstance(task_ids, list) or not 1 <= len(task_ids) <= 20 or not all(
                isinstance(task_id, str) and re.fullmatch(r"[0-9a-f]{32}", task_id)
                for task_id in task_ids
            ):
                return None
            timeout_seconds = float(args.get("timeout_seconds", 30.0))
            poll_interval = float(args.get("poll_interval", 0.5))
            max_bytes = int(args.get("max_bytes", 8192))
            if not (0.0 <= timeout_seconds <= 300.0 and 0.1 <= poll_interval <= 5.0):
                return self._error_result("Invalid wait timeout_seconds or poll_interval")
            deadline = self._clock() + timeout_seconds
            while True:
                status, payload = self._request(
                    "POST", "/tasks/observe-batch", json_body={"task_ids": task_ids, "max_bytes": max_bytes},
                )
                if status >= 400:
                    detail = payload.get("detail") if isinstance(payload, dict) else str(payload)
                    return self._error_result(f"HTTP {status}: {detail}")
                if payload.get("all_settled"):
                    return self._ok_result(payload | {"timed_out": False})
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return self._ok_result(payload | {"timed_out": True})
                self._sleep(min(poll_interval, remaining))
        elif name == "pa_list_approvals":
            limit = int(args.get("limit", 100))
            status, payload = self._request("GET", "/approvals", params={"limit": limit})
            if status < 400 and isinstance(payload, list):
                summary = [
                    {
                        "id": item.get("id"),
                        "task_id": item.get("task_id"),
                        "task_title": item.get("task_title"),
                        "task_status": item.get("task_status"),
                        "target": item.get("target"),
                        "decision": item.get("decision"),
                        "receipt": item.get("receipt"),
                        "coding_executor": (item.get("evidence") or {}).get("coding_executor"),
                        "review_executor": (item.get("evidence") or {}).get("review_executor"),
                    }
                    for item in payload
                ]
                return self._ok_result({"approvals": summary, "note": "Human approval must be performed in the UI."})
        else:
            return None

        if status >= 400:
            detail = payload.get("detail") if isinstance(payload, dict) else str(payload)
            return self._error_result(f"HTTP {status}: {detail}")
        return self._ok_result(payload)

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        req_id = message.get("id")
        if method == "notifications/initialized":
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "personal-agent-mcp", "version": "2.0.0-alpha"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(TOOLS)}}
        if method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid tool call parameters"},
                }
            res = self._call_tool(name, args)
            if res is None:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown or invalid tool call: {name}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(bridge: PAMcpBridge, stdin=None, stdout=None) -> None:
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    for line in inp:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
            reply = bridge.handle_message(message)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
        except (AttributeError, TypeError, ValueError):
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32602, "message": "Invalid request parameters"}}
        except httpx.HTTPError:
            reply = {"jsonrpc": "2.0", "id": message.get("id"),
                     "error": {"code": -32603, "message": "PersonalAgent service request failed"}}
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False) + "\n")
            out.flush()


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    base = validate_loopback_base_url(os.environ.get("PA_BASE_URL", "http://127.0.0.1:8000"))
    token = os.environ.get("PA_MCP_TOKEN", "")
    with httpx.Client(base_url=base, timeout=30.0, trust_env=False) as http_client:
        serve_stdio(PAMcpBridge(http_client, token=token, base_url=base))
