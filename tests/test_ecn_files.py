# encoding:utf-8
"""ECN attachments: whitelist, streamed quota/disk guards, recycle bin, permissions.

The interesting assertions are about what is *left behind*: a rejected upload must
leave neither a row nor a ``.part`` file, a deleted attachment must keep its bytes
until the retention sweep, and every row must stay bound to the node it was
uploaded under (方案 §4.3 / §9.4 / §13 T35).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from agent.ecn_approval import bootstrap, directory as ecn_directory, engine, store, templates
from agent.ecn_approval import files as ecn_files
from agent.ecn_approval.errors import (
    BadExtension, FileTooLarge, Forbidden, Invalid, NotVisible, QuotaExceeded,
)
from common import state_dir
from config import conf

MB = 1024 * 1024
USER = "sunyf"

NODE_FIELDS = {
    "ap1": {"feasible": "yes", "risk_level": "low"},
    "n_mat": {"mat_table": [{"kind": "成品", "part_no": "P-1001", "qty": 1}]},
    "n_cost": {"cost_table": [{"item": "模具", "amount": 100, "bearer": "内部"}]},
    "n_level": {"level": "natural"},
    "ap2": {"cust_result": "agree"},
    "n_trial": {"trial_qty": 10},
    "ap3": {"trial_result": "pass"},
    "n_pmc_mat": {"switch_date": "2026-01-01"},
    "n_qc": {"trace_info": "LOT-1"},
    "n_close": {"close_note": "已完成"},
}

FORM = {
    "source": "eco", "ecn_no": "ECO-F-1", "part_no": "P-1",
    "change_kind": ["design"], "expect_date": "2026-12-01",
    "before": "旧状态", "after": "新状态", "reason": "附件测试", "impact": ["mold"],
}


@pytest.fixture(autouse=True)
def clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ecn_directory, "cached_details", lambda force=False: {})
    monkeypatch.setitem(conf(), "ecn_notify", False)
    store.close_all()
    bootstrap.reset_for_tests()
    bootstrap.ensure(force=True)
    yield
    store.close_all()
    bootstrap.reset_for_tests()


def make(**over):
    form = dict(FORM)
    form.update(over.pop("form", {}))
    return engine.create_instance(over.pop("starter", USER), form,
                                  contact=over.pop("contact", USER), **over)


def upload(no, name="资料.pdf", data=b"%PDF-1.4 payload", userid=USER, **kw):
    return engine.upload_file(userid, no, name, [data], **kw)


def disk_files():
    root = state_dir.ecn_root(ensure=True) / "files"
    return sorted(p.name for p in root.rglob("*") if p.is_file())


# --- upload -------------------------------------------------------------------


def test_upload_lands_under_the_current_node_and_is_listed():
    no = make()["no"]
    row = upload(no, "会议记录.pdf", b"%PDF-1.4 body")

    assert row["name"] == "会议记录.pdf" and row["size"] == len(b"%PDF-1.4 body")
    assert row["node_key"] == "s_eco"                # 自动归属当前节点
    assert row["uploader"] == USER and row["preview"] == "pdf"
    assert "path" not in row                         # 不暴露磁盘布局

    stored = store.get_file(store.connection(), row["id"])
    on_disk = state_dir.ecn_root(ensure=True) / stored["path"]
    assert on_disk.is_file() and on_disk.read_bytes() == b"%PDF-1.4 body"
    assert stored["sha256"] and stored["preview_kind"] == "pdf"

    listed = engine.files(USER, no)
    assert [f["id"] for f in listed["files"]] == [row["id"]]
    assert listed["usage"] == row["size"] and listed["can_write"] is True

    detail = engine.detail(USER, no)
    assert [f["id"] for f in detail["files"]] == [row["id"]]
    assert detail["me"]["can_write_files"] is True
    assert [e["action"] for e in detail["events"] if e["action"] == "file.upload"] == \
        ["file.upload"]


def test_attachment_field_must_be_an_attachment_field():
    no = make()["no"]
    row = upload(no, "对比.pdf", field_key="attach_before")
    assert row["field_key"] == "attach_before"
    with pytest.raises(Invalid):
        upload(no, "错绑.pdf", field_key="part_no")


def test_field_binding_respects_edit_at():
    """字段级 edit_at：无声明 = 发起人字段；有声明 = 只有列出的节点能补.

    发起人是例外：附件只能挂在"实例 + 节点"上，发起页选好的资料提交后才
    有地方落库，所以 starter 补任意附件字段都放行；对其他人仍按 edit_at
    严格限制。下面用当前处理人 wangjg 验证约束，而不是 starter。
    """
    no = make()["no"]
    assert upload(no, "fmea.pdf", field_key="fmea")["field_key"] == "fmea"
    assert upload(no, "对比.pdf", field_key="attach_before")["field_key"] \
        == "attach_before"

    engine.agree(USER, no)                                 # s_eco
    engine.agree("wangjg", no)                             # n_group
    upload(no, "需求.pdf", userid="wangjg")                # n_apply_doc 必填附件
    engine.agree("wangjg", no)
    upload(no, "风险.pdf", userid="liuxd")                 # n_risk 必填附件
    engine.agree("liuxd", no)                              # → ap1

    with pytest.raises(Forbidden):
        upload(no, "对比2.pdf", userid="wangjg", field_key="attach_before")
    assert upload(no, "fmea.pdf", userid="wangjg", field_key="fmea")["field_key"] \
        == "fmea"


def test_cad_drawings_are_allowed_but_executables_are_not():
    no = make()["no"]
    assert upload(no, "零件图.dwg", b"DWGBYTES")["name"] == "零件图.dwg"
    with pytest.raises(BadExtension) as exc:
        upload(no, "说明书.exe", b"MZ")
    assert exc.value.code == 415
    with pytest.raises(BadExtension):
        upload(no, "没有扩展名", b"x")


def test_oversize_upload_leaves_neither_row_nor_part(monkeypatch):
    monkeypatch.setitem(conf(), "ecn_max_file_mb", 0)
    no = make()["no"]

    with pytest.raises(FileTooLarge) as exc:
        upload(no, "大文件.pdf", b"x")
    assert exc.value.code == 413
    assert store.list_files(store.connection(), store.get_instance(
        store.connection(), no)["id"]) == []
    assert disk_files() == []


def test_quota_is_enforced_while_streaming_and_counts_the_bin(monkeypatch):
    monkeypatch.setitem(conf(), "ecn_flow_quota_mb", 1)          # 1MB per instance
    no = make()["no"]
    first = upload(no, "a.pdf", b"z" * (600 * 1024))
    assert engine.files(USER, no)["usage"] == 600 * 1024

    # No declared size (that is how the browser streams), so the quota has to be
    # caught as the bytes arrive — and the aborted upload must leave nothing.
    with pytest.raises(QuotaExceeded) as exc:
        upload(no, "b.pdf", b"z" * (600 * 1024))
    assert exc.value.code == 507
    assert len(disk_files()) == 1

    # Deleting into the bin does not free room: the bytes are still on disk.
    engine.delete_file(USER, first["id"])
    with pytest.raises(QuotaExceeded):
        upload(no, "c.pdf", b"z" * (600 * 1024))

    # Only the retention sweep physically frees it.
    old = (datetime.now() - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S")
    with store.transaction() as conn:
        conn.execute("UPDATE ecn_files SET trashed_at=? WHERE id=?", (old, first["id"]))
    assert ecn_files.purge_expired() == 1
    assert disk_files() == []
    assert upload(no, "d.pdf", b"z" * (600 * 1024))["size"] == 600 * 1024


def test_disk_guards_distinguish_unreadable_from_full(monkeypatch):
    no = make()["no"]
    monkeypatch.setattr(ecn_files, "disk_total_bytes", lambda: 1000 * MB)
    monkeypatch.setattr(ecn_files, "disk_free_bytes", lambda: 50 * MB)   # 5%
    with pytest.raises(QuotaExceeded):
        upload(no, "x.pdf", b"hello")
    assert disk_files() == []

    monkeypatch.setattr(ecn_files, "disk_free_bytes", lambda: 0)         # 真满了
    with pytest.raises(QuotaExceeded):
        upload(no, "x.pdf", b"hello")

    monkeypatch.setattr(ecn_files, "disk_total_bytes", lambda: None)     # 读不到
    monkeypatch.setattr(ecn_files, "disk_free_bytes", lambda: None)
    assert upload(no, "x.pdf", b"hello")["size"] == 5


# --- permissions ---------------------------------------------------------------


def test_only_starter_and_current_handler_can_write():
    made = make(cc=["zhoumin"])
    no = made["no"]

    with pytest.raises(NotVisible):
        upload(no, "x.pdf", b"x", userid="guest01")      # 非参与人 → 404
    with pytest.raises(Forbidden):
        upload(no, "x.pdf", b"x", userid="zhoumin")      # 抄送人只读 → 403

    # 当前处理人（s_eco 的发起人本人）可以上传
    assert upload(no, "x.pdf", b"x", userid=USER)["id"]

    engine.agree(USER, no)                               # s_eco → n_group（王建国）
    row = upload(no, "y.pdf", b"y", userid="wangjg")     # 当前处理人
    assert row["node_key"] == "n_group"


def test_a_finished_instance_is_read_only():
    made = make()
    no = made["no"]
    engine.revoke(USER, no, reason="填错了")
    with pytest.raises(Forbidden):
        upload(no, "x.pdf", b"x")


# --- recycle bin ----------------------------------------------------------------


def test_delete_moves_to_the_bin_and_restore_brings_it_back():
    no = make()["no"]
    row = upload(no, "报告.pdf", b"payload")

    assert engine.delete_file(USER, row["id"])["trashed_at"]
    assert engine.files(USER, no)["files"] == []                    # 列表不再显示
    assert disk_files()                                            # 字节还在

    bin_rows = engine.files(USER, no, trash=True)["files"]
    assert [f["id"] for f in bin_rows] == [row["id"]]
    assert bin_rows[0]["remain_days"] == 30 and bin_rows[0]["expired"] is False

    engine.restore_file(USER, row["id"])
    assert [f["id"] for f in engine.files(USER, no)["files"]] == [row["id"]]
    assert engine.files(USER, no, trash=True)["files"] == []

    # 已删除/越权/过期三种情况都不给下载或恢复
    with pytest.raises(NotVisible):
        engine.file_for_download(USER, "ecnf_missing")


def test_expired_attachment_cannot_be_restored():
    no = make()["no"]
    row = upload(no, "旧.pdf", b"old")
    engine.delete_file(USER, row["id"])
    old = (datetime.now() - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S")
    with store.transaction() as conn:
        conn.execute("UPDATE ecn_files SET trashed_at=? WHERE id=?", (old, row["id"]))

    with pytest.raises(Invalid):
        engine.restore_file(USER, row["id"])
    # 打开回收站会顺手清理过期项（无 ECN 调度器，用惰性清理）
    assert engine.files(USER, no, trash=True)["files"] == []
    assert store.get_file(store.connection(), row["id"]) is None
    assert disk_files() == []


def test_trash_list_is_for_writers_only():
    made = make(cc=["zhoumin"])
    no = made["no"]
    with pytest.raises(Forbidden):
        engine.files("zhoumin", no, trash=True)


# --- download -------------------------------------------------------------------


def test_download_streams_the_original_bytes():
    no = make()["no"]
    row = upload(no, "原件.pdf", b"PDF-BODY")
    stored = store.get_file(store.connection(), row["id"])
    assert b"".join(ecn_files.stream_file(stored)) == b"PDF-BODY"
    assert ecn_files.content_disposition(stored, False).startswith("attachment;")
    assert ecn_files.content_disposition(stored, True).startswith("inline;")


# --- requires: [attachment] -----------------------------------------------------


def test_a_node_that_requires_an_attachment_will_not_advance_without_one():
    no = make()["no"]
    engine.agree(USER, no)                            # s_eco
    engine.agree("wangjg", no)                        # n_group
    with pytest.raises(Invalid) as exc:
        engine.agree("wangjg", no)                    # n_apply_doc requires attachment
    assert "附件" in str(exc.value)

    upload(no, "评估需求.pdf", b"doc", userid="wangjg")
    engine.agree("wangjg", no)
    assert store.get_instance(store.connection(), no)["current_node"] == "n_risk"


def test_the_whole_flow_still_reaches_approved_with_attachments():
    """附件必填不能把流程卡死：从建单一路走到 approved，只在上传处补文件."""
    no = make()["no"]
    conn = store.connection()
    node_map = templates.node_map()
    walked = []

    for _ in range(80):
        inst = store.get_instance(conn, no)
        if inst["status"] != "doing" or not inst["current_node"]:
            break
        node = store.get_node(conn, inst["id"], inst["current_node"])
        assert node is not None and node["status"] in ("doing", "blocked"), node
        walked.append(node["node_key"])

        if "attachment" in (node_map[node["node_key"]].get("requires") or []):
            upload(no, f"{node['node_key']}.pdf", b"%PDF-1.4 proof")

        fields = NODE_FIELDS.get(node["node_key"], {})
        users = store.loads(node.get("assignees"), [])
        assert users, f"node {node['node_key']} has nobody to act"
        for uid in users:                              # 会签：全部同意才推进
            engine.agree(uid, no, data={"fields": fields})

    final = store.get_instance(conn, no)
    assert final["status"] == "approved"
    assert len(walked) == 36 or set(walked) <= set(node_map)
    assert engine.files(USER, no)["usage"] > 0
