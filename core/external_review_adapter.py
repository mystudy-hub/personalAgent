"""Host client for agy and Pi Review (evidence-only by default, opt-in read-only-tool Review for Pi)."""

import base64
import json

from core.claude_adapter import ReviewOutput
from core.git_snapshot import SourceFile
from core.worker_protocol import ReviewResult
from core.wsl_framed_adapter import WslFramedAdapter

PI_READONLY_TOOL_NAMES = ("read", "grep", "find", "ls")


class ExternalReviewAdapter(WslFramedAdapter):
    worker_protocol = "pa-extern-review-v1"

    def __init__(self, engine: str, distro: str, user: str, *, expected_version: str | None = None,
                 readonly_tools: bool = False):
        if engine not in {"agy", "pi"}:
            raise ValueError("invalid external Review CLI")
        if readonly_tools and engine != "pi":
            raise ValueError(f"{engine} does not support read-only tool review")
        self.engine_id = engine
        self.readonly_tools = bool(readonly_tools)
        super().__init__(distro, user, expected_version=expected_version)

    async def review_candidate(self, evidence: dict, *,
                               readonly_files: list[SourceFile] | None = None) -> ReviewOutput:
        use_readonly = self.readonly_tools
        payload = dict(evidence)
        if use_readonly and readonly_files:
            payload["readonly_files"] = {
                item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode("ascii")}
                for item in readonly_files
            }
        frame = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        extra_args = ("--review", "--readonly-tools") if use_readonly else ("--review",)
        report, _ = await self._run_framed(extra_args, frame, timeout=120.0 if use_readonly else 90.0)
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
        readonly_files = (
            [SourceFile("calc.py", "100644", b"def add(a, b):\n    return a + b\n")]
            if self.readonly_tools
            else None
        )
        output = await self.review_candidate(evidence, readonly_files=readonly_files)
        answer = output.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        result = ReviewResult.model_validate_json(answer)
        if result.candidate_id != evidence["candidate_id"] or result.verdict != "pass":
            raise ValueError(f"{self.engine_id} did not pass the shared synthetic review")
        return output
