import asyncio
import json
from shutil import copytree
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tests.review_fixtures import passing_checks
from core.git_delivery import DeliveryConflict, create_delivery_ref, read_delivery_ref
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.csv_coding import CsvCandidate
from core.orchestrator import PlanParameters, build_plan
from core.task_manager import Conflict, TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_csv_coding, research_csv_project, review_git_candidate


class GitDeliveryTests(unittest.TestCase):
    def test_atomic_creation_and_readback(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)

            def git(*args):
                return subprocess.run(
                    ["git", "-C", temp, "-c", "user.name=Fixture",
                     "-c", "user.email=fixture@invalid", "-c", "commit.gpgsign=false",
                     *args], check=True, capture_output=True,
                ).stdout.strip().decode("ascii")

            git("init", "-b", "main")
            (repo / "csv_import.py").write_bytes(b"# baseline\n")
            git("add", "csv_import.py")
            git("commit", "--allow-empty", "-m", "baseline")
            base = git("rev-parse", "HEAD")
            candidate = git("commit-tree", "HEAD^{tree}", "-p", base, "-m", "candidate")
            target = "refs/heads/pa/approved"
            (repo / "untracked.txt").write_bytes(b"user content")
            index = (repo / ".git/index").read_bytes()
            self.assertIsNone(read_delivery_ref(repo, target))
            self.assertEqual(create_delivery_ref(repo, "refs/heads/main", base, target, candidate),
                             candidate)
            self.assertEqual(read_delivery_ref(repo, target), candidate)
            with self.assertRaises(DeliveryConflict):
                create_delivery_ref(repo, "refs/heads/main", base, target, candidate)
            self.assertEqual(git("rev-parse", "HEAD"), base)
            self.assertEqual(git("symbolic-ref", "HEAD"), "refs/heads/main")
            self.assertEqual((repo / ".git/index").read_bytes(), index)
            self.assertEqual((repo / "untracked.txt").read_bytes(), b"user content")
            manager = TaskManager(repo / "state.sqlite", clock=lambda: 10)
            manager.migrate()
            project = manager.register_project("fixture", repo)
            parameters = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                        source_file="csv_import.py", test="unittest")
            task, _ = manager.submit(project["id"], "recover", "fixture", "test recovery",
                                     plan=build_plan(project["id"], parameters))
            recover_ref = "refs/heads/pa/recover"
            store = repo / ".git" / "fixture-store"
            candidate = build_candidate(repo, store, base, {"csv_import.py"},
                                        [SourceFile("csv_import.py", "100644", b"# candidate\n")])
            research = manager.claim("worker", 5)
            manager.advance(research, 5, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 5)
            self.assertTrue(manager.reserve_coding_call(coding, "fixture", 1))
            self.assertFalse(manager.reserve_coding_call(coding, "fixture", 1))
            self.assertFalse(manager.reserve_coding_call(coding, "backup", 1))
            manager.advance(coding, 5, release=True)
            coding = manager.claim("worker", 5)
            self.assertFalse(manager.reserve_coding_call(coding, "fixture", 1))
            self.assertTrue(manager.reserve_coding_call(coding, "backup", 1))
            manager.record_tested_candidate(coding, store=store, base_ref="refs/heads/main", base=base,
                                            candidate=candidate, target=recover_ref, executor="fixture",
                                            baseline_log="fixture failure", candidate_log="fixture success",
                                            baseline_exit=1, candidate_exit=0, usage={"input_tokens": 17})
            review = manager.claim("worker", 5)
            self.assertFalse(manager.reserve_coding_call(coding, "fixture", 2))
            verdict = dict(candidate_id=coding.id, verdict="pass", checks=passing_checks(task), reason="fixture evidence accepted")
            with self.assertRaises(Conflict):
                manager.finish_git_review(coding, verdict, ttl=10)
            class FixtureReviewModel:
                endpoint = "http://127.0.0.1/fixture/responses"

                async def ask(self, instructions, message):
                    supplied = json.loads(message)
                    if set(supplied) != {"candidate_id", "command", "baseline_exit", "candidate_exit", "diff",
                                         "goal", "requirements", "write_files", "forbidden",
                                         "require_failing_baseline", "test_summary"}:
                        raise AssertionError("unexpected review data")
                    await asyncio.sleep(0.15)
                    return json.dumps(verdict)

            model = FixtureReviewModel()
            asyncio.run(review_git_candidate(manager, review, manager.role_input(review),
                                             asyncio.Event(), 5, model, {project["id"]: model.endpoint}, 6))
            approval_id = manager.approval(task["id"])["id"]
            self.assertEqual(manager.approval(task["id"])["evidence"]["coding_attempt"], coding.id)
            self.assertEqual(manager.approval(task["id"])["evidence"]["usage"], {"input_tokens": 17})
            manager.decide_approval(task["id"], approval_id, "approve", "")
            self.assertTrue(manager.deliver_next())
            def interrupted(*args):
                create_delivery_ref(*args)
                raise SystemExit("crash before receipt")
            with patch("core.task_manager.create_delivery_ref", interrupted), self.assertRaises(SystemExit):
                manager.deliver_next()
            restarted = TaskManager(manager.database, clock=lambda: 4000)
            self.assertIsNone(restarted.approval(task["id"])["receipt"])
            self.assertTrue(restarted.deliver_next())
            self.assertEqual(restarted.approval(task["id"])["receipt"], candidate)
            self.assertEqual(restarted.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertFalse(restarted.deliver_next())
            rejected, _ = manager.submit(project["id"], "reject", "fixture", "test rejection",
                                         plan=build_plan(project["id"], parameters))
            rejected_ref = "refs/heads/pa/rejected"
            research = manager.claim("worker", 5)
            manager.advance(research, 5, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 5)
            manager.record_tested_candidate(coding, store=store, base_ref="refs/heads/main", base=base,
                                            candidate=candidate, target=rejected_ref, executor="fixture",
                                            baseline_log="fixture failure", candidate_log="fixture success",
                                            baseline_exit=1, candidate_exit=0)
            review = manager.claim("worker", 5)
            rejection_id = manager.finish_git_review(review, verdict | {"candidate_id": coding.id}, ttl=10)
            manager.decide_approval(rejected["id"], rejection_id, "reject", "Declined in fixture")
            restarted = TaskManager(manager.database, clock=lambda: 11)
            self.assertEqual(restarted.get_task(rejected["id"])["status"], "CANCELLED")
            with self.assertRaises(Conflict):
                restarted.decide_approval(rejected["id"], rejection_id, "approve", "")
            self.assertFalse(restarted.deliver_next())
            self.assertIsNone(read_delivery_ref(repo, rejected_ref))
            wired, _ = manager.submit(project["id"], "wired", "fixture", "test Coding dispatch",
                                      plan=build_plan(project["id"], parameters))
            research = manager.claim("worker", 5)
            manager.advance(research, 5, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 5)
            adapter = AsyncMock()
            evidence = dict(baseline_log="fixture failure", candidate_log="fixture success",
                            baseline_exit=1, candidate_exit=0)
            with patch("core.worker_runtime.generate_csv_candidate",
                       return_value=CsvCandidate(candidate, {"input_tokens": 8}, b"", b"")) as generate, \
                 patch("core.worker_runtime.collect_csv_evidence", return_value=evidence):
                copytree(store, manager.database.parent / "candidates" / (coding.id + ".git"))
                asyncio.run(finish_csv_coding(
                    manager, coding, asyncio.Event(), 5,
                    (adapter, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
                generate.assert_awaited_once()
            adapter.probe.assert_awaited_once()
            next_review = manager.claim("worker", 5)
            self.assertEqual((next_review.task_id, next_review.node_id), (wired["id"], "review"))
            self.assertEqual(manager.role_input(next_review)["payload"]["usage"], {"input_tokens": 8})
            manager.control(wired["id"], "cancel")
            manager.advance(next_review, 5, release=True)
            git("commit", "--allow-empty", "-m", "advanced baseline")
            other = "refs/heads/pa/stale"
            with self.assertRaises(DeliveryConflict):
                create_delivery_ref(repo, "refs/heads/main", base, other, candidate)
            self.assertIsNone(read_delivery_ref(repo, other))
            stale, _ = manager.submit(project["id"], "stale", "fixture", "test stale baseline",
                                      plan=build_plan(project["id"], parameters))
            research = manager.claim("worker", 5)
            manager.advance(research, 5, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 5)
            with patch("core.worker_runtime.generate_csv_candidate") as generate:
                asyncio.run(finish_csv_coding(
                    manager, coding, asyncio.Event(), 5,
                    (None, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
                generate.assert_not_called()
            self.assertEqual(manager.get_task(stale["id"])["status"], "BLOCKED")

    def test_research_csv_project_uses_pinned_baseline_and_model_grant(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "-C", temp, "init", "-b", "main"], check=True, capture_output=True)
            (repo / "csv_import.py").write_bytes(b"def load(): return ['pinned']\n")
            subprocess.run(["git", "-C", temp, "add", "csv_import.py"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", temp, "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
                 "-c", "commit.gpgsign=false", "commit", "-m", "baseline"],
                check=True, capture_output=True,
            )
            base = subprocess.run(["git", "-C", temp, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            # Mutate working tree after pinning to ensure research reads the pinned commit.
            (repo / "csv_import.py").write_bytes(b"def load(): return ['dirty']\n")
            manager = TaskManager(repo / "research.sqlite")
            manager.migrate()
            project = manager.register_project("fixture", repo)
            parameters = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                        source_file="csv_import.py", test="unittest")
            config = (None, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]})

            class FixtureResearchModel:
                endpoint = "http://127.0.0.1/fixture/responses"

                async def ask(self, instructions, message):
                    supplied = json.loads(message)
                    assert supplied["source_file"] == "csv_import.py"
                    assert "pinned" in supplied["content"] and "dirty" not in supplied["content"]
                    return json.dumps({"kind": "findings", "source_file": "csv_import.py",
                                       "finding": "Empty CSV row produces extra record"})

            model = FixtureResearchModel()
            ungranted, _ = manager.submit(project["id"], "ungranted", "fixture", "research",
                                          plan=build_plan(project["id"], parameters))
            attempt = manager.claim("worker", 5)
            asyncio.run(research_csv_project(manager, attempt, asyncio.Event(), 5, model, {}, 6, config))
            self.assertEqual(manager.get_task(ungranted["id"])["status"], "BLOCKED")

            granted, _ = manager.submit(project["id"], "granted", "fixture", "research",
                                        plan=build_plan(project["id"], parameters))
            attempt = manager.claim("worker", 5)
            asyncio.run(research_csv_project(
                manager, attempt, asyncio.Event(), 5, model, {project["id"]: model.endpoint}, 6, config,
            ))
            summary = manager.summary(granted["id"])
            self.assertEqual((summary["status"], summary["checkpoint"], summary["model_calls"]), ("READY", 1, 1))
            self.assertEqual(summary["artifacts"][0]["node_id"], "research")
            self.assertEqual(summary["artifacts"][0]["payload"]["source_file"], "csv_import.py")

    def test_silent_coding_exceeds_lease_and_cancel_cleans_up(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "-C", temp, "init", "-b", "main"], check=True, capture_output=True)
            (repo / "csv_import.py").write_bytes(b"# baseline\n")
            subprocess.run(["git", "-C", temp, "add", "csv_import.py"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", temp, "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
                 "-c", "commit.gpgsign=false", "commit", "-m", "baseline"],
                check=True, capture_output=True,
            )
            base = subprocess.run(["git", "-C", temp, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            store = repo / ".git" / "silent-store"
            candidate = build_candidate(repo, store, base, {"csv_import.py"},
                                        [SourceFile("csv_import.py", "100644", b"# fixed\n")])
            manager = TaskManager(repo / "silent.sqlite")
            manager.migrate()
            project = manager.register_project("fixture", repo)
            parameters = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                        source_file="csv_import.py", test="unittest")
            evidence = dict(baseline_log="fixture failure", candidate_log="fixture success",
                            baseline_exit=1, candidate_exit=0)

            # 1. Silent run exceeds lease (0.6s > 0.25s lease): runtime renews via monotonic clock.
            silent_task, _ = manager.submit(project["id"], "silent-ok", "fixture", "silent run",
                                            plan=build_plan(project["id"], parameters))
            r = manager.claim("worker", 0.25)
            manager.advance(r, 0.25, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 0.25)
            adapter = AsyncMock()
            adapter.engine_id = "codex"
            reclaim_probe = []

            async def slow_silent_generate(_adapter, _repo, target_store, _base):
                await asyncio.sleep(0.35)
                reclaim_probe.append(manager.claim("intruder", 0.25))
                await asyncio.sleep(0.25)
                copytree(store, target_store)
                return CsvCandidate(candidate, {"input_tokens": 5}, b"", b"")

            with patch("core.worker_runtime.generate_csv_candidate", side_effect=slow_silent_generate), \
                 patch("core.worker_runtime.collect_csv_evidence", return_value=evidence):
                asyncio.run(finish_csv_coding(
                    manager, coding, asyncio.Event(), 0.25,
                    (adapter, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
            self.assertEqual(reclaim_probe, [None])
            self.assertEqual(manager.get_task(silent_task["id"])["checkpoint"], 2)
            manager.control(silent_task["id"], "cancel")

            # 2. Cancel during silence > lease: runtime cancels and waits for cleanup before releasing.
            cancel_task, _ = manager.submit(project["id"], "silent-cancel", "fixture", "silent cancel",
                                            plan=build_plan(project["id"], parameters))
            r = manager.claim("worker", 0.25)
            manager.advance(r, 0.25, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 0.25)
            cleaned_up = []

            async def silent_until_cancelled(_adapter, _repo, _store, _base):
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    await asyncio.sleep(0.15)
                    cleaned_up.append(True)
                    raise

            async def run_and_cancel():
                worker_coro = asyncio.create_task(finish_csv_coding(
                    manager, coding, asyncio.Event(), 0.25,
                    (adapter, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
                await asyncio.sleep(0.35)
                manager.control(cancel_task["id"], "cancel")
                await worker_coro

            with patch("core.worker_runtime.generate_csv_candidate", side_effect=silent_until_cancelled):
                asyncio.run(run_and_cancel())
            self.assertEqual(cleaned_up, [True])
            self.assertEqual(manager.get_task(cancel_task["id"])["status"], "CANCELLED")
