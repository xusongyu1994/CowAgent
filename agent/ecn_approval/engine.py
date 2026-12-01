"""Approval engine for ECN: create → advance → agree/reject/return → assign.

Everything that decides *who may do what* and *what happens next* lives here; the
HTTP layer only parses and serialises. The template is the source of truth for
nodes, fields and policies, so adding a node never means editing this module.

Execution model (方案 §5.11): nodes are laid out in parallel rows but **run
strictly one at a time** in ``(row, template order)``. That is why ``n_cust`` runs
before ``ap2`` on the same row, and why a skipped optional node never holds up the
flow.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from common.log import logger

from agent.ecn_approval import notify as ecn_notify
from agent.ecn_approval import store, templates
from agent.ecn_approval import files as ecn_files
from agent.ecn_approval.errors import (
    Conflict, FieldInvalid, Forbidden, Invalid, NotVisible, QuotaExceeded,
)

# --- identities ---------------------------------------------------------------


def is_admin(userid: str) -> bool:
    """Web admin (``session_`` prefix) or a configured business admin."""
    if not userid:
        return False
    try:
        from common.permission_checker import _is_admin_user

        if _is_admin_user(userid):
            return True
    except Exception:                              # pragma: no cover - optional
        pass
    from config import conf

    return userid in (conf().get("ecn_admin_userids") or [])


def _roles() -> Dict[str, str]:
    try:
        return templates.roles()
    except Exception:                              # pragma: no cover - broken template
        return {}


def user_name(userid: str) -> str:
    if not userid:
        return ""
    try:
        from channel.web.api.kingdee import _get_user_name       # type: ignore

        name = _get_user_name(userid)
        if name:
            return name
    except Exception:                              # pragma: no cover - optional
        pass
    try:
        from agent.ecn_approval import directory as ecn_directory

        name = ecn_directory.cached_users().get(userid)
        if name:
            return str(name)
    except Exception:                              # pragma: no cover - optional
        pass
    return userid


def _sla_hours() -> int:
    from config import conf

    try:
        return max(1, int(conf().get("ecn_default_sla_hours") or 24))
    except (TypeError, ValueError):
        return 24


def _due(hours: Optional[int] = None) -> str:
    return (datetime.now() + timedelta(hours=hours or _sla_hours())).strftime("%Y-%m-%dT%H:%M:%S")


# --- form validation ----------------------------------------------------------


def _is_blank(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def clean_form(form: Dict[str, Any], required_groups: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Validate exactly the 28 template fields and drop everything else.

    Required-ness is **per stage**, not global: the create page only owns
    ``g_base`` + ``g_content``; ``level`` / ``trial_*`` / ``switch_date`` are
    filled at their own nodes (方案 §4.2 / T2). Enforcing all 20 required fields
    at submit would make creating an instance impossible.

    The prototype taught the UI to send extras (``contact``, temp ids); keeping
    them would make ``form_data`` drift from the template and PDF mapping.
    """
    data = templates.load()
    out: Dict[str, Any] = {}
    scopes = set(required_groups or [])
    group_of: Dict[str, str] = {}
    for group in (data.get("form") or {}).get("groups") or []:
        for field in group.get("fields") or []:
            group_of[field.get("key")] = group.get("key") or ""
    for key, field in templates.field_map(data).items():
        value = form.get(key)
        if _is_blank(value):
            if field.get("required") and (not scopes or group_of.get(key) in scopes):
                raise FieldInvalid(key, f"请填写「{field.get('label') or key}」")
            out[key] = [] if field.get("type") in ("table", "checklist", "multiselect") else ""
            continue
        ftype = field.get("type")
        if ftype in ("table", "checklist", "multiselect"):
            if not isinstance(value, list):
                raise FieldInvalid(key, f"「{field.get('label') or key}」格式不正确")
            out[key] = value
            continue
        if ftype == "number":
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                raise FieldInvalid(key, f"「{field.get('label') or key}」必须是数字")
            continue
        if ftype == "date":
            try:
                datetime.strptime(str(value)[:10], "%Y-%m-%d")
            except ValueError:
                raise FieldInvalid(key, f"「{field.get('label') or key}」日期格式应为 YYYY-MM-DD")
            out[key] = str(value)[:10]
            continue
        if ftype in ("radio", "select"):
            allowed = {str(o.get("value")) for o in field.get("options") or []}
            if allowed and str(value) not in allowed:
                raise FieldInvalid(key, f"「{field.get('label') or key}」取值不合法")
            out[key] = str(value)
            continue
        out[key] = value
    return out


# --- permission helpers -------------------------------------------------------


def _assignees(node: Dict[str, Any]) -> List[str]:
    return [u for u in store.loads(node.get("assignees"), []) if u]


def _watchers(node: Dict[str, Any]) -> List[str]:
    return [u for u in store.loads(node.get("watchers"), []) if u]


def can_view(inst: Dict[str, Any], userid: str) -> bool:
    if not inst or not userid:
        return False
    if is_admin(userid) or inst.get("starter") == userid:
        return True
    if any(c["userid"] == userid for c in store.list_cc(store.connection(), inst["id"])):
        return True
    nodes = store.rows(store.connection(), "SELECT * FROM ecn_nodes WHERE instance_id = ?",
                       (inst["id"],))
    for node in nodes:
        if userid in _assignees(node) or userid in _watchers(node):
            return True
    if store.row(store.connection(),
                 "SELECT 1 AS x FROM ecn_actions WHERE instance_id = ? AND actor = ? LIMIT 1",
                 (inst["id"], userid)):
        return True
    return False


def _instance_or_404(no: str, userid: str) -> Dict[str, Any]:
    conn = store.connection()
    inst = store.get_instance(conn, no)
    if inst is None or not can_view(inst, userid):
        raise NotVisible("单据不存在或你无权查看")
    return inst


def _current_node(conn, inst: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not inst.get("current_node"):
        return None
    return store.get_node(conn, inst["id"], inst["current_node"])


def _can_act(inst: Dict[str, Any], node: Optional[Dict[str, Any]], userid: str) -> bool:
    if not node or inst.get("status") != "doing":
        return False
    if node.get("status") not in ("doing",):
        return False
    return userid in _assignees(node)


def _open_task(conn, node_id: str, userid: str) -> Optional[Dict[str, Any]]:
    return store.row(conn, "SELECT * FROM ecn_tasks WHERE node_id = ? AND userid = ? AND status = 'open'",
                     (node_id, userid))


# --- node entry / advance -----------------------------------------------------


def _order(inst: Dict[str, Any]) -> List[str]:
    return templates.exec_order(inst.get("source") or "")


def _notify_todo(conn, inst: Dict[str, Any], node: Dict[str, Any],
                 users: Sequence[str], *, kind: str = "todo") -> None:
    title = f"你有一张 ECN 待处理：{inst['no']}"
    body = f"{node['title']}（{inst.get('title') or ''}）"
    for uid in users:
        # The claim table is the dedupe: a second enter/assign must not re-ping.
        if not store.claim_notification(conn, inst["id"], node["node_key"], kind, uid):
            continue
        store.push_notice(conn, uid, title=title, body=body, group_key="todo",
                          kind="assigned", instance_id=inst["id"],
                          detail_url=f"/ecn?no={inst['no']}&view=form")
        ecn_notify.push_many([uid], title, body, inst["no"])


def _enter_node(conn, inst: Dict[str, Any], key: str) -> None:
    node = store.get_node(conn, inst["id"], key)
    if node is None:
        return
    tmpl = templates.node_map().get(key) or {}
    if tmpl.get("type") == "end":
        _finish(conn, inst)
        return
    users = _assignees(node)
    # 方案 T27：进入节点时剔除已离职 / 停用成员，其余照常派待办；全部失效才 blocked。
    # 通讯录缓存读不到时不做剔除（拿不到名单 ≠ 所有人都离职）。
    try:
        from agent.ecn_approval import directory as ecn_directory

        if users and ecn_directory.roster_ready():
            valid = [u for u in users if ecn_directory.is_active(u)]
            if valid != users:
                store.set_node(conn, inst["id"], key, assignees=store.dumps(valid))
                store.add_event(conn, inst["id"], "node.assign", node_key=key,
                                detail={"from": users, "to": valid, "reason": "离职剔除"})
                users = valid
    except Exception:                              # pragma: no cover - optional roster
        pass
    store.set_node(conn, inst["id"], key, status="doing", started_at=store.now_iso(),
                   decided_at="", decided_by="", opinion="", remind_stage=0)
    conn.execute("UPDATE ecn_instances SET current_node = ?, stage_seq = ?, updated_at = ? WHERE id = ?",
                 (key, _stage_seq(tmpl), store.now_iso(), inst["id"]))
    store.add_event(conn, inst["id"], "node.enter", node_key=key,
                    detail={"title": node["title"]})
    if not users:
        store.set_node(conn, inst["id"], key, status="blocked")
        store.add_event(conn, inst["id"], "node.blocked", node_key=key)
        targets = _assign_notify_targets(inst)
        for uid in targets:
            store.push_notice(conn, uid, title="节点阻断 · 审批人已离职",
                              body=f"{inst['no']} 的「{node['title']}」无人可办，请指派",
                              group_key="result", kind="blocked", instance_id=inst["id"],
                              detail_url=f"/ecn?no={inst['no']}")
        ecn_notify.push_many(targets, "节点阻断 · 审批人已离职",
                             f"{inst['no']} 的「{node['title']}」无人可办，请指派", inst["no"])
        return
    store.create_tasks(conn, inst["id"], node, users,
                       due_at=_due(int(tmpl.get("sla_hours") or 0)))
    _notify_todo(conn, inst, node, users)


def _assign_notify_targets(inst: Dict[str, Any]) -> List[str]:
    """阻断时通知发起人 + 管理员（方案 §10.1，v1.3 统一口径）。"""
    from config import conf

    targets = [inst.get("starter") or ""]
    targets.extend(conf().get("ecn_admin_userids") or [])
    return [u for u in dict.fromkeys(targets) if u]


def _stage_seq(node: Dict[str, Any]) -> int:
    for stage in templates.stages():
        if stage.get("key") == node.get("stage"):
            return int(stage.get("seq") or 1)
    return 1


def _finish(conn, inst: Dict[str, Any]) -> None:
    stamp = store.now_iso()
    store.set_instance_status(conn, inst["id"], "approved", current_node="",
                              finished_at=stamp)
    store.add_event(conn, inst["id"], "instance.done")
    store.add_action(conn, inst["id"], "end", "finish", inst.get("starter") or "")
    store.push_notice(conn, inst["starter"], title=f"ECN 已审批通过：{inst['no']}",
                      body=inst.get("title") or "", group_key="result", kind="approved",
                      instance_id=inst["id"], detail_url=f"/ecn?no={inst['no']}")
    ecn_notify.push_many([inst["starter"]], f"ECN 已审批通过：{inst['no']}",
                         inst.get("title") or "", inst["no"])


def _advance(conn, inst: Dict[str, Any], from_key: str) -> None:
    order = _order(inst)
    try:
        idx = order.index(from_key)
    except ValueError:
        idx = 0
    for key in order[idx + 1:]:
        node = store.get_node(conn, inst["id"], key)
        if node is None or node["status"] != "pending":
            continue
        _enter_node(conn, inst, key)
        return
    _finish(conn, inst)


def _quorum(conn, node: Dict[str, Any]) -> bool:
    open_tasks = store.open_tasks(conn, node["instance_id"], node["node_key"])
    if not open_tasks:
        return True
    policy = (node.get("policy") or "all").lower()
    if node.get("type") == "approval" and policy == "any":
        total = len(_assignees(node))
        return len(open_tasks) < max(1, total)
    return False


# --- create -------------------------------------------------------------------


def create_instance(userid: str, form: Dict[str, Any], *, contact: str = "",
                    cc: Optional[Sequence[str]] = None,
                    overrides: Optional[Dict[str, Sequence[str]]] = None,
                    notify: bool = True) -> Dict[str, Any]:
    data = templates.load()
    # 发起页只校验「申请信息 + 变更内容」两组的必填；其余字段在自己节点提交时校验
    form = clean_form(form or {}, required_groups=("g_base", "g_content"))
    source = str(form.get("source") or "")
    if source not in ("eco", "ecr_new", "ecr_improve", "ecr_supplier"):
        raise FieldInvalid("source", "请选择变更来源")
    roles_map = templates.roles(data)
    nodes_t = data.get("nodes") or []
    title_tpl = ((data.get("start") or {}).get("title_template")
                 or "ECN变更 · {{part_no}}")
    title = (title_tpl.replace("{{part_no}}", str(form.get("part_no") or ""))
             .replace("{{part_name}}", str(form.get("part_name") or "")).strip(" ·"))
    contact = contact or str(form.get("contact") or "")
    branch = templates.branch_node(source)
    skipped = {k for k in ("s_eco", "s_ecr_int", "s_ecr_sup") if k != branch}
    overrides = overrides or {}

    conn = store.connection()
    with store.transaction():
        no = store.next_no(conn)
        iid = store.new_id("in")
        stamp = store.now_iso()
        conn.execute(
            """INSERT INTO ecn_instances(id, no, template_id, template_version, title,
                 status, form_data, starter, source, current_node, stage_seq,
                 created_at, updated_at)
               VALUES(?,?,?,?,?, 'doing', ?, ?, ?, '', 1, ?, ?)""",
            (iid, no, data.get("id") or "ecn", data.get("version") or "1.0.0", title,
             store.dumps(form), userid, source, stamp, stamp),
        )
        store.add_event(conn, iid, "instance.create", actor=userid, detail={"no": no})
        store.add_action(conn, iid, "apply", "submit", userid, opinion="提交申请",
                         detail={"source": source})

        for node in nodes_t:
            key = node["key"]
            if key in skipped:
                status = "skipped"
                users: List[str] = []
            else:
                status = "pending"
                if key in overrides:
                    users = [u for u in (overrides.get(key) or []) if u]
                else:
                    users = list(templates.resolve_users(
                        node, starter=userid, contact=contact, roles_map=roles_map))
            conn.execute(
                """INSERT INTO ecn_nodes(id, instance_id, node_key, type, title,
                     stage_key, lane, row_index, status, policy, assignees,
                     watchers, node_data, sla_hours)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?, '[]', '{}', ?)""",
                (store.new_id("nd"), iid, key, node.get("type") or "handle",
                 node.get("title") or key, node.get("stage") or "",
                 node.get("lane") or "", int(node.get("row") or 0), status,
                 node.get("policy") or "", store.dumps(users),
                 int(node.get("sla_hours") or 0)),
            )

        for uid in dict.fromkeys([u for u in (cc or []) if u and u != userid]):
            store.add_cc(conn, iid, uid, node_key="", source="cc")
            store.push_notice(conn, uid, title=f"抄送给你 · 无需处理：{no}",
                              body=title, group_key="cc", kind="cc", instance_id=iid,
                              detail_url=f"/ecn?no={no}")
            ecn_notify.push_many([uid], f"抄送给你 · 无需处理：{no}", title, no)

        # start 与条件节点在提交瞬间即完成（它们没有办理人）
        apply_key = (data.get("start") or {}).get("node") or "apply"
        for key in (apply_key, "sw_source"):
            node = store.get_node(conn, iid, key)
            if node is not None:
                store.set_node(conn, iid, key, status="done", decided_at=stamp,
                               started_at=stamp, remind_stage=0)

        order = templates.exec_order(source, data)
        first = next((k for k in order if k not in (apply_key, "sw_source")
                      and (store.get_node(conn, iid, k) or {}).get("status") == "pending"), None)
        inst = store.get_instance(conn, no) or {"id": iid, "no": no, "title": title,
                                                "starter": userid, "source": source}
        if first:
            _enter_node(conn, inst, first)
        else:
            _finish(conn, inst)
        made = store.get_instance(conn, no)
        return {"no": made["no"], "id": made["id"], "state": made["status"],
                "current_node": made["current_node"], "title": made["title"]}


# --- node fields --------------------------------------------------------------


def editable_fields(inst: Dict[str, Any], node_key: str, userid: str,
                    data: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """字段级 ``edit_at``：无声明 = 发起人字段，有声明 = 只有列出的节点能改。"""
    out: Dict[str, Dict[str, Any]] = {}
    for key, field in templates.field_map(data).items():
        at = field.get("edit_at") or []
        if at:
            if node_key in at:
                out[key] = field
        elif inst.get("starter") == userid:
            out[key] = field
    return out


def _coerce(field: Dict[str, Any], value: Any) -> Any:
    """Validate one submitted field value; same rules as the create page."""
    key = field.get("key") or ""
    label = field.get("label") or key
    ftype = field.get("type")
    if ftype in ("table", "checklist", "multiselect"):
        if not isinstance(value, list):
            raise FieldInvalid(key, f"「{label}」格式不正确")
        if ftype == "table":
            if not value:
                raise FieldInvalid(key, f"「{label}」至少填写 1 行")
            if len(value) > 20:
                raise FieldInvalid(key, f"「{label}」最多 20 行")
            for index, row in enumerate(value, start=1):
                if not isinstance(row, dict):
                    raise FieldInvalid(key, f"「{label}」第 {index} 行格式不正确")
                for column in field.get("columns") or []:
                    if column.get("type") not in ("number", "money"):
                        continue
                    raw = row.get(column.get("key"))
                    if _is_blank(raw):
                        continue                       # 在库/在制等允许留空
                    try:
                        number = float(raw)
                    except (TypeError, ValueError):
                        raise FieldInvalid(key, f"「{label}」第 {index} 行必须是数字")
                    # T32 的数字列 > 0 只约束数量与金额；在库/在制/在途为 0 是正常的。
                    if column.get("key") in ("qty", "amount") and number <= 0:
                        raise FieldInvalid(
                            key, f"「{label}」第 {index} 行「{column.get('label')}」必须大于 0")
        return value
    if _is_blank(value):
        if field.get("required"):
            raise FieldInvalid(key, f"请填写「{label}」")
        return [] if ftype in ("table", "checklist", "multiselect") else ""
    if ftype == "number":
        try:
            return float(value)
        except (TypeError, ValueError):
            raise FieldInvalid(key, f"「{label}」必须是数字")
    if ftype == "date":
        try:
            datetime.strptime(str(value)[:10], "%Y-%m-%d")
        except ValueError:
            raise FieldInvalid(key, f"「{label}」日期格式应为 YYYY-MM-DD")
        return str(value)[:10]
    if ftype in ("radio", "select"):
        allowed = {str(o.get("value")) for o in field.get("options") or []}
        if allowed and str(value) not in allowed:
            raise FieldInvalid(key, f"「{label}」取值不合法")
        return str(value)
    return value


def _as_text(value: Any) -> str:
    if _is_blank(value):
        return ""
    if isinstance(value, (list, dict)):
        return store.dumps(value)
    return str(value)


def _apply_node_data(conn, inst: Dict[str, Any], node: Dict[str, Any],
                     userid: str, data: Optional[Dict[str, Any]],
                     tmpl: Dict[str, Any]) -> Dict[str, Any]:
    """先 diff 后覆盖（方案 §4.2 / T29）：返回合并后的 form_data。

    ``data`` 约定 ``{"fields": {...}, "deliverables": {...}}``；为了兼容旧调用，
    直接把字段平铺在 ``data`` 里也接受。
    """
    data = data or {}
    raw_fields = data.get("fields")
    submitted = dict(raw_fields) if isinstance(raw_fields, dict) else {
        k: v for k, v in data.items() if k != "deliverables"}
    deliverables = data.get("deliverables") or {}

    form = store.loads(inst.get("form_data"), {})
    allowed = editable_fields(inst, node["node_key"], userid)
    changes = []
    coerced: Dict[str, Any] = {}
    for key, value in submitted.items():
        field = templates.field_map().get(key)
        if field is None:
            continue                                   # 模板外字段直接丢弃
        if field.get("type") == "attachment":
            continue                                   # 附件走 ecn_files
        if key not in allowed:
            raise FieldInvalid(key, f"「{field.get('label') or key}」当前节点不可编辑")
        value = _coerce(field, value)
        coerced[key] = value
        old = form.get(key)
        if _as_text(old) != _as_text(value):
            changes.append({"field_key": key, "old": _as_text(old),
                            "new": _as_text(value)})

    if changes:
        store.add_field_changes(conn, inst["id"], node["node_key"], userid, changes)
    if coerced:
        form.update(coerced)
        store.update_form_data(conn, inst["id"], form)

    node_data = store.loads(node.get("node_data"), {})
    node_data["fields"] = {**(node_data.get("fields") or {}), **coerced}
    allowed_deliverables = {d.get("key"): d for d in (tmpl.get("deliverables") or [])}
    for key, value in (deliverables or {}).items():
        if key not in allowed_deliverables:
            continue
        text = str(value or "").strip()
        if len(text) > 500:
            raise FieldInvalid(key, "交付物说明不能超过 500 字")
        if text:
            node_data.setdefault("deliverables", {})[key] = text
    store.set_node(conn, inst["id"], node["node_key"], node_data=store.dumps(node_data))
    return form


def _force_form_field(conn, inst: Dict[str, Any], node: Dict[str, Any], userid: str,
                      key: str, value: Any) -> None:
    """System-written field (e.g. ``cust_result=disagree`` on an ap2 return)."""
    field = templates.field_map().get(key)
    if field is None:
        return
    form = store.loads(inst.get("form_data"), {})
    if _as_text(form.get(key)) == _as_text(value):
        return
    store.add_field_changes(conn, inst["id"], node["node_key"], userid,
                            [{"field_key": key, "old": _as_text(form.get(key)),
                              "new": _as_text(value)}])
    form[key] = value
    store.update_form_data(conn, inst["id"], form)


# --- actions ------------------------------------------------------------------


def _act(userid: str, no: str, action: str, *, opinion: str = "", target: str = "",
         data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    conn = store.connection()
    with store.transaction():
        inst = _instance_or_404(no, userid)
        node = _current_node(conn, inst)
        if not node:
            raise Conflict("单据当前没有待处理节点")
        if not _can_act(inst, node, userid):
            raise Forbidden("你不是当前节点处理人，或该节点已被处理")
        # Every task-closing action needs an open task: an empty opinion used to
        # slip past this guard and let one voter write two "agree" rows.
        if action in ("agree", "submit", "reject", "return", "skip"):
            task = _open_task(conn, node["id"], userid)
            if not task:
                raise Conflict("你已处理过该节点")
        tmpl = templates.node_map().get(node["node_key"]) or {}
        stamp = store.now_iso()

        if action in ("agree", "submit"):
            form = _apply_node_data(conn, inst, node, userid, data, tmpl)
            _require_deliverables(conn, inst, node, tmpl, form)
            store.complete_task(conn, node["id"], userid)
            store.add_action(conn, inst["id"], node["node_key"], "agree", userid,
                             opinion=opinion or "同意", detail=data or {})
            store.add_event(conn, inst["id"], "node.vote", node_key=node["node_key"],
                            actor=userid, detail={"agree": True})
            if _quorum(conn, node):
                store.set_node(conn, inst["id"], node["node_key"], status="done",
                               decided_by=userid, opinion=opinion or "同意",
                               decided_at=stamp)
                store.add_event(conn, inst["id"], "node.done", node_key=node["node_key"],
                                actor=userid)
                _advance(conn, inst, node["node_key"])
            return {"no": inst["no"], "advanced": _quorum_advanced(conn, inst, node)}

        if action in ("reject", "return"):
            reject = tmpl.get("reject") or {}
            mode = reject.get("action") or ("terminate" if tmpl.get("type") == "approval" and
                                            tmpl.get("key") == "ap1" else "return_to")
            store.complete_task(conn, node["id"], userid)
            store.add_action(conn, inst["id"], node["node_key"], "reject", userid,
                             opinion=opinion, target=target or reject.get("target") or "",
                             detail={"mode": mode})
            store.close_tasks(conn, node["id"], "reject", keep=())
            for role in reject.get("cc") or []:
                uid = (templates.roles() or {}).get(role)
                if uid and store.add_cc(conn, inst["id"], uid, node_key=node["node_key"],
                                        source="cc"):
                    store.push_notice(conn, uid, title=f"拒绝抄送 · 无需处理：{inst['no']}",
                                      body=opinion, group_key="cc", kind="cc",
                                      instance_id=inst["id"],
                                      detail_url=f"/ecn?no={inst['no']}")
            if mode == "return_to":
                target_key = target or reject.get("target")
                if not target_key:
                    target_key = _previous_node(conn, inst, node["node_key"])
                # 方案 T5：客户不同意的语义是"再去谈"，系统补写 cust_result。
                if target_key == "n_cust":
                    _force_form_field(conn, inst, node, userid, "cust_result", "disagree")
                _return_to(conn, inst, node, target_key, opinion)
                return {"no": inst["no"], "returned_to": target_key}
            store.set_node(conn, inst["id"], node["node_key"], status="rejected",
                           decided_by=userid, opinion=opinion, decided_at=stamp)
            # 方案 T4：终止后其余节点全部 skipped（灰显「已终止」），待办一起关掉。
            for other in store.rows(conn, "SELECT * FROM ecn_nodes WHERE instance_id = ?",
                                    (inst["id"],)):
                if other["node_key"] == node["node_key"]:
                    continue
                if other["status"] in ("pending", "doing", "blocked"):
                    store.close_tasks(conn, other["id"], "rejected")
                    store.set_node(conn, inst["id"], other["node_key"], status="skipped")
            store.set_instance_status(conn, inst["id"], "rejected", current_node="",
                                      finished_at=stamp)
            store.add_event(conn, inst["id"], "instance.reject", node_key=node["node_key"],
                            actor=userid, detail={"opinion": opinion})
            store.push_notice(conn, inst["starter"], title=f"ECN 被拒绝：{inst['no']}",
                              body=opinion, group_key="result", kind="rejected",
                              instance_id=inst["id"],
                              detail_url=f"/ecn?no={inst['no']}")
            ecn_notify.push_many([inst["starter"]], f"ECN 被拒绝：{inst['no']}", opinion, inst["no"])
            return {"no": inst["no"], "state": "rejected"}

        if action == "skip":
            if not tmpl.get("optional"):
                raise Forbidden("该节点不可跳过")
            store.complete_task(conn, node["id"], userid)
            store.add_action(conn, inst["id"], node["node_key"], "skip", userid,
                             opinion=opinion or "本单不需要")
            store.set_node(conn, inst["id"], node["node_key"], status="skipped",
                           decided_by=userid, decided_at=stamp)
            store.close_tasks(conn, node["id"], "skip")
            _advance(conn, inst, node["node_key"])
            return {"no": inst["no"], "state": "skipped"}

    raise Invalid(f"未知动作：{action}")


def _quorum_advanced(conn, inst: Dict[str, Any], node: Dict[str, Any]) -> bool:
    fresh = store.get_node(conn, inst["id"], node["node_key"])
    return bool(fresh and fresh["status"] == "done")


def _previous_node(conn, inst: Dict[str, Any], node_key: str) -> str:
    """Default return target for a handle node: the last *done* node before it.

    方案 §5.4：办理节点退回默认上一节点。Template ``reject`` only configures the
    three approval points, so without this the button answered "退回目标节点不存在".
    """
    order = _order(inst)
    try:
        idx = order.index(node_key)
    except ValueError:
        return "apply"
    for key in reversed(order[:idx]):
        current = store.get_node(conn, inst["id"], key)
        if current is not None and current["status"] == "done":
            return key
    return "apply"


def _return_to(conn, inst: Dict[str, Any], node: Dict[str, Any],
               target_key: str, opinion: str) -> None:
    if not target_key or store.get_node(conn, inst["id"], target_key) is None:
        raise Invalid("退回目标节点不存在")
    stamp = store.now_iso()
    store.set_node(conn, inst["id"], node["node_key"], status="returned",
                   decided_by=node.get("decided_by") or "", opinion=opinion,
                   decided_at=stamp)
    order = _order(inst)
    try:
        start = order.index(target_key)
        end = order.index(node["node_key"])
    except ValueError:
        raise Invalid("退回路径不合法")
    # 目标节点重开，中间节点回到 pending（保留已完成的历史动作，不重放通知）
    for key in order[start:end]:
        fresh = store.get_node(conn, inst["id"], key)
        if fresh is None:
            continue
        if key == target_key:
            store.set_node(conn, inst["id"], key, status="doing", started_at=stamp,
                           decided_by="", opinion="", decided_at="",
                           rework_count=int(fresh.get("rework_count") or 0) + 1)
            users = _assignees(fresh) or [inst["starter"]]
            store.create_tasks(conn, inst["id"], fresh, users, due_at=_due(),
                               reopen_done=True)
            _notify_todo(conn, inst, fresh, users)
        elif key != "end":
            store.close_tasks(conn, fresh["id"], "return")
            store.set_node(conn, inst["id"], key, status="pending", started_at="",
                           decided_by="", opinion="", decided_at="")
    conn.execute("UPDATE ecn_instances SET current_node = ?, updated_at = ?,"
                 " rework_count = rework_count + 1 WHERE id = ?",
                 (target_key, stamp, inst["id"]))
    store.add_event(conn, inst["id"], "node.returned", node_key=node["node_key"],
                    detail={"target": target_key, "opinion": opinion})


def agree(userid: str, no: str, *, opinion: str = "",
          data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return _act(userid, no, "agree", opinion=opinion, data=data)


def reject(userid: str, no: str, *, opinion: str = "", target: str = "") -> Dict[str, Any]:
    if len((opinion or "").strip()) < 5:
        raise Invalid("意见至少 5 个字")
    return _act(userid, no, "reject", opinion=opinion, target=target)


def skip(userid: str, no: str, *, opinion: str = "") -> Dict[str, Any]:
    return _act(userid, no, "skip", opinion=opinion)


# --- assignment ---------------------------------------------------------------


def assign(userid: str, no: str, node_key: str, users: Sequence[str], reason: str,
           *, clear_votes: bool = True) -> Dict[str, Any]:
    reason = (reason or "").strip()
    if len(reason) < 2:
        raise Invalid("请填写指派原因")
    users = [u for u in dict.fromkeys(users or []) if u]
    if not users:
        raise Invalid("请至少选择一名在职成员")
    conn = store.connection()
    with store.transaction():
        inst = _instance_or_404(no, userid)
        if inst.get("status") != "doing":
            raise Conflict("单据已结束，不能再改派")
        node = store.get_node(conn, inst["id"], node_key)
        if node is None:
            raise NotVisible("节点不存在")
        if node["status"] in ("done", "skipped", "rejected"):
            raise Conflict("该节点已完成，不能改派")
        old = _assignees(node)
        if not (is_admin(userid) or inst["starter"] == userid
                or userid in old or userid in _watchers(node)):
            raise Forbidden("只有发起人、节点参与人或管理员可以改派")
        removed = [u for u in old if u not in users]
        voted = [u for u in removed if store.row(
            conn, "SELECT 1 AS x FROM ecn_tasks WHERE node_id = ? AND userid = ? AND status = 'done'",
            (node["id"], u))]
        keep_open = node["status"] == "doing" and bool(store.open_tasks(conn, inst["id"], node_key))

        store.set_node(conn, inst["id"], node_key, assignees=store.dumps(users))
        if node["status"] == "blocked":
            store.set_node(conn, inst["id"], node_key, status="doing",
                           started_at=store.now_iso(), remind_stage=0)
        if clear_votes and removed:
            for uid in removed:
                conn.execute("UPDATE ecn_tasks SET status='closed', closed_reason='reassigned',"
                             " handled_at=? WHERE node_id=? AND userid=?", (store.now_iso(),
                                                                            node["id"], uid))
        store.create_tasks(conn, inst["id"], node, users, due_at=_due())
        store.add_assignment(conn, inst["id"], node_key, old, users, reason, userid)
        store.add_action(conn, inst["id"], node_key, "assign", userid, opinion=reason,
                         target=",".join(users), detail={"from": old, "to": users,
                                                          "cleared": voted})
        store.add_event(conn, inst["id"], "node.assign", node_key=node_key, actor=userid,
                        detail={"from": old, "to": users, "reason": reason})

        for uid in [u for u in users if u not in old]:
            store.push_notice(conn, uid, title=f"你被加入审批节点：{inst['no']}",
                              body=f"{node['title']} · {reason}", group_key="todo",
                              kind="assigned", instance_id=inst["id"],
                              detail_url=f"/ecn?no={inst['no']}")
            ecn_notify.push_many([uid], f"你被加入审批节点：{inst['no']}", reason, inst["no"])
        for uid in removed:
            store.push_notice(conn, uid, title=f"你已从该节点移除：{inst['no']}",
                              body=reason, group_key="result", kind="reassigned",
                              instance_id=inst["id"], detail_url=f"/ecn?no={inst['no']}")
        if userid != inst["starter"]:
            store.push_notice(conn, inst["starter"], title=f"节点人员已调整：{inst['no']}",
                              body=f"{node['title']}：{'、'.join(user_name(u) for u in old)} → "
                                   f"{'、'.join(user_name(u) for u in users)}",
                              group_key="result", kind="reassigned", instance_id=inst["id"],
                              detail_url=f"/ecn?no={inst['no']}")

        # 改派后重新求值（方案 §5.9.1）：票够立即推进，改派本身不制造票
        advanced = False
        fresh = store.get_node(conn, inst["id"], node_key)
        if fresh and fresh["status"] == "doing" and keep_open and _quorum(conn, fresh):
            store.set_node(conn, inst["id"], node_key, status="done",
                           decided_at=store.now_iso(), decided_by=userid)
            _advance(conn, inst, node_key)
            advanced = True
        return {"no": inst["no"], "assignees": users, "advanced": advanced}


def mark_cc_read(userid: str, no: str) -> Dict[str, Any]:
    conn = store.connection()
    with store.transaction():
        inst = _instance_or_404(no, userid)
        store.mark_cc_read(conn, inst["id"], userid)
        return {"no": inst["no"], "cc_read": True}


def revoke(userid: str, no: str, *, reason: str = "") -> Dict[str, Any]:
    conn = store.connection()
    with store.transaction():
        inst = _instance_or_404(no, userid)
        if inst["starter"] != userid and not is_admin(userid):
            raise Forbidden("只有发起人或管理员可以撤销")
        if inst["status"] != "doing":
            raise Conflict("单据已结束")
        # 「已有人办理」包括发起人自己在首个办理节点的提交：撤销只留给刚建单、
        # 流程尚未真正开始的窗口（方案 §4.1「已有人办理时不可撤销」）。
        acted = store.row(
            conn, """SELECT 1 AS x FROM ecn_actions WHERE instance_id = ?
                     AND action IN ('agree','reject','skip','assign')
                     AND node_key NOT IN ('apply','sw_source') LIMIT 1""",
            (inst["id"],),
        )
        if acted and not is_admin(userid):
            raise Conflict("已有人办理，不能撤销")
        store.set_instance_status(conn, inst["id"], "revoked", current_node="",
                                  finished_at=store.now_iso())
        # 方案 T23：撤销后未完成节点显示「已关闭」——用独立的 ``closed`` 状态，
        # 不要复用 ``returned``（那是"退回重办"，会误导处理人）。
        for node in store.rows(conn, "SELECT * FROM ecn_nodes WHERE instance_id = ?", (inst["id"],)):
            if node["status"] in ("pending", "doing", "blocked"):
                store.close_tasks(conn, node["id"], "revoke")
                store.set_node(conn, inst["id"], node["node_key"], status="closed")
        store.add_action(conn, inst["id"], inst.get("current_node") or "", "revoke", userid,
                         opinion=reason)
        store.add_event(conn, inst["id"], "instance.revoke", actor=userid,
                        detail={"reason": reason})
        return {"no": inst["no"], "state": "revoked"}


# --- attachments --------------------------------------------------------------


def _can_write_files(inst: Dict[str, Any], node: Optional[Dict[str, Any]],
                     userid: str) -> bool:
    """Upload / delete / restore are for the starter and the current handler only.

    Administrators are deliberately excluded: 方案 §7 gives them "终止 / 改派 /
    看全部字段", not file writes. A finished instance is read-only (the decision
    and its evidence must not change after the fact).
    """
    if not userid or inst.get("status") != "doing":
        return False
    if inst.get("starter") == userid:
        return True
    return _can_act(inst, node, userid)


def _file_out(row: Dict[str, Any], node_titles: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Public shape of an attachment: never expose the internal ``path``."""
    item = {k: row.get(k) for k in (
        "id", "instance_id", "node_key", "field_key", "name", "size", "mime",
        "uploader", "created_at", "sha256", "preview_kind")}
    item["uploader_name"] = user_name(row.get("uploader") or "")
    item["node_title"] = (node_titles or {}).get(row.get("node_key") or "", "")
    item["preview"] = row.get("preview_kind") or ecn_files.inline_kind(row.get("name") or "")
    item["trashed_at"] = row.get("trashed_at") or ""
    return item


def _node_titles(conn, instance_id: str) -> Dict[str, str]:
    return {r["node_key"]: r["title"] for r in store.rows(
        conn, "SELECT node_key, title FROM ecn_nodes WHERE instance_id = ?",
        (instance_id,))}


def _require_deliverables(conn, inst: Dict[str, Any], node: Dict[str, Any],
                          tmpl: Dict[str, Any],
                          form: Optional[Dict[str, Any]] = None) -> None:
    """Enforce the template's ``requires`` for *this* node at submit time."""
    for item in tmpl.get("requires") or []:
        if item == "attachment" and not store.count_files(
                conn, inst["id"], node["node_key"]):
            raise Invalid(
                f"「{node.get('title') or node['node_key']}」需要至少 1 个附件，"
                "请先在详情页上传后再提交")
        if item.startswith("form:") and form is not None:
            key = item.split(":", 1)[1]
            if _is_blank((form or {}).get(key)):
                label = (templates.field_map().get(key) or {}).get("label") or key
                raise FieldInvalid(key, f"请先填写「{label}」再提交本节点")


def _upload_target(conn, inst: Dict[str, Any], userid: str,
                   field_key: str) -> str:
    """Authorise the upload and return the node it belongs to."""
    node = _current_node(conn, inst)
    if not _can_write_files(inst, node, userid):
        raise Forbidden("只有发起人与当前节点处理人可以上传附件")
    key = (node or {}).get("node_key") or ""
    if field_key:
        field = templates.field_map().get(field_key)
        if field is None or field.get("type") != "attachment":
            raise Invalid(f"「{field_key}」不是附件字段")
        at = field.get("edit_at") or []
        if at and key not in at and inst.get("starter") != userid:
            # 发起人要能补齐发起页选好的资料（附件挂在"实例+节点"上，发起前
            # 无实例，只能在提交后落库），所以 starter 不受节点 edit_at 限制。
            raise Forbidden(
                f"「{field.get('label') or field_key}」不在本节点可编辑范围内")
        if not at and inst.get("starter") != userid:
            raise Forbidden(
                f"「{field.get('label') or field_key}」只能由发起人上传")
    return key


def file_by_hash(userid: str, no: str, sha256: str) -> Dict[str, Any]:
    """秒传预检：同单内是否已有相同内容（未删除）的附件。"""
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    _upload_target(conn, inst, userid, "")
    row = store.find_file_by_sha(conn, inst["id"], sha256)
    return {"hit": row is not None,
            "file": _file_out(row, _node_titles(conn, inst["id"])) if row else None}


def upload_file(userid: str, no: str, filename: str, chunks,
                *, field_key: str = "", declared_size: int = 0,
                sha256: str = "") -> Dict[str, Any]:
    """Store one attachment under the node that is current right now (方案 §9.4).

    The node is decided here, not by the caller: an attachment is evidence for
    the step being worked on, so letting the client name an older node would make
    ``requires: [attachment]`` satisfiable with yesterday's file.

    ``sha256`` is the 秒传 hint from the client: when this instance already holds
    that content the existing row is returned and no bytes are written. The row
    is reused rather than duplicated, so the recycle-bin sweep can never drop
    bytes another row still points at.
    """
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    key = _upload_target(conn, inst, userid, field_key)
    hit = store.find_file_by_sha(conn, inst["id"], sha256)
    if hit is not None and declared_size and int(hit.get("size") or 0) != int(declared_size):
        # 客户端给的哈希不可全信：容量对不上就不当命中，照常落盘。
        hit = None
    if hit is not None:
        with store.transaction() as conn2:
            store.add_event(conn2, inst["id"], "file.instant", node_key=key,
                            actor=userid,
                            detail={"file": hit["name"], "field": field_key,
                                    "of": hit["id"]})
        return {**_file_out(hit, _node_titles(conn, inst["id"])), "instant": True}
    row = ecn_files.save_upload(
        inst["id"], key, field_key, filename, chunks, uploader=userid,
        declared_size=declared_size)
    with store.transaction() as conn2:
        store.add_event(conn2, inst["id"], "file.upload", node_key=key, actor=userid,
                        detail={"file": row["name"], "field": field_key,
                                "size": row["size"]})
        conn2.execute("UPDATE ecn_instances SET updated_at = ? WHERE id = ?",
                      (store.now_iso(), inst["id"]))
    return {**_file_out(row), "instant": False}


def _file_instance(conn, row: Dict[str, Any], userid: str) -> Dict[str, Any]:
    inst = store.get_instance_by_id(conn, row.get("instance_id") or "")
    if inst is None or not can_view(inst, userid):
        raise NotVisible("附件不存在")
    return inst


def delete_file(userid: str, file_id: str) -> Dict[str, Any]:
    """Soft delete: the row and its bytes stay until the retention sweep."""
    conn = store.connection()
    row = store.get_file(conn, file_id)
    if row is None or row.get("trashed_at"):
        raise NotVisible("附件不存在")
    inst = _file_instance(conn, row, userid)
    if not _can_write_files(inst, _current_node(conn, inst), userid):
        raise Forbidden("只有发起人与当前节点处理人可以删除附件")
    with store.transaction() as conn2:
        fresh = store.trash_file(conn2, file_id)
        if fresh is None:
            raise Conflict("附件已被删除")
        store.add_event(conn2, inst["id"], "file.delete", node_key=row["node_key"],
                        actor=userid, detail={"file": row["name"]})
    return _file_out(fresh)


def restore_file(userid: str, file_id: str) -> Dict[str, Any]:
    """Put a trashed attachment back (only before its retention deadline)."""
    conn = store.connection()
    row = store.get_file(conn, file_id)
    if row is None or not row.get("trashed_at"):
        raise NotVisible("附件不在回收站")
    inst = _file_instance(conn, row, userid)
    if not _can_write_files(inst, _current_node(conn, inst), userid):
        raise Forbidden("只有发起人与当前节点处理人可以恢复附件")
    if ecn_files.trash_entry(row)["expired"]:
        raise Invalid("附件已超过回收站保留期，无法恢复")
    # The bytes never left the quota (the bin counts), so restoring adds
    # nothing; this only catches a limit that was lowered meanwhile.
    if store.file_usage(conn, inst["id"]) > ecn_files.instance_quota_bytes():
        raise QuotaExceeded("本单附件空间已超过上限，无法恢复")
    with store.transaction() as conn2:
        fresh = store.restore_file(conn2, file_id)
        if fresh is None:
            raise Conflict("附件已被恢复")
        store.add_event(conn2, inst["id"], "file.restore", node_key=row["node_key"],
                        actor=userid, detail={"file": row["name"]})
    return _file_out(fresh)


def files(userid: str, no: str, *, trash: bool = False) -> Dict[str, Any]:
    """Attachment list of one instance; ``trash=True`` is the recycle bin."""
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    node = _current_node(conn, inst)
    can_write = _can_write_files(inst, node, userid)
    if trash:
        if not can_write:
            raise Forbidden("只有发起人与当前节点处理人可以查看附件回收站")
        ecn_files.purge_expired(inst["id"])
    titles = _node_titles(conn, inst["id"])
    items = []
    for row in store.list_files(conn, inst["id"], trash=trash):
        item = _file_out(row, titles)
        if trash:
            entry = ecn_files.trash_entry(row)
            item["remain_days"] = entry["remain_days"]
            item["expired"] = entry["expired"]
        items.append(item)
    return {"files": items, "count": len(items), "trash": trash,
            "usage": store.file_usage(conn, inst["id"]),
            "limit": ecn_files.instance_quota_bytes(),
            "trash_days": ecn_files.trash_days(),
            "can_write": can_write}


def file_for_download(userid: str, file_id: str) -> Dict[str, Any]:
    """The row behind one download/preview, after instance visibility + trash."""
    conn = store.connection()
    row = store.get_file(conn, file_id)
    if row is None or row.get("trashed_at"):
        raise NotVisible("附件不存在")
    _file_instance(conn, row, userid)
    return row


# --- extra actions: add-sign / transfer / restart / terminate -----------------


def _active_or_invalid(userid: str) -> None:
    try:
        from agent.ecn_approval import directory as ecn_directory

        if ecn_directory.roster_ready() and not ecn_directory.is_active(userid):
            raise Invalid(f"「{user_name(userid)}」已离职或停用，不能作为处理人")
    except Invalid:
        raise
    except Exception:                              # pragma: no cover - optional roster
        pass


def add_sign(userid: str, no: str, users: Sequence[str],
             opinion: str = "") -> Dict[str, Any]:
    """加签知会（方案 T7/T21）：只加 watchers + 知会通知，不产生待办。"""
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    node = _current_node(conn, inst)
    if not _can_act(inst, node, userid):
        raise Forbidden("你不是当前节点处理人")
    targets = [str(u).strip() for u in users or [] if str(u).strip()]
    if not targets:
        raise FieldInvalid("users", "请选择要知会的人")
    assignees = store.loads(node.get("assignees"), [])
    watchers = store.loads(node.get("watchers"), [])
    added = [u for u in dict.fromkeys(targets) if u not in assignees and u not in watchers]
    if not added:
        raise Invalid("所选人员已在知会名单中")
    for target in added:
        _active_or_invalid(target)
    with store.transaction() as conn2:
        store.set_node(conn2, inst["id"], node["node_key"],
                       watchers=store.dumps(watchers + added))
        store.add_action(conn2, inst["id"], node["node_key"], "add_sign", userid,
                         opinion=opinion, target=",".join(added))
        store.add_event(conn2, inst["id"], "node.add_sign", node_key=node["node_key"],
                        actor=userid, detail={"users": added, "opinion": opinion})
        for target in added:
            store.push_notice(conn2, target, title=f"ECN 知会：{inst['no']}",
                              body=f"{user_name(userid)} 在「{node['title']}」加签知会了你",
                              group_key="todo", kind="mention",
                              instance_id=inst["id"],
                              detail_url=f"/ecn?no={inst['no']}&view=timeline")
    ecn_notify.push_many(added, f"ECN 知会：{inst['no']}",
                         f"{user_name(userid)} 加签知会了你", inst["no"])
    return {"no": inst["no"], "watchers": watchers + added}


def transfer(userid: str, no: str, to: str, opinion: str = "") -> Dict[str, Any]:
    """转交（方案 T8）：两条记录（转交动作 + 事件），待办改派给新处理人。"""
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    node = _current_node(conn, inst)
    if not _can_act(inst, node, userid):
        raise Forbidden("你不是当前节点处理人")
    to = str(to or "").strip()
    if not to or to == userid:
        raise FieldInvalid("to", "请选择另一位处理人")
    _active_or_invalid(to)
    assignees = store.loads(node.get("assignees"), [])
    if userid not in assignees:
        raise Forbidden("你不是当前节点处理人")
    new_users = [u for u in assignees if u != userid]
    if to not in new_users:
        new_users.append(to)
    with store.transaction() as conn2:
        store.set_node(conn2, inst["id"], node["node_key"],
                       assignees=store.dumps(new_users))
        task = store.rows(conn2, "SELECT * FROM ecn_tasks WHERE node_id = ? AND userid = ?"
                           " AND status = 'open'", (node["id"], userid))
        store.close_task_for(conn2, node["id"], userid, "transferred")
        due = (task[0].get("due_at") if task else "") or _due()
        store.create_tasks(conn2, inst["id"], node, [to], due_at=due)
        store.add_action(conn2, inst["id"], node["node_key"], "transfer", userid,
                         opinion=opinion, target=to)
        store.add_event(conn2, inst["id"], "node.transfer", node_key=node["node_key"],
                        actor=userid, detail={"from": userid, "to": to,
                                              "opinion": opinion})
        store.push_notice(conn2, to, title=f"ECN 转交给你的待办：{inst['no']}",
                          body=f"{user_name(userid)} 把「{node['title']}」转交给了你",
                          group_key="todo", kind="transfer",
                          instance_id=inst["id"],
                          detail_url=f"/ecn?no={inst['no']}&view=form")
    ecn_notify.push_many([to], f"ECN 转交：{inst['no']}",
                         f"{user_name(userid)} 转交了「{node['title']}」", inst["no"])
    return {"no": inst["no"], "assignees": new_users}


def restart(userid: str, no: str) -> Dict[str, Any]:
    """重新发起（方案 T10）：表单照抄，新单 ``restart_of`` 指向原单。"""
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    if inst["status"] not in ("rejected", "revoked"):
        raise Conflict("只有已拒绝 / 已撤销的单据可以重新发起")
    if not (is_admin(userid) or inst["starter"] == userid):
        raise Forbidden("只有发起人或管理员可以重新发起")
    form = store.loads(inst.get("form_data"), {})
    cust_node = store.get_node(conn, inst["id"], "n_cust")
    contact = (store.loads(cust_node.get("assignees"), []) or [userid])[0] \
        if cust_node else userid
    result = create_instance(userid, form, contact=contact)
    with store.transaction() as conn2:
        conn2.execute("UPDATE ecn_instances SET restart_of = ? WHERE no = ?",
                      (inst["no"], result["no"]))
        store.set_restarted_as(conn2, inst["id"], result["no"])
        store.add_event(conn2, result["id"], "instance.restart", actor=userid,
                        detail={"restart_of": inst["no"]})
        store.add_event(conn2, inst["id"], "instance.restarted", actor=userid,
                        detail={"restarted_as": result["no"]})
    return {"no": result["no"], "restart_of": inst["no"]}


def terminate(userid: str, no: str, reason: str) -> Dict[str, Any]:
    """管理员终止（方案 T33）：不改变已产生的审批记录，只收口待办。"""
    conn = store.connection()
    if not is_admin(userid):
        raise Forbidden("只有管理员可以终止单据")
    inst = _instance_or_404(no, userid)
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise FieldInvalid("reason", "终止原因至少 5 个字")
    if inst["status"] != "doing":
        raise Conflict("该单据已结束，不能终止")
    stamp = store.now_iso()
    with store.transaction() as conn2:
        for node in store.rows(conn2, "SELECT * FROM ecn_nodes WHERE instance_id = ?",
                               (inst["id"],)):
            if node["status"] in ("pending", "doing", "blocked"):
                store.close_tasks(conn2, node["id"], "terminated")
                store.set_node(conn2, inst["id"], node["node_key"], status="closed")
        store.set_instance_status(conn2, inst["id"], "revoked", current_node="",
                                  finished_at=stamp)
        conn2.execute("UPDATE ecn_instances SET terminated = 1 WHERE id = ?", (inst["id"],))
        store.add_action(conn2, inst["id"], "", "terminate", userid, opinion=reason)
        store.add_event(conn2, inst["id"], "instance.terminate", actor=userid,
                        detail={"reason": reason})
        store.push_notice(conn2, inst["starter"], title=f"ECN 已被终止：{inst['no']}",
                          body=f"{user_name(userid)} 终止了单据：{reason}",
                          group_key="system", kind="terminate",
                          instance_id=inst["id"], detail_url=f"/ecn?no={inst['no']}")
    return {"no": inst["no"], "status": "revoked", "terminated": True}


def cc_read_batch(userid: str, instance_ids: Sequence[str]) -> Dict[str, Any]:
    """批量已阅（方案 T28）：一次最多 200 条，只动自己那行。"""
    ids = [str(i) for i in instance_ids or [] if str(i).strip()]
    if len(ids) > 200:
        raise FieldInvalid("ids", "一次最多标记 200 条")
    updated = 0
    with store.transaction() as conn:
        for no in ids:
            inst = store.get_instance(conn, no)
            if inst is None or not can_view(inst, userid):
                continue
            before = store.row(conn, "SELECT read_at FROM ecn_cc WHERE instance_id = ?"
                               " AND userid = ?", (inst["id"], userid))
            if before is None or before.get("read_at"):
                continue
            store.mark_cc_read(conn, inst["id"], userid)
            updated += 1
    return {"updated": updated, "skipped": len(ids) - updated}


def field_changes(userid: str, no: str, *, limit: int = 100,
                  offset: int = 0) -> Dict[str, Any]:
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    limit = max(1, min(200, int(limit or 100)))
    return {"changes": store.list_field_changes(conn, inst["id"], limit=limit,
                                                offset=max(0, int(offset or 0))),
            "total": store.count_field_changes(conn, inst["id"])}


def duplicate_check(userid: str, part_no: str = "", ecn_no: str = "",
                    exclude: str = "") -> Dict[str, Any]:
    """同料号 / 同 ECN 编号的在途单据（方案 T31）。"""
    part_no = (part_no or "").strip()
    ecn_no = (ecn_no or "").strip()
    if not part_no and not ecn_no:
        return {"matches": []}
    conn = store.connection()
    matches = []
    for item in store.list_instances(conn, limit=1000):
        if item["status"] != "doing" or item["no"] == exclude:
            continue
        form = store.loads(item.get("form_data"), {})
        if (part_no and str(form.get("part_no") or "").strip() == part_no) or \
                (ecn_no and str(form.get("ecn_no") or "").strip() == ecn_no):
            matches.append({"no": item["no"], "title": item["title"],
                            "status": item["status"],
                            "current_node": item["current_node"],
                            "created_at": item["created_at"]})
    return {"matches": matches[:10]}


def drafts(userid: str) -> Dict[str, Any]:
    conn = store.connection()
    return {"drafts": [{**d, "form": store.loads(d.get("form_data"), {})}
                       for d in store.list_drafts(conn, userid)]}


def save_draft(userid: str, form: Dict[str, Any], template_id: str = "ecn") -> Dict[str, Any]:
    if not isinstance(form, dict):
        raise FieldInvalid("form", "草稿格式不正确")
    if len(store.dumps(form)) > 512 * 1024:
        raise FieldInvalid("form", "草稿过大")
    with store.transaction() as conn:
        draft_id = store.save_draft(conn, userid, template_id or "ecn", form)
    return {"id": draft_id, "saved_at": store.now_iso()}


def delete_draft(userid: str, draft_id: str) -> Dict[str, Any]:
    with store.transaction() as conn:
        if not store.delete_draft(conn, userid, draft_id):
            raise NotVisible("草稿不存在")
    return {"deleted": draft_id}


def comments(userid: str, no: str) -> Dict[str, Any]:
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    items = []
    for item in store.list_comments(conn, inst["id"]):
        items.append({**item, "author_name": user_name(item["author"]),
                      "mentions": store.loads(item.get("mentions"), []),
                      "files": store.loads(item.get("files"), [])})
    return {"comments": items}


def add_comment(userid: str, no: str, body: str, mentions: Sequence[str] = (),
                files: Sequence[str] = ()) -> Dict[str, Any]:
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    text = (body or "").strip()
    if not text:
        raise FieldInvalid("body", "评论不能为空")
    if len(text) > 1000:
        raise FieldInvalid("body", "评论不能超过 1000 字")
    node = _current_node(conn, inst)
    targets = [str(m).strip() for m in mentions or [] if str(m).strip()]
    with store.transaction() as conn2:
        cid = store.add_comment(conn2, inst["id"], (node or {}).get("node_key") or "",
                                userid, text, targets, files or ())
        for target in dict.fromkeys(targets):
            if target == userid:
                continue
            conn2.execute(
                "INSERT OR IGNORE INTO ecn_cc(instance_id, userid, node_key, source,"
                " read_at, created_at) VALUES(?,?,?, 'mention', ?, ?)",
                (inst["id"], target, (node or {}).get("node_key") or "",
                 store.now_iso(), store.now_iso()))
            store.push_notice(conn2, target, title=f"{user_name(userid)} 在 ECN 中提到了你",
                              body=f"{inst['no']}：{text[:60]}", group_key="todo",
                              kind="mention", instance_id=inst["id"],
                              detail_url=f"/ecn?no={inst['no']}&view=timeline")
        store.add_event(conn2, inst["id"], "comment", node_key=(node or {}).get("node_key") or "",
                        actor=userid, detail={"body": text[:100], "mentions": targets})
    ecn_notify.push_many([t for t in targets if t != userid],
                         f"{user_name(userid)} 提到了你", f"{inst['no']}：{text[:40]}",
                         inst["no"])
    return {"id": cid, "comment": {"author": userid, "body": text}}


# --- PDF templates -------------------------------------------------------------


def _pdf_out(row: Dict[str, Any]) -> Dict[str, Any]:
    """PDF template as the admin page shows it: no internal file ids leaked."""
    return {
        "id": row.get("id"), "name": row.get("name"),
        "file_id": row.get("file_id"),
        "field_map": store.loads(row.get("field_map"), {}),
        "is_default": bool(row.get("is_default")),
        "enabled": bool(row.get("enabled")),
        "uploaded_by": row.get("uploaded_by"),
        "uploaded_by_name": user_name(row.get("uploaded_by") or ""),
        "created_at": row.get("created_at"),
    }


def pdf_templates(userid: str) -> Dict[str, Any]:
    """模板库的 PDF 模板列表。管理员看全部，其他人只看启用中的（导出时可选）。"""
    conn = store.connection()
    admin = is_admin(userid)
    rows = store.list_pdf_templates(conn, enabled_only=not admin)
    return {"templates": [_pdf_out(r) for r in rows], "admin": admin}


def _assert_pdf_bytes(row: Dict[str, Any]) -> None:
    """A real PDF starts with ``%PDF``; an encrypted/broken file is not usable."""
    try:
        with open(ecn_files.abs_path(row), "rb") as handle:
            head = handle.read(5)
    except OSError:
        head = b""
    if head[:4] != b"%PDF":
        with store.transaction() as conn:
            store.remove_file(conn, row["id"])
        ecn_files.delete_bytes(row)
        raise Invalid("模板不是有效的 PDF（缺少 %PDF 文件头）")


def upload_pdf_template(userid: str, name: str, filename: str, chunks,
                        field_map: Optional[Dict[str, Any]] = None,
                        is_default: bool = False) -> Dict[str, Any]:
    if not is_admin(userid):
        raise Forbidden("只有管理员可以管理 PDF 模板")
    if not filename.lower().endswith(".pdf"):
        raise Invalid("模板必须是 PDF 文件")
    if field_map is not None and not isinstance(field_map, dict):
        raise Invalid("field_map 必须是「ECN 字段 key → PDF 域名称」的对象")
    row = ecn_files.save_upload("_pdf_templates", "templates", "", filename, chunks,
                                uploader=userid)
    _assert_pdf_bytes(row)
    with store.transaction() as conn:
        tid = store.add_pdf_template(conn, name or filename, row["id"], field_map or {},
                                     userid, 1 if is_default else 0)
        fresh = store.row(conn, "SELECT * FROM ecn_pdf_templates WHERE id = ?", (tid,))
    return {"id": tid, "name": name or filename, "template": _pdf_out(fresh or {})}


def update_pdf_template(userid: str, template_id: str, action: str) -> Dict[str, Any]:
    """``disable`` / ``enable`` / ``default`` —— 停用可逆，误停不用重传。"""
    if not is_admin(userid):
        raise Forbidden("只有管理员可以管理 PDF 模板")
    action = (action or "").strip()
    with store.transaction() as conn:
        if action == "disable":
            row = store.disable_pdf_template(conn, template_id)
        elif action == "enable":
            row = store.enable_pdf_template(conn, template_id)
        elif action == "default":
            row = store.set_default_pdf_template(conn, template_id)
        else:
            raise Invalid(f"未知操作：{action or '（空）'}")
    if row is None:
        raise NotVisible("模板不存在")
    return {"id": template_id, "template": _pdf_out(row)}


def delete_pdf_template(userid: str, template_id: str) -> Dict[str, Any]:
    if not is_admin(userid):
        raise Forbidden("只有管理员可以管理 PDF 模板")
    with store.transaction() as conn:
        row = store.disable_pdf_template(conn, template_id)
    if row is None:
        raise NotVisible("模板不存在")
    return {"id": template_id, "enabled": 0}


# --- read models --------------------------------------------------------------


def _brief(inst: Dict[str, Any], userid: str) -> Dict[str, Any]:
    conn = store.connection()
    node = _current_node(conn, inst)
    cc_rows = store.list_cc(conn, inst["id"])
    is_cc = any(c["userid"] == userid for c in cc_rows)
    cc_read = any(c["userid"] == userid and c["read_at"] for c in cc_rows)
    task = store.row(conn, "SELECT * FROM ecn_tasks WHERE instance_id = ? AND userid = ?"
                           " AND status = 'open'", (inst["id"], userid))
    form = store.loads(inst.get("form_data"), {})
    return {
        "no": inst["no"], "title": inst["title"], "status": inst["status"],
        "source": inst.get("source") or "", "starter": inst.get("starter") or "",
        "starter_name": user_name(inst.get("starter") or ""),
        "part_no": form.get("part_no") or "", "part_name": form.get("part_name") or "",
        "partner": form.get("partner") or "",
        "current_node": inst.get("current_node") or "",
        "current_title": (node or {}).get("title") or "",
        "current_status": (node or {}).get("status") or "",
        "updated_at": inst.get("updated_at") or "",
        "created_at": inst.get("created_at") or "",
        "cc": is_cc, "cc_read": cc_read, "todo": bool(task),
        "blocked": bool(node and node.get("status") == "blocked"),
        "rework": int(inst.get("rework_count") or 0),
        "id": inst["id"],
        "due": (node or {}).get("due_at") or "",
        "sla_stage": int((node or {}).get("remind_stage") or 0),
        "overdue": _overdue((node or {}).get("due_at") or ""),
    }


def _overdue(due: str) -> bool:
    try:
        return bool(due) and datetime.strptime(str(due)[:19], "%Y-%m-%dT%H:%M:%S") < datetime.now()
    except ValueError:
        return False


def _maybe_sweep() -> None:
    try:
        from agent.ecn_approval import sweep

        sweep.scan()
    except Exception:                              # pragma: no cover - never blocks a read
        logger.warning("ecn: SLA sweep skipped", exc_info=True)


def list_instances(userid: str, tab: str = "todo", *, q: str = "", status: str = "",
                   source: str = "", date_from: str = "", date_to: str = "",
                   limit: int = 20, page: int = 1, size: int = 20) -> Dict[str, Any]:
    """五个列表 + 草稿（方案 E6）：关键字 / 来源 / 时间范围 / 分页。"""
    _maybe_sweep()
    conn = store.connection()
    all_rows = store.list_instances(conn, limit=1000)
    briefs = [_brief(inst, userid) for inst in all_rows]
    done_nos = {r["instance_id"] for r in store.rows(
        conn, "SELECT DISTINCT instance_id FROM ecn_actions WHERE actor = ?"
              " AND action IN ('agree', 'return', 'reject', 'skip')", (userid,))}
    mine_done = [b for b in briefs if b["id"] in done_nos]

    def _draft(item):
        return {"no": "", "id": item["id"], "title": "未提交草稿",
                "status": "draft", "part_no": "", "source": "",
                "starter": userid, "starter_name": user_name(userid),
                "created_at": item["updated_at"], "updated_at": item["updated_at"],
                "current_node": "", "todo": False, "cc": False, "due": "",
                "overdue": False, "sla_stage": 0, "draft": True}

    drafts_tab = [_draft(d) for d in store.list_drafts(conn, userid)]
    tabs = {
        "todo": [b for b in briefs if b["todo"]],
        "done": mine_done,
        "started": [b for b in briefs if b["starter"] == userid],
        "cc": [b for b in briefs if b["cc"]],
        "draft": drafts_tab,
        "all": briefs if is_admin(userid) else [],
    }
    counts = {k: len(v) for k, v in tabs.items()}
    if tab not in tabs:
        tab = "todo"
    rows_out = tabs[tab]
    if q:
        needle = q.lower()
        rows_out = [r for r in rows_out
                    if needle in (r["no"] + r["title"] + r["part_no"]).lower()]
    if status:
        rows_out = [r for r in rows_out if r["status"] == status]
    if source:
        rows_out = [r for r in rows_out if r["source"] == source]
    if date_from:
        rows_out = [r for r in rows_out if (r["created_at"] or "")[:10] >= date_from]
    if date_to:
        rows_out = [r for r in rows_out if (r["created_at"] or "")[:10] <= date_to]
    total = len(rows_out)
    size = max(1, min(100, int(size or 20)))
    page = max(1, int(page or 1))
    if limit and limit != 20:                      # 兼容旧调用（limit 直接截断）
        size = max(1, min(1000, int(limit)))
        page = 1
    start = (page - 1) * size
    return {"tab": tab, "counts": counts, "total": total, "page": page,
            "size": size, "rows": rows_out[start:start + size],
            "notices_unread": store.unread_notices(conn, userid),
            "notice_counts": store.notice_counts(conn, userid)}


def detail(userid: str, no: str) -> Dict[str, Any]:
    _maybe_sweep()
    conn = store.connection()
    inst = _instance_or_404(no, userid)
    nodes = store.rows(conn, "SELECT * FROM ecn_nodes WHERE instance_id = ? ORDER BY row_index, rowid",
                       (inst["id"],))
    for node in nodes:
        node["assignees"] = store.loads(node.get("assignees"), [])
        node["watchers"] = store.loads(node.get("watchers"), [])
        node["node_data"] = store.loads(node.get("node_data"), {})
    cur = next((n for n in nodes if n["node_key"] == inst.get("current_node")), None)
    cc = store.list_cc(conn, inst["id"])
    for item in cc:
        item["name"] = user_name(item["userid"])
    data = templates.load()
    titles = {n["node_key"]: n["title"] for n in nodes}
    file_rows = [_file_out(row, titles)
                 for row in store.list_files(conn, inst["id"])]
    can_write_files = _can_write_files(inst, cur, userid)
    return {
        "instance": {
            **{k: inst[k] for k in ("no", "title", "status", "starter", "source",
                                    "current_node", "stage_seq", "rework_count",
                                    "created_at", "updated_at", "finished_at",
                                    "terminated", "restart_of", "template_version")},
            "starter_name": user_name(inst["starter"]),
            "form": store.loads(inst.get("form_data"), {}),
        },
        "nodes": nodes,
        "cc": cc,
        "files": file_rows,
        "files_usage": store.file_usage(conn, inst["id"]),
        "files_limit": ecn_files.instance_quota_bytes(),
        "comments": [{**c, "author_name": user_name(c["author"]),
                      "mentions": store.loads(c.get("mentions"), []),
                      "files": store.loads(c.get("files"), [])}
                     for c in store.list_comments(conn, inst["id"])],
        "actions": store.list_actions(conn, inst["id"]),
        "events": store.list_events(conn, inst["id"]),
        "tasks": store.rows(conn, "SELECT * FROM ecn_tasks WHERE instance_id = ?",
                            (inst["id"],)),
        "template": {"id": data.get("id"), "name": data.get("name"), "version": data.get("version"),
                     "stages": templates.stages(data), "lanes": templates.lanes(data),
                     "groups": (data.get("form") or {}).get("groups") or [],
                     "nodes": data.get("nodes") or [],
                     "members": data.get("members") or {},
                     "start": data.get("start") or {}},
        "me": {
            "userid": userid, "name": user_name(userid), "admin": is_admin(userid),
            "is_starter": inst["starter"] == userid,
            "is_cc": any(c["userid"] == userid for c in cc),
            "cc_read": any(c["userid"] == userid and c["read_at"] for c in cc),
            "can_act": _can_act(inst, cur, userid),
            "can_assign": (inst["status"] == "doing" and (
                is_admin(userid) or inst["starter"] == userid
                or (cur is not None and (userid in _assignees(cur) or userid in _watchers(cur))))),
            "can_revoke": (inst["status"] == "doing" and
                           (is_admin(userid) or inst["starter"] == userid)),
            "can_write_files": can_write_files,
            "can_cc_read": any(c["userid"] == userid and not c["read_at"] for c in cc),
            "can_terminate": inst["status"] == "doing" and is_admin(userid),
            "can_restart": (inst["status"] in ("rejected", "revoked")
                            and (is_admin(userid) or inst["starter"] == userid)),
            "can_add_sign": _can_act(inst, cur, userid),
            "can_transfer": _can_act(inst, cur, userid),
            "editable_fields": sorted(editable_fields(
                inst, (cur or {}).get("node_key") or "", userid, data)),
            "deliverables": (templates.node_map(data).get(
                (cur or {}).get("node_key") or "") or {}).get("deliverables") or [],
            "field_changes": store.count_field_changes(conn, inst["id"]),
        },
        "roles": templates.roles(data),
    }


def notices(userid: str, *, limit: int = 30, offset: int = 0,
            group: str = "", unread_only: bool = False) -> Dict[str, Any]:
    conn = store.connection()
    return {"unread": store.unread_notices(conn, userid),
            "counts": store.notice_counts(conn, userid),
            "group": group or "", "offset": int(offset or 0),
            "items": store.list_notices(conn, userid, limit=limit, offset=offset,
                                        group_key=group, unread_only=unread_only)}


def read_notices(userid: str, ids: Optional[Sequence[str]] = None,
                 mark_all: bool = False) -> Dict[str, Any]:
    # Keep the original contract: an empty ``ids`` means "all my notices".
    ids = [str(i) for i in (ids or []) if str(i).strip()]
    with store.transaction() as conn:
        n = store.read_notices(conn, userid, ids)
    return {"marked": n}
