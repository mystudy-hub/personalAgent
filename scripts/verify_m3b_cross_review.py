"""Verify M3b dual-engine probe (Codex + Claude Code) and isolated cross-engine review in pa-worker."""

import argparse
import asyncio
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.claude_adapter import ClaudeCodeAdapter
from core.codex_adapter import CodexAdapter
from core.worker_protocol import ReviewResult


async def verify(distro: str, user: str):
    codex = CodexAdapter(distro, user)
    claude = ClaudeCodeAdapter(distro, user)
    codex_report = await codex.probe()
    print("PASS codex probe:", json.dumps(codex_report), flush=True)
    claude_report = await claude.probe()
    print("PASS claude_code probe:", json.dumps(claude_report), flush=True)

    evidence = {
        "candidate_id": "m3b-synthetic-cand-1",
        "command": "python -B -m unittest -v",
        "baseline_exit": 1,
        "candidate_exit": 0,
        "diff": (
            "--- a/csv_import.py\n"
            "+++ b/csv_import.py\n"
            "@@ -8,2 +8,4 @@\n"
            "         for row in csv.reader(handle):\n"
            "+            if not row:\n"
            "+                continue\n"
        ),
    }
    review = await claude.review_candidate(evidence)
    cleaned = review.text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    parsed = ReviewResult.model_validate_json(cleaned)
    if parsed.candidate_id != evidence["candidate_id"] or parsed.verdict != "pass":
        raise RuntimeError("Claude review did not pass the expected synthetic candidate")
    print("PASS claude_code isolated tool-free review:", parsed.model_dump(), "usage:", review.usage, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", default="pa-worker")
    parser.add_argument("--user", default="paworker")
    args = parser.parse_args()
    asyncio.run(verify(args.distro, args.user))


if __name__ == "__main__":
    main()
