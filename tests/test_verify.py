"""The trust chain, with real gpg.

Faking gpg here would test the mock. The whole question is "does a real signature verify
against a real key, and does a tampered file fail" -- so these build a throwaway keyring
and sign real bytes.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from distro_iso_feed_downloader import gpgverify
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Entry, SignatureTarget
from distro_iso_feed_downloader.verify import Verdict, attest, post_hash, signed_url

needs_gpg = pytest.mark.skipif(
    not (shutil.which("gpg") and shutil.which("gpgv")), reason="needs gpg and gpgv"
)


@dataclass
class Key:
    """A throwaway signing key, with its fingerprint and both signing modes."""

    pub: bytes
    fpr: str
    _home: str

    def _env(self):
        return {**os.environ, "GNUPGHOME": self._home}

    def sign(self, data: bytes) -> bytes:
        """A detached signature over `data`."""
        return subprocess.run(
            ["gpg", "--batch", "--detach-sign", "--output", "-"],
            env=self._env(), input=data, capture_output=True, check=True,
        ).stdout

    def clearsign(self, text: bytes) -> bytes:
        return subprocess.run(
            ["gpg", "--batch", "--clearsign", "--output", "-"],
            env=self._env(), input=text, capture_output=True, check=True,
        ).stdout


def _make_key(name: str) -> Key:
    home = tempfile.mkdtemp()
    Path(home).chmod(0o700)
    env = {**os.environ, "GNUPGHOME": home}
    subprocess.run(
        ["gpg", "--batch", "--passphrase", "", "--quick-generate-key", name,
         "ed25519", "sign", "never"],
        env=env, capture_output=True, check=True, timeout=60,
    )
    colons = subprocess.run(
        ["gpg", "--with-colons", "--list-keys"], env=env, capture_output=True, check=True
    ).stdout.decode()
    fpr = re.search(r"^fpr:*([0-9A-F]{40}):", colons, re.M).group(1)
    pub = subprocess.run(["gpg", "--export"], env=env, capture_output=True, check=True).stdout
    return Key(pub=pub, fpr=fpr, _home=home)


@pytest.fixture(scope="module")
def keypair():
    """The pinned key -- 'A'."""
    k = _make_key("Key A <a@example.invalid>")
    yield k
    shutil.rmtree(k._home, ignore_errors=True)


@pytest.fixture(scope="module")
def key_b():
    """A second, independent key -- the co-signer / attacker in the multi-sig tests."""
    k = _make_key("Key B <b@example.invalid>")
    yield k
    shutil.rmtree(k._home, ignore_errors=True)


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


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
    sums = b"deadbeef  thing.iso\n"
    assert gpgverify.verify_detached(keypair.pub, keypair.sign(sums), sums, pinned_fpr=keypair.fpr)


@needs_gpg
def test_a_tampered_sums_file_fails(keypair):
    sig = keypair.sign(b"deadbeef  thing.iso\n")
    assert not gpgverify.verify_detached(
        keypair.pub, sig, b"cafebabe  thing.iso\n", pinned_fpr=keypair.fpr
    )


@needs_gpg
def test_verify_detached_path_checks_a_file_in_place(keypair, tmp_path):
    """The image path: gpg streams the ISO where it lies, never copying it."""
    iso = tmp_path / "big.iso"
    iso.write_bytes(os.urandom(3 * 1024 * 1024))
    sig = keypair.sign(iso.read_bytes())
    assert gpgverify.verify_detached_path(keypair.pub, sig, iso, pinned_fpr=keypair.fpr)


@needs_gpg
def test_a_single_flipped_byte_is_caught(keypair, tmp_path):
    iso = tmp_path / "big.iso"
    data = bytearray(os.urandom(1024 * 1024))
    iso.write_bytes(data)
    sig = keypair.sign(bytes(data))

    data[len(data) // 2] ^= 0xFF
    iso.write_bytes(bytes(data))
    assert not gpgverify.verify_detached_path(keypair.pub, sig, iso, pinned_fpr=keypair.fpr)


@needs_gpg
def test_the_wrong_key_does_not_verify(keypair, key_b, tmp_path):
    """The pin exists to catch a swapped key at the key URL."""
    data = b"payload"
    sig = key_b.sign(data)  # signed by B
    # Pinning A, with only A's key blob, must reject a signature made by B.
    assert not gpgverify.verify_detached(keypair.pub, sig, data, pinned_fpr=keypair.fpr)


@needs_gpg
def test_a_multi_signature_file_verifies_under_the_pinned_key(keypair, key_b, tmp_path):
    """THE Proxmox case, and the bug that started this.

    Proxmox signs each ISO with two keys (the current release key and the previous one). A
    plain `gpgv` exits non-zero because it cannot verify the second signature, and we used to
    map that to INVALID and hard-fail a perfectly good ISO. We must accept it: the PINNED key
    made a good signature over these exact bytes.
    """
    iso = tmp_path / "proxmox.iso"
    iso.write_bytes(os.urandom(2 * 1024 * 1024))
    # One detached-signature file containing BOTH signatures, exactly like proxmox's .asc.
    both = keypair.sign(iso.read_bytes()) + key_b.sign(iso.read_bytes())

    # The pinned key (A) is among the signers -> verified, even though B is unknown to A's blob.
    assert gpgverify.verify_detached_path(keypair.pub, both, iso, pinned_fpr=keypair.fpr)
    # Sanity: the co-signer's primary is present in the raw signer set, and A's is what we gate on.
    signers = gpgverify.valid_signers_detached(keypair.pub, both, iso)
    assert keypair.fpr in signers


@needs_gpg
def test_multi_signature_over_tampered_data_still_fails(keypair, key_b, tmp_path):
    """The multi-sig relaxation must not weaken tamper detection."""
    iso = tmp_path / "proxmox.iso"
    data = bytearray(os.urandom(1024 * 1024))
    iso.write_bytes(data)
    both = keypair.sign(bytes(data)) + key_b.sign(bytes(data))

    data[0] ^= 0xFF
    iso.write_bytes(bytes(data))
    assert not gpgverify.verify_detached_path(keypair.pub, both, iso, pinned_fpr=keypair.fpr)


@needs_gpg
def test_append_attack_is_rejected(keypair, key_b, tmp_path):
    """The security hardening. If the key URL served [pinned A] ++ [attacker B], the old pin
    (which reads only the first key in the blob) passed, the whole blob went into the keyring,
    and a signature made by B was accepted. Gating on 'a VALIDSIG whose PRIMARY fpr is the pin'
    rejects it: B's signature has B's primary fingerprint, which is not the pin.
    """
    data = b"the iso bytes"
    iso = tmp_path / "x.iso"
    iso.write_bytes(data)
    concatenated_blob = keypair.pub + key_b.pub  # pinned key, attacker key appended
    sig_by_attacker = key_b.sign(data)

    assert not gpgverify.verify_detached_path(
        concatenated_blob, sig_by_attacker, iso, pinned_fpr=keypair.fpr
    )


@needs_gpg
def test_clearsigned_document_round_trips_the_verified_payload(keypair):
    """AlmaLinux's CHECKSUM is clearsigned, not detached. The payload must come from gpg's
    own extraction, and only when the pin signed it."""
    text = b"SHA256 (AlmaLinux-10.2-x86_64-minimal.iso) = deadbeef\n"
    doc = keypair.clearsign(text)

    payload = gpgverify.verify_clearsigned(keypair.pub, doc, pinned_fpr=keypair.fpr)
    assert payload is not None
    assert "AlmaLinux-10.2-x86_64-minimal.iso" in payload
    assert "deadbeef" in payload


@needs_gpg
def test_clearsigned_tamper_returns_none(keypair):
    text = b"SHA256 (real.iso) = deadbeef\n"
    doc = bytearray(keypair.clearsign(text))
    tampered = bytes(doc).replace(b"deadbeef", b"cafebabe")
    assert gpgverify.verify_clearsigned(keypair.pub, tampered, pinned_fpr=keypair.fpr) is None


@needs_gpg
def test_clearsigned_wrong_pin_returns_none(keypair, key_b):
    """Signed by A, but B is pinned -> no payload, so its checksums are never read."""
    doc = keypair.clearsign(b"SHA256 (x.iso) = deadbeef\n")
    assert gpgverify.verify_clearsigned(keypair.pub, doc, pinned_fpr=key_b.fpr) is None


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
