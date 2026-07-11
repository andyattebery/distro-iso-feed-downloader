"""The aria2 contract, pinned to exact bytes. No aria2c needed.

This is the highest-value test file in the project. Every flag asserted here was measured
against aria2 1.37.0, and every one of them has a specific distro that breaks without it.
If someone "tidies up" the argv, this is what tells them which ISO they just broke.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from distro_iso_feed_downloader.aria2 import gid, http_input, http_wave, torrent_input, torrent_wave
from distro_iso_feed_downloader.config import BUILTIN, Settings
from distro_iso_feed_downloader.feed import parse
from distro_iso_feed_downloader.models import Transport
from distro_iso_feed_downloader.plan import Job


@pytest.fixture(scope="module")
def entries(feed_raw):
    return parse(feed_raw)


def job(entries, key, transport=Transport.HTTP, out=Path("/srv/isos"), **over) -> Job:
    return Job(
        entry=entries[key],
        settings=Settings(**{**BUILTIN, **over}),
        transport=transport,
        output_dir=out,
        archive=True,
    )


# -- the input file ------------------------------------------------------------------


def test_http_input_for_debian_uses_sha512_not_sha256(entries):
    """Debian publishes sha512. A hardcoded `checksum=sha-256=` corrupts all ten entries."""
    e = entries["debian:netinst"]
    text = http_input([job(entries, "debian:netinst")])
    assert text == (
        f"{e.download_url}\n"
        f"  gid={gid(job(entries, 'debian:netinst'))}\n"
        f"  out={e.part_name()}\n"
        f"  checksum=sha-512={e.checksum}\n"
        f"  check-integrity=true\n"
    )


def test_http_input_for_batocera_uses_md5(entries):
    """Four entries are md5. aria2 spells it `md5`, and an aria2 without it fails mid-run."""
    text = http_input([job(entries, "batocera:x86_64")])
    assert f"  checksum=md5={entries['batocera:x86_64'].checksum}\n" in text


def test_http_input_for_tails_has_no_checksum_line_at_all(entries):
    """tails:iso has `checksum: null`. `checksum=sha-256=` with an empty digest is a PARSE
    ERROR, not a no-op -- the line must be absent, not blank."""
    e = entries["tails:iso"]
    assert e.checksum is None
    text = http_input([job(entries, "tails:iso")])
    assert "checksum" not in text
    assert text == (
        f"{e.download_url}\n"
        f"  gid={gid(job(entries, 'tails:iso'))}\n"
        f"  out={e.part_name()}\n"
    )


def test_torrent_input_renames_the_payload_by_index(entries):
    """`out=` is ignored for BitTorrent, so the payload is renamed with `index-out`."""
    e = entries["kali:live"]
    j = job(entries, "kali:live", Transport.TORRENT)
    text = torrent_input(
        [j], torrents={"kali:live": Path("/state/torrents/kali.torrent")}, indices={"kali:live": 1}
    )
    assert text == (
        f"/state/torrents/kali.torrent\n"
        f"  gid={gid(j)}\n"
        f"  index-out=1={e.part_name()}\n"
        f"  check-integrity=true\n"
    )


def test_part_name_carries_a_version_token_for_rolling_images(entries):
    """openSUSE's filename never changes; the .part name must, or a new snapshot resumes
    onto the old one's bytes."""
    text = http_input([job(entries, "opensuse:tumbleweed-dvd")])
    assert "  out=.openSUSE-Tumbleweed-DVD-x86_64-Current.iso." in text
    assert text.count(".part") == 1


# -- the gid -------------------------------------------------------------------------


def test_gid_is_exactly_16_hex_chars(entries):
    """aria2 rejects 15, 17, and non-hex."""
    g = gid(job(entries, "debian:netinst"))
    assert len(g) == 16
    assert all(c in "0123456789abcdef" for c in g)


def test_gid_differs_by_transport_but_the_part_name_does_not(entries):
    """The two identifiers that look alike and have opposite requirements.

    gid MUST differ: the HTTP job and its torrent fallback are separate downloads in
    separate processes, and a shared gid would collide in the GID->Job map.

    The .part name MUST NOT differ: the whole http->torrent handoff is that the torrent
    picks up the bytes HTTP already fetched. A transport-keyed name silently restarts the
    download from zero -- no error, just a wasted 14 GB.
    """
    http = job(entries, "debian:netinst", Transport.HTTP)
    torrent = job(entries, "debian:netinst", Transport.TORRENT)
    assert gid(http) != gid(torrent)
    assert http.part_path == torrent.part_path


# -- the argv ------------------------------------------------------------------------


@pytest.fixture
def http_argv(entries, tmp_path):
    return http_wave(
        [job(entries, "debian:netinst")], run_dir=tmp_path, output_dir=Path("/srv/isos")
    ).argv


def test_user_agent_is_always_set(http_argv):
    """21 of 104 entries are on SourceForge, which 403s aria2's default UA."""
    ua = next(a for a in http_argv if a.startswith("--user-agent="))
    assert "distro-iso-feed-downloader/" in ua


def test_user_agent_is_never_a_browser(http_argv):
    """A browser UA makes SourceForge serve a 141 KB HTML page -- as the ISO."""
    ua = next(a for a in http_argv if a.startswith("--user-agent="))
    assert not any(b in ua.lower() for b in ("mozilla", "chrome", "safari"))


def test_404_is_not_retried(http_argv):
    """Without this, a 404 counts against --max-tries and gets retried. A 404 on an entry
    the feed says has an HTTP source means the feed is stale; retrying hides that."""
    assert "--max-file-not-found=1" in http_argv


def test_segmentation_is_off_which_needs_split_not_just_per_server(http_argv):
    """--split defaults to 5. --max-connection-per-server=1 alone does NOT stop segmenting."""
    assert "--split=1" in http_argv
    assert "--max-connection-per-server=1" in http_argv


def test_http_wave_never_follows_a_torrent(http_argv):
    """A mirror serving an error page must not be able to become a BitTorrent download."""
    assert "--follow-torrent=false" in http_argv


def test_the_accept_header_stops_opensuse_serving_a_metalink(http_argv):
    """Measured against the real openSUSE mirror.

    aria2 advertises metalink in its Accept header, and MirrorCache content-negotiates on it:
    with aria2's default Accept, the URL that serves a 262 MB ISO to curl returns a 2,261-byte
    metalink XML instead -- which aria2 then writes straight into our `.part`, because we gave
    it an explicit `out=`.

    All four openSUSE entries break without this, and `--follow-metalink=false` does NOT help
    (aria2 just saves the metalink instead of following it). The only fix is to stop claiming
    we understand metalink.
    """
    assert "--header=Accept: */*" in http_argv


def test_no_wall_clock_timeout(http_argv):
    """A legitimate 14 GB download over a slow link takes hours. Only stalls are aborted."""
    assert not any(a.startswith("--max-download-time") for a in http_argv)
    assert any(a.startswith("--lowest-speed-limit=") for a in http_argv)


def test_rpc_secret_is_not_on_argv(entries, tmp_path):
    """argv is world-readable in `ps`. The secret lives in a 0600 conf file."""
    wave = http_wave(
        [job(entries, "debian:netinst")], run_dir=tmp_path, output_dir=Path("/srv/isos")
    )
    assert not any(wave.secret in a for a in wave.argv)
    assert f"--conf-path={wave.conf_file}" in wave.argv
    assert wave.conf_file.read_text() == f"rpc-secret={wave.secret}\n"
    assert (wave.conf_file.stat().st_mode & 0o777) == 0o600


@pytest.fixture
def torrent_argv(entries, tmp_path):
    j = job(entries, "kali:live", Transport.TORRENT)
    return torrent_wave(
        [j],
        run_dir=tmp_path,
        output_dir=Path("/srv/isos"),
        state_dir=tmp_path,
        torrents={"kali:live": tmp_path / "k.torrent"},
        indices={"kali:live": 1},
    ).argv


def test_torrent_wave_enables_dht(torrent_argv):
    """Arch's .torrent has ZERO trackers -- DHT is the only way to find a peer for it."""
    assert "--enable-dht=true" in torrent_argv


def test_torrent_wave_uses_bt_stop_timeout_for_the_stall_abort(torrent_argv):
    """--lowest-speed-limit has NO effect on BitTorrent. Without bt-stop-timeout a peerless
    torrent hangs forever."""
    assert "--bt-stop-timeout=1800" in torrent_argv
    assert not any(a.startswith("--lowest-speed-limit") for a in torrent_argv)


def test_torrent_wave_does_not_seed(torrent_argv):
    """aria2 otherwise keeps running to seed to ratio 1.0, and the wave never finishes."""
    assert "--seed-time=0" in torrent_argv


def test_torrent_wave_sets_the_user_agent_too(torrent_argv):
    """BEP-19 web seeds are plain HTTP and hit the same SourceForge rules."""
    assert any(a.startswith("--user-agent=") for a in torrent_argv)


def test_torrent_wave_keeps_dht_state_out_of_home(torrent_argv):
    assert any(a.startswith("--dht-file-path=") for a in torrent_argv)
