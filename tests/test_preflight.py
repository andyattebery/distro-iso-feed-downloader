"""Preflight, including the check people forget: the hash algorithms."""

from __future__ import annotations

import pytest

from distro_iso_feed_downloader.config import BUILTIN, Settings
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Transport
from distro_iso_feed_downloader.plan import Job
from distro_iso_feed_downloader.preflight import PreflightError, check, probe

REAL_V_OUTPUT = """aria2 version 1.37.0
Copyright (C) 2006, 2019 Tatsuhiro Tsujikawa

** Configuration **
Enabled Features: Async DNS, BitTorrent, Firefox3 Cookie, GZip, HTTPS, Message Digest, Metalink, XML-RPC, SFTP
Hash Algorithms: sha-1, sha-224, sha-256, sha-384, sha-512, md5, adler32
"""

NO_BT = REAL_V_OUTPUT.replace("BitTorrent, ", "")
NO_MD5 = REAL_V_OUTPUT.replace(", md5", "")


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


def jobs_for(entries, *keys, transport=Transport.HTTP):
    return [
        Job(
            entry=entries[k],
            settings=Settings(**BUILTIN),
            transport=transport,
            output_dir=__import__("pathlib").Path("/srv"),
            archive=True,
        )
        for k in keys
    ]


def fake_aria2(monkeypatch, output: str):
    import subprocess

    class R:
        stdout = output

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr("shutil.which", lambda n: f"/usr/bin/{n}")


def test_probe_parses_the_real_output(monkeypatch):
    fake_aria2(monkeypatch, REAL_V_OUTPUT)
    version, features, algos = probe("aria2c")
    assert version == (1, 37, 0)
    assert "BitTorrent" in features
    assert {"sha-256", "sha-512", "md5"} <= algos


def test_missing_md5_is_caught_before_the_run_not_during(monkeypatch, entries):
    """The feed is not all sha256. Four entries are md5, and an aria2 built without md5
    accepts the job and dies 4 GB in."""
    fake_aria2(monkeypatch, NO_MD5)
    with pytest.raises(PreflightError, match="md5"):
        check("aria2c", jobs_for(entries, "batocera:x86_64"))


def test_missing_md5_does_not_fail_a_run_that_does_not_need_it(monkeypatch, entries):
    fake_aria2(monkeypatch, NO_MD5)
    check("aria2c", jobs_for(entries, "fedora:workstation"))  # sha256; must not raise


def test_missing_bittorrent_only_matters_for_a_torrent_run(monkeypatch, entries):
    fake_aria2(monkeypatch, NO_BT)
    check("aria2c", jobs_for(entries, "fedora:workstation"))  # http-only: fine

    with pytest.raises(PreflightError, match="BitTorrent"):
        check("aria2c", jobs_for(entries, "kali:live", transport=Transport.TORRENT))


def test_old_aria2_is_refused(monkeypatch, entries):
    fake_aria2(monkeypatch, REAL_V_OUTPUT.replace("1.37.0", "1.18.0"))
    with pytest.raises(PreflightError, match="too old"):
        check("aria2c", jobs_for(entries, "fedora:workstation"))


def test_debian_needs_sha512(monkeypatch, entries):
    fake_aria2(monkeypatch, REAL_V_OUTPUT.replace(", sha-512", ""))
    with pytest.raises(PreflightError, match="sha-512"):
        check("aria2c", jobs_for(entries, "debian:netinst"))


def test_missing_gpg_is_a_warning_not_a_failure(monkeypatch, entries, caplog):
    """GPG is best-effort on top of the checksum. Its absence must not stop a run."""
    import subprocess

    class R:
        stdout = REAL_V_OUTPUT

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr("shutil.which", lambda n: None if n in ("gpg", "gpgv") else f"/bin/{n}")
    check("aria2c", jobs_for(entries, "fedora:workstation"))  # must not raise
    assert "signatures cannot be checked" in caplog.text
