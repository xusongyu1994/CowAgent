"""整条线上协作流程闭环：能不能从头走到尾。

发起流程（选人）→ 新建节点 → 拉人（即入流程 + 派活）→ 打点 → 设处理时限
→ 讨论并 @提及 → 上传结果并设为当前结论 → 完成并流转（新建下一节点）
→ 归档（写被拒）→ 取消归档 → 移出成员（权限/任务/未读一并清）→ 归属清零。

走的是服务层（HTTP 层另有 ``test_collab_api.py``），用真实形态的 userid，
目的就是回答"整条流程能不能闭环"。断言尽量落在**数据库字段**上，
而不是某次重构就可能改名的返回结构上。
"""

from __future__ import annotations

import pytest

from agent.collab import directory, notify, reads, service, store
from config import conf

OWNER = "owner01"          # 发起人
A = "XuSongYu"             # 通讯录里的真实同事
B = "alice01"
C = "carol01"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    # 推送已由 conftest 的 autouse 夹具接管（记录式 sender + teardown 排空队列），
    # 这里不再自己注册/清理，避免与它抢顺序。
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    directory.reset_for_tests()
    yield tmp_path
    directory.reset_for_tests()


def test_the_whole_flow_closes(env):
    # --- 1) 发起流程：参与人从通讯录里挑（这些人不必已在流程里）----------------
    others = [p for p in directory.directory() if p["userid"] != A][:1]
    picked_ids = [A] + [p["userid"] for p in others]
    made = service.create_flow(OWNER, "闭环流程", root_title="立项",
                               member_ids=picked_ids, names={OWNER: "发起人"},
                               notify=False)
    flow_id, root = made["flow_id"], made["root_node_id"]

    detail = service.flow_detail(flow_id, OWNER)
    assert {m["userid"] for m in detail["members"]} == {OWNER, *picked_ids}
    assert detail["flow"]["id"] == flow_id
    assert detail["tree"] and detail["tree"][0]["id"] == root
    assert detail["writable"] is True
    assert any(u["userid"] == OWNER for u in directory.directory(flow_id, OWNER))

    # --- 2) 新建子节点 + 拉人（拉人即入流程、得编辑权、同时派一条任务）---------
    node = service.create_node(OWNER, flow_id, root, "资质审核")["id"]
    service.invite(OWNER, flow_id, node, [C], names={C: "丙"}, notify=False)
    assert C in {m["userid"] for m in service.flow_detail(flow_id, OWNER)["members"]}
    task = store.get_task_for(node, C)
    assert task is not None and task["closed_at"] == 0

    # --- 3) 打点 + 设定处理时限 -------------------------------------------------
    service.respond_task(C, flow_id, node)
    service.set_my_handle_deadline(C, flow_id, node, "1d")
    row = store.require_task(task["id"])
    assert row["responded_at"] > 0
    assert row["handle_deadline"] > row["responded_at"]

    # --- 4) 讨论 + @提及 + 未读 -------------------------------------------------
    # 发讨论要有**该节点的编辑权**（流程成员但无节点编辑权 = 只读，见权限矩阵）；
    # @提及不授予编辑权，所以可以提到流程里但不在本节点的人。
    service.post_message(C, flow_id, node, "请 @甲 补充材料", mentions=[A], name="丙")
    assert [m["content"] for m in reads.mentions_for(A)] == ["请 @甲 补充材料"]
    assert service.unread_for(A, flow_id) == 1
    service.mark_read(A, flow_id, node)
    assert service.unread_for(A, flow_id) == 0

    # --- 5) 文件：上传 → 设为当前结论 -------------------------------------------
    uploaded = service.upload_file(C, flow_id, node, "资质材料.pdf",
                                   [b"%PDF-1.4 payload"], kind="result", name="丙")
    service.mark_current_file(C, flow_id, node, uploaded["id"], name="丙")
    assert store.require_file(uploaded["id"])["is_current"] == 1
    assert [f["id"] for f in service.list_files(C, [flow_id], node_id=node,
                                                kind="result")] == [uploaded["id"]]

    # --- 6) 完成并流转（出口 B：新建下一个节点，指派给甲）------------------------
    options = service.handover_options(C, flow_id, node)
    assert "targets" in options and "owners" in options
    service.handover_task(C, flow_id, node, mode="new", new_title="商务评审", owner=A)
    assert store.require_task(task["id"])["done_at"] > 0

    nxt = [n for n in store.list_nodes(flow_id) if n["title"] == "商务评审"]
    assert nxt and nxt[0]["status"] == "doing"            # 新节点是"进行中"
    assert store.get_task_for(nxt[0]["id"], A) is not None  # 流转把活派给了甲

    # --- 7) 归档 → 写入被拒 → 取消归档 -----------------------------------------
    service.archive_flow(OWNER, flow_id, "发起人")
    with pytest.raises(service.Archived):
        service.post_message(A, flow_id, node, "归档之后不该还能写")
    assert service.flow_detail(flow_id, A)["writable"] is False

    service.unarchive_flow(OWNER, flow_id, "发起人")
    assert service.flow_detail(flow_id, A)["writable"] is True

    # --- 8) 移出成员：成员身份 / 节点权 / 未读 / 任务一并处理 --------------------
    service.remove_flow_member(OWNER, flow_id, C)
    assert C not in {m["userid"] for m in service.flow_detail(flow_id, OWNER)["members"]}
    # 移出不会留下"未完成任务"：已完成的那条保留完成记录，未完成的才被关闭
    left = store.get_task_for(node, C)
    assert left is None or left["done_at"] > 0 or left["closed_at"] > 0
    with pytest.raises(service.NotVisible):
        service.node_detail(flow_id, node, C)             # 非成员：404 语义

    # --- 9) 闭环：C 不再看到任何流程，发起人侧留下完整操作日志 -------------------
    assert service.list_flows(C) == []
    actions = {e["action"] for e in service.list_events(flow_id, OWNER)}
    assert {"flow.create", "node.create", "file.upload"} <= actions
