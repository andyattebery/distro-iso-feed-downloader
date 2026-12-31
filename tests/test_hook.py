"""`hook`: a command of the user's own, after an archive run that placed something.

It is there to start the next step, such as a copy to a USB drive. So what matters most is what the
hook finds when it runs: a `state.json` that already has the new ISO, and a lock that is free.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

from distro_iso_feed_downloader import hook, install, preflight
from distro_iso_feed_downloader.run_download import EXIT_FAILED, EXIT_OK, main
from distro_iso_feed_downloader.runner import Runner
from distro_iso_feed_downloader.state import Record

FEED = str(Path(__file__).parent / "fixtures" / "latest.json")
ISO = "debian-13.5.0-amd64-netinst.iso"

# Writes down the names it was given, one line for each time it ran.
NOTE = "import os, sys; print(os.environ['DISTRO_ISO_PLACED'], file=open(sys.argv[1], 'a'))"
SLEEP = "import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"
IGNORE_AND_SLEEP = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + SLEEP


def place_everything(self, plan, run_dir, client):
    """Runner.run without a download."""
    self.output_dir.mkdir(parents=True, exist_ok=True)
    for job in plan.jobs:
        job.final_path.write_bytes(b"iso")
        st = job.final_path.stat()
        e = job.entry
        self.state.put(
            job.key,
            Record(e.guid(), e.version, e.filename, size_on_disk=st.st_size, mtime_ns=st.st_mtime_ns),
        )
        self.placed.append(job.key)
    return 0


@pytest.fixture
def run(tmp_path, monkeypatch):
    """main(), with this hook in its config. Without the first two stand-ins, it would install
    aria2 on a machine that has none."""
    monkeypatch.setattr(install, "ensure", lambda **kwargs: "aria2c")
    monkeypatch.setattr(preflight, "check", lambda *args: None)
    monkeypatch.setattr(Runner, "run", place_everything)
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}

    def run(argv, *flags):
        config = tmp_path / "downloader.yaml"
        config.write_text(
            f"output_dir: {tmp_path / 'isos'}\nhook: {json.dumps(argv)}\n"
            "select:\n  debian:netinst: {}\n"
        )
        return main(["--feed", FEED, "-c", str(config), *flags])

    yield run
    for s, handler in handlers.items():
        signal.signal(s, handler)


@pytest.fixture
def notes(tmp_path):
    return tmp_path / "notes"


@pytest.fixture
def note(notes):
    return [sys.executable, "-c", NOTE, str(notes)]


def test_it_runs_once_and_gets_the_placed_names(run, note, notes):
    assert run(note) == EXIT_OK
    assert notes.read_text() == "debian:netinst\n"


def test_it_finds_the_new_state_and_a_free_lock(run, tmp_path):
    look = """
import json, sys
from pathlib import Path
from distro_iso_feed_downloader.locking import DirLock
state_dir = Path(sys.argv[1])
with DirLock(state_dir):
    state = json.loads((state_dir / "state.json").read_text())
Path(sys.argv[2]).write_text(state["variants"]["debian:netinst"]["filename"])
"""
    found = tmp_path / "found"
    argv = [sys.executable, "-c", look, str(tmp_path / "isos" / ".state"), str(found)]
    assert run(argv) == EXIT_OK
    assert found.read_text() == ISO


def test_it_does_not_run_when_everything_is_current(run, note, notes):
    run(note)
    notes.unlink()
    assert run(note) == EXIT_OK
    assert not notes.exists()


def test_it_does_not_run_when_every_download_failed(run, note, notes, monkeypatch):
    monkeypatch.setattr(Runner, "run", lambda self, plan, run_dir, client: 1)
    assert run(note) == EXIT_FAILED
    assert not notes.exists()


def test_it_runs_when_only_some_downloads_failed(run, note, notes, monkeypatch):
    monkeypatch.setattr(Runner, "run", lambda *args: place_everything(*args) + 1)
    assert run(note) == EXIT_FAILED, "a hook that works must not hide a download that did not"
    assert notes.read_text() == "debian:netinst\n"


def test_it_does_not_run_after_a_one_off(run, note, notes, tmp_path):
    assert run(note, "-o", str(tmp_path / "one-off"), "debian:netinst") == EXIT_OK
    assert (tmp_path / "one-off" / ISO).exists()
    assert not notes.exists()


def test_it_does_not_run_after_a_dry_run(run, note, notes):
    assert run(note, "--dry-run") == EXIT_OK
    assert not notes.exists()


def test_it_does_not_run_after_a_stop(run, note, monkeypatch, caplog):
    def place_and_stop(self, *args):
        place_everything(self, *args)
        self.stop.set()
        return 0

    monkeypatch.setattr(Runner, "run", place_and_stop)
    with caplog.at_level(logging.INFO):
        assert run(note) == EXIT_OK
    # Not the notes: a hook that is started and ended at once may not get to write any.
    assert "placed 1 before stopping" in caplog.text
    assert "hook" not in caplog.text


@pytest.mark.parametrize(
    ("argv", "logged"),
    [
        ([sys.executable, "-c", "raise SystemExit(7)"], "exit code 7"),
        (["/nowhere/hook"], "/nowhere/hook"),
    ],
)
def test_a_hook_that_fails_fails_the_run_and_keeps_the_iso(run, tmp_path, caplog, argv, logged):
    assert run(argv) == EXIT_FAILED
    assert logged in caplog.text
    assert (tmp_path / "isos" / ISO).exists()


@pytest.mark.parametrize("code", [SLEEP, IGNORE_AND_SLEEP])
def test_a_stop_ends_a_running_hook(run, tmp_path, monkeypatch, code):
    monkeypatch.setattr(hook, "GRACE", 0.5)
    started = tmp_path / "started"
    signalled = []

    def stop_it():
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        signalled.append(time.monotonic())
        os.kill(os.getpid(), signal.SIGTERM)

    stopper = threading.Thread(target=stop_it)
    stopper.start()
    result = run([sys.executable, "-c", code, str(started)])
    finished = time.monotonic()
    stopper.join()

    assert result == EXIT_OK, "a stop is not a failure"
    assert started.exists()
    assert finished - signalled[0] < 2
