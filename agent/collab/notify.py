"""Push notifications — the phase-1 minimal set, deduplicated and rate-limited.

Phase 1 sends exactly four kinds (决策 94): **被拉入节点 / 被派活 / @提及 /
升级待处置**. Everything else in §9 + §13.9 stays off until phase 2, and the page
carries it instead (未读角标 / ＠ 我的待办 / 📜操作记录) — the notification is an
accelerator, never the record.

Three properties this module exists to guarantee:

- **Once per event per person.** Every send claims an ``idempotency_key`` in
  ``collab_notifications`` first; a replayed event, a scan that runs twice or a
  restart all find the key taken and skip (§9 / 决策 94).
- **Never blocks the request.** :func:`dispatch` only claims keys and hands work to
  a background worker. The user's post/upload/invite returns immediately.
- **Failures are recorded, not retried.** A failed push is marked ``failed`` with
  its error and that is the end of it: no retry queue, no backoff, no alerts
  (the user's own decision, §10#12). The page is the fallback.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from typing import Any, Callable, Dict, Iterable, List, Optional

from common.log import logger

from agent.collab import store

# 一期推送白名单（决策 94）。名字与 ``collab_notifications.kind`` 一致。
PHASE1_KINDS = (
    "member.add",       # 被拉入节点
    "task.assigned",    # 被派活（含响应时限）
    "mention",          # @提及
    "task.escalate",    # 升级待处置
)

# 推送类型的中文名（管理端排障接口与日志都用它，别让英文枚举露出去）
KIND_LABELS = {
    "member.add": "被拉入节点",
    "task.assigned": "被派活",
    "mention": "@提及",
    "task.escalate": "逾期升级",
}

RATE_PER_MINUTE = 10        # 每用户每分钟上限（超出折叠，§4 决策 4 / §10#11）
SUMMARY_LIMIT = 50          # 正文摘要截断（§9 合规）
QUEUE_LIMIT = 1000          # 线程安全的上限：满了就丢弃并留痕，绝不阻塞请求

_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=QUEUE_LIMIT)
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_sender: Optional[Callable[..., None]] = None
_sender_lock = threading.Lock()
_buckets: Dict[str, Any] = {}       # recipient -> _Limiter (rolling window)
_bucket_lock = threading.Lock()

_stats = {"claimed": 0, "sent": 0, "failed": 0, "skipped": 0, "rate_limited": 0}


# --- text and links ----------------------------------------------------------


def public_base() -> str:
    from config import conf

    return str(conf().get("wecom_public_base") or "").rstrip("/")


def enabled() -> bool:
    from config import conf

    return bool(conf().get("collab_notify", True))


def deep_link(flow_id: str, node_id: str = "") -> str:
    """The免密 landing link, always with ``tab=tree`` (§8.7)."""
    query = f"flow={flow_id}"
    if node_id:
        query += f"&node={node_id}"
    query += "&tab=tree"
    return f"{public_base()}/collab?{query}"


def summarize(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """One-line summary: newlines flattened, length capped (§9 合规)."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _node_title(node_id: str) -> str:
    node = store.get_node(node_id) if node_id else None
    return (node or {}).get("title", "")


def _flow_title(flow_id: str) -> str:
    flow = store.get_flow(flow_id)
    return (flow or {}).get("title", "")


def _ago(ms: int) -> str:
    if ms <= 0:
        return "刚刚"
    minutes = ms // 60000
    if minutes < 60:
        return f"{minutes} 分钟"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} 小时"
    return f"{hours // 24} 天"


def build_text(kind: str, payload: Dict[str, Any], target: str) -> str:
    """The message a person receives: flow + node + actor + summary + link.

    Deliberately no attachment content and no discussion history (§9 合规): the
    push says *that* something happened and links to where it can be read.
    """
    flow_id = payload.get("flow_id") or ""
    node_id = payload.get("node_id") or ""
    actor_name = payload.get("actor_name") or payload.get("actor") or "有人"
    flow = _flow_title(flow_id)
    node = _node_title(node_id)
    where = f"《{flow}》" + (f"·「{node}」" if node else "")
    link = deep_link(flow_id, node_id)

    if kind == "member.add":
        return f"【线上协作】{actor_name} 邀请你参与 {where}，请查看并跟进。\n{link}"
    if kind == "task.assigned":
        deadline = payload.get("deadline") or 0
        when = time.strftime("%m-%d %H:%M", time.localtime(deadline / 1000)) if deadline else ""
        tail = f"，请在 {when} 前响应" if when else ""
        return f"【线上协作】{actor_name} 给你派了活：{where}{tail}。\n{link}"
    if kind == "mention":
        return (f"【线上协作】{actor_name} 在 {where} @了你："
                f"{summarize(payload.get('text') or '')}\n{link}")
    if kind == "task.escalate":
        overdue = _ago(int(payload.get("overdue_ms") or 0))
        who = payload.get("assignee_name") or payload.get("assignee") or "负责人"
        return (f"【协作·待处置】{where} 的 {who} 处理逾期 {overdue}，"
                f"请及时催办 / 改派 / 关闭。\n{link}")
    return f"【线上协作】{where}\n{link}"


# --- rate limiting -----------------------------------------------------------


class _Limiter:
    """≤``per_minute`` pushes per rolling minute, per recipient (§4 决策 4).

    A rolling window rather than ``common.token_bucket``: that bucket starts with
    zero tokens, so its first send waits ``60 / tpm`` seconds (6s at the default)
    or is dropped outright — either way the first invitation, which is the one
    notification that must arrive promptly, is the casualty. The window keeps the
    documented ceiling (10/minute, excess folded away) without delaying or losing
    the burst that a "拉到 3 个人" action legitimately produces.
    """

    def __init__(self, per_minute: int = RATE_PER_MINUTE,
                 window_ms: int = 60 * 1000):
        self.per_minute = max(1, int(per_minute))
        self.window_ms = window_ms
        self._hits: "deque[int]" = deque()
        self._lock = threading.Lock()

    def allow(self, now: Optional[int] = None) -> bool:
        stamp = now if now is not None else int(time.time() * 1000)
        with self._lock:
            while self._hits and stamp - self._hits[0] > self.window_ms:
                self._hits.popleft()
            if len(self._hits) >= self.per_minute:
                return False
            self._hits.append(stamp)
            return True

    def close(self) -> None:                       # symmetry with TokenBucket
        with self._lock:
            self._hits.clear()


def _limiter(target: str):
    with _bucket_lock:
        limiter = _buckets.get(target)
        if limiter is None:
            limiter = _Limiter(RATE_PER_MINUTE)
            _buckets[target] = limiter
        return limiter


def reset_rate_limits() -> None:
    """Drop the limiters (tests, and a config change)."""
    with _bucket_lock:
        for limiter in _buckets.values():
            try:
                limiter.close()
            except Exception:                      # pragma: no cover - defensive
                pass
        _buckets.clear()


# --- sender ------------------------------------------------------------------


def register_sender(fn: Optional[Callable[..., None]]) -> None:
    """Install the transport (tests inject a recorder)."""
    global _sender
    with _sender_lock:
        _sender = fn


def _default_sender(target: str, text: str) -> None:
    """Send one text through the WeCom app channel (企微应用消息).

    Imported here rather than at module scope: the channel pulls in the whole
    messaging stack, and the collaboration rules should be importable without it
    (tests, and any deployment that only wants the page side).
    """
    from channel.wechatcom.wechatcomapp_channel import WechatComAppChannel

    channel = WechatComAppChannel()
    channel.client.message.send_text(channel.agent_id, target, text)


def _get_sender() -> Callable[..., None]:
    with _sender_lock:
        return _sender or _default_sender


# --- claiming and sending ----------------------------------------------------


def idempotency_key(kind: str, object_id: str, target: str) -> str:
    """``{事件类型}:{业务对象id}:{收件人}`` — the shape §9 promises."""
    return f"{kind}:{object_id}:{target}"


def claim(kind: str, payload: Dict[str, Any], target: str) -> Optional[str]:
    """Reserve the right to send; ``None`` when it was already sent.

    Committed before the send, so the sequence "claim → crash" can lose one push
    while "send → crash" cannot duplicate one. That is the right way round for a
    system whose source of truth is the page (§9).
    """
    object_id = payload.get("node_id") or ""
    if kind == "task.assigned" or kind == "task.escalate":
        object_id = payload.get("task_id") or payload.get("node_id") or ""
    elif kind == "mention":
        object_id = payload.get("message_id") or payload.get("node_id") or ""
    key = idempotency_key(kind, object_id, target)
    if store.claim_notification(key, payload.get("flow_id") or "", kind, target,
                                node_id=payload.get("node_id") or ""):
        _stats["claimed"] += 1
        return key
    _stats["skipped"] += 1
    return None


def dispatch(kind: str, **payload: Any) -> List[str]:
    """Business event → queued pushes. Returns the claimed keys (for logging/tests).

    Phase-1 gate first: anything outside the four kinds is dropped silently,
    because phase 2 will re-use this same funnel. Self-notifications are dropped
    too — being told about your own action is noise (§10#82).
    """
    if kind not in PHASE1_KINDS or not enabled():
        return []
    actor = payload.get("actor") or ""
    targets = [t for t in dict.fromkeys(payload.get("userids") or []) if t and t != actor]
    if not targets:
        return []
    if not payload.get("actor_name") and actor:
        payload["actor_name"] = _member_name(payload.get("flow_id") or "", actor)
    claimed: List[str] = []
    for target in targets:
        key = claim(kind, payload, target)
        if not key:
            continue
        item = {"key": key, "kind": kind, "target": target, "payload": dict(payload)}
        try:
            _queue.put_nowait(item)
            claimed.append(key)
        except queue.Full:                          # pragma: no cover - overload
            _stats["failed"] += 1
            store.mark_notification(key, "failed", "queue full")
            logger.warning("collab: notification queue full, dropped %s", key)
    _ensure_worker()
    return claimed


def dispatch_scan(items: Iterable[Dict[str, Any]]) -> List[str]:
    """The SLA sweep's results → pushes (only the escalated ones, phase 1).

    Reminders (临期 / 逾期 / 未设处理时限) are phase 2: the sweep still sets their
    dedup bits, so switching them on later does not require replaying anything.
    """
    keys: List[str] = []
    for item in items:
        if item.get("kind") != "task.escalate":
            continue
        payload = {
            "flow_id": item.get("flow_id") or "",
            "node_id": item.get("node_id") or "",
            "task_id": item.get("task_id") or "",
            # 升级的发起者是**系统**：把「发起人」写成 actor 会被"不推给自己"的
            # 规则挡掉 —— 而发起人恰恰就是这条通知的收件人（§13.9）。
            "actor": "system",
            "actor_name": "系统",
            "overdue_ms": item.get("overdue_ms") or 0,
            "assignee": (item.get("userids") or [""])[0],
        }
        task = store.get_task(item.get("task_id") or "")
        if task:
            payload["assignee"] = task["userid"]
            payload["assignee_name"] = _member_name(payload["flow_id"], task["userid"])
        keys.extend(dispatch("task.escalate", userids=item.get("userids") or [],
                            **payload))
    return keys


def _member_name(flow_id: str, userid: str) -> str:
    for member in store.list_flow_members(flow_id):
        if member["userid"] == userid:
            return member["name"] or userid
    return userid


# --- the worker --------------------------------------------------------------


def _ensure_worker() -> None:
    global _worker
    if _worker and _worker.is_alive():
        return
    with _worker_lock:
        if _worker and _worker.is_alive():
            return
        _worker = threading.Thread(target=_run, name="collab-notify", daemon=True)
        _worker.start()


def _run() -> None:
    """Drain the queue forever, surviving anything.

    A notification thread that can die takes the whole push channel with it
    silently — a bad payload, a swapped queue object or a transport bug would
    stop every future notification while the app looks healthy. So nothing here
    is allowed to escape the loop.
    """
    while True:
        try:
            item = _queue.get()
        except Exception:                           # pragma: no cover - defensive
            logger.exception("collab: notification queue unavailable")
            time.sleep(0.05)
            continue
        try:
            _deliver(item)
        except Exception:                           # pragma: no cover - defensive
            logger.exception("collab: unexpected notification failure")
        finally:
            try:
                _queue.task_done()
            except Exception:                       # pragma: no cover - defensive
                pass
            if _queue.empty():
                # Idle → release the database handle. A background thread sitting
                # on a connection keeps collab.db locked for the whole process
                # life, which on Windows blocks moving or cleaning up the data
                # directory (see store.close_thread).
                try:
                    store.close_thread()
                except Exception:                   # pragma: no cover - defensive
                    pass


def _deliver(item: Dict[str, Any]) -> None:
    """Rate-limit, send, record the outcome. Never raises, never retries."""
    kind, target, payload = item["kind"], item["target"], item["payload"]
    key = item["key"]
    if not _limiter(target).allow():
        _stats["rate_limited"] += 1
        store.mark_notification(key, "failed", "rate limited")
        logger.info("collab: rate limited %s -> %s", kind, target)
        return
    text = build_text(kind, payload, target)
    try:
        _get_sender()(target, text)
    except Exception as exc:                        # pragma: no cover - transport
        _stats["failed"] += 1
        store.mark_notification(key, "failed", f"{type(exc).__name__}: {exc}")
        logger.error("collab: push failed %s -> %s: %s", kind, target, exc)
        return
    _stats["sent"] += 1
    store.mark_notification(key, "sent", "")


def flush(timeout: float = 5.0) -> bool:
    """Wait until the queue drains (tests, and graceful shutdown)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _queue.empty():
            time.sleep(0.01)                        # let the worker finish a claim
            if _queue.empty():
                return True
        time.sleep(0.01)
    return False


def stats() -> Dict[str, int]:
    return dict(_stats)


def reset_for_tests() -> None:
    """Clear queue, sender, buckets and counters (tests only)."""
    while not _queue.empty():
        try:
            _queue.get_nowait()
            _queue.task_done()
        except queue.Empty:                         # pragma: no cover
            break
    reset_rate_limits()
    register_sender(None)
    for key in _stats:
        _stats[key] = 0
