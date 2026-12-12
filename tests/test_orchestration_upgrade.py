import asyncio
import base64
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter, RoutePolicy, resolve_engine_mode
from core.api import create_app
from core.claude_adapter import ReviewOutput
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_delivery import delivery_paths, read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import CustomPlanInput, PlanNodeInput, PlanValidationError, validate_and_order_plan
from core.plan_preflight import preflight_plan
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_repo_coding, review_git_candidate, run_worker


def _init_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/a.py").write_bytes(b"def fa():\n    return 1\n")
    (repo / "src/b.py").write_bytes(b"def fb():\n    return 2\n")
    (repo / "tests/test_all.py").write_bytes(
        b"import unittest\nfrom src.a import fa\nfrom src.b import fb\n"
        b"class T(unittest.TestCase):\n"
        b"    def test_ok(self): self.assertEqual(fa() + fb(), 3)\n"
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


class OrchestrationUpgradeTests(unittest.TestCase):
    def test_rejects_unmerged_multiple_coding_and_multiple_reviews(self):
        allowed = ["src/a.py", "src/b.py"]
        # 1. Parallel Coding branches entering Review directly without merge_candidates
        parallel_no_merge = CustomPlanInput(
            project_id="p1",
            nodes=[
                PlanNodeInput(id="code_a", role="Coding", depends_on=[], input="a", artifact="ca", acceptance="a", target_files=["src/a.py"]),
                PlanNodeInput(id="code_b", role="Coding", depends_on=[], input="b", artifact="cb", acceptance="b", target_files=["src/b.py"]),
                PlanNodeInput(id="review_final", role="Review", depends_on=["code_a", "code_b"], input="c", artifact="r", acceptance="ok"),
            ],
        )
        with self.assertRaises(PlanValidationError) as ctx1:
            validate_and_order_plan("p1", parallel_no_merge, allowed_paths=allowed)
        issue1 = ctx1.exception.issues[0]
        self.assertEqual(issue1["code"], "missing_merge_node")
        self.assertEqual(set(issue1["node_ids"]), {"code_a", "code_b", "review_final"})
        self.assertEqual(
            issue1["edges"],
            [{"from": "code_a", "to": "review_final"}, {"from": "code_b", "to": "review_final"}],
        )

        # 2. Serial Coding chain entering Review without merge_candidates
        serial_no_merge = CustomPlanInput(
            project_id="p1",
            nodes=[
                PlanNodeInput(id="code_a", role="Coding", depends_on=[], input="a", artifact="ca", acceptance="a", target_files=["src/a.py"]),
                PlanNodeInput(id="code_b", role="Coding", depends_on=["code_a"], input="ca", artifact="cb", acceptance="b", target_files=["src/b.py"]),
                PlanNodeInput(id="review_final", role="Review", depends_on=["code_b"], input="cb", artifact="r", acceptance="ok"),
            ],
        )
        with self.assertRaises(PlanValidationError) as ctx2:
            validate_and_order_plan("p1", serial_no_merge, allowed_paths=allowed)
        self.assertEqual(ctx2.exception.issues[0]["code"], "missing_merge_node")
        self.assertEqual(
            ctx2.exception.issues[0]["edges"],
            [{"from": "code_a", "to": "code_b"}, {"from": "code_b", "to": "review_final"}],
        )

        # 3. Multiple Review nodes rejected before hitting pending_approval unique constraint
        two_reviews = CustomPlanInput(
            project_id="p1",
            nodes=[
                PlanNodeInput(id="code_a", role="Coding", depends_on=[], input="a", artifact="ca", acceptance="a", target_files=["src/a.py"]),
                PlanNodeInput(id="review_1", role="Review", depends_on=["code_a"], input="ca", artifact="r1", acceptance="ok"),
                PlanNodeInput(id="review_2", role="Review", depends_on=["code_a"], input="ca", artifact="r2", acceptance="ok"),
            ],
        )
        with self.assertRaises(PlanValidationError) as ctx3:
            validate_and_order_plan("p1", two_reviews, allowed_paths=allowed)
        self.assertEqual(ctx3.exception.issues[0]["code"], "multiple_reviews")
        self.assertEqual(set(ctx3.exception.issues[0]["node_ids"]), {"review_1", "review_2"})

        # Verify HTTP preflight returns structured location and POST /tasks blocks with 422
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo)
            db = root / "pa.sqlite3"
            env_patch = {"PA_SESSION_TOKEN": "tok-1", "PA_PORT": "18201", "PA_DB_PATH": str(db), "PA_WIN_TRUSTED_DIRECT": "0"}
            with patch("os.environ", dict(os.environ) | env_patch):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18201") as client:
                    hdr = {"Authorization": "Bearer tok-1", "Origin": "http://127.0.0.1:18201"}
                    proj = client.post("/projects", headers=hdr, json={"name": "P", "path": str(repo)}).json()
                    client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                        "allowed_paths": allowed,
                    })
                    bad_payload = parallel_no_merge.model_copy(update={"project_id": proj["id"]}).model_dump()
                    pre = client.post("/plans/preflight", headers=hdr, json=bad_payload)
                    self.assertEqual(pre.status_code, 200)
                    body = pre.json()
                    self.assertTrue(body["blocking"])
                    self.assertEqual(body["issues"][0]["code"], "missing_merge_node")
                    self.assertEqual(len(body["issues"][0]["edges"]), 2)

                    sub = client.post("/tasks", headers=hdr, json={
                        "project_id": proj["id"],
                        "submission_key": "bad-1",
                        "title": "Bad",
                        "goal": "Bad",
                        "custom_plan": bad_payload,
                    })
                    self.assertEqual(sub.status_code, 422)

    def test_parallel_coding_review_revise_and_human_return_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3", review_limit=3)
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            paths = ["src/a.py", "src/b.py"]
            tm.set_project_config(
                proj["id"],
                base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest", "-v"],
                allowed_paths=paths,
            )
            plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="research_scope", role="Research", depends_on=[], input="src", artifact="findings", acceptance="inspect"),
                        PlanNodeInput(id="code_a", role="Coding", depends_on=["research_scope"], input="findings", artifact="ca", acceptance="fix a", target_files=["src/a.py"]),
                        PlanNodeInput(id="code_b", role="Coding", depends_on=["research_scope"], input="findings", artifact="cb", acceptance="fix b", target_files=["src/b.py"]),
                        PlanNodeInput(id="merge_ab", role="Coding", depends_on=["code_a", "code_b"], input="ca,cb", artifact="merged", acceptance="merge", merge_candidates=True),
                        PlanNodeInput(id="review_final", role="Review", depends_on=["merge_ab"], input="merged", artifact="review", acceptance="verify"),
                    ],
                ),
                allowed_paths=paths,
            )
            task, _ = tm.submit(proj["id"], "par-retry", "Parallel Retry", "Fix a and b", plan=plan)

            # 1. Research completes once
            r_att = tm.claim("w", 30)
            self.assertEqual(r_att.node_id, "research_scope")
            tm.advance(r_att, 30, finished=True, result=simulate_role("research", None).model_dump())

            version_counter = [0]

            async def fake_generate(*, repo, store, base, target_files, **kwargs):
                version_counter[0] += 1
                path, = target_files
                candidate = build_candidate(repo, store, base, {path}, [
                    SourceFile(path, "100644", (repo / path).read_bytes() + f"# v{version_counter[0]}\n".encode()),
                ])
                return CsvCandidate(candidate, {"input_tokens": 10}, b"", b"")

            class Adapter:
                engine_id = "codex"
                probe = AsyncMock()

            evidence = dict(
                command="unittest", baseline_exit=0, candidate_exit=0,
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                require_failing_baseline=False,
            )

            def run_round(revise_reason: str | None = None, *, human_return: bool = False):
                c1 = tm.claim("w1", 30)
                c2 = tm.claim("w2", 30)
                self.assertEqual({c1.node_id, c2.node_id}, {"code_a", "code_b"})
                self.assertIsNone(tm.claim("w3", 30))
                with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                     patch("core.worker_runtime.collect_repo_evidence", return_value=evidence):
                    asyncio.run(finish_repo_coding(tm, c1, asyncio.Event(), 30, (Adapter(), "d", "u", {})))
                    asyncio.run(finish_repo_coding(tm, c2, asyncio.Event(), 30, (Adapter(), "d", "u", {})))
                    m = tm.claim("wm", 30)
                    self.assertEqual(m.node_id, "merge_ab")
                    asyncio.run(finish_repo_coding(tm, m, asyncio.Event(), 30, (Adapter(), "d", "u", {})))
                rev = tm.claim("wr", 30)
                self.assertEqual(rev.node_id, "review_final")
                if revise_reason:
                    aid = tm.finish_git_review(
                        rev, {"candidate_id": m.id, "verdict": "revise", "reason": revise_reason},
                        ttl=3600, review_executor="claude_code",
                    )
                    self.assertIsNone(aid)
                    return None
                aid = tm.finish_git_review(
                    rev, {"candidate_id": m.id, "verdict": "pass", "checks": passing_checks(task), "reason": "ok"},
                    ttl=3600, review_executor="claude_code",
                )
                self.assertIsNotNone(aid)
                if human_return:
                    tm.decide_approval(task["id"], aid, "return", "Need cleaner patch")
                return aid

            # Round 1: Review returns revise -> parallel_nodes restored to 1, research_scope stays SUCCEEDED
            run_round(revise_reason="Add comments in a and b")
            t_after_revise = tm.get_task(task["id"])
            self.assertEqual((t_after_revise["status"], t_after_revise["parallel_nodes"]), ("READY", 1))
            nodes_after_revise = tm.summary(task["id"])["nodes"]
            self.assertEqual(nodes_after_revise[0]["status"], "SUCCEEDED")
            self.assertEqual([n["status"] for n in nodes_after_revise[1:]], ["PENDING", "PENDING", "PENDING", "PENDING"])

            # Round 2: Human return -> parallel_nodes restored to 1 again
            run_round(human_return=True)
            t_after_return = tm.get_task(task["id"])
            self.assertEqual((t_after_return["status"], t_after_return["parallel_nodes"]), ("READY", 1))

            # Round 3: Pass -> Approve -> Deliver
            aid = run_round()
            tm.decide_approval(task["id"], aid, "approve", "Ship it")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")
            delivered = read_delivery_ref(repo, f"refs/heads/pa/{task['id']}")
            self.assertEqual(set(delivery_paths(repo, base, delivered)), set(paths))

    def test_preflight_route_checks_cross_review_lock_and_workers(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            _init_repo(repo)
            cfg = {
                "base_ref": "refs/heads/main",
                "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                "allowed_paths": ["src/a.py", "src/b.py"],
                "coding_engine": None,
                "review_engine": None,
            }
            codex = AsyncMock()
            codex.engine_id = "codex"
            del codex.review_candidate
            claude = AsyncMock()
            claude.engine_id = "claude_code"
            claude.review_candidate = AsyncMock()
            router = AgentRouter(
                [codex, claude],
                policy=RoutePolicy(coding_order=("codex", "claude_code"), review_order=("claude_code", "codex")),
            )

            # 1. Both codex and claude_code used in parallel Coding -> no heterogeneous reviewer left!
            exhausting_plan = CustomPlanInput(
                project_id="p1",
                nodes=[
                    PlanNodeInput(id="code_a", role="Coding", depends_on=[], input="a", artifact="ca", acceptance="a", target_files=["src/a.py"], preferred_engine="codex", engine_mode="lock"),
                    PlanNodeInput(id="code_b", role="Coding", depends_on=[], input="b", artifact="cb", acceptance="b", target_files=["src/b.py"], preferred_engine="claude_code", engine_mode="lock"),
                    PlanNodeInput(id="merge_ab", role="Coding", depends_on=["code_a", "code_b"], input="ca,cb", artifact="m", acceptance="m", merge_candidates=True),
                    PlanNodeInput(id="review_final", role="Review", depends_on=["merge_ab"], input="m", artifact="r", acceptance="r"),
                ],
            )
            rep1 = preflight_plan(
                "p1", exhausting_plan, project_path=repo, project_config=cfg,
                router_or_adapter=router, worker_configured=True, host_review_available=False,
                worker_slots=[{"status": "registered", "roles": ["coding", "review", "delivery"], "project_ids": None}],
            )
            self.assertTrue(rep1["blocking"])
            self.assertEqual(rep1["issues"][0]["code"], "no_eligible_reviewer")

            # 2. Both Coding branches use codex (prefer) -> valid, with fallback_exhausts_reviewer warning + missing delivery worker blocks execution
            ok_parallel = CustomPlanInput(
                project_id="p1",
                nodes=[
                    PlanNodeInput(id="code_a", role="Coding", depends_on=[], input="a", artifact="ca", acceptance="a", target_files=["src/a.py"], preferred_engine="codex", engine_mode="prefer"),
                    PlanNodeInput(id="code_b", role="Coding", depends_on=[], input="b", artifact="cb", acceptance="b", target_files=["src/b.py"], preferred_engine="codex", engine_mode="prefer"),
                    PlanNodeInput(id="merge_ab", role="Coding", depends_on=["code_a", "code_b"], input="ca,cb", artifact="m", acceptance="m", merge_candidates=True),
                    PlanNodeInput(id="review_final", role="Review", depends_on=["merge_ab"], input="m", artifact="r", acceptance="r", preferred_engine="claude_code", engine_mode="lock"),
                ],
            )
            rep2 = preflight_plan(
                "p1", ok_parallel, project_path=repo, project_config=cfg,
                router_or_adapter=router, worker_configured=True, host_review_available=False,
                worker_slots=[{"status": "registered", "roles": ["coding", "review"], "project_ids": None}],
            )
            self.assertTrue(rep2["blocking"])
            warn_codes = {w["code"] for w in rep2["warnings"]}
            self.assertIn("fallback_exhausts_reviewer", warn_codes)
            self.assertIn("missing_worker_role", {i["code"] for i in rep2["issues"]})
            self.assertEqual(rep2["delivery_preview"]["final_candidate_node"], "merge_ab")
            self.assertEqual(rep2["delivery_preview"]["final_review_node"], "review_final")

            # 3. Missing base_ref -> blocking error
            rep3 = preflight_plan(
                "p1", ok_parallel, project_path=repo,
                project_config=cfg | {"base_ref": "refs/heads/does-not-exist"},
                router_or_adapter=router, worker_configured=True, host_review_available=False,
            )
            self.assertTrue(rep3["blocking"])
            self.assertEqual(rep3["issues"][0]["code"], "missing_base_ref")

            # 4. Locked unavailable engine -> blocking error (without redundant no_coding_engine / no_eligible_reviewer)
            locked_unknown = CustomPlanInput(
                project_id="p1",
                nodes=[
                    PlanNodeInput(id="code_a", role="Coding", depends_on=[], input="a", artifact="ca", acceptance="a", target_files=["src/a.py"], preferred_engine="pi", engine_mode="lock"),
                    PlanNodeInput(id="review_final", role="Review", depends_on=["code_a"], input="ca", artifact="r", acceptance="r", preferred_engine="pi", engine_mode="lock"),
                ],
            )
            rep4 = preflight_plan(
                "p1", locked_unknown, project_path=repo, project_config=cfg,
                router_or_adapter=router, worker_configured=True, host_review_available=False,
            )
            self.assertTrue(rep4["blocking"])
            self.assertEqual([i["code"] for i in rep4["issues"]], ["locked_engine_unavailable", "locked_engine_unavailable"])
            no_worker = preflight_plan("p1", locked_unknown, project_path=repo, project_config=cfg)
            self.assertTrue(no_worker["blocking"])
            self.assertEqual(
                [i["code"] for i in no_worker["issues"]],
                ["locked_engine_unavailable", "locked_engine_unavailable"],
            )
            self.assertEqual(no_worker["node_routes"][0]["model_label"], "无可用编码引擎")
            self.assertEqual(resolve_engine_mode({}, "claude_code"), ("prefer", "claude_code"))
            self.assertEqual(resolve_engine_mode({"engine_mode": "auto"}, "claude_code"), ("auto", None))

    def test_engine_modes_execution_metadata_and_bound_handoff_injection(self):
        # PlanNodeInput rejects inconsistent engine_mode / preferred_engine
        with self.assertRaises(ValueError):
            PlanNodeInput(id="c1", role="Coding", depends_on=[], input="a", artifact="c", acceptance="a", preferred_engine="codex", engine_mode="auto")
        with self.assertRaises(ValueError):
            PlanNodeInput(id="c1", role="Coding", depends_on=[], input="a", artifact="c", acceptance="a", engine_mode="lock")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("App", repo)
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest", "-v"],
                allowed_paths=["src/a.py", "tests/test_all.py"],
            )

            # 1. Locked coding engine failure must BLOCK instead of falling back
            codex = AsyncMock()
            codex.engine_id = "codex"
            codex.probe.side_effect = RuntimeError("codex offline")
            claude = AsyncMock()
            claude.engine_id = "claude_code"
            claude.probe = AsyncMock()
            claude.review_candidate.return_value = ReviewOutput(text="", events=b"", usage={})
            backup_rev = AsyncMock()
            backup_rev.review_candidate.return_value = ReviewOutput(text='{"candidate_id":"x","verdict":"pass","reason":"ok"}', events=b"", usage={})
            router = AgentRouter(
                [codex, claude],
                policy=RoutePolicy(coding_order=("codex", "claude_code"), review_order=("claude_code", "backup_rev")),
                review_adapters={"backup_rev": backup_rev},
            )

            lock_plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="c1", role="Coding", depends_on=[], input="src/a.py", artifact="ca", acceptance="lock codex", target_files=["src/a.py"], preferred_engine="codex", engine_mode="lock"),
                        PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="ca", artifact="r", acceptance="ok"),
                    ],
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            t_lock, _ = tm.submit(proj["id"], "lock-fail", "Lock Fail", "Test lock", plan=lock_plan)
            a_lock = tm.claim("w", 30)
            asyncio.run(finish_repo_coding(tm, a_lock, asyncio.Event(), 30, (router, "d", "u", {})))
            self.assertEqual(tm.get_task(t_lock["id"])["status"], "BLOCKED")

            # 2. Prefer mode fallback + bound handoff + revision context injection + execution metadata
            handoff_plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="res1", role="Research", depends_on=[], input="src/a.py", artifact="findings", acceptance="inspect a"),
                        PlanNodeInput(id="c1", role="Coding", depends_on=["res1"], input="findings", artifact="ca", acceptance="update a", target_files=["src/a.py"], preferred_engine="codex", engine_mode="prefer", effort="high"),
                        PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="ca", artifact="r", acceptance="verify a"),
                    ],
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            t2, _ = tm.submit(proj["id"], "handoff-1", "Handoff", "Update fa()", plan=handoff_plan)
            res_att = tm.claim("w", 30)
            tm.advance(res_att, 30, finished=True, result={"kind": "findings", "source_file": "src/a.py", "finding": "Check fa return value"})

            c_att = tm.claim("w", 30)
            seen_goals: list[str] = []
            store1 = root / "store1.git"
            cand1 = build_candidate(repo, store1, base, {"src/a.py"}, [SourceFile("src/a.py", "100644", b"def fa():\n    return 10\n")])
            ev = dict(command="unittest", baseline_exit=0, candidate_exit=0, baseline_log={"encoding": "base64", "data": ""}, candidate_log={"encoding": "base64", "data": ""}, require_failing_baseline=False)

            async def fake_gen(**kwargs):
                seen_goals.append(kwargs["goal"])
                copytree(store1, kwargs["store"])
                return CsvCandidate(cand1, {"input_tokens": 5}, b"", b"")

            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_gen), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=ev):
                asyncio.run(finish_repo_coding(tm, c_att, asyncio.Event(), 30, (router, "d", "u", {})))

            # Verify fallback from codex -> claude_code recorded in execution metadata & upstream research summary injected
            self.assertIn("Check fa return value", seen_goals[0])
            sum1 = tm.summary(t2["id"])
            c_exec = sum1["nodes"][1]["execution"]
            self.assertEqual(c_exec["planned_engine"], "codex")
            self.assertEqual(c_exec["actual_engine"], "claude_code")
            self.assertEqual(c_exec["model_label"], "继承 CLI 模型")
            self.assertEqual(c_exec["effort_hint"], "high (prompt hint)")
            self.assertIn("codex", c_exec["fallback_reason"])
            self.assertEqual(c_exec["handoff"]["upstream_artifacts"][0]["attempt_id"], res_att.id)
            self.assertNotIn("diff", tm.summary(t2["id"], include_evidence=False)["artifacts"][-1]["payload"])
            self.assertIn("diff", tm.task_artifact(t2["id"], c_att.id)["payload"])
            with self.assertRaises(KeyError):
                tm.task_artifact(t_lock["id"], c_att.id)

            # Review rejects -> second Coding attempt receives prior revision feedback in prompt!
            rev_att = tm.claim("w", 30)
            backup_rev.review_candidate.return_value = ReviewOutput(
                text=json.dumps({"candidate_id": c_att.id, "verdict": "revise", "reason": "Missing docstring on fa"}),
                events=b"",
                usage={"input_tokens": 4},
            )
            asyncio.run(review_git_candidate(tm, rev_att, tm.role_input(rev_att), asyncio.Event(), 30, None, {}, 6, router=router))
            c_att2 = tm.claim("w", 30)
            codex.probe.side_effect = None  # codex recovered on retry
            router.report("coding", "codex", available=True)
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_gen), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=ev):
                asyncio.run(finish_repo_coding(tm, c_att2, asyncio.Event(), 30, (router, "d", "u", {})))
            self.assertIn("Prior revision feedback (review_revise): Missing docstring on fa", seen_goals[1])
            sum2 = tm.summary(t2["id"])
            self.assertEqual(sum2["nodes"][1]["execution"]["actual_engine"], "codex")
            self.assertEqual(sum2["latest_revision"]["reason"], "Missing docstring on fa")

            # Human return after an earlier AI revise must report human_return (even if comment is empty in legacy rows)
            rev_att2 = tm.claim("w", 30)
            backup_rev.review_candidate.return_value = ReviewOutput(
                text=json.dumps({"candidate_id": c_att2.id, "verdict": "pass", "checks": passing_checks(t2), "reason": "ok"}),
                events=b"",
                usage={"input_tokens": 4},
            )
            asyncio.run(review_git_candidate(tm, rev_att2, tm.role_input(rev_att2), asyncio.Event(), 30, None, {}, 6, router=router))
            approval_id = tm.summary(t2["id"])["final_approval_id"]
            self.assertIsNotNone(approval_id)
            tm.decide_approval(t2["id"], approval_id, "return", "Please add type hints")
            sum3 = tm.summary(t2["id"])
            self.assertEqual(sum3["latest_revision"]["source"], "human_return")
            self.assertEqual(sum3["latest_revision"]["reason"], "Please add type hints")
            self.assertEqual(sum3["latest_revision"]["missing_evidence"], [])
            with tm.connection(write=True) as db:
                db.execute("UPDATE delivery_approvals SET comment='' WHERE id=?", (approval_id,))
            sum4 = tm.summary(t2["id"])
            self.assertEqual(sum4["latest_revision"]["source"], "human_return")
            self.assertEqual(sum4["latest_revision"]["missing_evidence"], [])
            tm.control(t2["id"], "cancel")

            guarded, _ = tm.submit(proj["id"], "guarded-handoff", "Guarded", "Fixture", plan=handoff_plan)
            research = tm.claim("w", 30)
            tm.advance(research, 30, finished=True, result=simulate_role("research", None).model_dump())
            coding = tm.claim("w", 30)
            with tm.connection(write=True) as db:
                tm._event(db, guarded, "memory.guard_blocked", violations=[
                    {"missing": ["private-guard-fixture"], "message": "private-guard-fixture"},
                ])
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_gen), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=ev):
                asyncio.run(finish_repo_coding(tm, coding, asyncio.Event(), 30, (router, "d", "u", {})))
            self.assertNotIn("private-guard-fixture", seen_goals[-1])
            self.assertIn("Required verification evidence was missing", seen_goals[-1])
            self.assertIn("private-guard-fixture", tm.summary(guarded["id"])["latest_revision"]["missing_evidence"])
            tm.control(guarded["id"], "cancel")

            queued, _ = tm.submit(proj["id"], "lock-no-worker", "Locked", "Fixture", plan=lock_plan)

            async def check_locked_without_worker():
                stop = asyncio.Event()
                worker = asyncio.create_task(run_worker(tm, stop, step_seconds=0.05, lease_seconds=10))
                try:
                    async with asyncio.timeout(5):
                        while tm.get_task(queued["id"])["status"] != "BLOCKED":
                            await asyncio.sleep(0.02)
                finally:
                    stop.set()
                    await worker

            asyncio.run(check_locked_without_worker())
            self.assertIn("Locked CLI engine", tm.get_task(queued["id"])["blocked_reason"])
            self.assertEqual(tm.summary(queued["id"])["artifacts"], [])

    def test_presets_list_tasks_enrichment_and_v15_migration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo)
            db = root / "pa.sqlite3"
            env_patch = {"PA_SESSION_TOKEN": "tok-2", "PA_PORT": "18202", "PA_WSL_WORKER_DISTRO": "fixture",
                         "PA_WSL_WORKER_USER": "worker", "PA_WSL_CLAUDE_ENABLED": "1", "PA_DB_PATH": str(db), "PA_WIN_TRUSTED_DIRECT": "0"}
            async def idle_worker(_manager, stop, **_kwargs):
                await stop.wait()

            with patch("os.environ", dict(os.environ) | env_patch), \
                 patch("core.worker_pool.run_worker", side_effect=idle_worker):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18202") as client:
                    hdr = {"Authorization": "Bearer tok-2", "Origin": "http://127.0.0.1:18202"}
                    proj = client.post("/projects", headers=hdr, json={"name": "Demo", "path": str(repo)}).json()
                    client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                        "allowed_paths": ["src/a.py", "src/b.py", "tests/test_all.py"],
                    })

                    # Default API preset is 'standard' (2 nodes: coding_impl -> review_verify)
                    gen_std = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": "Std",
                        "goal": "Update src/a.py",
                        "target_files": ["src/a.py"],
                    })
                    self.assertEqual(gen_std.status_code, 200)
                    self.assertEqual(gen_std.json()["plan"]["execution_order"], ["coding_impl", "review_verify"])
                    self.assertIn("preflight", gen_std.json())

                    # Parallel preset without groups -> 422; with disjoint groups -> 4 nodes
                    gen_par_bad = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": "ParBad",
                        "goal": "Update both",
                        "preset": "parallel",
                    })
                    self.assertEqual(gen_par_bad.status_code, 422)

                    gen_par_ok = client.post("/plans/generate", headers=hdr, json={
                        "project_id": proj["id"],
                        "title": "ParOk",
                        "goal": "Update both",
                        "preset": "parallel",
                        "parallel_groups": [["src/a.py"], ["src/b.py"]],
                    })
                    self.assertEqual(gen_par_ok.status_code, 200)
                    self.assertEqual(
                        gen_par_ok.json()["plan"]["execution_order"],
                        ["coding_part_1", "coding_part_2", "coding_merge", "review_verify"],
                    )

                    # Submit standard task & check enriched GET /tasks fields
                    draft = gen_std.json()["draft"]
                    sub = client.post("/tasks", headers=hdr, json=draft)
                    self.assertEqual(sub.status_code, 201)
                    listed = client.get("/tasks", headers=hdr).json()
                    self.assertEqual(len(listed), 1)
                    row = listed[0]
                    self.assertIn("current_stage", row)
                    self.assertIn("waiting_reason", row)
                    self.assertIn("elapsed_seconds", row)
                    self.assertFalse(row["needs_attention"])
                    self.assertEqual(row["engines_used"], [])

    def test_plan_profiles_engine_health_and_worker_probe_endpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo)
            db = root / "pa.sqlite3"

            now = [100.0]
            codex = AsyncMock()
            codex.engine_id = "codex"
            codex.probe = AsyncMock(return_value={"uid": 1000, "version": "codex-1.0", "protocol": "pa-csv-v1"})
            claude = AsyncMock()
            claude.engine_id = "claude_code"
            claude.probe = AsyncMock(side_effect=RuntimeError("claude offline"))
            router = AgentRouter([codex, claude], clock=lambda: now[0])
            router.report("coding", "codex", available=False)
            health = router.engine_health()
            self.assertEqual(health["codex"]["status"], "cooling_down")
            self.assertEqual(health["codex"]["coding_cooldown_remaining"], 30.0)
            self.assertEqual(health["claude_code"]["status"], "ready")

            env_patch = {
                "PA_SESSION_TOKEN": "tok-prof",
                "PA_MCP_TOKEN": "mcp-prof",
                "PA_PORT": "18203",
                "PA_DB_PATH": str(db),
                "PA_WSL_WORKER_DISTRO": "pa-worker",
                "PA_WSL_WORKER_USER": "paworker",
                "PA_WSL_CLAUDE_ENABLED": "1",
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            with patch("os.environ", dict(os.environ) | env_patch), \
                 patch("core.api.CodexAdapter", return_value=codex), \
                 patch("core.api.ClaudeCodeAdapter", return_value=claude), \
                 patch("core.repo_execution.WslRepoAdapter.probe", new_callable=AsyncMock,
                       return_value={"uid": 1000, "version": "repo-v1", "protocol": "pa-repo-v1"}):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18203") as client:
                    hdr = {"Authorization": "Bearer tok-prof", "Origin": "http://127.0.0.1:18203"}
                    mcp_hdr = {"Authorization": "Bearer mcp-prof", "Origin": "http://127.0.0.1:18203"}
                    proj = client.post("/projects", headers=hdr, json={"name": "Demo", "path": str(repo)}).json()

                    # Capabilities include live engine_health.
                    caps = client.get("/system/capabilities", headers=hdr).json()
                    self.assertEqual(caps["engine_health"]["codex"]["status"], "ready")
                    self.assertEqual(caps["engine_health"]["claude_code"]["status"], "ready")

                    # MCP token is forbidden from probing workers or mutating plan profiles.
                    self.assertEqual(client.post("/system/workers/probe", headers=mcp_hdr).status_code, 403)
                    self.assertEqual(
                        client.post(f"/projects/{proj['id']}/plan-profiles", headers=mcp_hdr,
                                    json={"name": "Std"}).status_code,
                        403,
                    )

                    # One-click worker probe runs all adapters and refreshes healthy adapter cooldown.
                    probe = client.post("/system/workers/probe", headers=hdr)
                    self.assertEqual(probe.status_code, 200, probe.text)
                    probe_body = probe.json()
                    self.assertTrue(probe_body["worker_configured"])
                    by_eng = {item["engine"]: item for item in probe_body["results"]}
                    self.assertTrue(by_eng["repo"]["ok"])
                    self.assertTrue(by_eng["codex"]["ok"])
                    self.assertFalse(by_eng["claude_code"]["ok"])
                    self.assertIn("claude offline", by_eng["claude_code"]["error"])
                    # Codex succeeded probe -> cooldown cleared!
                    caps_after = client.get("/system/capabilities", headers=hdr).json()
                    self.assertEqual(caps_after["engine_health"]["codex"]["status"], "ready")

                    # Plan profiles CRUD + upsert + path validation
                    bad_prof = client.post(f"/projects/{proj['id']}/plan-profiles", headers=hdr, json={
                        "name": "BadPath",
                        "default_target_files": ["../escape.py"],
                    })
                    self.assertEqual(bad_prof.status_code, 422)

                    created = client.post(f"/projects/{proj['id']}/plan-profiles", headers=hdr, json={
                        "name": "双分组并行",
                        "preset": "parallel",
                        "include_research": False,
                        "coding_mode": "prefer",
                        "coding_engine": "codex",
                        "review_mode": "lock",
                        "review_engine": "claude_code",
                        "require_failing_baseline": True,
                        "default_parallel_groups": [["src/a.py"], ["src/b.py"]],
                    })
                    self.assertEqual(created.status_code, 201, created.text)
                    prof_id = created.json()["id"]

                    # Upsert same name updates in-place with same id
                    updated = client.post(f"/projects/{proj['id']}/plan-profiles", headers=hdr, json={
                        "name": "双分组并行",
                        "preset": "standard",
                        "include_research": True,
                        "default_target_files": ["src/a.py"],
                    })
                    self.assertEqual(updated.status_code, 201)
                    self.assertEqual(updated.json()["id"], prof_id)
                    self.assertEqual(updated.json()["preset"], "standard")
                    self.assertTrue(updated.json()["include_research"])

                    listed = client.get(f"/projects/{proj['id']}/plan-profiles", headers=hdr).json()
                    self.assertEqual(len(listed), 1)
                    self.assertEqual(listed[0]["default_target_files"], ["src/a.py"])

                    deleted = client.delete(f"/projects/{proj['id']}/plan-profiles/{prof_id}", headers=hdr)
                    self.assertEqual(deleted.status_code, 200)
                    self.assertEqual(client.get(f"/projects/{proj['id']}/plan-profiles", headers=hdr).json(), [])


if __name__ == "__main__":
    unittest.main()
