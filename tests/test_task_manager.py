import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from core.db_migrations import SCHEMA
from core.task_manager import Conflict, TaskManager
from core.orchestrator import PlanParameters, build_plan
from core.worker_protocol import CodingResult, ReviewResult, candidate_digest, simulate_role


class TaskManagerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.now = 100.0
        self.manager = TaskManager(self.path / "pa.sqlite3", clock=lambda: self.now)

    def new_task(self):
        self.manager.migrate()
        project = self.manager.register_project("Fixture", self.path)
        task, _ = self.manager.submit(project["id"], "draft-1", "CSV", "Skip empty lines")
        return task["id"]

    def test_expired_coding_reservation_requires_cleanup_before_reclaim(self):
        self.manager.migrate()
        project = self.manager.register_project("Fixture", self.path)
        parameters = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                    source_file="csv_import.py", test="unittest")
        task, _ = self.manager.submit(project["id"], "expiry", "CSV", "Repair",
                                      plan=build_plan(project["id"], parameters))
        research = self.manager.claim("worker", 5)
        self.manager.advance(research, 5, finished=True, result=simulate_role("research", None))
        coding = self.manager.claim("worker", 5)
        self.assertTrue(self.manager.reserve_coding_call(coding, "codex", 3))
        self.now += 6
        self.assertIsNone(self.manager.claim("replacement", 5))
        self.assertEqual(self.manager.get_task(task["id"])["status"], "BLOCKED")

    def test_expired_cli_review_lease_cannot_trigger_a_second_reviewer(self):
        self.manager.migrate()
        pid = self.manager.register_project("Fixture", self.path)["id"]
        parameters = PlanParameters(project_id=pid, template="csv_blank_line", source_file="csv_import.py", test="unittest")
        task, _ = self.manager.submit(pid, "review-expiry", "CSV", "Repair", plan=build_plan(pid, parameters))
        for role in ("research", "coding"):
            attempt = self.manager.claim("worker", 5)
            result = simulate_role(role, self.manager.role_input(attempt))
            self.manager.advance(attempt, 5, finished=True, result=result)
        review = self.manager.claim("worker", 5)
        call_id = self.manager.reserve_review_call(review, 6, cli_engine="reviewer")
        self.assertTrue(call_id)
        self.now += 6
        self.assertIsNone(self.manager.claim("replacement", 5))
        self.manager.record_call_usage(review, call_id, {"input_tokens": 100})
        report = self.manager.summary(task["id"])
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("cleanup unconfirmed", report["blocked_reason"])
        self.assertIsNone(report["usage"]["input_tokens"])
        self.assertEqual(report["model_calls"], 0)

    def test_unconfirmed_cleanup_blocks_pending_cancellation(self):
        task_id = self.new_task()
        attempt = self.manager.claim("worker", 5)
        self.manager.control(task_id, "cancel")
        self.manager.block_attempt(attempt, "WSL cleanup unconfirmed", cleanup_unconfirmed=True)
        task = self.manager.get_task(task_id)
        self.assertEqual(task["status"], "BLOCKED")
        self.assertEqual(task["blocked_reason"], "WSL cleanup unconfirmed")

    def test_concurrent_submission_and_restart_keep_one_task_and_event(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            path = Path(directory)
            manager = TaskManager(path / "pa.sqlite3")
            manager.migrate()
            project = manager.register_project("Fixture", path)

            def submit(_):
                return manager.submit(project["id"], "draft-1", "Repair CSV", "Skip blank lines")

            with ThreadPoolExecutor(max_workers=6) as pool:
                submissions = list(pool.map(submit, range(12)))
            task_id = submissions[0][0]["id"]
            self.assertEqual({task["id"] for task, _ in submissions}, {task_id})
            self.assertEqual(sum(created for _, created in submissions), 1)
            with self.assertRaises(Conflict):
                manager.submit(project["id"], "draft-1", "Different request", "Skip blank lines")

            restarted = TaskManager(manager.database)
            restarted.migrate()
            self.assertEqual(restarted.get_task(task_id)["status"], "CREATED")
            events = restarted.events(task_id, 0, 100)
            self.assertEqual([event["kind"] for event in events], ["task.created"])
            self.assertEqual(restarted.events(task_id, events[0]["sequence"], 100), [])

    def test_atomic_claim_pause_and_resume_without_repeating_checkpoint(self):
        task_id = self.new_task()
        with ThreadPoolExecutor(max_workers=6) as pool:
            claimed = list(pool.map(lambda n: self.manager.claim(f"worker-{n}", 5), range(12)))
        attempts = [attempt for attempt in claimed if attempt is not None]
        self.assertEqual(len(attempts), 1)
        attempt = attempts[0]
        self.assertEqual(self.manager.control(task_id, "pause")["pending_action"], "pause")
        self.assertFalse(self.manager.advance(attempt, 5, finished=True))
        self.assertIsNone(self.manager.claim("waiting", 5))
        paused = self.manager.get_task(task_id)
        self.assertEqual((paused["status"], paused["checkpoint"]), ("PAUSED", 1))
        restarted = TaskManager(self.manager.database, clock=lambda: self.now)
        restarted.migrate()
        self.assertIsNone(restarted.claim("waiting", 5))
        self.assertEqual(restarted.control(task_id, "resume")["status"], "READY")
        resumed = restarted.claim("resumed", 5)
        self.assertNotEqual(resumed.id, attempt.id)
        self.assertFalse(restarted.advance(attempt, 5, finished=True))
        restarted.advance(resumed, 5, finished=True)
        final = restarted.control(task_id, "cancel")
        self.assertEqual((final["status"], final["checkpoint"]), ("SUCCEEDED", 2))
        events = restarted.events(task_id, 0, 100)
        self.assertEqual([event["payload"]["version"] for event in events], list(range(1, len(events) + 1)))

    def test_expired_attempt_is_fenced_and_accepted_cancellation_wins(self):
        task_id = self.new_task()
        original = self.manager.claim("crashed", 5)
        self.now += 4
        self.assertIsNone(self.manager.claim("restart", 5))
        self.now += 1
        self.assertFalse(self.manager.advance(original, 5, finished=True))
        restarted = TaskManager(self.manager.database, clock=lambda: self.now)
        restarted.migrate()
        replacement = restarted.claim("restart", 5)
        self.assertNotEqual(replacement.id, original.id)
        self.assertEqual(restarted.get_task(task_id)["checkpoint"], 0)
        restarted.control(task_id, "cancel")
        restarted.advance(replacement, 5, finished=True)
        task = restarted.get_task(task_id)
        self.assertEqual((task["status"], task["checkpoint"]), ("CANCELLED", 0))
        self.assertIsNone(restarted.claim("later", 5))
        self.assertIn("attempt.expired", [event["kind"] for event in restarted.events(task_id, 0, 100)])

    def test_v1_migration_preserves_task_and_creation_event(self):
        with closing(sqlite3.connect(self.manager.database)) as db, db:
            for statement in SCHEMA:
                db.execute(statement)
            db.execute("PRAGMA user_version = 1")
            db.execute("INSERT INTO projects VALUES ('project', 'Example', 'local', 'local')")
            db.execute("INSERT INTO tasks VALUES ('old', 'project', 'draft', 'CSV', 'Repair', 'CREATED', 1)")
            db.execute("INSERT INTO events (task_id, kind, payload) VALUES ('old', 'task.created', '{}')")
        self.manager.migrate()
        task = self.manager.get_task("old")
        self.assertEqual((task["status"], task["checkpoint"], task["version"]), ("CREATED", 0, 1))
        self.assertEqual(self.manager.events("old", 0, 100)[0]["kind"], "task.created")

    def test_review_returns_incomplete_evidence_and_blocks_at_round_limit(self):
        self.manager.migrate()
        project = self.manager.register_project("Fixture", self.path)
        parameters = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                    source_file="csv_import.py", test="unittest")
        task, _ = self.manager.submit(project["id"], "review", "CSV", "Repair",
                                      plan=build_plan(project["id"], parameters))
        research = self.manager.claim("worker", 5)
        self.manager.advance(research, 5, finished=True, result=simulate_role("research", None))
        for round_number in (1, 2):
            coding = self.manager.claim("worker", 5)
            change = f"candidate {round_number}"
            result = CodingResult(source_file="csv_import.py", change=change,
                                  digest=candidate_digest(change))
            self.manager.advance(coding, 5, finished=True, result=result)
            review = self.manager.claim("worker", 5)
            self.manager.advance(review, 5, finished=True, result=ReviewResult(
                candidate_id=coding.id, verdict="pass", reason="Reviewer overlooked missing evidence",
            ))
            self.assertEqual(self.manager.get_task(task["id"])["checkpoint"], round_number)
        summary = self.manager.summary(task["id"])
        self.assertEqual((summary["status"], summary["review_round"]), ("BLOCKED", 2))
        self.assertIn("missing runtime test evidence", summary["blocked_reason"])
        _, coding_node, review_node = summary["nodes"]
        self.assertEqual((coding_node["status"], coding_node["artifact_attempt_id"]), ("SUCCEEDED", coding.id))
        self.assertEqual(review_node["status"], "BLOCKED")
        reviews = [artifact for artifact in summary["artifacts"] if artifact["node_id"] == "review"]
        self.assertEqual([review["payload"]["verdict"] for review in reviews], ["revise", "revise"])
        self.assertEqual(len({review["payload"]["candidate_id"] for review in reviews}), 2)
        self.assertIsNone(self.manager.claim("worker", 5))

    def test_review_binds_coding_through_readonly_dependency(self):
        self.manager.migrate()
        project = self.manager.register_project("Fixture", self.path)
        plan = {"nodes": [
            {"id": "change", "role": "Coding", "depends_on": []},
            {"id": "inspect", "role": "Research", "depends_on": ["change"]},
            {"id": "assess", "role": "Review", "depends_on": ["inspect"]},
        ]}
        task, _ = self.manager.submit(project["id"], "transitive", "CSV", "Repair", plan=plan)
        coding = self.manager.claim("worker", 5)
        self.manager.advance(coding, 5, finished=True, result=CodingResult(
            source_file="csv_import.py", change="fixture", digest=candidate_digest("fixture"),
        ))
        inspection = self.manager.claim("worker", 5)
        self.manager.advance(inspection, 5, finished=True, result=simulate_role("research", None))
        review = self.manager.claim("worker", 5)
        node = self.manager.summary(task["id"])["nodes"][-1]
        self.assertEqual(node["input_attempts"], {"inspect": inspection.id, "change": coding.id})
        self.assertEqual(self.manager.role_input(review)["attempt_id"], coding.id)
        self.manager.advance(review, 5, finished=True, result=ReviewResult(
            candidate_id=coding.id, verdict="revise", reason="Needs revision",
        ))
        self.assertEqual(self.manager.get_task(task["id"])["checkpoint"], 0)

    def test_parallel_research_fences_expired_attempt_and_waits_for_dependencies(self):
        self.manager.migrate()
        project = self.manager.register_project("Fixture", self.path)
        plan = {"template": "multi_step", "nodes": [
            {"id": "left", "role": "Research", "depends_on": []},
            {"id": "right", "role": "Research", "depends_on": []},
            {"id": "join", "role": "Research", "depends_on": ["left", "right"]},
        ]}
        task, _ = self.manager.submit(project["id"], "parallel", "Inspect", "Compare", plan=plan)
        with ThreadPoolExecutor(max_workers=3) as pool:
            leases = list(pool.map(lambda worker: self.manager.claim(worker, 5), ["a", "b", "c"]))
        attempts = {attempt.node_id: attempt for attempt in leases if attempt}
        self.assertEqual(set(attempts), {"left", "right"})
        self.assertIsNone(self.manager.claim("join-too-early", 5))
        result = simulate_role("research", None)
        self.manager.advance(attempts["right"], 5, finished=True, result=result)
        self.assertIsNone(self.manager.claim("join-still-early", 5))
        self.now += 6
        restarted = TaskManager(self.manager.database, clock=lambda: self.now)
        restarted.migrate()
        replay = restarted.claim("replacement", 5)
        self.assertEqual(replay.node_id, "left")
        self.assertNotEqual(replay.id, attempts["left"].id)
        self.assertFalse(restarted.advance(attempts["left"], 5, finished=True, result=result))
        restarted.advance(replay, 5, finished=True, result=result)
        join = restarted.claim("join", 5)
        inputs = restarted.role_input(join)["upstream"]
        self.assertEqual({key: item["attempt_id"] for key, item in inputs.items()},
                         {"left": replay.id, "right": attempts["right"].id})
        restarted.advance(join, 5, finished=True, result=result)
        self.assertEqual(restarted.get_task(task["id"])["status"], "SUCCEEDED")

        cancelled, _ = restarted.submit(project["id"], "cancel", "Inspect", "Compare", plan=plan)
        left, right = [restarted.claim(worker, 5) for worker in ("a", "b")]
        restarted.control(cancelled["id"], "cancel")
        restarted.advance(left, 5, finished=True, result=result)
        self.assertEqual(restarted.get_task(cancelled["id"])["status"], "RUNNING")
        restarted.advance(right, 5, release=True)
        summary = restarted.summary(cancelled["id"])
        self.assertEqual(summary["status"], "CANCELLED")
        self.assertEqual([node["status"] for node in summary["nodes"]], ["CANCELLED"] * 3)
        self.assertEqual(summary["artifacts"], [])

        failed, _ = restarted.submit(project["id"], "partial", "Inspect", "Compare", plan=plan)
        left, right = [restarted.claim(worker, 5) for worker in ("a", "b")]
        restarted.advance(left, 5, finished=True, result={})
        self.assertIsNone(restarted.claim("join-blocked", 5))
        restarted.advance(right, 5, finished=True, result=result)
        summary = restarted.summary(failed["id"])
        self.assertEqual(summary["status"], "BLOCKED")
        self.assertEqual([node["status"] for node in summary["nodes"]], ["BLOCKED", "SUCCEEDED", "PENDING"])


if __name__ == "__main__":
    unittest.main()
