"""Core reconciliation loop that dynamically adds and removes Deluge torrents."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import traceback
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

from .ator import TREND_BONUS, ATorCatalog, read_torrent_root_name
from .config import Config
from .deluge_client import DelugeConsoleClient, DelugeError
from .formatting import summarize_error
from .models import ATorTorrent, DelugeDaemonStatus, DelugeTorrent, ManagedTorrentRecord
from .state import StateStore

log = logging.getLogger(__name__)

ACTIVE_DOWNLOAD_STATES = {"Downloading", "Checking", "Allocating", "Queued"}
TRANSITIONAL_STATES = {"Checking", "Allocating", "Moving"}
RESCUE_DANGER_LEVELS = {"dead", "critical"}
INELIGIBLE_HISTORY_STATUSES = {
    "downloading",
    "seeding",
    "completed_removed",
    "completed_on_disk",
    "abandoned",
    "removed_externally",
    "manual_removed",
}


class TorrentManager:
    """Coordinates ATor catalog ranking, Deluge polling, stall/seed eviction, and dynamic scaling."""

    def __init__(
        self,
        config: Config,
        state: StateStore,
        deluge: DelugeConsoleClient,
        ator: ATorCatalog,
        config_path: str | Path | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.deluge = deluge
        self.ator = ator
        self.config_path = Path(config_path) if config_path else None

        self._cycle_lock = threading.Lock()
        self._snapshot_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._recent_dl_rates: deque[float] = deque(maxlen=4)
        self._last_daemon_status: DelugeDaemonStatus = DelugeDaemonStatus()
        self._last_deluge_torrents: dict[str, DelugeTorrent] = {}
        self._last_disk_info: dict[str, Any] = {}
        self._last_cycle_duration_ms: float = 0.0
        self._last_scaling_note: str = "Initializing"
        self._cycle_running: bool = False
        self._started_at: float = time.time()
        self._last_status_log_at: float | None = None
        self._root_name_cache: dict[str, str | None] = {}
        self._last_rescue_eligible_count: int = 0

    def start(self) -> None:
        """Start the background reconciliation loop thread."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="torrent-manager-loop", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Stop the background loop and persist final state."""
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        try:
            self.state.save()
        except Exception as exc:
            log.error("Failed saving state on shutdown: %s", exc)

    def trigger_cycle(self) -> None:
        """Wake up the background loop to run a reconciliation cycle immediately."""
        self._wake_event.set()

    def _run_loop(self) -> None:
        log.info("Manager background loop started (poll=%ds, dry_run=%s)",
                 self.config.poll_interval_seconds, self.config.dry_run)
        while not self._stop_event.is_set():
            try:
                self.run_cycle()
            except Exception as exc:
                log.exception("Unhandled error in reconciliation cycle: %s", exc)
                tb = traceback.format_exc().strip()
                err_msg = (
                    f"Unhandled cycle error: {exc}\n{tb}"
                    if tb and tb != "NoneType: None"
                    else f"Unhandled cycle error: {exc}"
                )
                self.state.last_error = err_msg
                self.state.add_event("error", "cycle_error", err_msg)
                try:
                    self.state.save()
                except Exception:
                    pass

            self._wake_event.clear()
            self._wake_event.wait(timeout=max(5, self.config.poll_interval_seconds))
        log.info("Manager background loop stopped")

    def run_cycle(self, now: float | None = None) -> dict[str, Any]:
        """Execute a single synchronous reconciliation cycle. Returns summary dict."""
        with self._cycle_lock:
            self._cycle_running = True
            t0 = time.monotonic()
            ts = time.time() if now is None else now
            summary: dict[str, Any] = {
                "timestamp": ts,
                "added": [],
                "rescue_resumed": [],
                "removed_stalled": [],
                "removed_seeded": [],
                "completed": [],
                "skipped_on_disk": [],
                "error": None,
            }
            try:
                # 1. Refresh ATor catalog if needed
                self._maybe_refresh_ator(ts)

                # 2. Poll Deluge daemon
                daemon_status = self.deluge.get_status()
                deluge_torrents = self.deluge.get_torrents()

                # 3. Reconcile Deluge state into local state store
                completed_now = self._sync_deluge_state(deluge_torrents, ts)
                summary["completed"] = completed_now

                # Track smoothed download speed
                agg_dl_bps = daemon_status.download_rate_bps
                if agg_dl_bps <= 0 and deluge_torrents:
                    agg_dl_bps = sum(t.download_rate_bps for t in deluge_torrents.values())
                self._recent_dl_rates.append(agg_dl_bps)

                # 4. Evict completed torrents past seeding limits (NEVER delete completed data)
                removed_seeded = self._handle_seeding_evictions(deluge_torrents, ts)
                summary["removed_seeded"] = removed_seeded
                for btih in removed_seeded:
                    deluge_torrents.pop(btih, None)

                # 5. Evict stalled / errored downloads (keep partial data by default)
                removed_stalled = self._handle_stall_evictions(deluge_torrents, ts)
                summary["removed_stalled"] = removed_stalled
                for btih in removed_stalled:
                    deluge_torrents.pop(btih, None)

                # 5b. Preferentially resume seeding local completed dead/critical torrents
                rescue_resumed, rescue_evicted = self._handle_rescue_seeding(deluge_torrents, ts)
                summary["rescue_resumed"] = rescue_resumed
                if rescue_evicted:
                    summary["removed_seeded"].extend(rescue_evicted)
                    for btih in rescue_evicted:
                        deluge_torrents.pop(btih, None)
                for btih in rescue_resumed:
                    if btih not in deluge_torrents:
                        rec = self.state.get_record(btih)
                        if rec:
                            deluge_torrents[btih] = DelugeTorrent(
                                btih=btih,
                                name=rec.name,
                                state="Checking",
                                total_size_bytes=int(rec.data_size_gb * (1024**3)),
                                total_done_bytes=int(rec.data_size_gb * (1024**3)),
                                progress=100.0,
                                is_finished=True,
                                download_location=rec.move_completed_path,
                            )

                # 6. Compute disk space budget
                disk_info = self._compute_disk_info(deluge_torrents)

                # 7. Dynamic scaling & adding new torrents from ATor
                added, skipped_disk, note = self._handle_dynamic_adds(
                    deluge_torrents, disk_info, ts
                )
                summary["added"] = added
                summary["skipped_on_disk"] = skipped_disk
                for btih in added:
                    if btih not in deluge_torrents:
                        rec = self.state.get_record(btih)
                        if rec:
                            deluge_torrents[btih] = DelugeTorrent(
                                btih=btih,
                                name=rec.name,
                                state="Downloading",
                                total_size_bytes=int(rec.data_size_gb * (1024**3)),
                                download_location=rec.download_path,
                            )

                # 8. Record metrics & update snapshot
                active_dl = sum(
                    1
                    for btih, dt in deluge_torrents.items()
                    if btih in self.state.torrents
                    and not self.state.torrents[btih].rescue_seeding
                    and dt.state in ACTIVE_DOWNLOAD_STATES
                )
                active_seed = sum(
                    1
                    for btih, dt in deluge_torrents.items()
                    if btih in self.state.torrents and dt.state == "Seeding"
                )
                unmanaged_count = sum(
                    1 for btih in deluge_torrents if btih not in self.state.torrents
                )
                agg_ul_bps = daemon_status.upload_rate_bps
                if agg_ul_bps <= 0 and deluge_torrents:
                    agg_ul_bps = sum(t.upload_rate_bps for t in deluge_torrents.values())

                self.state.record_metric(
                    {
                        "ts": round(ts, 1),
                        "dl_bps": round(agg_dl_bps, 1),
                        "ul_bps": round(agg_ul_bps, 1),
                        "downloading": active_dl,
                        "seeding": active_seed,
                        "free_gb": round(disk_info.get("free_gb", 0.0), 2),
                    }
                )
                self.state.last_cycle_at = ts
                self.state.last_error = None

                with self._snapshot_lock:
                    self._last_daemon_status = daemon_status
                    self._last_deluge_torrents = dict(deluge_torrents)
                    self._last_disk_info = disk_info
                    self._last_scaling_note = note
                    self._last_cycle_duration_ms = (time.monotonic() - t0) * 1000.0

                self._maybe_emit_status_log(
                    now=ts,
                    active_dl=active_dl,
                    active_seed=active_seed,
                    unmanaged=unmanaged_count,
                    dl_bps=agg_dl_bps,
                    ul_bps=agg_ul_bps,
                    disk_info=disk_info,
                    note=note,
                )

                self.state.save()
                return summary

            except DelugeError as exc:
                err_text = str(exc)
                err_summary = summarize_error(err_text)
                log.error("Deluge communication error: %s", err_text)
                self.state.last_error = err_text
                self.state.last_cycle_at = ts
                self.state.add_event("error", "deluge_error", err_text)
                summary["error"] = err_text
                with self._snapshot_lock:
                    self._last_scaling_note = f"Deluge error: {err_summary}"
                    self._last_cycle_duration_ms = (time.monotonic() - t0) * 1000.0
                    disk_info = dict(self._last_disk_info)
                self._maybe_emit_status_log(
                    now=ts,
                    active_dl=0,
                    active_seed=0,
                    unmanaged=0,
                    dl_bps=0.0,
                    ul_bps=0.0,
                    disk_info=disk_info,
                    note=f"Deluge error: {err_summary}",
                    error=err_text,
                )
                self.state.save()
                return summary
            finally:
                self._cycle_running = False

    def _maybe_emit_status_log(
        self,
        now: float,
        active_dl: int,
        active_seed: int,
        unmanaged: int,
        dl_bps: float,
        ul_bps: float,
        disk_info: dict[str, Any],
        note: str,
        error: str | None = None,
    ) -> bool:
        """Emit a concise INFO status summary line every `status_log_interval_seconds` (default 15m)."""
        interval = self.config.status_log_interval_seconds
        if interval <= 0:
            return False
        if self._last_status_log_at is not None and (now - self._last_status_log_at) < interval:
            return False

        self._last_status_log_at = now
        if error:
            mode = "ERROR"
        elif self.state.deluge_paused and self.state.paused:
            mode = "PAUSED(ALL)"
        elif self.state.deluge_paused:
            mode = "DELUGE-PAUSED"
        elif self.state.paused:
            mode = "PAUSED"
        elif self.config.dry_run:
            mode = "DRY-RUN"
        else:
            mode = "RUNNING"

        with self.state.lock():
            completed = self.state.stats["total_completed"]
            completed_bytes = self.state.stats["total_bytes_completed"]
            stalled = self.state.stats["total_removed_stalled"]

        if completed_bytes >= 1024**4:
            completed_size = f"{completed_bytes / (1024**4):.2f} TiB"
        else:
            completed_size = f"{completed_bytes / (1024**3):.1f} GiB"

        if disk_info.get("ok"):
            if disk_info.get("same_filesystem", True):
                disk_str = (
                    f"{disk_info.get('free_gb', 0.0):.1f} GiB free "
                    f"(budget {disk_info.get('available_budget_gb', 0.0):.1f} GiB)"
                )
            else:
                dl_d = disk_info.get("download") or {}
                comp_d = disk_info.get("completed") or {}
                disk_str = (
                    f"dl {dl_d.get('free_gb', 0.0):.1f} GiB (budget {dl_d.get('available_budget_gb', 0.0):.1f}) / "
                    f"completed {comp_d.get('free_gb', 0.0):.1f} GiB (budget {comp_d.get('available_budget_gb', 0.0):.1f})"
                )
        else:
            disk_str = "disk=N/A"

        log.info(
            "Status [%s]: dl=%s ul=%s active=%d (%d..%d) seeding=%d unmanaged=%d "
            "completed=%d (%s) stalled=%d disk=%s | %s",
            mode,
            _fmt_rate(dl_bps),
            _fmt_rate(ul_bps),
            active_dl,
            self.config.min_concurrent_downloads,
            self.config.max_concurrent_downloads,
            active_seed,
            unmanaged,
            completed,
            completed_size,
            stalled,
            disk_str,
            note,
        )
        return True

    def _maybe_refresh_ator(self, now: float, force: bool = False) -> None:
        needs_refresh = (
            force
            or not self.ator.rows
            or self.ator.last_loaded_at is None
            or (now - self.ator.last_loaded_at) >= self.config.ator_refresh_interval_seconds
        )
        if not needs_refresh:
            return
        try:
            updated = self.ator.refresh(force=force, cached_etag=self.state.ator_etag)
            self.state.last_ator_refresh_at = now
            self.state.ator_etag = self.ator.etag
            self.state.ator_scrape_time = self.ator.stats.get("scrape_time")
            if updated:
                self.state.add_event(
                    "info",
                    "refresh_ator",
                    f"Loaded {len(self.ator.rows):,} ATor rows ({self.ator.local_matched_count:,} local .torrent matches) from {self.ator.last_source_used}",
                )
        except Exception as exc:
            log.error("ATor refresh failed: %s", exc)
            self.state.add_event("warning", "refresh_ator", f"ATor refresh failed: {exc}")

    def _sync_deluge_state(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> list[str]:
        """Update managed records with latest Deluge info and detect completions/external removals."""
        completed_now: list[str] = []
        adopt_roots = [
            Path(self.config.effective_completed_root).resolve(strict=False),
            Path(self.config.effective_download_root).resolve(strict=False),
        ]

        with self.state.lock():
            # Optionally adopt pre-existing ATor torrents already under download_root or completed_root
            if self.config.adopt_existing_in_dest_base:
                for btih, dt in deluge_torrents.items():
                    if btih in self.state.torrents:
                        continue
                    ator_row = self.ator.by_btih.get(btih)
                    if not ator_row or not dt.download_location:
                        continue
                    dl_loc_path = Path(dt.download_location)
                    if any(_is_path_under(dl_loc_path, root) for root in adopt_roots):
                        dl_path, move_path = self.torrent_paths(ator_row)
                        is_seeding = dt.state == "Seeding" and dt.is_finished
                        rec = ManagedTorrentRecord(
                            btih=btih,
                            name=ator_row.name or dt.name,
                            group=ator_row.group,
                            source=ator_row.source,
                            torrent_path=ator_row.local_torrent_path or "",
                            download_path=str(dl_path) if is_seeding else dt.download_location,
                            move_completed_path=str(move_path),
                            data_size_gb=ator_row.data_size_gb or (dt.total_size_bytes / (1024**3)),
                            status="seeding" if is_seeding else "downloading",
                            added_at=now - max(0, dt.active_time_seconds),
                            first_seen_at=now,
                            last_seen_at=now,
                            last_progress_at=now,
                            completed_at=(now - dt.seeding_time_seconds) if is_seeding else None,
                            last_progress_pct=dt.progress,
                            last_done_bytes=dt.total_done_bytes,
                            last_size_bytes=dt.total_size_bytes,
                            last_ratio=dt.ratio,
                            last_seeding_time_seconds=dt.seeding_time_seconds,
                            last_deluge_state=dt.state,
                            ator_danger=ator_row.danger,
                            ator_live_seeders=ator_row.live_seeders,
                            ator_live_leechers=ator_row.live_leechers,
                            ator_trend=ator_row.trend,
                            ator_anna_score=ator_row.anna_score,
                        )
                        self.state.torrents[btih] = rec
                        self.state.add_event(
                            "info",
                            "adopt",
                            f"Adopted existing Deluge torrent {rec.name} ({dt.state})",
                            btih=btih,
                        )

            # Update existing managed records
            for btih, rec in list(self.state.torrents.items()):
                ator_row = self.ator.by_btih.get(btih)
                if ator_row:
                    rec.ator_danger = ator_row.danger
                    rec.ator_live_seeders = ator_row.live_seeders
                    rec.ator_live_leechers = ator_row.live_leechers
                    rec.ator_trend = ator_row.trend
                    rec.ator_anna_score = ator_row.anna_score
                    if ator_row.local_torrent_path and not rec.torrent_path:
                        rec.torrent_path = ator_row.local_torrent_path

                dt = deluge_torrents.get(btih)
                if dt is None:
                    if rec.status in ("downloading", "seeding"):
                        # If we just added in dry-run, keep simulated state; otherwise external removal
                        if not self.config.dry_run:
                            prev_status = rec.status
                            rec.status = "removed_externally"
                            rec.removed_at = now
                            rec.removal_reason = f"disappeared_from_deluge (was {prev_status})"
                            self.state.add_event(
                                "warning",
                                "external_remove",
                                f"Torrent disappeared from Deluge externally: {rec.name} (was {prev_status})",
                                btih=btih,
                            )
                    continue

                if rec.first_seen_at is None:
                    rec.first_seen_at = now
                rec.last_seen_at = now
                rec.last_deluge_state = dt.state
                rec.last_ratio = dt.ratio if dt.ratio != float("inf") else 9999.0
                rec.last_seeding_time_seconds = dt.seeding_time_seconds
                if dt.total_size_bytes > 0:
                    rec.last_size_bytes = dt.total_size_bytes

                # Transition to Seeding (completed)
                if dt.state == "Seeding" and dt.is_finished:
                    if rec.status != "seeding":
                        rec.status = "seeding"
                        if rec.completed_at is None:
                            rec.completed_at = now
                            self.state.stats["total_completed"] += 1
                            completed_bytes = dt.total_size_bytes or int(rec.data_size_gb * (1024**3))
                            self.state.stats["total_bytes_completed"] += completed_bytes
                            completed_now.append(btih)
                            self.state.add_event(
                                "success",
                                "complete",
                                f"Completed download: {rec.name} ({rec.data_size_gb:.2f} GB)",
                                btih=btih,
                                details={"source": rec.source, "size_gb": rec.data_size_gb},
                            )
                    rec.stalled_since = None
                    rec.last_progress_at = now
                    rec.last_progress_pct = 100.0
                    rec.last_done_bytes = max(rec.last_done_bytes, dt.total_done_bytes)
                    continue

                # Still downloading / checking / moving / error / paused / queued
                if rec.status not in ("downloading", "seeding"):
                    rec.status = "downloading"

                if dt.state in TRANSITIONAL_STATES:
                    # Checking, Allocating, or Moving: never treat as stalled
                    rec.last_progress_at = now
                    rec.stalled_since = None
                elif dt.state == "Downloading":
                    made_progress = (
                        dt.download_rate_bps >= self.config.min_download_speed_bps
                        or dt.progress > rec.last_progress_pct + 1e-4
                        or dt.total_done_bytes > rec.last_done_bytes
                    )
                    if made_progress:
                        rec.last_progress_at = now
                        rec.stalled_since = None
                    elif rec.stalled_since is None:
                        rec.stalled_since = now
                elif dt.state == "Error":
                    if rec.stalled_since is None:
                        rec.stalled_since = now
                elif dt.state in ("Paused", "Queued"):
                    # Don't penalize user-paused or Deluge-queued torrents
                    rec.last_progress_at = now
                    rec.stalled_since = None

                rec.last_progress_pct = max(rec.last_progress_pct, dt.progress)
                rec.last_done_bytes = max(rec.last_done_bytes, dt.total_done_bytes)

        return completed_now

    def _handle_seeding_evictions(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> list[str]:
        """Remove completed torrents that reached ratio/time seeding limits (NEVER deleting data)."""
        if self.state.deluge_paused:
            return []
        removed: list[str] = []
        cfg = self.config

        seeding_candidates: list[tuple[ManagedTorrentRecord, DelugeTorrent, int]] = []
        with self.state.lock():
            for btih, dt in deluge_torrents.items():
                rec = self.state.torrents.get(btih)
                if not rec or rec.pinned:
                    continue
                if dt.state != "Seeding" or not dt.is_finished:
                    continue
                # Guard: if move_completed hasn't happened yet and seeding_time < 60s, wait
                if (
                    rec.download_path
                    and rec.move_completed_path
                    and Path(rec.download_path).resolve(strict=False)
                    != Path(rec.move_completed_path).resolve(strict=False)
                    and dt.download_location
                    and Path(dt.download_location).resolve(strict=False)
                    == Path(rec.download_path).resolve(strict=False)
                    and dt.seeding_time_seconds < 60
                ):
                    continue

                elapsed_since_complete = int(now - rec.completed_at) if rec.completed_at else 0
                eff_seed_sec = max(dt.seeding_time_seconds, elapsed_since_complete)
                seeding_candidates.append((rec, dt, eff_seed_sec))

        to_remove: list[tuple[ManagedTorrentRecord, str]] = []
        remaining_seeding: list[tuple[ManagedTorrentRecord, DelugeTorrent, int]] = []

        ratio_enabled = cfg.seed_max_ratio > 0
        time_enabled = cfg.seed_max_time_hours > 0

        for rec, dt, eff_seed_sec in seeding_candidates:
            # Preferentially keep dead/critical torrents seeding regardless of normal ratio/time limits
            if cfg.prefer_rescue_seeding and rec.ator_danger in RESCUE_DANGER_LEVELS:
                remaining_seeding.append((rec, dt, eff_seed_sec))
                continue

            ratio_hit = ratio_enabled and dt.ratio >= cfg.seed_max_ratio
            time_hit = time_enabled and eff_seed_sec >= (cfg.seed_max_time_hours * 3600.0)

            should_remove = False
            reason = ""
            if ratio_enabled and time_enabled:
                if cfg.seed_limit_mode == "either":
                    if ratio_hit:
                        should_remove = True
                        reason = f"seed_ratio_reached ({dt.ratio:.2f} >= {cfg.seed_max_ratio:.2f})"
                    elif time_hit:
                        should_remove = True
                        reason = (
                            f"seed_time_reached ({eff_seed_sec / 3600:.1f}h >= {cfg.seed_max_time_hours:.1f}h)"
                        )
                else:  # "both"
                    if ratio_hit and time_hit:
                        should_remove = True
                        reason = (
                            f"seed_ratio_and_time_reached (ratio={dt.ratio:.2f}, time={eff_seed_sec / 3600:.1f}h)"
                        )
            elif ratio_hit:
                should_remove = True
                reason = f"seed_ratio_reached ({dt.ratio:.2f} >= {cfg.seed_max_ratio:.2f})"
            elif time_hit:
                should_remove = True
                reason = (
                    f"seed_time_reached ({eff_seed_sec / 3600:.1f}h >= {cfg.seed_max_time_hours:.1f}h)"
                )

            if should_remove:
                to_remove.append((rec, reason))
            else:
                remaining_seeding.append((rec, dt, eff_seed_sec))

        # Enforce max_seeding_torrents cap if configured
        if cfg.max_seeding_torrents > 0 and len(remaining_seeding) > cfg.max_seeding_torrents:
            excess = len(remaining_seeding) - cfg.max_seeding_torrents
            # When prefer_rescue_seeding is enabled, evict healthy/endangered first, then critical, dead last
            if cfg.prefer_rescue_seeding:
                remaining_seeding.sort(
                    key=lambda item: (
                        -_seed_keep_priority(item[0].ator_danger, item[0].ator_live_seeders),
                        -item[2],
                        -item[1].ratio,
                    )
                )
            else:
                remaining_seeding.sort(key=lambda item: (-item[2], -item[1].ratio))
            for rec, dt, eff_seed_sec in remaining_seeding[:excess]:
                to_remove.append(
                    (
                        rec,
                        f"max_seeding_cap ({len(remaining_seeding)} > {cfg.max_seeding_torrents}, {rec.ator_danger}, seeded {eff_seed_sec / 3600:.1f}h, ratio {dt.ratio:.2f})",
                    )
                )

        for rec, reason in to_remove:
            try:
                # CRITICAL: NEVER remove_data for completed torrents!
                self.deluge.remove_torrent(rec.btih, remove_data=False)
            except DelugeError as exc:
                log.error("Failed removing seeded torrent %s: %s", rec.btih, exc)
                self.state.add_event(
                    "error",
                    "remove_seeded",
                    f"Failed removing seeded torrent {rec.name}: {exc}",
                    btih=rec.btih,
                )
                continue

            with self.state.lock():
                rec.status = "completed_removed"
                rec.rescue_seeding = False
                rec.removed_at = now
                rec.removal_reason = reason
                self.state.stats["total_removed_seeded"] += 1
                self.state.add_event(
                    "info",
                    "remove_seeded",
                    f"Removed completed torrent (data kept): {rec.name} — {reason}",
                    btih=rec.btih,
                    details={"reason": reason},
                )
            removed.append(rec.btih)

        return removed

    def _handle_stall_evictions(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> list[str]:
        """Remove stalled or errored downloads and apply exponential retry cooldown."""
        if self.state.deluge_paused:
            return []
        removed: list[str] = []
        cfg = self.config

        to_remove: list[tuple[ManagedTorrentRecord, DelugeTorrent, str]] = []
        with self.state.lock():
            for btih, dt in deluge_torrents.items():
                rec = self.state.torrents.get(btih)
                if not rec or rec.pinned:
                    continue
                if dt.state in TRANSITIONAL_STATES or dt.state in ("Seeding", "Paused", "Queued"):
                    continue

                if dt.state == "Error":
                    err_for = now - (rec.stalled_since or now)
                    if err_for >= cfg.error_timeout_seconds:
                        to_remove.append(
                            (
                                rec,
                                dt,
                                f"deluge_error_state ({int(err_for)}s, tracker: {dt.tracker_status})",
                            )
                        )
                    continue

                if dt.state != "Downloading":
                    continue

                age = now - rec.added_at
                if age < cfg.startup_grace_seconds:
                    continue

                if rec.stalled_since is None:
                    continue

                stalled_for = now - rec.last_progress_at
                threshold = (
                    cfg.zero_progress_stall_seconds
                    if dt.progress <= 0.01
                    else cfg.stall_timeout_seconds
                )
                if stalled_for >= threshold:
                    reason = (
                        f"stalled {int(stalled_for // 60)}m at {dt.progress:.2f}% "
                        f"(speed {dt.download_rate_bps / 1024:.1f} KiB/s, seeds {dt.num_seeds}/{dt.total_seeds})"
                    )
                    to_remove.append((rec, dt, reason))

        for rec, dt, reason in to_remove:
            # Never delete data for a rescue-seed attempt (e.g., if existing files failed hash check)
            if rec.rescue_seeding:
                try:
                    self.deluge.remove_torrent(rec.btih, remove_data=False)
                except DelugeError as exc:
                    log.error("Failed removing rescue-seed torrent %s: %s", rec.btih, exc)
                    continue
                with self.state.lock():
                    rec.status = "completed_on_disk"
                    rec.rescue_seeding = False
                    rec.removed_at = now
                    rec.removal_reason = f"rescue_seed_incomplete ({reason})"
                    rec.rescue_cooldown_until = now + 24.0 * 3600.0
                    rec.stalled_since = None
                    self.state.add_event(
                        "warning",
                        "rescue_seed",
                        f"Paused rescue seed (files incomplete on disk, data kept, 24h cooldown): {rec.name} — {reason}",
                        btih=rec.btih,
                    )
                removed.append(rec.btih)
                continue

            zero_bytes = _has_zero_bytes_downloaded(dt, rec)
            delete_data = cfg.remove_stalled_data or (cfg.remove_zero_byte_data and zero_bytes)
            try:
                self.deluge.remove_torrent(rec.btih, remove_data=delete_data)
            except DelugeError as exc:
                log.error("Failed removing stalled torrent %s: %s", rec.btih, exc)
                self.state.add_event(
                    "error",
                    "remove_stalled",
                    f"Failed removing stalled torrent {rec.name}: {exc}",
                    btih=rec.btih,
                )
                continue

            with self.state.lock():
                rec.retry_count += 1
                rec.removed_at = now
                rec.removal_reason = reason
                rec.stalled_since = None
                rec.partial_data_kept = (not delete_data) and (
                    rec.last_progress_pct > 0.0 or rec.last_done_bytes > 0
                )
                self.state.stats["total_removed_stalled"] += 1

                if rec.retry_count >= cfg.max_retries:
                    rec.status = "abandoned"
                    rec.cooldown_until = None
                    status_msg = f"abandoned after {rec.retry_count} attempts"
                else:
                    backoff_mult = 2 ** min(rec.retry_count - 1, 4)
                    cooldown_hours = min(cfg.retry_cooldown_hours * backoff_mult, 24.0 * 7)
                    rec.status = "stalled_cooldown"
                    rec.cooldown_until = now + cooldown_hours * 3600.0
                    status_msg = f"cooldown {cooldown_hours:.1f}h (attempt {rec.retry_count}/{cfg.max_retries})"

                if delete_data and not cfg.remove_stalled_data:
                    data_note = "data deleted (0 B downloaded)"
                elif delete_data:
                    data_note = "partial data deleted"
                else:
                    data_note = "partial data kept"
                self.state.add_event(
                    "warning",
                    "remove_stalled",
                    f"Removed stalled torrent ({data_note}, {status_msg}): {rec.name} — {reason}",
                    btih=rec.btih,
                    details={
                        "reason": reason,
                        "retry_count": rec.retry_count,
                        "remove_data": delete_data,
                        "zero_bytes_downloaded": zero_bytes,
                    },
                )
            removed.append(rec.btih)

        return removed

    def _cached_root_name(self, torrent_path: str) -> str | None:
        if torrent_path not in self._root_name_cache:
            self._root_name_cache[torrent_path] = read_torrent_root_name(torrent_path)
        return self._root_name_cache[torrent_path]

    def _find_rescue_seed_candidates(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> list[tuple[ATorTorrent, Path]]:
        """Find local completed dead/critical torrents not currently active in Deluge."""
        found: dict[str, tuple[ATorTorrent, Path]] = {}

        # Pass A: Previously completed records in state.json (completed_removed / completed_on_disk)
        with self.state.lock():
            state_items = list(self.state.torrents.items())
        for btih, rec in state_items:
            if btih in deluge_torrents:
                continue
            if rec.status not in ("completed_removed", "completed_on_disk"):
                continue
            if rec.rescue_cooldown_until is not None and now < rec.rescue_cooldown_until:
                continue
            ator_row = self.ator.by_btih.get(btih)
            if not ator_row or ator_row.obsolete or not ator_row.local_torrent_path:
                continue
            if ator_row.danger not in RESCUE_DANGER_LEVELS:
                continue
            move_dir = (
                Path(rec.move_completed_path)
                if rec.move_completed_path
                else (Path(self.config.effective_completed_root) / ator_row.group / ator_row.source)
            )
            root_name = self._cached_root_name(ator_row.local_torrent_path)
            if root_name and (move_dir / root_name).exists():
                found[btih] = (ator_row, move_dir)

        # Pass B: Discover completed dead/critical seeds on disk under completed_root (+ extra_completed_dirs)
        # even if they were downloaded before torrent_mgr tracked them in state.json.
        scan_roots: list[str] = []
        seen_roots: set[Path] = set()
        for root_str in [self.config.effective_completed_root, *self.config.extra_completed_dirs]:
            if not root_str:
                continue
            resolved = Path(root_str).resolve(strict=False)
            if resolved in seen_roots:
                continue
            seen_roots.add(resolved)
            scan_roots.append(root_str)
        by_group_source: dict[tuple[str, str], list[ATorTorrent]] | None = None
        for root_str in scan_roots:
            if not root_str:
                continue
            root_path = Path(root_str)
            if not root_path.is_dir():
                continue
            if by_group_source is None:
                by_group_source = {}
                for row in self.ator.rows:
                    if (
                        row.obsolete
                        or not row.local_torrent_path
                        or row.danger not in RESCUE_DANGER_LEVELS
                        or row.btih in deluge_torrents
                        or row.btih in found
                    ):
                        continue
                    rec = self.state.get_record(row.btih)
                    if rec and rec.rescue_cooldown_until is not None and now < rec.rescue_cooldown_until:
                        continue
                    # Don't treat an actively stalled/manual_removed torrent as completed unless verified below
                    by_group_source.setdefault((row.group, row.source), []).append(row)

            for (group, source), candidates in by_group_source.items():
                move_dir = root_path / group / source
                if not move_dir.is_dir():
                    continue
                try:
                    entries = set(os.listdir(move_dir)) - {"dl"}
                except OSError:
                    continue
                if not entries:
                    continue
                for row in candidates:
                    if row.btih in found or not row.local_torrent_path:
                        continue
                    stem = row.name[:-8] if row.name.endswith(".torrent") else row.name
                    if stem in entries:
                        found[row.btih] = (row, move_dir)
                        continue
                    root_name = self._cached_root_name(row.local_torrent_path)
                    if root_name and root_name in entries:
                        found[row.btih] = (row, move_dir)

        ranked = list(found.values())
        ranked.sort(
            key=lambda item: (
                0 if item[0].danger == "dead" else 1,
                max(0, item[0].live_seeders),
                -max(0, item[0].live_leechers),
                TREND_BONUS.get(item[0].trend, 0.0),
                item[0].btih,
            )
        )
        return ranked

    def _handle_rescue_seeding(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> tuple[list[str], list[str]]:
        """Preferentially resume seeding completed local dead/critical torrents.

        Returns (resumed_btihs, preempted_lower_priority_btihs).
        """
        cfg = self.config
        if not cfg.prefer_rescue_seeding:
            self._last_rescue_eligible_count = 0
            return [], []

        candidates = self._find_rescue_seed_candidates(deluge_torrents, now)
        self._last_rescue_eligible_count = len(candidates)

        if self.state.paused or self.state.deluge_paused or not candidates:
            return [], []

        # Avoid disk I/O thrash if rescue seeds are already hash-checking
        checking_rescue = 0
        current_seeding_like = 0
        evictable_seeding: list[tuple[int, int, float, ManagedTorrentRecord, DelugeTorrent]] = []
        with self.state.lock():
            for btih, dt in deluge_torrents.items():
                rec = self.state.torrents.get(btih)
                if not rec:
                    continue
                if rec.rescue_seeding and dt.state in ("Checking", "Allocating"):
                    checking_rescue += 1
                if dt.state == "Seeding" or (rec.rescue_seeding and dt.state in ACTIVE_DOWNLOAD_STATES):
                    current_seeding_like += 1
                if dt.state == "Seeding" and dt.is_finished and not rec.pinned:
                    prio = _seed_keep_priority(rec.ator_danger, rec.ator_live_seeders)
                    eff_seed = max(
                        dt.seeding_time_seconds,
                        int(now - rec.completed_at) if rec.completed_at else 0,
                    )
                    evictable_seeding.append((prio, eff_seed, dt.ratio, rec, dt))

        if checking_rescue >= cfg.max_rescue_adds_per_cycle:
            return [], []

        max_add = cfg.max_rescue_adds_per_cycle - checking_rescue
        preempted: list[str] = []

        if cfg.max_seeding_torrents > 0:
            free_slots = max(0, cfg.max_seeding_torrents - current_seeding_like)
            needed = min(max_add, len(candidates)) - free_slots
            if needed > 0 and evictable_seeding:
                # Evict strictly lower-priority (higher priority number) seeding torrents first
                evictable_seeding.sort(key=lambda x: (-x[0], -x[1], -x[2]))
                cand_idx = free_slots
                for prio, eff_seed, ratio, rec, _dt in evictable_seeding:
                    if needed <= 0 or cand_idx >= len(candidates):
                        break
                    cand_row = candidates[cand_idx][0]
                    cand_prio = _seed_keep_priority(cand_row.danger, cand_row.live_seeders)
                    if prio <= cand_prio:
                        # No remaining active seed has strictly worse priority than this rescue candidate
                        break
                    try:
                        # NEVER delete completed data!
                        self.deluge.remove_torrent(rec.btih, remove_data=False)
                    except DelugeError as exc:
                        log.error("Failed preempting seeded torrent %s for rescue: %s", rec.btih, exc)
                        continue
                    reason = (
                        f"preempted_for_rescue_seed ({rec.ator_danger} displaced by "
                        f"{cand_row.danger} {cand_row.live_seeders}s/{cand_row.live_leechers}l)"
                    )
                    with self.state.lock():
                        rec.status = "completed_removed"
                        rec.rescue_seeding = False
                        rec.removed_at = now
                        rec.removal_reason = reason
                        self.state.stats["total_removed_seeded"] += 1
                        self.state.add_event(
                            "info",
                            "remove_seeded",
                            f"Preempted seeding torrent (data kept) for dead/critical rescue: {rec.name} — {reason}",
                            btih=rec.btih,
                        )
                    preempted.append(rec.btih)
                    free_slots += 1
                    needed -= 1
                    cand_idx += 1
            slots = min(max_add, free_slots)
        else:
            slots = max_add

        resumed: list[str] = []
        for cand, move_dir in candidates[:slots]:
            if not cand.local_torrent_path:
                continue
            try:
                # Point BOTH -p and -m at move_dir so Deluge verifies existing completed files and seeds immediately
                res = self.deluge.add_torrent(cand.local_torrent_path, move_dir, move_dir)
            except DelugeError as exc:
                log.error("Failed to resume rescue seed %s: %s", cand.name, exc)
                self.state.add_event(
                    "error",
                    "rescue_seed",
                    f"Failed resuming rescue seed {cand.name}: {exc}",
                    btih=cand.btih,
                )
                continue

            with self.state.lock():
                existing = self.state.torrents.get(cand.btih)
                completed_at = existing.completed_at if (existing and existing.completed_at) else now
                rec = ManagedTorrentRecord(
                    btih=cand.btih,
                    name=cand.name,
                    group=cand.group,
                    source=cand.source,
                    torrent_path=cand.local_torrent_path,
                    download_path=str(move_dir),
                    move_completed_path=str(move_dir),
                    data_size_gb=cand.data_size_gb,
                    status="seeding",
                    pinned=existing.pinned if existing else False,
                    rescue_seeding=True,
                    added_at=now,
                    last_progress_at=now,
                    completed_at=completed_at,
                    last_progress_pct=100.0,
                    last_done_bytes=existing.last_done_bytes if existing else int(cand.data_size_gb * (1024**3)),
                    last_size_bytes=existing.last_size_bytes if existing else int(cand.data_size_gb * (1024**3)),
                    retry_count=existing.retry_count if existing else 0,
                    ator_danger=cand.danger,
                    ator_live_seeders=cand.live_seeders,
                    ator_live_leechers=cand.live_leechers,
                    ator_trend=cand.trend,
                    ator_anna_score=cand.anna_score,
                )
                self.state.torrents[cand.btih] = rec
                self.state.stats["total_rescue_resumed"] += 1
                prefix = "[DRY RUN] " if cfg.dry_run else ""
                suffix = " (already in Deluge)" if res == "already_exists" else ""
                self.state.add_event(
                    "success",
                    "rescue_seed",
                    f"{prefix}Resumed seeding {cand.danger} torrent ({cand.live_seeders}s/{cand.live_leechers}l, {cand.data_size_gb:.2f} GB): {cand.name} from {move_dir}{suffix}",
                    btih=cand.btih,
                    details={"move_completed_path": str(move_dir), "danger": cand.danger},
                )
            resumed.append(cand.btih)

        return resumed, preempted

    @staticmethod
    def _existing_ancestor(path: Path) -> Path:
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return probe

    @staticmethod
    def _is_same_filesystem(path_a: Path, path_b: Path) -> bool:
        if path_a.resolve(strict=False) == path_b.resolve(strict=False):
            return True
        try:
            return os.stat(path_a).st_dev == os.stat(path_b).st_dev
        except OSError:
            return False

    def _compute_disk_info(self, deluge_torrents: dict[str, DelugeTorrent]) -> dict[str, Any]:
        """Inspect free space on download_root and completed_root, accounting for in-flight downloads."""
        dl_target = Path(self.config.effective_download_root)
        comp_target = Path(self.config.effective_completed_root)
        dl_probe = self._existing_ancestor(dl_target)
        comp_probe = self._existing_ancestor(comp_target)
        same_fs = (not self.config.has_separate_download_root) or self._is_same_filesystem(
            dl_probe, comp_probe
        )

        # On a shared filesystem, already-downloaded bytes are already on disk so only remaining bytes
        # need to be reserved. When download_root and completed_root are on different filesystems, the
        # download disk reserves remaining bytes while the completed disk reserves full in-flight sizes
        # (including cross-filesystem Moving torrents that have not yet finished relocating).
        dl_in_flight_bytes = 0.0
        comp_in_flight_bytes = 0.0
        comp_root_resolved = comp_target.resolve(strict=False)

        with self.state.lock():
            for btih, dt in deluge_torrents.items():
                rec = self.state.torrents.get(btih)
                if rec and rec.rescue_seeding:
                    continue

                if dt.state in ACTIVE_DOWNLOAD_STATES:
                    if dt.total_size_bytes > 0:
                        rem_bytes = float(max(0, dt.total_size_bytes - dt.total_done_bytes))
                        full_bytes = float(dt.total_size_bytes)
                    elif rec and rec.data_size_gb > 0:
                        full_bytes = rec.data_size_gb * (1024**3)
                        rem_frac = max(0.0, 1.0 - (dt.progress / 100.0))
                        rem_bytes = full_bytes * rem_frac
                    else:
                        rem_bytes = 0.0
                        full_bytes = 0.0

                    dl_in_flight_bytes += rem_bytes
                    comp_in_flight_bytes += rem_bytes if same_fs else full_bytes
                elif not same_fs and dt.state == "Moving" and rec is not None:
                    already_at_completed = bool(
                        dt.download_location
                        and _is_path_under(Path(dt.download_location), comp_root_resolved)
                    )
                    if not already_at_completed:
                        if dt.total_size_bytes > 0:
                            comp_in_flight_bytes += float(dt.total_size_bytes)
                        elif rec.data_size_gb > 0:
                            comp_in_flight_bytes += rec.data_size_gb * (1024**3)

        dl_in_flight_gb = dl_in_flight_bytes / (1024**3)
        comp_in_flight_gb = comp_in_flight_bytes / (1024**3)
        reserve_gb = self.config.min_free_disk_gb

        def _probe_disk(root: Path, probe: Path, in_flight_gb: float) -> dict[str, Any]:
            try:
                usage = shutil.disk_usage(probe)
                total_gb = usage.total / (1024**3)
                used_gb = usage.used / (1024**3)
                free_gb = usage.free / (1024**3)
                ok = True
                err = None
            except OSError as exc:
                total_gb = used_gb = free_gb = 0.0
                ok = False
                err = str(exc)
            budget_gb = max(0.0, free_gb - in_flight_gb - reserve_gb) if ok else 0.0
            return {
                "root": str(root),
                "checked_path": str(probe),
                "ok": ok,
                "error": err,
                "total_gb": round(total_gb, 2),
                "used_gb": round(used_gb, 2),
                "free_gb": round(free_gb, 2),
                "in_flight_gb": round(in_flight_gb, 2),
                "min_free_disk_gb": round(reserve_gb, 2),
                "available_budget_gb": round(budget_gb, 2),
            }

        if same_fs:
            comp_info = _probe_disk(comp_target, comp_probe, comp_in_flight_gb)
            dl_info = {
                **comp_info,
                "root": str(dl_target),
                "checked_path": str(dl_probe),
            }
            limiting = "shared"
            primary = comp_info
            overall_ok = comp_info["ok"]
            overall_err = comp_info["error"]
            avail_budget_gb = comp_info["available_budget_gb"]
        else:
            dl_info = _probe_disk(dl_target, dl_probe, dl_in_flight_gb)
            comp_info = _probe_disk(comp_target, comp_probe, comp_in_flight_gb)
            overall_ok = dl_info["ok"] and comp_info["ok"]
            errors: list[str] = []
            if not dl_info["ok"]:
                errors.append(f"download ({dl_probe}): {dl_info['error']}")
            if not comp_info["ok"]:
                errors.append(f"completed ({comp_probe}): {comp_info['error']}")
            overall_err = "; ".join(errors) if errors else None

            if not dl_info["ok"] and comp_info["ok"]:
                limiting = "download"
                primary = dl_info
            elif dl_info["ok"] and not comp_info["ok"]:
                limiting = "completed"
                primary = comp_info
            elif dl_info["available_budget_gb"] <= comp_info["available_budget_gb"]:
                limiting = "download"
                primary = dl_info
            else:
                limiting = "completed"
                primary = comp_info
            avail_budget_gb = (
                min(dl_info["available_budget_gb"], comp_info["available_budget_gb"])
                if overall_ok
                else 0.0
            )

        return {
            "checked_path": primary["checked_path"],
            "dest_base": str(comp_target),
            "download_root": str(dl_target),
            "completed_root": str(comp_target),
            "separate_download_root": self.config.has_separate_download_root,
            "same_filesystem": same_fs,
            "limiting_disk": limiting,
            "ok": overall_ok,
            "error": overall_err,
            "total_gb": primary["total_gb"],
            "used_gb": primary["used_gb"],
            "free_gb": primary["free_gb"],
            "in_flight_remaining_gb": round(dl_in_flight_gb, 2),
            "in_flight_completed_gb": round(comp_in_flight_gb, 2),
            "min_free_disk_gb": round(reserve_gb, 2),
            "available_budget_gb": round(avail_budget_gb, 2),
            "download": dl_info,
            "completed": comp_info,
        }

    def _handle_dynamic_adds(
        self,
        deluge_torrents: dict[str, DelugeTorrent],
        disk_info: dict[str, Any],
        now: float,
    ) -> tuple[list[str], list[str], str]:
        """Decide how many torrents to add based on dynamic concurrency + speed, then add them."""
        cfg = self.config
        if self.state.deluge_paused and self.state.paused:
            return [], [], "Paused by user (Deluge & manager paused)"
        if self.state.deluge_paused:
            return [], [], "Deluge paused by user"
        if self.state.paused:
            return [], [], "Paused by user"

        if not disk_info.get("ok"):
            return [], [], f"Disk check failed: {disk_info.get('error')}"

        same_fs = bool(disk_info.get("same_filesystem", True))
        dl_disk = disk_info.get("download") or {}
        comp_disk = disk_info.get("completed") or {}
        budget_gb = float(disk_info.get("available_budget_gb", 0.0))
        dl_budget_gb = float(dl_disk.get("available_budget_gb", budget_gb))
        comp_budget_gb = float(comp_disk.get("available_budget_gb", budget_gb))

        managed_active_dl = 0
        managed_queued = 0
        with self.state.lock():
            for btih, dt in deluge_torrents.items():
                rec = self.state.torrents.get(btih)
                if not rec or rec.rescue_seeding:
                    continue
                if dt.state in ACTIVE_DOWNLOAD_STATES:
                    managed_active_dl += 1
                if dt.state == "Queued":
                    managed_queued += 1

        avg_dl_bps = (
            sum(self._recent_dl_rates) / len(self._recent_dl_rates)
            if self._recent_dl_rates
            else 0.0
        )
        target_bps = cfg.target_download_speed_mbps * 1024 * 1024

        desired_adds = 0
        note = ""
        if managed_active_dl < cfg.min_concurrent_downloads:
            desired_adds = min(
                cfg.max_adds_per_cycle, cfg.min_concurrent_downloads - managed_active_dl
            )
            note = (
                f"Filling minimum concurrency ({managed_active_dl}/{cfg.min_concurrent_downloads})"
            )
        elif managed_active_dl >= cfg.max_concurrent_downloads:
            note = f"At max concurrency ({managed_active_dl}/{cfg.max_concurrent_downloads})"
        elif managed_queued > 0:
            note = (
                f"Holding ({managed_queued} torrents Queued by Deluge — raise Deluge max_active_downloading to scale higher)"
            )
        elif avg_dl_bps >= target_bps:
            note = (
                f"Target speed met ({avg_dl_bps / (1024**2):.2f} >= {cfg.target_download_speed_mbps:.1f} MiB/s)"
            )
        elif (now - self.state.last_add_at) < cfg.scale_up_cooldown_seconds:
            rem = int(cfg.scale_up_cooldown_seconds - (now - self.state.last_add_at))
            note = (
                f"Below target speed ({avg_dl_bps / (1024**2):.2f}/{cfg.target_download_speed_mbps:.1f} MiB/s); "
                f"scale-up cooldown {rem}s"
            )
        else:
            desired_adds = min(
                cfg.max_adds_per_cycle, cfg.max_concurrent_downloads - managed_active_dl
            )
            note = (
                f"Scaling up: speed {avg_dl_bps / (1024**2):.2f} < {cfg.target_download_speed_mbps:.1f} MiB/s "
                f"({managed_active_dl}/{cfg.max_concurrent_downloads})"
            )

        if desired_adds <= 0:
            return [], [], note

        if budget_gb <= 0:
            if same_fs:
                return (
                    [],
                    [],
                    f"Disk budget exhausted (free {disk_info['free_gb']:.1f} GB, in-flight {disk_info['in_flight_remaining_gb']:.1f} GB, reserve {cfg.min_free_disk_gb:.1f} GB)",
                )
            return (
                [],
                [],
                f"Disk budget exhausted [{disk_info.get('limiting_disk', 'disk')}] "
                f"(dl free {dl_disk.get('free_gb', 0.0):.1f} GB / in-flight {dl_disk.get('in_flight_gb', 0.0):.1f} GB, "
                f"completed free {comp_disk.get('free_gb', 0.0):.1f} GB / in-flight {comp_disk.get('in_flight_gb', 0.0):.1f} GB, "
                f"reserve {cfg.min_free_disk_gb:.1f} GB)",
            )

        excluded = self._excluded_btihs(deluge_torrents, now)
        partial_stalled = self._eligible_partial_stalled(deluge_torrents, now)
        candidates = self.ator.get_candidates(
            excluded_btihs=excluded,
            max_size_gb=budget_gb if same_fs else dl_budget_gb,
            max_total_size_gb=None if same_fs else comp_budget_gb,
            partial_stalled=partial_stalled,
        )
        if not candidates:
            if same_fs:
                return [], [], f"No eligible ATor candidates fit remaining budget ({budget_gb:.1f} GB)"
            return (
                [],
                [],
                f"No eligible ATor candidates fit remaining budget (dl {dl_budget_gb:.1f} GB, completed {comp_budget_gb:.1f} GB)",
            )

        added: list[str] = []
        skipped_disk: list[str] = []

        for cand in candidates:
            if len(added) >= desired_adds:
                break
            done_gb = partial_stalled[cand.btih][1] if cand.btih in partial_stalled else 0.0
            needed_dl_gb = max(0.0, cand.data_size_gb - done_gb)
            if same_fs:
                if needed_dl_gb > budget_gb:
                    continue
            else:
                if needed_dl_gb > dl_budget_gb or cand.data_size_gb > comp_budget_gb:
                    continue

            dl_path, move_path = self.torrent_paths(cand)

            # Check if completed data already exists in move_completed_path
            if cfg.check_completed_on_disk and cand.local_torrent_path:
                root_name = read_torrent_root_name(cand.local_torrent_path)
                if root_name and (move_path / root_name).exists():
                    with self.state.lock():
                        self.state.torrents[cand.btih] = ManagedTorrentRecord(
                            btih=cand.btih,
                            name=cand.name,
                            group=cand.group,
                            source=cand.source,
                            torrent_path=cand.local_torrent_path,
                            download_path=str(dl_path),
                            move_completed_path=str(move_path),
                            data_size_gb=cand.data_size_gb,
                            status="completed_on_disk",
                            completed_at=now,
                            ator_danger=cand.danger,
                            ator_live_seeders=cand.live_seeders,
                            ator_live_leechers=cand.live_leechers,
                            ator_trend=cand.trend,
                            ator_anna_score=cand.anna_score,
                        )
                        self.state.stats["total_skipped_on_disk"] += 1
                        self.state.add_event(
                            "info",
                            "skip_on_disk",
                            f"Already present in completed dir, skipping: {cand.name} ({move_path / root_name})",
                            btih=cand.btih,
                        )
                    skipped_disk.append(cand.btih)
                    continue

            ok = self._add_candidate(cand, dl_path, move_path, now)
            if ok:
                added.append(cand.btih)
                if same_fs:
                    budget_gb = max(0.0, budget_gb - needed_dl_gb)
                else:
                    dl_budget_gb = max(0.0, dl_budget_gb - needed_dl_gb)
                    comp_budget_gb = max(0.0, comp_budget_gb - cand.data_size_gb)
                    budget_gb = min(dl_budget_gb, comp_budget_gb)

        return added, skipped_disk, note

    def _add_candidate(
        self, cand: ATorTorrent, dl_path: Path, move_path: Path, now: float
    ) -> bool:
        if not cand.local_torrent_path:
            return False
        try:
            res = self.deluge.add_torrent(cand.local_torrent_path, dl_path, move_path)
        except DelugeError as exc:
            log.error("Failed to add torrent %s: %s", cand.name, exc)
            self.state.add_event(
                "error",
                "add",
                f"Failed to add {cand.name}: {exc}",
                btih=cand.btih,
            )
            return False

        with self.state.lock():
            existing = self.state.torrents.get(cand.btih)
            retry_count = existing.retry_count if existing else 0
            resuming_partial = bool(
                existing
                and _record_has_partial_data(existing)
                and (
                    not existing.download_path
                    or Path(existing.download_path).resolve(strict=False)
                    == dl_path.resolve(strict=False)
                )
            )
            rec = ManagedTorrentRecord(
                btih=cand.btih,
                name=cand.name,
                group=cand.group,
                source=cand.source,
                torrent_path=cand.local_torrent_path,
                download_path=str(dl_path),
                move_completed_path=str(move_path),
                data_size_gb=cand.data_size_gb,
                status="downloading",
                added_at=now,
                last_progress_at=now,
                retry_count=retry_count,
                last_progress_pct=existing.last_progress_pct if resuming_partial else 0.0,
                last_done_bytes=existing.last_done_bytes if resuming_partial else 0,
                last_size_bytes=existing.last_size_bytes if resuming_partial else 0,
                partial_data_kept=True if resuming_partial else None,
                ator_danger=cand.danger,
                ator_live_seeders=cand.live_seeders,
                ator_live_leechers=cand.live_leechers,
                ator_trend=cand.trend,
                ator_anna_score=cand.anna_score,
            )
            self.state.torrents[cand.btih] = rec
            self.state.last_add_at = now
            self.state.stats["total_added"] += 1
            prefix = "[DRY RUN] " if self.config.dry_run else ""
            resume_note = (
                f" (resuming {existing.last_progress_pct:.1f}%, retry #{retry_count + 1})"
                if resuming_partial and existing
                else ""
            )
            suffix = " (already in Deluge)" if res == "already_exists" else ""
            self.state.add_event(
                "success",
                "add",
                f"{prefix}Added {cand.name} [{cand.danger}, {cand.live_seeders}s/{cand.live_leechers}l, {cand.data_size_gb:.2f} GB]{resume_note}{suffix}",
                btih=cand.btih,
                details={
                    "group": cand.group,
                    "source": cand.source,
                    "download_path": str(dl_path),
                    "move_completed_path": str(move_path),
                    "torrent_path": cand.local_torrent_path,
                    "resuming_partial": resuming_partial,
                },
            )
        return True

    def torrent_paths(self, cand: ATorTorrent) -> tuple[Path, Path]:
        """Compute (-p download_path, -m move_completed_path) for the configured roots.

        When download_root and completed_root are distinct, downloads go directly to
        `<download_root>/<group>/<source>`. When they resolve to the same root, a
        trailing `/dl` subdirectory is appended so active downloads stay isolated from
        completed data.
        """
        completed_root = Path(self.config.effective_completed_root)
        download_root = Path(self.config.effective_download_root)
        move_path = completed_root / cand.group / cand.source
        if self.config.has_separate_download_root:
            dl_path = download_root / cand.group / cand.source
        else:
            dl_path = move_path / "dl"
        return dl_path, move_path

    def _excluded_btihs(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> set[str]:
        excluded: set[str] = set(deluge_torrents.keys())
        with self.state.lock():
            for btih, rec in self.state.torrents.items():
                if rec.status in INELIGIBLE_HISTORY_STATUSES:
                    excluded.add(btih)
                elif rec.status == "stalled_cooldown":
                    if rec.cooldown_until is None or now < rec.cooldown_until:
                        excluded.add(btih)
        return excluded

    def _eligible_partial_stalled(
        self, deluge_torrents: dict[str, DelugeTorrent], now: float
    ) -> dict[str, tuple[float, float]]:
        """Map btih -> (progress_pct, done_gb) for cooled-down stalled torrents with partial data."""
        partials: dict[str, tuple[float, float]] = {}
        with self.state.lock():
            for btih, rec in self.state.torrents.items():
                if btih in deluge_torrents:
                    continue
                if rec.status != "stalled_cooldown":
                    continue
                if rec.cooldown_until is not None and now < rec.cooldown_until:
                    continue
                if not _record_has_partial_data(rec):
                    continue
                ator_row = self.ator.by_btih.get(btih)
                if ator_row and rec.download_path:
                    cur_dl_path, _ = self.torrent_paths(ator_row)
                    if (
                        Path(rec.download_path).resolve(strict=False)
                        != cur_dl_path.resolve(strict=False)
                    ):
                        continue
                done_gb = rec.last_done_bytes / (1024**3)
                if done_gb <= 0.0 and rec.last_progress_pct > 0.0 and rec.data_size_gb > 0.0:
                    done_gb = rec.data_size_gb * (rec.last_progress_pct / 100.0)
                partials[btih] = (rec.last_progress_pct, done_gb)
        return partials

    # ---- Interactive Web UI / API controls ----

    def pause(self) -> None:
        with self.state.lock():
            self.state.paused = True
            self.state.add_event("info", "control", "Auto-adding paused via control API")
            self.state.save()

    def resume(self) -> None:
        with self.state.lock():
            self.state.paused = False
            self.state.add_event("info", "control", "Auto-adding resumed via control API")
            self.state.save()
        self.trigger_cycle()

    def pause_deluge(self) -> dict[str, Any]:
        """Pause all active torrents in Deluge and suspend auto-adding until resumed."""
        with self._cycle_lock:
            torrents = self.deluge.get_torrents()
            to_pause = [btih for btih, dt in torrents.items() if dt.state != "Paused"]
            paused_ids = self.deluge.pause_torrents(to_pause)
            paused_set = set(paused_ids)

            with self.state.lock():
                if self.state.deluge_paused:
                    existing = [
                        b for b in self.state.deluge_paused_btihs if b in torrents
                    ]
                    tracked = list(dict.fromkeys([*existing, *paused_ids]))
                else:
                    tracked = list(paused_ids)
                self.state.deluge_paused = True
                self.state.deluge_paused_btihs = tracked
                prefix = "[DRY RUN] " if self.config.dry_run else ""
                self.state.add_event(
                    "info",
                    "control",
                    f"{prefix}Paused Deluge ({len(paused_ids)} torrent(s) paused; auto-adding suspended)",
                    details={
                        "paused_count": len(paused_ids),
                        "total_torrents": len(torrents),
                    },
                )
                self.state.save()

            with self._snapshot_lock:
                if not self.config.dry_run:
                    updated: dict[str, DelugeTorrent] = {}
                    state_counts: dict[str, int] = {}
                    for btih, dt in torrents.items():
                        if btih in paused_set:
                            dt_copy = replace(
                                dt,
                                state="Paused",
                                download_rate_bps=0.0,
                                upload_rate_bps=0.0,
                            )
                        else:
                            dt_copy = replace(dt)
                        updated[btih] = dt_copy
                        state_counts[dt_copy.state] = state_counts.get(dt_copy.state, 0) + 1
                    self._last_deluge_torrents = updated
                    self._last_daemon_status = DelugeDaemonStatus(
                        upload_rate_bps=0.0,
                        download_rate_bps=0.0,
                        dht_nodes=self._last_daemon_status.dht_nodes,
                        total_torrents=len(updated),
                        state_counts=state_counts,
                    )
                self._last_scaling_note = (
                    "Paused by user (Deluge & manager paused)"
                    if self.state.paused
                    else "Deluge paused by user"
                )

        self.trigger_cycle()
        return {
            "deluge_paused": True,
            "paused_count": len(paused_ids),
            "total_torrents": len(torrents),
        }

    def resume_deluge(self, now: float | None = None) -> dict[str, Any]:
        """Resume torrents paused in Deluge and re-enable automatic management."""
        with self._cycle_lock:
            torrents = self.deluge.get_torrents()
            with self.state.lock():
                tracked = list(self.state.deluge_paused_btihs)

            if tracked:
                to_resume = [
                    btih
                    for btih in tracked
                    if btih in torrents and torrents[btih].state == "Paused"
                ]
            else:
                to_resume = [
                    btih for btih, dt in torrents.items() if dt.state == "Paused"
                ]

            resumed_ids = self.deluge.resume_torrents(to_resume)
            resumed_set = set(resumed_ids)
            ts = time.time() if now is None else now

            with self.state.lock():
                self.state.deluge_paused = False
                self.state.deluge_paused_btihs = []
                # Give resumed torrents a full scale-up cooldown to reconnect before scaling up
                self.state.last_add_at = ts
                for btih, rec in self.state.torrents.items():
                    if btih in resumed_set or rec.status == "downloading":
                        rec.last_progress_at = ts
                        rec.stalled_since = None
                prefix = "[DRY RUN] " if self.config.dry_run else ""
                self.state.add_event(
                    "info",
                    "control",
                    f"{prefix}Resumed Deluge ({len(resumed_ids)} torrent(s) resumed)",
                    details={
                        "resumed_count": len(resumed_ids),
                        "total_torrents": len(torrents),
                    },
                )
                self.state.save()

            self._recent_dl_rates.clear()
            with self._snapshot_lock:
                if not self.config.dry_run:
                    updated: dict[str, DelugeTorrent] = {}
                    state_counts: dict[str, int] = {}
                    for btih, dt in torrents.items():
                        if btih in resumed_set:
                            next_state = "Seeding" if dt.is_finished else "Downloading"
                            dt_copy = replace(dt, state=next_state)
                        else:
                            dt_copy = replace(dt)
                        updated[btih] = dt_copy
                        state_counts[dt_copy.state] = state_counts.get(dt_copy.state, 0) + 1
                    self._last_deluge_torrents = updated
                    self._last_daemon_status = DelugeDaemonStatus(
                        upload_rate_bps=self._last_daemon_status.upload_rate_bps,
                        download_rate_bps=self._last_daemon_status.download_rate_bps,
                        dht_nodes=self._last_daemon_status.dht_nodes,
                        total_torrents=len(updated),
                        state_counts=state_counts,
                    )
                self._last_scaling_note = (
                    "Paused by user" if self.state.paused else "Deluge resumed by user"
                )

        self.trigger_cycle()
        return {
            "deluge_paused": False,
            "resumed_count": len(resumed_ids),
            "total_torrents": len(torrents),
        }

    def force_refresh_ator(self) -> dict[str, Any]:
        with self._cycle_lock:
            now = time.time()
            self._maybe_refresh_ator(now, force=True)
            self.state.save()
            return {
                "rows": len(self.ator.rows),
                "local_matched": self.ator.local_matched_count,
                "scrape_time": self.ator.stats.get("scrape_time"),
                "source": self.ator.last_source_used,
            }

    def manual_add(self, btih: str) -> dict[str, Any]:
        btih = btih.strip().lower()
        cand = self.ator.by_btih.get(btih)
        if not cand or not cand.local_torrent_path:
            raise ValueError(f"Torrent {btih} not found in ATor catalog with a local .torrent file")
        with self._cycle_lock:
            dl_path, move_path = self.torrent_paths(cand)
            now = time.time()
            ok = self._add_candidate(cand, dl_path, move_path, now)
            if not ok:
                raise RuntimeError(f"Failed to add torrent {btih}")
            with self._snapshot_lock:
                self._last_deluge_torrents.setdefault(
                    btih,
                    DelugeTorrent(
                        btih=btih,
                        name=cand.name,
                        state="Downloading",
                        total_size_bytes=int(cand.data_size_gb * (1024**3)),
                        download_location=str(dl_path),
                    ),
                )
            self.state.save()
        self.trigger_cycle()
        return {"btih": btih, "name": cand.name}

    def manual_remove(self, btih: str, remove_data: bool | None = None) -> dict[str, Any]:
        btih = btih.strip().lower()
        with self._cycle_lock:
            with self._snapshot_lock:
                dt = self._last_deluge_torrents.get(btih)
            rec = self.state.get_record(btih)
            zero_bytes = _has_zero_bytes_downloaded(dt, rec)
            if remove_data is None:
                delete_data = bool(self.config.remove_zero_byte_data and zero_bytes)
            else:
                delete_data = bool(remove_data)

            self.deluge.remove_torrent(btih, remove_data=delete_data)
            now = time.time()
            with self.state.lock():
                rec = self.state.torrents.get(btih)
                name = rec.name if rec else btih
                if rec:
                    rec.status = "manual_removed"
                    rec.removed_at = now
                    rec.partial_data_kept = (not delete_data) and (
                        rec.last_progress_pct > 0.0 or rec.last_done_bytes > 0
                    )
                    if delete_data and remove_data is None:
                        rec.removal_reason = "manual_remove (data deleted, 0 B downloaded)"
                    elif delete_data:
                        rec.removal_reason = "manual_remove (with data)"
                    else:
                        rec.removal_reason = "manual_remove (data kept)"
                if btih in self.state.deluge_paused_btihs:
                    self.state.deluge_paused_btihs = [
                        b for b in self.state.deluge_paused_btihs if b != btih
                    ]
                self.state.add_event(
                    "info",
                    "control",
                    f"Manually removed {name} ({'data deleted' if delete_data else 'data kept'})",
                    btih=btih,
                    details={"remove_data": delete_data, "zero_bytes_downloaded": zero_bytes},
                )
            with self._snapshot_lock:
                self._last_deluge_torrents.pop(btih, None)
            self.state.save()
        self.trigger_cycle()
        return {"btih": btih, "removed": True, "remove_data": delete_data}

    def retry_torrent(self, btih: str) -> dict[str, Any]:
        btih = btih.strip().lower()
        with self.state.lock():
            rec = self.state.torrents.get(btih)
            if not rec:
                raise KeyError(f"Unknown managed torrent: {btih}")
            rec.status = "stalled_cooldown"
            rec.cooldown_until = 0.0
            rec.retry_count = 0
            rec.removal_reason = None
            self.state.add_event(
                "info",
                "control",
                f"Cleared cooldown/abandoned flag for {rec.name}; eligible for retry",
                btih=btih,
            )
            self.state.save()
        self.trigger_cycle()
        return {"btih": btih, "eligible": True}

    def toggle_pin(self, btih: str) -> dict[str, Any]:
        btih = btih.strip().lower()
        with self.state.lock():
            rec = self.state.torrents.get(btih)
            if not rec:
                raise KeyError(f"Unknown managed torrent: {btih}")
            rec.pinned = not rec.pinned
            self.state.add_event(
                "info",
                "control",
                f"{'Pinned' if rec.pinned else 'Unpinned'} {rec.name} (auto-removal {'disabled' if rec.pinned else 'enabled'})",
                btih=btih,
            )
            self.state.save()
            return {"btih": btih, "pinned": rec.pinned}

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._cycle_lock:
            applied = self.config.apply_runtime_updates(updates)
            if applied and self.config_path:
                try:
                    self.config.save(self.config_path)
                except OSError as exc:
                    log.warning("Could not save updated config to %s: %s", self.config_path, exc)
            if applied:
                self.state.add_event(
                    "info",
                    "config",
                    f"Updated runtime settings: {', '.join(f'{k}={v}' for k, v in applied.items())}",
                    details=applied,
                )
                self.state.save()
        self.trigger_cycle()
        return {"applied": applied, "config": self.config.to_public_dict()}

    # ---- Live status snapshot for persistent webserver ----

    def get_snapshot(self, candidates_limit: int = 25, events_limit: int = 100) -> dict[str, Any]:
        now = time.time()
        with self._snapshot_lock:
            daemon = self._last_daemon_status
            deluge_torrents = dict(self._last_deluge_torrents)
            disk_info = dict(self._last_disk_info)
            cycle_ms = self._last_cycle_duration_ms
            scaling_note = self._last_scaling_note
            cycle_running = self._cycle_running

        active_rows: list[dict[str, Any]] = []
        history_rows: list[dict[str, Any]] = []

        with self.state.lock():
            paused = self.state.paused
            deluge_paused = self.state.deluge_paused
            last_cycle_at = self.state.last_cycle_at
            last_error = self.state.last_error
            stats = dict(self.state.stats)
            status_counts = self.state.status_counts()
            events = [e.to_dict() for e in self.state.events[-events_limit:]][::-1]
            metrics = list(self.state.metrics_history[-240:])

            # Build active rows (every torrent currently in Deluge)
            for btih, dt in deluge_torrents.items():
                rec = self.state.torrents.get(btih)
                ator_row = self.ator.by_btih.get(btih)
                managed = rec is not None

                stall_elapsed = None
                stall_threshold = None
                grace_remaining = None
                if rec and dt.state == "Downloading":
                    age = now - rec.added_at
                    if age < self.config.startup_grace_seconds:
                        grace_remaining = int(self.config.startup_grace_seconds - age)
                    if rec.stalled_since is not None:
                        stall_elapsed = int(max(0.0, now - rec.last_progress_at))
                    stall_threshold = (
                        self.config.zero_progress_stall_seconds
                        if dt.progress <= 0.01
                        else self.config.stall_timeout_seconds
                    )

                active_rows.append(
                    {
                        "btih": btih,
                        "name": rec.name if rec else dt.name,
                        "managed": managed,
                        "pinned": rec.pinned if rec else False,
                        "rescue_seeding": bool(
                            rec
                            and (
                                rec.rescue_seeding
                                or (
                                    self.config.prefer_rescue_seeding
                                    and dt.state == "Seeding"
                                    and rec.ator_danger in RESCUE_DANGER_LEVELS
                                )
                            )
                        ),
                        "group": rec.group if rec else (ator_row.group if ator_row else ""),
                        "source": rec.source if rec else (ator_row.source if ator_row else ""),
                        "state": dt.state,
                        "progress": round(dt.progress, 2),
                        "download_rate_bps": round(dt.download_rate_bps, 1),
                        "upload_rate_bps": round(dt.upload_rate_bps, 1),
                        "total_done_bytes": dt.total_done_bytes,
                        "all_time_download_bytes": dt.all_time_download_bytes,
                        "total_size_bytes": dt.total_size_bytes,
                        "num_seeds": dt.num_seeds,
                        "total_seeds": dt.total_seeds,
                        "num_peers": dt.num_peers,
                        "total_peers": dt.total_peers,
                        "ratio": round(dt.ratio, 3) if dt.ratio != float("inf") else None,
                        "eta_seconds": dt.eta_seconds,
                        "seeding_time_seconds": dt.seeding_time_seconds,
                        "active_time_seconds": dt.active_time_seconds,
                        "tracker_status": dt.tracker_status,
                        "download_location": dt.download_location,
                        "ator_danger": (
                            rec.ator_danger
                            if rec
                            else (ator_row.danger if ator_row else "unknown")
                        ),
                        "ator_live_seeders": (
                            rec.ator_live_seeders
                            if rec
                            else (ator_row.live_seeders if ator_row else None)
                        ),
                        "retry_count": rec.retry_count if rec else 0,
                        "added_at": rec.added_at if rec else None,
                        "grace_remaining_seconds": grace_remaining,
                        "stall_elapsed_seconds": stall_elapsed,
                        "stall_threshold_seconds": stall_threshold,
                    }
                )

            # Build history rows (managed torrents not currently active in Deluge)
            for btih, rec in self.state.torrents.items():
                if btih in deluge_torrents:
                    continue
                history_rows.append(
                    {
                        "btih": btih,
                        "name": rec.name,
                        "group": rec.group,
                        "source": rec.source,
                        "status": rec.status,
                        "data_size_gb": round(rec.data_size_gb, 2),
                        "last_progress_pct": round(rec.last_progress_pct, 2),
                        "last_ratio": round(rec.last_ratio, 2),
                        "retry_count": rec.retry_count,
                        "removal_reason": rec.removal_reason,
                        "added_at": rec.added_at,
                        "completed_at": rec.completed_at,
                        "removed_at": rec.removed_at,
                        "cooldown_until": rec.cooldown_until,
                        "ator_danger": rec.ator_danger,
                        "ator_live_seeders": rec.ator_live_seeders,
                    }
                )

        # Sort active: Downloading first, then Checking/Moving/Queued/Error, then Seeding, then Unmanaged
        state_rank = {
            "Downloading": 0,
            "Checking": 1,
            "Allocating": 2,
            "Moving": 3,
            "Queued": 4,
            "Error": 5,
            "Paused": 6,
            "Seeding": 7,
        }
        active_rows.sort(
            key=lambda r: (
                0 if r["managed"] else 1,
                state_rank.get(r["state"], 9),
                -r["download_rate_bps"],
                r["name"],
            )
        )
        history_rows.sort(
            key=lambda r: -(r["removed_at"] or r["completed_at"] or r["added_at"] or 0.0)
        )

        excluded = self._excluded_btihs(deluge_torrents, now)
        partial_stalled = self._eligible_partial_stalled(deluge_torrents, now)
        if disk_info.get("ok"):
            if disk_info.get("same_filesystem", True):
                max_dl_gb = disk_info.get("available_budget_gb")
                max_comp_gb = None
            else:
                max_dl_gb = (disk_info.get("download") or {}).get(
                    "available_budget_gb", disk_info.get("available_budget_gb")
                )
                max_comp_gb = (disk_info.get("completed") or {}).get(
                    "available_budget_gb", disk_info.get("available_budget_gb")
                )
        else:
            max_dl_gb = None
            max_comp_gb = None
        all_candidates = self.ator.get_candidates(
            excluded_btihs=excluded,
            max_size_gb=max_dl_gb,
            max_total_size_gb=max_comp_gb,
            partial_stalled=partial_stalled,
        )
        next_candidates = []
        for c in all_candidates[:candidates_limit]:
            item = c.to_summary_dict()
            if c.btih in partial_stalled:
                item["is_partial_resume"] = True
                item["partial_progress_pct"] = round(partial_stalled[c.btih][0], 1)
            else:
                item["is_partial_resume"] = False
                item["partial_progress_pct"] = 0.0
            next_candidates.append(item)

        managed_dl = sum(
            1
            for r in active_rows
            if r["managed"] and not r["rescue_seeding"] and r["state"] in ACTIVE_DOWNLOAD_STATES
        )
        managed_seed = sum(
            1 for r in active_rows if r["managed"] and r["state"] == "Seeding"
        )
        rescue_active = sum(
            1 for r in active_rows if r["managed"] and r["rescue_seeding"]
        )
        unmanaged_count = sum(1 for r in active_rows if not r["managed"])

        agg_dl_bps = daemon.download_rate_bps or sum(r["download_rate_bps"] for r in active_rows)
        agg_ul_bps = daemon.upload_rate_bps or sum(r["upload_rate_bps"] for r in active_rows)
        avg_dl_bps = (
            sum(self._recent_dl_rates) / len(self._recent_dl_rates)
            if self._recent_dl_rates
            else agg_dl_bps
        )

        return {
            "now": now,
            "uptime_seconds": int(now - self._started_at),
            "paused": paused,
            "deluge_paused": deluge_paused,
            "dry_run": self.config.dry_run,
            "cycle_running": cycle_running,
            "last_cycle_at": last_cycle_at,
            "last_cycle_duration_ms": round(cycle_ms, 1),
            "last_error": last_error,
            "scaling_note": scaling_note,
            "daemon": {
                "download_rate_bps": round(agg_dl_bps, 1),
                "avg_download_rate_bps": round(avg_dl_bps, 1),
                "upload_rate_bps": round(agg_ul_bps, 1),
                "dht_nodes": daemon.dht_nodes,
                "total_torrents": len(deluge_torrents),
                "state_counts": daemon.state_counts,
            },
            "counts": {
                "managed_downloading": managed_dl,
                "managed_seeding": managed_seed,
                "rescue_seeding": rescue_active,
                "rescue_eligible_on_disk": self._last_rescue_eligible_count,
                "unmanaged": unmanaged_count,
                "eligible_candidates": len(all_candidates),
                "history_by_status": status_counts,
            },
            "disk": disk_info,
            "stats": stats,
            "ator": {
                "total_rows": len(self.ator.rows),
                "local_matched": self.ator.local_matched_count,
                "last_loaded_at": self.ator.last_loaded_at,
                "last_source_used": self.ator.last_source_used,
                "stats": self.ator.stats,
                "available_sources": self.ator.available_sources,
                "available_groups": self.ator.available_groups,
                "group_counts": self.ator.group_counts,
                "source_counts": self.ator.source_counts,
            },
            "config": self.config.to_public_dict(),
            "active_torrents": active_rows,
            "next_candidates": next_candidates,
            "history_torrents": history_rows[:300],
            "events": events,
            "metrics_history": metrics,
        }


def _is_path_under(path: Path, root: Path) -> bool:
    """Return True if `path` equals or is located inside `root`."""
    p = path.resolve(strict=False)
    r = root.resolve(strict=False)
    return p == r or r in p.parents


def _seed_keep_priority(danger: str, live_seeders: int) -> int:
    """Lower number = higher priority to retain/resume seeding."""
    if danger == "dead":
        return 0
    if danger == "critical":
        return 1 if live_seeders <= 1 else 2
    if danger == "endangered":
        return 3
    return 4


def _record_has_partial_data(rec: ManagedTorrentRecord) -> bool:
    """Return True if a managed record downloaded partial data that was kept on disk."""
    if rec.partial_data_kept is not None:
        return rec.partial_data_kept
    return rec.last_progress_pct > 0.0 or rec.last_done_bytes > 0


def _has_zero_bytes_downloaded(
    dt: DelugeTorrent | None, rec: ManagedTorrentRecord | None
) -> bool:
    """Return True only when both Deluge and local state confirm 0 bytes downloaded."""
    if dt is not None:
        if (
            dt.is_finished
            or dt.state == "Seeding"
            or dt.total_done_bytes > 0
            or dt.all_time_download_bytes > 0
            or dt.progress > 0.0
        ):
            return False
    if rec is not None:
        if (
            rec.completed_at is not None
            or rec.last_done_bytes > 0
            or rec.last_progress_pct > 0.0
        ):
            return False
    return dt is not None or rec is not None


def _fmt_rate(bps: float) -> str:
    if bps >= 1024**3:
        return f"{bps / (1024**3):.2f} GiB/s"
    if bps >= 1024**2:
        return f"{bps / (1024**2):.2f} MiB/s"
    if bps >= 1024:
        return f"{bps / 1024:.1f} KiB/s"
    return f"{bps:.0f} B/s"
