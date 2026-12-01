"""ECN 导出：Markdown 与 PDF（方案 T20 / E13）。

PDF 用 reportlab 现场排版，不依赖 Word/Office；中文字体走 reportlab 自带的
``STSong-Light`` CID 字体（无需安装系统字体）。上传的 AcroForm 模板：本实现
只校验并登记，实际导出仍用统一版式 —— 手绘字段映射容易把长文本压扁，等有真实
模板再按 ``field_map`` 填表。
"""

from __future__ import annotations

import io
from typing import Any, Dict, List, Tuple

from common.log import logger

from agent.ecn_approval import store, templates
from agent.ecn_approval.errors import Invalid, NotVisible


def _payload(userid: str, no: str) -> Dict[str, Any]:
    from agent.ecn_approval import engine

    detail = engine.detail(userid, no)
    return {
        "detail": detail,
        "fields": {
            f["key"]: f
            for g in (detail.get("template") or {}).get("groups") or []
            for f in g.get("fields") or []
        },
    }


def _value(field: Dict[str, Any], value: Any) -> str:
    ftype = field.get("type")
    if value in (None, "", []):
        return "—"
    if ftype == "attachment":
        return "见附件清单"
    if ftype in ("table", "checklist"):
        rows = value if isinstance(value, list) else []
        cells = []
        for row in rows:
            if isinstance(row, dict):
                cells.append(" / ".join(str(v) for v in row.values() if str(v).strip()))
            else:
                cells.append(str(row))
        return "；".join(cells) or "—"
    if isinstance(value, list):
        options = {str(o.get("value")): o.get("label") or o.get("value")
                   for o in field.get("options") or []}
        return "、".join(str(options.get(v, v)) for v in value)
    if ftype in ("radio", "select"):
        options = {str(o.get("value")): o.get("label") or o.get("value")
                   for o in field.get("options") or []}
        return str(options.get(str(value), value))
    return str(value)


def markdown(userid: str, no: str) -> Tuple[bytes, str]:
    """一页可读的 Markdown（附件给链接，不内嵌二进制）。"""
    data = _payload(userid, no)
    detail = data["detail"]
    inst = detail["instance"]
    fields = [f for g in (detail.get("template") or {}).get("groups") or []
              for f in g.get("fields") or []]

    lines = [f"# {inst['title']}", "",
             f"- 单号：{inst['no']}　状态：{inst['status']}　"
             f"发起人：{inst.get('starter_name') or inst['starter']}",
             f"- 创建：{inst['created_at']}　更新：{inst['updated_at']}", ""]
    for group in (detail.get("template") or {}).get("groups") or []:
        lines.append(f"## {group.get('title') or group.get('key')}")
        lines.append("")
        for field in group.get("fields") or []:
            if field.get("type") == "attachment":
                continue
            lines.append(f"- **{field.get('label') or field.get('key')}**："
                         f"{_value(field, (inst.get('form') or {}).get(field.get('key')))}")
        lines.append("")

    files = detail.get("files") or []
    lines += ["## 附件", ""]
    lines += [f"- {item['name']}（{item['size']}B，{item.get('uploader_name') or ''}，"
              f"{item['node_title']}）" for item in files] or ["- 无"]
    lines += ["", "## 审批记录", ""]
    for action in detail.get("actions") or []:
        lines.append(f"- {action['created_at']}　{action['node_key']}　"
                     f"{action['action']}　{action.get('actor') or ''}"
                     f"　{action.get('opinion') or ''}")
    lines += ["", "## 节点", ""]
    for node in detail.get("nodes") or []:
        lines.append(f"- {node['title']}：{node['status']}"
                     f"（{node.get('assignees') or '[]'}）")
    text = "\n".join(lines) + "\n"
    return text.encode("utf-8"), f"{inst['no']}.md"


def _font() -> str:
    try:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        return "STSong-Light"
    except Exception as exc:                       # pragma: no cover - font missing
        logger.warning("ecn: PDF 中文字体不可用，将退化为英文：%s", exc)
        return "Helvetica"


def pdf(userid: str, no: str, template_id: str = "") -> Tuple[bytes, str]:
    """A4 版式：抬头 → 字段 → 附件 → 审批记录 → 节点。"""
    data = _payload(userid, no)
    detail = data["detail"]
    inst = detail["instance"]

    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
        )
    except ImportError as exc:                     # pragma: no cover - dependency
        raise Invalid(f"PDF 依赖缺失：{exc}")

    font = _font()
    base = ParagraphStyle("base", fontName=font, fontSize=9.5, leading=14)
    title = ParagraphStyle("title", fontName=font, fontSize=17, leading=24,
                           spaceAfter=6)
    heading = ParagraphStyle("h", fontName=font, fontSize=11.5, leading=18,
                             spaceBefore=8, spaceAfter=4,
                             textColor=colors.HexColor("#12203F"))

    def para(text: str, style=base):
        return Paragraph(str(text).replace("\n", "<br/>"), style)

    def grid(rows: List[List[str]], widths=None) -> Table:
        table = Table([[para(c) for c in row] for row in rows],
                      colWidths=widths, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C9D2E3")),
            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F4F7FC")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]))
        return table

    story = [para(inst["title"], title),
             para(f"单号 {inst['no']}　状态 {inst['status']}　"
                  f"发起人 {inst.get('starter_name') or inst['starter']}　"
                  f"更新 {inst['updated_at']}"),
             Spacer(1, 4 * mm)]

    for group in (detail.get("template") or {}).get("groups") or []:
        story.append(para(group.get("title") or group.get("key"), heading))
        rows = []
        for field in group.get("fields") or []:
            if field.get("type") == "attachment":
                continue
            rows.append([field.get("label") or field.get("key"),
                         _value(field, (inst.get("form") or {}).get(field.get("key")))])
        if rows:
            story.append(grid(rows, [38 * mm, 130 * mm]))

    story.append(para("附件", heading))
    files = detail.get("files") or []
    if files:
        story.append(grid([["文件名", "大小", "上传人", "节点"]] + [
            [f["name"], f"{f['size']}B", f.get("uploader_name") or f.get("uploader") or "",
             f.get("node_title") or ""] for f in files], [70 * mm, 24 * mm, 32 * mm, 38 * mm]))
    else:
        story.append(para("无"))

    story.append(para("审批记录", heading))
    actions = detail.get("actions") or []
    if actions:
        story.append(grid([["时间", "节点", "动作", "处理人", "意见"]] + [
            [a["created_at"], a["node_key"], a["action"],
             a.get("actor") or "", (a.get("opinion") or "")[:200]] for a in actions],
            [34 * mm, 26 * mm, 22 * mm, 26 * mm, 60 * mm]))
    else:
        story.append(para("无"))

    story.append(para("节点状态", heading))
    story.append(grid([["节点", "状态", "处理人"]] + [
        [n["title"], n["status"], ", ".join(store.loads(n.get("assignees"), []))]
        for n in detail.get("nodes") or []], [60 * mm, 28 * mm, 76 * mm]))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=18 * mm,
                            rightMargin=18 * mm, topMargin=16 * mm,
                            bottomMargin=16 * mm, title=inst["no"])
    doc.build(story)
    return buffer.getvalue(), f"{inst['no']}.pdf"
