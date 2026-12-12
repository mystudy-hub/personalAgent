"""Exercise task recovery and model handoff over loopback."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from tests.review_fixtures import passing_checks
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.model_adapter import ModelError, ResponsesModel
from core.orchestrator import PlanParameters, build_plan
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import run_worker


class TestModelHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.server.last_listing = (self.path, self.headers.get("Authorization"))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"chat-fixture"},{"id":"alternate"},{"id":"alternate"}]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.last_request = (self.path, body["model"], self.headers.get("Authorization"))
        instructions, message = body["instructions"], body["input"]
        scenario = json.loads(message)["goal"] if instructions.startswith("Classify") else message
        if scenario == "truncated" and not instructions.startswith("Summarize"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "1024")
            self.end_headers()
            self.wfile.write(b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n')
            self.close_connection = True
            return
        if scenario == "heartbeat" and not instructions.startswith("Summarize"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.server.stream_started.set()
            try:
                while not self.server.stop_fixture.wait(0.04):
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
            except OSError:
                self.server.stream_closed.set()
            return
        if instructions.startswith("Answer"):
            answer = "Test answer"
        elif instructions.startswith("Reply briefly"):
            answer = "OK"
        elif instructions.startswith("Summarize"):
            answer = json.dumps({"title": "CSV", "goal": message})
        else:
            task = json.loads(message)
            answer = "{}"
            if task["goal"] == "correctable" and "previous output failed" in instructions:
                answer = json.dumps({"project_id": task["project_id"], "template": "csv_blank_line",
                                     "source_file": "csv_import.py", "test": "unittest"})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in ({"type": "response.output_text.delta", "delta": answer},
                      {"type": "response.completed", "response": {"usage": {
                          "input_tokens": 11, "output_tokens": 7, "input_tokens_details": {"cached_tokens": 4},
                      }}}):
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())


class ApiLifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.cleanup_directory, directory)
        self.root = Path(directory.name)
        with socket.socket() as address:
            address.bind(("127.0.0.1", 0))
            self.port = address.getsockname()[1]
        self.token = "m1-integration-test-token"
        self.client = build_opener(ProxyHandler({}))
        self.server = None
        self.server_pid = None
        self.addCleanup(self.stop)

    @staticmethod
    def cleanup_directory(directory):
        deadline = time.monotonic() + 3
        while True:
            try:
                directory.cleanup()
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def start(self, *, step_seconds="1.5", model_url=None, workers="2"):
        pid_file = self.root / "service.pid"
        pid_file.unlink(missing_ok=True)
        env = dict(os.environ, PA_SESSION_TOKEN=self.token, PA_PORT=str(self.port),
                   PA_DB_PATH=str(self.root / "m1.sqlite3"), PA_SIM_WORKERS=workers,
                   PA_SIM_STEP_SECONDS=step_seconds, PA_SIM_LEASE_SECONDS="0.75",
                   PA_WIN_TRUSTED_DIRECT="0")
        for key in ("PA_MODEL_BASE_URL", "PA_MODEL_NAME", "PA_MODEL_API_KEY"):
            env.pop(key, None)
        if model_url is not None:
            env.update(PA_MODEL_BASE_URL=model_url, PA_MODEL_NAME="fixture")
        launch = ("import os, runpy, sys; from pathlib import Path; "
                  "Path(sys.argv[1]).write_text(str(os.getpid())); "
                  "runpy.run_module('core.api', run_name='__main__')")
        self.server = subprocess.Popen([sys.executable, "-B", "-c", launch, str(pid_file)], env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait_for(lambda: pid_file.is_file() and self.request("/health")[0] == 200, timeout=15)
        self.server_pid = int(pid_file.read_text())

    def stop(self):
        if self.server is not None and self.server.poll() is None:
            if self.server_pid in (None, self.server.pid):
                self.server.kill()
            else:
                try:
                    os.kill(self.server_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            self.server.wait(timeout=10)
        self.server_pid = None

    def wait_for(self, condition, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if condition():
                    return
            except URLError:
                if self.server is not None and self.server.poll() is not None:
                    self.fail(f"Service stopped with exit code {self.server.returncode}")
            time.sleep(0.03)
        self.fail("API did not reach the expected state before the deadline")

    def request(self, route, data=None, *, post=False, method=None, headers=None):
        request_headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        request_headers.update(headers or {})
        payload = json.dumps(data).encode() if data is not None else None
        request = Request(f"http://127.0.0.1:{self.port}{route}", payload, request_headers,
                          method=method or ("POST" if post else None))
        try:
            with self.client.open(request, timeout=2) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            with response:
                return response.code, json.load(response)

    def task(self, route):
        status, task = self.request(route)
        self.assertEqual(status, 200)
        return task

    def start_model(self):
        model = ThreadingHTTPServer(("127.0.0.1", 0), TestModelHandler)
        model.stream_started = Event()
        model.stream_closed = Event()
        model.stop_fixture = Event()
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(model.server_close)
        self.addCleanup(model.shutdown)
        self.addCleanup(model.stop_fixture.set)
        return model, f"http://127.0.0.1:{model.server_port}"

    def test_pause_survives_restart_and_interrupted_attempt_is_replaced(self):
        project_root = self.root / "project"
        subprocess.run(["git", "init", "--quiet", "--template=", str(project_root)], check=True, timeout=15)
        self.start()
        self.assertEqual(self.request("/health", headers={"Authorization": ""})[0], 401)
        self.assertEqual(self.request("/health", headers={"Origin": "https://example.invalid"})[0], 403)
        self.assertEqual(self.request("/health", headers={"Host": "example.invalid"})[0], 403)
        status, project = self.request("/projects", {"name": "Test", "path": str(project_root)})
        self.assertEqual(status, 200)

        def submit(key):
            body = {"project_id": project["id"], "submission_key": key, "title": "CSV", "goal": "Repair"}
            status, task = self.request("/tasks", body)
            self.assertEqual(status, 201)
            self.assertEqual(task["status"], "CREATED")
            again_status, again = self.request("/tasks", body)
            self.assertEqual((again_status, again["id"]), (200, task["id"]))
            return "/tasks/" + task["id"]

        paused = submit("paused")
        other = submit("interrupted")
        self.wait_for(lambda: all(self.task(route)["status"] == "RUNNING" for route in (paused, other)))
        status, state = self.request(paused + "/pause", post=True)
        self.assertEqual((status, state["pending_action"]), (200, "pause"))
        self.wait_for(lambda: self.task(paused)["status"] == "PAUSED")
        self.assertEqual(self.task(paused)["checkpoint"], 1)
        self.wait_for(lambda: (self.task(other)["checkpoint"], self.task(other)["status"]) == (1, "RUNNING"))
        active = self.task(other)["active_attempt_id"]
        previous_pid = self.server_pid
        self.stop()
        self.start()
        self.assertNotEqual(self.server_pid, previous_pid)
        self.assertEqual(self.task(paused)["status"], "PAUSED")
        self.wait_for(lambda: self.task(other)["status"] == "SUCCEEDED")
        status, events = self.request(other + "/events")
        self.assertEqual(status, 200)
        expired = [event for event in events if event["kind"] == "attempt.expired"]
        self.assertEqual([event["payload"]["attempt_id"] for event in expired], [active])
        completed = [event["payload"]["checkpoint"] for event in events if event["kind"] == "attempt.completed"]
        self.assertEqual(completed, [1, 2])
        self.assertEqual(self.request(other + "/events?after=" + str(events[-1]["sequence"])), (200, []))
        self.assertEqual(self.request(paused + "/resume", post=True)[0], 200)
        self.wait_for(lambda: self.task(paused)["status"] == "SUCCEEDED")

        cancelled = submit("cancelled")
        self.wait_for(lambda: self.task(cancelled)["status"] == "RUNNING")
        self.assertEqual(self.request(cancelled + "/cancel", post=True)[0], 200)
        self.wait_for(lambda: self.task(cancelled)["status"] == "CANCELLED")
        self.assertEqual(self.task(cancelled)["checkpoint"], 0)
        self.assertEqual(self.request(other + "/cancel", post=True)[1]["status"], "SUCCEEDED")
        self.assertEqual(len(self.request("/tasks")[1]), 3)

    def test_draft_is_editable_and_only_a_validated_plan_is_dispatched(self):
        project_root = self.root / "project"
        subprocess.run(["git", "init", "--quiet", "--template=", str(project_root)], check=True, timeout=15)
        self.start(step_seconds="0.1")
        status, project = self.request("/projects", {"name": "Test", "path": str(project_root)})
        self.assertEqual(status, 200)
        parameters = {"project_id": project["id"], "template": "csv_blank_line",
                      "source_file": "csv_import.py", "test": "unittest"}
        request = {"project_id": project["id"], "title": "CSV", "goal": "Repair",
                   "plan_parameters": parameters}
        self.assertEqual(self.request("/chat/drafts", request | {
            "plan_parameters": parameters | {"nodes": []},
        })[0], 422)
        self.assertEqual(self.request("/chat/drafts", request | {
            "plan_parameters": parameters | {"project_id": "another-project"},
        })[0], 422)
        self.assertEqual(self.request("/chat/drafts", request | {
            "plan_parameters": parameters | {"source_file": "../outside.py"},
        })[0], 422)

        status, result = self.request("/chat/drafts", request)
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/tasks"), (200, []))
        body = result["draft"] | {"goal": "Skip empty physical rows"}
        status, task = self.request("/tasks", body)
        self.assertEqual(status, 201)
        self.assertEqual(task["goal"], "Skip empty physical rows")
        self.assertEqual(task["plan"], result["plan"])
        self.assertEqual(self.request("/tasks", body)[1]["id"], task["id"])
        self.assertEqual(self.request("/tasks", body | {"plan_parameters": None})[0], 409)
        path = "/tasks/" + task["id"]
        self.wait_for(lambda: self.task(path)["status"] == "WAITING_APPROVAL")
        events = self.request(path + "/events")[1]
        completed = [event["payload"]["node_id"] for event in events if event["kind"] == "attempt.completed"]
        self.assertEqual(completed, ["research", "coding", "review"])

    def test_chat_and_main_model_handoff_retries_and_blocks_invalid_plan(self):
        _, model_url = self.start_model()
        self.start(step_seconds="0.1", model_url=model_url)
        self.assertEqual(self.request("/chat", {"message": "Hello"}), (
            200, {"kind": "answer", "answer": "Test answer"},
        ))
        project_root = self.root / "project"
        subprocess.run(["git", "init", "--quiet", "--template=", str(project_root)], check=True, timeout=15)
        _, project = self.request("/projects", {"name": "Test", "path": str(project_root)})
        for goal, expected in (("correctable", "WAITING_APPROVAL"), ("unsupported", "BLOCKED")):
            status, reply = self.request("/chat", {"mode": "task", "project_id": project["id"], "message": goal})
            self.assertEqual(status, 200)
            status, task = self.request("/tasks", reply["draft"])
            self.assertEqual(status, 201)
            path = "/tasks/" + task["id"]
            self.wait_for(lambda: self.task(path)["status"] == expected)
            summary = self.request(path + "/summary")[1]
            self.assertEqual(summary["model_calls"], 2)
            usage = summary["usage"]
            self.assertEqual((usage["calls"], usage["input_tokens"], usage["output_tokens"],
                              usage["cached_input_tokens"]), (2, 22, 14, 8))
            self.assertEqual(self.request("/tasks", reply["draft"])[1]["id"], task["id"])
            if expected == "WAITING_APPROVAL":
                self.assertEqual([artifact["node_id"] for artifact in summary["artifacts"]],
                                 ["research", "coding", "review"])
            else:
                self.assertTrue(summary["blocked_reason"])
                self.assertEqual(summary["artifacts"], [])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI is required")
    def test_workbench_chat_model_is_encrypted_and_takes_effect_without_restart(self):
        model, base_url = self.start_model()
        self.start()
        route = "/system/chat-model"
        self.assertEqual(self.request(route, headers={"Authorization": ""})[0], 401)
        self.assertEqual(self.task(route)["source"], "unconfigured")
        self.assertEqual(self.request("/chat", {"message": "Hello"})[0], 503)

        key = "synthetic-chat-key-for-dpapi-test"
        fields = {"base_url": base_url + "/v1", "model_name": "chat-fixture", "api_key": key}
        status, invalid = self.request(route, fields | {"api_key": key * 200}, method="PUT")
        self.assertEqual(status, 422)
        self.assertNotIn(key, json.dumps(invalid))
        self.assertEqual(self.request(route, fields | {"base_url": "http://example.invalid/v1"}, method="PUT")[0], 422)
        status, saved = self.request(route, fields, method="PUT")
        self.assertEqual(status, 200)
        self.assertEqual(saved, {"source": "workbench", "base_url": base_url + "/v1",
                                 "model_name": "chat-fixture", "has_api_key": True})
        self.assertEqual(self.task(route), saved)
        self.assertEqual(self.request(route + "/models", {"base_url": base_url + "/v1"}, post=True),
                         (200, {"models": ["alternate", "chat-fixture"]}))
        self.assertEqual(model.last_listing, ("/v1/models", f"Bearer {key}"))
        self.assertEqual(self.request(route + "/models", {"base_url": base_url + "/other"}, post=True)[0], 200)
        self.assertEqual(model.last_listing, ("/other/models", None))
        self.assertEqual(self.request("/chat", {"message": "Hello", "model_name": "alternate"})[0], 200)
        self.assertEqual(model.last_request, ("/v1/responses", "alternate", f"Bearer {key}"))
        self.assertEqual(self.task(route)["model_name"], "chat-fixture")
        self.assertTrue(self.task("/system/capabilities")["chat_model_configured"])
        self.assertFalse(self.task("/system/capabilities")["model_configured"])
        self.assertNotIn(key.encode(), (self.root / "m1.sqlite3.chat-model.dpapi").read_bytes())
        self.assertEqual(self.request(route + "/test", post=True), (200, {"status": "ok"}))
        self.assertEqual(model.last_request, ("/v1/responses", "chat-fixture", f"Bearer {key}"))
        self.assertEqual(self.request("/chat", {"message": "Hello"}), (
            200, {"kind": "answer", "answer": "Test answer"},
        ))
        changed_endpoint = fields | {"base_url": base_url + "/other", "api_key": None}
        self.assertEqual(self.request(route, changed_endpoint, method="PUT")[0], 422)
        fields.update(model_name="renamed-fixture", api_key=None)
        self.assertEqual(self.request(route, fields, method="PUT")[0], 200)

        self.stop()
        self.start(model_url=base_url)
        self.assertEqual(self.task(route)["model_name"], "renamed-fixture")
        self.assertEqual(self.request(route + "/test", post=True)[0], 200)
        self.assertEqual(model.last_request, ("/v1/responses", "renamed-fixture", f"Bearer {key}"))
        self.assertEqual(self.request(route, method="DELETE")[1]["source"], "environment")
        self.assertEqual(self.request("/chat", {"message": "Hello"})[0], 200)
        self.assertEqual(model.last_request, ("/responses", "fixture", None))

    def test_total_model_deadline_closes_stream_even_with_heartbeats(self):
        model, model_url = self.start_model()

        async def ask():
            client = ResponsesModel(model_url, "fixture", "", timeout_seconds=0.5)
            try:
                with self.assertRaisesRegex(ModelError, "total time limit"):
                    await asyncio.wait_for(client.ask("Answer the question", "heartbeat"), timeout=3)
            finally:
                await client.close()

        asyncio.run(ask())
        self.assertTrue(model.stream_started.is_set())
        self.assertTrue(model.stream_closed.wait(2), "Model stream was not closed at the deadline")

    def test_main_cancel_closes_model_stream_and_truncated_stream_does_not_stop_worker(self):
        model, model_url = self.start_model()
        self.start(step_seconds="0.1", model_url=model_url, workers="1")
        self.assertEqual(self.request("/chat", {"message": "truncated"})[0], 502)
        project_root = self.root / "project"
        subprocess.run(["git", "init", "--quiet", "--template=", str(project_root)], check=True, timeout=15)
        status, project = self.request("/projects", {"name": "Test", "path": str(project_root)})
        self.assertEqual(status, 200)

        def submit(goal):
            status, task = self.request("/tasks", {
                "project_id": project["id"], "submission_key": goal, "title": "CSV",
                "goal": goal, "model_plan": True,
            })
            self.assertEqual(status, 201)
            return "/tasks/" + task["id"]

        slow = submit("heartbeat")
        self.assertTrue(model.stream_started.wait(3))
        self.assertEqual(self.request(slow + "/cancel", post=True)[0], 200)
        self.wait_for(lambda: self.task(slow)["status"] == "CANCELLED", timeout=3)
        self.assertTrue(model.stream_closed.wait(2), "Cancelled Main still has an open model stream")
        model.stream_started.clear()
        model.stream_closed.clear()
        status, paused_task = self.request("/tasks", {
            "project_id": project["id"], "submission_key": "pause-stream", "title": "CSV",
            "goal": "heartbeat", "model_plan": True,
        })
        self.assertEqual(status, 201)
        paused = "/tasks/" + paused_task["id"]
        self.assertTrue(model.stream_started.wait(3))
        self.assertEqual(self.request(paused + "/pause", post=True)[0], 200)
        self.wait_for(lambda: self.task(paused)["status"] == "PAUSED", timeout=3)
        self.assertTrue(model.stream_closed.wait(2), "Paused Main still has an open model stream")
        self.assertEqual(self.task(paused)["model_calls"], 1)
        broken = submit("truncated")
        self.wait_for(lambda: self.task(broken)["status"] == "BLOCKED")
        self.assertIn("Model connection closed", self.task(broken)["blocked_reason"])
        healthy = submit("correctable")
        self.wait_for(lambda: self.task(healthy)["status"] == "WAITING_APPROVAL")

    def test_worker_shutdown_closes_model_stream_and_releases_attempt(self):
        model, model_url = self.start_model()
        manager = TaskManager(self.root / "shutdown.sqlite3")
        manager.migrate()
        project = manager.register_project("Test", self.root)
        task, _ = manager.submit(project["id"], "shutdown", "CSV", "heartbeat", model_plan=True)

        async def exercise():
            stop = asyncio.Event()
            client = ResponsesModel(model_url, "fixture", "")
            worker = asyncio.create_task(run_worker(
                manager, stop, step_seconds=0.1, lease_seconds=2, model=client,
            ))
            try:
                self.assertTrue(await asyncio.to_thread(model.stream_started.wait, 3))
                stop.set()
                await asyncio.wait_for(worker, timeout=3)
                self.assertTrue(await asyncio.to_thread(model.stream_closed.wait, 2))
            finally:
                stop.set()
                try:
                    await asyncio.wait_for(worker, timeout=3)
                finally:
                    await client.close()

        asyncio.run(exercise())
        current = manager.get_task(task["id"])
        self.assertEqual((current["status"], current["active_attempt_id"], current["model_calls"]),
                         ("CREATED", None, 1))
        self.assertEqual(manager.events(task["id"], 0, 100)[-1]["kind"], "attempt.released")

    def test_approval_endpoints_enforce_auth_and_deliver_or_reject_branches(self):
        repo = self.root / "repo"
        subprocess.run(["git", "init", "-b", "main", "--quiet", "--template=", str(repo)], check=True, timeout=15)
        (repo / "csv_import.py").write_bytes(b"# baseline\n")
        subprocess.run(["git", "-C", str(repo), "add", "csv_import.py"], check=True, timeout=15)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", "baseline"],
            check=True, capture_output=True, timeout=15,
        )
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, timeout=15).stdout.strip()
        (repo / "untracked.txt").write_bytes(b"keep")
        index_bytes = (repo / ".git/index").read_bytes()

        db_path = self.root / "m1.sqlite3"
        manager = TaskManager(db_path)
        manager.migrate()
        project = manager.register_project("CSV", repo)
        params = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                source_file="csv_import.py", test="unittest")
        plan = build_plan(project["id"], params)

        def seed_waiting_approval(key, target_ref):
            task, _ = manager.submit(project["id"], key, "CSV", "Repair", plan=plan)
            store = self.root / f"store-{key}.git"
            candidate = build_candidate(repo, store, base, {"csv_import.py"},
                                        [SourceFile("csv_import.py", "100644", b"# fixed\n")])
            r = manager.claim("seed", 5)
            manager.advance(r, 5, finished=True, result=simulate_role("research", None))
            c = manager.claim("seed", 5)
            manager.record_tested_candidate(
                c, store=store, base_ref="refs/heads/main", base=base, candidate=candidate,
                target=target_ref, executor="codex", baseline_log="fail", candidate_log="pass",
                baseline_exit=1, candidate_exit=0,
            )
            rev = manager.claim("seed", 5)
            approval_id = manager.finish_git_review(
                rev, {"candidate_id": c.id, "verdict": "pass", "checks": passing_checks(task), "reason": "ok"}, ttl=3600,
            )
            return task["id"], approval_id, candidate

        approved_id, approved_aid, candidate = seed_waiting_approval("approve", "refs/heads/pa/api-approved")
        rejected_id, rejected_aid, _ = seed_waiting_approval("reject", "refs/heads/pa/api-rejected")

        self.start(step_seconds="0.1", workers="1")
        # Auth and origin enforcement on approval endpoints
        self.assertEqual(self.request(f"/tasks/{approved_id}/approval", headers={"Authorization": ""})[0], 401)
        self.assertEqual(self.request(f"/tasks/{approved_id}/approvals/{approved_aid}",
                                      {"decision": "approve"}, post=True,
                                      headers={"Origin": "https://evil.invalid"})[0], 403)
        # Return without comment is rejected with 422
        self.assertEqual(self.request(f"/tasks/{rejected_id}/approvals/{rejected_aid}",
                                      {"decision": "return", "comment": "   "}, post=True)[0], 422)
        # Fetch approval details and reject
        status, record = self.request(f"/tasks/{rejected_id}/approval")
        self.assertEqual((status, record["id"], record["executor"]), (200, rejected_aid, "codex"))
        status, task = self.request(f"/tasks/{rejected_id}/approvals/{rejected_aid}",
                                    {"decision": "reject", "comment": "No"}, post=True)
        self.assertEqual((status, task["status"]), (200, "CANCELLED"))
        self.assertEqual(self.request(f"/tasks/{rejected_id}/approvals/{rejected_aid}",
                                      {"decision": "approve"}, post=True)[0], 409)
        self.assertIsNone(read_delivery_ref(repo, "refs/heads/pa/api-rejected"))

        # Approve and verify live worker delivers branch without touching checkout
        status, task = self.request(f"/tasks/{approved_id}/approvals/{approved_aid}",
                                    {"decision": "approve"}, post=True)
        self.assertEqual((status, task["status"]), (200, "RUNNING"))
        self.wait_for(lambda: self.task(f"/tasks/{approved_id}")["status"] == "SUCCEEDED")
        self.assertEqual(read_delivery_ref(repo, "refs/heads/pa/api-approved"), candidate)
        status, delivered = self.request(f"/tasks/{approved_id}/approval")
        self.assertEqual((status, delivered["receipt"]), (200, candidate))
        self.assertEqual((repo / ".git/index").read_bytes(), index_bytes)
        self.assertEqual((repo / "untracked.txt").read_bytes(), b"keep")
        status, approvals_list = self.request("/approvals")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(approvals_list), 2)
        status, metadata = self.request("/approvals?include_evidence=false")
        self.assertEqual(status, 200)
        approved = next(record for record in metadata if record["id"] == approved_aid)
        self.assertEqual(approved["candidate"], candidate)
        self.assertNotIn("evidence", approved)
        status, detail = self.request(f"/tasks/{approved_id}/approval?approval_id={approved_aid}")
        self.assertEqual((status, detail["id"]), (200, approved_aid))
        self.assertIn("diff", detail["evidence"])
        self.assertEqual(self.request(f"/tasks/{approved_id}/approval?approval_id={rejected_aid}")[0], 404)

    def test_memory_gateway_endpoints_and_sse_reconnect_resume(self):
        project_root = self.root / "mem_proj"
        subprocess.run(["git", "init", "--quiet", "--template=", str(project_root)], check=True, timeout=15)
        self.start(step_seconds="0.1", workers="1")
        status, project = self.request("/projects", {"name": "MemProj", "path": str(project_root)})
        self.assertEqual(status, 200)

        # Memory write -> update -> search -> archive over authenticated HTTP API
        status, v1 = self.request("/api/memory/write", {
            "category": "user", "memory_key": "lang", "title": "语言偏好",
            "content": "以后用中文回复", "source": "chat", "tags": ["偏好"],
        }, post=True)
        self.assertEqual((status, v1["version"]), (201, 1))
        status, v2 = self.request("/api/memory/update", {
            "id": v1["id"], "content": "以后用英文回复",
        }, post=True)
        self.assertEqual((status, v2["version"]), (200, 2))
        self.assertEqual(self.request("/api/memory/write", {
            "category": "user", "memory_key": "lang", "title": "语言偏好",
            "content": "过期修改", "expected_version": 1,
        }, post=True)[0], 409)
        self.assertEqual(self.request("/api/memory/archive", {"id": v1["id"]}, post=True)[0], 409)
        status, found = self.request("/api/memory/search", {"category": "user", "query": "英文"}, post=True)
        self.assertEqual((status, [m["id"] for m in found]), (200, [v2["id"]]))
        status, _ = self.request("/api/memory/archive", {"id": v2["id"]}, post=True)
        self.assertEqual(status, 200)
        self.assertEqual(self.request("/api/memory/search", {"category": "user"}, post=True), (200, []))

        # SSE stream and Last-Event-ID reconnect resume
        status, task = self.request("/tasks", {
            "project_id": project["id"], "submission_key": "sse-test", "title": "SSE", "goal": "Check SSE",
        }, post=True)
        self.assertEqual(status, 201)
        self.wait_for(lambda: self.task(f"/tasks/{task['id']}")["status"] == "SUCCEEDED")
        all_events = self.request(f"/tasks/{task['id']}/events")[1]
        self.assertGreaterEqual(len(all_events), 3)
        resume_from = all_events[1]["sequence"]

        req = Request(
            f"http://127.0.0.1:{self.port}/tasks/{task['id']}/events/stream",
            headers={"Authorization": f"Bearer {self.token}", "Last-Event-ID": str(resume_from)},
        )
        with self.client.open(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            raw_sse = resp.read().decode("utf-8")
        streamed_seqs = [
            int(line.split(":", 1)[1].strip())
            for line in raw_sse.splitlines()
            if line.startswith("id:")
        ]
        expected_seqs = [e["sequence"] for e in all_events if e["sequence"] > resume_from]
        self.assertEqual(streamed_seqs, expected_seqs)
