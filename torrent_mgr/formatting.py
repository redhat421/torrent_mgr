"""Error & exception formatting, syntax highlighting, and rich terminal logging.

Uses:
- ``Pygments`` (``PythonTracebackLexer`` + ``HtmlFormatter``) to syntax-highlight
  Python tracebacks into responsive, dark-theme HTML for the web dashboard.
- ``rich`` (``RichHandler`` + ``rich.traceback`` + ``rich.syntax.Syntax``) to
  pretty-print live exceptions and colorize terminal logs when attached to a TTY.

Both integrations degrade gracefully to clean stdlib-only fallbacks if either
library is unavailable.
"""

from __future__ import annotations

import html
import logging
import os
import re
import sys
from typing import Any, TextIO

try:
    import pygments
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import PythonTracebackLexer
    from pygments.style import Style as PygmentsStyle
    from pygments.token import (
        Comment,
        Error,
        Generic,
        Keyword,
        Name,
        Number,
        Operator,
        Punctuation,
        String,
        Text as PygmentsText,
    )

    _HAS_PYGMENTS = True
except ImportError:  # pragma: no cover - optional fallback
    pygments = None  # type: ignore[assignment]
    HtmlFormatter = None  # type: ignore[assignment,misc]
    PythonTracebackLexer = None  # type: ignore[assignment,misc]
    PygmentsStyle = object  # type: ignore[assignment,misc]
    _HAS_PYGMENTS = False

try:
    from rich.console import Console, ConsoleRenderable, Group
    from rich.logging import RichHandler
    from rich.syntax import Syntax
    from rich.text import Text as RichText
    from rich.traceback import install as rich_install_traceback

    _HAS_RICH = True
except ImportError:  # pragma: no cover - optional fallback
    Console = None  # type: ignore[assignment,misc]
    ConsoleRenderable = Any  # type: ignore[assignment,misc]
    Group = None  # type: ignore[assignment,misc]
    RichHandler = None  # type: ignore[assignment,misc]
    Syntax = None  # type: ignore[assignment,misc]
    RichText = None  # type: ignore[assignment,misc]
    rich_install_traceback = None  # type: ignore[assignment]
    _HAS_RICH = False


if _HAS_PYGMENTS:

    class TracebackDarkStyle(PygmentsStyle):
        """Pygments style tuned to match the dark-mode dashboard and terminal palette."""

        background_color = "#0b0f17"
        default_style = "#a9b8d1"
        styles = {
            PygmentsText: "#a9b8d1",
            Comment: "italic #8fa1be",
            Generic.Traceback: "bold #f58a42",
            Generic.Error: "bold #f25f6e",
            Error: "bold #f25f6e",
            Keyword: "#c49bff",
            Keyword.Namespace: "#c49bff",
            Name: "#e6edf7",
            Name.Builtin: "#48c9e8",
            Name.Builtin.Pseudo: "italic #9b7bff",
            Name.Class: "bold #f4bf4f",
            Name.Decorator: "#9b7bff",
            Name.Exception: "bold #f25f6e",
            Name.Function: "#6c8cff",
            Name.Function.Magic: "#6c8cff",
            Name.Namespace: "#48c9e8",
            Number: "#f4bf4f",
            Operator: "#ff8c97",
            Operator.Word: "#c49bff",
            Punctuation: "#a9b8d1",
            Punctuation.Marker: "bold #f25f6e",
            String: "#38d39f",
        }

else:
    TracebackDarkStyle = None  # type: ignore[assignment,misc]


_FALLBACK_PYTB_CSS = """\
.pytb { background: #0b0f17; color: #a9b8d1; }
.pytb .gt { color: #f58a42; font-weight: bold; }
.pytb .gr, .pytb .ne, .pytb .err, .pytb .pm { color: #f25f6e; font-weight: bold; }
.pytb .nb, .pytb .nn { color: #48c9e8; }
.pytb .m, .pytb .mi, .pytb .mf, .pytb .nc { color: #f4bf4f; }
.pytb .k, .pytb .kn, .pytb .kc, .pytb .kd, .pytb .ow { color: #c49bff; }
.pytb .bp, .pytb .nd { color: #9b7bff; }
.pytb .nf, .pytb .fm { color: #6c8cff; }
.pytb .n { color: #e6edf7; }
.pytb .s, .pytb .s1, .pytb .s2 { color: #38d39f; }
.pytb .o { color: #ff8c97; }
.pytb .p { color: #a9b8d1; }
.pytb .c, .pytb .c1 { color: #8fa1be; font-style: italic; }
"""

_PY_TB_START_RE = re.compile(
    r"(?:^|\n|:\s+)(?=(?:[ \t]*\+ )?(?:Exception Group )?Traceback \(most recent call last\):)"
)
_TWISTED_TB_START_RE = re.compile(r"(?:^|\n|:\s+)(?=\[Failure instance: Traceback:)")

_PY_FILE_LINE_RE = re.compile(
    r'^(\s*File )("[^"]*")((?:, line )(\d+))?(?:(, in )(.+))?$'
)
_PY_EXC_LINE_RE = re.compile(
    r"^((?:[A-Za-z_]\w*\.)*[A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning|Interrupt|Exit|Iteration|SystemExit|KeyboardInterrupt|GeneratorExit))(?::\s*(.*))?$"
)
_PY_CARET_LINE_RE = re.compile(r"^(\s*)([~^]+)\s*$")
_PY_CHAIN_LINE_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):|"
    r"During handling of the above exception, another exception occurred:|"
    r"The above exception was the direct cause of the following exception:)$"
)
_EG_PREFIX_RE = re.compile(r"^([ \t]*(?:\|\s*|\+-+\+\s*|\+\s*))(.*)$")
_TWISTED_HEADER_RE = re.compile(
    r"^(\[Failure instance: Traceback:\s*)(<class '([^']+)'>)(?::\s*(.*))?$"
)
_TWISTED_FRAME_RE = re.compile(r"^(/[^:\s]+):(\d+):([^\s]+)(.*)$")

_INLINE_ERROR_TOKEN_RE = re.compile(
    r"(?P<exc>\b(?:[A-Za-z_]\w*\.)*(?:[A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning|Interrupt|Exit))\b)"
    r"|(?P<code>\[Errno\s+-?\d+\]|\bexited\s+-?\d+\b|\bHTTP\s+[45]\d\d\b)"
    r"|(?P<path>(?<![A-Za-z0-9_:])/(?:[A-Za-z0-9_.+-]+/)+[A-Za-z0-9_.+-]*)"
)


def normalize_error_text(text: str) -> str:
    """Normalize line endings and place inline tracebacks on their own line."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    kind, header, body = _split_traceback(normalized)
    if kind is not None and header:
        hdr = header.rstrip()
        if not hdr.endswith(":"):
            hdr += ":"
        return f"{hdr}\n{body}"
    return normalized


def has_traceback(text: str) -> bool:
    """Return True if text contains a Python or Twisted traceback."""
    kind, _, _ = _split_traceback(str(text or "").replace("\r\n", "\n").replace("\r", "\n"))
    return kind is not None


def _split_traceback(text: str) -> tuple[str | None, str, str]:
    """Split text into (kind, header, traceback_body) if a traceback is present.

    kind is ``'python'``, ``'twisted'``, or ``None``.
    """
    candidates: list[tuple[int, str]] = []

    m_py = _PY_TB_START_RE.search(text)
    if m_py:
        candidates.append((m_py.end(), "python"))

    m_tw = _TWISTED_TB_START_RE.search(text)
    if m_tw:
        candidates.append((m_tw.end(), "twisted"))

    if not candidates:
        return None, text, ""

    idx, kind = min(candidates, key=lambda item: item[0])
    header = text[:idx].rstrip()
    body = text[idx:].rstrip("\n")
    return kind, header, body


def extract_exception_summary(text: str) -> str | None:
    """Extract the final exception line (e.g. 'AttributeError: ...') from a traceback."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    kind, _, body = _split_traceback(normalized)
    if kind is None:
        return None

    if kind == "twisted":
        first = body.splitlines()[0].strip() if body else ""
        m = _TWISTED_HEADER_RE.match(first)
        if m:
            cls_name = m.group(3)
            detail = (m.group(4) or "").strip()
            return f"{cls_name}: {detail}" if detail else cls_name
        return first or None

    # Python traceback (including chained tracebacks & ExceptionGroup)
    lines = body.splitlines()
    for raw in reversed(lines):
        line = raw.strip()
        if not line:
            continue
        # Strip ExceptionGroup tree drawing prefix if present
        if line.startswith(("+-", "+-", "+--")):
            continue
        if line.startswith("|"):
            line = line.lstrip("| ").strip()
            if not line:
                continue
        m = _PY_EXC_LINE_RE.match(line)
        if m:
            return line
    # Fallback to last non-empty non-indented line if it looks like a message
    for raw in reversed(lines):
        if raw.strip() and not raw.startswith(" "):
            return raw.strip()
    return None


def summarize_error(text: str, max_len: int = 200) -> str:
    """Build a concise single-line summary suitable for status banners and periodic logs."""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""

    kind, header, body = _split_traceback(normalized)
    if kind is not None:
        exc_line = extract_exception_summary(normalized)
        hdr_clean = header.splitlines()[0].strip().rstrip(":") if header else ""
        if hdr_clean and exc_line:
            summary = f"{hdr_clean}: {exc_line}"
        elif exc_line:
            summary = exc_line
        elif hdr_clean:
            summary = hdr_clean
        else:
            summary = body.splitlines()[0].strip() if body else normalized
    else:
        non_empty = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
        summary = non_empty[0] if non_empty else normalized
        if len(non_empty) > 1:
            summary = f"{summary} (+{len(non_empty) - 1} more lines)"

    if max_len > 3 and len(summary) > max_len:
        return summary[: max_len - 1].rstrip() + "…"
    return summary


def get_traceback_css() -> str:
    """Return dark-theme CSS rules for ``.pytb`` Pygments traceback markup."""
    if _HAS_PYGMENTS and HtmlFormatter is not None and TracebackDarkStyle is not None:
        formatter = HtmlFormatter(style=TracebackDarkStyle, nowrap=True)
        raw_defs = formatter.get_style_defs(".pytb")
        scoped = [ln for ln in raw_defs.splitlines() if ln.lstrip().startswith(".pytb")]
        if scoped:
            return "\n".join(scoped)
    return _FALLBACK_PYTB_CSS


def _highlight_inline_error(text: str) -> str:
    """Single-pass HTML-safe highlighter for non-traceback error lines."""
    out: list[str] = []
    pos = 0
    for m in _INLINE_ERROR_TOKEN_RE.finditer(text):
        if m.start() > pos:
            out.append(html.escape(text[pos : m.start()], quote=True))
        tok = html.escape(m.group(0), quote=True)
        if m.group("exc"):
            out.append(f'<span class="err-exc">{tok}</span>')
        elif m.group("code"):
            out.append(f'<span class="err-code">{tok}</span>')
        elif m.group("path"):
            out.append(f'<span class="err-path">{tok}</span>')
        else:
            out.append(tok)
        pos = m.end()
    if pos < len(text):
        out.append(html.escape(text[pos:], quote=True))
    return "".join(out)


def _highlight_header_html(header: str) -> str:
    """Highlight an error header line (e.g. 'deluge-console exited -2 for [...]')."""
    return _highlight_inline_error(header)


def _highlight_python_traceback_fallback(tb_text: str) -> str:
    """Zero-dependency HTML highlighter for Python tracebacks when Pygments is unavailable."""
    out_lines: list[str] = []
    for line in tb_text.splitlines():
        stripped = line.strip()
        if _PY_CHAIN_LINE_RE.match(stripped):
            out_lines.append(f'<span class="gt">{html.escape(line, quote=True)}</span>')
            continue
        m_file = _PY_FILE_LINE_RE.match(line)
        if m_file:
            parts = [
                html.escape(m_file.group(1), quote=True),
                f'<span class="nb">{html.escape(m_file.group(2), quote=True)}</span>',
            ]
            if m_file.group(3):
                parts.append(f', line <span class="m">{html.escape(m_file.group(4), quote=True)}</span>')
            if m_file.group(5):
                parts.append(
                    f'{html.escape(m_file.group(5), quote=True)}'
                    f'<span class="n">{html.escape(m_file.group(6), quote=True)}</span>'
                )
            out_lines.append("".join(parts))
            continue
        m_caret = _PY_CARET_LINE_RE.match(line)
        if m_caret:
            out_lines.append(
                f'{html.escape(m_caret.group(1), quote=True)}'
                f'<span class="pm">{html.escape(m_caret.group(2), quote=True)}</span>'
            )
            continue
        m_exc = _PY_EXC_LINE_RE.match(line)
        if m_exc:
            cls_html = f'<span class="gr">{html.escape(m_exc.group(1), quote=True)}</span>'
            if m_exc.group(2) is not None:
                out_lines.append(f'{cls_html}: <span class="n">{html.escape(m_exc.group(2), quote=True)}</span>')
            else:
                out_lines.append(cls_html)
            continue
        out_lines.append(f'<span class="n">{html.escape(line, quote=True)}</span>')
    return "\n".join(out_lines)


def _highlight_exception_group_html(tb_text: str) -> str:
    """Highlight Python 3.11+ ExceptionGroup tracebacks while preserving tree prefixes."""
    out_lines: list[str] = []
    for line in tb_text.splitlines():
        if re.match(r"^[ \t]*\+-+[-0-9 ]*-*$", line):
            out_lines.append(f'<span class="p">{html.escape(line, quote=True)}</span>')
            continue
        m = _EG_PREFIX_RE.match(line)
        if m:
            prefix, rest = m.group(1), m.group(2)
            prefix_html = f'<span class="p">{html.escape(prefix, quote=True)}</span>'
            if "Exception Group Traceback (most recent call last):" in rest:
                out_lines.append(prefix_html + f'<span class="gt">{html.escape(rest, quote=True)}</span>')
            else:
                out_lines.append(prefix_html + _highlight_python_traceback_fallback(rest))
            continue
        out_lines.append(_highlight_python_traceback_fallback(line))
    return "\n".join(out_lines)


def _highlight_python_traceback_html(tb_text: str) -> str:
    """Highlight a Python traceback string into HTML spans using Pygments (with fallback)."""
    if "Exception Group Traceback (most recent call last):" in tb_text:
        return _highlight_exception_group_html(tb_text)

    if _HAS_PYGMENTS and pygments is not None and PythonTracebackLexer is not None and HtmlFormatter is not None:
        lexer = PythonTracebackLexer()
        formatter = HtmlFormatter(style=TracebackDarkStyle, nowrap=True)
        return pygments.highlight(tb_text, lexer, formatter).rstrip("\n")
    return _highlight_python_traceback_fallback(tb_text)


def _highlight_twisted_traceback_html(tb_text: str) -> str:
    """Highlight a Twisted ``[Failure instance: Traceback: ...]`` block into HTML spans."""
    out_lines: list[str] = []
    for line in tb_text.splitlines():
        m_hdr = _TWISTED_HEADER_RE.match(line)
        if m_hdr:
            lead = html.escape(m_hdr.group(1), quote=True)
            cls_tag = html.escape(m_hdr.group(2), quote=True)
            detail = m_hdr.group(4)
            piece = f'<span class="gt">{lead}</span><span class="gr">{cls_tag}</span>'
            if detail is not None:
                piece += f': <span class="n">{html.escape(detail, quote=True)}</span>'
            out_lines.append(piece)
            continue
        m_frame = _TWISTED_FRAME_RE.match(line)
        if m_frame:
            path_h = html.escape(m_frame.group(1), quote=True)
            line_h = html.escape(m_frame.group(2), quote=True)
            func_h = html.escape(m_frame.group(3), quote=True)
            tail_h = html.escape(m_frame.group(4), quote=True)
            out_lines.append(
                f'<span class="nb">{path_h}</span>:<span class="m">{line_h}</span>'
                f':<span class="nf">{func_h}</span>{tail_h}'
            )
            continue
        out_lines.append(html.escape(line, quote=True))
    return "\n".join(out_lines)


def format_error_html(
    text: str,
    *,
    level: str = "error",
    collapsible: bool = True,
) -> str:
    """Format an error/log message into HTML with proper newlines and color highlighting.

    - Python & Twisted tracebacks are syntax-highlighted (via Pygments) in a
      newline-preserving ``<pre class="tb-code pytb">`` block.
    - Multiline error messages preserve newlines and indentation cleanly.
    - Single-line errors receive subtle token highlighting (prefix, exception
      class, exit/errno codes, file paths).
    - Normal single-line non-error messages remain clean escaped text.
    """
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    kind, header, body = _split_traceback(normalized)

    if kind is not None:
        tb_html = (
            _highlight_python_traceback_html(body)
            if kind == "python"
            else _highlight_twisted_traceback_html(body)
        )
        exc_summary = extract_exception_summary(normalized)
        hdr_clean = header.strip().rstrip(":") if header.strip() else ""

        badge_html = ""
        if exc_summary:
            badge_text = exc_summary if len(exc_summary) <= 120 else exc_summary[:119].rstrip() + "…"
            badge_html = f' <span class="err-exc-badge">{html.escape(badge_text, quote=True)}</span>'

        hdr_html = (
            f'<span class="err-hdr">{_highlight_header_html(hdr_clean)}</span>'
            if hdr_clean
            else '<span class="err-hdr">Python Traceback</span>'
        )

        if collapsible:
            return (
                '<details open class="err-details">'
                f'<summary class="err-summary"><span class="err-caret"></span>{hdr_html}{badge_html}</summary>'
                f'<pre class="tb-code pytb">{tb_html}</pre>'
                "</details>"
            )
        return (
            '<div class="err-block">'
            f'<div class="err-block-head">{hdr_html}{badge_html}</div>'
            f'<pre class="tb-code pytb">{tb_html}</pre>'
            "</div>"
        )

    is_error = level == "error"

    if "\n" in normalized:
        lines = normalized.split("\n")
        if is_error:
            first = lines[0].strip()
            rest = "\n".join(lines[1:]).rstrip("\n")
            if first.endswith(":") and rest:
                return (
                    '<div class="err-block">'
                    f'<div class="err-hdr">{_highlight_inline_error(first)}</div>'
                    f'<pre class="err-pre">{_highlight_inline_error(rest)}</pre>'
                    "</div>"
                )
            return f'<pre class="err-pre">{_highlight_inline_error(normalized)}</pre>'
        return f'<div class="msg-pre">{html.escape(normalized, quote=True)}</div>'

    if is_error:
        # Highlight a leading context prefix before ': ' if present
        sep_idx = normalized.find(": ")
        if 0 < sep_idx <= 120:
            prefix = normalized[: sep_idx + 1]
            rest = normalized[sep_idx + 1 :]
            return (
                f'<span class="err-prefix">{_highlight_inline_error(prefix)}</span>'
                f"{_highlight_inline_error(rest)}"
            )
        return _highlight_inline_error(normalized)

    return html.escape(normalized, quote=True)


def should_use_color(stream: TextIO | None = None) -> bool:
    """Return True when ANSI terminal color output is appropriate."""
    if os.environ.get("NO_COLOR"):
        return False
    force = os.environ.get("FORCE_COLOR", "").strip().lower()
    if force and force not in ("0", "false", "no"):
        return True
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    target = stream if stream is not None else sys.stderr
    try:
        return bool(target.isatty())
    except Exception:
        return False


class _NormalizedPlainFormatter(logging.Formatter):
    """Plain-text log formatter that normalizes error newlines without ANSI codes."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        if record.levelno >= logging.WARNING or has_traceback(formatted):
            return normalize_error_text(formatted)
        return formatted


if _HAS_RICH and RichHandler is not None:

    class TorrentMgrRichHandler(RichHandler):
        """RichHandler that also syntax-highlights subprocess tracebacks embedded in log messages."""

        def render_message(self, record: logging.LogRecord, message: str) -> ConsoleRenderable:
            normalized = message.replace("\r\n", "\n").replace("\r", "\n")
            kind, header, body = _split_traceback(normalized)
            if kind == "python" and body and Syntax is not None and Group is not None and RichText is not None:
                parts: list[ConsoleRenderable] = []
                if header:
                    hdr_style = (
                        "bold red"
                        if record.levelno >= logging.ERROR
                        else "bold yellow"
                        if record.levelno >= logging.WARNING
                        else "bold"
                    )
                    hdr_text = header if header.endswith(":") else f"{header}:"
                    parts.append(RichText(hdr_text, style=hdr_style))
                theme = TracebackDarkStyle if TracebackDarkStyle is not None else "monokai"
                parts.append(
                    Syntax(
                        body,
                        "pytb",
                        theme=theme,
                        background_color="default",
                        word_wrap=True,
                    )
                )
                return Group(*parts)

            if record.levelno >= logging.ERROR and RichText is not None:
                return RichText(normalized, style="red")
            if record.levelno >= logging.WARNING and RichText is not None:
                return RichText(normalized, style="yellow")
            return super().render_message(record, normalized)

else:
    TorrentMgrRichHandler = None  # type: ignore[assignment,misc]


def configure_logging(
    level_name: str,
    *,
    stream: TextIO | None = None,
    force_color: bool | None = None,
    install_excepthook: bool = True,
) -> None:
    """Configure root logging with Rich pretty tracebacks on TTYs, plain logs otherwise."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    target_stream = stream if stream is not None else sys.stderr
    use_color = should_use_color(target_stream) if force_color is None else bool(force_color)

    if use_color and _HAS_RICH and Console is not None and TorrentMgrRichHandler is not None:
        console = Console(file=target_stream, force_terminal=True)
        if console.color_system is None:
            console = Console(file=target_stream, force_terminal=True, color_system="truecolor")
        handler: logging.Handler = TorrentMgrRichHandler(
            console=console,
            rich_tracebacks=True,
            tracebacks_show_locals=False,
            tracebacks_word_wrap=True,
            show_time=True,
            show_level=True,
            show_path=False,
            markup=False,
            log_time_format="%Y-%m-%d %H:%M:%S",
        )
        handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        logging.basicConfig(level=level, handlers=[handler], force=True)
        if install_excepthook and rich_install_traceback is not None:
            rich_install_traceback(console=console, show_locals=False, word_wrap=True)
        return

    plain_handler = logging.StreamHandler(target_stream)
    plain_handler.setFormatter(
        _NormalizedPlainFormatter(
            fmt="%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logging.basicConfig(level=level, handlers=[plain_handler], force=True)
