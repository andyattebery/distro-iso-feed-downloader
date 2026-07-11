"""Transport routing and the fast-path skip, against the real catalogue.

Routing is where a null-check would quietly do the wrong thing, so the cases that matter
are the ones the feed actually contains: 4 torrent-only, 14 both, 82 HTTP-only.
"""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader.config import BUILTIN, Settings
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Transport
from distro_iso_feed_downloader.plan import PlanError, build, choose_transport, is_current
from distro_iso_feed_downloader.state import Record, State


def settings(**over) -> Settings:
    return Settings(**{**BUILTIN, **over})


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


def test_http_only_entry_goes_http(entries):
    assert choose_transport(entries["fedora:workstation"], settings()) is Transport.HTTP


def test_torrent_only_entry_goes_torrent_by_capability(entries):
    """kali:live has download_url=None. A null-check would send it to HTTP with a None URL."""
    e = entries["kali:live"]
    assert e.has_http is False
    assert choose_transport(e, settings()) is Transport.TORRENT


def test_both_capable_entry_follows_the_preference(entries):
    e = entries["debian:netinst"]
    assert e.has_http and e.has_torrent
    assert choose_transport(e, settings()) is Transport.HTTP  # default: http
    assert choose_transport(e, settings(preferred_download_method="torrent")) is Transport.TORRENT


def test_preferring_torrent_on_an_http_only_entry_falls_back_to_capability(entries):
    """A preference is a preference. fedora has no torrent, so it is served over HTTP."""
    e = entries["fedora:workstation"]
    assert choose_transport(e, settings(preferred_download_method="torrent")) is Transport.HTTP


def test_torrent_disabled_on_a_torrent_only_key_is_a_loud_error(entries):
    """There is no way to fetch this entry, and silently skipping it would hide that."""
    with pytest.raises(PlanError, match="no HTTP source and `torrent` is disabled"):
        choose_transport(entries["kali:live"], settings(torrent=False))


def test_torrent_disabled_is_fine_for_an_entry_that_has_http(entries):
    assert choose_transport(entries["debian:netinst"], settings(torrent=False)) is Transport.HTTP


def test_build_skips_keys_missing_from_the_feed(entries, tmp_path, caplog):
    """The feed can lag a config. Refusing to run because of one unknown key is worse."""
    plan = build(
        entries,
        {"debian:netinst": settings(), "notadistro:nope": settings()},
        output_dir=tmp_path,
        archive=True,
        state=State(),
    )
    assert [j.key for j in plan.jobs] == ["debian:netinst"]
    assert plan.missing == ["notadistro:nope"]


def test_fast_path_skip_is_a_stat_not_a_hash(entries, tmp_path):
    """Re-hashing 14 GB on every run is not a fast path."""
    e = entries["debian:netinst"]
    final = tmp_path / e.filename
    final.write_bytes(b"pretend this is an iso")
    st = final.stat()
    rec = Record(
        guid=e.guid(),
        version=e.version,
        filename=e.filename,
        size_on_disk=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )
    assert is_current(e, rec, final, verify_now=False) is True

    state = State(variants={"debian:netinst": rec})
    plan = build(
        entries, {"debian:netinst": settings()}, output_dir=tmp_path, archive=True, state=state
    )
    assert plan.jobs == []
    assert plan.current == ["debian:netinst"]


def test_verify_now_defeats_the_fast_path(entries, tmp_path):
    e = entries["debian:netinst"]
    final = tmp_path / e.filename
    final.write_bytes(b"x")
    st = final.stat()
    rec = Record(
        guid=e.guid(),
        version=e.version,
        filename=e.filename,
        size_on_disk=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )
    assert is_current(e, rec, final, verify_now=True) is False


def test_a_moved_version_is_not_current(entries, tmp_path):
    e = entries["debian:netinst"]
    final = tmp_path / e.filename
    final.write_bytes(b"x")
    st = final.stat()
    stale = Record(
        guid="debian:netinst:0.0.0",  # the version moved
        version="0.0.0",
        filename=e.filename,
        size_on_disk=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )
    assert is_current(e, stale, final, verify_now=False) is False


def test_a_touched_file_is_not_current(entries, tmp_path):
    """If the bytes on disk are not the ones we placed, the stat is the thing that notices."""
    e = entries["debian:netinst"]
    final = tmp_path / e.filename
    final.write_bytes(b"original")
    rec = Record(
        guid=e.guid(),
        version=e.version,
        filename=e.filename,
        size_on_disk=final.stat().st_size,
        mtime_ns=final.stat().st_mtime_ns,
    )
    final.write_bytes(b"something else entirely")
    assert is_current(e, rec, final, verify_now=False) is False


def test_no_state_record_means_not_current(entries, tmp_path):
    e = entries["debian:netinst"]
    (tmp_path / e.filename).write_bytes(b"x")
    assert is_current(e, None, tmp_path / e.filename, verify_now=False) is False


def test_one_off_never_consults_state(entries, tmp_path):
    """archive=False means no state read, so a one-off always re-downloads. That is correct:
    it is a deliberate, explicit request for that ISO, not a maintenance pass."""
    e = entries["debian:netinst"]
    final = tmp_path / e.filename
    final.write_bytes(b"x")
    st = final.stat()
    state = State(
        variants={
            "debian:netinst": Record(
                guid=e.guid(),
                version=e.version,
                filename=e.filename,
                size_on_disk=st.st_size,
                mtime_ns=st.st_mtime_ns,
            )
        }
    )
    plan = build(
        entries, {"debian:netinst": settings()}, output_dir=tmp_path, archive=False, state=state
    )
    assert [j.key for j in plan.jobs] == ["debian:netinst"]


def test_fallback_job_keeps_the_same_part_path(entries, tmp_path):
    """The http->torrent handoff reuses the partial, so the path must not move."""
    plan = build(
        entries, {"debian:netinst": settings()}, output_dir=tmp_path, archive=True, state=State()
    )
    http_job = plan.jobs[0]
    torrent_job = http_job.with_transport(Transport.TORRENT)
    assert torrent_job.transport is Transport.TORRENT
    assert torrent_job.part_path == http_job.part_path
