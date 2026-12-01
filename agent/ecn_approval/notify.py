"""WeCom push for ECN notifications.

The database is the source of truth: every notice is already written to
``ecn_notices`` before this module runs, so a failed push only costs a ping, never
the message. Failures are logged and swallowed — a WeCom outage must not roll
back an approval.

Transport injection (``register_sender``) exists for tests and for deployments
that want to route messages elsewhere.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Callable, Dict, Iterable, Optional, Tuple
from xml.sax.saxutils import escape as _xml_escape

from common.log import logger

_sender: Optional[Callable[[str, str], None]] = None
_sender_lock = threading.Lock()
_channel = None

PREFIX = "【ECN 审批】"
CARD_BODY_LIMIT = 512          # 企微 textcard description 上限（字节，按字符截更保守）
CARD_TITLE_LIMIT = 64


def transport_ready() -> bool:
    """True when the WeCom app credentials are present.

    Without this check every notice would build a channel object, fail, and log a
    warning — noise that looks like a bug on a page that is working fine.
    """
    from config import conf

    return bool(conf().get("wechatcom_corp_id")
                and conf().get("wechatcomapp_token")
                and conf().get("wechatcomapp_aes_key"))


def register_sender(fn: Optional[Callable[[str, str], None]]) -> None:
    global _sender
    with _sender_lock:
        _sender = fn


def split_text(text: str) -> Tuple[str, str, str]:
    """``(title, description, url)`` out of one pushed message.

    ``push_many`` builds a single string (``【ECN 审批】标题 / 正文 / 链接``) so an
    injected sender keeps a one-argument-per-field contract; the WeCom transport
    turns that same string back into a textcard. Parsing is structural: first
    line is the title, a trailing absolute URL is the button target, the rest is
    the body.
    """
    lines = str(text or "").split("\n")
    head = lines[0] if lines else ""
    title = head[len(PREFIX):].strip() if head.startswith(PREFIX) else head.strip()
    url = ""
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) > 1 and lines and lines[-1].strip().startswith(("http://", "https://")):
        url = lines.pop().strip()
    body = "\n".join(lines[1:]).strip()
    return (title[:CARD_TITLE_LIMIT] or "ECN 审批"), body[:CARD_BODY_LIMIT], url


def card_body(body: str) -> str:
    """WeCom textcard description: plain body plus the three legal text colours."""
    lines = [line for line in str(body or "").split("\n") if line.strip()]
    if not lines:
        return '<div class="normal">请打开 ECN 处理这张单据</div>'
    out = [f'<div class="normal">{_xml_escape(line)}</div>' for line in lines[:-1]]
    out.append(f'<div class="highlight">{_xml_escape(lines[-1])}</div>')
    return "".join(out)


def _default_sender(target: str, text: str) -> None:
    """Textcard first, plain text as the fallback.

    A textcard needs an absolute ``url``; without ``wecom_public_base`` the link
    is relative and WeCom would refuse the card, so that case keeps plain text.
    """
    global _channel
    from channel.wechatcom.wechatcomapp_channel import WechatComAppChannel

    if _channel is None:
        _channel = WechatComAppChannel()
    title, body, url = split_text(text)
    if not url or not url.startswith(("http://", "https://")):
        _channel.client.message.send_text(_channel.agent_id, target, text)
        return
    try:
        _channel.client.message.send_text_card(
            _channel.agent_id, target, title, card_body(body), url, btntxt="查看详情")
    except Exception as exc:                       # pragma: no cover - transport
        logger.warning("ecn: textcard failed, falling back to text: %s", exc)
        _channel.client.message.send_text(_channel.agent_id, target, text)


def _get_sender():
    with _sender_lock:
        return _sender or _default_sender


def enabled() -> bool:
    from config import conf

    return conf().get("ecn_notify") is not False


def public_base() -> str:
    from config import conf

    return str(conf().get("wecom_public_base") or "").rstrip("/")


def link(no: str) -> str:
    base = public_base()
    return f"{base}/ecn?no={no}" if base else f"/ecn?no={no}"


def quiet_now() -> bool:
    """免打扰（``ecn_quiet_hours``，默认空=不启）：站内通知照写，企微延后不发。"""
    from config import conf

    raw = str(conf().get("ecn_quiet_hours") or "").strip()
    if not raw or "-" not in raw:
        return False
    start, _, end = raw.partition("-")
    now = datetime.now().strftime("%H:%M")
    if start <= end:
        return start <= now < end
    return now >= start or now < end                 # 跨零点，如 22:00-08:00


def push_many(users: Iterable[str], title: str, body: str, no: str = "") -> Dict[str, int]:
    """Push one text per recipient; returns ``{"sent": n, "failed": n}``."""
    stats = {"sent": 0, "failed": 0, "skipped": 0}
    if quiet_now():
        stats["skipped"] = len([u for u in users if u])
        logger.info("ecn: quiet hours, %s push skipped", stats["skipped"])
        return stats
    if not enabled() or not transport_ready():
        stats["skipped"] = len([u for u in users if u])
        return stats
    text = f"{PREFIX}{title}" + (f"\n{body}" if body else "") + \
           (f"\n{link(no)}" if no else "")
    sender = _get_sender()
    for uid in dict.fromkeys(u for u in users if u):
        try:
            sender(uid, text)
            stats["sent"] += 1
        except Exception as exc:                   # pragma: no cover - transport
            stats["failed"] += 1
            logger.warning("ecn: push to %s failed: %s", uid, exc)
    return stats
