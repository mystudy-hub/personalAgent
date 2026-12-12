from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from core.aisoulkeeper import AISoulKeeper
from core.api import create_app


class AISoulKeeperRouteTests(unittest.TestCase):
    def test_cloud_login_authentication_and_upstream_failures(self):
        route = "/api/memory/cloud/login"
        headers = {"Authorization": "Bearer local-fixture"}
        endpoint = httpx.Request("POST", AISoulKeeper.endpoint)
        with TemporaryDirectory() as directory, patch("core.api.os.environ", dict(os.environ) | {
            "PA_SESSION_TOKEN": "local-fixture", "PA_PORT": "8000",
            "PA_DB_PATH": str(Path(directory) / "fixture.sqlite3"),
            "PA_WIN_TRUSTED_DIRECT": "0",
        }):
            with patch("core.aisoulkeeper.AISoulKeeper.from_environment", return_value=None):
                with TestClient(create_app(), base_url="http://127.0.0.1:8000") as client:
                    self.assertEqual(client.post(route, headers=headers).status_code, 503)
            with patch("core.aisoulkeeper.AISoulKeeper.from_environment", return_value=AISoulKeeper("cloud-fixture")):
                with TestClient(create_app(), base_url="http://127.0.0.1:8000") as client:
                    with patch("core.aisoulkeeper.httpx.stream") as post:
                        self.assertEqual(client.post(route).status_code, 401)
                        post.assert_not_called()
                        post.return_value = nullcontext(httpx.Response(200, json={"output": "fixture"}, request=endpoint))
                        self.assertEqual(client.post(route, headers=headers).json(), {"output": "fixture"})
                        self.assertEqual(post.call_args.kwargs["json"], {"args": ["login"]})
                        self.assertIs(post.call_args.kwargs["follow_redirects"], False)
                        self.assertEqual(post.call_args.args, ("POST", AISoulKeeper.endpoint))
                        for invalid in ({"ok": False, "output": "private fixture", "error": "secret"},
                                        {"exit_code": 2, "output": "private fixture"}, [], {"output": None}):
                            post.return_value = nullcontext(httpx.Response(200, json=invalid, request=endpoint))
                            reply = client.post(route, headers=headers)
                            self.assertEqual(reply.status_code, 502)
                            self.assertNotIn("private fixture", reply.text)
                            self.assertNotIn("secret", reply.text)
                        post.return_value = nullcontext(httpx.Response(401, text="private fixture", request=endpoint))
                        reply = client.post(route, headers=headers)
                        self.assertEqual(reply.status_code, 502)
                        self.assertEqual(reply.json(), {"detail": "AISoulKeeper returned HTTP 401"})
                        post.side_effect = httpx.ReadTimeout("private fixture")
                        reply = client.post(route, headers=headers)
                        self.assertEqual(reply.status_code, 504)
                        self.assertEqual(reply.json(), {"detail": "AISoulKeeper did not respond in time"})
