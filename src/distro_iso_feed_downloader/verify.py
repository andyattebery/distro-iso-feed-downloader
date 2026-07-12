"""Integrity: what actually checked this file, and is that enough to place it?

Verification is orthogonal to transport. Three checks exist, and they are not a ladder:

* **The checksum** is the workhorse. aria2 validates it itself for HTTP downloads, before it
  reports success -- so a completed HTTP job has *already* passed it. It does NOT do this for
  torrents (`--checksum` is HTTP/FTP-only), which is why `post_hash` exists.
* **Piece hashes** make a completed torrent internally consistent by construction.
* **GPG** is best-effort on top, and the honest reason is worth stating: following a link to
  an "official" key gets you the trust of whoever controls that URL -- usually the same origin
  as the ISO and the checksum. GPG here is an *alternate check against the same root*, not a
  stronger tier. It catches corruption, a broken mirror, a flipped byte, a lazy swap that
  didn't re-sign. It does not stop an attacker who owns the distribution's origin. Neither
  does sha256.

**The trust chain for a `checksums` signature, which is the part everyone gets wrong.**
Verifying that `SHA512SUMS.sign` is a good signature over `SHA512SUMS` proves the *sums file*
is authentic and says **nothing whatsoever about our ISO** -- unless you then check that the
feed's checksum actually appears in that verified file. Without that final step the GPG check
is theatre: you have proved Debian signed a document you never read.

**And the obvious way to do that final step is wrong.** Matching on `filename` fails openSUSE:
its signed `.sha256` names the snapshot (`...Snapshot20260709-Media.iso`) while the feed names
the alias (`...-Current.iso`). Same bytes, same hash, different name. A filename-keyed match
finds nothing and hard-fails a perfectly good ISO on every run. So we match on the *checksum
value*, and use the filename as a cross-check when it is present.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import httpx

from . import checksums, gpgverify
from .models import Entry, SignatureTarget

log = logging.getLogger(__name__)

SIG_SUFFIXES = (".gpg", ".asc", ".sig", ".sign")


class Verdict(StrEnum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"  # could not check -- best-effort, may still be placeable
    INVALID = "invalid"  # actively bad -- never place
    NOT_APPLICABLE = "n/a"  # nothing to check


@dataclass(frozen=True, slots=True)
class GpgResult:
    verdict: Verdict
    detail: str = ""

    @property
    def fatal(self) -> bool:
        return self.verdict is Verdict.INVALID


def signed_url(signature_url: str) -> str | None:
    """The file a `checksums` signature covers: the signature URL minus its suffix."""
    for suffix in SIG_SUFFIXES:
        if signature_url.endswith(suffix):
            return signature_url[: -len(suffix)]
    return None


def _fetch(client: httpx.Client, url: str) -> bytes | None:
    try:
        r = client.get(url, follow_redirects=True, timeout=60)
        r.raise_for_status()
        return r.content
    except httpx.HTTPError as e:
        log.debug("fetch failed %s: %s", url, e)
        return None


def attest(sums_text: str, entry: Entry) -> GpgResult:
    """Is the feed's checksum attested by this (already GPG-verified) checksum file?

    Match on the value, cross-check on the name. See the module docstring for why the
    obvious name-first rule hard-fails openSUSE.
    """
    want = (entry.checksum or "").lower()
    if not want:
        return GpgResult(Verdict.UNVERIFIED, "the feed carries no checksum to attest")

    # 1. Strict path: the file names our artifact. Debian, Kali, Mint, Ubuntu. This is the
    #    branch that catches a genuine mismatch inside a multi-ISO SHA512SUMS.
    if hit := checksums.lookup(sums_text, entry.filename):
        _, value = hit
        if value.lower() == want:
            return GpgResult(Verdict.VERIFIED, f"signed sums list {entry.filename} = {want[:16]}…")
        return GpgResult(
            Verdict.INVALID,
            f"the signed sums file says {entry.filename} is {value[:16]}… but the feed says "
            f"{want[:16]}…",
        )

    # 2. Alias path: our filename is not in the file, but our checksum is. openSUSE's
    #    -Current.iso is an alias for the snapshot-named file its sidecar lists. This is not
    #    a weakening: aria2 independently proves the bytes hash to this value, so "these
    #    bytes hash to X" plus "the vendor signed X" is the same statement either way.
    table = checksums.parse(sums_text, default_name=entry.filename)
    for name, (_, value) in table.items():
        if value.lower() == want:
            return GpgResult(
                Verdict.VERIFIED, f"signed sums list this checksum under the name {name!r}"
            )

    return GpgResult(
        Verdict.INVALID, "the feed's checksum does not appear in the signed checksum file"
    )


def check_gpg(entry: Entry, part: Path, client: httpx.Client) -> GpgResult:
    """Verify the detached signature, if there is one and we can."""
    if not entry.signature_url:
        return GpgResult(Verdict.NOT_APPLICABLE)

    if not gpgverify.gpg_available():
        return GpgResult(Verdict.UNVERIFIED, "gpg/gpgv not on PATH")

    # `verify: gpg` does NOT imply a key exists. The four mx:* entries carry a signature and
    # no key, and there is nothing to verify a signature against but a key. Branch on the
    # fields, never on the `verify` string.
    if not entry.signing_key_url or not entry.signing_key_fingerprint:
        return GpgResult(Verdict.UNVERIFIED, "the feed carries a signature but no signing key")

    target = entry.target
    if target is None:
        # Cannot happen against today's feed (the target set and the key set are identical),
        # but if it ever did we refuse rather than infer. Inferring the target from the URL
        # is exactly the fragile heuristic this field exists to delete.
        return GpgResult(
            Verdict.UNVERIFIED, "a signing key with no signature_target; refusing to guess"
        )

    key = _fetch(client, entry.signing_key_url)
    if key is None:
        # A key-server blip is not an integrity event. Best-effort: warn, don't fail.
        return GpgResult(Verdict.UNVERIFIED, "could not fetch the signing key")

    want = entry.signing_key_fingerprint.upper()
    got = gpgverify.primary_fingerprint(key)
    if got != want:
        # A cheap early reject for a plainly-wrong key. This is NOT the security boundary --
        # primary_fingerprint reads only the first key in the blob, so an appended attacker key
        # would slip past it. The real gate is that the pinned fingerprint must be among the
        # keys that actually produced a good signature (enforced by passing pinned_fpr below).
        return GpgResult(
            Verdict.INVALID, f"the key at {entry.signing_key_url} is {got}, not the pinned {want}"
        )

    sig = _fetch(client, entry.signature_url)
    if sig is None:
        return GpgResult(Verdict.UNVERIFIED, "could not fetch the signature")

    if target is SignatureTarget.IMAGE:
        # We have the ISO. Do the full check the feed builder cannot -- it never downloads the
        # image. The pin is enforced inside the call: Proxmox dual-signs, so we accept iff the
        # PINNED key is among the good signers, not merely that gpg was happy with all of them.
        if gpgverify.verify_detached_path(key, sig, part, pinned_fpr=want):
            return GpgResult(Verdict.VERIFIED, f"good signature over the image under {want}")
        return GpgResult(Verdict.INVALID, "the pinned key did not sign the image")

    # target is CHECKSUMS. The signature is over a checksum file, and that file comes in two
    # shapes. A clearsigned file (AlmaLinux's CHECKSUM) embeds the signature inline and IS the
    # `signature_url` -- we already fetched it into `sig`. A detached signature (Debian, Ubuntu,
    # Rocky, ...) sits at a `.gpg`/`.asc`/... URL and signs a separate sums file.
    if sig.lstrip().startswith(b"-----BEGIN PGP SIGNED MESSAGE-----"):
        payload = gpgverify.verify_clearsigned(key, sig, pinned_fpr=want)
        if payload is None:
            return GpgResult(Verdict.INVALID, "the pinned key did not sign the checksum file")
        # attest() must read gpg's verified payload, never the raw document -- otherwise it
        # would parse checksum lines that nobody signed.
        return attest(payload, entry)

    url = signed_url(entry.signature_url)
    if url is None:
        return GpgResult(
            Verdict.UNVERIFIED, f"cannot derive the signed file from {entry.signature_url}"
        )

    sums = _fetch(client, url)
    if sums is None:
        return GpgResult(Verdict.UNVERIFIED, f"could not fetch the signed checksum file {url}")

    if not gpgverify.verify_detached(key, sig, sums, pinned_fpr=want):
        return GpgResult(Verdict.INVALID, f"the pinned key did not sign {url}")

    return attest(sums.decode("utf-8", "replace"), entry)


def post_hash(entry: Entry, part: Path) -> bool | None:
    """Hash a completed torrent against the feed's checksum. None if there is nothing to check.

    aria2 will not do this: `--checksum` applies only to HTTP/FTP. A completed torrent is
    internally consistent (its piece hashes passed), but "internally consistent" is not the
    same as "the artifact the feed described" -- and nobody else in the pipeline checks that.
    """
    if not entry.checksum or not entry.checksum_algo:
        return None
    try:
        h = hashlib.new(entry.checksum_algo)
    except ValueError:
        log.warning("%s: unknown checksum algorithm %r", entry.key, entry.checksum_algo)
        return None

    with part.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest().lower() == entry.checksum.lower()
