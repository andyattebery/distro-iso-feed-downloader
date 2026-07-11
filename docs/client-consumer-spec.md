# distro-iso-feed — Client Consumer Specification

A thin **feed-driven downloader** that consumes the `distro-iso-feed` and maintains a local
directory of current ISOs. It reads the feed, filters to the `distro:variant` entries you
configure, and downloads them to an output directory. **aria2c does the byte-moving**; this
program is the selection + orchestration layer around it.

This is deliberately **not** a download manager and **not** a pipeline of glued-together tools.
It's one small program you own (selection, config, completion handling) plus one mature binary
(aria2c) that already handles HTTP(S), FTP, BitTorrent, resume, retry, and checksum verification
natively.

> **Design lineage note for the implementer:** almost every hard sub-problem here (torrents,
> magnets, resume, retry, segmented/multi-source download, checksum verification) is already
> solved *inside aria2c*. When something looks like it needs new machinery in this client, first
> check whether aria2c does it via a flag. It usually does. Keep the client thin.

---

## 1. Scope

**In scope:** read the feed → select configured variants → download (HTTP or torrent) → verify →
place atomically → prune superseded → keep a directory current and idempotently re-runnable.

**Out of scope (and *why*, so these don't get reintroduced):**

- **Ventoy / USB sync.** The output is just a directory. The user rsyncs it to a Ventoy key
  manually when they plug it in. The client never touches the USB.
- **A download engine.** aria2c is the engine. Do not reimplement `Range`/resume/retry/segmenting.
- **Any mirror logic** (metalink, a `mirrors[]` array, jigdo). Mirror resilience is a **solved
  server-side concern** in 2026 — the feed's `download_url` is already a redirector/geo-balanced
  entry point (`cdimage.debian.org`, `geo.mirror.pkgbuild.com`, `download.opensuse.org`,
  `download.fedoraproject.org`). Re-encoding mirror selection client-side would be strictly worse
  (build-time GeoIP is meaningless; the redirector has better data than we do). This is a
  deliberate architectural decision, not a gap.
- **FTP as a tier.** aria2c speaks `ftp://` natively if such a URL ever appears; there's no
  dedicated FTP path. Default `--ftp-pasv=true` is the only relevant knob.
- **Credentials.** All sources are public/anonymous.
- **Architectures beyond `x86_64`** unless a variant is explicitly configured.

---

## 2. Input contract — the feed

Consume `latest.json` (the structured feed; the Atom/RSS variants are for readers, not this client):

```
https://raw.githubusercontent.com/andyattebery/distro-iso-feed/main/feed/latest.json
```

Shape: `{ "schema": 2, "releases": { "<distro>:<variant>": { <entry> }, ... } }`
(~104 entries: ~100 with a direct HTTP URL, ~16 with both HTTP and torrent, ~4 torrent-only.)

Per-entry fields the client uses:

| Field | Use |
|---|---|
| `download_url` | direct HTTP source; **may be null** (torrent-only entries) |
| `torrent_url` | `.torrent` file URL |
| `magnet_uri`, `info_hash` | magnet fallback / torrent identity |
| `checksum`, `checksum_algo` | integrity (`sha256` etc.) — hand to aria2c |
| `signature_url` | detached GPG sig (44 entries); feed also should carry the key **link + fingerprint** |
| `verify` | `checksum` \| `gpg` \| `torrent` — the intended integrity method |
| `version` | change token; drives "is this new?" and prune lineage |
| `filename`, `size`, `content_type` | output name, disk preflight, sanity |
| `torrent_checksum*`, `torrent_size` | verify the `.torrent` file itself (usually null → trust by origin) |

**Pin `schema`.** If `schema` != the version this client was built for, fail loudly rather than
mis-parse. The feed versions its format on purpose.

**Feed unreachable** (GitHub/raw down or rate-limited): no-op on last-known state. Never crash,
never wipe the output dir because the feed didn't load.

---

## 3. Transport & capability model

Transport is chosen from **two independent capability flags**, never a single null-check:

```
has_http    = download_url is not null
has_torrent = torrent_url or magnet_uri or info_hash
```

Both can be true (16 entries). Route by capability. **Never** assume `download_url` is present —
a torrent-only entry with `download_url: null` must flow to the torrent path by capability, not
trip a null guard.

**`preferred_download_method: http | torrent`** — global default **`http`**, overridable
per-distro/variant. Default is HTTP because torrent failure modes (thin swarm, no peers, slow
ramp) are unpredictable and shouldn't be inflicted by default. (The etiquette case for preferring
torrent on donated-mirror distros — Debian/Ubuntu/openSUSE/Arch — is available via override, not
forced.)

**Within torrent, prefer `.torrent` over bare magnet.** A `.torrent` carries trackers + piece
metadata inline and starts immediately; a magnet must first fetch metadata (BEP 9) via a tracker
or DHT. Real example: Arch's `magnet_uri` is **trackerless** (0 `&tr=`), so via magnet it needs
DHT just to find a peer — via its `.torrent` it works at once. Some magnets have only 1 tracker
(Debian, openSUSE), a single point of failure — which is why DHT/PEX stay on for the torrent path.
(Magnet-only entries don't exist in the feed today but may appear; handle them.)

---

## 4. Two aria2c wrappers (not one input file)

aria2c's BitTorrent tuning flags are **process-global**, so HTTP and torrent downloads can't share
one invocation cleanly. Use two wrappers:

- **`fetch_http(entries)`** — writes an aria2c input file, one call, **no BT flags**:
  ```
  aria2c -i http.list -d <output_dir> \
    -j3 --max-connection-per-server=1 \
    --continue=true --auto-file-renaming=false \
    --lowest-speed-limit=50K --max-tries=2 --retry-wait=15 \
    --check-integrity=true --conditional-get=true --ftp-pasv=true \
    --on-download-complete=<hook> --on-download-error=<hook> --on-download-stop=<hook>
  ```
  Input-file entries carry per-file options:
  ```
  https://cdimage.debian.org/.../debian-13.6.0-amd64-netinst.iso
    out=debian-13.6.0-amd64-netinst.iso
    checksum=sha-256=<feed checksum>
  ```
- **`fetch_torrent(entries)`** — one call **with** public-swarm flags, fed `.torrent` paths and/or
  magnets:
  ```
  aria2c --enable-dht=true --enable-peer-exchange=true --bt-enable-lpd=true \
    --seed-time=0 --check-integrity=true -d <output_dir> \
    --on-download-complete=<hook> --on-download-error=<hook> ...
  ```
  `--seed-time=0` is **required** — aria2c otherwise keeps running to seed to ratio 1.0.

**Run the two wrappers concurrently, not sequentially.** Sequential ordering is what creates
head-of-line blocking — a slow torrent at the end (or a slow HTTP phase before it) gates the rest.
Two concurrent aria2c processes let a slow torrent run alongside HTTP. No bandwidth cap by default;
`--max-overall-download-limit` on the torrent process is the escape hatch **only if** HTTP
starvation is observed. Don't pre-build the throttle.

---

## 5. Concurrency — "one slow download never blocks the rest"

- **`-j` ≥ 2 (default 3)** within each wrapper: a slow file occupies one of N slots, not the whole
  batch; finished slots pick up the next queued file.
- **Per-host = 1** (`--max-connection-per-server=1`): deliberate serialization per host for
  politeness to donated mirrors. "Slow" for one host is slow-for-that-host, not for the run.
- **No segmentation** (single connection saturates a home downlink on a 3–14 GB ISO, and
  segmentation is fragile against redirectors). Never segment donated mirrors.
- **Stall-abort** frees a slot from a genuinely hung download so it can't hold a slot forever.
- **Two concurrent processes** (HTTP + torrent), per §4.

Together these are the non-blocking guarantee: every other file keeps moving, lands, verifies, and
prunes the moment *it* finishes (per-file completion, §8), regardless of the slow one.

---

## 6. Long / slow downloads are normal, not exceptional

A legit 14 GB Kali-everything over a slow link takes hours; a torrent may take longer. Same
category. Therefore:

- **No wall-clock total timeout** — it murders good slow downloads.
- **Short connect timeout** — fail fast on a dead endpoint.
- **Low-speed / stall abort** (`--lowest-speed-limit`) — bail only if throughput stays under X for
  Y seconds. This distinguishes "slow but progressing" from "hung."
- **Resume always** — write to `.part`, `--continue=true`, resume via `Range`. A stall costs
  seconds, not a 14 GB restart.

---

## 7. Retry & fallback

### Retry (within a transport)

- `--max-tries=2`, `--retry-wait` with backoff. **Retry class:** connection resets, connect/stall
  timeouts, 5xx, 429 (honor `Retry-After`), resuming from the `.part` offset — never restarting.
- **Do not retry:**
  - **404 / 410** — not a failure. A 404 despite `has_http` means a **stale feed**; log it as a
    feed/consumer mismatch. Do not loop, do not silently fall back around it.
  - **checksum / gpg mismatch** — integrity event. Retry the *same* transport **once**; a
    persistent mismatch is a hard stop, never a loop.
- 2 (not 3) because fallback is itself a form of retry — reaching the alternate transport quickly
  is the point, and a mirror failing twice won't heal on a third identical try.

### Fallback (switching transport)

Only meaningful for `has_http && has_torrent` entries. **Fires only on transport-death:**
- endpoint unreachable (DNS / connection refused / TLS), **or**
- server-exhausted (5xx / resets after in-transport retries), **or**
- stalled-out (below min-speed, after in-transport retries).

**Never** fires on: 404/410 (caught earlier as capability/stale-feed), checksum/gpg mismatch
(integrity → hard stop), or disk/local errors (the other transport hits the same wall).

**Double-spend rule (the bandwidth saver):**
- On **http → torrent** fallback, **preserve the http `.part`** and reuse it as the torrent's
  target with `--check-integrity=true`. aria2c hash-checks the existing bytes and fetches only the
  missing pieces — the partial HTTP download becomes the torrent's head start. This is safe **only
  because `.part` is artifact-keyed** (§9): you know it's the same ISO the torrent describes.
- **torrent → http** fallback **cannot** reuse the partial (BT fetches pieces out of order → not a
  contiguous prefix → HTTP `Range` can't use it). Discard and start HTTP clean. Asymmetric — state
  this so nobody assumes symmetry.
- Reuse stays on one filesystem (already guaranteed: `.part` lives in the output dir, §11).

The client does not implement its own retry loop — it hands `--max-tries` to aria2c, and reacts to
aria2c's **non-zero exit after it has exhausted its own retries** by deciding transport-fallback.

---

## 8. Completion handling (aria2c hooks)

`--on-download-complete` fires **per file** as each completes (not at batch end), passing GID, file
count, and path. Wire **all three**:
- `--on-download-complete` — success path.
- `--on-download-error` — failures (slot-freeing, logging, fallback trigger). Complete-only would
  silently drop failures.
- `--on-download-stop` — stopped/aborted.

Because aria2c runs `--check-integrity` (sha256) **internally, before** `complete` fires, a
complete-hook firing already means **sha256 passed** — do not re-verify sha256 in the hook. The
hook's remaining job is the stuff aria2c can't do:
1. **GPG** check for the ~44 signed entries (§10).
2. **Atomic rename** `.part → final` (§9, §10).
3. **Prune** the superseded version (§10).

**The hook must be reentrant** — several fire concurrently. Per-variant scoping (each hook touches
only its own artifact and its own variant's superseded files, never a broad directory sweep) makes
the prune step non-racing by construction.

---

## 9. `.part` naming, resume, orphan cleanup

**Temp files are keyed to artifact identity, not variant key.** Name by the exact
filename/version (or a hash of URL + expected checksum), e.g. `.debian-13.6.0-amd64-netinst.iso.part`.
Then resume is **correct by construction**: when a variant's version moves (Fedora `44-1.7` →
`44-1.8`; Debian `13.5.0` → `13.6.0`), the old `.part` is simply a *different file* — there is no
wrong file to resume onto. A variant-keyed `.part` would silently append new bytes to a stale
partial and only get caught by sha256 after wasting the download.

**Startup reconciliation ("a messy directory is the normal startup path"):** after a reboot /
Ctrl-C / network drop, expect leftover `.part` + `.aria2` (control) files. Delete `.part`+`.aria2`
**pairs** that don't match a currently-selected, current-version target — but **only** ones
positively identified as superseded/deselected. Never blanket-delete `.part`s (that would wipe a
concurrent one-off's legitimate in-progress resume). Remove the `.aria2` control file alongside its
`.part`, or aria2c gets confused by an orphaned control file.

---

## 10. Pruning & the ordering invariant

**`prune` config:** boolean, **global default + per-distro override** (same shape as
`preferred_download_method`).

**Prune by variant lineage:** one variant key = one current file on disk. Delete on-disk files
matching that variant whose version isn't the current one. Identity comes from the feed's
`guid` = `distro:variant:version`. **Explicitly not** doing major-version retention (no keeping
24.04 and 26.04 side by side) — if that's ever wanted, it lives in how the *feed keys variants*
(two distinct keys), never in prune complexity here. **Rolling images** (version-less filename,
e.g. Bazzite, Tumbleweed `-Current`): "prune" means overwrite-in-place; nothing to delete.

**The ordering invariant (prevents losing the only good copy):** per file, strictly —
1. download → `.part`
2. aria2c verifies sha256 (`--check-integrity`); mismatch → error hook, **old file untouched**
3. GPG check if applicable (§11); failure handled per policy, **old file untouched**
4. **atomic** `rename(.part → final)` — same filesystem
5. **only now** prune other versions of this variant

**Prune is the last step, never before or concurrent with placement.** A crash at any point leaves
either the old file or both files — **never neither.**

Two consequences:
- **Atomic rename requires same filesystem**, so `.part` must live *in the output dir* (or same
  FS). This is now load-bearing, not just convenient.
- **The both-files window costs disk:** between steps 4–5 you hold old + new simultaneously. Disk
  preflight must budget the **largest single variant's old+new overlap** (~28 GB for
  Kali-everything), not just the sum of current versions.

---

## 11. Verification

Verification is **orthogonal to transport.**

- **sha256** — native to aria2c via `checksum=sha-256=<hash>` in the input file. Verified internally
  before `complete` fires. ~102/104 entries have it. This is the workhorse.
- **GPG** (44 entries, `verify: gpg`) — the feed provides a **link** to the official signing key
  (and should carry the key **fingerprint** alongside, so a swapped-key-at-that-URL is detectable).
  **Honest trust model:** following a link to an "official" key gets you the trust of *whoever
  controls that URL* — usually the same origin as the ISO and checksum. So GPG here is **not a
  stronger tier than sha256** — it's an alternate check against the **same root**. It catches
  corruption and casual tampering (broken mirror, flipped byte, lazy swap that didn't re-sign); it
  does **not** stop an attacker who owns the distribution origin (neither does sha256). Treat GPG as
  **best-effort on top of sha256**, not a gate above it.
  - **GPG failure semantics (get this right):**
    - sha256 passed + GPG **key fetch failed** (network/unreachable) → **accept with a warning**
      (best-effort; don't fail a good download over a key-server blip).
    - sha256 passed + GPG signature **actively invalid** → **hard-fail** even though sha256 passed.
      A valid checksum with a bad signature is alarming, not "best effort."
- **Torrents** self-verify via piece hashes (`info_hash`). A completed torrent is already
  integrity-guaranteed. Kali's live entries additionally carry a sha256 to cross-check the
  resulting ISO; AnduinOS (no external checksum) relies on the info-hash.
- **The `.torrent` file itself** is trusted by HTTPS origin (`torrent_checksum` usually null); the
  magnet's `info_hash` can cross-check it if you want belt-and-suspenders.
- **Size is never a completion signal** (`Content-Length` can lie or truncate). Only the checksum
  confirms completeness.

---

## 12. State & idempotency

- **Fast-path skip:** before downloading, if the target exists and matches the feed checksum, skip
  it ("already current"). This makes the whole run safely re-runnable.
- **`state/state.json`:** one current record per variant (version + hash + seen-timestamp).
  "Is this new?" = feed `version`/token vs state.
- **Fail safe:** a resolver/download that fails leaves state **and** disk untouched. Never record a
  version you didn't successfully place.
- **Torn-state tolerance:** startup must reconcile disk against state (§9) rather than trusting a
  possibly half-written state file.

---

## 13. Locking

- **`flock` on `<output_dir>/.lock`, non-blocking.** Archive runs **fail-fast and log** if the lock
  is held ("already running, pid N, exiting") — a stacked second run has nothing to add and would
  race on `.part`s, prune each other's in-flight files, and double-write state.
- **Kernel-released** on process death — no stale-pid logic needed. Write the pid *inside* the file
  for human debugging, but rely on `flock` for the actual exclusion.
- **Scope is the (output dir + state) pair**, not the program globally: a stateless one-off writing
  to a *different* (neutral) dir may run concurrently with an archive run.

---

## 14. CLI & modes — two orthogonal axes, not three modes

Model this as two independent axes so it stays a flag + a filter, never three bespoke code paths:

- **Selection:** all configured keys, or one key (a filter).
- **Archive-semantics:** on = prune + state-write + configured output dir; off = none of those.

| Invocation | Selection | Archive-semantics | Notes |
|---|---|---|---|
| `consumer` | all keys | **on** | the maintained set |
| `consumer --archive <key>` | one key | **on** | force-refresh one entry *in the set*; **key must be in config** (error if not) |
| `consumer <key>` | one key | **off** | stateless one-off; **any valid feed key**; no prune, no state write |

The fourth cell (all keys, archive-off) has no spelling — it's meaningless.

The **stateless one-off** is deliberately non-destructive: it inherits resolved *download* settings
(preferred method, caps, verify) but **prune off, no state write, and output to cwd or `-o`** — not
the archive dir (dropping an ad-hoc ISO into the curated set would pollute it and get it pruned
later). Selection is a filter; archive-semantics is a flag; they compose. No mode-specific
duplication of prune/state/output logic.

---

## 15. Config file

**YAML, kept shallow.** Overrides live **inline on the variant/distro node**, not in a separate
flat map — locality wins in a long file; everything about `debian:netinst` reads in one place.
Keep depth down with **precedence-based inheritance**, each level specifying only what it changes:

```
built-in defaults  →  global block  →  per-distro  →  per-variant
```

So a variant node is usually 0–2 override lines and inherits the rest.

Config surface:
- **`select:`** — the list of `distro:variant` keys to maintain (also accepted as an inline CLI arg
  for the one-off mode).
- **`output_dir:`**
- **global mechanics block:** `preferred_download_method` (default `http`), `prune` (bool),
  `max_concurrent_files` (`-j`, default 3), `per_host` (default 1), `segments` (default 1),
  `min_speed` / `stall_seconds`, `max_retries` (default 2), `torrent` (on/off), `ftp_pasv` (on).
- **per-distro / per-variant overrides:** any of the above knobs, inline.

Sketch:
```yaml
output_dir: /srv/isos
defaults:
  preferred_download_method: http
  prune: true
  max_concurrent_files: 3
  per_host: 1
  max_retries: 2
select:
  debian:netinst: {}
  fedora:workstation: {}
  ubuntu:desktop-lts: {}
  arch:iso:
    preferred_download_method: torrent   # per-variant override (etiquette)
  kali:live: {}                            # torrent-only; routed by capability
  bazzite:deck: {}
```

---

## 16. Preflight

- **aria2c present + capable:** check at startup for the binary, a version new enough for the flags
  used, and BitTorrent + GPG support. Fail loudly with a clear message — not a confusing mid-run
  error.
- **Disk space:** budget from the feed's `size` (HEAD `Content-Length` where absent), accounting for
  the old+new overlap on the biggest variant (§10) and for concurrency. Disk-full can strike during
  the rename/place step, not just the download.

---

## 17. Failure-mode catalog (must-handle, consolidated)

1. **Overlapping runs** → `flock` on output dir, fail-fast (§13).
2. **Resume onto wrong file** → artifact-keyed `.part` + orphan cleanup (§9).
3. **Losing the only good copy** → prune-last ordering invariant, `.part` on output FS (§10).
4. **Feed/mirror skew** → the feed may advertise a version/checksum the mirror hasn't published yet
   (or has rotated past). A 404-despite-`has_http` is stale-feed (log). A checksum mismatch **on a
   version the feed just changed** is probably skew → retry later, don't alarm; a mismatch on a
   **stable** version is alarming → hard-fail. Distinguish the two.
5. **GPG invalid vs unreachable** → §11 (accept-with-warning vs hard-fail).
6. **Content-Length lies / truncation** → size is never a completion signal; only checksum is.
7. **Feed unreachable** → no-op on last-known state; never crash or wipe.
8. **Torn state after interrupt** → reconcile disk vs state at startup (§9, §12).
9. **Torrent-only entries** (`download_url: null`) → routed by capability, never null-guarded; go
   to the torrent wrapper; verify via piece hashes (+ sha256 cross-check where the feed carries it).

---

## 18. Non-goals & the reasoning (so they aren't reopened)

- **No mirror layer** (metalink, `mirrors[]`, jigdo). Metalink (2005) solved *client-side* mirror
  selection for dumb clients; in 2026 that intelligence lives **server-side** (GeoDNS, CDNs,
  MirrorCache, MirrorManager), reached through the single redirector URL the feed already provides.
  Encoding mirrors client-side would freeze a build-server-location snapshot that churns and
  mis-ranks — strictly worse than letting the redirector do it. Jigdo is excluded on a sharper test:
  it's a *reconstruction recipe*, not a fetch — it doesn't resolve to a downloadable artifact, so it
  fails the criterion **"a transport earns support only if it resolves to a downloadable,
  checksum-verifiable file."** Direct HTTP and torrent pass; metalink is redundant; jigdo/zsync fail.
- **No parallel multi-source per file** — etiquette (donated mirrors), and we don't encode mirrors
  anyway. `--max-connection-per-server=1`.
- **No Ventoy sync, no engine reimplementation, no credentials, no non-x86_64** (§1).

---

## 19. Genuinely open (decide during build)

- **Exact tuning numbers:** `-j` (3), `max_retries` (2), `min_speed`/`stall_seconds` — starting
  points above; confirm against real runs.
- **GPG keyring sourcing detail:** the feed carries key *link + fingerprint*; confirm the client
  fetches-and-caches vs verifies-fingerprint-only, consistent with the best-effort model (§11).
- **`state.json` schema** and where the neutral one-off output defaults (cwd vs a temp dir).
- Nothing in the transport model is open — HTTP-via-redirector + torrent, checksum on everything,
  no mirror logic, is final.
```
