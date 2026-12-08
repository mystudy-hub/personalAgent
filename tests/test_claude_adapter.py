import base64
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from core.claude_adapter import ClaudeCodeAdapter
from core.cli_adapter import CLIAdapter
from core.git_snapshot import SourceFile
from core.wsl_claude_worker import (
    CLAUDE_READONLY_TOOLS,
    _base_bwrap,
    audit_review_events,
    build_review_command,
    materialize_readonly_files,
)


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

    async def test_claude_readonly_tool_review_protocol_sandbox_and_audit(self):
        # 1. bwrap read-only mount and CLI allowlist flags
        bwrap = _base_bwrap(Path("/tmp/h"), Path("/tmp/w"), readonly_work=True)
        work_idx = bwrap.index("/work")
        self.assertEqual(bwrap[work_idx - 2], "--ro-bind")

        cmd = build_review_command(Path("/tmp/h"), Path("/tmp/w"), "check", [], readonly_tools=True)
        self.assertIn("--ro-bind", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Glob,Grep,Read")
        self.assertIn("--disallowedTools", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "8")

        # 2. Safe read-only snapshot materializer rejects traversal and .git
        with TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            written = materialize_readonly_files(work, {
                "src/app.py": {"mode": "100644", "data": base64.b64encode(b"x = 1\n").decode()},
            })
            self.assertEqual(written, ["src/app.py"])
            self.assertEqual((work / "src/app.py").read_bytes(), b"x = 1\n")
            with self.assertRaises(ValueError):
                materialize_readonly_files(work, {"../escape.py": {"mode": "100644", "data": ""}})
            with self.assertRaises(ValueError):
                materialize_readonly_files(work, {".git/config": {"mode": "100644", "data": ""}})

        # 3. Event stream audit: evidence-only vs read-only tools
        def lines(*events):
            return b"\n".join(json.dumps(ev).encode() for ev in events)

        read_call = {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "src/app.py"}}]},
        }
        bash_call = {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "id"}}]},
        }
        final_res = {"type": "result", "is_error": False, "result": '{"verdict":"pass"}'}
        init_ro = {"type": "system", "subtype": "init", "tools": ["Read", "Grep", "Glob"]}
        init_bad = {"type": "system", "subtype": "init", "tools": ["Read", "Bash"]}

        # Evidence-only rejects Read tool_use
        with self.assertRaises(ValueError):
            audit_review_events(lines(read_call, final_res), allowed_tools=frozenset())
        self.assertEqual(audit_review_events(lines(final_res), allowed_tools=frozenset()), '{"verdict":"pass"}')

        # Read-only tools allows Read/Grep/Glob and rejects Bash or bad init
        self.assertEqual(
            audit_review_events(lines(init_ro, read_call, final_res), allowed_tools=CLAUDE_READONLY_TOOLS),
            '{"verdict":"pass"}',
        )
        with self.assertRaises(ValueError):
            audit_review_events(lines(init_bad, final_res), allowed_tools=CLAUDE_READONLY_TOOLS)
        with self.assertRaises(ValueError):
            audit_review_events(lines(init_ro, bash_call, final_res), allowed_tools=CLAUDE_READONLY_TOOLS)
        with self.assertRaises(ValueError):
            audit_review_events(lines(read_call, read_call, final_res), allowed_tools=CLAUDE_READONLY_TOOLS, max_tool_calls=1)

        # 4. Adapter framed transport carries --readonly-tools and readonly_files
        adapter = ClaudeCodeAdapter("fixture", "fixture", readonly_tools=True)
        adapter.command = (sys.executable, "-c", """
import base64, json, sys
assert '--review' in sys.argv and '--readonly-tools' in sys.argv
stream = sys.stdin.buffer
size = int.from_bytes(stream.read(8), 'big')
payload = json.loads(stream.read(size))
assert 'src/app.py' in payload['readonly_files']
ev = json.dumps({'type': 'result', 'is_error': False, 'result': 'ok',
                 'usage': {'input_tokens': 20, 'output_tokens': 8}}).encode()
verdict = json.dumps({'candidate_id': payload['candidate_id'], 'verdict': 'pass', 'reason': 'read verified'})
print(json.dumps({'text': verdict, 'events': base64.b64encode(ev).decode()}))
""")
        out = await adapter.review_candidate(
            {"candidate_id": "att-10", "diff": "+x"},
            readonly_files=[SourceFile("src/app.py", "100644", b"x = 2\n")],
        )
        self.assertEqual(json.loads(out.text)["reason"], "read verified")
        self.assertEqual(out.usage, {"input_tokens": 20, "output_tokens": 8})
