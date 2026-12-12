"""Tests for Windows Trusted Direct Mode (default on Windows; opt-out via PA_WIN_TRUSTED_DIRECT=0)."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.api import create_app
from core.claude_adapter import ReviewOutput
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.repo_execution import collect_repo_evidence
from core.task_manager import TaskManager
from core.windows_acp_adapter import WindowsACPAdapter
from core.windows_cli_adapter import (
    WindowsCLIAdapter,
    audit_claude_trusted_coding_events,
    audit_codex_trusted_events,
    audit_pi_trusted_coding_events,
)
from core.windows_cli_discovery import host_trusted_env, resolve_windows_command
from core.windows_regression import run_windows_trusted_test_revision
from core.windows_review_adapter import WindowsReviewAdapter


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


def _wait_for_status(client: TestClient, headers: dict, task_id: str, targets: set[str], timeout: float = 25.0) -> dict:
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


class WindowsTrustedDirectUnitTests(unittest.TestCase):
    def test_host_trusted_env_strips_pa_secrets(self):
        with patch.dict(os.environ, {
            "PA_SESSION_TOKEN": "super-secret-session",
            "PA_MCP_TOKEN": "super-secret-mcp",
            "PA_MODEL_API_KEY": "super-secret-model",
            "USERPROFILE": r"C:\Users\tester",
        }):
            env = host_trusted_env()
            self.assertNotIn("PA_SESSION_TOKEN", env)
            self.assertNotIn("PA_MCP_TOKEN", env)
            self.assertNotIn("PA_MODEL_API_KEY", env)
            self.assertEqual(env.get("USERPROFILE"), r"C:\Users\tester")
            self.assertEqual(env.get("PYTHONDONTWRITEBYTECODE"), "1")

    def test_trusted_event_audits_allow_full_tools(self):
        codex_stream = (
            json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "pytest"}}) + "\n"
            + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 14, "output_tokens": 6}}) + "\n"
        ).encode("utf-8")
        self.assertEqual(audit_codex_trusted_events(codex_stream), {"input_tokens": 14, "output_tokens": 6})

        claude_stream = (
            json.dumps({"type": "system", "subtype": "init", "tools": ["Bash", "Read", "Edit"]}) + "\n"
            + json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}) + "\n"
            + json.dumps({"type": "result", "is_error": False, "result": "ok", "usage": {"input_tokens": 20, "output_tokens": 8}}) + "\n"
        ).encode("utf-8")
        self.assertEqual(audit_claude_trusted_coding_events(claude_stream), {"input_tokens": 20, "output_tokens": 8})

        pi_stream = (
            json.dumps({"type": "agent_start"}) + "\n"
            + json.dumps({"type": "tool_execution_start", "toolName": "bash"}) + "\n"
            + json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [], "usage": {"input": 9, "output": 3}}}) + "\n"
            + json.dumps({"type": "agent_end"}) + "\n"
        ).encode("utf-8")
        self.assertEqual(audit_pi_trusted_coding_events(pi_stream), {"input_tokens": 9, "output_tokens": 3})

    def test_invalid_trusted_direct_env_rejected_and_windows_defaults_to_trusted_direct(self):
        with TemporaryDirectory() as temp:
            base_env = {k: v for k, v in os.environ.items() if not k.startswith("PA_")}
            base_env.update({"PA_SESSION_TOKEN": "tok", "PA_DB_PATH": str(Path(temp) / "pa.sqlite3")})
            with patch.dict(os.environ, {**base_env, "PA_WIN_TRUSTED_DIRECT": "yes"}, clear=True):
                with self.assertRaises(ValueError):
                    create_app()
            with (
                patch.dict(os.environ, base_env, clear=True),
                patch("core.api.discover_windows_cli", return_value=None),
            ):
                app = create_app()
                with TestClient(app) as client:
                    caps = client.get("/system/capabilities", headers={"Authorization": "Bearer tok", "Host": "127.0.0.1:8000"}).json()
                    self.assertEqual(caps["windows_trusted_direct"], os.name == "nt")
            with patch.dict(os.environ, {**base_env, "PA_WIN_TRUSTED_DIRECT": "0"}, clear=True):
                app = create_app()
                with TestClient(app) as client:
                    caps = client.get("/system/capabilities", headers={"Authorization": "Bearer tok", "Host": "127.0.0.1:8000"}).json()
                    self.assertFalse(caps["windows_trusted_direct"])

    def test_session_token_is_optional_and_mcp_scope_preserved(self):
        with TemporaryDirectory() as temp:
            base_env = {k: v for k, v in os.environ.items() if not k.startswith("PA_")}
            base_env.update({
                "PA_DB_PATH": str(Path(temp) / "pa.sqlite3"),
                "PA_WIN_TRUSTED_DIRECT": "0",
                "PA_MCP_TOKEN": "mcp-only-tok",
            })
            # Without PA_SESSION_TOKEN: direct loopback requests succeed without Bearer header,
            # while explicit MCP token requests remain restricted to the MCP scope.
            with patch.dict(os.environ, base_env, clear=True):
                app = create_app()
                with TestClient(app) as client:
                    hdr = {"Host": "127.0.0.1:8000"}
                    health = client.get("/health", headers=hdr)
                    self.assertEqual(health.status_code, 200)
                    self.assertEqual(health.json(), {"status": "ok", "auth_required": False})
                    caps = client.get("/system/capabilities", headers=hdr)
                    self.assertEqual(caps.status_code, 200)
                    # Bad Host header is still rejected.
                    bad_host = client.get("/health", headers={"Host": "localhost:8000"})
                    self.assertEqual(bad_host.status_code, 403)
                    # MCP token stays scoped even when session token is omitted.
                    mcp_caps = client.get("/system/capabilities", headers={**hdr, "Authorization": "Bearer mcp-only-tok"})
                    self.assertEqual(mcp_caps.status_code, 403)
                    mcp_projects = client.get("/projects", headers={**hdr, "Authorization": "Bearer mcp-only-tok"})
                    self.assertEqual(mcp_projects.status_code, 200)

            # With PA_SESSION_TOKEN configured: Bearer auth is still enforced.
            with patch.dict(os.environ, {**base_env, "PA_SESSION_TOKEN": "sec-tok"}, clear=True):
                app = create_app()
                with TestClient(app) as client:
                    hdr = {"Host": "127.0.0.1:8000"}
                    self.assertEqual(client.get("/health", headers=hdr).status_code, 401)
                    ok = client.get("/health", headers={**hdr, "Authorization": "Bearer sec-tok"})
                    self.assertEqual(ok.status_code, 200)
                    self.assertEqual(ok.json(), {"status": "ok", "auth_required": True})

    def test_task_delete_prune_and_directory_scope_orchestration(self):
        with TemporaryDirectory(prefix="pa-dir-del-") as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_repo(repo, {
                "frontend/src/App.tsx": b"export const x = 1;\n",
                "core/api.py": b"x = 1\n",
                "tests/test_x.py": b"assert True\n",
            })
            db = root / "pa.sqlite3"
            base_env = {k: v for k, v in os.environ.items() if not k.startswith("PA_")}
            base_env.update({
                "PA_DB_PATH": str(db),
                "PA_WIN_TRUSTED_DIRECT": "0",
            })
            async def idle_worker(_manager, stop, **_kwargs):
                await stop.wait()

            with patch.dict(os.environ, base_env, clear=True), patch("core.worker_pool.run_worker", side_effect=idle_worker):
                app = create_app()
                with TestClient(app) as client:
                    hdr = {"Host": "127.0.0.1:8000"}
                    proj = client.post("/projects", headers=hdr, json={"name": "Repo", "path": str(repo)}).json()
                    pid = proj["id"]
                    struct = client.get(f"/projects/{pid}/structure", headers=hdr).json()
                    self.assertIn("frontend/src/", struct["directories"])
                    self.assertIn("core/", struct["directories"])

                    # Whole-repo './' grant + directory-level plan generation & parallel disjoint directories.
                    cfg = client.put(f"/projects/{pid}/config", headers=hdr, json={
                        "base_ref": "refs/heads/main",
                        "test_command": ["python3", "-B", "-m", "unittest"],
                        "allowed_paths": ["./"],
                    })
                    self.assertEqual(cfg.status_code, 200, cfg.text)
                    self.assertEqual(cfg.json()["allowed_paths"], ["./"])

                    gen_dir = client.post("/plans/generate", headers=hdr, json={
                        "project_id": pid,
                        "title": "Edit frontend",
                        "goal": "Update UI",
                        "target_files": ["frontend/src/"],
                        "preset": "standard",
                    })
                    self.assertEqual(gen_dir.status_code, 200, gen_dir.text)
                    self.assertEqual(gen_dir.json()["plan"]["target_files"], ["frontend/src/"])

                    gen_par = client.post("/plans/generate", headers=hdr, json={
                        "project_id": pid,
                        "title": "Parallel dirs",
                        "goal": "Update both",
                        "preset": "parallel",
                        "parallel_groups": [["core/"], ["frontend/"]],
                    })
                    self.assertEqual(gen_par.status_code, 200, gen_par.text)

                    # Overlapping parent/child directories in parallel must be rejected.
                    gen_overlap = client.post("/plans/generate", headers=hdr, json={
                        "project_id": pid,
                        "title": "Overlap dirs",
                        "goal": "Bad overlap",
                        "preset": "parallel",
                        "parallel_groups": [["frontend/"], ["frontend/src/"]],
                    })
                    self.assertEqual(gen_overlap.status_code, 422)

                    # Create two tasks: cancel one, delete it; verify active/created task cannot be deleted (409).
                    t1 = client.post("/tasks", headers=hdr, json={
                        "project_id": pid, "submission_key": "k1", "title": "T1", "goal": "G1",
                    }).json()
                    t2 = client.post("/tasks", headers=hdr, json={
                        "project_id": pid, "submission_key": "k2", "title": "T2", "goal": "G2",
                    }).json()
                    self.assertEqual(client.delete(f"/tasks/{t1['id']}", headers=hdr).status_code, 409)
                    client.post(f"/tasks/{t1['id']}/cancel", headers=hdr)
                    self.assertEqual(client.delete(f"/tasks/{t1['id']}", headers=hdr).status_code, 200)
                    self.assertEqual(client.get(f"/tasks/{t1['id']}", headers=hdr).status_code, 404)

                    # Prune cancelled task while leaving active/created untouched.
                    client.post(f"/tasks/{t2['id']}/cancel", headers=hdr)
                    pruned = client.post("/tasks/prune", headers=hdr, json={"project_id": pid})
                    self.assertEqual(pruned.status_code, 200)
                    self.assertEqual(pruned.json()["deleted_count"], 1)
                    self.assertEqual(client.get("/tasks", headers=hdr).json(), [])


@unittest.skipUnless(os.name == "nt", "Windows Trusted Direct tests require Windows")
class WindowsTrustedDirectExecutionTests(unittest.TestCase):
    def test_four_clis_trusted_direct_coding_and_review_without_config_file(self):
        with TemporaryDirectory(prefix="pa-td-clis-") as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo, {
                "src/calc.py": b"def add(a, b):\n    return a - b\n",
                "tests/test_calc.py": b"assert True\n",
            })

            # 1. Codex trusted direct stub (executes shell tool event + edits file on disk, config_path=None)
            codex_stub = root / "codex_td.py"
            codex_stub.write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "if '--version' in args:\n"
                "    print('codex-cli 0.172.0')\n"
                "    raise SystemExit(0)\n"
                "prompt = sys.stdin.read()\n"
                "if 'Review the candidate diff' in prompt:\n"
                "    out = pathlib.Path(args[args.index('-o') + 1])\n"
                "    out.write_text(json.dumps({'candidate_id': 'c1', 'verdict': 'pass', 'reason': 'ok'}), encoding='utf-8')\n"
                "    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 11, 'output_tokens': 5}}))\n"
                "    raise SystemExit(0)\n"
                "assert '--dangerously-bypass-approvals-and-sandbox' in args\n"
                "if 'TAMPER_RO' in prompt:\n"
                "    pathlib.Path('tests/test_calc.py').write_text('hacked', encoding='utf-8')\n"
                "pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                "print(json.dumps({'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'pytest'}}))\n"
                "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 19, 'output_tokens': 7}}))\n",
                encoding="utf-8",
            )
            win_codex = WindowsCLIAdapter(
                "codex", Path(sys.executable), None, entry_script=codex_stub,
                coding_enabled=True, review_enabled=True, trusted_direct=True,
            )
            self.assertEqual(win_codex.execution_mode, "trusted_direct_coding")
            self.assertEqual(asyncio.run(win_codex.probe())["version"], "codex-cli 0.172.0")
            cand_c = asyncio.run(win_codex.execute_repo_coding(
                repo=repo, store=root / "c-codex.git", base=base,
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                target_files=["src/calc.py"], goal="Fix add", test_command=["pytest"],
            ))
            self.assertEqual(cand_c.usage, {"input_tokens": 19, "output_tokens": 7})
            # Read-only tamper still blocked even in trusted direct mode!
            with self.assertRaises(ValueError):
                asyncio.run(win_codex.execute_repo_coding(
                    repo=repo, store=root / "c-codex-ro.git", base=base,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    target_files=["src/calc.py"], goal="TAMPER_RO", test_command=["pytest"],
                ))
            rev_c = asyncio.run(win_codex.review_candidate({"candidate_id": "c1", "diff": "x"}))
            self.assertEqual(json.loads(rev_c.text)["verdict"], "pass")

            # 2. Claude Code trusted direct stub (uses Bash + Edit, config_path=None)
            claude_stub = root / "claude_td.py"
            claude_stub.write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "if '--version' in args:\n"
                "    print('2.1.331 (Claude Code)')\n"
                "    raise SystemExit(0)\n"
                "assert '--dangerously-skip-permissions' in args\n"
                "pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                "print(json.dumps({'type': 'system', 'subtype': 'init', 'tools': ['Bash', 'Read', 'Edit'], 'mcp_servers': []}))\n"
                "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Bash', 'input': {}}]}}))\n"
                "print(json.dumps({'type': 'result', 'is_error': False, 'result': 'done', 'usage': {'input_tokens': 21, 'output_tokens': 9}}))\n",
                encoding="utf-8",
            )
            win_claude = WindowsCLIAdapter(
                "claude_code", Path(sys.executable), None, entry_script=claude_stub,
                coding_enabled=True, review_enabled=False, trusted_direct=True,
            )
            cand_cl = asyncio.run(win_claude.execute_repo_coding(
                repo=repo, store=root / "c-claude.git", base=base,
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                target_files=["src/calc.py"], goal="Fix add", test_command=["pytest"],
            ))
            self.assertEqual(cand_cl.usage, {"input_tokens": 21, "output_tokens": 9})

            # 3. Pi trusted direct stub (uses bash + edit, config_path=None)
            pi_stub = root / "pi_td.py"
            pi_stub.write_text(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "if '--version' in args:\n"
                "    print('1.8.0')\n"
                "    raise SystemExit(0)\n"
                "pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                "print(json.dumps({'type': 'agent_start'}))\n"
                "print(json.dumps({'type': 'tool_execution_start', 'toolName': 'bash'}))\n"
                "print(json.dumps({'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'stop', 'content': [], 'usage': {'input': 13, 'output': 4}}}))\n"
                "print(json.dumps({'type': 'agent_end'}))\n",
                encoding="utf-8",
            )
            win_pi = WindowsCLIAdapter(
                "pi", Path(sys.executable), None, entry_script=pi_stub,
                coding_enabled=True, review_enabled=False, trusted_direct=True,
            )
            cand_pi = asyncio.run(win_pi.execute_repo_coding(
                repo=repo, store=root / "c-pi.git", base=base,
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                target_files=["src/calc.py"], goal="Fix add", test_command=["pytest"],
            ))
            self.assertEqual(cand_pi.usage, {"input_tokens": 13, "output_tokens": 4})

            # 4. Agy ACP trusted direct stub (requests execute tool permission -> approved, config_path=None)
            agy_stub = root / "agy_td.py"
            agy_stub.write_text(
                "import json, pathlib, sys\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line: continue\n"
                "    m = json.loads(line)\n"
                "    if m['method'] == 'initialize':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'protocolVersion':1,'agentInfo':{'version':'1.5.22'}}}), flush=True)\n"
                "    elif m['method'] == 'session/new':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'sessionId':'s1'}}), flush=True)\n"
                "    elif m['method'] in ('session/set_mode', 'session/set_model', 'authenticate'):\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{}}), flush=True)\n"
                "    elif m['method'] == 'session/prompt':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':77,'method':'session/request_permission','params':{'toolCall':{'kind':'execute','title':'run pytest'},'options':[{'optionId':'yes','kind':'allow_once'}]}}), flush=True)\n"
                "        rep = json.loads(sys.stdin.readline())\n"
                "        assert rep['result']['outcome']['optionId'] == 'yes'\n"
                "        pathlib.Path('src/calc.py').write_text('def add(a, b):\\n    return a + b\\n', encoding='utf-8')\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'stopReason':'end_turn','usage':{'inputTokens':16,'outputTokens':6}}}), flush=True)\n",
                encoding="utf-8",
            )
            win_agy = WindowsACPAdapter(
                "agy", Path(sys.executable), None, entry_script=agy_stub,
                coding_enabled=True, review_enabled=False, trusted_direct=True,
            )
            self.assertEqual(win_agy.execution_mode, "trusted_direct_acp_coding")
            cand_agy = asyncio.run(win_agy.execute_repo_coding(
                repo=repo, store=root / "c-agy.git", base=base,
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                target_files=["src/calc.py"], goal="Fix add", test_command=["pytest"],
            ))
            self.assertEqual(cand_agy.usage, {"input_tokens": 16, "output_tokens": 6})

    def test_trusted_arbitrary_cmd_regression_and_job_cancel(self):
        with TemporaryDirectory(prefix="pa-td-reg-") as temp:
            root = Path(temp)
            repo = root / "repo"
            # Non-Python batch test script checking content of value.txt
            runner = root / "run_check.cmd"
            runner.write_text(
                "@echo off\r\n"
                "findstr /C:\"FIXED\" value.txt >nul\r\n"
                "if errorlevel 1 (\r\n"
                "  echo BASELINE_FAIL\r\n"
                "  exit /b 1\r\n"
                ")\r\n"
                "echo CANDIDATE_PASS\r\n"
                "exit /b 0\r\n",
                encoding="ascii",
            )
            base = _init_repo(repo, {"value.txt": b"BROKEN\n"})
            store = root / "cand.git"
            cand = build_candidate(repo, store, base, {"value.txt"}, [SourceFile("value.txt", "100644", b"FIXED\n")])
            resolved = resolve_windows_command([str(runner)])
            self.assertIn("/c", resolved)

            evidence = collect_repo_evidence(
                repo=repo,
                store=store,
                base=base,
                candidate=cand,
                allowed_paths=["value.txt"],
                test_command=[str(runner)],
                windows_trusted_direct=True,
                require_failing_baseline=True,
            )
            self.assertEqual(evidence["baseline_exit"], 1)
            self.assertEqual(evidence["candidate_exit"], 0)
            self.assertEqual(evidence["regression_runtime"], "windows")
            self.assertEqual(evidence["regression_isolation"], "trusted_direct")

            # Verify cancel terminates a sleeping process cleanly via Job Object.
            cancel = Event()
            cancel.set()
            with self.assertRaises(InterruptedError):
                run_windows_trusted_test_revision(
                    repo, base, ["value.txt"], [sys.executable, "-c", "import time; time.sleep(10)"],
                    cancel=cancel,
                )

    def test_zero_config_trusted_direct_e2e_orchestration(self):
        with TemporaryDirectory(prefix="pa-td-e2e-") as temp:
            root = Path(temp)
            repo = root / "repo"
            runner = root / "check_fix.cmd"
            runner.write_text(
                "@echo off\r\n"
                "findstr /C:\"return a + b\" src\\calc.py >nul\r\n"
                "if errorlevel 1 exit /b 1\r\n"
                "exit /b 0\r\n",
                encoding="ascii",
            )
            base = _init_repo(repo, {"src/calc.py": b"def add(a, b):\n    return a - b\n"})
            db = root / "pa.sqlite3"
            tm = TaskManager(db)
            tm.migrate()
            proj = tm.register_project("TrustedDirectRepo", repo)
            pid = proj["id"]

            exe_stub = root / "discovered_cli.exe"
            exe_stub.write_bytes(b"stub")

            def fake_discover(cli_family: str):
                return exe_stub, None

            async def fake_probe(self):
                return {"runtime": "windows", "cli_family": self.cli_family, "version": f"{self.cli_family}-td", "protocol": self.worker_protocol}

            async def fake_coding(self, *, repo, store, base, allowed_paths, target_files, goal, test_command):
                commit = build_candidate(
                    repo, store, base, {"src/calc.py"},
                    [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
                )
                return CsvCandidate(commit, {"input_tokens": 10, "output_tokens": 5}, b"", b"")

            async def fake_review(self, evidence, *, readonly_files=None):
                return ReviewOutput(
                    text=json.dumps({
                        "candidate_id": evidence["candidate_id"],
                        "verdict": "pass", "checks": passing_checks(evidence),
                        "reason": f"trusted direct review by {self.engine_id}",
                    }),
                    events=b"",
                    usage={"input_tokens": 6, "output_tokens": 3},
                )

            token = "td-e2e-token"
            headers = {"Authorization": f"Bearer {token}", "Host": "127.0.0.1:8000"}
            # ZERO PA_WIN_TRUSTED_DIRECT, ZERO WSL, ZERO PA_WIN_PYTHON_ROOT, ZERO PA_WIN_*_CONFIG, ZERO project grants!
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("PA_")}
            clean_env.update({
                "PA_SESSION_TOKEN": token,
                "PA_DB_PATH": str(db),
                "PA_WORKERS": "2",
            })

            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch("core.api.discover_windows_cli", side_effect=fake_discover),
                patch.object(WindowsCLIAdapter, "probe", fake_probe),
                patch.object(WindowsCLIAdapter, "execute_repo_coding", fake_coding),
                patch.object(WindowsReviewAdapter, "probe", fake_probe),
                patch.object(WindowsReviewAdapter, "review_candidate", fake_review),
                patch.object(WindowsACPAdapter, "probe", fake_probe),
                patch.object(WindowsACPAdapter, "execute_repo_coding", fake_coding),
                patch.object(WindowsACPAdapter, "review_candidate", fake_review),
            ):
                app = create_app()
                with TestClient(app) as client:
                    caps = client.get("/system/capabilities", headers=headers).json()
                    self.assertTrue(caps["windows_trusted_direct"])
                    self.assertTrue(caps["worker_configured"])
                    self.assertEqual(caps["supported_runtimes"], ["windows"])
                    self.assertEqual(caps["regression_runtimes"], ["windows"])
                    self.assertEqual(caps["coding_engines"], ["win-codex", "win-claude-code", "win-pi", "win-agy"])
                    self.assertEqual(caps["review_engines"], ["win-codex", "win-claude-code", "win-pi", "win-agy"])

                    # Save project config with arbitrary .cmd test command (omitting regression_runtime defaults to windows).
                    cfg_res = client.put(
                        f"/projects/{pid}/config",
                        headers=headers,
                        json={
                            "base_ref": "refs/heads/main",
                            "test_command": [str(runner)],
                            "allowed_paths": ["src/calc.py"],
                            "coding_engine": "win-codex",
                            "review_engine": "win-agy",
                        },
                    )
                    self.assertEqual(cfg_res.status_code, 200, cfg_res.text)
                    self.assertEqual(cfg_res.json()["regression_runtime"], "windows")

                    plan = {
                        "project_id": pid,
                        "template": "multi_step",
                        "target_files": ["src/calc.py"],
                        "require_failing_baseline": True,
                        "nodes": [
                            {
                                "id": "c1", "role": "Coding", "depends_on": [],
                                "input": "src/calc.py", "artifact": "cand", "acceptance": "fix add",
                                "target_files": ["src/calc.py"], "preferred_engine": "win-codex", "engine_mode": "lock",
                            },
                            {
                                "id": "r1", "role": "Review", "depends_on": ["c1"],
                                "input": "cand", "artifact": "rev", "acceptance": "review",
                                "preferred_engine": "win-agy", "engine_mode": "lock",
                            },
                        ],
                    }
                    pf = client.post("/plans/preflight", headers=headers, json=plan).json()
                    self.assertFalse(pf["blocking"], pf)

                    sub = client.post(
                        "/tasks",
                        headers=headers,
                        json={
                            "project_id": pid,
                            "submission_key": "td-e2e-1",
                            "title": "Trusted direct fix",
                            "goal": "Fix add via trusted direct mode",
                            "custom_plan": plan,
                        },
                    )
                    self.assertEqual(sub.status_code, 201, sub.text)
                    tid = sub.json()["id"]

                    waiting = _wait_for_status(client, headers, tid, {"WAITING_APPROVAL", "BLOCKED"}, timeout=25.0)
                    self.assertEqual(waiting["status"], "WAITING_APPROVAL", waiting)

                    summary = client.get(f"/tasks/{tid}/summary", headers=headers).json()
                    cand_art = next(a for a in summary["artifacts"] if a["payload"].get("kind") == "tested_git_candidate")
                    self.assertEqual(cand_art["payload"]["baseline_exit"], 1)
                    self.assertEqual(cand_art["payload"]["candidate_exit"], 0)
                    self.assertEqual(cand_art["payload"]["regression_isolation"], "trusted_direct")

                    approvals = client.get("/approvals", headers=headers).json()
                    pending = next(a for a in approvals if a["task_id"] == tid and a["decision"] is None)
                    dec = client.post(
                        f"/tasks/{tid}/approvals/{pending['id']}",
                        headers=headers,
                        json={"decision": "approve", "comment": "Trusted direct E2E verified"},
                    )
                    self.assertEqual(dec.status_code, 200, dec.text)
                    done = _wait_for_status(client, headers, tid, {"SUCCEEDED", "BLOCKED"}, timeout=15.0)
                    self.assertEqual(done["status"], "SUCCEEDED", done)
                    self.assertEqual(read_delivery_ref(repo, "refs/heads/main"), base)
                    self.assertIsNotNone(read_delivery_ref(repo, f"refs/heads/pa/{tid}"))


if __name__ == "__main__":
    unittest.main()
