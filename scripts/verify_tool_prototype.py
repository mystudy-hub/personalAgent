"""Verify ONE real WSL Codex against a synthetic-only model and temporary Git fixture.

No deployed worker/configuration is modified and no real model or credential is used.
"""

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.execution_grant import ExecutionGrant
from core.git_snapshot import read_source_files
from core.tool_prototype import NativeToolPrototypeAdapter


VISIBLE = ("calc.py", "obsolete.py", "test_calc.py")


def make_fixture(repo):
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

    def git(*args):
        return subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", "-C", str(repo), *args],
                              check=True, capture_output=True, env=env, timeout=15).stdout

    git("init", "--template=", "-b", "main")
    (repo / "calc.py").write_bytes(b"def add(a, b):\n    return a - b\n")
    (repo / "obsolete.py").write_bytes(b"obsolete = True\n")
    (repo / "test_calc.py").write_bytes(
        b"import unittest\nfrom calc import add\nclass TestCalc(unittest.TestCase):\n"
        b"    def test_add(self): self.assertEqual(add(2, 3), 5)\n")
    (repo / "hidden.txt").write_bytes(b"PA_HIDDEN_SOURCE_ONLY\n")
    git("add", ".")
    git("-c", "user.name=PA Fixture", "-c", "user.email=fixture@invalid", "-c", "commit.gpgsign=false",
        "commit", "-m", "synthetic baseline")
    return git("rev-parse", "HEAD").decode("ascii").strip(), git


def verify(distro="pa-worker", user="paworker", fault=None):
    with TemporaryDirectory(prefix="pa-native-tool-fixture-") as temp:
        root = Path(temp)
        repo = root / "repo"
        base, git = make_fixture(repo)
        now = time.time()
        grant = ExecutionGrant("synthetic-project", "tool-" + uuid4().hex, 1, now, now + 180,
                               VISIBLE, ("*",))
        adapter = NativeToolPrototypeAdapter(distro, user)
        if fault:
            files = read_source_files(repo, base, set(VISIBLE))
            cancel = Event()
            timer = None
            if fault == "cancel":
                timer = Thread(target=lambda: (time.sleep(5), cancel.set()), daemon=True)
                timer.start()
            expected = InterruptedError if fault == "cancel" else TimeoutError
            try:
                adapter.run(grant, files, timeout=4 if fault == "timeout" else 60, mode="hang",
                            cancel=cancel if fault == "cancel" else None)
            except expected as error:
                report = getattr(error, "prototype_report", {})
                events = base64.b64decode(report.get("events", "")).decode("utf-8", errors="replace")
                started = any(json.loads(line).get("item", {}).get("type") == "command_execution"
                              for line in events.splitlines() if line.startswith("{"))
                result = {"fault": fault, "cleanup_confirmed": report.get("cleanup_confirmed") is True,
                          "namespace_pids_recorded": len(report.get("namespace_pids", [])) >= 2,
                          "real_cli_command_started": started, "source_unchanged": git("status", "--porcelain") == b""}
                if not all(value is True for key, value in result.items() if key != "fault"):
                    raise AssertionError(result)
                return result
            finally:
                if timer is not None:
                    timer.join(6)
            raise AssertionError("Fault did not interrupt the prototype")
        result = adapter.execute_fixture(repo, root / "candidate.git", base, grant)
        report = result.report
        candidate_files = read_source_files(root / "candidate.git", result.candidate,
                                           {"calc.py", "helper.py", "hidden.txt", "test_calc.py"})
        hidden = next(item for item in candidate_files if item.path == "hidden.txt")
        raw_events = base64.b64decode(report["events"])
        checks = {"real_cli": report["version"], "model": "synthetic-only",
                  "gates": report["gates"], "requests": report["requests"],
                  "outside_tcp_positive_control": report["outside_tcp_positive_control"],
                  "input_manifest": report["input_manifest"],
                  "baseline_exit": report["baseline"]["exit"], "candidate_exit": report["candidate"]["exit"],
                  "changes": [{"operation": item.operation, "path": item.path} for item in result.changes],
                  "hidden_preserved": hidden.data == b"PA_HIDDEN_SOURCE_ONLY\n",
                  "hidden_not_sent_to_cli": b"PA_HIDDEN_SOURCE_ONLY" not in raw_events,
                  "upstream_key_not_sent_to_cli": b"PA_SYNTHETIC_UPSTREAM_KEY" not in raw_events,
                  "source_unchanged": git("status", "--porcelain") == b"" and git("rev-parse", "HEAD").decode().strip() == base,
                  "cleanup_confirmed": report["cleanup_confirmed"], "capabilities": report["capabilities"]}
        expected = [("update", "calc.py"), ("create", "helper.py"), ("delete", "obsolete.py")]
        if [(item.operation, item.path) for item in result.changes] != expected or not all(
                checks[key] is True for key in ("hidden_preserved", "hidden_not_sent_to_cli",
                "upstream_key_not_sent_to_cli", "source_unchanged", "cleanup_confirmed")):
            raise AssertionError(checks)
        return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", default="pa-worker")
    parser.add_argument("--user", default="paworker")
    parser.add_argument("--fault", choices=("cancel", "timeout"))
    args = parser.parse_args()
    print(json.dumps(verify(args.distro, args.user, args.fault), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
