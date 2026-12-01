"""企微通讯录（ECN 自有副本）—— 选人器、显示名与"是否在职"的唯一来源。

与旧协作模块的同一份缓存在磁盘上共享（``tmp/wecom_user_details.json`` /
``tmp/wecom_name_mapping.json``），但代码**不 import** 旧模块：ECN 要能独立部署
（方案 §决策 5、E0 验收）。

读取口径（与权限页一致）：

* ``wecom_user_details.json`` —— 权限页「同步用户」写；只在职、带部门，**优先**；
* ``wecom_name_mapping.json`` —— 发消息时惰性重建；只在 details 缺人时兜底。

缓存完全缺失时退化成"空名单"，但这时**不做在职校验**：拿不到通讯录不等于所有人都
离职了（那会把每个节点都置成 blocked）。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from common.log import logger

NAME_RELPATH = os.path.join("tmp", "wecom_name_mapping.json")
DETAILS_RELPATH = os.path.join("tmp", "wecom_user_details.json")
_CACHE_TTL = 30.0

_lock = threading.Lock()
_cached: Dict[str, Dict[str, str]] = {}
_cached_at = 0.0


def _workspace_tmp() -> Optional[Path]:
    try:
        from common.utils import expand_path
        from config import conf

        return Path(expand_path(conf().get("agent_workspace", "~/cow"))) / "tmp"
    except Exception:                                # pragma: no cover - config absent
        return None


def candidates(relpath: str) -> List[Path]:
    """All places a cache file may live, most likely first."""
    bases = [Path(os.getcwd()), Path(__file__).resolve().parents[2]]
    workspace = _workspace_tmp()
    if workspace:
        bases.append(workspace)
    out: List[Path] = []
    for base in bases:
        candidate = base / relpath
        if candidate not in out:
            out.append(candidate)
    return out


def _read_json(path: Path) -> Any:
    if not path.exists():                            # an absent candidate is normal
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("ecn: 读取通讯录缓存失败 %s: %s", path, exc)
        return None


def _load_details() -> Dict[str, Dict[str, str]]:
    """``{userid: {name, department, leader_userid}}`` from ``wecom_user_details.json``.

    这份文件是部署方指定的唯一名单来源：谁能被选为审批人、谁是"在职"，
    都只看它。``permission_config.json`` 只用来控制模块权限，不参与派人。
    """
    for candidate in candidates(DETAILS_RELPATH):
        raw = _read_json(candidate)
        if not isinstance(raw, dict):
            continue
        out: Dict[str, Dict[str, str]] = {}
        for name, info in raw.items():
            label = str(name or "").strip()
            if isinstance(info, dict):
                uid = str(info.get("userid") or "").strip()
                department = str(info.get("department") or "")
                leader = str(info.get("leader_userid") or "")
            else:                                    # old shape: name -> userid
                uid, department, leader = str(info or "").strip(), "", ""
            if uid and label:
                out[uid] = {"name": label, "department": department,
                            "leader_userid": leader}
        if out:
            return out
    return {}


def _load_name_mapping() -> Dict[str, Dict[str, str]]:
    for candidate in candidates(NAME_RELPATH):
        raw = _read_json(candidate)
        if not isinstance(raw, dict):
            continue
        out: Dict[str, Dict[str, str]] = {}
        for name, value in raw.items():
            label = str(name or "").strip()
            uid = str((value or {}).get("userid") if isinstance(value, dict)
                      else value or "").strip()
            if uid and label:
                out[uid] = {"name": label, "department": "", "leader_userid": ""}
        if out:
            return out
    return {}


def cached_details(force: bool = False) -> Dict[str, Dict[str, str]]:
    """``userid -> {name, department}``，30 秒进程内缓存（权限页同步后自动跟随）。"""
    global _cached, _cached_at
    now = time.time()
    with _lock:
        if not force and _cached and (now - _cached_at) < _CACHE_TTL:
            return {uid: dict(info) for uid, info in _cached.items()}

    users = _load_details()
    for uid, info in _load_name_mapping().items():
        users.setdefault(uid, info)

    with _lock:
        _cached, _cached_at = users, now
    return {uid: dict(info) for uid, info in users.items()}


def cached_users(force: bool = False) -> Dict[str, str]:
    return {uid: info["name"] for uid, info in cached_details(force).items()
            if info.get("name")}


def roster_ready() -> bool:
    """True when a roster exists at all — otherwise "在职" cannot be judged.

    An empty cache must not lock every node: the caller falls back to
    "cannot validate, keep the template members".
    """
    return bool(cached_details())


def is_active(userid: str) -> bool:
    """``True`` for a member in the current roster; unknown when no roster exists."""
    if not userid:
        return False
    roster = cached_details()
    if not roster:
        return True
    return userid in roster


def directory(userid: str = "") -> List[Dict[str, Any]]:
    """Candidate list for the people picker, name-sorted."""
    people = {str(uid): {"name": info.get("name") or "",
                         "department": info.get("department") or ""}
              for uid, info in cached_details().items()}
    if userid:
        people.setdefault(userid, {"name": "", "department": ""})
    return sorted(
        ({"userid": uid, "name": info["name"] or uid,
          "department": info.get("department") or ""} for uid, info in people.items()),
        key=lambda item: (item["name"], item["userid"]),
    )


def reset_for_tests() -> None:
    global _cached, _cached_at
    with _lock:
        _cached, _cached_at = {}, 0.0
