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


if __name__ == "__main__":
    unittest.main()
