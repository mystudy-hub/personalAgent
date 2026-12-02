"""Linux process supervisor. Its caller owns a dedicated stdin control pipe."""

import os
import selectors
import subprocess
import sys
import time


def supervise(command: list[str], timeout: float, *, stdin=subprocess.DEVNULL,
              stdout=None, stderr=None, env=None) -> int:
    if os.getuid() == 0:
        raise ValueError("the worker must run as a non-root user")
    if not 0 < timeout <= 86400 or not command:
        raise ValueError("invalid worker deadline or command")
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(sys.stdin.fileno(), selectors.EVENT_READ)
        # Death of unshare kills PID 1, including processes in detached sessions.
        with subprocess.Popen(
            ["unshare", "--user", "--map-root-user", "--pid", "--fork",
             "--mount-proc", "--kill-child=SIGKILL", "--", *command],
            stdin=stdin, stdout=stdout, stderr=stderr, env=env,
        ) as process:
            try:
                while process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return 124
                    if selector.select(min(remaining, 0.1)):
                        # Any control byte or EOF (including launcher death) stops work.
                        return 125
                return process.returncode
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()


if __name__ == "__main__":
    sys.exit(supervise(sys.argv[2:], float(sys.argv[1])))
