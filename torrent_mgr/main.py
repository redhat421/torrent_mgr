"""CLI entry point for torrent_mgr."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path

from .ator import ATorCatalog
from .config import VALID_STRATEGIES, Config
from .deluge_client import DelugeConsoleClient
from .formatting import configure_logging as _configure_logging
from .manager import TorrentManager
from .state import StateStore
from .web import create_server

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="torrent-mgr",
        description="Dynamic Deluge torrent manager powered by ATor swarm triage data.",
    )
    p.add_argument(
        "-c", "--config",
        default="config.json",
        help="Path to JSON config file (default: config.json; optional if not created yet)",
    )
    p.add_argument("--init-config", action="store_true", help="Write default config to --config and exit")
    p.add_argument("--torrents-root", help="Directory tree containing local Anna's Archive .torrent files")
    p.add_argument(
        "--download-root",
        help="Base directory for in-progress downloads (defaults to completed root with /dl suffix)",
    )
    p.add_argument(
        "--completed-root",
        help="Base directory for completed torrents (e.g. /var/data/disks/140/anna)",
    )
    p.add_argument(
        "--dest-base",
        help="Legacy alias for --completed-root (base output directory on disk)",
    )
    p.add_argument("--state-file", help="Path to persistent local JSON state file")
    p.add_argument("--ator-cache-file", help="Path to local ATor swarm_triage.json cache file")
    p.add_argument("--strategy", choices=VALID_STRATEGIES, help="ATor torrent selection strategy")
    p.add_argument("--include-dead", action="store_true", help="Include 0-seeder dead torrents")
    p.add_argument(
        "--prefer-other-aa",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Strongly prioritize eligible other_aa torrents (aa_derived_mirror_metadata first) ahead of all other torrents",
    )
    p.add_argument("--min-downloads", type=int, help="Minimum concurrent active downloads")
    p.add_argument("--max-downloads", type=int, help="Maximum concurrent active downloads")
    p.add_argument("--target-speed-mbps", type=float, help="Target aggregate download speed in MiB/s")
    p.add_argument("--poll-interval", type=int, help="Seconds between Deluge reconciliation cycles")
    p.add_argument("--host", help="Status webserver bind address (default: 127.0.0.1)")
    p.add_argument("--port", type=int, help="Status webserver bind port (default: 8787)")
    p.add_argument("--deluge-config", help="Optional deluge-console -c <config> directory")
    p.add_argument("--deluge-host", help="Optional deluge-console -d <host>")
    p.add_argument("--deluge-port", type=int, help="Optional deluge-console -p <port>")
    p.add_argument("--dry-run", action="store_true", help="Poll Deluge & ATor, but do not add or remove torrents")
    p.add_argument(
        "--remove-zero-byte-data",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Pass --remove_data when removing a torrent that has downloaded 0 bytes",
    )
    p.add_argument("--once", action="store_true", help="Run one reconciliation cycle and exit (no webserver)")
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p


def configure_logging(level_name: str) -> None:
    _configure_logging(level_name)


def apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> None:
    if args.torrents_root:
        cfg.torrents_root = args.torrents_root
    if args.dest_base:
        cfg.dest_base = args.dest_base
        if not args.completed_root:
            cfg.completed_root = args.dest_base
    if args.completed_root:
        cfg.completed_root = args.completed_root
    if args.download_root:
        cfg.download_root = args.download_root
    if args.state_file:
        cfg.state_file = args.state_file
    if args.ator_cache_file:
        cfg.ator_cache_file = args.ator_cache_file
    if args.strategy:
        cfg.strategy = args.strategy
    if args.include_dead:
        cfg.skip_dead = False
    if args.prefer_other_aa is not None:
        cfg.prefer_other_aa = args.prefer_other_aa
    if args.min_downloads is not None:
        cfg.min_concurrent_downloads = args.min_downloads
    if args.max_downloads is not None:
        cfg.max_concurrent_downloads = args.max_downloads
    if args.target_speed_mbps is not None:
        cfg.target_download_speed_mbps = args.target_speed_mbps
    if args.poll_interval is not None:
        cfg.poll_interval_seconds = args.poll_interval
    if args.host:
        cfg.web_host = args.host
    if args.port is not None:
        cfg.web_port = args.port
    if args.deluge_config:
        cfg.deluge_config_dir = args.deluge_config
    if args.deluge_host:
        cfg.deluge_host = args.deluge_host
    if args.deluge_port is not None:
        cfg.deluge_port = args.deluge_port
    if args.dry_run:
        cfg.dry_run = True
    if args.remove_zero_byte_data is not None:
        cfg.remove_zero_byte_data = args.remove_zero_byte_data
    cfg.validate()


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level)

    config_path = Path(args.config) if args.config else None

    if args.init_config:
        cfg = Config()
        apply_cli_overrides(cfg, args)
        target = config_path or Path("config.json")
        cfg.save(target)
        print(f"Wrote default configuration to {target}")
        return 0

    cfg = Config.load(config_path)
    apply_cli_overrides(cfg, args)

    state = StateStore(
        cfg.state_file,
        max_events=cfg.max_events,
        max_metrics_points=cfg.max_metrics_points,
    )
    deluge = DelugeConsoleClient(cfg)
    ator = ATorCatalog(cfg)
    manager = TorrentManager(
        config=cfg,
        state=state,
        deluge=deluge,
        ator=ator,
        config_path=config_path if (config_path and config_path.exists()) else None,
    )

    if args.once:
        summary = manager.run_cycle()
        log.info("Single cycle complete: %s", summary)
        return 0 if not summary.get("error") else 1

    server = create_server(cfg.web_host, cfg.web_port, manager)
    shutdown_started = threading.Event()

    def handle_signal(signum: int, _frame: object) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        log.info("Received signal %s, shutting down cleanly...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    manager.start()
    host, port = server.server_address[:2]
    log.info("Status webserver listening on http://%s:%s/", host, port)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        log.info("Stopping manager and closing webserver...")
        manager.stop()
        server.server_close()
        log.info("Shutdown complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
