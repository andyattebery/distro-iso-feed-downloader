"""`--interval` and shutdown.

The stop-event tests are the ones that matter. Before this existed, a SIGTERM mid-download did
nothing at all: there was no signal handler, so Python's default action killed the process
outright (no `finally:`, aria2c never told to stop), and even with a handler the poll loop never
looked at the flag -- so `docker stop` degraded into "wait out the 10-second grace, then
SIGKILL". The .part files survived, so nothing was lost, but a shutdown that depends on being
killed is not a shutdown.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from distro_iso_feed_downloader.run_download import EXIT_OK, EXIT_USAGE, _loop, main
from distro_iso_feed_downloader.supervise import run_wave

FEED = str(Path(__file__).parent / "fixtures" / "latest.json")

CONFIG = """
output_dir: {out}
select:
  debian:netinst: {{}}
"""


@pytest.fixture
def cfg_file(tmp_path):
    p = tmp_path / "downloader.yaml"
    p.write_text(CONFIG.format(out=tmp_path / "isos"))
    return p


# -- usage -----------------------------------------------------------------------------


def test_interval_with_a_one_off_key_is_a_usage_error(cfg_file, caplog):
    """A one-off writes no state, so the fast-path skip can never fire -- looping it would
    re-download the same ISO in full, every interval, forever."""
    code = main(["--feed", FEED, "-c", str(cfg_file), "--interval", "60", "arch:iso"])
    assert code == EXIT_USAGE
    assert "one-off" in caplog.text


def test_the_refusal_says_what_to_do_instead(cfg_file, caplog):
    """Refusing is right -- a one-off writes no state, so the fast-path skip can never fire and
    looping it would re-download the same ISO in full, forever. But "no" is not a useful error;
    the user clearly wants that ISO kept current, so point at `select:` + --archive."""
    main(["--feed", FEED, "-c", str(cfg_file), "--interval", "60", "arch:iso"])
    assert "select:" in caplog.text
    assert "--archive arch:iso" in caplog.text


def test_a_nonsense_interval_is_refused(cfg_file):
    assert main(["--feed", FEED, "-c", str(cfg_file), "--interval", "0"]) == EXIT_USAGE
    assert main(["--feed", FEED, "-c", str(cfg_file), "--interval", "-5"]) == EXIT_USAGE


def test_dry_run_with_an_interval_does_not_loop_forever(cfg_file, capsys):
    """It used to. A dry run resolves and prints; looping that prints the same plan every
    interval and downloads nothing -- in a container it just spins. If this regresses, the test
    suite hangs rather than fails, which is its own kind of signal.
    """
    code = main(["--feed", FEED, "-c", str(cfg_file), "--interval", "3600", "--dry-run"])
    assert code == EXIT_OK
    assert "to download" in capsys.readouterr().err


def test_without_interval_the_program_runs_once(cfg_file, capsys):
    """The default is still one-shot: run, exit, let something else schedule you."""
    assert main(["--feed", FEED, "-c", str(cfg_file), "--dry-run"]) == EXIT_OK


# -- the loop --------------------------------------------------------------------------


def make_args(**over):
    class A:
        interval = 1
        key = None

    a = A()
    for k, v in over.items():
        setattr(a, k, v)
    return a


def test_loop_keeps_going_when_a_run_fails(monkeypatch):
    """A dead mirror will very likely be fine in an hour. Exiting would turn
    `restart: unless-stopped` into a hot loop against a mirror having a bad day."""
    from distro_iso_feed_downloader import run_download

    stop = threading.Event()
    calls = []

    def fake_once(args, s):
        calls.append(1)
        if len(calls) == 3:
            s.set()
        return 1  # EXIT_FAILED, every time

    monkeypatch.setattr(run_download, "_once", fake_once)
    args = make_args(interval=1)

    assert _loop(args, stop) == EXIT_OK
    assert len(calls) == 3, "a failing run must not stop the loop"


@pytest.mark.parametrize("code", [2, 4])  # EXIT_USAGE, EXIT_PREFLIGHT
def test_loop_exits_on_errors_that_will_not_fix_themselves(monkeypatch, code):
    """A typo in the config, or a missing aria2c, will still be wrong in an hour. A container
    that restart-loops forever on it is a worse failure than one that dies loudly."""
    from distro_iso_feed_downloader import run_download

    calls = []
    monkeypatch.setattr(run_download, "_once", lambda a, s: (calls.append(1), code)[1])

    assert _loop(make_args(), threading.Event()) == code
    assert len(calls) == 1, "must not retry an error that cannot heal"


def test_loop_stops_promptly_when_the_event_is_set(monkeypatch):
    """The interval may be 24 hours. A stop must land in milliseconds, which means waiting on
    the event rather than sleeping."""
    from distro_iso_feed_downloader import run_download

    stop = threading.Event()
    monkeypatch.setattr(run_download, "_once", lambda a, s: EXIT_OK)

    threading.Timer(0.2, stop.set).start()
    started = time.monotonic()
    assert _loop(make_args(interval=3600), stop) == EXIT_OK
    elapsed = time.monotonic() - started

    assert elapsed < 2.0, f"took {elapsed:.1f}s -- the loop slept instead of waiting on the event"


# -- the stop event reaches aria2c ------------------------------------------------------


def test_run_wave_accepts_a_stop_event_and_returns_promptly(monkeypatch, tmp_path):
    """The bug this whole change exists for.

    A stop arriving mid-download must break the poll loop, not wait for the download. This drives
    run_wave with a fake aria2c that never finishes anything: without the stop check, it would
    poll forever.
    """
    import subprocess

    from distro_iso_feed_downloader import supervise

    class NeverFinishes:
        """An aria2c that is alive and reports 'active' forever."""

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    class FakeRpc:
        def __init__(self, *a, **k):
            pass

        def tell_status(self, gid, keys=None):
            return {"gid": gid, "status": "active"}

        def shutdown(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: NeverFinishes())
    monkeypatch.setattr(supervise, "Rpc", FakeRpc)
    monkeypatch.setattr(supervise.time, "sleep", lambda s: None)

    wave = type(
        "W", (), {"argv": ["aria2c"], "port": 1, "secret": "x", "gids": {"a" * 16: object()}}
    )()

    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()

    started = time.monotonic()
    outcomes = run_wave(wave, poll=0.1, stop=stop)
    elapsed = time.monotonic() - started

    assert elapsed < 3.0, f"took {elapsed:.1f}s -- the stop event never reached the poll loop"
    # An interrupted download gets NO outcome: it is neither a success nor a failure, and calling
    # it a failure would trip the transport-fallback into retrying a download that was fine.
    assert outcomes == []
