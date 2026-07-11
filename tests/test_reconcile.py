"""The startup sweep: delete only what we can positively identify.

Deletion is where a downloader gets to destroy someone's afternoon, so the interesting
tests are the ones about what it must NOT remove.
"""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader.config import BUILTIN, Settings
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Transport
from distro_iso_feed_downloader.plan import Job
from distro_iso_feed_downloader.reconcile import record_parts, sweep


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


def job_for(entries, key, tmp_path, archive=True) -> Job:
    return Job(
        entry=entries[key],
        settings=Settings(**BUILTIN),
        transport=Transport.HTTP,
        output_dir=tmp_path,
        archive=archive,
    )


def touch(path, name):
    (path / name).write_bytes(b"partial")
    (path / (name + ".aria2")).write_bytes(b"control")


def test_the_current_versions_partial_is_kept_as_a_resume_target(entries, tmp_path):
    job = job_for(entries, "debian:netinst", tmp_path)
    part = job.entry.part_name()
    touch(tmp_path, part)
    parts = record_parts([job], "now")

    deleted, left = sweep(tmp_path, parts, [job])

    assert deleted == []
    assert (tmp_path / part).exists(), "deleted the partial we were about to resume"


def test_a_superseded_partial_is_removed_with_its_control_file(entries, tmp_path):
    """The .part and the .aria2 go as a PAIR. An orphaned control file makes aria2 refuse the
    next download; an orphaned .part makes it resume from a state it has no record of."""
    job = job_for(entries, "debian:netinst", tmp_path)

    stale_name = ".debian-13.4.0-amd64-netinst.iso.deadbeef.part"
    touch(tmp_path, stale_name)
    parts = {stale_name: {"key": "debian:netinst", "guid": "debian:netinst:13.4.0"}}

    deleted, _ = sweep(tmp_path, parts, [job])

    assert deleted == [stale_name]
    assert not (tmp_path / stale_name).exists()
    assert not (tmp_path / (stale_name + ".aria2")).exists(), "left an orphaned control file"


def test_an_unknown_partial_is_left_strictly_alone(entries, tmp_path):
    """It may be a concurrent one-off's legitimate 9 GB resume. Tidying it away would be a
    very neat way to destroy somebody's download."""
    job = job_for(entries, "debian:netinst", tmp_path)
    touch(tmp_path, ".somebody-elses-download.iso.12345678.part")

    deleted, left = sweep(tmp_path, {}, [job])

    assert deleted == []
    assert left == [".somebody-elses-download.iso.12345678.part"]
    assert (tmp_path / ".somebody-elses-download.iso.12345678.part").exists()


def test_a_deselected_keys_partial_is_removed(entries, tmp_path):
    """The key left `select:`; its partial is now dead weight."""
    job = job_for(entries, "debian:netinst", tmp_path)
    gone = entries["fedora:workstation"]
    touch(tmp_path, gone.part_name())
    parts = {gone.part_name(): {"key": "fedora:workstation", "guid": gone.guid()}}

    deleted, _ = sweep(tmp_path, parts, [job])

    assert deleted == [gone.part_name()]


def test_an_orphaned_control_file_is_removed(entries, tmp_path):
    """aria2 refuses a fresh download when a control file exists with no data file."""
    (tmp_path / ".gone.iso.abc12345.part.aria2").write_bytes(b"control")

    sweep(tmp_path, {}, [])

    assert not (tmp_path / ".gone.iso.abc12345.part.aria2").exists()


def test_a_one_off_writes_no_sidecar_so_its_partial_is_invisible_to_the_sweep(entries, tmp_path):
    """archive=False means no state, and parts.json IS state. The consequence -- an abandoned
    one-off partial in the archive dir is never auto-cleaned -- is deliberate: the alternative
    is a heuristic sweep, which is exactly what must not exist."""
    one_off = job_for(entries, "debian:netinst", tmp_path, archive=False)
    assert record_parts([one_off], "now") == {}


def test_sweep_on_a_missing_directory_is_harmless(tmp_path):
    deleted, left = sweep(tmp_path / "nope", {}, [])
    assert (deleted, left) == ([], [])
