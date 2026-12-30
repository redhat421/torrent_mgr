"""Atomic JSON state persistence for torrent_mgr."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from .models import EventEntry, ManagedTorrentRecord

log = logging.getLogger(__name__)
event_log = logging.getLogger("torrent_mgr.events")

STATE_SCHEMA_VERSION = 1


class StateStore:
    """Thread-safe local JSON state store with atomic crash-safe writes."""

    def __init__(
        self,
        path: str | Path,
        max_events: int = 500,
        max_metrics_points: int = 720,
    ) -> None:
        self.path = Path(path)
        self.max_events = max_events
        self.max_metrics_points = max_metrics_points
        self._lock = threading.RLock()

        self.paused: bool = False
        self.deluge_paused: bool = False
        self.deluge_paused_btihs: list[str] = []
        self.created_at: float = time.time()
        self.last_cycle_at: float | None = None
        self.last_add_at: float = 0.0
        self.last_ator_refresh_at: float | None = None
        self.ator_etag: str | None = None
        self.ator_scrape_time: str | None = None
        self.last_error: str | None = None

        self.stats: dict[str, Any] = {
            "total_added": 0,
            "total_completed": 0,
            "total_bytes_completed": 0,
            "total_removed_stalled": 0,
            "total_removed_seeded": 0,
            "total_skipped_on_disk": 0,
            "total_rescue_resumed": 0,
        }
        self.torrents: dict[str, ManagedTorrentRecord] = {}
        self.events: list[EventEntry] = []
        self.metrics_history: list[dict[str, Any]] = []

        self.load()

    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                return
            try:
                with self.path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                log.error("Failed to load state file %s: %s", self.path, exc)
                # Preserve corrupt file for inspection before starting fresh
                backup = self.path.with_suffix(f".corrupt.{int(time.time())}.json")
                try:
                    self.path.rename(backup)
                    log.warning("Backed up corrupt state file to %s", backup)
                except OSError:
                    pass
                return

            if not isinstance(data, dict):
                return

            self.paused = bool(data.get("paused", False))
            self.deluge_paused = bool(data.get("deluge_paused", False))
            raw_paused_btihs = data.get("deluge_paused_btihs") or []
            self.deluge_paused_btihs = [
                str(b).strip().lower() for b in raw_paused_btihs if str(b).strip()
            ]
            self.created_at = float(data.get("created_at", self.created_at))
            self.last_cycle_at = data.get("last_cycle_at")
            self.last_add_at = float(data.get("last_add_at", 0.0))
            self.last_ator_refresh_at = data.get("last_ator_refresh_at")
            self.ator_etag = data.get("ator_etag")
            self.ator_scrape_time = data.get("ator_scrape_time")
            self.last_error = data.get("last_error")

            raw_stats = data.get("stats") or {}
            for k in self.stats:
                if k in raw_stats:
                    self.stats[k] = raw_stats[k]

            raw_torrents = data.get("torrents") or {}
            self.torrents = {}
            for btih, rec_data in raw_torrents.items():
                if isinstance(rec_data, dict):
                    rec = ManagedTorrentRecord.from_dict(rec_data)
                    self.torrents[btih.lower()] = rec

            raw_events = data.get("events") or []
            self.events = [
                EventEntry.from_dict(e) for e in raw_events if isinstance(e, dict)
            ][-self.max_events :]

            raw_metrics = data.get("metrics_history") or []
            self.metrics_history = [
                m for m in raw_metrics if isinstance(m, dict)
            ][-self.max_metrics_points :]

    def save(self) -> None:
        with self._lock:
            payload = {
                "schema_version": STATE_SCHEMA_VERSION,
                "saved_at": time.time(),
                "created_at": self.created_at,
                "paused": self.paused,
                "deluge_paused": self.deluge_paused,
                "deluge_paused_btihs": list(self.deluge_paused_btihs),
                "last_cycle_at": self.last_cycle_at,
                "last_add_at": self.last_add_at,
                "last_ator_refresh_at": self.last_ator_refresh_at,
                "ator_etag": self.ator_etag,
                "ator_scrape_time": self.ator_scrape_time,
                "last_error": self.last_error,
                "stats": dict(self.stats),
                "torrents": {k: v.to_dict() for k, v in self.torrents.items()},
                "events": [e.to_dict() for e in self.events[-self.max_events :]],
                "metrics_history": self.metrics_history[-self.max_metrics_points :],
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)

    def add_event(
        self,
        level: str,
        action: str,
        message: str,
        btih: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> EventEntry:
        with self._lock:
            entry = EventEntry(
                timestamp=time.time(),
                level=level,
                action=action,
                message=message,
                btih=btih,
                details=details or {},
            )
            self.events.append(entry)
            if len(self.events) > self.max_events:
                self.events = self.events[-self.max_events :]
        if btih:
            event_log.info("[%s] (%s) %s", action, btih[:12], message)
        else:
            event_log.info("[%s] %s", action, message)
        return entry

    def record_metric(self, point: dict[str, Any]) -> None:
        with self._lock:
            self.metrics_history.append(point)
            if len(self.metrics_history) > self.max_metrics_points:
                self.metrics_history = self.metrics_history[-self.max_metrics_points :]

    def get_record(self, btih: str) -> ManagedTorrentRecord | None:
        with self._lock:
            return self.torrents.get(btih.lower())

    def put_record(self, record: ManagedTorrentRecord) -> None:
        with self._lock:
            self.torrents[record.btih.lower()] = record

    def status_counts(self) -> dict[str, int]:
        with self._lock:
            counts: dict[str, int] = {}
            for rec in self.torrents.values():
                counts[rec.status] = counts.get(rec.status, 0) + 1
            return counts

    def lock(self) -> threading.RLock:
        return self._lock
