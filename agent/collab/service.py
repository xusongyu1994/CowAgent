"""Business rules for collaboration flows: who may do what, and one entry per action.

Two rules shape the whole module:

1. **Visibility is flow-level, editing is node-level** (§6.1). A flow member sees
   the entire tree; whether they may *write* to a node is a separate question
   answered by :func:`_collab_node_can_edit`.
2. **Exactly one place decides** (§4 决策 30). Every write goes through this
   module — the HTTP layer never calls the store directly — so permissions,
   archive-read-only and the operation log cannot drift apart per endpoint.

Permission checks raise rather than return booleans, because each one maps to a
different HTTP answer: not a member is 404 (probing must not distinguish "no such
flow" from "not yours"), a member without edit rights is 403, and an archived
flow is 403 with its own message (§10#46).
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Sequence

from common.log import logger

from agent.collab import files, sla, store
from agent.collab.errors import (
    Archived, BadExtension, CollabError, Conflict, FileTooLarge, Forbidden,
    Invalid, NotVisible, QuotaExceeded,
)
from agent.collab.reads import (
    _collab_is_admin, effective_deadline, is_open, task_state,
    visible_flow_ids,
)

RECALL_WINDOW_MS = 2 * 60 * 1000       # own message can be recalled within 2 min (§4 决策 19)


# --- errors ------------------------------------------------------------------
# The types live in ``agent.collab.errors`` so the file layer can raise the same
# ones without importing this module. They are imported above and reached as
# ``service.NotVisible`` & co. by the HTTP layer and the tests.


# --- notification seam -------------------------------------------------------

_notifier: Any = None


def register_notifier(fn) -> None:
    """Wire the push layer (B6). A seam, so the rules stay testable on their own."""
    global _notifier
    _notifier = fn


def _emit(kind: str, **payload) -> None:
    """Fire-and-forget notification hook; never breaks the business write.

    Notifications are an accelerator, not the record (§9): a failure here must
    not roll back the discussion the user just posted.
    """
    global _notifier
    if _notifier is None:
        try:
            from agent.collab import notify as notify_module

            _notifier = notify_module.dispatch
        except Exception:
            _notifier = False
    if not _notifier:
        return
    try:
        _notifier(kind, **payload)
    except Exception:                       # pragma: no cover - defensive
        logger.exception("collab: notification %s failed", kind)


# --- the five permission functions (§6.4) ------------------------------------


def _collab_can_view_flow(flow: Optional[Dict[str, Any]], userid: str) -> bool:
    """Admins see everything; everyone else needs a ``flow_members`` row."""
    if not flow or not userid:
        return False
    if _collab_is_admin(userid):
        return True
    return store.is_flow_member(flow["id"], userid)


def _collab_node_can_edit(flow: Optional[Dict[str, Any]],
                          node: Optional[Dict[str, Any]], userid: str) -> bool:
    """Edit rights on one node.

    Admins bypass; then the flow owner; then whoever created the node; then the
    node's own members. Note this says nothing about ``flow.status`` — the
    archive guard is applied separately so every caller gets the same message.
    """
    if not flow or not node or not userid:
        return False
    if _collab_is_admin(userid):
        return True
    if flow.get("creator_id") == userid:
        return True
    if node.get("creator_id") == userid:
        return True
    return store.is_node_member(node["id"], userid)


def _collab_file_can_delete(flow: Optional[Dict[str, Any]],
                            file: Optional[Dict[str, Any]], userid: str) -> bool:
    """Soft delete = uploader or flow owner, and only while the flow is active."""
    if not flow or not file or not userid:
        return False
    if flow.get("status") != "active":
        return False
    if _collab_is_admin(userid) or flow.get("creator_id") == userid:
        return True
    return file.get("userid") == userid


def _collab_file_can_purge(flow: Optional[Dict[str, Any]],
                           file: Optional[Dict[str, Any]], userid: str) -> bool:
    """Permanent deletion is the owner's alone (§4 决策 7.3), admin aside."""
    if not flow or not userid or flow.get("status") != "active":
        return False
    return _collab_is_admin(userid) or flow.get("creator_id") == userid


def _collab_can_delete_message(flow: Optional[Dict[str, Any]],
                               node: Optional[Dict[str, Any]],
                               message: Optional[Dict[str, Any]], userid: str,
                               now: Optional[int] = None) -> bool:
    """Delete a discussion entry, or recall one's own inside the window.

    A node member (or the owner, or an admin) may delete anything on that node —
    that is how a wrong or sensitive remark gets cleaned up. The two-minute
    window is the narrower right the *author* has on a node they no longer can
    edit; it never widens anyone's reach beyond their own messages.
    """
    if not flow or not message or not userid:
        return False
    if flow.get("status") != "active":
        return False
    if _collab_is_admin(userid) or flow.get("creator_id") == userid:
        return True
    if node is not None and store.is_node_member(node["id"], userid):
        return True
    if message.get("userid") != userid:
        return False
    stamp = now if now is not None else store.now_ms()
    return (stamp - int(message.get("created_at") or 0)) <= RECALL_WINDOW_MS


def _collab_can_owner_act(flow: Optional[Dict[str, Any]], userid: str) -> bool:
    """The owner-only operations: archive, rename flow, remove member, 处置任务."""
    if not flow or not userid:
        return False
    return _collab_is_admin(userid) or flow.get("creator_id") == userid


def _collab_can_invite(node: Optional[Dict[str, Any]], flow: Optional[Dict[str, Any]],
                       userid: str) -> bool:
    """Inviting is a node-level right: you pull people into a node you can edit."""
    return _collab_node_can_edit(flow, node, userid)


# --- guards ------------------------------------------------------------------


def _flow_or_404(flow_id: str, userid: str) -> Dict[str, Any]:
    flow = store.get_flow(flow_id)
    if flow is None or not _collab_can_view_flow(flow, userid):
        # 404, not 403: a non-member must not be able to tell a flow exists.
        raise NotVisible("流程不存在或你无权查看")
    return flow


def _node_or_404(flow: Dict[str, Any], node_id: str) -> Dict[str, Any]:
    node = store.get_node(node_id)
    if node is None or node["flow_id"] != flow["id"]:
        raise NotVisible("节点不存在")
    return node


def _require_writable(flow: Dict[str, Any]) -> None:
    """Archived flows are read-only for *every* writer, admin included (§10#46).

    Called at the top of every write path: the content writes (discussion,
    upload, delete, restore, purge) are exactly the ones that were missing this
    guard before v0.29, and the front end hides their entry points for the same
    reason.
    """
    if flow.get("status") != "active":
        raise Archived("流程已归档（只读）：内容可查看与下载，不能修改")


def _require_node_edit(flow: Dict[str, Any], node: Dict[str, Any], userid: str) -> None:
    _require_writable(flow)
    if not _collab_node_can_edit(flow, node, userid):
        raise Forbidden("你对该节点只读，无法修改")


def _require_owner(flow: Dict[str, Any], userid: str, what: str = "该操作") -> None:
    """Who may do this — deliberately silent about the archive state.

    Kept separate from :func:`_require_writable` because un-archiving has to stay
    reachable *while* the flow is archived: folding the two together makes the
    read-only state a trap the owner cannot undo.
    """
    if not _collab_can_owner_act(flow, userid):
        raise Forbidden(f"{what}仅流程发起人或管理员可用")


def _require_owner_and_writable(flow: Dict[str, Any], userid: str,
                                what: str = "该操作") -> None:
    """Owner-only **and** not archived: for writes that change existing content."""
    _require_writable(flow)
    _require_owner(flow, userid, what)


def _can_edit_now(flow: Dict[str, Any], node: Dict[str, Any], userid: str) -> bool:
    """What a view should report: edit rights *and* a writable flow, as one flag.

    The API answers "can you edit this node right now"; making the client combine
    two booleans is how "archived but the button is still there" bugs start.
    """
    return flow.get("status") == "active" and _collab_node_can_edit(flow, node, userid)


# --- reads -------------------------------------------------------------------


def list_flows(userid: str, include_archived: bool = True,
               query: str = "") -> List[Dict[str, Any]]:
    """The left column: flows this user is in, newest activity first.

    Admins get every flow (they are a super-member, §4 决策 17), so the admin
    view is not "all flows ever" for a regular user by accident.
    """
    flows = store.list_flows(
        userid=None if _collab_is_admin(userid) else userid,
        include_archived=include_archived,
        query=query,
    )
    for flow in flows:
        flow["my_role"] = (
            "admin" if _collab_is_admin(userid)
            else ("owner" if flow["creator_id"] == userid else "member")
        )
        flow["can_owner_act"] = _collab_can_owner_act(flow, userid)
    return flows


def flow_stats(flow_id: str, userid: str) -> Dict[str, int]:
    """§8.2 流程设置弹层的统计（节点 / 成员 / 完成度 / 未完成任务）。

    Computed here rather than in the browser because the archive confirmation has
    to *say* "将关闭 N 个未完成任务（其中你的 N 个）" (§0.15#4) — the client
    counting nodes and members on its own is how the sentence and the truth drift
    apart. ``archived_closed`` feeds the un-archive copy ("将恢复 N 个…").
    """
    nodes = store.list_nodes(flow_id)
    tasks = store.list_tasks(flow_id=flow_id)
    open_tasks = [t for t in tasks if not t["closed_at"] and not t["done_at"]]
    done = [n for n in nodes if n["status"] in ("done", "closed")]
    return {
        "nodes": len(nodes),
        "members": len(store.list_flow_members(flow_id)),
        "done_nodes": len(done),
        "percent": int(round(len(done) * 100.0 / len(nodes))) if nodes else 0,
        "open_tasks": len(open_tasks),
        "my_open_tasks": len([t for t in open_tasks if t["userid"] == userid]),
        "archived_closed": len([t for t in tasks
                                if t["closed_reason"] == "flow_archived"]),
    }


def flow_detail(flow_id: str, userid: str) -> Dict[str, Any]:
    """Flow + nested tree + members, with per-node flags the UI renders.

    ``can_edit`` per node is computed here rather than in the browser: the
    client hiding a button is a convenience, the server refusing the call is the
    rule, and both should read the same boolean.
    """
    flow = _flow_or_404(flow_id, userid)
    nodes = store.list_nodes(flow_id)
    for node in nodes:
        node["can_edit"] = _can_edit_now(flow, node, userid)
        node["members"] = store.list_node_members(node["id"])
    return {
        "flow": flow,
        "tree": store.build_tree(nodes),
        "nodes": nodes,
        "members": store.list_flow_members(flow_id),
        "writable": flow["status"] == "active",
        "my_role": (
            "admin" if _collab_is_admin(userid)
            else ("owner" if flow["creator_id"] == userid else "member")
        ),
        "can_owner_act": _collab_can_owner_act(flow, userid),
        # §8.2 流程设置弹层的统计（口径在后端一处，见 flow_stats）
        "stats": flow_stats(flow_id, userid),
    }


def node_detail(flow_id: str, node_id: str, userid: str,
                message_limit: int = 200) -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    messages = store.list_messages(node_id)[-message_limit:]
    return {
        "flow": flow,
        "node": node,
        "members": store.list_node_members(node_id),
        "messages": messages,
        "results": store.list_files(flow_ids=[flow_id], node_id=node_id, kind="result"),
        "attachments": store.list_files(flow_ids=[flow_id], node_id=node_id,
                                        kind="discussion"),
        "can_edit": _can_edit_now(flow, node, userid),
        "writable": flow["status"] == "active",
    }


def list_events(flow_id: str, userid: str, node_id: str = "",
                limit: int = 200) -> List[Dict[str, Any]]:
    """The operation log is visible to every flow member (§4 决策 83)."""
    _flow_or_404(flow_id, userid)
    return store.list_events(flow_id, node_id=node_id, limit=limit)


# --- flows -------------------------------------------------------------------


def create_flow(userid: str, title: str, description: str = "", root_title: str = "",
                member_ids: Iterable[str] = (), names: Optional[Dict[str, str]] = None,
                notify: bool = True) -> Dict[str, Any]:
    """Anyone authenticated may start a flow (§4 决策 15); the menu controls entry.

    The creator is a member with the ``owner`` role from the first write, so no
    permission check has to special-case "the flow that has no members yet".
    """
    title = (title or "").strip()
    if not title:
        raise Invalid("流程名称不能为空")
    names = names or {}
    made = store.create_flow(
        title=title,
        creator_id=userid,
        creator_name=names.get(userid, ""),
        description=description,
        root_title=root_title or title,
        member_ids=member_ids,
    )
    if notify and member_ids:
        for uid in member_ids:
            if uid != userid:
                _emit("member.add", flow_id=made["flow_id"], node_id=made["root_node_id"],
                      userids=[uid], actor=userid, first=True)
    return made


def rename_flow(userid: str, flow_id: str, title: str,
                name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    _require_owner_and_writable(flow, userid, "流程改名")
    return store.rename_flow(flow_id, title, userid, name)


def archive_flow(userid: str, flow_id: str, name: str = "") -> Dict[str, Any]:
    """Archive = a reversible read-only end state (§4 决策 14 / 79).

    Closing every open task in the same transaction is the point: otherwise the
    flow is "done" while people still carry overdue work on it.
    """
    flow = _flow_or_404(flow_id, userid)
    _require_owner(flow, userid, "归档")
    if flow["status"] == "archived":
        return flow
    with store.transaction() as conn:
        store.update_flow(flow_id, status="archived")
        closed = store.close_flow_open_tasks(flow_id, "flow_archived")
        store.clear_flow_reads(flow_id)
        store.add_event(conn, flow_id, "", userid, name, "flow.archive",
                        {"closed_tasks": len(closed)})
    _emit("flow.archive", flow_id=flow_id, actor=userid)
    return store.require_flow(flow_id)


def unarchive_flow(userid: str, flow_id: str, name: str = "") -> Dict[str, Any]:
    """Un-archive restores **only** the tasks the archive closed (§4 决策 79).

    Anything closed for another reason (handover, reassignment, removal) stays
    closed: those closures were facts about the work, not about the archive.
    Unread cursors are deliberately *not* restored either.
    """
    flow = _flow_or_404(flow_id, userid)
    _require_owner(flow, userid, "取消归档")
    if flow["status"] == "active":
        return flow
    with store.transaction() as conn:
        store.update_flow(flow_id, status="active")
        reopened = store.reopen_archived_tasks(flow_id)
        store.add_event(conn, flow_id, "", userid, name, "flow.unarchive",
                        {"reopened_tasks": len(reopened)})
    return store.require_flow(flow_id)


# --- nodes -------------------------------------------------------------------


def create_node(userid: str, flow_id: str, parent_id: str, title: str,
                description: str = "", name: str = "") -> Dict[str, Any]:
    """Add a node under the parent the caller can edit (§8.1 下延).

    A top-level node (empty ``parent_id``) requires owner/admin rights, since
    there is no parent whose rights could be inherited; that is the same rule
    the tree renders as "＋ 添加顶层节点".
    """
    flow = _flow_or_404(flow_id, userid)
    title = (title or "").strip()
    if not title:
        raise Invalid("节点名称不能为空")
    if parent_id:
        parent = _node_or_404(flow, parent_id)
        _require_node_edit(flow, parent, userid)
    else:
        _require_owner_and_writable(flow, userid, "新建顶层节点")
    node = store.create_node(flow_id, parent_id, title, userid,
                             creator_name=name, description=description)
    return node


def rename_node(userid: str, flow_id: str, node_id: str, title: str,
                name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    title = (title or "").strip()
    if not title:
        raise Invalid("节点名称不能为空")
    with store.transaction() as conn:
        store.update_node(node_id, title=title)
        store.add_event(conn, flow_id, node_id, userid, name, "node.rename",
                        {"from": node["title"], "to": title})
    return store.require_node(node_id)


def describe_node(userid: str, flow_id: str, node_id: str, description: str,
                  name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    with store.transaction() as conn:
        store.update_node(node_id, description=description or "")
        store.add_event(conn, flow_id, node_id, userid, name, "node.desc", {})
    return store.require_node(node_id)


def set_node_status(userid: str, flow_id: str, node_id: str, status: str,
                    name: str = "") -> Dict[str, Any]:
    """Move a node's status, closing its open tasks when it reaches a终态.

    ``done`` / ``closed`` close the node's tasks in the same transaction (§13.14):
    a "finished" node that still holds someone's overdue task is a contradiction.
    Switching back does **not** revive them — the closure was a real event, and
    reviving tasks would put two owners back on the same work.
    """
    if status not in store.NODE_STATUSES:
        raise Invalid(f"未知的节点状态：{status}")
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    if node["status"] == status:
        return node
    reason = {"done": "node_done", "closed": "node_closed"}.get(status, "")
    with store.transaction() as conn:
        store.update_node(node_id, status=status)
        closed = store.close_open_tasks(node_id, reason) if reason else []
        store.add_event(conn, flow_id, node_id, userid, name, "node.status",
                        {"from": node["status"], "to": status,
                         "closed_tasks": len(closed)})
    if closed:
        for task in closed:
            _emit("task.node_closed", flow_id=flow_id, node_id=node_id,
                  task_ids=[task], reason=reason)
    return store.require_node(node_id)


def delete_node(userid: str, flow_id: str, node_id: str, name: str = "") -> Dict[str, int]:
    """Cascade-delete a subtree: only the node's creator or the flow owner (§4 决策 13).

    A member with edit rights on the node is *not* enough — deleting removes
    other people's contributions — so this is checked against the node's creator
    and the flow owner only. Files survive in the recycle bin.
    """
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_writable(flow)
    allowed = (_collab_is_admin(userid) or flow["creator_id"] == userid
               or node["creator_id"] == userid)
    if not allowed:
        raise Forbidden("只有节点创建者或流程发起人可以删除节点")
    stats = store.node_delete_stats(flow_id, node_id)
    store.delete_subtree(flow_id, node_id, userid, name)
    return stats


# --- members -----------------------------------------------------------------


def invite(userid: str, flow_id: str, node_id: str, userids: Sequence[str],
           respond_deadline: int = 0, names: Optional[Dict[str, str]] = None,
           notify: bool = True) -> Dict[str, Any]:
    """Pull people into a node: membership + edit rights + a task, atomically.

    All three, because each subset is broken in its own way: without the flow
    row they cannot see the tree, without the node row they cannot write, and
    without the task nobody ever owed a response (§13.1 "拉进来立即有权限").
    """
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    if not _collab_can_invite(node, flow, userid):
        raise Forbidden("你对该节点只读，无法邀请成员")
    _require_writable(flow)
    names = names or {}
    # The UI sends a preset key ("4h"), the schema stores epoch-ms: converting here
    # keeps ``store`` honest about units instead of teaching it to guess (§13.5).
    deadline = sla.parse_preset(respond_deadline, sla.PRESET_RESPOND) \
        if respond_deadline not in (None, "") else 0
    added: List[str] = []
    assigned: List[str] = []
    with store.transaction() as conn:
        for uid in dict.fromkeys(userids):
            if not uid:
                continue
            if store.is_node_member(node_id, uid) and store.is_flow_member(flow_id, uid):
                # Already inside: the *membership* needs nothing, but the intent of
                # "拉人" is still "给他派活" — this is the only way to hand work to an
                # existing member, and §13.6 requires the active/terminal reuse rule
                # to apply here exactly as it does for handover and reassignment.
                assigned.append(uid)
                continue
            store._insert_flow_member(conn, flow_id, uid, names.get(uid, ""),
                                      invited_by=userid)
            store._insert_node_member(conn, node_id, uid, names.get(uid, ""),
                                      invited_by=userid)
            added.append(uid)
            assigned.append(uid)
        if added:
            store.add_event(conn, flow_id, node_id, userid, names.get(userid, ""),
                            "member.add", {"userids": added, "count": len(added)})
    for uid in dict.fromkeys(assigned):
        store.upsert_task(flow_id, node_id, uid, userid, deadline)
    if notify and added:
        _emit("member.add", flow_id=flow_id, node_id=node_id, userids=added,
              actor=userid, respond_deadline=respond_deadline)
    return {"added": added, "members": store.list_node_members(node_id)}


def remove_node_member(userid: str, flow_id: str, node_id: str, target: str,
                       name: str = "") -> None:
    """Node-level removal: they keep seeing the tree, they lose the edit rights."""
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    if not _collab_node_can_edit(flow, node, userid):
        raise Forbidden("你对该节点只读，无法移出成员")
    _require_writable(flow)
    if target == flow["creator_id"] and not _collab_is_admin(userid):
        raise Forbidden("不能移出流程发起人")
    store.remove_node_member(node_id, target)


def remove_flow_member(userid: str, flow_id: str, target: str,
                       name: str = "") -> Dict[str, Any]:
    """Remove someone from the flow entirely (owner/admin only, §6.2).

    Clearing the unread cursor and closing their open tasks happens with the
    membership delete (§6.2): a removed person must not keep inflating the
    overdue list, and the badge must not keep counting a flow they cannot open.

    Returns the tasks that had to be closed, because §8.9#9 wants the caller to
    be able to *say* how many — "已移出 张三，并关闭其 2 项未完成任务" is a very
    different message from a silent row disappearing, and only this layer knows
    the number.
    """
    flow = _flow_or_404(flow_id, userid)
    _require_owner_and_writable(flow, userid, "移出流程成员")
    if target == flow["creator_id"]:
        raise Forbidden("不能移出流程发起人")
    pending = [t["id"] for t in store.list_tasks(flow_id=flow_id)
               if t["userid"] == target and not t["closed_at"] and not t["done_at"]]
    with store.transaction() as conn:
        store.remove_flow_member(flow_id, target)
        store.add_event(conn, flow_id, "", userid, name, "member.remove",
                        {"userid": target, "closed_tasks": len(pending)})
    _emit("member.remove", flow_id=flow_id, userids=[target], actor=userid)
    return {"removed": target, "closed_tasks": pending}


# --- discussions -------------------------------------------------------------


def post_message(userid: str, flow_id: str, node_id: str, content: str,
                 parent_id: str = "", target_file: str = "",
                 mentions: Iterable[str] = (), name: str = "",
                 attachments: Optional[Sequence[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Post a discussion entry or an annotation.

    Posting is also the implicit "response" (§13.1): the caller of the task flow
    decides what counts as substance, so this function only records content and
    leaves ``responded_at`` to :mod:`agent.collab.sla`.
    """
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    text = (content or "").strip()
    if not text and not attachments:
        raise Invalid("内容不能为空")
    fids: List[str] = []
    if attachments:
        for item in attachments:
            row = store.add_file_with_name(
                flow_id=flow_id, node_id=node_id, kind="discussion",
                orig_name=item.get("orig_name") or "附件",
                ext=item.get("ext") or "", size=item.get("size") or 0,
                userid=userid, name_of_user=name, mime=item.get("mime") or "",
                node_title=node["title"],
            )
            fids.append(row["id"])
    message = store.add_message(
        flow_id=flow_id, node_id=node_id, userid=userid, content=text, name=name,
        parent_id=parent_id, target_file=target_file, mentions=list(mentions),
    )
    # 打点：正文有实质内容或带了附件才算「已响应」（§10#79；纯表情不算）
    stamped = sla.respond_implicitly(
        userid, flow_id, node_id, substantive=sla.is_substantive(text, len(fids)))
    if mentions:
        _emit("mention", flow_id=flow_id, node_id=node_id, userids=list(mentions),
              actor=userid, message_id=message["id"], text=text)
    return {"message": message, "file_ids": fids, "task": stamped,
            "need_handle": bool(stamped and not stamped["handle_deadline"])}


def delete_message(userid: str, flow_id: str, node_id: str, message_id: str,
                   name: str = "") -> Dict[str, Any]:
    """Withdraw or delete a discussion entry (rules in §6.6)."""
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    message = store.require_message(message_id)
    if message["node_id"] != node_id:
        raise NotVisible("讨论不存在")
    if not _collab_can_delete_message(flow, node, message, userid):
        raise Forbidden("你不能删除这条讨论")
    own = message["userid"] == userid
    with store.transaction() as conn:
        store.soft_delete_message(message_id, userid)
        store.add_event(conn, flow_id, node_id, userid, name,
                        "message.recall" if own else "message.delete",
                        {"message_id": message_id, "author": message["userid"]})
    return store.require_message(message_id)


def set_result_note(userid: str, flow_id: str, node_id: str, note: str,
                    name: str = "") -> Dict[str, Any]:
    """Edit a node's conclusion note directly (§5.9 reverse direction)."""
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    with store.transaction() as conn:
        store.update_node(node_id, result_note=(note or "").strip())
        store.add_event(conn, flow_id, node_id, userid, name, "node.desc",
                        {"result_note": (note or "").strip()})
    return store.require_node(node_id)


# --- files -------------------------------------------------------------------


def delete_file(userid: str, flow_id: str, file_id: str, name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    row = store.require_file(file_id)
    if row["flow_id"] != flow_id:
        raise NotVisible("文件不存在")
    _require_writable(flow)
    if not _collab_file_can_delete(flow, row, userid):
        raise Forbidden("你没有删除该文件的权限")
    return store.soft_delete_file(file_id, userid, name)


def restore_file(userid: str, flow_id: str, file_id: str, name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    row = store.require_file(file_id)
    if row["flow_id"] != flow_id:
        raise NotVisible("文件不存在")
    # Restoring puts a file back under a node, so it is a node-level write.
    node = store.get_node(row["node_id"])
    if node is None:
        raise NotVisible("文件所在节点已删除")
    _require_node_edit(flow, node, userid)
    return store.restore_file(file_id, userid, name)


def upload_file(userid: str, flow_id: str, node_id: str, filename: str,
                chunks: Iterable[bytes], kind: str = "result",
                declared_size: int = 0, name: str = "",
                message_id: str = "") -> Dict[str, Any]:
    """Accept one uploaded file onto a node (§5.4).

    Order matters: identity and edit rights first, then the extension / size /
    quota pre-checks inside ``files.save_upload``. A file is content *on a node*,
    so being a flow member is not enough — the same rule as posting a discussion.
    """
    if kind not in store.FILE_KINDS:
        raise Invalid(f"未知的文件类型：{kind}")
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    row = files.save_upload(
        flow_id=flow_id, node_id=node_id, kind=kind, filename=filename,
        chunks=chunks, userid=userid, name_of_user=name, node_title=node["title"],
        message_id=message_id, declared_size=declared_size,
    )
    with store.transaction() as conn:
        store.add_event(conn, flow_id, node_id, userid, name, "file.upload",
                        {"file": row["display_name"], "kind": kind,
                         "size": row["size"]})
    if kind == "result":
        _emit("file.result", flow_id=flow_id, node_id=node_id, actor=userid,
              file=row["display_name"])
    # 传附件 / 阶段结果同样算响应打点（§10#79）
    sla.respond_implicitly(userid, flow_id, node_id, substantive=True)
    return row


def purge_file(userid: str, flow_id: str, file_id: str, name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    row = store.require_file(file_id)
    if row["flow_id"] != flow_id:
        raise NotVisible("文件不存在")
    _require_writable(flow)
    if not _collab_file_can_purge(flow, row, userid):
        raise Forbidden("只有流程发起人可以彻底删除文件")
    purged = store.purge_file(file_id, userid, name)
    # Row first, bytes second: an orphan on disk can be cleaned by hand, while a
    # row pointing at nothing would break download and export (§5.5).
    files.purge_file(purged)
    return purged


def clear_trash(userid: str, flow_id: str, name: str = "") -> List[Dict[str, Any]]:
    """Empty one flow's recycle bin (owner/admin, §4 决策 23)."""
    flow = _flow_or_404(flow_id, userid)
    _require_owner_and_writable(flow, userid, "清空回收站")
    rows = store.purge_trash([flow_id], actor_id=userid, actor_name=name)
    for row in rows:
        files.purge_file(row)
    return rows


def trash_view(userid: str, flow_id: str) -> List[Dict[str, Any]]:
    """Recycle bin rows with the "剩余天数" the file tab shows (§8.4)."""
    _flow_or_404(flow_id, userid)
    return files.trash_view(flow_id)


def retention_sweep(now: Optional[int] = None) -> int:
    """Scheduler entry: physically drop recycle-bin files past retention (§5.5).

    Deliberately without a permission check or a request context — this is the
    system cleaning up after itself, and it has to keep working while nobody is
    logged in.
    """
    return files.purge_expired(now=now)


def mark_current_file(userid: str, flow_id: str, node_id: str, file_id: str,
                      name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_node_edit(flow, node, userid)
    return store.set_current_file(flow_id, node_id, file_id, userid, name)


# §8.4 排序与时间范围：接口层拿这两个白名单做校验（未知值 → 400）。
# 静默降级比报错更坏 —— 用户会以为筛过了。
FILE_SORTS = tuple(store.FILE_SORTS)
FILE_TIME_RANGES = {"7d": 7, "30d": 30, "90d": 90}


def list_files(userid: str, flow_ids: Optional[Sequence[str]] = None,
               node_id: str = "", kind: str = "", uploader: str = "",
               query: str = "", trash: bool = False, sort: str = "time_desc",
               time_range: str = "", limit: int = 200,
               offset: int = 0) -> List[Dict[str, Any]]:
    """The file views: node / one flow / every flow this user can see (§8.4).

    ``flow_ids`` is narrowed to what the caller may actually see *here*, not by
    the caller: a cross-flow search must not be able to widen its own scope.
    """
    if flow_ids is None:
        flow_ids = visible_flow_ids(userid)
    else:
        allowed = set(visible_flow_ids(userid))
        flow_ids = [fid for fid in flow_ids if fid in allowed]
    days = FILE_TIME_RANGES.get(time_range or "", 0)
    since = store.now_ms() - days * 86400000 if days else 0
    if trash:
        return store.trash_rows(flow_ids, node_id=node_id, kind=kind,
                               userid=uploader, query=query, since=since, sort=sort)
    return store.list_files(flow_ids=flow_ids, node_id=node_id, kind=kind,
                            userid=uploader, query=query, limit=limit, offset=offset,
                            sort=sort, since=since)


# --- unread ------------------------------------------------------------------


def mark_read(userid: str, flow_id: str, node_id: str) -> int:
    """Move the unread cursor to the node's newest message (§5.7).

    Only an explicit open calls this: the node a flow lands on by default must
    not be marked read, or the badge clears itself before anyone looks.
    """
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    ts = store.newest_message_at(node["id"])
    if ts:
        store.set_last_read(flow["id"], userid, ts)
    return ts


def unread_for(userid: str, flow_id: str) -> int:
    """Messages newer than this user's cursor, excluding their own.

    Admins read 0 by definition (§4 决策 18): they are a super-member, not a
    participant, so a badge on every flow would be noise.
    """
    if _collab_is_admin(userid):
        return 0
    flow = store.get_flow(flow_id)
    if flow is None or not store.is_flow_member(flow_id, userid):
        return 0
    last = store.get_last_read(flow_id, userid)
    rows = store._rows(
        store.connection(),
        "SELECT COUNT(*) AS n FROM messages WHERE flow_id=? AND deleted_at = 0"
        " AND created_at > ? AND userid != ?",
        (flow_id, last, userid),
    )
    return int(rows[0]["n"]) if rows else 0


# --- helpers used by the HTTP layer ------------------------------------------


# --- deadline, handoff and owner actions (delegated to ``sla``) --------------
# The rules live in ``agent.collab.sla``; these wrappers exist so the HTTP layer
# has one import surface, and so the visibility check happens where every other
# read check happens. A non-member gets 404 — never a 403 that would confirm the
# task exists (§14「权限测试」).


def _task_or_404(task_id: str, userid: str) -> Dict[str, Any]:
    task = store.get_task(task_id)
    if task is None:
        raise NotVisible("任务不存在")
    flow = store.get_flow(task["flow_id"])
    if flow is None or not _collab_can_view_flow(flow, userid):
        raise NotVisible("任务不存在")
    return task


def task_view(userid: str, flow_id: str, node_id: str) -> Dict[str, Any]:
    """The node's task block, with the two visibility tiers of §13.4 / §13.11.

    ``谁 / 什么状态 / 截止时间`` is visible to every flow member — that is what makes
    the tree readable. ``已改期 N 次 + 理由`` is narrower (本人 / 派活人 / 发起人 /
    管理员 / 该节点成员): it records somebody's reasons, and only the people those
    reasons affect need to read them.
    """
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    tasks = store.list_tasks(flow_id=flow_id, node_id=node_id)
    # 任务表只有 userid（姓名是流程成员属性，不重复落库）
    names = {m["userid"]: m["name"] for m in store.list_flow_members(flow_id)}
    wide = (_collab_is_admin(userid) or flow["creator_id"] == userid
            or store.is_node_member(node_id, userid))
    now = store.now_ms()
    items: List[Dict[str, Any]] = []
    counts = {"total": len(tasks), "open": 0, "done": 0, "overdue": 0}
    for task in tasks:
        state = task_state(task, now)
        item = {key: task[key] for key in (
            "id", "userid", "respond_deadline", "responded_at",
            "handle_deadline", "done_at", "handover_to", "handover_at",
            "assigned_by", "assigned_at", "closed_at", "closed_reason")}
        item["name"] = names.get(task["userid"], "")
        item["state"] = state
        item["effective_deadline"] = effective_deadline(task)
        if wide or task["userid"] == userid or task["assigned_by"] == userid:
            item["changes"] = store.list_task_changes(task["id"])
            item["change_count"] = len(item["changes"])
        items.append(item)
        if task["done_at"]:
            counts["done"] += 1
        elif not task["closed_at"]:
            counts["open"] += 1
            if state == "handle_overdue":
                counts["overdue"] += 1
    summary = (f"{counts['total']} 人 · {counts['done']} 人已完成"
               f" · {counts['overdue']} 人逾期") if counts["total"] else ""
    return {"tasks": items, "summary": summary, "counts": counts,
            "can_see_changes": wide}


def handover_options(userid: str, flow_id: str, node_id: str) -> Dict[str, Any]:
    """Candidate next nodes + the 「还有 N 位成员未完成」 warning (§13.6)."""
    flow = _flow_or_404(flow_id, userid)
    node = _node_or_404(flow, node_id)
    _require_writable(flow)
    others = [t for t in store.list_tasks(flow_id=flow_id, node_id=node_id)
              if is_open(t) and t["userid"] != userid]
    names = {m["userid"]: m["name"] for m in store.list_flow_members(flow_id)}
    return {
        "targets": sla.handover_targets(flow_id, node_id),
        "owners": store.list_flow_members(flow_id),
        "unfinished": [{"userid": t["userid"],
                        "name": names.get(t["userid"], "")} for t in others],
        "presets": list(sla.PRESET_RESPOND.keys()),
    }


def respond_task(userid: str, flow_id: str, node_id: str,
                 name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    _require_writable(flow)
    return sla.respond(userid, flow_id, node_id, name)


def set_my_handle_deadline(userid: str, flow_id: str, node_id: str,
                           deadline: Any, name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    _require_writable(flow)
    return sla.set_handle_deadline(userid, flow_id, node_id, deadline, name)


def reschedule_task(userid: str, flow_id: str, node_id: str, deadline: Any,
                    reason: str, name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    _require_writable(flow)
    return sla.reschedule(userid, flow_id, node_id, deadline, reason, name)


def handover_task(userid: str, flow_id: str, node_id: str, mode: str = "existing",
                  target_node_id: str = "", new_title: str = "", owner: str = "",
                  respond_deadline: Any = None, name: str = "") -> Dict[str, Any]:
    flow = _flow_or_404(flow_id, userid)
    _require_writable(flow)
    return sla.handover(userid, flow_id, node_id, mode=mode,
                        target_node_id=target_node_id, new_title=new_title,
                        owner=owner, respond_deadline=respond_deadline, name=name)


def nudge_task(userid: str, task_id: str, name: str = "") -> Dict[str, Any]:
    _task_or_404(task_id, userid)
    return sla.owner_nudge(userid, task_id, name)


def reassign_task(userid: str, task_id: str, target: str, name: str = "",
                  respond_deadline: Any = None) -> Dict[str, Any]:
    _task_or_404(task_id, userid)
    return sla.owner_reassign(userid, task_id, target, name, respond_deadline)


def close_task(userid: str, task_id: str, name: str = "",
               reason: str = "") -> Dict[str, Any]:
    _task_or_404(task_id, userid)
    return sla.owner_close(userid, task_id, name, reason)


def parse_json_list(raw: Any) -> List[str]:
    """Accept a JSON array, a list, or a comma/space separated string."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x).strip()]
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                return [str(x) for x in json.loads(text)]
            except ValueError:
                return []
        return [p for p in text.replace(",", " ").split() if p]
    return []
