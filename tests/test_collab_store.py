"""B1 self-checks for the collaboration data layer.

The schema is where correctness is enforced (two partial unique indexes decide
"one display name per node" and "one current conclusion per node"), so most of
these tests check the *database* rule rather than the helper that usually
respects it: that is what has to hold under concurrency.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import pytest

from agent.collab import store
from config import conf


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """A throwaway collaboration database (default root is outside the workspace)."""
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    store.close_all()
    yield store
    store.close_all()


def _flow(creator="zhangsan", title="供应商准入评审"):
    made = store.create_flow(title=title, creator_id=creator, creator_name="张三")
    return made["flow_id"], made["root_node_id"]


def _child(flow_id, parent_id, title="子节点", creator="zhangsan"):
    return store.create_node(flow_id, parent_id, title, creator, creator_name="张三")


def _file(flow_id, node_id, name="报价单.xlsx", kind="result", userid="zhangsan", **kw):
    return store.add_file_with_name(
        flow_id, node_id, kind, name, ext=".xlsx", size=1024, userid=userid, **kw
    )


# --- schema ------------------------------------------------------------------


def test_schema_creation_is_idempotent_and_keeps_data(db):
    flow_id, _ = _flow()
    store.init_schema()                       # second boot
    store.close_all()
    assert store.get_flow(flow_id) is not None

    tables = {r["name"] for r in db._rows(
        store.connection(),
        "SELECT name FROM sqlite_master WHERE type='table'",
    )}
    for expected in store.TABLES:
        assert expected in tables
    indexes = {r["name"] for r in db._rows(
        store.connection(), "SELECT name FROM sqlite_master WHERE type='index'"
    )}
    assert {"uq_files_display", "uq_files_current"} <= indexes
    assert index_is_partial("uq_files_display")


def index_is_partial(name: str) -> bool:
    sql = store._one(
        store.connection(),
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
        (name,),
    )
    return bool(sql and "WHERE" in sql.upper())


def test_wal_mode_is_on(db):
    assert str(db._one(store.connection(), "PRAGMA journal_mode")).lower() == "wal"


# --- flows and tree ----------------------------------------------------------


def test_create_flow_makes_root_owner_and_event(db):
    flow_id, root_id = _flow()
    flow = store.get_flow(flow_id)
    assert flow["status"] == "active" and flow["creator_id"] == "zhangsan"

    root = store.get_node(root_id)
    assert root["parent_id"] == "" and root["depth"] == 0

    members = store.list_flow_members(flow_id)
    assert [(m["userid"], m["role"]) for m in members] == [("zhangsan", "owner")]
    assert store.is_node_member(root_id, "zhangsan")

    actions = [e["action"] for e in store.list_events(flow_id)]
    assert actions == ["flow.create"]


def test_create_node_inherits_members_and_depth(db):
    flow_id, root_id = _flow()
    store.add_node_member(root_id, "lisi", "李四", invited_by="zhangsan")
    child = _child(flow_id, root_id)

    assert child["depth"] == 1 and child["parent_id"] == root_id
    inherited = {m["userid"] for m in store.list_node_members(child["id"])}
    assert {"zhangsan", "lisi"} <= inherited
    assert store.list_events(flow_id)[0]["action"] == "node.create"


def test_create_node_rolls_back_when_parent_is_missing(db):
    flow_id, root_id = _flow()
    before = len(store.list_nodes(flow_id))
    with pytest.raises(store.NotFoundError):
        store.create_node(flow_id, "nod_missing", "孤儿", "zhangsan")
    assert len(store.list_nodes(flow_id)) == before
    assert len(store.list_events(flow_id)) == 1        # no node.create written


def test_build_tree_nests_children_and_sorts(db):
    flow_id, root_id = _flow()
    first = _child(flow_id, root_id, "第一")
    second = _child(flow_id, root_id, "第二")
    grand = _child(flow_id, first["id"], "孙节点")

    tree = store.build_tree(store.list_nodes(flow_id))
    assert [n["id"] for n in tree] == [root_id]
    kids = tree[0]["children"]
    assert [k["id"] for k in kids] == [first["id"], second["id"]]
    assert [c["id"] for c in kids[0]["children"]] == [grand["id"]]


def test_build_tree_surfaces_orphans_as_roots(db):
    rows = [
        {"id": "n1", "parent_id": "gone", "title": "孤儿", "sort_order": 1,
         "created_at": 1},
        {"id": "n2", "parent_id": "", "title": "根", "sort_order": 1, "created_at": 1},
    ]
    tree = store.build_tree(rows)
    assert sorted(n["id"] for n in tree) == ["n1", "n2"]
    assert tree[0]["children"] == []


def test_subtree_ids_and_delete_stats_then_cascade(db):
    flow_id, root_id = _flow()
    child = _child(flow_id, root_id, "B")
    grand = _child(flow_id, child["id"], "C")
    store.add_message(flow_id, grand["id"], "lisi", "谢谢", name="李四")
    _file(flow_id, grand["id"], "合同.pdf")

    assert set(store.subtree_ids(flow_id, child["id"])) == {child["id"], grand["id"]}
    assert store.node_delete_stats(flow_id, child["id"]) == {
        "nodes": 2, "messages": 1, "files": 1}

    binned = store.delete_subtree(flow_id, child["id"], "zhangsan", "张三")
    assert [f["display_name"] for f in binned] == ["合同.pdf"]
    assert [n["id"] for n in store.list_nodes(flow_id)] == [root_id]
    assert store.trash_rows([flow_id])[0]["id"] == binned[0]["id"]
    assert [e["action"] for e in store.list_events(flow_id)][0] == "node.delete"


def test_touch_refreshes_flow_and_node_on_write(db):
    flow_id, root_id = _flow()
    flow_before = store.get_flow(flow_id)["updated_at"]
    root_before = store.get_node(root_id)["updated_at"]

    time.sleep(0.02)
    child = _child(flow_id, root_id)                           # new child = branch change
    assert store.get_flow(flow_id)["updated_at"] > flow_before
    assert store.get_node(root_id)["updated_at"] > root_before

    flow_mid = store.get_flow(flow_id)["updated_at"]
    root_mid = store.get_node(root_id)["updated_at"]
    child_before = store.get_node(child["id"])["updated_at"]

    time.sleep(0.02)
    assert store.update_node(child["id"], title="改名了") is None
    assert store.get_flow(flow_id)["updated_at"] > flow_mid    # the flow moved
    assert store.get_node(child["id"])["updated_at"] > child_before
    # Editing the child is not an edit of the parent's own row.
    assert store.get_node(root_id)["updated_at"] == root_mid


# --- files -------------------------------------------------------------------


def test_file_rel_path_layout_matches_the_design(db):
    assert store.file_rel_path("flw_1", "nod_2", "result", "fil_a", ".pdf") == \
        "files/flw_1/nod_2/result/fil_a.pdf"
    assert store.file_rel_path("flw_1", "nod_2", "discussion", "fil_b", "docx") == \
        "files/flw_1/nod_2/discussion/fil_b.docx"


def test_display_name_dedup_and_free_after_delete(db):
    flow_id, root_id = _flow()
    first = _file(flow_id, root_id, "报价单.xlsx")
    second = _file(flow_id, root_id, "报价单.xlsx")
    third = _file(flow_id, root_id, "报价单.xlsx")
    assert [first["display_name"], second["display_name"], third["display_name"]] == \
        ["报价单.xlsx", "报价单(2).xlsx", "报价单(3).xlsx"]
    assert [first["stored_name"], second["stored_name"]] != \
        [third["stored_name"], first["stored_name"]]          # ids, never the name

    store.soft_delete_file(second["id"], "zhangsan", "张三")
    reused = _file(flow_id, root_id, "报价单.xlsx")
    assert reused["display_name"] == "报价单(2).xlsx"          # the freed number


def test_add_file_retries_after_display_name_collision(db, monkeypatch):
    flow_id, root_id = _flow()
    _file(flow_id, root_id, "报价单.xlsx")                     # occupies the name

    real = store.resolve_display_name
    calls = {"n": 0}

    def flaky(conn, node_id, kind, orig_name):
        calls["n"] += 1
        if calls["n"] == 1:
            return "报价单.xlsx"                                # force the index to fire
        return real(conn, node_id, kind, orig_name)

    monkeypatch.setattr(store, "resolve_display_name", flaky)
    saved = _file(flow_id, root_id, "报价单.xlsx")
    assert saved["display_name"] == "报价单(2).xlsx"
    assert calls["n"] >= 2


def test_concurrent_same_name_uploads_both_survive(db):
    """Two writers, one node, one name — nobody silently loses their file.

    The in-process write lock serialises these two threads, so the second one
    usually resolves ``(2)`` before it inserts. The partial unique index covers
    what the lock cannot see — a second *process*, or any future lock-free path —
    which is why the insert retries on IntegrityError rather than trusting the
    name it just computed.
    """
    flow_id, root_id = _flow()
    saved, errors = [], []

    def upload():
        try:
            saved.append(_file(flow_id, root_id, "并发.xlsx"))
        except Exception as exc:                       # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=upload) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert sorted(f["display_name"] for f in saved) == ["并发(2).xlsx", "并发.xlsx"]
    assert len({f["id"] for f in saved}) == 2
    assert len(store.list_files([flow_id], node_id=root_id, kind="result")) == 2


def test_current_conclusion_is_unique_per_node(db):
    flow_id, root_id = _flow()
    first = _file(flow_id, root_id, "报价单 v1.xlsx")
    second = _file(flow_id, root_id, "报价单 v2.xlsx")

    store.set_current_file(flow_id, root_id, first["id"], "zhangsan", "张三")
    store.set_current_file(flow_id, root_id, second["id"], "zhangsan", "张三")

    live = store.list_files(flow_ids=[flow_id], node_id=root_id, kind="result")
    assert [f["id"] for f in live if f["is_current"]] == [second["id"]]
    assert store.get_node(root_id)["result_note"] == "报价单 v2.xlsx"
    assert store.list_events(flow_id)[0]["action"] == "file.mark_current"


def test_deleting_the_current_conclusion_clears_the_note(db):
    flow_id, root_id = _flow()
    current = _file(flow_id, root_id, "结论.xlsx")
    store.set_current_file(flow_id, root_id, current["id"], "zhangsan")
    store.soft_delete_file(current["id"], "zhangsan")

    row = store.require_file(current["id"])
    assert row["deleted_at"] > 0 and row["is_current"] == 0
    assert store.get_node(root_id)["result_note"] == ""


def test_restore_renames_when_the_name_was_taken(db):
    flow_id, root_id = _flow()
    old = _file(flow_id, root_id, "合同.pdf")
    store.soft_delete_file(old["id"], "zhangsan")
    fresh = _file(flow_id, root_id, "合同.pdf")               # takes the plain name

    restored = store.restore_file(old["id"], "zhangsan", "张三")
    assert restored["display_name"] == "合同(2).pdf"
    live = [f["display_name"] for f in store.list_files(
        flow_ids=[flow_id], node_id=root_id)]
    assert sorted(live) == ["合同(2).pdf", "合同.pdf"]
    assert store.list_events(flow_id)[0]["action"] == "file.restore"
    assert fresh["display_name"] == "合同.pdf"


def test_purge_trash_removes_rubbish_rows(db):
    flow_id, root_id = _flow()
    old = _file(flow_id, root_id, "旧的.pdf")
    fresh = _file(flow_id, root_id, "新的.pdf")
    store.soft_delete_file(old["id"], "zhangsan")
    store.soft_delete_file(fresh["id"], "zhangsan")

    cutoff = store.retention_cutoff_ms(0)                      # everything deleted <= now
    purged = store.purge_trash([flow_id], older_than_ms=cutoff + 1)
    assert {r["id"] for r in purged} == {old["id"], fresh["id"]}
    assert store.trash_rows([flow_id]) == []

    # only rows deleted long ago are eligible when the cutoff is in the past
    keep = _file(flow_id, root_id, "保留.pdf")
    store.soft_delete_file(keep["id"], "zhangsan")
    assert store.purge_trash([flow_id], older_than_ms=store.now_ms() - 1000) == []
    assert len(store.trash_rows([flow_id])) == 1


def test_list_files_filters_by_kind_user_and_query(db):
    flow_id, root_id = _flow()
    _file(flow_id, root_id, "报告.pdf", kind="result")
    _file(flow_id, root_id, "截图.png", kind="discussion", userid="lisi")

    assert len(store.list_files([flow_id], node_id=root_id, kind="result")) == 1
    assert len(store.list_files([flow_id], userid="lisi")) == 1
    assert [f["display_name"] for f in store.list_files([flow_id], query="报告")] == \
        ["报告.pdf"]
    assert store.list_files([]) == []                          # no visible flows


# --- members -----------------------------------------------------------------


def test_owner_role_is_never_demoted(db):
    flow_id, _ = _flow()
    store.add_flow_member(flow_id, "zhangsan", "张三", role="member")
    assert store.list_flow_members(flow_id)[0]["role"] == "owner"


def test_remove_flow_member_clears_rights_reads_and_tasks(db):
    flow_id, root_id = _flow()
    store.add_flow_member(flow_id, "lisi", "李四")
    store.add_node_member(root_id, "lisi", "李四")
    store.set_last_read(flow_id, "lisi", store.now_ms())
    task = store.upsert_task(flow_id, root_id, "lisi", "zhangsan")

    store.remove_flow_member(flow_id, "lisi")

    assert not store.is_flow_member(flow_id, "lisi")
    assert not store.is_node_member(root_id, "lisi")
    assert store.get_last_read(flow_id, "lisi") == 0
    closed = store.require_task(task["id"])
    assert closed["closed_reason"] == "removed" and closed["closed_at"] > 0


def test_remove_node_member_keeps_flow_membership(db):
    flow_id, root_id = _flow()
    store.add_flow_member(flow_id, "lisi", "李四")
    store.add_node_member(root_id, "lisi", "李四")

    store.remove_node_member(root_id, "lisi")

    assert store.is_flow_member(flow_id, "lisi")               # still sees the tree
    assert not store.is_node_member(root_id, "lisi")           # just cannot edit


# --- messages ----------------------------------------------------------------


def test_message_mentions_and_cascading_soft_delete(db):
    flow_id, root_id = _flow()
    parent = store.add_message(flow_id, root_id, "zhangsan", "请看附件",
                               name="张三", mentions=["lisi", "wangwu"])
    store.add_message(flow_id, root_id, "lisi", "收到", name="李四",
                      parent_id=parent["id"])

    assert store.require_message(parent["id"])["mentions"] == ["lisi", "wangwu"]
    store.soft_delete_message(parent["id"], "zhangsan")

    assert all(m["deleted_at"] > 0 for m in store.list_messages(root_id))
    assert len(store.list_messages(root_id, include_deleted=False)) == 0


def test_newest_message_at_drives_the_unread_cursor(db):
    flow_id, root_id = _flow()
    store.add_message(flow_id, root_id, "lisi", "第一条")
    time.sleep(0.01)
    last = store.add_message(flow_id, root_id, "lisi", "第二条")

    assert store.newest_message_at(root_id) == last["created_at"]
    store.set_last_read(flow_id, "zhangsan", store.newest_message_at(root_id))
    assert store.get_last_read(flow_id, "zhangsan") == last["created_at"]

    store.set_last_read(flow_id, "zhangsan", 1)                 # never moves back
    assert store.get_last_read(flow_id, "zhangsan") == last["created_at"]


# --- tasks -------------------------------------------------------------------


def test_task_upsert_resets_progress_in_place(db):
    flow_id, root_id = _flow()
    first = store.upsert_task(flow_id, root_id, "lisi", "zhangsan", respond_deadline=111)
    store.update_task(first["id"], responded_at=222, handle_deadline=333, done_at=444)

    again = store.upsert_task(flow_id, root_id, "lisi", "wangwu", respond_deadline=555)

    assert again["id"] == first["id"]                          # one row per person+node
    assert again["responded_at"] == 0 and again["handle_deadline"] == 0
    assert again["done_at"] == 0 and again["assigned_by"] == "wangwu"
    assert again["respond_deadline"] == 555


def test_task_upsert_resets_a_terminal_row_fully(db):
    """A closed row reused for a new assignee must not stay "closed" (§13.6)."""
    flow_id, root_id = _flow()
    first = store.upsert_task(flow_id, root_id, "lisi", "zhangsan")
    store.update_task(first["id"], responded_at=1, handle_deadline=2, done_at=3,
                      handover_to="wangwu", handover_at=4, closed_at=5,
                      closed_reason="handover", remind_respond_at=6,
                      remind_handle_at=7, escalate_at=8)

    again = store.upsert_task(flow_id, root_id, "lisi", "zhangsan", respond_deadline=99)

    assert again["id"] == first["id"]
    assert (again["responded_at"], again["handle_deadline"], again["done_at"],
            again["closed_at"], again["closed_reason"], again["handover_to"],
            again["remind_respond_at"], again["remind_handle_at"],
            again["escalate_at"]) == (0, 0, 0, 0, "", "", 0, 0, 0)
    assert again["respond_deadline"] == 99


def test_task_upsert_keeps_progress_on_an_active_row(db):
    """Someone who already responded keeps their promise when re-invited.

    Pushing them back to "待响应" would force a second response for work they had
    already accepted (决策 54 / 96) — the regression this branch exists to prevent.
    """
    flow_id, root_id = _flow()
    task = store.upsert_task(flow_id, root_id, "lisi", "zhangsan", respond_deadline=10)
    store.update_task(task["id"], responded_at=111, handle_deadline=222,
                      remind_respond_at=333)

    again = store.upsert_task(flow_id, root_id, "lisi", "wangwu", respond_deadline=444)

    assert again["responded_at"] == 111 and again["handle_deadline"] == 222
    assert again["respond_deadline"] == 444 and again["assigned_by"] == "wangwu"
    assert again["remind_respond_at"] == 0          # the response reminder restarts


def test_close_open_tasks_can_spare_the_handover_owner(db):
    flow_id, root_id = _flow()
    mine = store.upsert_task(flow_id, root_id, "zhangsan", "zhangsan")
    other = store.upsert_task(flow_id, root_id, "lisi", "zhangsan")

    closed = store.close_open_tasks(root_id, "handover", except_user="zhangsan")

    assert closed == [other["id"]]
    assert store.require_task(other["id"])["closed_reason"] == "handover"
    assert store.require_task(mine["id"])["closed_at"] == 0


def test_reopen_archived_tasks_only_touches_archive_closures(db):
    flow_id, root_id = _flow()
    archived = store.upsert_task(flow_id, root_id, "lisi", "zhangsan")
    removed = store.upsert_task(flow_id, root_id, "wangwu", "zhangsan")
    store.update_task(archived["id"], closed_at=store.now_ms(),
                      closed_reason="flow_archived")
    store.update_task(removed["id"], closed_at=store.now_ms(), closed_reason="removed")

    assert store.reopen_archived_tasks(flow_id) == [archived["id"]]
    assert store.require_task(archived["id"])["closed_at"] == 0
    assert store.require_task(removed["id"])["closed_reason"] == "removed"


def test_close_flow_open_tasks_and_task_changes(db):
    flow_id, root_id = _flow()
    child = _child(flow_id, root_id)
    a = store.upsert_task(flow_id, root_id, "lisi", "zhangsan")
    b = store.upsert_task(flow_id, child["id"], "wangwu", "zhangsan")
    store.update_task(b["id"], done_at=store.now_ms())          # finished: not closed

    closed = store.close_flow_open_tasks(flow_id, "flow_archived")
    assert closed == [a["id"]]

    with store.transaction() as conn:
        store.add_task_change(conn, a["id"], "handle_deadline", 0, 999,
                              "lisi", "李四", reason="缺材料")
    changes = store.list_task_changes(a["id"])
    assert changes[0]["reason"] == "缺材料" and changes[0]["new_value"] == 999


def test_guards_reject_unknown_actions_and_reasons(db):
    flow_id, root_id = _flow()
    task = store.upsert_task(flow_id, root_id, "lisi", "zhangsan")
    with pytest.raises(store.CollabStoreError):
        store.update_task(task["id"], closed_reason="because")
    with pytest.raises(store.CollabStoreError):
        store.close_open_tasks(root_id, "whatever")
    with pytest.raises(store.CollabStoreError):
        store.log_event(flow_id, "zhangsan", "张三", "message.send")
    with pytest.raises(store.CollabStoreError):
        store.update_node(root_id, status="archived")


# --- events and notifications ------------------------------------------------


def test_event_detail_roundtrip_and_ordering(db):
    flow_id, root_id = _flow()
    store.log_event(flow_id, "zhangsan", "张三", "node.rename",
                    {"from": "A", "to": "B"}, node_id=root_id)
    rows = store.list_events(flow_id)
    assert [r["action"] for r in rows] == ["node.rename", "flow.create"]
    assert rows[0]["detail"] == {"from": "A", "to": "B"}
    assert rows[0]["actor_name"] == "张三"


def test_notification_claim_is_idempotent(db):
    flow_id, root_id = _flow()
    key = f"task.escalate:tsk_1:yeshuai"
    assert store.claim_notification(key, flow_id, "task.escalate", "yeshuai") is True
    assert store.claim_notification(key, flow_id, "task.escalate", "yeshuai") is False

    store.mark_notification(key, "failed", "errcode 45009")
    row = store.list_notifications("yeshuai")[0]
    assert row["status"] == "failed" and "45009" in row["detail"]

    with pytest.raises(store.CollabStoreError):
        store.mark_notification(key, "maybe")


def test_transaction_rolls_back_all_writes(db):
    flow_id, root_id = _flow()
    with pytest.raises(RuntimeError):
        with store.transaction() as conn:
            conn.execute("UPDATE flows SET title='改了一半' WHERE id=?", (flow_id,))
            raise RuntimeError("boom")
    assert store.get_flow(flow_id)["title"] == "供应商准入评审"


def test_nested_transactions_commit_once(db):
    flow_id, root_id = _flow()
    with store.transaction() as conn:
        store.add_event(conn, flow_id, root_id, "zhangsan", "张三", "node.rename",
                        {"from": "A", "to": "B"})
        with store.transaction():                              # joins the outer one
            store.update_node(root_id, title="B")
    assert store.get_node(root_id)["title"] == "B"
    assert store.list_events(flow_id)[0]["action"] == "node.rename"


def test_flow_status_and_archived_filter(db):
    flow_id, _ = _flow()
    other = store.create_flow(title="另一个", creator_id="lisi")["flow_id"]
    store.set_flow_status(other, "archived")

    assert {f["id"] for f in store.list_flows("zhangsan")} == {flow_id}
    assert {f["id"] for f in store.list_flows("zhangsan", include_archived=False)} == \
        {flow_id}
    assert len(store.list_flows("lisi")) == 1
    assert [f["id"] for f in store.list_flows(query="另一个")] == [other]


def test_rename_flow_logs_and_is_idempotent(db):
    flow_id, _ = _flow()
    renamed = store.rename_flow(flow_id, "供应商准入评审 v2", "zhangsan", "张三")
    assert renamed["title"] == "供应商准入评审 v2"
    assert store.list_events(flow_id)[0]["action"] == "flow.rename"

    again = store.rename_flow(flow_id, "供应商准入评审 v2", "zhangsan", "张三")
    assert again["title"] == "供应商准入评审 v2"
    assert len([e for e in store.list_events(flow_id) if e["action"] == "flow.rename"]) == 1


def test_not_found_helpers_raise(db):
    with pytest.raises(store.NotFoundError):
        store.require_flow("flw_missing")
    with pytest.raises(store.NotFoundError):
        store.require_node("nod_missing")
    with pytest.raises(store.NotFoundError):
        store.require_file("fil_missing")
    with pytest.raises(store.NotFoundError):
        store.require_message("msg_missing")
    with pytest.raises(store.NotFoundError):
        store.require_task("tsk_missing")


def test_sqlite_and_paths_stay_under_the_configured_root(db, tmp_path):
    root = Path(conf().get("collab_files_root"))
    assert root == tmp_path / "collab"
    assert store.connection().execute("PRAGMA database_list").fetchone()[2] == \
        str(root / "collab.db")
    assert isinstance(store.connection(), sqlite3.Connection)
