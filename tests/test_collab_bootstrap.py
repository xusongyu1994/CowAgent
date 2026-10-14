"""B0 的启动自检与单实例锁——**接线**部分的自测。

``test_collab_lock.py`` 证明锁本身能用；这里证明**启动路径真的用了它**，而且
用错的方式不会把整个控制台带下去：

- 锁被占用 → 只停协作模块（503），进程照常启动；
- 数据根不可写 → 只读可用（读得到、写不了）；
- 两者都要在 ``/api/collab/me`` 上如实告诉页面，并且停用时不再跑扫描。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent.collab import bootstrap, lock as collab_lock, store
from agent.collab.errors import Disabled
from config import conf

REPO_ROOT = Path(__file__).resolve().parent.parent

# A second *process* is the only honest way to test a cross-process lock: a lock
# file naming our own live PID is legitimately taken over (restart case).
_CHILD_HOLDER = (
    "import sys, time\n"
    "from config import conf\n"
    "conf()['collab_files_root'] = sys.argv[1]\n"
    "from agent.collab.lock import CollabLock\n"
    "print(CollabLock(sys.argv[1]).acquire().pid, flush=True)\n"
    "time.sleep(60)\n"
)


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setitem(conf(), "collab_files_root", str(tmp_path / "collab"))
    monkeypatch.setitem(conf(), "collab_enabled", True)
    store.close_all()
    bootstrap.reset_for_tests()
    yield tmp_path / "collab"
    collab_lock.release_current_lock()
    bootstrap.reset_for_tests()
    store.close_all()


def hold_lock_in_child(root) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", _CHILD_HOLDER, str(root)],
                            stdout=subprocess.PIPE, text=True, cwd=str(REPO_ROOT))
    assert proc.stdout.readline().strip().isdigit()          # child grabbed the lock
    return proc


# --- 正常启动 ---------------------------------------------------------------


def test_ensure_vets_the_root_takes_the_lock_and_sweeps_litter(root):
    root.mkdir(parents=True, exist_ok=True)
    stale = root / "files" / "flw_1" / "raw" / "abandoned.pdf.part"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"half an upload")
    old = time.time() - 3 * 3600
    os.utime(stale, (old, old))

    state = bootstrap.ensure()

    assert state["checked"] is True and state["writable"] is True
    assert state["disabled"] is False and state["read_only"] is False
    assert state["warning"] == ""
    assert state["parts_removed"] == 1 and not stale.exists()
    assert collab_lock.current_lock() is not None            # we hold it now
    assert (root / "collab.lock").exists()

    again = bootstrap.ensure()                               # idempotent
    assert again["parts_removed"] == 1                       # cached, not re-probed


def test_the_check_is_skipped_when_the_module_is_switched_off(root, monkeypatch):
    monkeypatch.setitem(conf(), "collab_enabled", False)

    state = bootstrap.ensure()

    assert state["disabled"] is False and state["read_only"] is False
    assert "collab_enabled" in state["warning"]
    assert not (root / "collab.lock").exists()                # no lock, no directory


# --- 第二个实例 -------------------------------------------------------------


def test_a_live_peer_disables_this_process_without_killing_the_boot(root):
    """锁被占：协作模块停用（503），但**进程照常起来**（控制台还有别的页面）."""
    root.mkdir(parents=True, exist_ok=True)
    child = hold_lock_in_child(root)
    try:
        state = bootstrap.ensure()

        assert state["disabled"] is True and state["read_only"] is False
        assert "另一个实例" in state["warning"]
        assert bootstrap.disabled() is True
        assert bootstrap.message() == state["warning"]

        # 整个数据库都不碰：读和写都拒绝（两个写者共享一个库才是要防的事）
        with pytest.raises(Disabled) as read_exc:
            store.list_flow_members("flw_whatever")
        assert read_exc.value.code == 503
        with pytest.raises(Disabled):
            store.create_flow("zhangsan", "不该建出来")
    finally:
        child.kill()
        child.wait(timeout=10)


def test_me_endpoint_reports_a_disabled_instance(root, monkeypatch):
    from channel.web.api import collab as api

    monkeypatch.setattr(api.collab_bootstrap, "status",
                        lambda: {"disabled": True, "read_only": False,
                                 "warning": "协作数据正被另一个实例使用", "root": "r"})
    ticks = []
    monkeypatch.setattr(api.collab_sweep, "tick_in_background",
                        lambda now=None: ticks.append(now) or True)
    monkeypatch.setattr(api, "_require_auth", lambda: None)
    monkeypatch.setattr(api, "_current_user", lambda: "me01")

    import json
    import web

    # 必须用 monkeypatch：直接给 web.ctx / web.header 赋值会泄漏到别的测试
    # （企微回调校验那批用例依赖真实请求上下文，合跑时曾因此变红）。
    monkeypatch.setattr(web, "ctx", web.storage(env={}), raising=False)
    monkeypatch.setattr(web, "header", lambda k, v: None)
    payload = json.loads(api.CollabMeHandler().GET())

    assert payload["disabled"] is True and payload["read_only"] is False
    assert "另一个实例" in payload["warning"]
    assert ticks == []                                       # 停用时不再跑扫描


# --- 只读根 -----------------------------------------------------------------


def test_an_unwritable_root_keeps_reads_and_refuses_writes(root, monkeypatch):
    monkeypatch.setattr(collab_lock, "check_root_writable",
                        lambda target: (False, "cannot write under X"))
    store.create_flow("zhangsan", "先建一个正常流程")            # created while writable
    bootstrap.reset_for_tests()
    monkeypatch.setattr(collab_lock, "check_root_writable",
                        lambda target: (False, "cannot write under X"))

    state = bootstrap.ensure()

    assert state["read_only"] is True and state["disabled"] is False
    assert "只读" in state["warning"]
    assert store.list_flow_members("flw_x") == []             # reads still work
    with pytest.raises(Disabled) as exc:
        store.create_flow("zhangsan", "只读时不该建出来")
    assert exc.value.code == 503


def test_sweep_does_nothing_while_disabled_or_read_only(root, monkeypatch):
    from agent.collab import sweep

    monkeypatch.setattr(bootstrap, "disabled", lambda: True)
    sweep.reset_tick_state()
    assert sweep.run_once_if_due(now=1) is None
    assert sweep.tick_in_background(now=1) is False

    monkeypatch.setattr(bootstrap, "disabled", lambda: False)
    monkeypatch.setattr(bootstrap, "read_only", lambda: True)
    assert sweep.run_once_if_due(now=1) is None


# --- 启动路径确实调用 -------------------------------------------------------


def test_the_boot_path_calls_the_self_check():
    """死代码回归：``lock.py`` 曾整整一个批次没有任何调用方."""
    source = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    run_body = source.split("def run():", 1)[1]
    assert "_init_collab()" in run_body


def test_a_failing_self_check_cannot_stop_the_process(root, monkeypatch):
    import app as app_module

    def boom(*_args, **_kwargs):
        raise RuntimeError("data root exploded")

    monkeypatch.setattr(bootstrap, "ensure", boom)

    app_module._init_collab()                                # must not raise
