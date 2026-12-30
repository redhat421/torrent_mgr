"""Unit tests for atomic JSON StateStore."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from torrent_mgr.models import ManagedTorrentRecord
from torrent_mgr.state import StateStore


class TestStateStore(unittest.TestCase):
    def test_save_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            s1 = StateStore(path, max_events=5, max_metrics_points=3)
            s1.paused = True
            s1.deluge_paused = True
            s1.deluge_paused_btihs = ["a" * 40, "b" * 40]
            s1.stats["total_added"] = 7
            s1.put_record(
                ManagedTorrentRecord(
                    btih="a" * 40,
                    name="foo.torrent",
                    group="managed_by_aa",
                    source="academia_edu",
                    torrent_path="/tmp/foo.torrent",
                    download_path="/tmp/dl",
                    move_completed_path="/tmp",
                    data_size_gb=12.5,
                    status="downloading",
                    added_at=1000.0,
                    last_progress_at=1000.0,
                )
            )
            for i in range(10):
                s1.add_event("info", "test", f"msg {i}")
            for i in range(6):
                s1.record_metric({"ts": i, "dl_bps": i * 100})
            s1.save()

            s2 = StateStore(path, max_events=5, max_metrics_points=3)
            self.assertTrue(s2.paused)
            self.assertTrue(s2.deluge_paused)
            self.assertEqual(s2.deluge_paused_btihs, ["a" * 40, "b" * 40])
            self.assertEqual(s2.stats["total_added"], 7)
            rec = s2.get_record("a" * 40)
            self.assertIsNotNone(rec)
            self.assertEqual(rec.name, "foo.torrent")
            self.assertEqual(len(s2.events), 5)
            self.assertEqual(s2.events[-1].message, "msg 9")
            self.assertEqual(len(s2.metrics_history), 3)

    def test_corrupt_state_is_backed_up(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text("{corrupt json", encoding="utf-8")
            store = StateStore(path)
            self.assertEqual(len(store.torrents), 0)
            backups = list(Path(td).glob("state.corrupt.*.json"))
            self.assertEqual(len(backups), 1)

    def test_add_event_emits_info_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            with self.assertLogs("torrent_mgr.events", level="INFO") as cm:
                store.add_event("warning", "remove_stalled", "Removed stalled foo", btih="a" * 40)
                store.add_event("info", "refresh_ator", "Refreshed catalog")
            self.assertEqual(len(cm.records), 2)
            self.assertTrue(all(r.levelname == "INFO" for r in cm.records))
            self.assertIn("[remove_stalled] (aaaaaaaaaaaa) Removed stalled foo", cm.output[0])
            self.assertIn("[refresh_ator] Refreshed catalog", cm.output[1])


if __name__ == "__main__":
    unittest.main()
