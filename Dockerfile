# A one-shot or long-running container that keeps a directory of current ISOs.
#
# The image carries aria2c, gpg and gpgv. That is deliberate: install.py can install aria2c via
# the system package manager, but that path shells out to apt-get and needs root -- and this
# container runs as an unprivileged user. With aria2c already on PATH, that tier never fires.

# --- builder --------------------------------------------------------------------------
# Must be the SAME base as the runtime stage below: the venv is copied across, so the interpreter
# it points at has to be the same build. A glibc builder with a musl runtime produces an image
# that builds cleanly and then cannot start.
FROM python:3.12-alpine AS builder

# Pinned to a minor, not :latest, so the build is reproducible. It must be recent: uv.lock is
# `version = 1, revision = 3`, which older uv releases cannot read.
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

# The version comes from the git tag (hatch-vcs), but .git is not in the build context -- and
# should not be. hatch-vcs honours SETUPTOOLS_SCM_PRETEND_VERSION, so CI passes the tag in and
# the build never needs a git directory. A local `docker build .` with no --build-arg produces
# 0.0.0, which is honest rather than wrong.
ARG VERSION=0.0.0
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

# Dependencies in their own layer: they change far less often than the source does, so editing
# a .py file does not re-resolve and re-download httpx.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project

# --no-editable matters. uv installs the project editable by default, which would leave the venv
# pointing at /app/src -- a path the runtime stage never copies. The image would build cleanly
# and then fail on import.
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# --- runtime --------------------------------------------------------------------------
# Alpine, not Debian slim, and the reason is the disk it actually lands on.
#
# The image lives on the *host's system volume* -- a NAS boot SSD, a VM root disk, an SD card --
# while the ISOs live on a separate bulk pool. Those are different disks with very different
# amounts of room, so "the image is small next to a 3 GB ISO" is not an argument; it compares
# consumption of two unrelated resources. On the constrained disk, 81 MB versus 173 MB is a real
# difference.
#
# The usual reasons to avoid musl do not apply here, checked rather than assumed:
#
#   * There is no compiled Python code in this image at all -- `find /app/.venv -name '*.so'`
#     returns nothing. httpx and ruamel.yaml are pure Python, and ruamel-yaml-clib is not even
#     installed. So glibc buys exactly zero.
#   * musl's resolver does not carry the downloads: aria2 is built with c-ares here (it reports
#     `Async DNS`, identically to the Debian build), so it bypasses libc DNS entirely.
#   * aria2, gpg and gpgv are the same upstream versions Alpine packages against musl, and a real
#     download -- SourceForge redirect chain, sha256, and gpgv over the resulting ISO -- verifies
#     end to end on this image.
FROM python:3.12-alpine

ARG VERSION=0.0.0
LABEL org.opencontainers.image.title="distro-iso-feed-downloader" \
      org.opencontainers.image.description="Feed-driven downloader that keeps a directory of current Linux/BSD ISOs" \
      org.opencontainers.image.source="https://github.com/andyattebery/distro-iso-feed-downloader" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

# aria2 moves the bytes. gpg and gpgv do the signature work, and BOTH are needed -- gpg reads
# keys and fingerprints, gpgv does the actual verification against the ISO, and
# gpgverify.gpg_available() requires both to be present.
#
# `gpgv` is named explicitly even though Alpine's `gnupg` happens to pull it in, because the
# failure mode when it is absent is *silent* and the dependency is not ours to rely on: the image
# builds, the container runs, and every signature check quietly degrades to UNVERIFIED -- while
# tails:iso, which publishes no checksum and so has GPG as its only integrity check, is refused
# outright. (On Debian slim this bites for real: `gnupg` does NOT pull gpgv in under
# --no-install-recommends. That is how the bug was found.) Naming it costs nothing and does not
# depend on a transitive dependency staying put.
RUN apk add --no-cache aria2 gnupg gpgv ca-certificates

# uid/gid 1000 so a bind mount owned by a typical desktop user just works. Anyone else runs
# with `--user "$(id -u):$(id -g)"`, which is safe because nothing here depends on $HOME or on
# having a passwd entry: gpgverify always sets an explicit GNUPGHOME, and the torrent wave
# always sets an explicit --dht-file-path.
RUN addgroup -g 1000 app \
    && adduser -u 1000 -G app -D -s /sbin/nologin app \
    && mkdir -p /isos /downloads /config \
    && chown -R app:app /isos /downloads /config

COPY --from=builder --chown=app:app /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"

USER app

# WORKDIR is /downloads and emphatically NOT /isos.
#
# A one-off (`docker run ... kali:live`) writes to the cwd, takes no lock and writes no state.
# If the cwd were the archive directory, the container's one-off would drop an ad-hoc ISO into
# the curated set -- which the design explicitly forbids, because the next archive run would
# prune it back out again. Worse, reconcile would see its .part as an unknown partial and,
# correctly, never clean it up. Two directories keep the two jobs apart by construction.
WORKDIR /downloads
VOLUME ["/isos", "/downloads", "/config"]

# No HEALTHCHECK: nothing listens, so there is nothing to probe. "The process is alive" is
# reassurance, not information; whether the last run placed what it should is in state.json.
#
# No EXPOSE: the aria2 RPC port is bound to 127.0.0.1 on an ephemeral port and is not a service.
# BitTorrent listens on 6881-6999 for inbound peers -- torrents work fine without publishing it
# (DHT and outbound connections are unaffected), just with a thinner swarm. Publish it if you
# care: -p 6881:6881/tcp -p 6881:6881/udp

ENTRYPOINT ["distro-iso-feed-download"]
CMD ["-c", "/config/downloader.yaml", "--interval", "86400"]
