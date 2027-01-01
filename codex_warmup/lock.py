"""File-based single-instance and cross-process locks for Windows."""

from __future__ import annotations

import os
import pathlib
import time
from typing import TextIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class LockError(RuntimeError):
    """Raised when a file lock cannot be acquired."""


class FileLock:
    """Cross-process exclusive file lock using OS byte-range locking."""

    def __init__(self, path: str | pathlib.Path, timeout_sec: float = 0.0) -> None:
        self.path = pathlib.Path(path)
        self.timeout_sec = timeout_sec
        self._fp: TextIO | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_sec

        while True:
            fp = open(self.path, "a+", encoding="utf-8")
            try:
                if os.name == "nt":
                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fp.seek(0)
                fp.truncate()
                fp.write(f"{os.getpid()}\n")
                fp.flush()
                self._fp = fp
                return
            except OSError:
                fp.close()
                if time.monotonic() >= deadline:
                    raise LockError(f"Could not acquire lock: {self.path}")
                time.sleep(0.15)

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
