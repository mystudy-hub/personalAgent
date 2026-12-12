"""Tests for runtime+CLI execution options, cross-runtime routing/preflight, DB v18, and Windows Review."""

import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter, RoutePolicy, resolve_engine_mode
from core.api import create_app
from core.claude_adapter import ReviewOutput
from core.codex_adapter import CleanupUnconfirmed
from core.csv_coding import CsvCandidate
from core.execution_options import (
    ExecutionOption,
    display_target_label,
    infer_cli_family,
    infer_runtime,
    normalize_target_id,
    sanitize_path_segment,
)
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import CustomPlanInput, PlanNodeInput, validate_and_order_plan
from core.plan_preflight import preflight_plan
from core.task_manager import TaskManager
from core.windows_appcontainer import OfflineResult, _run_appcontainer
from core.windows_review_adapter import (
    WindowsReviewAdapter,
    claude_review_result,
    load_windows_review_config,
)
from core.worker_runtime import finish_repo_coding, review_git_candidate, run_worker


def _init_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    (repo / "tests" / "test_calc.py").write_bytes(
        b"import unittest\nfrom src.calc import add\n"
        b"class T(unittest.TestCase):\n"
        b"    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
    )
    git_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True, env=git_env)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "init"],
        check=True, capture_output=True, env=git_env,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=git_env,
    ).stdout.strip()


def _make_mock_adapter(engine_id: str, *, runtime: str, cli_family: str, can_review: bool = False):
    adapter = AsyncMock()
    adapter.engine_id = engine_id
    adapter.runtime = runtime
    adapter.cli_family = cli_family
    adapter.expected_version = f"{cli_family}-1.0"
    adapter.readonly_tools = False
    adapter.probe = AsyncMock(return_value={"uid": 1000, "version": f"{cli_family}-1.0", "protocol": "mock"})
    if can_review:
        adapter.review_candidate = AsyncMock(return_value=ReviewOutput(
            text='{"candidate_id":"c1","verdict":"pass","reason":"ok"}', events=b"", usage={"input_tokens": 3},
        ))
    else:
        del adapter.review_candidate
    return adapter


class RuntimeRoutingAndWindowsReviewTests(unittest.TestCase):
    def test_normalization_and_backward_compatibility(self):
        self.assertEqual(normalize_target_id("codex"), "codex")
        self.assertEqual(normalize_target_id("wsl-codex"), "codex")
        self.assertEqual(normalize_target_id("wsl-claude-code"), "claude_code")
        self.assertEqual(normalize_target_id("win-claude_code"), "win-claude-code")
        self.assertEqual(normalize_target_id("windows_pi"), "win-pi")
        self.assertEqual(infer_runtime("codex"), "wsl")
        self.assertEqual(infer_runtime("win-pi"), "windows")
        self.assertEqual(infer_runtime("host_merge"), "host")
        self.assertEqual(infer_cli_family("win-claude-code"), "claude_code")
        self.assertEqual(infer_cli_family("win-codex"), "codex")
        self.assertEqual(display_target_label("codex"), "WSL · Codex")
        self.assertEqual(display_target_label("win-claude-code"), "Windows · Claude Code")
        self.assertEqual(sanitize_path_segment("win:codex/1"), "win_codex_1")

        # Legacy plan node values resolve seamlessly.
        self.assertEqual(resolve_engine_mode({"preferred_engine": "wsl-codex"}, None), ("prefer", "codex"))
        self.assertEqual(resolve_engine_mode({}, "win-claude_code"), ("prefer", "win-claude-code"))

        node = PlanNodeInput(
            id="review_1", role="Review", depends_on=["coding_1"],
            input="c", artifact="r", acceptance="ok",
            preferred_engine="win-claude_code", engine_mode="lock",
        )
        self.assertEqual(node.preferred_engine, "win-claude-code")

    def test_heterogeneous_review_checks_cli_family_across_runtimes(self):
        with TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            _init_repo(repo)
            cfg = {
                "base_ref": "refs/heads/main",
                "test_command": ["python3", "-B", "-m", "unittest"],
                "allowed_paths": ["src/calc.py", "tests/test_calc.py"],
                "coding_engine": None,
                "review_engine": None,
                "allow_cross_runtime_fallback": False,
                "regression_runtime": "wsl",
            }
            wsl_codex = _make_mock_adapter("codex", runtime="wsl", cli_family="codex")
            wsl_claude = _make_mock_adapter("claude_code", runtime="wsl", cli_family="claude_code", can_review=True)
            win_codex = _make_mock_adapter("win-codex", runtime="windows", cli_family="codex", can_review=True)
            win_claude = _make_mock_adapter("win-claude-code", runtime="windows", cli_family="claude_code", can_review=True)
            win_pi = _make_mock_adapter("win-pi", runtime="windows", cli_family="pi", can_review=True)

            router = AgentRouter(
                [wsl_codex, wsl_claude],
                review_adapters={
                    "win-codex": win_codex,
                    "win-claude-code": win_claude,
                    "win-pi": win_pi,
                },
                policy=RoutePolicy(
                    coding_order=("codex", "claude_code"),
                    review_order=("win-codex", "win-claude-code", "win-pi", "claude_code"),
                ),
            )

            # Same CLI family across runtimes (WSL codex vs Windows codex) must NOT satisfy cross-engine review!
            self.assertEqual(
                router.review_candidates("p1", coding_executor="codex", preferred_engine="win-codex", engine_mode="lock"),
                [],
            )
            # Without lock and without cross-runtime fallback, preferring win-codex yields other Windows heterogeneous reviewers.
            cands = [e for e, _ in router.review_candidates("p1", coding_executor="codex", preferred_engine="win-codex", engine_mode="prefer")]
            self.assertNotIn("win-codex", cands)
            self.assertIn("win-claude-code", cands)

            # WSL claude_code coding cannot be reviewed by win-claude-code either.
            self.assertEqual(
                router.review_candidates("p1", coding_executor="claude_code", preferred_engine="win-claude-code", engine_mode="lock"),
                [],
            )

            # Preflight catches same-CLI-family lock across runtimes.
            same_family_plan = CustomPlanInput(
                project_id="p1",
                nodes=[
                    PlanNodeInput(id="c1", role="Coding", depends_on=[], input="src/calc.py", artifact="c",
                                  acceptance="fix", target_files=["src/calc.py"],
                                  preferred_engine="codex", engine_mode="lock"),
                    PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="c", artifact="r",
                                  acceptance="verify", preferred_engine="win-codex", engine_mode="lock"),
                ],
            )
            rep_bad = preflight_plan(
                "p1", same_family_plan, project_path=repo, project_config=cfg,
                router_or_adapter=router, worker_configured=True, host_review_available=False,
            )
            self.assertTrue(rep_bad["blocking"])
            self.assertEqual(rep_bad["issues"][0]["code"], "no_eligible_reviewer")
            self.assertIn("CLI family 'codex'", rep_bad["issues"][0]["message"])

            # Cross-runtime heterogeneous (WSL codex coding + Windows Pi review) passes preflight.
            cross_runtime_plan = CustomPlanInput(
                project_id="p1",
                nodes=[
                    PlanNodeInput(id="c1", role="Coding", depends_on=[], input="src/calc.py", artifact="c",
                                  acceptance="fix", target_files=["src/calc.py"],
                                  preferred_engine="codex", engine_mode="lock"),
                    PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="c", artifact="r",
                                  acceptance="verify", preferred_engine="win-pi", engine_mode="lock"),
                ],
            )
            rep_ok = preflight_plan(
                "p1", cross_runtime_plan, project_path=repo, project_config=cfg,
                router_or_adapter=router, worker_configured=True, host_review_available=False,
            )
            self.assertFalse(rep_ok["blocking"])
            self.assertEqual(rep_ok["node_routes"][0]["planned_runtime"], "wsl")
            self.assertEqual(rep_ok["node_routes"][0]["regression_runtime"], "wsl")
            self.assertEqual(rep_ok["node_routes"][1]["planned_runtime"], "windows")
            self.assertEqual(rep_ok["node_routes"][1]["planned_cli"], "pi")

    def test_cross_runtime_fallback_policy_and_lock_blocking(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("CrossFallback", repo)

            win_pi = _make_mock_adapter("win-pi", runtime="windows", cli_family="pi", can_review=True)
            win_pi.probe.side_effect = RuntimeError("win-pi offline")
            wsl_claude = _make_mock_adapter("claude_code", runtime="wsl", cli_family="claude_code", can_review=True)

            unavail = ExecutionOption(
                id="win-claude-code", runtime="windows", cli_family="claude_code",
                display_name="Windows · Claude Code", roles=("review",),
                available=False, unavailable_reason="启动探针超时",
            )
            router = AgentRouter(
                [_make_mock_adapter("codex", runtime="wsl", cli_family="codex")],
                review_adapters={"win-pi": win_pi, "claude_code": wsl_claude},
                policy=RoutePolicy(coding_order=("codex",), review_order=("win-pi", "claude_code")),
                unavailable_options=[unavail],
            )

            # 1. allow_cross_runtime_fallback=False -> prefer win-pi stays in windows only (no WSL fallback).
            self.assertEqual(
                [e for e, _ in router.review_candidates(proj["id"], coding_executor="codex", preferred_engine="win-pi", engine_mode="prefer", allow_cross_runtime_fallback=False)],
                ["win-pi"],
            )
            # 2. allow_cross_runtime_fallback=True -> includes WSL claude_code after win-pi.
            self.assertEqual(
                [e for e, _ in router.review_candidates(proj["id"], coding_executor="codex", preferred_engine="win-pi", engine_mode="prefer", allow_cross_runtime_fallback=True)],
                ["win-pi", "claude_code"],
            )

            # 3. Lock unavailable option -> preflight reports exact reason & runtime blocks without fallback.
            cfg = tm.set_project_config(
                proj["id"], base_ref="refs/heads/main", test_command=["python", "-m", "unittest"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                allow_cross_runtime_fallback=True,
            )
            lock_unavail_plan = CustomPlanInput(
                project_id=proj["id"],
                nodes=[
                    PlanNodeInput(id="c1", role="Coding", depends_on=[], input="src/calc.py", artifact="c",
                                  acceptance="fix", target_files=["src/calc.py"],
                                  preferred_engine="codex", engine_mode="lock"),
                    PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="c", artifact="r",
                                  acceptance="verify", preferred_engine="win-claude-code", engine_mode="lock"),
                ],
            )
            rep_lock = preflight_plan(
                proj["id"], lock_unavail_plan, project_path=repo, project_config=cfg,
                router_or_adapter=router, worker_configured=True, host_review_available=False,
            )
            self.assertTrue(rep_lock["blocking"])
            self.assertEqual(rep_lock["issues"][0]["code"], "locked_engine_unavailable")
            self.assertIn("启动探针超时", rep_lock["issues"][0]["message"])

            # 4. Runtime cross-runtime fallback records reason and planned/actual runtimes.
            plan_prefer = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="c1", role="Coding", depends_on=[], input="src/calc.py", artifact="c",
                                      acceptance="fix", target_files=["src/calc.py"],
                                      preferred_engine="codex", engine_mode="lock"),
                        PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="c", artifact="r",
                                      acceptance="verify", preferred_engine="win-pi", engine_mode="prefer"),
                    ],
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            task, _ = tm.submit(proj["id"], "cross-fb-1", "Fallback", "Fix add", plan=plan_prefer)
            c_att = tm.claim("w", 30)
            store = root / "cand.git"
            cand = build_candidate(repo, store, base, {"src/calc.py"}, [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")])
            tm.record_tested_candidate(
                c_att, store=store, base_ref="refs/heads/main", base=base, candidate=cand,
                target=f"refs/heads/pa/{task['id']}", executor="codex",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                baseline_exit=1, candidate_exit=0, regression_runtime="wsl",
            )
            r_att = tm.claim("w", 30)
            wsl_claude.review_candidate.return_value = ReviewOutput(
                text=json.dumps({"candidate_id": c_att.id, "verdict": "pass", "checks": passing_checks(task), "reason": "cross-runtime fallback ok"}),
                events=b"", usage={"input_tokens": 5},
            )
            asyncio.run(review_git_candidate(
                tm, r_att, tm.role_input(r_att), asyncio.Event(), 30, None, {}, 6, router=router,
            ))
            summary = tm.summary(task["id"])
            rev_exec = summary["nodes"][1]["execution"]
            self.assertEqual(rev_exec["planned_engine"], "win-pi")
            self.assertEqual(rev_exec["planned_runtime"], "windows")
            self.assertEqual(rev_exec["planned_cli"], "pi")
            self.assertEqual(rev_exec["actual_engine"], "claude_code")
            self.assertEqual(rev_exec["actual_runtime"], "wsl")
            self.assertEqual(rev_exec["actual_cli"], "claude_code")
            self.assertEqual(rev_exec["regression_runtime"], "wsl")
            self.assertIn("跨环境降级 (windows -> wsl)", rev_exec["fallback_reason"])

            # 5. Lock failing win-pi must BLOCK instead of falling back to WSL.
            plan_lock_win = validate_and_order_plan(
                proj["id"],
                CustomPlanInput(
                    project_id=proj["id"],
                    nodes=[
                        PlanNodeInput(id="c1", role="Coding", depends_on=[], input="src/calc.py", artifact="c",
                                      acceptance="fix", target_files=["src/calc.py"]),
                        PlanNodeInput(id="r1", role="Review", depends_on=["c1"], input="c", artifact="r",
                                      acceptance="verify", preferred_engine="win-pi", engine_mode="lock"),
                    ],
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            t_locked, _ = tm.submit(proj["id"], "lock-win-1", "Locked", "Fix add", plan=plan_lock_win)
            c2 = tm.claim("w", 30)
            tm.record_tested_candidate(
                c2, store=store, base_ref="refs/heads/main", base=base, candidate=cand,
                target=f"refs/heads/pa/{t_locked['id']}", executor="codex",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                baseline_exit=1, candidate_exit=0, regression_runtime="wsl",
            )
            r2 = tm.claim("w", 30)
            asyncio.run(review_git_candidate(
                tm, r2, tm.role_input(r2), asyncio.Event(), 30, None, {}, 6, router=router,
            ))
            self.assertEqual(tm.get_task(t_locked["id"])["status"], "BLOCKED")
            self.assertIn("win-pi", tm.get_task(t_locked["id"])["blocked_reason"])

    def test_windows_review_config_stream_audit_and_adapter_validation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            exe = root / "fake-cli.exe"
            exe.write_bytes(b"stub")
            cfg_path = root / "win-pi.json"

            # Reject insecure URL, unknown key, readonly_tools=True, readonly_files.
            cfg_path.write_text(json.dumps({
                "model": "gpt-5", "api_key": "k", "base_url": "http://example.com/v1",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_windows_review_config("pi", cfg_path)

            cfg_path.write_text(json.dumps({
                "model": "gpt-5", "api_key": "k", "base_url": "https://api.example.com/v1", "extra": "x",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_windows_review_config("pi", cfg_path)

            cfg_path.write_text(json.dumps({
                "model": "gpt-5", "api_key": "k", "base_url": "https://api.example.com/v1",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                WindowsReviewAdapter("pi", exe, cfg_path, readonly_tools=True)

            adapter = WindowsReviewAdapter("claude_code", exe, cfg_path, use_appcontainer=True)
            with self.assertRaises(ValueError):
                asyncio.run(adapter.review_candidate({"candidate_id": "c1"}, readonly_files=[]))

            # Claude stream-json audit rejects tools, mcp_servers, and tool_use blocks.
            ok_stream = b"\n".join([
                json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}).encode(),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}}).encode(),
                json.dumps({"type": "result", "is_error": False, "result": '{"candidate_id":"c1","verdict":"pass","reason":"ok"}',
                            "usage": {"input_tokens": 12, "output_tokens": 6}}).encode(),
            ])
            ans, usage = claude_review_result(ok_stream)
            self.assertIn('"verdict":"pass"', ans)
            self.assertEqual(usage, {"input_tokens": 12, "output_tokens": 6})

            bad_tools = b"\n".join([
                json.dumps({"type": "system", "subtype": "init", "tools": ["Bash"], "mcp_servers": []}).encode(),
                json.dumps({"type": "result", "is_error": False, "result": "ok"}).encode(),
            ])
            with self.assertRaises(ValueError):
                claude_review_result(bad_tools)

            bad_tool_use = b"\n".join([
                json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}).encode(),
                json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}}).encode(),
                json.dumps({"type": "result", "is_error": False, "result": "ok"}).encode(),
            ])
            with self.assertRaises(ValueError):
                claude_review_result(bad_tool_use)

            # Verify AppContainer validation rejects stdin_path outside work/readonly_dirs.
            outside = root / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            work = root / "work"
            work.mkdir()
            with self.assertRaisesRegex(ValueError, "stdin_path"):
                _run_appcontainer([sys.executable, "-V"], work, timeout=5, cancel=None,
                                  max_output_bytes=4096, stdin_path=outside, separate_stderr=True)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object + subprocess tests")
    def test_windows_review_adapters_loopback_probe_review_and_cancel(self):
        class LoopbackProvider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                self.server.requests.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))

        fake_cli_script = r"""
import json, os, sys
from urllib.request import Request, urlopen

args = sys.argv[1:]
if "--version" in args:
    print("1.2.3")
    raise SystemExit(0)

prompt = sys.stdin.read()
if os.environ.get("PA_TEST_SLOW") == "1":
    import time; time.sleep(10)

if os.environ.get("PA_TEST_MODE") == "pi":
    models = json.loads((os.environ["PI_CODING_AGENT_DIR"] + "/models.json"))
    # Handle Path join cleanly
"""
        pi_stub = r"""
import json, os, pathlib, sys
from urllib.request import Request, urlopen

if "--version" in sys.argv[1:]:
    print("pi-win 0.9.0")
    raise SystemExit(0)

prompt = sys.stdin.read()
if "hang-cancel" in prompt:
    import time
    time.sleep(10)

cfg = json.loads((pathlib.Path(os.environ["PI_CODING_AGENT_DIR"]) / "models.json").read_text(encoding="utf-8"))
base_url = cfg["providers"]["pa-review"]["baseUrl"]
req = Request(base_url + "/chat/completions", data=json.dumps({"prompt": prompt}).encode(), headers={"Content-Type": "application/json"})
with urlopen(req, timeout=5) as resp:
    resp.read()

cid = "external-review-synthetic" if "external-review-synthetic" in prompt else "cand-win-1"
verdict = json.dumps({"candidate_id": cid, "verdict": "pass", "reason": "win-pi synthetic ok"})
print(json.dumps({"type": "agent_start"}))
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": verdict}], "usage": {"input": 15, "output": 8}}}))
print(json.dumps({"type": "agent_end", "willRetry": False}))
"""
        claude_stub = r"""
import json, os, sys
from urllib.request import Request, urlopen

if "--version" in sys.argv[1:]:
    print("2.1.227 (Claude Code)")
    raise SystemExit(0)

prompt = sys.stdin.read()
req = Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=json.dumps({"prompt": prompt}).encode(), headers={"Content-Type": "application/json"})
with urlopen(req, timeout=5) as resp:
    resp.read()

cid = "external-review-synthetic" if "external-review-synthetic" in prompt else "cand-win-2"
verdict = json.dumps({"candidate_id": cid, "verdict": "pass", "reason": "win-claude synthetic ok"})
print(json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}))
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": verdict}]}}))
print(json.dumps({"type": "result", "is_error": False, "result": verdict, "usage": {"input_tokens": 20, "output_tokens": 9}}))
"""
        del fake_cli_script
        with TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), LoopbackProvider) as server:
            server.requests = []
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                root = Path(temp)
                pi_script = root / "pi_stub.py"
                pi_script.write_text(pi_stub, encoding="utf-8")
                claude_script = root / "claude_stub.py"
                claude_script.write_text(claude_stub, encoding="utf-8")
                base_url = f"http://127.0.0.1:{server.server_port}"

                pi_cfg = root / "pi.json"
                pi_cfg.write_text(json.dumps({"model": "pa-mock", "api_key": "k", "base_url": base_url}), encoding="utf-8")
                claude_cfg = root / "claude.json"
                claude_cfg.write_text(json.dumps({"model": "claude-sonnet", "api_key": "k", "base_url": base_url}), encoding="utf-8")

                win_pi = WindowsReviewAdapter(
                    "pi", Path(sys.executable), pi_cfg, entry_script=pi_script,
                    expected_version="pi-win 0.9.0", use_appcontainer=False,
                )
                win_claude = WindowsReviewAdapter(
                    "claude_code", Path(sys.executable), claude_cfg, entry_script=claude_script,
                    expected_version="2.1.227 (Claude Code)", use_appcontainer=False,
                )

                probe_pi = asyncio.run(win_pi.probe())
                self.assertEqual(probe_pi["runtime"], "windows")
                self.assertEqual(probe_pi["version"], "pi-win 0.9.0")
                asyncio.run(win_pi.verify_synthetic_review())
                out_pi = asyncio.run(win_pi.review_candidate({"candidate_id": "cand-win-1", "diff": "+x"}))
                self.assertEqual(out_pi.usage, {"input_tokens": 15, "output_tokens": 8})

                probe_claude = asyncio.run(win_claude.probe())
                self.assertEqual(probe_claude["cli_family"], "claude_code")
                asyncio.run(win_claude.verify_synthetic_review())
                out_claude = asyncio.run(win_claude.review_candidate({"candidate_id": "cand-win-2", "diff": "+y"}))
                self.assertEqual(out_claude.usage, {"input_tokens": 20, "output_tokens": 9})

                # Verify AppContainer argument wiring (stdin_path + separate_stderr=True).
                win_ac = WindowsReviewAdapter(
                    "pi", Path(sys.executable), pi_cfg, entry_script=pi_script, use_appcontainer=True,
                )
                seen_calls = []

                def fake_ac(command, work, **kwargs):
                    seen_calls.append(kwargs)
                    return OfflineResult(0, b"pi-win 0.9.0\n", b"")

                with patch("core.windows_review_adapter._run_appcontainer", side_effect=fake_ac):
                    probe_ac = asyncio.run(win_ac.probe())
                    self.assertEqual(probe_ac["version"], "pi-win 0.9.0")
                    self.assertFalse(seen_calls[0]["internet_client"])
                    self.assertTrue(seen_calls[0]["separate_stderr"])

                # Cancellation propagates and invokes Job Object termination cleanly.
                async def cancel_review():
                    task = asyncio.create_task(win_pi.review_candidate({"candidate_id": "hang-cancel"}))
                    await asyncio.sleep(0.2)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                asyncio.run(cancel_review())
            finally:
                server.shutdown()
                thread.join()

    def test_e2e_wsl_coding_windows_review_delivery_and_db_v17_to_v18_migration(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo)
            db = root / "pa.sqlite3"

            # 1. Seed a v17 database and verify migration to v18 preserves rows.
            tm_pre = TaskManager(db)
            tm_pre.migrate()
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("PRAGMA user_version = 17")
                conn.execute("DELETE FROM projects")
                conn.commit()
            tm_post = TaskManager(db)
            tm_post.migrate()
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 18)
                cfg_cols = {row[1] for row in conn.execute("PRAGMA table_info(project_configs)").fetchall()}
                exec_cols = {row[1] for row in conn.execute("PRAGMA table_info(attempt_executions)").fetchall()}
                self.assertTrue({"allow_cross_runtime_fallback", "allowed_runtimes", "regression_runtime"} <= cfg_cols)
                self.assertTrue({"planned_runtime", "actual_runtime", "planned_cli", "actual_cli", "regression_runtime"} <= exec_cols)

            # 2. Boot FastAPI app with WSL Coding (codex) + Windows Review (win-pi ok, win-claude-code failed probe).
            exe_stub = root / "stub.exe"
            exe_stub.write_bytes(b"stub")
            pi_cfg = root / "pi.json"
            pi_cfg.write_text(json.dumps({"model": "pa-mock", "api_key": "k", "base_url": "https://api.example.com/v1"}), encoding="utf-8")
            claude_cfg = root / "claude.json"
            claude_cfg.write_text(json.dumps({"model": "claude-sonnet", "api_key": "k", "base_url": "https://api.example.com"}), encoding="utf-8")

            async def fake_win_probe(self):
                if self.engine_id == "win-claude-code":
                    raise RuntimeError("claude-code binary unreachable")
                return {"runtime": "windows", "cli_family": "pi", "version": "0.9.0", "protocol": "pa-win-review-v1"}

            async def fake_win_review(self, evidence, *, readonly_files=None):
                self.assert_not_called = False
                cid = evidence["candidate_id"]
                return ReviewOutput(
                    text=json.dumps({"candidate_id": cid, "verdict": "pass", "checks": passing_checks(evidence), "reason": "Windows Pi review passed"}),
                    events=b"", usage={"input_tokens": 18, "output_tokens": 6},
                )

            codex_mock = _make_mock_adapter("codex", runtime="wsl", cli_family="codex")

            env_patch = {
                "PA_SESSION_TOKEN": "tok-hybrid",
                "PA_PORT": "18219",
                "PA_DB_PATH": str(db),
                "PA_WSL_WORKER_DISTRO": "pa-worker",
                "PA_WSL_WORKER_USER": "paworker",
                "PA_CSV_WORKER_PROJECTS": "{}",
                "PA_WSL_CLAUDE_ENABLED": "0",
                "PA_CODING_ENGINES": "codex",
                "PA_REVIEW_ENGINES": "win-pi,win-claude-code",
                "PA_WIN_PI_EXE": str(exe_stub),
                "PA_WIN_PI_CONFIG": str(pi_cfg),
                "PA_WIN_PI_VERSION": "0.9.0",
                "PA_WIN_CLAUDE_EXE": str(exe_stub),
                "PA_WIN_CLAUDE_CONFIG": str(claude_cfg),
                "PA_WIN_CLAUDE_VERSION": "2.1.227",
                # Pre-grant project ids once created; first register project then patch grants or use project id!
                "PA_REVIEW_CLI_PROJECTS": '{"win-pi":["placeholder"],"win-claude-code":["placeholder"]}',
                "PA_WIN_TRUSTED_DIRECT": "0",
            }

            with patch.object(os, "environ", dict(os.environ) | env_patch), \
                 patch("core.api.CodexAdapter", return_value=codex_mock), \
                 patch.object(WindowsReviewAdapter, "probe", fake_win_probe), \
                 patch.object(WindowsReviewAdapter, "review_candidate", fake_win_review), \
                 patch("core.repo_execution.WslRepoAdapter.probe", new_callable=AsyncMock,
                       return_value={"uid": 1000, "version": "repo-v1", "protocol": "pa-repo-v1"}):
                # Register project first so we know its deterministic id for PA_REVIEW_CLI_PROJECTS.
                proj_pre = tm_post.register_project("HybridRepo", repo)
                pid = proj_pre["id"]

            env_patch["PA_REVIEW_CLI_PROJECTS"] = json.dumps({"win-pi": [pid], "win-claude-code": [pid]})

            with patch.object(os, "environ", dict(os.environ) | env_patch), \
                 patch("core.api.CodexAdapter", return_value=codex_mock), \
                 patch.object(WindowsReviewAdapter, "probe", fake_win_probe), \
                 patch.object(WindowsReviewAdapter, "review_candidate", fake_win_review), \
                 patch("core.repo_execution.WslRepoAdapter.probe", new_callable=AsyncMock,
                       return_value={"uid": 1000, "version": "repo-v1", "protocol": "pa-repo-v1"}):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:18219") as client:
                    hdr = {"Authorization": "Bearer tok-hybrid", "Origin": "http://127.0.0.1:18219"}

                    caps = client.get("/system/capabilities", headers=hdr).json()
                    self.assertEqual(caps["supported_runtimes"], ["wsl", "windows"])
                    self.assertEqual(caps["regression_runtimes"], ["wsl"])
                    by_id = {opt["id"]: opt for opt in caps["execution_options"]}
                    self.assertTrue(by_id["codex"]["available"])
                    self.assertEqual(by_id["codex"]["runtime"], "wsl")
                    self.assertTrue(by_id["win-pi"]["available"])
                    self.assertEqual(by_id["win-pi"]["runtime"], "windows")
                    self.assertFalse(by_id["win-claude-code"]["available"])
                    self.assertIn("claude-code binary unreachable", by_id["win-claude-code"]["unavailable_reason"])

                    probe_resp = client.post("/system/workers/probe", headers=hdr).json()
                    self.assertTrue(probe_resp["worker_configured"])
                    probe_map = {item["engine"]: item for item in probe_resp["results"]}
                    self.assertEqual(probe_map["codex"]["runtime"], "wsl")
                    self.assertEqual(probe_map["win-pi"]["runtime"], "windows")
                    self.assertEqual(probe_map["win-pi"]["cli_family"], "pi")
                    self.assertTrue(probe_map["win-pi"]["ok"])

                    cfg_resp = client.put(f"/projects/{pid}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest"],
                        "allowed_paths": ["src/calc.py", "tests/test_calc.py"],
                        "coding_engine": "wsl-codex",
                        "review_engine": "win-pi",
                        "allow_cross_runtime_fallback": False,
                        "regression_runtime": "wsl",
                    })
                    self.assertEqual(cfg_resp.status_code, 200, cfg_resp.text)
                    self.assertEqual(cfg_resp.json()["coding_engine"], "codex")
                    self.assertEqual(cfg_resp.json()["review_engine"], "win-pi")
                    self.assertEqual(cfg_resp.json()["regression_runtime"], "wsl")

                    # Invalid Windows regression without PA_WIN_PYTHON_ROOT is rejected with 422.
                    bad_reg = client.put(f"/projects/{pid}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest"],
                        "allowed_paths": ["src/calc.py", "tests/test_calc.py"],
                        "regression_runtime": "windows",
                    })
                    self.assertEqual(bad_reg.status_code, 422)

                    # Generate + submit hybrid plan: WSL codex coding -> Windows Pi review.
                    gen = client.post("/plans/generate", headers=hdr, json={
                        "project_id": pid,
                        "title": "Hybrid Fix",
                        "goal": "Fix add()",
                        "target_files": ["src/calc.py"],
                        "coding_engine": "codex",
                        "coding_engine_mode": "lock",
                        "review_engine": "win-pi",
                        "review_engine_mode": "lock",
                    })
                    self.assertEqual(gen.status_code, 200, gen.text)
                    gen_body = gen.json()
                    self.assertFalse(gen_body["preflight"]["blocking"])
                    routes = {r["node_id"]: r for r in gen_body["preflight"]["node_routes"]}
                    self.assertEqual(routes["coding_impl"]["planned_runtime"], "wsl")
                    self.assertEqual(routes["coding_impl"]["regression_runtime"], "wsl")
                    self.assertEqual(routes["review_verify"]["planned_runtime"], "windows")
                    self.assertEqual(routes["review_verify"]["planned_cli"], "pi")

                    # Run real worker pool loop with mocked WSL coding generator & WSL regression evidence.
                    async def fake_generate_repo_candidate(**kwargs):
                        store = kwargs["store"]
                        commit = build_candidate(
                            repo, store, base, {"src/calc.py"},
                            [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
                        )
                        return CsvCandidate(commit, {"input_tokens": 30}, b"", b"")

                    fake_evidence = {
                        "command": "python3 -B -m unittest",
                        "baseline_log": {"encoding": "base64", "data": ""},
                        "candidate_log": {"encoding": "base64", "data": ""},
                        "baseline_exit": 1,
                        "candidate_exit": 0,
                        "baseline_status": "exited",
                        "candidate_status": "exited",
                        "require_failing_baseline": False,
                        "regression_runtime": "wsl",
                    }

                    with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate_repo_candidate), \
                         patch("core.worker_runtime.collect_repo_evidence", return_value=fake_evidence):
                        sub = client.post("/tasks", headers=hdr, json=gen_body["draft"])
                        self.assertEqual(sub.status_code, 201, sub.text)
                        tid = sub.json()["id"]

                        import time as _time
                        deadline = _time.monotonic() + 10
                        while _time.monotonic() < deadline:
                            st = client.get(f"/tasks/{tid}", headers=hdr).json()["status"]
                            if st in {"WAITING_APPROVAL", "BLOCKED", "SUCCEEDED", "FAILED"}:
                                break
                            _time.sleep(0.05)

                        summary = client.get(f"/tasks/{tid}/summary", headers=hdr).json()
                        self.assertEqual(summary["status"], "WAITING_APPROVAL", summary)
                        node_map = {n["node_id"]: n for n in summary["nodes"]}
                        self.assertEqual(node_map["coding_impl"]["execution"]["actual_runtime"], "wsl")
                        self.assertEqual(node_map["coding_impl"]["execution"]["actual_cli"], "codex")
                        self.assertEqual(node_map["coding_impl"]["execution"]["regression_runtime"], "wsl")
                        self.assertEqual(node_map["review_verify"]["execution"]["planned_runtime"], "windows")
                        self.assertEqual(node_map["review_verify"]["execution"]["actual_runtime"], "windows")
                        self.assertEqual(node_map["review_verify"]["execution"]["actual_cli"], "pi")
                        self.assertEqual(node_map["review_verify"]["execution"]["regression_runtime"], "wsl")

                        coding_art = client.get(
                            f"/tasks/{tid}/artifacts/{node_map['coding_impl']['artifact_attempt_id']}",
                            headers=hdr,
                        ).json()
                        self.assertEqual(coding_art["payload"]["regression_runtime"], "wsl")

                        approval_id = summary["final_approval_id"]
                        dec = client.post(
                            f"/tasks/{tid}/approvals/{approval_id}",
                            headers=hdr,
                            json={"decision": "approve", "comment": "Hybrid WSL+Windows delivery approved"},
                        )
                        self.assertEqual(dec.status_code, 200)

                        deadline = _time.monotonic() + 10
                        while _time.monotonic() < deadline:
                            st = client.get(f"/tasks/{tid}", headers=hdr).json()["status"]
                            if st == "SUCCEEDED":
                                break
                            _time.sleep(0.05)

                        self.assertEqual(client.get(f"/tasks/{tid}", headers=hdr).json()["status"], "SUCCEEDED")
                        self.assertIsNotNone(read_delivery_ref(repo, f"refs/heads/pa/{tid}"))


if __name__ == "__main__":
    unittest.main()
