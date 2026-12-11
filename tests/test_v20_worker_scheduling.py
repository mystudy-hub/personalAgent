import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.api import create_app
from core.change_signal import ChangeSignal
from core.task_manager import TaskManager


class WorkerSchedulingTests(unittest.TestCase):
    def test_project_quota_roles_and_fairness_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = TaskManager(root / "pa.sqlite", project_max_active=1)
            manager.migrate()
            first, second = self._projects(manager, root)
            a1, _ = manager.submit(first, "first", "First", "A")
            a2, _ = manager.submit(first, "second", "Second", "A")
            b1, _ = manager.submit(second, "first", "First", "B")
            self.assertIsNone(manager.claim("review", 10, roles={"review"}))
            running_a = manager.claim("worker-a", 10, roles={"simulation"})
            self.assertEqual(running_a.task_id, a1["id"])
            self.assertIsNone(manager.claim("restricted", 10, project_ids={first}))
            manager.advance(running_a, 10, finished=True)

            manager = TaskManager(manager.database, project_max_active=1)
            running_b = manager.claim("worker-b", 10)
            self.assertEqual(running_b.task_id, b1["id"])
            retry_a = manager.claim("worker-a", 10)
            self.assertEqual(retry_a.task_id, a1["id"])
            self.assertIsNone(manager.claim("worker-c", 10))
            manager.advance(retry_a, 10, finished=True)
            self.assertEqual(manager.claim("worker-c", 10).task_id, a2["id"])

    def test_worker_register_scope_drain_and_project_event_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = TaskManager(root / "pa.sqlite")
            manager.migrate()
            first, second = self._projects(manager, root)
            environment = {
                "PA_DB_PATH": str(manager.database), "PA_PORT": "18290", "PA_SESSION_TOKEN": "worker-test",
                "PA_MCP_TOKEN": "worker-mcp", "PA_SIM_WORKERS": "1", "PA_SIM_STEP_SECONDS": "0.35",
                "PA_WSL_WORKER_DISTRO": "", "PA_WSL_WORKER_USER": "", "PA_CSV_WORKER_PROJECTS": "{}",
                "PA_MODEL_BASE_URL": "", "PA_MODEL_API_KEY": "", "PA_WIN_TRUSTED_DIRECT": "0",
            }
            with patch.dict(os.environ, environment), TestClient(
                create_app(), base_url="http://127.0.0.1:18290", headers={"Authorization": "Bearer worker-test"}
            ) as api:
                bootstrap = api.get("/workers").json()[0]
                self.assertEqual(api.delete(f"/workers/{bootstrap['id']}").status_code, 202)
                self._wait(lambda: api.get("/workers").json() == [])
                self.assertEqual(api.get("/workers", headers={"Authorization": "Bearer worker-mcp"}).status_code, 403)
                self.assertEqual(api.post("/workers", json={"project_ids": ["unknown"]}).status_code, 422)

                for project in (first, second):
                    response = api.post("/tasks", json={
                        "project_id": project, "submission_key": "shared", "title": "Fixture", "goal": "Test",
                    })
                    self.assertEqual(response.status_code, 201)
                a = api.get("/tasks", params={"project_id": first}).json()[0]
                b = api.get("/tasks", params={"project_id": second}).json()[0]
                worker = api.post("/workers", json={"roles": ["simulation"], "project_ids": [first]})
                self.assertEqual(worker.status_code, 201)
                worker_id = worker.json()["id"]
                self._wait(lambda: manager.get_task(a["id"])["active_attempt_id"] is not None)
                self.assertEqual(api.delete(f"/workers/{worker_id}").json()["status"], "draining")
                self._wait(lambda: api.get("/workers").json() == [])
                self.assertEqual(manager.get_task(a["id"])["checkpoint"], 1)
                self.assertEqual(manager.get_task(b["id"])["status"], "CREATED")

                path = f"/projects/{first}/events"
                events = api.get(path).json()
                self.assertTrue(all(event["task_id"] == a["id"] for event in events))
                self.assertEqual(api.get(path, params={"after": events[0]["sequence"]}).json(), events[1:])
                self.assertEqual(api.get(path, params={"latest": True, "limit": 1}).json(), events[-1:])

    def test_notifications_follow_commits_and_skip_rollbacks(self):
        async def check(root):
            signal = ChangeSignal()
            signal.bind()
            manager = TaskManager(root / "pa.sqlite", on_change=signal.notify)
            manager.migrate()
            first, _ = self._projects(manager, root)
            event = signal.event
            task, _ = await asyncio.to_thread(manager.submit, first, "test", "Fixture", "Synthetic")
            self.assertTrue(await signal.wait(event, 0.5))
            event = signal.event
            try:
                with manager.connection(write=True) as db:
                    manager._event(db, task, "fixture.rolled_back")
                    raise ValueError("rollback")
            except ValueError:
                pass
            self.assertFalse(await signal.wait(event, 0.02))
            self.assertEqual(len(manager.project_events(first, 0, 10)), 1)

        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(check(Path(tmp)))

    @staticmethod
    def _projects(manager, root):
        result = []
        for name in ("a", "b"):
            repo = root / name
            repo.mkdir()
            result.append(manager.register_project(name, repo)["id"])
        return result

    def _wait(self, predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for worker state")
