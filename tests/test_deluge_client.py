"""Unit tests for deluge-console output parsing and command construction."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from torrent_mgr.config import Config
from torrent_mgr.deluge_client import (
    DelugeConsoleClient,
    DelugeError,
    parse_deluge_time,
    parse_info_verbose,
    parse_size_bytes,
    parse_speed_bps,
    parse_status_raw,
)

SAMPLE_STATUS_RAW = """\
Total upload: 123456.500000
Total download: 9876543.250000
DHT Nodes: 412
Total torrents: 3
 Allocating: 0
 Checking: 0
 Downloading: 1
 Seeding: 1
 Paused: 0
 Error: 0
 Queued: 0
 Moving: 1
"""

SAMPLE_INFO_VERBOSE = """\
Name: annas_archive_data__aacid__upload_files_academia_edu__20260327T152841Z--20260327T152842Z
ID: 3ea552df8e32d47cd88508289b2ccc2364cb0687
State: Downloading Down Speed: 2.5 M/s Up Speed: 120.0 K/s
Seeds: 2 (5) Peers: 8 (24) Availability: 1.00 Seed Rank: -
Size: 10.0 G/31.6 G Downloaded: 10.1 G Uploaded: 512.0 M Share Ratio: 0.05
ETA: 2h 30m Seeding: - Active: 1h 15m
Last Transfer: 2s Complete Seen: Never
Tracker: tracker.opentrackr.org
Tracker status: Announce OK
Progress: 31.65% [########..................]
Download Folder: /var/data/disks/140/anna/managed_by_aa/academia_edu/dl
Name: r_3526000
ID: 1b30acc9e1d25b2101fbb58d78fb13fd49b8ebf0
State: Seeding Up Speed: 500.0 K/s
Seeds: 0 (3) Peers: 2 (10) Availability: 1.00 Seed Rank: 100
Size: 40.0 G Downloaded: 40.0 G Uploaded: 50.0 G Share Ratio: 1.25
ETA: - Seeding: 1d 2h Active: 1d 5h
Last Transfer: 15s Complete Seen: 22 Dec 2026 10:00:00
Tracker: tracker.opentrackr.org
Tracker status: Announce OK
Download Folder: /var/data/disks/140/anna/external/libgen_rs_non_fic
Name: moving_torrent_example
ID: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
State: Moving
Size: 5.0 G Downloaded: 5.0 G Uploaded: 1.0 G Share Ratio: 0.20
ETA: - Seeding: - Active: 30m 10s
Last Transfer: - Complete Seen: Never
Tracker: tracker.opentrackr.org
Tracker status: Announce OK
Download Folder: /var/data/disks/140/anna/managed_by_aa/zlib/dl
"""


class TestDelugeParsers(unittest.TestCase):
    def test_size_speed_time_helpers(self) -> None:
        self.assertEqual(parse_size_bytes("100 B"), 100)
        self.assertEqual(parse_size_bytes("1.0 K"), 1024)
        self.assertEqual(parse_size_bytes("2.5 M"), int(2.5 * 1024**2))
        self.assertEqual(parse_size_bytes("31.6 G"), int(round(31.6 * 1024**3)))
        self.assertEqual(parse_size_bytes("1.5 T"), int(1.5 * 1024**4))

        self.assertAlmostEqual(parse_speed_bps("2.5 M/s"), 2.5 * 1024**2)
        self.assertAlmostEqual(parse_speed_bps("120.0 K/s"), 120.0 * 1024)
        self.assertAlmostEqual(parse_speed_bps("0.0 K/s"), 0.0)

        self.assertEqual(parse_deluge_time("-"), 0)
        self.assertIsNone(parse_deluge_time("∞"))
        self.assertEqual(parse_deluge_time("45s"), 45)
        self.assertEqual(parse_deluge_time("12m 34s"), 12 * 60 + 34)
        self.assertEqual(parse_deluge_time("2h 30m"), 2 * 3600 + 30 * 60)
        self.assertEqual(parse_deluge_time("1d 2h"), 86400 + 7200)
        self.assertEqual(parse_deluge_time("2w 3d"), 2 * 604800 + 3 * 86400)

    def test_parse_status_raw(self) -> None:
        st = parse_status_raw(SAMPLE_STATUS_RAW)
        self.assertAlmostEqual(st.upload_rate_bps, 123456.5)
        self.assertAlmostEqual(st.download_rate_bps, 9876543.25)
        self.assertEqual(st.dht_nodes, 412)
        self.assertEqual(st.total_torrents, 3)
        self.assertEqual(st.state_counts["Downloading"], 1)
        self.assertEqual(st.state_counts["Seeding"], 1)
        self.assertEqual(st.state_counts["Moving"], 1)

    def test_parse_info_verbose(self) -> None:
        torrents = parse_info_verbose(SAMPLE_INFO_VERBOSE)
        self.assertEqual(len(torrents), 3)

        dl = torrents["3ea552df8e32d47cd88508289b2ccc2364cb0687"]
        self.assertEqual(dl.state, "Downloading")
        self.assertAlmostEqual(dl.progress, 31.65)
        self.assertFalse(dl.is_finished)
        self.assertAlmostEqual(dl.download_rate_bps, 2.5 * 1024**2)
        self.assertAlmostEqual(dl.upload_rate_bps, 120.0 * 1024)
        self.assertEqual(dl.num_seeds, 2)
        self.assertEqual(dl.total_seeds, 5)
        self.assertEqual(dl.num_peers, 8)
        self.assertEqual(dl.total_peers, 24)
        self.assertAlmostEqual(dl.ratio, 0.05)
        self.assertEqual(dl.eta_seconds, 2 * 3600 + 30 * 60)
        self.assertEqual(dl.download_location, "/var/data/disks/140/anna/managed_by_aa/academia_edu/dl")

        seed = torrents["1b30acc9e1d25b2101fbb58d78fb13fd49b8ebf0"]
        self.assertEqual(seed.state, "Seeding")
        self.assertTrue(seed.is_finished)
        self.assertAlmostEqual(seed.progress, 100.0)
        self.assertEqual(seed.download_rate_bps, 0.0)
        self.assertAlmostEqual(seed.upload_rate_bps, 500.0 * 1024)
        self.assertEqual(seed.seeding_time_seconds, 86400 + 7200)
        self.assertAlmostEqual(seed.ratio, 1.25)

        mov = torrents["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
        self.assertEqual(mov.state, "Moving")
        self.assertTrue(mov.is_finished)
        self.assertAlmostEqual(mov.progress, 100.0)


class TestDelugeConsoleCommands(unittest.TestCase):
    def test_add_command_exact_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tfile = Path(td) / "sample.torrent"
            tfile.write_bytes(b"d4:infod4:name4:testee")
            dl_dir = Path(td) / "dest" / "managed_by_aa" / "academia_edu" / "dl"
            move_dir = Path(td) / "dest" / "managed_by_aa" / "academia_edu"

            cfg = Config(create_directories=True)
            client = DelugeConsoleClient(cfg)

            fake_proc = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="Attempting to add torrent\nTorrent added!\n", stderr=""
            )
            with patch("subprocess.run", return_value=fake_proc) as mock_run:
                res = client.add_torrent(tfile, dl_dir, move_dir)
                self.assertEqual(res, "added")
                called_cmd = mock_run.call_args[0][0]
                self.assertEqual(
                    called_cmd,
                    [
                        "deluge-console",
                        "--",
                        "add",
                        "-p",
                        str(dl_dir),
                        "-m",
                        str(move_dir),
                        str(tfile),
                    ],
                )
            self.assertTrue(dl_dir.is_dir())
            self.assertTrue(move_dir.is_dir())

    def test_remove_command_uses_confirm_flag_and_validates_btih(self) -> None:
        cfg = Config()
        client = DelugeConsoleClient(cfg)

        with self.assertRaises(ValueError):
            client.remove_torrent("")
        with self.assertRaises(ValueError):
            client.remove_torrent("not-a-hash")

        btih = "3ea552df8e32d47cd88508289b2ccc2364cb0687"
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            client.remove_torrent(btih, remove_data=False)
            self.assertEqual(
                mock_run.call_args[0][0],
                ["deluge-console", "--", "rm", "-c", btih],
            )
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            client.remove_torrent(btih, remove_data=True)
            self.assertEqual(
                mock_run.call_args[0][0],
                ["deluge-console", "--", "rm", "-c", "--remove_data", btih],
            )

    def test_connection_error_raises_deluge_error(self) -> None:
        cfg = Config()
        client = DelugeConsoleClient(cfg)
        fake_proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Failed to connect to 127.0.0.1:58846", stderr=""
        )
        with patch("subprocess.run", return_value=fake_proc):
            with self.assertRaises(DelugeError) as cm:
                client.get_status()
        self.assertIn(": Failed to connect", str(cm.exception))

    def test_multiline_subprocess_error_places_traceback_on_new_line(self) -> None:
        cfg = Config()
        client = DelugeConsoleClient(cfg)
        tb = (
            "Traceback (most recent call last):\n"
            '  File "/usr/bin/deluge-console", line 33, in <module>\n'
            "    sys.exit(1)\n"
            "KeyboardInterrupt\n"
        )
        fake_proc = subprocess.CompletedProcess(args=[], returncode=-2, stdout="", stderr=tb)
        with patch("subprocess.run", return_value=fake_proc):
            with self.assertRaises(DelugeError) as cm:
                client.get_status()
        self.assertIn(
            "deluge-console exited -2 for ['status', '-r']:\nTraceback (most recent call last):\n",
            str(cm.exception),
        )

    def test_pause_and_resume_torrents_commands(self) -> None:
        cfg = Config()
        client = DelugeConsoleClient(cfg)
        b1 = "a" * 40
        b2 = "b" * 40
        b3 = "c" * 40

        with self.assertRaises(ValueError):
            client.pause_torrents(["not-a-hash"])
        with self.assertRaises(ValueError):
            client.resume_torrents(["*"])

        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            self.assertEqual(client.pause_torrents([]), [])
            self.assertEqual(client.resume_torrents([]), [])
            mock_run.assert_not_called()

        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            res = client.pause_torrents([b1.upper(), b2, b1])
            self.assertEqual(res, [b1, b2])
            self.assertEqual(
                mock_run.call_args[0][0],
                ["deluge-console", "--", "pause", b1, b2],
            )

        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            res = client.resume_torrents([b1, b2, b3], chunk_size=2)
            self.assertEqual(res, [b1, b2, b3])
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(
                mock_run.call_args_list[0][0][0],
                ["deluge-console", "--", "resume", b1, b2],
            )
            self.assertEqual(
                mock_run.call_args_list[1][0][0],
                ["deluge-console", "--", "resume", b3],
            )

        dry_client = DelugeConsoleClient(Config(dry_run=True))
        with patch("subprocess.run", return_value=fake_proc) as mock_run:
            self.assertEqual(dry_client.pause_torrents([b1]), [b1])
            self.assertEqual(dry_client.resume_torrents([b1]), [b1])
            mock_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
