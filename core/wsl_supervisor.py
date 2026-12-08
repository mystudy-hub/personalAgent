"""Linux process supervisor. Its caller owns a dedicated stdin control pipe."""

import os
import selectors
import subprocess
import sys
import time


def supervise_status(command: list[str], timeout: float, *, stdin=subprocess.DEVNULL,
                     stdout=None, stderr=None, env=None, on_start=None) -> tuple[str, int]:
    if os.getuid() == 0:
        raise ValueError("the worker must run as a non-root user")
    if not 0 < timeout <= 86400 or not command:
        raise ValueError("invalid worker deadline or command")
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(sys.stdin.fileno(), selectors.EVENT_READ)
        if selector.select(0):
            return "cancelled", 125
        # Death of unshare kills PID 1, including processes in detached sessions.
        with subprocess.Popen(
            ["unshare", "--user", "--map-root-user", "--pid", "--fork",
             "--mount-proc", "--kill-child=SIGKILL", "--", *command],
            stdin=stdin, stdout=stdout, stderr=stderr, env=env,
        ) as process:
            try:
                if on_start is not None:
                    on_start(process.pid)
                while process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return "timeout", 124
                    if selector.select(min(remaining, 0.1)):
                        # Any control byte or EOF (including launcher death) stops work.
                        return "cancelled", 125
                return "exited", process.returncode
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()


def supervise(command: list[str], timeout: float, *, stdin=subprocess.DEVNULL,
              stdout=None, stderr=None, env=None) -> int:
    return supervise_status(command, timeout, stdin=stdin, stdout=stdout, stderr=stderr, env=env)[1]


if __name__ == "__main__":
    sys.exit(supervise(sys.argv[2:], float(sys.argv[1])))
