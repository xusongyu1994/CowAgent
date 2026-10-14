"""B5 self-checks: response marking, rescheduling, handoff, owner actions, sweep.

Time is supplied explicitly (``now=``) everywhere, so every boundary is asserted
one millisecond either side of the threshold instead of "somewhere around now".
"""

from __future__ import annotations

import pytest

from agent.collab import reads, service, sla, store
from agent.collab.errors import Archived, Forbidden, Invalid, NotVisible
from config import conf

ME = "me01"
OTHER = "other01"
OWNER = "owner01"
ADMIN = "session_admin"
BASE = 1_700_000_000_000          # fixed clock for the sweep assertions
HOUR = sla.HOUR_MS
DAY = sla.DAY_MS


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    store.close_all()
    made = service.create_flow(OWNER, "时限测试流程", root_title="根节点",
                               names={OWNER: "张三", ME: "李四", OTHER: "王五"})
    flow_id, root = made["flow_id"], made["root_node_id"]
    service.invite(OWNER, flow_id, root, [ME, OTHER], names={ME: "李四", OTHER: "王五"})
    child = service.create_node(OWNER, flow_id, root, "资质审核")["id"]
    grand = service.create_node(OWNER, flow_id, child, "财务核验")["id"]
    # The invite itself assigned work (拉人即派活); close those so each test
    # starts from a known state.
    for node_id in (root,):
        for uid in (ME, OTHER):
            task = store.get_task_for(node_id, uid)
            if task:
                store.update_task(task["id"], closed_at=1, closed_reason="owner_closed")
    yield {"ids": {"flow": flow_id, "root": root, "child": child, "grand": grand}}
    store.close_all()


def node_of(env, key: str) -> str:
    return env["ids"][key]


def fresh_task(env, node: str = "root", userid: str = ME, **fields):
    """A task for one person on one node (minting a node if that pair is taken)."""
    node_id = node_of(env, node)
    existing = store.get_task_for(node_id, userid)
    if existing and not existing["closed_at"] and not existing["done_at"]:
        node_id = service.create_node(OWNER, env["ids"]["flow"], node_id,
                                      f"补充{store.new_id('n')[-4:]}")["id"]
    task = store.upsert_task(env["ids"]["flow"], node_id, userid, OWNER)
    if fields:
        store.update_task(task["id"], **fields)
    return store.require_task(task["id"])


# --- 打点 --------------------------------------------------------------------


def test_substantive_rule_matches_the_spec():
    assert sla.is_substantive("请看附件") is True
    assert sla.is_substantive("ok") is True
    assert sla.is_substantive("👍") is False          # 纯表情不打点
    assert sla.is_substantive("  ") is False
    assert sla.is_substantive("?!") is False
    assert sla.is_substantive("", files=1) is True     # 带附件照样打点


def test_posting_marks_the_response_and_asks_for_a_deadline(env):
    task = fresh_task(env, "root", ME, respond_deadline=BASE + DAY)

    result = service.post_message(ME, env["ids"]["flow"], env["ids"]["root"],
                                  "资质清单已看", name="李四")

    assert store.require_task(task["id"])["responded_at"] > 0
    assert result["need_handle"] is True                # handle_deadline still empty
    assert store.require_task(task["id"])["remind_respond_at"] == 0


def test_emoji_only_post_does_not_mark_the_response(env):
    task = fresh_task(env, "root", ME, respond_deadline=BASE + DAY)

    service.post_message(ME, env["ids"]["flow"], env["ids"]["root"], "👍", name="李四")

    assert store.require_task(task["id"])["responded_at"] == 0


def test_upload_marks_the_response(env):
    task = fresh_task(env, "child", ME)
    service.upload_file(ME, env["ids"]["flow"], env["ids"]["child"], "清单.xlsx",
                        [b"data"], name="李四")
    assert store.require_task(task["id"])["responded_at"] > 0


def test_explicit_respond_button(env):
    task = fresh_task(env, "root", ME)

    stamped = service.respond_task(ME, env["ids"]["flow"], env["ids"]["root"], "李四")

    assert stamped["responded_at"] > 0
    assert service.respond_task(ME, env["ids"]["flow"], env["ids"]["root"])["id"] \
        == task["id"]                                     # idempotent


def test_respond_without_a_task_is_rejected(env):
    # 流程成员但该节点没有我的任务 → 400；完全不是成员 → 404（防探测）
    with pytest.raises(Invalid):
        service.respond_task(OTHER, env["ids"]["flow"], env["ids"]["grand"])
    with pytest.raises(NotVisible):
        service.respond_task("stranger01", env["ids"]["flow"], env["ids"]["root"])


# --- 处理时限与改期 ----------------------------------------------------------


def test_set_handle_deadline_takes_presets_and_does_not_count_as_a_change(env):
    task = fresh_task(env, "child", ME)

    updated = service.set_my_handle_deadline(ME, env["ids"]["flow"],
                                             env["ids"]["child"], "1d")

    assert updated["handle_deadline"] > store.now_ms()
    assert updated["responded_at"] > 0                    # promising implies reading
    assert store.list_task_changes(task["id"]) == []      # first commitment is not 改期
    assert updated["escalate_at"] == 0


def test_set_handle_deadline_rejects_the_past(env):
    fresh_task(env, "child", ME)
    with pytest.raises(Invalid):
        service.set_my_handle_deadline(ME, env["ids"]["flow"], env["ids"]["child"],
                                       store.now_ms() - HOUR)
    with pytest.raises(Invalid):
        service.set_my_handle_deadline(ME, env["ids"]["flow"], env["ids"]["child"], "下周")


def test_reschedule_requires_a_reason_and_leaves_a_trace(env):
    task = fresh_task(env, "child", ME, responded_at=BASE - HOUR,
                      handle_deadline=BASE - 2 * HOUR, remind_handle_at=BASE - HOUR,
                      escalate_at=BASE - HOUR)

    with pytest.raises(Invalid):
        service.reschedule_task(ME, env["ids"]["flow"], env["ids"]["child"],
                                "2d", "   ")

    moved = service.reschedule_task(ME, env["ids"]["flow"], env["ids"]["child"],
                                    "2d", "资质材料还在补", "李四")

    changes = store.list_task_changes(task["id"])
    assert len(changes) == 1 and changes[0]["reason"] == "资质材料还在补"
    assert changes[0]["old_value"] < changes[0]["new_value"] == moved["handle_deadline"]
    # 改期解除逾期：升级位与提醒位一起清零，按新时限重新计（§13.5 / §10#76）
    assert moved["escalate_at"] == 0 and moved["remind_handle_at"] == 0
    assert reads.task_state(moved) == reads.DOING


def test_reschedule_only_for_my_own_task(env):
    fresh_task(env, "child", OTHER)
    with pytest.raises(Invalid):
        service.reschedule_task(ME, env["ids"]["flow"], env["ids"]["child"],
                                "2d", "我要改别人的")


# --- 完成并流转（三出口） ----------------------------------------------------


def test_handover_targets_list_children_siblings_and_parent(env):
    targets = sla.handover_targets(env["ids"]["flow"], env["ids"]["child"])
    by_id = {t["id"]: t for t in targets}

    assert by_id[env["ids"]["grand"]]["relation"] == "child"
    assert by_id[env["ids"]["root"]]["relation"] == "parent"
    assert env["ids"]["child"] not in by_id                # never itself


def test_handover_existing_node_runs_the_seven_steps(env):
    mine = fresh_task(env, "child", ME, respond_deadline=BASE + DAY)
    store.update_task(mine["id"], responded_at=BASE, handle_deadline=BASE + DAY)
    other_person = fresh_task(env, "child", OTHER, responded_at=BASE,
                              handle_deadline=BASE + DAY)

    result = service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                                   mode="existing", target_node_id=env["ids"]["root"],
                                   owner=OTHER, respond_deadline="4h", name="李四")

    done = store.require_task(mine["id"])
    assert done["done_at"] > 0 and done["handover_to"] == OTHER          # ①②
    assert store.get_node(env["ids"]["child"])["status"] == "done"
    assert store.get_node(env["ids"]["root"])["status"] == "doing"       # ③
    assert store.is_node_member(env["ids"]["root"], OTHER)               # ④
    new_task = store.get_task_for(env["ids"]["root"], OTHER)
    assert new_task["assigned_by"] == ME and new_task["respond_deadline"] > 0  # ⑤
    assert store.require_task(other_person["id"])["closed_reason"] == "handover"  # ⑥
    event = store.list_events(env["ids"]["flow"])[0]
    assert event["action"] == "node.handover" and event["actor_id"] == ME         # ⑦
    assert result["closed_others"] == [other_person["id"]]


def test_handover_without_targets_uses_new_node(env):
    """单节点流程（或叶子且无兄弟）时，出口 B 仍然能把工作交出去（§13.6）.

    这正是为什么必须有 B：候选只列已存在的子 / 兄弟 / 父节点，
    没有出口的话这条任务将永远无法完成、必然逾期。
    """
    lone = service.create_flow(OWNER, "单节点流程", root_title="唯一节点")
    lone_flow, lone_node = lone["flow_id"], lone["root_node_id"]
    service.invite(OWNER, lone_flow, lone_node, [ME, OTHER])
    assert sla.handover_targets(lone_flow, lone_node) == []

    result = service.handover_task(ME, lone_flow, lone_node, mode="new",
                                   new_title="法务核验", owner=OTHER, name="李四")

    created = store.get_node(result["new_node_id"])
    assert created["parent_id"] == lone_node and created["status"] == "doing"
    assert store.is_node_member(created["id"], OTHER)
    assert store.get_task_for(created["id"], OTHER)["assigned_by"] == ME
    assert store.get_node(lone_node)["status"] == "done"


def test_handover_done_exit_closes_the_line(env):
    mine = fresh_task(env, "grand", ME)

    result = service.handover_task(ME, env["ids"]["flow"], env["ids"]["grand"],
                                   mode="done", name="李四")

    assert result["target_node_id"] == "" and result["new_node_id"] == ""
    finished = store.require_task(mine["id"])
    assert finished["done_at"] > 0 and not finished["handover_to"]
    assert store.get_node(env["ids"]["grand"])["status"] == "done"
    assert store.list_events(env["ids"]["flow"])[0]["action"] == "node.complete"


def test_handover_reopens_a_finished_node_and_records_it(env):
    store.update_node(env["ids"]["root"], status="done")
    mine = fresh_task(env, "child", ME)

    service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                          mode="existing", target_node_id=env["ids"]["root"],
                          owner=OTHER, name="李四")

    event = store.list_events(env["ids"]["flow"])[0]
    assert event["detail"]["reopened"] is True             # 驳回 / 补做要留痕（§10#81）
    assert store.get_node(env["ids"]["root"])["status"] == "doing"


def test_handover_keeps_the_promise_of_an_active_row(env):
    """流转给"已响应并已承诺"的人，不能把他打回待响应（决策 54 / 96）."""
    promised = fresh_task(env, "root", OTHER, respond_deadline=BASE + DAY)
    store.update_task(promised["id"], responded_at=BASE, handle_deadline=BASE + 2 * DAY)
    promised = store.require_task(promised["id"])       # 快照要在改完之后取
    mine = fresh_task(env, "child", ME)

    service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                          mode="existing", target_node_id=env["ids"]["root"],
                          owner=OTHER, respond_deadline="4h", name="李四")

    again = store.require_task(promised["id"])
    assert again["id"] == promised["id"]
    assert again["responded_at"] == promised["responded_at"]
    assert again["handle_deadline"] == promised["handle_deadline"]
    assert again["respond_deadline"] > promised["respond_deadline"]


def test_handover_validation(env):
    fresh_task(env, "child", ME)
    with pytest.raises(Invalid):
        service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                              mode="nowhere", owner=OTHER)
    with pytest.raises(Invalid):
        service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                              mode="existing", target_node_id=env["ids"]["root"])
    with pytest.raises(Invalid):
        service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                              mode="existing", target_node_id=env["ids"]["child"],
                              owner=OTHER)
    with pytest.raises(Invalid):
        service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                              mode="existing", target_node_id=env["ids"]["root"],
                              owner="stranger01")


# --- 发起人 / 管理员处置 -----------------------------------------------------


def test_owner_nudge_extends_the_deadline_and_logs_it(env):
    task = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                      handle_deadline=BASE - HOUR, escalate_at=BASE - HOUR)

    nudged = service.nudge_task(OWNER, task["id"], "张三")

    assert nudged["handle_deadline"] > BASE
    assert nudged["escalate_at"] == 0                     # 催办也算处理过
    change = store.list_task_changes(task["id"])[0]
    assert "催办" in change["reason"] and change["actor_id"] == OWNER


def test_owner_reassign_closes_the_old_task_and_creates_a_new_one(env):
    task = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                      handle_deadline=BASE - HOUR)

    result = service.reassign_task(OWNER, task["id"], OTHER, "张三")

    assert result["closed"]["closed_reason"] == "reassigned"
    assert result["task"]["userid"] == OTHER and result["task"]["closed_at"] == 0
    assert store.is_node_member(env["ids"]["child"], OTHER)
    event = store.list_events(env["ids"]["flow"])[0]
    assert event["action"] == "task.owner_action" and event["detail"]["action"] == "reassign"


def test_owner_close_and_its_guards(env):
    task = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                      handle_deadline=BASE - HOUR)

    closed = service.close_task(OWNER, task["id"], "张三", reason="供应商放弃")
    assert closed["closed_reason"] == "owner_closed"
    with pytest.raises(Invalid):
        service.close_task(OWNER, task["id"], "张三")       # already closed

    other = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                       handle_deadline=BASE - HOUR)
    with pytest.raises(Invalid):
        service.reassign_task(OWNER, other["id"], ME)       # 不能改派给原负责人
    with pytest.raises(Invalid):
        service.reassign_task(OWNER, other["id"], "stranger01")


def test_owner_actions_are_owner_only_and_hidden_from_outsiders(env):
    task = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                      handle_deadline=BASE - HOUR)

    with pytest.raises(Forbidden):
        service.nudge_task(OTHER, task["id"], "王五")        # 流程成员，但不是发起人
    assert service.nudge_task(ADMIN, task["id"], "管理员")    # 管理员旁路
    with pytest.raises(NotVisible):
        service.nudge_task("stranger01", task["id"])         # 外人 → 404 防探测


# --- 每分钟扫描 ---------------------------------------------------------------


def test_scan_fires_each_phase_once_and_never_twice(env):
    soon = fresh_task(env, "child", ME, respond_deadline=BASE + HOUR)
    # 逾期 10 分钟：响应侧逾期成立，但还没到 30 分钟的升级线
    overdue = fresh_task(env, "child", OTHER,
                         respond_deadline=BASE - 10 * sla.MINUTE_MS)

    first = sla.scan(now=BASE)
    assert {item["kind"] for item in first} == {"sla.respond_soon",
                                               "sla.respond_overdue"}
    assert {item["task_id"] for item in first} == {soon["id"], overdue["id"]}
    assert store.require_task(soon["id"])["remind_respond_at"] == BASE

    assert sla.scan(now=BASE) == []                       # 同一相位只推一次
    # 跨过升级线：升级是**独立的位**，所以只有它出现，逾期提醒不会重来
    escalated = sla.scan(now=BASE + sla.ESCALATE_AFTER_MS)
    assert [item["kind"] for item in escalated] == ["task.escalate"]
    assert escalated[0]["task_id"] == overdue["id"]
    # 两天后 soon 的响应时限早已过 → 只剩"升级"这一条新相位；仍然不重复
    final = sla.scan(now=BASE + 2 * DAY)
    assert [i["kind"] for i in final] == ["task.escalate"]
    assert final[0]["task_id"] == soon["id"]
    assert sla.scan(now=BASE + 2 * DAY) == []             # 去重位不会被时间冲掉


def test_scan_reminds_need_handle_daily_on_a_rolling_window(env):
    task = fresh_task(env, "child", ME, responded_at=BASE, handle_deadline=0)

    assert sla.scan(now=BASE + DAY - 1) == []             # 滚动 24h，不按自然日
    fired = sla.scan(now=BASE + DAY)
    assert [i["kind"] for i in fired] == ["sla.need_handle"]
    assert fired[0]["userids"] == [ME]

    sla.scan(now=BASE + 2 * DAY)                          # next window opens
    assert store.require_task(task["id"])["remind_handle_at"] == BASE + 2 * DAY


def test_scan_covers_handle_side_and_escalation(env):
    overdue = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                         handle_deadline=BASE - HOUR)
    soon = fresh_task(env, "child", OTHER, responded_at=BASE - DAY,
                      handle_deadline=BASE + HOUR)

    fired = sla.scan(now=BASE)
    by_kind = {i["kind"]: i for i in fired}
    # 逾期已超 30 分钟 → 处理逾期与升级在同一轮一起出现（两条独立的位）
    assert set(by_kind) == {"sla.handle_overdue", "sla.handle_soon",
                            "task.escalate"}
    assert set(by_kind["sla.handle_overdue"]["userids"]) == {ME, OWNER}
    # 升级收件人 = 发起人（+ 配置的管理员 userid，本用例未配置），跳过欠活的人
    assert by_kind["task.escalate"]["userids"] == [OWNER]
    assert store.require_task(overdue["id"])["escalate_at"] == BASE

    # 一天后 soon 自己变成逾期 → 升级（独立位）；此后不再重复
    later = sla.scan(now=BASE + DAY)
    assert [i["kind"] for i in later] == ["task.escalate"]
    assert later[0]["task_id"] == soon["id"]
    assert sla.scan(now=BASE + DAY) == []


def test_escalation_reaches_the_configured_admin_userids(env, monkeypatch):
    monkeypatch.setitem(conf(), "collab_admin_userids", ["admin01", "admin02"])
    mine = fresh_task(env, "child", ME, responded_at=BASE,
                      handle_deadline=BASE - HOUR)
    mine = store.require_task(mine["id"])

    escalated = [i for i in sla.scan(now=BASE) if i["kind"] == "task.escalate"]

    assert escalated[0]["userids"] == [OWNER, "admin01", "admin02"]


def test_escalation_skips_the_owner_when_the_owner_is_the_assignee(env):
    """自己欠自己的活，不生成"待我处置"（§10#85）."""
    mine = fresh_task(env, "child", OWNER, responded_at=BASE - DAY,
                      handle_deadline=BASE - HOUR)

    escalated = [i for i in sla.scan(now=BASE + sla.ESCALATE_AFTER_MS)
                 if i["kind"] == "task.escalate"]

    assert escalated == []
    assert store.require_task(mine["id"])["escalate_at"] == 0


def test_scan_skips_archived_flows(env):
    fresh_task(env, "child", ME, respond_deadline=BASE - HOUR)
    service.archive_flow(OWNER, env["ids"]["flow"], "张三")

    assert sla.scan(now=BASE) == []


def test_scan_can_be_limited_to_some_flows(env):
    fresh_task(env, "child", ME, respond_deadline=BASE - HOUR)
    other_flow = service.create_flow(OWNER, "另一个流程")["flow_id"]
    other_node = store.list_nodes(other_flow)[0]["id"]
    store.upsert_task(other_flow, other_node, ME, OWNER)
    store.update_task(store.get_task_for(other_node, ME)["id"],
                      respond_deadline=BASE - HOUR)

    fired = sla.scan(now=BASE, flow_ids=[env["ids"]["flow"]])
    assert {i["flow_id"] for i in fired} == {env["ids"]["flow"]}


def test_node_flags_for_the_tree(env):
    fresh_task(env, "child", ME, responded_at=BASE - DAY, handle_deadline=BASE - HOUR)
    fresh_task(env, "child", OTHER, responded_at=BASE - DAY, handle_deadline=BASE + HOUR)

    flags = sla.node_flags(store.list_tasks(flow_id=env["ids"]["flow"],
                                            node_id=env["ids"]["child"]), now=BASE)

    assert flags == {"overdue": 1, "soon": 1, "has_overdue": 1, "has_soon": 1}


# --- 归档只读与任务可见性 ----------------------------------------------------


def test_deadline_actions_are_refused_on_an_archived_flow(env):
    task = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                      handle_deadline=BASE - HOUR)
    service.archive_flow(OWNER, env["ids"]["flow"], "张三")

    with pytest.raises(Archived):
        service.reschedule_task(ME, env["ids"]["flow"], env["ids"]["child"],
                                "2d", "改不了")
    with pytest.raises(Archived):
        service.handover_task(ME, env["ids"]["flow"], env["ids"]["child"],
                              mode="done")
    with pytest.raises(Archived):
        service.nudge_task(OWNER, task["id"])
    assert store.require_task(task["id"])["closed_reason"] == "flow_archived"


def test_task_view_hides_the_reschedule_history_from_bystanders(env):
    """`谁/状态/截止` 全员可见；`已改期 N 次 + 理由` 只给相关人（§13.4 / §13.11）."""
    task = fresh_task(env, "child", ME, responded_at=BASE - DAY,
                      handle_deadline=BASE + DAY)
    service.reschedule_task(ME, env["ids"]["flow"], env["ids"]["child"],
                           "3d", "材料补办中", "李四")
    store.add_flow_member(env["ids"]["flow"], "bystander01", "围观者")

    mine = service.task_view(ME, env["ids"]["flow"], env["ids"]["child"])
    item = [t for t in mine["tasks"] if t["id"] == task["id"]][0]
    assert item["change_count"] == 1 and item["state"] == reads.DOING
    assert mine["can_see_changes"] is True
    assert mine["summary"].startswith("1 人")

    theirs = service.task_view("bystander01", env["ids"]["flow"], env["ids"]["child"])
    seen = [t for t in theirs["tasks"] if t["id"] == task["id"]][0]
    assert "changes" not in seen and "change_count" not in seen
    assert seen["handle_deadline"] == item["handle_deadline"]   # 截止时间仍可见
    assert theirs["can_see_changes"] is False


def test_handover_options_warn_about_unfinished_others(env):
    fresh_task(env, "child", ME)
    fresh_task(env, "child", OTHER)

    options = service.handover_options(ME, env["ids"]["flow"], env["ids"]["child"])

    assert [u["userid"] for u in options["unfinished"]] == [OTHER]
    assert options["targets"] and options["owners"]
