import json
import sys
import unittest

from core.claude_adapter import ClaudeCodeAdapter
from core.cli_adapter import CLIAdapter
from core.git_snapshot import SourceFile


class ClaudeAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_claude_adapter_satisfies_cli_adapter_protocol_and_usage(self):
        adapter = ClaudeCodeAdapter("fixture", "fixture")
        self.assertIsInstance(adapter, CLIAdapter)
        caps = adapter.capabilities()
        self.assertEqual((caps.engine_id, caps.protocol), ("claude_code", "stream_json"))
        self.assertTrue(caps.readonly_supported)
        self.assertFalse(caps.builtin_subprocess_network_isolation)

        events = (
            b'{"type":"assistant","message":{"content":[]}}\n'
            b'{"type":"result","is_error":false,"result":"ok","usage":'
            b'{"input_tokens":100,"cache_read_input_tokens":40,"output_tokens":25}}\n'
        )
        self.assertEqual(ClaudeCodeAdapter.extract_usage(events),
                         {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 25})

    async def test_claude_coding_and_review_framed_protocols(self):
        adapter = ClaudeCodeAdapter("fixture", "fixture")
        files = [SourceFile(name, "100644", b"data\n")
                 for name in ("csv_import.py", "records.csv", "test_csv_import.py")]
        adapter.command = (sys.executable, "-c", """
import base64, json, sys
stream = sys.stdin.buffer
size = int.from_bytes(stream.read(8), 'big')
payload = json.loads(stream.read(size))
if '--review' in sys.argv:
    ev = json.dumps({'type': 'result', 'is_error': False, 'result': 'ok',
                     'usage': {'input_tokens': 12, 'output_tokens': 6}}).encode()
    verdict = json.dumps({'candidate_id': payload['candidate_id'], 'verdict': 'pass', 'reason': 'checked'})
    print(json.dumps({'text': verdict, 'events': base64.b64encode(ev).decode()}))
else:
    print(json.dumps({'source': payload['csv_import.py']['data'], 'events': ''}))
""")
        coding_out = await adapter.execute_attempt(files)
        self.assertEqual(coding_out.source, files[0])

        review_out = await adapter.review_candidate({"candidate_id": "att-9", "diff": "+x"})
        self.assertEqual(json.loads(review_out.text)["verdict"], "pass")
        self.assertEqual(review_out.usage, {"input_tokens": 12, "output_tokens": 6})
