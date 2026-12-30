"""ATor swarm triage catalog loader, local .torrent mapper, and selection engine.

Mirrors the data feed and triage algorithms used by https://project-elyx.github.io/ATor/
(source: https://github.com/Project-ELYX/ATor).
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import Config
from .models import ATorTorrent

log = logging.getLogger(__name__)

OTHER_AA_GROUP = "other_aa"
OTHER_AA_PRIORITY_SOURCE = "aa_derived_mirror_metadata"

DANGER_ORDER = {
    "dead": 0,
    "critical": 1,
    "endangered": 2,
    "healthy": 3,
    "unknown": 4,
}

SWARM_BONUS = {
    "supply-limited": -2.0,
    "stable": 0.0,
    "fragment": 5.0,
    "gone": 10.0,
}

TREND_BONUS = {
    "hemorrhaging": -3.0,
    "bleeding": -1.0,
    "new": 0.0,
    "stable": 0.0,
    "recovering": 1.0,
    "rallying": 3.0,
}


class ATorCatalog:
    """Loads ATor swarm_triage.json, maps local .torrent files, and ranks candidates."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.rows: list[ATorTorrent] = []
        self.by_btih: dict[str, ATorTorrent] = {}
        self.stats: dict[str, Any] = {}
        self.etag: str | None = None
        self.last_loaded_at: float | None = None
        self.last_source_used: str = ""
        self.local_matched_count: int = 0
        self.available_sources: list[str] = []
        self.available_groups: list[str] = []
        self.group_counts: dict[str, dict[str, int]] = {}
        self.source_counts: dict[str, dict[str, Any]] = {}
        self._local_index: dict[tuple[str, str, str], str] = {}
        self._local_by_name: dict[str, str | None] = {}

    def refresh_local_index(self) -> int:
        """Scan torrents_root for local .torrent files."""
        root = Path(self.config.torrents_root)
        by_key: dict[tuple[str, str, str], str] = {}
        by_name: dict[str, str | None] = {}

        if not root.exists():
            log.warning("torrents_root does not exist: %s", root)
            self._local_index = by_key
            self._local_by_name = by_name
            return 0

        count = 0
        for dirpath, _dirnames, filenames in os.walk(root):
            rel = Path(dirpath).relative_to(root)
            parts = rel.parts
            for fname in filenames:
                if not fname.endswith(".torrent"):
                    continue
                full_path = os.path.join(dirpath, fname)
                count += 1
                if len(parts) >= 2:
                    by_key[(parts[0], parts[1], fname)] = full_path
                if fname not in by_name:
                    by_name[fname] = full_path
                else:
                    # Mark ambiguous filename
                    by_name[fname] = None

        self._local_index = by_key
        self._local_by_name = by_name
        log.info("Indexed %d local .torrent files under %s", count, root)
        return count

    def _resolve_local_path(self, group: str, source: str, name: str) -> str | None:
        if not name:
            return None
        path = self._local_index.get((group, source, name))
        if path:
            return path
        if not name.endswith(".torrent"):
            path = self._local_index.get((group, source, name + ".torrent"))
            if path:
                return path
        # Unique filename fallback
        fallback = self._local_by_name.get(name)
        if fallback:
            return fallback
        if not name.endswith(".torrent"):
            return self._local_by_name.get(name + ".torrent")
        return None

    def refresh(self, force: bool = False, cached_etag: str | None = None) -> bool:
        """Refresh ATor data from network (with ETag) or fall back to local cache.

        Returns True if data was reloaded/updated, False if unchanged (304) and already loaded.
        """
        if cached_etag and not self.etag:
            self.etag = cached_etag

        self.refresh_local_index()

        raw_data: dict[str, Any] | None = None
        source_used = ""

        urls = [self.config.ator_data_url]
        if self.config.ator_fallback_url and self.config.ator_fallback_url != self.config.ator_data_url:
            urls.append(self.config.ator_fallback_url)

        have_local_data = bool(self.rows) or Path(self.config.ator_cache_file).is_file()
        send_etag = None if (force or not have_local_data) else self.etag

        for url in urls:
            try:
                raw_data, new_etag, not_modified = self._fetch_url(url, etag=send_etag)
                if not_modified:
                    if self.rows:
                        # Re-link local paths in case new .torrent files appeared on disk
                        self._relink_local_paths()
                        self.last_loaded_at = time.time()
                        self.last_source_used = f"unchanged ({url})"
                        return False
                    raw_data = self._read_cache()
                    if raw_data is not None:
                        source_used = f"cache ({self.config.ator_cache_file}, unchanged)"
                        break
                    # Cache was missing/corrupt after 304: fetch unconditionally from same URL
                    raw_data, new_etag, _ = self._fetch_url(url, etag=None)
                if raw_data is not None:
                    self.etag = new_etag or self.etag
                    source_used = url
                    self._write_cache(raw_data)
                    break
            except Exception as exc:
                log.warning("Failed fetching ATor data from %s: %s", url, exc)

        if raw_data is None:
            raw_data = self._read_cache()
            if raw_data is not None:
                source_used = f"cache ({self.config.ator_cache_file})"
            else:
                raise RuntimeError(
                    "Unable to fetch ATor swarm_triage.json from remote URLs and no local cache exists."
                )

        self.load_from_payload(raw_data, source_used=source_used)
        return True

    def load_from_payload(self, data: dict[str, Any], source_used: str = "memory") -> None:
        """Populate catalog from parsed swarm_triage.json dict."""
        if not self._local_index and Path(self.config.torrents_root).exists():
            self.refresh_local_index()

        raw_rows = data.get("rows") or []
        self.stats = dict(data.get("stats") or {})
        rows: list[ATorTorrent] = []
        by_btih: dict[str, ATorTorrent] = {}
        matched = 0
        sources: set[str] = set()
        groups: set[str] = set()

        for item in raw_rows:
            if not isinstance(item, dict):
                continue
            group = str(item.get("group", "") or "").strip()
            source = str(item.get("source", "") or "").strip()
            name = str(item.get("name", "") or "").strip()
            local_path = self._resolve_local_path(group, source, name)
            t = ATorTorrent.from_raw(item, local_torrent_path=local_path)
            if not t.btih:
                continue
            if local_path:
                matched += 1
            rows.append(t)
            by_btih[t.btih] = t
            if t.source:
                sources.add(t.source)
            if t.group:
                groups.add(t.group)

        self.rows = rows
        self.by_btih = by_btih
        self.local_matched_count = matched
        self.available_sources = sorted(sources)
        self.available_groups = sorted(groups)
        self._rebuild_facet_counts()
        self.last_loaded_at = time.time()
        self.last_source_used = source_used
        log.info(
            "Loaded %d ATor rows (%d matched local .torrent files) from %s",
            len(rows),
            matched,
            source_used,
        )

    def _rebuild_facet_counts(self) -> None:
        g_counts: dict[str, dict[str, int]] = {}
        s_counts: dict[str, dict[str, Any]] = {}
        for t in self.rows:
            if t.obsolete:
                continue
            if t.group:
                gc = g_counts.setdefault(t.group, {"total": 0, "local": 0})
                gc["total"] += 1
                if t.local_torrent_path:
                    gc["local"] += 1
            if t.source:
                sc = s_counts.setdefault(t.source, {"total": 0, "local": 0, "group": t.group})
                sc["total"] += 1
                if t.local_torrent_path:
                    sc["local"] += 1
        self.group_counts = dict(sorted(g_counts.items()))
        self.source_counts = dict(sorted(s_counts.items()))

    def _relink_local_paths(self) -> None:
        matched = 0
        for t in self.rows:
            t.local_torrent_path = self._resolve_local_path(t.group, t.source, t.name)
            if t.local_torrent_path:
                matched += 1
        self.local_matched_count = matched
        self._rebuild_facet_counts()

    def _fetch_url(
        self, url: str, etag: str | None = None
    ) -> tuple[dict[str, Any] | None, str | None, bool]:
        headers = {
            "User-Agent": "torrent_mgr/0.1 (+https://project-elyx.github.io/ATor/)",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        if etag:
            headers["If-None-Match"] = etag

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.config.ator_http_timeout_seconds) as resp:
                raw_bytes = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw_bytes = gzip.decompress(raw_bytes)
                new_etag = resp.headers.get("ETag")
                parsed = json.loads(raw_bytes.decode("utf-8"))
                return parsed, new_etag, False
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return None, etag, True
            raise

    def _write_cache(self, data: dict[str, Any]) -> None:
        cache_path = Path(self.config.ator_cache_file)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(cache_path.suffix + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, cache_path)
        except OSError as exc:
            log.warning("Failed writing ATor cache %s: %s", cache_path, exc)

    def _read_cache(self) -> dict[str, Any] | None:
        cache_path = Path(self.config.ator_cache_file)
        if not cache_path.is_file():
            return None
        try:
            with cache_path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            log.warning("Failed reading ATor cache %s: %s", cache_path, exc)
            return None

    def get_candidates(
        self,
        excluded_btihs: set[str],
        max_size_gb: float | None = None,
        limit: int | None = None,
        partial_stalled: dict[str, tuple[float, float]] | None = None,
        max_total_size_gb: float | None = None,
    ) -> list[ATorTorrent]:
        """Filter and rank eligible local torrents according to configured ATor strategy.

        If `config.prefer_other_aa` is enabled, eligible torrents in the `other_aa`
        group are strongly prioritized ahead of all other torrents, preferring
        `aa_derived_mirror_metadata` first within `other_aa` (ranked internally
        by the active strategy, with `prefer_partial_stalled` applied within each tier).

        If `partial_stalled` ({btih: (progress_pct, done_gb)}) is provided and
        `config.prefer_partial_stalled` is enabled, stalled torrents with kept partial
        data that qualify under the active strategy & filters are promoted ahead of
        fresh torrents (ordered by higher progress first, then strategy rank).

        `max_size_gb` bounds remaining bytes needed (accounting for `done_gb`), while
        `max_total_size_gb` bounds full torrent size (used for a separate completed filesystem).
        """
        cfg = self.config
        inc_groups = set(cfg.include_groups)
        exc_groups = set(cfg.exclude_groups)
        inc_sources = set(cfg.include_sources)
        exc_sources = set(cfg.exclude_sources)
        partials = partial_stalled or {}

        pool: list[ATorTorrent] = []
        for t in self.rows:
            if t.obsolete:
                continue
            if not t.local_torrent_path:
                continue
            if t.btih in excluded_btihs:
                continue
            if t.data_size_gb <= 0:
                continue
            if cfg.skip_dead and (t.danger == "dead" or t.live_seeders <= 0):
                continue
            if inc_groups and t.group not in inc_groups:
                continue
            if exc_groups and t.group in exc_groups:
                continue
            if inc_sources and t.source not in inc_sources:
                continue
            if exc_sources and t.source in exc_sources:
                continue
            if cfg.content_type == "content" and t.is_metadata:
                continue
            if cfg.content_type == "metadata" and not t.is_metadata:
                continue
            if cfg.min_size_gb > 0 and t.data_size_gb < cfg.min_size_gb:
                continue
            if cfg.max_size_gb > 0 and t.data_size_gb > cfg.max_size_gb:
                continue
            if max_size_gb is not None:
                done_gb = partials[t.btih][1] if t.btih in partials else 0.0
                needed_gb = max(0.0, t.data_size_gb - done_gb)
                if needed_gb > max_size_gb:
                    continue
            if max_total_size_gb is not None and t.data_size_gb > max_total_size_gb:
                continue
            pool.append(t)

        def _promote_partials(items: list[ATorTorrent]) -> list[ATorTorrent]:
            if not (cfg.prefer_partial_stalled and partials):
                return items
            promoted: list[tuple[int, ATorTorrent]] = []
            others: list[ATorTorrent] = []
            for idx, t in enumerate(items):
                if t.btih in partials:
                    promoted.append((idx, t))
                else:
                    others.append(t)
            promoted.sort(key=lambda item: (-partials[item[1].btih][0], item[0]))
            return [t for _, t in promoted] + others

        if cfg.prefer_other_aa:
            tiers = (
                [
                    t
                    for t in pool
                    if t.group == OTHER_AA_GROUP and t.source == OTHER_AA_PRIORITY_SOURCE
                ],
                [
                    t
                    for t in pool
                    if t.group == OTHER_AA_GROUP and t.source != OTHER_AA_PRIORITY_SOURCE
                ],
                [t for t in pool if t.group != OTHER_AA_GROUP],
            )
            ranked = []
            for tier_pool in tiers:
                ranked.extend(
                    _promote_partials(
                        rank_candidates(
                            tier_pool,
                            strategy=cfg.strategy,
                            skip_dead=cfg.skip_dead,
                            include_healthy_fallback=cfg.include_healthy_fallback,
                        )
                    )
                )
        else:
            ranked = _promote_partials(
                rank_candidates(
                    pool,
                    strategy=cfg.strategy,
                    skip_dead=cfg.skip_dead,
                    include_healthy_fallback=cfg.include_healthy_fallback,
                )
            )

        if limit is not None:
            return ranked[:limit]
        return ranked


def urgency_score(t: ATorTorrent) -> float:
    """Exact urgency score from ATor seed-picker.js (lower = more urgent)."""
    return (
        t.live_seeders
        + 0.3 * max(0, t.live_leechers)
        + SWARM_BONUS.get(t.swarm_state, 0.0)
        + TREND_BONUS.get(t.trend, 0.0)
    )


def rank_candidates(
    candidates: list[ATorTorrent],
    strategy: str = "critical-endangered",
    skip_dead: bool = True,
    include_healthy_fallback: bool = True,
    prefer_other_aa: bool = False,
) -> list[ATorTorrent]:
    """Rank candidate ATorTorrent rows using ATor's strategies (deterministic)."""
    if not candidates:
        return []

    if prefer_other_aa:
        other_aa_meta = [
            t
            for t in candidates
            if t.group == OTHER_AA_GROUP and t.source == OTHER_AA_PRIORITY_SOURCE
        ]
        other_aa_rest = [
            t
            for t in candidates
            if t.group == OTHER_AA_GROUP and t.source != OTHER_AA_PRIORITY_SOURCE
        ]
        rest = [t for t in candidates if t.group != OTHER_AA_GROUP]
        return (
            rank_candidates(
                other_aa_meta,
                strategy=strategy,
                skip_dead=skip_dead,
                include_healthy_fallback=include_healthy_fallback,
                prefer_other_aa=False,
            )
            + rank_candidates(
                other_aa_rest,
                strategy=strategy,
                skip_dead=skip_dead,
                include_healthy_fallback=include_healthy_fallback,
                prefer_other_aa=False,
            )
            + rank_candidates(
                rest,
                strategy=strategy,
                skip_dead=skip_dead,
                include_healthy_fallback=include_healthy_fallback,
                prefer_other_aa=False,
            )
        )

    if strategy == "critical-endangered":
        allowed = {"critical", "endangered"}
        if include_healthy_fallback:
            allowed.add("healthy")
        if not skip_dead:
            allowed.add("dead")
        tier_rank = {"critical": 0, "endangered": 1, "healthy": 2, "dead": 3, "unknown": 4}
        filtered = [t for t in candidates if t.danger in allowed]
        return sorted(
            filtered,
            key=lambda t: (tier_rank.get(t.danger, 4), urgency_score(t), t.btih),
        )

    if strategy == "mixed-rescue":
        buckets: dict[str, list[ATorTorrent]] = {
            "dead": [],
            "critical": [],
            "endangered": [],
            "healthy": [],
        }
        for t in candidates:
            if t.danger in buckets:
                buckets[t.danger].append(t)
        for b in buckets.values():
            b.sort(key=lambda t: (urgency_score(t), t.btih))

        order = (
            ["critical", "endangered", "healthy"]
            if skip_dead
            else ["critical", "endangered", "dead"]
        )
        indices = {k: 0 for k in order}
        result: list[ATorTorrent] = []
        while True:
            progressed = False
            for level in order:
                b = buckets[level]
                idx = indices[level]
                if idx < len(b):
                    result.append(b[idx])
                    indices[level] = idx + 1
                    progressed = True
            if not progressed:
                break
        return result

    if strategy == "danger-first":
        return sorted(
            candidates,
            key=lambda t: (DANGER_ORDER.get(t.danger, 4), urgency_score(t), t.btih),
        )

    if strategy == "anna-formula":
        return sorted(
            candidates,
            key=lambda t: (
                SWARM_BONUS.get(t.swarm_state, 0.0),
                t.anna_score if t.anna_score >= 0 else 1e9,
                t.btih,
            ),
        )

    if strategy == "smallest-first":
        return sorted(
            candidates,
            key=lambda t: (SWARM_BONUS.get(t.swarm_state, 0.0), t.data_size_gb, t.btih),
        )

    if strategy == "biggest-impact":
        return sorted(
            candidates,
            key=lambda t: (
                SWARM_BONUS.get(t.swarm_state, 0.0),
                DANGER_ORDER.get(t.danger, 4),
                -t.data_size_gb,
                t.btih,
            ),
        )

    raise ValueError(f"Unknown selection strategy: {strategy!r}")


def read_torrent_root_name(torrent_path: str | Path) -> str | None:
    """Extract top-level info['name'] from a bencoded .torrent file without external deps."""
    try:
        data = Path(torrent_path).read_bytes()
    except OSError:
        return None
    try:
        parsed, _ = _bdecode_at(data, 0, skip_pieces=True)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    info = parsed.get(b"info")
    if not isinstance(info, dict):
        return None
    raw_name = info.get(b"name.utf-8") or info.get(b"name")
    if isinstance(raw_name, bytes):
        return raw_name.decode("utf-8", errors="replace")
    return None


def _bdecode_at(buf: bytes, pos: int, skip_pieces: bool = True) -> tuple[Any, int]:
    """Minimal fast bencode decoder (optionally skipping huge 'pieces' byte strings)."""
    n = len(buf)
    if pos >= n:
        raise ValueError("Unexpected EOF in bencode")
    ch = buf[pos : pos + 1]

    if ch == b"i":
        end = buf.index(b"e", pos + 1)
        return int(buf[pos + 1 : end]), end + 1

    if ch == b"l":
        pos += 1
        items: list[Any] = []
        while pos < n and buf[pos : pos + 1] != b"e":
            val, pos = _bdecode_at(buf, pos, skip_pieces=skip_pieces)
            items.append(val)
        return items, pos + 1

    if ch == b"d":
        pos += 1
        result: dict[bytes, Any] = {}
        while pos < n and buf[pos : pos + 1] != b"e":
            key, pos = _bdecode_at(buf, pos, skip_pieces=False)
            if skip_pieces and key == b"pieces" and buf[pos : pos + 1].isdigit():
                colon = buf.index(b":", pos)
                length = int(buf[pos:colon])
                pos = colon + 1 + length
                result[key] = b""
            else:
                val, pos = _bdecode_at(buf, pos, skip_pieces=skip_pieces)
                result[key] = val
        return result, pos + 1

    if ch.isdigit():
        colon = buf.index(b":", pos)
        length = int(buf[pos:colon])
        start = colon + 1
        end = start + length
        if end > n:
            raise ValueError("Truncated bencode string")
        return buf[start:end], end

    raise ValueError(f"Invalid bencode token at {pos}: {ch!r}")
