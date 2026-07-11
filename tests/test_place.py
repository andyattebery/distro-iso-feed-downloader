"""The ordering invariant, and the prune guard.

The property under test is "never neither": at no point may a crash leave the variant with
no file at all. Everything here is on a real filesystem, because the guarantee is a
filesystem guarantee.
"""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader.place import place, prune
from distro_iso_feed_downloader.state import Record


def rec(filename: str) -> Record:
    return Record(guid=f"d:v:{filename}", version="old", filename=filename)


def test_place_is_atomic_and_lands_on_the_final_name(tmp_path):
    part = tmp_path / ".thing.iso.abc123.part"
    part.write_bytes(b"iso bytes")
    final = tmp_path / "thing.iso"

    st = place(part, final)

    assert final.read_bytes() == b"iso bytes"
    assert not part.exists()
    assert st.st_size == len(b"iso bytes")


def test_a_crash_between_place_and_prune_leaves_both_files_never_neither(tmp_path):
    """The whole point of prune-last. Simulate the crash by simply not calling prune."""
    old = tmp_path / "distro-1.0.iso"
    old.write_bytes(b"the old release")
    part = tmp_path / ".distro-2.0.iso.abc123.part"
    part.write_bytes(b"the new release")
    new = tmp_path / "distro-2.0.iso"

    place(part, new)
    # <- crash here

    assert new.exists() and old.exists(), "both, never neither"

    # and the next run's prune tidies it
    prune(tmp_path, rec("distro-1.0.iso"), "distro-2.0.iso", enabled=True)
    assert new.exists()
    assert not old.exists()


def test_prune_removes_only_the_recorded_filename(tmp_path):
    """Not a glob. `debian-*` would match debian:netinst AND all nine debian:live-*."""
    (tmp_path / "debian-13.5.0-amd64-netinst.iso").write_bytes(b"old netinst")
    (tmp_path / "debian-live-13.5.0-amd64-kde.iso").write_bytes(b"a DIFFERENT variant")
    (tmp_path / "debian-13.6.0-amd64-netinst.iso").write_bytes(b"new netinst")

    prune(
        tmp_path,
        rec("debian-13.5.0-amd64-netinst.iso"),
        "debian-13.6.0-amd64-netinst.iso",
        enabled=True,
    )

    assert not (tmp_path / "debian-13.5.0-amd64-netinst.iso").exists()
    assert (tmp_path / "debian-live-13.5.0-amd64-kde.iso").exists(), "pruned another variant!"
    assert (tmp_path / "debian-13.6.0-amd64-netinst.iso").exists()


@pytest.mark.parametrize(
    "filename",
    [
        "openSUSE-Tumbleweed-DVD-x86_64-Current.iso",
        "bazzite-deck-stable-amd64.iso",
        "latest-nixos-graphical-x86_64-linux.iso",
        "neon-desktop-current.iso",
    ],
)
def test_prune_is_a_no_op_when_the_filename_did_not_change(tmp_path, filename):
    """THE guard. Rolling images keep one filename forever.

    os.replace has already overwritten the old snapshot in place, so the file on disk IS the
    new release. A prune step that "deletes the old version's file" deletes the ISO we just
    placed. Prune-last ordering does not save you here -- only this guard does.
    """
    iso = tmp_path / filename
    iso.write_bytes(b"the NEW snapshot, already in place")

    prune(tmp_path, rec(filename), filename, enabled=True)

    assert iso.exists(), "prune deleted the file it had just placed"
    assert iso.read_bytes() == b"the NEW snapshot, already in place"


def test_prune_does_nothing_without_a_state_record(tmp_path):
    """No record means unknown lineage. Guessing here deletes somebody's ISO."""
    stray = tmp_path / "some-other-distro.iso"
    stray.write_bytes(b"not ours")

    prune(tmp_path, None, "new.iso", enabled=True)

    assert stray.exists()


def test_prune_respects_the_disabled_flag(tmp_path):
    old = tmp_path / "old.iso"
    old.write_bytes(b"x")
    prune(tmp_path, rec("old.iso"), "new.iso", enabled=False)
    assert old.exists()


def test_prune_tolerates_an_already_missing_file(tmp_path):
    prune(tmp_path, rec("never-existed.iso"), "new.iso", enabled=True)  # must not raise
