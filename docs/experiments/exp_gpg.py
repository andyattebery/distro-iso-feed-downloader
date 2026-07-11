"""The GPG trust chain is the tool's entire security story and is 100% untested.
Run it against the REAL feed, live network, for a representative sample.

For each entry:  fetch key -> pin fingerprint -> fetch sig -> derive+fetch signed file
                 -> gpgv -> assert the FEED's checksum appears in the signed sums file.
"""
import json, re, subprocess, tempfile, urllib.request
from pathlib import Path

FEED = json.load(open("/Users/andy/Projects/distro-iso-feed/feed/latest.json"))
R = FEED["releases"]
SIG_SUFFIXES = (".gpg", ".asc", ".sig", ".sign")
UA = {"User-Agent": "distro-iso-feed-downloader/0 (+experiment)"}


def get(url, limit=8_000_000):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read(limit)
    except Exception as e:
        return f"ERR {type(e).__name__}: {e}"


def signed_url_for(sig_url):
    """The `checksums` branch must fetch the file the sig covers. Derive it."""
    u = sig_url
    sf = u.endswith("/download")            # SourceForge
    if sf:
        u = u[: -len("/download")]
    for s in SIG_SUFFIXES:
        if u.endswith(s):
            u = u[: -len(s)]
            break
    else:
        return None                          # no recognised sig suffix
    return u + ("/download" if sf else "")


def gpg(args, home, stdin=None):
    import os
    env = {**os.environ, "GNUPGHOME": home}
    return subprocess.run(["gpg", "--batch", "--no-tty", "--no-autostart", "--with-colons", *args],
                          input=stdin, capture_output=True, env=env, timeout=60)


def fingerprints(key: bytes) -> list[str]:
    with tempfile.TemporaryDirectory() as h:
        Path(h).chmod(0o700)
        r = gpg(["--show-keys"], h, key)
    if r.returncode != 0:
        return []
    return [m.upper() for m in re.findall(r"^fpr:*([0-9A-Fa-f]{40}):", r.stdout.decode("utf8", "replace"), re.M)]


def gpgv(key: bytes, sig: bytes, data: bytes) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as h:
        Path(h).chmod(0o700)
        kr = str(Path(h) / "pin.gpg")
        imp = gpg(["--no-default-keyring", "--keyring", kr, "--import"], h, key)
        if imp.returncode != 0:
            return False, "key import failed"
        (Path(h) / "a.sig").write_bytes(sig)
        (Path(h) / "a").write_bytes(data)
        import os
        r = subprocess.run(["gpgv", "--keyring", kr, str(Path(h) / "a.sig"), str(Path(h) / "a")],
                           capture_output=True, env={**os.environ, "GNUPGHOME": h}, timeout=60)
    err = r.stderr.decode("utf8", "replace")
    return r.returncode == 0, err.strip().splitlines()[-1] if err.strip() else ""


def checksum_in_sums(sums: bytes, filename: str, checksum: str) -> str:
    text = sums.decode("utf8", "replace")
    want = checksum.lower()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{32,128})\s+[*]?(.+)$", line)          # GNU
        if not m:
            m2 = re.match(r"^\w+\s*\((.+)\)\s*=\s*([0-9a-fA-F]{32,128})$", line)  # BSD
            if not m2:
                continue
            name, hexv = m2.group(1), m2.group(2)
        else:
            hexv, name = m.group(1), m.group(2)
        if Path(name.strip()).name == filename:
            return "MATCH" if hexv.lower() == want else f"MISMATCH (sums={hexv[:16]}…)"
    return "FILENAME NOT IN SUMS"


SAMPLE = ["debian:netinst", "kali:live", "arch:iso", "opensuse:tumbleweed-dvd",
          "mint:cinnamon", "tails:iso", "manjaro:kde", "mx:xfce", "endeavouros:default",
          "kde-neon:desktop", "ubuntu:desktop-lts"]

print(f"{'key':24} {'target':10} {'key fetch':11} {'fpr pin':8} {'sig':6} {'gpgv':6} chain")
print("-" * 104)
for k in SAMPLE:
    e = R[k]
    tgt = e.get("signature_target")
    if not e["signature_url"]:
        print(f"{k:24} {'—':10} (no signature_url; verify={e['verify']})")
        continue
    if not e["signing_key_url"]:
        print(f"{k:24} {str(tgt):10} NO KEY URL  ->  UNVERIFIED by policy (expected: the 4 mx:*)")
        continue

    key = get(e["signing_key_url"])
    if isinstance(key, str):
        print(f"{k:24} {str(tgt):10} {key[:40]}")
        continue
    fprs = fingerprints(key)
    pinned = e["signing_key_fingerprint"].upper()
    pin_ok = bool(fprs) and fprs[0] == pinned

    sig = get(e["signature_url"])
    sig_ok = not isinstance(sig, str)

    verdict, chain = "-", "-"
    if sig_ok and pin_ok:
        if tgt == "image":
            chain = "n/a (sig covers the multi-GB ISO; not downloading it here)"
            iss = subprocess.run(["gpg", "--list-packets"], input=sig,
                                 capture_output=True).stdout.decode("utf8", "replace")
            m = re.search(r"issuer fpr v\d ([0-9A-Fa-f]{40})", iss) or \
                re.search(r"keyid ([0-9A-Fa-f]{16})", iss)
            issuer = m.group(1).upper() if m else "?"
            in_key = any(f == issuer or f.endswith(issuer) for f in fprs)
            verdict = "ISSUER-OK" if in_key else "ISSUER-BAD"
            chain = f"issuer {issuer[:16]}… in key: {in_key}"
        elif tgt == "checksums":
            su = signed_url_for(e["signature_url"])
            sums = get(su) if su else "ERR no suffix"
            if isinstance(sums, str):
                verdict, chain = "NOSUMS", f"{sums[:44]} <- {str(su)[-46:]}"
            else:
                good, msg = gpgv(key, sig, sums)
                verdict = "GOOD" if good else "BAD"
                if good:
                    chain = checksum_in_sums(sums, e["filename"], e["checksum"] or "")
                else:
                    chain = msg[:52]
    print(f"{k:24} {str(tgt):10} {'ok ' + str(len(key)) + 'B':11} "
          f"{'OK' if pin_ok else 'FAIL':8} {'ok' if sig_ok else 'FAIL':6} {verdict:6} {chain}")
