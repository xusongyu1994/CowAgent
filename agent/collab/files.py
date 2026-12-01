"""File handling for collaboration: upload, recycle bin, download, ZIP export.

The database rows live in :mod:`agent.collab.store`; this module owns what
touches the disk. Three properties matter more than features here:

- **A file is never half-visible.** Bytes land in ``{stored_name}.part`` and are
  renamed into place *before* the row is written, so a failure leaves either
  nothing or a complete file — never a row pointing at absent bytes (§5.4).
- **The stored name is the id, the shown name is the user's.** ``{file_id}{ext}``
  on disk can never collide; ``报价单(2).xlsx`` is only ever a display value, which
  is what lets two people upload the same name and both keep it (§5.4).
- **Deleting is a state, not an unlink.** The recycle bin keeps the bytes for
  ``collab_trash_days``; only "彻底删除" and the retention sweep touch the disk (§5.5).

Quota counts the recycle bin too. That is deliberate: the thing being protected
is the disk, and bytes in the bin occupy it until the sweep runs (§10#33).
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from common import state_dir
from common.log import logger

from agent.collab import store
from agent.collab.errors import (
    BadExtension, CollabError, FileTooLarge, Invalid, NotVisible, QuotaExceeded,
)

MB = 1024 * 1024
ZIP_CHUNK = 256 * 1024
DEFAULT_VOLUME_MB = 512              # one ZIP volume never exceeds this (§4 决策 27)

# Extension whitelist (§5.4). Office documents and pictures are what a review
# process exchanges; the point of the list is that anything *executable* is out.
ALLOWED_EXTS = {
    # images
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
    # documents
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    # text / data
    ".txt", ".md", ".csv", ".json", ".xml", ".log",
    # archives
    ".zip",
    # media (evidence clips)
    ".mp3", ".m4a", ".wav", ".amr", ".mp4", ".mov", ".avi", ".mkv",
}

# Explicitly refused even though some look harmless: every one of these can be
# executed, or made to run script in a browser that inlines it (§5.4).
BLOCKED_EXTS = {
    ".exe", ".bat", ".cmd", ".com", ".scr", ".msi", ".dll", ".sys", ".jar",
    ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".hta", ".reg", ".lnk",
    ".sh", ".py", ".rb", ".pl", ".php", ".asp", ".aspx", ".jsp",
    ".html", ".htm", ".xhtml", ".svg", ".swf",
}

INLINE_IMAGE = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
INLINE_TEXT = {".txt", ".md", ".csv", ".json", ".xml", ".log"}
INLINE_PDF = {".pdf"}

_CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".xml": "text/xml; charset=utf-8", ".log": "text/plain; charset=utf-8",
    ".zip": "application/zip",
    # Office documents: without these the browser falls back to
    # application/octet-stream, which forces a download of files that are meant to
    # be saved with their real type (and makes the 阶段结果 card show "unknown").
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
    ".amr": "audio/amr", ".mp4": "video/mp4", ".mov": "video/quicktime",
    ".avi": "video/x-msvideo", ".mkv": "video/x-matroska",
}

_UNSAFE_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


# --- names and extensions ----------------------------------------------------


def ext_of(filename: str) -> str:
    """Lower-case extension *including* the dot (``.pdf``); ``""`` when none."""
    return Path(filename or "").suffix.lower()


def check_ext(filename: str) -> str:
    """Validate one upload's extension; returns the normalised one.

    A file with no extension is refused rather than guessed at: the extension is
    the only signal available about what a browser will do with the bytes, and a
    wrong guess is how an inline preview turns into a downloaded executable.
    """
    ext = ext_of(filename)
    if not ext:
        raise BadExtension(f"文件「{filename}」没有扩展名，无法上传")
    if ext in BLOCKED_EXTS:
        raise BadExtension(f"不允许上传 {ext} 文件")
    if ext not in ALLOWED_EXTS:
        raise BadExtension(f"不支持的文件类型 {ext}")
    return ext


def inline_kind(filename: str) -> str:
    """``image`` / ``pdf`` / ``text`` when the file may render inline, else ``""``.

    Office formats are download-only on purpose: rendering them needs a
    conversion pipeline, and a half-rendered .docx reads worse than a clean
    download (§8.4).
    """
    ext = ext_of(filename)
    if ext in INLINE_IMAGE:
        return "image"
    if ext in INLINE_PDF:
        return "pdf"
    if ext in INLINE_TEXT:
        return "text"
    return ""


def content_type(filename: str) -> str:
    return _CONTENT_TYPES.get(ext_of(filename), "application/octet-stream")


def safe_filename(name: str, fallback: str = "file") -> str:
    """A filename safe for ``Content-Disposition`` and for ZIP members.

    Path separators and control characters are replaced rather than stripped, so
    two different names never collapse into one by accident.
    """
    cleaned = _UNSAFE_NAME_CHARS.sub("_", (name or "").replace("\r", "").replace("\n", ""))
    cleaned = cleaned.strip().strip(".")
    return cleaned or fallback


def _human_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{size:.1f}GB"          # pragma: no cover - loop always returns


# --- paths -------------------------------------------------------------------


def root() -> Path:
    return state_dir.collab_root(ensure=True)


def abs_path(file_row: Dict[str, Any]) -> Path:
    """Absolute path of a file row, refusing anything outside the collab root.

    The row's ``rel_path`` is assembled by us, but it is still re-checked here:
    this is the function that turns database content into a filesystem read, and
    that boundary deserves its own guard (§5.4).
    """
    rel = (file_row.get("rel_path") or "").replace("\\", "/").lstrip("/")
    if not rel:
        raise NotVisible("文件记录缺少路径")
    base = root().resolve()
    target = (base / rel)
    try:
        resolved = target.resolve()
    except OSError:                                  # pragma: no cover - bad path
        raise NotVisible("文件路径无效")
    if base != resolved and base not in resolved.parents:
        raise NotVisible("文件路径越界")
    return resolved


def exists(file_row: Dict[str, Any]) -> bool:
    try:
        return abs_path(file_row).is_file()
    except NotVisible:
        return False


def _part_path(final: Path) -> Path:
    return final.with_name(final.name + ".part")


# --- limits ------------------------------------------------------------------


def _conf_int(key: str, default: int) -> int:
    """Read an int from config, treating only *missing* as absent.

    ``conf().get(key) or default`` would swallow a configured ``0``: an admin who
    sets ``collab_max_file_mb = 0`` means "accept no uploads", not "50MB", and the
    quota and retention windows deserve the same reading.
    """
    from config import conf

    value = conf().get(key)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def max_file_bytes() -> int:
    return _conf_int("collab_max_file_mb", 50) * MB


def flow_quota_bytes() -> int:
    return _conf_int("collab_flow_quota_mb", 5120) * MB


def flow_usage_bytes(flow_id: str, include_trash: bool = True) -> int:
    """Bytes this flow occupies — the recycle bin included by default.

    Counting the bin is what makes the quota a disk guarantee rather than a
    bookkeeping one: deleted-but-not-yet-swept bytes still fill the disk (§10#33).
    """
    sql = "SELECT COALESCE(SUM(size), 0) AS total FROM files WHERE flow_id=?"
    params: List[Any] = [flow_id]
    if not include_trash:
        sql += " AND deleted_at = 0"
    conn = store.connection()
    row = store._row(conn, sql, params)
    return int(row["total"]) if row else 0


def disk_free_bytes() -> Optional[int]:
    """Free space on the collaboration volume (``None`` when it cannot be read).

    ``None`` and ``0`` are deliberately different answers: an unreadable volume
    must not lock users out, while a volume with no room left must refuse the
    first byte. Collapsing both into ``0`` would turn "disk is full" into "no
    guard at all" (§10#38).
    """
    try:
        return shutil.disk_usage(str(root())).free
    except OSError as exc:                           # pragma: no cover - odd mounts
        logger.warning("collab: cannot read free space of %s: %s", root(), exc)
        return None


def disk_total_bytes() -> Optional[int]:
    """Capacity of the collaboration volume (``None`` when it cannot be read)."""
    try:
        return shutil.disk_usage(str(root())).total
    except OSError as exc:                           # pragma: no cover - odd mounts
        logger.warning("collab: cannot read capacity of %s: %s", root(), exc)
        return None


def min_free_percent() -> int:
    """Keep this share of the volume free (§10#38; 0 disables the guard)."""
    return max(0, min(90, _conf_int("collab_min_free_percent", 10)))


def disk_reserve_bytes(incoming: int = 0, total: Optional[int] = None) -> int:
    """How much room must remain after an upload of ``incoming`` bytes.

    Two rules, whichever bites first: a working margin (filling the volume
    breaks the database too), and the documented percentage of the whole volume
    — a big disk is exactly where "64MB left" is not enough notice. ``total``
    lets a caller that already read ``disk_usage`` pass the capacity in instead
    of paying for a second syscall; unknown capacity keeps only the margin.
    """
    if total is None:
        total = disk_total_bytes()
    share = int(total or 0) * min_free_percent() // 100
    return max(int(incoming or 0) + 64 * MB, share)


def check_upload(flow_id: str, filename: str, incoming: int) -> int:
    """Validate one upload against the whitelist, size cap, quota and free space.

    All four checks run *before* a byte is written, so a rejected upload never
    leaves a partial file behind. Returns the normalised extension.
    """
    ext = check_ext(filename)
    size = int(incoming or 0)
    if size > max_file_bytes():
        raise FileTooLarge(
            f"单个文件不能超过 {max_file_bytes() // MB}MB（当前 {_human_size(size)}）")
    used = flow_usage_bytes(flow_id)
    quota = flow_quota_bytes()
    if used + size > quota:
        raise QuotaExceeded(
            f"本流程空间不足：已用 {_human_size(used)} / {_human_size(quota)}"
            f"（含回收站，回收站文件到期自动清理）")
    free = disk_free_bytes()
    reserve = disk_reserve_bytes(size)
    if free is not None and free < reserve:
        raise QuotaExceeded(
            f"协作盘余量不足（剩余 {_human_size(free)}，"
            f"需保留 {_human_size(reserve)}：{min_free_percent()}% 余量 + 本次文件）")
    return ext


# --- upload ------------------------------------------------------------------


def save_upload(
    flow_id: str,
    node_id: str,
    kind: str,
    filename: str,
    chunks: Iterable[bytes],
    userid: str,
    name_of_user: str = "",
    node_title: str = "",
    message_id: str = "",
    declared_size: int = 0,
    path=None,
) -> Dict[str, Any]:
    """Write one uploaded file and its row.

    ``declared_size`` (the multipart part's ``Content-Length``, when the client
    sends one) only *pre-checks*; the cap is enforced again while streaming,
    because that header is client-supplied and truncating a 900MB upload after
    the fact would waste exactly the disk the cap exists to protect.
    """
    ext = check_upload(flow_id, filename, declared_size)
    file_id = store.new_id(store.FILE_PREFIX)
    final = abs_path({"rel_path": store.file_rel_path(flow_id, node_id, kind, file_id, ext)})
    final.parent.mkdir(parents=True, exist_ok=True)
    part = _part_path(final)

    written = 0
    cap = max_file_bytes()
    # The pre-check in ``check_upload`` only knows the size the *client* declared.
    # A streamed upload with no Content-Length would slip straight past the quota,
    # so the remaining room is computed once and enforced again as bytes arrive —
    # the same reason the per-file cap is re-checked below.
    room = max(0, flow_quota_bytes() - flow_usage_bytes(flow_id))
    # 磁盘余量也要**边写边管**：分块上传没有声明大小时，预检（check_upload）
    # 拿不到 size，只看预检会让"写满整块盘"从缝里钻过去。
    # ``None``（读不到磁盘）与 ``0``（确实没余量）必须分开：前者跳过这道闸门，
    # 后者连第一块都拒 —— 读不到磁盘信息不等于磁盘满了。
    # reserve 只算一次，报错文案与判定用同一组数字。
    free_now = disk_free_bytes()
    reserve = disk_reserve_bytes(total=disk_total_bytes())
    disk_room = None if free_now is None else max(0, free_now - reserve)
    placed = False
    try:
        with open(part, "wb") as fh:
            for chunk in chunks:
                if not chunk:
                    continue
                written += len(chunk)
                if written > cap:
                    raise FileTooLarge(f"单个文件不能超过 {cap // MB}MB")
                if disk_room is not None and written > disk_room:
                    raise QuotaExceeded(
                        f"协作盘余量不足（剩余 {_human_size(free_now)}，"
                        f"需保留 {_human_size(reserve)}）")
                if written > room:
                    raise QuotaExceeded(
                        f"本流程空间不足（仅剩 {_human_size(room)}，"
                        f"含回收站，回收站文件到期自动清理）")
                fh.write(chunk)
        if written == 0:
            raise Invalid("上传内容为空")
        # Bytes first, row second: an orphan file left by a hard crash can be
        # cleaned up by hand, while a row pointing at nothing would break both
        # download and export (§5.5, same reasoning as the purge path).
        os.replace(part, final)          # atomic: the file appears complete
        placed = True
        return store.add_file_with_name(
            flow_id=flow_id, node_id=node_id, kind=kind, orig_name=filename,
            ext=ext, size=written, userid=userid, name_of_user=name_of_user,
            message_id=message_id, node_title=node_title,
            mime=content_type(filename), file_id=file_id, path=path,
        )
    except BaseException:
        # Nothing half-written survives a failure: the ``.part`` is dropped and,
        # once the rename happened, the file it produced is dropped too. The row
        # is written last, so a DB failure can never leave a row without bytes.
        _unlink(part)
        if placed:
            _unlink(final)
        raise


def _unlink(target: Path) -> None:
    try:
        if target.exists():
            target.unlink()
    except OSError as exc:                            # pragma: no cover - locked files
        logger.warning("collab: cannot remove %s: %s", target, exc)


def delete_bytes(file_row: Dict[str, Any]) -> bool:
    """Physically remove a file's bytes (purge and retention sweep only)."""
    try:
        target = abs_path(file_row)
    except NotVisible:
        return False
    if not target.exists():
        return False
    _unlink(target)
    _prune_empty_dirs(target.parent)
    return True


def _prune_empty_dirs(start: Path) -> None:
    """Remove now-empty ``kind``/``node``/``flow`` directories, stopping at root."""
    base = root().resolve()
    current = start
    while current != base and base in current.parents:
        try:
            current.rmdir()                           # only succeeds when empty
        except OSError:
            return
        current = current.parent


# --- recycle bin -------------------------------------------------------------


def trash_entry(row: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    """A recycle-bin row plus the "剩余天数" the UI shows (§8.4)."""
    days = _conf_int("collab_trash_days", 30)
    stamp = now if now is not None else store.now_ms()
    deadline = int(row.get("deleted_at") or 0) + days * 24 * 60 * 60 * 1000
    remain_ms = deadline - stamp
    item = dict(row)
    item["remain_days"] = max(0, (remain_ms + 24 * 60 * 60 * 1000 - 1) // (24 * 60 * 60 * 1000))
    item["expired"] = remain_ms <= 0
    return item


def trash_view(flow_id: str, now: Optional[int] = None) -> List[Dict[str, Any]]:
    return [trash_entry(row, now) for row in store.trash_rows([flow_id])]


def purge_file(row: Dict[str, Any]) -> bool:
    """Delete bytes for one row (the DB row is removed by the caller)."""
    return delete_bytes(row)


def purge_expired(flow_ids: Optional[Sequence[str]] = None,
                  now: Optional[int] = None) -> int:
    """Retention sweep: drop recycle-bin files past ``collab_trash_days``.

    Called by the scheduler, not by a request: a user's request must never take
    the write lock to delete someone else's bin contents (§5.5).
    """
    days = _conf_int("collab_trash_days", 30)
    stamp = now if now is not None else store.now_ms()
    cutoff = stamp - days * 24 * 60 * 60 * 1000
    rows = store.purge_trash(flow_ids, older_than_ms=cutoff,
                             actor_id="system", actor_name="系统")
    removed = 0
    for row in rows:
        if delete_bytes(row):
            removed += 1
    if rows:
        logger.info("collab: retention sweep removed %s files (%s rows)",
                    removed, len(rows))
    return len(rows)


# --- download ----------------------------------------------------------------


def content_disposition(row: Dict[str, Any], inline: bool) -> str:
    """``Content-Disposition`` value with an ASCII fallback plus RFC 5987 name.

    Chinese names are the norm here, and a raw UTF-8 header would be mangled by
    the clients that matter (WeCom's in-app browser among them), so both forms
    are sent.
    """
    name = safe_filename(row.get("display_name") or row.get("stored_name") or "file")
    ascii_name = name.encode("ascii", "ignore").decode("ascii") or "file"
    ascii_name = ascii_name.replace('"', "")
    disposition = "inline" if inline else "attachment"
    from urllib.parse import quote
    return (f"{disposition}; filename=\"{ascii_name}\";"
            f" filename*=UTF-8''{quote(name)}")


def stream_file(row: Dict[str, Any], chunk_size: int = ZIP_CHUNK) -> Iterator[bytes]:
    """Yield a file's bytes in chunks (constant memory, any file size)."""
    target = abs_path(row)
    if not target.is_file():
        raise NotVisible("文件不存在或已被清理")
    with open(target, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                return
            yield chunk


# --- ZIP export --------------------------------------------------------------


def zip_volume_name(flow_title: str, index: int, stamp: Optional[str] = None) -> str:
    stamp = stamp or time.strftime("%Y%m%d_%H%M")
    base = safe_filename(flow_title, "协作流程")[:60]
    suffix = f"_{index}" if index > 1 else ""
    return f"{base}_{stamp}{suffix}.zip"


def plan_volumes(rows: Sequence[Dict[str, Any]], volume_bytes: int = 0
                 ) -> List[List[Dict[str, Any]]]:
    """Split files into ZIP volumes, each no larger than ``volume_bytes``.

    Volumes exist because the whole point of the export is that it *arrives*: a
    12GB single archive cannot be downloaded from a phone. A file bigger than one
    volume still gets its own volume rather than being dropped — silently losing a
    file would be worse than an oversized volume.
    """
    limit = volume_bytes or DEFAULT_VOLUME_MB * MB
    volumes: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    used = 0
    for row in rows:
        size = int(row.get("size") or 0)
        if current and used + size > limit:
            volumes.append(current)
            current, used = [], 0
        current.append(row)
        used += size
    if current:
        volumes.append(current)
    return volumes


MANIFEST_NAME = "_清单.txt"


def _manifest_text(rows: List[Any], index: int, total: int) -> str:
    """`_清单.txt` 的正文：流程 / 节点 / 原展示名 / zip 内路径（决策 69）。

    CRLF + UTF-8 —— 这个文件就是给人用记事本打开核对的（纯 LF 在旧记事本里会连成一行）。
    源文件缺失的条目**照样列出并标注**：清单的价值正是"zip 里少了谁、为什么"。
    """
    lines = [
        f"协作流程导出清单（第 {index} / {total} 卷）",
        "导出时间：" + time.strftime("%Y-%m-%d %H:%M"),
        "",
        "流程\t节点\t原展示名\tzip 内路径",
    ]
    for row, arcname, packed in rows:
        lines.append("\t".join([
            str(row.get("flow_title") or ""),
            str(row.get("node_title") or ""),
            str(row.get("display_name") or ""),
            arcname + ("" if packed else "（未打包：源文件缺失）"),
        ]))
    lines += ["", f"本卷共 {len(rows)} 个文件。"]
    return "\r\n".join(lines)


def build_volume(entries: Sequence[Dict[str, Any]], entries_prefix: str = "",
                 tmp_base: Optional[Path] = None,
                 flow_titles: Optional[Dict[str, str]] = None,
                 prefix_by_flow: bool = False, volume_index: int = 1,
                 volume_total: int = 1) -> Path:
    """Write one ZIP volume (plus its `_清单.txt`) to a temp file; return the path.

    A seekable temp file rather than a pure stream: ``zipfile`` rewrites the
    central directory at the end and cannot do that on a socket. Memory stays
    flat either way, and the volume cap bounds the temp file (§4 决策 27).

    ``prefix_by_flow``：跨流程导出时卷内目录为 `{流程名}/{节点标题}/{文件名}`（决策 69）。
    """
    tmp_dir = tmp_base or state_dir.tmp_dir(ensure=True)
    target = Path(tmp_dir) / f"collab_zip_{uuid.uuid4().hex[:8]}.zip"
    seen: Dict[str, int] = {}
    titles = flow_titles or {}
    listed: List[Any] = []
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for row in entries:
            prefix = entries_prefix
            if not prefix and prefix_by_flow:
                prefix = safe_filename(titles.get(row.get("flow_id") or "", ""), "")
            # 先取号、后判存在：编号只与输入顺序有关，不会因为某个文件缺失而整体错位
            arcname = _member_name(prefix, row, seen)
            source = abs_path(row)
            if not source.is_file():
                logger.warning("collab: export skips missing file %s", row.get("id"))
                listed.append((row, arcname, False))
                continue
            zf.write(source, arcname)
            listed.append((row, arcname, True))
        zf.writestr(MANIFEST_NAME, _manifest_text(listed, volume_index, volume_total))
    return target


def export_rows(rows: Sequence[Dict[str, Any]], flow_title: str = "",
                volume_bytes: int = 0, prefix_by_flow: bool = False,
                flow_titles: Optional[Dict[str, str]] = None,
                volume_name_base: str = "") -> List[Dict[str, Any]]:
    """分割并打包**给定的一批文件**（跨流程导出 / 按筛选导出，§8.4③ / 决策 69）.

    ``prefix_by_flow``：跨流程时卷内目录带 `{流程名}/` 一层；单流程不带（与文件视图一致）。
    """
    volumes = plan_volumes(rows, volume_bytes)
    titles = flow_titles or {}
    base = volume_name_base or flow_title or "协作流程"
    total = len(volumes)
    built: List[Dict[str, Any]] = []
    for index, entries in enumerate(volumes, start=1):
        path = build_volume(entries, flow_titles=titles, prefix_by_flow=prefix_by_flow,
                            volume_index=index, volume_total=total)
        built.append({
            "name": zip_volume_name(base, index),
            "path": str(path),
            "entries": len(entries),
            "size": path.stat().st_size if path.exists() else 0,
        })
    return built


def _member_name(prefix: str, row: Dict[str, Any], seen: Dict[str, int]) -> str:
    """``流程/节点/文件名`` with in-archive duplicates numbered.

    Duplicates are legal in ZIP but most extractors either overwrite silently or
    refuse, so the archive numbers them instead of losing one of two files that
    legitimately share a display name in different versions of a node.
    """
    node_part = safe_filename(row.get("node_title") or "节点", "节点")[:40]
    name = safe_filename(row.get("display_name") or "未命名文件")
    parts = [p for p in (safe_filename(prefix, "") if prefix else "", node_part) if p]
    stem, dot, ext = name.rpartition(".")
    base = f"{stem}.{ext}" if dot else name
    key = "/".join(parts + [base])
    count = seen.get(key, 0) + 1
    seen[key] = count
    if count > 1:
        base = f"{stem}({count}).{ext}" if dot else f"{base}({count})"
    return "/".join(parts + [base])


def export_zip(flow_id: str, flow_title: str, node_ids: Optional[Sequence[str]] = None,
               volume_bytes: int = 0) -> List[Dict[str, Any]]:
    """Plan the whole export: one entry per volume, each with a temp file path.

    The caller streams a volume and then deletes it, so an interrupted download
    does not accumulate temp archives. Node titles come from the node rows so the
    ZIP mirrors the tree the user sees, not the flat file list.
    """
    rows = store.list_files(flow_ids=[flow_id])
    if node_ids is not None:
        wanted = set(node_ids)
        rows = [r for r in rows if r["node_id"] in wanted]
    titles = {n["id"]: n["title"] for n in store.list_nodes(flow_id)}
    for row in rows:
        row.setdefault("node_title", titles.get(row["node_id"], ""))
        row["node_title"] = titles.get(row["node_id"], row.get("node_title") or "")
        row["flow_title"] = flow_title          # 清单里的"流程"列
    return export_rows(rows, flow_title, volume_bytes=volume_bytes)


def cleanup_export(volumes: Sequence[Dict[str, Any]]) -> None:
    for volume in volumes:
        try:
            Path(volume["path"]).unlink()
        except OSError:                               # pragma: no cover - best effort
            pass
