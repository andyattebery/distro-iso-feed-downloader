# Developer guide

The expensive knowledge — the things that are invisible in the code, cost real time to
discover, and will be "simplified" back into bugs by someone who doesn't know them.

Everything here was **measured against aria2 1.37.0**, not read in the manual. The scripts
that measured it are in [`experiments/`](experiments/) and can be re-run.

## Why RPC, and not `--on-download-complete`

The obvious design uses aria2's completion hooks. It cannot work.

aria2 hands a hook exactly three arguments — **GID, file count, path** — and nothing about the
error. Its exit status is documented as "based on the last error encountered", so it cannot
attribute a failure to a particular download either.

But the fallback rules require telling apart:

* a **404** (the feed is stale — do not retry, do not fall back),
* a **500** (the endpoint is dead — fall back to the other transport),
* a **checksum mismatch** (integrity — hard stop, and *never* fall back, because the other
  transport will fail the same check after another 14 GB).

None of that is knowable from a hook. So each wave runs with `--enable-rpc`, every download
gets a deterministic `gid`, and the parent polls `aria2.tellStatus`, which returns the
`errorCode` **and** the `errorMessage`.

This also gets us what the hooks were actually wanted for — per-file completion, the moment
each file lands — while letting verification, placement and pruning run serially in the parent,
so the ordering invariant is straight-line code instead of a reentrancy problem.

## `errorCode` is not enough information

The single most counter-intuitive measured fact:

| Condition | `errorCode` | `errorMessage` |
|---|---|---|
| HTTP 403 | **22** | `The response status is not successful. status=403` |
| HTTP 410 | **22** | `…status=410` |
| HTTP 429 | **22** | `…status=429` |
| HTTP 500 | **22** | `…status=500` |

One code, four situations, needing three different responses. **Switching on `errorCode` would
fall back on a 410** — precisely the case that must not fall back. So `classify()` reads the
status out of the *message* first and uses the code only as a fallback.

Code `1` is ambiguous in the same way: it is both "connection refused" (transport death) and
"piece length must not be 0" (**our** bug — a stale control file left behind on a handoff).

Other measured values that differ from the intuitive guess:

* A **404 is `errorCode` 4**, not 3, once `--max-file-not-found=1` is set. Without that flag a
  404 counts against `--max-tries` and gets *retried*.
* A checksum mismatch is **`errorCode` 32**, and aria2 leaves both the `.part` and its `.aria2`
  on disk.

`tests/test_classify.py` pins every row. It exists to stop someone rewriting `classify()` as a
switch on the code, which looks obviously correct and is obviously wrong.

## Two identifiers that look alike and have opposite requirements

|  | includes the transport? | why |
|---|---|---|
| `gid` | **yes** | The HTTP job and its torrent fallback are two different downloads in two different aria2 processes. One gid would collide in the GID→Job map. |
| `.part` name | **no** | The http→torrent handoff works *only* because the torrent writes into the `.part` the HTTP attempt left behind. A transport-keyed name silently restarts from zero — no error, just a wasted 14 GB. |

Both derive from the same guid. The temptation to unify them is real. Don't.

## Why `.part` names carry a hash

`.{filename}.part` is wrong, and wrong silently.

**25 of 104 entries do not have their version in their filename**, and ~12 keep a genuinely
constant name across every release: `openSUSE-Tumbleweed-DVD-x86_64-Current.iso` is identical
for `Snapshot20260709` and `Snapshot20260716`. So is Bazzite, NixOS `latest-*`, KDE neon
`*-current`, Aurora, Bluefin.

With a variant-keyed `.part`, aria2 `--continue` would append a *new* snapshot's bytes onto the
*old* one's partial. The checksum catches it — after wasting the entire download. The token
makes resume correct by construction.

## The prune guard

Prune deletes **only the filename the previous run recorded**, and nothing when there is no
record. Not a glob: `debian-*` matches `debian:netinst` *and* all nine `debian:live-*`, and no
naming convention separates them.

And it does **nothing at all when the old filename equals the new one**. For the rolling images
above, `os.replace` has already overwritten the old file in place — so "delete the old version's
file" would delete the ISO we just placed. Prune-last ordering does not save you here. Only the
guard does.

## The GPG trust chain, and the trap in it

For a `checksums`-target signature, verifying that `SHA512SUMS.sign` is good over `SHA512SUMS`
proves the *sums file* is authentic and says **nothing about our ISO** — until you check that
the feed's checksum actually appears in it. Skip that step and the GPG check is theatre: you
have proved Debian signed a document you never read.

**And the obvious way to do that check is wrong.** Matching on `filename` fails openSUSE: its
signed `.sha256` names the snapshot (`…Snapshot20260709-Media.iso`) while the feed names the
alias (`…-Current.iso`). Same bytes, same hash, different name. A filename-keyed match finds
nothing and hard-fails a perfectly good ISO **on every run**.

So we match on the **checksum value**, and use the filename as a cross-check when it is present.
`tests/test_verify.py::test_attest_handles_the_opensuse_alias` is the regression test.

We never *infer* whether a signature covers the image or a checksum file — the feed's
`signature_target` says so. That is safe because the set of entries with a `signature_target` is
**exactly** the set with a `signing_key_url`: wherever we *can* verify, we know the target. If a
future feed breaks that, we refuse rather than guess.

## aria2 flags that are not optional

| Flag | Without it |
|---|---|
| `--user-agent=<neutral token>` | SourceForge (**21 of 104 entries**) returns **403**. A browser UA is worse: it returns a 141 KB HTML page, served as the ISO. |
| `--header=Accept: */*` | openSUSE (**4 entries**) serves a **metalink XML** instead of the ISO. See below. |
| `--max-file-not-found=1` | A 404 is retried instead of failing fast. |
| `--split=1` | aria2 segments anyway — **`--split` defaults to 5**, and `--max-connection-per-server=1` alone does not stop it. |
| `--follow-torrent=false` (HTTP wave) | A mirror serving an error page could turn into a BitTorrent download. |
| `--bt-stop-timeout` (torrent wave) | A peerless torrent hangs forever. `--lowest-speed-limit` **has no effect on BitTorrent**, which is what the design originally relied on. |
| `--enable-dht=true` | **Arch's `.torrent` carries zero trackers** (so does its magnet). DHT is the only way to find a peer for it. Measured: 5 peers in 5 s, no `--dht-entry-point` needed. |
| `--seed-time=0` | aria2 keeps running to seed to ratio 1.0 and the wave never finishes. |

`--checksum` **applies only to HTTP/FTP**. aria2 will never check the feed's checksum on a
torrent — which is why `verify.post_hash()` exists. A completed torrent is internally consistent
(its piece hashes passed) but that is not the same as being the artifact the feed described.

### openSUSE serves a metalink instead of the ISO

aria2 advertises metalink support in its `Accept` header, and openSUSE's **MirrorCache
content-negotiates on it**. Measured against the real mirror, with our exact flags:

| Invocation | What lands |
|---|---|
| our flags, aria2's default `Accept` | **2,261 bytes** — a metalink XML document |
| `+ --follow-metalink=false` | **still 2,261 bytes** — aria2 just *saves* the metalink |
| `+ --header=Accept: */*` | **262,160,111 bytes — a real ISO 9660 filesystem** ✅ |

Because we pass an explicit `out=`, aria2 writes the metalink document straight into our `.part`,
and the "download" succeeds with an XML file wearing the name of an ISO. The checksum catches it
(`errorCode` 32) so nothing bad is ever placed — but all four openSUSE entries break, and the
error tells you nothing about why.

Note the middle row: the intuitive fix is the wrong one. The only fix is to **stop claiming we
understand metalink**. Following it would be wrong anyway — aria2 mints a *new* GID for the
downloads it spawns from a metalink, which would break the GID→Job map, for the same reason
magnets have to be materialised into a `.torrent` first.

### `min_speed` is a hang detector, not a performance floor

It defaults to `10K`, not something brisk. A real run at `50K` **killed a perfectly good openSUSE
download**: their redirector hands out a different mirror each time, and a slow one legitimately
delivered ~17 KB/s — while the same URL had served 20 MB/s minutes earlier.

A long slow download is *normal*, not exceptional: a 14 GB Kali image over a domestic link takes
hours and must not be murdered for it. This limit exists to free a slot from a download that is
genuinely **hung**, which is a different thing from slow.

## Running the tests

```sh
uv run pytest -m "not integration"   # fast, hermetic
uv run pytest                        # + tests against a real aria2c
```

**The test HTTP server must implement `Range`.** Python's `SimpleHTTPRequestHandler` does not,
and using it silently turns the resume test into a false failure (`errorCode` 8, "resume not
supported") that looks like a bug in our code. That cost an hour once. `tests/test_integration_aria2.py`
hand-rolls a Range-capable handler; don't replace it with the stdlib one.

The torrent integration test uses a **BEP-19 web seed** rather than a peer swarm, because a
swarm on loopback needs a tracker, DHT or LPD multicast and is not deterministic. The web seed
exercises the same BitTorrent engine, piece verification and `index-out` path.
