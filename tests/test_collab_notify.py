"""B6 self-checks: the phase-1 push set, idempotency, rate limiting and failures.

The sender is injected, so these tests assert *what* would be sent and *when*
nothing is sent — no network, no WeCom, no waiting on the real limiter. Every
assertion about a notification row is scoped to the key the test itself created:
the fixture's invite also writes rows, and "the newest row" is not a stable way to
identify the one under test.
"""

from __future__ import annotations

import time

import pytest

from agent.collab import notify, service, sla, store
from config import conf

ME = "me01"
OTHER = "other01"
OWNER = "owner01"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    monkeypatch.setitem(conf(), "wecom_public_base", "https://office.example.com")
    monkeypatch.setitem(conf(), "collab_notify", True)
    store.close_all()
    notify.reset_for_tests()
    sent: list = []
    notify.register_sender(lambda target, text: sent.append((target, text)))
    made = service.create_flow(OWNER, "推送测试流程", root_title="根节点",
                               names={OWNER: "张三", ME: "李四", OTHER: "王五"})
    flow_id, root = made["flow_id"], made["root_node_id"]
    service.invite(OWNER, flow_id, root, [ME], names={ME: "李四"})
    store.update_task(store.get_task_for(root, ME)["id"], closed_at=1,
                      closed_reason="owner_closed")
    child = service.create_node(OWNER, flow_id, root, "资质审核")["id"]
    # fixture 自己的邀请也会推送：先等它发完再清空，否则它会在用例中途到达
    notify.flush()
    sent.clear()
    env = {"ids": {"flow": flow_id, "root": root, "child": child}, "sent": sent}
    yield env
    notify.flush()
    notify.reset_for_tests()
    store.close_all()


def row_for(key: str):
    return store._row(store.connection(),
                      "SELECT * FROM collab_notifications WHERE idempotency_key=?",
                      (key,))


def count_kind(kind: str) -> int:
    return len(store._rows(store.connection(),
                           "SELECT 1 FROM collab_notifications WHERE kind=?", (kind,)))


def targets(env) -> list:
    return [t for t, _ in env["sent"]]


# --- the phase-1 gate --------------------------------------------------------


def test_only_the_four_phase_one_kinds_are_pushed(env):
    assert notify.PHASE1_KINDS == ("member.add", "task.assigned", "mention",
                                  "task.escalate")
    for kind in ("file.result", "sla.respond_soon", "sla.handle_overdue",
                 "task.rescheduled", "member.remove", "flow.archive"):
        assert notify.dispatch(kind, flow_id=env["ids"]["flow"],
                               node_id=env["ids"]["root"], userids=[ME]) == []
        assert count_kind(kind) == 0

    # 一期之内的 kind 仍然照推（否则上面那圈"都不推"的断言会自我证明）
    keys = notify.dispatch("mention", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["root"], userids=[ME], actor=OWNER,
                           text="看下")
    assert len(keys) == 1 and row_for(keys[0])["kind"] == "mention"


def test_global_switch_off_sends_nothing(env, monkeypatch):
    monkeypatch.setitem(conf(), "collab_notify", False)
    assert notify.dispatch("mention", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["root"], userids=[ME],
                           actor=OWNER, text="看下") == []
    notify.flush()
    assert env["sent"] == []


def test_self_notification_is_dropped(env):
    """自己给自己派活不推给自己（§10#82）."""
    assert notify.dispatch("task.assigned", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["root"], userids=[ME],
                           actor=ME, deadline=0) == []
    notify.flush()
    assert env["sent"] == []


def test_invite_and_mention_are_pushed_end_to_end(env):
    service.invite(OWNER, env["ids"]["flow"], env["ids"]["child"], [OTHER],
                   names={OTHER: "王五"})
    service.post_message(OWNER, env["ids"]["flow"], env["ids"]["child"],
                         "资质清单请确认", name="张三", mentions=[ME])
    assert notify.flush() is True

    assert targets(env) == [OTHER, ME]
    invite_text = env["sent"][0][1]
    assert "张三" in invite_text and "资质审核" in invite_text
    assert "推送测试流程" in invite_text
    assert "https://office.example.com/collab?flow=" in invite_text
    assert "tab=tree" in invite_text
    mention_text = env["sent"][1][1]
    assert "@了你" in mention_text and "资质清单请确认" in mention_text


def test_message_text_is_summarized_and_carries_no_attachments(env):
    long_text = "说明" * 80
    text = notify.build_text("mention", {
        "flow_id": env["ids"]["flow"], "node_id": env["ids"]["child"],
        "actor_name": "张三", "text": long_text,
    }, ME)

    assert "…" in text
    assert "http" in text
    # 合规：不含附件内容，只有流程 / 节点 / 人 / 摘要（§9）
    assert long_text[:80] not in text
    assert text.splitlines()[0].count("说明") <= 26


def test_deep_link_shape_without_a_public_base(env, monkeypatch):
    monkeypatch.setitem(conf(), "wecom_public_base", "")
    assert notify.deep_link("flw_1", "nod_2") == "/collab?flow=flw_1&node=nod_2&tab=tree"


# --- idempotency -------------------------------------------------------------


def test_the_same_event_is_pushed_once(env):
    payload = dict(flow_id=env["ids"]["flow"], node_id=env["ids"]["child"],
                   userids=[ME], actor=OWNER, text="看下")
    first = notify.dispatch("mention", **payload)
    second = notify.dispatch("mention", **payload)          # replay / double scan
    notify.flush()

    assert len(first) == 1 and second == []
    assert count_kind("mention") == 1
    assert len(env["sent"]) == 1
    assert row_for(first[0])["status"] == "sent"


def test_escalation_from_the_sweep_is_pushed_and_deduped(env):
    task = store.upsert_task(env["ids"]["flow"], env["ids"]["child"], ME, OWNER)
    store.update_task(task["id"], responded_at=1, handle_deadline=1)

    items = sla.scan(now=store.now_ms() + sla.DAY_MS)
    keys = notify.dispatch_scan(items)
    notify.dispatch_scan(items)                             # a second sweep pass
    assert notify.flush() is True

    assert len(keys) == 1
    assert targets(env) == [OWNER]                          # 发起人，跳过欠活的人
    assert "待处置" in env["sent"][0][1]
    assert count_kind("task.escalate") == 1


def test_reminder_phases_are_recorded_but_not_pushed_in_phase_one(env):
    """临期 / 逾期 是二期；一期只推升级 —— 但去重位照样写，二期可直接开."""
    task = store.upsert_task(env["ids"]["flow"], env["ids"]["child"], ME, OWNER)
    store.update_task(task["id"], respond_deadline=store.now_ms() - sla.DAY_MS)

    items = sla.scan(now=store.now_ms())
    reminder = [i for i in items if i["kind"] != "task.escalate"]
    assert any(i["kind"] == "sla.respond_overdue" for i in reminder)
    assert notify.dispatch_scan(reminder) == []             # 提醒类一期不推
    notify.flush()
    assert env["sent"] == []
    assert store.require_task(task["id"])["remind_respond_at"] > 0


# --- failures and rate limiting ----------------------------------------------


def test_a_failed_push_is_recorded_and_not_retried(env):
    calls = []

    def broken(target, text):
        calls.append(target)
        raise RuntimeError("errcode 45009")

    notify.register_sender(broken)
    keys = notify.dispatch("mention", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["child"], userids=[ME], actor=OWNER,
                           text="看下")
    assert notify.flush() is True
    notify.flush()                                          # nothing requeued

    assert calls == [ME]                                    # exactly one attempt
    row = row_for(keys[0])
    assert row["status"] == "failed" and "45009" in row["detail"]
    assert notify.stats()["failed"] == 1


def test_rate_limiter_refusal_is_recorded(env, monkeypatch):
    """桶拒绝时留痕为 rate limited 且不发送（不重试、不排队）。"""
    class DeadLimiter:
        def allow(self, now=None):
            return False

    monkeypatch.setattr(notify, "_limiter", lambda target: DeadLimiter())
    keys = notify.dispatch("mention", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["child"], userids=[ME], actor=OWNER,
                           text="看下")
    assert notify.flush() is True

    assert env["sent"] == []
    assert row_for(keys[0])["detail"] == "rate limited"
    assert row_for(keys[0])["status"] == "failed"


def test_rate_limiter_allows_a_burst_then_folds(env):
    """口径：每分钟 ≤10 条，且**首波不延迟不丢弃**（拉 3 个人要立刻都收到）."""
    limiter = notify._Limiter(per_minute=3)
    assert [limiter.allow(now=1_000) for _ in range(4)] == [True, True, True, False]
    assert limiter.allow(now=1_000 + 61_000) is True        # 窗口滑走后重新可用


def test_queue_full_marks_the_notification_failed(env, monkeypatch):
    """队列满时留痕为 failed，绝不阻塞请求（替换队列本身会打死 worker）."""
    import queue as _queue

    def full(item):
        raise _queue.Full()

    monkeypatch.setattr(notify._queue, "put_nowait", full)
    assert notify.dispatch("mention", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["child"], userids=[ME],
                           actor=OWNER, text="看下") == []

    row = store._row(store.connection(),
                     "SELECT * FROM collab_notifications WHERE kind='mention'")
    assert row["status"] == "failed" and "queue full" in row["detail"]


def test_the_worker_survives_a_broken_queue(env, monkeypatch):
    """通知线程不能因为一次异常就永久死亡（否则之后所有推送静默丢失）."""
    import queue as _queue

    def explode(item):
        raise _queue.Full()

    monkeypatch.setattr(notify._queue, "put_nowait", explode)
    notify.dispatch("mention", flow_id=env["ids"]["flow"],
                    node_id=env["ids"]["child"], userids=[ME], actor=OWNER, text="x")
    monkeypatch.undo()

    keys = notify.dispatch("mention", flow_id=env["ids"]["flow"],
                           node_id=env["ids"]["root"], userids=[ME], actor=OWNER,
                           text="还是能推")
    assert notify.flush() is True
    assert keys and targets(env) == [ME]


# --- wiring ------------------------------------------------------------------


def test_service_and_sla_reach_the_notifier(env):
    """service._emit → notify.dispatch 这条线必须真的通（否则推送静默失效）."""
    from agent.collab import service as service_module

    service_module._notifier = None                         # 让 service 重新发现 notify
    service.invite(OWNER, env["ids"]["flow"], env["ids"]["child"], [OTHER])
    assert notify.flush() is True
    assert targets(env) == [OTHER]


def test_build_text_for_every_phase_one_kind(env):
    base = {"flow_id": env["ids"]["flow"], "node_id": env["ids"]["child"],
            "actor_name": "张三"}
    assert "邀请你参与" in notify.build_text("member.add", base, ME)
    assigned = notify.build_text("task.assigned", dict(base, deadline=store.now_ms()),
                                 ME)
    assert "给你派了活" in assigned and "前响应" in assigned
    assert "@了你" in notify.build_text("mention", dict(base, text="你好"), ME)
    escalated = notify.build_text("task.escalate",
                                  dict(base, overdue_ms=3 * 3600 * 1000,
                                       assignee_name="李四"), OWNER)
    assert "处理逾期 3 小时" in escalated and "李四" in escalated


def test_idempotency_key_shape(env):
    assert notify.idempotency_key("member.add", "nd_a1b2", "zhangsan") == \
        "member.add:nd_a1b2:zhangsan"


def test_flush_waits_for_the_queue(env):
    notify.dispatch("mention", flow_id=env["ids"]["flow"],
                    node_id=env["ids"]["child"], userids=[ME, OTHER], actor=OWNER,
                    text="看下")
    assert notify.flush(timeout=5) is True
    assert sorted(targets(env)) == sorted([ME, OTHER])
    assert all(row_for(notify.idempotency_key("mention", env["ids"]["child"], t))["status"]
               == "sent" for t in (ME, OTHER))


def test_sweep_runs_scan_and_retention_in_one_pass(env):
    """``sweep.run_once`` 是调度器唯一需要知道的一个入口（B9 接线点）."""
    from agent.collab import sweep

    task = store.upsert_task(env["ids"]["flow"], env["ids"]["child"], ME, OWNER)
    store.update_task(task["id"], responded_at=1, handle_deadline=1)
    dropped = store.add_file_with_name(env["ids"]["flow"], env["ids"]["root"], "result",
                                       "旧文件.pdf", ".pdf", 5, OWNER)
    store.soft_delete_file(dropped["id"], OWNER)
    backdated = store.now_ms() - 40 * 24 * 3600 * 1000
    with store.transaction() as conn:
        conn.execute("UPDATE files SET deleted_at=? WHERE id=?", (backdated, dropped["id"]))

    summary = sweep.run_once()

    assert summary["due"] >= 1 and "task.escalate" in summary["kinds"]
    assert summary["pushed"] >= 1
    assert summary["purged_files"] == 1                  # 回收站到期清理同轮完成
    assert store.get_file(dropped["id"]) is None
    assert notify.flush() is True
    assert env["sent"]                                   # 升级推送真的发出去了


def test_lazy_tick_runs_at_most_once_a_minute(env):
    """懒惰 tick 的节流：一分钟内再问就不干活（否则每个页面加载都扫一遍）."""
    from agent.collab import sweep

    sweep.reset_tick_state()
    first = sweep.run_once_if_due(now=1_000_000)
    assert first and "due" in first

    assert sweep.run_once_if_due(now=1_000_000) is None            # 同一时刻再问
    assert sweep.run_once_if_due(now=1_000_000 + 59_000) is None    # 还没到一分钟
    assert sweep.run_once_if_due(now=1_000_000 + 61_000) is not None


def test_tick_in_background_never_blocks_the_caller(env, monkeypatch):
    from agent.collab import sweep

    sweep.reset_tick_state()
    calls = []
    monkeypatch.setattr(sweep, "run_once", lambda now=None: calls.append(now) or {"due": 0})

    assert sweep.tick_in_background(now=5_000_000) is True
    assert sweep.tick_in_background(now=5_000_000) is False         # 已在跑 / 未到点

    deadline = time.time() + 3
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls == [5_000_000]                                     # 后台线程跑了一次


def test_me_endpoint_triggers_the_lazy_tick(env, monkeypatch):
    """热路径（/api/collab/me）负责触发——没有新 daemon，也不再猜调度器 API.

    这条断言放在 ``test_collab_api.py`` 里（那边有完整的 web 桩）；
    这里只验证触发函数本身的行为。
    """
    from agent.collab import sweep

    seen = []
    monkeypatch.setattr(sweep, "run_once", lambda now=None: seen.append(now) or {"due": 0})
    sweep.reset_tick_state()
    assert sweep.tick_in_background(now=9_000_000) is True
