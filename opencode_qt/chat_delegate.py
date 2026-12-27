# markdown ships no type stubs (runtime dependency, types irrelevant here):
# pyright: reportMissingModuleSource=false

"""RecursiveCardDelegate - paints a card's ``BlockNode`` tree (Этап 3).

Layout model: each block renders as an optional header row (collapse marker,
title, status chip, copy icon) plus a body drawn from a per-block
``QTextDocument`` (markdown + Pygments for TEXT, colored ``+/-`` lines with
word-level emphasis for DIFF; TOOL bodies paint by the mapper's ``language``
presentation tag - shell commands get bash highlighting, question bodies get
picked options in green; monospace
preformatted otherwise). Collapsed blocks show the header only; SUBAGENT
children are indented recursively.

All geometry and documents are computed once per
``(card_id, revision, width)`` and kept in an LRU (200 entries) - sizeHint,
paint and hit-testing all reuse the same cached entry, so a 500-card list
scrolls smoothly and header rects are already known when a click arrives.

The delegate owns no state: header clicks go through the controller's
``toggle_collapse``; hover is only visual (redrawn from the same cache).
"""

from __future__ import annotations

import difflib
import html as html_mod
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote

import markdown
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from PySide6.QtCore import (
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPalette,
    QPen,
    QTextCursor,
    QTextDocument,
    QTextLine,
)
from PySide6.QtWidgets import (
    QApplication,
    QListView,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

from .cards import BlockKind, BlockNode, MessageCard, parse_file_href
from .chat_model import CardRole, RevisionRole, iter_blocks

#: Floor for the delegate's layout cache. The real budget is dynamic
#: (set_layout_budget): one QListView row must keep exactly one live layout
#: or QListView and the delegate disagree on row geometry. Measured on the
#: 656-card real session (C10 bench): a full working set costs ~0.2 MB and
#: the flat 200 limit thrashed (69% of an up-scroll rebuilt layouts that
#: existed moments ago) and nuked the whole set on every resize.
CACHE_LIMIT = 200
#: dynamic budget = max(CACHE_LIMIT, rows * this) capped below (layouts cost
#: ~0.3 KiB each: 40000 entries ≈ 15 MB worst case - still cheaper than the
#: 2.7 s of rebuilds a thrashing cache caused on resizes)
CACHE_BUDGET_FACTOR = 2
CACHE_BUDGET_CAP = 40000
#: module diagnostics logger (D24): DEBUG means press-trace + geometry audit
#: live; setup is the host's job (see opencode_qt.setup_logging / OPENCODE_QT_DEBUG)
logger = logging.getLogger(__name__)
#: hard ceiling for one card's layout height. QListView (TopToBottom flow)
#: accumulates per-row line heights in a qint16: a row taller than 32767 px
#: gets its view rect clamped while the delegate keeps painting the full
#: height - highlights, clicks and everything below then desynchronize.
#: Everything past the budget is replaced by one truncation notice.
MAX_LAY_HEIGHT = 30000
TRUNC_RESERVE = 160
CARD_PAD_X = 14
CARD_PAD_TOP = 10
CARD_PAD_BOTTOM = 10
INDENT = 18
BLOCK_GAP = 8
HEADER_PAD = 3
MARKER_W = 16
COPY_W = 18

#: block kinds that render their ``text`` as a body region
_BODY_KINDS = (
    BlockKind.TEXT,
    BlockKind.REASONING,
    BlockKind.TOOL,
    BlockKind.DIFF,
    BlockKind.NOTICE,
)
#: block kinds whose header carries the copy icon
_COPY_KINDS = (BlockKind.REASONING, BlockKind.TOOL, BlockKind.DIFF, BlockKind.NOTICE)

# ------------------------------------------------------------- path links (5.3)
_PATH_EXTS = (
    "py|js|jsx|ts|tsx|mts|cts|rs|go|java|kt|kts|c|cc|cpp|cxx|h|hpp|cs|rb|php|swift|"
    "sh|bash|zsh|fish|ps1|bat|sql|md|rst|txt|json|jsonc|json5|ya?ml|toml|ini|cfg|"
    "conf|env|qml|qrc|ui|pro|pri|cmake|gradle|xml|html|css|scss|svg|patch|diff|lock"
)
#: ``src/app.py:42`` style tokens; bare names need a real word boundary before them
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)*[\w-]+\.(?:" + _PATH_EXTS + r"))(?::(\d+))?(?![\w./-])"
)
#: split html into (text | tag) pieces; whole anchors are treated as tags so
#: their display text is never re-linked
_HTML_SPLIT_RE = re.compile(r"(<a\b[^>]*>.*?</a>|<[^>]*>)")


def linkify_paths(html: str, base_dir: str | None, color: str) -> tuple[str, list[tuple[str, str]]]:
    """Wrap ``path[:line]`` tokens in ``file://`` anchors (Qt rich-text safe).

    Returns the augmented html plus the ``(display_token, href)`` pairs in
    document order - the delegate maps those to rects for hit-testing without
    re-reading char formats.
    """
    if not base_dir:
        return html, []
    anchors: list[tuple[str, str]] = []

    def _sub(match: re.Match[str]) -> str:
        token, line = match.group(1), match.group(2)
        display = match.group(0)  # includes the ":line" suffix
        abspath = (
            token if token.startswith("/") else os.path.normpath(os.path.join(base_dir, token))
        )
        href = "file://" + quote(abspath)
        if line:
            href += f"?start={line}&end={line}"
        anchors.append((display, href))
        return f'<a href="{href}" style="text-decoration:none; color:{color}">{display}</a>'

    out: list[str] = []
    for piece in _HTML_SPLIT_RE.split(html):
        if piece.startswith("<"):
            out.append(piece)
        else:
            out.append(_PATH_TOKEN_RE.sub(_sub, piece))
    return "".join(out), anchors


def _cursor_x(line: QTextLine, local_char: int) -> float:
    point = line.cursorToX(local_char)  # stub type is object; runtime tuple/QPointF
    if isinstance(point, tuple) and point:
        first = point[0]
        if isinstance(first, (int, float)):
            return float(first)
    x_attr = getattr(point, "x", None)
    if callable(x_attr):
        value = x_attr()
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def _token_rects(doc: QTextDocument, pos: int, length: int) -> list[QRectF]:
    """Visual rects covering ``doc[pos : pos+length]`` in document coordinates.

    A token the layout wrapped across several lines occupies one rect *per
    visual line*: a single bounding box would either miss the wrapped tail
    (clicks on it hit nothing) or swallow the unrelated text sitting between
    the first and the last line (clicks open the wrong file). So emit one
    rect per line the token spans.

    NOTE: the layout from ``block.layout()`` numbers positions *relative to the
    block* (its lines report block-relative textStart); passing document-
    absolute positions yields invalid QTextLine objects - and calling methods
    on those segfaults. Convert everything to block-relative first.
    """
    block = doc.findBlock(pos)
    if not block.isValid():
        return []
    layout = block.layout()
    if layout is None or layout.lineCount() == 0:  # pyright: ignore[reportUnnecessaryComparison] - stubs lie
        return []
    block_rect = doc.documentLayout().blockBoundingRect(block)
    base = block.position()
    start_rel = pos - base
    end_rel = pos + length - base  # exclusive
    first = layout.lineForTextPosition(start_rel)
    if not first.isValid():
        return []
    out: list[QRectF] = []
    line_no = first.lineNumber()
    while line_no < layout.lineCount():
        line = layout.lineAt(line_no)
        if not line.isValid():
            break
        ls, le = line.textStart(), line.textStart() + line.textLength()
        seg_start = max(start_rel, ls)
        seg_end = min(end_rel, le)
        if seg_end > seg_start:
            # NOTE: cursorToX takes positions relative to the BLOCK LAYOUT
            # start (same scale as line.textStart()), *not* line-relative
            # offsets - it clamps itself to the line's range. Passing
            # off-the-line-start offsets makes every continuation line
            # collapse to x=0 (degenerate 1px rects, clicks miss).
            # NOTE: cursorToX already reports positions ON the line's drawn
            # offset (line.x() included), so adding line.x() here double-counted
            # the indent - list items got their highlight wash shifted right of
            # the ink by the hanging indent (user report 2026-12-27)
            x1 = _cursor_x(line, seg_start)
            x2 = _cursor_x(line, seg_end)
            if x2 < x1:  # trailing whitespace after the line's text range
                x2 = x1 + 1.0
            out.append(
                QRectF(
                    block_rect.x() + x1,
                    block_rect.y() + line.y(),
                    max(1.0, x2 - x1),
                    float(line.height()),
                )
            )
        if end_rel <= le:
            break
        line_no += 1
    return out


def _doc_pos(doc: QTextDocument, pt: QPointF) -> int:
    """Character position (document-absolute) of ``pt`` in doc coordinates.

    Walks the blocks whose bounding rect contains the point, then the line
    within the block layout by y, then binary-searches x against the line's
    cursor-to-x mapping (block-layout scale, same as ``_token_rects``)."""
    dl = doc.documentLayout()
    block = doc.firstBlock()
    while block.isValid():
        br = dl.blockBoundingRect(block)
        if br.contains(pt):
            layout = block.layout()
            if layout is None or layout.lineCount() == 0:  # pyright: ignore[reportUnnecessaryComparison] - stubs lie, same as _token_rects
                return block.position()
            local_x = pt.x() - br.x()
            local_y = pt.y() - br.y()
            line = layout.lineAt(layout.lineCount() - 1)
            for i in range(layout.lineCount()):
                ln = layout.lineAt(i)
                if ln.isValid() and local_y <= ln.y() + ln.height():
                    line = ln
                    break
            base = block.position()
            start_rel = line.textStart()
            end_rel = start_rel + line.textLength()
            lo_i, hi_i = start_rel, end_rel
            for _ in range(24):  # x is monotone in position within a line
                mid = (lo_i + hi_i) // 2
                if _cursor_x(line, mid) < local_x:
                    lo_i = mid + 1
                else:
                    hi_i = mid
            # nearest boundary, not the right one: a press inside character k's
            # cell anchors to k or k+1 by which half was hit (native feel). The
            # strict-inequality search alone always returned k+1 - the first
            # character of a line could never enter a selection (user report
            # 2026-12-27)
            right = max(start_rel, min(end_rel, lo_i))
            left = max(start_rel, right - 1)
            # distances from the point to each boundary (the point lies at or
            # right of `left` by construction of the search above)
            near = (
                left
                if local_x - _cursor_x(line, left) <= _cursor_x(line, right) - local_x
                else right
            )
            return base + near
        block = block.next()
    return max(0, doc.characterCount() - 1)


def _anchor_rects(doc: QTextDocument, pairs: list[tuple[str, str]]) -> list[tuple[QRectF, str]]:
    """Locate each linkified token inside the laid-out document (in order)."""
    _ = doc.documentLayout()  # force block layouts to exist
    out: list[tuple[QRectF, str]] = []
    search_from: dict[str, int] = {}
    for token, href in pairs:
        cursor = doc.find(token, search_from.get(token, 0))
        if cursor.isNull():
            continue
        # NOTE: after find() the cursor's position() is the END of the match;
        # the match start is anchor()/selectionStart(). Measuring from
        # position() would build rects for the text *after* the token.
        start = cursor.selectionStart()
        search_from[token] = cursor.position() + 1
        for rect in _token_rects(doc, start, len(token)):
            out.append((rect, href))
    return out


# codehilite/Pygments style per palette flavour: the light colors of the
# default style are invisible on dark cards, so dark themes get a dark style
_MD_STYLES = {False: "default", True: "native"}
_MD_INSTANCES: dict[bool, markdown.Markdown] = {}


def _markdown_for(dark: bool) -> markdown.Markdown:
    md = _MD_INSTANCES.get(dark)
    if md is None:
        md = markdown.Markdown(
            extensions=["fenced_code", "codehilite", "tables", "sane_lists"],
            extension_configs={
                "codehilite": {
                    "noclasses": True,
                    "guess_lang": False,
                    "pygments_style": _MD_STYLES[dark],
                }
            },
        )
        _MD_INSTANCES[dark] = md
    return md


# the closing ">" must be part of the match: markdown/Pygments tags then
# vanish cleanly; leaving it behind painted a stray ">" after every colored
# token (found in the C18 shell-body preview; latent in fenced code since
# the first commit - only color assertions hid it)
_COLOR_SPAN_RE = re.compile(r'<span style="[^"]*?color:\s*(#[0-9A-Fa-f]{3,8})[^"]*">')
_BARE_SPAN_RE = re.compile(r"<span([^>]*)>")


#: md->Qt-HTML memo ((text, dark) -> html). One real session re-runs the
#: markdown pipeline on the SAME block text again on every width revalidation
#: (resize), fold toggle and revisited layout miss (C10 profile: markdown was
#: ~40% of a cold layout pass). Block text is immutable once built, so the
#: memo never goes stale; bounded like the layout cache (a full real session's
#: distinct texts cost single-digit MB).
_MD_HTML_CACHE: OrderedDict[tuple[str, bool], str] = OrderedDict()
_MD_HTML_LIMIT = 4000


def markdown_to_qthtml(text: str, dark: bool = False) -> str:
    """markdown -> Qt rich-text subset (inline Pygments colors as <font>)."""
    key = (text, dark)
    hit = _MD_HTML_CACHE.get(key)
    if hit is not None:
        _MD_HTML_CACHE.move_to_end(key)
        return hit
    md = _markdown_for(dark)
    _ = md.reset()
    body = _spans_to_fonts(md.convert(text))
    body = body.replace("<pre", '<pre style="font-family:monospace; white-space:pre-wrap"')
    _MD_HTML_CACHE[key] = body
    while len(_MD_HTML_CACHE) > _MD_HTML_LIMIT:
        _ = _MD_HTML_CACHE.popitem(last=False)
    return body


def _spans_to_fonts(body: str) -> str:
    """Pygments/markdown spans -> Qt-supported <font> tags."""
    body = _COLOR_SPAN_RE.sub(lambda m: '<font color="' + m.group(1) + '">', body)
    # any spans left over (Pygments emits bare <span> markers): plain <font>
    body = _BARE_SPAN_RE.sub(lambda m: "<font" + m.group(1) + ">", body)
    return body.replace("</span>", "</font>")


_HL_FORMATTERS: dict[bool, Any] = {}
_HL_LEXERS: dict[str, Any] = {}


def highlight_code(code: str, lang: str, dark: bool) -> str:
    """Pygments inline colors for a code fragment: <font> spans, no wrapper.

    Used for TOOL bodies tagged via ``BlockNode.language`` (the mapper's
    presentation tag; kind-driven structure stays untouched).
    """
    lexer = _HL_LEXERS.get(lang)
    if lexer is None:
        try:
            lexer = get_lexer_by_name(lang)
        except Exception:
            lexer = get_lexer_by_name("text")
        _HL_LEXERS[lang] = lexer
    fmt = _HL_FORMATTERS.get(dark)
    if fmt is None:
        fmt = HtmlFormatter(style=_MD_STYLES[dark], noclasses=True, nowrap=True)
        _HL_FORMATTERS[dark] = fmt
    return _spans_to_fonts(highlight(code, lexer, fmt)).strip()


_DIFF_COLORS = {"+": "#1a7f37", "-": "#cf222e", "@": "#8250df"}
_DIFF_COLORS_DARK = {"+": "#3fb950", "-": "#f85149", "@": "#d2a8ff"}
# word-diff emphasis for substrings that really changed inside a -/+ pair;
# equal parts of those lines dim toward the card canvas instead
_DIFF_EMPH = {False: {"+": "#116329", "-": "#82071e"}, True: {"+": "#7ee787", "-": "#ffa198"}}
_DIFF_CANVAS = {False: "#ffffff", True: "#0d1117"}


def _pair_diff_peers(lines: list[str]) -> dict[int, str]:
    """Pair consecutive -runs with the +-run right behind them (word-diff
    peers by position); --- / +++ file header lines never join a pair."""
    peers: dict[int, str] = {}
    i, n = 0, len(lines)
    while i < n:
        if lines[i][:1] != "-" or lines[i].startswith("--- "):
            i += 1
            continue
        minus: list[int] = []
        while i < n and lines[i][:1] == "-" and not lines[i].startswith("--- "):
            minus.append(i)
            i += 1
        plus: list[int] = []
        while i < n and lines[i][:1] == "+" and not lines[i].startswith("+++ "):
            plus.append(i)
            i += 1
        if len(minus) != len(plus):
            continue  # skewed runs (-5/+1) mis-align: keep whole-line color
        for a, b in zip(minus, plus, strict=True):
            peers[a] = lines[b][1:]
            peers[b] = lines[a][1:]
    return peers


def _mix_hex(a: str, b: str, t: float) -> str:
    return mix(QColor(a), QColor(b), t).name(QColor.NameFormat.HexRgb)


def diff_to_qthtml(text: str, dark: bool = False) -> str:
    """unified diff -> <pre> with per-line colors + word-level diff (C18).

    Paired -/+ lines (same hunk, positionally aligned) dim the equal runs and
    bold only the truly changed substrings - typical single-line edits read
    as *what* moved, not *where*. Unpaired lines keep the cheap per-line
    color; git ``Index:``/``====`` file headers take the hunk color.
    """
    colors = _DIFF_COLORS_DARK if dark else _DIFF_COLORS
    emph = _DIFF_EMPH[dark]
    canvas = _DIFF_CANVAS[dark]
    lines = text.splitlines()
    peers = _pair_diff_peers(lines)
    out: list[str] = []
    for i, line in enumerate(lines):
        safe = html_mod.escape(line.replace("\t", "    "))
        marker, color = line[:1], colors.get(line[:1])
        peer = peers.get(i)
        if line.startswith(("Index:", "====")):
            out.append(f'<font color="{colors["@"]}">{safe}</font>')
            continue
        if peer is None:
            out.append(f'<font color="{color}">{safe or "&nbsp;"}</font>' if color else safe)
            continue
        own = line[1:]
        kind_key = "+" if marker == "+" else "-"
        emph_col = emph[kind_key]
        base_col = colors[kind_key]
        dim_col = _mix_hex(base_col, canvas, 0.5)
        parts = [f'<font color="{base_col}">{marker}</font>']
        matcher = difflib.SequenceMatcher(None, own, peer, autojunk=False)
        for tag, i1, i2, _, _ in matcher.get_opcodes():
            seg = html_mod.escape(own[i1:i2].replace("\t", "    "))
            if not seg:
                continue
            if tag == "equal":
                parts.append(f'<font color="{dim_col}">{seg}</font>')
            else:
                parts.append(f'<b><font color="{emph_col}">{seg}</font></b>')
        if len(parts) == 1:
            parts.append("&nbsp;")
        out.append("".join(parts))
    return '<pre style="font-family:monospace; white-space:pre-wrap">' + "\n".join(out) + "</pre>"


def escaped_pre(text: str, extra_style: str = "") -> str:
    # pre-wrap: long single-line payloads (JSON tool input, reasoning) must
    # wrap to the column instead of being clipped at the card edge
    style = "font-family:monospace; white-space:pre-wrap; " + extra_style
    return (
        '<pre style="'
        + style.strip()
        + '">'
        + html_mod.escape(text.replace("\t", "    "))
        + "</pre>"
    )


def mix(a: QColor, b: QColor, t: float) -> QColor:
    return QColor(
        int(a.red() + (b.red() - a.red()) * t),
        int(a.green() + (b.green() - a.green()) * t),
        int(a.blue() + (b.blue() - a.blue()) * t),
    )


@dataclass
class _Entry:
    """One block's cached geometry (coordinates are card/item-relative)."""

    block_id: str
    block: BlockNode
    header: QRect | None
    copy_rect: QRect | None
    body_rect: QRect | None
    doc: QTextDocument | None
    # clickable link regions inside the body (doc coords pre-offset; stored in
    # card-relative coords already translated by body_rect at build time)
    anchors: list[tuple[QRectF, str]] = field(default_factory=list)
    path_rect: QRect | None = None  # clickable path text inside the header


@dataclass
class _Layout:
    card_id: str
    head_text: str
    head_rect: QRect
    entries: list[_Entry]
    height: int
    fill: QColor | None
    role: str = "assistant"


@dataclass
class _Selection:
    """Drag-text selection inside one card's body (user request 2026-12-27).

    Positions are document-absolute character offsets inside ``doc``; the doc
    instance identity is what validates the selection against layout rebuilds
    (a revision bump / resize re-keys the cache and builds a fresh doc)."""

    card_id: str
    doc: QTextDocument
    a: int  # anchor
    b: int  # focus


class RecursiveCardDelegate(QStyledItemDelegate):
    #: a file path under the cursor was clicked: (absolute path, 1-based line or 0)
    fileRequested: Signal = Signal(str, int)
    #: drag-selection released with a non-empty range: copied char count
    copied: Signal = Signal(int)
    #: C10b self-heal: paint rebuilt the layout for the current width and the
    #: view's row slot disagrees with it (stale geometry left by a resize that
    #: only re-flowed the visible rows). Payload: row index to touch.
    layoutStale: Signal = Signal(int)

    def __init__(
        self,
        on_toggle: Callable[[str], None] | None = None,
        parent: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_toggle: Callable[[str], None] | None = on_toggle
        #: session directory used to resolve relative paths found in text
        self._base_dir: str | None = None
        # (card id, revision, layout width, dark palette flag)
        self._cache: OrderedDict[tuple[str, int, int, bool], _Layout] = OrderedDict()
        # C10b: card id -> (measured width, measured total height incl. +1).
        # One entry per card (the latest build wins); lets sizeHint answer
        # resize re-fetches for off-screen rows with a content-scaled estimate
        # instead of a full rebuild. LRU-capped like the layout cache.
        self._height_memory: OrderedDict[str, tuple[int, int]] = OrderedDict()
        # smallest measured card total seen by this delegate: the fixed
        # overhead estimate used by _estimated_height (a card at this height
        # has no wrapping content left to scale)
        self._floor_seen: int | None = None
        self._budget: int = CACHE_LIMIT
        self._base: QFont | None = None
        self._mono: QFont | None = None
        self._small: QFont | None = None
        self._hover: tuple[str, str, str] | None = None  # card, block, part
        # drag-text selection (user request 2026-12-27): lives here so the
        # view's viewport filter can drive it without going through Qt's
        # selection machinery (rows are NoSelection by design)
        self._sel: _Selection | None = None
        self._hover_rect: QRect | None = None
        self._hover_anchor: QRectF | None = None  # body link rect under the cursor

    # -- cache management ------------------------------------------------------
    def clear_cache(self) -> None:
        """Drop all layouts (call before re-flowing after a width change)."""
        self._cache.clear()
        # measurements belong to the same width/palette world as the layouts
        self._height_memory.clear()
        self._floor_seen = None

    def _authoritative_measure(self, option: QStyleOptionViewItem) -> bool:
        """Is the width just measured the real on-screen width?

        During cold load QListView hands out options with a zero-width rect
        before the list has been laid out: _effective_width then falls back to
        120 and the build is a tall, narrow fiction. Such measurements must
        NOT enter the height memory (they would poison every later resize
        estimate); they may still live in the layout cache, where the correct
        re-fetch replaces them like before C10b.
        """
        if option.rect.width() > 0:
            return True
        view = self.parent()
        return isinstance(view, QListView) and view.viewport().width() > 0

    def _record_height(self, card_id: str, width: int, total: int) -> None:
        """Remember a freshly measured layout for the sizeHint estimator."""
        self._height_memory[card_id] = (width, total)
        self._height_memory.move_to_end(card_id)
        while len(self._height_memory) > self._budget:
            _ = self._height_memory.popitem(last=False)
        if self._floor_seen is None or total < self._floor_seen:
            self._floor_seen = total

    def _estimated_height(self, card_id: str, width: int) -> int | None:
        """C10b estimator: a card's FIXED overhead (the floor: the smallest
        measured card - paddings + header + one line) stays constant, the
        WRAPPING content scales by W1/W2. Probe on the 656-card record
        session (760->700): total height error +0.2% (identity: -7.5%,
        naive linear: -15%) - close enough for the scrollbar to sit right
        while rows self-heal to exact geometry as they get painted.

        Returns None when memory can't answer honestly: no measurement, or
        measured at THIS width (a cache miss there means LRU eviction -
        rebuild the truth instead of re-estimating a width we know).
        """
        mem = self._height_memory.get(card_id)
        floor = self._floor_seen
        if mem is None or floor is None:
            return None
        old_w, total = mem
        if old_w == width:
            return None
        if total <= floor:
            return total
        return max(floor, floor + round((total - floor) * old_w / width))

    def set_layout_budget(self, n_rows: int) -> None:
        """Size the layout cache to the row count (C10).

        QListView asks for sizeHint/paint per row all over the place; when the
        cache is smaller than the model, the LRU evicts layouts for rows that
        are about to be asked again - a scroll sweep re-measures the whole
        session (measured: 69% re-layout on the return sweep, 656 cards). The
        budget grows with the model instead: 2 slots per row (headroom for a
        fold toggle or a revision bump), floor CACHE_LIMIT, hard cap so a
        pathological session still costs a bounded amount of memory.

        Entries made dead by a session switch or a re-keyed card are never
        touched again, so ordinary LRU order flushes them once the new
        session's layouts start filling the budget - no O(cache) garbage sweep
        on the UI thread; only an actual budget shrink trims immediately.
        """
        self._budget = max(CACHE_LIMIT, min(CACHE_BUDGET_CAP, max(1, n_rows) * CACHE_BUDGET_FACTOR))
        while len(self._cache) > self._budget:
            _ = self._cache.popitem(last=False)
        while len(self._height_memory) > self._budget:
            _ = self._height_memory.popitem(last=False)

    # -- cache introspection (view budget wiring, bench, tests) ----------------
    def cache_size(self) -> int:
        return len(self._cache)

    def cache_budget(self) -> int:
        return self._budget

    def set_on_toggle(self, callback: Callable[[str], None] | None) -> None:
        self._on_toggle = callback

    def set_base_dir(self, base_dir: str | None) -> None:
        """Session directory for relative-path links (re-layouts on change)."""
        if base_dir == self._base_dir:
            return
        self._base_dir = base_dir
        self.clear_cache()

    @property
    def base_dir(self) -> str | None:
        return self._base_dir

    # -- Qt overrides -----------------------------------------------------------
    def sizeHint(
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        card = index.data(CardRole)
        if not isinstance(card, MessageCard):
            return QSize(0, 0)
        width = self._effective_width(option)
        dark = self._is_dark(option)
        rev = int(index.data(RevisionRole) or 0)
        key = (card.id, rev, width, dark)
        lay = self._cache.get(key)
        if lay is not None:
            self._cache.move_to_end(key)
            return QSize(max(64, option.rect.width()), lay.height + 1)
        # C10b: a resize makes QListView re-ask sizeHint for EVERY row
        # (Adjust + scheduleDelayedItemsLayout re-flow the whole list). The
        # visible rows are worth building; for the off-screen hundreds the
        # cached geometry only needs to be CLOSE - whatever is later painted
        # rebuilds exactly and self-heals its slot via layoutStale. Estimating
        # from height memory is what took the resize storm from 656 rebuilds
        # (1.6 s build CPU) down to visible rows only (bench line 4).
        est = self._estimated_height(card.id, width)
        if est is not None:
            return QSize(max(64, option.rect.width()), est)
        lay = self.layout_for(index, option)
        if lay is None:
            return QSize(0, 0)
        return QSize(max(64, option.rect.width()), lay.height + 1)

    # -- layout cache -----------------------------------------------------------
    def _effective_width(self, option: QStyleOptionViewItem) -> int:
        """One canonical layout width for every call site.

        QListView feeds different rect widths to the delegate depending on
        the path: sizeHint/layout gets the viewport width (734), paintEvent
        clamps to ``max(vp, contents) - 2*spacing`` (722), mouse events get
        the visualRect width again. If the layout width varied, each call
        site got its own wrapping, height and entry positions for the same
        card - the row rect then measures one variant while another is
        painted (selection/frame shorter/taller than the visible text, gap
        growing with content) and a third variant answered click hit-tests.
        So: cap everything at the paint convention.
        """
        return self._canonical_size(option)[0]

    def _canonical_size(self, option: QStyleOptionViewItem) -> tuple[int, bool]:
        """(layout width, live-viewport?) - one rule shared by cache keys,
        measurements and estimates so they cannot drift. The boolean tells
        whether a real viewport backed the number (cold-load probes with
        zero-width rects and un-shown widgets do not).
        """
        view = self.parent()
        width = option.rect.width()
        live = isinstance(view, QListView) and view.viewport().width() > 0
        if live and isinstance(view, QListView):
            vp = view.viewport().width()
            cap = max(120, vp - 2 * view.spacing())
            if width <= 0 or width > cap:
                width = cap
        return max(120, width), live

    def layout_for(
        self,
        index: QModelIndex | QPersistentModelIndex,
        option: QStyleOptionViewItem,
    ) -> _Layout | None:
        card = index.data(CardRole)
        if not isinstance(card, MessageCard):
            return None
        width = self._effective_width(option)
        dark = self._is_dark(option)
        rev = int(index.data(RevisionRole) or 0)
        key = (card.id, rev, width, dark)
        lay = self._cache.get(key)
        if lay is None:
            lay = self._build_layout(card, option, width)
            # a revision bump or fold toggle re-keys the card: the layout for
            # its previous revision is unreachable now - reclaim it at once
            # (keeps long streaming turns from flooding the budget with dead
            # per-token revisions). Since C10b the same applies to the
            # PREVIOUS width: a resize only re-flows rows on demand, so the
            # stale-width entry of a card being rebuilt is dead too.
            # Targeted del: rebuilding the whole OrderedDict per build would
            # cost the full cache per token.
            doomed = [k for k in self._cache if k[0] == card.id and (k[1] != rev or k[2] != width)]
            for k in doomed:
                del self._cache[k]
            self._cache[key] = lay
            while len(self._cache) > self._budget:
                _ = self._cache.popitem(last=False)
            if self._authoritative_measure(option):
                self._record_height(card.id, width, lay.height + 1)
        else:
            self._cache.move_to_end(key)
        return lay

    def _build_layout(self, card: MessageCard, option: QStyleOptionViewItem, width: int) -> _Layout:
        self._ensure_fonts(option)
        fm = option.fontMetrics
        small = QFontMetrics(self._small) if self._small is not None else fm
        entries: list[_Entry] = []
        y = CARD_PAD_TOP
        head_rect = QRect(CARD_PAD_X, y, width - 2 * CARD_PAD_X, small.height() + 2)
        y += head_rect.height() + 4
        if card.collapsed and card.summary:
            # C20: the folded turn is ONE synthetic header entry whose id is
            # the bare card id - it paints exactly like a collapsed ACTIVITY
            # group (▸ + counts · excerpt) and its click toggles the CARD,
            # not a block. The card's own blocks keep their inner fold state
            # for the expand.
            synth = BlockNode(
                kind=BlockKind.ACTIVITY,
                title=card.summary,
                clickable=True,
                collapsed=True,
                status="running" if card.meta.get("streaming") else None,
            )
            header = QRect(CARD_PAD_X, y, width - 2 * CARD_PAD_X, fm.height() + 2 * HEADER_PAD)
            entries.append(_Entry(card.id, synth, header, None, None, None, [], None))
            y += header.height() + 2
            height = max(y + CARD_PAD_BOTTOM - BLOCK_GAP, head_rect.height() + 2 * CARD_PAD_TOP)
            fill = self._card_fill(card, option)
            return _Layout(
                card.id, self._head_text(card), head_rect, entries, height, fill, card.role
            )
        skip_depth: int | None = None
        truncated = False
        for bid, block, path in iter_blocks(card):
            depth = len(path) - 1
            if skip_depth is not None:
                if depth > skip_depth:
                    continue
                skip_depth = None
            if y > MAX_LAY_HEIGHT:
                truncated = True
                break
            x = CARD_PAD_X + depth * INDENT
            body_like = block.kind in _BODY_KINDS and bool(block.text)
            collapsed_eff = bool(block.collapsed and block.clickable)
            # TEXT carries segment status ("completed") since the mapper's first
            # commit - a status-only header painted "text [completed]" above
            # every answer chunk (noise found in the C17 grouped-card preview).
            # TEXT headers exist only for foldable giant text (clickable+title).
            show_header = bool(
                block.clickable
                or block.title
                or (block.status and block.kind is not BlockKind.TEXT)
            )

            header: QRect | None = None
            copy_rect: QRect | None = None
            path_rect: QRect | None = None
            entry_index: int | None = None
            if show_header:
                header = QRect(x, y, width - CARD_PAD_X - x, fm.height() + 2 * HEADER_PAD)
                if body_like and block.kind in _COPY_KINDS:
                    copy_rect = QRect(width - CARD_PAD_X - COPY_W, y, COPY_W, header.height())
                path_rect = self._path_rect(block, header, copy_rect, fm)
                entries.append(_Entry(bid, block, header, copy_rect, None, None, [], path_rect))
                entry_index = len(entries) - 1
                y += header.height() + 2

            body_rect: QRect | None = None
            doc: QTextDocument | None = None
            if body_like and not collapsed_eff:
                doc, link_pairs = self._make_doc(block, option)
                body_x = x + (MARKER_W if show_header else 6)
                body_w = width - CARD_PAD_X - body_x - (COPY_W if copy_rect else 0) - 6
                doc.setTextWidth(max(body_w, 16))
                h = int(doc.size().height() + 0.999)
                if y + h > MAX_LAY_HEIGHT:
                    # clip this body at the budget; the notice below ends the card
                    h = max(0, MAX_LAY_HEIGHT - y)
                    truncated = True
                if h > 0:
                    body_rect = QRect(body_x, y, body_w, h)
                    anchors: list[tuple[QRectF, str]] = [
                        (rect.translated(float(body_rect.x()), float(body_rect.y())), href)
                        for rect, href in _anchor_rects(doc, link_pairs)
                        if rect.bottom() <= h + 0.5  # keep hits inside the visible part
                    ]
                    y += h + BLOCK_GAP
                    if entry_index is not None:
                        attached = entries[entry_index]
                        attached.body_rect = body_rect
                        attached.doc = doc
                        attached.anchors = anchors
                    else:
                        entries.append(
                            _Entry(bid, block, None, None, body_rect, doc, anchors, None)
                        )
            if collapsed_eff and block.children:
                skip_depth = depth
            if truncated:
                break
        if truncated:
            note = BlockNode(
                kind=BlockKind.NOTICE,
                clickable=False,
                text=(
                    "[content truncated - this card is taller than the list can "
                    "position safely; collapse a block to reach the rest]"
                ),
            )
            note_doc, _pairs = self._make_doc(note, option)
            note_w = width - 2 * CARD_PAD_X - 12
            note_doc.setTextWidth(max(note_w, 16))
            nh = int(note_doc.size().height() + 0.999)
            if nh > 0 and y + nh <= MAX_LAY_HEIGHT + TRUNC_RESERVE:
                entries.append(
                    _Entry(
                        f"{card.id}#~trunc",
                        note,
                        None,
                        None,
                        QRect(CARD_PAD_X + 6, y, note_w, nh),
                        note_doc,
                        [],
                        None,
                    )
                )
                y += nh + BLOCK_GAP
        height = max(y + CARD_PAD_BOTTOM - BLOCK_GAP, head_rect.height() + 2 * CARD_PAD_TOP)
        fill = self._card_fill(card, option)
        return _Layout(card.id, self._head_text(card), head_rect, entries, height, fill, card.role)

    # -- document construction ---------------------------------------------------
    @staticmethod
    def _is_dark(option: QStyleOptionViewItem) -> bool:
        pal = option.palette
        return (
            pal.color(QPalette.ColorRole.Text).lightness()
            > pal.color(QPalette.ColorRole.Base).lightness()
        )

    def _make_doc(
        self, block: BlockNode, option: QStyleOptionViewItem
    ) -> tuple[QTextDocument, list[tuple[str, str]]]:
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        base = self._base if self._base is not None else option.font
        mono = self._mono if self._mono is not None else option.font
        kind = block.kind
        dark = self._is_dark(option)
        # color the uncolored runs (plain paragraphs, pre bodies, diff context)
        # with the palette text color: Qt rich text defaults to black, which
        # vanishes on dark card fills
        wrap = f'<div style="color:{self._c(option, "Text").name()}">'
        pairs: list[tuple[str, str]] = []
        if kind is BlockKind.TEXT:
            doc.setDefaultFont(base)
            html, pairs = linkify_paths(
                markdown_to_qthtml(block.text, dark),
                self._base_dir,
                self._c(option, "Highlight").name(),
            )
            doc.setHtml(wrap + html + "</div>")
        elif kind is BlockKind.REASONING:
            doc.setDefaultFont(base)
            grey = mix(self._c(option, "Text"), self._c(option, "Base"), 0.45)
            style = "font-family:sans-serif; font-style:italic; color:" + grey.name()
            doc.setHtml(escaped_pre(block.text, style))
        elif kind is BlockKind.DIFF:
            doc.setDefaultFont(mono)
            doc.setHtml(wrap + diff_to_qthtml(block.text, dark) + "</div>")
        elif kind is BlockKind.NOTICE:
            doc.setDefaultFont(mono)
            notice = "#f85149" if dark else "#cf222e"
            doc.setHtml(escaped_pre(block.text, "color:" + notice))
        else:  # TOOL
            doc.setDefaultFont(mono)
            # presentation tag from the mapper (C18): the shell body starts
            # with "$ cmd" - colorize it as a shell command, keep the output
            # plain monospace underneath
            if block.language == "shell" and block.text.startswith("$ "):
                cmd, _, tail = block.text[2:].partition("\n")
                prompt = f'<font color="{self._c(option, "Highlight").name()}">$</font>'
                pre = (
                    '<pre style="font-family:monospace; white-space:pre-wrap">'
                    + prompt
                    + (" " + highlight_code(cmd, "shell", dark) if cmd else "")
                    + "</pre>"
                )
                if tail:
                    out_html, pairs = linkify_paths(
                        escaped_pre(tail),
                        self._base_dir,
                        self._c(option, "Highlight").name(),
                    )
                    doc.setHtml(wrap + pre + out_html + "</div>")
                else:
                    doc.setHtml(wrap + pre + "</div>")
            elif block.language == "question":
                # C21: question tool - picked options green, unpicked dimmed,
                # the header/question lines keep the plain text color
                ok = "#3fb950" if dark else "#1a7f37"
                muted = mix(self._c(option, "Text"), self._c(option, "Base"), 0.45).name()
                rows: list[str] = []
                for line in block.text.splitlines():
                    safe = html_mod.escape(line.replace("\t", "    "))
                    body = line.lstrip()
                    if body.startswith("✓"):
                        safe = f'<font color="{ok}">{safe}</font>'
                    elif body.startswith("·"):
                        safe = f'<font color="{muted}">{safe}</font>'
                    rows.append(safe or "&nbsp;")
                doc.setHtml(
                    wrap
                    + '<pre style="font-family:monospace; white-space:pre-wrap">'
                    + "\n".join(rows)
                    + "</pre></div>"
                )
            else:
                html, pairs = linkify_paths(
                    escaped_pre(block.text), self._base_dir, self._c(option, "Highlight").name()
                )
                doc.setHtml(wrap + html + "</div>")
        return doc, pairs

    @staticmethod
    def _path_rect(
        block: BlockNode, header: QRect, copy_rect: QRect | None, fm: QFontMetrics
    ) -> QRect | None:
        """Clickable rect for the path text drawn inside a header title.

        Geometry mirrors _paint_header so hits land exactly on the glyphs.
        """
        refs = block.refs
        fpath = refs.get("path")
        title = block.title or block.kind.value
        if not isinstance(fpath, str) or not fpath or fpath not in title:
            return None
        spare = MARKER_W + 4 + (COPY_W + 6 if copy_rect is not None else 0)
        status = f"[{block.status}]" if block.status else ""
        status_w = fm.horizontalAdvance(status) + 10 if status else 0
        title_w = max(20, header.width() - spare - status_w)
        prefix_w = fm.horizontalAdvance(title[: title.find(fpath)])
        if prefix_w >= title_w:
            return None
        # +6 slack: elidedText() clips at width == advance on some font metrics,
        # which would render "app…" instead of the full "app.py"
        avail = min(fm.horizontalAdvance(fpath) + 6, title_w - prefix_w)
        return QRect(
            header.left() + MARKER_W + prefix_w, header.top(), max(8, int(avail)), header.height()
        )

    def _head_text(self, card: MessageCard) -> str:
        meta = card.meta
        bits: list[str] = [card.role]
        if meta.get("agent"):
            bits.append(str(meta["agent"]))
        model = meta.get("model")
        if isinstance(model, dict):
            mid = model.get("id") or model.get("modelID") or model.get("providerID")
            if mid:
                bits.append(str(mid))
        elif isinstance(model, str) and model:
            bits.append(model)
        cost = meta.get("cost")
        if cost:
            bits.append("$" + format(float(cost), ".4f"))
        if meta.get("streaming"):
            bits.append("streaming...")
        created = meta.get("created")
        if isinstance(created, (int, float)) and created > 0:
            bits.append(datetime.fromtimestamp(created / 1000).strftime("%H:%M"))
        return "  \u00b7  ".join(bits)

    # -- palette / font helpers -----------------------------------------------------
    @staticmethod
    def _c(option: QStyleOptionViewItem, role: str) -> QColor:
        return option.palette.color(getattr(QPalette.ColorRole, role))

    @staticmethod
    def _card_fill(card: MessageCard, option: QStyleOptionViewItem) -> QColor | None:
        if card.role == "user":
            # only a faint blue tint (0.16): strong Highlight wash competed
            # with the blue role badge and file-link text (user feedback)
            fill = mix(
                RecursiveCardDelegate._c(option, "Base"),
                RecursiveCardDelegate._c(option, "Highlight"),
                0.16,
            )
            fill.setAlpha(200)
            return fill
        if card.role == "assistant":
            # ROADMAP B8: assistant cards must read as cards too - a bare
            # outline over the (possibly wallpapered) viewport was too weak
            fill = mix(
                RecursiveCardDelegate._c(option, "Base"),
                RecursiveCardDelegate._c(option, "Window"),
                0.75,
            )
            fill.setAlpha(120)
            return fill
        fill = mix(
            RecursiveCardDelegate._c(option, "Base"),
            RecursiveCardDelegate._c(option, "Window"),
            0.7,
        )
        fill.setAlpha(160)
        return fill

    @staticmethod
    def _card_accent(card_role: str, option: QStyleOptionViewItem) -> QColor:
        """ROADMAP B8 accent color per role - painted, not laid out: no
        geometry of blocks/hit-rects changes (see _paint_head for the same
        pure-paint trick)."""
        if card_role == "user":
            return RecursiveCardDelegate._c(option, "Highlight")
        # assistant and everything else: neutral Text-based tint
        col = RecursiveCardDelegate._c(option, "Text")
        col.setAlpha(150)
        return col

    @staticmethod
    def _status_color(option: QStyleOptionViewItem, status: str) -> QColor:
        if status in ("running", "streaming"):
            return RecursiveCardDelegate._c(option, "Highlight")
        if status == "error":
            return QColor("#cf222e")
        return mix(
            RecursiveCardDelegate._c(option, "Text"), RecursiveCardDelegate._c(option, "Base"), 0.5
        )

    def _ensure_fonts(self, option: QStyleOptionViewItem) -> None:
        if self._base is not None:
            return
        # NOTE: copy the fonts! option.font is owned by the option wrapper and
        # its C++ side dies when the option is garbage-collected.
        base = QFont(option.font)
        mono = QFont("monospace")
        size = base.pointSizeF() if base.pointSizeF() > 0 else 10.0
        mono.setPointSizeF(size)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        small = QFont(base)
        small.setPointSizeF(max(7.0, size - 1.5))
        self._base = base
        self._mono = mono
        self._small = small

    # -- painting -----------------------------------------------------------------
    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        lay = self.layout_for(index, option)
        if lay is None:
            return
        # C10b self-heal: relayout_now() re-flows only the visible rows, so
        # an off-screen row scrolled into view is painted into a stale row
        # slot (previous-width height). The layout we just built is exact for
        # the current width - if the slot disagrees, ask the view to touch
        # this row (the view debounces: NEVER call the model from here, this
        # runs inside QListView's paint event).
        if option.rect.height() > 0 and option.rect.height() != lay.height + 1:
            row = index.row()
            if row >= 0:
                self.layoutStale.emit(row)
        painter.save()
        # never bleed past the row slot: if the view's cached row geometry
        # ever lags behind the delegate layout, hidden beats overlapping
        painter.setClipRect(option.rect)
        origin = option.rect.topLeft()
        painter.translate(float(origin.x()), float(origin.y()))

        border = mix(self._c(option, "Text"), self._c(option, "Window"), 0.72)
        border.setAlpha(110)
        painter.setPen(QPen(border))
        painter.setBrush(QBrush(lay.fill) if lay.fill is not None else Qt.BrushStyle.NoBrush)
        # trust the view's rect over the cached height: whatever geometry the
        # view settled on, the painted card must match it exactly
        box_h = float(min(lay.height, option.rect.height())) - 1.0
        card_box = QRectF(0.5, 0.5, float(option.rect.width()) - 1, box_h)
        # rows are NoSelection in the view (clicking used to select + scroll);
        # no selected-fill path exists by design
        painter.drawRoundedRect(card_box, 6.0, 6.0)
        # ROADMAP B8: 3px accent stripe on the left edge, role-colored. Pure
        # painting inside the already-clipped row slot - zero layout/hit-test
        # impact (the stripe sits under the card's left border, x < CARD_PAD_X)
        stripe = RecursiveCardDelegate._card_accent(lay.role, option)
        stripe.setAlpha(230)
        painter.fillRect(QRectF(2.5, 3.5, 3.0, max(0.0, box_h - 6.0)), stripe)

        # current-item frame (B4 companion): keyboard nav moves QAbstractItemView
        # .currentIndex and the user needs to see which card is the anchor. The
        # 2px stroke replaces the card's 1px neutral border on that row only;
        # it is painted before the content so chips/icons overpaint it rather
        # than being crossed by it. Solid Highlight while the view holds focus;
        # faded + DASHED while the current is stale (focus in the input field -
        # the common case): a palette-proof "keyboard anchor" look in the Qt
        # focus-rect tradition, since a merely dimmed accent hue collapses into
        # the neutral card border on dark palettes (measured channel gap ~34).
        view = self.parent()
        if isinstance(view, QListView) and view.currentIndex().row() == index.row():
            frame = self._c(option, "Highlight")
            if view.hasFocus():
                pen = QPen(frame, 2.0)
            else:
                frame.setAlpha(170)
                pen = QPen(frame, 2.0, Qt.PenStyle.CustomDashLine)
                pen.setDashPattern([3.0, 3.0])  # pen-width units -> 6px on/off
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # concentric with card_box under a 2px pen: path inset 0.5, radius 5
            painter.drawRoundedRect(
                QRectF(1.0, 1.0, float(option.rect.width()) - 2.0, box_h - 0.5), 5.0, 5.0
            )

        self._paint_head(painter, lay, option)
        for entry in lay.entries:
            if entry.header is not None:
                self._paint_header(painter, entry, lay, option)
            if entry.doc is not None and entry.body_rect is not None:
                # NOTE: drawContents(painter, rect) clips in painter coords and
                # keeps the doc anchored at origin - it is NOT a target rect.
                # Position the doc by translating, clip explicitly.
                painter.save()
                if (
                    self._hover is not None
                    and self._hover_anchor is not None
                    and self._hover[0] == lay.card_id
                    and self._hover[1] == entry.block_id
                    and self._hover[2] == "link"
                ):
                    wash = self._c(option, "Highlight")
                    wash.setAlpha(30)
                    painter.fillRect(self._hover_anchor, wash)
                painter.setClipRect(QRectF(entry.body_rect))
                painter.translate(float(entry.body_rect.x()), float(entry.body_rect.y()))
                # drag-selection wash under the text (doc coords, same frame
                # as drawContents): kept visible after release so the reader
                # sees exactly what landed on the clipboard
                if self._sel is not None and entry.doc is self._sel.doc:
                    sel = self._sel
                    lo, hi = (sel.a, sel.b) if sel.a <= sel.b else (sel.b, sel.a)
                    if hi > lo:
                        wash = self._c(option, "Highlight")
                        wash.setAlpha(80)
                        painter.setPen(Qt.PenStyle.NoPen)
                        for r in self._sel_rects(sel.doc, lo, hi):
                            painter.fillRect(r, wash)
                entry.doc.drawContents(painter)
                painter.restore()
        painter.restore()

    def _paint_head(self, painter: QPainter, lay: _Layout, option: QStyleOptionViewItem) -> None:
        if self._small is None:
            return
        fsmall = QFontMetrics(self._small)
        # ROADMAP B8: the leading role word ("user"/"assistant") is a
        # role-colored bold badge, the rest of the head (agent · model · cost)
        # stays understated. The head line is a fixed-height row with eliding,
        # so the heavier weight is pure paint (head_rect comes from the layout
        # and never moves). NOTE: each glyph is painted exactly ONCE - the
        # first pass draws only the badge (drawing the whole head text here
        # doubled every non-bold word under its own bold ghost)
        head_font = QFont(self._small)
        head_font.setBold(True)
        fbold = QFontMetrics(head_font)
        sep = "  \u00b7  "
        badge, _, rest = lay.head_text.partition(sep)
        col = RecursiveCardDelegate._card_accent(lay.role, option)
        col.setAlpha(220)
        painter.setFont(head_font)
        painter.setPen(col)
        badge_w = min(fbold.horizontalAdvance(badge), lay.head_rect.width())
        badge_rect = QRect(
            lay.head_rect.left(), lay.head_rect.top(), badge_w, lay.head_rect.height()
        )
        # NOTE: elidedText elides even when width == the text's own advance
        # (strict inequality inside Qt) - only elide when it truly overflows
        if fbold.horizontalAdvance(badge) <= lay.head_rect.width():
            badge_txt = badge
        else:
            badge_txt = fbold.elidedText(badge, Qt.TextElideMode.ElideRight, badge_w)
        _ = painter.drawText(
            badge_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, badge_txt
        )
        if rest:
            painter.setFont(self._small)
            dim = self._c(option, "Text")
            dim.setAlpha(140)
            painter.setPen(dim)
            rest_rect = QRect(
                lay.head_rect.left() + badge_w,
                lay.head_rect.top(),
                max(20, lay.head_rect.width() - badge_w),
                lay.head_rect.height(),
            )
            rest_full = sep + rest
            if fsmall.horizontalAdvance(rest_full) <= rest_rect.width():
                rest_txt = rest_full
            else:
                rest_txt = fsmall.elidedText(
                    rest_full, Qt.TextElideMode.ElideRight, rest_rect.width()
                )
            _ = painter.drawText(
                rest_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, rest_txt
            )

    def _paint_header(
        self, painter: QPainter, entry: _Entry, lay: _Layout, option: QStyleOptionViewItem
    ) -> None:
        header, block = entry.header, entry.block
        assert header is not None
        hover_key = self._hover
        hovering = (
            hover_key is not None and hover_key[0] == lay.card_id and hover_key[1] == entry.block_id
        )
        if hovering and hover_key is not None and hover_key[2] == "header":
            wash = self._c(option, "Highlight")
            wash.setAlpha(38)
            painter.fillRect(header, wash)

        fm = option.fontMetrics
        painter.setFont(option.font)
        if block.clickable:
            mark = "\u25b8" if block.collapsed else "\u25be"
            painter.setPen(self._c(option, "Text"))
            _ = painter.drawText(
                QRect(header.left(), header.top(), MARKER_W, header.height()),
                Qt.AlignmentFlag.AlignCenter,
                mark,
            )
        status = f"[{block.status}]" if block.status else ""
        spare = MARKER_W + 4 + (COPY_W + 6 if entry.copy_rect is not None else 0)
        status_w = fm.horizontalAdvance(status) + 10 if status else 0
        title_w = max(20, header.width() - spare - status_w)
        title = block.title or block.kind.value
        title_col = self._c(option, "Text")
        if block.kind is BlockKind.REASONING:
            title_col = mix(title_col, self._c(option, "Base"), 0.45)
        refs = block.refs
        fpath = refs.get("path")
        if entry.path_rect is not None and isinstance(fpath, str) and fpath and fpath in title:
            # two-tone header: the file path reads as a link (click-to-open)
            cut = title.find(fpath)
            prefix, suffix = title[:cut], title[cut + len(fpath) :]
            title_x = header.left() + MARKER_W
            if prefix:
                painter.setPen(title_col)
                _ = painter.drawText(
                    QRect(title_x, header.top(), entry.path_rect.left() - title_x, header.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    prefix,
                )
            if hovering and hover_key is not None and hover_key[2] == "path":
                wash = self._c(option, "Highlight")
                wash.setAlpha(30)
                painter.fillRect(entry.path_rect, wash)
            painter.setPen(self._c(option, "Highlight"))
            pw = entry.path_rect.width()
            _ = painter.drawText(
                entry.path_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm.elidedText(fpath, Qt.TextElideMode.ElideRight, pw),
            )
            if suffix:
                sx = entry.path_rect.right() + 1
                room = title_x + title_w - sx
                if room > 0:
                    painter.setPen(title_col)
                    _ = painter.drawText(
                        QRect(sx, header.top(), room, header.height()),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        fm.elidedText(suffix, Qt.TextElideMode.ElideRight, room),
                    )
        else:
            painter.setPen(title_col)
            _ = painter.drawText(
                QRect(header.left() + MARKER_W, header.top(), title_w, header.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm.elidedText(title, Qt.TextElideMode.ElideRight, title_w),
            )
        if status:
            painter.setPen(self._status_color(option, block.status or ""))
            _ = painter.drawText(
                QRect(
                    header.left() + MARKER_W + title_w + 6, header.top(), status_w, header.height()
                ),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                status,
            )
        if entry.copy_rect is not None:
            glyph = self._c(option, "Text")
            copy_hovered = hovering and hover_key is not None and hover_key[2] == "copy"
            glyph.setAlpha(210 if copy_hovered else 110)
            self._draw_copy_icon(painter, entry.copy_rect, glyph)

    @staticmethod
    def _draw_copy_icon(painter: QPainter, rect: QRect, color: QColor) -> None:
        side = float(min(rect.width(), rect.height()) - 7)
        if side < 6:
            return
        cx = float(rect.center().x())
        cy = float(rect.center().y())
        pen = QPen(color)
        pen.setWidthF(1.2)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        back = QRectF(cx - side / 2 - 2, cy - side / 2 - 2, side, side)
        front = QRectF(cx - side / 2 + 2, cy - side / 2 + 2, side, side)
        painter.drawRoundedRect(back, 1.5, 1.5)
        painter.setBrush(QBrush(RecursiveCardDelegate._copy_backdrop(painter)))
        painter.drawRoundedRect(front, 1.5, 1.5)

    @staticmethod
    def _copy_backdrop(painter: QPainter) -> QColor:
        col = painter.background().color()
        if not col.isValid():
            return QColor("#ffffff")
        return col

    # -- interaction -----------------------------------------------------------------
    def editorEvent(
        self,
        event: QEvent,
        model: Any,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        et = event.type()
        if et == QEvent.Type.MouseMove:
            self._update_hover(event, index, option)
            return False
        if (
            et == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and event.button()
            in (
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.RightButton,
            )
        ):
            if not index.isValid():
                return False
            # RIGHT press: consumed WITHOUT any action (no toggle/copy) -
            # QListView's own press handler would move the current index and
            # re-anchor rows taller than the viewport (the same jump the left
            # press is consumed for); the menu itself arrives later as a
            # ContextMenu event, which this consumption does not affect. The
            # selection frame moves on this press too - ChatListView's
            # viewport filter relocates currentIndex with the bar parked,
            # scroll-free, before the delegate ever runs.
            if event.button() == Qt.MouseButton.RightButton:
                return True
            # run the hit action (copy / link / path chip / header toggle)...
            _ = self._handle_press(event, index, option)
            # ...and ALWAYS consume the press. QListView must never see it:
            # its press handler moves the current index and re-anchors rows
            # taller than the viewport to their top edge - the user reported
            # every click "scrolling to the start of the item". Select-on-click
            # and sticky-scroll unpinning live in ChatListView's viewport
            # event filter, ahead of this handler and without any scrolling.
            return True
        return False

    def _handle_press(self, event: QMouseEvent, index: Any, option: QStyleOptionViewItem) -> bool:
        lay = self.layout_for(index, option)
        if lay is None:
            return False
        local = event.position().toPoint() - option.rect.topLeft()
        hit = self._hit(lay, local)
        if logger.isEnabledFor(logging.DEBUG):  # D24: replaces the env-gated print
            logger.debug(
                "[press-dbg] row=%s rect=%dx%d local=(%d,%d) hit=%s lay_h=%d",
                index.row(),
                option.rect.width(),
                option.rect.height(),
                local.x(),
                local.y(),
                hit[1] if hit else None,
                lay.height,
            )
        if hit is None:
            return False
        entry, part = hit
        if part == "copy":
            _ = QApplication.clipboard().setText(entry.block.text)
            return True
        if part == "link":
            href = next(
                (h for rect, h in entry.anchors if rect.contains(QPointF(local))),
                "",
            )
            if href:
                path, line = parse_file_href(href)
                self.fileRequested.emit(path, line)
                return True
            return False
        if part == "path":
            refs = entry.block.refs
            fpath = refs.get("path")
            if isinstance(fpath, str) and fpath:
                line = refs.get("line")
                absolute = refs.get("abs")  # attachment chips carry the full path
                resolved = absolute if isinstance(absolute, str) and absolute else fpath
                self.fileRequested.emit(
                    self._resolve_path(resolved), int(line) if isinstance(line, int) else 0
                )
                return True
            return False
        if part == "header" and entry.block.clickable and self._on_toggle is not None:
            self._on_toggle(entry.block_id)
            # editorEvent consumes the press regardless of this return value;
            # it only reports the hit outcome now
            return False
        return False

    def _resolve_path(self, raw: str) -> str:
        if raw.startswith("/"):
            return raw
        return os.path.normpath(os.path.join(self._base_dir or "", raw))

    def file_target(self, block: BlockNode) -> tuple[str, int] | None:
        """(absolute path, 1-based line or 0) if the block addresses a file -
        the same refs semantics the header path hit uses, exposed for the
        context menu (Open file / Copy path)."""
        refs = block.refs
        raw = refs.get("abs") or refs.get("path")
        if not isinstance(raw, str) or not raw:
            return None
        line = refs.get("line")
        return self._resolve_path(raw), int(line) if isinstance(line, int) else 0

    def link_target(
        self,
        index: QModelIndex | QPersistentModelIndex,
        option: QStyleOptionViewItem,
        pos: QPoint,
    ) -> tuple[str, int] | None:
        """(absolute path, line) for a file link under the cursor - the exact
        resolution the left-click "link" hit performs, exposed for the menu."""
        lay = self.layout_for(index, option)
        if lay is None:
            return None
        local = QPointF(pos - option.rect.topLeft())
        for entry in lay.entries:
            for rect, href in entry.anchors:
                if rect.contains(local):
                    path, line = parse_file_href(href)
                    if path:
                        return self._resolve_path(path), line
        return None

    def hit_test(
        self,
        index: QModelIndex | QPersistentModelIndex,
        option: QStyleOptionViewItem,
        pos: QPoint,
    ) -> tuple[str, str] | None:
        """Hit test for a viewport-coordinate point: -> (block_id, part).

        Extends the press/hover hit set with "body": the context menu counts
        a point inside a block's body as a hit ON the block, while click and
        hover semantics deliberately ignore the plain body region.
        """
        lay = self.layout_for(index, option)
        if lay is None:
            return None
        local = pos - option.rect.topLeft()
        hit = self._hit(lay, local)
        if hit is not None:
            return hit[0].block_id, hit[1]
        for entry in lay.entries:
            if entry.body_rect is not None and entry.body_rect.contains(local):
                return entry.block_id, "body"
        return None

    @staticmethod
    def _hit(lay: _Layout, local: QPoint) -> tuple[_Entry, str] | None:
        lp = QPointF(local)
        for entry in lay.entries:
            if entry.copy_rect is not None and entry.copy_rect.contains(local):
                return entry, "copy"
            if entry.path_rect is not None and entry.path_rect.contains(local):
                return entry, "path"
            if entry.header is not None and entry.block.clickable and entry.header.contains(local):
                return entry, "header"
            for rect, _href in entry.anchors:
                if rect.contains(lp):
                    return entry, "link"
        return None

    # -- drag-text selection (driven by ChatListView's viewport filter; rows are
    # NoSelection so Qt's own machinery is off the table by design) ---------------
    def _entry_at(
        self, index: Any, option: QStyleOptionViewItem, pos: QPoint
    ) -> tuple[_Entry, QPointF] | None:
        """The body entry under ``pos`` (view coords) + the point in doc coords."""
        lay = self.layout_for(index, option)
        if lay is None:
            return None
        local = pos - option.rect.topLeft()
        for entry in lay.entries:
            if (
                entry.doc is not None
                and entry.body_rect is not None
                and entry.body_rect.contains(local)
            ):
                return entry, QPointF(
                    float(local.x() - entry.body_rect.x()), float(local.y() - entry.body_rect.y())
                )
        return None

    def begin_selection(self, index: Any, option: QStyleOptionViewItem, pos: QPoint) -> None:
        hit = self._entry_at(index, option, pos)
        if hit is None:
            self._sel = None
            return
        entry, doc_pt = hit
        if entry.doc is None:
            self._sel = None
            return
        p = _doc_pos(entry.doc, doc_pt)
        card = index.data(CardRole)
        self._sel = _Selection(str(getattr(card, "id", "")), entry.doc, p, p)

    def move_selection(self, index: Any, option: QStyleOptionViewItem, pos: QPoint) -> None:
        if self._sel is None:
            return
        lay = self.layout_for(index, option)
        if lay is None or lay.card_id != self._sel.card_id:
            return  # drag left the originating card: keep the last in-card point
        for entry in lay.entries:
            doc = entry.doc
            if doc is not None and doc is self._sel.doc and entry.body_rect is not None:
                local = pos - option.rect.topLeft()
                self._sel.b = _doc_pos(
                    doc,
                    QPointF(
                        float(local.x() - entry.body_rect.x()),
                        float(local.y() - entry.body_rect.y()),
                    ),
                )
                return

    def end_selection(self) -> str | None:
        """Release: copy the range to the clipboard (or clear a bare click).
        Returns the copied text, None when nothing was selected."""
        sel = self._sel
        if sel is None:
            return None
        lo, hi = (sel.a, sel.b) if sel.a <= sel.b else (sel.b, sel.a)
        if hi - lo <= 0:
            self._sel = None
            return None
        cur = QTextCursor(sel.doc)
        cur.setPosition(lo)
        cur.setPosition(hi, QTextCursor.MoveMode.KeepAnchor)
        text = cur.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")
        _ = QApplication.clipboard().setText(text)
        self.copied.emit(len(text))
        return text

    @staticmethod
    def _sel_rects(doc: QTextDocument, lo: int, hi: int) -> list[QRectF]:
        """Per-line highlight rects of ``doc[lo:hi]``, doc coordinates."""
        out: list[QRectF] = []
        block = doc.findBlock(lo)
        last_pos = doc.findBlock(max(lo, hi - 1)).position()
        while block.isValid() and block.position() <= last_pos:
            b_lo = max(lo, block.position())
            b_hi = min(hi, block.position() + block.length() - 1)
            if b_hi > b_lo:
                out.extend(_token_rects(doc, b_lo, b_hi - b_lo))
            block = block.next()
        return out

    # -- hover (visual only, never consumes the move event) ---------------------------
    def _update_hover(self, event: QEvent, index: Any, option: QStyleOptionViewItem) -> None:
        card = index.data(CardRole)
        new: tuple[str, str, str] | None = None
        lay = self.layout_for(index, option)
        if isinstance(card, MessageCard) and lay is not None and isinstance(event, QMouseEvent):
            local = event.position().toPoint() - option.rect.topLeft()
            hit = self._hit(lay, local)
            if hit is not None:
                new = (card.id, hit[0].block_id, hit[1])
                if hit[1] == "link":
                    lp = QPointF(local)
                    for rect, _href in hit[0].anchors:
                        if rect.contains(lp):
                            self._hover_anchor = rect
                            break
            if new is None:
                self._hover_anchor = None
        else:
            self._hover_anchor = None
        self._set_hover(new, option)

    def _set_hover(self, new: tuple[str, str, str] | None, option: QStyleOptionViewItem) -> None:
        if new == self._hover:
            return
        old_rect = self._hover_rect
        self._hover = new
        self._hover_rect = QRect(option.rect)
        widget = option.widget
        if widget is None:  # pyright: ignore[reportUnnecessaryComparison] - stubs lie; C++ side really uses nullptr
            return
        widget.setCursor(
            Qt.CursorShape.PointingHandCursor if new is not None else Qt.CursorShape.ArrowCursor
        )
        if old_rect is not None:
            widget.update(old_rect)
        widget.update(option.rect)
