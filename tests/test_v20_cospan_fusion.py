import asyncio
import base64
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter, RoutePolicy
from core.api import create_app
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.mcp_server import PAMcpBridge, validate_loopback_base_url
from core.orchestrator import CustomPlanInput, PlanNodeInput, validate_and_order_plan
from core.task_manager import TaskManager
from core.task_observer import aggregate_exit_code, observe_batch, observe_task, task_exit_code
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_repo_coding, review_git_candidate


def _init_sample_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/app.py").write_bytes(b"def add(a, b):\n    return a + b\n")
    (repo / "tests/test_app.py").write_bytes(
        b"import unittest\nfrom src.app import add\n"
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


class V20CospanFusionTests(unittest.TestCase):
    def test_node_level_harness_routing_and_cross_review_governance(self):
        # 1. Invalid engine id rejected
        with self.assertRaises(ValueError):
            PlanNodeInput(
                id="coding_1", role="Coding", depends_on=[], input="src/app.py",
                artifact="cand", acceptance="fix", preferred_engine="BAD ENGINE!",
            )

        # 2. Backward compatibility: omitting preferred_engine/effort emits no extra keys
        plain_plan = validate_and_order_plan(
            "p1",
            CustomPlanInput(
                project_id="p1",
                target_files=["src/app.py"],
                nodes=[
                    PlanNodeInput(id="coding_1", role="Coding", depends_on=[], input="src/app.py", artifact="c", acceptance="a"),
                    PlanNodeInput(id="review_1", role="Review", depends_on=["coding_1"], input="c", artifact="r", acceptance="b"),
                ],
            ),
            allowed_paths=["src/app.py"],
        )
        self.assertNotIn("preferred_engine", plain_plan["nodes"][0])
        self.assertNotIn("effort", plain_plan["nodes"][0])

        # 3. Router respects node-level preferred_engine while enforcing cross-engine review
        codex_adapter = AsyncMock()
        codex_adapter.engine_id = "codex"
        codex_adapter.probe = AsyncMock(return_value={"uid": 1000})
        claude_adapter = AsyncMock()
        claude_adapter.engine_id = "claude_code"
        claude_adapter.probe = AsyncMock(return_value={"uid": 1000})
        claude_adapter.review_candidate = AsyncMock()
        codex_adapter.review_candidate = AsyncMock()

        router = AgentRouter(
            [codex_adapter, claude_adapter],
            policy=RoutePolicy(coding_order=("codex", "claude_code"), review_order=("claude_code", "codex")),
        )
        # Even if Review prefers claude_code, when coding_executor=='claude_code' cross-review must pick codex
        chosen_engine, _ = router.select_reviewer("p1", coding_executor="claude_code", preferred_engine="claude_code")
        self.assertEqual(chosen_engine, "codex")
        self.assertEqual(
            router.resolve_node_candidates("p1", role="coding", preferred_engine="claude_code"),
            [claude_adapter, codex_adapter],
        )
        restricted = AgentRouter(
            [codex_adapter, claude_adapter],
            policy=RoutePolicy(project_coding_overrides={"p1": ("codex",)},
                               project_review_overrides={"p1": ("codex",)}),
        )
        self.assertEqual(restricted.coding_candidates("p1", preferred_engine="claude_code"), [codex_adapter])
        self.assertIsNone(restricted.select_reviewer("p1", coding_executor="codex", preferred_engine="claude_code"))

        # 4. finish_repo_coding applies node preferred_engine and effort
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_sample_repo(repo)
            tm = TaskManager(root / "v20.sqlite3")
            tm.migrate()
            proj = tm.register_project("App", repo)
            cfg = tm.set_project_config(
                proj["id"],
                base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest", "-v"],
                allowed_paths=["src/app.py", "tests/test_app.py"],
                coding_engine="codex",
            )
            plan = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    target_files=["src/app.py"],
                    nodes=[
                        PlanNodeInput(
                            id="coding_step", role="Coding", depends_on=[], input="src/app.py",
                            artifact="candidate", acceptance="Add sub()", target_files=["src/app.py"],
                            preferred_engine="claude_code", effort="high",
                        ),
                        PlanNodeInput(
                            id="review_step", role="Review", depends_on=["coding_step"], input="candidate",
                            artifact="review", acceptance="Verify diff", preferred_engine="claude_code",
                        ),
                    ],
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            task, _ = tm.submit(proj["id"], "v20-node-1", "Node routing", "Add sub helper", plan=plan)
            coding = tm.claim("w", 5)

            store = root / "cand.git"
            cand = build_candidate(
                repo, store, base, {"src/app.py"},
                [SourceFile("src/app.py", "100644", b"def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n")],
            )
            seen: dict = {}

            async def fake_gen(**kwargs):
                seen["engine"] = kwargs["engine"]
                seen["goal"] = kwargs["goal"]
                copytree(store, kwargs["store"])
                return CsvCandidate(cand, {"input_tokens": 12}, b"", b"")

            ev_data = {
                "command": "python3 -B -m unittest -v",
                "baseline_log": {"encoding": "base64", "data": ""},
                "candidate_log": {"encoding": "base64", "data": base64.b64encode(b"OK\n").decode()},
                "baseline_exit": 0,
                "candidate_exit": 0,
                "require_failing_baseline": False,
            }
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_gen), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=ev_data):
                asyncio.run(finish_repo_coding(tm, coding, asyncio.Event(), 5, (router, "fixture", "fixture", {})))

            self.assertEqual(seen["engine"], "claude_code")
            self.assertIn("Reasoning effort: high", seen["goal"])
            summary = tm.summary(task["id"])
            self.assertEqual(summary["artifacts"][0]["payload"]["executor"], "claude_code")
            backup = AsyncMock()
            backup.review_candidate.return_value = SimpleNamespace(text=json.dumps({
                "candidate_id": coding.id, "verdict": "pass", "checks": passing_checks(task), "reason": "Verified by backup",
            }))
            codex_adapter.review_candidate.side_effect = TimeoutError("fixture reviewer timed out")
            review_router = AgentRouter(
                [codex_adapter, claude_adapter],
                policy=RoutePolicy(review_order=("claude_code", "codex", "backup")),
                review_adapters={"backup": backup},
            )
            review = tm.claim("w", 5)
            asyncio.run(review_git_candidate(tm, review, tm.role_input(review), asyncio.Event(), 5,
                                             None, {}, 6, router=review_router))
            claude_adapter.review_candidate.assert_not_awaited()
            backup.review_candidate.assert_awaited_once()
            self.assertEqual(tm.approval(task["id"])["evidence"]["review_executor"], "backup")

            # The deployed Codex adapter has no CLI review method. Preserve Claude as reviewer.
            del codex_adapter.review_candidate
            deployed_router = AgentRouter([codex_adapter, claude_adapter])
            fallback_task, _ = tm.submit(proj["id"], "v20-node-2", "Reviewable routing", "Add sub helper", plan=plan)
            coding = tm.claim("w", 5)
            self.assertEqual(coding.task_id, fallback_task["id"])
            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_gen), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=ev_data):
                asyncio.run(finish_repo_coding(tm, coding, asyncio.Event(), 5, (deployed_router, "fixture", "fixture", {})))
            self.assertEqual(seen["engine"], "codex")

    def test_bounded_observe_enforces_byte_limit_and_batch_exit_codes(self):
        self.assertEqual(task_exit_code("SUCCEEDED"), 0)
        self.assertEqual(task_exit_code("RUNNING"), 2)
        self.assertEqual(task_exit_code("FAILED"), 3)
        self.assertEqual(task_exit_code("CANCELLED"), 4)
        self.assertEqual(task_exit_code("WAITING_APPROVAL"), 5)
        self.assertEqual(task_exit_code("BLOCKED"), 5)
        self.assertEqual(aggregate_exit_code([0, 4, 2, 5, 3]), 3)
        self.assertEqual(aggregate_exit_code([0, 4, 2, 5]), 5)
        self.assertEqual(aggregate_exit_code([0, 4, 2]), 2)
        self.assertEqual(aggregate_exit_code([0, 4]), 4)
        self.assertEqual(aggregate_exit_code([0, 0]), 0)

        async def idle_worker(_manager, stop, **_kwargs):
            await stop.wait()

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_sample_repo(repo)
            db = root / "obs.sqlite3"
            env_patch = {"PA_SESSION_TOKEN": "obs-token", "PA_PORT": "18101", "PA_DB_PATH": str(db), "PA_WIN_TRUSTED_DIRECT": "0"}
            with patch("os.environ", dict(os.environ) | env_patch), \
                 patch("core.worker_pool.run_worker", side_effect=idle_worker):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18101") as client:
                    hdr = {"Authorization": "Bearer obs-token", "Origin": "http://127.0.0.1:18101"}
                    proj = client.post("/projects", headers=hdr, json={"name": "Obs", "path": str(repo)}).json()
                    client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                        "allowed_paths": ["src/app.py"],
                    })
                    tm = TaskManager(db)
                    plan = validate_and_order_plan(
                        proj["id"],
                        CustomPlanInput(
                            project_id=proj["id"],
                            target_files=["src/app.py"],
                            nodes=[
                                PlanNodeInput(id="coding_1", role="Coding", depends_on=[], input="src/app.py", artifact="c", acceptance="big diff", target_files=["src/app.py"]),
                                PlanNodeInput(id="review_1", role="Review", depends_on=["coding_1"], input="c", artifact="r", acceptance="review"),
                            ],
                        ),
                        allowed_paths=["src/app.py"],
                    )
                    # Task A: WAITING_APPROVAL with > 32 KiB diff
                    t_a, _ = tm.submit(proj["id"], "obs-a", "Huge diff", "Generate large change", plan=plan)
                    c_a = tm.claim("w", 5)
                    store_a = root / "big.git"
                    huge_body = ("# " + ("x" * 100) + "\n") * 350
                    cand_a = build_candidate(
                        repo, store_a, base, {"src/app.py"},
                        [SourceFile("src/app.py", "100644", huge_body.encode("utf-8"))],
                    )
                    tm.record_tested_candidate(
                        c_a, store=store_a, base_ref="refs/heads/main", base=base, candidate=cand_a,
                        target=f"refs/heads/pa/{t_a['id']}", executor="codex",
                        baseline_log={"encoding": "base64", "data": ""},
                        candidate_log={"encoding": "base64", "data": base64.b64encode(b"OK\n").decode()},
                        baseline_exit=0, candidate_exit=0, require_failing_baseline=False,
                    )
                    rev_a = tm.claim("w", 5)
                    tm.finish_git_review(rev_a, {"candidate_id": c_a.id, "verdict": "pass", "checks": passing_checks(t_a), "reason": "ok"}, ttl=3600)

                    # Task B: SUCCEEDED (read-only)
                    ro_plan = validate_and_order_plan(
                        proj["id"],
                        CustomPlanInput(
                            project_id=proj["id"],
                            nodes=[PlanNodeInput(id="scan_1", role="Research", depends_on=[], input="src/app.py", artifact="f", acceptance="scan")],
                        ),
                        allowed_paths=["src/app.py"],
                    )
                    t_b, _ = tm.submit(proj["id"], "obs-b", "Readonly", "Inspect", plan=ro_plan)
                    r_b = tm.claim("w", 5)
                    tm.advance(r_b, 5, finished=True, result=simulate_role("research", None).model_dump())

                    # Task C: CANCELLED, Task D: CREATED
                    t_c, _ = tm.submit(proj["id"], "obs-c", "Cancel me", "Cancel", plan=ro_plan)
                    tm.control(t_c["id"], "cancel")
                    t_d, _ = tm.submit(proj["id"], "obs-d", "Pending", "Wait", plan=ro_plan)
                    with tm.connection(write=True) as conn:
                        conn.execute("UPDATE tasks SET title=?, blocked_reason=? WHERE id=?",
                                     ("中" * 80, "界" * 160, t_a["id"]))
                        for _ in range(510):
                            tm._event(conn, t_a, "fixture.event")
                        tm._event(conn, t_a, "fixture.latest")
                    minimum = client.get(f"/tasks/{t_a['id']}/observe?max_bytes=512", headers=hdr)
                    self.assertLessEqual(len(minimum.content), 512)
                    latest = observe_task(tm, t_a["id"], max_bytes=65536)
                    self.assertEqual(latest["recent_events"][-1]["kind"], "fixture.latest")
                    self.assertEqual([node["node_id"] for node in latest["nodes"]], ["coding_1", "review_1"])
                    ids = [task["id"] for task in (t_a, t_b, t_c, t_d)]
                    page = observe_batch(tm, ids, max_bytes=512)
                    self.assertIsNotNone(page["next_offset"])
                    next_page = observe_batch(tm, ids, max_bytes=512, offset=page["next_offset"])
                    self.assertEqual(next_page["tasks"][0]["task_id"], ids[page["next_offset"]])

                    # Verify hard byte ceiling <= 1024 on huge diff task
                    tight = observe_task(tm, t_a["id"], max_bytes=1024)
                    self.assertTrue(tight["truncated"])
                    self.assertLessEqual(len(json.dumps(tight, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 1024)

                    # Verify HTTP GET /tasks/{id}/observe
                    r_obs = client.get(f"/tasks/{t_a['id']}/observe?max_bytes=2048", headers=hdr)
                    self.assertEqual(r_obs.status_code, 200)
                    body_obs = r_obs.json()
                    self.assertEqual((body_obs["exit_code"], body_obs["needs_attention"]), (5, True))
                    self.assertLessEqual(len(json.dumps(body_obs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2048)

                    # Verify HTTP POST /tasks/observe-batch
                    r_batch = client.post("/tasks/observe-batch", headers=hdr, json={
                        "task_ids": [t_a["id"], t_b["id"], t_c["id"], t_d["id"]],
                        "max_bytes": 4096,
                    })
                    self.assertEqual(r_batch.status_code, 200)
                    batch = r_batch.json()
                    self.assertFalse(batch["all_settled"])  # t_d is CREATED (exit_code=2)
                    self.assertTrue(batch["any_attention"])
                    self.assertEqual(batch["aggregate_exit_code"], 5)

                    settled = observe_batch(tm, [t_a["id"], t_b["id"], t_c["id"]])
                    self.assertTrue(settled["all_settled"])
                    self.assertFalse(settled["all_terminal"])
                    self.assertEqual(settled["aggregate_exit_code"], 5)

    def test_mcp_stdio_bridge_lifecycle_and_hitl_boundary(self):
        for bad_url in ("https://127.0.0.1:8000", "http://localhost:8000", "http://192.168.1.5:8000", "http://127.0.0.1:8000/api"):
            with self.assertRaises(ValueError):
                validate_loopback_base_url(bad_url)
        self.assertEqual(validate_loopback_base_url("http://127.0.0.1:18102/"), "http://127.0.0.1:18102")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "mcp-repo"
            _init_sample_repo(repo)
            db = root / "mcp.sqlite3"
            async def idle_worker(_manager, stop, **_kwargs):
                await stop.wait()

            env_patch = {"PA_SESSION_TOKEN": "operator-fixture", "PA_MCP_TOKEN": "mcp-fixture",
                         "PA_PORT": "18102", "PA_WSL_WORKER_DISTRO": "fixture",
                         "PA_WSL_WORKER_USER": "worker", "PA_WSL_CLAUDE_ENABLED": "1", "PA_DB_PATH": str(db), "PA_WIN_TRUSTED_DIRECT": "0"}
            with patch("os.environ", dict(os.environ) | env_patch), \
                 patch("core.worker_pool.run_worker", side_effect=idle_worker):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18102") as client:
                    hdr = {"Authorization": "Bearer operator-fixture", "Origin": "http://127.0.0.1:18102"}
                    proj = client.post("/projects", headers=hdr, json={"name": "McpProj", "path": str(repo)}).json()
                    client.put(f"/projects/{proj['id']}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                        "allowed_paths": ["src/app.py", "tests/test_app.py"],
                    })

                    clock_ticks = [0.0]

                    def fake_clock():
                        return clock_ticks[0]

                    def fake_sleep(dt):
                        clock_ticks[0] += dt

                    bridge = PAMcpBridge(
                        client, token="mcp-fixture", base_url="http://127.0.0.1:18102",
                        sleep_fn=fake_sleep, clock_fn=fake_clock,
                    )
                    init = bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                    self.assertEqual(init["result"]["serverInfo"]["name"], "personal-agent-mcp")
                    self.assertIsNone(bridge.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

                    listed = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                    tool_names = [t["name"] for t in listed["result"]["tools"]]
                    self.assertEqual(tool_names, [
                        "pa_list_projects", "pa_generate_plan", "pa_submit_task",
                        "pa_observe_task", "pa_wait_tasks", "pa_list_approvals",
                    ])
                    self.assertFalse(any("approve" in n or "decide" in n for n in tool_names))

                    projects_res = bridge.handle_message({
                        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "pa_list_projects", "arguments": {}},
                    })
                    self.assertFalse(projects_res["result"]["isError"])
                    self.assertEqual(json.loads(projects_res["result"]["content"][0]["text"])[0]["id"], proj["id"])

                    gen_res = bridge.handle_message({
                        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                        "params": {
                            "name": "pa_generate_plan",
                            "arguments": {"project_id": proj["id"], "title": "MCP task", "goal": "Update src/app.py"},
                        },
                    })
                    draft = json.loads(gen_res["result"]["content"][0]["text"])["draft"]

                    sub_res = bridge.handle_message({
                        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                        "params": {"name": "pa_submit_task", "arguments": draft},
                    })
                    task_id = json.loads(sub_res["result"]["content"][0]["text"])["id"]
                    mcp_headers = {"Authorization": "Bearer mcp-fixture"}
                    self.assertEqual(client.post(f"/tasks/{task_id}/approvals/fixture",
                                                 headers=mcp_headers, json={"decision": "approve"}).status_code, 403)
                    self.assertEqual(client.post("/api/memory/cloud/login", headers=mcp_headers).status_code, 403)

                    obs_res = bridge.handle_message({
                        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                        "params": {"name": "pa_observe_task", "arguments": {"task_id": task_id, "max_bytes": 2048}},
                    })
                    obs_payload = json.loads(obs_res["result"]["content"][0]["text"])
                    self.assertEqual(obs_payload["task_id"], task_id)

                    wait_res = bridge.handle_message({
                        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                        "params": {
                            "name": "pa_wait_tasks",
                            "arguments": {"task_ids": [task_id], "timeout_seconds": 0.4, "poll_interval": 0.2},
                        },
                    })
                    wait_payload = json.loads(wait_res["result"]["content"][0]["text"])
                    self.assertTrue(wait_payload["timed_out"])

                    app_res = bridge.handle_message({
                        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                        "params": {"name": "pa_list_approvals", "arguments": {}},
                    })
                    self.assertIn("Human approval must be performed in the UI", app_res["result"]["content"][0]["text"])

    def test_system_capabilities_endpoint_requires_operator_token_and_hides_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "caps.sqlite3"
            env_patch = {
                "PA_SESSION_TOKEN": "op-secret-caps",
                "PA_MCP_TOKEN": "mcp-secret-caps",
                "PA_PORT": "18103",
                "PA_DB_PATH": str(db),
                "PA_MODEL_API_KEY": "sk-secret-model-key",
                "PA_MODEL_BASE_URL": "https://secret-upstream.invalid/v1",
                "PA_MODEL_NAME": "gpt-test",
                "PA_WSL_WORKER_DISTRO": "",
                "PA_WSL_WORKER_USER": "",
                "PA_CSV_WORKER_PROJECTS": "{}",
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            with patch("os.environ", dict(os.environ) | env_patch):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18103") as client:
                    self.assertEqual(client.get("/system/capabilities").status_code, 401)
                    self.assertEqual(
                        client.get("/system/capabilities", headers={"Authorization": "Bearer mcp-secret-caps"}).status_code,
                        403,
                    )
                    resp = client.get(
                        "/system/capabilities",
                        headers={"Authorization": "Bearer op-secret-caps", "Origin": "http://127.0.0.1:18103"},
                    )
                    self.assertEqual(resp.status_code, 200)
                    body = resp.json()
                    self.assertEqual(body["available_engines"], [])
                    self.assertEqual(body["coding_engines"], [])
                    self.assertEqual(body["review_engines"], [])
                    self.assertEqual(body["default_coding_order"], [])
                    self.assertTrue(body["model_configured"])
                    self.assertTrue(body["mcp_enabled"])
                    self.assertEqual(body["observe_defaults"]["default_max_bytes"], 8192)
                    serialized = json.dumps(body)
                    self.assertNotIn("secret", serialized)
                    self.assertNotIn("sk-", serialized)
                    self.assertNotIn("secret-upstream.invalid", serialized)

                with patch.dict("os.environ", {
                    "PA_WSL_WORKER_DISTRO": "fixture", "PA_WSL_WORKER_USER": "fixture",
                    "PA_WSL_CLAUDE_ENABLED": "1", "PA_CODING_ENGINES": "codex",
                    "PA_REVIEW_ENGINES": "claude_code,codex", "PA_WIN_TRUSTED_DIRECT": "0",
                }):
                    app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18103") as client:
                    body = client.get("/system/capabilities", headers={
                        "Authorization": "Bearer op-secret-caps",
                    }).json()
                    self.assertTrue(body["worker_configured"])
                    self.assertEqual(body["coding_engines"], ["codex"])
                    self.assertEqual(body["review_engines"], ["claude_code"])


if __name__ == "__main__":
    unittest.main()
