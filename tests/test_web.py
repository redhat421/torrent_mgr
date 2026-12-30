"""Integration tests for the persistent HTTP status webserver and REST API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from torrent_mgr.deluge_client import DelugeError
from torrent_mgr.web import create_server

from tests.test_manager import _fake_disk_usage, _setup_env


class TestStatusWebServer(unittest.TestCase):
    def test_dashboard_and_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr, deluge, _state, _ator, _dest = _setup_env(
                td, min_concurrent_downloads=1, max_concurrent_downloads=3, max_adds_per_cycle=1
            )
            with patch("shutil.disk_usage", return_value=_fake_disk_usage(400.0)):
                mgr.run_cycle(now=1000.0)

            server = create_server("127.0.0.1", 0, mgr)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            try:
                # GET /
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("Deluge ATor Manager", html)
                    self.assertIn("renderMultiselect", html)
                    self.assertIn("exclude_groups", html)
                    self.assertIn("prefer_other_aa", html)
                    self.assertIn('id="offline-splash"', html)
                    self.assertIn("dismissOfflineSplash", html)
                    self.assertIn("syncActionButtons", html)
                    self.assertIn('id="pause-group" role="group" aria-label="Pause"', html)
                    self.assertIn(
                        'id="btn-pause" class="action-btn" title="Pause torrent management (adding / removing) only"',
                        html,
                    )
                    self.assertIn('id="btn-pause-deluge"', html)
                    pause_group_start = html.index('id="pause-group"')
                    pause_group_end = html.index("</div>\n    </div>", pause_group_start)
                    pause_group_html = html[pause_group_start:pause_group_end]
                    self.assertIn("<span>Pause</span>", pause_group_html)
                    self.assertIn('id="btn-pause"', pause_group_html)
                    self.assertIn(">Scheduler</button>", pause_group_html)
                    self.assertIn('id="btn-pause-deluge"', pause_group_html)
                    self.assertIn(">Deluge</button>", pause_group_html)
                    self.assertIn("toggleDelugePause", html)
                    self.assertIn('id="k-disk-split"', html)
                    self.assertIn(".pytb", html)
                    self.assertIn("copyLastError", html)
                    self.assertIn("err-details", html)

                # GET /api/health
                with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])
                    self.assertFalse(health["paused"])
                    self.assertFalse(health["deluge_paused"])

                # GET /api/status
                with urllib.request.urlopen(f"{base}/api/status", timeout=5) as resp:
                    status = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(status["active_torrents"]), 1)
                    self.assertGreater(len(status["next_candidates"]), 0)
                    self.assertIn("managed_by_aa", status["ator"]["available_groups"])
                    self.assertIn("academia_edu", status["ator"]["available_sources"])
                    self.assertIn("managed_by_aa", status["ator"]["group_counts"])
                    self.assertIn("academia_edu", status["ator"]["source_counts"])
                    self.assertIn("download_root", status["disk"])
                    self.assertIn("completed_root", status["disk"])
                    self.assertIn("same_filesystem", status["disk"])
                    self.assertIn("download", status["disk"])
                    self.assertIn("completed", status["disk"])
                    active_btih = status["active_torrents"][0]["btih"]

                # POST /api/control/pause
                req = urllib.request.Request(f"{base}/api/control/pause", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(d["paused"])

                # POST /api/control/pause-deluge & resume-deluge
                req = urllib.request.Request(f"{base}/api/control/pause-deluge", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(d["ok"])
                    self.assertTrue(d["deluge_paused"])
                    self.assertEqual(d["paused_count"], 1)
                    self.assertEqual(deluge.torrents[active_btih].state, "Paused")

                with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["deluge_paused"])

                req = urllib.request.Request(f"{base}/api/control/resume-deluge", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(d["ok"])
                    self.assertFalse(d["deluge_paused"])
                    self.assertEqual(d["resumed_count"], 1)
                    self.assertEqual(deluge.torrents[active_btih].state, "Downloading")

                # POST /api/config
                payload = json.dumps(
                    {
                        "max_concurrent_downloads": 12,
                        "strategy": "mixed-rescue",
                        "prefer_other_aa": True,
                        "remove_zero_byte_data": True,
                        "include_groups": ["managed_by_aa"],
                        "exclude_groups": ["external"],
                        "include_sources": ["academia_edu"],
                        "exclude_sources": [],
                    }
                ).encode()
                req = urllib.request.Request(
                    f"{base}/api/config",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(d["applied"]["max_concurrent_downloads"], 12)
                    self.assertEqual(d["applied"]["strategy"], "mixed-rescue")
                    self.assertTrue(d["applied"]["prefer_other_aa"])
                    self.assertTrue(d["config"]["prefer_other_aa"])
                    self.assertTrue(d["applied"]["remove_zero_byte_data"])
                    self.assertEqual(d["applied"]["include_groups"], ["managed_by_aa"])
                    self.assertEqual(d["applied"]["exclude_groups"], ["external"])
                    self.assertEqual(d["applied"]["include_sources"], ["academia_edu"])
                    self.assertEqual(d["applied"]["exclude_sources"], [])

                # POST /api/torrent/<btih>/pin
                req = urllib.request.Request(f"{base}/api/torrent/{active_btih}/pin", data=b"{}", method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(d["pinned"])

                # POST /api/torrent/<btih>/remove
                req = urllib.request.Request(
                    f"{base}/api/torrent/{active_btih}/remove",
                    data=json.dumps({"remove_data": False}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    d = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(d["removed"])
                    self.assertEqual(deluge.removed_calls[-1], (active_btih, False))

                # Multiline traceback error formatting in /api/status and POST error responses
                tb_err = (
                    "deluge-console exited -2 for ['status', '-r']: Traceback (most recent call last):\n"
                    '  File "/usr/bin/deluge-console", line 33, in <module>\n'
                    "    sys.exit(1)\n"
                    "KeyboardInterrupt"
                )
                with patch.object(deluge, "get_status", side_effect=DelugeError(tb_err)):
                    mgr.run_cycle(now=2000.0)

                with urllib.request.urlopen(f"{base}/api/status", timeout=5) as resp:
                    status_err = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(status_err["last_error"], tb_err)
                    self.assertIn('<pre class="tb-code pytb">', status_err["last_error_html"])
                    self.assertIn("KeyboardInterrupt", status_err["last_error_html"])
                    err_events = [e for e in status_err["events"] if e["level"] == "error"]
                    self.assertTrue(err_events)
                    self.assertEqual(err_events[0]["message"], tb_err)
                    self.assertIn('<pre class="tb-code pytb">', err_events[0]["message_html"])

                with patch.object(deluge, "get_torrents", side_effect=DelugeError(tb_err)):
                    req = urllib.request.Request(f"{base}/api/control/pause-deluge", data=b"{}", method="POST")
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(cm.exception.code, 500)
                    err_payload = json.loads(cm.exception.read().decode("utf-8"))
                    self.assertEqual(err_payload["error"], tb_err)
                    self.assertIn('<pre class="tb-code pytb">', err_payload["error_html"])
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
