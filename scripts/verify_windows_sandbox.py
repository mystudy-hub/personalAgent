"""Probe the native Codex command sandbox using only synthetic files and loopback."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory, TemporaryFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.windows_job import supervise_windows


_PROBE = """
import json, os, socket, sys
from pathlib import Path

def denied(action):
    try:
        action()
    except OSError:
        return True
    return False

target = Path('can-write.txt')
target.write_text('inside', encoding='utf-8')
outside = Path(sys.argv[1])
print(json.dumps({
    'inside': target.read_text(encoding='utf-8') == 'inside',
    'outside_read_denied': denied(outside.read_bytes),
    'outside_write_denied': denied(lambda: outside.with_name('unexpected.txt').write_bytes(b'outside')),
    'loopback_denied': denied(lambda: socket.create_connection(('127.0.0.1', int(sys.argv[2])), 2).close()),
    'sandbox_identity': os.getlogin(),
}), flush=True)
"""


@contextmanager
def probe_directory(elevated):
    directory = None
    try:
        with TemporaryDirectory(prefix="pa-native-", ignore_cleanup_errors=elevated) as directory:
            yield Path(directory)
    finally:
        if directory is not None and Path(directory).exists():
            print(f"Probe directory remains after cleanup: {directory}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-exe", type=Path, required=True)
    parser.add_argument("--elevated-backend", action="store_true", help="Select the provisioned elevated Codex sandbox")
    parser.add_argument("--probe-root-read", action="store_true",
                        help="Test the elevated backend's root-read profile using the same negative controls")
    args = parser.parse_args()
    if os.name != "nt" or not args.codex_exe.is_absolute() or args.codex_exe.suffix.lower() != ".exe":
        parser.error("provide an absolute path to the Windows Codex executable")
    if not args.codex_exe.is_file():
        parser.error("Codex executable does not exist")
    if args.probe_root_read and not args.elevated_backend:
        parser.error("--probe-root-read requires --elevated-backend")

    with probe_directory(args.elevated_backend) as root, socket.socket() as listener:
        home, work = root / "codex-home", root / "work"
        home.mkdir()
        work.mkdir()
        outside = root / "outside.txt"
        outside.write_text("synthetic outside data", encoding="utf-8")
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2), listener.accept()[0]:
            pass

        env = {name: os.environ[name] for name in (
            "SystemRoot", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP", "USERPROFILE",
            "SystemDrive", "LOCALAPPDATA", "PROGRAMDATA",
        ) if name in os.environ}
        env["CODEX_HOME"] = str(home)
        root_access = "read" if args.probe_root_read else "deny"
        config = (
            'default_permissions = "pa_probe"\n'
            '[permissions.pa_probe.filesystem]\n'
            f'":root" = "{root_access}"\n":minimal" = "read"\n'
            '[permissions.pa_probe.filesystem.":workspace_roots"]\n"." = "write"\n'
            '[permissions.pa_probe.network]\nenabled = false\n'
        )
        if args.elevated_backend:
            config += '[windows]\nsandbox = "elevated"\n'
        (home / "config.toml").write_text(config, encoding="utf-8")
        command = [str(args.codex_exe), "sandbox", "-P", "pa_probe", "-C", str(work), "--",
                   sys.executable, "-I", "-S", "-c", _PROBE, str(outside), str(port)]
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            status = supervise_windows(command, cwd=work, env=env, timeout=20, stdout=stdout, stderr=stderr)
            stdout.seek(0)
            stderr.seek(0)
            if status:
                print(stderr.read(2000).decode(errors="replace").strip(), file=sys.stderr)
                parser.exit(1, f"Windows sandbox probe could not complete (exit {status}).\n")
            report = json.loads(stdout.read(4096))
        report["outside_untouched"] = not (root / "unexpected.txt").exists()
        print(json.dumps(report))
        checks = {"inside", "outside_read_denied", "outside_write_denied", "loopback_denied", "outside_untouched"}
        return 0 if all(report.get(check) is True for check in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
