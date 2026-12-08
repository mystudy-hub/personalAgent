"""Validate a provisioned external CLI with synthetic Review evidence only."""

import argparse
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.external_review_adapter import ExternalReviewAdapter


async def verify(args):
    adapter = ExternalReviewAdapter(
        args.engine, args.distro, args.user,
        expected_version=args.version,
        readonly_tools=args.readonly_tools,
    )
    print(json.dumps(await adapter.probe()), flush=True)
    output = await adapter.verify_synthetic_review()
    print(json.dumps({
        "engine": args.engine,
        "readonly_tools": args.readonly_tools,
        "verdict": "pass",
        "usage": output.usage,
    }), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("agy", "pi"))
    parser.add_argument("--distro", default="pa-worker")
    parser.add_argument("--user", default="paworker")
    parser.add_argument("--version", required=True)
    parser.add_argument("--readonly-tools", action="store_true",
                        help="Verify opt-in read-only tool review mode (supported for pi)")
    asyncio.run(verify(parser.parse_args()))


if __name__ == "__main__":
    main()
