"""选人候选名单（企微通讯录）——真机两个选人缺陷的回归.

真机反馈：「发起流程时选不了其他的企微用户；节点拉人时也拉不了别人」。
根因是候选名单取错了源（取的是"当前流程已有成员"）。这里钉住正确的三条来源：
通讯录 ∪ 流程成员 ∪ 你自己，且缓存缺失时**降级但不清空**。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent.collab import directory, service, store
from config import conf


@pytest.fixture()
def env(tmp_path, monkeypatch):
    # 通知队列的排空与连接关闭由 conftest 的 autouse 夹具负责；这里**不要**再手搓
    # teardown —— 自己关连接会跑在它之前，正好撞上通知后台线程写库（database is locked）。
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    directory.reset_for_tests()
    yield tmp_path
    directory.reset_for_tests()


def _cache(tmp_path, mapping) -> "object":
    path = tmp_path / "wecom_name_mapping.json"
    path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
    return path


def _patch_caches(monkeypatch, name_path, details_path=None):
    """把**两份**通讯录缓存都指向测试文件。

    details（权限页同步的那份）现在是**主来源**：只 patch name_mapping 的话，用例会去读
    真机 ``tmp/wecom_user_details.json`` —— 断言"名单只有这几个人"就会在别人机器上随机失败。
    ``details_path=None`` 表示"这份不存在"。
    """
    absent = Path(name_path).parent / "absent_details.json"
    monkeypatch.setattr(directory, "cache_candidates", lambda: [Path(name_path)])
    monkeypatch.setattr(directory, "details_candidates",
                        lambda: [Path(details_path) if details_path else absent])


def _details(tmp_path, payload) -> "object":
    path = tmp_path / "wecom_user_details.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_cache_is_read_and_inverted_to_userid_name(env, monkeypatch):
    """缓存是"姓名→userid"（发消息工具的口径），选人器要的是"userid→姓名"."""
    path = _cache(env, {"许松誉James": "XuSongYu", "乐金辉": "YueJinHui"})
    _patch_caches(monkeypatch, path)

    users = directory.directory()

    assert {u["userid"]: u["name"] for u in users} == {
        "XuSongYu": "许松誉James", "YueJinHui": "乐金辉"}
    # 顺序按姓名（Unicode 码位序，中文姓名排序够用且稳定）
    assert [u["name"] for u in users] == sorted(u["name"] for u in users)
    assert directory.cached_path() == str(path)


def test_directory_unions_directory_flow_members_and_the_caller(env, monkeypatch):
    path = _cache(env, {"许松誉James": "XuSongYu"})
    _patch_caches(monkeypatch, path)
    made = service.create_flow("owner01", "流程", member_ids=["outsider01"],
                               names={"outsider01": "外人"}, notify=False)

    ids = [u["userid"] for u in directory.directory(made["flow_id"], "caller01")]

    assert "XuSongYu" in ids            # 通讯录里的人（这才是"别的企微用户"）
    assert "outsider01" in ids          # 已在流程、但缓存里没有的人也不能丢
    assert "caller01" in ids            # 你自己（发起流程默认选中）


def test_without_a_cache_it_degrades_but_never_empties(env, monkeypatch):
    _patch_caches(monkeypatch, env / "absent.json")
    # notify=False：本用例只验名单降级，不需要推送后台线程同时写这个临时库
    made = service.create_flow("owner01", "没有缓存的流程", member_ids=["a01"],
                               notify=False)

    ids = {u["userid"] for u in directory.directory(made["flow_id"], "owner01")}

    assert ids == {"owner01", "a01"}     # 短一点，但选人器不会是空的


def test_a_broken_cache_file_does_not_break_the_picker(env, monkeypatch):
    path = env / "wecom_name_mapping.json"
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    _patch_caches(monkeypatch, path)

    assert directory.directory("", "me01") == [
        {"userid": "me01", "name": "me01", "department": ""}]


def test_a_cache_with_junk_entries_keeps_only_usable_rows(env, monkeypatch):
    path = _cache(env, {"有名字": "uid01", "": "uid02", "没 userid": ""})
    _patch_caches(monkeypatch, path)

    assert [u["userid"] for u in directory.directory()] == ["uid01"]


def test_attach_names_prefers_the_current_directory_name(env, monkeypatch):
    """统一显示名：通讯录（**当前**名）> 流程成员快照 > 行内快照 > userid.

    这条是"同一个人在不同页面名字不一样"的护栏：快照只是后备，当前名优先。
    """
    path = _cache(env, {"许松誉James": "XuSongYu"})
    _patch_caches(monkeypatch, path)
    directory.reset_for_tests()

    rows = [{"userid": "XuSongYu", "name": "旧名字"},
            {"userid": "unknown01", "name": "快照名"},
            {"userid": "nobody01", "name": ""}]
    directory.attach_names(rows)

    assert [r["user_name"] for r in rows] == ["许松誉James", "快照名", "nobody01"]


def test_attach_names_reads_other_key_names(env, monkeypatch):
    """事件行用的是 actor_id / actor_name（字段名不同，逻辑相同）."""
    path = _cache(env, {"乐金辉": "YueJinHui"})
    _patch_caches(monkeypatch, path)
    directory.reset_for_tests()

    rows = [{"actor_id": "YueJinHui", "actor_name": ""}]
    directory.attach_names(rows, userid_key="actor_id", snapshot_key="actor_name")
    assert rows[0]["user_name"] == "乐金辉"


def test_details_win_over_the_name_mapping(env, monkeypatch):
    """B：details 是**主来源**（权限页同步、只在职、带部门），name_mapping 只兜底."""
    names = _cache(env, {"旧名字": "XuSongYu", "只在映射里的人": "keep01"})
    details = _details(env, {
        "许松誉James": {"userid": "XuSongYu", "department": "总经办", "leader_userid": ""},
    })
    _patch_caches(monkeypatch, names, details)
    directory.reset_for_tests()

    assert directory.cached_users()["XuSongYu"] == "许松誉James"     # 当前名获胜
    assert directory.cached_users()["keep01"] == "只在映射里的人"     # 兜底仍在

    rows = {u["userid"]: u for u in directory.directory()}
    assert rows["XuSongYu"]["name"] == "许松誉James"
    assert rows["XuSongYu"]["department"] == "总经办"                # 部门随名字一起来
    assert rows["keep01"]["department"] == ""


def test_details_alone_is_enough(env, monkeypatch):
    """details 单独存在也要能工作（权限页同步过、但没人发过企微消息的实例）."""
    details = _details(env, {
        "乐金辉": {"userid": "YueJinHui", "department": "总经办", "leader_userid": ""},
    })
    _patch_caches(monkeypatch, env / "absent.json", details)
    directory.reset_for_tests()

    users = directory.directory()
    assert [(u["userid"], u["name"], u["department"]) for u in users] == [
        ("YueJinHui", "乐金辉", "总经办")]


def test_attach_names_uses_the_same_source(env, monkeypatch):
    """显示名与选人器同源：details 里的当前名同样优先于成员表快照."""
    details = _details(env, {
        "尼娅-Niya": {"userid": "TangFangPing", "department": "总经办", "leader_userid": ""},
    })
    _patch_caches(monkeypatch, env / "absent.json", details)
    directory.reset_for_tests()

    rows = [{"userid": "TangFangPing", "name": "旧名"}, {"userid": "ghost01", "name": ""}]
    directory.attach_names(rows)
    assert [r["user_name"] for r in rows] == ["尼娅-Niya", "ghost01"]


def test_a_stale_cache_is_reported(env, monkeypatch):
    """缓存由发消息工具刷新；长期不发消息就会变旧，选人器会列出已离职的人."""
    path = _cache(env, {"老同事": "gone01"})
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    _patch_caches(monkeypatch, path)
    warnings = []
    monkeypatch.setattr(directory.logger, "warning",
                        lambda msg, *args: warnings.append(msg % args))
    directory.reset_for_tests()

    assert directory.directory()[0]["userid"] == "gone01"      # 旧名单照样能用
    assert warnings and "未刷新" in warnings[0] and "30 天" in warnings[0]
