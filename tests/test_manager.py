"""End-to-end unit tests for TorrentManager reconciliation, stall/seed eviction, and dynamic scaling."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from torrent_mgr.ator import ATorCatalog
from torrent_mgr.config import Config
from torrent_mgr.manager import TorrentManager
from torrent_mgr.models import DelugeDaemonStatus, DelugeTorrent
from torrent_mgr.state import StateStore


class FakeDelugeClient:
    """In-memory mock of DelugeConsoleClient recording add/remove calls."""

    def __init__(self) -> None:
        self.torrents: dict[str, DelugeTorrent] = {}
        self.download_rate_bps: float = 0.0
        self.upload_rate_bps: float = 0.0
        self.added_calls: list[tuple[str, str, str]] = []
        self.removed_calls: list[tuple[str, bool]] = []
        self.paused_calls: list[list[str]] = []
        self.resumed_calls: list[list[str]] = []

    def get_status(self) -> DelugeDaemonStatus:
        counts: dict[str, int] = {}
        for t in self.torrents.values():
            counts[t.state] = counts.get(t.state, 0) + 1
        return DelugeDaemonStatus(
            download_rate_bps=self.download_rate_bps,
            upload_rate_bps=self.upload_rate_bps,
            dht_nodes=200,
            total_torrents=len(self.torrents),
            state_counts=counts,
        )

    def get_torrents(self) -> dict[str, DelugeTorrent]:
        return {k: v for k, v in self.torrents.items()}

    def add_torrent(self, torrent_file, download_path, move_completed_path) -> str:
        tpath = Path(torrent_file)
        self.added_calls.append((str(tpath), str(download_path), str(move_completed_path)))
        # Infer btih from filename prefix if formatted as "<btih>.torrent" or look up by name
        stem = tpath.stem
        btih = stem if len(stem) == 40 else (stem.ljust(40, "0")[:40])
        self.torrents[btih] = DelugeTorrent(
            btih=btih,
            name=tpath.name,
            state="Downloading",
            download_rate_bps=0.0,
            total_size_bytes=10 * (1024**3),
            total_done_bytes=0,
            progress=0.0,
            is_finished=False,
            download_location=str(download_path),
        )
        return "added"

    def remove_torrent(self, btih: str, remove_data: bool = False) -> None:
        self.removed_calls.append((btih, remove_data))
        self.torrents.pop(btih, None)

    def pause_torrents(self, btihs) -> list[str]:
        ids = [str(b).strip().lower() for b in btihs]
        if not ids:
            return []
        self.paused_calls.append(list(ids))
        for btih in ids:
            if btih in self.torrents:
                self.torrents[btih].state = "Paused"
                self.torrents[btih].download_rate_bps = 0.0
                self.torrents[btih].upload_rate_bps = 0.0
        return ids

    def resume_torrents(self, btihs) -> list[str]:
        ids = [str(b).strip().lower() for b in btihs]
        if not ids:
            return []
        self.resumed_calls.append(list(ids))
        for btih in ids:
            if btih in self.torrents:
                t = self.torrents[btih]
                t.state = "Seeding" if t.is_finished else "Downloading"
        return ids


def _setup_env(td: str, **cfg_overrides):
    root = Path(td)
    torrents_root = root / "torrents"
    dest_base = root / "dest" / "anna"
    dest_base.mkdir(parents=True, exist_ok=True)

    rows = []
    for i in range(10):
        btih = f"{i:040x}"
        name = f"{btih}.torrent"
        group = "managed_by_aa"
        source = "academia_edu"
        tfile = torrents_root / group / source / name
        tfile.parent.mkdir(parents=True, exist_ok=True)
        root_dir = f"root_{i}".encode("ascii")
        tfile.write_bytes(b"d4:infod4:name" + str(len(root_dir)).encode() + b":" + root_dir + b"ee")
        rows.append(
            {
                "btih": btih,
                "name": name,
                "group": group,
                "source": source,
                "data_size_gb": 10.0,
                "live_seeders": 1 + (i % 3),
                "live_leechers": 5,
                "danger": "critical" if (1 + (i % 3)) <= 2 else "endangered",
                "anna_score": float(i),
                "trend": "stable",
                "obsolete": False,
                "is_metadata": False,
            }
        )

    defaults = dict(
        torrents_root=str(torrents_root),
        dest_base=str(dest_base),
        state_file=str(root / "state.json"),
        ator_cache_file=str(root / "ator_cache.json"),
        min_concurrent_downloads=2,
        max_concurrent_downloads=5,
        max_adds_per_cycle=2,
        target_download_speed_mbps=10.0,
        scale_up_cooldown_seconds=100,
        startup_grace_seconds=300,
        zero_progress_stall_seconds=600,
        stall_timeout_seconds=1200,
        remove_stalled_data=False,
        retry_cooldown_hours=1.0,
        max_retries=2,
        seed_max_ratio=1.0,
        seed_max_time_hours=2.0,
        seed_limit_mode="either",
        min_free_disk_gb=50.0,
    )
    defaults.update(cfg_overrides)
    cfg = Config(**defaults)
    state = StateStore(cfg.state_file)
    deluge = FakeDelugeClient()
    ator = ATorCatalog(cfg)
    ator.load_from_payload({"stats": {"total": len(rows)}, "rows": rows})
    mgr = TorrentManager(cfg, state, deluge, ator)
    return mgr, deluge, state, ator, dest_base


def _fake_disk_usage(free_gb: float = 500.0):
    total = int(1000 * (1024**3))
    free = int(free_gb * (1024**3))
    used = total - free
    return shutil._ntuple_diskusage(total, used, free)


class TestTorrentManager(unittest.TestCase):
    def test_dynamic_scaling_paths_and_speed_hold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, dest_base = _setup_env(td)
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                # Cycle 1: fills min_concurrent_downloads=2
                s1 = mgr.run_cycle(now=1000.0)
                self.assertEqual(len(s1["added"]), 2)
                self.assertEqual(len(deluge.added_calls), 2)
                # Verify exact -p .../dl and -m ... layout
                _tf, dl_dir, move_dir = deluge.added_calls[0]
                self.assertEqual(dl_dir, str(dest_base / "managed_by_aa" / "academia_edu" / "dl"))
                self.assertEqual(move_dir, str(dest_base / "managed_by_aa" / "academia_edu"))

                # Cycle 2 at t=1050 (within scale_up_cooldown=100): should NOT scale up
                s2 = mgr.run_cycle(now=1050.0)
                self.assertEqual(len(s2["added"]), 0)

                # Cycle 3 at t=1150 (past cooldown, speed=0 < target 10 MiB/s): scales up by max_adds_per_cycle=2
                s3 = mgr.run_cycle(now=1150.0)
                self.assertEqual(len(s3["added"]), 2)
                self.assertEqual(len(deluge.torrents), 4)

                # Cycle 4 at t=1300 with speed >= target (15 MiB/s): holds steady
                deluge.download_rate_bps = 15 * (1024**2)
                mgr._recent_dl_rates.clear()
                s4 = mgr.run_cycle(now=1300.0)
                self.assertEqual(len(s4["added"]), 0)
                self.assertEqual(len(deluge.torrents), 4)

    def test_stall_eviction_keeps_partial_data_and_backs_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, _dest = _setup_env(
                td, min_concurrent_downloads=1, max_concurrent_downloads=1, max_adds_per_cycle=1
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                btih = s1["added"][0]

                # During grace period (t=1200 < 1000+300): NOT evicted
                s2 = mgr.run_cycle(now=1200.0)
                self.assertEqual(s2["removed_stalled"], [])

                # Past grace & zero_progress_stall_seconds=600 (t=1650): evicted WITHOUT removing data
                s3 = mgr.run_cycle(now=1650.0)
                self.assertEqual(s3["removed_stalled"], [btih])
                self.assertEqual(deluge.removed_calls, [(btih, False)])

                rec = state.get_record(btih)
                self.assertIsNotNone(rec)
                self.assertEqual(rec.status, "stalled_cooldown")
                self.assertEqual(rec.retry_count, 1)
                self.assertAlmostEqual(rec.cooldown_until, 1650.0 + 3600.0)
                # And a replacement torrent was added in the same cycle!
                self.assertEqual(len(s3["added"]), 1)
                self.assertNotEqual(s3["added"][0], btih)

    def test_completed_torrent_waits_for_moving_and_never_deletes_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, dest_base = _setup_env(
                td, min_concurrent_downloads=1, max_concurrent_downloads=1, max_adds_per_cycle=1
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                btih = s1["added"][0]

                # Moving state: must NEVER be evicted even if ratio is high
                deluge.torrents[btih].state = "Moving"
                deluge.torrents[btih].is_finished = True
                deluge.torrents[btih].progress = 100.0
                deluge.torrents[btih].ratio = 5.0
                s_mov = mgr.run_cycle(now=2000.0)
                self.assertEqual(s_mov["removed_seeded"], [])
                self.assertIn(btih, deluge.torrents)

                # Transition to Seeding below ratio/time limit: recorded as completed, kept seeding
                deluge.torrents[btih].state = "Seeding"
                deluge.torrents[btih].ratio = 0.2
                deluge.torrents[btih].seeding_time_seconds = 600
                deluge.torrents[btih].download_location = str(
                    dest_base / "managed_by_aa" / "academia_edu"
                )
                s_seed1 = mgr.run_cycle(now=2100.0)
                self.assertEqual(s_seed1["completed"], [btih])
                self.assertEqual(s_seed1["removed_seeded"], [])
                self.assertEqual(state.stats["total_completed"], 1)

                # While critical with prefer_rescue_seeding=True, kept seeding even when ratio >= 1.0
                deluge.torrents[btih].ratio = 1.05
                s_seed_keep = mgr.run_cycle(now=2150.0)
                self.assertEqual(s_seed_keep["removed_seeded"], [])
                self.assertIn(btih, deluge.torrents)

                # Once torrent recovers to healthy in ATor, ratio >= 1.0 evicts it with remove_data=False
                _ator.by_btih[btih].danger = "healthy"
                _ator.by_btih[btih].live_seeders = 10
                s_seed2 = mgr.run_cycle(now=2200.0)
                self.assertEqual(s_seed2["removed_seeded"], [btih])
                self.assertEqual(deluge.removed_calls, [(btih, False)])
                self.assertEqual(state.get_record(btih).status, "completed_removed")

    def test_unmanaged_torrents_and_pinned_torrents_are_never_removed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, _dest = _setup_env(
                td, min_concurrent_downloads=1, max_concurrent_downloads=1, max_adds_per_cycle=1
            )
            # Pre-populate an unrelated personal torrent in Deluge
            personal_id = "f" * 40
            deluge.torrents[personal_id] = DelugeTorrent(
                btih=personal_id,
                name="ubuntu.iso",
                state="Downloading",
                download_rate_bps=0.0,
                progress=0.0,
                download_location="/home/nick/Downloads",
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                managed_id = s1["added"][0]
                mgr.toggle_pin(managed_id)

                # Jump far into the future: neither unmanaged nor pinned torrent should be evicted
                s2 = mgr.run_cycle(now=10000.0)
                self.assertEqual(s2["removed_stalled"], [])
                self.assertIn(personal_id, deluge.torrents)
                self.assertIn(managed_id, deluge.torrents)

    def test_disk_budget_and_completed_on_disk_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, dest_base = _setup_env(
                td,
                min_concurrent_downloads=2,
                max_concurrent_downloads=2,
                max_adds_per_cycle=2,
                min_free_disk_gb=50.0,
            )
            # Pre-create completed root directory for candidate 0 on disk (endangered, so not auto-rescue-seeded)
            first_cands = mgr.ator.get_candidates(excluded_btihs=set())
            first_btih = first_cands[0].btih
            _ator.by_btih[first_btih].danger = "endangered"
            _ator.by_btih[first_btih].live_seeders = 4
            # Re-pick with prefer_rescue_seeding=False so first_btih stays first in queue and hits completed_on_disk check
            mgr.config.prefer_rescue_seeding = False
            _ator.by_btih[first_btih].danger = "critical"
            _ator.by_btih[first_btih].live_seeders = 1
            idx = int(first_btih, 16)
            existing_dir = dest_base / "managed_by_aa" / "academia_edu" / f"root_{idx}"
            existing_dir.mkdir(parents=True, exist_ok=True)

            # Free disk is 65 GB, reserve is 50 GB -> budget is 15 GB -> fits only ONE 10 GB torrent!
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(65.0)):
                s1 = mgr.run_cycle(now=1000.0)
                self.assertEqual(s1["skipped_on_disk"], [first_btih])
                self.assertEqual(state.get_record(first_btih).status, "completed_on_disk")
                self.assertEqual(len(s1["added"]), 1)
                self.assertNotEqual(s1["added"][0], first_btih)

    def test_remove_zero_byte_data_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, _dest = _setup_env(
                td,
                min_concurrent_downloads=2,
                max_concurrent_downloads=2,
                max_adds_per_cycle=2,
                remove_stalled_data=False,
                remove_zero_byte_data=True,
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                btih_zero, btih_partial = s1["added"]

                # Simulate partial progress on btih_partial, while btih_zero stays at 0 bytes
                deluge.torrents[btih_partial].total_done_bytes = 1024 * 1024
                deluge.torrents[btih_partial].all_time_download_bytes = 1024 * 1024
                deluge.torrents[btih_partial].progress = 0.5
                mgr.run_cycle(now=1100.0)  # records progress at t=1100

                # At t=1700: btih_zero stalled >= 600s at 0 B -> removed WITH data
                # btih_partial stalled 600s < 1200s -> still active
                s2 = mgr.run_cycle(now=1700.0)
                self.assertEqual(s2["removed_stalled"], [btih_zero])
                self.assertEqual(deluge.removed_calls[-1], (btih_zero, True))

                # At t=2400: btih_partial stalled 1300s >= 1200s with partial bytes -> removed WITHOUT data
                s3 = mgr.run_cycle(now=2400.0)
                self.assertIn(btih_partial, s3["removed_stalled"])
                partial_rm = [c for c in deluge.removed_calls if c[0] == btih_partial]
                self.assertEqual(partial_rm, [(btih_partial, False)])

    def test_manual_remove_respects_remove_zero_byte_data_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, _state, _ator, _dest = _setup_env(
                td,
                min_concurrent_downloads=2,
                max_concurrent_downloads=2,
                max_adds_per_cycle=2,
                remove_zero_byte_data=True,
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                btih_zero, btih_partial = s1["added"]
                deluge.torrents[btih_partial].total_done_bytes = 4096
                deluge.torrents[btih_partial].all_time_download_bytes = 4096
                mgr.run_cycle(now=1050.0)

            res_zero = mgr.manual_remove(btih_zero)
            self.assertTrue(res_zero["remove_data"])
            self.assertEqual(deluge.removed_calls[-1], (btih_zero, True))

            res_partial = mgr.manual_remove(btih_partial)
            self.assertFalse(res_partial["remove_data"])
            self.assertEqual(deluge.removed_calls[-1], (btih_partial, False))

    def test_cli_remove_zero_byte_data_flag(self) -> None:
        from torrent_mgr.main import apply_cli_overrides, build_parser

        parser = build_parser()
        cfg = Config(remove_zero_byte_data=False)
        apply_cli_overrides(cfg, parser.parse_args([]))
        self.assertFalse(cfg.remove_zero_byte_data)

        apply_cli_overrides(cfg, parser.parse_args(["--remove-zero-byte-data"]))
        self.assertTrue(cfg.remove_zero_byte_data)

        apply_cli_overrides(cfg, parser.parse_args(["--no-remove-zero-byte-data"]))
        self.assertFalse(cfg.remove_zero_byte_data)

    def test_cli_prefer_other_aa_flag(self) -> None:
        from torrent_mgr.main import apply_cli_overrides, build_parser

        parser = build_parser()
        cfg = Config(prefer_other_aa=False)
        apply_cli_overrides(cfg, parser.parse_args([]))
        self.assertFalse(cfg.prefer_other_aa)

        apply_cli_overrides(cfg, parser.parse_args(["--prefer-other-aa"]))
        self.assertTrue(cfg.prefer_other_aa)

        apply_cli_overrides(cfg, parser.parse_args(["--no-prefer-other-aa"]))
        self.assertFalse(cfg.prefer_other_aa)

    def test_prefer_other_aa_adds_other_aa_before_critical_other_groups(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, _state, ator, dest_base = _setup_env(
                td,
                min_concurrent_downloads=4,
                max_concurrent_downloads=4,
                max_adds_per_cycle=4,
                prefer_other_aa=True,
            )
            # Add other_aa torrents including a high-seeder healthy aa_derived_mirror_metadata torrent
            torrents_root = Path(mgr.config.torrents_root)
            oa_misc = "a" * 40
            oa_spot = "b" * 40
            oa_meta = "c" * 40
            extra_rows = []
            for btih, src, danger, seeders, sz in (
                (oa_misc, "aa_misc_data", "critical", 1, 5.0),
                (oa_spot, "spotify", "healthy", 25, 12.0),
                (oa_meta, "aa_derived_mirror_metadata", "healthy", 53, 18.0),
            ):
                tfile = torrents_root / "other_aa" / src / f"{btih}.torrent"
                tfile.parent.mkdir(parents=True, exist_ok=True)
                root_dir = f"root_{btih[:4]}".encode("ascii")
                tfile.write_bytes(
                    b"d4:infod4:name" + str(len(root_dir)).encode() + b":" + root_dir + b"ee"
                )
                extra_rows.append(
                    {
                        "btih": btih,
                        "name": f"{btih}.torrent",
                        "group": "other_aa",
                        "source": src,
                        "data_size_gb": sz,
                        "live_seeders": seeders,
                        "live_leechers": 2,
                        "danger": danger,
                        "anna_score": 20.0,
                        "trend": "stable",
                        "obsolete": False,
                        "is_metadata": False,
                    }
                )

            existing_raw = [
                {
                    "btih": r.btih,
                    "name": r.name,
                    "group": r.group,
                    "source": r.source,
                    "data_size_gb": r.data_size_gb,
                    "live_seeders": r.live_seeders,
                    "live_leechers": r.live_leechers,
                    "danger": r.danger,
                    "anna_score": r.anna_score,
                    "trend": r.trend,
                    "obsolete": r.obsolete,
                    "is_metadata": r.is_metadata,
                }
                for r in ator.rows
            ]
            ator.refresh_local_index()
            ator.load_from_payload(
                {"stats": {"total": len(existing_raw) + len(extra_rows)}, "rows": existing_raw + extra_rows}
            )

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                summary = mgr.run_cycle(now=1000.0)

            # Slot 1: aa_derived_mirror_metadata (even though healthy 53s), Slots 2-3: rest of other_aa, Slot 4: managed_by_aa
            self.assertEqual(len(summary["added"]), 4)
            self.assertEqual(summary["added"][:3], [oa_meta, oa_misc, oa_spot])
            self.assertEqual(ator.by_btih[summary["added"][3]].group, "managed_by_aa")
            # Verify Deluge paths for other_aa
            self.assertEqual(
                deluge.added_calls[0][1], str(dest_base / "other_aa" / "aa_derived_mirror_metadata" / "dl")
            )
            self.assertEqual(
                deluge.added_calls[0][2], str(dest_base / "other_aa" / "aa_derived_mirror_metadata")
            )
            self.assertEqual(deluge.added_calls[1][1], str(dest_base / "other_aa" / "aa_misc_data" / "dl"))
            self.assertEqual(deluge.added_calls[1][2], str(dest_base / "other_aa" / "aa_misc_data"))
            self.assertEqual(deluge.added_calls[2][1], str(dest_base / "other_aa" / "spotify" / "dl"))
            self.assertEqual(deluge.added_calls[2][2], str(dest_base / "other_aa" / "spotify"))

    def test_periodic_status_log_every_15_mins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, _state, _ator, _dest = _setup_env(
                td, min_concurrent_downloads=1, max_concurrent_downloads=3, max_adds_per_cycle=1
            )
            self.assertEqual(mgr.config.status_log_interval_seconds, 900)
            deluge.download_rate_bps = 5.5 * (1024**2)
            deluge.upload_rate_bps = 512 * 1024

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(300.0)):
                # First cycle at t=1000 emits initial status line
                with self.assertLogs("torrent_mgr.manager", level="INFO") as cm1:
                    mgr.run_cycle(now=1000.0)
                status_lines_1 = [m for m in cm1.output if "Status [RUNNING]:" in m]
                self.assertEqual(len(status_lines_1), 1)
                self.assertIn("dl=5.50 MiB/s", status_lines_1[0])
                self.assertIn("ul=512.0 KiB/s", status_lines_1[0])
                self.assertIn("active=1 (1..3)", status_lines_1[0])

                # Cycle at t=1899 (899s < 900s): does NOT emit another status line
                with self.assertNoLogs("torrent_mgr.manager", level="INFO"):
                    mgr.run_cycle(now=1899.0)

                # Cycle at t=1900 (900s == 15m): emits next status line
                with self.assertLogs("torrent_mgr.manager", level="INFO") as cm2:
                    mgr.run_cycle(now=1900.0)
                status_lines_2 = [m for m in cm2.output if "Status [RUNNING]:" in m]
                self.assertEqual(len(status_lines_2), 1)

    def test_prefers_partially_downloaded_stalled_torrent_after_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, ator, _dest = _setup_env(
                td,
                min_concurrent_downloads=1,
                max_concurrent_downloads=1,
                max_adds_per_cycle=1,
                startup_grace_seconds=100,
                zero_progress_stall_seconds=200,
                stall_timeout_seconds=400,
                retry_cooldown_hours=1.0,
                max_retries=3,
                prefer_partial_stalled=True,
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                # Pick first torrent (btih_a)
                s1 = mgr.run_cycle(now=1000.0)
                btih_a = s1["added"][0]

                # Simulate partial download (55% = 5.5 GiB) then stall
                deluge.torrents[btih_a].progress = 55.0
                deluge.torrents[btih_a].total_done_bytes = int(5.5 * (1024**3))
                deluge.torrents[btih_a].all_time_download_bytes = int(5.5 * (1024**3))
                mgr.run_cycle(now=1100.0)

                # Make btih_a less urgent than fresh critical torrents (now endangered, 5 seeders)
                # so it would NOT be picked first without partial-stalled preference!
                ator.by_btih[btih_a].danger = "endangered"
                ator.by_btih[btih_a].live_seeders = 5

                # Stall past timeout (1100 + 400 = 1500): btih_a evicted into cooldown, btih_b added
                s2 = mgr.run_cycle(now=1550.0)
                self.assertEqual(s2["removed_stalled"], [btih_a])
                self.assertTrue(state.get_record(btih_a).partial_data_kept)
                btih_b = s2["added"][0]
                self.assertNotEqual(btih_b, btih_a)

                # Wait past cooldown (1550 + 3600 = 5150), while btih_b stalls at 0%
                # btih_a should now appear #1 in next_candidates with is_partial_resume=True
                snap_before = mgr.get_snapshot()
                # Manually check eligibility at t=5200 by running cycle where btih_b stalls out
                s3 = mgr.run_cycle(now=5200.0)
                self.assertEqual(s3["removed_stalled"], [btih_b])
                # btih_a MUST be preferred ahead of fresh critical torrents!
                self.assertEqual(s3["added"], [btih_a])
                rec_a = state.get_record(btih_a)
                self.assertAlmostEqual(rec_a.last_progress_pct, 55.0)
                self.assertEqual(rec_a.retry_count, 1)
                self.assertTrue(any("resuming 55.0%" in e.message for e in state.events))

                # Also verify a stalled partial torrent that turned dead (0 seeders) is NOT picked when skip_dead=True
                deluge.torrents[btih_a].progress = 55.0
                ator.by_btih[btih_a].danger = "dead"
                ator.by_btih[btih_a].live_seeders = 0
                s4 = mgr.run_cycle(now=5700.0)  # btih_a stalls again -> 2h cooldown (until 12900)
                self.assertEqual(s4["removed_stalled"], [btih_a])
                btih_c = s4["added"][0]
                self.assertNotEqual(btih_c, btih_a)

                s5 = mgr.run_cycle(now=13500.0)  # past 2h cooldown, btih_c stalls, btih_a is dead
                self.assertNotIn(btih_a, s5["added"])

    def test_rescue_resumes_seeding_local_dead_and_critical_torrents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, ator, dest_base = _setup_env(
                td,
                min_concurrent_downloads=0,
                max_concurrent_downloads=0,
                max_seeding_torrents=2,
                max_rescue_adds_per_cycle=2,
                prefer_rescue_seeding=True,
            )
            move_dir = dest_base / "managed_by_aa" / "academia_edu"
            move_dir.mkdir(parents=True, exist_ok=True)

            # Set up 4 local torrents:
            # 0: currently seeding, healthy (will be preempted when cap=2 is full)
            # 1: currently seeding, endangered (will be preempted when cap=2 is full)
            # 2: completed on disk (untracked in state.json!), dead with 20 leechers -> #1 rescue!
            # 3: completed_removed in state.json, critical (1s, 5l) -> #2 rescue!
            # 4: completed_removed in state.json, dead, BUT files missing on disk -> must NOT resume!
            b0, b1, b2, b3, b4 = [f"{i:040x}" for i in range(5)]
            ator.by_btih[b0].danger = "healthy"
            ator.by_btih[b0].live_seeders = 10
            ator.by_btih[b1].danger = "endangered"
            ator.by_btih[b1].live_seeders = 4
            ator.by_btih[b2].danger = "dead"
            ator.by_btih[b2].live_seeders = 0
            ator.by_btih[b2].live_leechers = 20
            ator.by_btih[b3].danger = "critical"
            ator.by_btih[b3].live_seeders = 1
            ator.by_btih[b3].live_leechers = 5
            ator.by_btih[b4].danger = "dead"
            ator.by_btih[b4].live_seeders = 0

            # Create completed data on disk for b2 and b3 (NOT b4)
            (move_dir / "root_2").mkdir()
            (move_dir / "root_3").mkdir()

            from torrent_mgr.models import ManagedTorrentRecord

            # Pre-populate b0 and b1 as active Seeding in Deluge & state
            for btih in (b0, b1):
                deluge.torrents[btih] = DelugeTorrent(
                    btih=btih,
                    name=f"{btih}.torrent",
                    state="Seeding",
                    progress=100.0,
                    is_finished=True,
                    ratio=0.1,
                    seeding_time_seconds=600,
                    download_location=str(move_dir),
                )
                state.put_record(
                    ManagedTorrentRecord(
                        btih=btih,
                        name=f"{btih}.torrent",
                        group="managed_by_aa",
                        source="academia_edu",
                        torrent_path=ator.by_btih[btih].local_torrent_path or "",
                        download_path=str(move_dir / "dl"),
                        move_completed_path=str(move_dir),
                        data_size_gb=10.0,
                        status="seeding",
                        completed_at=500.0,
                    )
                )

            # Pre-populate b3 and b4 as completed_removed in state.json
            for btih in (b3, b4):
                state.put_record(
                    ManagedTorrentRecord(
                        btih=btih,
                        name=f"{btih}.torrent",
                        group="managed_by_aa",
                        source="academia_edu",
                        torrent_path=ator.by_btih[btih].local_torrent_path or "",
                        download_path=str(move_dir / "dl"),
                        move_completed_path=str(move_dir),
                        data_size_gb=10.0,
                        status="completed_removed",
                        completed_at=400.0,
                    )
                )

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)

            # Both healthy (b0) and endangered (b1) were preempted (data kept!) to make room for dead (b2) & critical (b3)
            self.assertEqual(s1["removed_seeded"], [b0, b1])
            self.assertEqual(s1["rescue_resumed"], [b2, b3])
            self.assertNotIn(b4, s1["rescue_resumed"])
            self.assertEqual(deluge.removed_calls, [(b0, False), (b1, False)])

            # Verify add_torrent pointed BOTH -p and -m directly at move_dir (NOT move_dir/dl!)
            self.assertEqual(len(deluge.added_calls), 2)
            for _tf, dl_arg, move_arg in deluge.added_calls:
                self.assertEqual(dl_arg, str(move_dir))
                self.assertEqual(move_arg, str(move_dir))

            self.assertEqual(state.stats["total_rescue_resumed"], 2)
            self.assertTrue(state.get_record(b2).rescue_seeding)
            self.assertTrue(state.get_record(b3).rescue_seeding)

            # On subsequent cycle when b2 & b3 are Seeding, a critical(2) on disk must NOT preempt b2 (dead) or b3 (critical 1s)!
            b5 = f"{5:040x}"
            ator.by_btih[b5].danger = "critical"
            ator.by_btih[b5].live_seeders = 2
            (move_dir / "root_5").mkdir()
            for btih in (b2, b3):
                deluge.torrents[btih].state = "Seeding"
                deluge.torrents[btih].is_finished = True
                deluge.torrents[btih].progress = 100.0
                deluge.torrents[btih].ratio = 5.0
                deluge.torrents[btih].seeding_time_seconds = 999999

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s2 = mgr.run_cycle(now=2000.0)
            self.assertEqual(s2["removed_seeded"], [])
            self.assertEqual(s2["rescue_resumed"], [])

    def test_rescue_seed_incomplete_files_never_deletes_data_and_cools_down(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, ator, dest_base = _setup_env(
                td,
                min_concurrent_downloads=0,
                max_concurrent_downloads=0,
                startup_grace_seconds=100,
                zero_progress_stall_seconds=200,
                stall_timeout_seconds=200,
                remove_stalled_data=True,  # even with remove_stalled_data=True, rescue data must NEVER be deleted!
                prefer_rescue_seeding=True,
            )
            move_dir = dest_base / "managed_by_aa" / "academia_edu"
            move_dir.mkdir(parents=True, exist_ok=True)
            b0 = f"{0:040x}"
            ator.by_btih[b0].danger = "dead"
            ator.by_btih[b0].live_seeders = 0
            (move_dir / "root_0").mkdir()

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                self.assertEqual(s1["rescue_resumed"], [b0])

                # Suppose Deluge checked files and found them incomplete (Downloading 90%, 0 B/s)
                deluge.torrents[b0].state = "Downloading"
                deluge.torrents[b0].is_finished = False
                deluge.torrents[b0].progress = 90.0
                mgr.run_cycle(now=1050.0)

                s2 = mgr.run_cycle(now=1400.0)
                self.assertEqual(s2["removed_stalled"], [b0])
                self.assertEqual(deluge.removed_calls[-1], (b0, False))  # NEVER deleted!
                rec = state.get_record(b0)
                self.assertIsNotNone(rec.rescue_cooldown_until)
                self.assertGreater(rec.rescue_cooldown_until, 1400.0)

                # Next cycle within 24h cooldown does NOT re-add it
                s3 = mgr.run_cycle(now=1500.0)
                self.assertEqual(s3["rescue_resumed"], [])

    def test_config_download_and_completed_root_resolution(self) -> None:
        # Legacy dest_base only
        c1 = Config(dest_base="/mnt/disk1/anna")
        self.assertEqual(c1.effective_completed_root, "/mnt/disk1/anna")
        self.assertEqual(c1.effective_download_root, "/mnt/disk1/anna")
        self.assertFalse(c1.has_separate_download_root)

        # download_root + legacy dest_base
        c2 = Config(download_root="/mnt/nvme/dl", dest_base="/mnt/disk1/anna")
        self.assertEqual(c2.effective_download_root, "/mnt/nvme/dl")
        self.assertEqual(c2.effective_completed_root, "/mnt/disk1/anna")
        self.assertTrue(c2.has_separate_download_root)

        # completed_root overrides dest_base
        c3 = Config(
            download_root="/mnt/nvme/dl",
            completed_root="/mnt/disk2/anna",
            dest_base="/mnt/old/anna",
        )
        self.assertEqual(c3.effective_download_root, "/mnt/nvme/dl")
        self.assertEqual(c3.effective_completed_root, "/mnt/disk2/anna")
        self.assertTrue(c3.has_separate_download_root)

        # completed_root only -> download falls back to completed_root
        c4 = Config(completed_root="/mnt/disk2/anna")
        self.assertEqual(c4.effective_download_root, "/mnt/disk2/anna")
        self.assertEqual(c4.effective_completed_root, "/mnt/disk2/anna")
        self.assertFalse(c4.has_separate_download_root)

        # Equal roots (with trailing slash) -> treated as same root (keeps /dl)
        c5 = Config(download_root="/mnt/disk2/anna/", completed_root="/mnt/disk2/anna")
        self.assertFalse(c5.has_separate_download_root)

        # Empty/whitespace strings treated as unset
        c6 = Config(download_root="  ", completed_root="", dest_base="/mnt/disk1/anna")
        self.assertIsNone(c6.download_root)
        self.assertIsNone(c6.completed_root)
        self.assertEqual(c6.effective_completed_root, "/mnt/disk1/anna")

        # Missing both completed_root and dest_base fails validation
        c_bad = Config(dest_base="", completed_root=None)
        with self.assertRaises(ValueError):
            c_bad.validate()

        # config.example.json loads cleanly
        example_cfg = Config.load(Path(__file__).resolve().parent.parent / "config.example.json")
        self.assertIsNone(example_cfg.download_root)
        self.assertEqual(example_cfg.effective_completed_root, "/var/data/disks/140/anna")

    def test_cli_download_and_completed_root_flags(self) -> None:
        from torrent_mgr.main import apply_cli_overrides, build_parser

        parser = build_parser()
        cfg = Config(dest_base="/old")
        apply_cli_overrides(
            cfg,
            parser.parse_args(["--download-root", "/nvme/dl", "--completed-root", "/hdd/done"]),
        )
        self.assertEqual(cfg.effective_download_root, "/nvme/dl")
        self.assertEqual(cfg.effective_completed_root, "/hdd/done")
        self.assertTrue(cfg.has_separate_download_root)

        # --dest-base overrides completed_root when --completed-root is not passed
        apply_cli_overrides(cfg, parser.parse_args(["--dest-base", "/hdd/override"]))
        self.assertEqual(cfg.effective_completed_root, "/hdd/override")
        self.assertEqual(cfg.effective_download_root, "/nvme/dl")

        # --completed-root wins if both --dest-base and --completed-root are passed
        apply_cli_overrides(
            cfg,
            parser.parse_args(["--dest-base", "/hdd/legacy", "--completed-root", "/hdd/preferred"]),
        )
        self.assertEqual(cfg.effective_completed_root, "/hdd/preferred")

    def test_separate_download_and_completed_root_paths_adoption_and_rescue(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dl_root = root / "nvme_dl"
            comp_root = root / "hdd_completed"
            dl_root.mkdir(parents=True, exist_ok=True)
            comp_root.mkdir(parents=True, exist_ok=True)

            mgr, deluge, state, ator, _dest = _setup_env(
                td,
                download_root=str(dl_root),
                completed_root=str(comp_root),
                min_concurrent_downloads=2,
                max_concurrent_downloads=4,
                max_adds_per_cycle=2,
                prefer_rescue_seeding=True,
                adopt_existing_in_dest_base=True,
            )

            # Pre-populate Deluge with:
            # - b7 downloading under download_root (should be adopted!)
            # - b8 seeding under completed_root (should be adopted!)
            # - personal torrent elsewhere (must stay unmanaged!)
            b7 = f"{7:040x}"
            b8 = f"{8:040x}"
            b9 = f"{9:040x}"
            personal = "f" * 40
            deluge.torrents[b7] = DelugeTorrent(
                btih=b7,
                name=f"{b7}.torrent",
                state="Downloading",
                progress=20.0,
                total_size_bytes=10 * (1024**3),
                total_done_bytes=2 * (1024**3),
                download_location=str(dl_root / "managed_by_aa" / "academia_edu"),
            )
            deluge.torrents[b8] = DelugeTorrent(
                btih=b8,
                name=f"{b8}.torrent",
                state="Seeding",
                progress=100.0,
                is_finished=True,
                total_size_bytes=10 * (1024**3),
                total_done_bytes=10 * (1024**3),
                download_location=str(comp_root / "managed_by_aa" / "academia_edu"),
            )
            deluge.torrents[personal] = DelugeTorrent(
                btih=personal,
                name="other.iso",
                state="Downloading",
                download_location="/tmp/unrelated",
            )

            # Place a completed dead torrent (b9) on disk under completed_root -> should rescue seed in-place
            ator.by_btih[b9].danger = "dead"
            ator.by_btih[b9].live_seeders = 0
            (comp_root / "managed_by_aa" / "academia_edu" / "root_9").mkdir(parents=True, exist_ok=True)

            # Place partial data under download_root for candidate b0 -> must NOT be skipped as completed_on_disk
            b0 = f"{0:040x}"
            (dl_root / "managed_by_aa" / "academia_edu" / "root_0").mkdir(parents=True, exist_ok=True)

            # Place completed data under completed_root for candidate b1 (endangered so not rescue-seeded)
            # -> SHOULD be skipped as completed_on_disk
            b1 = f"{1:040x}"
            ator.by_btih[b1].danger = "endangered"
            ator.by_btih[b1].live_seeders = 4
            (comp_root / "managed_by_aa" / "academia_edu" / "root_1").mkdir(parents=True, exist_ok=True)

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)

            # Both b7 (in download_root) and b8 (in completed_root) were adopted; personal was not
            self.assertIn(b7, state.torrents)
            self.assertEqual(state.get_record(b7).status, "downloading")
            self.assertIn(b8, state.torrents)
            self.assertEqual(state.get_record(b8).status, "seeding")
            self.assertNotIn(personal, state.torrents)

            # Rescue resumed b9 directly from completed_root (both -p and -m point to completed_root)
            self.assertEqual(s1["rescue_resumed"], [b9])
            rescue_call = [c for c in deluge.added_calls if b9 in c[0]][0]
            self.assertEqual(rescue_call[1], str(comp_root / "managed_by_aa" / "academia_edu"))
            self.assertEqual(rescue_call[2], str(comp_root / "managed_by_aa" / "academia_edu"))

            # Newly added torrent uses <download_root>/<group>/<source> (NO /dl!) and <completed_root>/<group>/<source>
            self.assertEqual(len(s1["added"]), 1)  # b7 was already 1 active dl, min=2 -> adds 1
            added_btih = s1["added"][0]
            self.assertEqual(added_btih, b0)  # NOT skipped despite root_0 existing in download_root!
            add_call = [c for c in deluge.added_calls if added_btih in c[0]][0]
            self.assertEqual(add_call[1], str(dl_root / "managed_by_aa" / "academia_edu"))
            self.assertEqual(add_call[2], str(comp_root / "managed_by_aa" / "academia_edu"))

            # Verify equal download_root and completed_root still appends /dl
            mgr.config.download_root = str(comp_root)
            dl_same, move_same = mgr.torrent_paths(ator.by_btih[b0])
            self.assertEqual(dl_same, comp_root / "managed_by_aa" / "academia_edu" / "dl")
            self.assertEqual(move_same, comp_root / "managed_by_aa" / "academia_edu")

    def test_separate_filesystem_disk_budgets_and_partial_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dl_root = root / "nvme_dl"
            comp_root = root / "hdd_completed"
            dl_root.mkdir(parents=True, exist_ok=True)
            comp_root.mkdir(parents=True, exist_ok=True)

            mgr, deluge, state, ator, _dest = _setup_env(
                td,
                download_root=str(dl_root),
                completed_root=str(comp_root),
                min_concurrent_downloads=3,
                max_concurrent_downloads=5,
                max_adds_per_cycle=2,
                min_free_disk_gb=50.0,
                prefer_rescue_seeding=False,
            )

            # Pre-seed 1 active download (10 GB total, 6 GB done -> 4 GB remaining)
            from torrent_mgr.models import ManagedTorrentRecord

            b9 = f"{9:040x}"
            dl_path_9, move_path_9 = mgr.torrent_paths(ator.by_btih[b9])
            deluge.torrents[b9] = DelugeTorrent(
                btih=b9,
                name=f"{b9}.torrent",
                state="Downloading",
                progress=60.0,
                total_size_bytes=10 * (1024**3),
                total_done_bytes=6 * (1024**3),
                download_location=str(dl_path_9),
            )
            state.put_record(
                ManagedTorrentRecord(
                    btih=b9,
                    name=f"{b9}.torrent",
                    group="managed_by_aa",
                    source="academia_edu",
                    torrent_path=ator.by_btih[b9].local_torrent_path or "",
                    download_path=str(dl_path_9),
                    move_completed_path=str(move_path_9),
                    data_size_gb=10.0,
                    status="downloading",
                    added_at=900.0,
                    last_progress_at=950.0,
                )
            )

            # Case A: Download disk is tighter (DL free 70 GB -> budget 70 - 4 - 50 = 16 GB;
            # Completed free 500 GB -> budget 500 - 10 - 50 = 440 GB).
            # Only ONE 10 GB torrent fits in the 16 GB DL budget!
            def disk_usage_dl_tight(path):
                if Path(path).resolve(strict=False) == dl_root.resolve(strict=False):
                    return _fake_disk_usage(70.0)
                return _fake_disk_usage(500.0)

            with (
                patch.object(TorrentManager, "_is_same_filesystem", return_value=False),
                patch("shutil.disk_usage", side_effect=disk_usage_dl_tight),
                self.assertLogs("torrent_mgr.manager", level="INFO") as cm,
            ):
                s_a = mgr.run_cycle(now=1000.0)

            self.assertEqual(len(s_a["added"]), 1)
            snap_a = mgr.get_snapshot()
            disk_a = snap_a["disk"]
            self.assertFalse(disk_a["same_filesystem"])
            self.assertEqual(disk_a["limiting_disk"], "download")
            self.assertAlmostEqual(disk_a["download"]["in_flight_gb"], 4.0)
            self.assertAlmostEqual(disk_a["download"]["available_budget_gb"], 16.0)
            self.assertAlmostEqual(disk_a["completed"]["in_flight_gb"], 10.0)
            self.assertAlmostEqual(disk_a["completed"]["available_budget_gb"], 440.0)
            self.assertAlmostEqual(disk_a["available_budget_gb"], 16.0)
            # Periodic status log reports both disks
            self.assertTrue(any("dl 70.0 GiB (budget 16.0) / completed 500.0 GiB (budget 440.0)" in m for m in cm.output))

            # Case B: Completed disk is tighter + cross-fs Moving torrent counted on completed disk.
            # Keep b9 Downloading (9 GB done -> 1 GB rem on DL, 10 GB full on completed),
            # move newly added torrent into Moving state (0 GB on DL, 10 GB full on completed).
            added_a = s_a["added"][0]
            deluge.torrents[b9].total_done_bytes = 9 * (1024**3)
            deluge.torrents[b9].progress = 90.0
            deluge.torrents[added_a].state = "Moving"
            deluge.torrents[added_a].progress = 100.0
            deluge.torrents[added_a].is_finished = True
            deluge.torrents[added_a].total_done_bytes = 10 * (1024**3)
            deluge.torrents[added_a].download_location = str(dl_path_9)

            # DL free 500 GB -> budget 500 - 1 - 50 = 449 GB
            # Completed free 75 GB -> budget 75 - (10 + 10) - 50 = 5 GB (< 10 GB torrent -> 0 adds!)
            def disk_usage_comp_tight(path):
                if Path(path).resolve(strict=False) == dl_root.resolve(strict=False):
                    return _fake_disk_usage(500.0)
                return _fake_disk_usage(75.0)

            with (
                patch.object(TorrentManager, "_is_same_filesystem", return_value=False),
                patch("shutil.disk_usage", side_effect=disk_usage_comp_tight),
            ):
                s_b = mgr.run_cycle(now=1050.0)

            self.assertEqual(s_b["added"], [])
            disk_b = mgr.get_snapshot()["disk"]
            self.assertEqual(disk_b["limiting_disk"], "completed")
            self.assertAlmostEqual(disk_b["download"]["in_flight_gb"], 1.0)
            self.assertAlmostEqual(disk_b["completed"]["in_flight_gb"], 20.0)
            self.assertAlmostEqual(disk_b["completed"]["available_budget_gb"], 5.0)
            self.assertAlmostEqual(disk_b["available_budget_gb"], 5.0)

            # Case C: Partial stalled resume across separate filesystems checks BOTH budgets:
            # Make b5 a 100 GB stalled partial torrent (80 GB done on dl_root -> 20 GB rem on DL, 100 GB full on completed).
            # Remove b9 & added_a from Deluge so in-flight is 0, and make other candidates too big or excluded.
            deluge.torrents.clear()
            b5 = f"{5:040x}"
            ator.by_btih[b5].data_size_gb = 100.0
            for i in range(10):
                bi = f"{i:040x}"
                if bi != b5:
                    ator.by_btih[bi].data_size_gb = 500.0
            dl_path_5, move_path_5 = mgr.torrent_paths(ator.by_btih[b5])
            state.put_record(
                ManagedTorrentRecord(
                    btih=b5,
                    name=f"{b5}.torrent",
                    group="managed_by_aa",
                    source="academia_edu",
                    torrent_path=ator.by_btih[b5].local_torrent_path or "",
                    download_path=str(dl_path_5),
                    move_completed_path=str(move_path_5),
                    data_size_gb=100.0,
                    status="stalled_cooldown",
                    cooldown_until=0.0,
                    retry_count=1,
                    last_progress_pct=80.0,
                    last_done_bytes=80 * (1024**3),
                    partial_data_kept=True,
                )
            )
            mgr.config.min_concurrent_downloads = 1
            mgr.config.max_concurrent_downloads = 1
            mgr.config.max_adds_per_cycle = 1

            # DL free 80 GB (budget 30 GB >= 20 GB rem), Completed free 130 GB (budget 80 GB < 100 GB full) -> NOT added!
            def disk_usage_partial_comp_short(path):
                if Path(path).resolve(strict=False) == dl_root.resolve(strict=False):
                    return _fake_disk_usage(80.0)
                return _fake_disk_usage(130.0)

            with (
                patch.object(TorrentManager, "_is_same_filesystem", return_value=False),
                patch("shutil.disk_usage", side_effect=disk_usage_partial_comp_short),
            ):
                s_c1 = mgr.run_cycle(now=2000.0)
            self.assertEqual(s_c1["added"], [])

            # DL free 80 GB (budget 30 GB >= 20 GB rem), Completed free 170 GB (budget 120 GB >= 100 GB full) -> ADDED!
            def disk_usage_partial_ok(path):
                if Path(path).resolve(strict=False) == dl_root.resolve(strict=False):
                    return _fake_disk_usage(80.0)
                return _fake_disk_usage(170.0)

            with (
                patch.object(TorrentManager, "_is_same_filesystem", return_value=False),
                patch("shutil.disk_usage", side_effect=disk_usage_partial_ok),
            ):
                s_c2 = mgr.run_cycle(now=2050.0)
            self.assertEqual(s_c2["added"], [b5])
            self.assertAlmostEqual(state.get_record(b5).last_progress_pct, 80.0)

            # Case D: If download_root changes to a new path, stale partial record from old download_path
            # is NOT treated as having partial bytes already on the new download_root.
            deluge.torrents.clear()
            new_dl_root = root / "nvme_dl_2"
            new_dl_root.mkdir(parents=True, exist_ok=True)
            mgr.config.download_root = str(new_dl_root)
            rec5 = state.get_record(b5)
            rec5.status = "stalled_cooldown"
            rec5.cooldown_until = 0.0
            rec5.partial_data_kept = True
            rec5.last_progress_pct = 80.0
            rec5.last_done_bytes = 80 * (1024**3)
            # rec5.download_path still points to old dl_root!
            # With 80 GB free (budget 30 GB) on new_dl_root, b5 needs full 100 GB -> must NOT fit!
            def disk_usage_new_dl(path):
                if Path(path).resolve(strict=False) == new_dl_root.resolve(strict=False):
                    return _fake_disk_usage(80.0)
                return _fake_disk_usage(500.0)

            with (
                patch.object(TorrentManager, "_is_same_filesystem", return_value=False),
                patch("shutil.disk_usage", side_effect=disk_usage_new_dl),
            ):
                s_d = mgr.run_cycle(now=2100.0)
            self.assertEqual(s_d["added"], [])

    def test_pause_and_resume_deluge_suspends_adds_preserves_prepaused_and_resets_stall_timers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, _dest = _setup_env(
                td,
                min_concurrent_downloads=2,
                max_concurrent_downloads=4,
                max_adds_per_cycle=2,
                startup_grace_seconds=300,
                zero_progress_stall_seconds=600,
                stall_timeout_seconds=1200,
                scale_up_cooldown_seconds=100,
            )
            # Pre-populate an unmanaged active torrent and an already-paused torrent
            unmanaged_active = "e" * 40
            prepaused_id = "f" * 40
            deluge.torrents[unmanaged_active] = DelugeTorrent(
                btih=unmanaged_active,
                name="ubuntu.iso",
                state="Downloading",
                download_rate_bps=2 * (1024**2),
                download_location="/home/nick/Downloads",
            )
            deluge.torrents[prepaused_id] = DelugeTorrent(
                btih=prepaused_id,
                name="already_paused.iso",
                state="Paused",
                download_location="/home/nick/Downloads",
            )

            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                self.assertEqual(len(s1["added"]), 2)
                managed_ids = list(s1["added"])

                # Pause Deluge: pauses managed + unmanaged active torrents, leaves already-paused untouched
                res_pause = mgr.pause_deluge()
                self.assertTrue(res_pause["deluge_paused"])
                self.assertEqual(res_pause["paused_count"], 3)
                self.assertTrue(state.deluge_paused)
                self.assertCountEqual(state.deluge_paused_btihs, [*managed_ids, unmanaged_active])
                self.assertEqual(deluge.torrents[managed_ids[0]].state, "Paused")
                self.assertEqual(deluge.torrents[managed_ids[1]].state, "Paused")
                self.assertEqual(deluge.torrents[unmanaged_active].state, "Paused")
                self.assertEqual(deluge.torrents[prepaused_id].state, "Paused")

                # Cycles far in the future while Deluge is paused MUST NOT add new torrents or evict paused ones
                s_paused = mgr.run_cycle(now=10000.0)
                self.assertEqual(s_paused["added"], [])
                self.assertEqual(s_paused["removed_stalled"], [])
                self.assertEqual(s_paused["removed_seeded"], [])
                self.assertEqual(s_paused["rescue_resumed"], [])
                snap = mgr.get_snapshot()
                self.assertTrue(snap["deluge_paused"])
                self.assertEqual(snap["scaling_note"], "Deluge paused by user")

                # Resume Deluge at t=10050: resumes ONLY the 3 torrents we paused, keeping prepaused_id Paused
                res_resume = mgr.resume_deluge(now=10050.0)
                self.assertFalse(res_resume["deluge_paused"])
                self.assertEqual(res_resume["resumed_count"], 3)
                self.assertFalse(state.deluge_paused)
                self.assertEqual(state.deluge_paused_btihs, [])
                self.assertEqual(deluge.torrents[managed_ids[0]].state, "Downloading")
                self.assertEqual(deluge.torrents[managed_ids[1]].state, "Downloading")
                self.assertEqual(deluge.torrents[unmanaged_active].state, "Downloading")
                self.assertEqual(deluge.torrents[prepaused_id].state, "Paused")

                # Immediately after resume (t=10060, speed still 0): MUST NOT evict as stalled OR prematurely scale up!
                s_after = mgr.run_cycle(now=10060.0)
                self.assertEqual(s_after["removed_stalled"], [])
                self.assertEqual(s_after["added"], [])

                # Past scale_up_cooldown (t=10200, speed still 0 < target): normal scaling resumes
                s_scale = mgr.run_cycle(now=10200.0)
                self.assertEqual(len(s_scale["added"]), 2)

    def test_pause_deluge_orthogonality_error_handling_and_external_resume_fallback(self) -> None:
        from torrent_mgr.deluge_client import DelugeError

        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, _dest = _setup_env(
                td, min_concurrent_downloads=1, max_concurrent_downloads=2, max_adds_per_cycle=1
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(500.0)):
                s1 = mgr.run_cycle(now=1000.0)
                b0 = s1["added"][0]

                # Pause manager AND Deluge independently
                mgr.pause()
                mgr.pause_deluge()
                self.assertTrue(state.paused)
                self.assertTrue(state.deluge_paused)

                # Resuming Deluge does NOT unpause manager
                mgr.resume_deluge(now=1100.0)
                self.assertFalse(state.deluge_paused)
                self.assertTrue(state.paused)
                s2 = mgr.run_cycle(now=1200.0)
                self.assertEqual(s2["added"], [])

                # DelugeError during pause_deluge does NOT flip state.deluge_paused to True
                with patch.object(deluge, "pause_torrents", side_effect=DelugeError("rpc down")):
                    with self.assertRaises(DelugeError):
                        mgr.pause_deluge()
                self.assertFalse(state.deluge_paused)

                # Externally paused torrent resumed via resume_deluge fallback when deluge_paused_btihs is empty
                deluge.torrents[b0].state = "Paused"
                res = mgr.resume_deluge(now=1300.0)
                self.assertEqual(res["resumed_count"], 1)
                self.assertEqual(deluge.torrents[b0].state, "Downloading")

    def test_deluge_error_with_traceback_keeps_full_error_and_summarizes_scaling_note(self) -> None:
        from torrent_mgr.deluge_client import DelugeError

        tb_error = (
            "deluge-console exited -2 for ['status', '-r']:\n"
            "Traceback (most recent call last):\n"
            '  File "/usr/bin/deluge-console", line 33, in <module>\n'
            "    sys.exit(1)\n"
            "KeyboardInterrupt"
        )
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, state, _ator, _dest = _setup_env(td)
            with patch.object(deluge, "get_status", side_effect=DelugeError(tb_error)):
                summary = mgr.run_cycle(now=1000.0)
            self.assertEqual(summary["error"], tb_error)
            self.assertEqual(state.last_error, tb_error)
            self.assertEqual(state.events[-1].level, "error")
            self.assertEqual(state.events[-1].message, tb_error)
            snap = mgr.get_snapshot()
            self.assertEqual(
                snap["scaling_note"],
                "Deluge error: deluge-console exited -2 for ['status', '-r']: KeyboardInterrupt",
            )


if __name__ == "__main__":
    unittest.main()
