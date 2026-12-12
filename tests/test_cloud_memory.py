"""Exercise the real sync engine with deterministic AISoulKeeper CLI transcripts."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from core.aisoulkeeper import AISoulKeeper, CloudCommandRejected, CloudMemoryError, CloudMemoryTimeout
from core.api import create_app
from core.cloud_memory import CHECK_INTERVAL, LEASE_SECONDS, CloudAccessDenied, CloudSync, Scope
from core.memory_gateway import MemoryGateway, MemoryConflict
from core.task_manager import TaskManager
from scripts.backup_restore import backup_database, restore_database
from scripts.verify_aisoulkeeper import verify


class FixtureCloud(AISoulKeeper):
    """In-memory transport matching Horon's list, read and conditional update commands."""

    def __init__(self, key="fixture-only-key"):
        super().__init__(key)
        self.nodes = {}
        self.calls = []
        self.intercept = None

    def command(self, *argv):
        self.calls.append(argv)
        if self.intercept:
            self.intercept(argv)
        action, *args = argv
        if action == "login":
            return "fixture startup note"
        if action == "list_concepts":
            return "[8] Other account notes (plain)  [boot]\n" + "".join(
                f"[{i}] {name} (plain)\n" for i, name in enumerate(self.nodes, 20))
        name = args[0]
        if action == "create_concept":
            if name in self.nodes or args[1] != "--content":
                raise CloudMemoryError("create rejected")
            self.nodes[name] = args[2]
        elif action == "read_concept":
            if name not in self.nodes:
                raise CloudCommandRejected("unknown concept")
            return (f"CONCEPT: {name} (ID: 20, PLAIN)\nWhen to read: (none)\n"
                    + "-" * 60 + "\n" + self.nodes[name] + "\n" + "-" * 60
                    + "\n[ YOU MAY ALSO NEED ] (other)\n #1 [8] foreign-private\n")
        elif action == "update":
            if args[1:3] != ["content", "--old"] or args[4] != "--new" or self.nodes[name] != args[3]:
                raise CloudMemoryError("old text no longer matches")
            self.nodes[name] = args[5]
        elif action == "delete":
            del self.nodes[name]
        else:
            raise AssertionError(action)
        return "success"

    def edit(self, **changes):
        name, = self.nodes
        self.nodes[name] = json.dumps({**json.loads(self.nodes[name]), **changes}, ensure_ascii=False)


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pa.sqlite"
        self.tm = TaskManager(self.path)
        self.tm.migrate()
        self.pid = self.tm.register_project("sample", self.path.parent)["id"]
        self.local = MemoryGateway(self.path)
        self.cloud = FixtureCloud()
        self.now = 1000
        self.sync = self.restart()
        self.scope = Scope("project", self.pid)
        self.item = self.local.write(category="project", project_id=self.pid, title="习惯", source="host-only",
                                     memory_key="topic", content="中文\n脚注... --old", tags=["secret-tag"],
                                     evidence_ref="internal-evidence", path_patterns=["src/*"])

    def restart(self):
        return CloudSync(MemoryGateway(self.path), self.cloud, clock=lambda: self.now)

    def enable(self, mode="manual"):
        return self.sync.configure(self.scope, mode, self.sync.status(self.scope)["revision"])

    def pair(self, mode="manual"):
        self.enable(mode)
        preview = self.sync.preview(self.scope, memory_id=self.item["id"])
        self.assertEqual(preview["state"], "local_only")
        self.sync.apply(self.scope, preview["snapshot"], "push", memory_id=self.item["id"])
        return preview["remote_ref"]

    def test_live_probe_uses_only_its_temporary_project_and_cleans_up(self):
        self.cloud.nodes["unrelated"] = "keep"
        def perform(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), AISoulKeeper.endpoint)
            self.assertEqual(request.headers["X-API-Key"], "fixture-only-key")
            self.assertNotIn(b"fixture-only-key", request.content)
            output = self.cloud.command(*json.loads(request.content)["args"])
            return httpx.Response(200, json={"ok": True, "output": output, "error": ""})

        with httpx.Client(transport=httpx.MockTransport(perform)) as client, patch(
            "core.aisoulkeeper.httpx.stream", client.stream
        ):
            verify(AISoulKeeper("fixture-only-key"))
        self.assertEqual(self.cloud.nodes, {"unrelated": "keep"})
        self.assertEqual(sum(c[0] == "delete" for c in self.cloud.calls), 1)
        self.assertEqual(self.local.search(), [self.item])

    def test_persistent_mapping_roundtrip_and_explicit_resolution(self):
        ref = self.pair()
        raw, = self.cloud.nodes.values()
        self.assertEqual(set(json.loads(raw)), {"title", "content", "memory_key"})
        self.assertNotIn("...", raw)
        for private in (self.pid, "secret-tag", "internal-evidence", "host-only"):
            self.assertNotIn(private, str(self.cloud.calls))
        self.assertEqual(self.sync.catalog(self.scope), [ref])
        self.sync = self.restart()
        here = self.item["id"]
        same = self.sync.preview(self.scope, memory_id=here)
        self.assertEqual(same["state"], "equal")
        self.sync.apply(self.scope, same["snapshot"], "link", memory_id=here)
        self.assertEqual(len(self.local.search(include_archived=True)), 1)
        self.cloud.edit(title="新标题", content="同步正文")
        pull = self.sync.preview(self.scope, memory_id=here)
        self.assertEqual(pull["state"], "cloud_changed")
        self.assertNotIn("foreign-private", str(pull))
        result = self.sync.apply(self.scope, pull["snapshot"], "pull", memory_id=here)
        imported = self.local.get(result["memory_id"])
        self.assertEqual((imported["source"], imported["version"], imported["content"]), ("aisoulkeeper", 2, "同步正文"))
        self.assertEqual(imported["tags"], self.item["tags"])
        self.assertEqual(imported["path_patterns"], ["src/*"])
        self.assertEqual(self.local.get(here)["status"], "superseded")
        self.assertIsNone(imported["guard_spec"])
        self.assertNotEqual(imported["evidence_ref"], self.item["evidence_ref"])
        edited = self.local.update(imported["id"], content="本地变化")
        self.cloud.edit(content="云端变化")
        conflict = self.sync.preview(self.scope, memory_id=edited["id"])
        self.assertEqual(conflict["state"], "conflict")
        with self.assertRaises(MemoryConflict):
            self.sync.apply(self.scope, conflict["snapshot"], "link", memory_id=edited["id"])
        self.assertIn("云端变化", next(iter(self.cloud.nodes.values())))
        self.sync.apply(self.scope, conflict["snapshot"], "push", memory_id=edited["id"])
        self.assertIn("本地变化", next(iter(self.cloud.nodes.values())))
        self.assertEqual(sum(c[0] == "create_concept" for c in self.cloud.calls), 1)

    def test_no_cross_scope_calls_or_unapproved_export(self):
        with self.assertRaises(CloudAccessDenied):
            self.sync.preview(self.scope, memory_id=self.item["id"])
        self.enable()
        user = self.local.write(category="user", title="private", content="private", source="me")
        guard = self.local.write(category="project", project_id=self.pid, title="guard", content="private", source="me",
                                 guard_spec={"when_path_matches": ["src/*"], "message": "check"})
        hypothesis = self.local.write(category="project", project_id=self.pid, title="unconfirmed", content="private",
                                      source="me", credibility="hypothesis")
        other = self.path.parent / "other"
        other.mkdir()
        pid = self.tm.register_project("other", other)["id"]
        unrelated = self.local.write(category="project", project_id=pid, title="other", content="private", source="me")
        for item in (guard, user, hypothesis, unrelated):
            with self.assertRaises(CloudAccessDenied):
                self.sync.preview(self.scope, memory_id=item["id"])
        with self.assertRaises(ValueError):
            Scope("user", self.pid)
        with self.assertRaises(ValueError):
            Scope("project")
        self.assertFalse(self.sync.check_due())
        self.assertEqual(self.cloud.calls, [])
        self.pair()
        self.sync.configure(Scope("project", pid), "manual", None)
        self.assertEqual(self.sync.catalog(Scope("project", pid)), [])
        switched = CloudSync(self.local, FixtureCloud("another-account"))
        self.assertEqual(switched.status(self.scope)["mode"], "off")
        self.assertFalse(switched.status(self.scope)["links"])

    def test_changed_preview_or_revoked_grant_never_overwrites(self):
        self.pair()
        self.cloud.edit(content="first")
        p = self.sync.preview(self.scope, memory_id=self.item["id"])
        self.cloud.edit(content="later")
        with self.assertRaises(MemoryConflict):
            self.sync.apply(self.scope, p["snapshot"], "push", memory_id=self.item["id"])
        self.local.update(self.item["id"], content="local")
        with self.assertRaises(MemoryConflict):
            self.sync.apply(self.scope, p["snapshot"], "pull", memory_id=self.item["id"])
        self.enable("off")
        with self.assertRaises(CloudAccessDenied):
            self.sync.catalog(self.scope)
        self.assertIn("later", next(iter(self.cloud.nodes.values())))
        self.assertEqual(self.local.search()[0]["content"], "local")

    def test_release_database_lock_and_fence_mid_request_revocation(self):
        self.enable()
        p = self.sync.preview(self.scope, memory_id=self.item["id"])

        def revoke(argv):
            if argv[0] == "list_concepts":
                with self.assertRaises(MemoryConflict):
                    self.restart().catalog(self.scope)
                self.restart().configure(self.scope, "off", self.sync.status(self.scope)["revision"])
        self.cloud.intercept = revoke
        with self.assertRaises(MemoryConflict):
            self.sync.apply(self.scope, p["snapshot"], "push", memory_id=self.item["id"])
        self.assertFalse(self.cloud.nodes)
        self.assertFalse(self.sync.status(self.scope)["links"])

    def test_first_upload_interrupted_before_readback_relinks_without_duplicate(self):
        self.enable()
        target = {"memory_id": self.item["id"]}
        first = self.sync.preview(self.scope, **target)

        def disconnect(argv):
            if argv[0] == "read_concept":
                raise CloudMemoryTimeout("read failed")
        self.cloud.intercept = disconnect
        with self.assertRaises(CloudMemoryTimeout):
            self.sync.apply(self.scope, first["snapshot"], "push", **target)
        self.assertEqual(self.sync.status(self.scope)["links"], [])
        self.cloud.intercept = None
        self.sync = self.restart()
        with self.assertRaises(MemoryConflict):
            self.sync.apply(self.scope, first["snapshot"], "push", **target)
        same = self.sync.preview(self.scope, **target)
        self.assertEqual(same["state"], "equal")
        self.sync.apply(self.scope, same["snapshot"], "link", **target)
        self.assertEqual(sum(call[0] == "create_concept" for call in self.cloud.calls), 1)
        self.assertEqual(len(self.sync.status(self.scope)["links"]), 1)

    def test_status_is_local_and_auto_skips_unconfirmed_and_unpaired_memories(self):
        self.pair("auto")
        self.cloud.calls.clear()
        self.local.write(category="project", project_id=self.pid, title="new", content="private", source="host")
        changed = self.local.update(self.item["id"], content="edited")
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "local_changed")
        self.local.update(changed["id"], credibility="hypothesis")
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "ineligible")
        self.now += CHECK_INTERVAL
        self.assertFalse(self.sync.check_due())
        self.assertFalse(self.cloud.calls)

    def test_timeout_after_write_restart_no_duplicate_and_auto_pull_requires_review(self):
        self.pair("auto")
        self.cloud.calls.clear()
        latest = self.local.update(self.item["id"], content="v2")
        self.now += CHECK_INTERVAL

        def interrupt(argv):
            if argv[0] == "read_concept" and len(self.cloud.calls) > 1 and self.cloud.calls[-2][0] == "update":
                raise CloudMemoryTimeout("timeout")
        self.cloud.intercept = interrupt
        self.assertTrue(self.sync.check_due())
        self.sync = self.restart()
        link, = self.sync.status(self.scope)["links"]
        self.assertEqual((link["state"], link["retries"], link["next_check"]), ("retry", 1, self.now + 60))
        self.assertFalse(self.sync.check_due())
        self.now += 60
        self.cloud.intercept = None
        self.assertTrue(self.sync.check_due())
        self.assertEqual(sum(c[0] == "update" for c in self.cloud.calls), 1)
        self.assertNotIn(("list_concepts",), self.cloud.calls)
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "synced")
        self.cloud.edit(content="unreviewed")
        self.now += CHECK_INTERVAL
        self.assertTrue(self.sync.check_due())
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "cloud_changed")
        self.assertEqual(self.local.get(latest["id"])["status"], "active")
        self.local.update(latest["id"], content="local-v3")
        self.now += CHECK_INTERVAL
        self.sync.check_due()
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "conflict")
        self.assertIn("unreviewed", next(iter(self.cloud.nodes.values())))

    def test_archive_restore_and_unlink_never_delete_cloud_or_auto_recreate(self):
        ref = self.pair("auto")
        self.local.archive(self.item["id"])
        self.now += CHECK_INTERVAL
        self.assertFalse(self.sync.check_due())
        self.assertFalse(self.sync.status(self.scope)["links"])
        p = self.sync.preview(self.scope, remote_ref=ref)
        self.assertEqual(p["state"], "archived")
        restored = self.sync.apply(self.scope, p["snapshot"], "pull", remote_ref=ref)
        self.assertEqual(restored["version"], 2)
        self.sync.unlink(self.scope, ref)
        self.assertFalse(self.sync.status(self.scope)["links"])
        self.assertEqual(len(self.cloud.nodes), 1)
        self.assertTrue(all(c[0] != "delete" for c in self.cloud.calls))

    def test_missing_remote_and_malformed_content_fail_closed(self):
        ref = self.pair("auto")
        name = self.scope.prefix + ref
        del self.cloud.nodes[name]
        self.now += CHECK_INTERVAL
        self.sync.check_due()
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "missing")
        self.assertFalse(self.cloud.nodes)
        doc = {"memory_key": "topic", "content": "valid", "title": "Title"}
        for bad in ("not-json", json.dumps({**doc, "guard_spec": {}}), json.dumps({**doc, "memory_key": "wrong"}),
                    json.dumps({**doc, "content": "x"*20001}), json.dumps(doc) + "\nforeign",
                    '{"content":"one","content":"two","memory_key":"topic","title":"Title"}'):
            self.cloud.nodes[name] = bad
            with self.assertRaises(CloudMemoryError):
                self.sync.preview(self.scope, memory_id=self.item["id"])
        self.assertEqual(self.local.get(self.item["id"]), self.item)

    def test_v18_migration_backup_restore_and_expired_lease(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE cloud_memory_links")
            db.execute("DROP TABLE cloud_memory_scopes")
            db.execute("PRAGMA user_version=18")
        self.tm.migrate()
        self.tm.migrate()
        self.pair()
        with self.local.connection(write=True) as db:
            db.execute("UPDATE cloud_memory_scopes SET lease='crashed',lease_until=?", (self.now + LEASE_SECONDS,))
        backup = self.path.parent / "backup.db"
        dest = self.path.parent / "restored.db"
        self.assertEqual(backup_database(self.path, backup)["schema_version"], 19)
        restore_database(backup, dest)
        self.assertNotIn(b"fixture-only-key", dest.read_bytes())
        sync = CloudSync(MemoryGateway(dest), self.cloud, clock=lambda: self.now)
        with self.assertRaises(MemoryConflict):
            sync.preview(self.scope, memory_id=self.item["id"])
        self.now += LEASE_SECONDS + 1
        self.assertEqual(sync.preview(self.scope, memory_id=self.item["id"])["state"], "equal")

    def test_api_startup_resumes_due_backup_and_shutdown_finishes_readback(self):
        self.pair("auto")
        self.local.update(self.item["id"], content="local after restart")
        updated = Event()
        self.cloud.calls.clear()
        self.cloud.intercept = lambda argv: updated.set() if argv[0] == "update" else None
        env = {"PA_PORT": "8000", "PA_DB_PATH": str(self.path), "PA_WIN_TRUSTED_DIRECT": "0"}
        with patch.dict(os.environ, env), patch.object(AISoulKeeper, "from_environment", return_value=self.cloud), \
                TestClient(create_app(), base_url="http://127.0.0.1:8000"):
            self.assertTrue(updated.wait(5))
        self.assertEqual([args[0] for args in self.cloud.calls], ["read_concept", "update", "read_concept"])
        self.assertEqual(self.sync.status(self.scope)["links"][0]["state"], "synced")
        self.assertIn("local after restart", next(iter(self.cloud.nodes.values())))

    def test_user_preference_can_be_restored_to_fresh_local_database_after_confirmation(self):
        self.scope = Scope("user")
        self.item = self.local.write(category="user", title="语言", content="中文", source="fixture")
        ref = self.pair()
        other = self.path.parent / "fresh.db"
        TaskManager(other).migrate()
        gateway = MemoryGateway(other)
        restored = CloudSync(gateway, self.cloud)
        restored.configure(self.scope, "manual", None)
        preview = restored.preview(self.scope, remote_ref=ref)
        self.assertEqual(preview["state"], "cloud_only")
        self.assertEqual(gateway.search(), [])
        restored.apply(self.scope, preview["snapshot"], "pull", remote_ref=ref)
        saved, = gateway.search()
        self.assertEqual((saved["project_id"], saved["category"], saved["content"]), (None, "user", "中文"))

    def test_api_authorization_and_apply(self):
        env = {"PA_PORT": "8000", "PA_SESSION_TOKEN": "operator", "PA_MCP_TOKEN": "agent",
               "PA_DB_PATH": str(self.path), "PA_WIN_TRUSTED_DIRECT": "0"}
        root = "/api/memory/cloud/"
        body = {"category": "project", "project_id": self.pid}
        with patch.dict(os.environ, env), patch.object(AISoulKeeper, "from_environment", return_value=self.cloud), \
                TestClient(create_app(), base_url="http://127.0.0.1:8000") as client:
            self.assertEqual(client.post(root+"catalog", json=body).status_code, 401)
            client.headers["Authorization"] = "Bearer agent"
            for route in ("status", "settings", "catalog", "preview", "apply", "unlink"):
                self.assertEqual(client.post(root+route, json=body).status_code, 403)
            client.headers["Authorization"] = "Bearer operator"
            self.assertEqual(client.post(root+"catalog", json=body).status_code, 403)
            self.assertEqual(client.post(root+"settings", json={**body, "mode": "manual", "revision": None}).status_code, 200)
            self.assertEqual(client.post(root+"settings", json={**body, "mode": "auto", "revision": None}).status_code, 409)
            self.assertEqual(client.post(root+"preview", json={**body, "command": "delete"}).status_code, 422)
            self.assertEqual(self.cloud.calls, [])
            target = {**body, "memory_id": self.item["id"]}
            preview = client.post(root+"preview", json=target).json()
            answer = client.post(root+"apply", json={**target, "snapshot": preview["snapshot"], "decision": "push"})
            self.assertEqual(answer.json()["version"], 1)
            self.assertEqual(client.post(root+"catalog", json=body).json()["refs"], [preview["remote_ref"]])
            self.assertNotIn("fixture-only-key", client.post(root+"status", json=body).text)
            self.assertEqual(client.post(root+"unlink", json={**body, "remote_ref": preview["remote_ref"]}).json()["links"], [])
