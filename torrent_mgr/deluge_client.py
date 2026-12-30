"""Subprocess interface to Deluge via `deluge-console`."""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from .config import Config
from .models import DelugeDaemonStatus, DelugeTorrent

log = logging.getLogger(__name__)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BTIH_RE = re.compile(r"^[0-9a-fA-F]{40}$")

SIZE_UNITS = {
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
}

TIME_UNITS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
    "y": 31449600,
}

SIZE_TOKEN_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)")
SPEED_TOKEN_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)/s")
TIME_PART_RE = re.compile(r"(\d+)\s*([smhdwy])")


class DelugeError(RuntimeError):
    """Raised when a deluge-console invocation fails."""


class DelugeConsoleClient:
    """Wrapper around `deluge-console` matching Deluge 2.x CLI semantics."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def _base_cmd(self) -> list[str]:
        cmd = [self.config.deluge_console_bin]
        if self.config.deluge_config_dir:
            cmd.extend(["-c", self.config.deluge_config_dir])
        if self.config.deluge_host:
            cmd.extend(["-d", self.config.deluge_host])
        if self.config.deluge_port is not None:
            cmd.extend(["-p", str(self.config.deluge_port)])
        if self.config.deluge_username:
            cmd.extend(["-U", self.config.deluge_username])
        if self.config.deluge_password:
            cmd.extend(["-P", self.config.deluge_password])
        return cmd

    def _run(self, console_args: list[str], check_output_errors: bool = True) -> str:
        cmd = self._base_cmd() + ["--"] + console_args
        log.debug("Running command: %s", cmd)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.config.deluge_command_timeout_seconds,
                check=False,
            )
        except FileNotFoundError as exc:
            raise DelugeError(
                f"deluge-console binary not found: {self.config.deluge_console_bin}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DelugeError(
                f"deluge-console timed out after {self.config.deluge_command_timeout_seconds}s: {console_args}"
            ) from exc

        stdout = ANSI_RE.sub("", proc.stdout or "")
        stderr = ANSI_RE.sub("", proc.stderr or "")
        combined = (stdout + ("\n" + stderr if stderr else "")).strip()

        if proc.returncode != 0:
            raise DelugeError(
                _format_cmd_error(
                    f"deluge-console exited {proc.returncode} for {console_args}",
                    combined,
                )
            )

        if check_output_errors:
            lowered = combined.lower()
            if "failed to connect to" in lowered or "unable to use default config directory" in lowered:
                raise DelugeError(
                    _format_cmd_error("deluge-console connection/config error", combined)
                )
            if "password does not match" in lowered or "badloginerror" in lowered:
                raise DelugeError(_format_cmd_error("deluge-console auth error", combined))

        return stdout

    def get_status(self) -> DelugeDaemonStatus:
        """Query global daemon transfer speeds and torrent state counts."""
        out = self._run(["status", "-r"])
        return parse_status_raw(out)

    def get_torrents(self) -> dict[str, DelugeTorrent]:
        """Query verbose info for all torrents currently in Deluge."""
        out = self._run(["info", "-v"])
        return parse_info_verbose(out)

    def add_torrent(
        self,
        torrent_file: str | Path,
        download_path: str | Path,
        move_completed_path: str | Path,
    ) -> str:
        """Add a torrent using `deluge-console -- add -p <dl> -m <move> <file>`.

        Returns 'added' or 'already_exists'. Raises DelugeError on failure.
        """
        tpath = Path(torrent_file)
        if not tpath.is_file():
            raise DelugeError(f"Torrent file does not exist: {tpath}")

        dl_dir = str(download_path)
        move_dir = str(move_completed_path)

        if self.config.create_directories and not self.config.dry_run:
            for d in (dl_dir, move_dir):
                try:
                    os.makedirs(d, exist_ok=True)
                except OSError as exc:
                    log.warning("Could not pre-create directory %s: %s", d, exc)

        args = ["add", "-p", dl_dir, "-m", move_dir, str(tpath)]
        if self.config.dry_run:
            log.info("[DRY RUN] Would run: %s", self._base_cmd() + ["--"] + args)
            return "added"

        out = self._run(args)
        lowered = out.lower()
        if "already in session" in lowered:
            return "already_exists"
        if "torrent added" in lowered:
            return "added"
        if "was not added" in lowered or "does not exist" in lowered or "is a directory" in lowered:
            raise DelugeError(_format_cmd_error(f"Failed to add torrent {tpath}", out))
        # Some deluge versions emit minimal output on success when exit code is 0
        log.info("add_torrent output for %s: %s", tpath.name, out.strip())
        return "added"

    def remove_torrent(self, btih: str, remove_data: bool = False) -> None:
        """Remove a single torrent by 40-char infohash using `rm -c`."""
        torrent_id = btih.strip().lower()
        if not BTIH_RE.fullmatch(torrent_id):
            raise ValueError(f"Refusing to remove invalid torrent ID: {btih!r}")

        args = ["rm", "-c"]
        if remove_data:
            args.append("--remove_data")
        args.append(torrent_id)

        if self.config.dry_run:
            log.info("[DRY RUN] Would run: %s", self._base_cmd() + ["--"] + args)
            return

        out = self._run(args)
        if "error removing torrent" in out.lower() or "error(s) occurred" in out.lower():
            raise DelugeError(_format_cmd_error(f"Failed to remove torrent {torrent_id}", out))

    def _validate_btihs(self, btihs: Iterable[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in btihs:
            tid = str(raw).strip().lower()
            if not BTIH_RE.fullmatch(tid):
                raise ValueError(f"Invalid torrent ID: {raw!r}")
            if tid not in seen:
                seen.add(tid)
                normalized.append(tid)
        return normalized

    def pause_torrents(self, btihs: Iterable[str], chunk_size: int = 200) -> list[str]:
        """Pause one or more torrents by 40-char infohash.

        Explicit torrent IDs are passed instead of `*` because Deluge 2.x's
        `deluge-console -- pause *` calls `pause_session()` without returning
        the Deferred, which causes `deluge-console` to hang until timeout.
        """
        torrent_ids = self._validate_btihs(btihs)
        if not torrent_ids:
            return []

        step = max(1, int(chunk_size))
        for i in range(0, len(torrent_ids), step):
            chunk = torrent_ids[i : i + step]
            args = ["pause", *chunk]
            if self.config.dry_run:
                log.info("[DRY RUN] Would run: %s", self._base_cmd() + ["--"] + args)
                continue
            self._run(args)
        return torrent_ids

    def resume_torrents(self, btihs: Iterable[str], chunk_size: int = 200) -> list[str]:
        """Resume one or more torrents by 40-char infohash.

        Explicit torrent IDs are passed instead of `*` to avoid the same
        missing-Deferred hang bug in Deluge 2.x's `deluge-console -- resume *`.
        """
        torrent_ids = self._validate_btihs(btihs)
        if not torrent_ids:
            return []

        step = max(1, int(chunk_size))
        for i in range(0, len(torrent_ids), step):
            chunk = torrent_ids[i : i + step]
            args = ["resume", *chunk]
            if self.config.dry_run:
                log.info("[DRY RUN] Would run: %s", self._base_cmd() + ["--"] + args)
                continue
            self._run(args)
        return torrent_ids


def parse_size_bytes(text: str) -> int:
    """Parse Deluge fsize() strings like '31.6 G', '512.0 M', '100 B' into bytes."""
    s = text.strip()
    m = SIZE_TOKEN_RE.search(s)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    mult = SIZE_UNITS.get(unit, 1)
    return int(round(val * mult))


def parse_speed_bps(text: str) -> float:
    """Parse Deluge fspeed() strings like '1.5 M/s', '42.1 K/s', '0.0 K/s' into B/s."""
    s = text.strip()
    m = SPEED_TOKEN_RE.search(s)
    if not m:
        return 0.0
    val = float(m.group(1))
    unit = m.group(2).lower()
    mult = SIZE_UNITS.get(unit, 1)
    return val * mult


def parse_deluge_time(text: str) -> int | None:
    """Parse Deluge format_time() strings like '6h 23m', '45s', '-', '∞' into seconds.

    Returns 0 for '-', None for '∞' / infinite / unparseable.
    """
    s = text.strip()
    if not s or s in ("∞", "inf", "infinity"):
        return None
    if s == "-":
        return 0
    total = 0
    matched = False
    for num_str, unit in TIME_PART_RE.findall(s):
        total += int(num_str) * TIME_UNITS[unit]
        matched = True
    return total if matched else None


def parse_status_raw(output: str) -> DelugeDaemonStatus:
    """Parse `deluge-console -- status -r` output."""
    status = DelugeDaemonStatus()
    for raw_line in output.splitlines():
        line = ANSI_RE.sub("", raw_line)
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Total upload:"):
            status.upload_rate_bps = _safe_float(stripped.split(":", 1)[1].strip())
        elif stripped.startswith("Total download:"):
            status.download_rate_bps = _safe_float(stripped.split(":", 1)[1].strip())
        elif stripped.startswith("DHT Nodes:"):
            status.dht_nodes = _safe_int(stripped.split(":", 1)[1].strip())
        elif stripped.startswith("Total torrents:"):
            status.total_torrents = _safe_int(stripped.split(":", 1)[1].strip())
        elif line.startswith(" ") and ":" in stripped:
            state_name, count_str = stripped.split(":", 1)
            state_name = state_name.strip()
            if state_name in (
                "Allocating",
                "Checking",
                "Downloading",
                "Seeding",
                "Paused",
                "Error",
                "Queued",
                "Moving",
            ):
                status.state_counts[state_name] = _safe_int(count_str.strip())
    return status


def parse_info_verbose(output: str) -> dict[str, DelugeTorrent]:
    """Parse `deluge-console -- info -v` output into {btih: DelugeTorrent}."""
    blocks: list[list[str]] = []
    current: list[str] = []

    for raw_line in output.splitlines():
        line = ANSI_RE.sub("", raw_line).rstrip("\r")
        if line.startswith("Name: "):
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)

    if current:
        blocks.append(current)

    torrents: dict[str, DelugeTorrent] = {}
    for block in blocks:
        t = _parse_single_info_block(block)
        if t and t.btih:
            torrents[t.btih] = t
    return torrents


def _parse_single_info_block(lines: list[str]) -> DelugeTorrent | None:
    name = ""
    btih = ""
    state = "Unknown"
    down_bps = 0.0
    up_bps = 0.0
    num_seeds = 0
    total_seeds = 0
    num_peers = 0
    total_peers = 0
    availability = 0.0
    total_done = 0
    total_size = 0
    all_time_dl = 0
    total_ul = 0
    ratio = 0.0
    eta_sec: int | None = None
    seeding_sec = 0
    active_sec = 0
    last_transfer_sec: int | None = None
    tracker = ""
    tracker_status = ""
    progress: float | None = None
    download_location = ""
    label = ""

    for line in lines:
        s = line.strip()
        if not s:
            continue

        if s.startswith("Name: "):
            name = s[len("Name: ") :].strip()
        elif s.startswith("ID: "):
            btih = s[len("ID: ") :].strip().lower()
        elif s.startswith("State: "):
            m = re.match(
                r"^State:\s+(\S+)(?:\s+Down Speed:\s+([0-9.]+\s+\S+/s))?(?:\s+Up Speed:\s+([0-9.]+\s+\S+/s))?",
                s,
            )
            if m:
                state = m.group(1)
                if m.group(2):
                    down_bps = parse_speed_bps(m.group(2))
                if m.group(3):
                    up_bps = parse_speed_bps(m.group(3))
        elif s.startswith("Seeds: "):
            m = re.search(
                r"Seeds:\s+(\d+)\s+\((\d+)\)\s+Peers:\s+(\d+)\s+\((\d+)\)\s+Availability:\s+([0-9.]+)",
                s,
            )
            if m:
                num_seeds = int(m.group(1))
                total_seeds = int(m.group(2))
                num_peers = int(m.group(3))
                total_peers = int(m.group(4))
                availability = float(m.group(5))
        elif s.startswith("Size: "):
            m = re.search(
                r"Size:\s+(.+?)\s+Downloaded:\s+(.+?)\s+Uploaded:\s+(.+?)\s+Share Ratio:\s+(\S+)",
                s,
            )
            if m:
                size_part = m.group(1).strip()
                if "/" in size_part:
                    done_str, tot_str = size_part.split("/", 1)
                    total_done = parse_size_bytes(done_str)
                    total_size = parse_size_bytes(tot_str)
                else:
                    total_size = parse_size_bytes(size_part)
                    total_done = total_size
                all_time_dl = parse_size_bytes(m.group(2))
                total_ul = parse_size_bytes(m.group(3))
                ratio_str = m.group(4).strip()
                if ratio_str in ("∞", "inf", "Infinity"):
                    ratio = float("inf")
                else:
                    ratio = _safe_float(ratio_str, 0.0)
        elif s.startswith("ETA: "):
            m = re.search(r"ETA:\s+(.+?)\s+Seeding:\s+(.+?)\s+Active:\s+(.+)$", s)
            if m:
                eta_sec = parse_deluge_time(m.group(1))
                seeding_sec = parse_deluge_time(m.group(2)) or 0
                active_sec = parse_deluge_time(m.group(3)) or 0
        elif s.startswith("Last Transfer: "):
            m = re.search(r"Last Transfer:\s+(.+?)\s+Complete Seen:", s)
            if m:
                last_transfer_sec = parse_deluge_time(m.group(1))
        elif s.startswith("Tracker status: "):
            tracker_status = s[len("Tracker status: ") :].strip()
        elif s.startswith("Tracker: "):
            tracker = s[len("Tracker: ") :].strip()
        elif s.startswith("Progress: "):
            m = re.search(r"Progress:\s+([0-9.]+)%", s)
            if m:
                progress = float(m.group(1))
        elif s.startswith("Download Folder: "):
            download_location = s[len("Download Folder: ") :].strip()
        elif s.startswith("Label: "):
            label = s[len("Label: ") :].strip()

    if not btih:
        return None

    # In Deluge info.py, the Progress line is omitted when status['is_finished'] is True.
    if progress is None:
        is_finished = state in ("Seeding", "Moving") or (
            total_size > 0 and total_done >= total_size
        )
        progress_val = 100.0 if is_finished else 0.0
    else:
        progress_val = progress
        is_finished = progress_val >= 100.0

    return DelugeTorrent(
        btih=btih,
        name=name,
        state=state,
        download_rate_bps=down_bps,
        upload_rate_bps=up_bps,
        num_seeds=num_seeds,
        total_seeds=total_seeds,
        num_peers=num_peers,
        total_peers=total_peers,
        availability=availability,
        total_done_bytes=total_done,
        total_size_bytes=total_size,
        all_time_download_bytes=all_time_dl,
        total_uploaded_bytes=total_ul,
        ratio=ratio,
        eta_seconds=eta_sec,
        seeding_time_seconds=seeding_sec,
        active_time_seconds=active_sec,
        time_since_transfer_seconds=last_transfer_sec,
        tracker=tracker,
        tracker_status=tracker_status,
        progress=progress_val,
        is_finished=is_finished,
        download_location=download_location,
        label=label,
    )


def _format_cmd_error(prefix: str, detail: str) -> str:
    text = detail.strip()
    if not text:
        return prefix
    if "\n" in text:
        return f"{prefix}:\n{text}"
    return f"{prefix}: {text}"


def _safe_float(s: str, default: float = 0.0) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def _safe_int(s: str, default: int = 0) -> int:
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return default
