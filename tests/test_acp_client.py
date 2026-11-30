import sys
import unittest

from core.acp_client import ACPError, ACPStdioClient


FAKE_ACP_SERVER = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg["id"]
    method = msg["method"]
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}}), flush=True)
    elif method == "session/prompt":
        prompt_text = msg["params"]["prompt"][0]["text"]
        if prompt_text == "fail":
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "boom"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                          "params": {"update": {"content": {"type": "text", "text": "hello "}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                          "params": {"update": {"content": {"type": "text", "text": "acp"}}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid,
                          "result": {"stopReason": "end_turn", "usage": {"input_tokens": 11, "output_tokens": 4}}}),
              flush=True)
"""


class ACPClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_acp_stdio_session_lifecycle_and_error_handling(self):
        client = ACPStdioClient((sys.executable, "-c", FAKE_ACP_SERVER), timeout_seconds=5)
        result = await client.run_prompt(cwd="/work", prompt="ok")
        self.assertEqual(result.session_id, "sess-1")
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(result.text, "hello acp")
        self.assertEqual(result.usage, {"input_tokens": 11, "output_tokens": 4})

        failing = ACPStdioClient((sys.executable, "-c", FAKE_ACP_SERVER), timeout_seconds=5)
        with self.assertRaises(ACPError):
            await failing.run_prompt(cwd="/work", prompt="fail")
