"""Storage layer for collaboration flows: one SQLite file, eleven tables.

Schema (all created here, so a fresh install and an upgraded one converge):

``flows`` / ``nodes`` / ``flow_members`` / ``node_members`` / ``messages`` /
``files`` / ``events`` / ``flow_reads``   (design doc §5.2)
``node_tasks`` / ``task_changes``         (§13.2 — "who owes what, by when")
``collab_notifications``                  (§9 — push idempotency keys)

Conventions follow the project's existing stores (``agent/memory/storage.py``):
one connection per thread per database file, WAL, an in-process write lock so two
threads cannot interleave a read-modify-write, and every multi-row change inside
an explicit transaction (``BEGIN IMMEDIATE``: the write lock is taken up front,
which is what makes the "resolve name then insert" loop safe).

Two rules the schema enforces rather than the code (§5.4 / §5.9):

- ``uq_files_display`` — one live ``display_name`` per ``(node_id, kind)``. Two
  users uploading 报价单.xlsx at the same time both compute ``报价单(2).xlsx``;
  only the index can settle it, so the insert retries (§5.4).
- ``uq_files_current`` — at most one "current conclusion" per node.

Timestamps are **epoch milliseconds** (``now_ms``): one unit for the whole module,
sub-second ordering inside a flow, and what the browser's ``Date`` wants.
"""

from __future__ import annotations

import json
import random
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from common import state_dir
from common.log import logger

from agent.collab import bootstrap
from agent.collab.errors import CollabError, Conflict, Disabled, NotVisible

FLOW_PREFIX = "flw_"
NODE_PREFIX = "nod_"
MSG_PREFIX = "msg_"
FILE_PREFIX = "fil_"
TASK_PREFIX = "tsk_"

FLOW_STATUSES = ("active", "archived")
NODE_STATUSES = ("pending", "doing", "done", "closed")
FILE_KINDS = ("discussion", "result")
# Reasons a task stops being open. `handover` / `removed` / `owner_closed` /
# `reassigned` / `node_deleted` / `flow_archived` come from §13.2; the last two
# were added when a node's status change started closing its tasks (§13.14).
TASK_CLOSE_REASONS = (
    "handover", "removed", "owner_closed", "reassigned",
    "node_deleted", "flow_archived", "node_done", "node_closed",
)

# `events.action` enum (§5.2). Anything not listed is a bug, not a new feature:
# the operation log is what the flow owner audits, so it stays closed.
EVENT_ACTIONS = (
    "node.create", "node.rename", "node.desc", "node.status", "node.delete",
    "node.handover", "node.complete",
    "member.add", "member.remove", "flow.create", "flow.rename",
    "flow.archive", "flow.unarchive",
    "file.upload", "file.delete", "file.restore", "file.purge",
    "file.mark_current",
    "message.recall", "message.delete",
    "task.handle_deadline", "task.owner_action", "task.escalate",
)

_DISPLAY_NAME_RETRIES = 3


class CollabStoreError(CollabError):
    """Storage failure, using the shared error vocabulary.

    Subclassing the collaboration errors means a missing row surfaces as the same
    404 the API already translates, instead of escaping as a bare ``RuntimeError``
    that would turn into a 500 for what is really just "not there".
    """

    code = 400


class NotFoundError(NotVisible):
    """Row does not exist (or was deleted) — 404."""


class ConflictError(Conflict):
    """A uniqueness rule could not be satisfied after retrying — 409."""


# --- connections -------------------------------------------------------------

_local = threading.local()
_write_locks: Dict[str, threading.RLock] = {}
_write_locks_guard = threading.Lock()
_txn_depth = threading.local()
# Every connection, grouped by the thread that owns it, so ``close_all`` can
# release them all: the notification worker opens its own connection, and on
# Windows a handle left open keeps the database file locked.
_all_conns: Dict[int, Dict[str, sqlite3.Connection]] = {}
_all_conns_lock = threading.Lock()


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


def _db_key(path=None) -> str:
    return str(Path(path) if path is not None else state_dir.collab_db(ensure=True))


def _write_lock(key: str) -> threading.RLock:
    with _write_locks_guard:
        return _write_locks.setdefault(key, threading.RLock())


def connection(path=None) -> sqlite3.Connection:
    """This thread's connection to ``collab.db`` (opened and migrated on demand).

    Per thread, not per call: sqlite3 objects are not shareable across threads,
    and a fresh connection per query would lose the WAL cache on every request.
    """
    if bootstrap.disabled():
        # Two writers on one database is exactly what the lock prevents, so a
        # disabled process refuses the connection instead of racing (§10#58).
        raise Disabled("线上协作在本实例未启用：另一个进程正在使用协作数据（单实例锁）。")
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
    """Close **every** thread's connections (tests, and shutdown).

    Not just this thread's: background threads (the notification worker, the SLA
    sweep) open their own, and a handle left open keeps ``collab.db`` locked —
    which is exactly what makes a test's temporary directory impossible to remove
    on Windows. Callers should quiesce the workers first.
    """
    with _all_conns_lock:
        groups = list(_all_conns.values())
        _all_conns.clear()
    for conns in groups:
        for conn in conns.values():
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover - closing a broken handle
                pass
    _local.conns = {}


def close_thread() -> None:
    """Close this thread's connections and forget them (idle workers call this).

    A background thread that keeps a connection open holds a file handle on
    ``collab.db`` for its whole life; releasing it while idle keeps the database
    movable/deletable (on Windows a locked file cannot even be renamed) at the
    cost of re-opening on the next burst.
    """
    ident = threading.get_ident()
    conns = getattr(_local, "conns", None) or {}
    for conn in conns.values():
        try:
            conn.close()
        except sqlite3.Error:                       # pragma: no cover
            pass
    _local.conns = {}
    with _all_conns_lock:
        _all_conns.pop(ident, None)


_BEGIN_RETRIES = 3


def _begin_immediate(conn: sqlite3.Connection, key: str) -> None:
    """``BEGIN IMMEDIATE``, retrying a few times when another writer holds it.

    ``busy_timeout`` already waits inside SQLite, so landing here means the lock
    outlived it: a backup tool, a DB browser, an antivirus scan on Windows, or a
    second process mid-checkpoint — none of which is ours to prevent. Giving up
    on the first failure turns a momentary overlap into a 500, so retry a couple
    of times with jitter; if all attempts fail the sqlite error is raised
    unchanged (and logged), so a genuine deadlock is not masked.
    """
    for attempt in range(_BEGIN_RETRIES):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if attempt == _BEGIN_RETRIES - 1:
                logger.error("collab: database still locked after %s attempts: %s",
                             _BEGIN_RETRIES, exc)
                raise
            time.sleep(0.05 * (attempt + 1) + random.random() * 0.05)


@contextmanager
def transaction(path=None):
    """Serialise writers in-process and hold a SQLite write lock for the block.

    Nested calls join the outer transaction instead of committing early: callers
    compose operations (create node + inherit members + log event) without
    tracking whether they are already inside one.
    """
    if bootstrap.disabled() or bootstrap.read_only():
        # Writes need a writable root; reads do not. Refusing here (rather than
        # in each caller) keeps "只读可用" honest: browsing works, changing does
        # not, and the reason reaches the user as a 503 message (§10#47).
        raise Disabled(bootstrap.message() or "线上协作当前只读，无法修改。")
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
        _begin_immediate(conn, key)
        depth[key] = 1
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            depth[key] = 0


def _rows(conn, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _row(conn, sql: str, params: Sequence = ()) -> Optional[Dict[str, Any]]:
    got = conn.execute(sql, params).fetchone()
    return dict(got) if got is not None else None


def _one(conn, sql: str, params: Sequence = ()) -> Any:
    got = conn.execute(sql, params).fetchone()
    return got[0] if got is not None else None


# --- schema ------------------------------------------------------------------

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS flows (
        id            TEXT PRIMARY KEY,
        title         TEXT NOT NULL,
        description   TEXT DEFAULT '',
        creator_id    TEXT NOT NULL,
        creator_name  TEXT DEFAULT '',
        status        TEXT DEFAULT 'active',
        created_at    INTEGER NOT NULL,
        updated_at    INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS nodes (
        id            TEXT PRIMARY KEY,
        flow_id       TEXT NOT NULL,
        parent_id     TEXT DEFAULT '',
        title         TEXT NOT NULL,
        description   TEXT DEFAULT '',
        status        TEXT DEFAULT 'pending',
        sort_order    INTEGER DEFAULT 0,
        depth         INTEGER DEFAULT 0,
        creator_id    TEXT NOT NULL,
        creator_name  TEXT DEFAULT '',
        result_note   TEXT DEFAULT '',
        created_at    INTEGER NOT NULL,
        updated_at    INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_nodes_flow ON nodes(flow_id)",
    "CREATE INDEX IF NOT EXISTS idx_nodes_parent ON nodes(parent_id)",
    """
    CREATE TABLE IF NOT EXISTS flow_members (
        flow_id       TEXT NOT NULL,
        userid        TEXT NOT NULL,
        name          TEXT DEFAULT '',
        role          TEXT DEFAULT 'member',
        invited_by    TEXT DEFAULT '',
        joined_at     INTEGER NOT NULL,
        PRIMARY KEY (flow_id, userid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS node_members (
        node_id       TEXT NOT NULL,
        userid        TEXT NOT NULL,
        name          TEXT DEFAULT '',
        invited_by    TEXT DEFAULT '',
        joined_at     INTEGER NOT NULL,
        PRIMARY KEY (node_id, userid)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_nodemem_user ON node_members(userid)",
    """
    CREATE TABLE IF NOT EXISTS messages (
        id            TEXT PRIMARY KEY,
        flow_id       TEXT NOT NULL,
        node_id       TEXT NOT NULL,
        parent_id     TEXT DEFAULT '',
        target_file   TEXT DEFAULT '',
        type          TEXT DEFAULT 'comment',
        userid        TEXT NOT NULL,
        name          TEXT DEFAULT '',
        content       TEXT NOT NULL,
        mentions      TEXT DEFAULT '[]',
        deleted_at    INTEGER DEFAULT 0,
        deleted_by    TEXT DEFAULT '',
        created_at    INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_msg_node ON messages(node_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_msg_node_live ON messages(node_id, deleted_at, created_at)",
    """
    CREATE TABLE IF NOT EXISTS flow_reads (
        flow_id       TEXT NOT NULL,
        userid        TEXT NOT NULL,
        last_read_at  INTEGER NOT NULL,
        PRIMARY KEY (flow_id, userid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS files (
        id            TEXT PRIMARY KEY,
        flow_id       TEXT NOT NULL,
        node_id       TEXT NOT NULL,
        node_title    TEXT DEFAULT '',
        message_id    TEXT DEFAULT '',
        kind          TEXT DEFAULT 'discussion',
        is_current    INTEGER DEFAULT 0,
        orig_name     TEXT NOT NULL,
        display_name  TEXT NOT NULL,
        stored_name   TEXT NOT NULL,
        rel_path      TEXT NOT NULL,
        ext           TEXT DEFAULT '',
        size          INTEGER DEFAULT 0,
        mime          TEXT DEFAULT '',
        userid        TEXT NOT NULL,
        name_of_user  TEXT DEFAULT '',
        source        TEXT DEFAULT 'collab',
        deleted_at    INTEGER DEFAULT 0,
        deleted_by    TEXT DEFAULT '',
        deleted_by_name TEXT DEFAULT '',
        created_at    INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_files_node ON files(node_id, kind, deleted_at)",
    "CREATE INDEX IF NOT EXISTS idx_files_flow ON files(flow_id, deleted_at, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_files_user ON files(userid, deleted_at, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_files_source_time ON files(source, deleted_at, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_files_uploader ON files(source, userid, deleted_at, created_at DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_files_display ON files(node_id, kind, display_name) WHERE deleted_at = 0",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_files_current ON files(node_id) WHERE is_current = 1 AND deleted_at = 0",
    """
    CREATE TABLE IF NOT EXISTS events (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        flow_id       TEXT NOT NULL,
        node_id       TEXT DEFAULT '',
        actor_id      TEXT NOT NULL,
        actor_name    TEXT DEFAULT '',
        action        TEXT NOT NULL,
        detail        TEXT DEFAULT '{}',
        created_at    INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_flow ON events(flow_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_node ON events(node_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS node_tasks (
        id                TEXT PRIMARY KEY,
        flow_id           TEXT NOT NULL,
        node_id           TEXT NOT NULL,
        userid            TEXT NOT NULL,
        respond_deadline  INTEGER DEFAULT 0,
        responded_at      INTEGER DEFAULT 0,
        handle_deadline   INTEGER DEFAULT 0,
        done_at           INTEGER DEFAULT 0,
        handover_to       TEXT DEFAULT '',
        handover_at       INTEGER DEFAULT 0,
        assigned_by       TEXT NOT NULL,
        assigned_at       INTEGER NOT NULL,
        closed_at         INTEGER DEFAULT 0,
        closed_reason     TEXT DEFAULT '',
        remind_respond_at INTEGER DEFAULT 0,
        remind_handle_at  INTEGER DEFAULT 0,
        escalate_at       INTEGER DEFAULT 0,
        UNIQUE(node_id, userid)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tasks_user ON node_tasks(userid, closed_at, handle_deadline)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_node ON node_tasks(node_id, closed_at)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_due ON node_tasks(closed_at, handle_deadline)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_overdue ON node_tasks(closed_at, escalate_at, handle_deadline)",
    """
    CREATE TABLE IF NOT EXISTS task_changes (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id    TEXT NOT NULL,
        field      TEXT NOT NULL,
        old_value  INTEGER DEFAULT 0,
        new_value  INTEGER NOT NULL,
        reason     TEXT DEFAULT '',
        actor_id   TEXT NOT NULL,
        actor_name TEXT DEFAULT '',
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_changes ON task_changes(task_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS collab_notifications (
        idempotency_key TEXT PRIMARY KEY,
        flow_id         TEXT NOT NULL,
        node_id         TEXT DEFAULT '',
        kind            TEXT NOT NULL,
        target_userid   TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'sent',
        detail          TEXT DEFAULT '',
        created_at      INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_collab_notify_user ON collab_notifications(target_userid, created_at DESC)",
)

TABLES = (
    "flows", "nodes", "flow_members", "node_members", "messages", "files",
    "events", "flow_reads", "node_tasks", "task_changes", "collab_notifications",
)


def init_schema(target=None) -> None:
    """Create anything missing. Safe to call on every open (idempotent)."""
    conn = target if isinstance(target, sqlite3.Connection) else connection(target)
    for statement in _SCHEMA:
        conn.execute(statement)


# --- file paths (the only place the layout is assembled, §5.1) ---------------


def file_dir(flow_id: str, node_id: str, kind: str) -> str:
    """``files/{flow_id}/{node_id}/{kind}`` relative to ``collab_files_root``."""
    return f"files/{flow_id}/{node_id}/{kind}"


def file_rel_path(flow_id: str, node_id: str, kind: str, file_id: str, ext: str) -> str:
    """Disk location of one file: the name is the id, so nothing collides."""
    ext = ext if ext.startswith(".") or not ext else f".{ext.lstrip('.')}"
    return f"{file_dir(flow_id, node_id, kind)}/{file_id}{ext}"


def _touch(conn, flow_id: str, node_id: str = "") -> None:
    """Refresh ``updated_at`` on the flow **and** the node it belongs to.

    The left column sorts flows ("what changed recently") and the tree sorts
    nodes, so both have to move together or one of them goes stale (§5.8).
    """
    ts = now_ms()
    conn.execute("UPDATE flows SET updated_at=? WHERE id=?", (ts, flow_id))
    if node_id:
        conn.execute(
            "UPDATE nodes SET updated_at=? WHERE id=? AND flow_id=?",
            (ts, node_id, flow_id),
        )


# --- flows -------------------------------------------------------------------


def create_flow(
    title: str,
    creator_id: str,
    creator_name: str = "",
    description: str = "",
    root_title: str = "",
    member_ids: Iterable[str] = (),
) -> Dict[str, Any]:
    """Create a flow with its root node, in one transaction.

    A flow without a root node is unusable (nothing to hang a node on), and the
    creator has to be a member before any permission check runs — so all four
    writes and the ``flow.create`` log entry commit together or not at all.
    """
    ts = now_ms()
    flow_id = new_id(FLOW_PREFIX)
    node_id = new_id(NODE_PREFIX)
    root_title = (root_title or title or "根节点").strip() or "根节点"
    with transaction() as conn:
        conn.execute(
            "INSERT INTO flows (id, title, description, creator_id, creator_name,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?, 'active', ?, ?)",
            (flow_id, title.strip(), description or "", creator_id, creator_name, ts, ts),
        )
        conn.execute(
            "INSERT INTO nodes (id, flow_id, parent_id, title, status, depth,"
            " creator_id, creator_name, created_at, updated_at)"
            " VALUES (?,?,'',?, 'pending', 0, ?,?,?,?)",
            (node_id, flow_id, root_title, creator_id, creator_name, ts, ts),
        )
        _insert_flow_member(conn, flow_id, creator_id, creator_name, role="owner")
        _insert_node_member(conn, node_id, creator_id, creator_name,
                            invited_by=creator_id)
        for uid in dict.fromkeys(member_ids):
            if uid and uid != creator_id:
                _insert_flow_member(conn, flow_id, uid, "", invited_by=creator_id)
        add_event(conn, flow_id, node_id, creator_id, creator_name, "flow.create",
                  {"title": title})
    return {"flow_id": flow_id, "root_node_id": node_id}


def get_flow(flow_id: str, path=None) -> Optional[Dict[str, Any]]:
    return _row(connection(path), "SELECT * FROM flows WHERE id=?", (flow_id,))


def require_flow(flow_id: str, path=None) -> Dict[str, Any]:
    flow = get_flow(flow_id, path)
    if flow is None:
        raise NotFoundError(f"flow not found: {flow_id}")
    return flow


def list_flows(
    userid: Optional[str] = None,
    include_archived: bool = True,
    query: str = "",
    path=None,
) -> List[Dict[str, Any]]:
    """Flows this user can see, newest activity first.

    Visibility is flow-level: being a member shows the whole tree (§6.1).
    ``userid=None`` means "every flow" and is reserved for the admin path.
    """
    sql = "SELECT f.* FROM flows f"
    params: List[Any] = []
    if userid:
        sql += " JOIN flow_members m ON m.flow_id = f.id AND m.userid = ?"
        params.append(userid)
    where = []
    if not include_archived:
        where.append("f.status = 'active'")
    if query:
        where.append("f.title LIKE ?")
        params.append(f"%{query}%")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY f.updated_at DESC, f.rowid DESC"
    return _rows(connection(path), sql, params)


def flow_ids_for(userid: str, path=None) -> List[str]:
    return [r["flow_id"] for r in _rows(
        connection(path),
        "SELECT flow_id FROM flow_members WHERE userid=?",
        (userid,),
    )]


def update_flow(flow_id: str, path=None, **fields) -> None:
    allowed = {"title", "description", "status", "creator_name"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    with transaction(path) as conn:
        if "status" in sets and sets["status"] not in FLOW_STATUSES:
            raise CollabStoreError(f"bad flow status: {sets['status']}")
        assignments = ", ".join(f"{k}=?" for k in sets)
        conn.execute(
            f"UPDATE flows SET {assignments}, updated_at=? WHERE id=?",
            (*sets.values(), now_ms(), flow_id),
        )


def rename_flow(flow_id: str, title: str, actor_id: str, actor_name: str = "",
                path=None) -> Dict[str, Any]:
    flow = require_flow(flow_id, path)
    new_title = title.strip()
    if not new_title or new_title == flow["title"]:
        return flow
    with transaction(path) as conn:
        conn.execute("UPDATE flows SET title=?, updated_at=? WHERE id=?",
                     (new_title, now_ms(), flow_id))
        add_event(conn, flow_id, "", actor_id, actor_name, "flow.rename",
                  {"from": flow["title"], "to": new_title})
    return require_flow(flow_id, path)


def set_flow_status(flow_id: str, status: str, path=None) -> None:
    update_flow(flow_id, path, status=status)


# --- nodes and the tree ------------------------------------------------------


def create_node(
    flow_id: str,
    parent_id: str,
    title: str,
    creator_id: str,
    creator_name: str = "",
    description: str = "",
    inherit_from: Optional[str] = None,
    members: Iterable[str] = (),
    path=None,
) -> Dict[str, Any]:
    """Add a node under ``parent_id`` (empty parent = a new top-level node).

    Atomic, because a half-created node is a ghost in the tree: the node, its
    inherited members and the ``node.create`` entry commit together. Inheriting
    from the parent is what makes "拉人即入流程" hold for sub-nodes (§6.2).
    """
    ts = now_ms()
    node_id = new_id(NODE_PREFIX)
    with transaction(path) as conn:
        parent = None
        if parent_id:
            parent = _row(conn, "SELECT * FROM nodes WHERE id=? AND flow_id=?",
                          (parent_id, flow_id))
            if parent is None:
                raise NotFoundError(f"parent node not found: {parent_id}")
        depth = (parent["depth"] + 1) if parent else 0
        order = _one(conn, "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM nodes"
                           " WHERE flow_id=? AND parent_id=?", (flow_id, parent_id or ""))
        conn.execute(
            "INSERT INTO nodes (id, flow_id, parent_id, title, description, status,"
            " sort_order, depth, creator_id, creator_name, created_at, updated_at)"
            " VALUES (?,?,?,?,?, 'pending', ?,?,?,?,?,?)",
            (node_id, flow_id, parent_id or "", title.strip(), description or "",
             order or 1, depth, creator_id, creator_name, ts, ts),
        )
        _insert_node_member(conn, node_id, creator_id, creator_name,
                            invited_by=creator_id)
        source = inherit_from if inherit_from is not None else parent_id
        if source:
            for member in _rows(conn, "SELECT userid, name FROM node_members WHERE node_id=?",
                                (source,)):
                _insert_node_member(conn, node_id, member["userid"], member["name"],
                                    invited_by=creator_id)
        for uid in dict.fromkeys(members):
            if uid:
                _insert_node_member(conn, node_id, uid, "", invited_by=creator_id)
        # A new child changes the branch it hangs on as much as itself: the tree
        # sorts by node.updated_at, so the parent has to move with it.
        if parent_id:
            _touch(conn, flow_id, parent_id)
        _touch(conn, flow_id, node_id)
        add_event(conn, flow_id, node_id, creator_id, creator_name, "node.create",
                  {"title": title, "parent_id": parent_id or ""})
    return require_node(node_id, path)


def get_node(node_id: str, path=None) -> Optional[Dict[str, Any]]:
    return _row(connection(path), "SELECT * FROM nodes WHERE id=?", (node_id,))


def require_node(node_id: str, path=None) -> Dict[str, Any]:
    node = get_node(node_id, path)
    if node is None:
        raise NotFoundError(f"node not found: {node_id}")
    return node


def list_nodes(flow_id: str, path=None) -> List[Dict[str, Any]]:
    """Every node of a flow in one query (§5.3: < 500 nodes is one screen)."""
    return _rows(connection(path),
                 "SELECT * FROM nodes WHERE flow_id=?"
                 " ORDER BY depth, parent_id, sort_order, created_at, rowid",
                 (flow_id,))


def build_tree(nodes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Assemble the flat rows into a nested tree, in Python.

    The tree is built by ``parent_id`` rather than by depth so a re-parented
    node cannot end up in the wrong branch; orphans (parent deleted or filtered
    out) surface as top-level entries instead of disappearing silently.
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    for row in nodes:
        item = dict(row)
        item["children"] = []
        by_id[item["id"]] = item
    roots: List[Dict[str, Any]] = []
    for item in by_id.values():
        parent = by_id.get(item.get("parent_id") or "")
        if parent is None:
            roots.append(item)
        else:
            parent["children"].append(item)

    def sort_key(item):
        return (item.get("sort_order") or 0, item.get("created_at") or 0, item["id"])

    def walk(items: List[Dict[str, Any]]) -> None:
        items.sort(key=sort_key)
        for item in items:
            walk(item["children"])

    walk(roots)
    return roots


def subtree_ids(flow_id: str, node_id: str, path=None) -> List[str]:
    """The node and every descendant (the unit a node deletion removes)."""
    rows = list_nodes(flow_id, path)
    children: Dict[str, List[str]] = {}
    for row in rows:
        children.setdefault(row["parent_id"] or "", []).append(row["id"])
    seen: List[str] = []
    stack = [node_id]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.append(current)
        stack.extend(children.get(current, []))
    return seen


def node_delete_stats(flow_id: str, node_id: str, path=None) -> Dict[str, int]:
    """What a cascade delete would remove, for the confirmation prompt (§8.1)."""
    ids = subtree_ids(flow_id, node_id, path)
    if not ids:
        return {"nodes": 0, "messages": 0, "files": 0}
    marks = ",".join("?" for _ in ids)
    conn = connection(path)
    return {
        "nodes": len(ids),
        "messages": _one(conn, f"SELECT COUNT(*) FROM messages WHERE node_id IN ({marks})"
                               " AND deleted_at = 0", ids) or 0,
        "files": _one(conn, f"SELECT COUNT(*) FROM files WHERE node_id IN ({marks})"
                            " AND deleted_at = 0", ids) or 0,
    }


def update_node(node_id: str, path=None, **fields) -> None:
    allowed = {"title", "description", "status", "result_note", "sort_order",
               "parent_id", "depth", "creator_name"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    if "status" in sets and sets["status"] not in NODE_STATUSES:
        raise CollabStoreError(f"bad node status: {sets['status']}")
    with transaction(path) as conn:
        node = _row(conn, "SELECT * FROM nodes WHERE id=?", (node_id,))
        if node is None:
            raise NotFoundError(f"node not found: {node_id}")
        assignments = ", ".join(f"{k}=?" for k in sets)
        conn.execute(f"UPDATE nodes SET {assignments}, updated_at=? WHERE id=?",
                     (*sets.values(), now_ms(), node_id))
        _touch(conn, node["flow_id"], node_id)


def set_node_status(node_id: str, status: str, path=None) -> None:
    update_node(node_id, path, status=status)


def delete_subtree(
    flow_id: str,
    node_id: str,
    actor_id: str,
    actor_name: str = "",
    close_reason: str = "node_deleted",
    path=None,
) -> List[Dict[str, Any]]:
    """Delete a node and its descendants; their files go to the recycle bin.

    Files are only soft-deleted: the node is gone but "where did that contract
    go" still has an answer (§4 决策 13). Open tasks on those nodes are closed
    with ``node_deleted``, and one ``node.delete`` entry records the whole move.
    Returns the file rows now in the bin (the caller does not need them, but a
    future undo would).
    """
    with transaction(path) as conn:
        ids = subtree_ids(flow_id, node_id, path)
        if node_id not in ids:
            raise NotFoundError(f"node not found: {node_id}")
        marks = ",".join("?" for _ in ids)
        ts = now_ms()
        bin_rows = _rows(conn, f"SELECT * FROM files WHERE node_id IN ({marks})"
                               " AND deleted_at = 0", ids)
        conn.execute(
            f"UPDATE files SET deleted_at=?, deleted_by=?, deleted_by_name=?,"
            f" is_current=0 WHERE node_id IN ({marks}) AND deleted_at = 0",
            (ts, actor_id, actor_name, *ids),
        )
        conn.execute(
            f"UPDATE node_tasks SET closed_at=?, closed_reason=?"
            f" WHERE node_id IN ({marks}) AND closed_at = 0",
            (ts, close_reason, *ids),
        )
        conn.execute(f"DELETE FROM messages WHERE node_id IN ({marks})", ids)
        conn.execute(f"DELETE FROM node_members WHERE node_id IN ({marks})", ids)
        conn.execute(f"DELETE FROM nodes WHERE id IN ({marks})", ids)
        node = _row(conn, "SELECT * FROM nodes WHERE id=?", (node_id,)) or {}
        _touch(conn, flow_id)
        add_event(conn, flow_id, "", actor_id, actor_name, "node.delete",
                  {"node_id": node_id, "title": node.get("title", ""),
                   "nodes": len(ids), "files": len(bin_rows)})
    return bin_rows


# --- members -----------------------------------------------------------------


def _insert_flow_member(conn, flow_id: str, userid: str, name: str = "",
                        role: str = "member", invited_by: str = "") -> None:
    """Row-level insert, callable inside an already-open transaction.

    ``role`` never gets demoted: the creator is the owner for the life of the
    flow, and a later invite that happens to carry ``member`` must not overwrite
    that (the owner is the only one who can archive or remove people).
    """
    conn.execute(
        "INSERT INTO flow_members (flow_id, userid, name, role, invited_by, joined_at)"
        " VALUES (?,?,?,?,?,?)"
        " ON CONFLICT(flow_id, userid) DO UPDATE SET name=excluded.name,"
        " role=CASE WHEN flow_members.role='owner' THEN 'owner' ELSE excluded.role END",
        (flow_id, userid, name or "", role, invited_by or "", now_ms()),
    )


def _insert_node_member(conn, node_id: str, userid: str, name: str = "",
                        invited_by: str = "") -> None:
    conn.execute(
        "INSERT INTO node_members (node_id, userid, name, invited_by, joined_at)"
        " VALUES (?,?,?,?,?)"
        " ON CONFLICT(node_id, userid) DO UPDATE SET name=excluded.name",
        (node_id, userid, name or "", invited_by or "", now_ms()),
    )


def add_flow_member(flow_id: str, userid: str, name: str = "", role: str = "member",
                    invited_by: str = "", path=None) -> None:
    """Add or refresh one flow member (its own transaction)."""
    with transaction(path) as conn:
        _insert_flow_member(conn, flow_id, userid, name, role, invited_by)


def add_node_member(node_id: str, userid: str, name: str = "", invited_by: str = "",
                    path=None) -> None:
    """Grant one person edit rights on one node (its own transaction)."""
    with transaction(path) as conn:
        _insert_node_member(conn, node_id, userid, name, invited_by)


def list_flow_members(flow_id: str, path=None) -> List[Dict[str, Any]]:
    return _rows(connection(path),
                 "SELECT * FROM flow_members WHERE flow_id=? ORDER BY joined_at, rowid",
                 (flow_id,))


def list_node_members(node_id: str, path=None) -> List[Dict[str, Any]]:
    return _rows(connection(path),
                 "SELECT * FROM node_members WHERE node_id=? ORDER BY joined_at, rowid",
                 (node_id,))


def is_flow_member(flow_id: str, userid: str, path=None) -> bool:
    return bool(_one(connection(path),
                     "SELECT 1 FROM flow_members WHERE flow_id=? AND userid=?",
                     (flow_id, userid)))


def is_node_member(node_id: str, userid: str, path=None) -> bool:
    return bool(_one(connection(path),
                     "SELECT 1 FROM node_members WHERE node_id=? AND userid=?",
                     (node_id, userid)))


def remove_node_member(node_id: str, userid: str, path=None) -> None:
    """Node-level removal: editing rights here only, the tree stays visible."""
    with transaction(path) as conn:
        conn.execute("DELETE FROM node_members WHERE node_id=? AND userid=?",
                     (node_id, userid))


def remove_flow_member(flow_id: str, userid: str, path=None) -> None:
    """Remove someone from the flow: membership, node rights, unread, tasks.

    All four together, because a partial removal leaks: leaving the unread
    cursor behind keeps the flow counting into their badge, and leaving tasks
    open keeps them in the owner's overdue list forever (§6.2, v0.15).
    """
    with transaction(path) as conn:
        conn.execute("DELETE FROM flow_members WHERE flow_id=? AND userid=?",
                     (flow_id, userid))
        conn.execute(
            "DELETE FROM node_members WHERE userid=? AND node_id IN"
            " (SELECT id FROM nodes WHERE flow_id=?)", (userid, flow_id))
        conn.execute("DELETE FROM flow_reads WHERE flow_id=? AND userid=?",
                     (flow_id, userid))
        conn.execute(
            "UPDATE node_tasks SET closed_at=?, closed_reason='removed'"
            " WHERE flow_id=? AND userid=? AND closed_at = 0 AND done_at = 0",
            (now_ms(), flow_id, userid))
        _touch(conn, flow_id)


# --- messages ----------------------------------------------------------------


def add_message(
    flow_id: str,
    node_id: str,
    userid: str,
    content: str,
    name: str = "",
    parent_id: str = "",
    target_file: str = "",
    type: str = "comment",
    mentions: Optional[Iterable[str]] = None,
    message_id: str = "",
    path=None,
) -> Dict[str, Any]:
    """Append a discussion entry (or an annotation when ``parent_id`` is set).

    Posting itself is **not** logged to ``events`` (§8.5): the message is its own
    record, and the operation log stays a list of *changes*.
    """
    mid = message_id or new_id(MSG_PREFIX)
    ts = now_ms()
    with transaction(path) as conn:
        conn.execute(
            "INSERT INTO messages (id, flow_id, node_id, parent_id, target_file, type,"
            " userid, name, content, mentions, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (mid, flow_id, node_id, parent_id or "", target_file or "", type,
             userid, name or "", content, json.dumps(list(mentions or [])), ts),
        )
        _touch(conn, flow_id, node_id)
    return get_message(mid, path)


def get_message(message_id: str, path=None) -> Optional[Dict[str, Any]]:
    row = _row(connection(path), "SELECT * FROM messages WHERE id=?", (message_id,))
    if row is not None:
        row["mentions"] = json.loads(row.get("mentions") or "[]")
    return row


def require_message(message_id: str, path=None) -> Dict[str, Any]:
    msg = get_message(message_id, path)
    if msg is None:
        raise NotFoundError(f"message not found: {message_id}")
    return msg


def list_messages(node_id: str, include_deleted: bool = True, path=None) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM messages WHERE node_id=?"
    if not include_deleted:
        sql += " AND deleted_at = 0"
    sql += " ORDER BY created_at, rowid"
    rows = _rows(connection(path), sql, (node_id,))
    for row in rows:
        row["mentions"] = json.loads(row.get("mentions") or "[]")
    return rows


def soft_delete_message(message_id: str, actor_id: str, path=None) -> Dict[str, Any]:
    """Withdraw/delete a message; its annotations are hidden with it.

    Annotations are soft-deleted too (not removed) so the discussion thread
    keeps its shape instead of silently re-parenting to the message before it
    (§4 决策 19).
    """
    with transaction(path) as conn:
        msg = _row(conn, "SELECT * FROM messages WHERE id=?", (message_id,))
        if msg is None:
            raise NotFoundError(f"message not found: {message_id}")
        ts = now_ms()
        conn.execute("UPDATE messages SET deleted_at=?, deleted_by=? WHERE id=?",
                     (ts, actor_id, message_id))
        conn.execute(
            "UPDATE messages SET deleted_at=?, deleted_by=? WHERE parent_id=?"
            " AND deleted_at = 0", (ts, actor_id, message_id))
        _touch(conn, msg["flow_id"], msg["node_id"])
        return msg


# --- files -------------------------------------------------------------------


def _display_name_taken(conn, node_id: str, kind: str, display_name: str) -> bool:
    return bool(_one(
        conn,
        "SELECT 1 FROM files WHERE node_id=? AND kind=? AND display_name=?"
        " AND deleted_at = 0",
        (node_id, kind, display_name),
    ))


def resolve_display_name(conn, node_id: str, kind: str, orig_name: str) -> str:
    """``报价单.xlsx`` → ``报价单(2).xlsx`` when the first name is taken.

    Numbers are the smallest free one, so deleting ``(2)`` frees ``(2)`` again
    rather than climbing forever.
    """
    stem, dot, ext = (orig_name or "file").rpartition(".")
    if not dot:                      # no extension at all
        stem, ext = orig_name or "file", ""
    if not stem:                     # a name like ".gitignore"
        stem, ext = orig_name or "file", ""
    suffix = f".{ext}" if ext else ""
    candidate, n = f"{stem}{suffix}", 2
    while _display_name_taken(conn, node_id, kind, candidate):
        candidate = f"{stem}({n}){suffix}"
        n += 1
    return candidate


def add_file_with_name(
    flow_id: str,
    node_id: str,
    kind: str,
    orig_name: str,
    ext: str,
    size: int,
    userid: str,
    name_of_user: str = "",
    message_id: str = "",
    node_title: str = "",
    mime: str = "",
    file_id: str = "",
    path=None,
) -> Dict[str, Any]:
    """Insert a file row, resolving the display name inside the transaction.

    "Resolve then insert" alone is a race (§5.4): two uploads of the same name
    each see the name free and both write it. The partial unique index is the
    arbiter, so a conflict is retried with a freshly resolved name; only after
    three collisions does it surface as ``ConflictError``.
    """
    for attempt in range(_DISPLAY_NAME_RETRIES):
        fid = file_id or new_id(FILE_PREFIX)
        ext_norm = ext if not ext or ext.startswith(".") else f".{ext}"
        try:
            with transaction(path) as conn:
                display = resolve_display_name(conn, node_id, kind, orig_name)
                conn.execute(
                    "INSERT INTO files (id, flow_id, node_id, node_title, message_id,"
                    " kind, is_current, orig_name, display_name, stored_name, rel_path,"
                    " ext, size, mime, userid, name_of_user, source, created_at)"
                    " VALUES (?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,?, 'collab', ?)",
                    (fid, flow_id, node_id, node_title, message_id or "", kind,
                     orig_name, display, f"{fid}{ext_norm}",
                     file_rel_path(flow_id, node_id, kind, fid, ext_norm),
                     ext_norm, int(size or 0), mime or "", userid, name_of_user or "",
                     now_ms()),
                )
                _touch(conn, flow_id, node_id)
            return require_file(fid, path)
        except sqlite3.IntegrityError as exc:
            # SQLite names either the index or its columns depending on version,
            # so accept both spellings; anything else is a real bug.
            message = str(exc)
            if "uq_files_display" not in message and "display_name" not in message:
                raise
            logger.info("collab: display-name collision on %r (attempt %s), retrying",
                        orig_name, attempt + 1)
    raise ConflictError(f"could not find a free display name for {orig_name!r}")


def get_file(file_id: str, path=None) -> Optional[Dict[str, Any]]:
    return _row(connection(path), "SELECT * FROM files WHERE id=?", (file_id,))


def require_file(file_id: str, path=None) -> Dict[str, Any]:
    row = get_file(file_id, path)
    if row is None:
        raise NotFoundError(f"file not found: {file_id}")
    return row


# §8.4 排序白名单。**这些字符串会被拼进 SQL**，所以只允许来自这里 ——
# 把它换成"拼接调用方传来的 ORDER BY"就是一个注入口子。
FILE_SORTS = {
    "time_desc": "created_at DESC, rowid DESC",          # 默认：最新在前
    "time_asc": "created_at ASC, rowid ASC",             # 最早在前
    "name": "display_name COLLATE NOCASE ASC, rowid ASC",
    "size_desc": "size DESC, rowid DESC",
    "size_asc": "size ASC, rowid ASC",
}

# 回收站按"删除时间"排（看的是还能留几天，不是当初什么时候传的），
# 其余键与上面同义。
TRASH_SORTS = {
    "time_desc": "deleted_at DESC, rowid DESC",
    "time_asc": "deleted_at ASC, rowid ASC",
    "name": "display_name COLLATE NOCASE ASC, rowid ASC",
    "size_desc": "size DESC, rowid DESC",
    "size_asc": "size ASC, rowid ASC",
}


def _file_where(
    flow_ids: Optional[Sequence[str]],
    node_id: str = "",
    kind: str = "",
    userid: str = "",
    query: str = "",
    since: int = 0,
    alive: bool = True,
) -> Tuple[Optional[str], List[Any]]:
    """The shared WHERE for the file views (§4 决策 30).

    Live list and recycle bin differ only in which rows (``deleted_at`` 0 vs > 0)
    and in the sort key — so the clauses live here once. Two copies is exactly how
    the bin quietly stops honouring a filter the list still honours.

    Returns ``(None, [])`` for an empty ``flow_ids``: the caller answers ``[]``.
    """
    sql, params = " WHERE 1=1", []
    sql += " AND deleted_at = 0" if alive else " AND deleted_at > 0"
    if flow_ids is not None:
        if not flow_ids:
            return None, []
        sql += f" AND flow_id IN ({','.join('?' for _ in flow_ids)})"
        params.extend(flow_ids)
    if node_id:
        sql += " AND node_id = ?"
        params.append(node_id)
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if userid:
        sql += " AND userid = ?"
        params.append(userid)
    if query:
        sql += " AND display_name LIKE ?"
        params.append(f"%{query}%")
    if since:
        sql += " AND created_at >= ?"
        params.append(int(since))
    return sql, params


def list_files(
    flow_ids: Optional[Sequence[str]] = None,
    node_id: str = "",
    kind: str = "",
    userid: str = "",
    query: str = "",
    include_deleted: bool = False,
    limit: int = 200,
    offset: int = 0,
    sort: str = "time_desc",
    since: int = 0,
    path=None,
) -> List[Dict[str, Any]]:
    """One query function for every file view (§4 决策 30).

    The node view, the flow overview and the cross-flow search differ only in
    which ``flow_ids`` they pass — a second query here would be a second set of
    permission rules waiting to drift.
    """
    sql, params = _file_where(flow_ids, node_id, kind, userid, query, since,
                              alive=not include_deleted)
    if sql is None:
        return []
    order = FILE_SORTS.get(sort) or FILE_SORTS["time_desc"]
    sql = "SELECT * FROM files" + sql + " ORDER BY " + order + " LIMIT ? OFFSET ?"
    params.extend([int(limit), int(offset)])
    return _rows(connection(path), sql, params)


def set_current_file(flow_id: str, node_id: str, file_id: str, actor_id: str,
                     actor_name: str = "", path=None) -> Dict[str, Any]:
    """Mark one result file as the node's current conclusion.

    Clearing first and setting second keeps ``uq_files_current`` happy, and the
    node's ``result_note`` is refreshed in the same transaction so the summary a
    reader sees and the card they can download never disagree (§5.9).
    """
    with transaction(path) as conn:
        target = _row(conn, "SELECT * FROM files WHERE id=? AND deleted_at = 0",
                      (file_id,))
        if target is None:
            raise NotFoundError(f"file not found: {file_id}")
        if target["node_id"] != node_id:
            raise CollabStoreError("file does not belong to this node")
        conn.execute("UPDATE files SET is_current=0 WHERE node_id=? AND is_current=1",
                     (node_id,))
        conn.execute("UPDATE files SET is_current=1 WHERE id=?", (file_id,))
        conn.execute("UPDATE nodes SET result_note=?, updated_at=? WHERE id=?",
                     (target["display_name"], now_ms(), node_id))
        add_event(conn, flow_id, node_id, actor_id, actor_name, "file.mark_current",
                  {"file": target["display_name"]})
    # Re-read: ``target`` was fetched before the update, so returning it would
    # hand the caller ``is_current = 0`` for the file it just marked.
    return require_file(file_id, path)


def soft_delete_file(file_id: str, actor_id: str, actor_name: str = "",
                     path=None) -> Dict[str, Any]:
    """Move a file to the recycle bin (in place — restore costs nothing).

    Deleting the current conclusion also clears ``is_current`` and the node's
    ``result_note``: leaving the note pointing at a bin file would advertise a
    result nobody can open (§5.9).
    """
    with transaction(path) as conn:
        row = _row(conn, "SELECT * FROM files WHERE id=?", (file_id,))
        if row is None:
            raise NotFoundError(f"file not found: {file_id}")
        if row["deleted_at"]:
            return row
        conn.execute(
            "UPDATE files SET deleted_at=?, deleted_by=?, deleted_by_name=?,"
            " is_current=0 WHERE id=?",
            (now_ms(), actor_id, actor_name or "", file_id),
        )
        if row["is_current"]:
            conn.execute("UPDATE nodes SET result_note='', updated_at=? WHERE id=?",
                         (now_ms(), row["node_id"]))
        _touch(conn, row["flow_id"], row["node_id"])
        add_event(conn, row["flow_id"], row["node_id"], actor_id, actor_name,
                  "file.delete", {"file": row["display_name"], "kind": row["kind"]})
    return require_file(file_id, path)


def restore_file(file_id: str, actor_id: str, actor_name: str = "",
                 path=None) -> Dict[str, Any]:
    """Take a file back out of the recycle bin.

    The display name may have been taken while it sat in the bin, so it is
    re-resolved here under the same index protection as an upload.
    """
    with transaction(path) as conn:
        row = _row(conn, "SELECT * FROM files WHERE id=?", (file_id,))
        if row is None:
            raise NotFoundError(f"file not found: {file_id}")
        if not row["deleted_at"]:
            return row
        name = resolve_display_name(conn, row["node_id"], row["kind"],
                                    row["display_name"])
        conn.execute(
            "UPDATE files SET deleted_at=0, deleted_by='', deleted_by_name='',"
            " display_name=? WHERE id=?", (name, file_id))
        _touch(conn, row["flow_id"], row["node_id"])
        add_event(conn, row["flow_id"], row["node_id"], actor_id, actor_name,
                  "file.restore", {"file": name, "kind": row["kind"]})
    return require_file(file_id, path)


def trash_rows(flow_ids: Optional[Sequence[str]] = None, node_id: str = "",
               kind: str = "", userid: str = "", query: str = "", since: int = 0,
               sort: str = "time_desc", path=None) -> List[Dict[str, Any]]:
    """Deleted files, newest deletion first by default (the recycle-bin view, §8.4).

    Takes the same filters as ``list_files``: the filter row stays on screen in
    the bin, so the bin has to honour it. A different clause set here would mean
    "筛选" silently does nothing the moment you tick 回收站.
    """
    sql, params = _file_where(flow_ids, node_id, kind, userid, query, since,
                              alive=False)
    if sql is None:
        return []
    order = TRASH_SORTS.get(sort) or TRASH_SORTS["time_desc"]
    sql = "SELECT * FROM files" + sql + " ORDER BY " + order
    return _rows(connection(path), sql, params)


def purge_file(file_id: str, actor_id: str, actor_name: str = "",
               path=None) -> Dict[str, Any]:
    """Delete a file row for good. Returns the row so the caller can unlink it.

    The row goes first: an orphaned file on disk is recoverable by hand, an
    orphaned row pointing at nothing would 500 the download endpoint.
    """
    with transaction(path) as conn:
        row = _row(conn, "SELECT * FROM files WHERE id=?", (file_id,))
        if row is None:
            raise NotFoundError(f"file not found: {file_id}")
        conn.execute("DELETE FROM files WHERE id=?", (file_id,))
        add_event(conn, row["flow_id"], row["node_id"], actor_id, actor_name,
                  "file.purge", {"file": row["display_name"], "kind": row["kind"]})
    return row


def purge_trash(flow_ids: Optional[Sequence[str]] = None, older_than_ms: int = 0,
                actor_id: str = "", actor_name: str = "", path=None) -> List[Dict[str, Any]]:
    """Empty the recycle bin: everything, or only rows deleted long enough ago.

    ``older_than_ms`` is the retention sweep (§5.5: 30 days) — it must never
    touch a file the user just deleted, so the caller passes a cutoff rather
    than "all of them".
    """
    with transaction(path) as conn:
        sql = "SELECT * FROM files WHERE deleted_at > 0"
        params: List[Any] = []
        if flow_ids is not None:
            if not flow_ids:
                return []
            sql += f" AND flow_id IN ({','.join('?' for _ in flow_ids)})"
            params.extend(flow_ids)
        if older_than_ms:
            sql += " AND deleted_at <= ?"
            params.append(int(older_than_ms))
        rows = _rows(conn, sql, params)
        if not rows:
            return []
        marks = ",".join("?" for _ in rows)
        conn.execute(f"DELETE FROM files WHERE id IN ({marks})", [r["id"] for r in rows])
        for row in rows:
            add_event(conn, row["flow_id"], row["node_id"], actor_id, actor_name,
                      "file.purge", {"file": row["display_name"], "kind": row["kind"]})
    return rows


def clear_node_result_note(node_id: str, path=None) -> None:
    with transaction(path) as conn:
        conn.execute("UPDATE nodes SET result_note='', updated_at=? WHERE id=?",
                     (now_ms(), node_id))


# --- reads (unread cursors) --------------------------------------------------


def set_last_read(flow_id: str, userid: str, ts: int, path=None) -> None:
    """Move the unread cursor. ``ts`` is the newest message time, not "now".

    Using the newest message rather than the wall clock is what stops the badge
    from sticking at 1: a message written in the same millisecond as the read
    stays counted otherwise (§5.7).
    """
    with transaction(path) as conn:
        conn.execute(
            "INSERT INTO flow_reads (flow_id, userid, last_read_at) VALUES (?,?,?)"
            " ON CONFLICT(flow_id, userid) DO UPDATE SET"
            " last_read_at=MAX(flow_reads.last_read_at, excluded.last_read_at)",
            (flow_id, userid, int(ts)),
        )


def get_last_read(flow_id: str, userid: str, path=None) -> int:
    return _one(connection(path),
                "SELECT last_read_at FROM flow_reads WHERE flow_id=? AND userid=?",
                (flow_id, userid)) or 0


def clear_flow_reads(flow_id: str, userid: str = "", path=None) -> None:
    """Drop unread cursors: everyone's on archive, one member's on removal."""
    sql = "DELETE FROM flow_reads WHERE flow_id=?"
    params: List[Any] = [flow_id]
    if userid:
        sql += " AND userid=?"
        params.append(userid)
    with transaction(path) as conn:
        conn.execute(sql, params)


def newest_message_at(node_id: str, path=None) -> int:
    """Timestamp the unread cursor should move to when a node is opened."""
    return _one(connection(path),
                "SELECT MAX(created_at) FROM messages WHERE node_id=? AND deleted_at = 0",
                (node_id,)) or 0


# --- tasks -------------------------------------------------------------------


def upsert_task(
    flow_id: str,
    node_id: str,
    userid: str,
    assigned_by: str,
    respond_deadline: int = 0,
    path=None,
) -> Dict[str, Any]:
    """Assign or re-assign work on a node (one row per person per node).

    ``UNIQUE(node_id, userid)`` means an existing row must be *reused*, and how
    it is reused depends on where it ended up (§13.6 / 决策 54 / 96):

    - **terminal** (``done_at`` or ``closed_at`` set) → **full reset** of every
      state column. Otherwise the new assignee receives a task that already reads
      "closed" and can never finish it;
    - **active** → only ``respond_deadline`` moves (plus the response reminder
      bit). ``responded_at`` and ``handle_deadline`` are **kept**: somebody who
      already responded and promised a date must not be pushed back to
      "待响应" and forced to respond again just because they were re-ticked in an
      invite, a handover or a reassignment.
    """
    ts = now_ms()
    with transaction(path) as conn:
        existing = _row(conn, "SELECT * FROM node_tasks WHERE node_id=? AND userid=?",
                        (node_id, userid))
        if existing is None:
            task_id = new_id(TASK_PREFIX)
            conn.execute(
                "INSERT INTO node_tasks (id, flow_id, node_id, userid, respond_deadline,"
                " assigned_by, assigned_at) VALUES (?,?,?,?,?,?,?)",
                (task_id, flow_id, node_id, userid, int(respond_deadline or 0),
                 assigned_by, ts),
            )
        else:
            task_id = existing["id"]
            if existing["done_at"] or existing["closed_at"]:
                conn.execute(
                    "UPDATE node_tasks SET respond_deadline=?, assigned_by=?,"
                    " assigned_at=?, responded_at=0, handle_deadline=0, done_at=0,"
                    " handover_to='', handover_at=0, closed_at=0, closed_reason='',"
                    " remind_respond_at=0, remind_handle_at=0, escalate_at=0"
                    " WHERE id=?",
                    (int(respond_deadline or 0), assigned_by, ts, task_id),
                )
            else:
                conn.execute(
                    "UPDATE node_tasks SET respond_deadline=?, assigned_by=?,"
                    " assigned_at=?, remind_respond_at=0 WHERE id=?",
                    (int(respond_deadline or 0), assigned_by, ts, task_id),
                )
        _touch(conn, flow_id, node_id)
    return require_task(task_id, path)


def require_task(task_id: str, path=None) -> Dict[str, Any]:
    row = get_task(task_id, path)
    if row is None:
        raise NotFoundError(f"task not found: {task_id}")
    return row


def get_task(task_id: str, path=None) -> Optional[Dict[str, Any]]:
    return _row(connection(path), "SELECT * FROM node_tasks WHERE id=?", (task_id,))


def get_task_for(node_id: str, userid: str, path=None) -> Optional[Dict[str, Any]]:
    return _row(connection(path),
                "SELECT * FROM node_tasks WHERE node_id=? AND userid=?",
                (node_id, userid))


def list_tasks(
    flow_id: str = "",
    userid: str = "",
    node_id: str = "",
    open_only: bool = False,
    path=None,
) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM node_tasks WHERE 1=1"
    params: List[Any] = []
    if flow_id:
        sql += " AND flow_id=?"
        params.append(flow_id)
    if userid:
        sql += " AND userid=?"
        params.append(userid)
    if node_id:
        sql += " AND node_id=?"
        params.append(node_id)
    if open_only:
        sql += " AND closed_at = 0 AND done_at = 0"
    sql += " ORDER BY assigned_at, rowid"
    return _rows(connection(path), sql, params)


def update_task(task_id: str, path=None, **fields) -> None:
    allowed = {
        "respond_deadline", "responded_at", "handle_deadline", "done_at",
        "handover_to", "handover_at", "closed_at", "closed_reason",
        "remind_respond_at", "remind_handle_at", "escalate_at",
        "assigned_by", "userid",
    }
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    if "closed_reason" in sets and sets["closed_reason"] and \
            sets["closed_reason"] not in TASK_CLOSE_REASONS:
        raise CollabStoreError(f"bad close reason: {sets['closed_reason']}")
    with transaction(path) as conn:
        assignments = ", ".join(f"{k}=?" for k in sets)
        conn.execute(f"UPDATE node_tasks SET {assignments} WHERE id=?",
                     (*sets.values(), task_id))


def close_open_tasks(
    node_id: str,
    reason: str,
    except_user: str = "",
    path=None,
) -> List[str]:
    """Close every open task on a node (handover, node done/closed, archive…).

    ``except_user`` is for the handover case: the person handing work over is
    finished, but the new owner's task is created separately — everyone else on
    that node is done by definition (§13.6).
    """
    if reason not in TASK_CLOSE_REASONS:
        raise CollabStoreError(f"bad close reason: {reason}")
    with transaction(path) as conn:
        sql = ("SELECT id FROM node_tasks WHERE node_id=? AND closed_at = 0"
               " AND done_at = 0")
        params: List[Any] = [node_id]
        if except_user:
            sql += " AND userid != ?"
            params.append(except_user)
        ids = [r["id"] for r in _rows(conn, sql, params)]
        if ids:
            marks = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE node_tasks SET closed_at=?, closed_reason=?"
                f" WHERE id IN ({marks})", (now_ms(), reason, *ids))
    return ids


def close_flow_open_tasks(flow_id: str, reason: str, path=None) -> List[str]:
    """Close every open task in a flow — archiving, and reassignment sweeps."""
    if reason not in TASK_CLOSE_REASONS:
        raise CollabStoreError(f"bad close reason: {reason}")
    with transaction(path) as conn:
        ids = [r["id"] for r in _rows(
            conn, "SELECT id FROM node_tasks WHERE flow_id=? AND closed_at = 0"
                  " AND done_at = 0", (flow_id,))]
        if ids:
            marks = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE node_tasks SET closed_at=?, closed_reason=?"
                f" WHERE id IN ({marks})", (now_ms(), reason, *ids))
    return ids


def reopen_archived_tasks(flow_id: str, path=None) -> List[str]:
    """Undo an archive: only the tasks it closed come back.

    Tasks closed for any other reason stay closed — un-archiving is not a
    general undo, and reviving a reassigned or handover-closed task would put two
    people back on the same work (§4 决策 79).
    """
    with transaction(path) as conn:
        ids = [r["id"] for r in _rows(
            conn, "SELECT id FROM node_tasks WHERE flow_id=? AND"
                  " closed_reason='flow_archived' AND closed_at > 0", (flow_id,))]
        if ids:
            marks = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE node_tasks SET closed_at=0, closed_reason=''"
                f" WHERE id IN ({marks})", ids)
    return ids


def add_task_change(
    conn,
    task_id: str,
    field: str,
    old_value: int,
    new_value: int,
    actor_id: str,
    actor_name: str = "",
    reason: str = "",
) -> None:
    """Record a deadline change, inside the caller's transaction.

    Only ``handle_deadline`` is traced: changing the *response* deadline leaves
    no trace at all (§13.9 / §14#60), so callers must not pass it here.
    """
    conn.execute(
        "INSERT INTO task_changes (task_id, field, old_value, new_value, reason,"
        " actor_id, actor_name, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (task_id, field, int(old_value or 0), int(new_value or 0), reason or "",
         actor_id, actor_name or "", now_ms()),
    )


def list_task_changes(task_id: str, path=None) -> List[Dict[str, Any]]:
    return _rows(connection(path),
                 "SELECT * FROM task_changes WHERE task_id=? ORDER BY created_at DESC, rowid DESC",
                 (task_id,))


# --- events ------------------------------------------------------------------


def add_event(
    conn,
    flow_id: str,
    node_id: str,
    actor_id: str,
    actor_name: str,
    action: str,
    detail: Optional[Any] = None,
) -> None:
    """Append to the operation log, inside the caller's transaction.

    The log entry is written in the same transaction as the change it describes:
    an operation that rolls back must not leave a record claiming it happened
    (which is why this takes an open connection rather than opening its own).
    """
    if action and action not in EVENT_ACTIONS:
        raise CollabStoreError(f"unknown event action: {action}")
    conn.execute(
        "INSERT INTO events (flow_id, node_id, actor_id, actor_name, action, detail,"
        " created_at) VALUES (?,?,?,?,?,?,?)",
        (flow_id, node_id or "", actor_id, actor_name or "", action,
         json.dumps(detail or {}, ensure_ascii=False), now_ms()),
    )


def log_event(flow_id: str, actor_id: str, actor_name: str, action: str,
              detail: Optional[Any] = None, node_id: str = "",
              path=None) -> None:
    """``add_event`` with a call-site-friendly argument order."""
    with transaction(path) as conn:
        add_event(conn, flow_id, node_id, actor_id, actor_name, action, detail)


def list_events(flow_id: str, node_id: str = "", limit: int = 200,
                path=None) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM events WHERE flow_id=?"
    params: List[Any] = [flow_id]
    if node_id:
        sql += " AND node_id=?"
        params.append(node_id)
    sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
    params.append(int(limit))
    rows = _rows(connection(path), sql, params)
    for row in rows:
        try:
            row["detail"] = json.loads(row.get("detail") or "{}")
        except ValueError:
            row["detail"] = {}
    return rows


# --- notifications (push idempotency) ----------------------------------------


def claim_notification(
    idempotency_key: str,
    flow_id: str,
    kind: str,
    target_userid: str,
    node_id: str = "",
    path=None,
) -> bool:
    """Reserve the right to send one notification. ``True`` means "send it now".

    ``INSERT OR IGNORE`` + ``rowcount`` is the whole dedupe: a replayed event, a
    scan that runs twice, or a process restart all find the key already there
    and skip. Committed with the business write, so a crash after commit cannot
    re-send (§9 / decision 94).
    """
    with transaction(path) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO collab_notifications (idempotency_key, flow_id,"
            " node_id, kind, target_userid, status, detail, created_at)"
            " VALUES (?,?,?,?,?, 'sent', '', ?)",
            (idempotency_key, flow_id, node_id or "", kind, target_userid, now_ms()),
        )
        return cur.rowcount == 1


def mark_notification(idempotency_key: str, status: str, detail: str = "",
                      path=None) -> None:
    """Leave a trace when the push failed. No retry follows (§10#12)."""
    if status not in ("sent", "failed"):
        raise CollabStoreError(f"bad notification status: {status}")
    with transaction(path) as conn:
        conn.execute(
            "UPDATE collab_notifications SET status=?, detail=? WHERE idempotency_key=?",
            (status, (detail or "")[:500], idempotency_key),
        )


def list_notifications(target_userid: str = "", limit: int = 100,
                       path=None) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM collab_notifications WHERE 1=1"
    params: List[Any] = []
    if target_userid:
        sql += " AND target_userid=?"
        params.append(target_userid)
    sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
    params.append(int(limit))
    return _rows(connection(path), sql, params)


# --- retention sweep helpers -------------------------------------------------


def retention_cutoff_ms(days: int) -> int:
    """Timestamp before which recycle-bin entries are eligible for purging."""
    return now_ms() - max(0, int(days)) * 24 * 60 * 60 * 1000
