import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.agent_router import AgentRouter, RoutePolicy
from core.api import create_app
from core.codex_adapter import CleanupUnconfirmed
from core.external_review_adapter import ExternalReviewAdapter
from core.git_snapshot import SourceFile
from core.worker_runtime import _load_readonly_review_files
from core.wsl_external_review import PI_READONLY_TOOLS, agy_result, pi_result, review_command


def stream(*events):
    return b"\n".join(json.dumps(event).encode() for event in events)


class ExternalReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_reject_unsafe_or_incomplete_agy_streams(self):
        result = {"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {"output_tokens": 7}}}
        start = {"event": "init", "init": {"tools": []}}
        self.assertEqual(agy_result(stream(start, result)), ("ok", {"output_tokens": 7}))
        with self.assertRaises(ValueError):
            agy_result(stream({"event": "init", "init": {"tools": ["run_command"]}}, result))
        with self.assertRaises(ValueError):
            agy_result(stream({"event": "init", "init": {"tools": ["manage_task"]}}, result))
        with self.assertRaises(ValueError):
            agy_result(stream(start, {"event": "step_update", "step_update": {"step_type": "tool"}}, result))
        with self.assertRaises(ValueError):
            agy_result(stream(start, {"event": "tool_call", "name": "run_command"}, result))
        with self.assertRaises(ValueError):
            agy_result(stream(result))

    def test_reject_unsafe_or_incomplete_pi_streams(self):
        answer = {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "ok"}],
            "usage": {"input": 24, "cacheRead": 8, "output": 7},
        }}
        end = {"type": "agent_end", "willRetry": False}
        self.assertEqual(pi_result(stream(answer, end)), ("ok", {
            "input_tokens": 24, "cached_input_tokens": 8, "output_tokens": 7,
        }))
        prior_tool_turn = {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop",
            "content": [{"type": "toolCall", "name": "bash", "arguments": {"command": "id"}}],
        }}
        with self.assertRaises(ValueError):
            pi_result(stream(prior_tool_turn, answer, end))
        with self.assertRaises(ValueError):
            pi_result(stream(answer, {"type": "tool_execution_start"}, end))
        with self.assertRaises(ValueError):
            pi_result(stream(answer, end, {"type": "agent_settled", "aborted": True}))
        with self.assertRaises(ValueError):
            pi_result(stream(answer, {"type": "agent_end", "willRetry": True}))

    async def test_host_uses_review_only_framed_transport(self):
        adapter = ExternalReviewAdapter("pi", "fixture", "fixture", expected_version="1.2.3")
        adapter.command = (sys.executable, "-c", """
import json, sys
if sys.argv[-1] == '--probe':
    print(json.dumps({'uid': 1000, 'version': '1.2.3', 'protocol': 'pa-extern-review-v1'}))
else:
    assert sys.argv[-1] == '--review'
    size = int.from_bytes(sys.stdin.buffer.read(8), 'big')
    evidence = json.loads(sys.stdin.buffer.read(size))
    print(json.dumps({'text': evidence['candidate_id'] + evidence['diff'], 'usage': {'input_tokens': 5}}))
""")
        self.assertEqual((await adapter.probe())["version"], "1.2.3")
        report = await adapter.review_candidate({"candidate_id": "c1", "diff": "修改\n"})
        self.assertEqual(report.text, "c1修改\n")
        self.assertEqual(report.usage, {"input_tokens": 5})
        self.assertFalse(hasattr(adapter, "execute_attempt"))

    def test_review_policy_does_not_route_evidence_without_project_grant(self):
        reviewers = {"agy": object(), "pi": object()}
        router = AgentRouter([], review_adapters=reviewers,
                             policy=RoutePolicy(review_order=("agy", "pi")),
                             review_project_grants={"agy": frozenset({"a"}), "pi": frozenset({"b"})})
        self.assertEqual(router.configured_role_engines(), ([], ["agy", "pi"]))
        self.assertEqual(router.effective_review_order("a"), ["agy"])
        self.assertEqual(router.review_candidates("a", preferred_engine="pi", engine_mode="lock"), [])
        self.assertEqual(router.review_candidates("b", preferred_engine="pi", engine_mode="lock"), [("pi", reviewers["pi"])])
        self.assertEqual(router.review_candidates("b", coding_executor="pi"), [])
        self.assertEqual(router.review_candidates("unauthorized"), [])

    def test_capabilities_publish_only_successful_enabled_review_probes(self):
        async def probe(adapter):
            if adapter.engine_id == "agy":
                await asyncio.sleep(10)
            return {"version": adapter.expected_version}

        async def verify_synthetic_review(adapter):
            if adapter.engine_id == "agy":
                raise ValueError("fixture agy exposed tools")

        with TemporaryDirectory() as temp, patch.object(os, "environ", os.environ | {
            "PA_SESSION_TOKEN": "fixture", "PA_PORT": "18207", "PA_DB_PATH": str(Path(temp) / "db.sqlite3"),
            "PA_WSL_WORKER_DISTRO": "fixture", "PA_WSL_WORKER_USER": "fixture", "PA_CSV_WORKER_PROJECTS": "{}",
            "PA_WSL_CLAUDE_ENABLED": "0", "PA_WSL_PI_VERSION": "1.2.3", "PA_WSL_AGY_VERSION": "4.5.6",
            "PA_CODING_ENGINES": "codex,pi", "PA_REVIEW_ENGINES": "agy,pi",
            "PA_REVIEW_CLI_PROJECTS": '{"pi":[" placeholder "],"agy":["project-a"]}',
            "PA_REVIEW_PROBE_TIMEOUT_SECONDS": "2",
            "PA_WIN_TRUSTED_DIRECT": "0",
        }), patch.object(ExternalReviewAdapter, "probe", probe), patch.object(
            ExternalReviewAdapter, "verify_synthetic_review", verify_synthetic_review,
        ):
            repo_dir = Path(temp) / "repo"
            repo_dir.mkdir()
            subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
            (repo_dir / "app.py").write_text("x = 1\n", encoding="utf-8")
            hdr = {"Authorization": "Bearer fixture", "Origin": "http://127.0.0.1:18207"}
            with TestClient(create_app(), base_url="http://127.0.0.1:18207") as client:
                response = client.get("/system/capabilities", headers=hdr)
                self.assertEqual(response.status_code, 200)
                capabilities = response.json()
                self.assertEqual(capabilities["coding_engines"], ["codex"])
                self.assertEqual(capabilities["review_engines"], ["pi"])
                self.assertEqual(capabilities["review_cli_projects"], {"pi": ["placeholder"]})
                p_unauth_resp = client.post("/projects", headers=hdr, json={"name": "Unauth", "path": str(repo_dir)})
                self.assertEqual(p_unauth_resp.status_code, 200, p_unauth_resp.text)
                p_unauth = p_unauth_resp.json()
                cfg_resp = client.put(f"/projects/{p_unauth['id']}/config", headers=hdr, json={
                    "base_ref": "refs/heads/main",
                    "test_command": ["python3", "-B", "-m", "unittest"],
                    "allowed_paths": ["app.py"],
                    "review_engine": "pi",
                })
                self.assertEqual(cfg_resp.status_code, 422)

    def test_startup_probe_does_not_swallow_cleanup_unconfirmed(self):
        async def probe(adapter):
            return {"version": adapter.expected_version}

        async def verify_synthetic_review(adapter):
            raise CleanupUnconfirmed("fixture cleanup unconfirmed")

        with TemporaryDirectory() as temp, patch.object(os, "environ", os.environ | {
            "PA_SESSION_TOKEN": "fixture", "PA_PORT": "18208", "PA_DB_PATH": str(Path(temp) / "db.sqlite3"),
            "PA_WSL_WORKER_DISTRO": "fixture", "PA_WSL_WORKER_USER": "fixture", "PA_CSV_WORKER_PROJECTS": "{}",
            "PA_WSL_CLAUDE_ENABLED": "0", "PA_WSL_PI_VERSION": "1.2.3",
            "PA_REVIEW_CLI_PROJECTS": '{"pi":["project-b"]}',
            "PA_WIN_TRUSTED_DIRECT": "0",
        }), patch.object(ExternalReviewAdapter, "probe", probe), patch.object(
            ExternalReviewAdapter, "verify_synthetic_review", verify_synthetic_review,
        ):
            with self.assertRaises(CleanupUnconfirmed):
                with TestClient(create_app(), base_url="http://127.0.0.1:18208"):
                    pass

    async def test_pi_readonly_tool_review_command_audit_and_agy_fail_closed(self):
        # agy must fail closed for readonly_tools
        with self.assertRaises(ValueError):
            ExternalReviewAdapter("agy", "fixture", "fixture", readonly_tools=True)
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                review_command("agy", {"model": "gemini-2.5", "api_key": "k"}, Path(tmp), "p", readonly_tools=True)
            cmd, _env, _req = review_command(
                "pi",
                {"model": "gpt-5", "api_key": "k", "base_url": "https://api.example.com/v1"},
                Path(tmp),
                "p",
                readonly_tools=True,
            )
            self.assertNotIn("--no-tools", cmd)
            self.assertEqual(cmd[cmd.index("--tools") + 1], "find,grep,ls,read")
            self.assertIn("--no-mcp", cmd)
            self.assertIn("--no-extensions", cmd)
            self.assertIn("--no-approve", cmd)

        # Pi stream audit in read-only tool mode
        read_turn = {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "toolUse",
            "content": [{"type": "toolCall", "name": "read", "arguments": {"path": "calc.py"}}],
            "usage": {"input": 10, "output": 5},
        }}
        exec_read = {"type": "tool_execution_start", "toolName": "read"}
        tool_res = {"type": "message_end", "message": {"role": "toolResult", "toolName": "read", "content": []}}
        final_turn = {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "stop",
            "content": [{"type": "text", "text": '{"verdict":"pass"}'}],
            "usage": {"input": 20, "cacheRead": 4, "output": 6},
        }}
        end = {"type": "agent_end", "willRetry": False}

        text, usage = pi_result(
            stream(read_turn, exec_read, tool_res, final_turn, end),
            allowed_tools=PI_READONLY_TOOLS,
        )
        self.assertEqual(text, '{"verdict":"pass"}')
        self.assertEqual(usage, {"input_tokens": 30, "cached_input_tokens": 4, "output_tokens": 11})

        # Unapproved tool (bash) must be rejected even in read-only tool mode
        bash_turn = {"type": "message_end", "message": {
            "role": "assistant", "stopReason": "toolUse",
            "content": [{"type": "toolCall", "name": "bash", "arguments": {"command": "id"}}],
        }}
        with self.assertRaises(ValueError):
            pi_result(stream(bash_turn, final_turn, end), allowed_tools=PI_READONLY_TOOLS)
        with self.assertRaises(ValueError):
            pi_result(stream({"type": "tool_execution_start", "toolName": "edit"}, final_turn, end),
                      allowed_tools=PI_READONLY_TOOLS)
        with self.assertRaises(ValueError):
            pi_result(stream(read_turn, read_turn, final_turn, end),
                      allowed_tools=PI_READONLY_TOOLS, max_tool_calls=1)

        # Synthetic verification sends --readonly-tools and readonly_files
        adapter = ExternalReviewAdapter("pi", "fixture", "fixture", expected_version="1.5.0", readonly_tools=True)
        adapter.command = (sys.executable, "-c", """
import json, sys
assert sys.argv[-2:] == ['--review', '--readonly-tools']
size = int.from_bytes(sys.stdin.buffer.read(8), 'big')
payload = json.loads(sys.stdin.buffer.read(size))
assert 'calc.py' in payload['readonly_files']
verdict = json.dumps({'candidate_id': payload['candidate_id'], 'verdict': 'pass', 'reason': 'ro ok'})
print(json.dumps({'text': verdict, 'usage': {'input_tokens': 9}}))
""")
        out = await adapter.verify_synthetic_review()
        self.assertEqual(out.usage, {"input_tokens": 9})

    def test_load_readonly_review_files_exports_only_approved_candidate_files(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            (repo / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            (repo / "helper.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "secret.env").write_text("KEY=supersecret\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)
            commit = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
            ).stdout.strip()
            exported = _load_readonly_review_files(
                {"candidate_store": str(repo), "candidate": commit},
                {"allowed_paths": ["app.py", "helper.py"]},
                {"target_files": ["app.py"]},
            )
            self.assertIsNotNone(exported)
            self.assertEqual([f.path for f in exported], ["app.py", "helper.py"])
            self.assertNotIn("secret.env", [f.path for f in exported])
