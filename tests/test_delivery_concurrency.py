from contextlib import closing
import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from threading import Event, Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter
from core.delivery_service import (
    claim_delivery,
    execute_delivery_git,
    finalize_delivery,
    renew_and_check_delivery,
    renew_delivery_claim,
)
from core.git_candidate import build_candidate, import_reviewed_candidate
from core.git_delivery import (
    check_delivery_digest,
    create_delivery_ref,
    delivery_paths,
    read_delivery_ref,
)
from core.git_snapshot import SourceFile, read_source_files
from core.memory_gateway import MemoryGateway
from core.orchestrator import RepoChangeParameters, build_plan
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import review_git_candidate
from scripts.backup_restore import backup_database, restore_database


def _init_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    (repo / "tests/test_calc.py").write_bytes(
        b"import unittest\nfrom src.calc import add\n"
        b"class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(1, 2), 3)\n"
    )
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "init"],
        check=True, capture_output=True,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()


def _prepare_approved_task(tm: TaskManager, proj: dict, repo: Path, base: str, key: str, *,
                           approve: bool = True, store_name: str = "cand.git", goal: str = "Fix add",
                           retest: bool = False):
    cfg = tm.get_project_config(proj["id"])
    plan = build_plan(
        proj["id"],
        RepoChangeParameters(
            project_id=proj["id"], template="repo_change",
            target_files=["src/calc.py"], require_failing_baseline=True,
        ),
        allowed_paths=cfg["allowed_paths"],
    )
    if retest:
        plan["workflow"] = {"retest_before_delivery": True}
    task, _ = tm.submit(proj["id"], key, f"Fix {key}", goal, plan=plan)
    r = tm.claim("worker", 30)
    tm.advance(r, 30, finished=True, result=simulate_role("research", None))
    coding = tm.claim("worker", 30)
    store = repo.parent / store_name
    candidate = build_candidate(
        repo, store, base, {"src/calc.py"},
        [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
    )
    tm.record_tested_candidate(
        coding, store=store, base_ref="refs/heads/main", base=base,
        candidate=candidate, target=f"refs/heads/pa/{task['id']}",
        executor="codex",
        baseline_log={"encoding": "base64", "data": ""},
        candidate_log={"encoding": "base64", "data": ""},
        baseline_exit=1, candidate_exit=0, require_failing_baseline=True,
    )
    review = tm.claim("worker", 30)
    if not approve:
        return task, candidate, coding, review
    approval_id = tm.finish_git_review(
        review, {"candidate_id": coding.id, "verdict": "pass", "checks": passing_checks(task), "reason": "Verified"},
        ttl=3600, review_executor="claude_code",
    )
    tm.decide_approval(task["id"], approval_id, "approve", "Ship it")
    return task, candidate, approval_id


class DeliveryConcurrencyTests(unittest.TestCase):
    def test_delivery_rechecks_imported_candidate_and_stops_on_failure_or_cancel(self):
        for scenario in ("failed", "cancel", "revoked"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                repo = root / "repo"
                base = _init_repo(repo)
                tm = TaskManager(root / "pa.sqlite3")
                tm.migrate()
                project = tm.register_project("fixture", repo)
                config = dict(base_ref="refs/heads/main", test_command=["python3", "-m", "unittest"])
                tm.set_project_config(project["id"], allowed_paths=["src/calc.py", "tests/test_calc.py"], **config)
                task, candidate, _ = _prepare_approved_task(tm, project, repo, base, scenario, retest=True)
                self.assertTrue(tm.deliver_next())

                def check(actual_repo, revision, paths, commands, *, cancel, **kwargs):
                    self.assertEqual(actual_repo, repo.resolve())
                    self.assertEqual(revision, candidate)
                    self.assertEqual(commands, [config["test_command"]])
                    self.assertIn(b"a + b", read_source_files(repo, revision, {"src/calc.py"})[0].data)
                    if scenario == "cancel":
                        tm.control(task["id"], "cancel")
                        self.assertTrue(cancel.wait(3))
                        raise InterruptedError("cancelled")
                    if scenario == "revoked":
                        tm.set_project_config(project["id"], allowed_paths=["src/calc.py"], **config)
                        return [{"exit": 0}]
                    raise ValueError("test_add failed")

                with patch("core.repo_execution.retest_candidate", side_effect=check) as runner:
                    self.assertTrue(tm.deliver_next(lease_seconds=1))
                    runner.assert_called_once()
                result = tm.get_task(task["id"])
                self.assertEqual(result["status"], "CANCELLED" if scenario == "cancel" else "BLOCKED")
                self.assertIsNone(read_delivery_ref(repo, "refs/heads/pa/" + task["id"]))
                if scenario == "failed":
                    self.assertIn("test_add failed", result["blocked_reason"])

    def test_two_concurrent_delivery_workers_claim_only_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            task, candidate, _ = _prepare_approved_task(tm, proj, repo, base, "race")
            # First call commits operation_id.
            self.assertTrue(tm.deliver_next())

            entered = Event()
            release = Event()
            create_calls = []

            def slow_create(*args):
                create_calls.append(args)
                entered.set()
                release.wait(timeout=5)
                return create_delivery_ref(*args)

            results: dict[str, bool] = {}

            def worker_a():
                results["a"] = tm.deliver_next()

            def worker_b():
                entered.wait(timeout=5)
                results["b"] = tm.deliver_next()
                release.set()

            with patch("core.task_manager.create_delivery_ref", side_effect=slow_create):
                ta = Thread(target=worker_a)
                tb = Thread(target=worker_b)
                ta.start()
                tb.start()
                ta.join(timeout=10)
                tb.join(timeout=10)

            self.assertEqual(len(create_calls), 1)
            self.assertEqual(results, {"a": True, "b": False})
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertEqual(tm.approval(task["id"])["receipt"], candidate)
            self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{task['id']}"), candidate)

    def test_restart_recovery_after_branch_created_before_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            now = [10.0]
            tm = TaskManager(root / "pa.sqlite3", clock=lambda: now[0])
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            task, candidate, _ = _prepare_approved_task(tm, proj, repo, base, "crash-rec")
            self.assertTrue(tm.deliver_next(lease_seconds=30.0))

            def crash_after_git(*args):
                create_delivery_ref(*args)
                raise SystemExit("process killed before receipt")

            with patch("core.task_manager.create_delivery_ref", side_effect=crash_after_git), \
                 self.assertRaises(SystemExit):
                tm.deliver_next(lease_seconds=30.0)

            # While the dead worker's lease is still live, another worker does not steal it.
            self.assertIsNone(tm.approval(task["id"])["receipt"])
            self.assertFalse(tm.deliver_next(lease_seconds=30.0))

            # After lease expires (or process restarts later), delivery recovers cleanly.
            now[0] = 50.0
            restarted = TaskManager(tm.database, clock=lambda: now[0])
            self.assertTrue(restarted.deliver_next(lease_seconds=30.0))
            self.assertEqual(restarted.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertEqual(restarted.approval(task["id"])["receipt"], candidate)
            self.assertIsNone(restarted.approval(task["id"])["delivery_claim_token"])
            self.assertIsNone(restarted.approval(task["id"])["delivery_lease_until"])

    def test_slow_delivery_does_not_block_concurrent_task_lease_renewal(self):
        for wal_mode in (False, True):
            with self.subTest(wal_mode=wal_mode), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                repo = root / "repo"
                base = _init_repo(repo)
                tm = TaskManager(root / "pa.sqlite3", wal_mode=wal_mode)
                tm.migrate()
                proj = tm.register_project("Calc", repo)
                tm.set_project_config(
                    proj["id"], base_ref="refs/heads/main",
                    test_command=["python3", "-B", "-m", "unittest"],
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                )
                task1, candidate, _ = _prepare_approved_task(tm, proj, repo, base, "slow-del")
                self.assertTrue(tm.deliver_next())

                # Second task running concurrently needs continuous lease renewal.
                task2, _ = tm.submit(proj["id"], "other-task", "Concurrent task", "Renew leases")
                attempt2 = tm.claim("other-worker", 5.0)
                self.assertIsNotNone(attempt2)
                self.assertEqual(attempt2.task_id, task2["id"])

                git_started = Event()
                allow_finish = Event()

                def slow_import(*args):
                    git_started.set()
                    allow_finish.wait(timeout=5)
                    return import_reviewed_candidate(*args)

                delivery_errors: list[BaseException] = []

                def run_delivery():
                    try:
                        with patch("core.task_manager.import_reviewed_candidate", side_effect=slow_import):
                            self.assertTrue(tm.deliver_next())
                    except BaseException as exc:
                        delivery_errors.append(exc)

                t = Thread(target=run_delivery)
                t.start()
                self.assertTrue(git_started.wait(timeout=5))

                # Renew task2's lease repeatedly and submit a third task while slow Git runs.
                renewals = 0
                for _ in range(8):
                    self.assertTrue(tm.advance(attempt2, 5.0))
                    renewals += 1
                    time.sleep(0.03)
                task3, _ = tm.submit(proj["id"], "third-task", "During delivery", "Submit works")
                self.assertEqual(task3["status"], "CREATED")

                allow_finish.set()
                t.join(timeout=10)
                self.assertEqual(delivery_errors, [])
                self.assertEqual(renewals, 8)
                self.assertEqual(tm.get_task(task1["id"])["status"], "SUCCEEDED")
                self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{task1['id']}"), candidate)

    def test_fenced_stale_delivery_worker_cannot_mutate_git_or_overwrite_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            now = [10.0]
            tm = TaskManager(root / "pa.sqlite3", clock=lambda: now[0])
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            task, candidate, _ = _prepare_approved_task(tm, proj, repo, base, "fenced")
            # Step 1: commit operation_id
            self.assertTrue(tm.deliver_next(lease_seconds=5.0))

            # Worker 1 claims step 2 at t=10 with 5s lease
            claim1 = claim_delivery(tm, lease_seconds=5.0)
            self.assertIsNotNone(claim1)

            # Lease expires at t=20; Worker 2 claims and finishes delivery cleanly
            now[0] = 20.0
            self.assertTrue(tm.deliver_next(lease_seconds=5.0))
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")

            # Stale Worker 1 attempts Git execution; renew fails -> fenced, create_ref not called!
            create_called = []
            outcome = execute_delivery_git(
                claim1,
                clock=tm.clock,
                renew=lambda: renew_delivery_claim(tm, claim1.approval["id"], claim1.claim_token, lease_seconds=5.0),
                read_ref=lambda r, ref: None if ref == claim1.approval["target"] else read_delivery_ref(r, ref),
                check_digest=check_delivery_digest,
                import_candidate=import_reviewed_candidate,
                create_ref=lambda *args: create_called.append(args) or candidate,
            )
            self.assertEqual(outcome.kind, "fenced")
            self.assertEqual(create_called, [])
            self.assertFalse(finalize_delivery(tm, claim1, outcome))
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")

    def test_slow_review_guard_delivery_paths_does_not_block_concurrent_lease_renewal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            mem = MemoryGateway(tm.database)
            mem.write(
                category="project",
                project_id=proj["id"],
                title="Require calc change verification",
                content="Changes to src/calc.py must pass candidate tests.",
                source="human_confirmed",
                credibility="confirmed_fact",
                trigger_events=["review"],
                path_patterns=["src/calc.py"],
                guard_spec={
                    "when_path_matches": ["src/calc.py"],
                    "require_failing_baseline": True,
                    "message": "Calc changes must reproduce a failing baseline",
                },
            )
            task1, _cand, coding, review = _prepare_approved_task(
                tm, proj, repo, base, "guard-lock", approve=False,
            )
            task2, _ = tm.submit(proj["id"], "renew-during-guard", "Renew", "Keep renewing")
            attempt2 = tm.claim("other-worker", 5.0)
            self.assertIsNotNone(attempt2)
            self.assertEqual(attempt2.task_id, task2["id"])

            paths_started = Event()
            allow_paths = Event()

            def slow_paths(*args):
                paths_started.set()
                allow_paths.wait(timeout=5)
                return delivery_paths(*args)

            approval_holder: list = []
            review_errors: list[BaseException] = []

            def run_review():
                try:
                    with patch("core.task_manager.delivery_paths", side_effect=slow_paths):
                        approval_holder.append(tm.finish_git_review(
                            review,
                            {"candidate_id": coding.id, "verdict": "pass", "checks": passing_checks(task1), "reason": "Verified"},
                            ttl=3600, review_executor="claude_code",
                        ))
                except BaseException as exc:
                    review_errors.append(exc)

            t = Thread(target=run_review)
            t.start()
            self.assertTrue(paths_started.wait(timeout=5))

            for _ in range(6):
                self.assertTrue(tm.advance(attempt2, 5.0))
                time.sleep(0.03)

            allow_paths.set()
            t.join(timeout=10)
            self.assertEqual(review_errors, [])
            self.assertEqual(len(approval_holder), 1)
            self.assertIsNotNone(approval_holder[0])
            self.assertEqual(tm.get_task(task1["id"])["status"], "WAITING_APPROVAL")

    def test_wal_mode_online_backup_restore_and_clean_rollback_to_delete(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "wal.sqlite3"
            repo = root / "repo"
            _init_repo(repo)

            tm = TaskManager(db, wal_mode=True)
            tm.migrate()
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 18)

            proj = tm.register_project("Calc", repo)
            task, _ = tm.submit(proj["id"], "wal-task", "WAL check", "Ensure RO and backup work")
            # Read-only URI connection works under WAL mode.
            self.assertEqual(tm.get_task(task["id"])["title"], "WAL check")

            bak = root / "backup.sqlite3"
            restored = root / "restored.sqlite3"
            bak_info = backup_database(db, bak)
            self.assertEqual(bak_info["schema_version"], 18)
            res_info = restore_database(bak, restored)
            self.assertEqual(res_info["schema_version"], 18)
            self.assertEqual(TaskManager(restored).get_task(task["id"])["title"], "WAL check")

            # Clean rollback from WAL to DELETE mode.
            tm_del = TaskManager(db, wal_mode=False)
            tm_del.migrate()
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            self.assertEqual(tm_del.get_task(task["id"])["title"], "WAL check")

    def test_cancel_before_create_ref_aborts_delivery_without_creating_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            task, _candidate, _ = _prepare_approved_task(tm, proj, repo, base, "cancel-before-ref")
            # Step 1: persist operation_id
            self.assertTrue(tm.deliver_next())

            create_called = []

            def cancel_during_import(*args):
                # Operator cancels after step-2 claim, while candidate pack is being imported (branch not yet created).
                tm.control(task["id"], "cancel")
                return import_reviewed_candidate(*args)

            with patch("core.task_manager.import_reviewed_candidate", side_effect=cancel_during_import), \
                 patch("core.task_manager.create_delivery_ref", side_effect=lambda *a: create_called.append(a)):
                self.assertTrue(tm.deliver_next())

            self.assertEqual(create_called, [])
            self.assertIsNone(read_delivery_ref(repo, f"refs/heads/pa/{task['id']}"))
            self.assertEqual(tm.get_task(task["id"])["status"], "CANCELLED")
            self.assertIsNone(tm.get_task(task["id"])["pending_action"])
            self.assertIsNone(tm.approval(task["id"])["receipt"])
            kinds = [e["kind"] for e in tm.events(task["id"], 0, 50)]
            self.assertIn("task.cancel_requested", kinds)
            self.assertIn("delivery.interrupted", kinds)
            self.assertNotIn("delivery.completed", kinds)

    def test_cancel_after_create_ref_records_superseded_control_action_and_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            task, candidate, _ = _prepare_approved_task(tm, proj, repo, base, "cancel-after-ref")
            self.assertTrue(tm.deliver_next())

            def cancel_right_after_create(*args):
                actual = create_delivery_ref(*args)
                # Cancel arrives after Git ref has already been created atomically.
                tm.control(task["id"], "cancel")
                return actual

            with patch("core.task_manager.create_delivery_ref", side_effect=cancel_right_after_create):
                self.assertTrue(tm.deliver_next())

            # Truthful state: branch exists, so receipt & SUCCEEDED win and audit trail records superseded cancel.
            self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{task['id']}"), candidate)
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertEqual(tm.approval(task["id"])["receipt"], candidate)
            completed = [e for e in tm.events(task["id"], 0, 50) if e["kind"] == "delivery.completed"]
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0]["payload"].get("superseded_pending_action"), "cancel")

    def test_review_runtime_renews_lease_during_slow_guard_git_check_and_honors_cancel(self):
        for scenario in ("complete", "cancel"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                repo = root / "repo"
                base = _init_repo(repo)
                tm = TaskManager(root / "pa.sqlite3")
                tm.migrate()
                proj = tm.register_project("Calc", repo)
                tm.set_project_config(
                    proj["id"], base_ref="refs/heads/main",
                    test_command=["python3", "-B", "-m", "unittest"],
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                )
                MemoryGateway(tm.database).write(
                    category="project",
                    project_id=proj["id"],
                    title="Require calc verification",
                    content="Changes to src/calc.py must pass candidate tests.",
                    source="human_confirmed",
                    credibility="confirmed_fact",
                    trigger_events=["review"],
                    path_patterns=["src/calc.py"],
                    guard_spec={
                        "when_path_matches": ["src/calc.py"],
                        "require_failing_baseline": True,
                        "message": "Calc changes require failing baseline",
                    },
                )
                task, _cand, coding, review_attempt = _prepare_approved_task(
                    tm, proj, repo, base, f"slow-rev-{scenario}", approve=False,
                )
                # Tighten the review lease to 0.35s so a 0.6s Git check would expire without renewal.
                with tm.connection(write=True) as db:
                    db.execute("UPDATE attempts SET lease_until=? WHERE id=?",
                               (tm.clock() + 0.35, review_attempt.id))
                artifact = tm.role_input(review_attempt)

                claude = AsyncMock()
                claude.engine_id = "claude_code"
                claude.readonly_tools = False
                claude.probe = AsyncMock(return_value={"uid": 1000, "version": "1", "protocol": "pa-claude-v1"})
                claude.review_candidate = AsyncMock(return_value=SimpleNamespace(
                    text=json.dumps({"candidate_id": coding.id, "verdict": "pass", "checks": passing_checks(task), "reason": "Verified"}),
                    usage={},
                ))
                router = AgentRouter([claude])

                def slow_paths(*args):
                    if scenario == "cancel":
                        time.sleep(0.15)
                        tm.control(task["id"], "cancel")
                        time.sleep(0.35)
                    else:
                        # Exceeds the 0.35s lease duration; succeeds ONLY if review_git_candidate keeps renewing.
                        time.sleep(0.6)
                    return delivery_paths(*args)

                with patch("core.task_manager.delivery_paths", side_effect=slow_paths):
                    asyncio.run(review_git_candidate(
                        tm, review_attempt, artifact, asyncio.Event(), 0.35,
                        model=None, grants={}, limit=6, router=router,
                    ))

                if scenario == "complete":
                    self.assertEqual(tm.get_task(task["id"])["status"], "WAITING_APPROVAL")
                    self.assertEqual(len(tm.summary(task["id"])["deliveries"]), 1)
                else:
                    self.assertEqual(tm.get_task(task["id"])["status"], "CANCELLED")
                    self.assertEqual(tm.summary(task["id"])["deliveries"], [])


if __name__ == "__main__":
    unittest.main()
