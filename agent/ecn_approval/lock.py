"""Single-instance lock and startup self-checks for the ECN module.

Same reasoning as the legacy shared-files module's ``lock.py`` (SQLite WAL is
unsafe on NFS/SMB), but a *separate* file: ECN and the legacy module must not block
each other, and an operator
must be able to run one without the other.

A lock file is never "refuse on sight": ``kill -9`` leaves it behind, so the file
records pid + hostname + started_at and startup probes that pid — alive -> refuse,
gone -> log and take over.
"""

from __future__ import annotations

import ctypes
import json
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from common import state_dir
from common.atomic_write import write_text_atomic
from common.log import logger

LOCK_FILENAME = "ecn.lock"
PART_SUFFIX = ".part"
PART_MAX_AGE = 60 * 60


class EcnLockError(RuntimeError):
    """Another live process holds the ECN lock."""


def hostname() -> str:
    return socket.gethostname() or "unknown"


def _pid_alive_windows(pid: int) -> bool:
    """Ask the kernel: ``os.kill(pid, 0)`` lies about reaped children on Windows."""
    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 0x00000102
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    k32.WaitForSingleObject.restype = ctypes.c_ulong
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenProcess(SYNCHRONIZE, 0, int(pid))
    if not handle:
        return False
    try:
        return k32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        k32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@dataclass
class LockInfo:
    pid: int
    hostname: str
    started_at: float

    def to_json(self) -> str:
        return json.dumps(
            {"pid": self.pid, "hostname": self.hostname, "started_at": self.started_at}
        )

    @classmethod
    def from_json(cls, raw: str) -> Optional["LockInfo"]:
        try:
            data = json.loads(raw)
            return cls(
                pid=int(data["pid"]),
                hostname=str(data.get("hostname") or ""),
                started_at=float(data.get("started_at") or 0.0),
            )
        except (ValueError, TypeError, KeyError):
            return None


class EcnLock:
    """The ``<ecn_root>/ecn.lock`` guard, acquired once per process."""

    def __init__(self, root=None, *, host: Optional[str] = None):
        self.root = Path(root) if root is not None else state_dir.ecn_root(ensure=False)
        self.host = host or hostname()
        self._held = False
        self.stale_taken_over = False

    @property
    def path(self) -> Path:
        return self.root / LOCK_FILENAME

    @property
    def held(self) -> bool:
        return self._held

    def read(self) -> Optional[LockInfo]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("ecn: cannot read lock file %s: %s", self.path, exc)
            return None
        return LockInfo.from_json(raw)

    def acquire(self, *, force: bool = False) -> LockInfo:
        existing = self.read()
        if existing is not None and not force:
            if existing.hostname == self.host and existing.pid == os.getpid():
                self._held = True
                return existing
            if existing.hostname != self.host:
                raise EcnLockError(
                    f"{self.path} is held by pid={existing.pid}@{existing.hostname}; "
                    "ECN supports a single instance on one host (SQLite WAL is unsafe "
                    "on NFS/SMB)"
                )
            if pid_alive(existing.pid):
                held_since = time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.localtime(existing.started_at))
                raise EcnLockError(
                    f"{self.path} is held by running pid={existing.pid} (since {held_since})"
                )
            logger.warning(
                "ecn: taking over stale lock left by pid=%s (started_at=%s) -- "
                "the previous process is gone", existing.pid, existing.started_at,
            )
            self.stale_taken_over = True
        elif existing is None and self.path.exists():
            logger.warning("ecn: lock file %s is unreadable -- taking over", self.path)
            self.stale_taken_over = True

        self.root.mkdir(parents=True, exist_ok=True)
        info = LockInfo(pid=os.getpid(), hostname=self.host, started_at=time.time())
        write_text_atomic(self.path, info.to_json())
        self._held = True
        return info

    def release(self) -> None:
        if not self._held:
            return
        current = self.read()
        if current is not None and current.pid == os.getpid() and current.hostname == self.host:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("ecn: cannot remove lock file %s: %s", self.path, exc)
        self._held = False

    def __enter__(self) -> "EcnLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


@dataclass
class StartupReport:
    root: Path
    writable: bool
    reason: str = ""
    lock: Optional[LockInfo] = None
    stale_lock_taken_over: bool = False
    parts_removed: int = 0


_current_lock: Optional[EcnLock] = None


def current_lock() -> Optional[EcnLock]:
    return _current_lock


def release_current_lock() -> None:
    global _current_lock
    if _current_lock is not None:
        _current_lock.release()
        _current_lock = None


def check_root_writable(root) -> Tuple[bool, str]:
    path = Path(root)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"cannot create {path}: {exc}"
    probe = path / f".ecn-write-probe-{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
    except OSError as exc:
        return False, f"cannot write under {path}: {exc}"
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    return True, ""


def cleanup_stale_parts(root, max_age: float = PART_MAX_AGE) -> int:
    deadline = time.time() - max_age
    removed = 0
    root = Path(root)
    if not root.exists():
        return 0
    for candidate in root.rglob(f"*{PART_SUFFIX}"):
        try:
            if not candidate.is_file() or candidate.stat().st_mtime > deadline:
                continue
            candidate.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("ecn: cannot remove stale upload part %s: %s", candidate, exc)
    if removed:
        logger.info("ecn: removed %s stale upload part(s) under %s", removed, root)
    return removed


def startup_checks(root=None, *, acquire: bool = True) -> StartupReport:
    global _current_lock
    target = Path(root) if root is not None else state_dir.ecn_root(ensure=False)
    writable, reason = check_root_writable(target)
    report = StartupReport(root=target, writable=writable, reason=reason)
    if not writable:
        logger.error(
            "ecn: file root is not writable (%s) -- read paths stay up, writes are refused",
            reason,
        )
        return report
    if acquire:
        lock = EcnLock(target)
        report.lock = lock.acquire()
        report.stale_lock_taken_over = lock.stale_taken_over
        _current_lock = lock
    report.parts_removed = cleanup_stale_parts(target)
    return report
