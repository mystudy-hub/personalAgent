"""Linux-side entry point for the fixed CSV regression command."""

import base64
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile


def main(timeout=30):
    if os.getuid() == 0:
        raise ValueError("CSV tests require a non-root worker")
    files = json.load(sys.stdin.buffer)
    if set(files) != {"csv_import.py", "test_csv_import.py", "records.csv"}:
        raise ValueError("unexpected CSV test input")
    with tempfile.TemporaryDirectory(dir="/tmp") as directory, tempfile.TemporaryFile() as log:
        for name, item in files.items():
            path = Path(directory) / name
            path.write_bytes(base64.b64decode(item["data"], validate=True))
            path.chmod({"100644": 0o644, "100755": 0o755}[item["mode"]])
        def limit_output():
            resource.setrlimit(resource.RLIMIT_FSIZE, (4 << 20, 4 << 20))
        command = [
            "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--bind", directory, "/work", "--chdir", "/work",
            "--", "/usr/bin/python3", "-B", "-m", "unittest", "-v",
        ]
        try:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                timeout=timeout, env={"PATH": "/usr/bin", "LANG": "C.UTF-8"},
                preexec_fn=limit_output,
            )
            exit_code = result.returncode
        except subprocess.TimeoutExpired:
            exit_code = 124
        log.seek(0)
        json.dump({"exit": exit_code, "output": base64.b64encode(log.read()).decode("ascii")},
                  sys.stdout)


if __name__ == "__main__":
    main()
