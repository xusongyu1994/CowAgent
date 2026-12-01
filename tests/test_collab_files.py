"""B3 self-checks for collaboration file handling.

The interesting assertions are about what is *left behind*: a rejected upload
must leave neither a row nor a ``.part`` file, the recycle bin must keep bytes
until it is emptied or swept, and the export must neither lose a file nor hand
back a temp archive nobody deletes.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from agent.collab import files, service, store
from agent.collab.errors import BadExtension, FileTooLarge, Invalid, NotVisible, QuotaExceeded
from config import conf

MB = 1024 * 1024


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    store.close_all()
    made = service.create_flow("owner01", "导出测试流程", root_title="根节点",
                               names={"owner01": "张三"})
    flow_id = made["flow_id"]
    root = made["root_node_id"]
    child = service.create_node("owner01", flow_id, root, "资质审核")["id"]
    env = {
        "ids": {"flow": flow_id, "root": root, "child": child},
        "root_dir": Path(conf()["collab_files_root"]),
    }
    yield env
    store.close_all()


def upload(env, name="报价单.pdf", data=b"hello", kind="result",
           node="root", userid="owner01", **kw):
    return service.upload_file(userid, env["ids"]["flow"], env["ids"][node], name,
                               [data], kind=kind, name="张三", **kw)


def disk_files(env):
    return sorted(p.name for p in (env["root_dir"] / "files").rglob("*") if p.is_file())


# --- disk reserve (§10#38) ---------------------------------------------------


def test_disk_share_guard_refuses_a_nearly_full_volume(env, monkeypatch):
    """B3 DoD ②：协作盘余量低于 10%（可配）时全局拒绝上传."""
    monkeypatch.setattr(files, "disk_total_bytes", lambda: 1000 * MB)
    monkeypatch.setattr(files, "disk_free_bytes", lambda: 50 * MB)      # 只剩 5%

    with pytest.raises(QuotaExceeded) as exc:
        upload(env, "x.pdf", b"hello")

    assert "余量" in str(exc.value) and disk_files(env) == []


def test_a_volume_with_room_still_accepts_uploads(env, monkeypatch):
    monkeypatch.setattr(files, "disk_total_bytes", lambda: 1000 * MB)
    monkeypatch.setattr(files, "disk_free_bytes", lambda: 500 * MB)     # 余 50%

    assert upload(env, "x.pdf", b"hello")["display_name"] == "x.pdf"


def test_the_share_guard_can_be_switched_off(env, monkeypatch):
    monkeypatch.setattr(files, "disk_total_bytes", lambda: 1000 * MB)
    monkeypatch.setattr(files, "disk_free_bytes", lambda: 70 * MB)      # 7%

    # 默认 10%：需要留 100MB，70MB 不够 → 拒
    with pytest.raises(QuotaExceeded):
        upload(env, "x.pdf", b"hello")

    # 关掉百分比：只剩 64MB 绝对余量这一条闸门，70MB 够用 → 放行
    monkeypatch.setitem(conf(), "collab_min_free_percent", 0)
    assert upload(env, "x.pdf", b"hello")["size"] == 5

    # 关掉百分比不等于关掉全部：连文件都放不下时仍然拒
    monkeypatch.setattr(files, "disk_free_bytes", lambda: 1 * MB)
    with pytest.raises(QuotaExceeded):
        upload(env, "big.zip", b"x" * (20 * MB))


def test_streaming_upload_also_respects_the_disk_reserve(env, monkeypatch):
    """分块上传没有声明大小时预检拿不到 size，必须边写边管."""
    monkeypatch.setattr(files, "disk_total_bytes", lambda: 1000 * MB)
    monkeypatch.setattr(files, "disk_free_bytes", lambda: 100 * MB)     # 10% → 需保留 100MB

    with pytest.raises(QuotaExceeded):
        upload(env, "big.zip", b"x" * (30 * MB), declared_size=0)

    assert disk_files(env) == []                    # 半截 .part 也不许留下


def test_an_unreadable_volume_does_not_block_uploads(env, monkeypatch):
    """读不到磁盘信息 ≠ 磁盘满了：跳过这道闸门，别把用户挡在门外."""
    monkeypatch.setattr(files, "disk_total_bytes", lambda: None)
    monkeypatch.setattr(files, "disk_free_bytes", lambda: None)

    assert upload(env, "x.pdf", b"hello")["size"] == 5


def test_a_full_volume_refuses_even_the_first_chunk(env, monkeypatch):
    """确认为 0 余量（≠ 读不到）时连第一块都拒，别把"满了"当成"没闸门"."""
    monkeypatch.setattr(files, "disk_total_bytes", lambda: 1000 * MB)
    monkeypatch.setattr(files, "disk_free_bytes", lambda: 0)

    with pytest.raises(QuotaExceeded) as exc:
        upload(env, "x.pdf", b"hello", declared_size=0)
    assert "余量" in str(exc.value)
    assert disk_files(env) == [] and store.list_files([env["ids"]["flow"]]) == []


# --- extensions and preview --------------------------------------------------


def test_extension_whitelist_accepts_office_and_images():
    for name in ("报价单.pdf", "清单.XLSX", "现场.JPG", "说明.docx", "记录.mp4",
                 "包.zip", "数据.csv"):
        assert files.check_ext(name)


@pytest.mark.parametrize("name", [
    "病毒.exe", "脚本.ps1", "页面.html", "网页.htm", "矢量.svg", "宏.js",
    "没有扩展名", "古怪.xyz", "文档.docm", "",
])
def test_extension_whitelist_rejects_dangerous_and_unknown(name):
    """Executables *and* anything a browser would run inline are refused (§5.4)."""
    with pytest.raises(BadExtension) as exc:
        files.check_ext(name)
    assert exc.value.code == 415


def test_inline_preview_is_limited_to_safe_formats():
    assert files.inline_kind("图.png") == "image"
    assert files.inline_kind("合同.pdf") == "pdf"
    assert files.inline_kind("清单.csv") == "text"
    assert files.inline_kind("方案.docx") == ""          # download-only
    assert files.inline_kind("录像.mp4") == ""
    assert files.content_type("合同.pdf") == "application/pdf"
    assert files.content_type("未知.bin") == "application/octet-stream"


def test_content_disposition_carries_both_ascii_and_utf8_names():
    header = files.content_disposition({"display_name": "报价单 v2.xlsx"}, inline=False)
    assert header.startswith("attachment;")
    assert 'filename="' in header and "filename*=UTF-8''" in header
    assert "%E6%8A%A5" in header                          # 报, percent-encoded
    inline = files.content_disposition({"display_name": "x.png"}, inline=True)
    assert inline.startswith("inline;")


def test_safe_filename_strips_path_and_control_characters():
    # Leading dots are stripped too, so a sanitised name can never be read as a
    # parent-directory hop or as a hidden file.
    assert files.safe_filename("../../etc/passwd") == "_.._etc_passwd"
    # CR/LF are erased outright rather than substituted: they are the header
    # injection characters, and a name without them cannot break a response.
    assert files.safe_filename("a\r\nb.txt") == "ab.txt"
    assert files.safe_filename("   ") == "file"


# --- upload ------------------------------------------------------------------


def test_upload_writes_bytes_and_row_with_the_designed_layout(env):
    row = upload(env, "报价单.pdf", b"%PDF-1.4 payload", kind="result", node="child")

    assert row["display_name"] == "报价单.pdf" and row["orig_name"] == "报价单.pdf"
    assert row["stored_name"] == f"{row['id']}.pdf"       # disk name is the id
    assert row["rel_path"] == f"files/{env['ids']['flow']}/{env['ids']['child']}/result/{row['id']}.pdf"
    assert row["size"] == len(b"%PDF-1.4 payload")
    assert row["mime"] == "application/pdf"

    path = files.abs_path(row)
    assert path.is_file() and path.read_bytes() == b"%PDF-1.4 payload"
    assert disk_files(env) == [f"{row['id']}.pdf"]        # no .part left behind
    assert [e["action"] for e in service.list_events(env["ids"]["flow"], "owner01")][0] \
        == "file.upload"


def test_same_name_twice_keeps_both_files(env):
    first = upload(env, "合同.pdf", b"one")
    second = upload(env, "合同.pdf", b"two")

    assert (first["display_name"], second["display_name"]) == ("合同.pdf", "合同(2).pdf")
    assert len(disk_files(env)) == 2
    assert files.abs_path(first).read_bytes() == b"one"
    assert files.abs_path(second).read_bytes() == b"two"


def test_oversize_upload_leaves_nothing_behind(env, monkeypatch):
    monkeypatch.setitem(conf(), "collab_max_file_mb", 0)   # cap = 0 bytes

    with pytest.raises(FileTooLarge) as exc:
        upload(env, "大文件.pdf", b"x")                    # caught while streaming
    assert exc.value.code == 413
    assert store.list_files([env["ids"]["flow"]]) == []
    assert disk_files(env) == []                          # the .part was removed
    assert not list((env["root_dir"] / "files").rglob("*.part"))


def test_quota_is_enforced_while_streaming_and_counts_the_recycle_bin(env, monkeypatch):
    monkeypatch.setitem(conf(), "collab_flow_quota_mb", 1)  # 1MB per flow
    first = upload(env, "a.zip", b"z" * (600 * 1024))
    assert files.flow_usage_bytes(env["ids"]["flow"]) == 600 * 1024

    # No declared size (that is how the upload path streams), so the quota has to
    # be caught as the bytes arrive — and the aborted upload must leave nothing.
    with pytest.raises(QuotaExceeded) as exc:
        upload(env, "b.zip", b"z" * (600 * 1024))
    assert exc.value.code == 507
    assert len(disk_files(env)) == 1                       # only the first file
    assert not list((env["root_dir"] / "files").rglob("*.part"))
    assert len(store.list_files([env["ids"]["flow"]])) == 1

    # Freeing room the real way: delete it (the bin still counts), then purge.
    service.delete_file("owner01", env["ids"]["flow"], first["id"], "张三")
    with pytest.raises(QuotaExceeded):
        upload(env, "c.zip", b"z" * (600 * 1024))          # bin bytes still count
    service.purge_file("owner01", env["ids"]["flow"], first["id"], "张三")
    assert upload(env, "d.zip", b"z" * (600 * 1024))["size"] == 600 * 1024


def test_empty_upload_is_rejected(env):
    with pytest.raises(Invalid):
        upload(env, "空.pdf", b"")
    assert disk_files(env) == []


def test_a_failed_row_insert_removes_the_bytes_it_just_renamed(env, monkeypatch):
    """行写在 rename 之后：库失败时既不能留"有行无文件"，也不能留裸文件."""
    def boom(**kwargs):
        raise RuntimeError("db is down")

    monkeypatch.setattr(files.store, "add_file_with_name", boom)

    with pytest.raises(RuntimeError):
        upload(env, "x.pdf", b"x")

    assert disk_files(env) == []                            # 已 rename 的文件被回收
    assert store.list_files([env["ids"]["flow"]]) == []     # 没有半截行


def test_unknown_kind_is_rejected(env):
    with pytest.raises(Invalid):
        upload(env, "x.pdf", b"x", kind="secret")


def test_upload_needs_edit_rights_on_the_node(env):
    store.add_flow_member(env["ids"]["flow"], "viewer01", "王五")   # flow member only
    with pytest.raises(service.Forbidden):
        upload(env, "x.pdf", b"x", userid="viewer01")


# --- recycle bin -------------------------------------------------------------


def test_recycle_bin_three_states(env):
    row = upload(env, "报告.pdf", b"payload")
    path = files.abs_path(row)

    service.delete_file("owner01", env["ids"]["flow"], row["id"], "张三")
    trash = service.trash_view("owner01", env["ids"]["flow"])
    assert [t["id"] for t in trash] == [row["id"]]
    assert trash[0]["remain_days"] == 30 and trash[0]["expired"] is False
    assert path.is_file()                                  # bytes stay put
    assert store.list_files([env["ids"]["flow"]]) == []     # hidden from file views

    service.restore_file("owner01", env["ids"]["flow"], row["id"], "张三")
    assert service.trash_view("owner01", env["ids"]["flow"]) == []
    assert len(store.list_files([env["ids"]["flow"]])) == 1

    service.delete_file("owner01", env["ids"]["flow"], row["id"], "张三")
    service.purge_file("owner01", env["ids"]["flow"], row["id"], "张三")
    assert files.abs_path(row).exists() is False            # bytes gone
    assert store.get_file(row["id"]) is None                # row gone
    assert service.trash_view("owner01", env["ids"]["flow"]) == []


def test_retention_sweep_only_takes_expired_files(env):
    old = upload(env, "旧的.pdf", b"old")
    fresh = upload(env, "新的.pdf", b"new")
    service.delete_file("owner01", env["ids"]["flow"], old["id"], "张三")
    service.delete_file("owner01", env["ids"]["flow"], fresh["id"], "张三")

    backdated = store.now_ms() - 31 * 24 * 60 * 60 * 1000
    with store.transaction() as conn:
        conn.execute("UPDATE files SET deleted_at=? WHERE id=?", (backdated, old["id"]))

    assert service.retention_sweep() == 1
    assert store.get_file(old["id"]) is None
    assert not files.abs_path(old).exists()
    assert store.get_file(fresh["id"]) is not None          # untouched
    assert files.abs_path(fresh).is_file()
    assert [t["remain_days"] for t in service.trash_view("owner01", env["ids"]["flow"])] == [30]


def test_clear_trash_removes_every_row_and_byte(env):
    first = upload(env, "a.pdf", b"a")
    second = upload(env, "b.pdf", b"b")
    service.delete_file("owner01", env["ids"]["flow"], first["id"], "张三")
    service.delete_file("owner01", env["ids"]["flow"], second["id"], "张三")

    rows = service.clear_trash("owner01", env["ids"]["flow"], "张三")

    assert {r["id"] for r in rows} == {first["id"], second["id"]}
    assert store.trash_rows([env["ids"]["flow"]]) == []
    assert not any(files.abs_path(r).exists() for r in (first, second))


# --- path safety -------------------------------------------------------------


def test_abs_path_refuses_to_escape_the_collab_root(env):
    row = dict(store.require_file(upload(env, "x.pdf", b"x")["id"]))
    row["rel_path"] = "../../etc/passwd"
    with pytest.raises(NotVisible):
        files.abs_path(row)
    assert files.exists(row) is False


def test_abs_path_refuses_a_row_without_a_path(env):
    with pytest.raises(NotVisible):
        files.abs_path({"id": "fil_x", "rel_path": ""})


def test_streaming_reports_a_missing_file(env):
    row = upload(env, "x.pdf", b"x")
    files.abs_path(row).unlink()
    with pytest.raises(NotVisible):
        list(files.stream_file(row))


def test_stream_file_returns_the_bytes_in_chunks(env):
    row = upload(env, "x.pdf", b"0123456789")
    assert b"".join(files.stream_file(row, chunk_size=3)) == b"0123456789"


def test_disk_free_space_is_readable(env):
    assert files.disk_free_bytes() > 0


# --- ZIP export --------------------------------------------------------------


def test_volume_planner_splits_by_size_and_keeps_oversized_files(env):
    rows = [{"size": 400 * 1024}, {"size": 400 * 1024}, {"size": 400 * 1024}]
    volumes = files.plan_volumes(rows, volume_bytes=1 * MB)
    assert [len(v) for v in volumes] == [2, 1]

    big = [{"size": 5 * MB}]
    assert [len(v) for v in files.plan_volumes(big, volume_bytes=1 * MB)] == [1]


def test_zip_member_names_mirror_the_tree_and_number_duplicates():
    seen = {}
    prefix = "供应商准入评审"
    row = {"node_title": "资质审核", "display_name": "报价单.xlsx"}
    assert files._member_name(prefix, dict(row), seen) == "供应商准入评审/资质审核/报价单.xlsx"
    assert files._member_name(prefix, dict(row), seen) == \
        "供应商准入评审/资质审核/报价单(2).xlsx"


def test_export_zip_writes_readable_volumes_and_cleans_up(env, tmp_path):
    upload(env, "报价单.pdf", b"first", kind="result", node="child")
    upload(env, "附件.png", b"second", kind="discussion", node="root")

    volumes = files.export_zip(env["ids"]["flow"], "导出测试流程",
                               volume_bytes=1 * MB, )
    assert len(volumes) == 1
    assert volumes[0]["name"] == f"导出测试流程_{_stamp()}.zip" or \
        volumes[0]["name"].startswith("导出测试流程_")
    assert volumes[0]["entries"] == 2

    with zipfile.ZipFile(volumes[0]["path"]) as zf:
        names = sorted(zf.namelist())
    assert names == [files.MANIFEST_NAME, "根节点/附件.png", "资质审核/报价单.pdf"]

    files.cleanup_export(volumes)
    assert all(not Path(v["path"]).exists() for v in volumes)


def manifest_paths(manifest: str) -> list:
    """清单里第 4 列（zip 内路径）。先切掉表头 —— 否则"zip 内路径"这个表头
    自己也会被算成一行（第一版就踩了这个，断言里多出一项）。"""
    body = manifest.split("流程\t节点\t原展示名\tzip 内路径", 1)[-1]
    return [line.split("\t")[3] for line in body.splitlines() if "\t" in line]


def test_manifest_lists_every_entry_with_its_path(env):
    """决策 69：卷内带 `_清单.txt`，列出「流程 / 节点 / 原展示名 / zip 内路径」."""
    upload(env, "报价单.pdf", b"x", kind="result", node="child")

    volumes = files.export_zip(env["ids"]["flow"], "导出测试流程")
    try:
        with zipfile.ZipFile(volumes[0]["path"]) as zf:
            manifest = zf.read(files.MANIFEST_NAME).decode("utf-8")
            entries = set(zf.namelist()) - {files.MANIFEST_NAME}
    finally:
        files.cleanup_export(volumes)

    assert "流程\t节点\t原展示名\tzip 内路径" in manifest      # 表头
    assert "第 1 / 1 卷" in manifest                          # 分卷可辨认
    assert "\r\n" in manifest                                 # CRLF：记事本打开不连成一行
    listed = manifest_paths(manifest)
    assert listed == ["资质审核/报价单.pdf"]
    assert set(listed) == entries                             # 清单路径 = 卷内真实条目
    assert "\t资质审核\t报价单.pdf\t" in manifest              # 节点列 / 原名列


def test_manifest_numbers_duplicate_names_like_the_zip(env):
    """同名文件在卷内加序号，清单里必须与真实路径**逐字一致**（否则核对无意义）."""
    first = upload(env, "清单.xlsx", b"1", node="child")
    second = upload(env, "清单.xlsx", b"2", node="child")
    # 上传会自动去重展示名，这里手工造成"同名"来压 _member_name 的编号分支
    rows = [dict(first, display_name="清单.xlsx"), dict(second, display_name="清单.xlsx")]

    volumes = files.export_rows(rows, "导出测试流程")
    try:
        with zipfile.ZipFile(volumes[0]["path"]) as zf:
            entries = set(zf.namelist()) - {files.MANIFEST_NAME}
            manifest = zf.read(files.MANIFEST_NAME).decode("utf-8")
    finally:
        files.cleanup_export(volumes)

    assert entries == {"资质审核/清单.xlsx", "资质审核/清单(2).xlsx"}
    assert set(manifest_paths(manifest)) == entries


def test_cross_flow_export_prefixes_by_flow(env):
    """跨流程导出：卷内目录多一层 `{流程名}/`，清单的"流程"列也填上（决策 69）."""
    row = upload(env, "甲.pdf", b"a", node="root")
    row["node_title"] = "根节点"
    row["flow_title"] = "供应商准入评审"

    volumes = files.export_rows([row], prefix_by_flow=True,
                                flow_titles={row["flow_id"]: "供应商准入评审"})
    try:
        with zipfile.ZipFile(volumes[0]["path"]) as zf:
            entries = set(zf.namelist()) - {files.MANIFEST_NAME}
            manifest = zf.read(files.MANIFEST_NAME).decode("utf-8")
    finally:
        files.cleanup_export(volumes)

    assert entries == {"供应商准入评审/根节点/甲.pdf"}
    assert "供应商准入评审\t根节点\t甲.pdf\t供应商准入评审/根节点/甲.pdf" in manifest


def test_export_skips_files_whose_bytes_are_gone(env):
    row = upload(env, "丢了.pdf", b"x")
    files.abs_path(row).unlink()

    volumes = files.export_zip(env["ids"]["flow"], "导出测试流程")
    try:
        with zipfile.ZipFile(volumes[0]["path"]) as zf:
            assert zf.namelist() == [files.MANIFEST_NAME]     # skipped, not crashed
            manifest = zf.read(files.MANIFEST_NAME).decode("utf-8")
    finally:
        files.cleanup_export(volumes)
    # 清单的价值就在这里：少了谁、为什么，写得出来
    assert "（未打包：源文件缺失）" in manifest


def test_export_can_be_limited_to_some_nodes(env):
    upload(env, "只导这个.pdf", b"x", node="child")
    upload(env, "不要这个.pdf", b"y", node="root")

    volumes = files.export_zip(env["ids"]["flow"], "导出测试流程",
                               node_ids=[env["ids"]["child"]])
    try:
        with zipfile.ZipFile(volumes[0]["path"]) as zf:
            assert sorted(zf.namelist()) == [files.MANIFEST_NAME, "资质审核/只导这个.pdf"]
    finally:
        files.cleanup_export(volumes)


def test_zip_volume_name_suffixes_only_after_the_first():
    assert files.zip_volume_name("流程", 1, stamp="20261008_1200") == "流程_20261008_1200.zip"
    assert files.zip_volume_name("流程", 2, stamp="20261008_1200") == "流程_20261008_1200_2.zip"


def _stamp() -> str:
    import time
    return time.strftime("%Y%m%d_%H%M")


def test_size_helpers_are_human_readable():
    assert files._human_size(0) == "0B"
    assert files._human_size(2048) == "2.0KB"
    assert files._human_size(5 * MB) == "5.0MB"
