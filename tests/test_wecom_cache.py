"""企微通讯录缓存的**写入口**（A / C）。

背景：两份文件以前各写各的 —— 权限页只写 ``wecom_user_details.json``（而协作选人器读的是
``wecom_name_mapping.json``，于是"权限页刚同步完、选人器还是旧名单、仍能选到离职的人"），
发送工具那份又没有同名告警（``{姓名: userid}`` 无法无损表达同名，静默丢一个人最难查）。

这里钉住：写入口只有一个、同名必须喊出来、防覆盖保护是"相对现有缓存"判定的。
"""

from __future__ import annotations

import json

from agent.collab import wecom_cache
from channel.web.api import permissions as perms


def test_save_name_mapping_writes_name_to_userid(tmp_path):
    path = tmp_path / "wecom_name_mapping.json"
    assert wecom_cache.save_name_mapping(
        {"u1": {"name": "张三"}, "u2": {"name": "李四"}}, path=path)

    assert json.loads(path.read_text(encoding="utf-8")) == {"张三": "u1", "李四": "u2"}


def test_save_details_keeps_department_and_leader(tmp_path):
    path = tmp_path / "wecom_user_details.json"
    assert wecom_cache.save_details(
        {"u1": {"name": "张三", "department": "营销中心/销售部", "leader_userid": "u9"}},
        path=path)

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "张三": {"userid": "u1", "department": "营销中心/销售部", "leader_userid": "u9"}}


def test_duplicate_names_are_reported_and_resolved_the_same_way(tmp_path, monkeypatch):
    """同名（C）：必须**喊出来**，且两份文件的选择一致（都取 userid 最小者）."""
    warnings = []
    monkeypatch.setattr(wecom_cache.logger, "warning",
                        lambda msg, *args: warnings.append(msg % args))
    users = {"u2": {"name": "张三"}, "u1": {"name": "张三"}, "u3": {"name": "李四"}}

    names = tmp_path / "wecom_name_mapping.json"
    details = tmp_path / "wecom_user_details.json"
    wecom_cache.save_name_mapping(users, path=names)
    wecom_cache.save_details(users, path=details)

    assert any("同名" in w and "张三" in w for w in warnings)
    assert json.loads(names.read_text(encoding="utf-8")) == {"张三": "u1", "李四": "u3"}
    assert list(json.loads(details.read_text(encoding="utf-8"))) == ["张三", "李四"]
    assert wecom_cache.duplicate_names(users) == {"张三": ["u1", "u2"]}


def test_a_small_roster_is_written_but_never_overwrites_a_bigger_cache(tmp_path, monkeypatch):
    """防覆盖保护是**相对现有缓存**判定的.

    旧实现写死"少于 5 条就不写" → 只有 3 个人的公司永远建不出缓存；
    同时"这次拉取明显不完整"又必须挡住，否则全量名单被一次半截结果覆盖。
    """
    monkeypatch.setattr(wecom_cache.logger, "warning", lambda *a, **k: None)
    path = tmp_path / "wecom_name_mapping.json"

    assert wecom_cache.save_name_mapping({"u1": {"name": "甲"}}, path=path)   # 无旧缓存 → 照写
    assert json.loads(path.read_text(encoding="utf-8")) == {"甲": "u1"}

    big = {("u%d" % i): {"name": "人%d" % i} for i in range(9)}
    assert wecom_cache.save_name_mapping(big, path=path)
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 9

    assert wecom_cache.save_name_mapping({"u1": {"name": "甲"}}, path=path) is False
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 9      # 旧缓存保住了


def test_load_sources_prefers_details(tmp_path):
    details = tmp_path / "wecom_user_details.json"
    names = tmp_path / "wecom_name_mapping.json"
    details.write_text(json.dumps({"新名": {"userid": "u1", "department": "总经办"}},
                                  ensure_ascii=False), encoding="utf-8")
    names.write_text(json.dumps({"旧名": "u1", "另一个人": "u2"}, ensure_ascii=False),
                     encoding="utf-8")

    users, used = wecom_cache.load_sources(name_candidates=[names], details_candidates=[details])

    assert users["u1"]["name"] == "新名" and users["u1"]["department"] == "总经办"
    assert users["u2"]["name"] == "另一个人"           # 兜底补齐
    assert str(details) in used and str(names) in used


def test_a_missing_candidate_is_not_reported_as_an_error(tmp_path, monkeypatch):
    """候选位置不存在是正常情况，不该刷"读取失败"（否则真问题会被噪音埋掉）."""
    warnings = []
    monkeypatch.setattr(wecom_cache.logger, "warning",
                        lambda msg, *args: warnings.append(msg % args))

    users, used = wecom_cache.load_sources(name_candidates=[tmp_path / "nope1.json"],
                                          details_candidates=[tmp_path / "nope2.json"])

    assert users == {} and used == []
    assert not warnings


# --- A：权限页「同步用户」必须同刻写两份 ---------------------------------------

def test_permissions_sync_writes_both_caches(tmp_path, monkeypatch):
    """A：同步完，协作选人器读的那份（name_mapping）必须也是新的."""
    monkeypatch.setattr(perms, "_require_admin", lambda: None)
    monkeypatch.setattr(perms.web, "header", lambda *a, **k: None)

    details_path = tmp_path / "wecom_user_details.json"
    config_path = tmp_path / "permission_config.json"
    monkeypatch.setattr(perms.PermissionsSyncUsersHandler, "_get_users_path",
                        lambda self: str(details_path))
    monkeypatch.setattr(perms.PermissionsSyncUsersHandler, "_get_config_path",
                        lambda self: str(config_path))
    monkeypatch.setattr(perms.PermissionsSyncUsersHandler, "_fetch_all_users_from_api",
                        lambda self: {
                            "u1": {"name": "张三", "userid": "u1",
                                   "department": "总经办", "leader_userid": ""},
                            "u2": {"name": "张三", "userid": "u2",
                                   "department": "营销中心", "leader_userid": ""},
                        })

    payload = json.loads(perms.PermissionsSyncUsersHandler().POST())

    assert payload["status"] == "success" and payload["data"]["count"] == 2
    # C：同名回传给管理页，不静默
    assert payload["data"]["duplicate_names"] == ["张三"]
    assert "姓名重复" in payload["message"]

    # A：两份都写了，且在同一目录（选人器只需要 name_mapping 就能拿到当前名单）
    assert json.loads(details_path.read_text(encoding="utf-8"))["张三"]["department"] == "总经办"
    mapping_path = tmp_path / "wecom_name_mapping.json"
    assert json.loads(mapping_path.read_text(encoding="utf-8")) == {"张三": "u1"}
