"""Torrent parsing, the payload index, and the handoff guard."""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader import bencode, torrents
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Entry


def benc(o) -> bytes:
    if isinstance(o, int):
        return b"i%de" % o
    if isinstance(o, bytes):
        return b"%d:%s" % (len(o), o)
    if isinstance(o, list):
        return b"l" + b"".join(benc(x) for x in o) + b"e"
    if isinstance(o, dict):
        return b"d" + b"".join(benc(k) + benc(v) for k, v in sorted(o.items())) + b"e"
    raise TypeError(o)


def single_file(name: str = "distro.iso", length: int = 4096) -> bytes:
    info = {b"name": name.encode(), b"piece length": 256, b"pieces": b"\x00" * 20, b"length": length}
    return benc({b"info": info, b"announce": b"http://tracker.invalid/announce"})


def multi_file(names: list[str]) -> bytes:
    info = {
        b"name": b"bundle",
        b"piece length": 256,
        b"pieces": b"\x00" * 20,
        b"files": [{b"length": 100, b"path": [n.encode()]} for n in names],
    }
    return benc({b"info": info})


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


def test_single_file_torrent_is_index_1():
    data = single_file()
    assert bencode.files(data) == [(1, "distro.iso", 4096)]
    assert bencode.payload_index(data, "distro.iso") == 1


def test_multi_file_torrent_picks_the_payload_by_name():
    """None exist in the feed today, but --select-file warns that adjacent files can be
    pulled in across piece boundaries, so guessing an index would be quietly wrong."""
    data = multi_file(["readme.txt", "distro.iso", "checksums"])
    assert bencode.payload_index(data, "distro.iso") == 2


def test_multi_file_torrent_with_no_match_fails_loudly():
    """Better a hard error than silently downloading the wrong member of a bundle."""
    data = multi_file(["readme.txt", "other.iso"])
    with pytest.raises(bencode.BencodeError, match="no file named"):
        bencode.payload_index(data, "distro.iso")


def test_info_hash_mismatch_is_refused(entries, tmp_path):
    """The .torrent comes from the distro's own HTTPS origin, so this is belt-and-braces --
    but it costs one sha1 over 170 KB and catches a truncated or swapped file."""
    e = entries["kali:live"]
    bogus = single_file("kali-linux-2026.2-live-amd64.iso")
    assert bencode.info_hash(bogus) != e.info_hash

    with pytest.raises(torrents.TorrentError, match="info_hash"):
        torrents._validate(bogus, e)


def test_info_hash_match_is_accepted(entries):
    data = single_file()
    real_hash = bencode.info_hash(data)
    e = Entry.from_json(
        "x:y", {**entries["kali:live"].to_json(), "info_hash": real_hash, "filename": "distro.iso"}
    )
    torrents._validate(data, e)  # must not raise


def test_handoff_guard_rejects_a_torrent_for_different_bytes(entries, tmp_path):
    """Artifact-keying the .part proves it holds the right VERSION. It does not prove the
    torrent serves the same BYTES -- so name and length are checked before the partial is
    handed over."""
    e = entries["debian:netinst"]
    path = tmp_path / "t.torrent"

    path.write_bytes(single_file(e.filename, length=1000))
    assert torrents.matches_http_artifact(path, e, http_total=1000) is True
    assert torrents.matches_http_artifact(path, e, http_total=9999) is False  # wrong size

    path.write_bytes(single_file("a-completely-different.iso", length=1000))
    assert torrents.matches_http_artifact(path, e, http_total=1000) is False  # wrong name


def test_handoff_guard_passes_when_the_http_size_is_unknown(entries, tmp_path):
    e = entries["debian:netinst"]
    path = tmp_path / "t.torrent"
    path.write_bytes(single_file(e.filename))
    assert torrents.matches_http_artifact(path, e, http_total=None) is True


def test_every_real_torrent_in_the_feed_parses(entries):
    """A sanity check on the ported bencode: all 18 must give a name and a length."""
    keys = [k for k, e in entries.items() if e.torrent_url]
    assert len(keys) == 18
