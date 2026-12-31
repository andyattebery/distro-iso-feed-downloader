# User guide

There are two independent things to decide, and they compose: **how you invoke it**, and **what you
ask it to do**.

## Ways to invoke it

| | Command | Notes |
|---|---|---|
| **Installed** | `distro-iso-feed-download …` | `uv tool install git+https://github.com/andyattebery/distro-iso-feed-downloader` |
| **Nothing installed** | `uvx --from git+https://github.com/andyattebery/distro-iso-feed-downloader distro-iso-feed-download …` | Runs straight from the repo. Append `@1.0.0` to the URL to pin a version. |
| **Container** | `docker run --rm … ghcr.io/andyattebery/distro-iso-feed-downloader …` | See the README. |

The first two run **on your host, so they need `aria2c` there** — it is installed via your package
manager on first run, or you get the exact command to run. The container ships it already.

Everything below applies identically to all three.

## The three modes

| Command | Selection | Prunes? | Writes state? | Output |
|---|---|---|---|---|
| `distro-iso-feed-download` | every key in `select:` | yes | yes | `output_dir` |
| `distro-iso-feed-download --archive KEY` | one key, **must be in `select:`** | yes | yes | `output_dir` |
| `distro-iso-feed-download KEY` | one key, **any feed key** | **no** | **no** | cwd, or `-o DIR` |

Selection is a filter and archive-semantics is a flag; they compose. There is no fourth mode.

Flags:

| Flag | What |
|---|---|
| `-c`, `--config FILE` | The config file. **Defaults to `config/downloader.yaml`, relative to the cwd.** The two archive modes need one; a one-off does not. |
| `-o`, `--output DIR` | Where a one-off lands. Defaults to the cwd. Rejected for archive runs — those use `output_dir` from the config. |
| `--feed URL_OR_PATH` | Override the feed source. A local path works, which is handy for testing. |
| `--dry-run` | Resolve and print the plan; download nothing. |
| `--verify-now` | Re-hash what is on disk instead of trusting size + mtime. |
| `--no-prune` | An archive run that does not delete the versions it replaces. |
| `--no-install-aria2` | Fail rather than installing aria2c. |
| `-v`, `--verbose` | |

`--interval SECONDS` makes an archive run **loop** instead of exiting, for a long-running
container. Without it the program runs once and exits, which is what you want under cron, a
systemd timer, or a k8s CronJob. It is refused with a one-off `KEY` — repeating a deliberate
one-shot download on a timer is meaningless.

In loop mode: a **failed run does not exit** (a dead mirror will probably be fine tomorrow, and
exiting would turn `restart: unless-stopped` into a hot loop against it), but a **usage or
preflight error does** (those will not fix themselves). `SIGTERM`/`Ctrl-C` shuts aria2c down and
exits within a second — the partial file is kept, so the next run resumes rather than restarting.

Exit codes: `0` all placed or already current · `1` something failed · `2` usage or config
error · `3` another run holds the lock · `4` preflight failed.

## Configuration reference

Every knob, and the aria2 flag it becomes.

| Knob | Default | Effect |
|---|---|---|
| `output_dir` | *(required)* | Where ISOs land. The `.part` files live here too — that is what makes the final rename atomic. |
| `state_dir` | `<output_dir>/.state` | `state.json`, the parts sidecar, the torrent cache, the lock. |
| `feed_url` | the public feed | Override the feed source. |
| `hook` | *(none)* | A command to run after a run that placed something. See [below](#running-something-after-a-download). |
| `user_agent` | a product token | **Load-bearing.** → `--user-agent` and every httpx request. See below. |
| `preferred_download_method` | `http` | `http` or `torrent`. Only consulted when the entry supports both. |
| `prune` | `true` | Delete the version this one replaces — after placement, never before. |
| `torrent` | `true` | Allow the torrent transport at all. |
| `gpg` | `true` | Check detached signatures. |
| `require_verification` | `true` | Refuse to place a file that nothing checked. |
| `max_concurrent_files` | `3` | → `-j`. A slow file occupies one slot, not the batch. |
| `per_host` | `1` | → `--max-connection-per-server`. Politeness to donated mirrors. |
| `segments` | `1` | → `--split`. **aria2 defaults to 5** — this is what actually turns segmentation off. |
| `min_speed` | `1K` | → `--lowest-speed-limit`. A **hang detector, not a performance floor.** Set it like a floor and it kills healthy downloads: 50K murdered openSUSE, 10K murdered antiX one run in three. **HTTP only**; it does nothing for BitTorrent. |
| `stall_seconds` | `1800` | → `--bt-stop-timeout`. The **torrent** stall-abort. |
| `max_retries` | `2` | → `--max-tries`. |
| `retry_wait` | `15` | → `--retry-wait`. |
| `connect_timeout` | `15` | → `--connect-timeout`. There is deliberately **no** wall-clock total: a legitimate 14 GB download over a slow link takes hours. |

Precedence, each layer stating only what it changes:

```
built-in defaults  →  defaults:  →  distros.<distro>:  →  select["distro:variant"]
```

A typo in a knob name is an error, not a shrug — the failure mode of a lenient config loader
is an archive quietly missing an ISO that nobody notices for six months.

## Running something after a download

`hook` is a command, as a list of strings. It runs after an archive run that placed at least one
ISO — once per run, not once per file:

```yaml
hook: ["systemctl", "start", "--no-block", "my-copy.service"]
```

* **No shell runs it**, so `~`, `*` and `|` mean nothing. If you need them, name the shell:
  `["sh", "-c", "…"]`.
* `DISTRO_ISO_PLACED` holds the names of what was placed, separated by spaces: `arch:iso debian:netinst`.
* `state.json` is already written, and the lock is released.
* It does not run after a one-off, a `--dry-run`, a run that placed nothing, or a run that was stopped.
* If it cannot be started, or exits non-zero, that is logged and the run exits with `1`. **It is not
  repeated**: the ISO is in place, so the next run finds nothing to do, and only the next ISO that is
  placed runs the hook again. So let it start something that catches up by itself, not something that
  has to hear about every ISO.
* The run waits for it. A stop ends it too: `SIGTERM`, and `SIGKILL` 10 seconds later.

**In a container** the hook runs inside the container, where it cannot start anything on the host.
Let it leave a file in a mounted folder (`-v ./hook:/hook`), and have the host watch for that file,
for example with a systemd path unit:

```yaml
hook: ["touch", "/hook/request"]
```

[distro-iso-feed-copy](https://github.com/andyattebery/distro-iso-feed-copy), which keeps the ISOs on
a USB drive current, has the units for both ways in its README.

## Troubleshooting

### `FORBIDDEN` / 403 on garuda, mx, antix, cachyos, bluestar or q4os

Those 21 entries are hosted on SourceForge, which **rejects aria2's default User-Agent with a
403**. If you overrode `user_agent`, put it back.

**Do not set a browser User-Agent.** SourceForge responds to `Mozilla/*` with a 141 KB HTML
page, which would land on disk named `.iso`. The checksum eventually catches it — as a
confusing integrity failure. Use a neutral product token. The config loader warns you if you
set something browser-shaped.

### `Permission denied` writing to `/isos` (Docker)

The image runs as **uid 1000**. If your host directory is owned by someone else, either
`chown 1000:1000 /srv/isos`, or run with `--user "$(id -u):$(id -g)"`.

### A one-off in Docker didn't land where I expected

It lands in `/downloads`, not `/isos`. That is deliberate: a one-off takes no lock and writes no
state, so letting it write into the archive directory would drop an ad-hoc ISO into the curated
set — and the next archive run would prune it straight back out. Mount `/downloads` to pick it up:
`-v ./downloads:/downloads`.

### `transport_death (code 5)` on a big ISO that was clearly downloading fine

`min_speed` aborted it — aria2 gives up and, having no other URI to try, reports the unhelpful
*"No URI available"*.

**If you are on the default (`1K`), this is not a tuning problem.** At that threshold aria2 only
gives up on a transfer making essentially no progress, so the connection is genuinely dead or the
mirror has stopped answering. Re-run; the redirectors hand out a different mirror each time.

**If you raised `min_speed`, put it back.** It is a hang detector, not a quality-of-service knob, and
setting it like a performance floor kills healthy downloads — `50K` did that to openSUSE, and `10K`
did it to antiX about one run in three, because a connection that is still ramping up sits below that
for its first few seconds.

### Everything fails with `INTEGRITY` right after an upstream release

Probably feed/mirror skew: the feed picked up a new version before the mirror published it (or
after it rotated past). Wait and re-run. A checksum mismatch on a version that has been *stable*
for a while is the alarming one.

### `already running (pid N); exiting`

Another run holds the lock on this output directory. A second concurrent run has nothing to add
and would race on the same `.part` files. The lock is released by the kernel when the process
dies, so there is never a stale lock to clean up.

### A `.part` file is still there after a failure

Deliberate. On an integrity failure the partial is kept for forensics. On the next run it is
either resumed (if it is still the current version) or removed (if it is superseded).

A `.part` the tool does not recognise is **never** deleted — it might be a concurrent one-off's
legitimate in-progress resume. The consequence is that an abandoned one-off partial inside the
archive directory is never auto-cleaned. Delete it yourself; that is a better failure than a
heuristic sweep that eats somebody's 9 GB download.

### `tails:iso` refuses to place

Tails publishes **no checksum**, so its GPG signature is the only thing that can check it. If the
key server is unreachable, nothing verified the file, and `require_verification` (on by default)
refuses to place it. Re-run later, or set `require_verification: false` if you accept that.

### A rolling image (Tumbleweed, Bazzite, NixOS, KDE neon) seems not to update

Those images keep the **same filename** across every release, so the file's name will never
change — check `state.json` for the `version`, which does.

## What lives in `state_dir`

| Path | Purpose |
|---|---|
| `state.json` | One record per variant: what is on disk, what verified it, when. |
| `parts.json` | Which artifact each `.part` belongs to. This is what makes deletion *positive* rather than a guess. |
| `torrents/` | Cached `.torrent` files. |
| `dht.dat` | aria2's DHT routing table (kept out of `$HOME`). |
| `.lock` | The flock. The pid inside is for humans; the kernel does the actual exclusion. |
