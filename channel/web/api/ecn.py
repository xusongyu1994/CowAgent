"""HTTP surface of the ECN approval module (``/ecn`` + ``/api/ecn/*``).

Same conventions as the console's other standalone page APIs:

- the page is standalone (``ecn.html`` + ``{{CACHE_BUST}}``), no console shell;
- every API handler starts with ``_require_auth()`` and answers JSON;
- ``EcnError.code`` becomes the HTTP status, so 404 ("not yours") and 403
  ("read-only") stay distinguishable without parsing messages.
"""

from __future__ import annotations

import json
import os
import time
from urllib.parse import quote

import web

from common.log import logger
from agent.ecn_approval import bootstrap as ecn_bootstrap
from agent.ecn_approval import engine as ecn
from agent.ecn_approval import files as ecn_files
from agent.ecn_approval import templates as ecn_templates
from agent.ecn_approval.errors import EcnError
from channel.web.core._common import (
    _check_auth, _first_value, _multipart_lists, _require_auth,
)

_JSON = "application/json; charset=utf-8"
MAX_UPLOAD_PARTS = 8


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
_UPLOAD_CHUNK = 256 * 1024
_REASONS = {
    400: "Bad Request", 403: "Forbidden", 404: "Not Found",
    409: "Conflict", 413: "Payload Too Large", 415: "Unsupported Media Type",
    503: "Service Unavailable", 507: "Insufficient Storage",
}


def _json(payload) -> str:
    web.header("Content-Type", _JSON)
    return json.dumps(payload, ensure_ascii=False)


def _fail(exc: Exception) -> str:
    code = int(getattr(exc, "code", 400) or 400)
    body = {"status": "error", "code": code, "message": str(exc)}
    field = getattr(exc, "field", "")
    if field:
        body["field"] = field
    raise web.HTTPError(f"{code} {_REASONS.get(code, 'Error')}",
                        {"Content-Type": _JSON}, json.dumps(body, ensure_ascii=False))


class _Handler:
    def ok(self, **payload) -> str:
        return _json({"status": "success", **payload})

    def user(self) -> str:
        _require_auth()
        from channel.web.api.kingdee import _get_current_kingdee_userid

        userid = _get_current_kingdee_userid() or ""
        if not userid:
            raise web.HTTPError(
                "401 Unauthorized", {"Content-Type": _JSON},
                json.dumps({"status": "error", "code": 401, "message": "未登录"},
                           ensure_ascii=False),
            )
        return userid

    def run(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except web.HTTPError:
            raise
        except EcnError as exc:
            return _fail(exc)
        except ValueError as exc:
            return _fail(EcnError(str(exc), 400))

    def body(self) -> dict:
        raw = web.data()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return _fail(EcnError("请求体不是合法 JSON", 400))
        return data if isinstance(data, dict) else {}


def _notice_page(title: str, message: str) -> str:
    web.header("Content-Type", "text/html; charset=utf-8")
    return (f"<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{title}</title>"
            f"<body style=\"font:14px/1.7 system-ui;padding:24px;color:#334155\">"
            f"<h2 style=\"margin:0 0 8px\">{title}</h2><p>{message}</p></body></html>")


class EcnPageHandler:
    """``/ecn`` — 独立页，三分支认证。"""

    def GET(self):
        params = web.input(code="", target="", no="", view="")
        from config import conf

        if not conf().get("ecn_enabled", True):
            return _notice_page("工程变更审批未启用",
                                "管理员可在 config.json 里把 ecn_enabled 设为 true。")

        wecom_configured = bool(conf().get("wecom_public_base", ""))
        if params.code and not _check_auth():
            try:
                from channel.web.api.kingdee import (
                    _WECOM_AUTH_COOKIE, _WECOM_SESSION_EXPIRE, _create_wecom_session,
                    _js_redirect_page, _wecom_get_userid_by_code,
                )

                userid, errmsg = _wecom_get_userid_by_code(params.code)
                if userid:
                    session_id = _create_wecom_session(userid)
                    web.setcookie(_WECOM_AUTH_COOKIE, session_id,
                                  expires=_WECOM_SESSION_EXPIRE, path="/",
                                  httponly=True, samesite="Lax",
                                  secure=bool(web.ctx.env.get("HTTPS")))
                    return _js_redirect_page("/ecn")
                logger.warning("ecn: code swap failed: %s", errmsg)
            except Exception as exc:                 # pragma: no cover - optional SSO
                logger.warning("ecn: code swap error %s", exc)

        ua = (getattr(web.ctx, "env", None) or {}).get("HTTP_USER_AGENT", "") or ""
        is_wecom_browser = ("wxwork" in ua) or ("MicroMessenger" in ua)
        return self._render(wecom_configured, is_wecom_browser)

    def _render(self, wecom_configured: bool, is_wecom_browser: bool = False) -> str:
        from config import conf

        page = os.path.join(os.path.dirname(os.path.dirname(__file__)), "ecn.html")
        try:
            with open(page, "r", encoding="utf-8") as handle:
                html = handle.read()
        except OSError:                              # pragma: no cover - missing asset
            logger.exception("ecn: cannot read %s", page)
            return _notice_page("页面文件缺失", "channel/web/ecn.html 不存在。")
        html = html.replace("{{CACHE_BUST}}", str(int(time.time())))
        html = html.replace("/*{{WECOM_CONFIGURED}}*/ false",
                            "true" if wecom_configured else "false")
        html = html.replace("/*{{WECOM_BROWSER}}*/ false",
                            "true" if is_wecom_browser else "false")
        base = str(conf().get("wecom_public_base") or "").rstrip("/")
        html = html.replace("{{WECOM_SSO}}",
                            f"{base}/auth/wecom/start?target=ecn" if base else "")
        web.header("Content-Type", "text/html; charset=utf-8")
        return html


class EcnMeHandler(_Handler):
    def GET(self):
        userid = self.user()
        state = ecn_bootstrap.status()
        summary = {}
        error = ""
        try:
            summary = ecn_templates.summary()
        except Exception as exc:
            error = str(exc)
        return self.ok(user={"userid": userid, "name": ecn.user_name(userid),
                             "admin": ecn.is_admin(userid)},
                       module={"disabled": state.get("disabled"),
                               "read_only": state.get("read_only"),
                               "warning": state.get("warning") or "",
                               "template_error": state.get("template_error") or error},
                       template=summary)


class EcnTemplateHandler(_Handler):
    def GET(self):
        _require_auth()
        data = ecn_templates.load()
        return self.ok(
            template={
                "id": data.get("id"), "name": data.get("name"),
                "version": data.get("version"), "summary": data.get("summary"),
                "stages": ecn_templates.stages(data),
                "lanes": ecn_templates.lanes(data),
                "groups": (data.get("form") or {}).get("groups") or [],
                "nodes": data.get("nodes") or [],
                "start": data.get("start") or {},
                "members": data.get("members") or {},
            }
        )


class EcnDirectoryHandler(_Handler):
    def GET(self):
        _require_auth()
        from agent.ecn_approval import directory as ecn_directory

        users = ecn_directory.directory(self.user())
        return self.ok(users=users)


class EcnInstancesHandler(_Handler):
    def GET(self):
        userid = self.user()
        params = web.input(tab="todo", q="", status="", source="", limit="20",
                           page="1", size="20", date_from="", date_to="")
        return self.run(lambda: self.ok(**ecn.list_instances(
            userid, params.tab or "todo", q=params.q or "",
            status=params.status or "", source=params.source or "",
            date_from=params.date_from or "", date_to=params.date_to or "",
            limit=_int(params.limit, 20), page=_int(params.page, 1),
            size=_int(params.size, 20))))

    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.create_instance(
            userid, data.get("form") or {},
            contact=str(data.get("contact") or ""),
            cc=[str(u) for u in (data.get("cc") or []) if u],
            overrides={str(k): [str(x) for x in (v or [])]
                       for k, v in (data.get("overrides") or {}).items()},
        )))


class EcnInstanceHandler(_Handler):
    def GET(self):
        userid = self.user()
        params = web.input(no="")
        return self.run(lambda: self.ok(**ecn.detail(userid, params.no or "")))


class EcnActionHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        action = str(data.get("action") or "")
        no = str(data.get("no") or "")
        opinion = str(data.get("opinion") or "")
        if not no:
            return _fail(EcnError("缺少单据编号", 400))
        if action in ("agree", "submit"):
            return self.run(lambda: self.ok(**ecn.agree(userid, no, opinion=opinion,
                                                        data=data.get("data") or {})))
        if action == "reject":
            return self.run(lambda: self.ok(**ecn.reject(userid, no, opinion=opinion,
                                                         target=str(data.get("target") or ""))))
        if action == "skip":
            return self.run(lambda: self.ok(**ecn.skip(userid, no, opinion=opinion)))
        if action == "cc_read":
            return self.run(lambda: self.ok(**ecn.mark_cc_read(userid, no)))
        if action == "revoke":
            return self.run(lambda: self.ok(**ecn.revoke(userid, no, reason=opinion)))
        return _fail(EcnError(f"未知动作：{action}", 400))


class EcnAssignHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.assign(
            userid, str(data.get("no") or ""), str(data.get("node") or ""),
            [str(u) for u in (data.get("users") or []) if u],
            str(data.get("reason") or ""),
        )))


def _chunks(file_obj, size: int = _UPLOAD_CHUNK):
    """Stream one uploaded part without holding the whole file in memory."""
    handle = getattr(file_obj, "file", None) or file_obj
    while True:
        chunk = handle.read(size)
        if not chunk:
            return
        yield chunk


class EcnFilesHandler(_Handler):
    """``GET`` = attachment list (``trash=1`` for the recycle bin); ``POST`` = upload."""

    def GET(self):
        userid = self.user()
        params = web.input(no="", trash="0")
        return self.run(lambda: self.ok(**ecn.files(
            userid, params.no or "", trash=params.trash == "1")))

    def POST(self):
        userid = self.user()
        params = _multipart_lists(MAX_UPLOAD_PARTS)
        return self.run(self._upload, userid, params)

    def _upload(self, userid, params):
        no = _first_value(params, "no", "") or ""
        file_obj = _first_value(params, "file", None)
        if file_obj is None:
            raise EcnError("缺少上传文件", 400)
        row = ecn.upload_file(
            userid, no, getattr(file_obj, "filename", "") or "未命名",
            _chunks(file_obj),
            field_key=_first_value(params, "field", "") or "",
            sha256=(_first_value(params, "sha256", "") or "").strip(),
            declared_size=_int(_first_value(params, "size", 0) or 0, 0),
        )
        return self.ok(file=row)


class EcnFileHashHandler(_Handler):
    """``?no=&sha256=`` — 秒传预检，命中则前端跳过上传。"""

    def GET(self):
        userid = self.user()
        params = web.input(no="", sha256="")
        return self.run(lambda: self.ok(**ecn.file_by_hash(
            userid, params.no or "", params.sha256 or "")))


class EcnFileHandler(_Handler):
    """``GET`` = preview/download one attachment; ``DELETE`` = move to the bin."""

    def GET(self):
        userid = self.user()
        params = web.input(id="", mode="download")
        return self.run(self._send, userid, params)

    def _send(self, userid, params):
        row = ecn.file_for_download(userid, params.id or "")
        inline = params.mode == "inline" and bool(
            ecn_files.inline_kind(row.get("name") or ""))
        web.header("Content-Type", row.get("mime") or ecn_files.content_type(
            row.get("name") or ""))
        web.header("Content-Disposition", ecn_files.content_disposition(row, inline))
        web.header("Cache-Control", "private, max-age=60")
        # The per-file cap (50MB by default) keeps this bounded.
        return b"".join(ecn_files.stream_file(row))

    def DELETE(self):
        userid = self.user()
        params = web.input(id="")
        return self.run(lambda: self.ok(file=ecn.delete_file(userid, params.id or "")))


class EcnFileRestoreHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(file=ecn.restore_file(
            userid, str(data.get("id") or ""))))


class EcnTemplatesHandler(_Handler):
    """模板库：列表 + 单个模板（36 节点 / 28 字段）。"""

    def GET(self):
        self.user()
        params = web.input(id="")
        data = ecn_templates.load()
        if params.id and params.id != data.get("id"):
            raise EcnError("模板不存在", 404)
        return self.run(lambda: self.ok(id=data.get("id"), version=data.get("version"),
                                        name=data.get("name"),
                                        nodes=len(data.get("nodes") or []),
                                        fields=sum(len(g.get("fields") or [])
                                                   for g in (data.get("form") or {}).get("groups") or []),
                                        template=data))


class EcnChangesHandler(_Handler):
    def GET(self):
        userid = self.user()
        params = web.input(no="", limit="100", offset="0")
        return self.run(lambda: self.ok(**ecn.field_changes(
            userid, params.no or "", limit=_int(params.limit, 100),
            offset=_int(params.offset, 0))))


class EcnCheckDupHandler(_Handler):
    def GET(self):
        userid = self.user()
        params = web.input(part_no="", ecn_no="", exclude="")
        return self.run(lambda: self.ok(**ecn.duplicate_check(
            userid, params.part_no or "", params.ecn_no or "", params.exclude or "")))


class EcnDraftsHandler(_Handler):
    def GET(self):
        userid = self.user()
        return self.run(lambda: self.ok(**ecn.drafts(userid)))

    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.save_draft(
            userid, data.get("form") or {}, str(data.get("template_id") or "ecn"))))

    def DELETE(self):
        userid = self.user()
        params = web.input(id="")
        return self.run(lambda: self.ok(**ecn.delete_draft(userid, params.id or "")))


class EcnAddSignHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.add_sign(
            userid, str(data.get("no") or ""), data.get("users") or [],
            str(data.get("opinion") or ""))))


class EcnTransferHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.transfer(
            userid, str(data.get("no") or ""), str(data.get("to") or ""),
            str(data.get("opinion") or ""))))


class EcnRestartHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.restart(
            userid, str(data.get("no") or ""))))


class EcnTerminateHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.terminate(
            userid, str(data.get("no") or ""), str(data.get("reason") or ""))))


class EcnCcReadBatchHandler(_Handler):
    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.cc_read_batch(
            userid, data.get("ids") or [])))


class EcnCommentsHandler(_Handler):
    def GET(self):
        userid = self.user()
        params = web.input(no="")
        return self.run(lambda: self.ok(**ecn.comments(userid, params.no or "")))

    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.add_comment(
            userid, str(data.get("no") or ""), str(data.get("body") or ""),
            data.get("mentions") or [], data.get("files") or [])))


class EcnExportHandler(_Handler):
    """``?no=&format=md|pdf``；PDF 失败时降级为 Markdown（方案 T20）。"""

    def GET(self):
        userid = self.user()
        params = web.input(no="", format="pdf", template="")
        return self.run(self._send, userid, params)

    def _send(self, userid, params):
        from agent.ecn_approval import export as ecn_export

        no = params.no or ""
        if params.format == "md":
            body, filename = ecn_export.markdown(userid, no)
            web.header("Content-Type", "text/markdown; charset=utf-8")
        else:
            try:
                body, filename = ecn_export.pdf(userid, no, params.template or "")
                web.header("Content-Type", "application/pdf")
            except EcnError:
                raise
            except Exception as exc:                # pragma: no cover - degrade
                logger.warning("ecn: PDF export failed, falling back to md: %s", exc)
                body, filename = ecn_export.markdown(userid, no)
                web.header("Content-Type", "text/markdown; charset=utf-8")
        web.header("Content-Disposition",
                   f"attachment; filename*=UTF-8''{quote(filename)}")
        return body


class EcnPdfTemplatesHandler(_Handler):
    def GET(self):
        userid = self.user()
        return self.run(lambda: self.ok(**ecn.pdf_templates(userid)))

    def POST(self):
        userid = self.user()
        params = _multipart_lists(MAX_UPLOAD_PARTS)
        return self.run(self._upload, userid, params)

    def _upload(self, userid, params):
        file_obj = _first_value(params, "file", None)
        if file_obj is None:
            raise EcnError("缺少模板文件", 400)
        field_map = {}
        raw = _first_value(params, "field_map", "") or ""
        if raw:
            try:
                field_map = json.loads(raw)
            except ValueError:
                raise EcnError("field_map 不是合法 JSON", 400)
        return self.ok(**ecn.upload_pdf_template(
            userid, _first_value(params, "name", "") or "",
            getattr(file_obj, "filename", "") or "", _chunks(file_obj),
            field_map, (_first_value(params, "is_default", "") or "") == "1"))

    def DELETE(self):
        userid = self.user()
        params = web.input(id="")
        return self.run(lambda: self.ok(**ecn.delete_pdf_template(
            userid, params.id or "")))


class EcnPdfTemplateHandler(_Handler):
    """``POST {id, action}``：停用 / 启用 / 设为默认。"""

    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.update_pdf_template(
            userid, str(data.get("id") or ""), str(data.get("action") or ""))))


class EcnNoticesHandler(_Handler):
    def GET(self):
        userid = self.user()
        params = web.input(group="", unread="0", limit="30", offset="0")
        return self.run(lambda: self.ok(**ecn.notices(
            userid, group=str(params.group or ""),
            unread_only=str(params.unread or "0") == "1",
            limit=_int(params.limit, 30), offset=_int(params.offset, 0))))

    def POST(self):
        userid = self.user()
        data = self.body()
        return self.run(lambda: self.ok(**ecn.read_notices(
            userid, [str(i) for i in (data.get("ids") or [])],
            mark_all=bool(data.get("all")))))


class EcnNotifyStatusHandler(_Handler):
    """Diagnostics: is push configured? Never leaks tokens."""

    def GET(self):
        _require_auth()
        from agent.ecn_approval import notify

        return self.ok(enabled=notify.enabled(), base=bool(notify.public_base()))
