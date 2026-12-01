import asyncio
from pathlib import Path
from shutil import copyfile, copytree
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import CustomPlanInput, PlanNodeInput, generate_editable_plan, validate_and_order_plan
from core.task_manager import Conflict, TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_repo_coding


def _init_sample_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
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


class V12MultiStepPlanTests(unittest.TestCase):
    def test_generate_edit_and_reject_invalid_dags(self):
        allowed = ["src/calc.py", "tests/test_calc.py"]
        generated = generate_editable_plan(
            "proj-1",
            "Add multiply function to src/calc.py and keep unittest passing",
            allowed_paths=allowed,
        )
        self.assertEqual(generated["template"], "multi_step")
        self.assertEqual(
            generated["execution_order"],
            ["research_scope", "research_tests", "coding_impl", "review_verify"],
        )

        # Cycle detection
        with self.assertRaisesRegex(ValueError, "cycle"):
            validate_and_order_plan(
                "proj-1",
                CustomPlanInput(
                    project_id="proj-1",
                    target_files=["src/calc.py"],
                    nodes=[
                        PlanNodeInput(id="step_a", role="Research", depends_on=["step_b"], input="x", artifact="a", acceptance="a"),
                        PlanNodeInput(id="step_b", role="Research", depends_on=["step_a"], input="x", artifact="b", acceptance="b"),
                    ],
                ),
                allowed_paths=allowed,
            )

        # Coding node without downstream Review coverage must be rejected
        with self.assertRaisesRegex(ValueError, "Review coverage"):
            validate_and_order_plan(
                "proj-1",
                CustomPlanInput(
                    project_id="proj-1",
                    target_files=["src/calc.py"],
                    nodes=[
                        PlanNodeInput(id="research_1", role="Research", depends_on=[], input="src/calc.py", artifact="f", acceptance="ok"),
                        PlanNodeInput(id="coding_1", role="Coding", depends_on=["research_1"], input="f", artifact="c", acceptance="ok"),
                    ],
                ),
                allowed_paths=allowed,
            )

        # Target file outside allowed_paths must be rejected
        with self.assertRaisesRegex(ValueError, "allowed_paths"):
            validate_and_order_plan(
                "proj-1",
                CustomPlanInput(
                    project_id="proj-1",
                    target_files=["README.md"],
                    nodes=[
                        PlanNodeInput(id="coding_1", role="Coding", depends_on=[], input="README.md", artifact="c", acceptance="ok"),
                        PlanNodeInput(id="review_1", role="Review", depends_on=["coding_1"], input="c", artifact="r", acceptance="ok"),
                    ],
                ),
                allowed_paths=allowed,
            )

    def test_topological_dependency_execution_and_precise_review_return(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "calc-repo"
            base = _init_sample_repo(repo)

            tm = TaskManager(root / "v12.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            cfg = tm.set_project_config(
                proj["id"],
                base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest", "-v"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )

            # Submit nodes deliberately out of topological order to verify Kahn sorting
            edited = CustomPlanInput(
                project_id=proj["id"],
                target_files=["src/calc.py"],
                require_failing_baseline=False,
                nodes=[
                    PlanNodeInput(
                        id="review_final", role="Review", depends_on=["coding_impl"],
                        input="candidate", artifact="review", acceptance="Verify diff and tests",
                    ),
                    PlanNodeInput(
                        id="coding_impl", role="Coding", depends_on=["research_scope", "research_tests"],
                        input="research_scope, research_tests", artifact="candidate",
                        acceptance="Add mul(a, b) in src/calc.py", target_files=["src/calc.py"],
                    ),
                    PlanNodeInput(
                        id="research_tests", role="Research", depends_on=["research_scope"],
                        input="tests/test_calc.py", artifact="test_findings", acceptance="Check tests",
                    ),
                    PlanNodeInput(
                        id="research_scope", role="Research", depends_on=[],
                        input="src/calc.py", artifact="scope_findings", acceptance="Check calc.py",
                    ),
                ],
            )
            plan = validate_and_order_plan(proj["id"], edited, allowed_paths=cfg["allowed_paths"])
            self.assertEqual(
                plan["execution_order"],
                ["research_scope", "research_tests", "coding_impl", "review_final"],
            )

            task, _ = tm.submit(proj["id"], "v12-dag-1", "Multi-step multiply", "Add mul(a, b)", plan=plan)

            # Step 1: research_scope
            a1 = tm.claim("w", 5)
            self.assertEqual((a1.node_id, a1.role), ("research_scope", "research"))
            tm.advance(a1, 5, finished=True, result=simulate_role("research", None).model_dump())

            # Step 2: research_tests (depends on research_scope)
            a2 = tm.claim("w", 5)
            self.assertEqual((a2.node_id, a2.role), ("research_tests", "research"))
            self.assertEqual(tm.role_input(a2)["node_id"], "research_scope")
            with tm.connection(write=True) as db:
                db.execute("DROP TABLE task_nodes")
                db.execute("PRAGMA user_version = 10")
            tm = TaskManager(tm.database)
            tm.migrate()
            first, second, *_ = tm.summary(task["id"])["nodes"]
            self.assertEqual((first["status"], first["artifact_attempt_id"]), ("SUCCEEDED", a1.id))
            self.assertEqual((second["status"], second["attempt_id"]), ("RUNNING", a2.id))
            self.assertEqual(second["input_attempts"], {"research_scope": a1.id})
            self.assertEqual(tm.role_input(a2)["attempt_id"], a1.id)
            self.assertIsNone(tm.claim("replacement", 5))
            tm.advance(a2, 5, finished=True, result=simulate_role("research", None).model_dump())

            # Step 3: coding_impl (depends on both research_scope and research_tests)
            a3 = tm.claim("w", 5)
            self.assertEqual((a3.node_id, a3.role), ("coding_impl", "coding"))
            coding_in = tm.role_input(a3)
            self.assertEqual(set(coding_in["upstream"].keys()), {"research_scope", "research_tests"})

            store = root / "calc-store.git"
            candidate = build_candidate(
                repo, store, base, {"src/calc.py"},
                [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n")],
            )
            adapter = AsyncMock()
            adapter.engine_id = "codex"
            evidence = dict(
                command="python3 -B -m unittest -v",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                baseline_exit=0,
                candidate_exit=0,
                require_failing_baseline=False,
            )

            async def fake_generate(**kwargs):
                copytree(store, kwargs["store"])
                return CsvCandidate(candidate, {"input_tokens": 18}, b"", b"")

            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=evidence):
                asyncio.run(finish_repo_coding(
                    tm, a3, asyncio.Event(), 5, (adapter, "fixture", "fixture", {}),
                ))

            # Step 4: review_final -> first returns "revise", must jump back to checkpoint=2 (coding_impl)
            a4 = tm.claim("w", 5)
            self.assertEqual((a4.node_id, a4.role), ("review_final", "review"))
            self.assertEqual(tm.role_input(a4)["attempt_id"], a3.id)
            aid_none = tm.finish_git_review(
                a4, {"candidate_id": a3.id, "verdict": "revise", "reason": "Need docstring"},
                ttl=3600, review_executor="claude_code",
            )
            self.assertIsNone(aid_none)
            after_return = tm.get_task(task["id"])
            self.assertEqual((after_return["status"], after_return["checkpoint"]), ("READY", 2))
            self.assertEqual([node["status"] for node in tm.summary(task["id"])["nodes"]][-2:],
                             ["READY", "PENDING"])

            # Re-run coding_impl and review_final -> pass -> approve -> deliver
            a5 = tm.claim("w", 5)
            self.assertEqual((a5.node_id, a5.role), ("coding_impl", "coding"))
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=evidence):
                asyncio.run(finish_repo_coding(
                    tm, a5, asyncio.Event(), 5, (adapter, "fixture", "fixture", {}),
                ))
            a6 = tm.claim("w", 5)
            self.assertEqual((a6.node_id, a6.role), ("review_final", "review"))
            self.assertEqual(tm.summary(task["id"])["nodes"][-1]["input_attempts"], {"coding_impl": a5.id})
            newer = "fixture-unbound-candidate"
            with tm.connection(write=True) as db:
                db.execute("""INSERT INTO attempts(id, task_id, worker, checkpoint, lease_until, started_at, outcome)
                              VALUES (?, ?, 'fixture', 2, 0, 0, 'completed')""", (newer, task["id"]))
                db.execute("""INSERT INTO artifacts SELECT ?, task_id, node_id, payload
                              FROM artifacts WHERE attempt_id=?""", (newer, a5.id))
            self.assertEqual(tm.role_input(a6)["attempt_id"], a5.id)
            with self.assertRaises(Conflict):
                tm.finish_git_review(a6, {"candidate_id": a3.id, "verdict": "pass", "reason": "Old candidate"},
                                     ttl=3600)
            with self.assertRaises(Conflict):
                tm.finish_git_review(a6, {"candidate_id": newer, "verdict": "pass", "reason": "Unbound candidate"},
                                     ttl=3600)
            with tm.connection(write=True) as db:
                db.execute("DELETE FROM artifacts WHERE attempt_id=?", (newer,))
                db.execute("DELETE FROM attempts WHERE id=?", (newer,))
            aid = tm.finish_git_review(
                a6, {"candidate_id": a5.id, "verdict": "pass", "reason": "Looks good"},
                ttl=3600, review_executor="claude_code",
            )
            self.assertIsNotNone(aid)
            returned = TaskManager(root / "return-at-limit.sqlite3")
            copyfile(tm.database, returned.database)
            stopped = returned.decide_approval(task["id"], aid, "return", "Review limit fixture")
            self.assertEqual(stopped["status"], "BLOCKED")
            coding_node, review_node = returned.summary(task["id"])["nodes"][-2:]
            self.assertEqual((coding_node["status"], coding_node["artifact_attempt_id"]), ("SUCCEEDED", a5.id))
            self.assertEqual(review_node["status"], "BLOCKED")
            tm.decide_approval(task["id"], aid, "approve", "Approved")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{task['id']}"), candidate)

            summary = tm.summary(task["id"])
            self.assertEqual(summary["plan"]["execution_order"], ["research_scope", "research_tests", "coding_impl", "review_final"])
            self.assertEqual(summary["review_round"], 1)
            self.assertEqual(summary["deliveries"][0]["receipt"], candidate)
            self.assertTrue({a3.id, a4.id} <= {artifact["attempt_id"] for artifact in summary["artifacts"]})

    def test_readonly_multistep_plan_succeeds_without_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "ro-repo"
            _init_sample_repo(repo)
            tm = TaskManager(root / "ro.sqlite3")
            tm.migrate()
            proj = tm.register_project("ReadOnly", repo)
            plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="scan_code", role="Research", depends_on=[], input="src/calc.py", artifact="f1", acceptance="Scan code"),
                        PlanNodeInput(id="scan_tests", role="Research", depends_on=["scan_code"], input="tests/test_calc.py", artifact="f2", acceptance="Scan tests"),
                    ],
                ),
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            task, _ = tm.submit(proj["id"], "ro-1", "Inspect repo", "Analyze structure", plan=plan)
            a1 = tm.claim("w", 5)
            tm.advance(a1, 5, finished=True, result=simulate_role("research", None).model_dump())
            a2 = tm.claim("w", 5)
            tm.advance(a2, 5, finished=True, result=simulate_role("research", None).model_dump())
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")


if __name__ == "__main__":
    unittest.main()
