"""Build a fixed CSV candidate from a single authorized CLI attempt."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from core.cli_adapter import CLIAdapter
from core.csv_scope import CSV_INPUTS, CSV_SOURCE
from core.git_candidate import build_candidate
from core.git_snapshot import read_source_files


@dataclass(frozen=True)
class CsvCandidate:
    commit: str
    usage: dict[str, int]
    events: bytes
    stderr: bytes


async def generate_csv_candidate(adapter: CLIAdapter, repo: Path, store: Path, base: str) -> CsvCandidate:
    """The caller must authorize the attempt and keep its lease current."""
    inputs = await asyncio.to_thread(read_source_files, repo, base, CSV_INPUTS)
    output = await adapter.execute_attempt(inputs)
    usage = adapter.extract_usage(output.events)
    commit = await asyncio.to_thread(build_candidate, repo, store, base, {CSV_SOURCE}, [output.source])
    return CsvCandidate(commit, usage, output.events, output.stderr)
