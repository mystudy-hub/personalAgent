from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from core.model_proxy import ControlledModelProxy


class ModelProxyGateTests(unittest.TestCase):
    def test_paired_access_gate_and_quota_enforcement(self):
        received = []

        class UpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, self.headers.get("Authorization"), body.get("model")))
                out = json.dumps({"ok": True, "echo": body.get("model")}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        proxy = ControlledModelProxy(f"http://127.0.0.1:{upstream.server_port}", "real-secret-upstream-key")
        proxy.start()
        self.addCleanup(proxy.close)
        opener = build_opener(ProxyHandler({}))

        def post(path: str, payload: dict, token: str | None = None):
            headers = {"Content-Type": "application/json"}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            req = Request(proxy.base_url + path, data=json.dumps(payload).encode(), headers=headers, method="POST")
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as err:
                with err:
                    return err.code, json.load(err)

        grant = proxy.issue_grant(project_id="proj-1", attempt_id="att-1",
                                  allowed_models={"claude-sonnet-4"}, max_requests=1)

        # Positive control: CLI main process holding the scoped attempt token succeeds and proxy injects real key.
        status, body = post("/v1/messages", {"model": "claude-sonnet-4"}, token=grant.token)
        self.assertEqual((status, body), (200, {"ok": True, "echo": "claude-sonnet-4"}))
        self.assertEqual(received, [("/v1/messages", "Bearer real-secret-upstream-key", "claude-sonnet-4")])

        # Negative control 1: Project/test subprocess without the scoped token is rejected with 401.
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4"}, token=None)[0], 401)
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4"}, token="wrong-token")[0], 401)

        # Negative control 2: Unapproved model is rejected with 403.
        self.assertEqual(post("/v1/messages", {"model": "unapproved-model"}, token=grant.token)[0], 403)

        # Negative control 3: Exceeding per-attempt request budget is rejected with 429.
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4"}, token=grant.token)[0], 429)

        # Revoking the attempt grant blocks all further use.
        proxy.revoke_grant("att-1")
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4"}, token=grant.token)[0], 401)

    def test_tool_free_and_readonly_tool_allowlists_enforced_at_proxy(self):
        received = []

        class UpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, body))
                out = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        proxy = ControlledModelProxy(f"http://127.0.0.1:{upstream.server_port}", "secret")
        proxy.start()
        self.addCleanup(proxy.close)
        opener = build_opener(ProxyHandler({}))

        def post(path: str, payload: dict, token: str):
            req = Request(
                proxy.base_url + path,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                method="POST",
            )
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as err:
                with err:
                    return err.code, json.load(err)

        # Tool-free grant blocks OpenAI, Anthropic, and Gemini tool declarations.
        tool_free = proxy.issue_grant(
            project_id="proj-1", attempt_id="att-free",
            allowed_models={"claude-sonnet-4", "gpt-5", "gemini-2.5"},
            max_requests=5, allowed_tools=frozenset(),
        )
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4", "tools": []}, tool_free.token)[0], 200)
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4", "tools": [{"name": "Read"}]}, tool_free.token)[0], 403)
        self.assertEqual(post("/v1/chat/completions", {"model": "gpt-5", "tools": [{"type": "function", "function": {"name": "bash"}}]}, tool_free.token)[0], 403)
        self.assertEqual(post("/v1/responses", {"model": "gpt-5", "tools": [{"type": "web_search_preview"}]}, tool_free.token)[0], 403)
        self.assertEqual(post("/v1beta/models/gemini-2.5:generateContent", {"tools": [{"functionDeclarations": [{"name": "manage_task"}]}]}, tool_free.token)[0], 403)
        self.assertEqual(post("/v1beta/models/gemini-2.5:generateContent", {"tools": [{"googleSearch": {}}]}, tool_free.token)[0], 403)
        self.assertEqual(post("/v1/messages", {"model": "claude-sonnet-4", "tool_choice": {"type": "any"}}, tool_free.token)[0], 403)
        self.assertEqual(tool_free.rejected_tool_requests, 6)
        self.assertEqual(tool_free.used_requests, 1)

        # Read-only tool allowlist permits Read/Grep/Glob and rejects Bash/Edit/Write/web_search.
        ro_grant = proxy.issue_grant(
            project_id="proj-1", attempt_id="att-ro",
            allowed_models={"claude-sonnet-4"},
            max_requests=5, allowed_tools={"Read", "Grep", "Glob"},
        )
        self.assertEqual(
            post("/v1/messages", {
                "model": "claude-sonnet-4",
                "tools": [{"name": "Read"}, {"name": "Grep"}, {"name": "Glob"}],
            }, ro_grant.token)[0],
            200,
        )
        self.assertEqual(ro_grant.observed_tools, {"Read", "Grep", "Glob"})
        self.assertEqual(
            post("/v1/messages", {
                "model": "claude-sonnet-4",
                "tools": [{"name": "Read"}, {"name": "Bash"}],
            }, ro_grant.token)[0],
            403,
        )
        self.assertEqual(
            post("/v1/messages", {
                "model": "claude-sonnet-4",
                "tools": [{"name": "Edit"}],
            }, ro_grant.token)[0],
            403,
        )
        self.assertEqual(ro_grant.rejected_tool_requests, 2)
        self.assertEqual(ro_grant.used_requests, 1)

    def test_proxy_rejects_unapproved_upstream_urls(self):
        with self.assertRaises(ValueError):
            ControlledModelProxy("http://example.com/v1", "secret")
        with self.assertRaises(ValueError):
            ControlledModelProxy("https://user:pass@api.example.com/v1", "secret")
        with self.assertRaises(ValueError):
            ControlledModelProxy("https://api.example.com/v1?x=1", "secret")

    def test_proxy_enforces_exact_endpoint_allowlist_and_fail_closed_model_identity(self):
        received = []

        class UpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, body))
                out = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)

        proxy = ControlledModelProxy(f"http://127.0.0.1:{upstream.server_port}", "secret")
        proxy.start()
        self.addCleanup(proxy.close)
        opener = build_opener(ProxyHandler({}))

        def post(path: str, payload: dict, token: str | None = None):
            headers = {"Content-Type": "application/json"}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            req = Request(proxy.base_url + path, data=json.dumps(payload).encode(), headers=headers, method="POST")
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.load(resp)
            except HTTPError as err:
                with err:
                    return err.code, json.load(err)

        grant = proxy.issue_grant(
            project_id="proj-1", attempt_id="att-strict",
            allowed_models={"claude-sonnet-4", "gemini-2.5"}, max_requests=10,
        )

        # Arbitrary /v1/* management/storage endpoints and traversal/query variants are rejected before forwarding.
        for bad_path in (
            "/v1/vector_stores",
            "/v1/files",
            "/v1/batches",
            "/v1/messages/../files",
            "/v1/messages?extra=1",
            "/v1beta/models/gemini-2.5:countTokens",
            "/v1beta/models/gemini-2.5:generateContent?alt=sse",
        ):
            self.assertEqual(post(bad_path, {"model": "claude-sonnet-4"}, grant.token)[0], 403, bad_path)

        # Missing or blank model in JSON body fails closed (403 after auth, 401 without auth).
        self.assertEqual(post("/v1/messages", {}, token=None)[0], 401)
        self.assertEqual(post("/v1/messages", {}, token=grant.token)[0], 403)
        self.assertEqual(post("/v1/messages", {"model": "   "}, token=grant.token)[0], 403)

        # Gemini path-based model identity is extracted and checked against allowed_models.
        self.assertEqual(post("/v1beta/models/gemini-unapproved:generateContent", {}, grant.token)[0], 403)
        self.assertEqual(
            post("/v1beta/models/gemini-2.5:generateContent", {"model": "gemini-unapproved"}, grant.token)[0],
            403,
        )
        self.assertEqual(post("/v1beta/models/gemini-2.5:generateContent", {}, grant.token)[0], 200)
        self.assertEqual(post("/v1beta/models/gemini-2.5:streamGenerateContent?alt=sse", {}, grant.token)[0], 200)
        self.assertEqual(
            [path for path, _ in received],
            ["/v1beta/models/gemini-2.5:generateContent", "/v1beta/models/gemini-2.5:streamGenerateContent?alt=sse"],
        )
