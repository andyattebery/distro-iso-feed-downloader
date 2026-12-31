"""Config precedence, and the validation that refuses to guess.

The load-time strictness is the point. A config loader that shrugs at an unknown key turns
a typo into an archive that is quietly missing an ISO.
"""

from __future__ import annotations

import logging

import pytest
from ruamel.yaml import YAML

from distro_iso_feed_downloader.config import BUILTIN, ConfigError, defaults_only, parse
from distro_iso_feed_downloader.models import Transport


def cfg(text: str):
    return parse(YAML(typ="rt").load(text))


BASE = """
output_dir: /srv/isos
select:
  debian:netinst: {}
"""


def test_defaults_apply_when_nothing_is_set():
    c = cfg(BASE)
    s = c.select["debian:netinst"]
    assert s.preferred_download_method == Transport.HTTP
    assert s.prune is True
    assert s.require_verification is True
    assert s.max_concurrent_files == 3
    assert s.segments == 1  # aria2 defaults to 5; we must not segment a donated mirror


def test_four_layer_precedence():
    c = cfg("""
output_dir: /srv/isos
defaults:
  max_concurrent_files: 5
  prune: false
distros:
  debian:
    max_concurrent_files: 7
select:
  debian:netinst:
    max_concurrent_files: 9
  debian:live-kde: {}
  fedora:workstation: {}
""")
    # variant beats distro beats defaults beats built-in
    assert c.select["debian:netinst"].max_concurrent_files == 9
    assert c.select["debian:live-kde"].max_concurrent_files == 7
    assert c.select["fedora:workstation"].max_concurrent_files == 5
    # a layer only overrides what it names
    assert c.select["debian:netinst"].prune is False
    assert c.select["debian:netinst"].per_host == BUILTIN["per_host"]


def test_state_dir_defaults_inside_the_output_dir():
    c = cfg(BASE)
    assert c.state_dir == c.output_dir / ".state"


def test_unknown_option_is_an_error_not_a_shrug():
    with pytest.raises(ConfigError, match="unknown option"):
        cfg("output_dir: /x\ndefaults:\n  max_concurent_files: 3\nselect:\n  a:b: {}\n")


def test_unknown_top_level_key_is_an_error():
    with pytest.raises(ConfigError, match="unknown top-level"):
        cfg("output_dir: /x\nselect:\n  a:b: {}\noutputdir: /y\n")


def test_missing_output_dir_is_an_error():
    with pytest.raises(ConfigError, match="`output_dir` is required"):
        cfg("select:\n  a:b: {}\n")


def test_empty_select_is_an_error():
    with pytest.raises(ConfigError, match="`select` is empty"):
        cfg("output_dir: /x\nselect: {}\n")


def test_malformed_key_is_an_error():
    with pytest.raises(ConfigError, match="not a `distro:variant` key"):
        cfg("output_dir: /x\nselect:\n  debian-netinst: {}\n")


def test_bad_download_method_is_an_error():
    with pytest.raises(ConfigError, match="must be `http` or `torrent`"):
        cfg("output_dir: /x\nselect:\n  a:b:\n    preferred_download_method: ftp\n")


def test_bool_is_not_an_integer():
    """`bool` subclasses `int`, so a naive isinstance check waves `max_concurrent_files: true`."""
    with pytest.raises(ConfigError, match="must be an integer"):
        cfg("output_dir: /x\nselect:\n  a:b:\n    max_concurrent_files: true\n")


def test_int_is_not_a_bool():
    with pytest.raises(ConfigError, match="must be true or false"):
        cfg("output_dir: /x\nselect:\n  a:b:\n    prune: 1\n")


def test_there_is_no_hook_by_default():
    assert cfg(BASE).hook == ()


def test_a_hook_is_a_list_of_strings():
    c = cfg(BASE + 'hook: ["touch", "/hook/request"]\n')
    assert c.hook == ("touch", "/hook/request")


@pytest.mark.parametrize("value", ["touch /hook/request", "[]", "", "[sleep, 60]"])
def test_any_other_hook_is_an_error(value):
    """There is no shell to split a string, and an empty hook is one somebody forgot to fill in."""
    with pytest.raises(ConfigError, match="`hook` must be a non-empty list of strings"):
        cfg(BASE + f"hook: {value}\n")


def test_browser_user_agent_is_warned_about(caplog):
    """SourceForge serves an HTML page instead of the ISO to browser agents.

    Not an error -- it is the user's machine -- but a silent accept would hand them a 141 KB
    `.iso` and no clue why.
    """
    with caplog.at_level(logging.WARNING):
        cfg("output_dir: /x\ndefaults:\n  user_agent: Mozilla/5.0\nselect:\n  a:b: {}\n")
    assert "SourceForge" in caplog.text


def test_neutral_user_agent_is_not_warned_about(caplog):
    with caplog.at_level(logging.WARNING):
        cfg(BASE)
    assert "SourceForge" not in caplog.text


def test_defaults_only_needs_no_config():
    """The one-off must work with no config file at all -- that is what `uvx ... KEY` is."""
    s = defaults_only()
    assert s.user_agent == BUILTIN["user_agent"]
    assert s.prune is True
