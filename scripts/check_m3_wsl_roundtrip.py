"""Check Git mode and object identity across a real Windows/WSL stdio round trip."""

import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.git_snapshot import read_source_files


# Only synthetic data enters this probe. The Linux filename is generated locally.
LINUX_PROBE = """
import os, stat, sys, tempfile
if os.getuid() == 0:
    sys.exit('non-root worker required')
mode = int(sys.argv[1], 8)
with tempfile.TemporaryFile(dir='/tmp') as f:
    f.write(sys.stdin.buffer.read())
    os.fchmod(f.fileno(), mode & 0o777)
    f.seek(0)
    sys.stdout.buffer.write(format(os.fstat(f.fileno()).st_mode, 'o').encode() + b'\\0')
    sys.stdout.buffer.write(f.read())
"""


def verify(distro, user):
    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory)

        def git(*args, data=None):
            return subprocess.run(
                ["git", "-C", directory, *args], input=data, capture_output=True,
                check=True, timeout=30,
            ).stdout.strip()

        git("init")
        git("config", "core.autocrlf", "true")
        (repo / "fixture.sh").write_bytes(b"true\r\n")
        (repo / "bytes.bin").write_bytes(bytes(range(256)) * 4096)
        git("add", ".")
        git("update-index", "--chmod=+x", "fixture.sh")
        git("-c", "user.name=Fixture", "-c", "user.email=test@invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "round trip fixture")
        commit = git("rev-parse", "HEAD").decode("ascii")
        entries = []
        for item in read_source_files(repo, commit, {"fixture.sh", "bytes.bin"}):
            result = subprocess.run(
                ["wsl.exe", "-d", distro, "-u", user, "--cd", "/tmp", "--exec",
                 "python3", "-I", "-c", LINUX_PROBE, item.mode],
                input=item.data, capture_output=True, timeout=30,
            )
            if result.returncode:
                raise RuntimeError(f"WSL fixture failed: {result.stderr!r}")
            mode, data = result.stdout.split(b"\0", 1)
            if mode != item.mode.encode() or data != item.data:
                raise ValueError(f"round trip mismatch for {item.path}")
            oid = git("hash-object", "-w", "--stdin", data=data)
            entries.append(mode + b" blob " + oid + b"\t" + item.path.encode() + b"\0")
        returned_tree = git("mktree", "-z", data=b"".join(entries))
        if returned_tree != git("rev-parse", "HEAD^{tree}"):
            raise ValueError("returned tree differs from baseline")
        print("Verified identical Git tree", returned_tree.decode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", required=True)
    parser.add_argument("--user", required=True)
    args = parser.parse_args()
    verify(args.distro, args.user)
