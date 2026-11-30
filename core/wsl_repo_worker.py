"""General-purpose isolated WSL2 worker for arbitrary repository changes and custom test commands (V1.1)."""

import base64
import json
import os
from pathlib import Path, PurePosixPath
import resource
import stat
import subprocess
import sys
import tempfile

from core.wsl_claude_worker import (
    CLAUDE_BIN,
    _base_bwrap as _claude_bwrap,
    _extract_result_text as _claude_result_text,
    _worker_env as _claude_env,
    deployment_config as claude_deployment_config,
)
from core.wsl_codex_worker import deployment_config as codex_deployment_config
from core.wsl_supervisor import supervise


def _read_exact(stream, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError("incomplete repo worker frame")
        data.extend(chunk)
    return bytes(data)


def _safe_rel(path: str) -> str:
    if not path or path.startswith("/") or "\\" in path:
        raise ValueError(f"invalid relative path: {path!r}")
    parts = PurePosixPath(path).parts
    if not parts or any(p in ("", ".", "..", ".git") for p in parts):
        raise ValueError(f"unsafe relative path: {path!r}")
    return "/".join(parts)


def _limit_fsize(limit: int = 16 << 20):
    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    actual = min(limit, hard) if hard != resource.RLIM_INFINITY else limit
    resource.setrlimit(resource.RLIMIT_FSIZE, (actual, actual))


def _materialize(work: Path, files: dict) -> dict[str, tuple[str, bytes]]:
    baseline: dict[str, tuple[str, bytes]] = {}
    for raw_name, item in files.items():
        rel = _safe_rel(raw_name)
        mode = item["mode"]
        if mode not in ("100644", "100755"):
            raise ValueError(f"unsupported file mode {mode} at {rel}")
        data = base64.b64decode(item["data"], validate=True)
        dest = work / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        dest.chmod(0o755 if mode == "100755" else 0o644)
        baseline[rel] = (mode, data)
    return baseline


def _collect_repo_outputs(work: Path, baseline: dict[str, tuple[str, bytes]],
                          target_files: set[str], *, per_file_limit: int = 1 << 20) -> dict[str, bytes]:
    """Safely collect modified target_files while verifying no symlinks or unauthorized edits."""
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(work, followlinks=False):
        rel_dir = Path(dirpath).relative_to(work)
        for dname in list(dirnames):
            full_d = Path(dirpath) / dname
            if full_d.is_symlink():
                raise ValueError(f"symlink directory created: {dname}")
            if dname == "__pycache__":
                dirnames.remove(dname)
        for fname in filenames:
            full_f = Path(dirpath) / fname
            if full_f.is_symlink():
                raise ValueError(f"symlink file created: {fname}")
            rel = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            found.add(rel)

    if found != set(baseline):
        raise ValueError(f"file inventory changed: added={sorted(found - set(baseline))}, "
                         f"removed={sorted(set(baseline) - found)}")

    outputs: dict[str, bytes] = {}
    for rel, (mode, original) in baseline.items():
        full_f = work / rel
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(full_f, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"expected private regular file at {rel}")
            if stat.S_IMODE(info.st_mode) != (int(mode, 8) & 0o777):
                raise ValueError(f"unexpected mode at {rel}")
            limit = per_file_limit if rel in target_files else len(original)
            if info.st_size > limit:
                raise ValueError(f"unexpected size at {rel}")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
            if len(data) != info.st_size:
                raise ValueError(f"unstable file at {rel}")
            if rel in target_files:
                outputs[rel] = data
            elif data != original:
                raise ValueError(f"read-only file modified: {rel}")
        finally:
            os.close(fd)
    return outputs


def _run_test(payload: dict) -> int:
    if os.getuid() == 0:
        raise ValueError("non-root worker required")
    test_command = payload.get("test_command")
    if not isinstance(test_command, list) or not test_command or not all(isinstance(x, str) and x for x in test_command):
        raise ValueError("invalid test_command")
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, tempfile.TemporaryFile() as log:
        work = Path(directory) / "work"
        work.mkdir()
        _materialize(work, payload["files"])
        command = [
            "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", str(work), "/work", "--chdir", "/work",
            *test_command,
        ]
        try:
            res = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                timeout=60, env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
                preexec_fn=lambda: _limit_fsize(4 << 20),
            )
            exit_code = res.returncode
        except subprocess.TimeoutExpired:
            exit_code = 124
        log.seek(0)
        json.dump({"exit": exit_code, "output": base64.b64encode(log.read(4 << 20)).decode("ascii")}, sys.stdout)
    return 0


def _run_coding(payload: dict, engine: str) -> int:
    target_files = {_safe_rel(p) for p in payload["target_files"]}
    goal = str(payload["goal"]).strip()
    test_cmd = " ".join(payload.get("test_command") or [])
    if not target_files or not goal:
        raise ValueError("target_files and goal are required")

    prompt = (
        f"Goal: {goal}\n"
        f"Edit ONLY these authorized files on disk: {', '.join(sorted(target_files))}.\n"
        "Do not modify any other files, tests outside the authorized list, or create new files.\n"
        + (f"If you run verification, use: {test_cmd}\n" if test_cmd and engine == "codex" else "")
        + "Ensure your edits are written to disk before finishing."
    )

    with tempfile.TemporaryDirectory(dir="/tmp") as directory, tempfile.TemporaryFile() as log:
        root = Path(directory)
        work = root / "work"
        home = root / "home"
        work.mkdir()
        baseline = _materialize(work, payload["files"])
        if not target_files.issubset(baseline):
            raise ValueError("target_files must be a subset of materialized files")

        if engine == "codex":
            config = codex_deployment_config()
            (home / ".codex").mkdir(parents=True)
            (home / ".codex/config.toml").write_bytes(config)
            command = [
                "/usr/bin/bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
                "--ro-bind", "/etc/ssl", "/etc/ssl", "--ro-bind", "/etc/resolv.conf", "/etc/resolv.conf",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--bind", str(home), "/home/worker", "--bind", str(work), "/work", "--chdir", "/work",
                "/usr/local/bin/codex", "-a", "never", "exec", "--ephemeral",
                "--skip-git-repo-check", "--ignore-rules", "--disable", "hooks", "--json", prompt,
            ]
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/worker",
                   "CODEX_HOME": "/home/worker/.codex", "LANG": "C.UTF-8"}
            if "PA_WORKER_API_KEY" in os.environ:
                env["PA_WORKER_API_KEY"] = os.environ["PA_WORKER_API_KEY"]
        elif engine == "claude_code":
            settings = claude_deployment_config()
            (home / ".claude").mkdir(parents=True)
            env = _claude_env(settings)
            model_args = ["--model", settings["model"]] if settings.get("model") else []
            command = [
                *_claude_bwrap(home, work), CLAUDE_BIN, "-p", "--bare",
                "--output-format", "stream-json", "--verbose",
                "--tools", "Read,Edit", "--permission-mode", "acceptEdits",
                *model_args, "--", prompt,
            ]
        else:
            raise ValueError(f"unsupported repo coding engine: {engine}")

        _limit_fsize(16 << 20)
        code = supervise(command, 120, stdout=log, stderr=sys.stderr, env=env)
        if code:
            return code
        log.seek(0)
        raw = log.read((8 << 20) + 1)
        if len(raw) > 8 << 20:
            raise ValueError("CLI event stream too large")
        if engine == "codex":
            events = [json.loads(line) for line in raw.splitlines() if line.strip()]
            if not events or events[-1].get("type") != "turn.completed":
                raise ValueError("incomplete Codex turn")
        else:
            _claude_result_text(raw)
        outputs = _collect_repo_outputs(work, baseline, target_files)
        json.dump({
            "files": {k: base64.b64encode(v).decode("ascii") for k, v in outputs.items()},
            "events": base64.b64encode(raw).decode("ascii"),
        }, sys.stdout)
    return 0


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    mode = "coding"
    engine = "codex"
    i = 0
    while i < len(args):
        if args[i] == "--mode" and i + 1 < len(args):
            mode = args[i + 1]
            i += 2
        elif args[i] == "--cli" and i + 1 < len(args):
            engine = args[i + 1]
            i += 2
        else:
            raise ValueError(f"unknown repo worker argument: {args[i]}")
    with os.fdopen(os.dup(0), "rb", buffering=0) as stream:
        size = int.from_bytes(_read_exact(stream, 8), "big")
        if not 0 < size <= 8 << 20:
            raise ValueError("invalid repo frame size")
        payload = json.loads(_read_exact(stream, size))
    if mode == "test":
        return _run_test(payload)
    if mode == "coding":
        return _run_coding(payload, engine)
    raise ValueError(f"unsupported repo worker mode: {mode}")


if __name__ == "__main__":
    sys.exit(main())
