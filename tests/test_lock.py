"""The lock, exercised with real flock in real subprocesses.

Testing this with a mock would prove nothing: the entire property under test is a kernel
behaviour (an exclusive advisory lock, released on process death), not a Python one.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

from distro_iso_feed_downloader.locking import DirLock, LockHeld

HOLDER = textwrap.dedent(
    """
    import sys, time
    from distro_iso_feed_downloader.locking import DirLock
    lock = DirLock(__import__("pathlib").Path(sys.argv[1]))
    lock.acquire()
    print("held", flush=True)
    time.sleep(30)
    """
)


def test_second_holder_is_refused(tmp_path):
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(tmp_path)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockHeld, match="already running"):
            DirLock(tmp_path).acquire()
    finally:
        holder.kill()
        holder.wait()


def test_lock_is_released_when_the_holder_dies(tmp_path):
    """No stale-pid logic exists, and none is needed -- the kernel drops it."""
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(tmp_path)], stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout.readline().strip() == "held"
    holder.kill()
    holder.wait()

    with DirLock(tmp_path):  # must not raise
        pass


def test_the_pid_is_written_for_humans(tmp_path):
    with DirLock(tmp_path) as lock:
        assert lock.path.read_text().strip().isdigit()


def test_same_process_can_reacquire_after_release(tmp_path):
    lock = DirLock(tmp_path)
    lock.acquire()
    lock.release()
    lock.acquire()
    lock.release()
