import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

import httpx

from core.api import create_app
from core.windows_cli_catalog import _CATALOG_LOCKS, _codex_models, windows_cli_catalog
from core.windows_job import _kernel, gated_windows_popen, supervise_windows, windows_job_guard


@unittest.skipUnless(os.name == "nt", "Windows Job Object tests")
class WindowsJobTests(unittest.TestCase):
    def test_completion_timeout_and_cancel(self):
        with TemporaryDirectory() as temp, open(Path(temp) / "output", "w+b") as output:
            def run(code, timeout=5, cancel=None, stdin_path=None):
                return supervise_windows([sys.executable, "-I", "-c", code], timeout=timeout,
                                         cwd=temp, env=os.environ.copy(), stdout=output,
                                         stderr=output, cancel=cancel, stdin_path=stdin_path)

            self.assertEqual(run("raise SystemExit(13)"), 13)
            packet = Path(temp) / "input"
            packet.write_bytes("内容\n".encode("utf-8") * 20000)
            self.assertEqual(run("import sys; assert len(sys.stdin.buffer.read()) == 140000", stdin_path=packet), 0)
            self.assertEqual(run("import time; time.sleep(30)", timeout=0.5), 124)

            marker = Path(temp) / "child-ready"
            late = Path(temp) / "child-escaped"
            child = f"from pathlib import Path; import time; Path({str(marker)!r}).touch(); time.sleep(1.5); Path({str(late)!r}).touch()"
            parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(30)"
            cancel = threading.Event()

            def cancel_after_spawn():
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                cancel.set()

            observer = threading.Thread(target=cancel_after_spawn)
            observer.start()
            try:
                self.assertEqual(run(parent, timeout=8, cancel=cancel), 125)
            finally:
                observer.join()
            self.assertTrue(marker.exists())
            time.sleep(1.6)
            self.assertFalse(late.exists())

    def test_controller_exit_closes_the_job(self):
        project = Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as temp, open(Path(temp) / "output", "w+b") as output:
            marker = Path(temp) / "child-ready"
            late = Path(temp) / "child-escaped"
            child = f"from pathlib import Path; import time; Path({str(marker)!r}).touch(); time.sleep(2); Path({str(late)!r}).touch()"
            code = f"""
import os, sys
sys.path.insert(0, {str(project)!r})
from core.windows_job import supervise_windows
supervise_windows([sys.executable, '-I', '-c', {child!r}], timeout=30, cwd={temp!r},
                  env=os.environ.copy(), stdout=sys.stdout, stderr=sys.stderr)
"""
            with subprocess.Popen([sys.executable, "-I", "-c", code], stdout=output, stderr=output) as controller:
                try:
                    deadline = time.monotonic() + 5
                    while not marker.exists() and controller.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(marker.exists())
                finally:
                    if controller.poll() is None:
                        controller.kill()
            time.sleep(2.1)
            self.assertFalse(late.exists())

    def test_job_guard_and_codex_catalog_timeout(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "guard-ready"
            late = root / "guard-escaped"
            child_code = (
                f"from pathlib import Path; import time; "
                f"Path({str(marker)!r}).touch(); time.sleep(1.5); Path({str(late)!r}).touch()"
            )
            parent_code = (
                f"import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-I', '-c', {child_code!r}]); time.sleep(30)"
            )
            proc = subprocess.Popen([sys.executable, "-I", "-c", parent_code], cwd=root)
            try:
                with windows_job_guard(proc.pid):
                    deadline = time.monotonic() + 5
                    while not marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(marker.exists())
            finally:
                proc.wait(timeout=3)
            time.sleep(1.6)
            self.assertFalse(late.exists())

            # Test normal Codex catalog handshake and gated subprocess tree cleanup
            fake_server = (
                "import json, sys\n"
                "for raw in sys.stdin:\n"
                "    msg = json.loads(raw)\n"
                "    if msg.get('method') == 'initialize':\n"
                "        print(json.dumps({'id': msg['id'], 'result': {}}), flush=True)\n"
                "    elif msg.get('method') == 'model/list':\n"
                "        print(json.dumps({'id': msg['id'], 'result': {'data': [{'model': 'gpt-5-codex'}]}}), flush=True)\n"
                "        break\n"
            )

            def fake_gated(code):
                def _ctx(_cmd, *, cwd, env, active_process_limit=32):
                    return gated_windows_popen(
                        [sys.executable, "-I", "-c", code],
                        cwd=cwd, env=env, active_process_limit=active_process_limit,
                    )
                return _ctx

            empty_appdata = str(root / "empty-appdata")
            with patch.dict(os.environ, {"APPDATA": empty_appdata}), \
                 patch("core.windows_cli_catalog.shutil.which", return_value=str(root / "codex.exe")), \
                 patch("core.windows_cli_catalog.gated_windows_popen", side_effect=fake_gated(fake_server)):
                ok_res = windows_cli_catalog("codex")
            self.assertEqual(ok_res, {"status": "ready", "models": ["gpt-5-codex"]})

            # Spawn a grandchild immediately after gate opens, then time out -> grandchild must be killed by Job
            gc_ready = root / "gc-ready"
            gc_escaped = root / "gc-escaped"
            gc_code = (
                f"from pathlib import Path; import time; "
                f"Path({str(gc_ready)!r}).touch(); time.sleep(1.5); Path({str(gc_escaped)!r}).touch()"
            )
            spawning_hang = (
                f"import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-I', '-c', {gc_code!r}]); time.sleep(30)"
            )
            real_monotonic = time.monotonic

            def wait_then_expire():
                deadline = real_monotonic() + 5
                while not gc_ready.exists() and real_monotonic() < deadline:
                    time.sleep(0.02)
                return real_monotonic() + 20.0

            monotonic_calls = 0

            def fake_monotonic():
                nonlocal monotonic_calls
                monotonic_calls += 1
                if monotonic_calls == 1:
                    return 100.0
                if monotonic_calls == 2:
                    return wait_then_expire()
                return real_monotonic() + 20.0

            with patch.dict(os.environ, {"APPDATA": empty_appdata}), \
                 patch("core.windows_cli_catalog.shutil.which", return_value=str(root / "codex.exe")), \
                 patch("core.windows_cli_catalog.gated_windows_popen", side_effect=fake_gated(spawning_hang)), \
                 patch("core.windows_cli_catalog.time.monotonic", side_effect=fake_monotonic):
                timeout_res = windows_cli_catalog("codex")
            self.assertEqual(timeout_res, {"status": "failed", "models": []})
            self.assertTrue(gc_ready.exists())
            time.sleep(1.6)
            self.assertFalse(gc_escaped.exists())

            # If AssignProcessToJobObject fails before gate opens, target command must never execute or spawn
            pre_gate_ran = root / "pre-gate-ran"
            should_never_run = f"from pathlib import Path; Path({str(pre_gate_ran)!r}).touch()"
            real_popen = subprocess.Popen
            launched: list[subprocess.Popen] = []

            def record_launcher(cmd, **kwargs):
                proc = real_popen(cmd, **kwargs)
                launched.append(proc)
                return proc

            real_api = _kernel()

            class FailingAssignApi:
                def __getattr__(self, name):
                    if name == "AssignProcessToJobObject":
                        return lambda _job, _proc: 0
                    return getattr(real_api, name)

            with patch("core.windows_job._kernel", return_value=FailingAssignApi()), \
                 patch("core.windows_job.subprocess.Popen", side_effect=record_launcher):
                with self.assertRaises(OSError):
                    with gated_windows_popen([sys.executable, "-I", "-c", should_never_run],
                                             cwd=root, env=os.environ.copy()):
                        pass
            self.assertEqual(len(launched), 1)
            self.assertIsNotNone(launched[0].poll())
            self.assertFalse(pre_gate_ran.exists())

            # Busy lock must return status="busy" immediately without queuing worker threads
            lock = _CATALOG_LOCKS["codex"]
            self.assertTrue(lock.acquire(blocking=False))
            try:
                self.assertEqual(windows_cli_catalog("codex"), {"status": "busy", "models": []})
            finally:
                lock.release()


class WindowsCliCatalogApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_windows_cli_models_endpoint_coalesces_concurrent_requests(self):
        calls = 0

        def fake_catalog(engine):
            nonlocal calls
            calls += 1
            time.sleep(0.15)
            return {"status": "ready", "models": [f"{engine}-model"]}

        with TemporaryDirectory() as temp, patch.object(os, "environ", os.environ | {
            "PA_SESSION_TOKEN": "fixture", "PA_PORT": "18209", "PA_DB_PATH": str(Path(temp) / "db.sqlite3"),
            "PA_WIN_TRUSTED_DIRECT": "0",
        }), patch("core.windows_cli_catalog.windows_cli_catalog", side_effect=fake_catalog):
            app = create_app()
            hdr = {"Authorization": "Bearer fixture", "Host": "127.0.0.1:18209"}
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18209") as client:
                r1, r2, r3 = await asyncio.gather(
                    client.get("/system/windows-cli/codex/models", headers=hdr),
                    client.get("/system/windows-cli/codex/models", headers=hdr),
                    client.get("/system/windows-cli/codex/models", headers=hdr),
                )
        self.assertEqual(calls, 1)
        for resp in (r1, r2, r3):
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"status": "ready", "models": ["codex-model"]})
