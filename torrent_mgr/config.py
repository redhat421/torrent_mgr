"""Configuration management for torrent_mgr."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

VALID_STRATEGIES = (
    "critical-endangered",
    "mixed-rescue",
    "danger-first",
    "anna-formula",
    "smallest-first",
    "biggest-impact",
)

VALID_SEED_LIMIT_MODES = ("either", "both")
VALID_CONTENT_TYPES = ("all", "content", "metadata")

RUNTIME_TUNABLE_KEYS = {
    "strategy",
    "skip_dead",
    "include_healthy_fallback",
    "prefer_partial_stalled",
    "prefer_other_aa",
    "content_type",
    "include_groups",
    "exclude_groups",
    "include_sources",
    "exclude_sources",
    "min_size_gb",
    "max_size_gb",
    "min_concurrent_downloads",
    "max_concurrent_downloads",
    "target_download_speed_mbps",
    "max_adds_per_cycle",
    "scale_up_cooldown_seconds",
    "poll_interval_seconds",
    "startup_grace_seconds",
    "min_download_speed_bps",
    "zero_progress_stall_seconds",
    "stall_timeout_seconds",
    "error_timeout_seconds",
    "remove_stalled_data",
    "remove_zero_byte_data",
    "retry_cooldown_hours",
    "max_retries",
    "seed_max_ratio",
    "seed_max_time_hours",
    "seed_limit_mode",
    "max_seeding_torrents",
    "prefer_rescue_seeding",
    "max_rescue_adds_per_cycle",
    "min_free_disk_gb",
    "ator_refresh_interval_seconds",
    "status_log_interval_seconds",
}


@dataclass
class Config:
    """All runtime settings for the Deluge ATor manager."""

    # Paths
    torrents_root: str = "/var/data/books/torrents/anna"
    download_root: str | None = None
    completed_root: str | None = None
    dest_base: str = "/var/data/disks/140/anna"
    state_file: str = "state.json"
    ator_cache_file: str = "ator_cache.json"
    create_directories: bool = True

    # Deluge console connection
    deluge_console_bin: str = "deluge-console"
    deluge_config_dir: str | None = None
    deluge_host: str | None = None
    deluge_port: int | None = None
    deluge_username: str | None = None
    deluge_password: str | None = None
    deluge_command_timeout_seconds: int = 60
    adopt_existing_in_dest_base: bool = True

    # ATor data source & selection
    ator_data_url: str = "https://raw.githubusercontent.com/Project-ELYX/ATor/data/swarm_triage.json"
    ator_fallback_url: str = ""
    ator_refresh_interval_seconds: int = 3600
    ator_http_timeout_seconds: int = 60
    strategy: str = "critical-endangered"
    skip_dead: bool = True
    include_healthy_fallback: bool = True
    prefer_partial_stalled: bool = True
    prefer_other_aa: bool = False
    content_type: str = "all"  # all | content | metadata
    include_groups: list[str] = field(default_factory=list)
    exclude_groups: list[str] = field(default_factory=list)
    include_sources: list[str] = field(default_factory=list)
    exclude_sources: list[str] = field(default_factory=list)
    min_size_gb: float = 0.0
    max_size_gb: float = 0.0  # 0 = unlimited

    # Dynamic download scaling
    min_concurrent_downloads: int = 5
    max_concurrent_downloads: int = 20
    target_download_speed_mbps: float = 20.0  # MiB/s aggregate target
    max_adds_per_cycle: int = 2
    scale_up_cooldown_seconds: int = 180
    poll_interval_seconds: int = 30

    # Stall detection & retry backoff
    startup_grace_seconds: int = 600  # 10m before judging stalls
    min_download_speed_bps: int = 10_240  # 10 KiB/s counts as active progress
    zero_progress_stall_seconds: int = 1200  # 20m at 0% -> remove
    stall_timeout_seconds: int = 3600  # 60m with no progress (>0%) -> remove
    error_timeout_seconds: int = 300  # 5m in Error state -> remove
    remove_stalled_data: bool = False  # Keep partial data so retries resume
    remove_zero_byte_data: bool = False  # Delete data if 0 bytes downloaded when removing
    retry_cooldown_hours: float = 24.0
    max_retries: int = 5

    # Completed torrent seeding limits (NEVER deletes completed data)
    seed_max_ratio: float = 1.0  # <= 0 disables ratio limit
    seed_max_time_hours: float = 24.0  # <= 0 disables time limit
    seed_limit_mode: str = "either"  # either | both
    max_seeding_torrents: int = 50  # <= 0 disables cap
    prefer_rescue_seeding: bool = True  # Keep & resume seeding local dead/critical torrents
    max_rescue_adds_per_cycle: int = 2
    extra_completed_dirs: list[str] = field(default_factory=list)

    # Disk space guard
    min_free_disk_gb: float = 100.0
    check_completed_on_disk: bool = True

    # Persistent status webserver
    web_host: str = "127.0.0.1"
    web_port: int = 8787

    # Safety / operations
    dry_run: bool = False
    status_log_interval_seconds: int = 900  # Emit periodic INFO status line every 15m (<=0 disables)
    max_events: int = 500
    max_metrics_points: int = 720

    def __post_init__(self) -> None:
        if self.download_root is not None:
            self.download_root = str(self.download_root).strip() or None
        if self.completed_root is not None:
            self.completed_root = str(self.completed_root).strip() or None
        self.dest_base = str(self.dest_base).strip() if self.dest_base is not None else ""

    @property
    def effective_completed_root(self) -> str:
        """Resolved base directory for completed torrents (`completed_root`, falling back to `dest_base`)."""
        if self.completed_root:
            return self.completed_root
        return self.dest_base

    @property
    def effective_download_root(self) -> str:
        """Resolved base directory for active downloads (`download_root`, falling back to completed root)."""
        if self.download_root:
            return self.download_root
        return self.effective_completed_root

    @property
    def has_separate_download_root(self) -> bool:
        """Return True when download root and completed root resolve to distinct directories."""
        dl = Path(self.effective_download_root).resolve(strict=False)
        comp = Path(self.effective_completed_root).resolve(strict=False)
        return dl != comp

    def validate(self) -> None:
        if not self.effective_completed_root:
            raise ValueError("completed_root (or dest_base) must be a non-empty path")
        if not self.effective_download_root:
            raise ValueError("download_root (or completed_root/dest_base) must be a non-empty path")
        if self.strategy not in VALID_STRATEGIES:
            raise ValueError(f"Invalid strategy {self.strategy!r}; must be one of {VALID_STRATEGIES}")
        if self.seed_limit_mode not in VALID_SEED_LIMIT_MODES:
            raise ValueError(
                f"Invalid seed_limit_mode {self.seed_limit_mode!r}; must be one of {VALID_SEED_LIMIT_MODES}"
            )
        if self.content_type not in VALID_CONTENT_TYPES:
            raise ValueError(
                f"Invalid content_type {self.content_type!r}; must be one of {VALID_CONTENT_TYPES}"
            )
        if self.min_concurrent_downloads < 0:
            raise ValueError("min_concurrent_downloads must be >= 0")
        if self.max_concurrent_downloads < self.min_concurrent_downloads:
            raise ValueError("max_concurrent_downloads must be >= min_concurrent_downloads")
        if self.poll_interval_seconds < 5:
            raise ValueError("poll_interval_seconds must be >= 5")
        if self.max_adds_per_cycle < 1:
            raise ValueError("max_adds_per_cycle must be >= 1")
        if self.max_rescue_adds_per_cycle < 1:
            raise ValueError("max_rescue_adds_per_cycle must be >= 1")
        if self.min_free_disk_gb < 0:
            raise ValueError("min_free_disk_gb must be >= 0")
        if self.web_port < 0 or self.web_port > 65535:
            raise ValueError("web_port must be between 0 and 65535")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_public_dict(self) -> dict[str, Any]:
        d = self.to_dict()
        if d.get("deluge_password"):
            d["deluge_password"] = "***"
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Config":
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in raw.items() if k in valid}
        cfg = cls(**filtered)
        cfg.validate()
        return cfg

    @classmethod
    def load(cls, path: str | Path | None) -> "Config":
        if not path:
            cfg = cls()
            cfg.validate()
            return cfg
        p = Path(path)
        if not p.exists():
            cfg = cls()
            cfg.validate()
            return cfg
        with p.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError(f"Config file {p} must contain a JSON object")
        return cls.from_dict(raw)

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2, sort_keys=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)

    def apply_runtime_updates(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate and apply runtime-tunable settings; returns applied changes."""
        candidate = self.to_dict()
        applied: dict[str, Any] = {}
        for key, value in updates.items():
            if key not in RUNTIME_TUNABLE_KEYS:
                continue
            current = candidate[key]
            coerced = _coerce_like(value, current, key)
            candidate[key] = coerced
            applied[key] = coerced

        # Validate on a temporary copy before mutating self
        validated = Config.from_dict(candidate)
        for key in applied:
            setattr(self, key, getattr(validated, key))
        return applied


def _coerce_like(value: Any, template: Any, key: str) -> Any:
    if isinstance(template, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(template, int):
        return int(value)
    if isinstance(template, float):
        return float(value)
    if isinstance(template, list):
        if isinstance(value, str):
            return [x.strip() for x in value.split(",") if x.strip()]
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        raise ValueError(f"Expected list or comma-separated string for {key}")
    if isinstance(template, str):
        return str(value).strip()
    return value
