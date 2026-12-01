# encoding:utf-8
"""Contract tests for the ECN HTTP layer (B7 pattern: call handlers directly).

Everything asserted here is what the page depends on: JSON shape, status codes,
the CACHE_BUST stamp, and the 404-vs-403 distinction.
"""

from __future__ import annotations

import io
import json

import pytest
import web
import web.webapi as webapi

from agent.ecn_approval import bootstrap, directory as ecn_directory, store
from channel.web.api import ecn as api
from config import conf

USER = "sunyf"
OTHER = "wangjg"


class _FakeUpload:
    """Just enough of web.py's FieldStorage to drive the multipart path."""

    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self.file = io.BytesIO(data)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(ecn_directory, "cached_details", lambda force=False: {})
    monkeypatch.setitem(conf(), "ecn_enabled", True)
    monkeypatch.setitem(conf(), "ecn_notify", False)
    monkeypatch.setitem(conf(), "wecom_public_base", "https://office.example.com")
    store.close_all()
    bootstrap.reset_for_tests()
    bootstrap.ensure(force=True)

    state = {"query": {}, "body": {}, "headers": {}, "user": USER, "authed": True}
    stub_ctx = web.storage(env={"HTTP_USER_AGENT": "Mozilla/5.0"}, headers=[],
                           status="200 OK", output="", path="/ecn")
    monkeypatch.setattr(web, "ctx", stub_ctx)
    monkeypatch.setattr(webapi, "ctx", stub_ctx)
    monkeypatch.setattr(web, "header", lambda k, v: state["headers"].__setitem__(k, v))
    monkeypatch.setattr(web, "input", lambda **kw: web.storage({**kw, **state["query"]}))
    monkeypatch.setattr(web, "data", lambda: json.dumps(state["body"]).encode("utf-8"))
    monkeypatch.setattr(web, "setcookie", lambda *a, **k: None)
    monkeypatch.setattr(api, "_require_auth", lambda: None)
    monkeypatch.setattr(api, "_check_auth", lambda: state["authed"])
    import channel.web.api.kingdee as kingdee

    monkeypatch.setattr(kingdee, "_get_current_kingdee_userid", lambda: state["user"])

    yield state
    store.close_all()
    bootstrap.reset_for_tests()


def ok(raw: str) -> dict:
    payload = json.loads(raw)
    assert payload["status"] == "success", payload
    return payload


def error_code(excinfo) -> int:
    err = excinfo.value
    return int(getattr(err, "code", None) or str(err).split()[0])


FORM = {
    "source": "eco", "ecn_no": "ECO-API-1", "part_no": "P-1",
    "change_kind": ["design"], "expect_date": "2026-12-01",
    "before": "旧", "after": "新", "reason": "接口测试", "impact": ["mold"],
}


def create(env) -> str:
    env["body"] = {"form": FORM, "contact": USER}
    return ok(api.EcnInstancesHandler().POST())["no"]


# --- handlers -----------------------------------------------------------------


def test_me_reports_template_counts(env):
    payload = ok(api.EcnMeHandler().GET())
    assert payload["user"]["userid"] == USER
    assert payload["template"]["nodes"] == 36
    assert payload["template"]["fields"] == 28
    assert payload["module"]["disabled"] is False


def test_create_then_detail(env):
    no = create(env)
    env["query"] = {"no": no}
    detail = ok(api.EcnInstanceHandler().GET())
    assert detail["instance"]["no"] == no
    assert detail["instance"]["current_node"] == "s_eco"
    assert len(detail["nodes"]) == 36
    assert detail["me"]["can_act"] is True


def test_agree_advances_via_api(env):
    no = create(env)
    env["body"] = {"no": no, "action": "agree", "opinion": "同意"}
    assert ok(api.EcnActionHandler().POST())["advanced"] is True
    env["query"] = {"no": no}
    assert ok(api.EcnInstanceHandler().GET())["instance"]["current_node"] == "n_group"


def test_missing_field_maps_to_400(env):
    env["body"] = {"form": {**FORM, "part_no": ""}, "contact": USER}
    with pytest.raises(web.HTTPError) as exc:
        api.EcnInstancesHandler().POST()
    assert error_code(exc) == 400
    body = json.loads(exc.value.data)
    assert body["field"] == "part_no"


def test_outsider_gets_404(env):
    no = create(env)
    env["user"] = "guest01"
    env["query"] = {"no": no}
    with pytest.raises(web.HTTPError) as exc:
        api.EcnInstanceHandler().GET()
    assert error_code(exc) == 404


def test_list_tabs_and_counts(env):
    create(env)
    payload = ok(api.EcnInstancesHandler().GET())
    assert payload["counts"]["todo"] == 1
    assert payload["rows"][0]["todo"] is True


def test_attachment_upload_list_download_delete_restore(env, monkeypatch):
    no = create(env)
    fake = _FakeUpload("对比资料.pdf", b"%PDF-1.4 api")
    monkeypatch.setattr(api, "_multipart_lists", lambda parts: {
        "no": [no], "node": [""], "field": ["attach_before"], "file": [fake]})

    uploaded = ok(api.EcnFilesHandler().POST())["file"]
    fid = uploaded["id"]
    assert uploaded["field_key"] == "attach_before"
    assert "path" not in uploaded                      # never leak the disk layout

    env["query"] = {"no": no, "trash": "0"}
    listing = ok(api.EcnFilesHandler().GET())
    assert [f["id"] for f in listing["files"]] == [fid]
    assert listing["limit"] > 0

    env["query"] = {"id": fid, "mode": "download"}
    assert api.EcnFileHandler().GET() == b"%PDF-1.4 api"
    assert env["headers"]["Content-Disposition"].startswith("attachment;")
    assert env["headers"]["Content-Type"] == "application/pdf"

    env["query"] = {"id": fid}
    assert ok(api.EcnFileHandler().DELETE())["file"]["trashed_at"]

    env["query"] = {"no": no, "trash": "1"}
    assert [f["id"] for f in ok(api.EcnFilesHandler().GET())["files"]] == [fid]

    env["body"] = {"id": fid}
    assert ok(api.EcnFileRestoreHandler().POST())["file"]["trashed_at"] == ""

    env["user"] = "guest01"                            # 非参与人 → 404（防探测）
    env["query"] = {"id": fid, "mode": "download"}
    with pytest.raises(web.HTTPError) as exc:
        api.EcnFileHandler().GET()
    assert error_code(exc) == 404


def test_drafts_comments_export_and_templates(env):
    env["body"] = {"form": {"part_no": "P-DRAFT"}, "template_id": "ecn"}
    draft = ok(api.EcnDraftsHandler().POST())
    env["query"] = {}
    assert ok(api.EcnDraftsHandler().GET())["drafts"][0]["form"]["part_no"] == "P-DRAFT"
    env["query"] = {"id": draft["id"]}
    assert ok(api.EcnDraftsHandler().DELETE())["deleted"] == draft["id"]

    no = create(env)
    env["body"] = {"no": no, "body": "请 @王建国 看一下", "mentions": ["wangjg"]}
    ok(api.EcnCommentsHandler().POST())
    env["query"] = {"no": no}
    comments = ok(api.EcnCommentsHandler().GET())["comments"]
    assert comments[0]["body"].startswith("请")
    assert "wangjg" in comments[0]["mentions"]

    env["query"] = {"no": no, "format": "md"}
    body = api.EcnExportHandler().GET()
    assert no.encode() in body and env["headers"]["Content-Type"].startswith("text/markdown")

    env["query"] = {}
    meta = ok(api.EcnTemplatesHandler().GET())
    assert meta["nodes"] == 36 and meta["fields"] == 28

    env["query"] = {"part_no": "P-API", "exclude": ""}
    assert "matches" in ok(api.EcnCheckDupHandler().GET())


def test_cc_batch_and_changes(env):
    env["body"] = {"form": FORM, "contact": USER, "cc": ["zhoumin"]}
    no = ok(api.EcnInstancesHandler().POST())["no"]
    env["user"] = "zhoumin"
    env["body"] = {"ids": [no]}
    assert ok(api.EcnCcReadBatchHandler().POST())["updated"] == 1
    env["query"] = {"no": no}
    assert ok(api.EcnChangesHandler().GET())["total"] == 0


def test_notices_roundtrip(env):
    create(env)
    feed = ok(api.EcnNoticesHandler().GET())
    assert feed["unread"] >= 1
    marked = ok(api.EcnNoticesHandler().POST())
    assert marked["marked"] >= 1


def test_page_renders_with_stamps(env):
    html = api.EcnPageHandler().GET()
    assert "{{CACHE_BUST}}" not in html
    assert "COW_WECOM_SSO" in html
    assert "/assets/js/pages/ecn.js?v=" in html
    assert api._notice_page("标题", "内容").startswith("<!doctype html>")


def test_page_disabled(env, monkeypatch):
    monkeypatch.setitem(conf(), "ecn_enabled", False)
    html = api.EcnPageHandler().GET()
    assert "未启用" in html
