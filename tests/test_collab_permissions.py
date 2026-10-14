"""B2 self-checks: the permission matrix and the archive read-only rule.

The matrix is written out explicitly — role × action → allowed / 404 / 403 —
because that is the artefact the design promises (§14「权限矩阵用例」, 40+
assertions). Two invariants it protects:

- a non-member gets **404**, never 403 (403 would confirm the flow exists);
- a flow member without node rights gets **403** on writes but still reads.
"""

from __future__ import annotations

import pytest

from agent.collab import service, store
from config import conf

ADMIN = "session_web_admin"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """A flow with each role represented, on a throwaway root."""
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    store.close_all()
    names = {"owner01": "张三", "member01": "李四", "viewer01": "王五"}
    made = service.create_flow("owner01", "供应商准入评审", root_title="根节点",
                               names=names)
    flow_id, root_id = made["flow_id"], made["root_node_id"]
    service.invite("owner01", flow_id, root_id, ["member01"], names=names)
    store.add_flow_member(flow_id, "viewer01", "王五")      # sees the tree, cannot edit
    child = service.create_node("member01", flow_id, root_id, "资质审核")

    world = {
        "ids": {"flow": flow_id, "root": root_id, "child": child["id"]},
        "owner": "owner01",
        "member": "member01",
        "viewer": "viewer01",
        "outsider": "outsider01",
        "admin": ADMIN,
        "names": names,
    }
    yield world
    store.close_all()


def _uploaded(ids, userid="member01") -> str:
    return store.add_file_with_name(
        ids["flow"], ids["root"], "result", "报价单.xlsx", ".xlsx", 10, userid
    )["id"]


def _expected(exc):
    def run(action, user, ids):
        if exc is None:
            action(user, ids)
            return
        with pytest.raises(exc):
            action(user, ids)
    return run


# --- the matrix --------------------------------------------------------------

# (action, role, expected exception) — `None` = allowed.
# Roles: admin / owner / member (node member) / viewer (flow member, read-only
# on the node) / outsider (not a member at all).
MATRIX = [
    # reads -------------------------------------------------------------------
    ("view_flow", "admin", None),
    ("view_flow", "owner", None),
    ("view_flow", "member", None),
    ("view_flow", "viewer", None),
    ("view_flow", "outsider", service.NotVisible),
    ("view_node", "member", None),
    ("view_node", "viewer", None),
    ("view_node", "outsider", service.NotVisible),
    ("list_events", "viewer", None),
    ("list_events", "outsider", service.NotVisible),
    # node writes -------------------------------------------------------------
    ("rename_node", "admin", None),
    ("rename_node", "owner", None),
    ("rename_node", "member", None),
    ("rename_node", "viewer", service.Forbidden),
    ("rename_node", "outsider", service.NotVisible),
    ("describe_node", "member", None),
    ("describe_node", "viewer", service.Forbidden),
    ("set_status", "member", None),
    ("set_status", "viewer", service.Forbidden),
    ("create_child", "member", None),
    ("create_child", "viewer", service.Forbidden),
    ("create_child", "outsider", service.NotVisible),
    ("create_top_node", "owner", None),
    ("create_top_node", "member", service.Forbidden),
    ("create_top_node", "viewer", service.Forbidden),
    # node deletion: creator or flow owner only -------------------------------
    ("delete_child", "member", None),
    ("delete_child", "viewer", service.Forbidden),
    ("delete_child", "outsider", service.NotVisible),
    ("delete_root", "owner", None),
    ("delete_root", "member", service.Forbidden),
    # members -----------------------------------------------------------------
    ("invite", "owner", None),
    ("invite", "member", None),
    ("invite", "viewer", service.Forbidden),
    ("remove_node_member", "member", None),
    ("remove_node_member", "viewer", service.Forbidden),
    ("remove_flow_member", "owner", None),
    ("remove_flow_member", "member", service.Forbidden),
    ("remove_flow_member", "admin", None),
    ("remove_creator", "owner", service.Forbidden),
    # flow-level --------------------------------------------------------------
    ("rename_flow", "owner", None),
    ("rename_flow", "member", service.Forbidden),
    ("archive", "owner", None),
    ("archive", "member", service.Forbidden),
    # discussions -------------------------------------------------------------
    ("post_message", "member", None),
    ("post_message", "viewer", service.Forbidden),
    ("post_message", "outsider", service.NotVisible),
    ("delete_other_message", "member", None),
    ("delete_other_message", "viewer", service.Forbidden),
    ("set_result_note", "member", None),
    ("set_result_note", "viewer", service.Forbidden),
    # files -------------------------------------------------------------------
    ("delete_file", "owner", None),
    ("delete_file", "member", None),
    ("delete_file", "viewer", service.Forbidden),
    ("purge_file", "owner", None),
    ("purge_file", "member", service.Forbidden),
    ("purge_file", "admin", None),
    ("mark_current", "member", None),
    ("mark_current", "viewer", service.Forbidden),
    ("clear_trash", "owner", None),
    ("clear_trash", "member", service.Forbidden),
    # unread ------------------------------------------------------------------
    ("mark_read", "member", None),
    ("mark_read", "outsider", service.NotVisible),
]


def _actions():
    def owner_message(ids):
        """A message authored by someone *else* than the actor under test."""
        return service.post_message("owner01", ids["flow"], ids["root"],
                                    "别人的讨论", name="张三")["message"]["id"]

    def file_id(ids):
        return _uploaded(ids)

    return {
        "view_flow": lambda u, f: service.flow_detail(f["flow"], u),
        "view_node": lambda u, f: service.node_detail(f["flow"], f["root"], u),
        "list_events": lambda u, f: service.list_events(f["flow"], u),
        "rename_node": lambda u, f: service.rename_node(u, f["flow"], f["root"], "改名"),
        "describe_node": lambda u, f: service.describe_node(u, f["flow"], f["root"], "说明"),
        "set_status": lambda u, f: service.set_node_status(u, f["flow"], f["root"], "doing"),
        "create_child": lambda u, f: service.create_node(u, f["flow"], f["root"], "新增"),
        "create_top_node": lambda u, f: service.create_node(u, f["flow"], "", "顶层"),
        "delete_child": lambda u, f: service.delete_node(u, f["flow"], f["child"]),
        "delete_root": lambda u, f: service.delete_node(u, f["flow"], f["root"]),
        "invite": lambda u, f: service.invite(u, f["flow"], f["root"], ["newbie01"]),
        "remove_node_member": lambda u, f: service.remove_node_member(
            u, f["flow"], f["root"], "member01"),
        "remove_flow_member": lambda u, f: service.remove_flow_member(
            u, f["flow"], "viewer01"),
        "remove_creator": lambda u, f: service.remove_flow_member(u, f["flow"], "owner01"),
        "rename_flow": lambda u, f: service.rename_flow(u, f["flow"], "新名字"),
        "archive": lambda u, f: service.archive_flow(u, f["flow"]),
        "post_message": lambda u, f: service.post_message(u, f["flow"], f["root"], "内容"),
        "delete_other_message": lambda u, f: service.delete_message(
            u, f["flow"], f["root"], owner_message(f)),
        "set_result_note": lambda u, f: service.set_result_note(
            u, f["flow"], f["root"], "以 v2 为准"),
        "delete_file": lambda u, f: service.delete_file(u, f["flow"], file_id(f)),
        "purge_file": lambda u, f: service.purge_file(u, f["flow"], file_id(f)),
        "mark_current": lambda u, f: service.mark_current_file(u, f["flow"],
                                                              f["root"], file_id(f)),
        "clear_trash": lambda u, f: service.clear_trash(u, f["flow"]),
        "mark_read": lambda u, f: service.mark_read(u, f["flow"], f["root"]),
    }


@pytest.mark.parametrize("action_name,role,expected", MATRIX,
                         ids=[f"{a}-{r}" for a, r, _ in MATRIX])
def test_permission_matrix(world, action_name, role, expected):
    user = world[role]
    ids = world["ids"]
    if action_name in ("delete_file", "purge_file", "mark_current", "clear_trash"):
        _uploaded(ids)                                       # something to act on
        if action_name == "clear_trash":
            store.soft_delete_file(_uploaded(ids, "owner01"), "owner01")
    _expected(expected)(_actions()[action_name], user, ids)


def test_the_matrix_is_the_40_assertions_the_design_promises():
    assert len(MATRIX) >= 40


def test_outsider_404_and_member_403_are_distinguishable(world):
    """404 vs 403 is the anti-probing rule, so assert the two messages differ."""
    ids = world["ids"]
    with pytest.raises(service.NotVisible) as outsider:
        service.rename_node(world["outsider"], ids["flow"], ids["root"], "改名")
    with pytest.raises(service.Forbidden) as viewer:
        service.rename_node(world["viewer"], ids["flow"], ids["root"], "改名")
    assert outsider.value.code == 404 and viewer.value.code == 403
    assert "无权" in str(outsider.value) or "不存在" in str(outsider.value)

    # …while the same viewer still reads the node: visibility is flow-level.
    detail = service.node_detail(ids["flow"], ids["root"], world["viewer"])
    assert detail["can_edit"] is False and detail["writable"] is True


# --- archive read-only -------------------------------------------------------

ARCHIVED_WRITES = [
    ("rename_node", lambda u, f: service.rename_node(u, f["flow"], f["root"], "改名")),
    ("describe_node", lambda u, f: service.describe_node(u, f["flow"], f["root"], "改")),
    ("set_status", lambda u, f: service.set_node_status(u, f["flow"], f["root"], "doing")),
    ("create_child", lambda u, f: service.create_node(u, f["flow"], f["root"], "新增")),
    ("delete_node", lambda u, f: service.delete_node(u, f["flow"], f["child"])),
    ("invite", lambda u, f: service.invite(u, f["flow"], f["root"], ["newbie01"])),
    ("remove_flow_member", lambda u, f: service.remove_flow_member(u, f["flow"], "member01")),
    ("rename_flow", lambda u, f: service.rename_flow(u, f["flow"], "新名字")),
    ("post_message", lambda u, f: service.post_message(u, f["flow"], f["root"], "内容")),
    ("set_result_note", lambda u, f: service.set_result_note(u, f["flow"], f["root"], "x")),
    ("delete_file", lambda u, f: service.delete_file(u, f["flow"], _uploaded(f))),
    ("purge_file", lambda u, f: service.purge_file(u, f["flow"], _uploaded(f))),
    ("restore_file", lambda u, f: service.restore_file(u, f["flow"], _uploaded(f))),
    ("clear_trash", lambda u, f: service.clear_trash(u, f["flow"])),
    ("mark_current", lambda u, f: service.mark_current_file(
        u, f["flow"], f["root"], _uploaded(f))),
]


@pytest.mark.parametrize("label,action", ARCHIVED_WRITES, ids=[w[0] for w in ARCHIVED_WRITES])
def test_archived_flow_is_read_only_for_every_writer(world, label, action):
    """Archive blocks content writes too — the v0.29 gap, checked per path.

    Admins are included on purpose: archive is a business state, not a
    permission level (§10#46).
    """
    ids = world["ids"]
    service.archive_flow(world["owner"], ids["flow"], "张三")
    for role in (world["owner"], world["admin"], world["member"]):
        with pytest.raises(service.Archived):
            action(role, ids)
    assert service.flow_detail(ids["flow"], world["member"])["writable"] is False


def test_archived_flow_still_reads_and_marks_read(world):
    """Archive stops writes, not reading — and the personal cursor is not a write.

    Marking read is per-user bookkeeping, not a change to the flow, so it stays
    available (and archive clears the cursors anyway, §10#46).
    """
    ids = world["ids"]
    service.archive_flow(world["owner"], ids["flow"], "张三")
    detail = service.node_detail(ids["flow"], ids["root"], world["member"])
    assert detail["writable"] is False and detail["can_edit"] is False
    assert service.mark_read(world["member"], ids["flow"], ids["root"]) >= 0


def test_archive_closes_open_tasks_and_unarchive_restores_only_those(world):
    """Un-archive is not a general undo: other closures stay closed.

    A task that was already finished for its own reason (here: handed over)
    before the archive must not come back to life — otherwise un-archiving puts
    two people back on the same work (§4 决策 79).
    """
    ids = world["ids"]
    open_task = store.upsert_task(ids["flow"], ids["root"], "member01", "owner01")
    finished = store.upsert_task(ids["flow"], ids["child"], "viewer01", "owner01")
    store.update_task(finished["id"], closed_at=store.now_ms(), closed_reason="handover")

    service.archive_flow(world["owner"], ids["flow"], "张三")
    assert store.require_task(open_task["id"])["closed_reason"] == "flow_archived"
    assert store.require_task(finished["id"])["closed_reason"] == "handover"

    service.unarchive_flow(world["owner"], ids["flow"], "张三")
    assert store.require_task(open_task["id"])["closed_at"] == 0
    still = store.require_task(finished["id"])
    assert still["closed_reason"] == "handover" and still["closed_at"] > 0
    assert service.flow_detail(ids["flow"], world["member"])["writable"] is True


def test_unarchive_and_archive_are_idempotent(world):
    ids = world["ids"]
    service.archive_flow(world["owner"], ids["flow"])
    service.archive_flow(world["owner"], ids["flow"])
    assert len([e for e in service.list_events(ids["flow"], world["owner"])
                if e["action"] == "flow.archive"]) == 1
    service.unarchive_flow(world["owner"], ids["flow"])
    service.unarchive_flow(world["owner"], ids["flow"])
    assert len([e for e in service.list_events(ids["flow"], world["owner"])
                if e["action"] == "flow.unarchive"]) == 1


# --- node status × tasks -----------------------------------------------------


def test_status_done_closes_tasks_and_switching_back_does_not_revive(world):
    ids = world["ids"]
    task = store.upsert_task(ids["flow"], ids["root"], "member01", "owner01")

    service.set_node_status(world["owner"], ids["flow"], ids["root"], "done")
    assert store.require_task(task["id"])["closed_reason"] == "node_done"

    service.set_node_status(world["owner"], ids["flow"], ids["root"], "doing")
    assert store.require_task(task["id"])["closed_at"] > 0     # no revival
    assert store.require_task(task["id"])["closed_reason"] == "node_done"

    events = [e["action"] for e in service.list_events(ids["flow"], world["owner"])]
    assert events.count("node.status") == 2


def test_node_status_rejects_unknown_values(world):
    with pytest.raises(service.Invalid):
        service.set_node_status(world["owner"], world["ids"]["flow"],
                                world["ids"]["root"], "halfway")


# --- membership bookkeeping --------------------------------------------------


def test_invite_is_idempotent_and_creates_the_task(world):
    ids = world["ids"]
    again = service.invite(world["owner"], ids["flow"], ids["root"], ["member01"])
    assert again["added"] == []                                # already inside

    fresh = service.invite(world["owner"], ids["flow"], ids["root"], ["newbie01"],
                           respond_deadline=12345)
    assert fresh["added"] == ["newbie01"]
    task = store.get_task_for(ids["root"], "newbie01")
    assert task["respond_deadline"] == 12345 and task["assigned_by"] == "owner01"
    assert store.is_flow_member(ids["flow"], "newbie01")
    assert store.is_node_member(ids["root"], "newbie01")


def test_removing_a_member_clears_everything_and_logs(world):
    ids = world["ids"]
    store.set_last_read(ids["flow"], "viewer01", store.now_ms())

    service.remove_flow_member(world["owner"], ids["flow"], "viewer01", "张三")

    assert not store.is_flow_member(ids["flow"], "viewer01")
    assert store.get_last_read(ids["flow"], "viewer01") == 0
    actions = [e["action"] for e in service.list_events(ids["flow"], world["owner"])]
    assert actions[0] == "member.remove"
    with pytest.raises(service.NotVisible):
        service.flow_detail(ids["flow"], "viewer01")


def test_create_flow_validates_title_and_seeds_the_owner(world):
    with pytest.raises(service.Invalid):
        service.create_flow("owner01", "   ")
    made = service.create_flow("owner01", "第二个流程")
    detail = service.flow_detail(made["flow_id"], "owner01")
    assert detail["my_role"] == "owner" and detail["can_owner_act"] is True
    assert [m["role"] for m in detail["members"]] == ["owner"]


def test_only_own_flows_are_listed_fora_regular_user(world):
    service.create_flow("outsider01", "别人的流程")
    listed = {f["id"] for f in service.list_flows(world["member"])}
    assert world["ids"]["flow"] in listed
    assert len(listed) == 1
    assert len(service.list_flows(ADMIN)) == 2                 # admin sees every flow


def test_unread_is_zero_for_admin_and_counts_for_members(world):
    ids = world["ids"]
    service.post_message("owner01", ids["flow"], ids["root"], "请回一下", name="张三")
    assert service.unread_for(world["member"], ids["flow"]) == 1
    assert service.unread_for(ADMIN, ids["flow"]) == 0
    assert service.unread_for(world["outsider"], ids["flow"]) == 0

    service.mark_read(world["member"], ids["flow"], ids["root"])
    assert service.unread_for(world["member"], ids["flow"]) == 0


def test_mention_only_notifies_and_never_grants_edit_rights(world):
    ids = world["ids"]
    other = service.create_flow("owner01", "另一个流程")["flow_id"]
    store.add_flow_member(other, "member01", "李四")

    service.post_message("owner01", other, ids.setdefault("other_flow", other)
                         and store.list_nodes(other)[0]["id"], "顺便看下",
                         mentions=["viewer01"])

    root_of_other = store.list_nodes(other)[0]["id"]
    assert store.is_flow_member(other, "viewer01") is False     # mention ≠ membership
    with pytest.raises(service.NotVisible):
        service.node_detail(other, root_of_other, "viewer01")


def test_parse_json_list_accepts_the_shapes_the_api_receives():
    assert service.parse_json_list('["a","b"]') == ["a", "b"]
    assert service.parse_json_list("a,b c") == ["a", "b", "c"]
    assert service.parse_json_list(["x", " ", "y"]) == ["x", "y"]
    assert service.parse_json_list(None) == []
    assert service.parse_json_list("not json") == ["not", "json"]
