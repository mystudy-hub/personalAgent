"""Contract tests for grants/deltas plus opt-in real CLI/OS synthetic acceptance."""

from dataclasses import FrozenInstanceError, replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch
import zipfile
import io

from core.execution_grant import ExecutionGrant, ExecutionLease, FileChange, collect_file_changes, safe_project_path
from core.model_proxy import ControlledModelProxy
from core.git_candidate import build_candidate_changes
from core.git_snapshot import SourceFile, read_source_files
from core.tool_prototype import NativeToolPrototypeAdapter, source_bundle
from scripts.verify_tool_prototype import VISIBLE, make_fixture, verify


def grant(paths=("calc.py",), scopes=("*",), **kwargs):
    now = time.time()
    return ExecutionGrant("project", "attempt", 1, now, now + 180, tuple(paths), tuple(scopes), **kwargs)


class ExecutionGrantTests(unittest.TestCase):
    def test_immutable_roundtrip_and_clock(self):
        item = grant()
        self.assertEqual(ExecutionGrant.from_dict(item.to_dict()), item)
        with self.assertRaises(FrozenInstanceError):
            item.max_requests = 100
        with self.assertRaises(PermissionError):
            item.ensure_active(item.issued_at - 1)
        with self.assertRaises(PermissionError):
            item.ensure_active(item.expires_at)
        item.ensure_active(item.issued_at)

    def test_fail_closed_fields_and_budgets(self):
        original = grant().to_dict()
        for values in ({"policy_version": True}, {"max_requests": 0}, {"max_requests": 100},
                       {"max_files": True}, {"runtime": "windows"}, {"cli_family": "pi"},
                       {"expires_at": float("nan")}, {"write_scopes": ["*", "src/"]},
                       {"read_paths": ["a.py", "A.py"]}, {"extra": "permission"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                ExecutionGrant.from_dict(original | values)

    def test_paths_and_prefix_authority(self):
        self.assertEqual(safe_project_path("src/示例.py"), "src/示例.py")
        for path in ("../x", "/x", "a//b", "a/./b", ".git/config", "a/.Git/index", "C:/x",
                     "a\\b", "file:stream", "CON.txt", "x.", "x ", "a\nb", "*.py", "a" * 256):
            with self.subTest(path=path), self.assertRaises(ValueError):
                safe_project_path(path)
        item = grant(scopes=("src/", "calc.py"))
        self.assertTrue(item.permits_write("src/new.py"))
        self.assertTrue(item.permits_write("calc.py"))
        self.assertFalse(item.permits_write("src-other/new.py"))
        self.assertFalse(item.permits_write("tests/test.py"))

    def test_worker_lease_uses_monotonic_clock_and_parent_eof(self):
        authority = grant()
        clock = [10.0]
        active = [True]
        lease = ExecutionLease.from_parent(authority, 5, clock=lambda: clock[0], active_check=lambda: active[0])
        # Worker clock is unrelated to the host-issued UTC timestamp.
        lease.ensure_active()
        self.assertEqual(lease.project_id, authority.project_id)
        self.assertEqual(lease.read_paths, authority.read_paths)
        self.assertEqual(lease.remaining_seconds(), 5)
        active[0] = False
        with self.assertRaises(PermissionError):
            lease.ensure_active()
        active[0] = True
        clock[0] = 15
        with self.assertRaises(PermissionError):
            lease.ensure_active()
        with self.assertRaises(ValueError):
            ExecutionLease.from_parent(authority, 181)
        with self.assertRaises(ValueError):
            ExecutionLease.from_parent(authority, float("nan"))

    def test_model_proxy_monotonic_expiry(self):
        proxy = ControlledModelProxy("http://127.0.0.1:1", "synthetic-key")
        with patch("core.model_proxy.time.monotonic", return_value=10):
            item = proxy.issue_grant(project_id="project", attempt_id="attempt", allowed_models={"model"},
                                     max_requests=2, expires_after_seconds=1)
            self.assertEqual(proxy._authorize("Bearer " + item.token, "model")[0], 200)
        with patch("core.model_proxy.time.monotonic", return_value=11):
            self.assertEqual(proxy._authorize("Bearer " + item.token, "model")[0], 401)
            self.assertEqual(item.used_requests, 1)
        with self.assertRaises(ValueError):
            proxy.issue_grant(project_id="project", attempt_id="bad", allowed_models={"model"},
                              expires_after_seconds=True)

    def test_file_change_shape(self):
        for args in (("rename", "x"), ("delete", "x", "100644", b"x"),
                     ("create", "x", "120000", b"link"), ("update", "x", "100644", "not bytes")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                FileChange(*args)


class FileCollectionTests(unittest.TestCase):
    def test_create_update_delete_and_non_writable_rejection(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = [SourceFile("calc.py", "100644", b"old"), SourceFile("old.py", "100644", b"old")]
            (root / "calc.py").write_bytes(b"fixed")
            (root / "new.py").write_bytes(b"new")
            changes = collect_file_changes(root, inputs, grant(("calc.py", "old.py")))
            self.assertEqual([(x.operation, x.path) for x in changes],
                             [("update", "calc.py"), ("create", "new.py"), ("delete", "old.py")])
            with self.assertRaises(PermissionError):
                collect_file_changes(root, inputs, grant(("calc.py", "old.py"), ("calc.py",)))

    def test_size_budget_and_metadata_rejection(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = [SourceFile("calc.py", "100644", b"old")]
            (root / "calc.py").write_bytes(b"too large")
            with self.assertRaises(ValueError):
                collect_file_changes(root, inputs, grant(max_file_bytes=4))
            (root / "calc.py").write_bytes(b"old")
            (root / ".git").mkdir()
            with self.assertRaises(ValueError):
                collect_file_changes(root, inputs, grant())

    def test_hardlink_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            outside = root / "outside"
            outside.write_bytes(b"synthetic")
            os.link(outside, work / "calc.py")
            with self.assertRaises(ValueError):
                collect_file_changes(work, [SourceFile("calc.py", "100644", b"synthetic")], grant())

    def test_symlink_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            outside = root / "outside"
            outside.write_bytes(b"synthetic")
            try:
                os.symlink(outside, work / "calc.py")
            except OSError as error:
                self.skipTest(f"Host cannot create symlinks: {error}")
            with self.assertRaises(ValueError):
                collect_file_changes(work, [SourceFile("calc.py", "100644", b"synthetic")], grant())


class CandidateDeltaTests(unittest.TestCase):
    def test_bare_import_preserves_hidden_and_original_worktree(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base, git = make_fixture(repo)
            item = grant(VISIBLE)
            changes = [FileChange("update", "calc.py", "100644", b"fixed\n"),
                       FileChange("create", "helper.py", "100644", b"helper\n"),
                       FileChange("delete", "obsolete.py")]
            candidate = build_candidate_changes(repo, root / "candidate.git", base, item, changes)
            output = read_source_files(root / "candidate.git", candidate,
                                       {"calc.py", "helper.py", "hidden.txt", "test_calc.py"})
            by_path = {source.path: source for source in output}
            self.assertEqual(by_path["hidden.txt"].data, b"PA_HIDDEN_SOURCE_ONLY\n")
            self.assertEqual(by_path["calc.py"].data, b"fixed\n")
            self.assertEqual(git("status", "--porcelain"), b"")
            self.assertEqual(git("rev-parse", "HEAD").decode().strip(), base)

    def test_hidden_updates_deletes_and_case_overwrites_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base, _ = make_fixture(repo)
            for index, change in enumerate((FileChange("delete", "hidden.txt"),
                    FileChange("update", "hidden.txt", "100644", b"changed"),
                    FileChange("create", "HIDDEN.txt", "100644", b"overwrite"),
                    FileChange("create", "hidden.txt/child", "100644", b"overwrite"))):
                with self.subTest(change=change), self.assertRaises(PermissionError):
                    build_candidate_changes(repo, root / f"bad-{index}", base, grant(VISIBLE), [change])
                self.assertFalse((root / f"bad-{index}").exists())

    def test_mode_noop_and_expired_grant_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base, _ = make_fixture(repo)
            with self.assertRaises(PermissionError):
                build_candidate_changes(repo, root / "mode", base, grant(VISIBLE),
                                        [FileChange("update", "calc.py", "100755", b"x")])
            with self.assertRaises(ValueError):
                build_candidate_changes(repo, root / "noop", base, grant(VISIBLE),
                    [FileChange("update", "calc.py", "100644", (repo / "calc.py").read_bytes())])
            expired = replace(grant(VISIBLE), issued_at=time.time() - 2, expires_at=time.time() - 1)
            with self.assertRaises(PermissionError):
                build_candidate_changes(repo, root / "expired", base, expired, [FileChange("delete", "calc.py")])


class PrototypeTransportTests(unittest.TestCase):
    def test_bundle_is_current_source_and_not_deployment(self):
        with zipfile.ZipFile(io.BytesIO(source_bundle())) as archive:
            for name in ("execution_grant", "wsl_tool_prototype", "model_proxy", "wsl_supervisor"):
                self.assertEqual(archive.read(f"core/{name}.py"), (Path("core") / f"{name}.py").read_bytes())
            self.assertIn("__main__.py", archive.namelist())

    @unittest.skipUnless(os.name == "nt", "Windows host transport")
    def test_cancelled_and_narrow_scope_never_launch(self):
        cancel = Event()
        cancel.set()
        files = [SourceFile("calc.py", "100644", b"old")]
        with patch("core.tool_prototype.subprocess.Popen") as start:
            with self.assertRaises(InterruptedError):
                NativeToolPrototypeAdapter().run(grant(), files, cancel=cancel)
            with self.assertRaises(ValueError):
                NativeToolPrototypeAdapter().run(grant(scopes=("calc.py",)), files)
            start.assert_not_called()


@unittest.skipUnless(os.name == "nt" and os.environ.get("PA_RUN_NATIVE_TOOL_PROTOTYPE") == "1",
                     "Opt-in real WSL Codex; synthetic model only, requires pa-worker")
class RealNativePrototypeTests(unittest.TestCase):
    def test_real_cli_gate_and_candidate(self):
        result = verify()
        self.assertTrue(all(result["gates"].values()))
        self.assertEqual((result["baseline_exit"], result["candidate_exit"]), (1, 0))

    def test_real_cli_symlink_candidate_rejected(self):
        with TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            base, git = make_fixture(repo)
            item = grant(VISIBLE)
            report = NativeToolPrototypeAdapter().run(item, read_source_files(repo, base, set(VISIBLE)), mode="links")
            self.assertEqual(report["status"], "candidate_rejected")
            self.assertIn("private ordinary", report["rejection"])
            self.assertTrue(report["cleanup_confirmed"])
            self.assertEqual(git("status", "--porcelain"), b"")

    def test_real_cli_timeout_cleanup(self):
        self.assertTrue(verify(fault="timeout")["cleanup_confirmed"])

    def test_real_cli_cancel_cleanup(self):
        self.assertTrue(verify(fault="cancel")["cleanup_confirmed"])
