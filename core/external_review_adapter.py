"""Host client for agy and Pi evidence-only Review."""

import json

from core.claude_adapter import ReviewOutput
from core.worker_protocol import ReviewResult
from core.wsl_framed_adapter import WslFramedAdapter


class ExternalReviewAdapter(WslFramedAdapter):
    worker_protocol = "pa-extern-review-v1"

    def __init__(self, engine: str, distro: str, user: str, *, expected_version: str | None = None):
        if engine not in {"agy", "pi"}:
            raise ValueError("invalid external Review CLI")
        self.engine_id = engine
        super().__init__(distro, user, expected_version=expected_version)

    async def review_candidate(self, evidence: dict) -> ReviewOutput:
        frame = json.dumps(evidence, ensure_ascii=False).encode("utf-8")
        report, _ = await self._run_framed(("--review",), frame, timeout=90.0)
        if (not isinstance(report, dict) or not isinstance(report.get("text"), str)
                or not isinstance(report.get("usage"), dict)):
            raise ValueError(f"Invalid {self.engine_id} Worker review report")
        return ReviewOutput(text=report["text"], events=b"", usage=report["usage"])

    async def verify_synthetic_review(self) -> ReviewOutput:
        evidence = {
            "candidate_id": "external-review-synthetic",
            "command": "python -B -m unittest -v",
            "baseline_exit": 1,
            "candidate_exit": 0,
            "diff": "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n",
        }
        output = await self.review_candidate(evidence)
        answer = output.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        result = ReviewResult.model_validate_json(answer)
        if result.candidate_id != evidence["candidate_id"] or result.verdict != "pass":
            raise ValueError(f"{self.engine_id} did not pass the shared synthetic review")
        return output
