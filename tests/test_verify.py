"""The trust chain, with real gpg.

Faking gpg here would test the mock. The whole question is "does a real signature verify
against a real key, and does a tampered file fail" -- so these build a throwaway keyring
and sign real bytes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from distro_iso_feed_downloader import gpgverify
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Entry, SignatureTarget
from distro_iso_feed_downloader.verify import Verdict, attest, post_hash, signed_url

needs_gpg = pytest.mark.skipif(
    not (shutil.which("gpg") and shutil.which("gpgv")), reason="needs gpg and gpgv"
)


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


@pytest.fixture(scope="module")
def keypair():
    """A throwaway signing key. Never touches the user's real keyring."""
    home = tempfile.mkdtemp()
    Path(home).chmod(0o700)
    env = {**os.environ, "GNUPGHOME": home}
    subprocess.run(
        ["gpg", "--batch", "--passphrase", "", "--quick-generate-key", "Test <t@example.invalid>",
         "ed25519", "sign", "never"],
        env=env, capture_output=True, check=True, timeout=60,
    )
    pub = subprocess.run(
        ["gpg", "--export"], env=env, capture_output=True, check=True
    ).stdout

    def sign(data: bytes) -> bytes:
        return subprocess.run(
            ["gpg", "--batch", "--detach-sign", "--output", "-"],
            env=env, input=data, capture_output=True, check=True,
        ).stdout

    yield pub, sign
    shutil.rmtree(home, ignore_errors=True)


# -- the signed-file URL --------------------------------------------------------------


@pytest.mark.parametrize(
    ("sig", "expected"),
    [
        (".../SHA512SUMS.sign", ".../SHA512SUMS"),
        (".../SHA256SUMS.gpg", ".../SHA256SUMS"),
        (".../sha256sum.txt.gpg", ".../sha256sum.txt"),
        (".../openSUSE-Tumbleweed-DVD-x86_64-Current.iso.sha256.asc",
         ".../openSUSE-Tumbleweed-DVD-x86_64-Current.iso.sha256"),
    ],
)
def test_signed_url_strips_the_signature_suffix(sig, expected):
    assert signed_url(sig) == expected


def test_every_checksums_target_in_the_feed_yields_a_signed_url(entries):
    """If this fails, some entry's signature URL has a suffix we don't know, and its GPG
    check would silently degrade to UNVERIFIED."""
    for e in entries.values():
        if e.target is SignatureTarget.CHECKSUMS:
            assert signed_url(e.signature_url) is not None, e.key


# -- attestation: the step that makes the GPG check mean something ---------------------


def test_attest_matches_our_filename(entries):
    """The strict path: the sums file names our artifact."""
    e = entries["debian:netinst"]
    sums = f"{e.checksum}  {e.filename}\n0000  something-else.iso\n"
    assert attest(sums, e).verdict is Verdict.VERIFIED


def test_attest_catches_a_real_mismatch(entries):
    """A multi-ISO SHA512SUMS that lists our filename with a DIFFERENT hash is alarming."""
    e = entries["debian:netinst"]
    sums = f"{'0' * 128}  {e.filename}\n"
    r = attest(sums, e)
    assert r.verdict is Verdict.INVALID
    assert "but the feed says" in r.detail


def test_attest_handles_the_opensuse_alias(entries):
    """THE regression test.

    openSUSE's signed .sha256 names the snapshot; the feed names the -Current alias. Same
    bytes, same hash, different name. A filename-keyed match finds nothing and hard-fails a
    perfectly good ISO on every single run. This is verbatim from the live feed.
    """
    e = entries["opensuse:tumbleweed-dvd"]
    assert e.filename == "openSUSE-Tumbleweed-DVD-x86_64-Current.iso"
    sums = f"{e.checksum}  openSUSE-Tumbleweed-DVD-x86_64-Snapshot20260709-Media.iso\n"

    r = attest(sums, e)
    assert r.verdict is Verdict.VERIFIED, "openSUSE must verify, not hard-fail"
    assert "Snapshot20260709" in r.detail


def test_attest_rejects_a_checksum_that_is_simply_absent(entries):
    e = entries["debian:netinst"]
    sums = f"{'a' * 128}  some-other.iso\n"
    assert attest(sums, e).verdict is Verdict.INVALID


# -- real gpg -------------------------------------------------------------------------


@needs_gpg
def test_a_good_signature_over_a_sums_file_verifies(keypair):
    pub, sign = keypair
    sums = b"deadbeef  thing.iso\n"
    assert gpgverify.verify_detached(pub, sign(sums), sums) is True


@needs_gpg
def test_a_tampered_sums_file_fails(keypair):
    pub, sign = keypair
    sig = sign(b"deadbeef  thing.iso\n")
    assert gpgverify.verify_detached(pub, sig, b"cafebabe  thing.iso\n") is False


@needs_gpg
def test_verify_detached_path_checks_a_file_in_place(keypair, tmp_path):
    """The image path: gpgv streams the ISO where it lies, never copying it."""
    pub, sign = keypair
    iso = tmp_path / "big.iso"
    iso.write_bytes(os.urandom(3 * 1024 * 1024))
    sig = sign(iso.read_bytes())

    assert gpgverify.verify_detached_path(pub, sig, iso) is True


@needs_gpg
def test_a_single_flipped_byte_is_caught(keypair, tmp_path):
    pub, sign = keypair
    iso = tmp_path / "big.iso"
    data = bytearray(os.urandom(1024 * 1024))
    iso.write_bytes(data)
    sig = sign(bytes(data))

    data[len(data) // 2] ^= 0xFF
    iso.write_bytes(bytes(data))
    assert gpgverify.verify_detached_path(pub, sig, iso) is False


@needs_gpg
def test_the_wrong_key_does_not_verify(keypair, tmp_path):
    """The fingerprint pin exists to catch a swapped key at the key URL."""
    pub, sign = keypair
    data = b"payload"
    sig = sign(data)
    other = subprocess.run(
        ["gpg", "--batch", "--yes", "--export"], capture_output=True, check=False
    ).stdout
    if other and other != pub:
        assert gpgverify.verify_detached(other, sig, data) is False


# -- the torrent post-hash ------------------------------------------------------------


def test_post_hash_confirms_a_good_torrent(entries, tmp_path):
    """aria2 never checks the feed's checksum on a torrent. Somebody has to."""
    import hashlib

    payload = os.urandom(4096)
    e = Entry.from_json(
        "kali:live",
        {
            **entries["kali:live"].to_json(),
            "checksum": hashlib.sha256(payload).hexdigest(),
            "checksum_algo": "sha256",
        },
    )
    part = tmp_path / "x.part"
    part.write_bytes(payload)
    assert post_hash(e, part) is True


def test_post_hash_catches_a_torrent_the_feed_did_not_vouch_for(entries, tmp_path):
    """The dangerous case: the piece hashes passed, so BitTorrent says the file is fine --
    but it is not the artifact the feed described."""
    e = entries["kali:live"]
    part = tmp_path / "x.part"
    part.write_bytes(b"not the iso the feed described")
    assert post_hash(e, part) is False


def test_post_hash_is_skipped_when_there_is_no_checksum(entries, tmp_path):
    """anduinos:en-us has no checksum at all -- its piece hashes are the only check, and
    that is fine. There is nothing to post-hash against."""
    e = entries["anduinos:en-us"]
    assert e.checksum is None
    part = tmp_path / "x.part"
    part.write_bytes(b"whatever")
    assert post_hash(e, part) is None
