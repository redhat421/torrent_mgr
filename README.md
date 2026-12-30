# Deluge ATor Torrent Manager (`torrent_mgr`)

A zero-dependency Python daemon that talks to a local Deluge server via `deluge-console`, selects torrents using live swarm health data from [ATor (`project-elyx.github.io/ATor`)](https://project-elyx.github.io/ATor/), dynamically adds and removes torrents to keep download throughput moving, persists all state to a local JSON file, and serves a live web status dashboard.

## Features

- **ATor Swarm Triage Integration**: Fetches `swarm_triage.json` from ATor's live `data` branch (`https://raw.githubusercontent.com/Project-ELYX/ATor/data/swarm_triage.json`) with ETag caching and local fallback, maps entries to local `.torrent` files under `/var/data/books/torrents/anna/{group}/{source}/{name}`, and supports all ATor strategies:
  - `critical-endangered` *(default)* — prioritizes `critical` (1–2 seeders) then `endangered` (3–5 seeders) using ATor's urgency formula while skipping 0-seeder `dead` torrents so downloads keep progressing.
  - `mixed-rescue` — ATor's round-robin rescue strategy.
  - `danger-first` — dead → critical → endangered → healthy.
  - `anna-formula` — supply-limited first, then lowest Anna seeding priority score.
  - `smallest-first` / `biggest-impact` — size-oriented ATor strategies.
  - Optional `prefer_other_aa` (`--prefer-other-aa`) — strongly weights eligible `other_aa` torrents ahead of all other torrents (preferring `aa_derived_mirror_metadata` first inside `other_aa`) while preserving strategy ordering within each tier.
- **Exact Deluge Path Layout**: Adds torrents via:
  ```bash
  # Default (single root: download_root unset or equal to completed_root):
  deluge-console -- add \
    -p /var/data/disks/140/anna/<group>/<source>/dl \
    -m /var/data/disks/140/anna/<group>/<source> \
    /var/data/books/torrents/anna/<group>/<source>/<torrent>.torrent

  # Separate roots (when download_root differs from completed_root):
  deluge-console -- add \
    -p <download_root>/<group>/<source> \
    -m <completed_root>/<group>/<source> \
    /var/data/books/torrents/anna/<group>/<source>/<torrent>.torrent
  ```
- **Dynamic Scaling**: Maintains a `min_concurrent_downloads..max_concurrent_downloads` window (default `5..20`) and scales up smoothly (with cooldown) whenever smoothed aggregate download speed is below `target_download_speed_mbps`.
- **Stall Eviction with Partial Data Preserved**: After a startup grace period (`10m`), removes downloads that stall at `0%` (`20m`) or stall with partial progress (`60m`) using `deluge-console -- rm -c <btih>` **without** `--remove_data` so partial files remain in `/dl` for resume on future retry with exponential backoff. When partially downloaded stalled torrents re-enter eligibility under the active ATor selection strategy, they are preferred ahead of fresh torrents (highest progress first, accounting for already-downloaded bytes in disk budget; configurable via `prefer_partial_stalled`). Optionally enable `--remove-zero-byte-data` (`remove_zero_byte_data: true`) to pass `--remove_data` only when a removed torrent has downloaded zero bytes.
- **Seeding Limit Eviction & Dead/Critical Rescue Seeding (Never Deletes Completed Data)**: Automatically removes completed `Seeding` torrents (never interrupting `Moving`!) once they reach `seed_max_ratio` (default `1.0`) or `seed_max_time_hours` (default `24h`), or exceed `max_seeding_torrents` (default `50`), always keeping completed files intact on disk. When `prefer_rescue_seeding` is enabled *(default)*, `dead` (0-seeder) and `critical` (1–2 seeder) torrents are kept seeding past normal ratio/time limits, and any completed local copies on disk that turn `dead` or `critical` in ATor are automatically re-added in-place (`-p <move_dir> -m <move_dir>`) to resume seeding — preempting lower-priority `healthy`/`endangered` seeds if `max_seeding_torrents` is full.
- **Safety Guards**:
  - Leaves unrelated / unmanaged Deluge torrents untouched (shown read-only in the UI).
  - Checks disk space on `download_root` and `completed_root` (preserving `min_free_disk_gb`, default `100 GB`). When they are on different filesystems, both filesystems are checked using the tighter budget (remaining in-flight bytes on the download disk; full in-flight bytes on the completed disk).
  - Reads `.torrent` bencode `info.name` before adding to skip torrents whose completed data already exists in the `-m` folder.
  - Atomic crash-safe local JSON state (`state.json` via `tmp` + `fsync` + `os.replace`).
- **Persistent Web Status Server & Logging**: Self-contained dark-mode UI (`http://127.0.0.1:8787/`) with live throughput SVG chart, active torrents, stall/seed timers, next-up ATor queue, history & retry controls, event log with newline-preserving syntax-highlighted tracebacks (powered by `Pygments` when installed, with a built-in fallback), live settings editor, and JSON API. Terminal logging uses `rich` (`RichHandler` + `rich.traceback`) when attached to a TTY for pretty-printed exceptions and colored output, automatically falling back to clean plain text for non-TTY logs/systemd. Every event log entry is also emitted as an `INFO` log line (`torrent_mgr.events`), alongside a periodic `INFO` status summary every 15 minutes (`status_log_interval_seconds: 900`).

## Quick Start

1. **(Optional) Generate a local config file**:
   ```bash
   cp config.example.json config.json
   # or:
   python3 run.py --init-config -c config.json
   ```

2. **Test safely in dry-run mode first**:
   ```bash
   python3 run.py -c config.json --dry-run
   ```
   Then open `http://127.0.0.1:8787/` in your browser to inspect Deluge status, disk budget, and which ATor torrents will be selected.

3. **Run live**:
   ```bash
   python3 run.py -c config.json
   ```
   Or invoke as a module:
   ```bash
   python3 -m torrent_mgr -c config.json --host 0.0.0.0 --port 8787
   ```

## CLI Options

```
python3 run.py --help
```

Common flags:
- `-c, --config PATH` — JSON config file (default `config.json`)
- `--torrents-root PATH` — local `.torrent` directory (default `/var/data/books/torrents/anna`)
- `--download-root PATH` — base directory for in-progress downloads (defaults to `completed_root` with `/dl` suffix; omits `/dl` when distinct)
- `--completed-root PATH` — base directory for completed torrents (default `/var/data/disks/140/anna`)
- `--dest-base PATH` — legacy alias for `--completed-root` (kept for backwards compatibility with existing `dest_base` configs)
- `--state-file PATH` — local JSON state file (default `state.json`)
- `--strategy NAME` — `critical-endangered`, `mixed-rescue`, `danger-first`, `anna-formula`, `smallest-first`, `biggest-impact`
- `--include-dead` — include 0-seeder dead torrents
- `--prefer-other-aa` / `--no-prefer-other-aa` — strongly prioritize eligible `other_aa` torrents (`aa_derived_mirror_metadata` first) ahead of all other torrents
- `--min-downloads N` / `--max-downloads N` — dynamic concurrency window
- `--target-speed-mbps FLOAT` — target aggregate download speed in MiB/s
- `--host HOST` / `--port PORT` — status webserver bind address (default `127.0.0.1:8787`)
- `--dry-run` — poll Deluge and ATor without adding or removing anything
- `--remove-zero-byte-data` / `--no-remove-zero-byte-data` — delete with `--remove_data` when removing a torrent that has downloaded zero bytes (keeps partial data for torrents with >0 bytes)
- `--once` — execute one reconciliation cycle and exit

## HTTP API

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Live status dashboard UI |
| `GET` | `/api/status` | Full JSON snapshot (stats, active torrents, ATor queue, history, events, metrics) |
| `GET` | `/api/health` | Healthcheck JSON |
| `POST` | `/api/control/pause` | Pause automatic adding |
| `POST` | `/api/control/resume` | Resume automatic adding |
| `POST` | `/api/control/pause-deluge` | Pause all active torrents in Deluge (and suspend auto-adding until resumed) |
| `POST` | `/api/control/resume-deluge` | Resume torrents paused in Deluge |
| `POST` | `/api/control/cycle` | Trigger an immediate reconciliation cycle |
| `POST` | `/api/control/refresh-ator` | Force-refresh ATor `swarm_triage.json` |
| `POST` | `/api/config` | Update runtime-tunable settings (JSON body) |
| `POST` | `/api/torrent/<btih>/add` | Manually add a specific ATor torrent now |
| `POST` | `/api/torrent/<btih>/remove` | Manually remove a torrent from Deluge (keeps data by default) |
| `POST` | `/api/torrent/<btih>/retry` | Clear cooldown/abandoned state so a torrent can be retried |
| `POST` | `/api/torrent/<btih>/pin` | Toggle pin (prevents automatic removal) |

## Running as a Persistent Service (systemd user unit)

Create `~/.config/systemd/user/torrent-mgr.service`:

```ini
[Unit]
Description=Deluge ATor Dynamic Torrent Manager
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/nick/src/zlibrary/torrent_mgr
ExecStart=/usr/bin/python3 /home/nick/src/zlibrary/torrent_mgr/run.py -c /home/nick/src/zlibrary/torrent_mgr/config.json
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

Then enable and start:
```bash
systemctl --user daemon-reload
systemctl --user enable --now torrent-mgr.service
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
