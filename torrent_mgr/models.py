"""Data models for ATor rows, Deluge status, and managed torrent state."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ATorTorrent:
    """Single torrent entry parsed from ATor's swarm_triage.json."""

    btih: str
    name: str
    group: str
    source: str
    data_size_gb: float
    is_metadata: bool = False
    old_seeders: int | None = None
    old_leechers: int | None = None
    live_seeders: int = 0
    live_leechers: int = 0
    live_completed: int = 0
    danger: str = "unknown"
    anna_score: float = -1.0
    magnet: str = ""
    aa_seeding: bool = False
    obsolete: bool = False
    prev_seeders: int | None = None
    trend: str = "stable"
    swarm_state: str = "gone"
    local_torrent_path: str | None = None

    @classmethod
    def from_raw(cls, row: dict[str, Any], local_torrent_path: str | None = None) -> "ATorTorrent":
        live_seeders = _safe_int(row.get("live_seeders"), 0)
        live_leechers = _safe_int(row.get("live_leechers"), 0)
        if live_seeders <= 0 and live_leechers > 0:
            swarm_state = "fragment"
        elif live_seeders > 0 and live_leechers > live_seeders:
            swarm_state = "supply-limited"
        elif live_seeders > 0:
            swarm_state = "stable"
        else:
            swarm_state = "gone"

        size_gb = _safe_float(row.get("data_size_gb"), 0.0)
        return cls(
            btih=str(row.get("btih", "")).strip().lower(),
            name=str(row.get("name", "")).strip(),
            group=str(row.get("group", "")).strip(),
            source=str(row.get("source", "")).strip(),
            data_size_gb=size_gb,
            is_metadata=bool(row.get("is_metadata", False)),
            old_seeders=_safe_opt_int(row.get("old_seeders")),
            old_leechers=_safe_opt_int(row.get("old_leechers")),
            live_seeders=live_seeders,
            live_leechers=live_leechers,
            live_completed=_safe_int(row.get("live_completed"), 0),
            danger=str(row.get("danger", "unknown") or "unknown").lower(),
            anna_score=_safe_float(row.get("anna_score"), -1.0),
            magnet=str(row.get("magnet", "") or ""),
            aa_seeding=bool(row.get("aa_seeding", False)),
            obsolete=bool(row.get("obsolete", False)),
            prev_seeders=_safe_opt_int(row.get("prev_seeders")),
            trend=str(row.get("trend", "stable") or "stable").lower(),
            swarm_state=swarm_state,
            local_torrent_path=local_torrent_path,
        )

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "btih": self.btih,
            "name": self.name,
            "group": self.group,
            "source": self.source,
            "data_size_gb": round(self.data_size_gb, 3),
            "is_metadata": self.is_metadata,
            "live_seeders": self.live_seeders,
            "live_leechers": self.live_leechers,
            "danger": self.danger,
            "trend": self.trend,
            "swarm_state": self.swarm_state,
            "anna_score": round(self.anna_score, 2) if self.anna_score >= 0 else None,
            "local_torrent_path": self.local_torrent_path,
        }


@dataclass
class DelugeDaemonStatus:
    """Global daemon status from `deluge-console -- status -r`."""

    upload_rate_bps: float = 0.0
    download_rate_bps: float = 0.0
    dht_nodes: int = 0
    total_torrents: int = 0
    state_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DelugeTorrent:
    """Live torrent info parsed from `deluge-console -- info -v`."""

    btih: str
    name: str
    state: str
    download_rate_bps: float = 0.0
    upload_rate_bps: float = 0.0
    num_seeds: int = 0
    total_seeds: int = 0
    num_peers: int = 0
    total_peers: int = 0
    availability: float = 0.0
    total_done_bytes: int = 0
    total_size_bytes: int = 0
    all_time_download_bytes: int = 0
    total_uploaded_bytes: int = 0
    ratio: float = 0.0
    eta_seconds: int | None = None
    seeding_time_seconds: int = 0
    active_time_seconds: int = 0
    time_since_transfer_seconds: int | None = None
    tracker: str = ""
    tracker_status: str = ""
    progress: float = 0.0
    is_finished: bool = False
    download_location: str = ""
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ManagedTorrentRecord:
    """Persistent state for a torrent managed by torrent_mgr."""

    btih: str
    name: str
    group: str
    source: str
    torrent_path: str
    download_path: str
    move_completed_path: str
    data_size_gb: float = 0.0
    # Lifecycle status:
    # downloading | seeding | completed_removed | completed_on_disk |
    # stalled_cooldown | abandoned | removed_externally | manual_removed
    status: str = "downloading"
    pinned: bool = False
    rescue_seeding: bool = False

    added_at: float = 0.0
    first_seen_at: float | None = None
    last_seen_at: float | None = None
    last_progress_at: float = 0.0
    stalled_since: float | None = None
    completed_at: float | None = None
    removed_at: float | None = None
    cooldown_until: float | None = None
    rescue_cooldown_until: float | None = None

    retry_count: int = 0
    removal_reason: str | None = None

    # Progress tracking for accurate stall detection
    last_progress_pct: float = 0.0
    last_done_bytes: int = 0
    last_size_bytes: int = 0
    last_ratio: float = 0.0
    last_seeding_time_seconds: int = 0
    last_deluge_state: str = ""
    partial_data_kept: bool | None = None

    # Latest known ATor metadata
    ator_danger: str = "unknown"
    ator_live_seeders: int = 0
    ator_live_leechers: int = 0
    ator_trend: str = "stable"
    ator_anna_score: float = -1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ManagedTorrentRecord":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid}
        return cls(**filtered)


@dataclass
class EventEntry:
    """Audit/activity log entry persisted in state JSON."""

    timestamp: float
    level: str  # info | warning | error | success
    action: str  # add | complete | remove_stalled | remove_seeded | refresh_ator | cycle_error | control
    message: str
    btih: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EventEntry":
        return cls(
            timestamp=float(data.get("timestamp", 0.0)),
            level=str(data.get("level", "info")),
            action=str(data.get("action", "info")),
            message=str(data.get("message", "")),
            btih=data.get("btih"),
            details=dict(data.get("details") or {}),
        )


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_opt_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default
