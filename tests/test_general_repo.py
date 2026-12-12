import asyncio
from pathlib import Path
from shutil import copytree
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from tests.review_fixtures import passing_checks
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_delivery import read_delivery_ref
from core.git_snapshot import SourceFile
from core.orchestrator import RepoChangeParameters, build_plan
from core.project_inspector import inspect_project_structure, validate_repo_relative_path
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_repo_coding


class GeneralRepoTests(unittest.TestCase):
    def test_project_inspector_and_path_validation(self):
        for bad in ("", "/etc/passwd", "../secret.py", "a/../../b.py", ".git/config", "a\\b.py"):
            with self.assertRaises(ValueError):
                validate_repo_relative_path(bad)
        self.assertEqual(validate_repo_relative_path("src/calc.py"), "src/calc.py")

        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "src/calc.py").write_bytes(b"def add(a, b): return a + b\n")
            (repo / "tests/test_calc.py").write_bytes(b"import unittest\n")
            subprocess.run(["git", "-C", temp, "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", temp, "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", temp, "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
                 "-c", "commit.gpgsign=false", "commit", "-m", "init"],
                check=True, capture_output=True,
            )
            # Untracked file must not appear in Git HEAD structure scan
            (repo / "dirty_untracked.py").write_bytes(b"ignored")
            info = inspect_project_structure(repo)
            self.assertEqual(info["branch"], "refs/heads/main")
            self.assertEqual(info["file_count"], 2)
            self.assertEqual(info["files"], ["src/calc.py", "tests/test_calc.py"])
            self.assertEqual(info["extensions"], {".py": 2})

    def test_repo_change_template_enforces_allowed_paths_and_delivers_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "calc-repo"
            (repo / "src").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            (repo / "src/calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
            (repo / "tests/test_calc.py").write_bytes(
                b"import unittest\nfrom src.calc import add\n"
                b"class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(1, 2), 3)\n"
            )
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
                 "-c", "commit.gpgsign=false", "commit", "-m", "init"],
                check=True, capture_output=True,
            )
            base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

            tm = TaskManager(root / "v11.sqlite3")
            tm.migrate()
            proj = tm.register_project("Calc", repo)
            cfg = tm.set_project_config(
                proj["id"],
                base_ref="refs/heads/main",
                test_command=["python3", "-B", "-m", "unittest", "-v"],
                allowed_paths=["src/calc.py", "tests/test_calc.py"],
            )
            self.assertEqual(cfg["allowed_paths"], ["src/calc.py", "tests/test_calc.py"])

            # Target outside allowed_paths must be rejected
            with self.assertRaises(ValueError):
                build_plan(
                    proj["id"],
                    RepoChangeParameters(project_id=proj["id"], template="repo_change", target_files=["README.md"]),
                    allowed_paths=cfg["allowed_paths"],
                )

            plan = build_plan(
                proj["id"],
                RepoChangeParameters(
                    project_id=proj["id"], template="repo_change",
                    target_files=["src/calc.py"], require_failing_baseline=False,
                ),
                allowed_paths=cfg["allowed_paths"],
            )
            task, _ = tm.submit(proj["id"], "calc-sub", "Add multiply", "Add mul(a, b) helper", plan=plan)
            r = tm.claim("worker", 5)
            tm.advance(r, 5, finished=True, result=simulate_role("research", None))
            coding = tm.claim("worker", 5)

            store = root / "calc-store.git"
            candidate = build_candidate(
                repo, store, base, {"src/calc.py"},
                [SourceFile("src/calc.py", "100644", b"def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n")],
            )
            adapter = AsyncMock()
            adapter.engine_id = "codex"
            evidence = dict(
                command="python3 -B -m unittest -v",
                baseline_log={"encoding": "base64", "data": ""},
                candidate_log={"encoding": "base64", "data": ""},
                baseline_exit=0,
                candidate_exit=0,
                require_failing_baseline=False,
            )

            async def fake_generate(**kwargs):
                copytree(store, kwargs["store"])
                return CsvCandidate(candidate, {"input_tokens": 22}, b"", b"")

            with patch("core.worker_runtime.generate_repo_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_repo_evidence", return_value=evidence):
                asyncio.run(finish_repo_coding(
                    tm, coding, asyncio.Event(), 5, (adapter, "fixture", "fixture", {}),
                ))

            review = tm.claim("worker", 5)
            aid = tm.finish_git_review(
                review, {"candidate_id": coding.id, "verdict": "pass", "checks": passing_checks(task), "reason": "Feature candidate verified"},
                ttl=3600, review_executor="claude_code",
            )
            tm.decide_approval(task["id"], aid, "approve", "LGTM")
            self.assertTrue(tm.deliver_next())
            self.assertTrue(tm.deliver_next())
            self.assertEqual(tm.get_task(task["id"])["status"], "SUCCEEDED")
            self.assertEqual(read_delivery_ref(repo, f"refs/heads/pa/{task['id']}"), candidate)
            summary = tm.summary(task["id"])
            self.assertEqual(summary["plan"], plan)
            delivery, = summary["deliveries"]
            self.assertEqual((delivery["id"], delivery["receipt"]), (aid, candidate))
            self.assertEqual(delivery["evidence"]["review_executor"], "claude_code")
