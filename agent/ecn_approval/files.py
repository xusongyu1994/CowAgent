"""Attachment storage for the ECN module.

The pipeline is the same discipline the legacy shared-files module uses (方案 §决策 12:
"复用流式落盘与回收站"): bytes land in ``{file_id}{ext}.part`` and are renamed
into place **before** the row is written, so a failed or interrupted upload leaves
neither a half file nor a row pointing at nothing.

It is a *copy*, not an import. ECN owns its root, DB and lock, and the design
requires the two modules to stay independently deployable, so nothing here
depends on the legacy module. The differences that matter:

- quota is **per instance** (``ecn_flow_quota_mb``, design default 500MB) and the
  recycle bin counts towards it — those bytes are still on disk until the sweep;
- CAD formats (``.dwg`` / ``.step`` …) are whitelisted: drawing revisions are the
  point of an engineering change;
- every row carries ``instance_id`` + ``node_key`` (and optionally ``field_key``
  for the attachment-type form fields), because an ECN attachment always belongs
  to the node that was current when it was uploaded.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

from common import state_dir
from common.log import logger

from agent.ecn_approval import bootstrap as ecn_bootstrap
from agent.ecn_approval import store
from agent.ecn_approval.errors import (
    BadExtension, FileTooLarge, Invalid, NotVisible, QuotaExceeded,
)

MB = 1024 * 1024
STREAM_CHUNK = 256 * 1024

# Extension whitelist. Office documents, pictures and CAD files are what an ECN
# exchanges; anything executable is out. The legacy list plus the drawing
# formats that only an engineering change produces (方案 §9.4 / §13 T35).
ALLOWED_EXTS = {
    # images
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp",
    # documents
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    # text / data
    ".txt", ".md", ".csv", ".json", ".xml", ".log",
    # archives
    ".zip",
    # media
    ".mp3", ".m4a", ".wav", ".amr", ".mp4", ".mov", ".avi", ".mkv",
    # CAD / drawings (ECN-specific)
    ".dwg", ".dxf", ".step", ".stp", ".igs", ".iges",
}

# Refused even though some look harmless: every one of these can be executed, or
# made to run script in a browser that inlines it.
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
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
    ".amr": "audio/amr", ".mp4": "video/mp4", ".mov": "video/quicktime",
    ".avi": "video/x-msvideo", ".mkv": "video/x-matroska",
    ".dwg": "application/acad", ".dxf": "application/dxf",
    ".step": "application/step", ".stp": "application/step",
    ".igs": "model/iges", ".iges": "model/iges",
}

_UNSAFE_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_UNSAFE_SEG = re.compile(r"[^A-Za-z0-9_.-]")


# --- names and extensions -----------------------------------------------------


def ext_of(filename: str) -> str:
    """Lower-case extension *including* the dot (``.pdf``); ``""`` when none."""
    return Path(filename or "").suffix.lower()


def check_ext(filename: str) -> str:
    """Validate one upload's extension; returns the normalised one.

    A file with no extension is refused rather than guessed at: the extension is
    the only signal available about what a browser will do with the bytes.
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
    """``image`` / ``pdf`` / ``text`` when the file may render inline, else ``""``."""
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
    """A filename safe for ``Content-Disposition`` (mirrors the legacy file layer)."""
    cleaned = _UNSAFE_NAME_CHARS.sub("_", (name or "").replace("\r", "").replace("\n", ""))
    cleaned = cleaned.strip().strip(".")
    return cleaned or fallback


def human_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{size:.1f}GB"          # pragma: no cover - loop always returns


# --- paths --------------------------------------------------------------------


def root() -> Path:
    return state_dir.ecn_root(ensure=True)


def _safe_seg(value: str, fallback: str = "_") -> str:
    """One path segment from an id/node key; keeps ``.`` and ``-`` only."""
    cleaned = _UNSAFE_SEG.sub("_", (value or "").strip())
    return cleaned.strip(".") or fallback


def file_rel_path(instance_id: str, node_key: str, file_id: str, ext: str) -> str:
    """Disk location: ``files/{instance}/{node or "_"}/{file_id}{ext}``.

    The stored name is the id, so two uploads called ``图纸.dwg`` never collide;
    the node segment keeps hand-browsing the volume readable.
    """
    ext = ext if not ext or ext.startswith(".") else f".{ext}"
    return (f"files/{_safe_seg(instance_id)}/{_safe_seg(node_key)}/"
            f"{_safe_seg(file_id)}{ext}")


def abs_path(file_row: Dict[str, Any]) -> Path:
    """Absolute path of a file row, refusing anything outside the ECN root."""
    rel = (file_row.get("path") or "").replace("\\", "/").lstrip("/")
    if not rel:
        raise NotVisible("附件记录缺少路径")
    base = root().resolve()
    try:
        resolved = (base / rel).resolve()
    except OSError:                                  # pragma: no cover - bad path
        raise NotVisible("附件路径无效")
    if base != resolved and base not in resolved.parents:
        raise NotVisible("附件路径越界")
    return resolved


def exists(file_row: Dict[str, Any]) -> bool:
    try:
        return abs_path(file_row).is_file()
    except NotVisible:
        return False


def _part_path(final: Path) -> Path:
    return final.with_name(final.name + ".part")


# --- limits -------------------------------------------------------------------


def _conf_int(key: str, default: int) -> int:
    """Read an int from config, treating only *missing* as absent.

    ``conf().get(key) or default`` would swallow a configured ``0``: an admin who
    sets ``ecn_max_file_mb = 0`` means "accept no uploads", not "50MB".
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
    return _conf_int("ecn_max_file_mb", 50) * MB


def instance_quota_bytes() -> int:
    return _conf_int("ecn_flow_quota_mb", 500) * MB


def min_free_percent() -> int:
    """Keep this share of the volume free (``0`` disables the percentage rule)."""
    return max(0, min(90, _conf_int("ecn_min_free_percent", 10)))


def trash_days() -> int:
    return max(1, _conf_int("ecn_trash_days", 30))


def disk_free_bytes() -> Optional[int]:
    """Free space on the ECN volume (``None`` when it cannot be read).

    ``None`` and ``0`` are different answers: an unreadable volume must not lock
    users out, while a full one must refuse the first byte.
    """
    try:
        return shutil.disk_usage(str(root())).free
    except OSError as exc:                           # pragma: no cover - odd mounts
        logger.warning("ecn: cannot read free space of %s: %s", root(), exc)
        return None


def disk_total_bytes() -> Optional[int]:
    """Capacity of the ECN volume (``None`` when it cannot be read)."""
    try:
        return shutil.disk_usage(str(root())).total
    except OSError as exc:                           # pragma: no cover - odd mounts
        logger.warning("ecn: cannot read capacity of %s: %s", root(), exc)
        return None


def disk_reserve_bytes(incoming: int = 0, total: Optional[int] = None) -> int:
    """How much room must remain after an upload of ``incoming`` bytes.

    Whichever bites first: a working margin (filling the volume breaks the
    database too) or the configured percentage of the whole volume.
    """
    if total is None:
        total = disk_total_bytes()
    share = int(total or 0) * min_free_percent() // 100
    return max(int(incoming or 0) + 64 * MB, share)


def instance_usage_bytes(instance_id: str) -> int:
    return store.file_usage(store.connection(), instance_id)


def check_upload(instance_id: str, filename: str, incoming: int) -> str:
    """Validate one upload against whitelist, size cap, instance quota and disk.

    All checks run *before* a byte is written, so a rejected upload leaves no
    partial file behind. Returns the normalised extension.
    """
    ext = check_ext(filename)
    size = int(incoming or 0)
    if size > max_file_bytes():
        raise FileTooLarge(
            f"单个附件不能超过 {max_file_bytes() // MB}MB（当前 {human_size(size)}）")
    used = instance_usage_bytes(instance_id)
    quota = instance_quota_bytes()
    if used + size > quota:
        raise QuotaExceeded(
            f"本单附件空间不足：已用 {human_size(used)} / {human_size(quota)}"
            f"（含回收站，到期自动清理）")
    free = disk_free_bytes()
    reserve = disk_reserve_bytes(size)
    if free is not None and free < reserve:
        raise QuotaExceeded(
            f"ECN 附件盘余量不足（剩余 {human_size(free)}，"
            f"需保留 {human_size(reserve)}）")
    return ext


# --- upload -------------------------------------------------------------------


def save_upload(
    instance_id: str,
    node_key: str,
    field_key: str,
    filename: str,
    chunks: Iterable[bytes],
    uploader: str,
    declared_size: int = 0,
    path=None,
) -> Dict[str, Any]:
    """Write one attachment and its row, in that order.

    ``declared_size`` only *pre-checks* (it is client-supplied); the cap, quota
    and disk reserve are enforced again while streaming, because a chunked
    upload without a length would otherwise slip straight past them.
    """
    ext = check_upload(instance_id, filename, declared_size)
    file_id = store.new_id("ecnf_")
    rel = file_rel_path(instance_id, node_key, file_id, ext)
    final = abs_path({"path": rel})
    final.parent.mkdir(parents=True, exist_ok=True)
    part = _part_path(final)

    written = 0
    cap = max_file_bytes()
    room = max(0, instance_quota_bytes() - instance_usage_bytes(instance_id))
    free_now = disk_free_bytes()
    reserve = disk_reserve_bytes(total=disk_total_bytes())
    disk_room = None if free_now is None else max(0, free_now - reserve)
    digest = hashlib.sha256()
    placed = False
    try:
        with open(part, "wb") as fh:
            for chunk in chunks:
                if not chunk:
                    continue
                written += len(chunk)
                if written > cap:
                    raise FileTooLarge(f"单个附件不能超过 {cap // MB}MB")
                if disk_room is not None and written > disk_room:
                    raise QuotaExceeded(
                        f"ECN 附件盘余量不足（剩余 {human_size(free_now)}，"
                        f"需保留 {human_size(reserve)}）")
                if written > room:
                    raise QuotaExceeded(
                        f"本单附件空间不足（仅剩 {human_size(room)}，"
                        f"含回收站，到期自动清理）")
                fh.write(chunk)
                digest.update(chunk)
        if written == 0:
            raise Invalid("上传内容为空")
        # Bytes first, row second: an orphan file left by a hard crash can be
        # removed by hand, while a row pointing at nothing would break download
        # and the PDF attachment list.
        os.replace(part, final)
        placed = True
        with store.transaction(path) as conn:
            fid = store.add_file(
                conn, instance_id=instance_id, node_key=node_key,
                field_key=field_key, name=filename, path=rel, size=written,
                mime=content_type(filename), uploader=uploader,
                sha256=digest.hexdigest(), preview_kind=inline_kind(filename),
            )
            row = store.get_file(conn, fid)
        if row is None:                              # pragma: no cover - row vanished
            raise Invalid("附件记录写入失败")
        return row
    except BaseException:
        _unlink(part)
        if placed:
            _unlink(final)
        raise


def _unlink(target: Path) -> None:
    try:
        if target.exists():
            target.unlink()
    except OSError as exc:                            # pragma: no cover - locked files
        logger.warning("ecn: cannot remove %s: %s", target, exc)


def delete_bytes(file_row: Dict[str, Any]) -> bool:
    """Physically remove an attachment's bytes (sweep only; delete = trash)."""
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
    """Remove now-empty ``node``/``instance`` directories, stopping at the root."""
    base = root().resolve()
    current = start.resolve()
    while current != base and base in current.parents:
        try:
            current.rmdir()                           # only succeeds when empty
        except OSError:
            return
        current = current.parent


# --- recycle bin ---------------------------------------------------------------


def _parse_iso(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(value or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def trash_entry(row: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """A recycle-bin row plus the "剩余天数" the UI shows."""
    days = trash_days()
    stamp = now or datetime.now()
    trashed = _parse_iso(row.get("trashed_at") or "")
    item = dict(row)
    if trashed is None:
        item["remain_days"] = days
        item["expired"] = False
        return item
    deadline = trashed + timedelta(days=days)
    remain = deadline - stamp
    item["remain_days"] = max(0, -(-remain.total_seconds() // 86400))
    item["remain_days"] = int(item["remain_days"])
    item["expired"] = remain.total_seconds() <= 0
    return item


def purge_expired(instance_id: str = "", now: Optional[datetime] = None) -> int:
    """Retention sweep: drop recycle-bin attachments past ``ecn_trash_days``.

    Runs lazily when a recycle bin is viewed (there is no ECN scheduler yet), so
    the bin cannot grow forever without a background job. A read-only module
    still *lists* the bin — cleanup is skipped rather than failing the view.
    """
    if ecn_bootstrap.disabled() or ecn_bootstrap.read_only():
        return 0
    cutoff = ((now or datetime.now()) - timedelta(days=trash_days())
              ).strftime("%Y-%m-%dT%H:%M:%S")
    with store.transaction() as conn:
        rows = store.purge_trashed_files(conn, cutoff, instance_id=instance_id)
    for row in rows:
        delete_bytes(row)
    if rows:
        logger.info("ecn: retention sweep removed %s attachment(s)", len(rows))
    return len(rows)


# --- download ------------------------------------------------------------------


def content_disposition(row: Dict[str, Any], inline: bool) -> str:
    """``Content-Disposition`` with an ASCII fallback plus RFC 5987 name.

    Chinese names are the norm here, and a raw UTF-8 header is mangled by the
    clients that matter (WeCom's in-app browser among them), so both are sent.
    """
    name = safe_filename(row.get("name") or "file")
    ascii_name = name.encode("ascii", "ignore").decode("ascii") or "file"
    ascii_name = ascii_name.replace('"', "")
    disposition = "inline" if inline else "attachment"
    from urllib.parse import quote
    return (f"{disposition}; filename=\"{ascii_name}\";"
            f" filename*=UTF-8''{quote(name)}")


def stream_file(row: Dict[str, Any], chunk_size: int = STREAM_CHUNK) -> Iterator[bytes]:
    """Yield an attachment's bytes in chunks (constant memory)."""
    target = abs_path(row)
    if not target.is_file():
        raise NotVisible("附件不存在或已被清理")
    with open(target, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                return
            yield chunk
