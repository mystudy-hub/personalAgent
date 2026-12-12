"""Tests for native Windows CLI Coding & Review (win-codex, win-claude-code, win-pi) and pure-Windows orchestration."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter, RoutePolicy
from core.api import create_app
from core.claude_adapter import ReviewOutput
from core.codex_adapter import CleanupUnconfirmed
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import CustomPlanInput, PlanNodeInput
from core.plan_preflight import preflight_plan
from core.task_manager import TaskManager
from core.windows_appcontainer import OfflineResult, _run_appcontainer
from core.windows_cli_adapter import (
    WindowsCLIAdapter,
    _collect_windows_outputs,
    _materialize_windows_workspace,
    audit_claude_coding_events,
    audit_codex_events,
    load_windows_cli_config,
    parse_codex_proposal,
)
from core.windows_regression import stage_python_runtime
from core.windows_review_adapter import WindowsReviewAdapter
from core.worker_runtime import finish_repo_coding


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def _init_repo(repo: Path, files: dict[str, bytes]) -> str:
    env = _git_env()
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(
        [
            "git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "baseline",
        ],
        check=True, capture_output=True, env=env,
    )
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=env,
    ).stdout.strip()


def _wait_for_status(client: TestClient, headers: dict, task_id: str, targets: set[str], timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        res = client.get(f"/tasks/{task_id}", headers=headers)
        assert res.status_code == 200, res.text
        last = res.json()
        if last["status"] in targets:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Task {task_id} did not reach {targets}; last={last}")


class WindowsCliUnitTests(unittest.TestCase):
    def test_load_windows_cli_config_validation(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            codex_cfg = root / "codex.json"
            codex_cfg.write_text(json.dumps({
                "model": "gpt-5.4",
                "api_key": "sk-test",
                "base_url": "https://api.example.invalid/v1",
                "wire_api": "responses",
            }), encoding="utf-8")
            loaded = load_windows_cli_config("codex", codex_cfg)
            self.assertEqual(loaded["model"], "gpt-5.4")

            bad_wire = root / "bad_codex.json"
            bad_wire.write_text(json.dumps({
                "model": "gpt-5.4",
                "api_key": "sk-test",
                "base_url": "https://api.example.invalid/v1",
                "wire_api": "chat",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_windows_cli_config("codex", bad_wire)

            bad_http = root / "bad_http.json"
            bad_http.write_text(json.dumps({
                "model": "gpt-5.4",
                "api_key": "sk-test",
                "base_url": "http://example.invalid/v1",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_windows_cli_config("codex", bad_http)

            with self.assertRaises(ValueError):
                load_windows_cli_config("unknown", codex_cfg)

    def test_audit_codex_events_and_parse_proposal(self):
        clean = (
            json.dumps({"type": "thread.started", "thread_id": "t1"}) + "\n"
            + json.dumps({
                "type": "turn.completed",
                "usage": {"input_tokens": 30, "cached_input_tokens": 5, "output_tokens": 12},
            }) + "\n"
        ).encode("utf-8")
        self.assertEqual(
            audit_codex_events(clean),
            {"input_tokens": 30, "cached_input_tokens": 5, "output_tokens": 12},
        )

        # Reject shell / command_execution items.
        bad_shell = (
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "whoami"}}) + "\n"
            + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}) + "\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            audit_codex_events(bad_shell)

        # Reject missing turn.completed.
        with self.assertRaises(ValueError):
            audit_codex_events(json.dumps({"type": "thread.started"}).encode("utf-8"))

        # Multi-target merge keeps unchanged target file from baseline.
        baseline = {
            "src/a.py": ("100644", b"a = 1\n"),
            "src/b.py": ("100755", b"b = 2\n"),
        }
        proposal_bytes = json.dumps({"files": [{"path": "src/a.py", "content": "a = 10\n"}]}).encode("utf-8")
        out = parse_codex_proposal(proposal_bytes, baseline, {"src/a.py", "src/b.py"})
        self.assertEqual(
            [(f.path, f.mode, f.data) for f in out],
            [("src/a.py", "100644", b"a = 10\n"), ("src/b.py", "100755", b"b = 2\n")],
        )

        # Reject unauthorized path and duplicate paths.
        bad_path = json.dumps({"files": [{"path": "src/other.py", "content": "x"}]}).encode("utf-8")
        with self.assertRaises(ValueError):
            parse_codex_proposal(bad_path, baseline, {"src/a.py"})
        dup_path = json.dumps({"files": [
            {"path": "src/a.py", "content": "1"},
            {"path": "src/a.py", "content": "2"},
        ]}).encode("utf-8")
        with self.assertRaises(ValueError):
            parse_codex_proposal(dup_path, baseline, {"src/a.py"})

    def test_audit_claude_coding_events(self):
        good = (
            json.dumps({"type": "system", "subtype": "init", "tools": ["Read", "Edit"], "mcp_servers": []}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "src/a.py"}}]},
            }) + "\n"
            + json.dumps({
                "type": "result", "is_error": False, "result": "Done",
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 10, "output_tokens": 20},
            }) + "\n"
        ).encode("utf-8")
        self.assertEqual(
            audit_claude_coding_events(good),
            {"input_tokens": 50, "cached_input_tokens": 10, "output_tokens": 20},
        )

        # Reject Bash tool use.
        bad_tool = (
            json.dumps({"type": "system", "subtype": "init", "tools": ["Read", "Edit"], "mcp_servers": []}) + "\n"
            + json.dumps({
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "dir"}}]},
            }) + "\n"
            + json.dumps({"type": "result", "is_error": False, "result": "Done"}) + "\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            audit_claude_coding_events(bad_tool)

        # Reject MCP servers at init.
        bad_mcp = (
            json.dumps({"type": "system", "subtype": "init", "tools": ["Read"], "mcp_servers": ["evil"]}) + "\n"
            + json.dumps({"type": "result", "is_error": False, "result": "Done"}) + "\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            audit_claude_coding_events(bad_mcp)

    def test_collect_windows_outputs_safety(self):
        with TemporaryDirectory() as temp:
            ws = Path(temp) / "ws"
            ws.mkdir()
            inputs = [
                SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a - b\n"),
                SourceFile("tests/test_calc.py", "100644", b"assert True\n"),
            ]
            baseline = _materialize_windows_workspace(ws, inputs)
            # Valid edit + ignored cache dir succeeds.
            (ws / "src" / "calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
            (ws / "src" / "__pycache__").mkdir()
            (ws / "src" / "__pycache__" / "calc.cpython-314.pyc").write_bytes(b"pyc")
            out = _collect_windows_outputs(ws, baseline, {"src/calc.py"})
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0].path, "src/calc.py")
            self.assertIn(b"return a + b", out[0].data)

            # Read-only tamper rejected.
            (ws / "tests" / "test_calc.py").write_bytes(b"assert False\n")
            with self.assertRaises(ValueError):
                _collect_windows_outputs(ws, baseline, {"src/calc.py"})
            (ws / "tests" / "test_calc.py").write_bytes(b"assert True\n")

            # Added file rejected.
            (ws / "src" / "stray.py").write_bytes(b"x = 1\n")
            with self.assertRaises(ValueError):
                _collect_windows_outputs(ws, baseline, {"src/calc.py"})
            (ws / "src" / "stray.py").unlink()

            # Removed file rejected.
            (ws / "tests" / "test_calc.py").unlink()
            with self.assertRaises(ValueError):
                _collect_windows_outputs(ws, baseline, {"src/calc.py"})


@unittest.skipUnless(os.name == "nt", "Windows native CLI orchestration tests require Windows")
class WindowsCliExecutionAndOrchestrationTests(unittest.TestCase):
    def test_synthetic_win_codex_claude_pi_coding_and_review(self):
        class LoopbackServer(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                size = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(size)) if size else {}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "echo_model": body.get("model")}).encode("utf-8"))

        server = ThreadingHTTPServer(("127.0.0.1", 0), LoopbackServer)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with TemporaryDirectory(prefix="pa-win-cli-stubs-") as temp:
                root = Path(temp)
                repo = root / "repo"
                base = _init_repo(repo, {
                    "src/calc.py": b"def add(a, b):\n    return a - b\n",
                    "tests/test_calc.py": (
                        b"import unittest\nfrom src.calc import add\n"
                        b"class T(unittest.TestCase):\n"
                        b"    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                    ),
                })

                # 1. Synthetic win-codex stub (supports --version, proposal coding, and evidence review)
                codex_stub = root / "codex_stub.py"
                codex_stub.write_text(
                    "import json, os, pathlib, sys\n"
                    "args = sys.argv[1:]\n"
                    "if '--version' in args:\n"
                    "    print('codex-cli 0.172.0')\n"
                    "    raise SystemExit(0)\n"
                    "assert os.environ.get('PA_WIN_CODEX_API_KEY') == 'sk-codex'\n"
                    "prompt = sys.stdin.read()\n"
                    "out_idx = args.index('-o') + 1\n"
                    "out_path = pathlib.Path(args[out_idx])\n"
                    "if 'Review the candidate diff' in prompt:\n"
                    "    cid = 'external-review-synthetic' if 'external-review-synthetic' in prompt else 'cand-1'\n"
                    "    out_path.write_text(json.dumps({'candidate_id': cid, 'verdict': 'pass', 'reason': 'verified'}), encoding='utf-8')\n"
                    "else:\n"
                    "    out_path.write_text(json.dumps({'files': [{'path': 'src/calc.py', 'content': 'def add(a, b):\\n    return a + b\\n'}]}), encoding='utf-8')\n"
                    "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 25, 'output_tokens': 11}}))\n",
                    encoding="utf-8",
                )
                codex_cfg = root / "codex.json"
                codex_cfg.write_text(json.dumps({
                    "model": "gpt-5.4",
                    "api_key": "sk-codex",
                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                }), encoding="utf-8")

                win_codex = WindowsCLIAdapter(
                    "codex", Path(sys.executable), codex_cfg, entry_script=codex_stub,
                    expected_version="codex-cli 0.172.0", use_appcontainer=False,
                )
                self.assertEqual(asyncio.run(win_codex.probe())["version"], "codex-cli 0.172.0")
                cand_codex = asyncio.run(win_codex.execute_repo_coding(
                    repo=repo, store=root / "cand-codex.git", base=base,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    target_files=["src/calc.py"], goal="Fix add", test_command=["python", "-m", "unittest"],
                ))
                self.assertTrue(cand_codex.commit)
                self.assertEqual(cand_codex.usage, {"input_tokens": 25, "output_tokens": 11})

                win_codex_rev = WindowsReviewAdapter(
                    "codex", Path(sys.executable), codex_cfg, entry_script=codex_stub,
                    expected_version="codex-cli 0.172.0", use_appcontainer=False,
                )
                rev_out = asyncio.run(win_codex_rev.verify_synthetic_review())
                self.assertEqual(json.loads(rev_out.text)["verdict"], "pass")

                # 2. Synthetic win-claude-code disk-edit stub (clean edit + disallowed Bash rejection)
                claude_stub = root / "claude_stub.py"
                claude_stub.write_text(
                    "import json, os, pathlib, sys\n"
                    "args = sys.argv[1:]\n"
                    "if '--version' in args:\n"
                    "    print('2.1.227 (Claude Code)')\n"
                    "    raise SystemExit(0)\n"
                    "assert os.environ.get('ANTHROPIC_API_KEY') == 'sk-claude'\n"
                    "prompt = sys.stdin.read()\n"
                    "if 'BAD_TOOL' in prompt:\n"
                    "    print(json.dumps({'type': 'system', 'subtype': 'init', 'tools': ['Read', 'Edit'], 'mcp_servers': []}))\n"
                    "    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {}}]}}))\n"
                    "    print(json.dumps({'type': 'result', 'is_error': False, 'result': 'ok'}))\n"
                    "    raise SystemExit(0)\n"
                    "if 'TAMPER_RO' in prompt:\n"
                    "    pathlib.Path('tests/test_calc.py').write_text('hacked', encoding='utf-8')\n"
                    "pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                    "print(json.dumps({'type': 'system', 'subtype': 'init', 'tools': ['Read', 'Edit'], 'mcp_servers': []}))\n"
                    "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': 'src/calc.py'}}]}}))\n"
                    "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'edited', 'usage': {'input_tokens': 40, 'output_tokens': 15}}))\n",
                    encoding="utf-8",
                )
                claude_cfg = root / "claude.json"
                claude_cfg.write_text(json.dumps({
                    "model": "claude-sonnet-5-5",
                    "api_key": "sk-claude",
                    "base_url": f"http://127.0.0.1:{server.server_port}",
                }), encoding="utf-8")

                win_claude = WindowsCLIAdapter(
                    "claude_code", Path(sys.executable), claude_cfg, entry_script=claude_stub,
                    expected_version="2.1.227 (Claude Code)", use_appcontainer=False,
                )
                cand_claude = asyncio.run(win_claude.execute_repo_coding(
                    repo=repo, store=root / "cand-claude.git", base=base,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    target_files=["src/calc.py"], goal="Fix add", test_command=["python", "-m", "unittest"],
                ))
                self.assertEqual(cand_claude.usage, {"input_tokens": 40, "output_tokens": 15})
                with self.assertRaises(ValueError):
                    asyncio.run(win_claude.execute_repo_coding(
                        repo=repo, store=root / "cand-claude-badtool.git", base=base,
                        allowed_paths=["src/calc.py", "tests/test_calc.py"],
                        target_files=["src/calc.py"], goal="BAD_TOOL", test_command=["python", "-m", "unittest"],
                    ))
                with self.assertRaises(ValueError):
                    asyncio.run(win_claude.execute_repo_coding(
                        repo=repo, store=root / "cand-claude-tamper.git", base=base,
                        allowed_paths=["src/calc.py", "tests/test_calc.py"],
                        target_files=["src/calc.py"], goal="TAMPER_RO", test_command=["python", "-m", "unittest"],
                    ))

                # 3. Synthetic win-pi disk-edit stub (clean edit + disallowed bash rejection)
                pi_stub = root / "pi_stub.py"
                pi_stub.write_text(
                    "import json, os, pathlib, sys\n"
                    "args = sys.argv[1:]\n"
                    "if '--version' in args:\n"
                    "    print('pi 0.9.0')\n"
                    "    raise SystemExit(0)\n"
                    "assert os.environ.get('PA_PI_MODEL_API_KEY') == 'sk-pi'\n"
                    "prompt = sys.stdin.read()\n"
                    "if 'BAD_BASH' in prompt:\n"
                    "    print(json.dumps({'type': 'agent_start'}))\n"
                    "    print(json.dumps({'type': 'tool_execution_start', 'toolName': 'bash'}))\n"
                    "    print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', 'content': [{'type': 'text', 'text': 'done'}]}}))\n"
                    "    print(json.dumps({'type': 'agent_end'}))\n"
                    "    raise SystemExit(0)\n"
                    "pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                    "print(json.dumps({'type': 'agent_start'}))\n"
                    "print(json.dumps({'type': 'tool_execution_start', 'toolName': 'edit'}))\n"
                    "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', 'content': [{'type': 'text', 'text': ''}], 'usage': {'input': 18, 'output': 7}}}))\n"
                    "print(json.dumps({'type': 'agent_end'}))\n",
                    encoding="utf-8",
                )
                pi_cfg = root / "pi.json"
                pi_cfg.write_text(json.dumps({
                    "model": "gpt-5.4-mini",
                    "api_key": "sk-pi",
                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                    "api": "openai-completions",
                }), encoding="utf-8")

                win_pi = WindowsCLIAdapter(
                    "pi", Path(sys.executable), pi_cfg, entry_script=pi_stub,
                    expected_version="pi 0.9.0", use_appcontainer=False,
                )
                cand_pi = asyncio.run(win_pi.execute_repo_coding(
                    repo=repo, store=root / "cand-pi.git", base=base,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    target_files=["src/calc.py"], goal="Fix add", test_command=["python", "-m", "unittest"],
                ))
                self.assertEqual(cand_pi.usage, {"input_tokens": 18, "output_tokens": 7})
                with self.assertRaises(ValueError):
                    asyncio.run(win_pi.execute_repo_coding(
                        repo=repo, store=root / "cand-pi-bad.git", base=base,
                        allowed_paths=["src/calc.py", "tests/test_calc.py"],
                        target_files=["src/calc.py"], goal="BAD_BASH", test_command=["python", "-m", "unittest"],
                    ))

                # 4. Verify AppContainer argument wiring (cwd + memory/process caps + separate_stderr).
                win_ac = WindowsCLIAdapter(
                    "claude_code", Path(sys.executable), claude_cfg, entry_script=claude_stub,
                    use_appcontainer=True,
                )
                seen_ac = []

                def fake_ac(command, work, **kwargs):
                    seen_ac.append((command, work, kwargs))
                    return OfflineResult(0, b"2.1.227 (Claude Code)\n", b"")

                with patch("core.windows_cli_adapter._run_appcontainer", side_effect=fake_ac):
                    rep = asyncio.run(win_ac.probe())
                    self.assertEqual(rep["version"], "2.1.227 (Claude Code)")
                    self.assertFalse(seen_ac[0][2]["internet_client"])
                    self.assertTrue(seen_ac[0][2]["separate_stderr"])
                    self.assertGreaterEqual(seen_ac[0][2]["memory_limit_bytes"], 4 << 30)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_real_appcontainer_cwd_isolation_and_validation(self):
        with TemporaryDirectory(prefix="pa-ac-cwd-") as temp:
            root = Path(temp)
            work = root / "attempt"
            workspace = work / "workspace"
            outside = root / "outside"
            ro_runtime = root / "ro_python"
            work.mkdir()
            workspace.mkdir()
            outside.mkdir()
            staged = stage_python_runtime(Path(sys.base_prefix), ro_runtime)
            # Reject cwd outside work.
            with self.assertRaises(ValueError):
                _run_appcontainer(
                    [str(staged), "-I", "-S", "-B", "-c", "print('x')"],
                    work,
                    timeout=15,
                    cancel=None,
                    max_output_bytes=4096,
                    readonly_dirs=(ro_runtime,),
                    cwd=outside,
                )
            # Valid cwd inside work runs inside workspace.
            res = _run_appcontainer(
                [str(staged), "-I", "-S", "-B", "-c", "import os; print(os.getcwd())"],
                work,
                timeout=20,
                cancel=None,
                max_output_bytes=4096,
                readonly_dirs=(ro_runtime,),
                cwd=workspace,
                separate_stderr=True,
            )
            self.assertEqual(res.exit_code, 0, res.stderr)
            self.assertEqual(Path(res.output.decode("utf-8").strip()).resolve(), workspace.resolve())

    def test_pure_windows_e2e_single_and_parallel_orchestration_without_wsl(self):
        with TemporaryDirectory(prefix="pa-pure-win-e2e-") as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo, {
                "src/__init__.py": b"",
                "src/a.py": b"def add(x, y):\n    return x - y\n",
                "src/b.py": b"def mul(x, y):\n    return x + y\n",
                "tests/test_ops.py": (
                    b"import unittest\nfrom src.a import add\nfrom src.b import mul\n"
                    b"class T(unittest.TestCase):\n"
                    b"    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                    b"    def test_mul(self): self.assertEqual(mul(3, 4), 12)\n"
                ),
            })
            other_repo = root / "other_repo"
            _init_repo(other_repo, {"src/a.py": b"x = 1\n", "tests/test_ops.py": b"assert True\n"})
            db = root / "pa.sqlite3"
            tm = TaskManager(db)
            tm.migrate()
            project = tm.register_project("PureWinRepo", repo)
            other_project = tm.register_project("OtherRepo", other_repo)
            pid = project["id"]
            other_pid = other_project["id"]
            self.assertNotEqual(pid, other_pid)

            exe_stub = root / "cli_stub.exe"
            exe_stub.write_bytes(b"stub")
            cfg_paths = {}
            for name in ("codex", "claude", "pi"):
                p = root / f"{name}.json"
                p.write_text(json.dumps({
                    "model": f"model-{name}",
                    "api_key": f"key-{name}",
                    "base_url": "https://api.example.invalid/v1",
                }), encoding="utf-8")
                cfg_paths[name] = p

            token = "pure-win-test-token"
            headers = {"Authorization": f"Bearer {token}", "Host": "127.0.0.1:8000"}

            async def fake_cli_probe(self):
                return {"runtime": "windows", "cli_family": self.cli_family, "version": f"{self.engine_id}-1.0", "protocol": "pa-win-cli-v1"}

            async def fake_execute_repo_coding(self, *, repo, store, base, allowed_paths, target_files, goal, test_command):
                updates = []
                for tf in sorted(target_files):
                    if tf == "src/a.py":
                        updates.append(SourceFile("src/a.py", "100644", b"def add(x, y):\n    return x + y\n"))
                    elif tf == "src/b.py":
                        updates.append(SourceFile("src/b.py", "100644", b"def mul(x, y):\n    return x * y\n"))
                commit = build_candidate(repo, store, base, set(target_files), updates)
                return CsvCandidate(commit, {"input_tokens": 20, "output_tokens": 10}, b"", b"")

            async def fake_review_candidate(self, evidence, *, readonly_files=None):
                return ReviewOutput(
                    text=json.dumps({
                        "candidate_id": evidence["candidate_id"],
                        "verdict": "pass", "checks": passing_checks(evidence),
                        "reason": f"approved by {self.engine_id}",
                    }),
                    events=b"",
                    usage={"input_tokens": 12, "output_tokens": 5},
                )

            env_overrides = {
                "PA_SESSION_TOKEN": token,
                "PA_DB_PATH": str(db),
                "PA_WORKERS": "2",
                "PA_WIN_PYTHON_ROOT": str(Path(sys.base_prefix)),
                "PA_WIN_CODEX_EXE": str(exe_stub),
                "PA_WIN_CODEX_CONFIG": str(cfg_paths["codex"]),
                "PA_WIN_CLAUDE_EXE": str(exe_stub),
                "PA_WIN_CLAUDE_CONFIG": str(cfg_paths["claude"]),
                "PA_WIN_PI_EXE": str(exe_stub),
                "PA_WIN_PI_CONFIG": str(cfg_paths["pi"]),
                "PA_CODING_CLI_PROJECTS": json.dumps({
                    "win-codex": [pid],
                    "win-claude-code": [pid],
                    "win-pi": [pid],
                }),
                "PA_REVIEW_CLI_PROJECTS": json.dumps({
                    "win-codex": [pid],
                    "win-claude-code": [pid],
                    "win-pi": [pid],
                }),
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            # Explicitly clear any WSL env vars to verify pure-Windows operation.
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("PA_WSL_", "PA_CSV_WORKER_"))}
            clean_env.update(env_overrides)

            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch.object(WindowsCLIAdapter, "probe", fake_cli_probe),
                patch.object(WindowsCLIAdapter, "execute_repo_coding", fake_execute_repo_coding),
                patch.object(WindowsReviewAdapter, "probe", fake_cli_probe),
                patch.object(WindowsReviewAdapter, "review_candidate", fake_review_candidate),
            ):
                app = create_app()
                with TestClient(app) as client:
                    # 1. Capabilities reflect pure-Windows Coding + Review + Windows regression only.
                    caps = client.get("/system/capabilities", headers=headers).json()
                    self.assertTrue(caps["worker_configured"])
                    self.assertEqual(caps["supported_runtimes"], ["windows"])
                    self.assertEqual(caps["regression_runtimes"], ["windows"])
                    self.assertEqual(caps["coding_engines"], ["win-codex", "win-claude-code", "win-pi"])
                    self.assertEqual(caps["review_engines"], ["win-codex", "win-claude-code", "win-pi"])
                    self.assertEqual(caps["coding_cli_projects"]["win-codex"], [pid])

                    # 2. Worker probe succeeds for all three Windows CLIs with no WSL repo worker.
                    probe_res = client.post("/system/workers/probe", headers=headers).json()
                    self.assertTrue(probe_res["worker_configured"])
                    probed_engines = {r["engine"]: r["ok"] for r in probe_res["results"]}
                    self.assertNotIn("repo", probed_engines)
                    self.assertEqual(probed_engines, {"win-codex": True, "win-claude-code": True, "win-pi": True})

                    # 3. Unauthorized project rejected for Windows Coding CLI config (422).
                    unauth_res = client.put(
                        f"/projects/{other_pid}/config",
                        headers=headers,
                        json={
                            "base_ref": "refs/heads/main",
                            "test_command": ["python", "-B", "-m", "unittest"],
                            "allowed_paths": ["src/a.py", "tests/test_ops.py"],
                            "coding_engine": "win-codex",
                            "regression_runtime": "windows",
                        },
                    )
                    self.assertEqual(unauth_res.status_code, 422)

                    # 4. Save WSL regression config first -> preflight catches incompatible_regression_runtime.
                    cfg_wsl_res = client.put(
                        f"/projects/{pid}/config",
                        headers=headers,
                        json={
                            "base_ref": "refs/heads/main",
                            "test_command": ["python", "-B", "-m", "unittest"],
                            "allowed_paths": ["src/a.py", "src/b.py", "tests/test_ops.py"],
                            "coding_engine": "win-codex",
                            "review_engine": "win-claude-code",
                            "regression_runtime": "wsl",
                        },
                    )
                    self.assertEqual(cfg_wsl_res.status_code, 200)
                    pf_wsl = client.post(
                        "/plans/preflight",
                        headers=headers,
                        json={
                            "project_id": pid,
                            "template": "multi_step",
                            "target_files": ["src/a.py"],
                            "nodes": [
                                {
                                    "id": "c1", "role": "Coding", "depends_on": [],
                                    "input": "src/a.py", "artifact": "cand", "acceptance": "fix add",
                                    "target_files": ["src/a.py"], "preferred_engine": "win-codex", "engine_mode": "lock",
                                },
                                {
                                    "id": "r1", "role": "Review", "depends_on": ["c1"],
                                    "input": "cand", "artifact": "rev", "acceptance": "review",
                                    "preferred_engine": "win-claude-code", "engine_mode": "lock",
                                },
                            ],
                        },
                    ).json()
                    self.assertTrue(pf_wsl["blocking"])
                    self.assertIn("incompatible_regression_runtime", [i["code"] for i in pf_wsl["issues"]])

                    # 5. Switch project config to Windows AppContainer regression.
                    cfg_win_res = client.put(
                        f"/projects/{pid}/config",
                        headers=headers,
                        json={
                            "base_ref": "refs/heads/main",
                            "test_command": ["python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                            "allowed_paths": ["src/__init__.py", "src/a.py", "src/b.py", "tests/test_ops.py"],
                            "coding_engine": "win-codex",
                            "review_engine": "win-claude-code",
                            "allowed_runtimes": ["windows"],
                            "regression_runtime": "windows",
                        },
                    )
                    self.assertEqual(cfg_win_res.status_code, 200)

                    # 6. Parallel multi-Coding on pure Windows: win-codex (src/a.py) + win-claude-code (src/b.py) -> host_merge -> win-pi Review!
                    parallel_plan = {
                        "project_id": pid,
                        "template": "multi_step",
                        "target_files": ["src/a.py", "src/b.py"],
                        "require_failing_baseline": True,
                        "nodes": [
                            {
                                "id": "code_a", "role": "Coding", "depends_on": [],
                                "input": "src/a.py", "artifact": "part_a", "acceptance": "fix add",
                                "target_files": ["src/a.py"], "preferred_engine": "win-codex", "engine_mode": "lock",
                            },
                            {
                                "id": "code_b", "role": "Coding", "depends_on": [],
                                "input": "src/b.py", "artifact": "part_b", "acceptance": "fix mul",
                                "target_files": ["src/b.py"], "preferred_engine": "win-claude-code", "engine_mode": "lock",
                            },
                            {
                                "id": "merge_1", "role": "Coding", "depends_on": ["code_a", "code_b"],
                                "input": "part_a,part_b", "artifact": "cand", "acceptance": "merge and test",
                                "merge_candidates": True,
                            },
                            {
                                "id": "rev_1", "role": "Review", "depends_on": ["merge_1"],
                                "input": "cand", "artifact": "verdict", "acceptance": "cross-family review",
                                "preferred_engine": "win-pi", "engine_mode": "lock",
                            },
                        ],
                    }
                    pf_ok = client.post("/plans/preflight", headers=headers, json=parallel_plan).json()
                    self.assertFalse(pf_ok["blocking"], pf_ok)

                    submit_res = client.post(
                        "/tasks",
                        headers=headers,
                        json={
                            "project_id": pid,
                            "submission_key": "pure-win-parallel-1",
                            "title": "Fix add and mul on Windows",
                            "goal": "Fix add and mul using native Windows CLIs",
                            "custom_plan": parallel_plan,
                        },
                    )
                    self.assertEqual(submit_res.status_code, 201, submit_res.text)
                    task_id = submit_res.json()["id"]

                    waiting = _wait_for_status(client, headers, task_id, {"WAITING_APPROVAL", "BLOCKED"}, timeout=35.0)
                    self.assertEqual(waiting["status"], "WAITING_APPROVAL", waiting)

                    # Verify real Windows AppContainer regression evidence & execution metadata.
                    summary = client.get(f"/tasks/{task_id}/summary", headers=headers).json()
                    cand_art = next(a for a in summary["artifacts"] if a["payload"].get("kind") == "tested_git_candidate")
                    self.assertEqual(cand_art["payload"]["baseline_exit"], 1)
                    self.assertEqual(cand_art["payload"]["candidate_exit"], 0)
                    self.assertEqual(cand_art["payload"]["regression_runtime"], "windows")

                    approvals = client.get("/approvals", headers=headers).json()
                    pending = next(a for a in approvals if a["task_id"] == task_id and a["decision"] is None)
                    dec = client.post(
                        f"/tasks/{task_id}/approvals/{pending['id']}",
                        headers=headers,
                        json={"decision": "approve", "comment": "Pure Windows parallel E2E verified"},
                    )
                    self.assertEqual(dec.status_code, 200, dec.text)

                    done = _wait_for_status(client, headers, task_id, {"SUCCEEDED", "BLOCKED"}, timeout=15.0)
                    self.assertEqual(done["status"], "SUCCEEDED", done)
                    target_ref = f"refs/heads/pa/{task_id}"
                    self.assertEqual(read_delivery_ref(repo, target_ref), cand_art["payload"]["candidate"])
                    self.assertEqual(read_delivery_ref(repo, "refs/heads/main"), base)
                    status_out = subprocess.run(
                        ["git", "-C", str(repo), "status", "--porcelain"],
                        check=True, capture_output=True, text=True, env=_git_env(),
                    ).stdout
                    self.assertEqual(status_out, "")

    def test_windows_coding_cleanup_unconfirmed_reports_windows_message(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo, {
                "src/a.py": b"x = 1\n",
                "tests/test_a.py": b"assert True\n",
            })
            tm = TaskManager(root / "pa.sqlite3")
            tm.migrate()
            proj = tm.register_project("CleanupWin", repo)
            tm.set_project_config(
                proj["id"],
                base_ref="refs/heads/main",
                test_command=["python", "-B", "-m", "unittest"],
                allowed_paths=["src/a.py", "tests/test_a.py"],
                regression_runtime="windows",
            )
            plan = {
                "project_id": proj["id"],
                "template": "multi_step",
                "target_files": ["src/a.py"],
                "nodes": [
                    {
                        "id": "c1", "role": "Coding", "depends_on": [],
                        "input": "src/a.py", "artifact": "cand", "acceptance": "edit",
                        "target_files": ["src/a.py"], "preferred_engine": "win-codex", "engine_mode": "lock",
                    },
                ],
                "execution_order": ["c1"],
            }
            task, _ = tm.submit(proj["id"], "win-cleanup", "Cleanup test", "Edit", plan=plan)
            attempt = tm.claim("worker", 10)

            class FailingCleanupAdapter:
                engine_id = "win-codex"
                runtime = "windows"
                cli_family = "codex"

                async def probe(self):
                    return {"version": "0.172.0"}

                async def execute_repo_coding(self, **_kwargs):
                    raise CleanupUnconfirmed("AppContainer profile failed to delete")

            router = AgentRouter([FailingCleanupAdapter()], policy=RoutePolicy(coding_order=("win-codex",)))
            asyncio.run(finish_repo_coding(
                tm, attempt, asyncio.Event(), 10, (router, None, None, {}),
                host_review_available=True,
                windows_python=Path(sys.base_prefix),
            ))
            updated = tm.get_task(task["id"])
            self.assertEqual(updated["status"], "BLOCKED")
            self.assertEqual(updated["blocked_reason"], "Windows process cleanup unconfirmed")


if __name__ == "__main__":
    unittest.main()
