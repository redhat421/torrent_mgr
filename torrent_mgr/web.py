"""Persistent HTTP status webserver and live dashboard for torrent_mgr."""

from __future__ import annotations

import json
import logging
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from .config import VALID_CONTENT_TYPES, VALID_SEED_LIMIT_MODES, VALID_STRATEGIES
from .formatting import format_error_html, get_traceback_css, has_traceback
from .manager import TorrentManager

log = logging.getLogger(__name__)

TORRENT_ACTION_RE = re.compile(r"^/api/torrent/([0-9a-fA-F]{40})/(add|remove|retry|pin)$")


class StatusHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], manager: TorrentManager) -> None:
        self.manager = manager
        super().__init__(server_address, StatusRequestHandler)


class StatusRequestHandler(BaseHTTPRequestHandler):
    server: StatusHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        log.debug("HTTP %s - %s", self.address_string(), format % args)

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > 1_048_576:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                self._send_html(DASHBOARD_HTML)
                return
            if path == "/api/health":
                snap = self.server.manager.get_snapshot(candidates_limit=0, events_limit=0)
                self._send_json(
                    {
                        "ok": snap["last_error"] is None,
                        "paused": snap["paused"],
                        "deluge_paused": snap["deluge_paused"],
                        "dry_run": snap["dry_run"],
                        "last_cycle_at": snap["last_cycle_at"],
                        "last_error": snap["last_error"],
                        "uptime_seconds": snap["uptime_seconds"],
                    }
                )
                return
            if path == "/api/status":
                snap = self.server.manager.get_snapshot()
                snap["last_error_html"] = (
                    format_error_html(snap["last_error"], level="error", collapsible=True)
                    if snap.get("last_error")
                    else None
                )
                for ev in snap.get("events", []):
                    msg = ev.get("message", "")
                    lvl = ev.get("level", "info")
                    if lvl == "error" or "\n" in msg or has_traceback(msg):
                        ev["message_html"] = format_error_html(msg, level=lvl, collapsible=True)
                snap["meta"] = {
                    "strategies": list(VALID_STRATEGIES),
                    "seed_limit_modes": list(VALID_SEED_LIMIT_MODES),
                    "content_types": list(VALID_CONTENT_TYPES),
                }
                self._send_json(snap)
                return
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            log.exception("GET %s failed: %s", path, exc)
            err_str = str(exc)
            self._send_json(
                {
                    "error": err_str,
                    "error_html": format_error_html(err_str, level="error", collapsible=False),
                },
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        mgr = self.server.manager
        try:
            if path == "/api/control/pause":
                mgr.pause()
                self._send_json({"ok": True, "paused": True})
                return
            if path == "/api/control/resume":
                mgr.resume()
                self._send_json({"ok": True, "paused": False})
                return
            if path == "/api/control/pause-deluge":
                res = mgr.pause_deluge()
                self._send_json({"ok": True, **res})
                return
            if path == "/api/control/resume-deluge":
                res = mgr.resume_deluge()
                self._send_json({"ok": True, **res})
                return
            if path == "/api/control/cycle":
                mgr.trigger_cycle()
                self._send_json({"ok": True, "triggered": True})
                return
            if path == "/api/control/refresh-ator":
                res = mgr.force_refresh_ator()
                self._send_json({"ok": True, **res})
                return
            if path == "/api/config":
                body = self._read_json_body()
                res = mgr.update_config(body)
                self._send_json({"ok": True, **res})
                return

            m = TORRENT_ACTION_RE.match(path)
            if m:
                btih, action = m.group(1).lower(), m.group(2)
                body = self._read_json_body()
                if action == "add":
                    res = mgr.manual_add(btih)
                elif action == "remove":
                    raw_rm_data = body.get("remove_data")
                    remove_data = None if raw_rm_data is None else bool(raw_rm_data)
                    res = mgr.manual_remove(btih, remove_data=remove_data)
                elif action == "retry":
                    res = mgr.retry_torrent(btih)
                elif action == "pin":
                    res = mgr.toggle_pin(btih)
                else:
                    self._send_json({"error": "Unknown action"}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, **res})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
        except (ValueError, KeyError) as exc:
            err_str = str(exc)
            self._send_json(
                {
                    "error": err_str,
                    "error_html": format_error_html(err_str, level="error", collapsible=False),
                },
                status=HTTPStatus.BAD_REQUEST,
            )
        except Exception as exc:
            log.exception("POST %s failed: %s", path, exc)
            err_str = str(exc)
            self._send_json(
                {
                    "error": err_str,
                    "error_html": format_error_html(err_str, level="error", collapsible=False),
                },
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )


def create_server(host: str, port: int, manager: TorrentManager) -> StatusHTTPServer:
    return StatusHTTPServer((host, port), manager)


_DASHBOARD_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deluge ATor Torrent Manager</title>
<style>
:root {
  --bg: #0b0f17;
  --bg2: #121826;
  --bg3: #1a2335;
  --border: #263248;
  --text: #e6edf7;
  --muted: #8fa1be;
  --accent: #6c8cff;
  --accent2: #9b7bff;
  --green: #38d39f;
  --yellow: #f4bf4f;
  --orange: #f58a42;
  --red: #f25f6e;
  --cyan: #48c9e8;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  font-size: 14px;
  line-height: 1.45;
}
header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px 20px;
  background: var(--bg2);
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  z-index: 20;
}
.brand { display: flex; align-items: center; gap: 10px; }
.brand h1 { margin: 0; font-size: 17px; font-weight: 700; letter-spacing: 0.2px; }
.pill {
  display: inline-flex; align-items: center; gap: 6px;
  padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
  background: var(--bg3); border: 1px solid var(--border); color: var(--muted);
}
.pill.ok { color: var(--green); border-color: rgba(56,211,159,.4); background: rgba(56,211,159,.1); }
.pill.warn { color: var(--yellow); border-color: rgba(244,191,79,.4); background: rgba(244,191,79,.1); }
.pill.err { color: var(--red); border-color: rgba(242,95,110,.4); background: rgba(242,95,110,.1); }
.pill.info { color: var(--cyan); border-color: rgba(72,201,232,.4); background: rgba(72,201,232,.1); }
.header-right { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.pause-group {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  gap: 4px;
  padding: 4px 6px 5px;
  border-radius: 9px;
  background: rgba(11, 15, 23, 0.72);
  border: 1px solid #334361;
  box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.35);
  transition: border-color .15s, background .15s, box-shadow .15s;
}
.pause-group.has-paused {
  border-color: rgba(244, 191, 79, 0.55);
  background: rgba(244, 191, 79, 0.08);
  box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.25), 0 0 0 1px rgba(244, 191, 79, 0.14);
}
.pause-group-label {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--muted);
  user-select: none;
  white-space: nowrap;
}
.pause-group.has-paused .pause-group-label {
  color: var(--yellow);
}
.pause-group-icon { display: block; flex-shrink: 0; opacity: 0.85; }
.pause-group-actions { display: inline-flex; align-items: center; gap: 5px; }
.pause-group button {
  padding: 3px 10px;
  border-radius: 6px;
  font-size: 12.5px;
  line-height: 1.35;
}
.pause-group button.paused-active {
  background: rgba(244, 191, 79, 0.18);
  border-color: rgba(244, 191, 79, 0.55);
  color: var(--yellow);
}
.pause-group button.paused-active:hover {
  background: rgba(244, 191, 79, 0.28);
  border-color: rgba(244, 191, 79, 0.75);
}
body.offline .pause-group { border-color: var(--border); }
body.offline .pause-group-label { opacity: 0.45; }
button, select, input {
  font: inherit; color: var(--text); background: var(--bg3);
  border: 1px solid var(--border); border-radius: 6px; padding: 6px 11px;
}
button { cursor: pointer; font-weight: 600; font-size: 13px; transition: background .15s, border-color .15s; }
button:hover { background: #233048; border-color: #3a4c6e; }
button.primary { background: var(--accent); border-color: var(--accent); color: #081022; }
button.primary:hover { background: #84a0ff; }
button.danger { background: rgba(242,95,110,.15); border-color: rgba(242,95,110,.45); color: var(--red); }
button.danger:hover { background: rgba(242,95,110,.28); }
button.sm { padding: 3px 8px; font-size: 12px; }
button:disabled { opacity: 0.5; cursor: not-allowed; }
.wrap { max-width: 1520px; margin: 0 auto; padding: 18px 20px 40px; }
.banner {
  padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; font-size: 13px;
  display: none; align-items: center; justify-content: space-between; gap: 10px;
}
.banner.show { display: flex; }
.banner.err { background: rgba(242,95,110,.12); border: 1px solid rgba(242,95,110,.4); color: #ffb3bc; }
#err-banner { flex-direction: column; align-items: stretch; gap: 8px; }
.err-banner-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.err-banner-title { font-weight: 700; color: var(--red); font-size: 12px; text-transform: uppercase; letter-spacing: .5px; }
#err-text { min-width: 0; word-break: break-word; }
#note-text { white-space: pre-wrap; word-break: break-word; }
.err-details { width: 100%; }
.err-summary {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px;
  cursor: pointer; list-style: none; user-select: none; font-size: 13px; line-height: 1.4;
}
.err-summary::-webkit-details-marker { display: none; }
.err-caret {
  display: inline-block; width: 0; height: 0; flex-shrink: 0;
  border-left: 5px solid var(--muted);
  border-top: 4px solid transparent;
  border-bottom: 4px solid transparent;
  transition: transform .15s;
}
.err-details[open] > .err-summary .err-caret { transform: rotate(90deg); }
.err-hdr { font-weight: 600; color: #ffd0d6; white-space: pre-wrap; word-break: break-word; }
.err-exc-badge {
  display: inline-block; padding: 1px 7px; border-radius: 5px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px; font-weight: 700;
  background: rgba(242,95,110,.22); border: 1px solid rgba(242,95,110,.45);
  color: #ff8c97; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.err-block-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 4px; }
.tb-code, .err-pre {
  margin: 8px 0 0; padding: 10px 12px; border-radius: 7px;
  background: var(--bg); border: 1px solid rgba(242,95,110,.3);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px; line-height: 1.5; tab-size: 4;
  white-space: pre; overflow-x: auto; overflow-y: auto;
  max-height: 380px; color: var(--text);
}
.err-pre { white-space: pre-wrap; word-break: break-word; color: #ffd0d6; }
.msg-pre { white-space: pre-wrap; word-break: break-word; }
.err-prefix { font-weight: 600; color: #ff8c97; }
.err-exc { color: var(--red); font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.err-code { color: var(--yellow); font-weight: 600; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.err-path { color: var(--cyan); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
#tb-events td { vertical-align: top; }
#tb-events td.ev-msg { white-space: normal; min-width: 340px; max-width: 980px; }
/*__PYTB_CSS__*/
.banner.info { background: rgba(108,140,255,.12); border: 1px solid rgba(108,140,255,.35); color: #c9d6ff; }
.cards {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 12px; margin-bottom: 16px;
}
.card {
  background: var(--bg2); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
}
.card .label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .5px; }
.card .val { font-size: 24px; font-weight: 700; margin: 4px 0 6px; font-variant-numeric: tabular-nums; }
.card .sub { color: var(--muted); font-size: 12px; }
.bar { height: 6px; background: var(--bg3); border-radius: 999px; overflow: hidden; margin: 6px 0; }
.bar > i { display: block; height: 100%; background: var(--accent); transition: width .3s; }
.bar > i.green { background: var(--green); }
.bar > i.warn { background: var(--yellow); }
.bar > i.red { background: var(--red); }
.chart-box {
  background: var(--bg2); border: 1px solid var(--border); border-radius: 10px;
  padding: 12px 16px; margin-bottom: 16px;
}
.chart-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; font-size: 12px; color: var(--muted); }
.tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; border-bottom: 1px solid var(--border); padding-bottom: 8px; }
.tab {
  background: transparent; border: 1px solid transparent; color: var(--muted);
  padding: 6px 12px; border-radius: 7px; font-weight: 600;
}
.tab.active { background: var(--bg3); border-color: var(--border); color: var(--text); }
.panel { display: none; }
.panel.active { display: block; }
.table-wrap {
  background: var(--bg2); border: 1px solid var(--border); border-radius: 10px; overflow: auto;
}
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { padding: 8px 10px; text-align: left; border-bottom: 1px solid rgba(38,50,72,.65); white-space: nowrap; }
th { color: var(--muted); font-weight: 600; font-size: 12px; background: rgba(26,35,53,.65); position: sticky; top: 0; }
tr:hover td { background: rgba(108,140,255,.04); }
td.name { max-width: 380px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
td.reason { max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.badge {
  display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 11px; font-weight: 700; text-transform: uppercase;
}
.b-Downloading { background: rgba(108,140,255,.2); color: #9eb5ff; }
.b-Seeding { background: rgba(56,211,159,.18); color: var(--green); }
.b-Moving, .b-Checking, .b-Allocating { background: rgba(72,201,232,.18); color: var(--cyan); }
.b-Queued, .b-Paused { background: rgba(244,191,79,.16); color: var(--yellow); }
.b-Error { background: rgba(242,95,110,.2); color: var(--red); }
.b-critical { background: rgba(242,95,110,.2); color: #ff8c97; }
.b-endangered { background: rgba(244,191,79,.18); color: var(--yellow); }
.b-dead { background: rgba(143,161,190,.18); color: #b5c2d9; }
.b-healthy { background: rgba(56,211,159,.15); color: var(--green); }
.b-unknown { background: rgba(143,161,190,.12); color: var(--muted); }
.b-unmanaged { background: rgba(155,123,255,.15); color: #c4b0ff; margin-left: 4px; }
.b-pinned { background: rgba(72,201,232,.2); color: var(--cyan); margin-left: 4px; }
.prog { display: inline-flex; align-items: center; gap: 6px; min-width: 115px; }
.prog .bar { width: 64px; margin: 0; }
.settings-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px;
  background: var(--bg2); border: 1px solid var(--border); border-radius: 10px; padding: 16px;
}
.field { display: flex; flex-direction: column; gap: 4px; }
.field.field-wide { grid-column: 1 / -1; }
.field label { font-size: 12px; color: var(--muted); font-weight: 600; }
.field input[type="checkbox"] { width: 18px; height: 18px; }
.ms-wrap {
  background: var(--bg3); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px;
}
.ms-head {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
  gap: 8px; margin-bottom: 6px; padding-bottom: 6px; border-bottom: 1px solid rgba(38,50,72,.8);
}
.ms-meta { font-size: 11px; color: var(--muted); }
.ms-actions { display: flex; gap: 6px; }
.ms-list {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 4px 10px; max-height: 185px; overflow-y: auto; padding-right: 4px;
}
.ms-item {
  display: flex; align-items: center; gap: 7px; padding: 3px 6px; border-radius: 5px;
  cursor: pointer; font-size: 12px; color: var(--text); font-weight: 400;
}
.ms-item:hover { background: rgba(108,140,255,.08); }
.ms-item input[type="checkbox"] { width: 15px; height: 15px; margin: 0; flex: 0 0 auto; }
.ms-item .ms-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ms-item .ms-cnt { margin-left: auto; color: var(--muted); font-size: 11px; flex: 0 0 auto; }
.ms-empty { color: var(--muted); font-size: 12px; padding: 6px 2px; }
.toast {
  position: fixed; bottom: 18px; right: 18px; background: var(--bg3); border: 1px solid var(--accent);
  color: var(--text); padding: 10px 14px; border-radius: 8px; display: none; z-index: 50;
  box-shadow: 0 8px 24px rgba(0,0,0,.45);
  max-width: min(680px, calc(100vw - 36px));
  max-height: 55vh;
  overflow: auto;
}
.toast.show { display: block; }
.toast.err { border-color: rgba(242,95,110,.65); background: #1e1520; }
.toast-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.toast-body { min-width: 0; white-space: pre-wrap; word-break: break-word; }
.toast-close {
  background: transparent; border: none; color: var(--muted); padding: 0 4px;
  font-size: 16px; line-height: 1; flex-shrink: 0;
}
.toast-close:hover { color: var(--text); background: transparent; }
.toast .tb-code, .toast .err-pre { max-height: 240px; }
.toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
.empty { text-align: center; padding: 28px; color: var(--muted); }
body.offline button.action-btn,
button.action-btn:disabled {
  opacity: 0.38;
  filter: grayscale(1);
  cursor: not-allowed;
  pointer-events: none;
}
.offline-splash {
  position: fixed; inset: 0; z-index: 100;
  display: none; align-items: center; justify-content: center; padding: 20px;
  background: rgba(11, 15, 23, 0.8);
  backdrop-filter: blur(4px);
}
.offline-splash.show { display: flex; }
.offline-card {
  width: 100%; max-width: 460px;
  background: var(--bg2); border: 1px solid rgba(242, 95, 110, 0.55);
  border-radius: 12px; padding: 22px 24px;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.65);
}
.offline-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.offline-dot {
  width: 11px; height: 11px; border-radius: 50%; background: var(--red);
  box-shadow: 0 0 0 4px rgba(242, 95, 110, 0.22);
  animation: pulse-red 1.8s infinite;
}
@keyframes pulse-red {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.45; transform: scale(0.92); }
}
.offline-card h2 { margin: 0; font-size: 18px; color: var(--text); }
.offline-card p { margin: 6px 0; color: var(--muted); font-size: 13px; }
.offline-detail {
  margin: 10px 0 16px; padding: 8px 10px; border-radius: 6px;
  background: var(--bg3); border: 1px solid var(--border);
  font-size: 12px; color: #ffb3bc; white-space: pre-wrap; word-break: break-word;
  max-height: 220px; overflow: auto;
}
.offline-actions { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>Deluge ATor Manager</h1>
    <span class="pill" id="pill-status">Loading…</span>
    <span class="pill info" id="pill-dry" style="display:none">DRY RUN</span>
    <span class="pill" id="pill-ator">ATor: —</span>
    <span class="pill" id="pill-poll">Last poll: —</span>
  </div>
  <div class="header-right">
    <div class="pause-group" id="pause-group" role="group" aria-label="Pause">
      <span class="pause-group-label" aria-hidden="true">
        <svg class="pause-group-icon" width="10" height="10" viewBox="0 0 12 12" fill="currentColor">
          <rect x="2" y="1.5" width="3" height="9" rx="0.8"/>
          <rect x="7" y="1.5" width="3" height="9" rx="0.8"/>
        </svg>
        <span>Pause</span>
      </span>
      <div class="pause-group-actions">
        <button id="btn-pause" class="action-btn" title="Pause torrent management (adding / removing) only" onclick="togglePause()">Scheduler</button>
        <button id="btn-pause-deluge" class="action-btn" title="Pause all torrents in Deluge (and suspend auto-adding until resumed)" onclick="toggleDelugePause()">Deluge</button>
      </div>
    </div>
    <button class="action-btn" onclick="postAction('/api/control/cycle', {}, 'Triggered reconciliation cycle')">Run Cycle</button>
    <button class="action-btn" onclick="postAction('/api/control/refresh-ator', {}, 'Refreshed ATor swarm catalog')">Refresh ATor</button>
  </div>
</header>

<div class="wrap">
  <div class="banner err" id="offline-banner">
    <span id="offline-banner-text">Backend connection lost — showing last known state (actions disabled).</span>
    <span style="display:flex;gap:6px;flex-shrink:0">
      <button type="button" class="sm" onclick="refresh()">Retry Now</button>
      <button type="button" class="sm" onclick="showOfflineSplash()">Details</button>
    </span>
  </div>
  <div class="banner err" id="err-banner">
    <div class="err-banner-bar">
      <span class="err-banner-title">Last Error</span>
      <button type="button" class="sm" onclick="copyLastError()">Copy</button>
    </div>
    <div id="err-text"></div>
  </div>
  <div class="banner info" id="note-banner"><span id="note-text"></span><span id="uptime-text" class="mono"></span></div>

  <div class="cards">
    <div class="card">
      <div class="label">Download / Upload Speed</div>
      <div class="val"><span id="k-dl">—</span> <span style="font-size:14px;color:var(--muted)">↓</span></div>
      <div class="bar"><i id="b-speed" style="width:0%"></i></div>
      <div class="sub">Avg: <span id="k-dl-avg">—</span> · Target: <span id="k-dl-target">—</span> · Up: <span id="k-ul">—</span></div>
    </div>
    <div class="card">
      <div class="label">Active Torrents</div>
      <div class="val"><span id="k-active-dl">—</span> <span style="font-size:14px;color:var(--muted)">dl</span> · <span id="k-active-seed">—</span> <span style="font-size:14px;color:var(--muted)">seed</span></div>
      <div class="bar"><i id="b-conc" class="green" style="width:0%"></i></div>
      <div class="sub">Window: <span id="k-window">—</span> · Unmanaged: <span id="k-unmanaged">0</span> · DHT: <span id="k-dht">0</span></div>
    </div>
    <div class="card">
      <div class="label">Disk Budget (<span id="k-disk-path" class="mono">—</span>)</div>
      <div class="val"><span id="k-budget">—</span> <span style="font-size:14px;color:var(--muted)">avail</span></div>
      <div class="bar"><i id="b-disk" style="width:0%"></i></div>
      <div class="sub">Free: <span id="k-free">—</span> · In-flight: <span id="k-inflight">—</span> · Reserve: <span id="k-reserve">—</span></div>
      <div class="sub" id="k-disk-split" style="display:none"></div>
    </div>
    <div class="card">
      <div class="label">Lifetime &amp; ATor Pool</div>
      <div class="val"><span id="k-completed">0</span> <span style="font-size:14px;color:var(--muted)">done</span> (<span id="k-completed-tb">0 TB</span>)</div>
      <div class="sub">Added: <span id="k-added">0</span> · Stalled: <span id="k-stalled">0</span> · Seeded-rm: <span id="k-seeded-rm">0</span></div>
      <div class="sub">Eligible local ATor pool: <strong id="k-pool">—</strong> (<span id="k-strategy">—</span>)</div>
    </div>
  </div>

  <div class="chart-box">
    <div class="chart-head">
      <span>Throughput History (Download = blue, Upload = green)</span>
      <span id="chart-meta" class="mono"></span>
    </div>
    <svg id="speed-chart" viewBox="0 0 900 110" width="100%" height="110" preserveAspectRatio="none"></svg>
  </div>

  <div class="tabs">
    <button class="tab active" data-tab="active" onclick="switchTab('active')">Active in Deluge (<span id="t-active">0</span>)</button>
    <button class="tab" data-tab="candidates" onclick="switchTab('candidates')">Next Up from ATor (<span id="t-cand">0</span>)</button>
    <button class="tab" data-tab="history" onclick="switchTab('history')">Managed History (<span id="t-hist">0</span>)</button>
    <button class="tab" data-tab="events" onclick="switchTab('events')">Events Log (<span id="t-ev">0</span>)</button>
    <button class="tab" data-tab="settings" onclick="switchTab('settings')">Settings</button>
  </div>

  <section class="panel active" id="panel-active">
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th>State</th><th>ATor</th><th>Name</th><th>Source</th><th>Progress</th>
          <th>Size</th><th>Down</th><th>Up</th><th>Seeds / Peers</th><th>Ratio / Timer</th><th>Actions</th>
        </tr></thead>
        <tbody id="tb-active"><tr><td colspan="11" class="empty">Waiting for Deluge poll…</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="panel" id="panel-candidates">
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th>#</th><th>Danger</th><th>Seeders</th><th>Leechers</th><th>Trend</th><th>Swarm</th>
          <th>Size GB</th><th>Anna Score</th><th>Group / Source</th><th>Name</th><th>Action</th>
        </tr></thead>
        <tbody id="tb-cand"><tr><td colspan="11" class="empty">Loading…</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="panel" id="panel-history">
    <div class="toolbar">
      <select id="hist-filter" onchange="renderHistory()">
        <option value="">All statuses</option>
        <option value="completed_removed">Completed (removed)</option>
        <option value="completed_on_disk">Completed on disk</option>
        <option value="stalled_cooldown">Stalled (cooldown)</option>
        <option value="abandoned">Abandoned</option>
        <option value="manual_removed">Manually removed</option>
        <option value="removed_externally">Removed externally</option>
      </select>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr>
          <th>Status</th><th>ATor</th><th>Name</th><th>Source</th><th>Size GB</th>
          <th>Progress</th><th>Retries</th><th>Reason</th><th>Cooldown / Time</th><th>Action</th>
        </tr></thead>
        <tbody id="tb-hist"><tr><td colspan="10" class="empty">No history yet.</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="panel" id="panel-events">
    <div class="table-wrap">
      <table>
        <thead><tr><th>Time</th><th>Level</th><th>Action</th><th>Message</th></tr></thead>
        <tbody id="tb-events"><tr><td colspan="4" class="empty">No events yet.</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="panel" id="panel-settings">
    <form id="settings-form" onsubmit="saveSettings(event)">
      <div class="settings-grid" id="settings-fields"></div>
      <div style="margin-top:12px;display:flex;gap:10px;align-items:center">
        <button type="submit" class="primary action-btn">Save Settings</button>
        <button type="button" class="action-btn" onclick="populateSettings(lastSnap, true)">Reset Form</button>
        <span class="sub" id="settings-hint">Updates take effect immediately and persist to config if configured.</span>
      </div>
    </form>
  </section>
</div>

<div class="offline-splash" id="offline-splash" role="alertdialog" aria-modal="true" aria-labelledby="offline-title">
  <div class="offline-card">
    <div class="offline-head">
      <span class="offline-dot"></span>
      <h2 id="offline-title">Backend Connection Lost</h2>
    </div>
    <p>Unable to reach the torrent manager server. Retrying automatically every 5 seconds; this message will close automatically once contact is reestablished.</p>
    <p id="offline-last-contact" class="mono">Last contact: never</p>
    <div class="offline-detail mono" id="offline-error-detail">Connection failed</div>
    <div class="offline-actions">
      <button type="button" onclick="dismissOfflineSplash()">Dismiss &amp; View Last Known State</button>
      <button type="button" class="primary" onclick="refresh()">Retry Now</button>
    </div>
  </div>
</div>

<div class="toast" id="toast">
  <div class="toast-row">
    <div class="toast-body" id="toast-body"></div>
    <button type="button" class="toast-close" aria-label="Dismiss notification" onclick="hideToast()">&times;</button>
  </div>
</div>

<script>
let lastSnap = null;
let currentTab = 'active';
let settingsInitialized = false;
let lastAtorOptsSig = '';
let lastRenderedErrorKey = null;
let lastRenderedEventsSig = null;
let backendDisconnected = false;
let splashDismissed = false;
let lastContactAt = null;
let refreshInFlight = false;
let delugeActionInFlight = false;

function esc(s) {
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function fmtBytes(b) {
  if (!b || b <= 0) return '0 B';
  const u = ['B','KiB','MiB','GiB','TiB'];
  let i = 0, v = b;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return v.toFixed(v >= 100 ? 0 : v >= 10 ? 1 : 2) + ' ' + u[i];
}
function fmtSpeed(bps) { return fmtBytes(bps) + '/s'; }
function fmtDur(sec) {
  if (sec === null || sec === undefined || sec < 0) return '—';
  sec = Math.floor(sec);
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m < 60) return m + 'm ' + s + 's';
  const h = Math.floor(m / 60), rm = m % 60;
  if (h < 48) return h + 'h ' + rm + 'm';
  const d = Math.floor(h / 24), rh = h % 24;
  return d + 'd ' + rh + 'h';
}
function fmtAgo(ts) {
  if (!ts) return 'never';
  const d = Math.max(0, Math.floor(Date.now()/1000 - ts));
  return d < 5 ? 'just now' : fmtDur(d) + ' ago';
}
function fmtTime(ts) {
  if (!ts) return '—';
  return new Date(ts * 1000).toLocaleString();
}
function hideToast() {
  const el = document.getElementById('toast');
  el.classList.remove('show');
  clearTimeout(window._toastTimer);
}
function showToast(msg, opts = {}) {
  const el = document.getElementById('toast');
  const body = document.getElementById('toast-body');
  const isError = Boolean(opts.isError);
  el.classList.toggle('err', isError);
  if (opts.html) {
    body.innerHTML = opts.html;
  } else {
    body.textContent = msg;
  }
  el.classList.add('show');
  clearTimeout(window._toastTimer);
  const multiline = String(msg || '').includes('\n') || Boolean(opts.html && String(opts.html).includes('tb-code'));
  const duration = opts.durationMs || (isError ? (multiline ? 10000 : 6000) : 3200);
  window._toastTimer = setTimeout(() => el.classList.remove('show'), duration);
}
async function copyLastError() {
  const text = lastSnap?.last_error;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast('Copied error to clipboard');
  } catch (_err) {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
    showToast('Copied error to clipboard');
  }
}
function switchTab(tab) {
  currentTab = tab;
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('.panel').forEach(p => p.classList.toggle('active', p.id === 'panel-' + tab));
}

function syncActionButtons() {
  document.body.classList.toggle('offline', backendDisconnected);
  document.querySelectorAll('button.action-btn').forEach(btn => {
    btn.disabled = backendDisconnected || (delugeActionInFlight && btn.id === 'btn-pause-deluge');
  });
}

function updateOfflineMeta(errMsg) {
  const contactText = lastContactAt
    ? 'Last contact: ' + fmtAgo(lastContactAt) + ' (' + fmtTime(lastContactAt) + ')'
    : 'Last contact: never';
  const contactEl = document.getElementById('offline-last-contact');
  if (contactEl) contactEl.textContent = contactText;
  if (errMsg) {
    const det = document.getElementById('offline-error-detail');
    if (det) det.textContent = errMsg;
  }
  const bannerText = document.getElementById('offline-banner-text');
  if (bannerText) {
    bannerText.textContent =
      'Backend connection lost (' + (lastContactAt ? 'last contact ' + fmtAgo(lastContactAt) : 'never connected') +
      ') — showing last known state. All action buttons are disabled.';
  }
}

function setDisconnected(errMsg) {
  const wasConnected = !backendDisconnected;
  backendDisconnected = true;
  if (wasConnected) {
    splashDismissed = false;
  }
  const pill = document.getElementById('pill-status');
  pill.textContent = 'Disconnected';
  pill.className = 'pill err';
  updateOfflineMeta(errMsg || 'Unable to reach backend');
  document.getElementById('offline-splash').classList.toggle('show', !splashDismissed);
  document.getElementById('offline-banner').classList.toggle('show', splashDismissed);
  syncActionButtons();
}

function setConnected() {
  const wasDisconnected = backendDisconnected;
  backendDisconnected = false;
  splashDismissed = false;
  lastContactAt = Date.now() / 1000;
  document.getElementById('offline-splash').classList.remove('show');
  document.getElementById('offline-banner').classList.remove('show');
  syncActionButtons();
  if (wasDisconnected) {
    showToast('Connection to backend reestablished');
  }
}

function dismissOfflineSplash() {
  splashDismissed = true;
  document.getElementById('offline-splash').classList.remove('show');
  if (backendDisconnected) {
    document.getElementById('offline-banner').classList.add('show');
  }
}

function showOfflineSplash() {
  if (!backendDisconnected) return;
  splashDismissed = false;
  document.getElementById('offline-banner').classList.remove('show');
  document.getElementById('offline-splash').classList.add('show');
}

async function postAction(url, body, okMsg) {
  if (backendDisconnected) return;
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})
    });
    const d = await r.json();
    if (!r.ok) {
      const err = new Error(d.error || ('HTTP ' + r.status));
      err.errorHtml = d.error_html || '';
      throw err;
    }
    if (okMsg) showToast(typeof okMsg === 'function' ? okMsg(d) : okMsg);
    await refresh();
  } catch (e) {
    if (e instanceof TypeError) {
      setDisconnected(e.message);
    } else {
      showToast('Error: ' + e.message, { isError: true, html: e.errorHtml || '' });
    }
  }
}

function togglePause() {
  if (!lastSnap) return;
  if (lastSnap.paused) postAction('/api/control/resume', {}, 'Auto-adding resumed');
  else postAction('/api/control/pause', {}, 'Auto-adding paused');
}

async function toggleDelugePause() {
  if (!lastSnap || backendDisconnected || delugeActionInFlight) return;
  delugeActionInFlight = true;
  syncActionButtons();
  try {
    if (lastSnap.deluge_paused) {
      await postAction(
        '/api/control/resume-deluge',
        {},
        d => `Resumed Deluge (${d.resumed_count ?? 0} torrent${d.resumed_count === 1 ? '' : 's'} resumed)`
      );
    } else {
      await postAction(
        '/api/control/pause-deluge',
        {},
        d => `Paused Deluge (${d.paused_count ?? 0} torrent${d.paused_count === 1 ? '' : 's'} paused)`
      );
    }
  } finally {
    delugeActionInFlight = false;
    syncActionButtons();
  }
}

function removeTorrentBtn(btn) {
  const btih = btn.dataset.btih;
  const name = btn.dataset.name;
  const zeroBytes = btn.dataset.zeroBytes === '1';
  const willDelete = Boolean(lastSnap?.config?.remove_zero_byte_data && zeroBytes);
  const note = willDelete
    ? '(0 B downloaded — data will be deleted)'
    : '(Files on disk will be kept)';
  if (!confirm('Remove "' + name + '" from Deluge? ' + note)) return;
  postAction('/api/torrent/' + btih + '/remove', {}, 'Removed ' + name);
}

function renderChart(points) {
  const svg = document.getElementById('speed-chart');
  const meta = document.getElementById('chart-meta');
  if (!points || points.length < 2) {
    svg.innerHTML = '<text x="450" y="60" text-anchor="middle" fill="#8fa1be" font-size="13">Collecting throughput samples…</text>';
    meta.textContent = '';
    return;
  }
  const W = 900, H = 110, pad = 6;
  const maxBps = Math.max(1024 * 1024, ...points.map(p => Math.max(p.dl_bps || 0, p.ul_bps || 0)));
  const x = i => pad + (i / (points.length - 1)) * (W - 2 * pad);
  const y = v => H - pad - (Math.min(v, maxBps) / maxBps) * (H - 2 * pad);

  const dlPts = points.map((p, i) => x(i).toFixed(1) + ',' + y(p.dl_bps || 0).toFixed(1)).join(' ');
  const ulPts = points.map((p, i) => x(i).toFixed(1) + ',' + y(p.ul_bps || 0).toFixed(1)).join(' ');
  const areaPts = x(0).toFixed(1) + ',' + (H - pad) + ' ' + dlPts + ' ' + x(points.length - 1).toFixed(1) + ',' + (H - pad);

  let targetLine = '';
  const targetBps = (lastSnap?.config?.target_download_speed_mbps || 0) * 1024 * 1024;
  if (targetBps > 0 && targetBps <= maxBps) {
    const ty = y(targetBps).toFixed(1);
    targetLine = `<line x1="${pad}" y1="${ty}" x2="${W-pad}" y2="${ty}" stroke="#f4bf4f" stroke-dasharray="4 4" stroke-opacity="0.55" stroke-width="1"/>`;
  }

  svg.innerHTML =
    `<line x1="${pad}" y1="${H-pad}" x2="${W-pad}" y2="${H-pad}" stroke="#263248" stroke-width="1"/>` +
    targetLine +
    `<polygon points="${areaPts}" fill="rgba(108,140,255,0.16)"/>` +
    `<polyline points="${dlPts}" fill="none" stroke="#6c8cff" stroke-width="2"/>` +
    `<polyline points="${ulPts}" fill="none" stroke="#38d39f" stroke-width="1.5"/>`;
  meta.textContent = 'Peak scale: ' + fmtSpeed(maxBps) + ' · ' + points.length + ' samples';
}

function renderActive(rows) {
  const tb = document.getElementById('tb-active');
  document.getElementById('t-active').textContent = rows.length;
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="11" class="empty">No active torrents in Deluge.</td></tr>';
    return;
  }
  tb.innerHTML = rows.map(r => {
    let timer = '';
    if (r.state === 'Seeding') {
      timer = 'R ' + (r.ratio == null ? '∞' : r.ratio.toFixed(2)) + ' · ' + fmtDur(r.seeding_time_seconds);
    } else if (r.grace_remaining_seconds != null) {
      timer = 'Grace ' + fmtDur(r.grace_remaining_seconds);
    } else if (r.stall_elapsed_seconds != null && r.stall_threshold_seconds) {
      const pct = Math.min(100, Math.round(100 * r.stall_elapsed_seconds / r.stall_threshold_seconds));
      timer = `<span style="color:${pct > 70 ? 'var(--red)' : 'var(--yellow)'}">Stall ${fmtDur(r.stall_elapsed_seconds)}/${fmtDur(r.stall_threshold_seconds)}</span>`;
    } else {
      timer = r.eta_seconds ? 'ETA ' + fmtDur(r.eta_seconds) : '—';
    }
    const flags = (!r.managed ? '<span class="badge b-unmanaged">unmanaged</span>' : '') +
                  (r.rescue_seeding ? '<span class="badge b-critical">rescue</span>' : '') +
                  (r.pinned ? '<span class="badge b-pinned">pinned</span>' : '');
    const zeroBytes = r.state !== 'Seeding' && r.total_done_bytes === 0 && (r.all_time_download_bytes || 0) === 0 && r.progress === 0;
    const actions = r.managed
      ? `<button class="sm action-btn" onclick="postAction('/api/torrent/${r.btih}/pin', {}, 'Toggled pin')">${r.pinned ? 'Unpin' : 'Pin'}</button> ` +
        `<button class="sm danger action-btn" data-btih="${esc(r.btih)}" data-name="${esc(r.name)}" data-zero-bytes="${zeroBytes ? '1' : '0'}" onclick="removeTorrentBtn(this)">Remove</button>`
      : '<span class="sub">read-only</span>';
    return `<tr>
      <td><span class="badge b-${esc(r.state)}">${esc(r.state)}</span>${flags}</td>
      <td><span class="badge b-${esc(r.ator_danger)}">${esc(r.ator_danger)}</span> ${r.ator_live_seeders != null ? r.ator_live_seeders + 's' : ''}</td>
      <td class="name" title="${esc(r.name)} (${esc(r.btih)})">${esc(r.name)}</td>
      <td class="mono">${esc(r.source || '—')}</td>
      <td><span class="prog"><span class="bar"><i class="${r.progress >= 99.9 ? 'green' : ''}" style="width:${Math.min(100, r.progress)}%"></i></span><span class="mono">${r.progress.toFixed(1)}%</span></span></td>
      <td class="mono">${fmtBytes(r.total_done_bytes)} / ${fmtBytes(r.total_size_bytes)}</td>
      <td class="mono" style="color:${r.download_rate_bps > 0 ? 'var(--accent)' : 'var(--muted)'}">${fmtSpeed(r.download_rate_bps)}</td>
      <td class="mono" style="color:${r.upload_rate_bps > 0 ? 'var(--green)' : 'var(--muted)'}">${fmtSpeed(r.upload_rate_bps)}</td>
      <td class="mono">${r.num_seeds}(${r.total_seeds}) / ${r.num_peers}(${r.total_peers})</td>
      <td class="mono">${timer}</td>
      <td>${actions}</td>
    </tr>`;
  }).join('');
  syncActionButtons();
}

function renderCandidates(rows) {
  const tb = document.getElementById('tb-cand');
  document.getElementById('t-cand').textContent = rows.length;
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="11" class="empty">No eligible local ATor candidates match current filters &amp; disk budget.</td></tr>';
    return;
  }
  const preferOtherAa = Boolean(lastSnap?.config?.prefer_other_aa);
  tb.innerHTML = rows.map((c, idx) => `<tr>
    <td class="mono">${idx + 1}</td>
    <td><span class="badge b-${esc(c.danger)}">${esc(c.danger)}</span>${preferOtherAa && c.group === 'other_aa' ? ' <span class="badge b-Moving">other_aa</span>' : ''}${c.is_partial_resume ? ` <span class="badge b-pinned">resume ${Number(c.partial_progress_pct).toFixed(1)}%</span>` : ''}</td>
    <td class="mono">${c.live_seeders}</td>
    <td class="mono">${c.live_leechers}</td>
    <td>${esc(c.trend)}</td>
    <td>${esc(c.swarm_state)}</td>
    <td class="mono">${Number(c.data_size_gb).toFixed(2)}</td>
    <td class="mono">${c.anna_score != null ? Number(c.anna_score).toFixed(1) : '—'}</td>
    <td class="mono">${esc(c.group)}/${esc(c.source)}</td>
    <td class="name" title="${esc(c.name)}">${esc(c.name)}</td>
    <td><button class="sm primary action-btn" onclick="postAction('/api/torrent/${c.btih}/add', {}, 'Added torrent')">Add Now</button></td>
  </tr>`).join('');
  syncActionButtons();
}

function renderHistory() {
  if (!lastSnap) return;
  const f = document.getElementById('hist-filter').value;
  const all = lastSnap.history_torrents || [];
  const rows = f ? all.filter(r => r.status === f) : all;
  document.getElementById('t-hist').textContent = all.length;
  const tb = document.getElementById('tb-hist');
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="10" class="empty">No matching history entries.</td></tr>';
    return;
  }
  const now = Date.now() / 1000;
  tb.innerHTML = rows.map(r => {
    let timeInfo = fmtAgo(r.removed_at || r.completed_at || r.added_at);
    if (r.status === 'stalled_cooldown' && r.cooldown_until) {
      const rem = r.cooldown_until - now;
      timeInfo = rem > 0 ? 'Retry in ' + fmtDur(rem) : 'Eligible now';
    }
    const canRetry = ['stalled_cooldown', 'abandoned', 'manual_removed', 'removed_externally'].includes(r.status);
    return `<tr>
      <td><span class="badge b-unknown">${esc(r.status)}</span></td>
      <td><span class="badge b-${esc(r.ator_danger)}">${esc(r.ator_danger)}</span> ${r.ator_live_seeders ?? ''}</td>
      <td class="name" title="${esc(r.name)}">${esc(r.name)}</td>
      <td class="mono">${esc(r.source)}</td>
      <td class="mono">${Number(r.data_size_gb).toFixed(2)}</td>
      <td class="mono">${Number(r.last_progress_pct).toFixed(1)}%</td>
      <td class="mono">${r.retry_count}</td>
      <td class="reason" title="${esc(r.removal_reason || '')}">${esc(r.removal_reason || '—')}</td>
      <td class="mono">${timeInfo}</td>
      <td>${canRetry ? `<button class="sm action-btn" onclick="postAction('/api/torrent/${r.btih}/retry', {}, 'Marked eligible for retry')">Retry</button>` : '—'}</td>
    </tr>`;
  }).join('');
  syncActionButtons();
}

function renderEvents(events) {
  document.getElementById('t-ev').textContent = events.length;
  const sig = events.map(e => `${e.timestamp}|${e.level}|${e.action}|${e.message}`).join('\n');
  if (sig === lastRenderedEventsSig) return;
  lastRenderedEventsSig = sig;
  const tb = document.getElementById('tb-events');
  if (!events.length) {
    tb.innerHTML = '<tr><td colspan="4" class="empty">No events logged yet.</td></tr>';
    return;
  }
  const lvlClass = {success: 'b-Seeding', info: 'b-Downloading', warning: 'b-Queued', error: 'b-Error'};
  tb.innerHTML = events.map(e => `<tr>
    <td class="mono">${fmtTime(e.timestamp)}</td>
    <td><span class="badge ${lvlClass[e.level] || 'b-unknown'}">${esc(e.level)}</span></td>
    <td class="mono">${esc(e.action)}</td>
    <td class="ev-msg">${e.message_html || esc(e.message)}</td>
  </tr>`).join('');
}

function updateMsCount(key) {
  const box = document.querySelector(`[data-ms-key="${key}"]`);
  if (!box) return;
  const total = box.querySelectorAll('input[type="checkbox"]').length;
  const checked = box.querySelectorAll('input[type="checkbox"]:checked').length;
  const emptyHint = box.dataset.msEmptyHint || 'none';
  const el = box.querySelector('.ms-meta');
  if (el) el.textContent = checked === 0 ? `0 of ${total} selected (${emptyHint})` : `${checked} of ${total} selected`;
}

function setAllMs(key, checked) {
  const box = document.querySelector(`[data-ms-key="${key}"]`);
  if (!box) return;
  box.querySelectorAll('input[type="checkbox"]').forEach(cb => { cb.checked = checked; });
  updateMsCount(key);
}

function renderMultiselect(f, selectedList, atorOpts, countsMap) {
  const selected = new Set(selectedList || []);
  const allOpts = [...new Set([...(atorOpts || []), ...selected])].sort();
  const emptyHint = f.emptyHint || 'none';
  const itemsHtml = allOpts.length
    ? allOpts.map(opt => {
        const info = countsMap && countsMap[opt];
        const cntText = info ? `${info.local.toLocaleString()}/${info.total.toLocaleString()}` : '';
        const title = info && info.group ? `${info.group}/${opt} (${info.local} local / ${info.total} total)` : opt;
        return `<label class="ms-item" title="${esc(title)}">` +
          `<input type="checkbox" value="${esc(opt)}" ${selected.has(opt) ? 'checked' : ''} onchange="updateMsCount('${f.k}')">` +
          `<span class="ms-name mono">${esc(opt)}</span>` +
          (cntText ? `<span class="ms-cnt mono">${cntText}</span>` : '') +
          `</label>`;
      }).join('')
    : '<div class="ms-empty">Waiting for ATor catalog to load…</div>';
  const selCount = allOpts.filter(o => selected.has(o)).length;
  const metaText = selCount === 0
    ? `0 of ${allOpts.length} selected (${emptyHint})`
    : `${selCount} of ${allOpts.length} selected`;
  return `<div class="field field-wide">` +
    `<label>${esc(f.label)}</label>` +
    `<div class="ms-wrap" data-ms-key="${f.k}" data-ms-empty-hint="${esc(emptyHint)}">` +
      `<div class="ms-head">` +
        `<span class="ms-meta">${esc(metaText)}</span>` +
        `<span class="ms-actions">` +
          `<button type="button" class="sm action-btn" onclick="setAllMs('${f.k}', true)">All</button>` +
          `<button type="button" class="sm action-btn" onclick="setAllMs('${f.k}', false)">Clear</button>` +
        `</span>` +
      `</div>` +
      `<div class="ms-list">${itemsHtml}</div>` +
    `</div>` +
  `</div>`;
}

function populateSettings(snap, force = false) {
  if (!snap) return;
  const ator = snap.ator || {};
  const availGroups = ator.available_groups || [];
  const availSources = ator.available_sources || [];
  const optsSig = JSON.stringify([availGroups, availSources]);
  if (!force && settingsInitialized) {
    // Re-populate multiselect options if ATor catalog just finished loading or changed
    if (optsSig !== lastAtorOptsSig) {
      refreshMultiselectOptions(snap);
      lastAtorOptsSig = optsSig;
    }
    return;
  }
  settingsInitialized = true;
  lastAtorOptsSig = optsSig;
  const cfg = snap.config;
  const meta = snap.meta || {};
  const fields = [
    {k: 'strategy', label: 'ATor Selection Strategy', type: 'select', opts: meta.strategies || []},
    {k: 'skip_dead', label: 'Skip Dead Torrents (0 seeders)', type: 'checkbox'},
    {k: 'include_healthy_fallback', label: 'Fallback to Healthy (6+ seeders)', type: 'checkbox'},
    {k: 'prefer_partial_stalled', label: 'Prefer Partially Downloaded Stalled Torrents on Retry', type: 'checkbox'},
    {k: 'prefer_other_aa', label: 'Strongly Weight other_aa Before Other Torrents (aa_derived_mirror_metadata first)', type: 'checkbox'},
    {k: 'content_type', label: 'Content Type Filter', type: 'select', opts: meta.content_types || ['all','content','metadata']},
    {k: 'include_groups', label: 'Include Groups (check none to include all)', type: 'multiselect', opts: availGroups, counts: ator.group_counts || {}, emptyHint: 'all groups'},
    {k: 'exclude_groups', label: 'Exclude Groups', type: 'multiselect', opts: availGroups, counts: ator.group_counts || {}, emptyHint: 'none excluded'},
    {k: 'include_sources', label: 'Include Sources (check none to include all)', type: 'multiselect', opts: availSources, counts: ator.source_counts || {}, emptyHint: 'all sources'},
    {k: 'exclude_sources', label: 'Exclude Sources', type: 'multiselect', opts: availSources, counts: ator.source_counts || {}, emptyHint: 'none excluded'},
    {k: 'min_size_gb', label: 'Min Torrent Size (GB)', type: 'number', step: '0.1'},
    {k: 'max_size_gb', label: 'Max Torrent Size (GB, 0=unlimited)', type: 'number', step: '1'},
    {k: 'min_concurrent_downloads', label: 'Min Concurrent Downloads', type: 'number', step: '1'},
    {k: 'max_concurrent_downloads', label: 'Max Concurrent Downloads', type: 'number', step: '1'},
    {k: 'target_download_speed_mbps', label: 'Target Aggregate Speed (MiB/s)', type: 'number', step: '0.5'},
    {k: 'max_adds_per_cycle', label: 'Max Adds Per Cycle', type: 'number', step: '1'},
    {k: 'scale_up_cooldown_seconds', label: 'Scale-Up Cooldown (sec)', type: 'number', step: '10'},
    {k: 'poll_interval_seconds', label: 'Poll Interval (sec)', type: 'number', step: '5'},
    {k: 'startup_grace_seconds', label: 'Startup Grace Period (sec)', type: 'number', step: '30'},
    {k: 'min_download_speed_bps', label: 'Min Active Speed (bytes/sec)', type: 'number', step: '1024'},
    {k: 'zero_progress_stall_seconds', label: '0% Progress Stall Timeout (sec)', type: 'number', step: '60'},
    {k: 'stall_timeout_seconds', label: 'Partial Progress Stall Timeout (sec)', type: 'number', step: '60'},
    {k: 'remove_stalled_data', label: 'Delete Partial Data on Stall (--remove_data)', type: 'checkbox'},
    {k: 'remove_zero_byte_data', label: 'Delete Data on 0-Byte Removal (--remove_data)', type: 'checkbox'},
    {k: 'retry_cooldown_hours', label: 'Initial Retry Cooldown (hours)', type: 'number', step: '1'},
    {k: 'max_retries', label: 'Max Stall Retries Before Abandon', type: 'number', step: '1'},
    {k: 'seed_max_ratio', label: 'Completed Seed Max Ratio (0=off)', type: 'number', step: '0.1'},
    {k: 'seed_max_time_hours', label: 'Completed Seed Max Hours (0=off)', type: 'number', step: '1'},
    {k: 'seed_limit_mode', label: 'Seed Limit Mode (ratio vs time)', type: 'select', opts: meta.seed_limit_modes || ['either','both']},
    {k: 'max_seeding_torrents', label: 'Max Seeding Torrents Cap (0=unlimited)', type: 'number', step: '1'},
    {k: 'prefer_rescue_seeding', label: 'Keep & Resume Seeding Local Dead/Critical Torrents', type: 'checkbox'},
    {k: 'max_rescue_adds_per_cycle', label: 'Max Rescue Seeds Resumed Per Cycle', type: 'number', step: '1'},
    {k: 'min_free_disk_gb', label: 'Min Free Disk Reserve (GB)', type: 'number', step: '10'},
    {k: 'status_log_interval_seconds', label: 'Periodic Status Log Interval (sec, 0=off)', type: 'number', step: '60'},
  ];
  const box = document.getElementById('settings-fields');
  box.innerHTML = fields.map(f => {
    const val = cfg[f.k];
    if (f.type === 'checkbox') {
      return `<div class="field"><label>${esc(f.label)}</label><input type="checkbox" name="${f.k}" ${val ? 'checked' : ''}></div>`;
    }
    if (f.type === 'select') {
      const opts = f.opts.map(o => `<option value="${esc(o)}" ${o === val ? 'selected' : ''}>${esc(o)}</option>`).join('');
      return `<div class="field"><label>${esc(f.label)}</label><select name="${f.k}">${opts}</select></div>`;
    }
    if (f.type === 'multiselect') {
      return renderMultiselect(f, val, f.opts, f.counts);
    }
    return `<div class="field"><label>${esc(f.label)}</label><input type="number" step="${f.step || 'any'}" name="${f.k}" value="${esc(val)}"></div>`;
  }).join('');
  syncActionButtons();
}

function refreshMultiselectOptions(snap) {
  const ator = snap.ator || {};
  const specs = [
    {k: 'include_groups', opts: ator.available_groups || [], counts: ator.group_counts || {}},
    {k: 'exclude_groups', opts: ator.available_groups || [], counts: ator.group_counts || {}},
    {k: 'include_sources', opts: ator.available_sources || [], counts: ator.source_counts || {}},
    {k: 'exclude_sources', opts: ator.available_sources || [], counts: ator.source_counts || {}},
  ];
  for (const s of specs) {
    const wrap = document.querySelector(`[data-ms-key="${s.k}"]`);
    if (!wrap) continue;
    const existingCbs = wrap.querySelectorAll('input[type="checkbox"]');
    const currentChecked = Array.from(wrap.querySelectorAll('input[type="checkbox"]:checked')).map(cb => cb.value);
    const selected = new Set(existingCbs.length ? currentChecked : (snap.config[s.k] || []));
    const allOpts = [...new Set([...s.opts, ...selected])].sort();
    const listEl = wrap.querySelector('.ms-list');
    if (!listEl) continue;
    listEl.innerHTML = allOpts.length
      ? allOpts.map(opt => {
          const info = s.counts[opt];
          const cntText = info ? `${info.local.toLocaleString()}/${info.total.toLocaleString()}` : '';
          const title = info && info.group ? `${info.group}/${opt} (${info.local} local / ${info.total} total)` : opt;
          return `<label class="ms-item" title="${esc(title)}">` +
            `<input type="checkbox" value="${esc(opt)}" ${selected.has(opt) ? 'checked' : ''} onchange="updateMsCount('${s.k}')">` +
            `<span class="ms-name mono">${esc(opt)}</span>` +
            (cntText ? `<span class="ms-cnt mono">${cntText}</span>` : '') +
            `</label>`;
        }).join('')
      : '<div class="ms-empty">Waiting for ATor catalog to load…</div>';
    updateMsCount(s.k);
  }
}

async function saveSettings(e) {
  e.preventDefault();
  const form = document.getElementById('settings-form');
  const payload = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    payload[el.name] = el.type === 'checkbox' ? el.checked : el.value;
  }
  document.querySelectorAll('[data-ms-key]').forEach(box => {
    const key = box.dataset.msKey;
    payload[key] = Array.from(box.querySelectorAll('input[type="checkbox"]:checked')).map(cb => cb.value);
  });
  await postAction('/api/config', payload, 'Saved settings');
  populateSettings(lastSnap, true);
}

async function refresh() {
  if (refreshInFlight) return;
  refreshInFlight = true;
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 4500);
  try {
    const r = await fetch('/api/status', { signal: controller.signal, cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const s = await r.json();
    lastSnap = s;
    setConnected();

    const pill = document.getElementById('pill-status');
    if (s.last_error) {
      pill.textContent = 'Error'; pill.className = 'pill err';
    } else if (s.paused && s.deluge_paused) {
      pill.textContent = 'All Paused'; pill.className = 'pill warn';
    } else if (s.deluge_paused) {
      pill.textContent = 'Deluge Paused'; pill.className = 'pill warn';
    } else if (s.paused) {
      pill.textContent = 'Paused'; pill.className = 'pill warn';
    } else {
      pill.textContent = 'Running'; pill.className = 'pill ok';
    }
    document.getElementById('pill-dry').style.display = s.dry_run ? '' : 'none';
    const pauseGroup = document.getElementById('pause-group');
    const pauseBtn = document.getElementById('btn-pause');
    pauseBtn.textContent = s.paused ? 'Resume Scheduler' : 'Scheduler';
    pauseBtn.title = s.paused
      ? 'Resume torrent management (adding / removing) only'
      : 'Pause torrent management (adding / removing) only';
    pauseBtn.classList.toggle('paused-active', Boolean(s.paused));
    const delugePauseBtn = document.getElementById('btn-pause-deluge');
    delugePauseBtn.textContent = s.deluge_paused ? 'Resume Deluge' : 'Deluge';
    delugePauseBtn.title = s.deluge_paused
      ? 'Resume torrents paused in Deluge'
      : 'Pause all torrents in Deluge (and suspend auto-adding until resumed)';
    delugePauseBtn.classList.toggle('paused-active', Boolean(s.deluge_paused));
    if (pauseGroup) {
      pauseGroup.classList.toggle('has-paused', Boolean(s.paused || s.deluge_paused));
    }
    document.getElementById('pill-poll').textContent = 'Poll: ' + fmtAgo(s.last_cycle_at) + ' (' + s.last_cycle_duration_ms + 'ms)';
    document.getElementById('pill-ator').textContent =
      'ATor: ' + (s.ator.local_matched || 0).toLocaleString() + '/' + (s.ator.total_rows || 0).toLocaleString() +
      (s.ator.stats?.scrape_time ? ' · scraped ' + s.ator.stats.scrape_time.replace('T',' ').replace('Z',' UTC') : '');

    const errB = document.getElementById('err-banner');
    if (s.last_error) {
      const errKey = s.last_error + '\n' + (s.last_error_html || '');
      if (errKey !== lastRenderedErrorKey) {
        document.getElementById('err-text').innerHTML =
          s.last_error_html || `<pre class="err-pre">${esc(s.last_error)}</pre>`;
        lastRenderedErrorKey = errKey;
      }
      errB.classList.add('show');
    } else {
      if (lastRenderedErrorKey !== '') {
        document.getElementById('err-text').innerHTML = '';
        lastRenderedErrorKey = '';
      }
      errB.classList.remove('show');
    }
    const noteB = document.getElementById('note-banner');
    document.getElementById('note-text').textContent = 'Scaler: ' + (s.scaling_note || '—');
    document.getElementById('uptime-text').textContent = 'Uptime ' + fmtDur(s.uptime_seconds);
    noteB.classList.add('show');

    const targetBps = (s.config.target_download_speed_mbps || 1) * 1024 * 1024;
    document.getElementById('k-dl').textContent = fmtSpeed(s.daemon.download_rate_bps);
    document.getElementById('k-dl-avg').textContent = fmtSpeed(s.daemon.avg_download_rate_bps);
    document.getElementById('k-dl-target').textContent = s.config.target_download_speed_mbps + ' MiB/s';
    document.getElementById('k-ul').textContent = fmtSpeed(s.daemon.upload_rate_bps);
    const spPct = Math.min(100, Math.round(100 * s.daemon.avg_download_rate_bps / Math.max(1, targetBps)));
    document.getElementById('b-speed').style.width = spPct + '%';

    document.getElementById('k-active-dl').textContent = s.counts.managed_downloading;
    document.getElementById('k-active-seed').textContent = s.counts.managed_seeding;
    document.getElementById('k-window').textContent = s.config.min_concurrent_downloads + '–' + s.config.max_concurrent_downloads;
    document.getElementById('k-unmanaged').textContent = s.counts.unmanaged;
    document.getElementById('k-dht').textContent = s.daemon.dht_nodes;
    const concPct = Math.min(100, Math.round(100 * s.counts.managed_downloading / Math.max(1, s.config.max_concurrent_downloads)));
    document.getElementById('b-conc').style.width = concPct + '%';

    const d = s.disk || {};
    const fmtGib = g => {
      const v = Number(g) || 0;
      return v >= 1024 ? (v / 1024).toFixed(2) + ' TiB' : v.toFixed(1) + ' GiB';
    };
    const isSplitFs = d.same_filesystem === false && d.download && d.completed;
    document.getElementById('k-disk-path').textContent = isSplitFs
      ? (d.limiting_disk ? d.limiting_disk + ': ' : '') + (d.checked_path || '—')
      : (d.checked_path || '—');
    document.getElementById('k-budget').textContent = d.ok ? fmtGib(d.available_budget_gb) : 'N/A';
    document.getElementById('k-free').textContent = d.ok ? fmtGib(d.free_gb) : '—';
    const primaryInFlight = isSplitFs && d[d.limiting_disk] ? d[d.limiting_disk].in_flight_gb : d.in_flight_remaining_gb;
    document.getElementById('k-inflight').textContent = d.ok ? (Number(primaryInFlight) || 0).toFixed(1) + ' GiB' : '—';
    document.getElementById('k-reserve').textContent = (d.min_free_disk_gb || 0).toFixed(0) + ' GiB';
    const splitEl = document.getElementById('k-disk-split');
    if (isSplitFs && d.ok) {
      splitEl.style.display = '';
      splitEl.textContent =
        'DL: ' + fmtGib(d.download.available_budget_gb) + ' avail (' + fmtGib(d.download.free_gb) + ' free, ' +
        d.download.in_flight_gb.toFixed(1) + ' GiB rem) · Done: ' +
        fmtGib(d.completed.available_budget_gb) + ' avail (' + fmtGib(d.completed.free_gb) + ' free, ' +
        d.completed.in_flight_gb.toFixed(1) + ' GiB full)';
    } else {
      splitEl.style.display = 'none';
      splitEl.textContent = '';
    }
    const dBar = document.getElementById('b-disk');
    const calcPct = info => (info && info.total_gb > 0) ? Math.min(100, Math.round(100 * info.used_gb / info.total_gb)) : 0;
    const usedPct = isSplitFs ? Math.max(calcPct(d.download), calcPct(d.completed)) : calcPct(d);
    dBar.style.width = usedPct + '%';
    dBar.className = usedPct > 92 ? 'red' : usedPct > 80 ? 'warn' : 'green';

    document.getElementById('k-completed').textContent = (s.stats.total_completed || 0).toLocaleString();
    document.getElementById('k-completed-tb').textContent = ((s.stats.total_bytes_completed || 0) / (1024**4)).toFixed(2) + ' TiB';
    document.getElementById('k-added').textContent = (s.stats.total_added || 0).toLocaleString();
    document.getElementById('k-stalled').textContent = (s.stats.total_removed_stalled || 0).toLocaleString();
    document.getElementById('k-seeded-rm').textContent = (s.stats.total_removed_seeded || 0).toLocaleString();
    document.getElementById('k-pool').textContent = (s.counts.eligible_candidates || 0).toLocaleString();
    document.getElementById('k-strategy').textContent =
      s.config.strategy +
      (s.config.skip_dead ? ', skip-dead' : '') +
      (s.config.prefer_other_aa ? ', prefer-other-aa' : '');

    renderChart(s.metrics_history);
    renderActive(s.active_torrents || []);
    renderCandidates(s.next_candidates || []);
    renderHistory();
    renderEvents(s.events || []);
    populateSettings(s);
    syncActionButtons();
  } catch (e) {
    const msg = e && e.name === 'AbortError'
      ? 'Request timed out waiting for backend'
      : (e && e.message ? e.message : 'Unable to reach backend');
    setDisconnected(msg);
  } finally {
    clearTimeout(timeoutId);
    refreshInFlight = false;
  }
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""

DASHBOARD_HTML = _DASHBOARD_HTML_TEMPLATE.replace("/*__PYTB_CSS__*/", get_traceback_css())
