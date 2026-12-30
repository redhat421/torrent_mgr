"""Unit tests for ATor catalog loading, ranking strategies, and bencode root name parsing."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from torrent_mgr.ator import ATorCatalog, rank_candidates, read_torrent_root_name
from torrent_mgr.config import Config
from torrent_mgr.models import ATorTorrent


def _make_row(
    btih: str,
    name: str,
    group: str = "managed_by_aa",
    source: str = "academia_edu",
    danger: str = "critical",
    live_seeders: int = 1,
    live_leechers: int = 2,
    size_gb: float = 10.0,
    anna_score: float = 5.0,
    trend: str = "stable",
    obsolete: bool = False,
    is_metadata: bool = False,
) -> dict:
    return {
        "btih": btih,
        "name": name,
        "group": group,
        "source": source,
        "danger": danger,
        "live_seeders": live_seeders,
        "live_leechers": live_leechers,
        "data_size_gb": size_gb,
        "anna_score": anna_score,
        "trend": trend,
        "obsolete": obsolete,
        "is_metadata": is_metadata,
    }


class TestATorCatalog(unittest.TestCase):
    def test_local_mapping_and_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t1 = root / "managed_by_aa" / "academia_edu" / "a.torrent"
            t2 = root / "managed_by_aa" / "academia_edu" / "dead.torrent"
            t3 = root / "external" / "scihub" / "s.torrent"
            for p in (t1, t2, t3):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"d4:infod4:name4:testee")

            cfg = Config(torrents_root=str(root), strategy="critical-endangered", skip_dead=True)
            cat = ATorCatalog(cfg)
            cat.load_from_payload(
                {
                    "stats": {"total": 4, "scrape_time": "2026-12-23T00:00:00Z"},
                    "rows": [
                        _make_row("1" * 40, "a.torrent", danger="critical", live_seeders=1, size_gb=20.0),
                        _make_row("2" * 40, "dead.torrent", danger="dead", live_seeders=0, size_gb=5.0),
                        _make_row("3" * 40, "s.torrent", group="external", source="scihub", danger="endangered", live_seeders=3, size_gb=15.0),
                        _make_row("4" * 40, "missing.torrent", danger="critical", live_seeders=1, size_gb=5.0),
                        _make_row("5" * 40, "a.torrent", danger="critical", live_seeders=1, obsolete=True),
                    ],
                }
            )

            self.assertEqual(cat.local_matched_count, 4)  # includes obsolete matching filename
            cands = cat.get_candidates(excluded_btihs=set())
            # Excludes dead (skip_dead=True), missing.torrent (no local file), obsolete
            self.assertEqual([c.btih for c in cands], ["1" * 40, "3" * 40])

            # Respect max_size_gb budget
            small = cat.get_candidates(excluded_btihs=set(), max_size_gb=16.0)
            self.assertEqual([c.btih for c in small], ["3" * 40])

            # Respect source filter
            cfg.include_sources = ["scihub"]
            only_sci = cat.get_candidates(excluded_btihs=set())
            self.assertEqual([c.btih for c in only_sci], ["3" * 40])

            # Respect exclude_groups filter and verify facet counts
            cfg.include_sources = []
            cfg.exclude_groups = ["external"]
            no_ext = cat.get_candidates(excluded_btihs=set())
            self.assertEqual([c.btih for c in no_ext], ["1" * 40])
            self.assertEqual(cat.group_counts["managed_by_aa"], {"total": 3, "local": 2})
            self.assertEqual(cat.group_counts["external"], {"total": 1, "local": 1})
            self.assertEqual(cat.source_counts["scihub"], {"total": 1, "local": 1, "group": "external"})

    def test_prefer_partial_stalled_respects_strategy_and_orders_by_progress(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for fname in ("crit_fresh.torrent", "endang_40.torrent", "endang_75.torrent", "dead_80.torrent"):
                p = root / "managed_by_aa" / "academia_edu" / fname
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"d4:infod4:name4:testee")

            cfg = Config(
                torrents_root=str(root),
                strategy="critical-endangered",
                skip_dead=True,
                prefer_partial_stalled=True,
            )
            cat = ATorCatalog(cfg)
            cat.load_from_payload(
                {
                    "stats": {"total": 4},
                    "rows": [
                        _make_row("1" * 40, "crit_fresh.torrent", danger="critical", live_seeders=1, size_gb=10.0),
                        _make_row("2" * 40, "endang_40.torrent", danger="endangered", live_seeders=4, size_gb=100.0),
                        _make_row("3" * 40, "endang_75.torrent", danger="endangered", live_seeders=5, size_gb=100.0),
                        _make_row("4" * 40, "dead_80.torrent", danger="dead", live_seeders=0, size_gb=10.0),
                    ],
                }
            )

            partials = {
                "2" * 40: (40.0, 40.0),
                "3" * 40: (75.0, 75.0),
                "4" * 40: (80.0, 8.0),  # dead -> must NOT bypass skip_dead!
            }
            # Budget 30 GB: endang_75 needs only 25 GB remaining (fits!), endang_40 needs 60 GB (doesn't fit!)
            cands_budget = cat.get_candidates(
                excluded_btihs=set(), max_size_gb=30.0, partial_stalled=partials
            )
            self.assertEqual([c.btih for c in cands_budget], ["3" * 40, "1" * 40])

            # Budget 200 GB: both eligible partials promoted ahead of crit_fresh, ordered 75% then 40%; dead still excluded
            cands_all = cat.get_candidates(
                excluded_btihs=set(), max_size_gb=200.0, partial_stalled=partials
            )
            self.assertEqual([c.btih for c in cands_all], ["3" * 40, "2" * 40, "1" * 40])

            # When prefer_partial_stalled=False, normal ATor strategy order applies
            cfg.prefer_partial_stalled = False
            cands_off = cat.get_candidates(
                excluded_btihs=set(), max_size_gb=200.0, partial_stalled=partials
            )
            self.assertEqual([c.btih for c in cands_off], ["1" * 40, "2" * 40, "3" * 40])

            # Separate completed filesystem bound (max_total_size_gb):
            # endang_75 needs 25 GB remaining on download disk (<= 30) but 100 GB total on completed disk:
            # excluded when max_total_size_gb=80.0, included when max_total_size_gb=120.0.
            cfg.prefer_partial_stalled = True
            cands_comp_tight = cat.get_candidates(
                excluded_btihs=set(),
                max_size_gb=30.0,
                max_total_size_gb=80.0,
                partial_stalled=partials,
            )
            self.assertEqual([c.btih for c in cands_comp_tight], ["1" * 40])

            cands_comp_ok = cat.get_candidates(
                excluded_btihs=set(),
                max_size_gb=30.0,
                max_total_size_gb=120.0,
                partial_stalled=partials,
            )
            self.assertEqual([c.btih for c in cands_comp_ok], ["3" * 40, "1" * 40])

    def test_refresh_304_on_cold_start_uses_cache_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "ator_cache.json"
            payload = {
                "stats": {"total": 1},
                "rows": [_make_row("1" * 40, "a.torrent", danger="critical", live_seeders=1)],
            }
            cache.write_text(json.dumps(payload), encoding="utf-8")

            cfg = Config(
                torrents_root=str(root),
                ator_cache_file=str(cache),
                ator_data_url="https://primary.example/swarm_triage.json",
                ator_fallback_url="https://fallback.example/404.json",
            )
            cat = ATorCatalog(cfg)
            calls: list[tuple[str, str | None]] = []

            def fake_fetch(url: str, etag: str | None = None):
                calls.append((url, etag))
                if url == cfg.ator_data_url and etag == '"abc"':
                    return None, '"abc"', True
                raise AssertionError(f"Unexpected URL fetch: {url} etag={etag}")

            with patch.object(cat, "_fetch_url", side_effect=fake_fetch):
                updated = cat.refresh(force=False, cached_etag='"abc"')

            self.assertTrue(updated)
            self.assertEqual(len(cat.rows), 1)
            self.assertEqual(calls, [(cfg.ator_data_url, '"abc"')])
            self.assertIn("unchanged", cat.last_source_used)

    def test_refresh_skips_etag_when_cache_missing_and_recovers_corrupt_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "ator_cache.json"
            payload = {
                "stats": {"total": 1},
                "rows": [_make_row("1" * 40, "a.torrent", danger="critical", live_seeders=1)],
            }

            cfg = Config(
                torrents_root=str(root),
                ator_cache_file=str(cache),
                ator_data_url="https://primary.example/swarm_triage.json",
            )

            # Case 1: cache file missing -> must NOT send stale ETag
            cat1 = ATorCatalog(cfg)
            seen_etags: list[str | None] = []

            def fake_fetch_missing(url: str, etag: str | None = None):
                seen_etags.append(etag)
                return payload, '"fresh"', False

            with patch.object(cat1, "_fetch_url", side_effect=fake_fetch_missing):
                cat1.refresh(force=False, cached_etag='"stale"')
            self.assertEqual(seen_etags, [None])
            self.assertTrue(cache.is_file())

            # Case 2: cache file exists but is corrupt, primary returns 304 -> retries with etag=None
            cache.write_text("{corrupt", encoding="utf-8")
            cat2 = ATorCatalog(cfg)
            seen_etags_2: list[str | None] = []

            def fake_fetch_corrupt(url: str, etag: str | None = None):
                seen_etags_2.append(etag)
                if etag is not None:
                    return None, etag, True
                return payload, '"recovered"', False

            with patch.object(cat2, "_fetch_url", side_effect=fake_fetch_corrupt):
                cat2.refresh(force=False, cached_etag='"stale"')
            self.assertEqual(seen_etags_2, ['"stale"', None])
            self.assertEqual(len(cat2.rows), 1)
            self.assertEqual(cat2.etag, '"recovered"')

    def test_ranking_strategies(self) -> None:
        rows = [
            ATorTorrent.from_raw(_make_row("a" * 40, "dead", danger="dead", live_seeders=0, live_leechers=5, size_gb=50.0, anna_score=-1)),
            ATorTorrent.from_raw(_make_row("b" * 40, "crit_bleed", danger="critical", live_seeders=1, live_leechers=4, size_gb=30.0, anna_score=2.0, trend="hemorrhaging"), "/tmp/b"),
            ATorTorrent.from_raw(_make_row("c" * 40, "crit_stable", danger="critical", live_seeders=2, live_leechers=1, size_gb=10.0, anna_score=4.0, trend="stable"), "/tmp/c"),
            ATorTorrent.from_raw(_make_row("d" * 40, "endang", danger="endangered", live_seeders=3, live_leechers=10, size_gb=80.0, anna_score=1.5, trend="bleeding"), "/tmp/d"),
            ATorTorrent.from_raw(_make_row("e" * 40, "healthy", danger="healthy", live_seeders=10, live_leechers=1, size_gb=5.0, anna_score=12.0), "/tmp/e"),
        ]

        r_ce = rank_candidates(rows, strategy="critical-endangered", skip_dead=True)
        self.assertEqual([x.name for x in r_ce], ["crit_bleed", "crit_stable", "endang", "healthy"])

        r_mix = rank_candidates(rows, strategy="mixed-rescue", skip_dead=True)
        # Round-robin: critical[0], endangered[0], healthy[0], critical[1]
        self.assertEqual([x.name for x in r_mix], ["crit_bleed", "endang", "healthy", "crit_stable"])

        r_df = rank_candidates(rows, strategy="danger-first", skip_dead=False)
        self.assertEqual(r_df[0].name, "dead")
        self.assertEqual(r_df[1].name, "crit_bleed")

        r_anna = rank_candidates(rows, strategy="anna-formula", skip_dead=True)
        # supply-limited rows first (crit_bleed & endang both have leechers > seeders), then by anna_score
        self.assertEqual(r_anna[0].name, "endang")
        self.assertEqual(r_anna[1].name, "crit_bleed")

        r_small = rank_candidates(rows, strategy="smallest-first", skip_dead=True)
        self.assertEqual(r_small[0].name, "crit_bleed")  # supply-limited bonus comes first

        r_big = rank_candidates(rows, strategy="biggest-impact", skip_dead=True)
        self.assertEqual(r_big[0].name, "crit_bleed")  # supply-limited + critical

    def test_prefer_other_aa_prioritizes_other_aa_before_all_other_torrents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            specs = [
                ("1" * 40, "managed_crit.torrent", "managed_by_aa", "academia_edu", "critical", 1, 5, 10.0, 1.0),
                ("2" * 40, "ext_crit.torrent", "external", "scihub", "critical", 1, 3, 10.0, 2.0),
                ("3" * 40, "other_healthy_hi.torrent", "other_aa", "aa_misc_data", "healthy", 15, 2, 5.0, 15.0),
                ("4" * 40, "other_healthy_lo.torrent", "other_aa", "spotify", "healthy", 7, 8, 20.0, 8.0),
                ("5" * 40, "other_crit.torrent", "other_aa", "aa_misc_data", "critical", 2, 10, 50.0, 3.0),
                ("6" * 40, "other_dead.torrent", "other_aa", "aa_derived_mirror_metadata", "dead", 0, 5, 5.0, -1.0),
                ("7" * 40, "other_meta_healthy.torrent", "other_aa", "aa_derived_mirror_metadata", "healthy", 53, 84, 15.0, 40.0),
                ("8" * 40, "other_meta_endang.torrent", "other_aa", "aa_derived_mirror_metadata", "endangered", 4, 2, 12.0, 12.0),
            ]
            raw_rows = []
            for btih, fname, grp, src, danger, s, l, sz, score in specs:
                p = root / grp / src / fname
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"d4:infod4:name4:testee")
                raw_rows.append(
                    _make_row(
                        btih,
                        fname,
                        group=grp,
                        source=src,
                        danger=danger,
                        live_seeders=s,
                        live_leechers=l,
                        size_gb=sz,
                        anna_score=score,
                    )
                )

            cfg = Config(
                torrents_root=str(root),
                strategy="critical-endangered",
                skip_dead=True,
                include_healthy_fallback=True,
                prefer_partial_stalled=True,
                prefer_other_aa=False,
            )
            cat = ATorCatalog(cfg)
            cat.load_from_payload({"stats": {"total": len(raw_rows)}, "rows": raw_rows})

            # Disabled (default): normal strategy order (all critical, then endangered, then healthy)
            off_order = [c.name for c in cat.get_candidates(excluded_btihs=set())]
            self.assertEqual(
                off_order,
                [
                    "ext_crit.torrent",
                    "managed_crit.torrent",
                    "other_crit.torrent",
                    "other_meta_endang.torrent",
                    "other_healthy_lo.torrent",
                    "other_healthy_hi.torrent",
                    "other_meta_healthy.torrent",
                ],
            )

            # Enabled: other_aa/aa_derived_mirror_metadata FIRST, then rest of other_aa, then all other groups!
            # Dead aa_derived_mirror_metadata torrent still excluded by skip_dead=True.
            cfg.prefer_other_aa = True
            on_order = [c.name for c in cat.get_candidates(excluded_btihs=set())]
            self.assertEqual(
                on_order,
                [
                    "other_meta_endang.torrent",
                    "other_meta_healthy.torrent",
                    "other_crit.torrent",
                    "other_healthy_lo.torrent",
                    "other_healthy_hi.torrent",
                    "ext_crit.torrent",
                    "managed_crit.torrent",
                ],
            )

            # Interaction with prefer_partial_stalled=True:
            # within each tier (aa_derived_mirror_metadata -> other_aa rest -> non-other_aa), partials precede fresh
            partials = {
                "1" * 40: (80.0, 8.0),  # managed_crit partial (80%)
                "3" * 40: (40.0, 2.0),  # other_healthy_hi partial (40%)
                "7" * 40: (25.0, 3.75),  # other_meta_healthy partial (25%)
            }
            partial_order = [
                c.name for c in cat.get_candidates(excluded_btihs=set(), partial_stalled=partials)
            ]
            self.assertEqual(
                partial_order,
                [
                    "other_meta_healthy.torrent",  # aa_derived_mirror_metadata partial first
                    "other_meta_endang.torrent",   # remaining aa_derived_mirror_metadata
                    "other_healthy_hi.torrent",    # rest of other_aa partial next
                    "other_crit.torrent",          # remaining other_aa by strategy
                    "other_healthy_lo.torrent",
                    "managed_crit.torrent",        # non-other_aa partial next
                    "ext_crit.torrent",            # remaining non-other_aa
                ],
            )

            # Disk budget skips oversized other_aa torrent (50 GB) and still picks fitting aa_derived_mirror_metadata first
            budget_order = [c.name for c in cat.get_candidates(excluded_btihs=set(), max_size_gb=25.0)]
            self.assertEqual(
                budget_order,
                [
                    "other_meta_endang.torrent",
                    "other_meta_healthy.torrent",
                    "other_healthy_lo.torrent",
                    "other_healthy_hi.torrent",
                    "ext_crit.torrent",
                    "managed_crit.torrent",
                ],
            )

            # Hard filters (include_healthy_fallback=False / exclude_sources / exclude_groups) are still respected
            cfg.include_healthy_fallback = False
            no_healthy = [c.name for c in cat.get_candidates(excluded_btihs=set())]
            self.assertEqual(
                no_healthy,
                [
                    "other_meta_endang.torrent",
                    "other_crit.torrent",
                    "ext_crit.torrent",
                    "managed_crit.torrent",
                ],
            )

            cfg.include_healthy_fallback = True
            cfg.exclude_sources = ["aa_derived_mirror_metadata"]
            excluded_meta = [c.name for c in cat.get_candidates(excluded_btihs=set())]
            self.assertEqual(
                excluded_meta,
                [
                    "other_crit.torrent",
                    "other_healthy_lo.torrent",
                    "other_healthy_hi.torrent",
                    "ext_crit.torrent",
                    "managed_crit.torrent",
                ],
            )

            cfg.exclude_sources = []
            cfg.exclude_groups = ["other_aa"]
            excluded_other_aa = [c.name for c in cat.get_candidates(excluded_btihs=set())]
            self.assertEqual(excluded_other_aa, ["ext_crit.torrent", "managed_crit.torrent"])

            # Verify tier ordering (aa_derived_mirror_metadata -> other_aa rest -> non-other_aa) across every ATor strategy
            cfg.exclude_groups = []
            eligible_rows = [r for r in cat.rows if r.danger != "dead"]
            for strat in (
                "critical-endangered",
                "mixed-rescue",
                "danger-first",
                "anna-formula",
                "smallest-first",
                "biggest-impact",
            ):
                ranked = rank_candidates(eligible_rows, strategy=strat, skip_dead=True, prefer_other_aa=True)
                self.assertEqual(len(ranked), 7, f"strategy={strat}")
                self.assertEqual(
                    [(r.group, r.source == "aa_derived_mirror_metadata") for r in ranked[:5]],
                    [
                        ("other_aa", True),
                        ("other_aa", True),
                        ("other_aa", False),
                        ("other_aa", False),
                        ("other_aa", False),
                    ],
                    f"strategy={strat} failed to rank aa_derived_mirror_metadata first inside other_aa",
                )
                self.assertEqual(
                    {r.group for r in ranked[5:]},
                    {"external", "managed_by_aa"},
                    f"strategy={strat} failed to place non-other_aa last",
                )

    def test_bencode_root_name_parser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "test.torrent"
            # Bencoded dict with pieces and name
            raw = b"d8:announce15:http://test/ann4:infod4:name11:my_dir_name6:pieces20:01234567890123456789ee"
            p.write_bytes(raw)
            self.assertEqual(read_torrent_root_name(p), "my_dir_name")

        # Also test against a real local torrent file if present
        real = Path(
            "/var/data/books/torrents/anna/managed_by_aa/academia_edu/"
            "annas_archive_data__aacid__upload_files_academia_edu__20260327T152841Z--20260327T152842Z.torrent"
        )
        if real.is_file():
            self.assertEqual(
                read_torrent_root_name(real),
                "annas_archive_data__aacid__upload_files_academia_edu__20260327T152841Z--20260327T152842Z",
            )


if __name__ == "__main__":
    unittest.main()
