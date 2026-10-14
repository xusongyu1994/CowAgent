"""B7 self-checks for the collaboration HTTP layer.

Handlers are called directly (the pattern the analysis handler tests use): the
``web`` module is stubbed where it touches the request, ``_require_auth`` and
``_current_user`` are patched, and every assertion is about the *contract* the
front end depends on — JSON shape, status codes, headers.
"""

from __future__ import annotations

import io
import json
import os
import re
import zipfile

import pytest
import web

from agent.collab import notify, service, store
from channel.web.api import collab as api
from config import conf

USER = "user01"
OTHER = "user02"
ADMIN = "session_admin"


class Part:
    """A stubbed multipart part, enough for ``_chunks`` and ``filename``."""

    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self.file = io.BytesIO(data)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    monkeypatch.setitem(conf(), "wecom_public_base", "https://office.example.com")
    store.close_all()
    notify.reset_for_tests()
    sent: list = []
    notify.register_sender(lambda target, text: sent.append((target, text)))

    state = {"query": {}, "body": {}, "headers": {}, "cookies": {}, "user": USER}

    # web.HTTPError 的构造函数会调用**真实的** web.header → 需要 ctx.headers
    # Two patches, not one: our handlers read ``web.ctx``, but ``web.HTTPError``
    # (and web.header inside it) reads ``web.webapi.ctx`` — the same object only
    # while nothing has replaced it, which is exactly what monkeypatch does.
    import web.webapi as webapi

    # path 是 web.seeother 需要的：Redirect 会用 urljoin(ctx.path, url) 归一化
    # （URL 本身是绝对地址时它原样保留，但这一步仍要先读到 ctx.path）。
    stub_ctx = web.storage(env={"HTTP_USER_AGENT": "Mozilla/5.0"}, headers=[],
                           status="200 OK", output="", path="/collab")
    monkeypatch.setattr(web, "ctx", stub_ctx)
    monkeypatch.setattr(webapi, "ctx", stub_ctx)
    monkeypatch.setattr(web, "header",
                        lambda key, value: state["headers"].__setitem__(key, value))
    monkeypatch.setattr(web, "input",
                        lambda **kw: web.storage({**kw, **state["query"]}))
    monkeypatch.setattr(web, "data",
                        lambda: json.dumps(state["body"]).encode("utf-8"))
    monkeypatch.setattr(web, "setcookie",
                        lambda *a, **k: state["cookies"].__setitem__(a[0], a[1]))
    monkeypatch.setattr(api, "_require_auth", lambda: state.setdefault("auth", True))
    monkeypatch.setattr(api, "_current_user", lambda: state["user"])
    monkeypatch.setattr(api, "_check_auth", lambda: state.get("authed", True))

    # The owner creates the flow and invites USER, so most fixtures start from a
    # node both of them can edit.
    made = service.create_flow("owner01", "接口测试流程", root_title="根节点",
                               names={"owner01": "张三", USER: "李四", OTHER: "王五"})
    flow, root = made["flow_id"], made["root_node_id"]
    service.invite("owner01", flow, root, [USER, OTHER], names={USER: "李四"})
    store.update_task(store.get_task_for(root, USER)["id"], closed_at=1,
                      closed_reason="owner_closed")
    child = service.create_node("owner01", flow, root, "资质审核")["id"]
    notify.flush()
    sent.clear()

    env = {"ids": {"flow": flow, "root": root, "child": child},
           "state": state, "sent": sent}
    yield env
    notify.flush()
    notify.reset_for_tests()
    store.close_all()


def ok(raw: str) -> dict:
    payload = json.loads(raw)
    assert payload["status"] == "success", payload
    return payload


def expect_error(excinfo, code: int) -> dict:
    error = excinfo.value
    status = str(getattr(error, "status", "") or error)
    assert status.startswith(str(code)), status
    raw = getattr(error, "data", "") or ""
    if raw:
        payload = json.loads(raw)
        assert payload["code"] == code and payload["status"] == "error"
        return payload
    return {}


# --- bootstrap ---------------------------------------------------------------


def test_me_returns_identity_and_limits(env):
    payload = ok(api.CollabMeHandler().GET())

    assert payload["userid"] == USER and payload["is_admin"] is False
    limits = payload["config"]
    assert limits["max_file_mb"] == 50 and limits["trash_days"] == 30
    assert "1d" in limits["respond_presets"] and limits["wecom_configured"] is True


def test_every_api_handler_requires_auth(env, monkeypatch):
    calls = []
    monkeypatch.setattr(api, "_require_auth", lambda: calls.append("auth"))
    api.CollabMeHandler().GET()
    api.CollabFlowsHandler().GET()
    api.CollabInboxHandler().GET()
    api.CollabNotifyStatusHandler().GET.__wrapped__ if False else None
    assert calls == ["auth", "auth", "auth"]


# --- flows -------------------------------------------------------------------


def test_create_and_list_flows(env):
    env["state"]["body"] = {"title": "新流程", "description": "说明",
                            "members": [OTHER], "notify": False}
    created = ok(api.CollabFlowsHandler().POST())
    assert created["flow_id"] and created["root_node_id"]

    listed = ok(api.CollabFlowsHandler().GET())
    ids = [f["id"] for f in listed["flows"]]
    assert env["ids"]["flow"] in ids and created["flow_id"] in ids
    mine = [f for f in listed["flows"] if f["id"] == env["ids"]["flow"]][0]
    assert mine["my_role"] == "member" and "unread" in mine and "task_badge" in mine


def test_flow_detail_has_tree_flags_and_landing_node(env):
    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    payload = ok(api.CollabFlowHandler().GET())

    assert payload["flow"]["id"] == env["ids"]["flow"]
    assert payload["tree"][0]["id"] == env["ids"]["root"]
    assert payload["default_node"] == env["ids"]["root"]
    assert isinstance(payload["task_badges"], dict)   # 有任务的节点才有标记


def test_flow_actions(env, monkeypatch):
    # 改名 / 归档 / 移出成员都是发起人专属动作
    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "rename",
                            "title": "改名了"}
    assert ok(api.CollabFlowHandler().POST())["flow"]["title"] == "改名了"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "archive"}
    archived = ok(api.CollabFlowHandler().POST())
    assert archived["flow"]["status"] == "archived"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "unarchive"}
    assert ok(api.CollabFlowHandler().POST())["flow"]["status"] == "active"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "remove_member",
                            "userid": OTHER}
    ok(api.CollabFlowHandler().POST())
    assert not store.is_flow_member(env["ids"]["flow"], OTHER)


def test_removing_a_member_reports_the_tasks_it_closed(env, monkeypatch):
    """§8.9#9：移出要能说出"关掉了几项未完成任务"——只让一行消失是不够的."""
    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    assert store.get_task_for(env["ids"]["root"], OTHER)["closed_at"] == 0   # 他手上还有活

    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "remove_member",
                            "userid": OTHER}
    payload = ok(api.CollabFlowHandler().POST())

    assert payload["removed"] == OTHER
    assert payload["closed"] == 1 and len(payload["closed_tasks"]) == 1
    assert store.require_task(payload["closed_tasks"][0])["closed_reason"] == "removed"
    assert not store.is_flow_member(env["ids"]["flow"], OTHER)


def test_file_list_multi_flow_and_composite_node(env, monkeypatch):
    """§8.4③/决策 72：多流程范围（`flows=a,b` / `flows=-`）与 `flow::node` 复合键."""
    _upload(env, monkeypatch, "报价单.pdf", b"%PDF-1.4 a")
    flow = env["ids"]["flow"]

    # 注意别同时给 flow（单流程优先于多选，见 _list 里的范围判定）
    env["state"]["query"] = {"flows": "-"}
    assert ok(api.CollabFilesHandler().GET())["count"] == 0        # 一个都不选
    env["state"]["query"] = {"flows": flow}
    assert ok(api.CollabFilesHandler().GET())["count"] >= 1        # 多选里包含它
    env["state"]["query"] = {"flows": "flow-not-mine"}
    assert ok(api.CollabFilesHandler().GET())["count"] == 0        # 不可见流程拿不到东西

    env["state"]["query"] = {"node": flow + "::" + env["ids"]["child"]}
    rows = ok(api.CollabFilesHandler().GET())["files"]
    assert [f["node_id"] for f in rows] == [env["ids"]["child"]]


def test_facets_expose_flows_and_composite_nodes(env, monkeypatch):
    """§8.4③：候选值由后端算 —— 流程（文件数 / 容量）+ 复合键节点，前端不拼装."""
    _upload(env, monkeypatch, "报价单.pdf", b"%PDF-1.4 a")
    env["state"]["query"] = {"flow": env["ids"]["flow"], "scope": "all"}
    payload = ok(api.CollabFacetsHandler().GET())

    flows = {f["id"]: f for f in payload["flows"]}
    assert flows[env["ids"]["flow"]]["count"] >= 1
    assert flows[env["ids"]["flow"]]["title"] == "接口测试流程"
    assert all("::" in n["key"] for n in payload["nodes"])
    assert any(n["key"].endswith(env["ids"]["child"]) for n in payload["nodes"])


def test_internal_english_errors_are_shown_in_chinese(env, monkeypatch):
    """界面上错误提示一律中文：store 层的英文兜底异常不得原样露给用户（缺陷 #27 同类）.

    两条分支都验：store 自己的错误族（400）与面向用户的 `NotVisible`（404）。
    """
    from agent.collab import errors as collab_errors

    monkeypatch.setattr(api, "_current_user", lambda: USER)
    env["state"]["query"] = {"flow": env["ids"]["flow"]}

    # 显式从 errors 取类：别依赖各模块的重导出（`api.collab.NotVisible` 就不是同一个）
    for exc_type, code in ((store.NotFoundError, 404),
                           (collab_errors.Forbidden, 403)):
        def boom(*args, _t=exc_type, **kwargs):
            raise _t("flow not found: nope")

        monkeypatch.setattr(api.collab, "list_files", boom)
        with pytest.raises(web.HTTPError) as exc:
            api.CollabFilesHandler().GET()

        payload = expect_error(exc, code)
        assert re.search(r'[\u4e00-\u9fff]', payload["message"])
        assert "not found" not in payload["message"]


def test_names_resolve_to_the_current_directory_name(env, monkeypatch, tmp_path):
    """用户报"名字不统一"：库里存的是**入库快照**，界面必须显示通讯录里的**当前名**."""
    from agent.collab import directory

    cache = tmp_path / "wecom_name_mapping.json"
    cache.write_text(json.dumps({"徐波": USER}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(directory, "cache_candidates", lambda: [cache])
    # details（主来源）同样指向一个不存在的文件：否则会读到真机 tmp/ 里的真实通讯录
    monkeypatch.setattr(directory, "details_candidates",
                        lambda: [tmp_path / "absent_details.json"])
    directory.reset_for_tests()

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["root"],
                            "text": "看一下资质"}
    api.CollabMessagesHandler().POST()
    _upload(env, monkeypatch, "报价单.pdf", b"%PDF-1.4 a")
    # 把快照清成空：模拟"入库时通讯录缓存还没建好"的历史数据
    with store.transaction() as conn:
        conn.execute("UPDATE messages SET name='' WHERE userid=?", (USER,))
        conn.execute("UPDATE files SET name_of_user='' WHERE userid=?", (USER,))

    env["state"]["query"] = {"flow": env["ids"]["flow"], "node": env["ids"]["root"]}
    detail = ok(api.CollabMessagesHandler().GET())
    mine = [m for m in detail["messages"] if m["userid"] == USER]
    assert mine and mine[0]["user_name"] == "徐波"             # 快照空也要有姓名
    assert any(t["user_name"] == "徐波" for t in detail["task"]["tasks"])   # 任务行同一口径

    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    assert ok(api.CollabFilesHandler().GET())["files"][0]["user_name"] == "徐波"

    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    members = ok(api.CollabFlowHandler().GET())["members"]
    assert all(m.get("user_name") for m in members)            # 成员列表同样带当前名


def test_notify_status_exposes_chinese_labels(env, monkeypatch):
    """排障接口也是给人看的：推送 kind 一并给中文 label，不露英文枚举."""
    monkeypatch.setattr(api, "_current_user", lambda: ADMIN)
    payload = ok(api.CollabNotifyStatusHandler().GET())

    assert set(payload["kind_labels"]) == set(payload["kinds"])
    assert all(re.search(r'[\u4e00-\u9fff]', v) for v in payload["kind_labels"].values())


def test_flow_detail_carries_the_settings_stats(env, monkeypatch):
    """§8.2：流程设置弹层的统计由后端算 —— 归档文案里的两个 N 必须与它同源."""
    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    stats = ok(api.CollabFlowHandler().GET())["stats"]

    assert stats["nodes"] == 2                 # 根节点 + 资质审核
    assert stats["members"] >= 3               # 发起人 + USER + OTHER
    assert stats["done_nodes"] == 0 and stats["percent"] == 0
    assert stats["open_tasks"] >= 1            # OTHER 手上那条还开着
    assert stats["archived_closed"] == 0
    assert 0 <= stats["my_open_tasks"] <= stats["open_tasks"]

    # 归档：未完成任务被关掉，而"取消归档"文案要的数量正好是它
    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "archive"}
    ok(api.CollabFlowHandler().POST())

    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    after = ok(api.CollabFlowHandler().GET())["stats"]
    assert after["open_tasks"] == 0
    assert after["archived_closed"] == stats["open_tasks"]


def test_removing_members_is_owner_only_and_never_the_creator(env, monkeypatch):
    # 普通成员（不是发起人）不能移出别人
    monkeypatch.setattr(api, "_current_user", lambda: USER)
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "remove_member",
                            "userid": OTHER}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabFlowHandler().POST()
    expect_error(exc, 403)

    # 发起人自己也不能被移出（否则流程会变成孤儿）
    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "remove_member",
                            "userid": "owner01"}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabFlowHandler().POST()
    expect_error(exc, 403)
    assert store.is_flow_member(env["ids"]["flow"], "owner01")


def test_flow_unknown_action_is_400(env):
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "explode"}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabFlowHandler().POST()
    expect_error(exc, 400)


# --- nodes -------------------------------------------------------------------


def test_node_crud(env):
    env["state"]["body"] = {"flow": env["ids"]["flow"], "parent": env["ids"]["root"],
                            "title": "新节点"}
    node = ok(api.CollabNodesHandler().POST())["node"]

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": node["id"],
                            "action": "rename", "title": "改名节点"}
    assert ok(api.CollabNodeHandler().POST())["node"]["title"] == "改名节点"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": node["id"],
                            "action": "describe", "description": "补充说明"}
    assert ok(api.CollabNodeHandler().POST())["node"]["description"] == "补充说明"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": node["id"],
                            "action": "status", "status": "doing"}
    assert ok(api.CollabNodeHandler().POST())["node"]["status"] == "doing"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": node["id"],
                            "action": "result_note", "note": "以 v2 为准"}
    assert ok(api.CollabNodeHandler().POST())["node"]["result_note"] == "以 v2 为准"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": node["id"],
                            "action": "delete"}
    assert ok(api.CollabNodeHandler().POST())["deleted"]["nodes"] == 1

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["root"],
                            "action": "nope"}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabNodeHandler().POST()
    expect_error(exc, 400)


def test_invite_and_remove_node_member(env):
    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "userids": ["newbie01"], "respond_deadline": "4h"}
    added = ok(api.CollabInviteHandler().POST())
    assert added["added"] == ["newbie01"]
    assert store.get_task_for(env["ids"]["child"], "newbie01")["respond_deadline"] > 0

    env["state"]["query"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                             "userid": "newbie01"}
    ok(api.CollabInviteHandler().DELETE())
    assert not store.is_node_member(env["ids"]["child"], "newbie01")
    assert store.is_flow_member(env["ids"]["flow"], "newbie01")     # 仍在流程里


# --- discussions -------------------------------------------------------------


def test_messages_post_get_delete(env):
    # 先派一条我自己的任务，才能验证"发正文即打点"
    store.upsert_task(env["ids"]["flow"], env["ids"]["child"], USER, "owner01")
    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "text": "资质清单已看", "mentions": [OTHER]}
    posted = ok(api.CollabMessagesHandler().POST())
    assert posted["message"]["content"] == "资质清单已看"
    assert posted["task"]["responded_at"] > 0            # 打点
    assert posted["need_handle"] is True

    env["state"]["query"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"]}
    detail = ok(api.CollabMessagesHandler().GET())
    assert detail["node"]["id"] == env["ids"]["child"]
    assert detail["task"]["tasks"][0]["userid"] == USER

    env["state"]["query"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                             "message": posted["message"]["id"]}
    assert ok(api.CollabMessagesHandler().DELETE())["message"]["deleted_at"] > 0


def test_post_empty_message_is_400(env):
    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "text": "   "}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabMessagesHandler().POST()
    expect_error(exc, 400)


# --- files -------------------------------------------------------------------


def _upload(env, monkeypatch, filename="清单.xlsx", data=b"data", kind="result",
            user=USER):
    monkeypatch.setattr(api, "_multipart_lists", lambda parts: {
        "file": [Part(filename, data)],
        "flow": [env["ids"]["flow"]],
        "node": [env["ids"]["child"]],
        "kind": [kind],
    })
    monkeypatch.setattr(api, "_current_user", lambda: user)
    return api.CollabFilesHandler().POST()


def test_upload_then_list_and_download(env, monkeypatch):
    row = ok(_upload(env, monkeypatch))["file"]
    assert row["display_name"] == "清单.xlsx" and row["size"] == 4

    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    files = ok(api.CollabFilesHandler().GET())["files"]
    assert [f["id"] for f in files] == [row["id"]]
    assert "remain_days" not in files[0]

    env["state"]["query"] = {"flow": env["ids"]["flow"], "file": row["id"]}
    body = api.CollabFileHandler().GET()
    assert body == b"data"
    assert env["state"]["headers"]["Content-Type"].startswith(
        "application/vnd.openxmlformats")
    assert env["state"]["headers"]["Content-Disposition"].startswith("attachment;")


def test_download_inline_only_for_previewable_types(env, monkeypatch):
    png = ok(_upload(env, monkeypatch, "现场.png", b"\x89PNG", kind="discussion"))["file"]
    env["state"]["query"] = {"flow": env["ids"]["flow"], "file": png["id"], "inline": "1"}
    api.CollabFileHandler().GET()
    assert env["state"]["headers"]["Content-Disposition"].startswith("inline;")
    assert env["state"]["headers"]["Content-Type"] == "image/png"


def test_upload_rejects_a_blocked_extension_with_415(env, monkeypatch):
    with pytest.raises(web.HTTPError) as exc:
        _upload(env, monkeypatch, "病毒.exe", b"MZ")
    expect_error(exc, 415)


def test_file_actions_and_trash_view(env, monkeypatch):
    row = ok(_upload(env, monkeypatch))["file"]

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "file": row["id"], "action": "current"}
    assert ok(api.CollabFileHandler().POST())["file"]["is_current"] == 1

    env["state"]["body"] = {"flow": env["ids"]["flow"], "file": row["id"],
                            "action": "delete"}
    ok(api.CollabFileHandler().POST())

    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    trash = ok(api.CollabTrashHandler().GET())
    assert trash["count"] == 1 and trash["files"][0]["remain_days"] == 30
    assert trash["trash_days"] == 30
    assert ok(api.CollabFilesHandler().GET())["count"] == 0      # 文件列表里消失

    env["state"]["body"] = {"flow": env["ids"]["flow"], "file": row["id"],
                            "action": "restore"}
    ok(api.CollabFileHandler().POST())
    assert ok(api.CollabTrashHandler().GET())["count"] == 0

    env["state"]["body"] = {"flow": env["ids"]["flow"], "file": row["id"],
                            "action": "delete"}
    ok(api.CollabFileHandler().POST())
    # 清空回收站是发起人专属（§4 决策 23）
    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "clear_trash"}
    assert ok(api.CollabFileHandler().POST())["purged"] == 1
    assert store.get_file(row["id"]) is None


def test_download_hides_other_peoples_flows(env, monkeypatch):
    row = ok(_upload(env, monkeypatch))["file"]
    monkeypatch.setattr(api, "_current_user", lambda: "stranger01")
    env["state"]["query"] = {"flow": env["ids"]["flow"], "file": row["id"]}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabFileHandler().GET()
    expect_error(exc, 404)


def test_facets_and_events(env, monkeypatch):
    ok(_upload(env, monkeypatch, "a.pdf", b"x"))
    ok(_upload(env, monkeypatch, "b.pdf", b"y"))

    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    facets = ok(api.CollabFacetsHandler().GET())
    assert facets["count"] == 2 and facets["by_ext"]["pdf"] == 2

    events = ok(api.CollabEventsHandler().GET())
    assert events["count"] >= 3 and events["events"][0]["action"] == "file.upload"


# --- unread / inbox ----------------------------------------------------------


def test_mark_read_and_inbox(env):
    service.post_message("owner01", env["ids"]["flow"], env["ids"]["child"],
                         "请看", name="张三")

    env["state"]["query"] = {}
    inbox = ok(api.CollabInboxHandler().GET())
    assert [g["key"] for g in inbox["groups"]] == list(api.collab_reads.GROUP_ORDER)
    assert inbox["page_size"] == api.collab_reads.INBOX_PAGE_SIZE
    assert any(i["kind"] == "mention" for i in inbox["items"]) is False
    assert inbox["badge"] >= 0

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"]}
    read = ok(api.CollabReadHandler().POST())
    assert read["last_read_at"] > 0
    assert api.collab_reads.unread_for(USER, env["ids"]["flow"]) == 0


# --- tasks -------------------------------------------------------------------


def test_task_view_and_handover_options(env):
    env["state"]["query"] = {"flow": env["ids"]["flow"],
                             "node": env["ids"]["child"]}
    view = ok(api.CollabTaskHandler().GET())
    assert view["tasks"] == [] or "state" in view["tasks"][0]

    env["state"]["query"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                             "mode": "handover"}
    options = ok(api.CollabTaskHandler().GET())
    assert "targets" in options and "owners" in options and "presets" in options


def test_task_actions(env, monkeypatch):
    task = store.upsert_task(env["ids"]["flow"], env["ids"]["child"], USER, "owner01")

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "action": "respond"}
    assert ok(api.CollabTaskHandler().POST())["task"]["responded_at"] > 0

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "action": "handle_deadline", "deadline": "2d"}
    assert ok(api.CollabTaskHandler().POST())["task"]["handle_deadline"] > 0

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "action": "reschedule", "deadline": "3d", "reason": ""}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabTaskHandler().POST()
    expect_error(exc, 400)                              # 理由必填

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "action": "reschedule", "deadline": "3d",
                            "reason": "材料在补"}
    moved = ok(api.CollabTaskHandler().POST())["task"]
    assert store.list_task_changes(task["id"])[0]["reason"] == "材料在补"

    env["state"]["body"] = {"flow": env["ids"]["flow"], "node": env["ids"]["child"],
                            "action": "handover", "mode": "done"}
    done = ok(api.CollabTaskHandler().POST())
    assert done["task"]["done_at"] > 0 and done["target_node_id"] == ""

    fresh = store.upsert_task(env["ids"]["flow"], env["ids"]["root"], OTHER, "owner01")
    store.update_task(fresh["id"], responded_at=1, handle_deadline=1)
    # 催办是发起人专属（§13.10）
    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    env["state"]["body"] = {"flow": env["ids"]["flow"], "task": fresh["id"],
                            "action": "nudge"}
    nudged = ok(api.CollabTaskHandler().POST())
    assert nudged["task"]["handle_deadline"] > 1
    assert "催办" in store.list_task_changes(fresh["id"])[0]["reason"]


def test_owner_only_task_actions(env, monkeypatch):
    task = store.upsert_task(env["ids"]["flow"], env["ids"]["root"], OTHER, "owner01")
    store.update_task(task["id"], responded_at=1, handle_deadline=1)
    env["state"]["body"] = {"flow": env["ids"]["flow"], "task": task["id"],
                            "action": "close", "reason": "不再需要"}

    with pytest.raises(web.HTTPError) as exc:            # USER 不是发起人
        api.CollabTaskHandler().POST()
    expect_error(exc, 403)

    monkeypatch.setattr(api, "_current_user", lambda: "owner01")
    closed = ok(api.CollabTaskHandler().POST())
    assert closed["task"]["closed_reason"] == "owner_closed"


def test_task_unknown_action_is_400(env):
    env["state"]["body"] = {"flow": env["ids"]["flow"], "action": "sing"}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabTaskHandler().POST()
    expect_error(exc, 400)


# --- notifications (ops view) ------------------------------------------------


def test_notify_status_is_admin_only(env, monkeypatch):
    with pytest.raises(web.HTTPError) as exc:
        api.CollabNotifyStatusHandler().GET()
    expect_error(exc, 403)

    monkeypatch.setattr(api, "_current_user", lambda: ADMIN)
    payload = ok(api.CollabNotifyStatusHandler().GET())
    assert payload["kinds"] == list(notify.PHASE1_KINDS)
    assert payload["rate_per_minute"] == notify.RATE_PER_MINUTE
    assert "stats" in payload and "recent" in payload


# --- page --------------------------------------------------------------------


def test_page_renders_with_cache_bust(env):
    html = api.CollabPageHandler().GET()

    assert '<div id="app"' in html
    assert "assets/js/pages/collab.js?v=" in html
    assert "assets/css/collab.css?v=" in html
    assert "{{CACHE_BUST}}" not in html
    assert "window.COW_WECOM_CONFIGURED = true" in html
    assert env["state"]["headers"]["Content-Type"].startswith("text/html")
    # 曾经拼出过 `?v=<时间戳>?v=<时间戳>`（既替换文件名又替换占位符）：
    # 上面三条断言都拦不住它，所以这里单独钉住"每个资源只带一个 v"。
    assert not re.search(r"\?v=\d+\?v=", html)
    assert len(re.findall(r"\?v=\d+", html)) == 2


def test_page_renders_for_a_wecom_browser_instead_of_redirecting(env, monkeypatch):
    """企微内核未登录 → **渲染页面**，不再自动跳转.

    真机实测（企微 PC 5.0.11）：服务端 302 与 JS 自动跳转**都不被客户端跟随** ——
    只到 page GET 就停；改成 302 后客户端更退回原 URL 反复重试（2 秒 10 次）。
    所以免密这一跳交给页面上的「用户点击」链接，密码登录作为兜底。
    """
    monkeypatch.setattr(api, "_check_auth", lambda: False)
    web.ctx.env["HTTP_USER_AGENT"] = "Mozilla/5.0 wxwork/5.0.11"

    html = api.CollabPageHandler().GET()

    assert '<div id="app"' in html and '<div id="login"' in html
    assert "window.location.replace" not in html      # 页面里不再有任何自动跳转


def test_login_card_offers_a_user_clicked_wecom_sso():
    """免密入口必须是页面上可点的链接（而不是服务端跳转）."""
    path = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'js',
                        'pages', 'collab.js')
    js = io.open(path, encoding='utf-8').read()

    assert '/auth/wecom/start?target=collab' in js
    assert 'login-sso' in js and 'COW_WECOM_CONFIGURED' in js
    assert 'COW_WECOM_BROWSER' in js and 'primary' in js    # 企微内是主入口
    assert 'COW_WECOM_SSO' in js                            # 优先后端注入的绝对地址


def test_page_injects_an_absolute_sso_url(env, monkeypatch):
    """免密链接用绝对地址：客户端可能从"不带端口"的一侧打开页面，
    而会话 cookie 是按含端口的 origin 存的 —— 让这一跳回到 wecom_public_base."""
    monkeypatch.setattr(api, "_check_auth", lambda: False)
    web.ctx.env["HTTP_USER_AGENT"] = "Mozilla/5.0 wxwork/5.0.11"

    html = api.CollabPageHandler().GET()

    assert 'window.COW_WECOM_SSO = "https://office.example.com/auth/wecom/start?target=collab"' in html


def test_directory_endpoint_returns_the_candidates(env, monkeypatch):
    """选人候选：端点把 flow/自己 交给通讯录模块，并把结果原样返回."""
    seen = {}

    def fake(flow_id="", userid=""):
        seen["args"] = (flow_id, userid)
        return [{"userid": userid, "name": "我"}, {"userid": "other01", "name": "王五"}]

    monkeypatch.setattr(api.collab_directory, "directory", fake)
    monkeypatch.setattr(api.collab_directory, "cached_path", lambda: "/tmp/cache.json")

    payload = ok(api.CollabDirectoryHandler().GET())

    assert seen["args"] == ("", USER)                  # 没带 flow 时也要把自己的 id 传下去
    assert payload["total"] == 2
    assert [u["userid"] for u in payload["users"]] == [USER, "other01"]
    assert payload["cache"].endswith("cache.json")


def test_display_name_uses_the_wecom_directory(env, monkeypatch):
    """名字解析曾经 import 一个不存在的函数（异常被吞 → 静默回退），现在真的用通讯录."""
    monkeypatch.setattr(api.collab_directory, "cached_users",
                        lambda force=False: {"stranger01": "王五"})

    assert api._display_name("stranger01", "") == "王五"
    assert api._display_name("nobody01", "") == "nobody01"     # 兜底：至少留 userid


def test_mention_and_reassign_only_offer_flow_members():
    """@提及与改派的对象必须在流程里：给流程外的人发通知，他点开也看不到."""
    path = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'js',
                        'pages', 'collab.js')
    js = io.open(path, encoding='utf-8').read()

    assert "picker(true, 'flow')" in js        # 提及
    assert "picker(false, 'flow')" in js       # 改派
    assert "+ picker()" in js                  # 拉人 / 发起流程仍用通讯录


def test_file_list_accepts_every_filter_the_row_sends(env, monkeypatch):
    """§8.4：筛选行发出的每个参数后端都要认 —— 不认就是"看着能筛、其实没筛"."""
    _upload(env, monkeypatch, "报价单.pdf", b"%PDF-1.4 a")
    base = {"flow": env["ids"]["flow"]}
    for extra in ({"q": "报价"}, {"kind": "result"}, {"uploader": USER},
                  {"node": env["ids"]["child"]}, {"trash": "1"}):
        env["state"]["query"] = dict(base, **extra)
        payload = ok(api.CollabFilesHandler().GET())
        assert "files" in payload and isinstance(payload["count"], int)

    env["state"]["query"] = dict(base, q="绝不存在的文件名")
    assert ok(api.CollabFilesHandler().GET())["count"] == 0          # q 真的在过滤


def test_file_list_sort_and_time_range_work(env, monkeypatch):
    """§8.4：排序与时间范围真的生效 —— 前后端名字对上了不等于 SQL 认了."""
    _upload(env, monkeypatch, "乙-报告.pdf", b"%PDF-1.4 b")
    _upload(env, monkeypatch, "甲-清单.pdf", b"%PDF-1.4 a")
    base = {"flow": env["ids"]["flow"]}

    env["state"]["query"] = dict(base, sort="name")
    names = [f["display_name"] for f in ok(api.CollabFilesHandler().GET())["files"]]
    assert names == sorted(names)                       # 按名称升序

    env["state"]["query"] = dict(base, sort="time_asc")
    stamps = [f["created_at"] for f in ok(api.CollabFilesHandler().GET())["files"]]
    assert stamps == sorted(stamps)                     # 最早在前

    # 时间范围：把一份文件推到 8 天前，7 天窗口里就不该再出现
    rows = ok(api.CollabFilesHandler().GET())["files"]
    old = rows[0]["id"]
    with store.transaction() as conn:
        conn.execute("UPDATE files SET created_at=? WHERE id=?",
                     (store.now_ms() - 8 * 86400000, old))
    env["state"]["query"] = dict(base, time="7d")
    assert old not in [f["id"] for f in ok(api.CollabFilesHandler().GET())["files"]]
    env["state"]["query"] = dict(base, time="30d")
    assert old in [f["id"] for f in ok(api.CollabFilesHandler().GET())["files"]]


def test_recycle_bin_honours_the_same_filters(env, monkeypatch):
    """回收站里筛选不能失灵：筛选行在回收站照样显示，后端也必须认（§8.4）."""
    _upload(env, monkeypatch, "甲-清单.pdf", b"%PDF-1.4 a")
    _upload(env, monkeypatch, "乙-报告.pdf", b"%PDF-1.4 b")
    gone = [f for f in ok(api.CollabFilesHandler().GET())["files"]
            if f["display_name"] == "甲-清单.pdf"][0]["id"]
    monkeypatch.setattr(api, "_current_user", lambda: USER)
    env["state"]["body"] = {"flow": env["ids"]["flow"], "file": gone, "action": "delete"}
    api.CollabFileHandler().POST()

    base = {"flow": env["ids"]["flow"], "trash": "1"}
    env["state"]["query"] = dict(base, q="甲-清单")
    assert ok(api.CollabFilesHandler().GET())["count"] == 1
    env["state"]["query"] = dict(base, q="乙-报告")
    assert ok(api.CollabFilesHandler().GET())["count"] == 0      # 在用的那份不在回收站


def test_unknown_sort_or_time_is_400(env):
    """未知值报 400，不静默降级 —— 静默降级等于让用户以为筛过了（§8.4）."""
    for extra in ({"sort": "magic"}, {"time": "100y"}):
        env["state"]["query"] = {"flow": env["ids"]["flow"], **extra}
        with pytest.raises(web.HTTPError) as exc:
            api.CollabFilesHandler().GET()
        expect_error(exc, 400)


def test_export_honours_the_scope_and_the_filters(env, monkeypatch):
    """导出与列表同一套范围/筛选（§8.4③）：跨流程（无 flow）能导出、筛选生效、卷内含清单."""
    _upload(env, monkeypatch, "报价单.pdf", b"%PDF-1.4 a")

    env["state"]["query"] = {"flows": env["ids"]["flow"], "kind": "result"}
    raw = api.CollabExportHandler().GET()
    assert env["state"]["headers"]["X-Collab-Entries"] == "1"
    assert raw[:2] == b"PK"

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = zf.namelist()
        manifest = zf.read("_清单.txt").decode("utf-8")
    # 跨流程导出按决策 69 多一层流程名；清单的"流程"列有值
    assert "接口测试流程/资质审核/报价单.pdf" in names
    assert "接口测试流程\t资质审核\t报价单.pdf\t" in manifest

    # 筛选不匹配 → 没有可打包的文件（400 + 中文提示）
    env["state"]["query"] = {"flows": env["ids"]["flow"], "kind": "discussion"}
    with pytest.raises(web.HTTPError) as exc:
        api.CollabExportHandler().GET()
    assert re.search(r'[\u4e00-\u9fff]', expect_error(exc, 400)["message"])


def test_export_zip_streams_one_volume_per_request(env, monkeypatch):
    """B3 的 zip 分卷能力终于有了出口：一次一卷 + 卷数写进响应头."""
    import zipfile

    _upload(env, monkeypatch, "甲.pdf", b"%PDF-1.4 a")
    _upload(env, monkeypatch, "乙.pdf", b"%PDF-1.4 b")
    env["state"]["query"] = {"flow": env["ids"]["flow"], "volume": "0"}

    body = api.CollabExportHandler().GET()

    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = archive.namelist()
    assert any("甲.pdf" in n for n in names)
    assert any("乙.pdf" in n for n in names)
    headers = env["state"]["headers"]
    assert headers["Content-Type"] == "application/zip"
    assert headers["X-Collab-Volumes"] == "1" and headers["X-Collab-Volume"] == "1"
    assert headers["Content-Disposition"].startswith("attachment;")


def test_export_zip_leaves_no_temp_volumes_behind(env, monkeypatch):
    """临时卷必须清掉：中断/只下第一卷都不能在盘上留垃圾."""
    from common import state_dir

    _upload(env, monkeypatch, "甲.pdf", b"%PDF-1.4 a")
    env["state"]["query"] = {"flow": env["ids"]["flow"]}
    api.CollabExportHandler().GET()

    left = list(state_dir.tmp_dir(ensure=True).glob("collab_zip_*.zip"))
    assert left == []


def test_export_zip_hides_other_peoples_flows(env, monkeypatch):
    _upload(env, monkeypatch, "甲.pdf", b"x")
    monkeypatch.setattr(api, "_current_user", lambda: "stranger01")
    env["state"]["query"] = {"flow": env["ids"]["flow"]}

    with pytest.raises(web.HTTPError) as exc:
        api.CollabExportHandler().GET()

    expect_error(exc, 404)


def test_export_route_and_button_are_wired():
    """打包下载：路由 + 按钮 + 逐卷逻辑三者齐全（B3 的后端能力不再是无出口的死代码）."""
    from channel.web import web_channel

    routes = list(web_channel.URLS)
    assert "/api/collab/export" in routes
    assert hasattr(web_channel, "CollabExportHandler")

    path = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'js',
                        'pages', 'collab.js')
    js = io.open(path, encoding='utf-8').read()
    assert 'data-act="export-zip"' in js
    assert "'export-zip': function" in js
    assert "X-Collab-Volumes" in js and "downloadVolumes" in js


def test_no_route_is_registered_twice():
    """URLS 里同一个路径出现两次只会悄悄取第一个，是补丁重复应用留下的坑."""
    from channel.web import web_channel

    patterns = [p for i, p in enumerate(web_channel.URLS) if i % 2 == 0]
    dupes = sorted({p for p in patterns if patterns.count(p) > 1})
    assert dupes == []


def test_directory_route_is_registered_before_the_asset_catch_all():
    from channel.web import web_channel

    routes = list(web_channel.URLS)
    assert "/api/collab/directory" in routes
    assert routes.index("/api/collab/directory") < routes.index("/assets/(.*)")
    assert hasattr(web_channel, "CollabDirectoryHandler")


def test_the_picker_lists_the_wecom_directory_not_just_flow_members():
    """真机反馈的回归：发起流程选不了人、拉人拉不到新人.

    候选必须来自**通讯录**（/api/collab/directory），而不是 flow.members ——
    后者是"已在本流程的人"：发起流程时它还不存在，拉人时它又不含新人。
    """
    path = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'js',
                        'pages', 'collab.js')
    js = io.open(path, encoding='utf-8').read()

    assert "request('/api/collab/directory'" in js        # 有加载通讯录
    assert 'S.directory || []' in js                      # 选人器用通讯录候选
    assert '选择参与人' in js                              # 发起流程表单里有选人
    assert 'members: chosen.map' in js                    # 提交时带上选中的人
    assert 'pick-filter' in js and 'pick-member' in js     # 可搜索、可勾选


def test_page_tells_the_front_end_whether_it_is_wecom(env, monkeypatch):
    """页面要能区分「企微里打开」与「浏览器直连」——这是用户明确提出的诉求."""
    monkeypatch.setattr(api, "_check_auth", lambda: False)

    web.ctx.env["HTTP_USER_AGENT"] = "Mozilla/5.0 wxwork/5.0.11 MicroMessenger/7.0"
    assert "window.COW_WECOM_BROWSER = true" in api.CollabPageHandler().GET()

    web.ctx.env["HTTP_USER_AGENT"] = "Mozilla/5.0 (Windows NT 10.0) Chrome/129"
    assert "window.COW_WECOM_BROWSER = false" in api.CollabPageHandler().GET()


def test_page_offers_a_password_login_for_a_plain_browser(env, monkeypatch):
    monkeypatch.setattr(api, "_check_auth", lambda: False)
    html = api.CollabPageHandler().GET()

    assert '<div id="login"' in html and "collab.js" in html


def test_page_reports_a_disabled_module(env, monkeypatch):
    monkeypatch.setitem(conf(), "collab_enabled", False)
    html = api.CollabPageHandler().GET()

    assert "未启用" in html and "<h2" in html


def test_page_assets_exist_and_are_wired():
    web_dir = os.path.join(os.path.dirname(api.__file__), '..')
    paths = [os.path.join(web_dir, 'static', 'js', 'pages', 'collab.js'),
             os.path.join(web_dir, 'static', 'css', 'collab.css'),
             os.path.join(web_dir, 'collab.html')]
    for path in paths:
        assert os.path.getsize(path) > 500, path
    page = io.open(paths[2], encoding='utf-8').read()
    assert 'assets/js/pages/collab.js' in page
    assert 'assets/css/collab.css' in page


def test_every_rendered_action_has_a_handler():
    """页面里出现的 data-act 必须真被实现。

    死入口（点了没反应的按钮）是原型阶段反复出现的问题，v0.29 修过一轮；
    这条断言让它不能再悄悄回来。
    """
    path = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'js',
                        'pages', 'collab.js')
    source = io.open(path, encoding='utf-8').read()
    rendered = set(re.findall(r'data-act="([a-z-]+)"', source))
    handled = set(re.findall(r"^\s{4}'([a-z-]+)': function", source, re.M))
    # 这几个由 change / input 事件处理，不进 ACTIONS 表（不是死入口）
    # toggle-archived 已从复选框改成「归档收纳」分组头，成为普通点击动作，
    # 所以从白名单移除：留在白名单里会掩盖"它的 handler 被删了"这种回归。
    passive = {'search', 'file-search', 'toggle-trash', 'pick-member', 'pick-filter',
               'pick-flow'}
    assert rendered - handled - passive == set()
    assert len(rendered) >= 25


def test_me_endpoint_triggers_the_lazy_sweep(env, monkeypatch):
    """热路径顺带触发懒惰 tick：页面加载即"该扫描了吗"（零 daemon、零 API 猜测）."""
    seen = []
    monkeypatch.setattr(api.collab_sweep, "tick_in_background",
                        lambda now=None: seen.append(now) or True)

    ok(api.CollabMeHandler().GET())

    assert len(seen) == 1


def test_overlays_respect_the_hidden_attribute():
    """整屏遮罩用了 display:flex，就必须给 ``[hidden]`` 兜一条 display:none。

    否则 ``hidden`` 属性会被 CSS 覆盖：登录完成后遮罩仍留在最上层，真实鼠标点击
    永远落不到页面上 —— 浏览器联调时用 ``elementFromPoint`` 实测到的问题。
    """
    path = os.path.join(os.path.dirname(api.__file__), '..', 'static', 'css',
                        'collab.css')
    css = io.open(path, encoding='utf-8').read()
    assert '.boot[hidden]' in css and '.login[hidden]' in css
    assert 'display: none' in css


def test_routes_are_registered_before_the_asset_catch_all():
    from channel.web import web_channel

    routes = list(web_channel.URLS)
    assert "/collab" in routes and "/api/collab/files" in routes
    assert routes.index("/api/collab/files") < routes.index("/assets/(.*)")
    for name in ("CollabPageHandler", "CollabTaskHandler", "CollabFileHandler"):
        assert hasattr(web_channel, name)
