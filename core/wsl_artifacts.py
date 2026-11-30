"""Collect fixed CSV outputs on Linux after the attempt namespace has exited."""

import os
import stat

from core.csv_scope import CSV_INPUTS, CSV_SOURCE


def collect_csv_output(directory_fd: int, baseline: dict, *, output_limit: int) -> bytes:
    """Use the host-held directory descriptor and compare every immutable input."""
    if set(baseline) != CSV_INPUTS or set(os.listdir(directory_fd)) != CSV_INPUTS:
        raise ValueError("attempt file list differs from approved CSV inputs")
    candidate = None
    for name, (mode, original) in baseline.items():
        # Nonblocking also permits rejecting a FIFO without waiting for a writer.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(name, flags, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"expected a private regular file at {name}")
            if stat.S_IMODE(info.st_mode) != int(mode, 8) & 0o777:
                raise ValueError(f"unexpected mode at {name}")
            limit = output_limit if name == CSV_SOURCE else len(original)
            if info.st_size > limit:
                raise ValueError(f"unexpected size at {name}")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
            if len(data) != info.st_size:
                raise ValueError(f"unstable file at {name}")
            if name == CSV_SOURCE:
                candidate = data
            elif data != original:
                raise ValueError(f"read-only input changed at {name}")
        finally:
            os.close(fd)
    return candidate
