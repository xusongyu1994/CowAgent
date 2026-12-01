"""``/collab`` 的两条企微入口：菜单直带 ``code`` 与 OAuth 跳转链路。

真机踩到的两个缺口都在这里钉住：

1. ``target=collab`` 曾没有落地页 —— OAuth 走完会被丢到 ``/chat#collab``（不存在的视图），
   用户看到的是"点进去还是聊天页"；
2. ``target=collab`` 曾要求**金蝶查询权限** —— 协作面向所有已认证企微用户
   （§5.2 决策 15），且菜单直带 ``code`` 那条入口本来就不校验金蝶，
   两个入口口径必须一致，否则同一个同事走菜单进得来、走 OAuth 被挡。

第 2 条用"把金蝶校验换成会爆炸的桩"来验证：协作链路**碰都不该碰它**。
"""

from __future__ import annotations

import pytest

from channel.web.api import kingdee
from config import conf


class _Redirect(Exception):
    """``web.seeother`` 的替身，便于读取 Location。"""


@pytest.fixture()
def env(monkeypatch):
    """把 web 层换成记录器；不碰金蝶权限（各用例自己决定）."""
    monkeypatch.setitem(conf(), "wecom_public_base", "http://office.landshr.com:9898")
    seen = {"seeother": [], "cookies": [], "sessions": [], "inputs": {}}

    def seeother(url):
        seen["seeother"].append(url)
        raise _Redirect(url)

    def fake_input(**defaults):
        merged = dict(defaults)
        merged.update(seen["inputs"])
        return kingdee.web.storage(**merged)

    monkeypatch.setattr(kingdee.web, "seeother", seeother)
    monkeypatch.setattr(kingdee.web, "setcookie",
                        lambda name, value, **kw: seen["cookies"].append((name, value, kw)))
    monkeypatch.setattr(kingdee.web, "input", fake_input)
    # web.header() 会往 web.ctx.headers 里写；测试里没有真实请求上下文，直接吞掉。
    monkeypatch.setattr(kingdee.web, "header", lambda *_a, **_kw: None)
    monkeypatch.setattr(kingdee, "_create_wecom_session",
                        lambda userid, **kw: seen["sessions"].append((userid, kw)) or "sess-1")
    # 必须用 monkeypatch（raising=False）：直接赋值会泄漏给后续测试文件。
    monkeypatch.setattr(kingdee.web, "ctx",
                        kingdee.web.storage(env={}, environ={}), raising=False)
    return seen


def _no_kingdee_at_all(monkeypatch):
    """金蝶校验一旦被协作链路碰到就当场失败."""
    def explode(*_a, **_kw):
        raise AssertionError("协作入口不应查询金蝶权限")

    monkeypatch.setattr("common.permission_checker.check_kingdee_permission", explode)
    monkeypatch.setattr("common.permission_checker.has_kingdee_form_access", explode)


def _permissive_kingdee(monkeypatch):
    monkeypatch.setattr("common.permission_checker.check_kingdee_permission",
                        lambda userid: (True, "all", ""))
    monkeypatch.setattr("common.permission_checker.has_kingdee_form_access",
                        lambda userid: ["form1"])


# --- 入口一：已登录用户点菜单 ------------------------------------------------


def test_start_lands_on_the_collab_page(env, monkeypatch):
    """已登录但没有金蝶权限的人点菜单：直接去 /collab，而不是 /chat#collab."""
    env["inputs"] = {"target": "collab"}
    _no_kingdee_at_all(monkeypatch)
    monkeypatch.setattr(kingdee, "_check_wecom_auth", lambda: ("XuSongYu", True, False))

    with pytest.raises(_Redirect) as exc:
        kingdee.WecomOAuthStartHandler().GET()

    # 相对路径（真机上由 web.seeother 按 ctx.home = 请求 Host 补全）：
    # 客户端从哪个源来的就回哪个源，绝不跳到另一个端口 —— 那一跳它不跟随。
    assert str(exc.value) == "/collab"


def test_start_keeps_chat_targets_for_other_views(env, monkeypatch):
    env["inputs"] = {"target": "kanban-conversion"}
    monkeypatch.setattr(kingdee, "_check_wecom_auth", lambda: ("XuSongYu", True, True))

    with pytest.raises(_Redirect) as exc:
        kingdee.WecomOAuthStartHandler().GET()

    assert str(exc.value) == "/chat#kanban-conversion"


def test_start_still_blocks_a_chat_view_without_kingdee(env, monkeypatch):
    """回归：看板类 target 的金蝶门槛不能因为协作改动而放松."""
    env["inputs"] = {"target": "kanban-conversion"}
    monkeypatch.setattr(kingdee, "_check_wecom_auth", lambda: ("XuSongYu", True, False))
    monkeypatch.setattr(kingdee, "_wecom_error_page", lambda title, msg: f"{title}:{msg}")

    body = kingdee.WecomOAuthStartHandler().GET()

    assert body.startswith("权限不足")


# --- 入口二：OAuth 跳转链路 --------------------------------------------------


def test_callback_redirects_to_collab_without_the_kingdee_gate(env, monkeypatch):
    env["inputs"] = {"code": "CODE", "state": "STATE"}
    _no_kingdee_at_all(monkeypatch)
    monkeypatch.setattr(kingdee, "_validate_wecom_state_data",
                        lambda state: {"target": "collab", "next": ""})
    monkeypatch.setattr(kingdee, "_wecom_get_userid_by_code", lambda code: ("XuSongYu", ""))

    html = kingdee.WecomOAuthCallbackHandler().GET()

    assert "window.location.replace" in html and "/collab" in html
    assert env["sessions"] == [("XuSongYu", {})]         # 不带 kingdee_allowed=True
    assert env["cookies"] and env["cookies"][0][0] == kingdee._WECOM_AUTH_COOKIE


def test_callback_still_requires_kingdee_for_analysis(env, monkeypatch):
    """回归：/analysis 的金蝶门槛不能被这次改动放松."""
    env["inputs"] = {"code": "CODE", "state": "STATE"}
    monkeypatch.setattr(kingdee, "_validate_wecom_state_data",
                        lambda state: {"target": "analysis", "next": ""})
    monkeypatch.setattr(kingdee, "_wecom_get_userid_by_code", lambda code: ("XuSongYu", ""))
    monkeypatch.setattr("common.permission_checker.check_kingdee_permission",
                        lambda userid: (False, "", "no"))
    monkeypatch.setattr(kingdee, "_wecom_error_page", lambda title, msg: f"{title}:{msg}")

    body = kingdee.WecomOAuthCallbackHandler().GET()

    assert body.startswith("权限不足")
    assert env["cookies"] == []                          # 没建会话


def test_callback_analysis_lands_on_the_analysis_page(env, monkeypatch):
    env["inputs"] = {"code": "CODE", "state": "STATE"}
    monkeypatch.setattr(kingdee, "_validate_wecom_state_data",
                        lambda state: {"target": "analysis", "next": ""})
    monkeypatch.setattr(kingdee, "_wecom_get_userid_by_code", lambda code: ("XuSongYu", ""))
    _permissive_kingdee(monkeypatch)

    html = kingdee.WecomOAuthCallbackHandler().GET()

    assert "/analysis" in html
    assert env["sessions"] == [("XuSongYu", {"kingdee_allowed": True})]


def test_chat_views_keep_their_anchor(env, monkeypatch):
    """其余 target 仍走 chat.html 的视图锚点."""
    env["inputs"] = {"code": "CODE", "state": "STATE"}
    monkeypatch.setattr(kingdee, "_validate_wecom_state_data",
                        lambda state: {"target": "kanban-conversion", "next": ""})
    monkeypatch.setattr(kingdee, "_wecom_get_userid_by_code", lambda code: ("XuSongYu", ""))
    _permissive_kingdee(monkeypatch)

    html = kingdee.WecomOAuthCallbackHandler().GET()

    assert "/chat#kanban-conversion" in html


# --- 配置与跳转参数 ----------------------------------------------------------


def test_standalone_targets_are_the_independent_pages():
    assert kingdee._STANDALONE_TARGETS == {
        "analysis": "/analysis", "collab": "/collab", "ecn": "/ecn",
    }


def test_only_independent_non_kingdee_pages_are_free():
    """落地路径与权限门槛是两件事：把 analysis 加进这里会放松金蝶权限。"""
    assert kingdee._KINGDEE_FREE_TARGETS == {"collab", "ecn"}
    assert "analysis" not in kingdee._KINGDEE_FREE_TARGETS


def test_unauthenticated_start_still_sends_the_user_to_tencent(env, monkeypatch):
    """未登录：仍是 302 到企微 OAuth，redirect_uri 用 wecom_public_base."""
    env["inputs"] = {"target": "collab"}
    monkeypatch.setattr(kingdee, "_check_wecom_auth", lambda: ("", False, False))
    monkeypatch.setattr(kingdee, "_get_wecom_corp_config",
                        lambda: {"corp_id": "ww123",
                                 "public_base": "http://office.landshr.com:9898"})

    with pytest.raises(_Redirect) as exc:
        kingdee.WecomOAuthStartHandler().GET()

    url = str(exc.value)
    assert url.startswith("https://open.weixin.qq.com/connect/oauth2/authorize")
    assert "appid=ww123" in url
    assert "office.landshr.com%3A9898" in url            # redirect_uri 已编码
    assert "&scope=snsapi_base" in url and "&state=" in url
