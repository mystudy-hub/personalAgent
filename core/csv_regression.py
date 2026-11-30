"""Run a pinned CSV revision in the WSL test boundary and retain its raw log."""

import base64
import json
import os
from pathlib import Path
import subprocess

from core.git_snapshot import read_source_files
from core.csv_scope import CSV_INPUTS


def run_csv_revision(repo: Path, commit: str, distro: str, user: str) -> tuple[int, bytes]:
    files = read_source_files(repo, commit, CSV_INPUTS)
    payload = {item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode("ascii")}
               for item in files}
    runner = Path(__file__).with_name("wsl_csv_tests.py").read_text(encoding="utf-8")
    environment = {key: value for key, value in os.environ.items() if key.upper() != "WSLENV"}
    result = subprocess.run(
        ["wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
         "/usr/bin/python3", "-I", "-c", runner],
        input=json.dumps(payload).encode("ascii"), capture_output=True, timeout=45, check=True,
        env=environment,
    )
    report = json.loads(result.stdout)
    return report["exit"], base64.b64decode(report["output"], validate=True)


def collect_csv_evidence(*, repo, store, base, candidate, distro, user):
    baseline_exit, baseline = run_csv_revision(repo, base, distro, user)
    candidate_exit, regression = run_csv_revision(store, candidate, distro, user)
    if (baseline_exit != 1 or b"Ran 4 tests" not in baseline
            or b"FAIL: test_skips_empty_line_between_records" not in baseline
            or b"FAILED (failures=1)" not in baseline):
        raise ValueError("baseline did not reproduce the registered CSV failure")
    if candidate_exit == 0 and (b"Ran 4 tests" not in regression or not regression.rstrip().endswith(b"OK")):
        raise ValueError("candidate regression did not produce the expected test summary")
    def log_payload(raw):
        return {"encoding": "base64", "data": base64.b64encode(raw).decode("ascii")}
    return {"baseline_log": log_payload(baseline), "candidate_log": log_payload(regression),
            "baseline_exit": baseline_exit, "candidate_exit": candidate_exit}
