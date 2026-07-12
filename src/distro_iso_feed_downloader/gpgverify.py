"""Thin wrappers over `gpg`, so a signature can be checked against a pinned key.

Everything here operates on **bytes** the caller already fetched, in a throwaway
`GNUPGHOME` -- the user's real keyring is never touched, and nothing is trusted into
it. Every function fails closed: a missing binary, a malformed key, a bad signature
all return ``None``/``False``/``[]`` rather than raising, because a caller must never
take the run down.

**Why the verdict is a set of primary fingerprints, not a `gpgv` exit code.**

The obvious implementation -- build a keyring of the pinned key, run `gpgv`, trust its
exit code -- is wrong in two ways that both bit us in production:

1. `gpgv` exits non-zero unless it can verify *every* signature in the file. Proxmox
   signs its ISOs with two keys (the current release key and the previous one), so a
   file that is perfectly good under the pinned key still exits non-zero, and we hard-
   failed a valid ISO.
2. Trusting the exit code with the *whole fetched blob* in the keyring means that if
   the key URL ever served `[pinned key] ++ [attacker key]`, a signature by the attacker
   would verify and be accepted -- the fingerprint pin, which checks only the *first*
   key in the blob, never sees it.

`valid_signers()` fixes both: it asks gpg *who actually signed these bytes* and returns
the set of **primary-key fingerprints** that produced a good signature. The caller then
accepts iff the pinned fingerprint is in that set. Extra co-signers are ignored (we asked
"did the pinned key sign this?", not "do I know every signer"), and a signature by an
appended attacker key has a different primary fingerprint, so it is not the pin and is
rejected.

`sig_issuer`/`issuer_in_key` remain for the feed builder, which never downloads the ISO
and so can only inspect who a signature *names*; the downloader has the bytes and does
the real check.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

# gpg verification needs no agent; `--no-autostart` stops 2.x spawning one per home.
_BASE = ("--batch", "--no-tty", "--no-autostart", "--with-colons")


def gpg_available() -> bool:
    """Is a usable `gpg` on PATH? Checked once so the build can skip the gate cleanly."""
    return shutil.which("gpg") is not None and shutil.which("gpgv") is not None


def _run(args: list[str], *, home: str | None = None, stdin: bytes | None = None):
    # Merge, never replace: a bare {"GNUPGHOME": home} would wipe PATH and gpg would
    # not be found at all -- a failure that looks exactly like "verification failed."
    env = {**os.environ, "GNUPGHOME": home} if home else None
    try:
        return subprocess.run(
            args, input=stdin, capture_output=True, env=env, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None


def key_fingerprints(key_bytes: bytes) -> list[str]:
    """Every fingerprint in a key blob (primary first, then subkeys), uppercase hex.

    Reads the key without importing it into any real keyring. Empty on any error.
    """
    with tempfile.TemporaryDirectory() as home:
        Path(home).chmod(0o700)
        r = _run(["gpg", *_BASE, "--show-keys"], home=home, stdin=key_bytes)
    if not r or r.returncode != 0:
        return []
    return re.findall(r"^fpr:*([0-9A-Fa-f]{40}):", r.stdout.decode("utf-8", "replace"), re.M)


def primary_fingerprint(key_bytes: bytes) -> str | None:
    """The primary key fingerprint -- the value projects publish and we pin against."""
    fprs = key_fingerprints(key_bytes)
    return fprs[0].upper() if fprs else None


def _import(home: str, key_bytes: bytes) -> bool:
    """Import a key blob into a throwaway keyring at `home`. False on any error."""
    imp = _run(
        ["gpg", *_BASE, "--no-default-keyring", "--keyring", str(Path(home) / "ring.gpg"),
         "--import"],
        home=home,
        stdin=key_bytes,
    )
    return bool(imp and imp.returncode == 0)


# VALIDSIG <signing-fpr> <date> <ts> <exp-ts> <ver> <reserved> <pk-algo> <hash-algo>
#          <sig-class> <PRIMARY-fpr>
# The last field is the PRIMARY key's fingerprint even when a subkey made the signature
# (Tails signs that way), which is exactly what we want to compare against the pin.
_VALIDSIG = re.compile(r"^\[GNUPG:\] VALIDSIG (?:\S+ ){9}([0-9A-Fa-f]{40})\s*$", re.M)


def _valid_signers(args: list[str], home: str, stdin: bytes | None = None) -> set[str]:
    r = _run(["gpg", *_BASE, "--no-default-keyring", "--keyring", str(Path(home) / "ring.gpg"),
              "--status-fd", "1", *args], home=home, stdin=stdin)
    if r is None:
        return set()
    # Deliberately NOT gated on returncode: gpg exits non-zero when *any* signature in a
    # multi-sig file is unverifiable, even though the pinned one verified fine. The status
    # lines are the source of truth, not the exit code.
    text = r.stdout.decode("utf-8", "replace")
    return {m.group(1).upper() for m in _VALIDSIG.finditer(text)}


def valid_signers_detached(key_bytes: bytes, sig_bytes: bytes, data_path: Path) -> set[str]:
    """Primary fingerprints that made a good detached signature over `data_path`.

    gpg streams the data file, so this is cheap even for a 14 GB ISO -- the file is read in
    place, never copied into the temp dir.
    """
    with tempfile.TemporaryDirectory() as home:
        Path(home).chmod(0o700)
        if not _import(home, key_bytes):
            return set()
        sig = Path(home) / "artifact.sig"
        sig.write_bytes(sig_bytes)
        return _valid_signers(["--verify", str(sig), str(data_path)], home)


def verify_clearsigned(key_bytes: bytes, doc_bytes: bytes, *, pinned_fpr: str) -> str | None:
    """Return the signed payload of a clearsigned document, iff the pinned key signed it.

    Safe by construction: the payload comes back *only* when the pin is among the good
    signers, so a caller cannot accidentally read tampered text. And the payload is gpg's own
    extraction of the signed region -- never the raw input -- because that region is the only
    part anyone put their name to. None if the pin did not sign it, or it is not a well-formed
    clearsigned message.
    """
    with tempfile.TemporaryDirectory() as home:
        Path(home).chmod(0o700)
        if not _import(home, key_bytes):
            return None
        doc = Path(home) / "clearsigned.asc"
        out = Path(home) / "payload"
        doc.write_bytes(doc_bytes)
        signers = _valid_signers(["--output", str(out), "--yes", "--verify", str(doc)], home)
        if pinned_fpr.upper() not in signers:
            return None
        return out.read_text(encoding="utf-8", errors="replace") if out.exists() else None


def verify_detached(
    key_bytes: bytes, sig_bytes: bytes, data_bytes: bytes, *, pinned_fpr: str
) -> bool:
    """Did the pinned key make a good detached signature over `data_bytes`?

    Convenience wrapper for callers holding the data in memory (a small sums file). For a
    multi-GB ISO use `valid_signers_detached` with the on-disk path instead.
    """
    with tempfile.TemporaryDirectory() as home:
        data = Path(home) / "artifact"
        data.write_bytes(data_bytes)
        return pinned_fpr.upper() in valid_signers_detached(key_bytes, sig_bytes, data)


def verify_detached_path(
    key_bytes: bytes, sig_bytes: bytes, data_path: Path, *, pinned_fpr: str
) -> bool:
    """Did the pinned key make a good detached signature over the file at `data_path`?

    Used for `signature_target: image` -- the signature covers the ISO itself, which we have
    on disk. gpg streams it, so this is the only feasible check for the multi-GB images (Arch,
    Manjaro, KDE neon, EndeavourOS, Tails, antiX, CachyOS, Proxmox), and it is measured at
    ~0.8 s over a 676 MB ISO. Proxmox dual-signs, so a plain exit-code check would reject it;
    this asks specifically whether the *pinned* key is among the good signers.
    """
    return pinned_fpr.upper() in valid_signers_detached(key_bytes, sig_bytes, data_path)


def sig_issuer(sig_bytes: bytes) -> str | None:
    """The (sub)key a detached signature was issued by: full fpr if present, else a
    16-hex long key id. Needs no signed data, so it works for over-the-ISO sigs."""
    r = _run(["gpg", "--list-packets"], stdin=sig_bytes)
    if not r or r.returncode != 0:
        return None
    text = r.stdout.decode("utf-8", "replace")
    if m := re.search(r"issuer fpr v\d ([0-9A-Fa-f]{40})", text):
        return m.group(1).upper()
    if m := re.search(r"keyid ([0-9A-Fa-f]{16})", text):
        return m.group(1).upper()
    return None


def issuer_in_key(issuer: str, key_bytes: bytes) -> bool:
    """Was `issuer` (fpr or long key id) made by this key -- its primary or a subkey?

    Tails signs with a subkey of its published primary, so a match against the
    primary alone would wrongly reject it; this checks every fingerprint, by suffix
    when the issuer is only a 16-hex key id.
    """
    issuer = issuer.upper()
    for fpr in (f.upper() for f in key_fingerprints(key_bytes)):
        if fpr == issuer or fpr.endswith(issuer):
            return True
    return False
