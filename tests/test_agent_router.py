import asyncio
import json
from pathlib import Path
from shutil import copytree
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from tests.review_fixtures import passing_checks
from core.agent_router import AgentRouter, RoutePolicy
from core.claude_adapter import ReviewOutput
from core.codex_adapter import CleanupUnconfirmed
from core.csv_coding import CsvCandidate
from core.git_candidate import build_candidate
from core.git_snapshot import SourceFile
from core.orchestrator import PlanParameters, build_plan
from core.task_manager import TaskManager
from core.worker_protocol import simulate_role
from core.worker_runtime import finish_csv_coding, review_git_candidate


def _make_adapter(engine_id: str, *, probe_error=None, review_text: str | None = None):
    adapter = AsyncMock()
    adapter.engine_id = engine_id
    if probe_error is not None:
        adapter.probe.side_effect = probe_error
    if review_text is not None:
        adapter.review_candidate.return_value = ReviewOutput(text=review_text, events=b"", usage={"input_tokens": 9})
    else:
        del adapter.review_candidate
    return adapter


class AgentRouterTests(unittest.TestCase):
    def test_route_prefers_available_engines_without_relaxing_policy(self):
        now = [100.0]
        codex = _make_adapter("codex")
        claude = _make_adapter("claude_code", review_text="review")
        router = AgentRouter([codex, claude], clock=lambda: now[0],
                             policy=RoutePolicy(project_coding_overrides={"restricted": ("codex",)}))
        router.report("coding", "codex", available=False)
        self.assertEqual(router.coding_candidates("open", preferred_engine="codex"), [claude, codex])
        self.assertEqual(router.coding_candidates("restricted"), [codex])
        self.assertIsNone(router.select_reviewer("open", coding_executor="claude_code"))
        now[0] += 31
        self.assertEqual(router.coding_candidates("open"), [codex, claude])

    def _init_repo(self, root: Path):
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        (repo / "csv_import.py").write_bytes(b"# baseline\n")
        subprocess.run(["git", "-C", str(repo), "add", "csv_import.py"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", "baseline"],
            check=True, capture_output=True,
        )
        base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        store = root / "fixture-store.git"
        candidate = build_candidate(repo, store, base, {"csv_import.py"},
                                    [SourceFile("csv_import.py", "100644", b"# fixed\n")])
        return repo, base, store, candidate

    def test_coding_fallback_on_failure_and_budget_and_cross_engine_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo, base, store, candidate = self._init_repo(root)
            manager = TaskManager(root / "router.sqlite")
            manager.migrate()
            project = manager.register_project("fixture", repo)
            params = PlanParameters(project_id=project["id"], template="csv_blank_line",
                                    source_file="csv_import.py", test="unittest")
            evidence = dict(baseline_log="fail", candidate_log="ok", baseline_exit=1, candidate_exit=0)

            # Failure after reserving the primary request still allows an eligible fallback.
            primary = _make_adapter("codex")
            backup = _make_adapter("claude_code", review_text='{"candidate_id":"x","verdict":"pass","reason":"ok"}')
            router = AgentRouter([primary, backup], policy=RoutePolicy(
                coding_order=("codex", "claude_code"),
                review_order=("claude_code", "codex"),
            ))
            task, _ = manager.submit(project["id"], "fallback-1", "CSV", "Repair",
                                     plan=build_plan(project["id"], params))
            r = manager.claim("worker", 5)
            manager.advance(r, 5, finished=True, result=simulate_role("research", None))
            coding = manager.claim("worker", 5)

            async def fake_generate(adapter, _repo, target_store, _base):
                if adapter is primary:
                    raise RuntimeError("codex down")
                copytree(store, target_store)
                return CsvCandidate(candidate, {"input_tokens": 11}, b"", b"")

            with patch("core.worker_runtime.generate_csv_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_csv_evidence", return_value=evidence):
                asyncio.run(finish_csv_coding(
                    manager, coding, asyncio.Event(), 5,
                    (router, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
            review = manager.claim("worker", 5)
            coding_artifact = manager.role_input(review)
            self.assertEqual(coding_artifact["payload"]["executor"], "claude_code")
            # Cross-engine review: claude_code coded, so router must NOT pick claude_code for review!
            self.assertIsNone(router.select_reviewer(project["id"], coding_executor="claude_code"))
            manager.control(task["id"], "cancel")
            manager.advance(review, 5, release=True)

            # 2. Codex codes -> Claude Code performs heterogeneous cross-engine review!
            codex_ok = _make_adapter("codex")
            task2, _ = manager.submit(project["id"], "cross-review", "CSV", "Repair",
                                      plan=build_plan(project["id"], params))
            r = manager.claim("worker", 5)
            manager.advance(r, 5, finished=True, result=simulate_role("research", None))
            coding2 = manager.claim("worker", 5)
            claude_reviewer = _make_adapter("claude_code", review_text=json.dumps({
                "candidate_id": coding2.id, "verdict": "pass", "checks": passing_checks(task2), "reason": "Heterogeneous Claude review passed",
            }))
            router2 = AgentRouter([codex_ok, claude_reviewer], policy=RoutePolicy(
                coding_order=("codex", "claude_code"),
                review_order=("claude_code", "codex"),
            ))
            with patch("core.worker_runtime.generate_csv_candidate", side_effect=fake_generate), \
                 patch("core.worker_runtime.collect_csv_evidence", return_value=evidence):
                asyncio.run(finish_csv_coding(
                    manager, coding2, asyncio.Event(), 5,
                    (router2, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
            review2 = manager.claim("worker", 5)
            asyncio.run(review_git_candidate(
                manager, review2, manager.role_input(review2), asyncio.Event(), 5,
                None, {}, 6, router=router2,
            ))
            approval = manager.approval(task2["id"])
            self.assertEqual(approval["executor"], "codex")
            self.assertEqual(approval["evidence"]["coding_executor"], "codex")
            self.assertEqual(approval["evidence"]["review_executor"], "claude_code")
            claude_reviewer.review_candidate.assert_awaited_once()

            # 3. CleanupUnconfirmed MUST NEVER fallback to backup engine; it must block safely.
            task3, _ = manager.submit(project["id"], "no-fallback-on-cleanup", "CSV", "Repair",
                                      plan=build_plan(project["id"], params))
            r = manager.claim("worker", 5)
            manager.advance(r, 5, finished=True, result=simulate_role("research", None))
            coding3 = manager.claim("worker", 5)
            backup_unused = _make_adapter("claude_code")
            router3 = AgentRouter([codex_ok, backup_unused])
            with patch("core.worker_runtime.generate_csv_candidate", side_effect=CleanupUnconfirmed("stuck")):
                asyncio.run(finish_csv_coding(
                    manager, coding3, asyncio.Event(), 5,
                    (router3, "fixture", "fixture", {project["id"]: ["refs/heads/main", base]}),
                ))
            self.assertEqual(manager.get_task(task3["id"])["status"], "BLOCKED")
            backup_unused.probe.assert_not_called()
