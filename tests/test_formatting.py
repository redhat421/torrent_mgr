"""Unit tests for exception/error formatting, syntax highlighting, and rich logging."""

from __future__ import annotations

import io
import logging
import os
import sys
import unittest
from unittest.mock import patch

import torrent_mgr.formatting as fmt

CHAINED_DELUGE_TRACEBACK = """\
deluge-console exited -2 for ['status', '-r']: Traceback (most recent call last):
  File "/usr/lib/python3.13/site-packages/pkg_resources/__init__.py", line 3405, in _dep_map
    return self.__dep_map
           ^^^^^^^^^^^^^^
  File "/usr/lib/python3.13/site-packages/pkg_resources/__init__.py", line 3185, in __getattr__
    raise AttributeError(attr)
AttributeError: _DistInfoDistribution__dep_map

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/usr/bin/deluge-console", line 33, in <module>
    sys.exit(load_entry_point('deluge==2.2.0', 'console_scripts', 'deluge-console')())
             ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~^^
KeyboardInterrupt"""

TWISTED_FAILURE = """\
deluge-console auth error:
[Failure instance: Traceback: <class 'deluge.error.BadLoginError'>: Password does not match
/usr/lib/python3.13/site-packages/deluge/core/authmanager.py:124:authorize
]"""


class TestErrorFormatting(unittest.TestCase):
    def test_normalize_error_text_splits_inline_traceback_and_crlf(self) -> None:
        raw = "deluge-console exited 1: Traceback (most recent call last):\r\n  File \"a.py\", line 1\r\nValueError: bad"
        norm = fmt.normalize_error_text(raw)
        self.assertNotIn("\r", norm)
        self.assertTrue(norm.startswith("deluge-console exited 1:\nTraceback (most recent call last):\n"))

        plain = "line one\r\nline two"
        self.assertEqual(fmt.normalize_error_text(plain), "line one\nline two")

    def test_has_traceback_and_summarize_error(self) -> None:
        self.assertTrue(fmt.has_traceback(CHAINED_DELUGE_TRACEBACK))
        self.assertTrue(fmt.has_traceback(TWISTED_FAILURE))
        self.assertFalse(fmt.has_traceback("Connection refused"))

        self.assertEqual(
            fmt.summarize_error(CHAINED_DELUGE_TRACEBACK),
            "deluge-console exited -2 for ['status', '-r']: KeyboardInterrupt",
        )
        self.assertEqual(
            fmt.summarize_error(TWISTED_FAILURE),
            "deluge-console auth error: deluge.error.BadLoginError: Password does not match",
        )
        self.assertEqual(
            fmt.summarize_error("first line\nsecond line\nthird line"),
            "first line (+2 more lines)",
        )
        self.assertEqual(fmt.summarize_error("single line error"), "single line error")

    def test_format_error_html_python_traceback_preserves_newlines_and_highlights(self) -> None:
        rendered = fmt.format_error_html(CHAINED_DELUGE_TRACEBACK, level="error", collapsible=True)
        self.assertIn('<details open class="err-details">', rendered)
        self.assertIn('<pre class="tb-code pytb">', rendered)
        self.assertIn("KeyboardInterrupt", rendered)
        self.assertIn('class="err-exc-badge"', rendered)
        # Newlines preserved inside <pre>
        pre_start = rendered.index('<pre class="tb-code pytb">')
        pre_end = rendered.index("</pre>", pre_start)
        pre_body = rendered[pre_start:pre_end]
        self.assertGreater(pre_body.count("\n"), 10)
        # Pygments syntax highlight classes present
        self.assertIn('class="gt"', pre_body)
        self.assertIn('class="gr"', pre_body)
        self.assertIn('class="nb"', pre_body)
        self.assertIn('class="m"', pre_body)
        self.assertIn('class="pm"', pre_body)

    def test_format_error_html_non_collapsible_and_fallback_without_pygments(self) -> None:
        with patch.object(fmt, "_HAS_PYGMENTS", False):
            rendered = fmt.format_error_html(CHAINED_DELUGE_TRACEBACK, level="error", collapsible=False)
            self.assertIn('<div class="err-block">', rendered)
            self.assertNotIn("<details", rendered)
            self.assertIn('<pre class="tb-code pytb">', rendered)
            self.assertIn('class="gt"', rendered)
            self.assertIn('class="gr"', rendered)
            self.assertIn('class="nb"', rendered)
            self.assertIn('class="m"', rendered)
            self.assertIn('class="pm"', rendered)
            css = fmt.get_traceback_css()
            self.assertIn(".pytb .gr", css)

    def test_format_error_html_twisted_multiline_singleline_and_non_error(self) -> None:
        tw = fmt.format_error_html(TWISTED_FAILURE, level="error")
        self.assertIn("deluge.error.BadLoginError", tw)
        self.assertIn('class="nb"', tw)
        self.assertIn('class="m"', tw)
        self.assertIn('class="nf"', tw)

        multiline_err = fmt.format_error_html("deluge-console failed:\nline 1\nline 2", level="error")
        self.assertIn('<pre class="err-pre">', multiline_err)
        self.assertIn("line 1\nline 2", multiline_err)

        single_err = fmt.format_error_html(
            "Failed to add foo: OSError [Errno 2] No such file: /var/data/foo.torrent",
            level="error",
        )
        self.assertIn('class="err-prefix"', single_err)
        self.assertIn('class="err-exc"', single_err)
        self.assertIn('class="err-code"', single_err)
        self.assertIn('class="err-path"', single_err)

        # Normal single-line info stays clean un-highlighted escaped text
        info = fmt.format_error_html("Added /var/data/foo.torrent cleanly", level="info")
        self.assertEqual(info, "Added /var/data/foo.torrent cleanly")

        # Multiline info preserves newlines without error red highlighting
        multiline_info = fmt.format_error_html("line a\nline b", level="info")
        self.assertEqual(multiline_info, '<div class="msg-pre">line a\nline b</div>')

    def test_format_error_html_escapes_html_injection(self) -> None:
        evil = (
            "<img src=x onerror=alert(1)>: Traceback (most recent call last):\n"
            '  File "<script>bad()</script>", line 1, in <module>\n'
            "    raise ValueError('<b>boom</b>')\n"
            "ValueError: <script>alert(2)</script>"
        )
        rendered = fmt.format_error_html(evil, level="error")
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<img ", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertIn("&lt;img ", rendered)

        plain_evil = fmt.format_error_html("Error: <script>x</script>", level="error")
        self.assertNotIn("<script>", plain_evil)
        self.assertIn("&lt;script&gt;", plain_evil)

    def test_should_use_color_respects_env_and_tty(self) -> None:
        class FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        class FakePipe(io.StringIO):
            def isatty(self) -> bool:
                return False

        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(fmt.should_use_color(FakeTTY()))
            self.assertFalse(fmt.should_use_color(FakePipe()))
        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True):
            self.assertFalse(fmt.should_use_color(FakeTTY()))
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            self.assertTrue(fmt.should_use_color(FakePipe()))
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            self.assertFalse(fmt.should_use_color(FakeTTY()))

    def test_configure_logging_color_and_plain_modes(self) -> None:
        root = logging.getLogger()
        orig_handlers = list(root.handlers)
        orig_level = root.level
        orig_excepthook = sys.excepthook
        try:
            # 1. Color mode (Rich) highlights live exceptions and embedded tracebacks
            color_buf = io.StringIO()
            fmt.configure_logging("INFO", stream=color_buf, force_color=True, install_excepthook=False)
            lg = logging.getLogger("test.formatting.color")
            lg.error("Deluge failed: %s", CHAINED_DELUGE_TRACEBACK)
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                lg.exception("Unhandled error")
            out_color = color_buf.getvalue()
            self.assertIn("\x1b[", out_color)
            self.assertIn("KeyboardInterrupt", out_color)
            self.assertIn("RuntimeError", out_color)

            # 2. Plain mode (non-TTY) emits clean newlines and zero ANSI escape codes
            plain_buf = io.StringIO()
            fmt.configure_logging("INFO", stream=plain_buf, force_color=False, install_excepthook=False)
            lg.error("Deluge failed: %s", CHAINED_DELUGE_TRACEBACK)
            out_plain = plain_buf.getvalue()
            self.assertNotIn("\x1b[", out_plain)
            self.assertIn(":\nTraceback (most recent call last):\n", out_plain)
            self.assertIn("KeyboardInterrupt", out_plain)
        finally:
            root.handlers[:] = orig_handlers
            root.setLevel(orig_level)
            sys.excepthook = orig_excepthook


if __name__ == "__main__":
    unittest.main()
