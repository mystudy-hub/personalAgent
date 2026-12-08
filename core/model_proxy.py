"""Scoped, credential-injecting local model proxy enforcing section 6.6 access boundaries.

Used by the synthetic WSL tool prototype through its Unix inference bridge and
verified by unit tests/scripts; still not wired into production API/Router workers.
"""

from dataclasses import dataclass, field
import hmac
import json
import re
import secrets
import math
import time
from threading import Lock, Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ALLOWED_EXACT_PATHS = frozenset({
    "/v1/responses",
    "/v1/chat/completions",
    "/v1/messages",
    "/responses",
    "/messages",
})
_GEMINI_INFERENCE_PATH = re.compile(
    r"^/v1beta/models/([A-Za-z0-9][A-Za-z0-9._-]{0,127}):(generateContent|streamGenerateContent)$"
)


def _parse_allowed_proxy_path(raw_path: str) -> tuple[str, str | None] | None:
    """Validate and classify a proxy request path.

    Returns ``("body", None)`` for exact OpenAI/Anthropic inference paths,
    ``("gemini", model_name)`` for Gemini generateContent/streamGenerateContent paths,
    or ``None`` if the path is not an allowed inference endpoint.
    """
    if (
        not isinstance(raw_path, str)
        or not raw_path.startswith("/")
        or any(ch.isspace() or ord(ch) < 32 for ch in raw_path)
        or "%" in raw_path
        or "\\" in raw_path
        or "#" in raw_path
        or ".." in raw_path
        or "//" in raw_path
    ):
        return None
    parsed = urlsplit(raw_path)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return None
    if parsed.path in ALLOWED_EXACT_PATHS:
        return ("body", None) if not parsed.query else None
    match = _GEMINI_INFERENCE_PATH.fullmatch(parsed.path)
    if match:
        path_model, method = match.group(1), match.group(2)
        if not parsed.query or (method == "streamGenerateContent" and parsed.query == "alt=sse"):
            return ("gemini", path_model)
    return None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_upstream_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ch.isspace() for ch in cleaned)
        or not (
            parsed.scheme == "https"
            or (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"})
        )
    ):
        raise ValueError("Proxy upstream URL requires HTTPS or loopback HTTP without credentials")
    return cleaned


def extract_declared_tools(payload: dict) -> list[str]:
    """Extract all declared tool names/types across OpenAI, Anthropic, and Gemini schemas (fail-closed)."""
    declared: list[str] = []

    raw_tools = payload.get("tools")
    if raw_tools is not None:
        if not isinstance(raw_tools, list):
            raise ValueError("Invalid tools field in model request")
        for entry in raw_tools:
            if not isinstance(entry, dict):
                raise ValueError("Invalid tool declaration entry")
            fn = entry.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
                declared.append(fn["name"].strip())
                continue
            if isinstance(entry.get("name"), str) and entry["name"].strip():
                declared.append(entry["name"].strip())
                continue
            decls = entry.get("functionDeclarations") or entry.get("function_declarations")
            if isinstance(decls, list):
                for decl in decls:
                    if not isinstance(decl, dict) or not isinstance(decl.get("name"), str) or not decl["name"].strip():
                        raise ValueError("Invalid Gemini function declaration")
                    declared.append(decl["name"].strip())
                extra_keys = set(entry) - {"functionDeclarations", "function_declarations"}
                for key in sorted(extra_keys):
                    declared.append(f"builtin:{key}")
                continue
            tool_type = entry.get("type")
            if isinstance(tool_type, str) and tool_type.strip():
                declared.append(f"type:{tool_type.strip()}")
                continue
            if entry:
                for key in sorted(entry):
                    declared.append(f"builtin:{key}")
            else:
                raise ValueError("Empty tool declaration entry")

    raw_functions = payload.get("functions")
    if raw_functions is not None:
        if not isinstance(raw_functions, list):
            raise ValueError("Invalid functions field in model request")
        for entry in raw_functions:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
                raise ValueError("Invalid legacy function declaration")
            declared.append(entry["name"].strip())

    return declared


@dataclass
class AttemptGrant:
    project_id: str
    attempt_id: str
    token: str
    allowed_models: frozenset[str]
    max_requests: int
    used_requests: int = 0
    allowed_tools: frozenset[str] | None = None
    observed_tools: set[str] = field(default_factory=set)
    rejected_tool_requests: int = 0
    expires_at_monotonic: float | None = None


class ControlledModelProxy:
    """Host-side model proxy that scopes requests per attempt and injects upstream credentials."""

    def __init__(self, upstream_base_url: str, upstream_api_key: str, *,
                 upstream_header: str = "Authorization", upstream_prefix: str = "Bearer ",
                 bind_host: str = "127.0.0.1"):
        self.upstream_base_url = _validate_upstream_url(upstream_base_url)
        self._upstream_api_key = upstream_api_key
        self._upstream_header = upstream_header
        self._upstream_prefix = upstream_prefix
        self._bind_host = bind_host
        self._lock = Lock()
        self._grants: dict[str, AttemptGrant] = {}
        self._opener = build_opener(_NoRedirect())
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        if not self.port:
            raise RuntimeError("ControlledModelProxy is not running")
        return f"http://127.0.0.1:{self.port}"

    def issue_grant(self, *, project_id: str, attempt_id: str, allowed_models: set[str],
                    max_requests: int = 10, allowed_tools: set[str] | frozenset[str] | None = None,
                    expires_after_seconds: float | None = None) -> AttemptGrant:
        if expires_after_seconds is not None and (type(expires_after_seconds) not in (int, float)
                or not math.isfinite(expires_after_seconds) or not 0 < expires_after_seconds <= 300):
            raise ValueError("Invalid model proxy grant lifetime")
        token = secrets.token_hex(24)
        grant = AttemptGrant(
            project_id=project_id,
            attempt_id=attempt_id,
            token=token,
            allowed_models=frozenset(allowed_models),
            max_requests=max_requests,
            allowed_tools=frozenset(allowed_tools) if allowed_tools is not None else None,
            expires_at_monotonic=(time.monotonic() + expires_after_seconds
                                  if expires_after_seconds is not None else None),
        )
        with self._lock:
            self._grants[attempt_id] = grant
        return grant

    def revoke_grant(self, attempt_id: str) -> None:
        with self._lock:
            self._grants.pop(attempt_id, None)

    def _authorize(self, auth_header: str, model_name: str | None,
                   payload: dict | None = None, *, model_conflict: bool = False) -> tuple[int, str]:
        if not auth_header.startswith("Bearer "):
            return 401, "Missing attempt proxy token"
        supplied = auth_header[7:]
        with self._lock:
            matched = None
            for grant in self._grants.values():
                if hmac.compare_digest(supplied, grant.token):
                    matched = grant
                    break
            if matched is None:
                return 401, "Invalid or revoked attempt proxy token"
            if matched.expires_at_monotonic is not None and time.monotonic() >= matched.expires_at_monotonic:
                return 401, "Attempt model proxy grant expired"
            if model_conflict:
                return 403, "Conflicting model identifier in request"
            if matched.allowed_models:
                if not isinstance(model_name, str) or not model_name.strip():
                    return 403, f"Model identifier is required for project {matched.project_id}"
                if model_name not in matched.allowed_models:
                    return 403, f"Model {model_name!r} is not authorized for project {matched.project_id}"
            if matched.allowed_tools is not None:
                try:
                    declared = extract_declared_tools(payload if isinstance(payload, dict) else {})
                except ValueError as err:
                    matched.rejected_tool_requests += 1
                    return 403, str(err)
                disallowed = [tool for tool in declared if tool not in matched.allowed_tools]
                if disallowed:
                    matched.rejected_tool_requests += 1
                    return 403, f"Unapproved tools declared in model request: {', '.join(disallowed)}"
                if not matched.allowed_tools and isinstance(payload, dict):
                    tool_choice = payload.get("tool_choice")
                    if tool_choice is not None and tool_choice != "none" and tool_choice != {"type": "none"}:
                        matched.rejected_tool_requests += 1
                        return 403, "tool_choice is forbidden for tool-free attempt grants"
                matched.observed_tools.update(declared)
            if matched.used_requests >= matched.max_requests:
                return 429, "Attempt model proxy request budget exhausted"
            matched.used_requests += 1
            return 200, ""

    def start(self) -> None:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                route = _parse_allowed_proxy_path(self.path)
                if route is None:
                    self._send_json(403, {"error": "Unsupported proxy path"})
                    return
                route_kind, path_model = route
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 8 << 20:
                    self._send_json(400, {"error": "Invalid request body size"})
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                except ValueError:
                    self._send_json(400, {"error": "JSON request body required"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "JSON object request body required"})
                    return
                model_conflict = False
                if route_kind == "gemini":
                    model_name = path_model
                    if "model" in payload:
                        body_model = payload.get("model")
                        if (not isinstance(body_model, str)
                                or body_model.strip() not in (path_model, f"models/{path_model}")):
                            model_conflict = True
                else:
                    raw_model = payload.get("model")
                    model_name = (
                        raw_model.strip()
                        if isinstance(raw_model, str) and raw_model.strip()
                        and not any(ch.isspace() for ch in raw_model.strip())
                        else None
                    )
                auth = self.headers.get("Authorization") or (
                    f"Bearer {self.headers['x-api-key']}" if "x-api-key" in self.headers else ""
                )
                code, reason = proxy._authorize(
                    auth,
                    model_name,
                    payload,
                    model_conflict=model_conflict,
                )
                if code != 200:
                    self._send_json(code, {"error": reason})
                    return
                headers = {"Content-Type": "application/json"}
                if proxy._upstream_api_key:
                    headers[proxy._upstream_header] = f"{proxy._upstream_prefix}{proxy._upstream_api_key}"
                for passthrough in ("anthropic-version", "Accept"):
                    if passthrough in self.headers:
                        headers[passthrough] = self.headers[passthrough]
                req = Request(proxy.upstream_base_url + self.path, data=raw, headers=headers, method="POST")
                try:
                    with proxy._opener.open(req, timeout=30) as resp:
                        body = resp.read()
                        self.send_response(resp.status)
                        self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                except HTTPError as err:
                    body = err.read()
                    self.send_response(err.code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError as err:
                    self._send_json(502, {"error": f"Upstream model unavailable: {err}"})

            def _send_json(self, status: int, data: dict):
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer((self._bind_host, 0), Handler)
        self.port = self._server.server_port
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self.port = 0
