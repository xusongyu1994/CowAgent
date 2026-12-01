"""回归测试：金蝶业务员过滤注入必须幂等。

模型重试查询时会把上一轮注入过的 filter_string 原样带回；旧实现直接追加，
于是出现了 24 个重复的 `FSalerId.FName IN ('李泊')`。
"""

import pytest

from common import permission_checker as pc


@pytest.fixture
def li_bo(monkeypatch):
    config = {
        "enabled": True,
        "users": {"LiBo": {"name": "李泊-David"}},
        "kingdee_permissions": {
            "user_permissions": {
                "LiBo": {"enabled": True, "scope": "self", "role": "sales"},
            }
        },
    }
    monkeypatch.setattr(pc, "_load_config", lambda: config)
    return config


def test_repeated_injection_keeps_single_condition(li_bo):
    fs = "FDate >= '2026-05-01'"
    for _ in range(25):
        fs = pc.build_kingdee_form_filter("LiBo", "SAL_QUOTATION", fs)

    assert fs.count("FSalerId.FName IN ('李泊')") == 1
    assert "FDate >= '2026-05-01'" in fs
    # 再跑一次结果不变（真正幂等）
    assert pc.build_kingdee_form_filter("LiBo", "SAL_QUOTATION", fs) == fs


def test_empty_filter_gets_condition_once(li_bo):
    fs = pc.build_kingdee_form_filter("LiBo", "SAL_QUOTATION", "")
    assert fs == "FSalerId.FName IN ('李泊')"


def test_outdated_scope_condition_is_replaced(li_bo):
    stale = "FSalerId.FName IN ('李泊','张三') AND FDate >= '2026-05-01'"
    fs = pc.build_kingdee_form_filter("LiBo", "SAL_QUOTATION", stale)

    assert "'张三'" not in fs
    assert fs.count("FSalerId.FName IN ('李泊')") == 1
    assert "FDate >= '2026-05-01'" in fs


def test_condition_at_edges_cleans_up_and_operators(li_bo):
    leading = "FSalerId.FName IN ('李泊') AND FDate >= '2026-05-01'"
    trailing = "FDate >= '2026-05-01' AND FSalerId.FName IN ('李泊')"

    for fs in (leading, trailing):
        out = pc.build_kingdee_form_filter("LiBo", "SAL_QUOTATION", fs)
        assert "AND AND" not in out.upper()
        assert not out.upper().startswith("AND")
        assert not out.upper().endswith("AND")
        assert out.count("FSalerId.FName IN ('李泊')") == 1


def test_non_sale_form_is_untouched(li_bo):
    fs = "FName like '%a%'"
    assert pc.build_kingdee_form_filter("LiBo", "BD_Customer", fs) == fs


def test_scope_all_is_untouched(li_bo, monkeypatch):
    li_bo["kingdee_permissions"]["user_permissions"]["LiBo"]["scope"] = "all"
    fs = "FDate >= '2026-05-01'"
    assert pc.build_kingdee_form_filter("LiBo", "SAL_QUOTATION", fs) == fs
