"""SLA 扫描（方案 T30 / E12）：75% 提醒 → 超时提醒并加发起人 → 200% 升级管理员。

没有独立调度器，扫描挂在读路径上（详情 / 列表 / 启动自检），55 秒节流，代价是
一次 ``ecn_nodes`` 全表扫——表最多几千行，可控。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from common.log import logger

from agent.ecn_approval import notify as ecn_notify
from agent.ecn_approval import store
from config import conf

_lock = False
_last_run = 0.0
_INTERVAL = 55.0


def _parse(stamp: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(stamp or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _stage(now: datetime, started: Optional[datetime],
           due: Optional[datetime]) -> int:
    if started is None or due is None or due <= started:
        return 0
    total = (due - started).total_seconds()
    elapsed = (now - started).total_seconds()
    ratio = elapsed / total if total > 0 else 0
    if ratio >= 2:
        return 3
    if ratio >= 1:
        return 2
    if ratio >= 0.75:
        return 1
    return 0


def _admin_userids() -> list:
    return [str(u) for u in (conf().get("ecn_admin_userids") or []) if str(u).strip()]


def scan(force: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Advance ``remind_stage`` on overdue nodes and ping the next audience."""
    global _lock, _last_run
    if not conf().get("ecn_sla_remind", True):
        return {"scanned": 0}
    current = now or datetime.now()
    if not force and (_lock or (time.time() - _last_run) < _INTERVAL):
        return {"scanned": 0}
    _lock = True
    try:
        _last_run = time.time()
        sent = 0
        with store.transaction() as conn:
            nodes = store.rows(
                conn, "SELECT n.*, i.no AS inst_no, i.starter AS starter,"
                      " MIN(t.due_at) AS due_at"
                      " FROM ecn_nodes n"
                      " JOIN ecn_instances i ON i.id = n.instance_id"
                      " LEFT JOIN ecn_tasks t ON t.node_id = n.id AND t.status = 'open'"
                      " WHERE n.status IN ('doing', 'blocked') AND n.remind_stage < 3"
                      " GROUP BY n.id")
            for node in nodes:
                if node.get("status") != "doing":
                    continue
                stage = _stage(current, _parse(node.get("started_at")),
                               _parse(node.get("due_at")))
                if stage <= int(node.get("remind_stage") or 0):
                    continue
                assignees = store.loads(node.get("assignees"), [])
                watchers = store.loads(node.get("watchers"), [])
                if stage == 1:
                    users = assignees + watchers
                    title = f"ECN 即将超时：{node['inst_no']}"
                elif stage == 2:
                    users = assignees + watchers + [node.get("starter")]
                    title = f"ECN 已超时：{node['inst_no']}"
                else:
                    users = assignees + watchers + [node.get("starter")] + _admin_userids()
                    title = f"ECN 严重超时（200%）：{node['inst_no']}"
                body = f"「{node['title']}」截止 {node['due_at']}"
                for userid in dict.fromkeys([u for u in users if u]):
                    if not store.claim_notification(
                            conn, node["instance_id"], node["node_key"],
                            f"sla{stage}", userid):
                        continue
                    store.push_notice(conn, userid, title=title, body=body,
                                      group_key="system", kind="sla",
                                      instance_id=node["instance_id"],
                                      detail_url=f"/ecn?no={node['inst_no']}&view=form")
                    ecn_notify.push_many([userid], title, body, node["inst_no"])
                    sent += 1
                store.set_node(conn, node["instance_id"], node["node_key"],
                               remind_stage=stage)
        if sent:
            logger.info("ecn: SLA sweep sent %s notification(s)", sent)
        return {"scanned": len(nodes), "sent": sent}
    finally:
        _lock = False
