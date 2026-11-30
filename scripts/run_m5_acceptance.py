"""Run the M5 V1.0 automated acceptance checks and collect performance/backup observations."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.claude_adapter import ClaudeCodeAdapter
from core.codex_adapter import CodexAdapter
from scripts.backup_restore import backup_database, restore_database, verify_sqlite


def run_step(label: str, cmd: list[str], *, cwd: Path = ROOT, timeout: float = 120) -> dict:
    start = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    elapsed = round(time.perf_counter() - start, 3)
    return {
        "label": label,
        "returncode": proc.returncode,
        "elapsed_seconds": elapsed,
        "stdout_tail": "\n".join(proc.stdout.splitlines()[-5:]),
        "stderr_tail": "\n".join(proc.stderr.splitlines()[-5:]),
    }


def measure_api_and_backup() -> dict:
    token = secrets.token_hex(16)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    opener = build_opener(ProxyHandler({}))

    with tempfile.TemporaryDirectory(prefix="pa-m5-perf-") as temp:
        root = Path(temp)
        repo = root / "repo"
        db = root / "pa.sqlite3"
        bak = root / "pa.backup.sqlite3"
        subprocess.run(["git", "init", "--quiet", "--template=", str(repo)], check=True)
        env = dict(os.environ, PA_SESSION_TOKEN=token, PA_PORT=str(port),
                   PA_DB_PATH=str(db), PA_SIM_WORKERS="2", PA_SIM_STEP_SECONDS="0.05")
        server = subprocess.Popen(
            [sys.executable, "-B", "-m", "core.api"], cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            # Wait ready
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    with opener.open(Request(f"http://127.0.0.1:{port}/health", headers=headers), timeout=2) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.05)

            # Measure 30 sequential /health latencies
            latencies_ms = []
            for _ in range(30):
                t0 = time.perf_counter()
                with opener.open(Request(f"http://127.0.0.1:{port}/health", headers=headers), timeout=5) as r:
                    assert r.status == 200
                latencies_ms.append((time.perf_counter() - t0) * 1000)

            # Register project and submit 20 concurrent tasks
            proj_req = Request(
                f"http://127.0.0.1:{port}/projects",
                data=json.dumps({"name": "PerfProj", "path": str(repo)}).encode(),
                headers=headers, method="POST",
            )
            with opener.open(proj_req, timeout=5) as r:
                proj = json.load(r)

            def submit_one(i: int) -> int:
                req = Request(
                    f"http://127.0.0.1:{port}/tasks",
                    data=json.dumps({
                        "project_id": proj["id"], "submission_key": f"perf-{i}",
                        "title": f"Task {i}", "goal": "Performance check",
                    }).encode(),
                    headers=headers, method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    return resp.status

            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=8) as pool:
                statuses = list(pool.map(submit_one, range(20)))
            submit_elapsed = round(time.perf_counter() - t0, 3)
            assert all(code == 201 for code in statuses), f"Unexpected statuses: {statuses}"

            # Live online backup while service is running
            bak_info = backup_database(db, bak)
        finally:
            server.terminate()
            server.wait(timeout=10)

        # Simulate corruption and verify restore
        db.write_bytes(b"corrupted")
        res_info = restore_database(bak, db, force=True)
        restored_version = verify_sqlite(db)
        latencies_ms.sort()
        return {
            "health_samples": len(latencies_ms),
            "health_p50_ms": round(statistics.median(latencies_ms), 2),
            "health_p95_ms": round(latencies_ms[int(len(latencies_ms) * 0.95)], 2),
            "health_max_ms": round(max(latencies_ms), 2),
            "concurrent_20_tasks_seconds": submit_elapsed,
            "online_backup_bytes": bak_info["bytes"],
            "restored_schema_version": restored_version,
            "restore_ok": res_info["schema_version"] >= 8,
        }


async def probe_wsl_engines(distro: str, user: str) -> dict:
    codex = await CodexAdapter(distro, user).probe()
    claude = await ClaudeCodeAdapter(distro, user).probe()
    return {"codex": codex, "claude_code": claude}


def main():
    report = {}
    py = sys.executable
    report["unit_and_lifecycle_suite"] = run_step(
        "unittest", [py, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"], timeout=120,
    )
    report["wsl_roundtrip"] = run_step(
        "wsl_roundtrip", [py, "-B", "scripts/check_m3_wsl_roundtrip.py", "--distro", "pa-worker", "--user", "paworker"],
    )
    report["wsl_dual_engine_probe"] = asyncio.run(probe_wsl_engines("pa-worker", "paworker"))
    npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
    report["frontend_build"] = run_step("frontend_build", [npm_cmd, "run", "build"], cwd=ROOT / "frontend")
    report["performance_and_backup"] = measure_api_and_backup()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if (report["unit_and_lifecycle_suite"]["returncode"] != 0
            or report["wsl_roundtrip"]["returncode"] != 0
            or report["frontend_build"]["returncode"] != 0
            or not report["performance_and_backup"]["restore_ok"]):
        sys.exit(1)


if __name__ == "__main__":
    main()
