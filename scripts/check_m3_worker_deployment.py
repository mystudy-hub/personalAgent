"""Run the M3 Worker preflight from the intended Windows service account."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.codex_adapter import DEFAULT_CODEX_VERSION, CodexAdapter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--expected-version",
                        default=os.environ.get("PA_WSL_CODEX_VERSION", DEFAULT_CODEX_VERSION))
    args = parser.parse_args()
    try:
        adapter = CodexAdapter(args.distro, args.user, expected_version=args.expected_version)
        report = asyncio.run(adapter.probe())
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        parser.exit(1, f"Worker preflight failed for {args.distro}/{args.user}: {error}\n")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
