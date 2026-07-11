"""Entry, checked against the real catalogue rather than against invented examples.

Most of these assert on the *actual* feed snapshot, because every one of them exists to
catch a general claim that a specific distro falsifies. An example I made up would agree
with me; openSUSE does not.
"""

from __future__ import annotations

import pytest

from conftest import minimal_record
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Entry, SignatureTarget

# The four entries with no `download_url`. A null-check would trip over these; a capability
# flag routes them to the torrent wave, which is the only place they can come from.
TORRENT_ONLY = {
    "anduinos:en-us",
    "kali:installer-everything",
    "kali:live",
    "kali:live-everything",
}

# Rolling images: the version moves but the filename does NOT. These are why `.part` names
# carry a token -- a variant-keyed temp file would resume a new snapshot onto an old one.
CONSTANT_FILENAME = {
    "opensuse:tumbleweed-dvd",
    "opensuse:tumbleweed-net",
    "bazzite:deck",
    "bazzite:desktop",
    "bazzite:nvidia-open",
    "nixos:graphical",
    "nixos:minimal",
    "kde-neon:desktop",
    "kde-neon:dev",
    "aurora:stable",
    "aurora:nvidia-open",
    "bluefin:stable",
}


@pytest.fixture(scope="module")
def entries(feed_raw) -> dict[str, Entry]:
    return parse(feed_raw)


def test_capability_flags_match_the_catalogue(entries):
    http = {k for k, e in entries.items() if e.has_http}
    torrent = {k for k, e in entries.items() if e.has_torrent}
    assert len(http) == 100
    assert len(torrent) == 18
    assert len(http & torrent) == 14, "14 entries can use either transport"
    assert set(entries) - http == TORRENT_ONLY


def test_torrent_only_entries_are_routed_by_capability_not_null_check(entries):
    for key in TORRENT_ONLY:
        e = entries[key]
        assert e.download_url is None
        assert e.has_http is False
        assert e.has_torrent is True


def test_guid_is_constructed_because_the_feed_does_not_publish_it(entries, feed_doc):
    assert "guid" not in feed_doc["releases"]["debian:netinst"]
    e = entries["debian:netinst"]
    assert e.guid() == f"debian:netinst:{e.version}"
    assert e.distro == "debian"
    assert e.variant == "netinst"


def test_rolling_images_get_distinct_part_names_across_versions(entries):
    """The bug this token exists to prevent.

    `openSUSE-Tumbleweed-DVD-x86_64-Current.iso` is the same filename for every snapshot.
    A `.{filename}.part` would be the same temp file for Snapshot20260709 and
    Snapshot20260716, so aria2 --continue would append the new snapshot's bytes onto the
    old one's partial -- caught only by the checksum, after wasting the entire download.
    """
    for key in CONSTANT_FILENAME:
        old = entries[key]
        new = Entry.from_json(
            key, {**old.to_json(), "version": old.version + "-next", "checksum": "b" * 64}
        )
        assert new.filename == old.filename, f"{key} is supposed to have a constant filename"
        assert new.part_name() != old.part_name(), (
            f"{key}: a new version reuses the old .part -- this is the stale-partial bug"
        )


def test_part_token_does_not_depend_on_transport(entries):
    """The http->torrent handoff reuses the partial, so the name must be transport-free.

    Nothing here takes a transport argument, which is the point: it cannot be got wrong.
    The `gid` handed to aria2 is deliberately the opposite (see aria2.py) -- two identifiers
    that look alike and have opposite requirements.
    """
    e = entries["debian:netinst"]
    assert e.has_http and e.has_torrent
    assert e.part_name().endswith(".part")
    assert e.control_name() == e.part_name() + ".aria2"


def test_checksum_algo_is_not_always_sha256(entries):
    algos = {}
    for e in entries.values():
        algos[e.checksum_algo] = algos.get(e.checksum_algo, 0) + 1
    assert algos == {"sha256": 88, "sha512": 10, "md5": 4, None: 2}


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("debian:netinst", "sha-512"),  # a hardcoded sha-256 corrupts every Debian entry
        ("fedora:workstation", "sha-256"),
        ("batocera:x86_64", "md5"),  # and outright breaks the four md5 ones
        ("q4os:plasma", "md5"),
    ],
)
def test_aria2_checksum_maps_the_algorithm(entries, key, expected):
    line = entries[key].aria2_checksum()
    assert line.startswith(f"{expected}=")
    assert line.endswith(entries[key].checksum)


def test_entries_without_a_checksum_emit_no_checksum_line(entries):
    """aria2 rejects an empty digest as a parse error, so the line must be omitted, not blanked.

    Only two entries have no checksum, and only ONE of them can ever produce an HTTP job:
    anduinos is torrent-only, so tails:iso is the sole HTTP entry with nothing to hand aria2.
    """
    no_checksum = {k for k, e in entries.items() if e.checksum is None}
    assert no_checksum == {"tails:iso", "anduinos:en-us"}
    for key in no_checksum:
        assert entries[key].aria2_checksum() is None
    assert entries["anduinos:en-us"].has_http is False
    assert entries["tails:iso"].has_http is True


def test_signature_target_invariant(entries):
    """The invariant the whole GPG design rests on: a key implies a target.

    `signature_target` tells us whether the signature covers the ISO or a checksum file.
    We never infer it. That is only safe because wherever we *can* verify (a key is
    present), the target is present too -- so we are never left guessing. The four mx:*
    entries have a signature but no key, and so are unverifiable anyway.

    If a future feed breaks this, verify.py refuses rather than guesses. This test is the
    early warning.
    """
    with_target = {k for k, e in entries.items() if e.signature_target}
    with_key = {k for k, e in entries.items() if e.signing_key_url}
    with_sig = {k for k, e in entries.items() if e.signature_url}

    assert with_target == with_key, "a key without a target would force us to guess"
    assert len(with_sig) == 42
    assert len(with_key) == 38
    assert with_sig - with_key == {"mx:fluxbox", "mx:kde", "mx:xfce", "mx:xfce-ahs"}


def test_signature_target_parses_to_the_enum(entries):
    assert entries["opensuse:tumbleweed-dvd"].target is SignatureTarget.CHECKSUMS
    assert entries["arch:iso"].target is SignatureTarget.IMAGE
    assert entries["fedora:workstation"].target is None


def test_never_branch_on_the_verify_field(entries):
    """`verify: gpg` does not mean GPG is possible -- mx:* says gpg and carries no key."""
    for key in ("mx:xfce", "mx:kde"):
        assert entries[key].verify == "gpg"
        assert entries[key].signing_key_url is None


def test_from_json_round_trips():
    record = minimal_record()
    e = Entry.from_json("example:iso", record)
    assert e.to_json() == record
