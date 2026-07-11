# distro-iso-feed-downloader

A feed-driven downloader that keeps a local directory of current Linux and BSD ISOs.

It reads [distro-iso-feed](https://github.com/andyattebery/distro-iso-feed)'s `latest.json`,
selects the `distro:variant` entries you configure, downloads them, verifies them, places
them atomically, and deletes the versions they replace. **aria2c does the byte-moving.** This
is the selection, verification and placement layer around it.

It is deliberately **not** a download manager, **not** a Ventoy syncer (the output is just a
directory; rsync it yourself), and **not** a mirror-selection layer (the feed's `download_url`
is already a redirector, and a client-side GeoIP guess in 2026 would be strictly worse than
letting it do its job).

## Install

```sh
uv tool install git+https://github.com/andyattebery/distro-iso-feed-downloader
```

aria2c is installed for you via your system package manager if it isn't already there. If you
have no package manager, you'll get the exact command to run instead — aria2 publishes **no
official prebuilt binary for macOS or Linux**, and a tool whose whole job is verifying
downloads has no business fetching an unverified binary from a stranger to do the verifying.

## The three ways to run it

```sh
distro-iso-feed-download                      # 1. maintain the whole configured set
distro-iso-feed-download --archive KEY        # 2. force-refresh one key that's in the set
distro-iso-feed-download KEY                  # 3. stateless one-off, any feed key, into cwd
```

1. **Archive run.** Every key in `select:`, pruning superseded versions, writing state, into
   `output_dir`. This is the maintained set, and it is safely re-runnable — a second run
   costs about 0.2 s and downloads nothing.
2. **Targeted refresh.** One key, full archive semantics. The key must already be in
   `select:`; if it isn't, you want a one-off.
3. **Stateless one-off.** Any valid feed key. **No prune, no state write**, output to the cwd
   or `-o`. Dropping an ad-hoc ISO into the curated set would pollute it, and the next archive
   run would prune it back out — a confusing way to lose a file.

Zero-install, without piping a script into a shell:

```sh
uvx --from git+https://github.com/andyattebery/distro-iso-feed-downloader \
    distro-iso-feed-download debian:netinst
```

## Configuration

```yaml
output_dir: /srv/isos

defaults:
  preferred_download_method: http    # torrent failure modes are unpredictable; opt in
  prune: true

distros:
  ubuntu:
    preferred_download_method: torrent   # etiquette: donated mirrors

select:
  debian:netinst: {}
  fedora:workstation: {}
  arch:iso:
    preferred_download_method: torrent
  kali:live: {}                      # torrent-only; routed by capability
  bazzite:deck: {}                   # rolling; the filename never changes
```

Four layers, each stating only what it changes:
`built-in defaults → defaults: → distros.<distro>: → select["distro:variant"]`.

See [docs/user.md](docs/user.md) for every knob and a troubleshooting table.

## What actually verifies your ISO

Be clear about this, because it is easy to imply more than is true.

* **The checksum is the workhorse.** 102 of the feed's 104 entries publish one, and aria2
  validates it before it reports success. (It is *not* all sha256 — the feed uses sha512 on 10
  entries and md5 on 4.) For torrents, aria2 will not do this at all, so we hash the file
  ourselves afterwards.
* **Piece hashes** make a completed torrent internally consistent by construction.
* **GPG is best-effort on top — not a stronger tier.** Following a link to an "official" key
  gets you the trust of *whoever controls that URL*, which is usually the same origin as the
  ISO and the checksum. So GPG here is an **alternate check against the same root**. It catches
  corruption, a broken mirror, a flipped byte, and a lazy swap that didn't re-sign. It does
  **not** protect you from an attacker who owns the distribution's origin — and neither does
  sha256. Anyone who tells you otherwise is selling something.

The one place we genuinely improve on the feed: for the 14 entries whose signature covers the
image itself, we verify that signature **against the ISO we actually downloaded**. The feed
builder cannot do that, because it never downloads the image.

By default the tool **refuses to place a file that nothing checked**. On today's feed that
affects exactly one entry — `tails:iso`, which publishes no checksum at all, so GPG is its
only integrity check. Set `require_verification: false` if you disagree.

## Guarantees

* **You never lose the only good copy.** Download to a `.part`, verify, `os.replace` onto the
  final name, and only *then* delete the version it replaced. A crash at any point leaves you
  the old file or both files — never neither.
* **A slow download never blocks the rest.** The HTTP and torrent waves run concurrently, and
  each file is verified and placed the moment *it* lands.
* **Re-running is free.** Already-current files are skipped on a stat, not a re-hash.
* **Two runs can't fight.** A second concurrent run against the same directory exits
  immediately.

## Development

```sh
uv sync
uv run pytest -m "not integration"   # fast; no aria2c needed
uv run pytest                        # includes tests against a real aria2c
uv run ruff check .
```

[docs/developer.md](docs/developer.md) explains why this uses aria2's RPC interface rather
than its completion hooks, and documents the measured aria2 behaviour the design depends on.
