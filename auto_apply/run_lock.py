from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class LockAlreadyHeldError(RuntimeError):
    """Raised when another active instance already holds the process lock."""


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


@contextmanager
def single_instance_lock(lock_path: Path, *, stale_after_seconds: float = 7200.0) -> Iterator[None]:
    """Acquire an exclusive PID lockfile; auto-clears stale locks from dead processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    acquired = False

    for _attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "started_at": time.time()}, f)
            acquired = True
            break
        except FileExistsError:
            try:
                raw = json.loads(lock_path.read_text(encoding="utf-8"))
                owner_pid = int(raw.get("pid") or 0)
                started_at = float(raw.get("started_at") or 0.0)
            except Exception:
                owner_pid = 0
                started_at = 0.0
            age = time.time() - started_at if started_at > 0 else float("inf")
            if not _pid_is_alive(owner_pid) or age > stale_after_seconds:
                try:
                    lock_path.unlink()
                    continue
                except OSError:
                    pass
            raise LockAlreadyHeldError(
                f"Another Auto Apply run is already active (pid={owner_pid}, lock={lock_path})"
            )

    if not acquired:
        raise LockAlreadyHeldError(f"Could not acquire lock: {lock_path}")

    try:
        yield
    finally:
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError:
            pass
