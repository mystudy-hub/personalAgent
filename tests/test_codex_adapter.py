import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

from core.cli_adapter import CLIAdapter
from core.codex_adapter import CodexAdapter
from core.git_snapshot import SourceFile


class CodexAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_codex_adapter_satisfies_cli_adapter_protocol(self):
        adapter = CodexAdapter("fixture", "fixture")
        self.assertIsInstance(adapter, CLIAdapter)
        caps = adapter.capabilities()
        self.assertEqual((caps.engine_id, caps.protocol), ("codex", "json_stream"))
        self.assertTrue(caps.usage_reporting)
        self.assertTrue(caps.builtin_subprocess_network_isolation)

    def test_extract_usage_only_counts_reported_completion_counters(self):
        events = (
            b'{"type":"turn.started","usage":{"input_tokens":99}}\n'
            b'{"type":"turn.completed","usage":{"input_tokens":9,"output_tokens":2}}\n'
            b'{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":true}}\n'
        )
        self.assertEqual(CodexAdapter.extract_usage(events), {"input_tokens": 12, "output_tokens": 2})

    async def test_frame_and_cancel_wait_for_worker_exit(self):
        adapter = CodexAdapter("fixture", "fixture")
        files = [SourceFile(name, "100644", b"\x00\xff\r\n")
                 for name in ("csv_import.py", "records.csv", "test_csv_import.py")]
        adapter.command = (sys.executable, "-c", """
import json, sys
stream = sys.stdin.buffer
size = int.from_bytes(stream.read(8), 'big')
files = json.loads(stream.read(size))
print(json.dumps({'source': files['csv_import.py']['data'], 'events': ''}))
""")
        result = await adapter.execute_attempt(files)
        self.assertEqual(result.source, files[0])
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            stopped = Path(directory) / "stopped"
            adapter.command = (sys.executable, "-c", """
from pathlib import Path
import sys
Path(sys.argv[1]).touch()
sys.stdin.buffer.read()
Path(sys.argv[2]).touch()
sys.exit(125)
""", str(ready), str(stopped))
            task = asyncio.create_task(adapter.execute_attempt(files))
            try:
                async with asyncio.timeout(5):
                    while not ready.exists():
                        await asyncio.sleep(0.02)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(stopped.exists())
