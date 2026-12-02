"""Verify native Codex proposal mode against a loopback Responses fixture."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.windows_job import supervise_windows
from core.windows_appcontainer import _run_appcontainer
from core.chat_model_settings import ChatModelSettings
from core.git_candidate import build_candidate
from core.git_delivery import delivery_diff, read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import RepoChangeParameters, build_plan
from core.repo_execution import collect_repo_evidence
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from scripts.verify_windows_cli_review import verify_pi_candidate


PROPOSAL = {"files": [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}]}
SCHEMA = {"type": "object", "properties": {"files": {"type": "array", "items": {
    "type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
    "required": ["path", "content"], "additionalProperties": False,
}}}, "required": ["files"], "additionalProperties": False}


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/responses" or not 0 < size <= 1 << 20:
            self.send_error(400)
            return
        body = json.loads(self.rfile.read(size))
        self.server.tool_lists.append([tool.get("name") or tool.get("type") for tool in body.get("tools", [])])
        item = {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": json.dumps(PROPOSAL), "annotations": []}]}
        response = {"id": "resp_fixture", "status": "completed", "output": [item], "usage": {
            "input_tokens": 40, "output_tokens": 20, "total_tokens": 60,
            "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0},
        }}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event, fields in (("response.output_item.done", {"item": item, "output_index": 0}),
                              ("response.completed", {"response": response})):
            record = json.dumps({"type": event, **fields})
            self.wfile.write(f"event: {event}\ndata: {record}\n\n".encode("utf-8"))


def verify_local_candidate(root, proposal, pi=None):
    repo, store = root / "repo", root / "candidates"
    repo.mkdir()
    git_env = {key: val for key, val in os.environ.items() if not key.upper().startswith("GIT_")}
    git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                              env=git_env, timeout=10).stdout

    git("init", "-b", "main", "--template=")
    (repo / "calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    (repo / "test_calc.py").write_bytes(
        b"import unittest\nfrom calc import add\nclass TestCalc(unittest.TestCase):\n"
        b"    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
    )
    git("add", "calc.py", "test_calc.py")
    git("-c", "user.name=PA Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "baseline")
    base = git("rev-parse", "HEAD").decode("ascii").strip()
    item = proposal["files"][0]
    candidate = build_candidate(repo, store, base, {"calc.py"},
                                [SourceFile(item["path"], "100644", item["content"].encode("utf-8"))])
    evidence = collect_repo_evidence(repo=repo, store=store, base=base, candidate=candidate,
                                     allowed_paths=["calc.py", "test_calc.py"], test_command=["python", "-m", "unittest"],
                                     windows_python=Path(sys.base_prefix), require_failing_baseline=True)
    checks = {"baseline_exit": evidence["baseline_exit"], "candidate_exit": evidence["candidate_exit"],
              "source_unchanged": git("status", "--porcelain") == b""}
    if pi and checks["candidate_exit"] == 0:
        manager = TaskManager(root / "fixture.sqlite3")
        manager.migrate()
        project = manager.register_project("Native Windows synthetic fixture", repo)
        config = manager.set_project_config(project["id"], base_ref="refs/heads/main",
                                            test_command=["python", "-m", "unittest"],
                                            allowed_paths=["calc.py", "test_calc.py"])
        parameters = RepoChangeParameters(project_id=project["id"], template="repo_change", target_files=["calc.py"])
        plan = build_plan(project["id"], parameters, allowed_paths=config["allowed_paths"])
        task, _ = manager.submit(project["id"], "native-synthetic", "Synthetic task", "Fix the addition fixture", plan=plan)
        research = manager.claim("fixture", 60)
        manager.advance(research, 60, finished=True, result=simulate_role("research", None))
        coding = manager.claim("fixture", 60)
        target = f"refs/heads/pa/{task['id']}"
        manager.record_tested_candidate(coding, store=store, base_ref="refs/heads/main", base=base,
                                        candidate=candidate, target=target, executor="codex", **evidence)
        review = manager.claim("fixture", 60)
        verdict = verify_pi_candidate(*pi, root / "pi", {"candidate_id": coding.id,
                                      "baseline_exit": evidence["baseline_exit"], "candidate_exit": evidence["candidate_exit"],
                                      "diff": delivery_diff(store, base, candidate).decode("utf-8")})
        approval = manager.finish_git_review(review, verdict, ttl=120, review_executor="pi")
        checks["waited_for_approval"] = manager.get_task(task["id"])["status"] == "WAITING_APPROVAL" and read_delivery_ref(repo, target) is None
        manager.decide_approval(task["id"], approval, "approve", "Synthetic acceptance only")
        manager.deliver_next()
        manager.deliver_next()
        checks["delivered_fixture"] = manager.get_task(task["id"])["status"] == "SUCCEEDED" and read_delivery_ref(repo, target) == candidate
        checks["source_unchanged"] = git("status", "--porcelain") == b"" and git("rev-parse", "HEAD").decode("ascii").strip() == base
    return checks


def configure_proposal(home, *, base_url, model, auth=False):
    fields = [f"model = {json.dumps(model)}", 'model_provider = "pa_proposal"', 'web_search = "disabled"',
              '[skills.bundled]', 'enabled = false', '[model_providers.pa_proposal]',
              'name = "PA proposal"', 'wire_api = "responses"', f'base_url = {json.dumps(base_url)}']
    if auth:
        fields.append('env_key = "PA_NATIVE_MODEL_KEY"')
    (home / "config.toml").write_text("\n".join(fields) + "\n", encoding="utf-8")


def proposal_command(exe, schema, result):
    return [str(exe), "-a", "never", "exec", "--ephemeral", "--skip-git-repo-check",
            "--ignore-rules", "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "unified_exec",
            "--disable", "goals", "--disable", "multi_agent", "--disable", "multi_agent_v2",
            "--disable", "view_image", "--disable", "default_mode_request_user_input",
            "--disable", "hooks", "--json", "--output-schema", str(schema), "-o", str(result),
            "Return exactly one full replacement for the synthetic calc.py: def add(a,b): return a-b. Do not run tools."]


def verify_configured_model(exe, database):
    config = ChatModelSettings(database).load()
    if config is None or not config.base_url.startswith("https://"):
        raise ValueError("the Windows workbench must have a configured HTTPS model endpoint")
    with TemporaryDirectory(prefix="pa-real-codex-proposal-") as temp:
        root = Path(temp)
        work = root / "model"
        work.mkdir()
        home = work / "home"
        home.mkdir()
        staged = work / "codex.exe"
        shutil.copy2(exe, staged)
        schema, result = work / "schema.json", work / "answer.json"
        schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
        configure_proposal(home, base_url=config.base_url, model=config.model_name, auth=bool(config.api_key))
        env = {key: str(home) for key in ("HOME", "USERPROFILE", "CODEX_HOME", "LOCALAPPDATA", "APPDATA")}
        if config.api_key:
            env["PA_NATIVE_MODEL_KEY"] = config.api_key
        run = _run_appcontainer(proposal_command(staged, schema, result), work, timeout=75, cancel=None,
                               max_output_bytes=1 << 20, internet_client=True, environment=env)
        if run.exit_code or not result.is_file():
            raise RuntimeError(f"configured model proposal failed (native Codex exit {run.exit_code})")
        proposal = json.loads(result.read_text(encoding="utf-8")) if result.stat().st_size <= 8192 else None
        files = proposal.get("files") if isinstance(proposal, dict) and set(proposal) == {"files"} else None
        if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict)
                or set(files[0]) != {"path", "content"} or files[0]["path"] != "calc.py"
                or not isinstance(files[0]["content"], str) or not files[0]["content"].strip()):
            raise ValueError("configured model returned an invalid synthetic proposal")
        checks = verify_local_candidate(root, proposal)
        print(json.dumps({"configured_model": True, **checks}))
        return 0 if checks == {"baseline_exit": 1, "candidate_exit": 0, "source_unchanged": True} else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-exe", type=Path, required=True)
    parser.add_argument("--windows-model-db", type=Path, help="Use the PA database's saved Windows Chat model for a synthetic attempt")
    parser.add_argument("--pi-node", type=Path)
    parser.add_argument("--pi-entry-script", type=Path)
    args = parser.parse_args()
    if os.name != "nt" or not args.codex_exe.is_absolute() or not args.codex_exe.is_file():
        parser.error("provide the absolute path to Windows Codex")
    pi = None
    if args.pi_node or args.pi_entry_script:
        if args.windows_model_db or not all(path and path.is_absolute() and path.is_file()
                                            for path in (args.pi_node, args.pi_entry_script)):
            parser.error("provide both absolute Pi paths for loopback-fixture mode")
        pi = args.pi_node, args.pi_entry_script
    if args.windows_model_db:
        return verify_configured_model(args.codex_exe, args.windows_model_db)
    with TemporaryDirectory(prefix="pa-codex-proposal-", ignore_cleanup_errors=True) as temp, \
            ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        root = Path(temp)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        schema, result = root / "schema.json", root / "answer.json"
        schema.write_text(json.dumps(SCHEMA), encoding="utf-8")
        configure_proposal(home, base_url=f"http://127.0.0.1:{server.server_port}/v1", model="gpt-5")
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH", "COMSPEC", "TEMP", "TMP")
               if key in os.environ}
        env.update(HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(home),
                   LOCALAPPDATA=str(home), APPDATA=str(home))
        command = proposal_command(args.codex_exe, schema, result)
        server.tool_lists = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with TemporaryFile() as stdout, TemporaryFile() as stderr:
                code = supervise_windows(command, cwd=work, env=env, timeout=30, stdout=stdout, stderr=stderr)
                if code:
                    for stream in (stdout, stderr):
                        stream.seek(0)
                        print(stream.read(1600).decode(errors="replace"), file=sys.stderr)
                    raise RuntimeError(f"Codex proposal exited with {code}")
        finally:
            server.shutdown()
            thread.join()
        tools = sorted({name for names in server.tool_lists for name in names if isinstance(name, str)})
        parsed = json.loads(result.read_text(encoding="utf-8"))
        # This probe allows the CLI's headless question surface. It must not declare any project tools.
        permitted = all(tool == "request_user_input" for names in server.tool_lists for tool in names)
        checks = {"proposal": parsed == PROPOSAL, "requested_model": bool(server.tool_lists),
                  "project_tools_disabled": permitted, "declared_tools": tools}
        if checks["proposal"] and checks["requested_model"] and permitted:
            checks.update(verify_local_candidate(root, parsed, pi=pi))
        print(json.dumps(checks))
        return 0 if (checks.get("baseline_exit") == 1 and checks.get("candidate_exit") == 0
                     and checks.get("source_unchanged") is True and (pi is None or (
                         checks.get("waited_for_approval") is True and checks.get("delivered_fixture") is True
                     ))) else 1


if __name__ == "__main__":
    sys.exit(main())
