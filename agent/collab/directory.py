"""企微通讯录：选人器与"显示名"**唯一**的候选来源。

数据来自两份缓存，读写细则都在 ``agent.collab.wecom_cache``（本模块只负责"读 + 30 秒进程内缓存"）：

* ``tmp/wecom_user_details.json`` —— 权限页「同步用户」写；**只在职**、带部门；
* ``tmp/wecom_name_mapping.json`` —— Agent 发消息时惰性重建；details 里没有的人由它兜底。

以 **details 为主**：选人器的"在不在职"因此与权限页一致，并且能显示**部门**。
缓存缺失时退化成「流程成员 + 你自己」，选人器不会变空 —— 一个空白的选人器比一个短一点的
列表糟糕得多。这里**只读**，不自己调 API。

为什么要有这个模块：从前的选人器直接拿 ``S.flow.members``（**当前流程已有成员**）
渲染，于是「发起流程」时一个候选都没有、「拉人」时只能重复选已在流程里的人
（真机反馈：*选不了其他的企微用户*）。候选名单与"已在本流程的人"是两件事，
必须分开取。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from common.log import logger

from agent.collab import store, wecom_cache

_CACHE_TTL = 30.0                      # 秒：够快，且改完缓存不用重启进程

_lock = threading.Lock()
_cached: Dict[str, Dict[str, str]] = {}      # userid -> {name, department}
_cached_at = 0.0
_cached_path: Optional[str] = None


def cache_candidates() -> List[Path]:
    """``wecom_name_mapping.json`` 可能存在的位置（最可能的在前）。

    路径解析统一在 ``wecom_cache.candidates``：``cwd/tmp``（发送工具用的）、工程根 ``tmp/``
    （服务从别处启动时的回退）、``agent_workspace/tmp``（权限页写 details 的位置）。
    """
    return wecom_cache.candidates(wecom_cache.NAME_RELPATH)


def details_candidates() -> List[Path]:
    """``wecom_user_details.json`` 可能存在的位置 —— 权限页同步的那份（在职 + 带部门）。"""
    return wecom_cache.candidates(wecom_cache.DETAILS_RELPATH)


def cached_details(force: bool = False) -> Dict[str, Dict[str, str]]:
    """``userid -> {name, department}``：**当前**通讯录（details 优先 → 只在职、带部门）.

    30 秒进程内缓存：权限页刚点完「同步用户」，协作页最多 30 秒后跟着变，不用重启进程。
    """
    global _cached, _cached_at, _cached_path
    now = time.time()
    with _lock:
        if not force and _cached and (now - _cached_at) < _CACHE_TTL:
            return {uid: dict(info) for uid, info in _cached.items()}

    users, used = wecom_cache.load_sources(name_candidates=cache_candidates(),
                                          details_candidates=details_candidates())
    newest: Optional[str] = None
    newest_at = -1.0
    for item in used:
        try:
            stamp = os.path.getmtime(item)
        except OSError:                      # pragma: no cover - raced away
            continue
        if stamp > newest_at:
            newest, newest_at = item, stamp

    with _lock:
        _cached, _cached_at, _cached_path = users, now, newest
    _warn_if_stale(now)
    return {uid: dict(info) for uid, info in users.items()}


def cached_users(force: bool = False) -> Dict[str, str]:
    """``userid -> 姓名``（当前通讯录；没有名字的条目不出现在结果里）。"""
    return {uid: info["name"] for uid, info in cached_details(force).items() if info.get("name")}


def _warn_if_stale(now: float, warn_after: float = 7 * 86400) -> None:
    """Log once when the cache has not been refreshed in a week.

    The file is rebuilt by the send tool (24h TTL), so an instance that never
    sends anything keeps an ageing list — and an ageing roster means the picker
    offers people who have left. Loud, but only once per load.
    """
    if not _cached_path:
        return
    try:
        age = now - os.path.getmtime(_cached_path)
    except OSError:                              # pragma: no cover - raced away
        return
    if age > warn_after:
        logger.warning("collab: 通讯录缓存已 %d 天未刷新（%s）——选人器可能列出已离职的人，"
                       "发一次企微消息即可重建", int(age // 86400), _cached_path)


def cached_path() -> Optional[str]:
    """The cache file currently in use (None when nothing was found)."""
    cached_users()
    return _cached_path


def directory(flow_id: str = "", userid: str = "", path=None) -> List[Dict[str, Any]]:
    """The candidate list for the people picker, name-sorted.

    Three sources, unioned — every one of them earns its place:

    - the **WeCom directory** (the point of this module: picking someone new),
    - the flow's **existing members**, so a colleague missing from a stale cache
      can still be found where they plainly are,
    - the **caller**, so "只选我自己" and the 发起流程 default always work.
    """
    people: Dict[str, Dict[str, str]] = {}
    for uid, info in cached_details().items():
        people[str(uid)] = {"name": info.get("name") or "",
                            "department": info.get("department") or ""}
    if flow_id:
        try:
            for member in store.list_flow_members(flow_id, path):
                uid = str(member["userid"])
                if people.get(uid, {}).get("name"):
                    continue                  # 通讯录当前名优先（同事改名后成员表快照会过期）
                people[uid] = {"name": str(member.get("name") or ""),
                               "department": people.get(uid, {}).get("department", "")}
        except Exception:                     # pragma: no cover - unknown flow
            pass
    if userid:
        people.setdefault(userid, {"name": "", "department": ""})

    return sorted(
        ({"userid": uid, "name": info["name"] or uid,
          "department": info.get("department") or ""} for uid, info in people.items()),
        key=lambda item: (item["name"], item["userid"]),
    )


def attach_names(rows, userid_key: str = "userid", snapshot_key: str = "name",
                 flow_id: str = "", path=None) -> list:
    """给一批行补上 ``user_name`` —— 全平台**唯一**的"显示名"来源。

    优先级：企微通讯录缓存（**当前**名字）→ 流程成员表快照 → 行内快照 → userid。

    那些 `name` 列是**入库那一刻的快照**：同事改了企微昵称之后，同一个人的名字会在
    讨论区、操作记录、选人器里各不相同；快照缺失时更会直接显示成 userid。读路径统一
    走这里，界面上就只剩一个名字。
    """
    people = cached_users()
    members: Dict[str, str] = {}
    if flow_id:
        try:
            members = {str(m["userid"]): str(m.get("name") or "")
                       for m in store.list_flow_members(flow_id, path)}
        except Exception:                     # pragma: no cover - unknown flow
            members = {}
    for row in rows or []:
        uid = str(row.get(userid_key) or "")
        row["user_name"] = (people.get(uid) or members.get(uid)
                            or str(row.get(snapshot_key) or "") or uid)
    return rows


def reset_for_tests() -> None:
    global _cached, _cached_at, _cached_path
    with _lock:
        _cached, _cached_at, _cached_path = {}, 0.0, None
