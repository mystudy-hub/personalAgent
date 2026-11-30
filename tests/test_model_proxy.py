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
