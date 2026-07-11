"""Runner accounting and the fallback rules.

The first test here is a regression test for a bug that shipped for about an hour: failures
raised during *verification* (a bad signature, a torrent the feed never vouched for, a file
nothing checked) were being discarded, and the process exited 0 having placed nothing. A
downloader that silently reports success while writing no file is worse than one that
crashes.
"""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader.config import BUILTIN, Settings
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Transport
from distro_iso_feed_downloader.plan import Job
from distro_iso_feed_downloader.runner import Runner
from distro_iso_feed_downloader.state import State
from distro_iso_feed_downloader.supervise import Failure, Outcome


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


def job_for(entries, key, tmp_path, transport=Transport.HTTP, **over) -> Job:
    return Job(
        entry=entries[key],
        settings=Settings(**{**BUILTIN, **over}),
        transport=transport,
        output_dir=tmp_path,
        archive=True,
    )


def runner_for(tmp_path) -> Runner:
    return Runner(None, State(), output_dir=tmp_path, prune=True)


def test_verification_failures_are_not_discarded(entries, tmp_path, monkeypatch):
    """THE regression test.

    A GPG INVALID or a torrent post-hash mismatch is raised inside _finish, which appends to
    self.failures. If run() then *reassigns* that list from aria2's outcomes, the failure
    vanishes and the exit code says everything is fine -- while no ISO was placed.
    """
    r = runner_for(tmp_path)
    job = job_for(entries, "debian:netinst", tmp_path)

    # A failure discovered during verification, not by aria2.
    r.failures.append(
        Outcome(job=job, ok=False, failure=Failure.INTEGRITY, error_message="bad signature")
    )

    # aria2 itself reports success for everything.
    monkeypatch.setattr(Runner, "_wave_pass", lambda self, jobs, d, c: [Outcome(job=job, ok=True)])

    from distro_iso_feed_downloader.plan import Plan

    failed = r.run(Plan(jobs=[job], current=[], missing=[]), tmp_path / "run", client=None)

    assert failed == 1, "a verification failure was swallowed and the run reported success"
    assert r.failures[0].failure is Failure.INTEGRITY


def test_fallback_fires_only_on_transport_death(entries, tmp_path):
    r = runner_for(tmp_path)
    job = job_for(entries, "debian:netinst", tmp_path)  # has both http and torrent

    def outcome(failure):
        return Outcome(job=job, ok=False, failure=failure)

    assert r._can_fall_back(outcome(Failure.TRANSPORT_DEATH)) is True
    # A stale feed: the artifact is not where the feed says. The torrent will not help.
    assert r._can_fall_back(outcome(Failure.STALE_FEED)) is False
    # Integrity: the other transport fails the same check, 14 GB later.
    assert r._can_fall_back(outcome(Failure.INTEGRITY)) is False
    # Local: the other transport hits the same wall.
    assert r._can_fall_back(outcome(Failure.LOCAL)) is False
    assert r._can_fall_back(outcome(Failure.FORBIDDEN)) is False


def test_no_fallback_when_the_entry_has_only_one_transport(entries, tmp_path):
    r = runner_for(tmp_path)
    http_only = job_for(entries, "fedora:workstation", tmp_path)
    assert r._can_fall_back(Outcome(job=http_only, ok=False, failure=Failure.TRANSPORT_DEATH)) is False

    torrent_only = job_for(entries, "kali:live", tmp_path, transport=Transport.TORRENT)
    assert (
        r._can_fall_back(Outcome(job=torrent_only, ok=False, failure=Failure.TRANSPORT_DEATH))
        is False
    )


def test_no_fallback_to_torrent_when_torrent_is_disabled(entries, tmp_path):
    r = runner_for(tmp_path)
    job = job_for(entries, "debian:netinst", tmp_path, torrent=False)
    assert r._can_fall_back(Outcome(job=job, ok=False, failure=Failure.TRANSPORT_DEATH)) is False


def test_http_to_torrent_keeps_the_partial_but_removes_the_control_file(entries, tmp_path):
    """Measured: leaving the HTTP .aria2 in place fails the BT download outright with
    'piece length must not be 0'. Deleting it is not optional."""
    r = runner_for(tmp_path)
    job = job_for(entries, "debian:netinst", tmp_path)
    job.part_path.write_bytes(b"half a download")
    job.control_path.write_bytes(b"aria2 http control")

    new = r._prepare_fallback(Outcome(job=job, ok=False, failure=Failure.TRANSPORT_DEATH))

    assert new.transport is Transport.TORRENT
    assert job.part_path.exists(), "the partial is the whole point of the handoff"
    assert not job.control_path.exists(), "a stale control file kills the BT download"
    assert new.part_path == job.part_path


def test_torrent_to_http_discards_the_partial(entries, tmp_path):
    """Asymmetric, and it has to be: BitTorrent writes pieces out of order, so the partial is
    not a contiguous prefix and HTTP Range has nothing to resume from."""
    r = runner_for(tmp_path)
    job = job_for(entries, "debian:netinst", tmp_path, transport=Transport.TORRENT)
    job.part_path.write_bytes(b"pieces, out of order")
    job.control_path.write_bytes(b"aria2 bt control")

    new = r._prepare_fallback(Outcome(job=job, ok=False, failure=Failure.TRANSPORT_DEATH))

    assert new.transport is Transport.HTTP
    assert not job.part_path.exists()
    assert not job.control_path.exists()


def test_the_handoff_guard_discards_a_partial_for_different_bytes(entries, tmp_path):
    """Artifact-keying proves the .part is the right VERSION, not that the torrent serves the
    same BYTES. Without this guard, a torrent for a different artifact inherits the partial."""
    from test_torrents import single_file

    r = runner_for(tmp_path)
    job = job_for(entries, "debian:netinst", tmp_path, transport=Transport.TORRENT)
    job.part_path.write_bytes(b"bytes from the http attempt")

    torrent = tmp_path / "t.torrent"
    torrent.write_bytes(single_file("a-totally-different.iso", length=999))

    r._guard_partial(job, torrent)

    assert not job.part_path.exists(), "handed a mismatched partial to the torrent"
