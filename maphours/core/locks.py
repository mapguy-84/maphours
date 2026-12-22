"""Advisory file locks released by the operating system when QGIS exits."""

import os
import time

if os.name == "nt":
    import msvcrt

    def _lock(handle):
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle):
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(handle):
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle):
        fcntl.flock(handle, fcntl.LOCK_UN)


class FileLock:
    """Exclusive lock that also disappears if the process crashes."""

    def __init__(self, path: str):
        self.path = path
        self._handle = None

    def acquire(self, timeout: float = 0.0) -> bool:
        handle = open(self.path, "a+b")
        deadline = time.monotonic() + timeout
        while True:
            try:
                _lock(handle)
            except OSError:
                if time.monotonic() >= deadline:
                    handle.close()
                    return False
                time.sleep(0.05)
            else:
                self._handle = handle
                return True

    def release(self, remove: bool = False):
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        try:
            _unlock(handle)
        finally:
            handle.close()
        if remove:
            try:
                os.remove(self.path)
            except OSError:
                # A leftover file is harmless: the next start removes it.
                return
