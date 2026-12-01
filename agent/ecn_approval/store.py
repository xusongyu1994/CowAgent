"""Storage layer for ECN approvals: one SQLite file, sixteen tables.

Independent database (``~/CowECNFiles/ecn/ecn.db``) on purpose: ECN and the legacy
module must not share a write lock, a backup window or a corruption blast radius.

The schema follows 方案 §6 verbatim (v1.1 columns folded into ``CREATE TABLE`` so a
fresh install and an upgraded one converge). Only this module knows SQL; the
engine composes the calls below inside one transaction.
"""

from __future__ import annotations

import json
import random
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from common import state_dir
from common.log import logger

from agent.ecn_approval import bootstrap
from agent.ecn_approval.errors import Disabled

# --- connection ---------------------------------------------------------------

_local = threading.local()
_write_locks: Dict[str, threading.RLock] = {}
_write_locks_guard = threading.Lock()
_txn_depth = threading.local()
_all_conns: Dict[int, Dict[str, sqlite3.Connection]] = {}
_all_conns_lock = threading.Lock()

_BEGIN_RETRIES = 3


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def today() -> str:
    return datetime.now().strftime("%Y%m%d")


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def _db_key(path=None) -> str:
    return str(Path(path) if path is not None else state_dir.ecn_db(ensure=True))


def _write_lock(key: str) -> threading.RLock:
    with _write_locks_guard:
        return _write_locks.setdefault(key, threading.RLock())


def connection(path=None) -> sqlite3.Connection:
    if bootstrap.disabled():
        raise Disabled("ECN 在本实例未启用：另一个进程正在使用 ECN 数据（单实例锁）。")
    key = _db_key(path)
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    conn = conns.get(key)
    if conn is None:
        Path(key).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(key, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conns[key] = conn
        with _all_conns_lock:
            _all_conns.setdefault(threading.get_ident(), {})[key] = conn
        init_schema(conn)
    return conn


def close_all() -> None:
    with _all_conns_lock:
        groups = list(_all_conns.values())
        _all_conns.clear()
    for conns in groups:
        for conn in conns.values():
            try:
                conn.close()
            except sqlite3.Error:                   # pragma: no cover
                pass
    _local.conns = {}


def close_thread() -> None:
    ident = threading.get_ident()
    for conn in (getattr(_local, "conns", None) or {}).values():
        try:
            conn.close()
        except sqlite3.Error:                       # pragma: no cover
            pass
    _local.conns = {}
    with _all_conns_lock:
        _all_conns.pop(ident, None)


def _begin_immediate(conn: sqlite3.Connection) -> None:
    for attempt in range(_BEGIN_RETRIES):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt == _BEGIN_RETRIES - 1:
                logger.error("ecn: database still locked after %s attempts: %s",
                             _BEGIN_RETRIES, exc)
                raise
            time.sleep(0.05 * (attempt + 1) + random.random() * 0.05)


@contextmanager
def transaction(path=None):
    """Serialise writers in-process and hold a SQLite write lock for the block.

    Nested calls join the outer transaction: the engine composes
    "node done + tasks closed + notice + event" without caring about depth.
    """
    if bootstrap.disabled() or bootstrap.read_only():
        raise Disabled(bootstrap.message() or "ECN 当前只读，无法修改。")
    conn = connection(path)
    key = _db_key(path)
    depth = getattr(_txn_depth, "depth", None)
    if depth is None:
        depth = _txn_depth.depth = {}
    if depth.get(key, 0) > 0:
        depth[key] += 1
        try:
            yield conn
        finally:
            depth[key] -= 1
        return
    with _write_lock(key):
        _begin_immediate(conn)
        depth[key] = 1
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            depth[key] = 0


# --- schema -------------------------------------------------------------------

_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS ecn_templates (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
        category TEXT DEFAULT '', summary TEXT DEFAULT '',
        stage_count INTEGER DEFAULT 0, lane_count INTEGER DEFAULT 0,
        node_count INTEGER DEFAULT 0, approval_count INTEGER DEFAULT 0,
        field_count INTEGER DEFAULT 0, schema_json TEXT NOT NULL,
        file_mtime REAL DEFAULT 0, enabled INTEGER DEFAULT 1,
        updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ecn_pdf_templates (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, file_id TEXT NOT NULL,
        field_map TEXT NOT NULL DEFAULT '{}', is_default INTEGER DEFAULT 0,
        enabled INTEGER DEFAULT 1, uploaded_by TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ecn_instances (
        id TEXT PRIMARY KEY, no TEXT UNIQUE NOT NULL,
        template_id TEXT NOT NULL, template_version TEXT NOT NULL,
        title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'doing',
        form_data TEXT NOT NULL DEFAULT '{}', starter TEXT NOT NULL,
        starter_dept TEXT DEFAULT '', source TEXT DEFAULT '',
        current_node TEXT DEFAULT '', stage_seq INTEGER DEFAULT 1,
        rework_count INTEGER DEFAULT 0, restart_of TEXT DEFAULT '',
        restarted_as TEXT DEFAULT '', terminated INTEGER DEFAULT 0,
        due_at TEXT DEFAULT '', priority TEXT DEFAULT 'normal',
        last_reminded_stage INTEGER DEFAULT 0,
        finished_at TEXT DEFAULT '', created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, version INTEGER DEFAULT 1)""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_inst_status ON ecn_instances(status, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ecn_inst_starter ON ecn_instances(starter, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS ecn_nodes (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_key TEXT NOT NULL,
        type TEXT NOT NULL, title TEXT NOT NULL, stage_key TEXT DEFAULT '',
        lane TEXT DEFAULT '', row_index INTEGER DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending', policy TEXT DEFAULT '',
        assignees TEXT DEFAULT '[]', watchers TEXT DEFAULT '[]',
        decided_by TEXT DEFAULT '', opinion TEXT DEFAULT '',
        node_data TEXT DEFAULT '{}', started_at TEXT DEFAULT '',
        decided_at TEXT DEFAULT '', sla_hours INTEGER DEFAULT 0,
        remind_stage INTEGER DEFAULT 0, rework_count INTEGER DEFAULT 0,
        UNIQUE(instance_id, node_key))""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_nodes_inst ON ecn_nodes(instance_id, row_index)",
    """CREATE TABLE IF NOT EXISTS ecn_tasks (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_id TEXT NOT NULL,
        userid TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
        closed_reason TEXT DEFAULT '', created_at TEXT NOT NULL,
        handled_at TEXT DEFAULT '', due_at TEXT DEFAULT '',
        remind_stage INTEGER DEFAULT 0, UNIQUE(node_id, userid))""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_tasks_user ON ecn_tasks(userid, status, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS ecn_actions (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_key TEXT NOT NULL,
        action TEXT NOT NULL, actor TEXT NOT NULL, target TEXT DEFAULT '',
        opinion TEXT DEFAULT '', detail TEXT DEFAULT '{}',
        visibility TEXT DEFAULT 'all', created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_actions_inst ON ecn_actions(instance_id, created_at)",
    """CREATE TABLE IF NOT EXISTS ecn_cc (
        instance_id TEXT NOT NULL, userid TEXT NOT NULL, node_key TEXT DEFAULT '',
        source TEXT DEFAULT 'cc', read_at TEXT DEFAULT '', created_at TEXT NOT NULL,
        PRIMARY KEY(instance_id, userid))""",
    """CREATE TABLE IF NOT EXISTS ecn_comments (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_key TEXT DEFAULT '',
        author TEXT NOT NULL, body TEXT NOT NULL, mentions TEXT DEFAULT '[]',
        files TEXT DEFAULT '[]', created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ecn_files (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_key TEXT DEFAULT '',
        field_key TEXT DEFAULT '', name TEXT NOT NULL, path TEXT NOT NULL,
        size INTEGER DEFAULT 0, mime TEXT DEFAULT '', uploader TEXT NOT NULL,
        created_at TEXT NOT NULL, sha256 TEXT DEFAULT '',
        trashed_at TEXT DEFAULT '', preview_kind TEXT DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_files_inst ON ecn_files(instance_id, node_key)",
    """CREATE TABLE IF NOT EXISTS ecn_events (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, action TEXT NOT NULL,
        node_key TEXT DEFAULT '', actor TEXT DEFAULT '',
        detail TEXT DEFAULT '{}', created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ecn_notifications (
        instance_id TEXT NOT NULL, node_key TEXT DEFAULT '', kind TEXT NOT NULL,
        userid TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(instance_id, node_key, kind, userid))""",
    """CREATE TABLE IF NOT EXISTS ecn_seq (
        day TEXT PRIMARY KEY, seq INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS ecn_drafts (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, template_id TEXT NOT NULL,
        form_data TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, UNIQUE(owner, template_id))""",
    """CREATE TABLE IF NOT EXISTS ecn_field_changes (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_key TEXT DEFAULT '',
        field_key TEXT NOT NULL, old_value TEXT DEFAULT '',
        new_value TEXT DEFAULT '', actor TEXT NOT NULL, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_fc_inst ON ecn_field_changes(instance_id, created_at)",
    """CREATE TABLE IF NOT EXISTS ecn_notices (
        id TEXT PRIMARY KEY, userid TEXT NOT NULL, instance_id TEXT DEFAULT '',
        group_key TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
        body TEXT DEFAULT '', detail_url TEXT DEFAULT '', read_at TEXT DEFAULT '',
        created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_ecn_notices_user ON ecn_notices(userid, read_at, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS ecn_assignments (
        id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, node_key TEXT NOT NULL,
        old_users TEXT DEFAULT '[]', new_users TEXT NOT NULL,
        reason TEXT DEFAULT '', actor TEXT NOT NULL, created_at TEXT NOT NULL)""",
]

TABLES = (
    "ecn_templates", "ecn_pdf_templates", "ecn_instances", "ecn_nodes",
    "ecn_tasks", "ecn_actions", "ecn_cc", "ecn_comments", "ecn_files",
    "ecn_events", "ecn_notifications", "ecn_seq", "ecn_drafts",
    "ecn_field_changes", "ecn_notices", "ecn_assignments",
)


def init_schema(target=None) -> None:
    conn = target if isinstance(target, sqlite3.Connection) else connection(target)
    for statement in _SCHEMA:
        conn.execute(statement)


# --- helpers ------------------------------------------------------------------


def rows(conn, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def row(conn, sql: str, params: Sequence = ()) -> Optional[Dict[str, Any]]:
    got = conn.execute(sql, params).fetchone()
    return dict(got) if got else None


def loads(raw: Any, default: Any):
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def next_no(conn, prefix: str = "ECN") -> str:
    """``ECN-YYYYMMDD-NNN`` in the caller's transaction (no gaps on rollback)."""
    day = today()
    conn.execute(
        "INSERT INTO ecn_seq(day, seq) VALUES(?, 1) "
        "ON CONFLICT(day) DO UPDATE SET seq = seq + 1", (day,),
    )
    got = row(conn, "SELECT seq FROM ecn_seq WHERE day = ?", (day,))
    seq = int((got or {}).get("seq") or 1)
    return f"{prefix}-{day}-{seq:03d}"


# --- templates ----------------------------------------------------------------


def upsert_template(conn, data: Dict[str, Any], summary: Dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO ecn_templates(id, name, version, category, summary,
             stage_count, lane_count, node_count, approval_count, field_count,
             schema_json, file_mtime, enabled, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name, version=excluded.version,
             category=excluded.category, summary=excluded.summary,
             stage_count=excluded.stage_count, lane_count=excluded.lane_count,
             node_count=excluded.node_count, approval_count=excluded.approval_count,
             field_count=excluded.field_count, schema_json=excluded.schema_json,
             file_mtime=excluded.file_mtime, updated_at=excluded.updated_at""",
        (
            data.get("id") or "ecn", data.get("name") or "ECN",
            data.get("version") or "1.0.0", data.get("category") or "",
            data.get("summary") or "", summary.get("stages") or 0,
            summary.get("lanes") or 0, summary.get("nodes") or 0,
            summary.get("approvals") or 0, summary.get("fields") or 0,
            dumps(data), float(data.get("_mtime") or 0), now_iso(),
        ),
    )


# --- instances / nodes --------------------------------------------------------


def get_instance(conn, no: str, *, with_nodes: bool = False) -> Optional[Dict[str, Any]]:
    inst = row(conn, "SELECT * FROM ecn_instances WHERE no = ?", (no,))
    if inst is None:
        inst = row(conn, "SELECT * FROM ecn_instances WHERE id = ?", (no,))
    if inst and with_nodes:
        inst["nodes"] = rows(
            conn, "SELECT * FROM ecn_nodes WHERE instance_id = ? ORDER BY row_index, rowid",
            (inst["id"],),
        )
    return inst


def get_node(conn, instance_id: str, node_key: str) -> Optional[Dict[str, Any]]:
    return row(conn, "SELECT * FROM ecn_nodes WHERE instance_id = ? AND node_key = ?",
               (instance_id, node_key))


def set_instance_status(conn, instance_id: str, status: str, **extra) -> None:
    sets = ["status = ?", "updated_at = ?"]
    params: List[Any] = [status, now_iso()]
    for key, value in extra.items():
        sets.append(f"{key} = ?")
        params.append(value)
    params.append(instance_id)
    conn.execute(f"UPDATE ecn_instances SET {', '.join(sets)} WHERE id = ?", params)


def set_node(conn, instance_id: str, node_key: str, **fields) -> None:
    if not fields:
        return
    keys = list(fields)
    sql = "UPDATE ecn_nodes SET " + ", ".join(f"{k} = ?" for k in keys) + \
          " WHERE instance_id = ? AND node_key = ?"
    conn.execute(sql, [fields[k] for k in keys] + [instance_id, node_key])


# --- tasks --------------------------------------------------------------------


def open_tasks(conn, instance_id: str, node_key: str) -> List[Dict[str, Any]]:
    return rows(
        conn, """SELECT t.* FROM ecn_tasks t JOIN ecn_nodes n ON n.id = t.node_id
                 WHERE t.instance_id = ? AND n.node_key = ? AND t.status = 'open'""",
        (instance_id, node_key),
    )


def create_tasks(conn, instance_id: str, node: Dict[str, Any],
                 assignees: Sequence[str], due_at: str = "", *,
                 reopen_done: bool = False) -> None:
    """Create/reopen tasks without destroying a vote that is still valid.

    Reassignment must not silently reset an existing 同意 — only ``return_to``
    (rework) explicitly asks for ``reopen_done=True``. A task that was *closed*
    (removed by 改派/退回) does reopen when the person is added back.
    """
    for uid in assignees:
        conn.execute(
            """INSERT INTO ecn_tasks(id, instance_id, node_id, userid, status,
                 closed_reason, created_at, handled_at, due_at)
               VALUES(?,?,?,?, 'open', '', ?, '', ?)
               ON CONFLICT(node_id, userid) DO UPDATE SET
                 status = CASE
                   WHEN ecn_tasks.status = 'done' AND ? = 0 THEN 'done'
                   ELSE 'open' END,
                 closed_reason = CASE
                   WHEN ecn_tasks.status = 'done' AND ? = 0 THEN ecn_tasks.closed_reason
                   ELSE '' END,
                 handled_at = CASE
                   WHEN ecn_tasks.status = 'done' AND ? = 0 THEN ecn_tasks.handled_at
                   ELSE '' END,
                 due_at = excluded.due_at""",
            (new_id("tk"), instance_id, node["id"], uid, now_iso(), due_at,
             1 if reopen_done else 0, 1 if reopen_done else 0,
             1 if reopen_done else 0),
        )


def close_task_for(conn, node_id: str, userid: str, reason: str) -> None:
    """Close one user's task (转交) without touching the other votes."""
    conn.execute(
        "UPDATE ecn_tasks SET status = 'closed', closed_reason = ?, handled_at = ?"
        " WHERE node_id = ? AND userid = ? AND status = 'open'",
        (reason, now_iso(), node_id, userid),
    )


def close_tasks(conn, node_id: str, reason: str, *, keep: Sequence[str] = ()) -> None:
    keep_set = set(keep or ())
    for task in rows(conn, "SELECT * FROM ecn_tasks WHERE node_id = ? AND status = 'open'",
                     (node_id,)):
        if task["userid"] in keep_set:
            continue
        conn.execute(
            "UPDATE ecn_tasks SET status = 'closed', closed_reason = ?, handled_at = ? WHERE id = ?",
            (reason, now_iso(), task["id"]),
        )


def complete_task(conn, node_id: str, userid: str) -> None:
    conn.execute(
        "UPDATE ecn_tasks SET status = 'done', handled_at = ? WHERE node_id = ? AND userid = ?",
        (now_iso(), node_id, userid),
    )


def user_tasks(conn, userid: str) -> List[Dict[str, Any]]:
    return rows(
        conn, """SELECT t.*, i.no, i.title, i.status AS instance_status,
                        n.node_key, n.title AS node_title, n.type AS node_type
                 FROM ecn_tasks t
                 JOIN ecn_instances i ON i.id = t.instance_id
                 JOIN ecn_nodes n ON n.id = t.node_id
                 WHERE t.userid = ? AND t.status = 'open'
                 ORDER BY t.created_at DESC""",
        (userid,),
    )


# --- actions / events ---------------------------------------------------------


def add_action(conn, instance_id: str, node_key: str, action: str, actor: str,
               *, target: str = "", opinion: str = "", detail: Any = None) -> str:
    aid = new_id("ac")
    conn.execute(
        """INSERT INTO ecn_actions(id, instance_id, node_key, action, actor,
             target, opinion, detail, created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
        (aid, instance_id, node_key, action, actor, target, opinion,
         dumps(detail or {}), now_iso()),
    )
    return aid


def add_event(conn, instance_id: str, action: str, *, node_key: str = "",
              actor: str = "", detail: Any = None) -> None:
    conn.execute(
        "INSERT INTO ecn_events(id, instance_id, action, node_key, actor, detail, created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (new_id("ev"), instance_id, action, node_key, actor, dumps(detail or {}), now_iso()),
    )


def list_actions(conn, instance_id: str) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_actions WHERE instance_id = ? ORDER BY created_at, rowid",
                (instance_id,))


def list_events(conn, instance_id: str) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_events WHERE instance_id = ? ORDER BY created_at, rowid",
                (instance_id,))


# --- cc / notices / files -----------------------------------------------------


def add_cc(conn, instance_id: str, userid: str, *, node_key: str = "",
           source: str = "cc") -> bool:
    if not userid:
        return False
    cur = conn.execute(
        """INSERT INTO ecn_cc(instance_id, userid, node_key, source, read_at, created_at)
           VALUES(?,?,?,?, '', ?) ON CONFLICT(instance_id, userid) DO NOTHING""",
        (instance_id, userid, node_key, source, now_iso()),
    )
    return cur.rowcount > 0


def list_cc(conn, instance_id: str) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_cc WHERE instance_id = ? ORDER BY created_at",
                (instance_id,))


def mark_cc_read(conn, instance_id: str, userid: str) -> None:
    conn.execute("UPDATE ecn_cc SET read_at = ? WHERE instance_id = ? AND userid = ? AND read_at = ''",
                 (now_iso(), instance_id, userid))


def push_notice(conn, userid: str, *, title: str, body: str = "",
                group_key: str = "todo", kind: str = "assigned",
                instance_id: str = "", detail_url: str = "") -> None:
    conn.execute(
        """INSERT INTO ecn_notices(id, userid, instance_id, group_key, kind,
             title, body, detail_url, read_at, created_at)
           VALUES(?,?,?,?,?,?,?,?, '', ?)""",
        (new_id("nt"), userid, instance_id, group_key, kind, title, body, detail_url, now_iso()),
    )


def claim_notification(conn, instance_id: str, node_key: str, kind: str, userid: str) -> bool:
    """Insert the idempotency row; False means already sent (方案 §10)."""
    cur = conn.execute(
        """INSERT INTO ecn_notifications(instance_id, node_key, kind, userid, created_at)
           VALUES(?,?,?,?,?) ON CONFLICT(instance_id, node_key, kind, userid) DO NOTHING""",
        (instance_id, node_key, kind, userid, now_iso()),
    )
    return cur.rowcount > 0


def list_notices(conn, userid: str, *, limit: int = 50, offset: int = 0,
                 group_key: str = "", unread_only: bool = False) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM ecn_notices WHERE userid = ?"
    params: List[Any] = [userid]
    if group_key:
        sql += " AND group_key = ?"
        params.append(group_key)
    if unread_only:
        sql += " AND read_at = ''"
    params.extend([int(limit), int(offset)])
    return rows(conn, sql + " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                params)


def notice_counts(conn, userid: str) -> Dict[str, int]:
    """Two badges (方案 §10)：待办通知 / 系统通知，各自未读数 + 总未读。"""
    got = rows(conn, "SELECT group_key, COUNT(*) AS n FROM ecn_notices"
                     " WHERE userid = ? AND read_at = '' GROUP BY group_key", (userid,))
    out = {str(r["group_key"]): int(r["n"]) for r in got}
    out["total"] = sum(out.values())
    return out


def unread_notices(conn, userid: str) -> int:
    got = row(conn, "SELECT COUNT(*) AS n FROM ecn_notices WHERE userid = ? AND read_at = ''",
              (userid,))
    return int((got or {}).get("n") or 0)


def read_notices(conn, userid: str, ids: Sequence[str] = ()) -> int:
    if ids:
        marks = ",".join("?" for _ in ids)
        cur = conn.execute(
            f"UPDATE ecn_notices SET read_at = ? WHERE userid = ? AND read_at = '' AND id IN ({marks})",
            [now_iso(), userid, *ids],
        )
    else:
        cur = conn.execute("UPDATE ecn_notices SET read_at = ? WHERE userid = ? AND read_at = ''",
                           (now_iso(), userid))
    return cur.rowcount


def add_field_changes(conn, instance_id: str, node_key: str, actor: str,
                      changes: Sequence[Dict[str, Any]]) -> None:
    for change in changes:
        conn.execute(
            """INSERT INTO ecn_field_changes(id, instance_id, node_key, field_key,
                 old_value, new_value, actor, created_at) VALUES(?,?,?,?,?,?,?,?)""",
            (new_id("fc"), instance_id, node_key, change["field_key"],
             str(change.get("old") or ""), str(change.get("new") or ""), actor, now_iso()),
        )


def update_form_data(conn, instance_id: str, form: Dict[str, Any]) -> None:
    conn.execute("UPDATE ecn_instances SET form_data = ?, updated_at = ? WHERE id = ?",
                 (dumps(form), now_iso(), instance_id))


def list_field_changes(conn, instance_id: str, *, limit: int = 100,
                       offset: int = 0) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_field_changes WHERE instance_id = ?"
                      " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
                (instance_id, int(limit), int(offset)))


def count_field_changes(conn, instance_id: str) -> int:
    got = row(conn, "SELECT COUNT(*) AS n FROM ecn_field_changes WHERE instance_id = ?",
              (instance_id,))
    return int((got or {}).get("n") or 0)


def add_assignment(conn, instance_id: str, node_key: str, old_users: Sequence[str],
                   new_users: Sequence[str], reason: str, actor: str) -> None:
    conn.execute(
        """INSERT INTO ecn_assignments(id, instance_id, node_key, old_users,
             new_users, reason, actor, created_at) VALUES(?,?,?,?,?,?,?,?)""",
        (new_id("as"), instance_id, node_key, dumps(list(old_users)),
         dumps(list(new_users)), reason, actor, now_iso()),
    )


# --- drafts / comments / PDF templates -----------------------------------------


def save_draft(conn, owner: str, template_id: str, form_data: Dict[str, Any]) -> str:
    """One draft per (owner, template) — autosave overwrites, T13."""
    existing = row(conn, "SELECT id FROM ecn_drafts WHERE owner = ? AND template_id = ?",
                   (owner, template_id))
    if existing:
        conn.execute("UPDATE ecn_drafts SET form_data = ?, updated_at = ? WHERE id = ?",
                     (dumps(form_data), now_iso(), existing["id"]))
        return existing["id"]
    draft_id = new_id("dr")
    conn.execute(
        "INSERT INTO ecn_drafts(id, owner, template_id, form_data, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?)",
        (draft_id, owner, template_id, dumps(form_data), now_iso(), now_iso()),
    )
    return draft_id


def list_drafts(conn, owner: str) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_drafts WHERE owner = ? ORDER BY updated_at DESC",
                (owner,))


def delete_draft(conn, owner: str, draft_id: str) -> bool:
    cur = conn.execute("DELETE FROM ecn_drafts WHERE id = ? AND owner = ?", (draft_id, owner))
    return cur.rowcount > 0


def add_comment(conn, instance_id: str, node_key: str, author: str, body: str,
                mentions: Sequence[str] = (), files: Sequence[str] = ()) -> str:
    cid = new_id("cm")
    conn.execute(
        "INSERT INTO ecn_comments(id, instance_id, node_key, author, body, mentions,"
        " files, created_at) VALUES(?,?,?,?,?,?,?,?)",
        (cid, instance_id, node_key, author, body, dumps(list(mentions)),
         dumps(list(files)), now_iso()),
    )
    return cid


def list_comments(conn, instance_id: str, *, limit: int = 200) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_comments WHERE instance_id = ?"
                      " ORDER BY created_at, rowid LIMIT ?", (instance_id, int(limit)))


def add_pdf_template(conn, name: str, file_id: str, field_map: Dict[str, Any],
                     uploaded_by: str, is_default: int = 0) -> str:
    tid = new_id("pdf")
    if is_default:
        conn.execute("UPDATE ecn_pdf_templates SET is_default = 0")
    conn.execute(
        "INSERT INTO ecn_pdf_templates(id, name, file_id, field_map, is_default,"
        " enabled, uploaded_by, created_at) VALUES(?,?,?,?,?,1,?,?)",
        (tid, name, file_id, dumps(field_map or {}), 1 if is_default else 0,
         uploaded_by, now_iso()),
    )
    return tid


def list_pdf_templates(conn, *, enabled_only: bool = False) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM ecn_pdf_templates"
    if enabled_only:
        sql += " WHERE enabled = 1"
    return rows(conn, sql + " ORDER BY is_default DESC, created_at DESC")


def disable_pdf_template(conn, template_id: str) -> Optional[Dict[str, Any]]:
    current = row(conn, "SELECT * FROM ecn_pdf_templates WHERE id = ?", (template_id,))
    if current is None:
        return None
    conn.execute("UPDATE ecn_pdf_templates SET enabled = 0, is_default = 0 WHERE id = ?",
                 (template_id,))
    return row(conn, "SELECT * FROM ecn_pdf_templates WHERE id = ?", (template_id,))


def enable_pdf_template(conn, template_id: str) -> Optional[Dict[str, Any]]:
    """Re-enable a disabled template (停用是可逆的，误停不用重新上传)."""
    if row(conn, "SELECT id FROM ecn_pdf_templates WHERE id = ?", (template_id,)) is None:
        return None
    conn.execute("UPDATE ecn_pdf_templates SET enabled = 1 WHERE id = ?", (template_id,))
    return row(conn, "SELECT * FROM ecn_pdf_templates WHERE id = ?", (template_id,))


def set_default_pdf_template(conn, template_id: str) -> Optional[Dict[str, Any]]:
    if row(conn, "SELECT id FROM ecn_pdf_templates WHERE id = ?", (template_id,)) is None:
        return None
    conn.execute("UPDATE ecn_pdf_templates SET is_default = 0")
    conn.execute("UPDATE ecn_pdf_templates SET is_default = 1, enabled = 1 WHERE id = ?",
                 (template_id,))
    return row(conn, "SELECT * FROM ecn_pdf_templates WHERE id = ?", (template_id,))


def set_restarted_as(conn, instance_id: str, child_no: str) -> None:
    conn.execute("UPDATE ecn_instances SET restarted_as = ? WHERE id = ?",
                 (child_no, instance_id))


# --- attachments ---------------------------------------------------------------


def add_file(conn, *, instance_id: str, node_key: str, field_key: str, name: str,
             path: str, size: int, mime: str, uploader: str,
             sha256: str = "", preview_kind: str = "") -> str:
    """Insert one attachment row; the bytes are already in place (caller's job)."""
    fid = new_id("ecnf_")
    conn.execute(
        "INSERT INTO ecn_files (id, instance_id, node_key, field_key, name, path,"
        " size, mime, uploader, created_at, sha256, trashed_at, preview_kind)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,'',?)",
        (fid, instance_id, node_key or "", field_key or "", name, path,
         int(size or 0), mime or "", uploader, now_iso(), sha256 or "",
         preview_kind or ""),
    )
    return fid


def get_file(conn, file_id: str) -> Optional[Dict[str, Any]]:
    if not file_id:
        return None
    return row(conn, "SELECT * FROM ecn_files WHERE id = ?", (file_id,))


def list_files(conn, instance_id: str, *, trash: bool = False,
               node_key: str = "") -> List[Dict[str, Any]]:
    """Live attachments, or only the recycle bin (``trash=True``)."""
    sql = "SELECT * FROM ecn_files WHERE instance_id = ?"
    params: List[Any] = [instance_id]
    sql += " AND trashed_at != ''" if trash else " AND trashed_at = ''"
    if node_key:
        sql += " AND node_key = ?"
        params.append(node_key)
    return rows(conn, sql + " ORDER BY created_at, rowid", params)


def find_file_by_sha(conn, instance_id: str, sha256: str) -> Optional[Dict[str, Any]]:
    """Live attachment of *this* instance with that digest — the 秒传 hit.

    Scoped to one instance on purpose: cross-instance hits would share bytes and
    make the recycle-bin sweep delete a file another instance still references.
    """
    digest = (sha256 or "").strip().lower()
    if not digest:
        return None
    return row(conn, "SELECT * FROM ecn_files WHERE instance_id = ? AND sha256 = ?"
                     " AND trashed_at = '' ORDER BY rowid LIMIT 1",
               (instance_id, digest))


def count_files(conn, instance_id: str, node_key: str) -> int:
    """Live (not trashed) attachments under one node — the ``requires`` check."""
    got = row(conn, "SELECT COUNT(*) AS n FROM ecn_files WHERE instance_id = ?"
                    " AND node_key = ? AND trashed_at = ''", (instance_id, node_key))
    return int(got["n"]) if got else 0


def file_usage(conn, instance_id: str) -> int:
    """Bytes this instance occupies — the recycle bin included on purpose.

    Deleted-but-not-swept bytes still fill the disk, so counting only live rows
    would make the quota a bookkeeping number instead of a disk guarantee.
    """
    got = row(conn, "SELECT COALESCE(SUM(size), 0) AS total FROM ecn_files"
                    " WHERE instance_id = ?", (instance_id,))
    return int(got["total"]) if got else 0


def trash_file(conn, file_id: str) -> Optional[Dict[str, Any]]:
    """Soft delete: the row keeps its bytes until the retention sweep."""
    got = get_file(conn, file_id)
    if got is None or got.get("trashed_at"):
        return None
    conn.execute("UPDATE ecn_files SET trashed_at = ? WHERE id = ?",
                 (now_iso(), file_id))
    return get_file(conn, file_id)


def restore_file(conn, file_id: str) -> Optional[Dict[str, Any]]:
    got = get_file(conn, file_id)
    if got is None or not got.get("trashed_at"):
        return None
    conn.execute("UPDATE ecn_files SET trashed_at = '' WHERE id = ?", (file_id,))
    return get_file(conn, file_id)


def remove_file(conn, file_id: str) -> Optional[Dict[str, Any]]:
    """Hard-remove one row (upload rejected after the bytes landed)."""
    got = get_file(conn, file_id)
    if got is None:
        return None
    conn.execute("DELETE FROM ecn_files WHERE id = ?", (file_id,))
    return got


def purge_trashed_files(conn, cutoff_iso: str,
                        instance_id: str = "") -> List[Dict[str, Any]]:
    """Rows trashed at/before ``cutoff_iso``; returns them so the caller can unlink."""
    sql = "SELECT * FROM ecn_files WHERE trashed_at != '' AND trashed_at <= ?"
    params: List[Any] = [cutoff_iso]
    if instance_id:
        sql += " AND instance_id = ?"
        params.append(instance_id)
    found = rows(conn, sql, params)
    if found:
        conn.execute(
            "DELETE FROM ecn_files WHERE trashed_at != '' AND trashed_at <= ?"
            + (" AND instance_id = ?" if instance_id else ""),
            tuple(params),
        )
    return found


# --- listing ------------------------------------------------------------------


def get_instance_by_id(conn, instance_id: str) -> Optional[Dict[str, Any]]:
    if not instance_id:
        return None
    return row(conn, "SELECT * FROM ecn_instances WHERE id = ?", (instance_id,))


def list_instances(conn, *, limit: int = 200) -> List[Dict[str, Any]]:
    return rows(conn, "SELECT * FROM ecn_instances ORDER BY updated_at DESC LIMIT ?", (limit,))
