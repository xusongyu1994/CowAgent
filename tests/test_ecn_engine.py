# encoding:utf-8
"""ECN engine: template, create, 会签推进, 拒绝/退回, 阻断指派, 改派, 撤销, 抄送.

These are the M1 acceptance checks (方案 §13 T1/T4/T5/T6/T8/T11/T13/T15 + T35 前置).
Everything runs against a temporary home, so ``ecn.db`` never touches the
developer's real data root.
"""

import pytest

from agent.ecn_approval import bootstrap, directory as ecn_directory, engine, store, templates
from agent.ecn_approval.errors import Conflict, FieldInvalid, Forbidden, Invalid, NotVisible

FORM = {
    "source": "eco",
    "ecn_no": "ECO-T-001",
    "part_no": "P-1001",
    "part_name": "测试件",
    "change_kind": ["design"],
    "expect_date": "2026-12-01",
    "before": "旧状态",
    "after": "新状态",
    "reason": "测试流程",
    "impact": ["mold"],
}

BASE = ["sunyf", "wangjg", "wangjg", "liuxd"]          # s_eco → n_group → n_apply_doc → n_risk
AP1 = ["wangjg", "liuxd", "chenjp"]                    # 会签 3 人


@pytest.fixture(autouse=True)
def clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    # 测试成员的 userid 不在真实通讯录里：关掉"在职校验"，避免节点被误判成 blocked。
    monkeypatch.setattr(ecn_directory, "cached_details", lambda force=False: {})
    store.close_all()
    bootstrap.reset_for_tests()
    bootstrap.ensure(force=True)
    yield
    store.close_all()
    bootstrap.reset_for_tests()


def make(**over):
    form = dict(FORM)
    form.update(over.pop("form", {}))
    return engine.create_instance(over.pop("starter", "sunyf"), form,
                                  contact=over.pop("contact", "sunyf"), **over)


def current(no):
    return store.get_instance(store.connection(), no)["current_node"]


def attach(no, uid="sunyf"):
    """上传一个占位附件；节点 ``requires: [attachment]`` 时提交前必须有."""
    return engine.upload_file(uid, no, "资料.pdf", [b"%PDF-1.4 test"])


# 各节点 requires 的字段值（方案 §9.3 / T29）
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


def submit(uid, no):
    """按当前节点补齐 requires 字段后再同意（附件单独上传）."""
    node = current(no)
    attach(no)
    return engine.agree(uid, no, data={"fields": NODE_FIELDS.get(node, {})})


def to_ap1(no):
    engine.agree("sunyf", no)                 # s_eco
    engine.agree("wangjg", no)                # n_group
    attach(no)                                # n_apply_doc 要求附件
    engine.agree("wangjg", no)
    attach(no)                                # n_risk 要求附件
    engine.agree("liuxd", no)
    assert current(no) == "ap1"


def to_ap2(no, contact="sunyf"):
    to_ap1(no)
    for uid in AP1:
        engine.agree(uid, no)
    for uid in ["zhoumin", "liuxd", "wangjg", "chenjp", "wangjg", "chenjp",
                "wangjg", "wangjg", contact]:
        submit(uid, no)                       # 附件 + requires 字段
    assert current(no) == "ap2"


# --- template -----------------------------------------------------------------


def test_template_matches_plan():
    got = templates.summary()
    assert got["nodes"] == 36
    assert got["fields"] == 28
    assert got["edges"] == 44
    assert got["approvals"] == 3
    assert got["stages"] == 3 and got["lanes"] == 8


def test_exec_order_puts_ap1_after_risk():
    order = templates.exec_order("eco")
    assert order.index("n_risk") < order.index("ap1") < order.index("n_mat")
    assert "s_eco" in order and "s_ecr_int" not in order
    assert order.index("n_cust") < order.index("ap2")


# --- create -------------------------------------------------------------------


def test_create_snapshots_nodes_and_skips_other_branches():
    made = make()
    assert made["state"] == "doing"
    assert made["current_node"] == "s_eco"
    detail = engine.detail("sunyf", made["no"])
    nodes = {n["node_key"]: n for n in detail["nodes"]}
    assert nodes["apply"]["status"] == "done"
    assert nodes["sw_source"]["status"] == "done"
    assert nodes["s_eco"]["status"] == "doing"
    assert nodes["s_ecr_int"]["status"] == "skipped"
    assert nodes["n_group"]["assignees"] == ["wangjg"]


def test_create_requires_base_fields():
    with pytest.raises(FieldInvalid) as exc:
        make(form={"part_no": ""})
    assert exc.value.field == "part_no"


def test_internal_ecr_takes_project_entrance():
    made = make(form={"source": "ecr_new"})
    assert made["current_node"] == "s_ecr_int"


# --- approval -----------------------------------------------------------------


def test_ap1_needs_all_three_and_then_advances():
    made = make()
    no = made["no"]
    to_ap1(no)
    engine.agree("wangjg", no)
    engine.agree("liuxd", no)
    assert current(no) == "ap1"                       # 2/3 未过
    engine.agree("chenjp", no)
    assert current(no) == "n_mat"
    actions = engine.detail("sunyf", no)["actions"]
    assert sum(1 for a in actions if a["action"] == "agree" and a["node_key"] == "ap1") == 3


def test_ap1_reject_terminates_and_ccs_template_roles():
    made = make()
    no = made["no"]
    to_ap1(no)
    engine.reject("wangjg", no, opinion="风险不可控，暂不推进")
    detail = engine.detail("sunyf", no)
    assert detail["instance"]["status"] == "rejected"
    ccs = {c["userid"] for c in detail["cc"]}
    assert {"sunyf", "zhaolei"} <= ccs               # biz_lead / purchase_lead


def test_reject_requires_five_characters():
    made = make()
    no = made["no"]
    to_ap1(no)
    with pytest.raises(Invalid):
        engine.reject("wangjg", no, opinion="不行")


def test_ap2_return_resets_customer_node():
    made = make()
    no = made["no"]
    to_ap2(no)
    engine.reject("sunyf", no, opinion="客户要求补充验证数据后再谈")
    detail = engine.detail("sunyf", no)
    assert detail["instance"]["current_node"] == "n_cust"
    nodes = {n["node_key"]: n for n in detail["nodes"]}
    assert nodes["ap2"]["status"] == "returned"
    assert nodes["n_cust"]["status"] == "doing"
    assert detail["instance"]["rework_count"] == 1


# --- blocked / assignment -----------------------------------------------------


def test_empty_assignees_block_and_assign_resumes():
    made = make(overrides={"n_group": []})
    no = made["no"]
    engine.agree("sunyf", no)
    detail = engine.detail("sunyf", no)
    nodes = {n["node_key"]: n for n in detail["nodes"]}
    assert nodes["n_group"]["status"] == "blocked"
    assert detail["me"]["can_assign"] is True

    engine.assign("sunyf", no, "n_group", ["wangjg"], "原项目经理已离职")
    detail = engine.detail("sunyf", no)
    nodes = {n["node_key"]: n for n in detail["nodes"]}
    assert nodes["n_group"]["status"] == "doing"
    assert nodes["n_group"]["assignees"] == ["wangjg"]
    engine.agree("wangjg", no)
    assert current(no) == "n_apply_doc"


def test_assign_requires_reason_and_users():
    made = make(overrides={"n_group": []})
    no = made["no"]
    engine.agree("sunyf", no)
    with pytest.raises(Invalid):
        engine.assign("sunyf", no, "n_group", ["wangjg"], "")
    with pytest.raises(Invalid):
        engine.assign("sunyf", no, "n_group", [], "离职")


def test_reassign_with_quorum_advances_immediately():
    """会签 2/3 已同意，移除未投票者 → 重新求值直接推进（方案 §5.9.1）。"""
    made = make()
    no = made["no"]
    to_ap1(no)
    engine.agree("wangjg", no)
    engine.agree("liuxd", no)
    engine.assign("sunyf", no, "ap1", ["wangjg", "liuxd"], "品质代表不再参与本次会签")
    assert current(no) == "n_mat"


def test_assign_outsider_forbidden():
    made = make(overrides={"n_group": []})
    no = made["no"]
    engine.agree("sunyf", no)
    with pytest.raises(NotVisible):
        engine.assign("guest01", no, "n_group", ["wangjg"], "越权")


# --- revoke / cc / permissions ------------------------------------------------


def test_revoke_before_anyone_acts():
    made = make()
    no = made["no"]
    engine.revoke("sunyf", no, reason="填错了")
    assert engine.detail("sunyf", no)["instance"]["status"] == "revoked"


def test_revoke_refused_after_someone_acted():
    made = make()
    no = made["no"]
    engine.agree("sunyf", no)                        # s_eco 已办
    with pytest.raises(Conflict):
        engine.revoke("sunyf", no, reason="不想做了")


def test_cc_read_and_tab():
    made = make(cc=["zhoumin"])
    no = made["no"]
    listing = engine.list_instances("zhoumin", "cc")
    assert listing["total"] == 1
    assert listing["rows"][0]["cc_read"] is False
    engine.mark_cc_read("zhoumin", no)
    listing = engine.list_instances("zhoumin", "cc")
    assert listing["rows"][0]["cc_read"] is True


def test_outsider_cannot_see_detail():
    made = make()
    with pytest.raises(NotVisible):
        engine.detail("guest01", made["no"])


def test_stranger_cannot_agree():
    made = make()
    with pytest.raises(NotVisible):
        engine.agree("guest01", made["no"])


def test_notice_written_for_new_todo():
    made = make()
    feed = engine.notices("sunyf")                   # 首个节点 s_eco 的处理人
    assert feed["unread"] >= 1
    assert any("待处理" in item["title"] for item in feed["items"])
