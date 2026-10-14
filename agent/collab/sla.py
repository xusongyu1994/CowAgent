"""Deadlines: response marking, rescheduling, handoff, owner actions, the sweep.

The thresholds live here as module constants rather than in ``config.py``
(§13.5 / 决策 59 / 98): one place to read them, one place to change them, and no
magic numbers scattered through the business rules.

Two conventions run through the whole module:

- **Due reminders are deduplicated by the three bits on ``node_tasks``**
  (``remind_respond_at`` / ``remind_handle_at`` / ``escalate_at``), so one phase
  never pushes twice (§13.9). The known side effect — a phase that already fired
  "临期" will not re-fire "逾期" for the same person — is accepted and documented
  (§10#79), with the independent escalation bit as the backstop.
- **Rescheduling clears the escalation state**: a new deadline starts a new
  clock, so an overdue badge must not survive the very change that fixed it.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

from common.log import logger

from agent.collab import store
from agent.collab.errors import Archived, Forbidden, Invalid, NotVisible
from agent.collab.reads import (
    DOING, DOING_SOON, HANDLE_OVERDUE, NEED_HANDLE, NEED_RESPONSE,
    RESPONSE_OVERDUE, effective_deadline, is_open, task_state,
)

MINUTE_MS = 60 * 1000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS

# §13.5 / §13.9 — 一期写死，不散落魔法数字
RESPOND_SOON_MS = 4 * HOUR_MS            # 响应临期：距 respond_deadline ≤ 4h
HANDLE_SOON_MS = 2 * HOUR_MS             # 处理临期：距 handle_deadline ≤ 2h
ESCALATE_AFTER_MS = 30 * MINUTE_MS       # 逾期后 30 分钟升级给发起人
NEED_HANDLE_REMIND_MS = 24 * HOUR_MS     # 未设处理时限：滚动 24h 提醒一次
DEFAULT_RESPOND_MS = DAY_MS              # 流转 / 拉人时的默认响应时限（1 天）
NUDGE_EXTEND_MS = DAY_MS                 # 「催办」顺延一天

PRESET_RESPOND = {
    "1h": HOUR_MS, "4h": 4 * HOUR_MS, "1d": DAY_MS, "3d": 3 * DAY_MS, "none": 0,
}
PRESET_HANDLE = {
    "1d": DAY_MS, "2d": 2 * DAY_MS, "3d": 3 * DAY_MS, "1w": 7 * DAY_MS,
}


def _emit(kind: str, **payload) -> None:
    """Fire-and-forget push hook.

    Delegated to the service layer's notifier (wired in B6) via a local import:
    ``sla`` is imported by ``service``, so a module-level import back would be a
    cycle, and the registry should exist exactly once.
    """
    try:
        from agent.collab import service

        service._emit(kind, **payload)
    except Exception:                       # pragma: no cover - defensive
        logger.exception("collab: sla notification %s failed", kind)


def parse_preset(value: Any, presets: Dict[str, int],
                 now: Optional[int] = None) -> int:
    """Turn a preset key (``1d``) or an absolute epoch-ms value into a deadline.

    The API accepts both because the UI offers both: quick buttons and a date
    picker. Numbers are taken as **absolute milliseconds** — never as "days from
    now", which is how a client ends up setting a deadline in 1970.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    if text in presets:
        base = now if now is not None else store.now_ms()
        delta = presets[text]
        return base + delta if delta else 0
    raise Invalid(f"无法识别的时限：{value}")


def block_archived(flow: Dict[str, Any]) -> None:
    """Deadline and handoff actions are refused on an archived flow (§10#73)."""
    if flow.get("status") != "active":
        raise Archived("流程已归档（只读）：时限与流转不可用")


# --- 打点（响应） ------------------------------------------------------------


def has_words(text: str) -> bool:
    """True when the text carries something a human wrote.

    Letters, digits and CJK count; emoji, punctuation and whitespace do not. That
    is the whole "substantive" rule from §10#61 / #79 — a thumbs-up must not
    satisfy a response deadline.
    """
    return any(ch.isalnum() for ch in (text or ""))


def is_substantive(text: str, files: int = 0) -> bool:
    """响应打点条件：正文有实质内容，或带了附件 / 阶段结果（§10#79）。"""
    return bool(files) or has_words(text or "")


def respond(userid: str, flow_id: str, node_id: str, name: str = "",
            now: Optional[int] = None) -> Dict[str, Any]:
    """The explicit 「✅ 我已响应」 button: stamp ``responded_at`` on my task.

    Only if I actually hold an open task on that node — the button answers work I
    owe, it does not create a marker on someone else's node. Repeating it is a
    no-op rather than an error: the button stays visible while the page is stale.
    """
    stamp = now if now is not None else store.now_ms()
    store.require_flow(flow_id)
    node = store.get_node(node_id)
    if node is None or node["flow_id"] != flow_id:
        raise NotVisible("节点不存在")
    task = store.get_task_for(node_id, userid)
    if task is None:
        raise Invalid("你在该节点没有任务")
    if task["closed_at"] or task["done_at"]:
        raise Invalid("该任务已结束")
    if task["responded_at"]:
        return task
    store.update_task(task["id"], responded_at=stamp, remind_respond_at=0)
    return store.require_task(task["id"])


def respond_implicitly(userid: str, flow_id: str, node_id: str,
                       substantive: bool = True,
                       now: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """打点 as a side effect of real work (a discussion, a file, a result).

    Silent by design: posting is not a promise, and the caller should not have to
    care whether a task existed. Returns the task when it stamped one, so the API
    can answer ``need_handle`` and the UI can immediately ask for 处理时限 (§13.1).
    """
    if not substantive:
        return None
    task = store.get_task_for(node_id, userid)
    if task is None or task["closed_at"] or task["done_at"] or task["responded_at"]:
        return None
    stamp = now if now is not None else store.now_ms()
    store.update_task(task["id"], responded_at=stamp, remind_respond_at=0)
    return store.require_task(task["id"])


# --- 处理时限 / 改期 ---------------------------------------------------------


def _my_task_or_raise(node_id: str, userid: str) -> Dict[str, Any]:
    task = store.get_task_for(node_id, userid)
    if task is None:
        raise Invalid("你在该节点没有任务")
    if task["closed_at"]:
        raise Invalid("该任务已关闭")
    if task["done_at"]:
        raise Invalid("该任务已完成")
    return task


def set_handle_deadline(userid: str, flow_id: str, node_id: str,
                        deadline: Any, name: str = "",
                        now: Optional[int] = None) -> Dict[str, Any]:
    """Set my own 处理时限 — ``handle_deadline = 0`` is the state that nags.

    Not a reschedule: the first commitment gets no ``task_changes`` entry, so the
    "已改期 N 次" counter does not start at 1 for somebody who simply answered the
    prompt. Promising a date also stamps the response — you cannot commit to
    handling something you have not acknowledged.
    """
    stamp = now if now is not None else store.now_ms()
    flow = store.require_flow(flow_id)
    block_archived(flow)
    task = _my_task_or_raise(node_id, userid)
    value = parse_preset(deadline, PRESET_HANDLE, stamp)
    if value and value <= stamp:
        raise Invalid("处理时限必须晚于当前时间")
    fields: Dict[str, Any] = {"handle_deadline": value, "remind_handle_at": 0,
                              "escalate_at": 0}
    if not task["responded_at"]:
        fields["responded_at"] = stamp
    store.update_task(task["id"], **fields)
    _emit("task.handle_deadline", flow_id=flow_id, node_id=node_id, actor=userid,
          userids=[task["userid"]], deadline=value)
    return store.require_task(task["id"])


def reschedule(userid: str, flow_id: str, node_id: str, deadline: Any,
               reason: str, name: str = "",
               now: Optional[int] = None) -> Dict[str, Any]:
    """Move my deadline later, with a reason kept on the task card (§13.5).

    A reason is mandatory: rescheduling is the one lever that can hide an overdue
    task, and the counter plus the reason is what keeps that visible to everyone
    on the node instead of being a silent edit (§10#78).
    """
    stamp = now if now is not None else store.now_ms()
    flow = store.require_flow(flow_id)
    block_archived(flow)
    task = _my_task_or_raise(node_id, userid)
    text = (reason or "").strip()
    if not text:
        raise Invalid("改期必须填写理由")
    value = parse_preset(deadline, PRESET_HANDLE, stamp)
    if not value or value <= stamp:
        raise Invalid("请选择晚于当前时间的新时限")
    old = int(task["handle_deadline"] or 0)
    with store.transaction() as conn:
        # Escalation state is cleared: the new deadline starts a new clock, so a
        # "待发起人处置" entry must not survive the fix (§13.5 / §10#76).
        conn.execute(
            "UPDATE node_tasks SET handle_deadline=?, remind_handle_at=0,"
            " escalate_at=0 WHERE id=?", (value, task["id"]))
        store.add_task_change(conn, task["id"], "handle_deadline", old, value,
                              userid, name, text)
    _emit("task.rescheduled", flow_id=flow_id, node_id=node_id, actor=userid,
          userids=[task["userid"]], deadline=value, reason=text)
    return store.require_task(task["id"])


def task_change_view(task: Dict[str, Any]) -> Dict[str, Any]:
    """``已改期 N 次`` plus the history (§13.11 second visibility tier)."""
    changes = store.list_task_changes(task["id"])
    return {"count": len(changes), "changes": changes}


# --- 完成并流转（三出口） ----------------------------------------------------


def handover_targets(flow_id: str, node_id: str) -> List[Dict[str, Any]]:
    """Candidate next nodes: children + siblings + parent (§13.6).

    Only *existing* nodes are listed — the "new node" and "just finish" exits
    cover the rest — and the parent comes last, marked so the UI can label it
    「返回上一级」: sending work back is a real case (a rejection), not an edge.
    """
    nodes = store.list_nodes(flow_id)
    current = next((n for n in nodes if n["id"] == node_id), None)
    if current is None:
        raise NotVisible("节点不存在")
    children = [n for n in nodes if (n["parent_id"] or "") == node_id]
    siblings = [n for n in nodes
                if (n["parent_id"] or "") == (current["parent_id"] or "")
                and n["id"] != node_id]
    parent = [n for n in nodes if n["id"] == (current["parent_id"] or "")]
    out: List[Dict[str, Any]] = []
    for group, flag in ((children, "child"), (siblings, "sibling"), (parent, "parent")):
        for node in group:
            out.append({"id": node["id"], "title": node["title"],
                        "status": node["status"], "relation": flag})
    return out


def handover(userid: str, flow_id: str, node_id: str, mode: str = "existing",
             target_node_id: str = "", new_title: str = "", owner: str = "",
             respond_deadline: Any = None, name: str = "",
             now: Optional[int] = None) -> Dict[str, Any]:
    """Finish my task and pass the work on — 三个出口 in one transaction (§13.6).

    ``existing`` passes to a node that already exists, ``new`` creates a child
    first, ``done`` simply finishes. All three share the same seven steps, because
    the difference between them is one node creation and one task creation — not a
    different kind of operation. Everything commits together: a handover that
    wrote the task but not the membership would hand work to someone who cannot
    open it.
    """
    stamp = now if now is not None else store.now_ms()
    flow = store.require_flow(flow_id)
    block_archived(flow)
    node = store.get_node(node_id)
    if node is None or node["flow_id"] != flow_id:
        raise NotVisible("节点不存在")
    task = _my_task_or_raise(node_id, userid)
    if mode not in ("existing", "new", "done"):
        raise Invalid(f"未知的流转出口：{mode}")

    owner = (owner or "").strip()
    if mode in ("existing", "new"):
        if not owner:
            raise Invalid("请选择下一个节点负责人")
        if not store.is_flow_member(flow_id, owner):
            raise Invalid("负责人必须是该流程成员")

    if respond_deadline in (None, ""):
        deadline = stamp + DEFAULT_RESPOND_MS
    else:
        deadline = parse_preset(respond_deadline, PRESET_RESPOND, stamp)

    new_node_id = ""
    with store.transaction() as conn:
        if mode == "existing":
            if not target_node_id:
                raise Invalid("请选择下一个节点")
            target = store.get_node(target_node_id)
            if target is None or target["flow_id"] != flow_id:
                raise NotVisible("目标节点不存在")
            if target_node_id == node_id:
                raise Invalid("下一个节点不能是当前节点")
            # Passing work back into a finished node is allowed (补做 / 驳回) but
            # recorded as a reopening, so the history reads honestly (§10#81).
            reopened = target["status"] in ("done", "closed")
            store.update_node(target_node_id, status=DOING)
            target_id, target_title = target_node_id, target["title"]
        elif mode == "new":
            title = (new_title or "").strip()
            if not title:
                raise Invalid("请填写下一个节点的名称")
            created = store.create_node(flow_id, node_id, title, userid,
                                        creator_name=name, inherit_from=node_id)
            # 出口 B 也要走完 7 步：新建出来的节点直接进入"进行中"，
            # 否则接手人看到的是一条还挂在"待处理"上的任务（§13.6）
            store.update_node(created["id"], status=DOING)
            reopened = False
            target_id, target_title = created["id"], created["title"]
            new_node_id = created["id"]
        else:
            target_id, target_title, reopened = "", "", False

        # ①② my task is done and the current node is finished
        store.update_task(task["id"], done_at=stamp,
                          handover_to=owner, handover_at=stamp)
        store.update_node(node_id, status="done")

        if target_id and owner:
            # ③④⑤ the next owner gains rights (node + flow) and a fresh task
            store._insert_flow_member(conn, flow_id, owner, "", invited_by=userid)
            store._insert_node_member(conn, target_id, owner, "", invited_by=userid)
            store.upsert_task(flow_id, target_id, owner, userid, deadline)
        # ⑥ everyone else on this node is done by definition; closing them stops
        #    overdue reminders that would otherwise keep firing (§10#80)
        others = store.close_open_tasks(node_id, "handover", except_user=userid)
        # ⑦ the flow's own bookkeeping
        store.add_event(conn, flow_id, node_id, userid, name,
                        "node.handover" if target_id else "node.complete",
                        {"to_node": target_title, "to_node_id": target_id,
                         "owner": owner, "reopened": reopened,
                         "closed_others": len(others)})
    if target_id:
        _emit("task.assigned", flow_id=flow_id, node_id=target_id, actor=userid,
              userids=[owner], deadline=deadline, handover=True)
    for closed_id in others:
        _emit("task.closed_by_handover", flow_id=flow_id, node_id=node_id,
              task_ids=[closed_id], actor=userid)
    return {
        "task": store.require_task(task["id"]),
        "target_node_id": target_id,
        "target_title": target_title,
        "closed_others": others,
        "reopened": reopened,
        "new_node_id": new_node_id,
    }


# --- 发起人 / 管理员处置 -----------------------------------------------------


def _require_owner_or_admin(flow: Dict[str, Any], userid: str) -> None:
    """处置权 = 该流程发起人 或 管理员（§13.10 / 决策 53）。"""
    from agent.collab.service import _collab_is_admin

    if _collab_is_admin(userid) or flow.get("creator_id") == userid:
        return
    raise Forbidden("只有流程发起人或管理员可以处置该任务")


def _task_or_404(task_id: str) -> Dict[str, Any]:
    task = store.get_task(task_id)
    if task is None:
        raise NotVisible("任务不存在")
    return task


def owner_nudge(userid: str, task_id: str, name: str = "",
                extend_ms: int = NUDGE_EXTEND_MS,
                now: Optional[int] = None) -> Dict[str, Any]:
    """催办: push the deadline out and leave a trace (§13.9).

    Extending rather than merely reminding is deliberate — a reminder with no
    extra time is just noise — and the trace is what tells the next reader that
    the deadline moved because a person intervened.
    """
    stamp = now if now is not None else store.now_ms()
    task = _task_or_404(task_id)
    flow = store.require_flow(task["flow_id"])
    block_archived(flow)
    _require_owner_or_admin(flow, userid)
    if not is_open(task):
        raise Invalid("该任务已结束，无法催办")
    base = int(task["handle_deadline"] or 0)
    new_deadline = (base if base > stamp else stamp) + extend_ms
    with store.transaction() as conn:
        conn.execute(
            "UPDATE node_tasks SET handle_deadline=?, remind_handle_at=0,"
            " escalate_at=0 WHERE id=?", (new_deadline, task["id"]))
        store.add_task_change(conn, task["id"], "handle_deadline", base,
                              new_deadline, userid, name, "催办：顺延处理时限")
    _emit("task.nudged", flow_id=task["flow_id"], node_id=task["node_id"],
          actor=userid, userids=[task["userid"]], deadline=new_deadline)
    return store.require_task(task["id"])


def owner_reassign(userid: str, task_id: str, target: str, name: str = "",
                   respond_deadline: Any = None,
                   now: Optional[int] = None) -> Dict[str, Any]:
    """改派: close the old task as ``reassigned`` and hand the work to someone else.

    The old row is *closed*, not deleted: the reassignment is part of the node's
    history, and the new owner gets a fresh row (reusing it would risk the
    terminal-row trap of §13.6).
    """
    stamp = now if now is not None else store.now_ms()
    task = _task_or_404(task_id)
    flow = store.require_flow(task["flow_id"])
    block_archived(flow)
    _require_owner_or_admin(flow, userid)
    if not is_open(task):
        raise Invalid("该任务已结束，无法改派")
    target = (target or "").strip()
    if not target:
        raise Invalid("请选择改派对象")
    if target == task["userid"]:
        raise Invalid("改派对象不能是原负责人")
    if not store.is_flow_member(flow["id"], target):
        raise Invalid("改派对象必须是该流程成员")

    if respond_deadline in (None, ""):
        deadline = int(task["respond_deadline"] or 0)
    else:
        deadline = parse_preset(respond_deadline, PRESET_RESPOND, stamp)
    with store.transaction() as conn:
        store._insert_node_member(conn, task["node_id"], target, "",
                                  invited_by=userid)
        store.update_task(task["id"], closed_at=stamp, closed_reason="reassigned")
        store.add_event(conn, flow["id"], task["node_id"], userid, name,
                        "task.owner_action",
                        {"action": "reassign", "from": task["userid"], "to": target})
    new_task = store.upsert_task(flow["id"], task["node_id"], target, userid, deadline)
    _emit("task.assigned", flow_id=flow["id"], node_id=task["node_id"], actor=userid,
          userids=[target], deadline=deadline, reassigned=True)
    return {"closed": store.require_task(task["id"]), "task": new_task}


def owner_close(userid: str, task_id: str, name: str = "", reason: str = "",
                now: Optional[int] = None) -> Dict[str, Any]:
    """关闭: the work is not happening; say so instead of letting it rot overdue."""
    stamp = now if now is not None else store.now_ms()
    task = _task_or_404(task_id)
    flow = store.require_flow(task["flow_id"])
    block_archived(flow)
    _require_owner_or_admin(flow, userid)
    if not is_open(task):
        raise Invalid("该任务已结束")
    with store.transaction() as conn:
        store.update_task(task["id"], closed_at=stamp, closed_reason="owner_closed")
        store.add_event(conn, flow["id"], task["node_id"], userid, name,
                        "task.owner_action",
                        {"action": "close", "userid": task["userid"],
                         "reason": (reason or "").strip()})
    _emit("task.closed", flow_id=flow["id"], node_id=task["node_id"], actor=userid,
          userids=[task["userid"]])
    return store.require_task(task["id"])


# --- 每分钟扫描（提醒与升级） ------------------------------------------------


def open_tasks_for_sweep(flow_ids: Optional[Sequence[str]] = None,
                         now: Optional[int] = None) -> List[Dict[str, Any]]:
    """Open tasks in **active** flows — archived flows are skipped entirely (§13.9)."""
    sql = ("SELECT t.* FROM node_tasks t JOIN flows f ON f.id = t.flow_id"
           " WHERE t.closed_at = 0 AND t.done_at = 0 AND f.status = 'active'")
    params: List[Any] = []
    if flow_ids is not None:
        if not flow_ids:
            return []
        sql += f" AND t.flow_id IN ({','.join('?' for _ in flow_ids)})"
        params.extend(flow_ids)
    return store._rows(store.connection(), sql, params)


def scan(now: Optional[int] = None,
         flow_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """One pass of the deadline sweep: returns what should be pushed (§13.9).

    Pure decision-making — it sets the dedup bits (so a phase cannot fire twice)
    but does no sending; :mod:`agent.collab.notify` does that. Keeping the two
    apart is what lets the notification layer be tested with a recording fake
    instead of mocking the whole scheduler.
    """
    stamp = now if now is not None else store.now_ms()
    out: List[Dict[str, Any]] = []
    for task in open_tasks_for_sweep(flow_ids, stamp):
        state = task_state(task, stamp)
        respond_due = int(task["respond_deadline"] or 0)
        handle_due = int(task["handle_deadline"] or 0)

        # 去重位必须**先读后写**：只写不读会让每一轮扫描都重复推送
        # （§13.9「同一任务同类只推一次」）。
        reminded_response = int(task.get("remind_respond_at") or 0)
        reminded_handle = int(task.get("remind_handle_at") or 0)
        # 响应侧两个派生状态都要进来：task_state 对已过响应时限的返回是
        # RESPONSE_OVERDUE，只判 NEED_RESPONSE 会让逾期提醒永远不推。
        if respond_due and not reminded_response and \
                state in (NEED_RESPONSE, RESPONSE_OVERDUE):
            if stamp > respond_due:
                out.append(_mark(task, stamp, "sla.respond_overdue",
                                 "remind_respond_at",
                                 [task["userid"], task["assigned_by"]]))
            elif respond_due - stamp <= RESPOND_SOON_MS:
                out.append(_mark(task, stamp, "sla.respond_soon",
                                 "remind_respond_at", [task["userid"]]))
        if state == NEED_HANDLE:
            # 待设处理时间：滚动 24 小时提醒一次（不按自然日，决策 60）
            since = int(task.get("remind_handle_at") or 0) or \
                int(task["responded_at"] or 0)
            if stamp - since >= NEED_HANDLE_REMIND_MS:
                out.append(_mark(task, stamp, "sla.need_handle",
                                 "remind_handle_at", [task["userid"]]))
        if handle_due and not reminded_handle and \
                state in (DOING, DOING_SOON, HANDLE_OVERDUE):
            if stamp > handle_due:
                out.append(_mark(task, stamp, "sla.handle_overdue",
                                 "remind_handle_at",
                                 [task["userid"], task["assigned_by"]]))
            elif handle_due - stamp <= HANDLE_SOON_MS:
                out.append(_mark(task, stamp, "sla.handle_soon",
                                 "remind_handle_at", [task["userid"]]))

        escalated = _maybe_escalate(task, stamp)
        if escalated:
            out.append(escalated)
    return out


def _mark(task: Dict[str, Any], stamp: int, kind: str, bit: str,
          userids: Iterable[str]) -> Dict[str, Any]:
    """Set the dedup bit and describe the push: one phase per task per bit."""
    store.update_task(task["id"], **{bit: stamp})
    return {
        "kind": kind,
        "task_id": task["id"],
        "flow_id": task["flow_id"],
        "node_id": task["node_id"],
        "userids": [u for u in dict.fromkeys(userids) if u],
        "deadline": effective_deadline(task),
        "phase": bit,
    }


def _maybe_escalate(task: Dict[str, Any], stamp: int) -> Optional[Dict[str, Any]]:
    """升级: overdue long enough that the owner has to act (§13.9 / #85).

    ``escalate_at`` is the independent backstop bit, which is why the "临期 already
    fired" side effect cannot hide an overdue task from the owner. Targets skip the
    person who owes the work, and when the owner *is* that person no item is
    generated at all — "处置你自己" would be a dead end (§10#85).
    """
    if int(task.get("escalate_at") or 0):
        return None
    deadline = effective_deadline(task)
    if not deadline or stamp < deadline + ESCALATE_AFTER_MS:
        return None
    flow = store.get_flow(task["flow_id"])
    if flow is None or flow.get("status") != "active":
        return None
    owner = flow.get("creator_id") or ""
    if owner and owner == task["userid"]:
        # §10#85：发起人自己欠自己的活，没有可处置的对象 —— 只保留逾期提醒
        logger.info("collab: task %s overdue but the owner is the assignee; "
                    "reminder only", task["id"])
        return None
    from config import conf

    # 升级收件人 = 发起人 + 配置的管理员 userid。此前用字面量 "session_admin"
    # 占位是错的：Web 管理员的 session 身份不是企微 userid，真实环境下这条推送
    # 根本发不出去，而且会把"已通知管理员"记成事实（§13.9 / 决策 53）。
    admins = [u for u in (conf().get("collab_admin_userids") or []) if u]
    targets = [u for u in dict.fromkeys([owner, *admins])
               if u and u != task["userid"]]
    if not targets:
        return None
    store.update_task(task["id"], escalate_at=stamp)
    return {
        "kind": "task.escalate",
        "task_id": task["id"],
        "flow_id": task["flow_id"],
        "node_id": task["node_id"],
        "userids": list(dict.fromkeys(targets)),
        "deadline": deadline,
        "overdue_ms": stamp - deadline,
        "phase": "escalate_at",
        "owner": owner,
    }


def node_flags(tasks: Sequence[Dict[str, Any]],
               now: Optional[int] = None) -> Dict[str, int]:
    """``🔴 逾期 N`` / ``🟡 临期`` per node, for the tree (§13.11).

    Response-side lateness deliberately does **not** set 🟡: that icon means
    "处理临期" and nothing else, so one marker never carries two meanings.
    """
    stamp = now if now is not None else store.now_ms()
    overdue = soon = 0
    for task in tasks:
        state = task_state(task, stamp)
        if state in (HANDLE_OVERDUE, RESPONSE_OVERDUE):
            overdue += 1
        elif state == DOING_SOON:
            soon += 1
    return {"overdue": overdue, "soon": soon, "has_overdue": int(overdue > 0),
            "has_soon": int(soon > 0)}
