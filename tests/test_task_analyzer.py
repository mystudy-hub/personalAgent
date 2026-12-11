"""Tests for intelligent pre-dispatch task analysis (POST /plans/analyze) and Codex reconnect resilience."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core.api import create_app
from core.task_analyzer import analyze_task_request
from core.windows_cli_adapter import audit_codex_events, audit_codex_trusted_events


def _init_git_repo(path: Path, files: dict[str, bytes]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        full = path / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(content)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


class TaskAnalyzerUnitTests(unittest.TestCase):
    def setUp(self):
        self.exec_options = [
            {
                "id": "win-codex", "runtime": "windows", "cli_family": "codex",
                "display_name": "Windows · Codex", "roles": ["coding", "review"],
                "available": True, "status": "ready",
                "coding_cooling_down": False, "review_cooling_down": False,
            },
            {
                "id": "win-claude-code", "runtime": "windows", "cli_family": "claude_code",
                "display_name": "Windows · Claude Code", "roles": ["coding", "review"],
                "available": True, "status": "ready",
                "coding_cooling_down": False, "review_cooling_down": False,
            },
            {
                "id": "win-agy", "runtime": "windows", "cli_family": "agy",
                "display_name": "Windows · Agy", "roles": ["coding", "review"],
                "available": True, "status": "ready",
                "coding_cooling_down": False, "review_cooling_down": False,
            },
        ]

    def test_bugfix_matches_file_and_pairs_cross_engine_windows_clis(self):
        result = analyze_task_request(
            project_id="p1",
            project_name="csv-demo",
            goal="修复 csv_import.py 中空行导致多出空记录的 bug，确保基线测试先失败再通过",
            structure={
                "branch": "refs/heads/main",
                "commit": "abc123",
                "file_count": 3,
                "directories": [],
                "files": ["csv_import.py", "records.csv", "test_csv_import.py"],
            },
            execution_options=self.exec_options,
            coding_engines=["win-codex", "win-claude-code", "win-agy"],
            review_engines=["win-codex", "win-claude-code", "win-agy"],
            regression_runtimes=["windows"],
            windows_trusted_direct=True,
        )
        self.assertEqual(result["task_kind"], "bugfix")
        self.assertEqual(result["preset"], "standard")
        self.assertEqual(result["target_files"], ["csv_import.py"])
        self.assertTrue(result["require_failing_baseline"])
        self.assertEqual(result["recommended_coding_engine"], "win-codex")
        self.assertEqual(result["recommended_review_engine"], "win-claude-code")
        self.assertEqual(result["config_suggestions"]["regression_runtime"], "windows")
        self.assertEqual([s["role"] for s in result["steps"]], ["Coding", "Review", "Approval"])

    def test_readonly_goal_recommends_research_only(self):
        result = analyze_task_request(
            project_id="p1",
            project_name="demo",
            goal="请分析 core/ 目录的调度架构并给出优化建议，不要修改代码",
            structure={
                "branch": "refs/heads/main",
                "commit": "abc123",
                "file_count": 10,
                "directories": ["core/", "frontend/"],
                "files": ["core/api.py", "core/task_manager.py", "frontend/src/App.tsx"],
            },
            execution_options=self.exec_options,
            coding_engines=["win-codex"],
            review_engines=["win-claude-code"],
            regression_runtimes=["windows"],
            windows_trusted_direct=True,
        )
        self.assertEqual(result["task_kind"], "research")
        self.assertEqual(result["preset"], "research_only")
        self.assertEqual(result["target_files"], ["core/"])
        self.assertEqual([s["role"] for s in result["steps"]], ["Research"])

    def test_parallel_goal_splits_disjoint_directories(self):
        result = analyze_task_request(
            project_id="p1",
            project_name="demo",
            goal="并行同时修改前端页面与后端接口，优化任务编排流程",
            structure={
                "branch": "refs/heads/main",
                "commit": "abc123",
                "file_count": 12,
                "directories": ["core/", "frontend/", "frontend/src/"],
                "files": ["core/api.py", "frontend/src/App.tsx"],
            },
            execution_options=self.exec_options,
            coding_engines=["win-codex", "win-agy"],
            review_engines=["win-codex", "win-agy"],
            regression_runtimes=["windows"],
            windows_trusted_direct=True,
        )
        self.assertEqual(result["task_kind"], "parallel_change")
        self.assertEqual(result["preset"], "parallel")
        self.assertEqual(result["parallel_groups"], [["frontend/src/"], ["core/"]])
        self.assertEqual([s["id"] for s in result["steps"]], [
            "coding_part_1", "coding_part_2", "coding_merge", "review_diff", "human_approval",
        ])

    def test_model_overlay_filters_hallucinated_paths_and_falls_back_on_invalid_json(self):
        structure = {
            "branch": "refs/heads/main",
            "commit": "abc123",
            "file_count": 4,
            "directories": ["core/"],
            "files": ["core/api.py", "core/task_manager.py"],
        }
        good_json = json.dumps({
            "title": "增强任务分析接口",
            "task_kind": "feature",
            "preset": "research_standard",
            "target_files": ["core/api.py", "nonexistent/fake.py"],
            "require_failing_baseline": False,
            "summary": "建议先调研接口结构再实现新端点。",
            "reasons": ["定位到 core/api.py", "先调研可避免接口破坏性变更"],
        }, ensure_ascii=False)
        ok = analyze_task_request(
            project_id="p1",
            project_name="demo",
            goal="新增任务分析接口",
            structure=structure,
            execution_options=self.exec_options,
            coding_engines=["win-codex"],
            review_engines=["win-agy"],
            model_answer=good_json,
        )
        self.assertEqual(ok["analysis_source"], "model")
        self.assertEqual(ok["suggested_title"], "增强任务分析接口")
        self.assertEqual(ok["preset"], "research_standard")
        self.assertEqual(ok["target_files"], ["core/api.py"])

        bad = analyze_task_request(
            project_id="p1",
            project_name="demo",
            goal="新增任务分析接口",
            structure=structure,
            execution_options=self.exec_options,
            coding_engines=["win-codex"],
            review_engines=["win-agy"],
            model_answer="{not-json",
        )
        self.assertEqual(bad["analysis_source"], "heuristic")
        self.assertIsNotNone(bad["model_fallback_reason"])

    def test_codex_event_audits_allow_transient_reconnect_before_completion(self):
        reconnect_ok = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
        ]).encode("utf-8")
        self.assertEqual(audit_codex_events(reconnect_ok), {"input_tokens": 100, "output_tokens": 20})
        self.assertEqual(audit_codex_trusted_events(reconnect_ok), {"input_tokens": 100, "output_tokens": 20})

        fatal_err = "\n".join([
            json.dumps({"type": "error", "message": "Fatal authentication failure"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
        ]).encode("utf-8")
        with self.assertRaises(ValueError):
            audit_codex_events(fatal_err)
        with self.assertRaises(ValueError):
            audit_codex_trusted_events(fatal_err)


class TaskAnalyzerEndpointTests(unittest.TestCase):
    def test_analyze_endpoint_works_before_project_config(self):
        with TemporaryDirectory(prefix="pa-analyze-api-") as temp:
            root = Path(temp)
            repo = root / "repo"
            _init_git_repo(repo, {
                "csv_import.py": b"def import_csv():\n    return []\n",
                "test_csv_import.py": b"import unittest\n",
            })
            db_path = root / "pa.sqlite3"
            env = {
                "PA_DB_PATH": str(db_path),
                "PA_SESSION_TOKEN": "",
                "PA_WIN_TRUSTED_DIRECT": "0",
            }
            with patch.dict(os.environ, env, clear=False):
                app = create_app()
                with TestClient(app, base_url="http://127.0.0.1:8000") as client:
                    proj = client.post("/projects", json={"name": "csv-sample", "path": str(repo)})
                    self.assertEqual(proj.status_code, 200, proj.text)
                    pid = proj.json()["id"]

                    resp = client.post("/plans/analyze", json={
                        "project_id": pid,
                        "goal": "修复 csv_import.py 空行解析问题",
                        "use_model": False,
                    })
                    self.assertEqual(resp.status_code, 200, resp.text)
                    data = resp.json()
                    self.assertEqual(data["analysis_source"], "heuristic")
                    self.assertEqual(data["task_kind"], "bugfix")
                    self.assertEqual(data["preset"], "standard")
                    self.assertEqual(data["target_files"], ["csv_import.py"])
                    self.assertTrue(data["config_suggestions"]["needs_config"])
                    self.assertEqual(data["config_suggestions"]["base_ref"], "refs/heads/main")


if __name__ == "__main__":
    unittest.main()
