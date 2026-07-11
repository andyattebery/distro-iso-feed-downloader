"""The three legal cells of the CLI, and the ones that aren't.

Selection is a filter; archive-semantics is a flag. The test that matters is that they
compose into one code path rather than three modes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from distro_iso_feed_downloader.run_download import EXIT_OK, EXIT_USAGE, main

FEED = str(Path(__file__).parent / "fixtures" / "latest.json")

CONFIG = """
output_dir: {out}
select:
  debian:netinst: {{}}
  fedora:workstation: {{}}
"""


@pytest.fixture
def cfg_file(tmp_path):
    p = tmp_path / "downloader.yaml"
    p.write_text(CONFIG.format(out=tmp_path / "isos"))
    return p


def run(*argv) -> int:
    return main(["--feed", FEED, *argv])


def test_archive_all_selects_every_configured_key(cfg_file, capsys):
    assert run("-c", str(cfg_file), "--dry-run") == EXIT_OK
    out = capsys.readouterr()
    assert "debian:netinst" in out.out
    assert "fedora:workstation" in out.out
    assert "2 to download" in out.err


def test_archive_one_key_selects_only_that_key(cfg_file, capsys):
    assert run("-c", str(cfg_file), "--archive", "debian:netinst", "--dry-run") == EXIT_OK
    out = capsys.readouterr()
    assert "debian:netinst" in out.out
    assert "fedora:workstation" not in out.out


def test_archive_on_an_unconfigured_key_is_refused(cfg_file, caplog):
    """--archive acts on the maintained set. A key outside it is a one-off, and says so."""
    assert run("-c", str(cfg_file), "--archive", "arch:iso", "--dry-run") == EXIT_USAGE
    assert "not in `select:`" in caplog.text


def test_one_off_accepts_any_feed_key(cfg_file, capsys):
    assert run("-c", str(cfg_file), "arch:iso", "--dry-run") == EXIT_OK
    assert "arch:iso" in capsys.readouterr().out


def test_one_off_works_with_no_config_at_all(capsys):
    """`uvx ... distro-iso-feed-download debian:netinst` must work on a bare machine."""
    assert main(["--feed", FEED, "-c", "/nonexistent/nope.yaml", "arch:iso", "--dry-run"]) == EXIT_OK
    assert "arch:iso" in capsys.readouterr().out


def test_one_off_on_a_key_not_in_the_feed_is_refused(cfg_file, caplog):
    assert run("-c", str(cfg_file), "nope:nope", "--dry-run") == EXIT_USAGE
    assert "not a key in the feed" in caplog.text


def test_key_and_archive_together_is_a_usage_error(cfg_file, caplog):
    assert run("-c", str(cfg_file), "arch:iso", "--archive", "debian:netinst") == EXIT_USAGE
    assert "not both" in caplog.text


def test_output_flag_is_rejected_for_archive_runs(cfg_file, caplog):
    """The archive dir comes from config. -o would let a run scatter the curated set."""
    assert run("-c", str(cfg_file), "-o", "/tmp/x", "--dry-run") == EXIT_USAGE
    assert "applies only to the one-off" in caplog.text


def test_a_bad_schema_feed_is_refused(tmp_path, cfg_file, caplog):
    import json

    doc = json.loads(Path(FEED).read_text())
    doc["schema"] = 99
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(doc))
    assert main(["--feed", str(bad), "-c", str(cfg_file), "--dry-run"]) == EXIT_USAGE
    assert "schema is 99" in caplog.text
