"""The periodic pass: deadline reminders, escalations, recycle-bin retention.

One entry point — :func:`run_once` — so the scheduler only has to know *when* to
call it, and tests can drive a whole "minute" deterministically with ``now=``.

Two things happen here and nowhere else:

- **``sla.scan``** decides which reminders are due and sets their dedup bits;
  :mod:`agent.collab.notify` then pushes the ones that belong to phase 1.
- **``service.retention_sweep``** physically removes recycle-bin files past
  ``collab_trash_days`` (§5.5). Doing it on the same tick, rather than on a
  request, keeps a user's browser from ever taking the write lock to delete
  somebody else's bytes.

The pass is cheap and idempotent: it can run every minute, twice in a minute, or
after a restart without producing duplicate pushes (the dedup bits are read
before they are written) or duplicate deletions (the rows are gone the second
time).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Sequence

from common.log import logger

from agent.collab import notify, service, sla, store

JOB_NAME = "collab_sla_sweep"
INTERVAL_SECONDS = 60          # §13.9：复用既有 SchedulerService，每分钟一次


def run_once(now: Optional[int] = None,
             flow_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """One pass of everything periodic. Returns a summary (for logs and tests)."""
    due: List[Dict[str, Any]] = []
    pushes: List[str] = []
    purged = 0
    try:
        due = sla.scan(now=now, flow_ids=flow_ids)
        if due:
            pushes = notify.dispatch_scan(due)
    except Exception:                           # pragma: no cover - keep the tick alive
        logger.exception("collab: SLA sweep failed")
    try:
        purged = service.retention_sweep(now=now)
    except Exception:                           # pragma: no cover - keep the tick alive
        logger.exception("collab: retention sweep failed")
    summary = {
        "due": len(due),
        "pushed": len(pushes),
        "purged_files": purged,
        "kinds": sorted({item["kind"] for item in due}),
    }
    if summary["due"] or summary["purged_files"]:
        logger.info("collab: sweep %s", summary)
    return summary


# --- 触发方式：懒惰 tick（B9 的实际取舍） -------------------------------------
#
# 既有调度器（``agent/tools/scheduler``）按 ``TaskStore`` 的任务行驱动，任务的动作类型只有
# ``agent_task / send_message / tool_call / skill_call``（见 ``integration._run_scheduled_task``）——
# **没有**"跑一个进程内 Python 函数"这种类型。要挂进去就得先注册一个工具、并猜它的调用 schema；
# 而猜错的后果本期已经见过太多次：*看起来接了、其实一次都不会跑*。
#
# 所以一期改用**懒惰 tick**：由页面侧的热路径（``/api/collab/me``）顺带触发，进程内保证
# **每分钟最多一次**，并且真正的工作在后台线程里做（不拖慢请求）。它的取舍写清楚：
#
#   * 没有新 daemon、没有对调度器核心的改动、零 schema 猜测；
#   * 代价：**没人打开页面时不会跑**。但那个时刻也没有人在等提醒 ——
#     推送本来就是加速器，页面兜底（未读角标 / ＠ 我的待办 / 📜 操作记录）才是必达通道（§9）。
#
# 等到有人真要用"无人值守也要催"时，再按 ``action.type = tool_call`` 注册工具即可，
# 那时 ``run_once`` 仍然是唯一需要被调用的入口。

_last_tick = {"at": 0, "running": False}
_tick_lock = threading.Lock()


def run_once_if_due(now: Optional[int] = None,
                    min_interval_ms: int = INTERVAL_SECONDS * 1000
                    ) -> Optional[Dict[str, Any]]:
    """Run the sweep at most once per ``min_interval_ms``. ``None`` = not due.

    The due-check and the claim happen under one lock, so two concurrent page
    loads cannot both start a sweep — and the stamp is written *before* the work
    starts, so a slow sweep never lets the next request pile another one on top.
    """
    from agent.collab import bootstrap

    if bootstrap.disabled() or bootstrap.read_only():
        return None
    stamp = now if now is not None else int(time.time() * 1000)
    with _tick_lock:
        if _last_tick["running"]:
            return None
        if stamp - _last_tick["at"] < min_interval_ms:
            return None
        _last_tick["at"] = stamp
        _last_tick["running"] = True
    try:
        return run_once(now=stamp)
    finally:
        with _tick_lock:
            _last_tick["running"] = False
        # The tick runs on a throwaway thread: release its database handle so an
        # idle process does not keep collab.db locked (see store.close_thread).
        try:
            store.close_thread()
        except Exception:                       # pragma: no cover - defensive
            pass


def tick_in_background(now: Optional[int] = None) -> bool:
    """Fire the lazy tick without making the caller wait. Returns True if started.

    Called from an API handler, so it must never block: the whole point of putting
    the sweep here is that a page load pays for it in a thread it does not wait on.
    """
    from agent.collab import bootstrap

    if bootstrap.disabled() or bootstrap.read_only():
        return False
    with _tick_lock:
        if _last_tick["running"]:
            return False
        stamp = now if now is not None else int(time.time() * 1000)
        if stamp - _last_tick["at"] < INTERVAL_SECONDS * 1000:
            return False
    threading.Thread(target=run_once_if_due, kwargs={"now": now},
                     name="collab-sweep", daemon=True).start()
    return True


def reset_tick_state() -> None:
    """Forget the last tick (tests)."""
    with _tick_lock:
        _last_tick["at"] = 0
        _last_tick["running"] = False
