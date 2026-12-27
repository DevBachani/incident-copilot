"""Only one recording job at a time, on this machine.

The lock is a localhost port held open for the whole job. Taking it is atomic, and the
operating system releases it if the job crashes, so there is no stale lock file to clean up.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from contextlib import contextmanager

_PORT = 47653


class RecordingInProgressError(RuntimeError):
    pass


@contextmanager
def recording_lock(port: int = _PORT) -> Iterator[None]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)  # Windows only
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RecordingInProgressError(
                "another recording job is running; faults must not change until it finishes"
            ) from exc
        yield
