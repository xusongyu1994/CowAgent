"""Startup self-check for the ECN module — the one boot path calls.

``lock.startup_checks()`` does the work; this module decides what a failure means:

1. **A held lock disables ECN, not the console.** This page is one view inside a
   console that also serves chat and the legacy shared-files page; refusing to
   boot would take all of that down over one module's data directory.
2. **An unwritable root is read-only, not fatal.** Reads keep working, writes
   answer 503, the page shows a banner.
"""

from __future__ import annotations

import atexit
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from common.log import logger

from agent.ecn_approval import lock as ecn_lock

_state: Dict[str, Any] = {
    "checked": False,
    "root": None,
    "writable": True,
    "disabled": False,
    "read_only": False,
    "warning": "",
    "locked_by": None,
    "stale_lock_taken_over": False,
    "parts_removed": 0,
    "template_error": "",
}
_lock = threading.Lock()


def _enabled() -> bool:
    from config import conf

    return conf().get("ecn_enabled") is not False


def ensure(force: bool = False) -> Dict[str, Any]:
    """Run the startup checks once. **Never raises.**"""
    with _lock:
        if _state["checked"] and not force:
            return dict(_state)
        state = dict(_state)
        state.update(checked=True, disabled=False, read_only=False, warning="",
                     locked_by=None, stale_lock_taken_over=False, parts_removed=0,
                     template_error="")
        if not _enabled():
            state["warning"] = "ECN 审批已在配置中关闭（ecn_enabled = false）。"
            _state.update(state)
            return dict(state)
        try:
            root = ecn_lock.state_dir.ecn_root(ensure=False)
        except Exception as exc:                    # pragma: no cover - config layer
            state["warning"] = f"ECN 数据目录未配置：{exc}"
            _state.update(state)
            logger.error("ecn: cannot resolve the data root: %s", exc)
            return dict(state)

        state["root"] = str(root)
        try:
            report = ecn_lock.startup_checks(root)
        except ecn_lock.EcnLockError as exc:
            state["disabled"] = True
            state["warning"] = ("ECN 数据正被另一个实例使用（单实例锁），"
                                "本实例不开放 ECN 页面，请只保留一个实例。")
            state["locked_by"] = str(exc)
            _state.update(state)
            logger.error("ecn: disabled in this process — %s", exc)
            return dict(state)
        except Exception as exc:                    # pragma: no cover - defensive
            state["disabled"] = True
            state["warning"] = f"ECN 模块启动自检失败：{exc}"
            _state.update(state)
            logger.exception("ecn: startup checks failed")
            return dict(state)

        state["writable"] = bool(report.writable)
        state["stale_lock_taken_over"] = bool(report.stale_lock_taken_over)
        state["parts_removed"] = int(report.parts_removed or 0)
        if not report.writable:
            state["read_only"] = True
            state["warning"] = (f"ECN 数据目录不可写（{report.reason}），"
                                "当前只读：可以查看，无法提交或修改。")
        _state.update(state)

        # Template errors must not disable the page: it still lists old instances.
        try:
            from agent.ecn_approval import store, templates

            store.init_schema()
            try:
                templates.load(force=True)
            except Exception as exc:
                state["template_error"] = str(exc)
                logger.error("ecn: template check failed: %s", exc)
        except Exception as exc:                    # pragma: no cover - defensive
            logger.error("ecn: schema/template init failed: %s", exc)
            state["template_error"] = str(exc)

        # Attachment recycle bin: there is no ECN scheduler, so the retention
        # sweep piggybacks on boot (the trash view sweeps its own instance too).
        try:
            from agent.ecn_approval import files as ecn_files

            removed = ecn_files.purge_expired()
            if removed:
                logger.info("ecn: startup sweep removed %s expired attachment(s)", removed)
        except Exception as exc:                    # pragma: no cover - defensive
            logger.warning("ecn: attachment sweep skipped: %s", exc)

        # SLA tiers also ride on boot plus the throttled read-path sweep.
        try:
            from agent.ecn_approval import sweep as ecn_sweep

            if not state["read_only"]:
                ecn_sweep.scan(force=True)
        except Exception as exc:                    # pragma: no cover - defensive
            logger.warning("ecn: SLA sweep skipped: %s", exc)

        atexit.register(ecn_lock.release_current_lock)
        logger.info(
            "ecn: startup checks done root=%s writable=%s lock_pid=%s "
            "stale_taken_over=%s parts_removed=%s template_error=%r",
            state["root"], state["writable"],
            (report.lock.pid if report.lock else None),
            state["stale_lock_taken_over"], state["parts_removed"],
            state["template_error"],
        )
        return dict(state)


def status() -> Dict[str, Any]:
    return ensure()


def disabled() -> bool:
    return bool(_state["checked"] and _state["disabled"])


def read_only() -> bool:
    return bool(_state["checked"] and _state["read_only"])


def warning() -> str:
    return str(_state.get("warning") or "")


def message() -> str:
    return warning()


def root_path() -> Optional[Path]:
    value = _state.get("root")
    return Path(value) if value else None


def reset_for_tests() -> None:
    with _lock:
        _state.update(checked=False, root=None, writable=True, disabled=False,
                      read_only=False, warning="", locked_by=None,
                      stale_lock_taken_over=False, parts_removed=0,
                      template_error="")
