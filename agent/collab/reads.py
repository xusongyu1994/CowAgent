"""Unread badges and the 「＠ 我的待办」 inbox.

Everything in here is **derived**, never stored: the task state is a function of
the timestamp columns and the clock (§13.3). A scheduled job that wrote "this task
is overdue" would drift the moment it failed to run, and the badge would then
disagree with the list it is supposed to summarise.

Three counts live here and they are deliberately different (§13.10 / 决策 61 / 76):

- **unread** (per flow) — messages newer than this user's cursor, excluding their
  own: "someone said something";
- **⚑ 待我处理** (per flow) — my *open tasks* in that flow: "work is waiting";
- **red dot** (top bar) — only the groups that mean "act now": 待设处理时间 +
  已逾期 + 待我处置 + 提到我的, never "today due / in progress".
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from common.log import logger

from agent.collab import store
from agent.collab.errors import Invalid

DAY_MS = 24 * 60 * 60 * 1000
HOUR_MS = 60 * 60 * 1000
MINUTE_MS = 60 * 1000

# Thresholds are mirrored in ``agent.collab.sla`` (B5), which owns the reminder
# decisions; this module only needs the escalation one to render "待我处置"
# correctly even before the scanner has ever run.
ESCALATE_AFTER_MS = 30 * MINUTE_MS
SOON_MS = 2 * HOUR_MS                  # 处理临期（🟡）

INBOX_PAGE_SIZE = 50                   # §13.10「我的待办」分页 50

# Task states as defined in §13.3. Kept as plain strings so the wire format is
# readable and the front end can switch on them without a mapping table.
NEED_RESPONSE = "need_response"
RESPONSE_OVERDUE = "response_overdue"
NEED_HANDLE = "need_handle"
DOING = "doing"
DOING_SOON = "doing_soon"
HANDLE_OVERDUE = "handle_overdue"
DONE = "done"
CLOSED = "closed"


# --- identity helpers ---------------------------------------------------------
# These two live here rather than in ``service`` so both that module and ``sla``
# can import them: the dependency direction is errors -> store -> reads ->
# {service, sla}, and only the upper layer knows about notifications and
# permissions.


def _collab_is_admin(userid: str) -> bool:
    """Web admin = ``session_`` prefix (§6.1), reusing the shared checker.

    Deliberately not the Kingdee business admin list: the two are different
    concepts, and mixing them would widen collaboration access silently.
    """
    from common.permission_checker import _is_admin_user

    return _is_admin_user(userid or "")


def visible_flow_ids(userid: str) -> List[str]:
    """Every flow this user may see — admins get all, members get their own."""
    if _collab_is_admin(userid):
        return [f["id"] for f in store.list_flows()]
    return store.flow_ids_for(userid)


# --- derived task state ------------------------------------------------------


def effective_deadline(task: Dict[str, Any]) -> int:
    """The one deadline that matters: respond while unanswered, handle after.

    Sorting, badging and the overdue sweep all use this instead of picking a
    column each time, which is what keeps a single task from appearing as
    "overdue" in the list and "in progress" in the tree (§13.5).
    """
    if not task.get("responded_at"):
        return int(task.get("respond_deadline") or 0)
    return int(task.get("handle_deadline") or 0)


def task_state(task: Dict[str, Any], now: Optional[int] = None) -> str:
    """One task's state, derived from its timestamps (§13.3).

    Order of precedence: closed beats done beats everything else. ``0`` deadlines
    mean "no deadline" rather than "epoch": ``respond_deadline = 0`` is a task
    that can never be overdue, and ``handle_deadline = 0`` is the one state that
    asks the user to do something *now* (set it).
    """
    stamp = now if now is not None else store.now_ms()
    if task.get("closed_at"):
        return CLOSED
    if task.get("done_at"):
        return DONE
    if not task.get("responded_at"):
        respond = int(task.get("respond_deadline") or 0)
        if respond and stamp > respond:
            return RESPONSE_OVERDUE
        return NEED_RESPONSE
    handle = int(task.get("handle_deadline") or 0)
    if not handle:
        return NEED_HANDLE
    if stamp > handle:
        return HANDLE_OVERDUE
    if handle - stamp <= SOON_MS:
        return DOING_SOON
    return DOING


def is_open(task: Dict[str, Any]) -> bool:
    return not task.get("closed_at") and not task.get("done_at")


def is_escalated(task: Dict[str, Any], now: Optional[int] = None) -> bool:
    """Overdue long enough to bother the owner (逾期后 30 分钟, §13.9).

    Falls back to computing the condition when ``escalate_at`` has not been
    written yet, so the owner sees the item even if the scanner is late or off.
    """
    if not is_open(task):
        return False
    stamp = now if now is not None else store.now_ms()
    marked = int(task.get("escalate_at") or 0)
    if marked:
        return stamp >= marked
    deadline = effective_deadline(task)
    return bool(deadline) and stamp >= deadline + ESCALATE_AFTER_MS


# --- unread ------------------------------------------------------------------


def _message_scope_sql(flow_ids: Sequence[str]) -> Tuple[str, List[Any]]:
    if not flow_ids:
        return " AND 1=0", []
    marks = ",".join("?" for _ in flow_ids)
    return f" AND m.flow_id IN ({marks})", list(flow_ids)


def unread_counts(userid: str, flow_ids: Optional[Sequence[str]] = None
                  ) -> Dict[str, int]:
    """Unread messages per flow, for the left column's badges.

    One grouped query rather than one per flow: the left column renders every
    flow, and N queries would make opening the page scale with how many flows the
    user is in. Own messages never count — nobody needs a badge for their own
    words — and admins read 0 by definition (§4 决策 18).
    """
    if _collab_is_admin(userid):
        return {}
    scope = list(flow_ids) if flow_ids is not None else visible_flow_ids(userid)
    extra, params = _message_scope_sql(scope)
    rows = store._rows(
        store.connection(),
        "SELECT m.flow_id AS flow_id, COUNT(*) AS n FROM messages m"
        " LEFT JOIN flow_reads r ON r.flow_id = m.flow_id AND r.userid = ?"
        " WHERE m.deleted_at = 0 AND m.userid != ?"
        "   AND m.created_at > COALESCE(r.last_read_at, 0)" + extra +
        " GROUP BY m.flow_id",
        [userid, userid, *params],
    )
    return {r["flow_id"]: int(r["n"]) for r in rows}


def unread_for(userid: str, flow_id: str) -> int:
    return unread_counts(userid, [flow_id]).get(flow_id, 0)


# --- my tasks ----------------------------------------------------------------


def my_open_tasks(userid: str, flow_id: str = "") -> List[Dict[str, Any]]:
    """Every unfinished task assigned to me (optionally within one flow)."""
    return store.list_tasks(userid=userid, flow_id=flow_id, open_only=True)


def flow_task_badges(userid: str) -> Dict[str, int]:
    """⚑ N 项待我处理 per flow (决策 76): my open tasks, deadlines or not.

    Unlike the top-bar red dot this *does* include "today due / in progress" —
    it answers "which flow is waiting for me", not "what must I do this minute".
    """
    counts: Dict[str, int] = {}
    for task in my_open_tasks(userid):
        counts[task["flow_id"]] = counts.get(task["flow_id"], 0) + 1
    return counts


def default_node(userid: str, flow_id: str) -> str:
    """Where a flow should open for this user (决策 75).

    The node with my earliest effective deadline, so entering a flow lands on the
    work that is actually waiting. Falls back to the first node in tree order when
    I owe nothing — never to "the last thing someone else touched".
    """
    tasks = [t for t in my_open_tasks(userid, flow_id) if t.get("node_id")]
    if tasks:
        def sort_key(task):
            deadline = effective_deadline(task)
            # No deadline sorts last rather than first: "no deadline" is not urgent.
            return (0, deadline, task["id"]) if deadline else (1, 0, task["id"])
        return sorted(tasks, key=sort_key)[0]["node_id"]
    nodes = store.list_nodes(flow_id)
    return nodes[0]["id"] if nodes else ""


# --- mentions ----------------------------------------------------------------


def mentions_for(userid: str, limit: int = 200,
                 flow_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """Messages that @ me, newest first.

    The ``LIKE`` narrows the scan and ``json.loads`` then confirms the match: the
    column holds a JSON array, and a substring hit on ``"zhang"`` inside
    ``"zhangsan"`` must not be reported as a mention.
    """
    scope = list(flow_ids) if flow_ids is not None else visible_flow_ids(userid)
    if not scope:
        return []
    extra, params = _message_scope_sql(scope)
    rows = store._rows(
        store.connection(),
        "SELECT * FROM messages m WHERE m.deleted_at = 0"
        "   AND m.mentions LIKE ?" + extra +
        " ORDER BY m.created_at DESC, m.rowid DESC LIMIT ?",
        [f'%"{userid}"%', *params, int(limit)],
    )
    hits: List[Dict[str, Any]] = []
    for row in rows:
        try:
            mentioned = userid in json.loads(row.get("mentions") or "[]")
        except ValueError:
            mentioned = False
        if mentioned:
            row["mentions"] = json.loads(row.get("mentions") or "[]")
            hits.append(row)
    return hits


# --- the inbox ---------------------------------------------------------------

GROUP_LABELS = {
    RESPONSE_OVERDUE: "响应逾期",
    NEED_RESPONSE: "待我响应",
    NEED_HANDLE: "待设处理时间",
    HANDLE_OVERDUE: "已逾期",
    DOING_SOON: "今日到期",
    DOING: "进行中",
    "mentions": "提到我的",
    "escalated": "待我处置的逾期",
}


def _task_group(state: str, tasks: List[Dict[str, Any]], now: int) -> Dict[str, Any]:
    return {
        "key": state,
        "label": GROUP_LABELS[state],
        "count": len(tasks),
        "items": [{"kind": "task", "state": state,
                   "deadline": effective_deadline(task), **task} for task in tasks],
    }


def _order_key(state: str, task: Dict[str, Any], now: int) -> Tuple:
    """Per-group ordering, exactly as §13.10 spells it out."""
    deadline = effective_deadline(task)
    if state == HANDLE_OVERDUE:                     # 按逾期时长倒序
        return (-(now - deadline), task["id"])
    if state in (RESPONSE_OVERDUE,):
        return (-(now - deadline), task["id"])
    if state == DOING:                              # 按 deadline 升序
        return (deadline or 1 << 62, task["id"])
    if state == DOING_SOON:
        return (deadline or 1 << 62, task["id"])
    return (task.get("assigned_at") or 0, task["id"])   # 待响应 / 待设处理时间


GROUP_ORDER = (
    RESPONSE_OVERDUE, NEED_RESPONSE, NEED_HANDLE, HANDLE_OVERDUE,
    DOING_SOON, DOING, "mentions", "escalated",
)


def inbox(userid: str, now: Optional[int] = None, mention: bool = False,
          page: int = 1, page_size: int = INBOX_PAGE_SIZE) -> Dict[str, Any]:
    """The whole 「＠ 我的待办」 page: grouped, ordered, paginated.

    Groups are built and ordered here rather than in the browser so the badge and
    the list can never disagree; pagination then flattens them in a fixed order
    (group order → per-group ORDER BY → id) so paging is stable, with no repeats
    and no gaps.

    ``待我处置`` is a **cross-flow** aggregate and the most common implementation
    mistake is to scope it to the selected flow (§13.10): owners see the
    escalations of the flows they started, admins see everything.
    """
    stamp = now if now is not None else store.now_ms()
    if page < 1:
        raise Invalid("页码必须从 1 开始")
    page_size = max(1, min(int(page_size or INBOX_PAGE_SIZE), 200))

    flow_ids = visible_flow_ids(userid)
    mine = my_open_tasks(userid)
    buckets: Dict[str, List[Dict[str, Any]]] = {key: [] for key in GROUP_ORDER}
    for task in mine:
        state = task_state(task, stamp)
        if state in buckets:
            buckets[state].append(task)
    for state in (RESPONSE_OVERDUE, NEED_RESPONSE, NEED_HANDLE, HANDLE_OVERDUE,
                  DOING_SOON, DOING):
        buckets[state].sort(key=lambda t, s=state: _order_key(s, t, stamp))

    wants_mentions = True
    mentions = mentions_for(userid, limit=page_size * page, flow_ids=flow_ids) \
        if wants_mentions else []
    buckets["mentions"] = [dict(m, kind="mention") for m in mentions]

    buckets["escalated"] = escalated_for(userid, now=stamp)

    groups: List[Dict[str, Any]] = []
    flat: List[Dict[str, Any]] = []
    for key in GROUP_ORDER:
        items = buckets.get(key) or []
        if key in (DOING, DOING_SOON, NEED_HANDLE, NEED_RESPONSE,
                   RESPONSE_OVERDUE, HANDLE_OVERDUE):
            group = _task_group(key, items, stamp)
        else:
            group = {"key": key, "label": GROUP_LABELS[key],
                     "count": len(items), "items": items}
        groups.append(group)
        flat.extend(group["items"])

    offset = (page - 1) * page_size
    window = flat[offset:offset + page_size]
    return {
        "groups": groups,
        "items": window,
        "total": len(flat),
        "page": page,
        "page_size": page_size,
        "has_more": offset + page_size < len(flat),
        "badge": badge_count(userid, now=stamp, tasks=mine, mentions=mentions),
        "mention_only": bool(mention),
    }


def escalated_for(userid: str, now: Optional[int] = None) -> List[Dict[str, Any]]:
    """Overdue tasks this user must deal with (§13.10).

    Owner: the flows they started. Admin: every flow on the platform, with the
    flow name attached so the aggregated list stays readable.
    """
    stamp = now if now is not None else store.now_ms()
    if _collab_is_admin(userid):
        tasks = store._rows(store.connection(),
                            "SELECT * FROM node_tasks WHERE closed_at = 0"
                            " AND done_at = 0")
    else:
        tasks = store._rows(
            store.connection(),
            "SELECT t.* FROM node_tasks t JOIN flows f ON f.id = t.flow_id"
            " WHERE t.closed_at = 0 AND t.done_at = 0 AND f.creator_id = ?",
            (userid,),
        )
    titles = {f["id"]: f["title"] for f in store.list_flows()}
    titles_by_node = {}
    for flow in titles:
        for node in store.list_nodes(flow):
            titles_by_node[node["id"]] = node["title"]
    items: List[Dict[str, Any]] = []
    for task in tasks:
        if not is_escalated(task, stamp):
            continue
        items.append({
            "kind": "escalated",
            "state": task_state(task, stamp),
            "flow_title": titles.get(task["flow_id"], ""),
            "node_title": titles_by_node.get(task["node_id"], ""),
            "overdue_ms": max(0, stamp - effective_deadline(task)),
            "deadline": effective_deadline(task),
            **task,
        })
    items.sort(key=lambda t: (-t["overdue_ms"], t["id"]))
    return items


def badge_count(userid: str, now: Optional[int] = None,
                tasks: Optional[List[Dict[str, Any]]] = None,
                mentions: Optional[List[Dict[str, Any]]] = None) -> int:
    """The top-bar red dot: 待设处理时间 + 已逾期 + 待我处置 + 提到我的 (决策 61).

    "今日到期 / 进行中" are excluded on purpose — a badge that never empties stops
    meaning anything, so it only counts what the user has to act on now.
    """
    stamp = now if now is not None else store.now_ms()
    mine = tasks if tasks is not None else my_open_tasks(userid)
    acted = sum(1 for task in mine
                if task_state(task, stamp) in
                (NEED_HANDLE, HANDLE_OVERDUE, RESPONSE_OVERDUE))
    mentioned = len(mentions) if mentions is not None else \
        len(mentions_for(userid, limit=200))
    return acted + mentioned + len(escalated_for(userid, now=stamp))


# --- file facets (cached) ----------------------------------------------------


_FACET_TTL_MS = 60 * 1000
_facet_cache: Dict[Tuple[str, str, str, str], Tuple[int, Dict[str, Any]]] = {}
FACET_DEGRADE_THRESHOLD = 5000     # beyond this, sizes are not computed (§0.6#10)


def file_facets(userid: str, flow_id: str = "", scope: str = "flow",
                uploader: str = "", now: Optional[int] = None) -> Dict[str, Any]:
    """Uploader / extension / kind counts for the file filters (§8.4).

    Cached for 60s per ``(userid, scope, flow_id, uploader)`` because the panel
    recomputes on every filter click, and degraded to "no sizes" once a flow holds
    thousands of files — at that point the facet counts cost more than they help.
    """
    stamp = now if now is not None else store.now_ms()
    key = (userid, scope, flow_id, uploader)
    cached = _facet_cache.get(key)
    if cached and stamp - cached[0] < _FACET_TTL_MS:
        return cached[1]

    flow_ids = [flow_id] if flow_id else visible_flow_ids(userid)
    rows = store.list_files(flow_ids=flow_ids, userid=uploader, limit=100000)
    degraded = len(rows) > FACET_DEGRADE_THRESHOLD
    count = len(rows)
    by_ext: Dict[str, int] = {}
    by_kind: Dict[str, int] = {}
    by_user: Dict[str, int] = {}
    by_flow: Dict[str, int] = {}
    size_by_flow: Dict[str, int] = {}
    total_size = 0
    for row in rows:
        ext = (row.get("ext") or "").lstrip(".") or "other"
        by_ext[ext] = by_ext.get(ext, 0) + 1
        by_kind[row.get("kind") or "discussion"] = \
            by_kind.get(row.get("kind") or "discussion", 0) + 1
        by_user[row.get("userid") or ""] = by_user.get(row.get("userid") or "", 0) + 1
        fid = row.get("flow_id") or ""
        by_flow[fid] = by_flow.get(fid, 0) + 1
        if not degraded:
            total_size += int(row.get("size") or 0)
            size_by_flow[fid] = size_by_flow.get(fid, 0) + int(row.get("size") or 0)

    # §8.4③「流程 ▾」多选的候选 = **全部可见流程**（含归档，带文件数与容量）。
    # 与左栏 Tab / 搜索 / 归档折叠**无关** —— 决策 ㊶：筛选器与左栏彻底解耦，
    # 否则就会重现"结果里有它的文件、筛选器里却没有这一项"的老问题。
    catalog = {f["id"]: f for f in store.list_flows(include_archived=True)}
    visible = [fid for fid in visible_flow_ids(userid) if fid in catalog]
    flows = [{
        "id": fid,
        "title": catalog[fid].get("title") or "",
        "status": catalog[fid].get("status") or "",
        "count": by_flow.get(fid, 0),
        "size": 0 if degraded else size_by_flow.get(fid, 0),
    } for fid in visible]
    # 节点筛选的候选：跨流程用 `flow::node` 复合键（决策 72），标签带流程名
    nodes = []
    for fid in visible:
        for node in store.list_nodes(fid):
            nodes.append({"key": fid + "::" + node["id"], "title": node["title"],
                          "flow_id": fid, "flow_title": catalog[fid].get("title") or ""})
    facets = {
        "count": count,
        "by_ext": by_ext,
        "by_kind": by_kind,
        "by_uploader": by_user,
        "flows": flows,
        "nodes": nodes,
        "total_size": 0 if degraded else total_size,
        "degraded": degraded,
        "cached_at": stamp,
    }
    _facet_cache[key] = (stamp, facets)
    return facets


def clear_facet_cache() -> None:
    """Drop the facet cache (tests, and after a bulk change)."""
    _facet_cache.clear()


def list_trash_with_days(userid: str, flow_id: str,
                         now: Optional[int] = None) -> List[Dict[str, Any]]:
    """Recycle bin for one flow, with 剩余天数 — the view the file tab shows."""
    from agent.collab import files as files_module

    if not flow_id:
        raise Invalid("缺少流程 id")
    return files_module.trash_view(flow_id, now)


def touch_read(userid: str, flow_id: str, node_id: str) -> int:
    """Mark a node read (thin wrapper so the API has one import surface)."""
    from agent.collab import service

    return service.mark_read(userid, flow_id, node_id)


def now_ms() -> int:
    return store.now_ms()


def _debug_now() -> int:                            # pragma: no cover - parity helper
    return int(time.time() * 1000)


__all__ = [
    "badge_count", "clear_facet_cache", "default_node", "effective_deadline",
    "escalated_for", "file_facets", "flow_task_badges", "inbox", "is_escalated",
    "is_open", "list_trash_with_days", "mentions_for", "my_open_tasks",
    "task_state", "touch_read", "unread_counts", "unread_for",
    "DOING", "DOING_SOON", "HANDLE_OVERDUE", "NEED_HANDLE", "NEED_RESPONSE",
    "RESPONSE_OVERDUE", "DONE", "CLOSED", "GROUP_ORDER", "GROUP_LABELS",
]
