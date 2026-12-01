"""回归测试：知识库权限不再在对话入口整轮拦截。

背景：企微里机器人曾对所有带「知识/产品资料/技术参数」字样的消息直接回
「您没有访问知识库的权限」，用户无法正常对话。入口只应拦截明确的金蝶请求，
知识库访问控制在工具执行前按文件夹校验。
"""

import pytest

from common import permission_checker as pc
from channel.chat_channel import ChatChannel
from agent.tools.memory.memory_search import MemorySearchTool


class _Msg:
    def __init__(self, userid):
        self.from_user_id = userid


class _Ctx:
    def __init__(self, content, userid="U1"):
        self.content = content
        self._msg = _Msg(userid)

    def get(self, key):
        return self._msg if key == "msg" else None


class _Result:
    def __init__(self, path):
        self.path = path
        self.snippet = "x"
        self.score = 1.0
        self.start_line = 1
        self.end_line = 2


@pytest.fixture
def channel():
    # 不走 __init__：这些测试只关心权限判定，与渠道初始化无关
    return ChatChannel.__new__(ChatChannel)


def test_knowledge_question_is_not_rejected_at_entry(channel, monkeypatch):
    monkeypatch.setattr(pc, "is_permissions_enabled", lambda: True)

    def _boom(userid):  # 知识库请求不应触发金蝶检查
        raise AssertionError("knowledge question must not check kingdee permission")

    monkeypatch.setattr(pc, "check_kingdee_permission", _boom)

    for text in ("帮我查一下产品资料和技术参数", "知识库里有没有规格书", "客户发来的 PDF 在哪"):
        assert channel._check_permissions(_Ctx(text)) is None


def test_explicit_kingdee_request_is_still_rejected(channel, monkeypatch):
    monkeypatch.setattr(pc, "is_permissions_enabled", lambda: True)
    monkeypatch.setattr(
        pc, "check_kingdee_permission",
        lambda userid: (False, "", "您没有使用金蝶查询的权限"),
    )

    reply = channel._check_permissions(_Ctx("帮我查一下金蝶销售订单"))

    assert reply is not None
    assert reply.content == "您没有使用金蝶查询的权限"


def test_userid_match_is_case_and_space_insensitive(monkeypatch):
    monkeypatch.setattr(pc, "is_permissions_enabled", lambda: True)
    monkeypatch.setattr(
        pc, "_load_config",
        lambda: {"enabled": True, "folder_permissions": {"产品中心": ["YueJinHui"]}},
    )

    assert pc.check_knowledge_permission(" yuejinhui ")[0] is True
    assert pc.check_knowledge_permission("YUEJINHUI", "产品中心")[0] is True
    assert pc.check_knowledge_permission("Other")[0] is False


def test_legacy_knowledge_permissions_structure_is_read(monkeypatch):
    monkeypatch.setattr(pc, "is_permissions_enabled", lambda: True)
    monkeypatch.setattr(
        pc, "_load_config",
        lambda: {
            "enabled": True,
            "knowledge_permissions": {"folder_permissions": {"技术文档": ["ZhangSan"]}},
        },
    )

    assert pc.check_knowledge_permission("zhangsan", "技术文档")[0] is True
    assert pc.get_user_accessible_folders("ZhangSan") == ["技术文档"]


def test_memory_search_filters_unauthorized_knowledge_folders(monkeypatch):
    monkeypatch.setattr(pc, "is_permissions_enabled", lambda: True)
    monkeypatch.setattr(pc, "get_user_accessible_folders", lambda userid: ["产品中心"])

    tool = MemorySearchTool.__new__(MemorySearchTool)
    tool.user_id = "U1"

    results = [
        _Result("memory/users/U1/note.md"),
        _Result("knowledge/产品中心/ok.md"),
        _Result("knowledge/客户资料/secret.md"),
    ]

    kept = [r.path for r in tool._filter_knowledge_results(results)]

    assert kept == ["memory/users/U1/note.md", "knowledge/产品中心/ok.md"]
