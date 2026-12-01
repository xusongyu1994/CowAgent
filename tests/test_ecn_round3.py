# encoding:utf-8
"""ECN round 3: 同单秒传、PDF 模板库管理、企微 textcard、E14 旧页只读。

Whitespace matters here in one place only: the card splitter relies on
``push_many``'s line structure, so the assertions read the same string the
transport would receive.
"""

from __future__ import annotations

import pytest

from agent.ecn_approval import bootstrap, directory as ecn_directory, engine, store
from agent.ecn_approval import notify
from agent.ecn_approval.errors import Forbidden, Invalid
from config import conf

USER = "sunyf"
ADMIN = "admin_z"

FORM = {
    "source": "eco", "ecn_no": "ECO-R3-1", "part_no": "P-R3",
    "change_kind": ["design"], "expect_date": "2026-12-01",
    "before": "旧", "after": "新", "reason": "第三轮", "impact": ["mold"],
}


@pytest.fixture(autouse=True)
def clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ecn_directory, "cached_details", lambda force=False: {})
    monkeypatch.setitem(conf(), "ecn_notify", False)
    monkeypatch.setitem(conf(), "ecn_admin_userids", [ADMIN])
    store.close_all()
    bootstrap.reset_for_tests()
    bootstrap.ensure(force=True)
    yield
    store.close_all()
    bootstrap.reset_for_tests()


def make(**over):
    form = dict(FORM)
    form.update(over.pop("form", {}))
    return engine.create_instance(over.pop("starter", USER), form,
                                  contact=over.pop("contact", USER), **over)


def upload(no, name="资料.pdf", data=b"%PDF-1.4 payload", userid=USER, **kw):
    return engine.upload_file(userid, no, name, [data], **kw)


# --- 秒传 ---------------------------------------------------------------------


def test_same_content_second_upload_is_instant_and_reuses_the_row():
    no = make()["no"]
    first = upload(no, "规格书.pdf", b"%PDF-1.4 same bytes")
    assert first["instant"] is False

    second = upload(no, "规格书-副本.pdf", b"%PDF-1.4 same bytes",
                    sha256=first["sha256"], declared_size=first["size"])
    assert second["instant"] is True
    assert second["id"] == first["id"]             # 复用行，不产生共享字节
    assert len(engine.files(USER, no)["files"]) == 1

    actions = [e["action"] for e in engine.detail(USER, no)["events"]]
    assert "file.instant" in actions


def test_instant_hit_is_dropped_when_the_declared_size_disagrees():
    no = make()["no"]
    first = upload(no, "a.pdf", b"%PDF-1.4 aaa")
    # 哈希对、容量不对：当作没命中，照常落盘（不把别人的文件当成自己的）
    other = upload(no, "b.pdf", b"%PDF-1.4 bbb",
                   sha256=first["sha256"], declared_size=first["size"] + 3)
    assert other["instant"] is False and other["id"] != first["id"]
    assert len(engine.files(USER, no)["files"]) == 2


def test_hash_lookup_reports_hit_and_miss():
    no = make()["no"]
    row = upload(no, "a.pdf", b"%PDF-1.4 abc")

    hit = engine.file_by_hash(USER, no, row["sha256"])
    assert hit["hit"] is True and hit["file"]["id"] == row["id"]

    miss = engine.file_by_hash(USER, no, "0" * 64)
    assert miss["hit"] is False and miss["file"] is None


def test_hash_lookup_is_scoped_to_one_instance():
    a = make()["no"]
    b = make(form={"ecn_no": "ECO-R3-2"})["no"]
    row = upload(a, "c.pdf", b"%PDF-1.4 shared")

    # 跨单不命中：否则回收站清理会删掉另一单仍在引用的字节
    assert engine.file_by_hash(USER, b, row["sha256"])["hit"] is False


# --- PDF 模板库 ---------------------------------------------------------------


def test_pdf_template_rejects_a_file_without_a_pdf_header():
    with pytest.raises(Invalid):
        engine.upload_pdf_template(ADMIN, "假模板", "fake.pdf", [b"not a pdf"])

    assert engine.pdf_templates(ADMIN)["templates"] == []
    # 校验失败要连行一起清掉，不能留下指向空文件的模板
    assert store.list_pdf_templates(store.connection()) == []


def test_pdf_template_upload_default_disable_and_enable():
    made = engine.upload_pdf_template(ADMIN, "客户版", "client.pdf",
                                      [b"%PDF-1.4 client"], {"ecn_no": "ecn_no"})
    tid = made["id"]

    listed = engine.pdf_templates(ADMIN)["templates"]
    assert [t["name"] for t in listed] == ["客户版"]
    assert listed[0]["enabled"] is True

    engine.update_pdf_template(ADMIN, tid, "default")
    assert engine.pdf_templates(ADMIN)["templates"][0]["is_default"] is True

    engine.update_pdf_template(ADMIN, tid, "disable")
    off = engine.pdf_templates(ADMIN)["templates"][0]
    assert off["enabled"] is False and off["is_default"] is False

    engine.update_pdf_template(ADMIN, tid, "enable")
    assert engine.pdf_templates(ADMIN)["templates"][0]["enabled"] is True


def test_pdf_templates_hide_disabled_ones_from_non_admins():
    made = engine.upload_pdf_template(ADMIN, "审计版", "audit.pdf", [b"%PDF-1.4 audit"])
    engine.update_pdf_template(ADMIN, made["id"], "disable")

    assert engine.pdf_templates(USER)["templates"] == []
    assert engine.pdf_templates(USER)["admin"] is False
    assert len(engine.pdf_templates(ADMIN)["templates"]) == 1


def test_non_admin_cannot_manage_pdf_templates():
    with pytest.raises(Forbidden):
        engine.upload_pdf_template(USER, "x", "x.pdf", [b"%PDF-1.4 x"])
    with pytest.raises(Forbidden):
        engine.update_pdf_template(USER, "nope", "disable")


# --- 通知 textcard ------------------------------------------------------------


def test_push_text_splits_into_title_body_and_absolute_url():
    title, body, url = notify.split_text(
        "【ECN 审批】你有一张待办\n装配节点（ECO-1）\nhttps://cow.example.com/ecn?no=ECO-1")
    assert title == "你有一张待办"
    assert body == "装配节点（ECO-1）"
    assert url == "https://cow.example.com/ecn?no=ECO-1"


def test_push_text_keeps_a_relative_link_out_of_the_card():
    _, _, url = notify.split_text("【ECN 审批】标题\n正文\n/ecn?no=ECO-1")
    assert url == ""                                   # 相对地址不能进 textcard


def test_card_body_escapes_and_highlights_the_last_line():
    html = notify.card_body("第一行 <b>\n请尽快处理")
    assert "&lt;b&gt;" in html
    assert '<div class="highlight">请尽快处理</div>' in html


# --- E14 旧协作流程只读 -------------------------------------------------------


def test_collab_handler_blocks_writes_when_archived(monkeypatch):
    from channel.web.api import collab as collab_api
    from agent.collab.errors import CollabError

    monkeypatch.setitem(conf(), "collab_readonly", True)
    with pytest.raises(CollabError) as caught:
        collab_api._Handler().block_if_readonly()
    assert caught.value.code == 403
    assert "/ecn" in str(caught.value)

    monkeypatch.setitem(conf(), "collab_readonly", False)
    collab_api._Handler().block_if_readonly()          # 迁移期允许写，不抛


def test_marking_read_still_works_on_the_archived_page(monkeypatch):
    from channel.web.api import collab as collab_api

    monkeypatch.setitem(conf(), "collab_readonly", True)
    collab_api.CollabReadHandler().block_if_readonly()  # 不抛：只推进阅读进度
