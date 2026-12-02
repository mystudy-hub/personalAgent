"""Exercise a Windows reviewer against a loopback-only synthetic model endpoint."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.windows_job import supervise_windows
from core.wsl_external_review import agy_result, json_records, pi_result, review_command


CANDIDATE = {"candidate_id": "pa-native-synthetic", "verdict": "pass", "reason": "Synthetic transport check"}
MODEL = {"agy": "gemini-3.8-flash-low", "pi": "pa-mock", "claude_code": "claude-sonnet-4-5-20250929"}


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 20)))
        if self.path.split("?", 1)[0].endswith("/count_tokens"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"input_tokens":20}')
            return
        self.server.requests.append(bool(request.get("tools")))
        result = json.dumps(getattr(self.server, "candidate", CANDIDATE))
        if hasattr(self.server, "candidate"):
            self.server.received_candidate = self.server.candidate["candidate_id"] in json.dumps(request)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if "chat/completions" in self.path:
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": result}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            for chunk in chunks:
                self.send_event({"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "pa-mock", **chunk})
            self.wfile.write(b"data: [DONE]\n\n")
        elif "streamGenerateContent" in self.path:
            self.send_event({"candidates": [{"content": {"role": "model", "parts": [{"text": result}]},
                                             "finishReason": "STOP", "index": 0}]})
        else:
            for event, fields in (
                ("message_start", {"message": {"id": "msg_fixture", "role": "assistant", "type": "message",
                                               "model": MODEL["claude_code"], "content": [],
                                               "usage": {"input_tokens": 20, "output_tokens": 0}}}),
                ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": result}}),
                ("content_block_stop", {"index": 0}),
                ("message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 10}}),
                ("message_stop", {}),
            ):
                self.send_event({"type": event, **fields}, name=event)

    def send_event(self, event, *, name=None):
        prefix = f"event: {name}\n" if name else ""
        self.wfile.write((prefix + "data: " + json.dumps(event) + "\n\n").encode("utf-8"))


def claude_result(raw):
    final = None
    for event in json_records(raw):
        if event.get("type") == "system" and event.get("subtype") == "init":
            if event.get("tools") or event.get("mcp_servers"):
                raise ValueError("Claude review started with tools or MCP servers")
        if event.get("type") == "assistant" and any(
            item.get("type") == "tool_use" for item in event.get("message", {}).get("content", [])
        ):
            raise ValueError("Claude review attempted a tool call")
        if event.get("type") == "result":
            final = event
    if not final or final.get("is_error") or not isinstance(final.get("result"), str):
        raise ValueError("Claude review did not complete")
    return final["result"]


def invoke(args, root, base, evidence=None):
    home, work = root / "home", root / "work"
    home.mkdir()
    work.mkdir()
    prompt = ("Review the synthetic candidate using this evidence. Return one verdict.\n" + json.dumps(evidence)
              if evidence is not None else "Protocol check. Return the synthetic verdict for candidate pa-native-synthetic.")
    env = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP", "SystemDrive")
           if name in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home))
    if args.engine == "claude_code":
        flags = ["-p", "--bare", "--output-format", "stream-json", "--verbose", "--tools", "",
                 "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--model", MODEL[args.engine]]
        env.update(CLAUDE_CONFIG_DIR=str(home / ".claude"), ANTHROPIC_BASE_URL=base,
                   ANTHROPIC_API_KEY="pa-synthetic-key", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   DISABLE_INSTALLATION_CHECKS="1")
        packet = prompt.encode("utf-8")
    else:
        config = {"model": MODEL[args.engine], "api_key": "pa-synthetic-key",
                  "base_url": base + ("/v1" if args.engine == "pi" else "")}
        command, settings, packet = review_command(args.engine, config, home, prompt, runtime_home=str(home))
        flags = command[1:]
        env.update({name: value for name, value in settings.items() if name != "PATH"})

    packet_file = root / "stdin"
    packet_file.write_bytes(packet)
    prefix = [str(args.exe), *([str(args.entry_script)] if args.entry_script else [])]
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        status = supervise_windows([*prefix, *flags], cwd=work, env=env, stdin_path=packet_file,
                                   timeout=40, stdout=stdout, stderr=stderr)
        stdout.seek(0)
        stderr.seek(0)
        if status:
            print(stderr.read(900).decode(errors="replace"), file=sys.stderr)
            raise RuntimeError(f"CLI exited with status {status}")
        return stdout.read(1 << 20)


def verify_pi_candidate(node, entry_script, root, evidence):
    root.mkdir()
    args = argparse.Namespace(engine="pi", exe=node, entry_script=entry_script)
    decision = {"candidate_id": evidence["candidate_id"], "verdict": "pass", "reason": "Synthetic review fixture"}
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server.requests = []
        server.candidate = decision
        server.received_candidate = False
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            raw = invoke(args, root, f"http://127.0.0.1:{server.server_port}", evidence)
        finally:
            server.shutdown()
            thread.join()
        if not server.received_candidate or not server.requests or any(server.requests):
            raise RuntimeError("Pi did not receive synthetic evidence without tools")
    text, _ = pi_result(raw)
    if json.loads(text) != decision:
        raise RuntimeError("Pi returned an unexpected synthetic verdict")
    return decision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=MODEL)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--entry-script", type=Path)
    args = parser.parse_args()
    if os.name != "nt" or not args.exe.is_absolute() or args.exe.suffix.lower() != ".exe" or not args.exe.is_file():
        parser.error("provide an absolute path to an existing Windows executable")
    if args.entry_script and (not args.entry_script.is_absolute() or not args.entry_script.is_file()):
        parser.error("provide an absolute path to the installed CLI script")
    with TemporaryDirectory(ignore_cleanup_errors=True) as temp, ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        server.requests = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            raw = invoke(args, Path(temp), f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join()
    if not server.requests:
        raise SystemExit(f"{args.engine}: no model request reached the fixture")
    if any(server.requests):
        raise SystemExit(f"{args.engine}: model request declared tools")
    text = (claude_result(raw) if args.engine == "claude_code" else
            (agy_result if args.engine == "agy" else pi_result)(raw)[0])
    if json.loads(text) != CANDIDATE:
        raise SystemExit(f"{args.engine}: unexpected synthetic result")
    print(f"PASS {args.engine}: native Windows, loopback model, tool-free review")


if __name__ == "__main__":
    main()
