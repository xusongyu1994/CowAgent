"""Startup self-check for the collaboration module — the one boot path calls.

``lock.startup_checks()`` does the work (vet the root, take the lock, sweep
``.part`` litter); this module is the *politics* around it: who calls it, what a
failure means for the rest of the process, and how the page learns about it.

Two decisions worth stating, because the alternative is tempting and worse:

1. **A held lock disables collaboration, not the whole console.** The lock module
   documents "another live process holds this → stop the boot", which is right
   for a standalone service and wrong here: this module is one page inside a
   console that also serves chat, the kanban and the analysis page. Refusing to
   boot would take all of that down over a collaboration lock. Instead the
   collaboration module answers 503 ("本实例未启用") and everything else keeps
   working — two writers still never share the database, which was the point.
2. **An unwritable root is read-only, not fatal.** Reads keep working, writes are
   refused with the same 503, and the page shows a banner (§10#47).
"""

from __future__ import annotations

import atexit
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from common.log import logger

from agent.collab import lock as collab_lock

_state: Dict[str, Any] = {
    "checked": False,
    "root": None,
    "writable": True,
    "disabled": False,          # another process holds the lock → no access at all
    "read_only": False,         # root not writable → reads only
    "warning": "",
    "locked_by": None,
    "stale_lock_taken_over": False,
    "parts_removed": 0,
}
_lock = threading.Lock()


def _enabled() -> bool:
    from config import conf

    return conf().get("collab_enabled") is not False


def ensure(force: bool = False) -> Dict[str, Any]:
    """Run the startup checks once (and only once). **Never raises.**

    Called from the app's boot path. Every failure is turned into a state flag
    plus a log line: an add-on module must not be able to stop the process from
    starting, and a self-check that throws is a self-check that gets deleted.
    """
    with _lock:
        if _state["checked"] and not force:
            return dict(_state)
        state = dict(_state)
        state.update(checked=True, disabled=False, read_only=False, warning="",
                     locked_by=None, stale_lock_taken_over=False, parts_removed=0)
        if not _enabled():
            state["warning"] = "协作模块已在配置中关闭（collab_enabled = false）。"
            _state.update(state)
            return dict(state)
        try:
            root = collab_lock.state_dir.collab_root(ensure=False)
        except Exception as exc:                    # pragma: no cover - config layer
            state["warning"] = f"协作数据目录未配置：{exc}"
            _state.update(state)
            logger.error("collab: cannot resolve the data root: %s", exc)
            return dict(state)

        state["root"] = str(root)
        try:
            report = collab_lock.startup_checks(root)
        except collab_lock.CollabLockError as exc:
            # Decision 1 above: this instance stays up without collaboration.
            state["disabled"] = True
            state["warning"] = ("协作数据正被另一个实例使用（单实例锁），"
                                "本实例不开放协作页面，请只保留一个实例。")
            state["locked_by"] = str(exc)
            _state.update(state)
            logger.error("collab: disabled in this process — %s", exc)
            return dict(state)
        except Exception as exc:                    # pragma: no cover - defensive
            state["disabled"] = True
            state["warning"] = f"协作模块启动自检失败：{exc}"
            _state.update(state)
            logger.exception("collab: startup checks failed")
            return dict(state)

        state["writable"] = bool(report.writable)
        state["stale_lock_taken_over"] = bool(report.stale_lock_taken_over)
        state["parts_removed"] = int(report.parts_removed or 0)
        if not report.writable:
            state["read_only"] = True
            state["warning"] = (f"协作数据目录不可写（{report.reason}），"
                                "当前只读：可以查看，无法上传或修改。")
        _state.update(state)

        # The lock is released on a normal exit; a crash leaves the file behind
        # and the next start takes it over (that is what the PID liveness check
        # in lock.py is for).
        atexit.register(collab_lock.release_current_lock)

        logger.info(
            "collab: startup checks done root=%s writable=%s lock_pid=%s "
            "stale_taken_over=%s parts_removed=%s",
            state["root"], state["writable"],
            (report.lock.pid if report.lock else None),
            state["stale_lock_taken_over"], state["parts_removed"],
        )
        return dict(state)


def status() -> Dict[str, Any]:
    """The current state, running the checks on first use."""
    return ensure()


def disabled() -> bool:
    """True when this process must not touch the collaboration database at all."""
    return bool(_state["checked"] and _state["disabled"])


def read_only() -> bool:
    """True when the data root cannot be written (reads still work)."""
    return bool(_state["checked"] and _state["read_only"])


def warning() -> str:
    return str(_state.get("warning") or "")


def message() -> str:
    """The explanation to hand the page (empty when everything is fine)."""
    return warning()


def reset_for_tests() -> None:
    """Forget the check so a test can probe a different root."""
    with _lock:
        _state.update(checked=False, root=None, writable=True, disabled=False,
                      read_only=False, warning="", locked_by=None,
                      stale_lock_taken_over=False, parts_removed=0)


def root_path() -> Optional[Path]:
    value = _state.get("root")
    return Path(value) if value else None
