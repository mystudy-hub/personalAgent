"""Scoped, credential-injecting local model proxy enforcing section 6.6 access boundaries."""

from dataclasses import dataclass
import hmac
import json
import secrets
from threading import Lock, Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class AttemptGrant:
    project_id: str
    attempt_id: str
    token: str
    allowed_models: frozenset[str]
    max_requests: int
    used_requests: int = 0


class ControlledModelProxy:
    """Host-side model proxy that scopes requests per attempt and injects upstream credentials."""

    def __init__(self, upstream_base_url: str, upstream_api_key: str, *,
                 upstream_header: str = "Authorization", upstream_prefix: str = "Bearer ",
                 bind_host: str = "127.0.0.1"):
        self.upstream_base_url = upstream_base_url.rstrip("/")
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
                    max_requests: int = 10) -> AttemptGrant:
        token = secrets.token_hex(24)
        grant = AttemptGrant(
            project_id=project_id,
            attempt_id=attempt_id,
            token=token,
            allowed_models=frozenset(allowed_models),
            max_requests=max_requests,
        )
        with self._lock:
            self._grants[attempt_id] = grant
        return grant

    def revoke_grant(self, attempt_id: str) -> None:
        with self._lock:
            self._grants.pop(attempt_id, None)

    def _authorize(self, auth_header: str, model_name: str | None) -> tuple[int, str]:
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
            if model_name is not None and matched.allowed_models and model_name not in matched.allowed_models:
                return 403, f"Model {model_name!r} is not authorized for project {matched.project_id}"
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
                if not (self.path.startswith("/v1/") or self.path in ("/responses", "/messages")):
                    self._send_json(403, {"error": "Unsupported proxy path"})
                    return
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
                model_name = payload.get("model") if isinstance(payload, dict) else None
                auth = self.headers.get("Authorization") or (
                    f"Bearer {self.headers['x-api-key']}" if "x-api-key" in self.headers else ""
                )
                code, reason = proxy._authorize(auth, model_name if isinstance(model_name, str) else None)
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
