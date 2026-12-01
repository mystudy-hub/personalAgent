"""Verify V1.2 live capabilities on pa-worker:
1. Multi-step editable plan + real engine fallback (broken primary Codex -> live Claude Code).
2. Paired ControlledModelProxy isolation gate exercised from inside the real WSL2 worker.
"""

import argparse
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.agent_router import AgentRouter, RoutePolicy
from core.claude_adapter import ClaudeCodeAdapter
from core.codex_adapter import CodexAdapter
from core.git_delivery import read_delivery_ref
from core.model_proxy import ControlledModelProxy
from core.orchestrator import generate_editable_plan
from core.task_manager import TaskManager
from core.worker_protocol import ReviewResult, simulate_role
from core.worker_runtime import finish_repo_coding


def _init_calc_repo(repo: Path) -> str:
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src/calc.py").write_bytes(
        b"def add(a: int, b: int) -> int:\n"
        b"    return a + b\n"
    )
    (repo / "tests/test_calc.py").write_bytes(
        b"import unittest\n"
        b"from src.calc import add\n\n"
        b"class CalcTests(unittest.TestCase):\n"
        b"    def test_add(self):\n"
        b"        self.assertEqual(add(2, 3), 5)\n"
        b"    def test_sub_exists(self):\n"
        b"        from src.calc import sub\n"
        b"        self.assertEqual(sub(5, 2), 3)\n"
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


async def verify_live_fallback_and_review(distro: str, user: str) -> None:
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        repo = root / "calc-repo"
        _init_calc_repo(repo)

        tm = TaskManager(root / "v12-live.sqlite3")
        tm.migrate()
        proj = tm.register_project("CalcLive", repo)
        cfg = tm.set_project_config(
            proj["id"],
            base_ref="refs/heads/main",
            test_command=["python3", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
            allowed_paths=["src/calc.py", "tests/test_calc.py"],
        )

        plan = generate_editable_plan(
            proj["id"],
            "Implement sub(a, b) returning a - b in src/calc.py so tests/test_calc.py passes.",
            allowed_paths=cfg["allowed_paths"],
            target_files=["src/calc.py"],
            require_failing_baseline=True,
        )
        task, _ = tm.submit(
            proj["id"], "v12-live-fallback", "V1.2 Live Fallback",
            "Implement sub(a, b) returning a - b in src/calc.py so tests/test_calc.py passes.",
            plan=plan,
        )

        for expected_id in ("research_scope", "research_tests"):
            att = tm.claim("live-worker", 10)
            assert att is not None and att.node_id == expected_id
            tm.advance(att, 10, finished=True, result=simulate_role("research", None).model_dump())

        broken_codex = CodexAdapter(distro, user, expected_version="99.99.99-unavailable")
        real_claude = ClaudeCodeAdapter(distro, user)
        router = AgentRouter(
            [broken_codex, real_claude],
            policy=RoutePolicy(coding_order=("codex", "claude_code"), review_order=("codex", "claude_code")),
        )

        coding_attempt = tm.claim("live-worker", 120)
        assert coding_attempt is not None and coding_attempt.node_id == "coding_impl"
        await finish_repo_coding(
            tm, coding_attempt, asyncio.Event(), 120,
            (router, distro, user, {}),
        )
        after_coding = tm.get_task(task["id"])
        if after_coding["status"] == "BLOCKED":
            raise RuntimeError(f"Fallback coding blocked: {after_coding['blocked_reason']}")

        review_attempt = tm.claim("live-worker", 60)
        assert review_attempt is not None and review_attempt.node_id == "review_verify"
        cand = tm.role_input(review_attempt)
        assert cand is not None
        payload = cand["payload"]
        if payload["executor"] != "claude_code":
            raise RuntimeError(f"Expected fallback coding executor claude_code, got {payload['executor']}")
        if payload["baseline_exit"] != 1 or payload["candidate_exit"] != 0:
            raise RuntimeError(
                f"Unexpected regression exits: baseline={payload['baseline_exit']}, candidate={payload['candidate_exit']}"
            )

        # Verify real Claude Code review on the fallback candidate, then approve & deliver.
        await real_claude.probe()
        review_out = await real_claude.review_candidate({
            "candidate_id": cand["attempt_id"],
            "command": payload["command"],
            "baseline_exit": payload["baseline_exit"],
            "candidate_exit": payload["candidate_exit"],
            "diff": payload["diff"],
        })
        cleaned = review_out.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        if not cleaned:
            raise RuntimeError(f"Empty review text; tail events={review_out.events.splitlines()[-3:]!r}")
        verdict = ReviewResult.model_validate_json(cleaned)
        if verdict.verdict != "pass":
            raise RuntimeError(f"Claude review did not pass: {verdict}")
        aid = tm.finish_git_review(review_attempt, verdict, ttl=3600, review_executor="claude_code")
        assert aid is not None
        tm.decide_approval(task["id"], aid, "approve", "Live fallback verified")
        assert tm.deliver_next()
        assert tm.deliver_next()
        summary = tm.summary(task["id"])
        assert summary["status"] == "SUCCEEDED"
        assert read_delivery_ref(repo, f"refs/heads/pa/{task['id']}") == summary["deliveries"][0]["receipt"]
        print(
            "PASS live fallback:",
            json.dumps({
                "coding_executor": payload["executor"],
                "review_executor": summary["deliveries"][0]["evidence"]["review_executor"],
                "baseline_exit": payload["baseline_exit"],
                "candidate_exit": payload["candidate_exit"],
                "receipt": summary["deliveries"][0]["receipt"][:12],
            }),
            flush=True,
        )


def verify_wsl_proxy_gate(distro: str, user: str) -> None:
    received = []

    class UpstreamHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("Authorization"), body.get("model")))
            out = json.dumps({"ok": True, "echo": body.get("model")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    Thread(target=upstream.serve_forever, daemon=True).start()
    proxy = ControlledModelProxy(
        f"http://127.0.0.1:{upstream.server_port}",
        "host-only-secret-key",
        bind_host="0.0.0.0",
    )
    proxy.start()
    try:
        grant = proxy.issue_grant(
            project_id="proj-live", attempt_id="att-live-1",
            allowed_models={"claude-sonnet-5-5"}, max_requests=1,
        )
        wsl_script = f"""
import json, socket, struct, urllib.error, urllib.request
def default_gw():
    with open("/proc/net/route") as fh:
        for line in fh.readlines()[1:]:
            cols = line.strip().split()
            if len(cols) >= 3 and cols[1] == "00000000":
                return socket.inet_ntoa(struct.pack("<L", int(cols[2], 16)))
    return "127.0.0.1"
base = f"http://{{default_gw()}}:{proxy.port}"
tok = {grant.token!r}
def call(payload, token=None):
    headers = {{"Content-Type": "application/json"}}
    if token:
        headers["Authorization"] = f"Bearer {{token}}"
    req = urllib.request.Request(base + "/v1/messages", data=json.dumps(payload).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as err:
        return err.code, json.load(err)
res = {{
    "positive": call({{"model": "claude-sonnet-5-5"}}, tok),
    "no_token": call({{"model": "claude-sonnet-5-5"}}, None)[0],
    "forbidden_model": call({{"model": "unapproved-model"}}, tok)[0],
    "quota_exceeded": call({{"model": "claude-sonnet-5-5"}}, tok)[0],
}}
print(json.dumps(res))
"""
        proc = subprocess.run(
            ["wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec", "/usr/bin/python3.11", "-c", wsl_script],
            capture_output=True, timeout=20,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(f"WSL proxy gate probe failed ({proc.returncode}): {stderr or stdout}")
        data = json.loads(stdout.strip().splitlines()[-1])
        assert data["positive"] == [200, {"ok": True, "echo": "claude-sonnet-5-5"}], data
        assert data["no_token"] == 401, data
        assert data["forbidden_model"] == 403, data
        assert data["quota_exceeded"] == 429, data
        assert received == [("/v1/messages", "Bearer host-only-secret-key", "claude-sonnet-5-5")], received
        print("PASS WSL2 paired model proxy gate:", json.dumps(data), flush=True)
    finally:
        proxy.close()
        upstream.shutdown()
        upstream.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", default="pa-worker")
    parser.add_argument("--user", default="paworker")
    args = parser.parse_args()
    verify_wsl_proxy_gate(args.distro, args.user)
    asyncio.run(verify_live_fallback_and_review(args.distro, args.user))


if __name__ == "__main__":
    main()
