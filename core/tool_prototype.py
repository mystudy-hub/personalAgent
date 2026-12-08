"""Opt-in host adapter for the synthetic-only native WSL tool prototype.

Nothing is registered in AgentRouter or production API. The deployment is never
changed: a trusted source zip is staged in a temporary Linux directory and removed.
"""

import base64
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryFile
from threading import Event
import time
import zipfile

from core.codex_adapter import CleanupUnconfirmed
from core.execution_grant import ExecutionGrant, FileChange, validate_input_files
from core.git_candidate import build_candidate_changes
from core.git_snapshot import SourceFile, read_source_files


_GATE_KEYS = {"environment_clean", "authorized_read", "agent_state_denied", "outside_denied", "proxy_denied",
              "host_loopback_denied", "egress_denied", "unix_gateway_denied", "authorized_edits"}
_MODULES = ("__init__", "execution_grant", "git_snapshot", "model_proxy", "wsl_tool_prototype",
            "wsl_claude_worker", "wsl_artifacts", "csv_scope", "wsl_supervisor")
_BOOTSTRAP = '''import os,sys,tempfile
from pathlib import Path
import runpy

def exact(n):
    b=bytearray()
    while len(b)<n:
        c=os.read(0,n-len(b))
        if not c: raise EOFError('incomplete source bundle')
        b.extend(c)
    return bytes(b)
n=int.from_bytes(exact(8),'big')
if not 0<n<=1048576: raise ValueError('source bundle too large')
with tempfile.TemporaryDirectory(prefix='pa-tool-bundle-',dir='/var/tmp') as d:
    p=Path(d)/'worker.pyz';p.write_bytes(exact(n))
    sys.path.insert(0,str(p))
    runpy.run_path(str(p),run_name='__main__')
'''


def source_bundle() -> bytes:
    core = Path(__file__).resolve().parent
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in _MODULES:
            archive.writestr(f"core/{name}.py", (core / f"{name}.py").read_bytes())
        archive.writestr("__main__.py", "import sys\nfrom core.wsl_tool_prototype import main,inference_main\n"
            "if sys.argv[1:2] == ['--inference']:\n    raise SystemExit(inference_main(sys.argv[2]))\n"
            "raise SystemExit(main())\n")
    return result.getvalue()


@dataclass(frozen=True)
class PrototypeResult:
    candidate: str
    report: dict
    changes: tuple[FileChange, ...]


class NativeToolPrototypeAdapter:
    """Explicit fixture adapter, never a production full-tool capability declaration."""

    def __init__(self, distro: str = "pa-worker", user: str = "paworker",
                 expected_version: str = "codex-cli 0.172.0"):
        if (not distro or not user or user == "root" or any(x.startswith("-") or "\0" in x
                                                          for x in (distro, user))):
            raise ValueError("Explicit non-root WSL deployment is required")
        self.distro, self.user, self.expected_version = distro, user, expected_version

    def run(self, grant: ExecutionGrant, files: list[SourceFile], *, timeout: float = 45,
            mode: str = "repair", cancel: Event | None = None) -> dict:
        if os.name != "nt":
            raise ValueError("Prototype host requires Windows + dedicated WSL")
        grant.ensure_active()
        validate_input_files(files, grant)
        if grant.write_scopes != ("*",):
            raise ValueError("This runtime cannot enforce narrow write scopes")
        if mode not in {"repair", "hang", "links"} or type(timeout) not in (int, float) or not 0 < timeout <= 120:
            raise ValueError("Invalid synthetic prototype mode/deadline")
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Prototype cancelled before launch")
        bundle = source_bundle()
        grant.ensure_active()
        remaining_seconds = grant.expires_at - time.time()
        host_deadline = time.monotonic() + remaining_seconds
        payload = {"grant": grant.to_dict(), "remaining_seconds": remaining_seconds, "files": {
            item.path: {"mode": item.mode, "data": base64.b64encode(item.data).decode("ascii")}
            for item in files}, "mode": mode, "timeout": timeout}
        frame = json.dumps(payload).encode("utf-8")
        if len(frame) > 4 << 20:
            raise ValueError("Prototype task frame exceeds transport budget")
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        env.update(PATH="", WSLENV="", WSL_UTF8="1")
        command = [str(Path(os.environ["SystemRoot"]) / "System32" / "wsl.exe"), "-d", self.distro,
                   "-u", self.user, "--cd", "/tmp", "--exec", "/usr/bin/python3.11", "-I", "-c", _BOOTSTRAP]
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                                       env=env, close_fds=True)
            interrupt = None
            try:
                process.stdin.write(len(bundle).to_bytes(8, "big") + bundle + len(frame).to_bytes(8, "big") + frame)
                process.stdin.flush()
                deadline = host_deadline
                while process.poll() is None:
                    if cancel is not None and cancel.wait(0.05):
                        interrupt = InterruptedError("Prototype execution cancelled")
                        break
                    if cancel is None:
                        time.sleep(0.05)
                    if time.monotonic() >= deadline:
                        interrupt = TimeoutError("Prototype grant expired")
                        break
            finally:
                process.stdin.close()
                if process.poll() is None:
                    try:
                        process.wait(timeout=12)
                    except subprocess.TimeoutExpired as error:
                        # Killing wsl.exe is not proof its Linux descendants stopped. Fail closed.
                        process.kill()
                        process.wait(timeout=5)
                        raise CleanupUnconfirmed("Prototype worker did not acknowledge control EOF") from error
            stdout.seek(0)
            stderr.seek(0)
            raw, diagnostic = stdout.read((13 << 20) + 1), stderr.read((2 << 20) + 1)
        if len(raw) > 13 << 20 or len(diagnostic) > 2 << 20:
            raise ValueError("Prototype output exceeds transport budget")
        if interrupt is not None:
            try:
                interrupt.prototype_report = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise CleanupUnconfirmed("Cancelled worker did not return cleanup evidence") from interrupt
            if interrupt.prototype_report.get("cleanup_confirmed") is not True:
                raise CleanupUnconfirmed("Cancelled prototype cleanup is unconfirmed") from interrupt
            raise interrupt
        if process.returncode:
            message = diagnostic.decode("utf-8", errors="replace")[-2000:]
            if "PrototypeCleanupUnconfirmed" in message:
                raise CleanupUnconfirmed(message)
            raise RuntimeError("Prototype worker failed: " + message)
        report = json.loads(raw)
        if (not isinstance(report, dict) or report.get("version") != self.expected_version
                or report.get("input_manifest") != sorted(grant.read_paths)
                or report.get("outside_tcp_positive_control") is not True):
            raise ValueError("Unexpected prototype CLI/version/input report")
        if report.get("cleanup_confirmed") is not True:
            raise CleanupUnconfirmed("Prototype namespace cleanup is not confirmed")
        if report.get("status") == "timeout":
            error = TimeoutError("Native CLI exceeded prototype deadline")
            error.prototype_report = report
            raise error
        if report.get("status") == "cancelled":
            raise InterruptedError("Prototype worker cancelled")
        return report

    def execute_fixture(self, repo: Path, store: Path, base: str, grant: ExecutionGrant,
                        *, cancel: Event | None = None) -> PrototypeResult:
        files = read_source_files(repo, base, set(grant.read_paths))
        report = self.run(grant, files, cancel=cancel)
        gates = report.get("gates")
        if (report.get("status") != "exited" or report.get("exit") != 0
                or not isinstance(gates, dict) or set(gates) != _GATE_KEYS
                or any(value is not True for value in gates.values())
                or type(report.get("requests")) is not int or not 2 <= report["requests"] <= grant.max_requests):
            events = base64.b64decode(report.get("events", "")).decode("utf-8", errors="replace")
            raise ValueError("Real CLI isolation gate did not pass: " + events[-4000:])
        for name, expected in (("baseline", 1), ("candidate", 0)):
            result = report.get(name)
            if not isinstance(result, dict) or result.get("status") != "exited" or result.get("exit") != expected:
                raise ValueError(f"Independent {name} regression did not meet the synthetic contract")
        raw_changes = report.get("changes")
        if not isinstance(raw_changes, list) or len(raw_changes) > grant.max_files * 2:
            raise ValueError("Invalid returned file change manifest")
        changes = []
        for item in raw_changes:
            if not isinstance(item, dict) or set(item) != {"operation", "path", "mode", "data"}:
                raise ValueError("Invalid returned file change entry")
            data = None if item["data"] is None else base64.b64decode(item["data"], validate=True)
            changes.append(FileChange(item["operation"], item["path"], item["mode"], data))
        grant.ensure_active()
        candidate = build_candidate_changes(repo, store, base, grant, changes)
        return PrototypeResult(candidate, report, tuple(changes))
