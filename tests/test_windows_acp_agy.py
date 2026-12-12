"""Tests for native Windows ACP integration (win-agy Coding + Review) and AppContainer bidirectional stdio."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.review_fixtures import passing_checks
from core.acp_client import extract_acp_usage, run_acp_stdio_session
from core.api import create_app
from core.claude_adapter import ReviewOutput
from core.csv_coding import CsvCandidate
from core.execution_options import display_target_label, infer_cli_family, infer_runtime, normalize_target_id
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.task_manager import TaskManager
from core.windows_acp_adapter import (
    WindowsACPAdapter,
    audit_acp_notifications,
    load_windows_acp_config,
    make_acp_permission_handler,
)
from core.windows_appcontainer import appcontainer_stdio_process
from core.windows_cli_adapter import WindowsCLIAdapter
from core.windows_regression import stage_python_runtime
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


FAKE_AGY_ACP_STUB = r"""
import json, os, pathlib, sys, time

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg["id"]
    method = msg["method"]
    params = msg.get("params") or {}
    if method == "initialize":
        print(json.dumps({
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.22"},
                "authMethods": [{"id": "gemini-api-key"}],
            },
        }), flush=True)
    elif method == "authenticate":
        assert params.get("methodId") == "gemini-api-key"
        assert os.environ.get("GEMINI_API_KEY") == "sk-agy"
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
    elif method == "session/new":
        print(json.dumps({
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "sessionId": "agy-sess-1",
                "modes": {"currentModeId": "default", "availableModes": [{"id": "default"}, {"id": "accept-edits"}]},
            },
        }), flush=True)
    elif method in ("session/set_model", "session/set_mode"):
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
    elif method == "session/prompt":
        prompt_text = params["prompt"][0]["text"]
        if "HANG_CANCEL" in prompt_text:
            time.sleep(10)
            continue
        if "Review the candidate diff" in prompt_text:
            if "BAD_REVIEW_TOOL" in prompt_text:
                print(json.dumps({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {"update": {"sessionUpdate": "tool_call", "kind": "read", "title": "read_file"}},
                }), flush=True)
            cid = "external-review-synthetic" if "external-review-synthetic" in prompt_text else "cand-agy"
            verdict = json.dumps({"candidate_id": cid, "verdict": "pass", "reason": "agy acp verified"})
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": verdict}}},
            }), flush=True)
            print(json.dumps({
                "jsonrpc": "2.0", "id": mid,
                "result": {"stopReason": "end_turn", "usage": {"inputTokens": 22, "outputTokens": 9, "cachedReadTokens": 3}},
            }), flush=True)
        else:
            if "BAD_EXEC" in prompt_text:
                print(json.dumps({
                    "jsonrpc": "2.0", "id": 9001, "method": "session/request_permission",
                    "params": {
                        "toolCall": {"kind": "execute", "title": "bash"},
                        "options": [{"optionId": "allow", "kind": "allow_once"}],
                    },
                }), flush=True)
                _reply = json.loads(sys.stdin.readline())
                print(json.dumps({
                    "jsonrpc": "2.0", "id": mid,
                    "result": {"stopReason": "end_turn", "usage": {"inputTokens": 5, "outputTokens": 2}},
                }), flush=True)
                continue
            # Request permission for allowed edit tool and verify host approves it.
            print(json.dumps({
                "jsonrpc": "2.0", "id": 9002, "method": "session/request_permission",
                "params": {
                    "toolCall": {"kind": "edit", "title": "edit src/calc.py"},
                    "options": [{"optionId": "allow_edit", "kind": "allow_once"}],
                },
            }), flush=True)
            perm_reply = json.loads(sys.stdin.readline())
            assert perm_reply["result"]["outcome"]["optionId"] == "allow_edit"
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {"update": {"sessionUpdate": "tool_call", "kind": "edit", "title": "edit src/calc.py"}},
            }), flush=True)
            pathlib.Path("src/calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            if "TAMPER_RO" in prompt_text:
                pathlib.Path("tests/test_calc.py").write_text("tampered", encoding="utf-8")
            print(json.dumps({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Fixed."}}},
            }), flush=True)
            print(json.dumps({
                "jsonrpc": "2.0", "id": mid,
                "result": {"stopReason": "end_turn", "usage": {"inputTokens": 31, "outputTokens": 14, "cachedReadTokens": 4}},
            }), flush=True)
"""


class WindowsAcpUnitTests(unittest.TestCase):
    def test_win_agy_target_normalization_and_config(self):
        self.assertEqual(normalize_target_id("win-agy"), "win-agy")
        self.assertEqual(normalize_target_id("win_agy"), "win-agy")
        self.assertEqual(normalize_target_id("windows-agy"), "win-agy")
        self.assertEqual(infer_runtime("win-agy"), "windows")
        self.assertEqual(infer_cli_family("win-agy"), "agy")
        self.assertEqual(display_target_label("win-agy"), "Windows · Agy")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "agy.json"
            cfg.write_text(json.dumps({
                "model": "gemini-3.1-pro",
                "api_key": "sk-agy",
                "base_url": "https://generativelanguage.googleapis.com",
                "auth_method": "gemini-api-key",
            }), encoding="utf-8")
            loaded = load_windows_acp_config("agy", cfg)
            self.assertEqual(loaded["model"], "gemini-3.1-pro")

            bad_auth = root / "bad_auth.json"
            bad_auth.write_text(json.dumps({
                "model": "gemini-3.1-pro",
                "api_key": "sk-agy",
                "auth_method": "unknown-auth",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_windows_acp_config("agy", bad_auth)

            bad_url = root / "bad_url.json"
            bad_url.write_text(json.dumps({
                "model": "gemini-3.1-pro",
                "api_key": "sk-agy",
                "base_url": "http://example.invalid",
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_windows_acp_config("agy", bad_url)

    def test_acp_usage_permission_handler_and_audit(self):
        self.assertEqual(
            extract_acp_usage({"usage": {"inputTokens": 12, "outputTokens": 7, "cachedReadTokens": 3}}),
            {"input_tokens": 12, "output_tokens": 7, "cached_input_tokens": 3},
        )
        self.assertEqual(
            extract_acp_usage({"usage": {"input_tokens": 10, "output_tokens": 5}}),
            {"input_tokens": 10, "output_tokens": 5},
        )

        # Review permission handler denies everything.
        rev_handler = make_acp_permission_handler(allow_file_tools=False)
        self.assertEqual(
            rev_handler("session/request_permission", {
                "toolCall": {"kind": "read", "title": "read file"},
                "options": [{"optionId": "ok", "kind": "allow_once"}],
            }),
            {"outcome": {"outcome": "cancelled"}},
        )

        # Coding permission handler allows edit/read, denies execute/shell.
        code_handler = make_acp_permission_handler(allow_file_tools=True)
        self.assertEqual(
            code_handler("session/request_permission", {
                "toolCall": {"kind": "edit", "title": "edit calc.py"},
                "options": [{"optionId": "ok", "kind": "allow_once"}],
            }),
            {"outcome": {"outcome": "selected", "optionId": "ok"}},
        )
        self.assertEqual(
            code_handler("session/request_permission", {
                "toolCall": {"kind": "execute", "title": "run bash"},
                "options": [{"optionId": "ok", "kind": "allow_once"}],
            }),
            {"outcome": {"outcome": "cancelled"}},
        )

        # Notification audits.
        audit_acp_notifications(
            [{"params": {"update": {"sessionUpdate": "tool_call", "kind": "edit", "title": "edit calc.py"}}}],
            allow_file_tools=True,
        )
        with self.assertRaises(ValueError):
            audit_acp_notifications(
                [{"params": {"update": {"sessionUpdate": "tool_call", "kind": "execute", "title": "bash"}}}],
                allow_file_tools=True,
            )
        with self.assertRaises(ValueError):
            audit_acp_notifications(
                [{"params": {"update": {"sessionUpdate": "tool_call", "kind": "read", "title": "read calc.py"}}}],
                allow_file_tools=False,
            )


@unittest.skipUnless(os.name == "nt", "Windows ACP adapter tests require Windows")
class WindowsAcpExecutionAndOrchestrationTests(unittest.TestCase):
    def test_synthetic_win_agy_acp_probe_coding_review_and_cancel(self):
        with TemporaryDirectory(prefix="pa-win-agy-stub-") as temp:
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
            stub = root / "agy_acp_stub.py"
            stub.write_text(FAKE_AGY_ACP_STUB, encoding="utf-8")
            cfg = root / "agy.json"
            cfg.write_text(json.dumps({
                "model": "gemini-3.1-pro",
                "api_key": "sk-agy",
                "auth_method": "gemini-api-key",
            }), encoding="utf-8")

            adapter = WindowsACPAdapter(
                "agy", Path(sys.executable), cfg, entry_script=stub,
                expected_version="1.5.22", use_appcontainer=False,
                coding_enabled=True, review_enabled=True,
            )
            probe = asyncio.run(adapter.probe())
            self.assertEqual(probe["version"], "1.5.22")
            self.assertEqual(probe["protocol"], "pa-win-acp-v1")

            # Coding happy path via ACP permission handshake + disk edit + candidate commit.
            cand = asyncio.run(adapter.execute_repo_coding(
                repo=repo, store=root / "cand.git", base=base,
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
                target_files=["src/calc.py"], goal="Fix add", test_command=["python", "-m", "unittest"],
            ))
            self.assertTrue(cand.commit)
            self.assertEqual(cand.usage, {"input_tokens": 31, "output_tokens": 14, "cached_input_tokens": 4})

            # Coding rejects shell/execute permission request & read-only file tampering.
            with self.assertRaises(ValueError):
                asyncio.run(adapter.execute_repo_coding(
                    repo=repo, store=root / "cand-bad-exec.git", base=base,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    target_files=["src/calc.py"], goal="BAD_EXEC", test_command=["python", "-m", "unittest"],
                ))
            with self.assertRaises(ValueError):
                asyncio.run(adapter.execute_repo_coding(
                    repo=repo, store=root / "cand-tamper.git", base=base,
                    allowed_paths=["src/calc.py", "tests/test_calc.py"],
                    target_files=["src/calc.py"], goal="TAMPER_RO", test_command=["python", "-m", "unittest"],
                ))

            # Tool-free Review happy path + rejection on any tool_call.
            rev = asyncio.run(adapter.verify_synthetic_review())
            self.assertEqual(json.loads(rev.text)["verdict"], "pass")
            self.assertEqual(rev.usage, {"input_tokens": 22, "output_tokens": 9, "cached_input_tokens": 3})

            with self.assertRaises(ValueError):
                asyncio.run(adapter.review_candidate({"candidate_id": "BAD_REVIEW_TOOL"}))

            # Cancellation cleanly terminates child process inside Job Object.
            async def cancel_review():
                task = asyncio.create_task(adapter.review_candidate({"candidate_id": "HANG_CANCEL"}))
                await asyncio.sleep(0.2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

            asyncio.run(cancel_review())

    def test_real_appcontainer_bidirectional_acp_stdio(self):
        with TemporaryDirectory(prefix="pa-ac-stdio-") as temp:
            root = Path(temp)
            work = root / "attempt"
            ws = work / "workspace"
            ro_py = root / "ro_python"
            work.mkdir()
            ws.mkdir()
            staged = stage_python_runtime(Path(sys.base_prefix), ro_py)
            stub = work / "acp_echo.py"
            stub.write_text(
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    m = json.loads(line)\n"
                "    if m['method'] == 'initialize':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'protocolVersion':1,'agentInfo':{'version':'1.0'}}}), flush=True)\n"
                "    elif m['method'] == 'session/new':\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'sessionId':'s1'}}), flush=True)\n"
                "    elif m['method'] == 'session/prompt':\n"
                "        print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'ac-ok'}}}}), flush=True)\n"
                "        print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':{'stopReason':'end_turn','usage':{'inputTokens':4,'outputTokens':2}}}), flush=True)\n",
                encoding="utf-8",
            )
            with appcontainer_stdio_process(
                [str(staged), "-I", "-B", str(stub)],
                work,
                timeout=20.0,
                internet_client=False,
                readonly_dirs=(ro_py,),
                cwd=ws,
            ) as handle:
                res = run_acp_stdio_session(handle.stdin, handle.stdout, cwd=str(ws), prompt="hello")
                self.assertEqual(res.text, "ac-ok")
                self.assertEqual(res.usage, {"input_tokens": 4, "output_tokens": 2})

    def test_pure_windows_e2e_orchestration_with_win_agy_acp(self):
        with TemporaryDirectory(prefix="pa-win-agy-e2e-") as temp:
            root = Path(temp)
            repo = root / "repo"
            base = _init_repo(repo, {
                "src/__init__.py": b"",
                "src/calc.py": b"def add(a, b):\n    return a - b\n",
                "tests/test_calc.py": (
                    b"import unittest\nfrom src.calc import add\n"
                    b"class T(unittest.TestCase):\n"
                    b"    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                ),
            })
            db = root / "pa.sqlite3"
            tm = TaskManager(db)
            tm.migrate()
            proj = tm.register_project("WinAgyRepo", repo)
            pid = proj["id"]

            exe_stub = root / "cli.exe"
            exe_stub.write_bytes(b"stub")
            agy_cfg = root / "agy.json"
            agy_cfg.write_text(json.dumps({"model": "gemini-3.1-pro", "api_key": "sk-agy"}), encoding="utf-8")
            codex_cfg = root / "codex.json"
            codex_cfg.write_text(json.dumps({
                "model": "gpt-5.4", "api_key": "sk-codex", "base_url": "https://api.example.invalid/v1",
            }), encoding="utf-8")

            token = "win-agy-e2e-token"
            headers = {"Authorization": f"Bearer {token}", "Host": "127.0.0.1:8000"}

            async def fake_probe(self):
                return {"runtime": "windows", "cli_family": self.cli_family, "version": "1.5.22", "protocol": self.worker_protocol}

            async def fake_agy_coding(self, *, repo, store, base, allowed_paths, target_files, goal, test_command):
                commit = build_candidate(
                    repo, store, base, {"src/calc.py"},
                    [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n")],
                )
                return CsvCandidate(commit, {"input_tokens": 15, "output_tokens": 8}, b"", b"")

            async def fake_review(self, evidence, *, readonly_files=None):
                return ReviewOutput(
                    text=json.dumps({
                        "candidate_id": evidence["candidate_id"],
                        "verdict": "pass", "checks": passing_checks(evidence),
                        "reason": f"reviewed by {self.engine_id}",
                    }),
                    events=b"",
                    usage={"input_tokens": 10, "output_tokens": 4},
                )

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("PA_WSL_", "PA_CSV_WORKER_"))}
            clean_env.update({
                "PA_SESSION_TOKEN": token,
                "PA_DB_PATH": str(db),
                "PA_WORKERS": "2",
                "PA_WIN_PYTHON_ROOT": str(Path(sys.base_prefix)),
                "PA_WIN_AGY_EXE": str(exe_stub),
                "PA_WIN_AGY_CONFIG": str(agy_cfg),
                "PA_WIN_CODEX_EXE": str(exe_stub),
                "PA_WIN_CODEX_CONFIG": str(codex_cfg),
                "PA_CODING_CLI_PROJECTS": json.dumps({"win-agy": [pid], "win-codex": [pid]}),
                "PA_REVIEW_CLI_PROJECTS": json.dumps({"win-agy": [pid], "win-codex": [pid]}),
                "PA_WIN_TRUSTED_DIRECT": "0",
            })

            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch.object(WindowsACPAdapter, "probe", fake_probe),
                patch.object(WindowsACPAdapter, "execute_repo_coding", fake_agy_coding),
                patch.object(WindowsACPAdapter, "review_candidate", fake_review),
                patch.object(WindowsCLIAdapter, "probe", fake_probe),
                patch.object(WindowsReviewAdapter, "probe", fake_probe),
                patch.object(WindowsReviewAdapter, "review_candidate", fake_review),
            ):
                app = create_app()
                with TestClient(app) as client:
                    caps = client.get("/system/capabilities", headers=headers).json()
                    self.assertIn("win-agy", caps["coding_engines"])
                    self.assertIn("win-agy", caps["review_engines"])
                    agy_opt = next(o for o in caps["execution_options"] if o["id"] == "win-agy")
                    self.assertEqual(agy_opt["runtime"], "windows")
                    self.assertEqual(agy_opt["cli_family"], "agy")
                    self.assertEqual(agy_opt["execution_mode"], "acp_coding")

                    cfg_res = client.put(
                        f"/projects/{pid}/config",
                        headers=headers,
                        json={
                            "base_ref": "refs/heads/main",
                            "test_command": ["python", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                            "allowed_paths": ["src/__init__.py", "src/calc.py", "tests/test_calc.py"],
                            "coding_engine": "win-agy",
                            "review_engine": "win-codex",
                            "allowed_runtimes": ["windows"],
                            "regression_runtime": "windows",
                        },
                    )
                    self.assertEqual(cfg_res.status_code, 200)

                    # Same-family win-agy coding + win-agy review must be rejected by preflight.
                    bad_plan = {
                        "project_id": pid,
                        "template": "multi_step",
                        "target_files": ["src/calc.py"],
                        "nodes": [
                            {
                                "id": "c1", "role": "Coding", "depends_on": [],
                                "input": "src/calc.py", "artifact": "cand", "acceptance": "fix",
                                "target_files": ["src/calc.py"], "preferred_engine": "win-agy", "engine_mode": "lock",
                            },
                            {
                                "id": "r1", "role": "Review", "depends_on": ["c1"],
                                "input": "cand", "artifact": "rev", "acceptance": "review",
                                "preferred_engine": "win-agy", "engine_mode": "lock",
                            },
                        ],
                    }
                    pf_bad = client.post("/plans/preflight", headers=headers, json=bad_plan).json()
                    self.assertTrue(pf_bad["blocking"])
                    self.assertIn("no_eligible_reviewer", [i["code"] for i in pf_bad["issues"]])

                    # Cross-family: win-agy Coding -> Windows AppContainer regression -> win-codex Review -> Delivery.
                    good_plan = {
                        "project_id": pid,
                        "template": "multi_step",
                        "target_files": ["src/calc.py"],
                        "require_failing_baseline": True,
                        "nodes": [
                            {
                                "id": "c1", "role": "Coding", "depends_on": [],
                                "input": "src/calc.py", "artifact": "cand", "acceptance": "fix add",
                                "target_files": ["src/calc.py"], "preferred_engine": "win-agy", "engine_mode": "lock",
                            },
                            {
                                "id": "r1", "role": "Review", "depends_on": ["c1"],
                                "input": "cand", "artifact": "rev", "acceptance": "review",
                                "preferred_engine": "win-codex", "engine_mode": "lock",
                            },
                        ],
                    }
                    sub = client.post(
                        "/tasks",
                        headers=headers,
                        json={
                            "project_id": pid,
                            "submission_key": "win-agy-e2e-1",
                            "title": "Fix add with win-agy ACP",
                            "goal": "Fix add using win-agy ACP",
                            "custom_plan": good_plan,
                        },
                    )
                    self.assertEqual(sub.status_code, 201, sub.text)
                    tid = sub.json()["id"]

                    waiting = _wait_for_status(client, headers, tid, {"WAITING_APPROVAL", "BLOCKED"}, timeout=30.0)
                    self.assertEqual(waiting["status"], "WAITING_APPROVAL", waiting)

                    approvals = client.get("/approvals", headers=headers).json()
                    pending = next(a for a in approvals if a["task_id"] == tid and a["decision"] is None)
                    dec = client.post(
                        f"/tasks/{tid}/approvals/{pending['id']}",
                        headers=headers,
                        json={"decision": "approve", "comment": "win-agy ACP E2E approved"},
                    )
                    self.assertEqual(dec.status_code, 200, dec.text)
                    done = _wait_for_status(client, headers, tid, {"SUCCEEDED", "BLOCKED"}, timeout=15.0)
                    self.assertEqual(done["status"], "SUCCEEDED", done)
                    self.assertEqual(read_delivery_ref(repo, "refs/heads/main"), base)
                    self.assertIsNotNone(read_delivery_ref(repo, f"refs/heads/pa/{tid}"))


if __name__ == "__main__":
    unittest.main()
