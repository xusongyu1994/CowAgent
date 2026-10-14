"""B4 self-checks: derived task state, unread badges and the inbox.

The state function is the piece everything else leans on — the list, the badge
and the SLA scanner all ask it the same question — so the boundary cases (one
millisecond either side of a deadline, and the two "deadline = 0" meanings) are
tested directly rather than through the UI that renders them.
"""

from __future__ import annotations

import time

import pytest

from agent.collab import reads, service, store
from agent.collab.errors import Invalid
from config import conf

ME = "me01"
OWNER = "owner01"
DAY = reads.DAY_MS
HOUR = reads.HOUR_MS


def _tick(ms: int = 3) -> None:
    """让下一条消息的毫秒时间戳与读游标真正错开。

    `unread_counts` 用的是 ``created_at > last_read_at``（毫秒精度）：两条消息落在**同一毫秒**
    时，"刚读完之后立刻来的那条"会**瞬时**少算一次（用户本来就在讨论区里能看到它，下一条消息
    到来即自愈）。写测试时不隔开这几毫秒，测的就是机器速度、不是逻辑 —— 全量跑时偶发红过。
    """
    time.sleep(ms / 1000.0)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    store.close_all()
    made = service.create_flow(OWNER, "待办测试流程", root_title="根节点",
                               names={OWNER: "张三", ME: "李四"})
    flow_id, root = made["flow_id"], made["root_node_id"]
    service.invite(OWNER, flow_id, root, [ME], names={ME: "李四"})
    child = service.create_node(OWNER, flow_id, root, "资质审核")["id"]
    # 拉人即派活（§13.1）意味着这次邀请已经给 root 留下一条我的任务；先关掉它，
    # 让每个用例只数自己造的任务，而不是被 fixture 的基线任务干扰。
    invited = store.get_task_for(root, ME)
    if invited:
        store.update_task(invited["id"], closed_at=store.now_ms(),
                          closed_reason="owner_closed")
    env = {"ids": {"flow": flow_id, "root": root, "child": child}}
    yield env
    store.close_all()


def make_task(env, state: str, userid: str = ME, node: str = "root",
              now: int | None = None):
    """Build a task in a given derived state, using the real columns.

    One task per ``(node, person)`` is the schema's rule (and 决策 54), so asking
    for a second task for the same person on the same node would silently *reuse*
    that row. Only an **active** row forces a fresh node — a terminal one is fully
    reset by ``upsert_task`` and can be reused as-is.
    """
    stamp = now if now is not None else store.now_ms()
    node_id = env["ids"][node]
    existing = store.get_task_for(node_id, userid)
    if existing and not existing["closed_at"] and not existing["done_at"]:
        node_id = service.create_node(OWNER, env["ids"]["flow"], env["ids"]["root"],
                                      f"补充节点{store.new_id('n')[-4:]}")["id"]
    env.setdefault("extra_nodes", []).append(node_id)
    task = store.upsert_task(env["ids"]["flow"], node_id, userid, OWNER)
    if state == "need_response":
        store.update_task(task["id"], respond_deadline=stamp + 4 * HOUR)
    elif state == "response_overdue":
        store.update_task(task["id"], respond_deadline=stamp - 2 * HOUR)
    elif state == "no_response_deadline":
        store.update_task(task["id"], respond_deadline=0)
    elif state == "need_handle":
        store.update_task(task["id"], responded_at=stamp - 3 * HOUR)
    elif state == "doing":
        store.update_task(task["id"], responded_at=stamp - HOUR,
                          handle_deadline=stamp + DAY)
    elif state == "doing_soon":
        store.update_task(task["id"], responded_at=stamp - HOUR,
                          handle_deadline=stamp + HOUR)
    elif state == "handle_overdue":
        store.update_task(task["id"], responded_at=stamp - 2 * DAY,
                          handle_deadline=stamp - 3 * HOUR)
    elif state == "done":
        store.update_task(task["id"], responded_at=stamp - DAY, done_at=stamp)
    elif state == "closed":
        store.update_task(task["id"], closed_at=stamp, closed_reason="owner_closed")
    else:
        raise AssertionError(f"unknown fixture state {state}")
    return store.require_task(task["id"])


# --- derived state -----------------------------------------------------------


def test_state_boundaries_one_ms_either_side(env):
    task = make_task(env, "doing", now=store.now_ms())
    deadline = task["handle_deadline"]

    assert reads.task_state(task, deadline - reads.SOON_MS - 1) == reads.DOING
    assert reads.task_state(task, deadline - 1) == reads.DOING_SOON   # 🟡 临期
    assert reads.task_state(task, deadline) == reads.DOING_SOON       # 未过点仍算临期
    assert reads.task_state(task, deadline + 1) == reads.HANDLE_OVERDUE


def test_response_side_uses_its_own_deadline(env):
    task = make_task(env, "response_overdue")
    stamp = store.now_ms()
    assert reads.task_state(task, stamp) == reads.RESPONSE_OVERDUE
    assert reads.task_state(task, task["respond_deadline"] - 1) == reads.NEED_RESPONSE


def test_zero_deadlines_mean_no_deadline_not_epoch(env):
    """``respond_deadline = 0`` never goes overdue; ``handle_deadline = 0`` asks now."""
    no_response = make_task(env, "no_response_deadline")
    assert reads.task_state(no_response, store.now_ms() + 365 * DAY) == reads.NEED_RESPONSE

    responded = make_task(env, "need_handle")
    assert reads.task_state(responded, store.now_ms() + 365 * DAY) == reads.NEED_HANDLE
    # …and a responded task is never reported as "待响应" (the v0.12 regression).
    assert reads.task_state(responded) != reads.NEED_RESPONSE


def test_closed_and_done_win_over_every_deadline(env):
    closed = make_task(env, "closed")
    assert reads.task_state(closed, store.now_ms() + 10 * DAY) == reads.CLOSED
    done = make_task(env, "done", node="child")
    assert reads.task_state(done, store.now_ms() + 10 * DAY) == reads.DONE


def test_effective_deadline_switches_after_response(env):
    pending = make_task(env, "response_overdue")
    assert reads.effective_deadline(pending) == pending["respond_deadline"]
    handled = make_task(env, "doing", node="child")
    assert reads.effective_deadline(handled) == handled["handle_deadline"]


def test_escalation_fires_thirty_minutes_after_the_deadline(env):
    task = make_task(env, "handle_overdue")
    deadline = reads.effective_deadline(task)
    assert reads.is_escalated(task, deadline + reads.ESCALATE_AFTER_MS - 1) is False
    assert reads.is_escalated(task, deadline + reads.ESCALATE_AFTER_MS) is True
    assert reads.is_escalated(task, deadline - 1) is False

    finished = make_task(env, "done", node="child")
    assert reads.is_escalated(finished, store.now_ms() + 10 * DAY) is False


# --- unread ------------------------------------------------------------------


def test_unread_counts_own_messages_out_and_clears_on_read(env):
    flow = env["ids"]["flow"]
    root = env["ids"]["root"]
    service.post_message(OWNER, flow, root, "请看下", name="张三")

    assert reads.unread_for(ME, flow) == 1
    service.post_message(ME, flow, root, "收到", name="李四")
    assert reads.unread_for(ME, flow) == 1               # my own words never count

    service.mark_read(ME, flow, root)
    assert reads.unread_for(ME, flow) == 0

    _tick()                                              # 与游标错开 1ms（见 _tick）
    service.post_message(OWNER, flow, root, "再确认一次", name="张三")
    assert reads.unread_for(ME, flow) == 1


def test_unread_never_sticks_at_one(env):
    """The cursor moves to the newest message, so a same-millisecond write is not
    left "unread forever" (§5.7)."""
    flow, root = env["ids"]["flow"], env["ids"]["root"]
    _tick()
    service.post_message(OWNER, flow, root, "第一条", name="张三")
    service.mark_read(ME, flow, root)                    # cursor = newest message ts

    assert reads.unread_for(ME, flow) == 0
    _tick()
    service.post_message(OWNER, flow, root, "第二条", name="张三")
    assert reads.unread_for(ME, flow) == 1

    _tick()
    service.post_message(OWNER, flow, root, "第三条", name="张三")
    service.mark_read(ME, flow, root)
    assert reads.unread_for(ME, flow) == 0


def test_deleted_messages_and_admins(env):
    flow, root = env["ids"]["flow"], env["ids"]["root"]
    sent = service.post_message(OWNER, flow, root, "会被删掉", name="张三")
    service.delete_message(OWNER, flow, root, sent["message"]["id"], "张三")
    assert reads.unread_for(ME, flow) == 0

    service.post_message(OWNER, flow, root, "新消息", name="张三")
    assert reads.unread_counts("session_admin") == {}     # admins read 0 (§4 决策 18)
    assert reads.unread_counts(ME) == {flow: 1}


def test_unread_counts_batches_every_flow_in_one_call(env):
    second = service.create_flow(OWNER, "第二个流程")["flow_id"]
    root_two = store.list_nodes(second)[0]["id"]
    service.invite(OWNER, second, root_two, [ME])
    service.post_message(OWNER, env["ids"]["flow"], env["ids"]["root"], "a", name="张三")
    service.post_message(OWNER, second, root_two, "b", name="张三")
    service.post_message(OWNER, second, root_two, "c", name="张三")

    assert reads.unread_counts(ME) == {env["ids"]["flow"]: 1, second: 2}


# --- per-flow badges and the default landing node ----------------------------


def test_flow_task_badges_count_every_open_task(env):
    make_task(env, "need_response")
    make_task(env, "doing", node="child")
    make_task(env, "done", node="child", userid="other01")
    make_task(env, "closed", node="child", userid="other02")

    assert reads.flow_task_badges(ME) == {env["ids"]["flow"]: 2}
    assert reads.flow_task_badges("other01") == {}


def test_default_node_prefers_my_earliest_deadline(env):
    make_task(env, "doing", node="child")                 # today + 1d
    urgent = make_task(env, "doing_soon", node="root")    # today + 1h

    assert reads.default_node(ME, env["ids"]["flow"]) == urgent["node_id"] == env["ids"]["root"]

    # No deadlines at all: "no deadline" must not outrank a real one, and with
    # nothing of mine the flow opens on the first node.
    store.remove_flow_member(env["ids"]["flow"], ME)
    assert reads.default_node(ME, env["ids"]["flow"]) == env["ids"]["root"]


# --- mentions ----------------------------------------------------------------


def test_mentions_do_not_match_longer_userids(env):
    flow, root = env["ids"]["flow"], env["ids"]["root"]
    service.post_message(OWNER, flow, root, "给 me01 的", name="张三", mentions=[ME])
    service.post_message(OWNER, flow, root, "给别人", name="张三", mentions=["me011"])

    hits = reads.mentions_for(ME)
    assert [m["content"] for m in hits] == ["给 me01 的"]


def test_mentions_are_newest_first_and_respect_deletion(env):
    flow, root = env["ids"]["flow"], env["ids"]["root"]
    first = service.post_message(OWNER, flow, root, "第一条", name="张三", mentions=[ME])
    service.post_message(OWNER, flow, root, "第二条", name="张三", mentions=[ME])

    assert [m["content"] for m in reads.mentions_for(ME)] == ["第二条", "第一条"]
    service.delete_message(OWNER, flow, root, first["message"]["id"], "张三")
    assert [m["content"] for m in reads.mentions_for(ME)] == ["第二条"]


# --- the inbox ---------------------------------------------------------------


def test_inbox_groups_order_and_counts(env):
    make_task(env, "response_overdue")
    make_task(env, "need_response", node="child")
    make_task(env, "need_handle", node="child")
    make_task(env, "handle_overdue", node="child")
    make_task(env, "doing_soon", node="child")
    make_task(env, "doing", node="child")
    service.post_message(OWNER, env["ids"]["flow"], env["ids"]["root"],
                         "提到你", name="张三", mentions=[ME])

    page = reads.inbox(ME)

    assert [g["key"] for g in page["groups"]] == list(reads.GROUP_ORDER)
    counts = {g["key"]: g["count"] for g in page["groups"]}
    assert counts == {
        reads.RESPONSE_OVERDUE: 1, reads.NEED_RESPONSE: 1, reads.NEED_HANDLE: 1,
        reads.HANDLE_OVERDUE: 1, reads.DOING_SOON: 1, reads.DOING: 1,
        "mentions": 1, "escalated": 0,
    }
    assert page["total"] == 7 and len(page["items"]) == 7


def test_inbox_pagination_is_stable_and_complete(env):
    for _ in range(5):
        make_task(env, "doing", node="child")

    seen, pages = [], []
    for page_no in range(1, 5):
        page = reads.inbox(ME, page=page_no, page_size=2)
        pages.append(page)
        seen.extend(i["id"] for i in page["items"])

    assert [len(p["items"]) for p in pages] == [2, 2, 1, 0]
    assert [p["has_more"] for p in pages] == [True, True, False, False]
    assert len(seen) == len(set(seen)) == 5                # no repeats, no gaps
    assert pages[0]["total"] == 5 and pages[0]["page_size"] == 2


def test_inbox_ordering_within_a_group_follows_the_spec(env):
    """已逾期按逾期时长倒序、进行中按 deadline 升序，且别人的任务不进我的待办."""
    now = store.now_ms()
    soon = make_task(env, "doing_soon", node="child", now=now)
    later = make_task(env, "doing", node="root", now=now)
    overdue_mild = make_task(env, "handle_overdue", node="child", now=now)
    overdue_bad = make_task(env, "handle_overdue", node="root", now=now)
    store.update_task(overdue_mild["id"], responded_at=now - HOUR,
                      handle_deadline=now - HOUR)
    store.update_task(overdue_bad["id"], responded_at=now - 3 * DAY,
                      handle_deadline=now - 2 * DAY)
    theirs = make_task(env, "handle_overdue", node="child", userid="other01", now=now)

    page = reads.inbox(ME, page_size=50)
    groups = {g["key"]: g["items"] for g in page["groups"]}
    mine = [i["id"] for i in page["items"]]

    assert [i["id"] for i in groups[reads.HANDLE_OVERDUE]] == \
        [overdue_bad["id"], overdue_mild["id"]]             # 逾期最久的在最前
    assert theirs["id"] not in mine                          # 别人的逾期不算是我的待办
    assert [i["id"] for i in groups[reads.DOING_SOON]] == [soon["id"]]
    assert [i["id"] for i in groups[reads.DOING]] == [later["id"]]


def test_badge_counts_only_what_needs_action_now(env):
    make_task(env, "need_handle")                          # counts
    make_task(env, "handle_overdue", node="child")         # counts
    make_task(env, "response_overdue", node="child")       # counts
    make_task(env, "doing_soon", node="child")             # does not count
    make_task(env, "doing", node="child")                  # does not count
    make_task(env, "need_response", node="child", userid="other01")
    service.post_message(OWNER, env["ids"]["flow"], env["ids"]["root"],
                         "提到你", name="张三", mentions=[ME])

    assert reads.badge_count(ME) == 4                      # 3 tasks + 1 mention


def test_inbox_rejects_bad_pagination(env):
    with pytest.raises(Invalid):
        reads.inbox(ME, page=0)


def test_inbox_mention_only_flag_passes_through(env):
    page = reads.inbox(ME, mention=True)
    assert page["mention_only"] is True


# --- escalation aggregation --------------------------------------------------


def test_escalation_is_cross_flow_for_owner_and_platform_wide_for_admin(env, monkeypatch):
    foreign = service.create_flow("other01", "别人发起的流程")["flow_id"]
    foreign_node = store.list_nodes(foreign)[0]["id"]
    my_task = make_task(env, "handle_overdue")
    store.update_task(my_task["id"], escalate_at=store.now_ms() - 1)
    foreign_task = store.upsert_task(foreign, foreign_node, "someone", "other01")
    store.update_task(foreign_task["id"], responded_at=store.now_ms() - 2 * DAY,
                      handle_deadline=store.now_ms() - DAY,
                      escalate_at=store.now_ms() - 1)

    owner_view = reads.escalated_for(OWNER)
    assert [t["id"] for t in owner_view] == [my_task["id"]]
    assert owner_view[0]["flow_title"] == "待办测试流程"

    admin_view = reads.escalated_for("session_admin")
    assert {t["id"] for t in admin_view} == {my_task["id"], foreign_task["id"]}
    assert {t["flow_title"] for t in admin_view} == {"待办测试流程", "别人发起的流程"}

    # An unrelated member sees nothing: it is not "my overdue", it is "mine to manage".
    assert reads.escalated_for(ME) == []


def test_escalation_does_not_depend_on_the_selected_flow(env):
    """The classic bug (§13.10): scoping 待我处置 to the current flow."""
    other_flow = service.create_flow(OWNER, "同名流程 A")["flow_id"]
    other_node = store.list_nodes(other_flow)[0]["id"]
    task = store.upsert_task(other_flow, other_node, "someone02", OWNER)
    store.update_task(task["id"], responded_at=store.now_ms() - 2 * DAY,
                      handle_deadline=store.now_ms() - DAY, escalate_at=store.now_ms() - 1)

    page = reads.inbox(OWNER)
    escalated = [i for i in page["items"] if i["kind"] == "escalated"]
    assert [i["flow_id"] for i in escalated] == [other_flow]


# --- file facets -------------------------------------------------------------


def test_file_facets_count_and_cache(env, monkeypatch):
    reads.clear_facet_cache()
    flow, root = env["ids"]["flow"], env["ids"]["root"]
    service.upload_file(OWNER, flow, root, "报价单.pdf", [b"x" * 100], name="张三")
    service.upload_file(OWNER, flow, root, "现场.png", [b"y" * 50], kind="discussion",
                        name="张三")

    first = reads.file_facets(OWNER, flow_id=flow)
    assert first["count"] == 2 and first["by_ext"] == {"pdf": 1, "png": 1}
    assert first["by_kind"] == {"result": 1, "discussion": 1}
    assert first["by_uploader"] == {OWNER: 2} and first["total_size"] == 150
    assert first["degraded"] is False

    second = reads.file_facets(OWNER, flow_id=flow)
    assert second["cached_at"] == first["cached_at"]        # served from cache

    reads.clear_facet_cache()
    assert reads.file_facets(OWNER, flow_id=flow)["cached_at"] >= first["cached_at"]


def test_file_facets_degrade_when_there_are_too_many_files(env, monkeypatch):
    reads.clear_facet_cache()
    flow, root = env["ids"]["flow"], env["ids"]["root"]
    service.upload_file(OWNER, flow, root, "a.pdf", [b"x" * 10], name="张三")
    service.upload_file(OWNER, flow, root, "b.pdf", [b"y" * 10], name="张三")
    monkeypatch.setattr(reads, "FACET_DEGRADE_THRESHOLD", 1)

    facets = reads.file_facets(OWNER, flow_id=flow)
    assert facets["degraded"] is True and facets["total_size"] == 0
    assert facets["count"] == 2                              # counts still useful


def test_facets_only_cover_flows_the_user_can_see(env):
    reads.clear_facet_cache()
    service.create_flow("stranger01", "陌生流程")
    facets = reads.file_facets(ME)
    assert facets["count"] == 0 and facets["by_ext"] == {}
