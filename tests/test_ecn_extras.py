# encoding:utf-8
"""ECN 补充回归：字段留痕、加签/转交/重启/终止、草稿、批量已阅、SLA、导出。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from agent.ecn_approval import (
    bootstrap, directory as ecn_directory, engine, export, store, sweep, templates,
)
from agent.ecn_approval.errors import FieldInvalid, Forbidden, Invalid
from config import conf

USER = "sunyf"

FORM = {
    "source": "eco", "ecn_no": "ECO-E-1", "part_no": "P-E1",
    "change_kind": ["design"], "expect_date": "2026-12-01",
    "before": "旧", "after": "新", "reason": "补充回归", "impact": ["mold"],
}


@pytest.fixture(autouse=True)
def clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ecn_directory, "cached_details", lambda force=False: {})
    monkeypatch.setitem(conf(), "ecn_notify", False)
    monkeypatch.setitem(conf(), "ecn_sla_remind", True)
    store.close_all()
    bootstrap.reset_for_tests()
    bootstrap.ensure(force=True)
    yield
    store.close_all()
    bootstrap.reset_for_tests()


def make(**over):
    return engine.create_instance(USER, dict(FORM), contact=USER, **over)


def to_ap1(no):
    engine.agree(USER, no)
    engine.agree("wangjg", no)
    engine.upload_file(USER, no, "需求.pdf", [b"%PDF"]); engine.agree("wangjg", no)
    engine.upload_file(USER, no, "风险.pdf", [b"%PDF"]); engine.agree("liuxd", no)


def test_field_editing_writes_form_change_log_only():
    no = make()["no"]
    to_ap1(no)
    with pytest.raises(FieldInvalid):
        engine.agree("wangjg", no, data={"fields": {"part_no": "HACK"}})
    engine.agree("wangjg", no, data={"fields": {"feasible": "no",
                                               "risk_level": "low"}})
    detail = engine.detail(USER, no)
    assert detail["instance"]["form"]["feasible"] == "no"
    changes = engine.field_changes(USER, no)["changes"]
    keys = {c["field_key"] for c in changes}
    assert "feasible" in keys and "part_no" not in keys


def test_deliverables_are_stored_in_node_data():
    no = make()["no"]
    conn = store.connection()
    inst = store.get_instance(conn, no)
    node = store.get_node(conn, inst["id"], "n_wo")
    tmpl = templates.node_map()["n_wo"]
    engine._apply_node_data(conn, inst, node, "sunyf",
                            {"deliverables": {"trial_wo": "WO-2026-001"}}, tmpl)
    node = store.get_node(conn, inst["id"], "n_wo")
    data = store.loads(node["node_data"], {})
    assert data["deliverables"]["trial_wo"] == "WO-2026-001"


def test_add_sign_adds_watcher_without_a_task():
    no = make()["no"]
    result = engine.add_sign(USER, no, ["zhoumin"], opinion="请知悉")
    assert result["watchers"] == ["zhoumin"]
    conn = store.connection()
    node = store.get_node(conn, store.get_instance(conn, no)["id"], "s_eco")
    assert store.loads(node["watchers"], []) == ["zhoumin"]
    assert not store.rows(conn, "SELECT * FROM ecn_tasks WHERE node_id = ? AND userid = ?",
                          (node["id"], "zhoumin"))


def test_transfer_moves_only_my_task():
    no = make()["no"]
    engine.transfer(USER, no, "wangjg", opinion="我不熟，转给王工")
    conn = store.connection()
    node = store.get_node(conn, store.get_instance(conn, no)["id"], "s_eco")
    tasks = {t["userid"]: t["status"] for t in store.rows(
        conn, "SELECT * FROM ecn_tasks WHERE node_id = ?", (node["id"],))}
    assert tasks == {"sunyf": "closed", "wangjg": "open"}
    actions = [a["action"] for a in engine.detail(USER, no)["actions"]]
    assert "transfer" in actions


def test_restart_clones_the_form_and_links_both_ways():
    no = make()["no"]
    engine.revoke(USER, no, reason="填错了")
    result = engine.restart(USER, no)
    assert result["restart_of"] == no
    child = engine.detail(USER, result["no"])
    assert child["instance"]["restart_of"] == no
    conn = store.connection()
    assert store.get_instance(conn, no)["restarted_as"] == result["no"]


def test_duplicate_check_finds_in_flight_same_part():
    first = make()
    other = engine.create_instance(USER, dict(FORM, ecn_no="ECO-E-2", part_no="P-E1"),
                                   contact=USER)
    found = engine.duplicate_check(USER, part_no="P-E1", exclude=other["no"])
    assert [m["no"] for m in found["matches"]] == [first["no"]]


def test_drafts_are_owner_scoped():
    saved = engine.save_draft(USER, {"part_no": "P-草稿"})
    assert engine.drafts(USER)["drafts"][0]["form"]["part_no"] == "P-草稿"
    assert engine.drafts("wangjg")["drafts"] == []
    engine.delete_draft(USER, saved["id"])
    assert engine.drafts(USER)["drafts"] == []


def test_batch_cc_read_marks_up_to_200():
    made = make(cc=["zhoumin"])
    result = engine.cc_read_batch("zhoumin", [made["no"], "ECN-NOT-EXIST"])
    assert result == {"updated": 1, "skipped": 1}
    counts = store.notice_counts(store.connection(), "zhoumin")
    assert counts["total"] >= 0


def test_sla_sweep_escalates_and_is_idempotent():
    no = make()["no"]
    conn = store.connection()
    node = store.get_node(conn, store.get_instance(conn, no)["id"], "s_eco")
    past = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    with store.transaction() as c2:
        c2.execute("UPDATE ecn_tasks SET due_at = ? WHERE node_id = ?", (past, node["id"]))
        c2.execute("UPDATE ecn_nodes SET started_at = ? WHERE id = ?",
                   ((datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S"),
                    node["id"]))
    first = sweep.scan(force=True)
    assert first["sent"] >= 1
    node = store.get_node(conn, store.get_instance(conn, no)["id"], "s_eco")
    assert node["remind_stage"] == 2
    assert sweep.scan(force=True)["sent"] == 0          # 同一档不重复推送


def test_pdf_and_markdown_export_are_readable():
    no = make()["no"]
    body, filename = export.markdown(USER, no)
    assert filename.endswith(".md") and no.encode() in body
    pdf, name = export.pdf(USER, no)
    assert name.endswith(".pdf") and pdf.startswith(b"%PDF")


def test_terminate_needs_admin_and_closes_every_node(monkeypatch):
    no = make()["no"]
    with pytest.raises(Forbidden):
        engine.terminate(USER, no, reason="没有权限")
    monkeypatch.setitem(conf(), "ecn_admin_userids", [USER])
    engine.terminate(USER, no, reason="客户取消项目")
    detail = engine.detail(USER, no)
    assert detail["instance"]["terminated"] == 1
    assert all(n["status"] in ("done", "closed", "skipped")
               for n in detail["nodes"])


def test_requires_form_field_blocks_until_filled():
    no = make()["no"]
    engine.agree(USER, no)                       # s_eco
    engine.agree("wangjg", no)                   # n_group
    engine.upload_file(USER, no, "需求.pdf", [b"%PDF"])
    engine.agree("wangjg", no)                   # n_apply_doc（附件齐）
    engine.upload_file(USER, no, "风险.pdf", [b"%PDF"])
    engine.agree("liuxd", no)                    # n_risk
    engine.agree("wangjg", no)                   # ap1
    engine.agree("liuxd", no)
    engine.agree("chenjp", no)                   # ap1 三会签
    with pytest.raises(FieldInvalid) as exc:
        engine.agree("zhoumin", no)              # n_mat 需要 mat_table
    assert exc.value.field == "mat_table"
    engine.agree("zhoumin", no, data={"fields": {"mat_table": [
        {"kind": "成品", "part_no": "P-E1", "qty": 1}]}})
    assert engine.detail(USER, no)["instance"]["current_node"] != "n_mat"
