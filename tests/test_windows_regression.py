import base64
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest

from core.repo_execution import collect_repo_evidence
from core.windows_appcontainer import run_offline_appcontainer
from core.windows_regression import _windows_path, stage_python_runtime


class WindowsPathTests(unittest.TestCase):
    def test_reserved_and_ambiguous_paths_are_rejected(self):
        self.assertEqual(_windows_path("Src/示例.py"), "src/示例.py")
        for path in ("src/CON.py", "src/file.", ".PA-PYTHON/python.exe", ".Git/config", "a/../b", "a//b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _windows_path(path)


@unittest.skipUnless(os.name == "nt", "Windows AppContainer tests")
class WindowsRegressionTests(unittest.TestCase):
    def test_pinned_repo_evidence_and_binary_output(self):
        with TemporaryDirectory() as temp:
            repo = Path(temp)
            git_env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
            git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

            def git(*args):
                result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, env=git_env)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                return result.stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "PA Windows Fixture")
            git("config", "user.email", "fixture@example.invalid")
            (repo / "test_calc.py").write_text(
                "import os, unittest\nfrom calc import add\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertNotIn('PA_SESSION_TOKEN', os.environ)\n"
                "        self.assertFalse(os.path.exists('.git'))\n"
                "        self.assertEqual(add(2, 3), 5)\n", encoding="utf-8",
            )
            calc = repo / "calc.py"
            revisions = []
            for operator in ("-", "+"):
                calc.write_text(f"def add(a,b): return a {operator} b\n", encoding="utf-8")
                git("add", "calc.py", "test_calc.py")
                git("commit", "-m", "fixture")
                revisions.append(git("rev-parse", "HEAD").decode("ascii"))
            calc.write_text("raise RuntimeError('dirty checkout must not be used')\n", encoding="utf-8")
            evidence = collect_repo_evidence(
                repo=repo, store=repo, base=revisions[0], candidate=revisions[1],
                allowed_paths=["calc.py", "test_calc.py"], test_command=["python3", "-m", "unittest", "-v"],
                windows_python=Path(sys.base_prefix), require_failing_baseline=True,
            )
            self.assertEqual((evidence["baseline_exit"], evidence["candidate_exit"]), (1, 0))
            baseline = base64.b64decode(evidence["baseline_log"]["data"])
            candidate = base64.b64decode(evidence["candidate_log"]["data"])
            self.assertIn(b"AssertionError", baseline)
            self.assertIn(b"test_add", candidate)
            self.assertIn(b"OK", candidate)

    def test_output_limit_timeout_and_cancel_with_child(self):
        with TemporaryDirectory() as temp:
            work = Path(temp)
            python = stage_python_runtime(Path(sys.base_prefix), work / "runtime")
            command = [str(python), "-I", "-B", "-c"]
            with self.assertRaisesRegex(ValueError, "output limit"):
                run_offline_appcontainer([*command, "print('x' * 80000)"], work, max_output_bytes=512)
            with self.assertRaises(TimeoutError):
                run_offline_appcontainer([*command, "import time; time.sleep(10)"], work, timeout=0.15)

            child = "from pathlib import Path; import time; Path('child-ready').touch(); time.sleep(2); Path('child-late').touch()"
            source = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(10)"
            cancel = Event()

            def observe():
                deadline = time.monotonic() + 5
                while not (work / "child-ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                cancel.set()

            observer = Thread(target=observe)
            observer.start()
            try:
                with self.assertRaises(InterruptedError):
                    run_offline_appcontainer([*command, source], work, timeout=8, cancel=cancel)
            finally:
                observer.join()
            self.assertTrue((work / "child-ready").exists())
            time.sleep(2.1)
            self.assertFalse((work / "child-late").exists())

    def test_staged_runtime_is_readonly_to_appcontainer(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime_dir = root / "runtime"
            work = root / "work"
            work.mkdir()
            python = stage_python_runtime(Path(sys.base_prefix), runtime_dir)
            probe = (
                "from pathlib import Path; import sys\n"
                "target = Path(sys.executable).parent / 'tamper.txt'\n"
                "try:\n"
                "    target.write_bytes(b'owned')\n"
                "except OSError:\n"
                "    Path('denied.txt').write_bytes(b'ok')\n"
            )
            res = run_offline_appcontainer(
                [str(python), "-I", "-B", "-c", probe],
                work,
                readonly_dirs=(runtime_dir,),
            )
            self.assertEqual(res.exit_code, 0)
            self.assertTrue((work / "denied.txt").exists())
            self.assertFalse((runtime_dir / "tamper.txt").exists())
