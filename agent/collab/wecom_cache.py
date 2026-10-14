"""企微通讯录两份缓存的**唯一**读写层。

这两份文件长期各写各的，口径不同，于是"权限页刚同步过、协作选人器还是旧名单"：

===============  ==========================================  ==========================================
文件              形状 / 来源                                  写入方与口径
===============  ==========================================  ==========================================
``tmp/wecom_user_details.json``   ``{姓名: {userid, department, leader_userid}}``
                 由**权限页「同步用户」**写；拉 API 时带 ``status=1``，**只在职**、带部门
``tmp/wecom_name_mapping.json``   ``{姓名: userid}``
                 由 Agent 的 ``wecom_app_send`` 工具在**发消息时惰性重建**（文件超 24h 才重建），
                 不传 ``status`` → 可能含已停用成员
===============  ==========================================  ==========================================

本模块把两件事收拢到一处：

* **写**：``save_details`` / ``save_name_mapping`` 是唯一入口 —— 写前统一做**同名告警**
  （两个 userid 同名时，按姓名发送只能命中一个，以前是静默丢掉一个）与**防覆盖保护**
  （本次条数比现有缓存还少且差距大时拒绝覆盖）；
* **读**：``load_sources`` 以 **details 为主**（在职 + 带部门），``name_mapping`` 兜底补充 ——
  于是"在不在职"这条口径在选人器、显示名、权限页之间一致。

只做文件层，**不 import store / conf 之外的重东西**：Agent 工具也要 import 它。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common.log import logger

NAME_RELPATH = os.path.join("tmp", "wecom_name_mapping.json")
DETAILS_RELPATH = os.path.join("tmp", "wecom_user_details.json")

# 少于这个条数就怀疑"拉取不完整"。注意保护是**相对于现有缓存**判定的：
# 一个只有 3 个人的公司在没有旧缓存时照样会写入（旧实现是直接跳过，小公司永远建不出缓存）。
MIN_USERS = 5


# --- 路径 ---------------------------------------------------------------------

def _workspace_tmp() -> Optional[Path]:
    """``agent_workspace/tmp``（权限接口写 details 时优先用的位置）。"""
    try:
        from common.utils import expand_path
        from config import conf

        return Path(expand_path(conf().get("agent_workspace", "~/cow"))) / "tmp"
    except Exception:                        # pragma: no cover - 配置不可用时忽略
        return None


def candidates(relpath: str) -> List[Path]:
    """``relpath`` 可能存在的所有位置，**最可能的在前**。

    ``os.getcwd()/tmp`` 是发送工具自己用的位置；工程根 ``tmp/`` 是服务从别处启动时的回退；
    ``agent_workspace/tmp`` 是权限接口写 details 时的首选位置。三处都找，才不会"文件明明在、
    选人器却是空的"。
    """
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


# --- 读 -----------------------------------------------------------------------

def _read_json(path: Path) -> Any:
    if not path.exists():
        # 候选位置不存在是**正常情况**（两处缓存常常只有一处）：不当错误记，
        # 否则每次打开选人器都会刷一条"读取失败"，真正的问题反而被埋掉。
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("collab: 读取通讯录缓存失败 %s: %s", path, exc)
        return None


def load_details(paths: Optional[List[Path]] = None) -> Dict[str, Dict[str, str]]:
    """``{userid: {name, department, leader_userid}}``，从 ``wecom_user_details.json`` 取。

    也容忍"姓名 → userid 字符串"这种旧形状，避免历史文件把选人器读空。
    """
    for candidate in (paths if paths is not None else candidates(DETAILS_RELPATH)):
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
            else:                            # 旧形状：姓名 → userid
                uid, department, leader = str(info or "").strip(), "", ""
            if uid and label:
                out[uid] = {"name": label, "department": department, "leader_userid": leader}
        if out:
            return out
    return {}


def load_name_mapping(paths: Optional[List[Path]] = None) -> Dict[str, str]:
    """``{姓名: userid}``（发送工具用的形状；保持原样以便继续按姓名发送）。"""
    for candidate in (paths if paths is not None else candidates(NAME_RELPATH)):
        raw = _read_json(candidate)
        if not isinstance(raw, dict):
            continue
        out: Dict[str, str] = {}
        for name, value in raw.items():
            label = str(name or "").strip()
            uid = str((value or {}).get("userid") if isinstance(value, dict) else value or "").strip()
            if uid and label:
                out[label] = uid
        if out:
            return out
    return {}


def load_sources(name_candidates: Optional[List[Path]] = None,
                 details_candidates: Optional[List[Path]] = None
                 ) -> Tuple[Dict[str, Dict[str, str]], List[str]]:
    """合并后的通讯录：``(userid -> {name, department}, 实际用到的文件)``。

    **details 为主**（权限页同步过 → 只在职、带部门），``name_mapping`` 补齐 details 里没有的人
    （例如还没同步过权限、但发送工具已经重建过名单）。
    """
    used: List[str] = []
    details_paths = details_candidates if details_candidates is not None else candidates(DETAILS_RELPATH)
    for candidate in details_paths:
        if candidate.exists():
            used.append(str(candidate))
            break
    details = load_details(details_paths)

    users: Dict[str, Dict[str, str]] = {uid: dict(info) for uid, info in details.items()}

    name_paths = name_candidates if name_candidates is not None else candidates(NAME_RELPATH)
    for candidate in name_paths:
        if candidate.exists():
            used.append(str(candidate))
            break
    for label, uid in load_name_mapping(name_paths).items():
        users.setdefault(uid, {"name": label, "department": "", "leader_userid": ""})
    return users, used


# --- 同名 ---------------------------------------------------------------------

def duplicate_names(users_by_id: Dict[str, Dict[str, str]]) -> Dict[str, List[str]]:
    """``{姓名: [userid, ...]}``，只保留真正重名的（>1 个 userid）。"""
    grouped: Dict[str, List[str]] = {}
    for uid, info in (users_by_id or {}).items():
        name = str((info or {}).get("name") or "").strip()
        if name:
            grouped.setdefault(name, []).append(str(uid))
    return {name: sorted(uids) for name, uids in grouped.items() if len(uids) > 1}


def warn_duplicates(users_by_id: Dict[str, Dict[str, str]], where: str) -> Dict[str, List[str]]:
    """同名告警（C）。

    ``{姓名: userid}`` 这种形状**无法无损表达同名**，以前是静默丢掉一个 —— 结果是"发给张三"
    可能发给另一个张三，或者某个人在选人器里凭空消失。这里至少把它喊出来。
    """
    dupes = duplicate_names(users_by_id)
    for name, uids in sorted(dupes.items()):
        logger.warning("通讯录同名：「%s」对应 %d 个 userid（%s）—— 按姓名发送只会命中 %s，"
                       "请改用 userid（%s）", name, len(uids), " / ".join(uids), uids[0], where)
    return dupes


def _name_to_userid(users_by_id: Dict[str, Dict[str, str]]) -> Dict[str, str]:
    """``{姓名: userid}``；同名取 **userid 排序最小**者，保证每次重建结果一致。"""
    out: Dict[str, str] = {}
    for uid in sorted(str(k) for k in (users_by_id or {})):
        info = users_by_id.get(uid) or {}
        name = str(info.get("name") or "").strip()
        if name and name not in out:
            out[name] = uid
    return out


# --- 写 -----------------------------------------------------------------------

def _write_json(path: Path, payload: Any) -> None:
    """原子写：先写同目录临时文件再 ``os.replace``，读方永远看不到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _existing_count(path: Path) -> int:
    raw = _read_json(path)
    return len(raw) if isinstance(raw, dict) else 0


def _should_skip(path: Path, count: int, min_entries: int) -> bool:
    """防覆盖：本次明显不完整（少于下限）**且**现有缓存比它多时才拒绝覆盖。"""
    if count >= min_entries:
        return False
    return _existing_count(path) > count


def save_name_mapping(users_by_id: Dict[str, Dict[str, str]], path: Optional[Any] = None,
                      min_entries: int = MIN_USERS) -> bool:
    """写 ``wecom_name_mapping.json``（姓名 → userid）。返回是否真的写了。"""
    target = Path(path) if path else candidates(NAME_RELPATH)[0]
    warn_duplicates(users_by_id, NAME_RELPATH)
    mapping = _name_to_userid(users_by_id)
    if not mapping:
        return False
    if _should_skip(target, len(mapping), min_entries):
        logger.warning("通讯录本次仅 %d 条（疑似不完整），保留现有缓存 %s", len(mapping), target)
        return False
    _write_json(target, mapping)
    logger.info("通讯录姓名映射已写入 %s（%d 条）", target, len(mapping))
    return True


def save_details(users_by_id: Dict[str, Dict[str, str]], path: Optional[Any] = None,
                 min_entries: int = MIN_USERS) -> bool:
    """写 ``wecom_user_details.json``（姓名 → {userid, department, leader_userid}）。"""
    target = Path(path) if path else candidates(DETAILS_RELPATH)[0]
    warn_duplicates(users_by_id, DETAILS_RELPATH)
    payload: Dict[str, Dict[str, str]] = {}
    for uid in sorted(str(k) for k in (users_by_id or {})):
        info = users_by_id[uid] or {}
        name = str(info.get("name") or "").strip()
        if not name or name in payload:          # 同名只留 userid 最小者（与 name_mapping 一致）
            continue
        payload[name] = {
            "userid": uid,
            "department": str(info.get("department") or ""),
            "leader_userid": str(info.get("leader_userid") or ""),
        }
    if not payload:
        return False
    if _should_skip(target, len(payload), min_entries):
        logger.warning("通讯录本次仅 %d 条（疑似不完整），保留现有缓存 %s", len(payload), target)
        return False
    _write_json(target, payload)
    logger.info("通讯录用户详情已写入 %s（%d 人）", target, len(payload))
    return True
