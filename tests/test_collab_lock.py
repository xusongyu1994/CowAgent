"""B0 self-checks: collaboration paths, single-instance lock, startup vetting.

The lock is the one piece here whose failure mode is "the service will not
start", so both halves get a test: refuse while a live peer holds it, take over
when nobody does (a ``kill -9`` must not need manual surgery, §10#59).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

from agent.collab import lock as collab_lock  # noqa: E402  (path set in conftest)
from common import state_dir  # noqa: E402
from config import conf  # noqa: E402

# A second *process* is the only honest way to test "one instance per host", so
# the child takes the lock and then sits still until the parent kills it.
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
    """A throwaway collaboration root.

    The module default sits outside every workspace (``~/CowCollabFiles/collab``),
    so a test without this fixture would write into the developer's real
    collaboration space.
    """
    target = tmp_path / "collab"
    monkeypatch.setitem(conf(), "collab_files_root", str(target))
    yield target
    collab_lock.release_current_lock()


def _write_lock(root, pid, host=None, started_at=None):
    root.mkdir(parents=True, exist_ok=True)
    (root / collab_lock.LOCK_FILENAME).write_text(
        json.dumps(
            {
                "pid": pid,
                "hostname": host or collab_lock.hostname(),
                "started_at": started_at or time.time(),
            }
        ),
        encoding="utf-8",
    )


def _dead_pid():
    """Pid of a process that has already exited."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


# --- paths ------------------------------------------------------------------


def test_default_root_is_home_relative_and_outside_the_workspace(monkeypatch):
    """缺省根**不许写死绝对路径**：换机 / 换盘 / Linux 都得能跑，且不在工作区内."""
    monkeypatch.setitem(conf(), "collab_files_root", "")
    resolved = state_dir.collab_root(ensure=False)

    assert state_dir._COLLAB_DEFAULT_ROOT.startswith("~")   # 缺省值本身是家目录相对的
    assert resolved == Path(state_dir._COLLAB_DEFAULT_ROOT).expanduser()
    assert "~" not in str(resolved) and resolved.is_absolute()   # 展开后才用
    workspace = Path(conf().get("agent_workspace") or "")
    if str(workspace):
        assert workspace not in resolved.parents


def test_root_db_and_files_dir_follow_config(root):
    assert state_dir.collab_root(ensure=True) == root
    assert state_dir.collab_db() == root / "collab.db"
    assert state_dir.collab_db().parent.exists()          # created for SQLite
    files = state_dir.collab_files_dir(ensure=True)
    assert files == root / "files" and files.is_dir()


# --- lock -------------------------------------------------------------------


def test_lock_refuses_when_holder_is_alive(root):
    """A live *peer* blocks the lock -- that is the "one instance" rule."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _write_lock(root, child.pid)
        with pytest.raises(collab_lock.CollabLockError) as excinfo:
            collab_lock.CollabLock(root).acquire()
        assert str(child.pid) in str(excinfo.value)
    finally:
        child.kill()
        child.wait()


def test_reacquire_in_the_same_process_is_idempotent(root):
    """Boot may run twice in one process; only one holder can ever have our pid."""
    first = collab_lock.CollabLock(root).acquire()
    again = collab_lock.CollabLock(root).acquire()
    assert again.pid == first.pid == os.getpid()
    assert again.started_at == first.started_at       # not rewritten
    collab_lock.CollabLock(root).release()


def test_lock_takes_over_a_dead_pid(root):
    _write_lock(root, _dead_pid())
    lock = collab_lock.CollabLock(root)
    info = lock.acquire()
    assert info.pid == os.getpid()
    assert lock.stale_taken_over is True
    assert lock.read().pid == os.getpid()                 # file rewritten
    lock.release()


def test_lock_survives_kill_9_of_the_holder(root):
    """The scenario §10#59 exists for: the previous process was killed."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        _write_lock(root, child.pid)
        with pytest.raises(collab_lock.CollabLockError):
            collab_lock.CollabLock(root).acquire()
        child.kill()                                      # no cleanup on purpose
        child.wait()
        lock = collab_lock.CollabLock(root)
        assert lock.acquire().pid == os.getpid()
        assert lock.stale_taken_over is True
        lock.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_lock_refuses_a_second_live_process(root):
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD_HOLDER, str(root)],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        held = None
        deadline = time.time() + 30
        while time.time() < deadline:
            held = collab_lock.CollabLock(root).read()
            if held is not None and held.pid == child.pid:
                break
            if child.poll() is not None:
                pytest.fail(f"child holder died: {child.stderr.read()}")
            time.sleep(0.05)
        assert held is not None and held.pid == child.pid, "child never took the lock"

        with pytest.raises(collab_lock.CollabLockError) as excinfo:
            collab_lock.CollabLock(root).acquire()
        assert str(child.pid) in str(excinfo.value)

        child.kill()
        child.wait()
        lock = collab_lock.CollabLock(root)
        assert lock.acquire().pid == os.getpid()          # stale -> reclaimed
        lock.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_lock_from_another_host_is_refused(root):
    _write_lock(root, os.getpid(), host="some-other-host")
    with pytest.raises(collab_lock.CollabLockError) as excinfo:
        collab_lock.CollabLock(root).acquire()
    assert "some-other-host" in str(excinfo.value)


def test_unreadable_lock_is_taken_over(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / collab_lock.LOCK_FILENAME).write_text("{not json", encoding="utf-8")
    lock = collab_lock.CollabLock(root)
    assert lock.acquire().pid == os.getpid()
    assert lock.stale_taken_over is True
    lock.release()


def test_release_removes_only_our_own_lock(root):
    lock = collab_lock.CollabLock(root)
    lock.acquire()
    path = root / collab_lock.LOCK_FILENAME
    assert path.exists()
    lock.release()
    assert not path.exists()

    _write_lock(root, _dead_pid())
    lock.release()                                        # not ours any more
    assert path.exists()


# --- startup checks ---------------------------------------------------------


def test_check_root_writable_ok(root):
    assert collab_lock.check_root_writable(root) == (True, "")


def test_check_root_writable_reports_unusable_root(tmp_path):
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("a file where the root should be", encoding="utf-8")
    ok, reason = collab_lock.check_root_writable(blocked)
    assert ok is False and "cannot create" in reason


def test_cleanup_stale_parts_removes_only_old_ones(root):
    old = root / "files" / "flw_1" / "nod_1" / "result"
    old.mkdir(parents=True)
    stale = old / "fil_dead.part"
    stale.write_text("half an upload", encoding="utf-8")
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    fresh = old / "fil_live.part"
    fresh.write_text("in flight", encoding="utf-8")
    kept = old / "fil_kept.pdf"
    kept.write_text("done", encoding="utf-8")

    assert collab_lock.cleanup_stale_parts(root) == 1
    assert not stale.exists()
    assert fresh.exists() and kept.exists()


def test_startup_checks_end_to_end(root):
    collab_lock.release_current_lock()
    report = collab_lock.startup_checks(root)
    assert report.writable is True
    assert report.lock is not None and report.lock.pid == os.getpid()
    assert collab_lock.current_lock() is not None

    again = collab_lock.startup_checks(root)              # same process: idempotent
    assert again.lock is not None and again.lock.pid == os.getpid()

    collab_lock.release_current_lock()
    assert collab_lock.current_lock() is None
    assert not (root / collab_lock.LOCK_FILENAME).exists()


def test_startup_checks_keeps_going_when_root_is_read_only(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    report = collab_lock.startup_checks(blocked)
    assert report.writable is False and report.reason
    assert report.lock is None                            # no lock, no crash
