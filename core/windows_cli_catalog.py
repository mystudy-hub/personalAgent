"""Read model catalogs from installed Windows CLIs without starting a task."""

from contextlib import suppress
import json
import logging
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Lock, Thread
import time

from core.codex_adapter import CleanupUnconfirmed
from core.windows_job import gated_windows_popen, supervise_windows

logger = logging.getLogger(__name__)

_CATALOG_LOCKS: dict[str, Lock] = {
    "codex": Lock(),
    "claude_code": Lock(),
    "agy": Lock(),
}


def _codex_models(exe, cwd, env):
    queue = Queue()
    thread = None
    deadline = time.monotonic() + 12
    try:
        with gated_windows_popen([exe, "app-server"], cwd=cwd, env=env) as child:
            def read_replies():
                while line := child.stdout.readline(1 << 20):
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(reply, dict) and reply.get("id") in (0, 1):
                        queue.put(reply)
                queue.put(None)

            def send(payload):
                child.stdin.write(json.dumps(payload) + "\n")
                child.stdin.flush()

            def response(request_id):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Codex model catalog request timed out")
                reply = queue.get(timeout=remaining)
                if reply is None or reply.get("id") != request_id or "error" in reply:
                    raise ValueError("invalid Codex catalog response")
                return reply["result"]

            thread = Thread(target=read_replies, daemon=True)
            thread.start()
            try:
                send({"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "pa", "version": "1.0"}}})
                response(0)
                send({"method": "initialized"})
                send({"id": 1, "method": "model/list", "params": {"includeHidden": False}})
                return [item["model"] for item in response(1)["data"] if isinstance(item, dict) and "model" in item]
            finally:
                if child.stdin is not None:
                    with suppress(OSError, ValueError):
                        child.stdin.close()
    finally:
        if thread is not None:
            thread.join(2)


def windows_cli_catalog(engine):
    if os.name != "nt":
        return {"status": "unsupported", "models": []}
    lock = _CATALOG_LOCKS.get(engine)
    if lock is None:
        return {"status": "failed", "models": []}
    if not lock.acquire(blocking=False):
        return {"status": "busy", "models": []}
    try:
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                                                "TEMP", "TMP", "PROGRAMDATA", "HOME", "HOMEDRIVE", "HOMEPATH",
                                                "ComSpec", "SystemDrive", "OS", "USERNAME", "PATHEXT",
                                                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") if key in os.environ}
        if engine == "claude_code":
            return {"status": "provider_required" if shutil.which("claude.cmd") or shutil.which("claude.exe") else "unavailable",
                    "models": []}
        if engine == "codex":
            appdata = Path(env.get("APPDATA", ""))
            candidates = (
                appdata / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe",
                appdata / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-arm64/vendor/aarch64-pc-windows-msvc/bin/codex.exe",
            )
            exe = next((str(p) for p in candidates if p.is_absolute() and p.is_file()), None) or shutil.which("codex.exe")
        else:
            exe = shutil.which("agy.exe")
        if not exe:
            return {"status": "unavailable", "models": []}
        try:
            with TemporaryDirectory(prefix="pa-cli-catalog-") as cwd:
                if engine == "codex":
                    values = _codex_models(exe, cwd, env)
                else:
                    with TemporaryFile() as stdout, TemporaryFile() as stderr:
                        if supervise_windows([exe, "models"], cwd=cwd, env=env, stdout=stdout, stderr=stderr, timeout=12):
                            return {"status": "failed", "models": []}
                        stdout.seek(0)
                        output = stdout.read(1 << 20).decode("utf-8", errors="replace")
                    values = [line.split("\t", 1)[0] for line in output.splitlines() if "\t" in line]
            models = list(dict.fromkeys(value for value in values if isinstance(value, str) and 0 < len(value) <= 200
                                        and value.isprintable() and not any(ch.isspace() for ch in value)))[:200]
            return {"status": "ready" if models else "empty", "models": models}
        except CleanupUnconfirmed:
            logger.error("Windows CLI catalog cleanup unconfirmed for %s", engine)
            return {"status": "failed", "models": []}
        except (OSError, subprocess.SubprocessError, Empty, KeyError, TypeError, ValueError, TimeoutError):
            return {"status": "failed", "models": []}
    finally:
        lock.release()
