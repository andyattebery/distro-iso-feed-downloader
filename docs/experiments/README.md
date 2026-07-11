# Experiments

The scripts that produced every measured claim in `docs/developer.md`. They are kept so the
claims can be re-checked against a future aria2, rather than trusted because they are written
down.

| Script | Establishes |
|---|---|
| `exp_http.py` | `out=` naming, `checksum=` (incl. md5 and *no* checksum), wrong digest → code 32, 404 handling, resume |
| `exp_codes.py` | Every failure mode → its aria2 exit code |
| `exp_msg.py` | **`errorCode` 22 spans 403/410/429/500** — the message is what disambiguates |
| `exp_torrent.py` | `index-out` naming, and the http→torrent partial handoff (with the mandatory `.aria2` deletion) |
| `exp_gpg.py` | The GPG trust chain against the live feed, incl. the openSUSE sums-alias case |
| `exp_net.py` | Range support, size probes, all 18 torrents' info-hashes |
| `exp_close.py` | A real 676 MB ISO end-to-end, DHT bootstrap, `--bt-stop-timeout`, concurrent RPC |

Run them with `uv run python docs/experiments/<name>.py`. They need network and a real aria2c.
