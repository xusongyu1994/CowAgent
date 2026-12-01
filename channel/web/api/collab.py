"""HTTP surface of the collaboration module — one module, one view per handler.

Mirrors the conventions of ``channel/web/api/kingdee.py`` (§11.3 B7):

- the page is a **standalone page** (``/collab``) that reads its own
  ``collab.html`` and stamps ``{{CACHE_BUST}}`` — no console shell, no
  ``template.render``, no sidebar entry;
- every API handler starts with ``_require_auth()`` and answers JSON;
- business failures keep their meaning over HTTP: ``CollabError.code`` becomes the
  status (404 for "not yours", 403 for "read-only", 413/415/507 for upload
  limits), so the front end can react without parsing messages.

Handlers are deliberately thin: they parse, call ``agent.collab.service`` (or
``sla`` / ``files`` / ``reads``) and serialise. Anything that looks like a rule
belongs in those modules, where the permission tests already live.
"""

from __future__ import annotations

import json
import os
import time

import re

import web

from common.log import logger

from agent.collab import directory as collab_directory
from agent.collab import files as collab_files
from agent.collab import notify as collab_notify
from agent.collab import reads as collab_reads
from agent.collab import service as collab
from agent.collab import bootstrap as collab_bootstrap
from agent.collab import sla as collab_sla
from agent.collab import store as collab_store
from agent.collab import sweep as collab_sweep
from agent.collab.errors import CollabError
from channel.web.core._common import (
    _check_auth, _first_value, _multipart_lists, _require_auth,
)

_JSON = "application/json; charset=utf-8"
MAX_UPLOAD_PARTS = 40
CHUNK = 256 * 1024

# 404/403 等语义由 CollabError.code 承载；web.py 需要一个 reason 短语
_REASONS = {
    400: "Bad Request", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
    409: "Conflict", 413: "Payload Too Large", 415: "Unsupported Media Type",
    503: "Service Unavailable", 507: "Insufficient Storage",
}


# --- plumbing ----------------------------------------------------------------


def _current_user() -> str:
    """The caller's identity: the WeCom userid, or ``session_<name>`` for a
    password session (the same convention ``api/kingdee.py`` uses, and what
    ``common.permission_checker`` treats as a web admin)."""
    from channel.web.api.kingdee import _get_current_kingdee_userid

    return _get_current_kingdee_userid() or ""


def _display_name(userid: str, flow_id: str = "") -> str:
    """A human name for the operation log and notifications.

    Our own member rows first (they carry the name the flow shows), then the
    permission cache, then the userid: an ugly name in a log line is much better
    than a failed write.
    """
    if not userid:
        return ""
    members = collab_store.list_flow_members(flow_id) if flow_id else []
    for member in members:
        if member["userid"] == userid and member["name"]:
            return member["name"]
    try:
        # 通讯录缓存（agent.collab.directory）。这里曾经 import 一个并不存在的
        # ``_get_wecom_names``，异常被吞掉，等于从来没查到过名字。
        from agent.collab import directory as collab_directory

        name = collab_directory.cached_users().get(userid)
        if name:
            return str(name)
    except Exception:                            # pragma: no cover - optional cache
        pass
    return userid


def _json(payload) -> str:
    web.header("Content-Type", _JSON)
    return json.dumps(payload, ensure_ascii=False)


_CJK = re.compile(r"[\u4e00-\u9fff]")


def _fail(exc: Exception):
    """Map a collaboration error onto its HTTP status, with a JSON body.

    界面上的错误提示**一律中文**：`service` 层抛的都是中文，但 `store` 层的兜底异常
    （`NotFoundError("flow not found: …")` 之类）是英文的，会通过 400/404 的 message
    直接露给用户。这里做最后一道闸：**消息里没有中文字符**就换成通用中文，
    原文写进日志（排障信息不丢，用户也看不到英文）。
    """
    code = getattr(exc, "code", 400) or 400
    if isinstance(exc, web.HTTPError):           # pragma: no cover - re-raise
        raise
    message = str(exc)
    if not _CJK.search(message):
        logger.info("collab: non-Chinese error surfaced (%s): %s", code, message)
        message = "对象不存在或已被删除" if code == 404 else "操作失败，请重试或联系管理员"
    body = {"status": "error", "code": code, "message": message}
    raise web.HTTPError(
        f"{code} {_REASONS.get(code, 'Error')}",
        {"Content-Type": _JSON},
        json.dumps(body, ensure_ascii=False),
    )


class _Handler:
    """Shared JSON plumbing. Subclasses implement ``GET``/``POST``."""

    # 只读守卫开关：标记已读只推进"自己的阅读进度"，不产生业务写入，
    # 归档态也要放行，否则页面会永远顶着未读红点。
    write_guard = True

    def block_if_readonly(self) -> None:
        """E14：旧协作流程默认归档只读，写入口一律拒绝。

        关闭方式：``config.json`` 里把 ``collab_readonly`` 设为 false（存量环境
        迁移期）。页面横幅与这里同源，不会出现「按钮能点、点完报错」的分裂。
        """
        if not self.write_guard:
            return
        from config import conf

        if bool(conf().get("collab_readonly", True)):
            raise CollabError(
                "历史协作流程已归档（只读）；新的工程变更审批请前往 /ecn", 403)

    def ok(self, **payload) -> str:
        return _json({"status": "success", **payload})

    def run(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except web.HTTPError:                    # pragma: no cover - auth
            raise
        except CollabError as exc:
            return _fail(exc)
        except ValueError as exc:
            return _fail(CollabError(str(exc), 400))

    def body(self) -> dict:
        """Parse the JSON body, mapping a malformed one to a 400 response.

        Raising through ``_fail`` (rather than a bare ``CollabError``) matters:
        the POST methods call this *before* ``self.run``, so a raw error here would
        escape the handler as a 500 instead of the JSON the client expects
        (``web.HTTPError`` is what web.py turns into a response).

        The write guard sits here because every JSON POST goes through this
        method; the multipart upload and the DELETE handlers call it explicitly.
        """
        self.block_if_readonly()
        raw = web.data()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return _fail(CollabError("请求体不是合法 JSON", 400))
        if not isinstance(data, dict):
            return _fail(CollabError("请求体必须是 JSON 对象", 400))
        return data

    def user(self) -> str:
        userid = _current_user()
        if not userid:
            raise web.HTTPError(
                "401 Unauthorized", {"Content-Type": _JSON},
                json.dumps({"status": "error", "code": 401, "message": "未登录"}),
            )
        return userid

# --- page --------------------------------------------------------------------


class CollabPageHandler:
    """``/collab`` — 独立页，照 ``AnalysisPageHandler`` 的三分支认证。"""

    def GET(self):
        params = web.input(code="", target="", flow="", node="", tab="")
        from config import conf

        # 排障用：确认"点菜单后请求到底有没有到我们服务器"。
        # host 尤其关键：它能看出客户端是否把 `:9898` 端口丢掉了（丢了就会打到
        # 80 端口的路由器网页服务上）。只记 UA / 来源 / Host，绝不记 Cookie。
        env = getattr(web.ctx, "env", None) or {}
        logger.info("collab: page GET host=%r scheme=%r code=%s from=%r xff=%r ua=%r referer=%r",
                    env.get("HTTP_HOST", ""),
                    "https" if env.get("HTTPS") else "http",
                    "yes" if params.code else "no",
                    env.get("REMOTE_ADDR", ""),
                    env.get("HTTP_X_FORWARDED_FOR", ""),
                    (env.get("HTTP_USER_AGENT", "") or "")[:160],
                    (env.get("HTTP_REFERER", "") or "")[:90])

        if not conf().get("collab_enabled", True):
            return _notice_page("线上协作流程未启用",
                                "管理员可在 config.json 里把 collab_enabled 设为 true。")

        wecom_configured = bool(conf().get("wecom_public_base", ""))
        if params.code and not _check_auth():
            # 企微菜单直带 ?code= → 后端换票 → 建会话（免 OAuth 跳转，避 PNA）
            try:
                from channel.web.api.kingdee import (
                    _create_wecom_session, _js_redirect_page,
                    _wecom_get_userid_by_code, _WECOM_AUTH_COOKIE,
                    _WECOM_SESSION_EXPIRE,
                )

                userid, errmsg = _wecom_get_userid_by_code(params.code)
                if userid:
                    session_id = _create_wecom_session(userid)
                    web.setcookie(_WECOM_AUTH_COOKIE, session_id,
                                  expires=_WECOM_SESSION_EXPIRE, path="/",
                                  httponly=True, samesite="Lax",
                                  secure=bool(web.ctx.env.get("HTTPS")))
                    return _js_redirect_page("/collab")
                logger.warning("collab: code swap failed: %s", errmsg)
            except Exception as exc:             # pragma: no cover - optional SSO
                logger.warning("collab: code swap error %s", exc)

        # 企微内核未登录时**不自动跳转**，直接渲染页面：页面上有「企微免密登录」
        # （用户点击）与密码登录两条路。
        #
        # 为什么不做服务端 302 / JS 自动跳转：真机实测（企微 PC 5.0.11）里，
        # 自动跳转这一跳**不会被客户端跟随** —— 请求只到 page GET 就停住，
        # 改成 302 之后客户端更是退回原 URL 反复重试（2 秒 10 次）。
        # 用户主动点击的链接则会被正常打开，所以把这一跳交给用户。
        ua = (env.get("HTTP_USER_AGENT", "") or "")
        is_wecom_browser = ("wxwork" in ua) or ("MicroMessenger" in ua)
        if wecom_configured and is_wecom_browser and not _check_auth():
            logger.info("collab: WeCom browser without a session; 页面内提供免密入口")

        return self._render(wecom_configured, is_wecom_browser)

    def _render(self, wecom_configured: bool, is_wecom_browser: bool = False) -> str:
        from config import conf

        page = os.path.join(os.path.dirname(os.path.dirname(__file__)), "collab.html")
        try:
            with open(page, "r", encoding="utf-8") as handle:
                html = handle.read()
        except OSError:                          # pragma: no cover - missing asset
            logger.exception("collab: cannot read %s", page)
            return _notice_page("页面文件缺失", "channel/web/collab.html 不存在。")
        stamp = str(int(time.time()))
        # 只有一个替换点：HTML 里 CSS/JS/导出的时间戳一律写成 {{CACHE_BUST}}。
        # （曾经同时替换文件名与占位符，拼出了 `?v=1?v=1` 这样的双查询串。）
        html = html.replace("{{CACHE_BUST}}", stamp)
        html = html.replace("/*{{WECOM_CONFIGURED}}*/ false",
                            "true" if wecom_configured else "false")
        # 前端据此区分"企微里打开"与"浏览器直连"：前者把免密登录作为主入口。
        html = html.replace("/*{{WECOM_BROWSER}}*/ false",
                            "true" if is_wecom_browser else "false")
        # 免密链接用**绝对地址**：客户端可能从"不带端口"的一侧打开页面（经路由器
        # 反代进来），而会话 cookie 是按含端口的 origin 存的 —— 让这一跳回到
        # wecom_public_base 那个 origin，授权完成后 cookie 才落在能用的那一侧。
        base = str(conf().get("wecom_public_base") or "").rstrip("/")
        sso = f"{base}/auth/wecom/start?target=collab" if base else ""
        html = html.replace("{{WECOM_SSO}}", sso)
        html = html.replace("/*{{COLLAB_READONLY}}*/ true",
                            "true" if bool(conf().get("collab_readonly", True)) else "false")
        web.header("Content-Type", "text/html; charset=utf-8")
        return html


def _notice_page(title: str, message: str) -> str:
    web.header("Content-Type", "text/html; charset=utf-8")
    return (f"<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{title}</title>"
            f"<body style=\"font:14px/1.7 system-ui;padding:24px;color:#334155\">"
            f"<h2 style=\"margin:0 0 8px\">{title}</h2><p>{message}</p></body></html>")


# --- session / bootstrap -----------------------------------------------------


class CollabMeHandler(_Handler):
    """Everything the page needs to boot: who am I, and what are the limits."""

    def GET(self):
        _require_auth()
        from config import conf

        userid = self.user()
        state = collab_bootstrap.status()
        # 懒惰 tick：页面每次加载顺带问一句"该扫描了吗"（进程内每分钟最多一次，
        # 真正的工作在后台线程）。见 agent/collab/sweep.py 里对触发方式的取舍说明。
        if not (state.get("disabled") or state.get("read_only")):
            try:
                collab_sweep.tick_in_background()
            except Exception:                    # pragma: no cover - 绝不因此让页面失败
                logger.exception("collab: lazy sweep tick failed")
        return self.ok(userid=userid, name=_display_name(userid),
                       is_admin=collab._collab_is_admin(userid),
                       # 启动自检结论原样告诉页面：停用 / 只读 / 无异常
                       disabled=bool(state.get("disabled")),
                       read_only=bool(state.get("read_only")),
                       warning=state.get("warning") or "",
                       root=state.get("root") or "",
                       # E14：旧协作流程已归档，菜单只留 /ecn；这里让页面自己
                       # 决定要不要挂"只读"横幅，与后端 guard 同一个开关。
                       archived=True,
                       readonly=bool(conf().get("collab_readonly", True)),
                       config={
                           "enabled": bool(conf().get("collab_enabled", True)),
                           "notify": bool(conf().get("collab_notify", True)),
                           "trash_days": collab_files._conf_int("collab_trash_days", 30),
                           "max_file_mb": collab_files._conf_int("collab_max_file_mb", 50),
                           "quota_mb": collab_files._conf_int("collab_flow_quota_mb", 5120),
                           "respond_presets": list(collab_sla.PRESET_RESPOND.keys()),
                           "handle_presets": list(collab_sla.PRESET_HANDLE.keys()),
                           "volume_mb": collab_files.DEFAULT_VOLUME_MB,
                           "wecom_configured": bool(conf().get("wecom_public_base", "")),
                       })


class CollabDirectoryHandler(_Handler):
    """候选人名单（选人器专用）.

    与 ``flow.members``（已在本流程的人）是两件事：发起流程时还没有 flow，
    拉人时也不该只能选已在流程里的人 —— 真机反馈的正是这两点。
    名单 = 企微通讯录 ∪ 当前流程成员 ∪ 你自己。
    """

    def GET(self):
        _require_auth()
        params = web.input(flow="")
        return self.run(self._directory, params)

    def _directory(self, params):
        userid = self.user()
        flow_id = params.flow or ""
        users = collab_directory.directory(flow_id, userid)
        return self.ok(users=users, total=len(users),
                       cache=collab_directory.cached_path() or "")


class CollabDirectoryHandler(_Handler):
    """候选人名单（选人器专用）.

    与 ``flow.members``（已在本流程的人）是两件事：发起流程时还没有 flow，
    拉人时也不该只能选已在流程里的人 —— 真机反馈的正是这两点。
    名单 = 企微通讯录 ∪ 当前流程成员 ∪ 你自己。
    """

    def GET(self):
        _require_auth()
        params = web.input(flow="")
        return self.run(self._directory, params)

    def _directory(self, params):
        userid = self.user()
        flow_id = params.flow or ""
        users = collab_directory.directory(flow_id, userid)
        return self.ok(users=users, total=len(users),
                       cache=collab_directory.cached_path() or "")


# --- flows -------------------------------------------------------------------


class CollabFlowsHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(q="", archived="1")
        return self.run(self._list, params)

    def _list(self, params):
        userid = self.user()
        flows = collab.list_flows(userid, include_archived=params.archived != "0",
                                  query=params.q or "")
        unread = collab_reads.unread_counts(userid)
        badges = collab_reads.flow_task_badges(userid)
        for flow in flows:
            flow["unread"] = unread.get(flow["id"], 0)
            flow["task_badge"] = badges.get(flow["id"], 0)
        return self.ok(flows=flows,
                       totals={"unread": sum(unread.values()),
                               "tasks": sum(badges.values())})

    def POST(self):
        _require_auth()
        data = self.body()
        return self.run(self._create, data)

    def _create(self, data):
        userid = self.user()
        member_ids = collab.parse_json_list(data.get("members"))
        names = data.get("names") or {}
        made = collab.create_flow(
            userid, data.get("title") or "", description=data.get("description") or "",
            root_title=data.get("root_title") or "",
            member_ids=member_ids, names=names if isinstance(names, dict) else {},
            notify=bool(data.get("notify", True)),
        )
        return self.ok(flow_id=made["flow_id"], root_node_id=made["root_node_id"])


class CollabFlowHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="")
        return self.run(self._detail, params)

    def _detail(self, params):
        userid = self.user()
        detail = collab.flow_detail(params.flow, userid)
        # 名字统一在这里补（当前名优先，见 directory.attach_names）
        collab_directory.attach_names(detail.get("members") or [], flow_id=params.flow)
        detail["unread"] = collab_reads.unread_for(userid, params.flow)
        tasks = collab_store.list_tasks(flow_id=params.flow)
        detail["task_badges"] = self._per_node(tasks)
        detail["default_node"] = collab_reads.default_node(userid, params.flow)
        return self.ok(**detail)

    @staticmethod
    def _per_node(tasks):
        by_node = {}
        for task in tasks:
            by_node.setdefault(task["node_id"], []).append(task)
        return {node: collab_sla.node_flags(items) for node, items in by_node.items()}

    def POST(self):
        """``action`` = rename | archive | unarchive | remove_member."""
        _require_auth()
        data = self.body()
        return self.run(self._act, data)

    def _act(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        action = data.get("action") or ""
        name = _display_name(userid, flow_id)
        if action == "rename":
            flow = collab.rename_flow(userid, flow_id, data.get("title") or "", name)
            return self.ok(flow=flow)
        if action == "archive":
            flow = collab.archive_flow(userid, flow_id, name)
            closed = [t for t in collab_store.list_tasks(flow_id=flow_id)
                      if t["closed_reason"] == "flow_archived"]
            return self.ok(flow=flow, closed=len(closed),
                           closed_tasks=[t["id"] for t in closed])
        if action == "unarchive":
            return self.ok(flow=collab.unarchive_flow(userid, flow_id, name))
        if action == "remove_member":
            result = collab.remove_flow_member(userid, flow_id,
                                               data.get("userid") or "", name)
            # 与 archive 分支同形：把"顺带关闭的任务数"告诉前端，提示里要报（§8.9#9）
            return self.ok(removed=result["removed"],
                           closed=len(result["closed_tasks"]),
                           closed_tasks=result["closed_tasks"])
        raise CollabError(f"未知的操作：{action}", 400)


# --- nodes -------------------------------------------------------------------


class CollabNodesHandler(_Handler):
    def POST(self):
        _require_auth()
        data = self.body()
        return self.run(self._create, data)

    def _create(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        node = collab.create_node(userid, flow_id, data.get("parent") or "",
                                  data.get("title") or "",
                                  description=data.get("description") or "",
                                  name=_display_name(userid, flow_id))
        return self.ok(node=node)


class CollabNodeHandler(_Handler):
    def POST(self):
        """``action`` = rename | describe | status | delete."""
        _require_auth()
        data = self.body()
        return self.run(self._act, data)

    def _act(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        node_id = data.get("node") or ""
        action = data.get("action") or ""
        name = _display_name(userid, flow_id)
        if action == "rename":
            return self.ok(node=collab.rename_node(userid, flow_id, node_id,
                                                   data.get("title") or "", name))
        if action == "describe":
            return self.ok(node=collab.describe_node(userid, flow_id, node_id,
                                                     data.get("description") or "", name))
        if action == "status":
            return self.ok(node=collab.set_node_status(userid, flow_id, node_id,
                                                       data.get("status") or "", name))
        if action == "delete":
            return self.ok(deleted=collab.delete_node(userid, flow_id, node_id, name))
        if action == "result_note":
            return self.ok(node=collab.set_result_note(userid, flow_id, node_id,
                                                       data.get("note") or "", name))
        raise CollabError(f"未知的操作：{action}", 400)


class CollabInviteHandler(_Handler):
    def POST(self):
        _require_auth()
        data = self.body()
        return self.run(self._invite, data)

    def _invite(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        return self.ok(**collab.invite(
            userid, flow_id, data.get("node") or "",
            collab.parse_json_list(data.get("userids")),
            respond_deadline=data.get("respond_deadline") or 0,
            names=data.get("names") if isinstance(data.get("names"), dict) else {},
            notify=bool(data.get("notify", True)),
        ))

    def DELETE(self):
        _require_auth()
        self.block_if_readonly()
        data = web.input(flow="", node="", userid="")
        return self.run(self._remove, data)

    def _remove(self, data):
        userid = self.user()
        collab.remove_node_member(userid, data.flow, data.node, data.userid,
                                  _display_name(userid, data.flow))
        return self.ok()


class CollabExportHandler(_Handler):
    """打包下载：一次请求一卷（§10#60：超 200 个 / 2GB 自动分卷）.

    导出只读不写库。卷内条目按 §8.4 的目录结构（{节点标题}/{文件名}），同名自动加序号。
    一卷下完就把本次规划出的临时卷**全部**清掉 —— 客户端逐卷请求、每卷各自重新规划；
    文件量小（本页的主要场景）时这点重复，远小于"漏删临时包"的代价。
    """

    def GET(self):
        _require_auth()
        params = web.input(flow="", flows="", node="", kind="", uploader="", q="",
                           time="", sort="time_desc", volume="0")
        return self.run(self._export, params)

    def _export(self, params):
        from urllib.parse import quote

        userid = self.user()
        try:
            index = max(0, int(params.volume or 0))
        except (TypeError, ValueError):
            index = 0
        flow_ids, node_id = _file_scope(params)
        if params.sort not in collab.FILE_SORTS:
            raise CollabError(f"不支持的排序：{params.sort}", 400)
        if params.time and params.time not in collab.FILE_TIME_RANGES:
            raise CollabError(f"不支持的时间范围：{params.time}", 400)
        # 导出**与列表同一套筛选**（同 `_file_scope` + `service.list_files`），
        # 所以"打包下载"打的就是屏幕上那份清单，不会出现两份口径。
        rows = collab.list_files(
            userid, flow_ids=flow_ids, node_id=node_id, kind=params.kind or "",
            uploader=params.uploader or "", query=params.q or "",
            sort=params.sort, time_range=params.time or "", trash=False,
        )
        titles = {f["id"]: (f.get("title") or "")
                  for f in collab_store.list_flows(include_archived=True)}
        for row in rows:
            row["flow_title"] = titles.get(row.get("flow_id") or "", "")
        # 单流程导出：走一次 flow_detail —— 非成员必须是 404（§14：404 而非 403，
        # 否则等于确认了"这个流程存在"）；顺带拿到流程标题做卷名。
        single = bool(params.flow)
        if single:
            detail = collab.flow_detail(params.flow, userid)
            flow_title = (detail.get("flow") or {}).get("title") or "协作流程"
        else:
            # 跨流程（「📁 全部文件」入口）：可见性由 list_files 收窄，不额外确认存在性
            flow_title = ""
        volumes = collab_files.export_rows(
            rows, flow_title, prefix_by_flow=not single,
            flow_titles=titles, volume_name_base="" if single else "全部文件",
        )
        if not volumes:
            raise CollabError("这个范围里还没有可打包的文件", 400)
        index = min(index, len(volumes) - 1)
        volume = volumes[index]
        try:
            with open(volume["path"], "rb") as handle:
                body = handle.read()
        finally:
            collab_files.cleanup_export(volumes)

        web.header("Content-Type", "application/zip")
        web.header("Content-Disposition",
                   "attachment; filename*=UTF-8''" + quote(str(volume["name"])))
        # 前端靠这三个头逐卷取回其余分卷（同源 fetch 可直接读自定义头）
        web.header("X-Collab-Volumes", str(len(volumes)))
        web.header("X-Collab-Volume", str(index + 1))
        web.header("X-Collab-Entries", str(volume.get("entries") or 0))
        return body


# --- discussions -------------------------------------------------------------


class CollabMessagesHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="", node="")
        return self.run(self._list, params)

    def _list(self, params):
        userid = self.user()
        detail = collab.node_detail(params.flow, params.node, userid)
        detail["task"] = collab.task_view(userid, params.flow, params.node)
        collab_directory.attach_names(detail.get("messages") or [], flow_id=params.flow)
        collab_directory.attach_names((detail["task"] or {}).get("tasks") or [],
                                      flow_id=params.flow)
        return self.ok(**detail)

    def POST(self):
        _require_auth()
        data = self.body()
        return self.run(self._post, data)

    def _post(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        return self.ok(**collab.post_message(
            userid, flow_id, data.get("node") or "", data.get("text") or "",
            parent_id=data.get("parent") or "",
            target_file=data.get("target_file") or "",
            mentions=collab.parse_json_list(data.get("mentions")),
            name=_display_name(userid, flow_id),
        ))

    def DELETE(self):
        _require_auth()
        self.block_if_readonly()
        data = web.input(flow="", node="", message="")
        return self.run(self._delete, data)

    def _delete(self, data):
        userid = self.user()
        message = collab.delete_message(userid, data.flow, data.node, data.message,
                                        _display_name(userid, data.flow))
        return self.ok(message=message)


# --- files -------------------------------------------------------------------


def _chunks(file_obj, size: int = CHUNK):
    """Stream one uploaded part without ever holding the whole file in memory."""
    handle = getattr(file_obj, "file", None) or file_obj
    while True:
        chunk = handle.read(size)
        if not chunk:
            return
        yield chunk


def _file_scope(params) -> "tuple":
    """文件列表与「打包下载」共用的范围解析（§8.4③ / 决策 72）。

    两处各写一份就会出现"列表筛了、导出的却是另一个范围"这类静默不一致。
    返回 ``(flow_ids, node_id)``：
      · 单流程 `flow` 优先；`flows=a,b` 是多选；`flows=-` 表示一个都不选；缺省 = 我可见的全部；
      · 节点 `flow::node` 复合键会同时收窄到那个流程。
    """
    if params.flow:
        flow_ids: Optional[List[str]] = [params.flow]
    elif params.flows == "-":
        flow_ids = []
    elif params.flows:
        flow_ids = [x for x in params.flows.split(",") if x]
    else:
        flow_ids = None
    node_id = params.node or ""
    if "::" in node_id:
        node_flow, node_id = node_id.split("::", 1)
        flow_ids = [node_flow]
    return flow_ids, node_id


class CollabFilesHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="", node="", kind="", uploader="", q="",
                           trash="0", limit="200", offset="0", scope="flow",
                           sort="time_desc", time="", flows="")
        return self.run(self._list, params)

    def _list(self, params):
        userid = self.user()
        # 白名单校验：未知的排序/时间范围报 400，不静默降级（§8.4）
        if params.sort not in collab.FILE_SORTS:
            raise CollabError(f"不支持的排序：{params.sort}", 400)
        if params.time and params.time not in collab.FILE_TIME_RANGES:
            raise CollabError(f"不支持的时间范围：{params.time}", 400)
        flow_ids, node_id = _file_scope(params)
        rows = collab.list_files(
            userid, flow_ids=flow_ids,
            node_id=node_id, kind=params.kind or "",
            uploader=params.uploader or "", query=params.q or "",
            trash=params.trash == "1", sort=params.sort, time_range=params.time or "",
            limit=int(params.limit or 200), offset=int(params.offset or 0),
        )
        if params.trash == "1":
            now = collab_store.now_ms()
            rows = [collab_files.trash_entry(row, now) for row in rows]
        collab_directory.attach_names(rows, snapshot_key="name_of_user")
        return self.ok(files=rows, count=len(rows))

    def POST(self):
        _require_auth()
        self.block_if_readonly()
        params = _multipart_lists(MAX_UPLOAD_PARTS)
        return self.run(self._upload, params)

    def _upload(self, params):
        userid = self.user()
        flow_id = _first_value(params, "flow", "")
        file_obj = _first_value(params, "file", None)
        if file_obj is None:
            raise CollabError("缺少上传文件", 400)
        row = collab.upload_file(
            userid, flow_id, _first_value(params, "node", ""),
            getattr(file_obj, "filename", "") or "未命名",
            _chunks(file_obj),
            kind=_first_value(params, "kind", "result") or "result",
            name=_display_name(userid, flow_id),
            message_id=_first_value(params, "message", ""),
        )
        return self.ok(file=row)


class CollabFileHandler(_Handler):
    """``action`` = current | delete | restore | purge; GET = download/preview."""

    def GET(self):
        _require_auth()
        params = web.input(flow="", file="", inline="0")
        return self.run(self._send, params)

    def _send(self, params):
        userid = self.user()
        row = collab_store.get_file(params.file)
        if row is None or row["deleted_at"]:
            raise CollabError("文件不存在", 404)
        # 可见性：flow_detail 对非成员直接抛 404（防探测），不会返回空
        collab.flow_detail(row["flow_id"], userid)
        inline = params.inline == "1" and bool(collab_files.inline_kind(row["display_name"]))
        web.header("Content-Type", collab_files.content_type(row["display_name"]))
        web.header("Content-Disposition", collab_files.content_disposition(row, inline))
        web.header("Cache-Control", "private, max-age=60")
        # web.py handlers return the body; the per-file cap (50MB by default) keeps
        # this bounded, and the export path streams separately when it needs to.
        return b"".join(collab_files.stream_file(row))

    def POST(self):
        _require_auth()
        data = self.body()
        return self.run(self._act, data)

    def _act(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        file_id = data.get("file") or ""
        action = data.get("action") or ""
        name = _display_name(userid, flow_id)
        if action == "current":
            return self.ok(file=collab.mark_current_file(
                userid, flow_id, data.get("node") or "", file_id, name))
        if action == "delete":
            return self.ok(file=collab.delete_file(userid, flow_id, file_id, name))
        if action == "restore":
            return self.ok(file=collab.restore_file(userid, flow_id, file_id, name))
        if action == "purge":
            return self.ok(purged=collab.purge_file(userid, flow_id, file_id, name))
        if action == "clear_trash":
            return self.ok(purged=len(collab.clear_trash(userid, flow_id, name)))
        raise CollabError(f"未知的操作：{action}", 400)


class CollabTrashHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="")
        return self.run(self._view, params)

    def _view(self, params):
        userid = self.user()
        rows = collab_reads.list_trash_with_days(userid, params.flow)
        collab_directory.attach_names(rows, snapshot_key="name_of_user")
        return self.ok(files=rows, count=len(rows),
                       trash_days=collab_files._conf_int("collab_trash_days", 30))


class CollabFacetsHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="", scope="flow", uploader="")
        return self.run(self._facets, params)

    def _facets(self, params):
        userid = self.user()
        return self.ok(**collab_reads.file_facets(
            userid, flow_id=params.flow, scope=params.scope, uploader=params.uploader))


class CollabEventsHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="", node="", limit="200")
        return self.run(self._list, params)

    def _list(self, params):
        userid = self.user()
        rows = collab.list_events(userid=userid, flow_id=params.flow,
                                  node_id=params.node or "",
                                  limit=int(params.limit or 200))
        collab_directory.attach_names(rows, userid_key="actor_id",
                                      snapshot_key="actor_name", flow_id=params.flow)
        return self.ok(events=rows, count=len(rows))


# --- unread, inbox -----------------------------------------------------------


class CollabReadHandler(_Handler):
    write_guard = False                 # 只改"我的阅读进度"，归档态也允许

    def POST(self):
        _require_auth()
        data = self.body()
        return self.run(self._read, data)

    def _read(self, data):
        userid = self.user()
        ts = collab.mark_read(userid, data.get("flow") or "", data.get("node") or "")
        return self.ok(last_read_at=ts)


class CollabInboxHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(page="1", page_size="", mention="0")
        return self.run(self._inbox, params)

    def _inbox(self, params):
        userid = self.user()
        page = collab_reads.inbox(
            userid, page=int(params.page or 1),
            page_size=int(params.page_size or collab_reads.INBOX_PAGE_SIZE),
            mention=params.mention == "1",
        )
        for group in page.get("groups") or []:
            collab_directory.attach_names(group.get("items") or [])
        return self.ok(**page)


# --- tasks -------------------------------------------------------------------


class CollabTaskHandler(_Handler):
    def GET(self):
        _require_auth()
        params = web.input(flow="", node="", task="", mode="")
        return self.run(self._view, params)

    def _view(self, params):
        userid = self.user()
        if params.mode == "handover":
            payload = collab.handover_options(userid, params.flow, params.node)
            collab_directory.attach_names(payload.get("owners") or [], flow_id=params.flow)
            collab_directory.attach_names(payload.get("unfinished") or [], flow_id=params.flow)
            return self.ok(**payload)
        payload = collab.task_view(userid, params.flow, params.node)
        collab_directory.attach_names(payload.get("tasks") or [], flow_id=params.flow)
        return self.ok(**payload)

    def POST(self):
        """``action`` = respond | handle_deadline | reschedule | handover |
        nudge | reassign | close."""
        _require_auth()
        data = self.body()
        return self.run(self._act, data)

    def _act(self, data):
        userid = self.user()
        flow_id = data.get("flow") or ""
        node_id = data.get("node") or ""
        action = data.get("action") or ""
        name = _display_name(userid, flow_id)
        if action == "respond":
            return self.ok(task=collab.respond_task(userid, flow_id, node_id, name))
        if action == "handle_deadline":
            return self.ok(task=collab.set_my_handle_deadline(
                userid, flow_id, node_id, data.get("deadline"), name))
        if action == "reschedule":
            return self.ok(task=collab.reschedule_task(
                userid, flow_id, node_id, data.get("deadline"),
                data.get("reason") or "", name))
        if action == "handover":
            return self.ok(**collab.handover_task(
                userid, flow_id, node_id, mode=data.get("mode") or "existing",
                target_node_id=data.get("target_node") or "",
                new_title=data.get("new_title") or "",
                owner=data.get("owner") or "",
                respond_deadline=data.get("respond_deadline"), name=name))
        task_id = data.get("task") or ""
        if action == "nudge":
            return self.ok(task=collab.nudge_task(userid, task_id, name))
        if action == "reassign":
            return self.ok(**collab.reassign_task(
                userid, task_id, data.get("userid") or "", name,
                data.get("respond_deadline")))
        if action == "close":
            return self.ok(task=collab.close_task(userid, task_id, name,
                                                  data.get("reason") or ""))
        raise CollabError(f"未知的操作：{action}", 400)


# --- notifications (debug/ops) ----------------------------------------------


class CollabNotifyStatusHandler(_Handler):
    """Read-only view of the push layer: the counters and the recent attempts.

    Useful in production ("did that invitation go out?") without opening the
    database by hand, and it is how the phase-1 gate is verified after a deploy.
    """

    def GET(self):
        _require_auth()
        return self.run(self._status)

    def _status(self):
        userid = self.user()
        if not collab._collab_is_admin(userid):
            raise CollabError("仅管理员可查看推送状态", 403)
        # 排障接口也给人看：kind / 统计键一并给中文 label（界面上不出现英文枚举）
        return self.ok(
            kinds=list(collab_notify.PHASE1_KINDS),
            kind_labels={k: collab_notify.KIND_LABELS.get(k, k)
                         for k in collab_notify.PHASE1_KINDS},
            rate_per_minute=collab_notify.RATE_PER_MINUTE,
            stats=collab_notify.stats(),
            recent=[dict(row, kind_label=collab_notify.KIND_LABELS.get(
                row.get("kind") or "", row.get("kind") or ""))
                for row in collab_store.list_notifications(limit=50)])
