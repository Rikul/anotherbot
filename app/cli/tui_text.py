"""Text helpers for the terminal UI: sanitising, summaries, completion and the
transcript (rich renderables rendered to prompt_toolkit lines)."""

from __future__ import annotations

import base64
import json
import re
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from prompt_toolkit.completion import Completer, Completion, PathCompleter
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.utils import get_cwidth
from rich.console import Console
from rich.padding import Padding
from rich.style import Style as RichStyle
from rich.text import Text

if TYPE_CHECKING:
    from prompt_toolkit.application import Application
    from prompt_toolkit.layout.controls import NotImplementedOrNone

    from .tui import Tui

# Commands whose (first) argument is a conversation id.
CONV_ID_COMMANDS = frozenset({"load", "fork", "rename", "export", "delete"})

_RESULT_PREVIEW_CHARS = 160

# C0 controls except tab/newline, DEL, and C1 controls. ESC in particular
# must never reach the terminal from model or tool text: an OSC 52 sequence
# could set the clipboard, others could rewrite the screen or title.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# "@path" attachment tokens: start of text or after whitespace.
_ATTACH_RE = re.compile(r"(?:(?<=\s)|^)@(\S+)")

# --- helpers -----------------------------------------------------------------


def clean(text: str) -> str:
    """``text`` without terminal control characters (tabs and newlines kept)."""
    return _CONTROL_RE.sub("", text)


def one_line(value, limit: int) -> str:
    """``value`` as a single whitespace-collapsed line of at most ``limit`` chars."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(clean(text).split())
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def summarize_args(args: dict, limit: int) -> str:
    """A compact one-line view of tool arguments (just the value if there is one)."""
    if not args:
        return ""
    if len(args) == 1:
        return one_line(next(iter(args.values())), limit)
    parts = [f"{k}={one_line(v, limit)}" for k, v in args.items()]
    return one_line(", ".join(parts), limit)


def summarize_result(result: str, limit: int = _RESULT_PREVIEW_CHARS) -> str:
    """First non-empty line of a tool result, plus how many lines follow."""
    lines = [ln for ln in (result or "").splitlines() if ln.strip()]
    if not lines:
        return "(no output)"
    head = one_line(lines[0], limit)
    return head + (f"  (+{len(lines) - 1} lines)" if len(lines) > 1 else "")


def format_tokens(n: int) -> str:
    """1234 -> '1.2k', 1_500_000 -> '1.5M'."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def extract_attachments(text: str, cwd: Path | None = None) -> list[str]:
    """Paths of existing files referenced as ``@path`` in ``text`` (deduplicated)."""
    base = cwd or Path.cwd()
    found: list[str] = []
    for match in _ATTACH_RE.finditer(text):
        raw = match.group(1).rstrip(".,;:!?)")
        try:
            path = Path(raw).expanduser()  # "@~nosuchuser" raises RuntimeError
            if not path.is_absolute():
                path = base / path
            is_file = path.is_file()
        except (RuntimeError, OSError, ValueError):
            continue  # not an attachment: leave it as plain text
        if is_file and str(path) not in found:
            found.append(str(path))
    return found


def osc52_copy(text: str) -> str:
    """The OSC 52 escape sequence that puts ``text`` on the terminal's clipboard."""
    payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"\033]52;c;{payload}\a"


def _h(text: str) -> str:
    """Escape text for prompt_toolkit HTML."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class TuiCompleter(Completer):
    """Completes ``/commands``, conversation ids after them, and ``@paths``.

    Args:
        commands: returns ``(name, description)`` pairs.
        conversations: returns conversation rows (``id``, ``name``,
            ``channel``, ``message_count``), most recent first.
    """

    def __init__(
        self,
        commands: Callable[[], Iterable[tuple[str, str]]],
        conversations: Callable[[], list[dict]],
    ) -> None:
        self._commands = commands
        self._conversations = conversations
        self._paths = PathCompleter(expanduser=True)

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if text.startswith("/") and "\n" not in text:
            yield from self._slash_completions(text)
            return
        word = document.get_word_before_cursor(WORD=True)
        if word.startswith("@"):
            sub = Document(word[1:], len(word) - 1)
            yield from self._paths.get_completions(sub, complete_event)

    def _slash_completions(self, text: str):
        name, sep, rest = text[1:].partition(" ")
        if not sep:
            for cmd, desc in self._commands():
                if cmd.startswith(name.lower()):
                    yield Completion(
                        "/" + cmd,
                        start_position=-len(text),
                        display="/" + cmd,
                        display_meta=desc,
                    )
            return
        if name.lower() not in CONV_ID_COMMANDS or " " in rest:
            return
        try:
            convs = self._conversations()
        except Exception:  # pylint: disable=broad-exception-caught  # completion is best-effort
            return
        for c in convs:
            cid = str(c["id"])
            if cid.startswith(rest):
                yield Completion(
                    cid,
                    start_position=-len(rest),
                    display=f"#{cid} {clean(c['name'])}",
                    display_meta=f"{c.get('channel', '')} · {c.get('message_count', 0)} msgs",
                )


# --- output pane -------------------------------------------------------------


class Transcript:
    """The conversation pane's content: rich renderables, rendered to lines.

    Each block is rendered with ``console`` at the pane's width into ANSI
    text, parsed into prompt_toolkit fragments and split into lines. A width
    change re-renders every block, so output re-wraps on resize. Only the
    last ``max_blocks`` blocks are kept, so a long session neither grows
    without bound nor makes a resize re-render all of it (/history still
    shows older messages).
    """

    def __init__(self, console: Console, max_blocks: int = 2000) -> None:
        self.console = console
        self.max_blocks = max_blocks
        self.blocks: list = []
        self.raw: list[str] = []  # each block's ANSI text, as rendered
        self._lines: list[list] = []
        self._line_counts: list[int] = []  # lines per block, to drop old ones
        self.epoch = 0  # changes when line numbers stop meaning the same text

    def add(self, renderable) -> None:
        """Append ``renderable`` (rendered at the current width)."""
        self.blocks.append(renderable)
        self._render_block(renderable)
        excess = len(self.blocks) - self.max_blocks
        if excess > 0:
            # Drop in chunks, so this isn't paid on every add.
            drop = max(excess, self.max_blocks // 10)
            del self._lines[: sum(self._line_counts[:drop])]
            del self.blocks[:drop], self.raw[:drop], self._line_counts[:drop]
            self.epoch += 1

    def clear(self) -> None:
        """Remove everything."""
        self.blocks.clear()
        self.raw.clear()
        self._lines.clear()
        self._line_counts.clear()
        self.epoch += 1

    def lines(self, width: int) -> list[list]:
        """The content as lines of fragments, wrapped at ``width``."""
        if width > 0 and width != self.console.width:
            self.console.width = width
            self.epoch += 1
            self.raw.clear()
            self._lines.clear()
            self._line_counts.clear()
            for block in self.blocks:
                self._render_block(block)
        return self._lines

    def text(self) -> str:
        """The plain text of everything shown (for tests)."""
        return "\n".join("".join(f[1] for f in line) for line in self._lines)

    def _render_block(self, renderable) -> None:
        with self.console.capture() as capture:
            self.console.print(renderable)
        rendered = capture.get()
        self.raw.append(rendered)
        # The trailing newline leaves an empty last "line": drop it.
        lines = list(split_lines(to_formatted_text(ANSI(rendered))))[:-1]
        self._lines.extend(lines)
        self._line_counts.append(len(lines))


# User messages are shown on a tinted full-width band (explicit foreground too,
# so it stays readable on light terminals).
USER_STYLE = RichStyle.parse("bold #e4e4e4 on #303030")
COMMAND_STYLE = RichStyle.parse("#9e9e9e on #303030")
# While the terminal is being resized, re-wrapping a long transcript on every
# size event would stutter; wait until the width has been stable this long.
_RESIZE_SETTLE_SECS = 0.15
# Status bar key hints, shown while they fit.
_HINTS = (
    ("/", "cmds"),
    ("@", "attach"),
    ("⇧Tab", "approve"),
    ("Ctrl+⏎", "newline"),
    ("PgUp", "scroll"),
    ("drag", "copy"),
)
# Lines one wheel event (or touchpad swipe step) scrolls the conversation.
_WHEEL_LINES = 3


def user_block(text: str, style: RichStyle = USER_STYLE) -> Padding:
    """A user message (or command) on a tinted, full-width band.

    A fresh copy of the style each time: rich caches a style object's ANSI
    codes for the first colour depth it is rendered at, so a shared one could
    keep codes from another console.
    """
    style = style.copy()
    return Padding(Text("❯ " + clean(text)), (0, 1), style=style, expand=True)


def _visible_chars(line: list) -> list[tuple[str, str]]:
    """``line``'s (style, character) pairs, leaving out zero-width escapes."""
    return [
        (frag[0], char)
        for frag in line
        if "[ZeroWidthEscape]" not in frag[0]
        for char in frag[1]
    ]


def _char_at_column(line: list, column: int) -> int:
    """Index of the character shown at screen ``column`` (wide ones take two)."""
    used = 0
    chars = _visible_chars(line)
    for i, (_style, char) in enumerate(chars):
        used += get_cwidth(char)
        if column < used:
            return i
    return max(0, len(chars) - 1)


class _OutputControl(UIControl):  # pylint: disable=too-many-instance-attributes  # view + drag state
    """Shows the transcript, bottom-anchored, scrolled by ``Tui.scroll_up``.

    Dragging selects text: the selection is highlighted, and releasing the
    button copies it and clears it. Its ends are (line, character) in the
    transcript, so it stays on the same text when the view scrolls.
    """

    def __init__(self, tui: Tui) -> None:
        self.tui = tui
        self.bottom = 0  # index of the last visible line
        self.height = 0
        self._rendered_once = False
        self._pending_width = 0  # width being resized to, if any…
        self._pending_since = 0.0  # …and since when
        self._pad = 0  # blank rows above the transcript
        self._anchor: tuple[int, int] | None = None  # where the drag started
        self._cursor: tuple[int, int] = (0, 0)  # where it is now
        self._epoch = 0  # Transcript.epoch when the drag started

    def create_content(self, width: int, height: int) -> UIContent:
        lines = self._lines_for(width)
        if self._anchor is not None and self._epoch != self.tui.transcript.epoch:
            self._anchor = None  # the text under it moved
        count = len(lines)
        # Content shorter than the pane sits at the bottom, just above the
        # input (blank lines on top), like a chat.
        pad = max(0, height - count)
        max_up = max(0, count - height)
        self.tui.scroll_up = min(self.tui.scroll_up, max_up)
        self.bottom = pad + count - 1 - self.tui.scroll_up
        self.height = height
        self._pad = pad
        return UIContent(
            get_line=lambda i: self._shown_line(lines, i - pad) if i >= pad else [],
            line_count=pad + count,
            cursor_position=Point(0, max(0, self.bottom)),
            show_cursor=False,
        )

    def _selection(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        """The selection's first and last character, in reading order."""
        if self._anchor is None or self._anchor == self._cursor:
            return None
        first, last = sorted((self._anchor, self._cursor))
        return first, last

    def _selected_span(self, index: int) -> tuple[int, int] | None:
        """The character range selected on line ``index``, if any."""
        selection = self._selection()
        if selection is None:
            return None
        first, last = selection
        if not first[0] <= index <= last[0]:
            return None
        start = first[1] if index == first[0] else 0
        end = last[1] + 1 if index == last[0] else sys.maxsize
        return start, end

    def _shown_line(self, lines: list[list], index: int) -> list:
        span = self._selected_span(index)
        if span is None:
            return lines[index]
        shown = []
        pos = 0
        for frag in lines[index]:
            if "[ZeroWidthEscape]" in frag[0]:
                shown.append(frag)
                continue
            for char in frag[1]:
                selected = span[0] <= pos < span[1]
                shown.append((f"{frag[0]} reverse" if selected else frag[0], char))
                pos += 1
        return shown

    def _selected_text(self) -> str:
        selection = self._selection()
        if selection is None:
            return ""
        lines = self.tui.transcript.lines(0)
        picked = []
        for index in range(selection[0][0], selection[1][0] + 1):
            start, end = self._selected_span(index)
            chars = _visible_chars(lines[index])[start:end]
            picked.append("".join(char for _style, char in chars).rstrip())
        return "\n".join(picked)

    def _lines_for(self, width: int) -> list[list]:
        """The transcript's lines; a new width re-wraps them only once it has
        been stable for _RESIZE_SETTLE_SECS (the last ones are shown meanwhile)."""
        transcript = self.tui.transcript
        if not self._rendered_once or width == transcript.console.width:
            self._rendered_once = True
            self._pending_width = 0
            return transcript.lines(width)
        now = time.monotonic()
        if width != self._pending_width:
            self._pending_width, self._pending_since = width, now
            self.tui.invalidate_later(_RESIZE_SETTLE_SECS + 0.02)
        if now - self._pending_since >= _RESIZE_SETTLE_SECS:
            self._pending_width = 0
            return transcript.lines(width)
        return transcript.lines(transcript.console.width)  # no re-render yet

    def vertical_scroll(self, _window) -> int:
        """Top line, so that ``bottom`` is the window's last row."""
        return max(0, self.bottom - self.height + 1)

    def is_focusable(self) -> bool:
        return False

    def mouse_handler(self, mouse_event: MouseEvent) -> NotImplementedOrNone:
        """The wheel or a touchpad swipe scrolls; a left press starts a selection."""
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.tui.scroll(_WHEEL_LINES)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.tui.scroll(-_WHEEL_LINES)
            return None
        index = mouse_event.position.y - self._pad
        if (
            mouse_event.event_type == MouseEventType.MOUSE_DOWN
            and mouse_event.button == MouseButton.LEFT
            and index >= 0
        ):
            self._anchor = self._cursor = (index, mouse_event.position.x)
            self._epoch = self.tui.transcript.epoch
            # Now, not after the next render: the release may already be queued.
            self.route_drag(self.tui.app)
            return None
        return NotImplemented

    def route_drag(self, app: Application) -> None:
        """While selecting, send every mouse event here, wherever the pointer is.

        Mouse events go to whatever is drawn under the pointer, so a drag ending
        over the input box would otherwise never be seen to end. Called after
        each render, which rebuilds the handlers.
        """
        if self._anchor is None:
            return
        size = app.output.get_size()
        app.renderer.mouse_handlers.set_mouse_handler_for_range(
            0, size.columns, 0, size.rows, self._drag_event
        )

    def _drag_event(self, mouse_event: MouseEvent) -> None:
        """A mouse event during a drag; its position is on the screen."""
        kind = mouse_event.event_type
        button = mouse_event.button
        if kind == MouseEventType.SCROLL_UP:
            self.tui.scroll(_WHEEL_LINES)
        elif kind == MouseEventType.SCROLL_DOWN:
            self.tui.scroll(-_WHEEL_LINES)
        elif button not in (MouseButton.LEFT, MouseButton.NONE):
            pass  # another button: the left one is still held
        elif kind == MouseEventType.MOUSE_MOVE and button == MouseButton.LEFT:
            self._drag_to(mouse_event.position)
        else:  # the release, or a sign that it was missed (outside the terminal)
            if kind == MouseEventType.MOUSE_UP:
                self._drag_to(mouse_event.position, scroll=False)
            self._finish_drag()

    def _drag_to(self, position: Point, scroll: bool = True) -> None:
        # The output window is the top of the layout: screen row = window row.
        row = min(max(0, position.y), self.height - 1)
        if scroll and position.y <= 0:
            self.tui.scroll(1)
        elif scroll and position.y >= self.height - 1:
            self.tui.scroll(-1)
        lines = self.tui.transcript.lines(0)
        if not lines:
            return
        index = self.vertical_scroll(None) + row - self._pad
        index = min(max(0, index), len(lines) - 1)
        self._cursor = (index, _char_at_column(lines[index], position.x))

    def _finish_drag(self) -> None:
        current = self._epoch == self.tui.transcript.epoch
        text = self._selected_text() if current else ""
        self._anchor = None
        if text.strip():
            self.tui.copy_to_clipboard(text)
            self.tui.toast(f"Copied {len(text)} characters")
