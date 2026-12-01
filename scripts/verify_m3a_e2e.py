"""End-to-end M3a verification against a dedicated WSL2 distro and real Codex CLI."""

import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.git_delivery import read_delivery_ref


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=30,
    ).stdout.strip()


def snapshot(repo: Path):
    return (
        git(repo, "symbolic-ref", "HEAD"),
        git(repo, "rev-parse", "HEAD"),
        git(repo, "status", "--porcelain"),
        (repo / ".git/index").read_bytes(),
    )


def load_model_env_from_wsl(source_distro: str) -> dict[str, str]:
    script = (
        "import json, os, pathlib, tomllib; "
        "p = pathlib.Path.home()/'.codex/config.toml'; "
        "d = tomllib.loads(p.read_text(encoding='utf-8')); "
        "cfg = d['model_providers'][d['model_provider']]; "
        "tok = cfg.get('experimental_bearer_token') or os.environ.get(cfg.get('env_key','OPENAI_API_KEY'), ''); "
        "print(json.dumps({'url': cfg['base_url'], 'model': d['model'], 'token': tok}))"
    )
    raw = subprocess.run(
        ["wsl.exe", "-d", source_distro, "--exec", "/usr/bin/python3.11", "-c", script],
        check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
    ).stdout
    data = json.loads(raw)
    return {
        "PA_MODEL_BASE_URL": data["url"].rstrip("/"),
        "PA_MODEL_NAME": data["model"],
        "PA_MODEL_API_KEY": data["token"],
    }


def api_request(opener, port: int, token: str, route: str, body=None, *, post: bool = False, method=None):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(f"http://127.0.0.1:{port}{route}", data, headers, method=method or ("POST" if post else None))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.load(resp)
    except HTTPError as resp:
        with resp:
            return resp.code, json.load(resp)


def wait_for(predicate, timeout: float, label: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except URLError:
            pass
        time.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for: {label}")


def inspect_wsl_processes(distro, user, marker, tracked=None, *, stall=False):
    observer = """
import json
import os
from pathlib import Path
import signal
import sys

marker = sys.argv[1].encode()
tracked = json.loads(sys.argv[2])
live = {}
found = {}
for path in Path('/proc').glob('[0-9]*/stat'):
    try:
        fields = path.read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            continue
        pid = path.parent.name
        live[pid] = (fields[1], fields[19])
        argv = (path.parent / 'cmdline').read_bytes().split(b'\\0')
        if b'codex' in argv[0].rsplit(b'/', 1)[-1] and any(marker in arg for arg in argv[1:]):
            found[pid] = fields[19]
            if sys.argv[3] == "stall":
                os.kill(int(pid), signal.SIGSTOP)
    except OSError:
        continue
for pid, (parent, started) in live.items():
    if tracked.get(pid) == started:
        found[pid] = started
while True:
    children = {pid: started for pid, (parent, started) in live.items() if parent in found and pid not in found}
    if not children:
        break
    found.update(children)
print(json.dumps(found))
"""
    proc = subprocess.run([
        "wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
        "/usr/bin/python3.11", "-I", "-c", observer, marker, json.dumps(tracked or {}),
        "stall" if stall else "inspect",
    ], capture_output=True, check=True, timeout=10)
    return json.loads(proc.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", default="pa-worker")
    parser.add_argument("--user", default="paworker")
    parser.add_argument("--model-source-distro", default="Ubuntu-22.04")
    parser.add_argument("--general-repo", action="store_true",
                        help="Verify V1.1 using Codex Coding and real Claude Code Review")
    parser.add_argument("--memory-loop", action="store_true",
                        help="Verify V1.3 memory guards with the general repository fixture")
    parser.add_argument("--interrupt", choices=("cancel", "service-killed", "timeout"),
                        help="Interrupt an observed real Codex process before approval")
    args = parser.parse_args()
    args.general_repo = args.general_repo or args.memory_loop or bool(args.interrupt)

    model_env = load_model_env_from_wsl(args.model_source_distro)
    opener = build_opener(ProxyHandler({}))
    token = secrets.token_hex(16)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    with tempfile.TemporaryDirectory(prefix="pa-m3a-e2e-") as temp:
        base_dir = Path(temp)
        repo = base_dir / "csv-repo"
        db_path = base_dir / "pa.sqlite3"
        if args.general_repo:
            repo.mkdir()
            git(repo, "init", "--initial-branch=main")
            (repo / "arithmetic.py").write_bytes(b"def multiply(a, b):\n    return a + b\n")
            (repo / "test_arithmetic.py").write_bytes(
                b"import unittest\nfrom arithmetic import multiply\n\n"
                b"class ArithmeticTests(unittest.TestCase):\n"
                b"    def test_multiply(self):\n        self.assertEqual(multiply(3, 4), 12)\n"
            )
            git(repo, "add", ".")
            git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--no-gpg-sign", "-m", "Arithmetic fixture")
        else:
            subprocess.run([sys.executable, "-B", str(ROOT / "scripts/init_csv_fixture.py"), str(repo)],
                           check=True, capture_output=True, timeout=20)
        git(repo, "config", "core.autocrlf", "true")
        (repo / "untracked.txt").write_bytes(b"operator-local-note\n")
        base_commit = git(repo, "rev-parse", "HEAD")
        before = snapshot(repo)

        # Register project ahead of time so PA_CSV_WORKER_PROJECTS and PA_REVIEW_DIFF_ENDPOINTS can bind its ID.
        from core.task_manager import TaskManager
        tm = TaskManager(db_path)
        tm.migrate()
        project = tm.register_project("CSV-Fixture", repo)
        project_id = project["id"]
        if args.general_repo:
            tm.set_project_config(project_id, base_ref="refs/heads/main",
                                  test_command=["python3", "-B", "-m", "unittest", "-q" if args.memory_loop else "-v"],
                                  allowed_paths=["arithmetic.py", "test_arithmetic.py"])
        responses_endpoint = model_env["PA_MODEL_BASE_URL"].rstrip("/") + "/responses"

        env = dict(os.environ)
        env.update(model_env)
        env.update(
            PA_SESSION_TOKEN=token,
            PA_PORT=str(port),
            PA_DB_PATH=str(db_path),
            PA_SIM_WORKERS="1",
            PA_SIM_STEP_SECONDS="0.1",
            PA_SIM_LEASE_SECONDS="5",
            PA_WSL_WORKER_DISTRO=args.distro,
            PA_WSL_WORKER_USER=args.user,
            PA_CSV_WORKER_PROJECTS=json.dumps({project_id: ["refs/heads/main", base_commit]}),
            PA_REVIEW_DIFF_ENDPOINTS=json.dumps({project_id: responses_endpoint}),
        )
        if args.general_repo:
            env.update(PA_WSL_CLAUDE_ENABLED="1", PA_CODING_ENGINES="codex",
                       PA_REVIEW_ENGINES="claude_code")
        if args.memory_loop:
            env.update(PA_REVIEW_LIMIT="1", PA_MEMORY_EXPORT_GRANTS="{}")
        server_log = base_dir / "server.log"
        log_handle = server_log.open("wb")
        server = subprocess.Popen(
            [sys.executable, "-B", "-m", "core.api"], cwd=str(ROOT), env=env,
            stdout=log_handle, stderr=subprocess.STDOUT,
        )
        try:
            wait_for(lambda: api_request(opener, port, token, "/health")[0] == 200, 15, "service health")
            print(f"PASS service started on 127.0.0.1:{port} (distro={args.distro}, user={args.user})", flush=True)

            def submit(key: str):
                params = {"project_id": project_id, "template": "csv_blank_line",
                          "source_file": "csv_import.py", "test": "unittest"}
                goal = "Fix physically empty CSV line producing an extra empty record"
                if args.general_repo:
                    params = {"project_id": project_id, "template": "repo_change",
                              "target_files": ["arithmetic.py"], "require_failing_baseline": True}
                    goal = (
                        f"Verification case {key}. The pinned baseline implementation returns a + b. "
                        "Replace that incorrect expression with a * b in arithmetic.py and save it. "
                        "This is a fresh workspace. Edit only arithmetic.py."
                    )
                status, task = api_request(opener, port, token, "/tasks", {
                    "project_id": project_id, "submission_key": key, "title": "Repair fixture",
                    "goal": goal,
                    "plan_parameters": params,
                }, post=True)
                assert status == 201, f"submit failed: {status} {task}"
                return task["id"]

            def submit_and_wait_approval(key: str, expected="WAITING_APPROVAL"):
                tid = submit(key)
                def check_done():
                    _, current = api_request(opener, port, token, f"/tasks/{tid}")
                    if current["status"] == expected:
                        return True
                    if current["status"] in ("BLOCKED", "FAILED", "CANCELLED"):
                        raise RuntimeError(f"Task {tid} stopped unexpectedly: {current}")
                    return False

                wait_for(check_done, 180, f"task {tid} {expected}")
                assert snapshot(repo) == before, "Repository changed before approval"
                status, approval = api_request(opener, port, token, f"/tasks/{tid}/approval")
                if expected == "BLOCKED":
                    assert status == 404, approval
                    return tid, None
                assert status == 200, f"approval fetch failed: {status} {approval}"
                ev = approval["evidence"]
                assert ev["baseline_exit"] == 1 and ev["candidate_exit"] == 0, f"bad evidence: {ev}"
                if args.general_repo:
                    assert ev["coding_executor"] == "codex" and ev["review_executor"] == "claude_code", ev
                return tid, approval

            if args.interrupt:
                marker = "pa-interrupt-" + secrets.token_hex(12)
                tid = submit(marker)
                def request(route, *, post=False):
                    status, data = api_request(opener, port, token, route, post=post)
                    assert status == 200, (status, data)
                    return data

                observed = {}
                def record_live():
                    observed.update(inspect_wsl_processes(
                        args.distro, args.user, marker, stall=args.interrupt == "timeout",
                    ))
                    return bool(observed)

                wait_for(record_live, 35, "live Codex process with fixture marker")
                print(f"PASS observed Codex before {args.interrupt}: {len(observed)} processes", flush=True)
                start = time.monotonic()
                if args.interrupt == "cancel":
                    request(f"/tasks/{tid}/cancel", post=True)
                elif args.interrupt == "service-killed":
                    server.kill()
                    server.wait(timeout=10)
                wait_for(lambda: not inspect_wsl_processes(args.distro, args.user, marker, observed),
                         135 if args.interrupt == "timeout" else 15, "fixture process tree exit")
                print(f"PASS zero observed processes remain after {time.monotonic() - start:.2f}s", flush=True)
                if args.interrupt == "service-killed":
                    server = subprocess.Popen(
                        [sys.executable, "-B", "-m", "core.api"], cwd=str(ROOT), env=env,
                        stdout=log_handle, stderr=subprocess.STDOUT,
                    )
                    wait_for(lambda: api_request(opener, port, token, "/health")[0] == 200, 15, "restarted service")
                expected = "CANCELLED" if args.interrupt == "cancel" else "BLOCKED"
                wait_for(lambda: request(f"/tasks/{tid}")["status"] == expected, 15, expected)
                if args.interrupt == "timeout":
                    log_handle.flush()
                    assert "exited with status 124" in server_log.read_text(encoding="utf-8", errors="replace")
                summary = request(f"/tasks/{tid}/summary")
                assert not any(a["payload"].get("kind") == "tested_git_candidate" for a in summary["artifacts"])
                assert read_delivery_ref(repo, f"refs/heads/pa/{tid}") is None
                assert snapshot(repo) == before
                print(f"PASS task {expected}, no candidate or delivery branch, checkout intact", flush=True)
                return

            # 1. Approve path
            approve_tid, approve_rec = submit_and_wait_approval("m3a-approve")
            print(f"PASS approve path reached WAITING_APPROVAL (task={approve_tid}, candidate={approve_rec['candidate'][:12]}, usage={approve_rec['evidence'].get('usage')})", flush=True)
            status, task = api_request(
                opener, port, token, f"/tasks/{approve_tid}/approvals/{approve_rec['id']}",
                {"decision": "approve", "comment": "M3a e2e approve"}, post=True,
            )
            assert status == 200 and task["status"] == "RUNNING"
            wait_for(lambda: api_request(opener, port, token, f"/tasks/{approve_tid}")[1]["status"] == "SUCCEEDED",
                     30, "approved delivery SUCCEEDED")
            delivered_ref = read_delivery_ref(repo, approve_rec["target"])
            assert delivered_ref == approve_rec["candidate"], f"ref mismatch: {delivered_ref}"
            _, final_approval = api_request(opener, port, token, f"/tasks/{approve_tid}/approval")
            assert final_approval["receipt"] == approve_rec["candidate"]
            status, summary = api_request(opener, port, token, f"/tasks/{approve_tid}/summary")
            assert status == 200 and summary["deliveries"][-1]["receipt"] == approve_rec["candidate"]
            assert snapshot(repo) == before, "Approve delivery modified checkout"
            print(f"PASS approve delivery verified: {approve_rec['target']} -> {delivered_ref[:12]} (checkout untouched)", flush=True)

            if args.memory_loop:
                def request(route, body=None, expected=200):
                    status, result = api_request(opener, port, token, route, body, post=body is not None)
                    assert status == expected, (route, status, result)
                    return result

                drafts = request(f"/tasks/{approve_tid}/memory-drafts", {})["drafts"]
                guard = next(draft for draft in drafts if draft["guard_spec"])
                guard["guard_spec"]["require_test_log_contains"] = ["test_multiply"]
                memory = request("/api/memory/write", guard, expected=201)
                recall = request("/api/memory/recall", {
                    "project_id": project_id, "event": "plan", "paths": ["arithmetic.py"],
                })
                assert memory["id"] in {item["id"] for item in recall["memories"]}
                blocked, _ = submit_and_wait_approval("v13-guard-blocked", "BLOCKED")
                events = request(f"/tasks/{blocked}/events")
                assert any(event["kind"] == "memory.guard_blocked" for event in events), events
                blocked_summary = request(f"/tasks/{blocked}/summary")
                assert {"coding", "review"} <= {row["stage"] for row in blocked_summary["recalled_memories"]}
                assert read_delivery_ref(repo, f"refs/heads/pa/{blocked}") is None
                print("PASS memory recalled in Coding and Review; guard prevented approval", flush=True)

                status, config = api_request(opener, port, token, f"/projects/{project_id}/config", {
                    "base_ref": "refs/heads/main", "allowed_paths": ["arithmetic.py", "test_arithmetic.py"],
                    "test_command": ["python3", "-B", "-m", "unittest", "-v"],
                }, method="PUT")
                assert status == 200, config
                allowed, approval = submit_and_wait_approval("v13-guard-evidence")
                request(f"/tasks/{allowed}/approvals/{approval['id']}", {"decision": "approve"})
                wait_for(lambda: request(f"/tasks/{allowed}")["status"] == "SUCCEEDED", 30, "guarded delivery")
                assert read_delivery_ref(repo, approval["target"]) == approval["candidate"]
                assert request(f"/tasks/{allowed}/approval")["receipt"] == approval["candidate"]
                print("PASS matching test evidence allowed approved delivery", flush=True)
                request("/api/memory/archive", {"id": memory["id"]})

            # 2. Reject path
            reject_tid, reject_rec = submit_and_wait_approval("m3a-reject")
            if args.memory_loop:
                assert request(f"/tasks/{reject_tid}/summary")["recalled_memories"] == []
                print("PASS archived memory was not recalled by the next task", flush=True)
            status, task = api_request(
                opener, port, token, f"/tasks/{reject_tid}/approvals/{reject_rec['id']}",
                {"decision": "reject", "comment": "M3a e2e reject"}, post=True,
            )
            assert status == 200 and task["status"] == "CANCELLED"
            assert read_delivery_ref(repo, reject_rec["target"]) is None
            assert snapshot(repo) == before, "Reject modified checkout"
            print(f"PASS reject path verified: task={reject_tid} CANCELLED, no branch created", flush=True)
        except Exception:
            log_handle.flush()
            tail = server_log.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
            print("--- server.log tail ---\n" + "\n".join(tail), file=sys.stderr, flush=True)
            raise
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
            log_handle.close()


if __name__ == "__main__":
    main()
