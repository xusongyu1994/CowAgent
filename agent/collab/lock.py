"""Single-instance lock and startup self-checks for the collaboration module.

``common/singleton.py`` is not the tool here: it is an *in-process* singleton
decorator (it caches class instances) and says nothing about two processes sharing
one SQLite file and one file root. Collaboration supports exactly one instance --
SQLite WAL is unreliable on NFS/SMB (§10#58) -- so the guard lives in this module.

The lock file must never be "refuse on sight". A ``kill -9`` leaves it behind, and
refusing whenever the file exists would mean manual surgery after every crash
(§10#59). It therefore records ``pid`` + ``hostname`` + ``started_at``, and startup
*probes* that pid: alive -> refuse, gone -> log and take over.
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

LOCK_FILENAME = "collab.lock"
PART_SUFFIX = ".part"
# Interrupted uploads leave ``*.part`` behind; anything older than this belongs
# to a request that will never finish (§10#39).
PART_MAX_AGE = 60 * 60


class CollabLockError(RuntimeError):
    """Another live process holds the collaboration lock."""


def hostname() -> str:
    return socket.gethostname() or "unknown"


# --- pid liveness -----------------------------------------------------------


def _pid_alive_windows(pid: int) -> bool:
    """Ask the kernel, because ``os.kill(pid, 0)`` does not answer this on Windows.

    Measured on this install: a reaped child still reports *alive* through
    ``os.kill(pid, 0)``, which would turn "kill -9 left a lock file" into a
    permanent refusal to start -- exactly what §10#59 forbids. A process handle
    opened with SYNCHRONIZE is signaled as soon as the process exits, so
    ``WaitForSingleObject`` separates running (timeout) from gone (signaled)
    without racing on pid reuse.
    """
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
        return False                       # no such process (or already reaped)
    try:
        return k32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        k32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """True when ``pid`` is a running process on this host."""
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
        return True                        # exists, just not ours to signal
    except OSError:
        return False
    return True


# --- lock file --------------------------------------------------------------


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


class CollabLock:
    """The ``<collab_root>/collab.lock`` guard, acquired once per process."""

    def __init__(self, root=None, *, host: Optional[str] = None):
        self.root = Path(root) if root is not None else state_dir.collab_root(ensure=False)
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
        """Current holder, or None when absent/unreadable (logged as corrupt)."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("collab: cannot read lock file %s: %s", self.path, exc)
            return None
        return LockInfo.from_json(raw)

    def acquire(self, *, force: bool = False) -> LockInfo:
        """Take the lock, or raise ``CollabLockError`` if a live peer holds it.

        ``force`` is for an explicit operator override (and tests); normal boot
        paths never pass it.
        """
        existing = self.read()
        if existing is not None and not force:
            if existing.hostname == self.host and existing.pid == os.getpid():
                self._held = True                       # idempotent re-acquire
                return existing
            if existing.hostname != self.host:
                # One install, one host: a lock from another machine means the
                # root is shared over the network, which is unsupported rather
                # than something to take over silently (§10#58).
                raise CollabLockError(
                    f"{self.path} is held by pid={existing.pid}@{existing.hostname}; "
                    "collaboration supports a single instance on one host (SQLite WAL "
                    "is unsafe on NFS/SMB)"
                )
            if pid_alive(existing.pid):
                held_since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(existing.started_at))
                raise CollabLockError(
                    f"{self.path} is held by running pid={existing.pid} (since {held_since})"
                )
            logger.warning(
                "collab: taking over stale lock left by pid=%s (started_at=%s) -- "
                "the previous process is gone",
                existing.pid, existing.started_at,
            )
            self.stale_taken_over = True
        elif existing is None and self.path.exists():
            # Unreadable/half-written: a crash between create and write, so
            # taking over is the only way forward (§10#59).
            logger.warning("collab: lock file %s is unreadable -- taking over", self.path)
            self.stale_taken_over = True

        self.root.mkdir(parents=True, exist_ok=True)
        info = LockInfo(pid=os.getpid(), hostname=self.host, started_at=time.time())
        write_text_atomic(self.path, info.to_json())
        self._held = True
        return info

    def release(self) -> None:
        """Drop the lock -- only when the file still names this process."""
        if not self._held:
            return
        current = self.read()
        if current is not None and current.pid == os.getpid() and current.hostname == self.host:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("collab: cannot remove lock file %s: %s", self.path, exc)
        self._held = False

    def __enter__(self) -> "CollabLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


# --- startup self-checks ----------------------------------------------------


@dataclass
class StartupReport:
    root: Path
    writable: bool
    reason: str = ""
    lock: Optional[LockInfo] = None
    stale_lock_taken_over: bool = False
    parts_removed: int = 0


_current_lock: Optional[CollabLock] = None


def current_lock() -> Optional[CollabLock]:
    """The lock this process holds after ``startup_checks`` (None before)."""
    return _current_lock


def release_current_lock() -> None:
    global _current_lock
    if _current_lock is not None:
        _current_lock.release()
        _current_lock = None


def check_root_writable(root) -> Tuple[bool, str]:
    """Can this process create files under ``root``?

    A read-only root must not take the page down: the caller shows a banner and
    keeps the read paths working (§10#47), so this returns a verdict instead of
    raising. Creating the directory is part of the check -- on a fresh install
    the root does not exist yet.
    """
    path = Path(root)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"cannot create {path}: {exc}"
    probe = path / f".collab-write-probe-{os.getpid()}"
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
    """Delete ``*.part`` leftovers from uploads that died mid-flight (§10#39).

    Uploads write a ``.part`` file and rename it into place, so anything still
    ending in ``.part`` after an hour belongs to a request that will never
    finish. Only the age matters: a fresh one may be an upload in progress.
    """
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
            logger.warning("collab: cannot remove stale upload part %s: %s", candidate, exc)
    if removed:
        logger.info("collab: removed %s stale upload part(s) under %s", removed, root)
    return removed


def startup_checks(root=None, *, acquire: bool = True) -> StartupReport:
    """One call a boot path can make: vet the root, lock it, sweep litter.

    Raises ``CollabLockError`` when another live process holds the lock -- that
    is a fatal misconfiguration (§10#58) and must stop the boot rather than let
    two writers loose on one database.
    """
    global _current_lock
    target = Path(root) if root is not None else state_dir.collab_root(ensure=False)
    writable, reason = check_root_writable(target)
    report = StartupReport(root=target, writable=writable, reason=reason)
    if not writable:
        # The lock file lives in the same root, so an unwritable root means the
        # module runs read-only: keep read paths up, refuse writes, tell the page.
        logger.error(
            "collab: file root is not writable (%s) -- read paths stay up, writes are refused",
            reason,
        )
        return report
    if acquire:
        lock = CollabLock(target)
        report.lock = lock.acquire()
        report.stale_lock_taken_over = lock.stale_taken_over
        _current_lock = lock
    report.parts_removed = cleanup_stale_parts(target)
    return report
