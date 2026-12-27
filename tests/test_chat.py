# pyright: reportPrivateUsage=false
# pyright: reportUnannotatedClassAttribute=false
# pyright: reportUnknownLambdaType=false
# pyright: reportUnusedCallResult=false
"""Этап 3 GUI tests (offscreen): model diffs, collapse persistence, delegate
layout cache + hit testing, copy/hover, resize relayout, html helpers."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from fakes import CHILD_HISTORY, CHILD_SESSION, FakeClient, ev, long_history
from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QContextMenuEvent, QKeyEvent, QMouseEvent, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from opencode_qt import (
    BlockKind,
    ChatController,
    ChatListView,
    OpenCodeSessionStore,
    chat_delegate,
    iter_blocks,
)
from opencode_qt import store as store_mod
from opencode_qt.chat_delegate import (
    _MD_HTML_LIMIT,
    CACHE_LIMIT,
    diff_to_qthtml,
    escaped_pre,
    markdown_to_qthtml,
)
from opencode_qt.chat_model import CardRole, RevisionRole
from opencode_qt.chat_view import OLDER_PREFETCH_PX


def _mouse(
    event_type: QEvent.Type,
    pos,
    button: Qt.MouseButton = Qt.MouseButton.NoButton,
) -> QMouseEvent:
    return QMouseEvent(event_type, pos, pos, button, button, Qt.KeyboardModifier.NoModifier)


class Rig:
    def __init__(self, app: QApplication, history: list[dict[str, Any]] | None = None) -> None:
        self.app = app
        self.client = FakeClient() if history is None else FakeClient(history=history)
        self.store = OpenCodeSessionStore(self.client, directory="/proj")
        self.controller = ChatController(self.store)
        self.inserted: list[tuple[int, int]] = []
        self.removed: list[tuple[int, int]] = []
        self.changed: list[tuple[int, int]] = []
        self.model = self.controller.model
        _ = self.model.rowsInserted.connect(lambda _p, f, last: self.inserted.append((f, last)))
        _ = self.model.rowsAboutToBeRemoved.connect(
            lambda _p, f, last: self.removed.append((f, last))
        )
        _ = self.model.dataChanged.connect(
            lambda tl, br, roles=None: self.changed.append((tl.row(), br.row()))
        )
        self.controller.set_session("ses_1")
        # child widgets inside an owned container: the offscreen platform
        # re-grows *top-level* windows to the screen, children stay put
        self.window = QWidget()
        self.window.resize(720, 500)
        self.view = ChatListView(self.controller, self.window)
        self.view.setGeometry(0, 0, 720, 500)
        self.window.show()
        app.processEvents()
        # make the resize-relayout deterministic, then ignore load-time signals
        self.view.relayout_now()
        # cold-load settle (pre-existing order flake): rows first get
        # estimate-sized slots and the paint -> layoutStale -> debounced
        # touch chain heals them - but on offscreen the chain pumps
        # unreliably, freezing the view with healed visualRects yet a stale
        # indexAt grid, so click/menu hit tests miss the bottom of a card.
        # layoutChanged forces the full reflow a real desktop gets from
        # post-show resize/expose; then poll until the view is self-consistent.
        _ = self.model.layoutChanged.emit()
        for _ in range(120):  # <= ~1.2 s; usually settles on the first pass
            QTest.qWait(10)
            app.processEvents()
            if self._hit_geometry_settled():
                break
        self.load_inserted = list(self.inserted)
        self.inserted.clear()
        self.removed.clear()
        self.changed.clear()

    def _hit_geometry_settled(self) -> bool:
        """Do the view's laid-out row slots agree with the delegate's exact
        layouts for every row touching the viewport? (Off-screen rows are
        estimate-sized by the C10b design - not the hit-test path.)"""
        view = self.view
        vp_h = view.viewport().height()
        for row in range(self.model.rowCount()):
            idx = self.model.index(row)
            vr = view.visualRect(idx)
            if vr.isNull() or vr.bottom() < 0 or vr.top() >= vp_h:
                continue
            lay = view.delegate.layout_for(idx, view.item_option(idx))
            if lay is None:
                continue
            if vr.height() != lay.height + 1:
                return False
            if view.indexAt(vr.bottomLeft() + QPoint(4, -3)).row() != row:
                return False
        return True

    def option_for(self, row: int):
        return self.view.item_option(self.model.index(row))

    def row_of_block(self, block_id: str) -> int:
        for card in self.model.cards():
            if card.id == block_id:  # collapsed-card summary entry id (C20)
                return self.model.row_of(card.id)
            for bid, _block, _path in iter_blocks(card):
                if bid == block_id:
                    return self.model.row_of(card.id)
        raise KeyError(block_id)

    def entry(self, block_id: str):
        row = self.row_of_block(block_id)
        opt = self.option_for(row)
        lay = self.view.delegate.layout_for(self.model.index(row), opt)
        assert lay is not None
        for entry in lay.entries:
            if entry.block_id == block_id:
                return opt, entry
        raise KeyError(block_id)

    def click(self, block_id: str, part: str) -> bool:
        opt, entry = self.entry(block_id)
        row = self.row_of_block(block_id)
        rect = entry.copy_rect if part == "copy" else entry.header
        assert rect is not None
        pos = opt.rect.topLeft() + rect.center()
        event = _mouse(QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton)
        return self.view.delegate.editorEvent(event, self.model, opt, self.model.index(row))


@pytest.fixture()
def rig(qapp: QApplication) -> Iterator[Rig]:
    yield Rig(qapp)


# -------------------------------------------------------------------------- model
def test_load_populates_rows(rig: Rig) -> None:
    assert rig.model.rowCount() == 2
    assert rig.load_inserted == [(0, 1)]
    assert rig.changed == []
    card = rig.model.card_at(1)
    assert card is not None and card.role == "assistant"


def test_model_roles_and_revisions(rig: Rig) -> None:
    idx = rig.model.index(1)
    card = idx.data(CardRole)
    rev = idx.data(RevisionRole)
    assert card is not None and isinstance(rev, int) and rev != 0
    assert rig.model.row_of(card.id) == 1
    assert rig.model.data(rig.model.index(0), RevisionRole) != rev


def test_stream_update_touches_one_row(rig: Rig) -> None:
    rig.store._on_raw_event(
        ev(
            "e1",
            "session.step.started",
            {
                "sessionID": "ses_1",
                "agent": "build",
                "assistantMessageID": "msg_a2",
                "model": {"providerID": "p", "id": "m"},
            },
        )
    )
    rig.controller.sync_now()
    assert rig.model.rowCount() == 2  # merged into the current assistant card
    assert rig.inserted == []  # no new rows
    assert rig.changed == [(1, 1)]


def test_inbox_user_appends_tail(rig: Rig) -> None:
    rig.inserted.clear()
    rig.store._on_raw_event(
        ev(
            "e2",
            "session.inbox.enqueued",
            {
                "sessionID": "ses_1",
                "inboxID": "msg_u2",
                "item": {"type": "user", "payload": {"text": "next question"}},
            },
            created=50,
        )
    )
    rig.controller.sync_now()
    assert rig.model.rowCount() == 3
    assert rig.inserted == [(2, 2)]
    assert rig.changed == []


def test_debounce_timer_batches(rig: Rig) -> None:
    before = rig.model.rowCount()
    rig.store._on_raw_event(
        ev(
            "e3",
            "session.step.started",
            {"sessionID": "ses_1", "agent": "build", "assistantMessageID": "msg_a3", "model": {}},
        )
    )
    # no sync_now(): the debounce timer (70ms) must flush the pending row
    assert rig.changed == []
    QTest.qWait(250)
    assert rig.model.rowCount() == before
    assert rig.changed.count((1, 1)) == 1


def test_remove_tail_rows(rig: Rig) -> None:
    # feed the diff engine a rebuilt list that lost the last card
    cards = rig.model.cards()
    rig.controller._apply_diff(cards[:1], {c.id: 7 for c in cards[:1]})
    assert rig.model.rowCount() == 1
    assert rig.removed == [(1, 1)]


# ---------------------------------------------------------------- collapse state
@pytest.mark.parametrize(
    "name,default_folded",
    [("bash", True), ("web_search", False)],
    ids=["foldable-default", "expanded-default"],
)
def test_collapse_override_survives_rebuild(
    qapp: QApplication, name: str, default_folded: bool
) -> None:
    """The user's toggle must win across mapper rebuilds for both B7-folding
    tools (bash) and ordinary tools (web_search), as long as the mapper's own
    preference did not change in between (controller resets the override then
    on purpose - a freshly finished huge block re-folds)."""
    import copy as _copy

    from fakes import HISTORY

    hist = _copy.deepcopy(HISTORY)
    for part in hist[1]["content"]:
        if part.get("type") == "tool":
            part["name"] = name
    rig = Rig(qapp, history=hist)
    tool_id = "msg_a1#2"  # the tool block of the assistant card
    first = rig.controller.find_block(tool_id)
    assert first is not None and first.collapsed is default_folded
    rig.controller.toggle_collapse(tool_id)
    # (fresh lookup: the rebuild replaces BlockNode objects)
    second = rig.controller.find_block(tool_id)
    assert second is not None and second.collapsed is not default_folded
    # stream a follow-up part -> mapper rebuilds the card with default state;
    # the override must win
    rig.store._on_raw_event(
        ev(
            "e4",
            "session.text.delta",
            {
                "sessionID": "ses_1",
                "assistantMessageID": "msg_a1",
                "ordinal": 1,
                "delta": "more text",
            },
        )
    )
    rig.controller.sync_now()
    tool_again = rig.controller.find_block(tool_id)
    assert tool_again is not None and tool_again.collapsed is not default_folded
    assert rig.controller._overrides[tool_id] is not default_folded


def test_click_header_toggles_and_notifies(rig: Rig) -> None:
    tool_id = "msg_a1#2"
    rig.changed.clear()
    # the delegate consumes every press inside a card (QListView must never
    # see it - its press handling would move the current index and jump the
    # viewport to the top of a tall row)
    assert rig.click(tool_id, "header") is True
    first = rig.controller.find_block(tool_id)
    assert first is not None and first.collapsed is False  # B7: bash folds by default
    assert rig.changed, "dataChanged must fire for the toggled card"
    assert rig.click(tool_id, "header") is True
    second = rig.controller.find_block(tool_id)
    assert second is not None and second.collapsed is True


def test_nonclickable_header_is_not_hit(qapp: QApplication) -> None:
    # the compaction NOTICE keeps a header (it has a title) but is inert:
    # plain TEXT blocks lost their status-only "text [completed]" headers
    rig = Rig(qapp, history=GROUP_HISTORY)
    text_id = "msg_b1#2"  # in-card interlude: title "Compaction", clickable False
    text_block = rig.controller.find_block(text_id)
    assert text_block is not None and text_block.clickable is False
    assert text_block.title == "Compaction"
    # consumed (the view must not see any card press) but inert: no toggle
    assert rig.click(text_id, "header") is True
    again = rig.controller.find_block(text_id)
    assert again is not None and again.collapsed is False


def test_small_text_blocks_render_headerless(rig: Rig) -> None:
    """Regression (C17 preview find): TEXT blocks carry segment status since
    the first commit, and a status-only header painted "text [completed]"
    above every answer chunk - plain text must render as body only."""
    lay = rig.view.delegate.layout_for(rig.model.index(1), rig.option_for(1))
    assert lay is not None
    entry = next(x for x in lay.entries if x.block_id == "msg_a1#1")
    assert entry.header is None and entry.body_rect is not None


def test_real_click_header_toggles_and_selects_without_scroll(rig: Rig) -> None:
    """Regression (user report): a press on a header used to be consumed by
    the delegate (highlight stuck on the old row), then the row-selection it
    caused made QListView jump to the top of tall rows. Now a real mouse
    press on a header collapses/expands the block, moves the current-card
    selection onto the row, and moves NOTHING else - no Qt selection, not a
    pixel of scroll."""
    tool_id = "msg_a1#2"
    row = rig.row_of_block(tool_id)
    idx = rig.model.index(row)
    _opt, entry = rig.entry(tool_id)
    assert entry.header is not None
    pos = rig.view.visualRect(idx).topLeft() + entry.header.center()

    bar = rig.view.verticalScrollBar()
    was_bar = bar.value()
    QTest.mouseClick(
        rig.view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pos
    )
    rig.app.processEvents()
    sel = rig.view.selectionModel()
    assert sel is None or not sel.isSelected(idx), "rows must not be Qt-selectable"
    assert rig.view.currentIndex().row() == row, "the press selects the card"
    assert bar.value() == was_bar, "the press scrolls nothing"
    block = rig.controller.find_block(tool_id)
    assert block is not None and block.collapsed is False  # and toggle it (B7 default folded)


# ---------------------------------------------------------------- no selection
TALL_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20, "completed": 30},
        "content": [{"type": "text", "text": "\n".join(f"line {i}" for i in range(400))}],
    },
]


def test_click_in_tall_card_selects_and_jumps_nothing(qapp: QApplication) -> None:
    """Regression (user report): clicking a file link or body inside a card
    TALLER than the viewport let QListView scroll the current item to the top
    of the viewport - every click jumped the view. The click now selects the
    card (current-card frame) via the view's press filter with the bar
    parked: no Qt selection, and not a pixel of movement, on press nor after
    the view's follow-up passes."""
    rig = Rig(qapp, history=TALL_HISTORY)
    rig.view.setGeometry(0, 0, 720, 150)  # viewport far shorter than the card
    rig.view.relayout_now()
    qapp.processEvents()

    row = rig.model.row_of("msg_a1")
    idx = rig.model.index(row)
    bar = rig.view.verticalScrollBar()
    assert bar.maximum() > 300, "the card must be taller than the viewport"
    bar.setValue(1500)
    qapp.processEvents()

    lay = rig.view.delegate.layout_for(idx, rig.view.item_option(idx))
    assert lay is not None
    body = next(e.body_rect for e in lay.entries if e.body_rect is not None)
    # a viewport point ~80px below the top edge, inside the card's body text
    vr = rig.view.visualRect(idx)
    local_y = 80 - vr.top()  # card-local y of the viewport's 80px line
    assert body.top() < local_y < body.bottom(), "the click must land inside body text"
    pt = QPoint(body.left() + 10, 80)

    before = bar.value()
    QTest.mouseClick(
        rig.view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt
    )
    assert rig.view.currentIndex().row() == row, "a body click selects the card"
    sel = rig.view.selectionModel()
    # NoSelection keeps a selection model around (current-index bookkeeping),
    # but it must never select anything
    assert sel is None or not sel.hasSelection(), "rows must not be Qt-selectable"
    assert _settle(rig, lambda: False, timeout_ms=150) is False  # pump 150 ms
    assert bar.value() == before, "a body click must not jump the scroll"


def test_click_selects_card_on_either_button_without_scroll(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Select-on-click (user ask): a press on a card moves the current-card
    frame onto it under BOTH mouse buttons, and the view does not move a
    single pixel - neither the item-by-item re-anchor QListView applies to
    rows taller than the viewport nor any pixel drift, on the press itself
    nor in its follow-up passes. Rows stay non-Qt-selectable; the collapse
    machinery is untouched (its own tests guard the toggles)."""
    rig = Rig(qapp, history=long_history(450))
    model, view = rig.model, rig.view
    bar = view.verticalScrollBar()
    assert bar.maximum() > 0, "the window must overflow the viewport"
    monkeypatch.setattr(view, "_show_menu", lambda _menu, _gp: None)  # modal seam
    bar.setValue(bar.maximum() // 2)
    view.doItemsLayout()
    _settle(rig, lambda: True, timeout_ms=50)

    def click_at(row: int, button: Qt.MouseButton) -> None:
        vr = view.visualRect(model.index(row, 0))
        vp = view.viewport().rect()
        assert vr.top() < vp.bottom() and vr.bottom() > vp.top(), "row must be visible"
        pos = QPoint(vr.center().x(), max(vr.top(), vp.top()) + 4)
        QTest.mouseClick(view.viewport(), button, Qt.KeyboardModifier.NoModifier, pos)

    before = bar.value()
    top = view.indexAt(QPoint(24, 4)).row()
    assert top >= 0

    click_at(top + 2, Qt.MouseButton.LeftButton)
    assert view.currentIndex().row() == top + 2, "the left press selects the card"
    _settle(rig, lambda: False, timeout_ms=100)
    assert bar.value() == before, "the left press scrolls nothing"

    click_at(top + 5, Qt.MouseButton.RightButton)
    assert view.currentIndex().row() == top + 5, "the right press selects too"
    _settle(rig, lambda: False, timeout_ms=100)
    assert bar.value() == before, "the right press scrolls nothing"

    sel = view.selectionModel()
    assert sel is None or not sel.hasSelection(), "rows stay non-Qt-selectable"


# ---------------------------------------------------------- keyboard navigation (B4)
KB_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20, "completed": 30},
        "content": [{"type": "text", "text": "\n".join(f"line {i}" for i in range(300))}],
    },
    {"id": "msg_u2", "type": "user", "text": "thanks", "time": {"created": 40}},
]


def _key(
    rig: Rig,
    key: Qt.Key,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    ev = QKeyEvent(QEvent.Type.KeyPress, key, modifiers)
    rig.view.keyPressEvent(ev)
    rig.app.processEvents()
    assert ev.isAccepted(), f"key {key} was not accepted"


def test_ctrl_end_home_jump_to_list_ends(qapp: QApplication) -> None:
    rig = Rig(qapp, history=KB_HISTORY)
    bar = rig.view.verticalScrollBar()
    assert bar.maximum() > 0
    _key(rig, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    assert bar.value() == bar.maximum(), "Ctrl+End must land on the true bottom"
    assert rig.view._pinned is True, "Ctrl+End must re-pin follow-bottom (like the button)"
    last = rig.model.rowCount() - 1
    assert rig.view.currentIndex().row() == last, "the formal current item must follow the jump"
    sel = rig.view.selectionModel()
    assert sel is None or not sel.isSelected(rig.model.index(1)), "no row selection"
    _key(rig, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
    assert bar.value() == 0 and rig.view._pinned is False, "Ctrl+Home unpins and reaches top"
    assert rig.view.currentIndex().row() == 0
    _key(rig, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    assert bar.value() == bar.maximum() and rig.view._pinned is True
    assert rig.view.currentIndex().row() == last


def test_home_end_align_the_anchor_card(qapp: QApplication) -> None:
    rig = Rig(qapp, history=KB_HISTORY)
    bar = rig.view.verticalScrollBar()
    tall = rig.model.index(1)
    vp_h = rig.view.viewport().height()
    # park inside the tall card: Ctrl+End aligns its bottom, but the trailing
    # user card keeps the tall card's bottom above the viewport bottom
    _key(rig, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    vr = rig.view.visualRect(tall)
    assert vr.height() > vp_h and vr.top() < 0 and vr.bottom() < vp_h
    pre = bar.value()
    _key(rig, Qt.Key.Key_Home)
    assert bar.value() == pre + vr.top(), "Home aligns the anchor card's top with the viewport"
    assert rig.view._pinned is False, "keyboard scroll-up must release the pin"
    assert rig.view.currentIndex().row() == 1, "Home sets the current item to the anchor card"
    mid = bar.value()
    vr = rig.view.visualRect(tall)  # now aligned: top == 0
    end_target = mid + vr.bottom() + 1 - vp_h
    _key(rig, Qt.Key.Key_End)
    assert bar.value() == end_target, "End aligns the anchor card's bottom with the viewport"


# ------------------------------------------------- current-item frame (B4 follow-up)
def _paint_all_rows_image(rig: Rig) -> "Any":
    from PySide6.QtGui import QImage

    img = QImage(720, 500, QImage.Format.Format_RGB32)
    img.fill(rig.view.palette().color(rig.view.backgroundRole()))
    painter = QPainter(img)
    try:
        for row in range(rig.model.rowCount()):
            rig.view.delegate.paint(painter, rig.option_for(row), rig.model.index(row))
    finally:
        painter.end()
    return img


def _channel_gap(c1: Any, c2: Any) -> int:
    return max(abs(c1.red() - c2.red()), abs(c1.green() - c2.green()), abs(c1.blue() - c2.blue()))


def _row_top_run(img: Any, opt: Any) -> list[Any]:
    """Pixel colors along the row slot's top border line, insets clear the
    rounded corners."""
    y = opt.rect.y() + 1  # frame stroke centre sits at slot top + 1
    x0 = opt.rect.x() + 20
    x1 = opt.rect.x() + opt.rect.width() - 20
    return [img.pixelColor(x, y) for x in range(x0, x1)]


def _frac_changed(run_a: list[Any], run_b: list[Any]) -> float:
    changed = sum(1 for a, b in zip(run_a, run_b, strict=True) if _channel_gap(a, b) > 8)
    return changed / len(run_a)


def test_current_item_frame_only_on_current_row(qapp: QApplication) -> None:
    """The formal current item (B4 hotkeys) renders with a distinct accent
    frame: a solid Highlight stroke while the view holds focus, a faded dashed
    one while the current is stale (focus in the input field), and a plain
    neutral border on non-current rows. The dash PATTERN is asserted rather
    than a dimmed hue: shade gaps collapse into the neutral border on dark
    palettes, pattern gaps do not. Row 2 stays pinned at the bottom in every
    state, so all renders share geometry; the load-time queued scroll is
    drained first (Qt auto-sets current=0 while scrolling, hence clearing)."""
    from PySide6.QtGui import QPalette

    rig = Rig(qapp, history=KB_HISTORY)
    v = rig.view
    rig.app.processEvents()  # flush the load-time scroll-to-bottom singleShot
    sel_model = v.selectionModel()  # view.setCurrentIndex refuses invalid indices
    assert sel_model is not None
    sel_model.clearCurrentIndex()
    assert v.currentIndex().row() == -1, "baseline: no current item"
    last = rig.model.rowCount() - 1

    def run() -> list[Any]:
        return _row_top_run(_paint_all_rows_image(rig), rig.option_for(last))

    plain = run()
    _key(rig, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
    v.setFocus()
    rig.app.processEvents()
    assert v.hasFocus() and v.currentIndex().row() == last
    assert v.verticalScrollBar().value() == v.verticalScrollBar().maximum()
    active = run()
    frac = _frac_changed(plain, active)
    assert frac > 0.9, f"solid accent frame must cover the top edge (got {frac:.2f})"
    highlight = v.palette().color(QPalette.ColorRole.Highlight)
    mid = active[len(active) // 2]
    assert _channel_gap(mid, highlight) < 40, "active frame must be the accent color"
    v.clearFocus()
    rig.app.processEvents()
    assert not v.hasFocus() and v.currentIndex().row() == last
    inactive = run()
    frac_dash = _frac_changed(plain, inactive)
    assert 0.25 < frac_dash < 0.8, (
        f"stale frame must be dashed, not solid/plain (got {frac_dash:.2f})"
    )
    # dashes carry the same accent hue (alpha-faded), so the frame stays a
    # highlight stroke in spirit even without focus:
    on_dashes = [c for c in inactive if _channel_gap(c, plain[0]) > 30]
    assert on_dashes, "dashed frame must still paint accent-colored pixels"


# ------------------------------------------------- turn grouping (C16, GUI level)
GROUP_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20},
        "content": [
            {
                "type": "tool",
                "id": "t1",
                "name": "shell",
                "state": {"status": "completed", "input": {"command": "ls"}, "output": "ok"},
            }
        ],
    },
    {"id": "msg_i1", "type": "idle", "time": {"created": 30}},
    {"id": "msg_u2", "type": "user", "text": "again", "time": {"created": 40}},
    {
        "id": "msg_b1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "tool-calls",
        "time": {"created": 50},
        "content": [
            {"type": "text", "text": "first half"},
            {
                "type": "tool",
                "id": "t2",
                "name": "shell",
                "state": {"status": "completed", "input": {"command": "ls"}, "output": "ok"},
            },
        ],
    },
    {"id": "msg_c1", "type": "compaction", "time": {"created": 60}},
    {
        "id": "msg_b2",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 70},
        "content": [{"type": "text", "text": "second half"}],
    },
]


def test_interlude_grouping_through_store_and_model(qapp: QApplication) -> None:
    """End-to-end (store normalizes, model rows land): idle hides and closes
    the turn, compaction folds into the card, no '[idle]' row survives."""
    rig = Rig(qapp, history=GROUP_HISTORY)
    ids = [c.id for c in rig.model.cards()]
    assert ids == ["msg_u1", "msg_a1", "msg_u2", "msg_b1"], "idle row gone; turn whole"
    merged = rig.model.cards()[3]
    assert len(merged.message_ids) == 3  # b1 + compaction + b2
    titles = [b.title for b in merged.blocks if b.kind == BlockKind.NOTICE]
    assert titles == ["Compaction"], "compaction visible inside the card"


# ------------------------------------------------ activity grouping (C17, GUI)
ACTIVITY_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20},
        "content": [
            {"type": "text", "text": "plan"},
            {
                "type": "tool",
                "id": "t1",
                "name": "shell",
                "state": {"status": "completed", "input": {"command": "ls"}, "output": "o1"},
            },
            {
                "type": "tool",
                "id": "t2",
                "name": "shell",
                "state": {"status": "completed", "input": {"command": "pwd"}, "output": "o2"},
            },
            {"type": "reasoning", "text": "thinking hard about it"},
            {"type": "text", "text": "wrap"},
        ],
    },
]


def _entry_ids(rig: Rig, row: int = 1) -> list[str]:
    idx = rig.model.index(row)
    lay = rig.view.delegate.layout_for(idx, rig.option_for(row))
    assert lay is not None
    return [e.block_id for e in lay.entries]


def test_activity_group_toggle_two_levels(qapp: QApplication) -> None:
    """Collapsed group = one summary line; expanding it reveals per-tool
    headers still folded at the B7 level (two-stage folding, TUI parity)."""
    rig = Rig(qapp, history=ACTIVITY_HISTORY)
    view_entries = _entry_ids(rig)
    group_id = "msg_a1#1"
    assert group_id in view_entries, "activity group has its own header entry"
    assert not [b for b in view_entries if b.startswith(f"{group_id}/")], "children hidden"

    rig.controller.toggle_collapse(group_id)  # expand the group
    rig.controller.sync_now()
    opened = _entry_ids(rig)
    assert [b for b in opened if b.startswith(f"{group_id}/")] == [
        f"{group_id}/0",
        f"{group_id}/1",
        f"{group_id}/2",
    ], "tool/reasoning headers appear, nested under the group"

    rig.controller.toggle_collapse(f"{group_id}/0")  # unfold one shell body
    rig.controller.sync_now()
    idx = rig.model.index(1)
    lay = rig.view.delegate.layout_for(idx, rig.option_for(1))
    assert lay is not None
    bodies = {e.block_id: e.body_rect for e in lay.entries}
    assert bodies[f"{group_id}/0"] is not None, "expanded tool shows its body"
    assert bodies[f"{group_id}/1"] is None, "sibling stays B7-folded"


def test_activity_group_override_survives_rebuild(qapp: QApplication) -> None:
    rig = Rig(qapp, history=ACTIVITY_HISTORY)
    group_id = "msg_a1#1"
    assert group_id in _entry_ids(rig)
    rig.controller.toggle_collapse(group_id)  # user collapses... (it starts collapsed: open)
    rig.controller.toggle_collapse(group_id)  # ...then closes it again - override now False
    # a streamed delta rebuilds the mapper with default state: override wins
    rig.store._on_raw_event(
        ev(
            "e9",
            "session.text.delta",
            {
                "sessionID": "ses_1",
                "assistantMessageID": "msg_a1",
                "ordinal": 1,
                "delta": "appended tail",
            },
        )
    )
    rig.controller.sync_now()
    entry_ids = _entry_ids(rig)
    assert group_id in entry_ids
    assert not [b for b in entry_ids if b.startswith(f"{group_id}/")], "override keeps it collapsed"


# ------------------------------------------------------------------ copy + hover
def test_copy_icon_puts_block_text_in_clipboard(rig: Rig) -> None:
    tool_id = "msg_a1#2"
    _opt, entry = rig.entry(tool_id)
    assert entry.copy_rect is not None
    assert rig.click(tool_id, "copy") is True
    clip = QApplication.clipboard().text()
    block = rig.controller.find_block(tool_id)
    assert block is not None and clip == block.text


def test_copy_works_on_collapsed_block(rig: Rig) -> None:
    reason_id = "msg_a1#0"
    _opt, entry = rig.entry(reason_id)
    assert entry.copy_rect is not None  # copyable even while collapsed
    reason = rig.controller.find_block(reason_id)
    assert reason is not None and reason.collapsed is True
    assert rig.click(reason_id, "copy") is True
    block = rig.controller.find_block(reason_id)
    assert block is not None and QApplication.clipboard().text() == block.text


def test_hover_sets_pointing_cursor(rig: Rig) -> None:
    tool_id = "msg_a1#2"
    opt, entry = rig.entry(tool_id)
    assert entry.header is not None
    row = rig.row_of_block(tool_id)
    pos = opt.rect.topLeft() + entry.header.center()
    move = _mouse(QEvent.Type.MouseMove, pos)
    rig.view.delegate.editorEvent(move, rig.model, opt, rig.model.index(row))
    assert rig.view.delegate._hover == ("msg_a1", tool_id, "header")
    assert rig.view.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    # move far below all content -> hover cleared, cursor back to arrow
    br = opt.rect.bottomRight()
    far = _mouse(QEvent.Type.MouseMove, QPoint(br.x() + 50, br.y() + 500))
    rig.view.delegate.editorEvent(far, rig.model, opt, rig.model.index(row))
    assert rig.view.delegate._hover is None
    assert rig.view.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor


def test_hit_test_public_api(rig: Rig) -> None:
    tool_id = "msg_a1#2"
    opt, entry = rig.entry(tool_id)
    assert entry.header is not None
    row = rig.row_of_block(tool_id)
    idx = rig.model.index(row)
    pos = opt.rect.topLeft() + entry.header.center()
    assert rig.view.delegate.hit_test(idx, opt, pos) == (tool_id, "header")
    tl = opt.rect.topLeft()
    assert rig.view.delegate.hit_test(idx, opt, QPoint(tl.x() - 10, tl.y() - 10)) is None


# ------------------------------------------------------------------- paint/cache
def test_size_hint_cached(rig: Rig) -> None:
    idx = rig.model.index(1)
    opt = rig.option_for(1)
    delegate = rig.view.delegate
    first = delegate.sizeHint(opt, idx)
    assert first.height() > 50
    n_before = len(delegate._cache)
    again = delegate.sizeHint(opt, idx)
    assert again == first
    assert len(delegate._cache) == n_before


def test_paint_all_rows_without_errors(rig: Rig) -> None:
    pixmap = QPixmap(rig.view.viewport().size())
    painter = QPainter(pixmap)
    try:
        for row in range(rig.model.rowCount()):
            rig.view.delegate.paint(painter, rig.option_for(row), rig.model.index(row))
    finally:
        painter.end()
    assert not pixmap.isNull()


def test_resize_relayouts_with_new_width(rig: Rig) -> None:
    # long wrapped text so the narrower width really costs extra height
    rig.store._on_raw_event(
        ev(
            "e5",
            "session.text.delta",
            {
                "sessionID": "ses_1",
                "assistantMessageID": "msg_a1",
                "ordinal": 1,
                "delta": "lorem ipsum dolor sit amet " * 20,
            },
        )
    )
    rig.controller.sync_now()
    idx = rig.model.index(1)
    delegate = rig.view.delegate
    wide = delegate.sizeHint(rig.option_for(1), idx)
    rig.view.resize(420, 500)
    rig.app.processEvents()
    QTest.qWait(300)  # 120ms debounce + margin
    assert rig.view.viewport().width() <= 420
    widths = {key[2] for key in delegate._cache}
    assert all(w <= 420 for w in widths), f"stale widths in cache: {widths}"
    narrow = delegate.sizeHint(rig.option_for(1), idx)
    assert narrow.height() > wide.height()


# --------------------------------------------------------------------- html helpers
def test_markdown_to_qthtml_inlines_colors() -> None:
    html = markdown_to_qthtml("```python\nx = 1  # comment\n```")
    assert "<font color=" in html
    assert "<span" not in html
    assert "font-family:monospace" in html


def test_markdown_plain_text_passthrough() -> None:
    html = markdown_to_qthtml("just **bold** words")
    assert "<strong>bold</strong>" in html


def test_diff_html_colors_lines() -> None:
    html = diff_to_qthtml("+added\n-removed\n@@ hunk @@\n context")
    assert "#1a7f37" in html and "#cf222e" in html and "#8250df" in html
    assert "<pre" in html


# ------------------------------------------------------------------ subagent blocks
def test_subagent_children_render_and_collapse(qapp: QApplication) -> None:
    client = FakeClient(
        history=[
            {
                "id": "msg_a9",
                "type": "assistant",
                "agent": "build",
                "finish": "stop",
                "time": {"created": 40},
                "content": [
                    {
                        "type": "tool",
                        "id": "call_t1",
                        "name": "task",
                        "executed": True,
                        "state": {
                            "status": "completed",
                            "input": {"prompt": "search"},
                            "content": [{"type": "text", "text": "done"}],
                            "metadata": {},
                        },
                    }
                ],
            },
        ],
        child_sessions={"ses_1": [CHILD_SESSION]},
        child_histories={"ses_c1": CHILD_HISTORY},
    )
    store = OpenCodeSessionStore(client, directory="/proj")
    controller = ChatController(store)
    controller.set_session("ses_1")
    window = QWidget()
    window.resize(720, 500)
    view = ChatListView(controller, window)
    view.setGeometry(0, 0, 720, 500)
    window.show()
    qapp.processEvents()
    try:
        card = controller.model.card_at(0)
        assert card is not None
        sub_blocks = [b for b in card.blocks if b.kind is BlockKind.SUBAGENT]
        assert len(sub_blocks) == 1, "task tool must gain a SUBAGENT block"
        sub_id = next(bid for bid, b, _ in iter_blocks(card) if b.kind is BlockKind.SUBAGENT)

        idx = controller.model.index(0)
        opt = view.item_option(idx)
        lay_open = view.delegate.layout_for(idx, opt)
        assert lay_open is not None
        ids_open = [e.block_id for e in lay_open.entries]
        assert any(cid.startswith(sub_id) for cid in ids_open), (
            "child blocks must render under the subagent header"
        )

        assert controller.toggle_collapse(sub_id) is None  # fire and forget
        lay_shut = view.delegate.layout_for(
            controller.model.index(0), view.item_option(controller.model.index(0))
        )
        assert lay_shut is not None
        ids_shut = [e.block_id for e in lay_shut.entries]
        assert not any(cid.startswith(sub_id + "/") for cid in ids_shut), (
            "collapsing SUBAGENT must skip the whole child subtree"
        )
        assert sub_id in ids_shut
    finally:
        window.deleteLater()
        _ = qapp.processEvents()


# ---------------------------------------------------------------- body rendering
def test_body_pixels_actually_painted(rig: Rig) -> None:
    """Regression: drawContents(painter, rect) silently clips instead of
    positioning, which made every block body invisible."""
    from PySide6.QtGui import QImage, QPainter

    # the bash body folds by default (ROADMAP B7): expand first, then verify
    # the expanded body really paints pixels
    _ = rig.controller.toggle_collapse("msg_a1#2")
    rig.controller.sync_now()
    img = QImage(720, 500, QImage.Format.Format_RGB32)
    img.fill(rig.view.palette().color(rig.view.backgroundRole()))
    painter = QPainter(img)
    try:
        for row in range(rig.model.rowCount()):
            rig.view.delegate.paint(painter, rig.option_for(row), rig.model.index(row))
    finally:
        painter.end()
    # the tool body of msg_a1#2 must contain white text inside its body_rect
    opt2, entry = rig.entry("msg_a1#2")
    assert entry.body_rect is not None and entry.doc is not None
    # copy borrowed C++ rect values into plain ints before using them later
    bx, by = entry.body_rect.x(), entry.body_rect.y()
    bw, bh = entry.body_rect.width(), entry.body_rect.height()
    ox, oy = opt2.rect.x(), opt2.rect.y()
    bright = sum(
        1
        for y in range(by + oy, by + oy + bh)
        for x in range(bx + ox, bx + ox + bw)
        if (img.pixel(x, y) & 0xFFFFFF) > 0x9A9A9A
    )
    assert bright > 50, "block body rendered no visible text"


# ---------------------------------------------------------------- role cues (B8)
def test_role_reaches_layout_and_fills_differ(rig: Rig) -> None:
    """ROADMAP B8: card role must reach the cached layout, and both roles
    must have a fill (assistant used to paint None = viewport-transparent)."""
    from opencode_qt.cards import MessageCard
    from opencode_qt.chat_delegate import RecursiveCardDelegate as D

    for row, expected in ((0, "user"), (1, "assistant")):
        lay = rig.view.delegate.layout_for(rig.model.index(row), rig.option_for(row))
        assert lay is not None and lay.role == expected
    opt = rig.option_for(1)
    u = D._card_fill(MessageCard(id="u", role="user"), opt)
    a = D._card_fill(MessageCard(id="a", role="assistant"), opt)
    assert u is not None and a is not None
    assert u.getRgb() != a.getRgb(), "user/assistant fills must be distinguishable"


def test_accent_stripe_distinguishes_roles_in_pixels(rig: Rig) -> None:
    """ROADMAP B8 acceptance: the 3px left stripe is role-colored - blue for
    user, neutral for assistant - sampled from an actual painted card."""
    from PySide6.QtGui import QImage, QPainter

    img = QImage(720, 500, QImage.Format.Format_RGB32)
    img.fill(rig.view.palette().color(rig.view.backgroundRole()))
    painter = QPainter(img)
    try:
        for row in range(rig.model.rowCount()):
            rig.view.delegate.paint(painter, rig.option_for(row), rig.model.index(row))
    finally:
        painter.end()

    def stripe(row: int) -> tuple[int, int, int]:
        opt = rig.option_for(row)
        c = img.pixel(opt.rect.x() + 4, opt.rect.y() + max(8, opt.rect.height() // 2))
        return ((c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF)

    u = stripe(0)
    a = stripe(1)
    assert u[2] - u[0] > 30, f"user stripe should be blue-accented, got {u}"
    assert abs(a[2] - a[0]) < 25, f"assistant stripe should be neutral, got {a}"
    assert u != a, "the two roles sampled identically"


def test_head_badge_painted_once_not_ghosted(rig: Rig) -> None:
    """Regression (user report): the head was first painted fully bold, then
    the tail again unbolded - doubling every non-badge glyph. Guard: the only
    accent-colored (blue) ink on the user card's head line is the badge, so
    its rightmost blue pixel must sit at the badge's bold advance, not at the
    end of the dimmed tail."""
    from PySide6.QtGui import QFont, QFontMetrics, QImage, QPainter

    lay = rig.view.delegate.layout_for(rig.model.index(0), rig.option_for(0))
    assert lay is not None and lay.role == "user"
    img = QImage(720, 500, QImage.Format.Format_RGB32)
    img.fill(rig.view.palette().color(rig.view.backgroundRole()))
    painter = QPainter(img)
    rig.view.delegate.paint(painter, rig.option_for(0), rig.model.index(0))
    painter.end()

    opt = rig.option_for(0)
    assert rig.view.delegate._small is not None  # _ensure_fonts ran during painting
    head_font = QFont(rig.view.delegate._small)
    head_font.setBold(True)
    badge_w = QFontMetrics(head_font).horizontalAdvance("user")
    y0 = opt.rect.y() + lay.head_rect.top()
    x_left = opt.rect.x() + lay.head_rect.left()
    blues = [
        x
        for y in range(y0 + 1, y0 + lay.head_rect.height())
        for x in range(x_left, x_left + lay.head_rect.width())
        if (c := img.pixel(x, y)) and ((c & 0xFF) - ((c >> 16) & 0xFF)) > 40
    ]
    assert blues, "role badge was not painted in the accent color"
    assert min(blues) <= x_left + 3, "badge must start at the head's left edge"
    assert max(blues) - x_left <= badge_w + 6, (
        f"accent ink extends past the badge (ghosted bold tail?): "
        f"max={max(blues) - x_left}, badge={badge_w}"
    )


def test_dark_and_light_helper_variants() -> None:
    light = markdown_to_qthtml("```python\nx = 1\n```")
    dark = markdown_to_qthtml("```python\nx = 1\n```", dark=True)
    assert "#f8f8f8" in light and "#202020" not in light
    assert "#202020" in dark and "#f8f8f8" not in dark
    dark_diff = diff_to_qthtml("+a\n ctx", dark=True)
    assert "#3fb950" in dark_diff
    assert "#1a7f37" in diff_to_qthtml("+a\n ctx")


def test_pre_bodies_wrap_instead_of_clipping() -> None:
    """Regression: plain <pre> in Qt rich text never wraps, so long
    single-line reasoning/tool payloads were cut at the card edge."""
    from PySide6.QtGui import QTextDocument

    doc = QTextDocument()
    doc.setDocumentMargin(0)
    doc.setHtml(escaped_pre("WORD " * 80))
    doc.setTextWidth(300)
    assert doc.size().height() > 3 * doc.defaultFont().pointSize() * 3
    assert "white-space:pre-wrap" in markdown_to_qthtml("```py\ncode\n```")
    assert "white-space:pre-wrap" in diff_to_qthtml("+x")


# ---------------------------------------------------------------- path links (5.3)
FILE_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_fu", "type": "user", "text": "fix it", "time": {"created": 10}},
    {
        "id": "msg_fa",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "strata", "id": "fake-model"},
        "finish": "stop",
        "time": {"created": 20},
        "content": [
            {
                "type": "text",
                "text": "the fix in src/app.py:12 matters and https://ex.com/x.py stays plain",
            },
            {
                "type": "tool",
                "id": "call_edit",
                "name": "edit",
                "executed": True,
                "state": {
                    "status": "completed",
                    "input": {
                        "path": "src/app.py",
                        "diff": "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new\n",
                    },
                    "content": [{"type": "text", "text": "applied"}],
                    "metadata": {},
                },
            },
        ],
    },
]


def _block_id_by_kind(rig: Rig, kind: BlockKind, contains: str = "") -> str:
    for card in rig.model.cards():
        for bid, block, _p in iter_blocks(card):
            if block.kind is kind and (not contains or contains in (block.text or "")):
                return bid
    raise KeyError(f"no {kind} block")


def _file_rig(qapp: QApplication) -> Rig:
    rig = Rig(qapp, history=FILE_HISTORY)
    rig.view.set_base_dir("/proj")  # session directory for relative paths
    return rig


def _click_rect(rig: Rig, bid: str, rect: QRectF | QRect) -> bool:
    opt, _entry = rig.entry(bid)
    center = rect.center()
    pos = opt.rect.topLeft() + QPoint(int(center.x()), int(center.y()))
    event = _mouse(QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton)
    return rig.view.delegate.editorEvent(
        event, rig.model, opt, rig.model.index(rig.row_of_block(bid))
    )


def test_linkify_helpers() -> None:
    from opencode_qt.cards import parse_file_href
    from opencode_qt.chat_delegate import linkify_paths

    html, pairs = linkify_paths("edit src/app.py:42 ok", "/srv", "#123456")
    assert pairs == [("src/app.py:42", "file:///srv/src/app.py?start=42&end=42")]
    assert '<a href="file:///srv/src/app.py?start=42&end=42"' in html
    # URLs are never mistaken for paths; existing anchors are left alone
    html2, pairs2 = linkify_paths("go https://ex.com/x.py and <a href='x'>a/b.py</a>", "/s", "#0")
    assert pairs2 == [] and "<a href='x'>a/b.py</a>" in html2
    # no base dir -> no linkification at all
    assert linkify_paths("src/app.py", None, "#0") == ("src/app.py", [])
    assert parse_file_href("file:///a/b%20c.py?start=7&end=7") == ("/a/b c.py", 7)
    assert parse_file_href("file:///plain") == ("/plain", 0)


def test_text_anchor_click_emits_file_requested(qapp: QApplication) -> None:
    rig = _file_rig(qapp)
    bid = _block_id_by_kind(rig, BlockKind.TEXT, "src/app.py")
    _opt, entry = rig.entry(bid)
    assert entry.anchors, "expected a clickable path anchor in TEXT body"
    calls: list[tuple[str, int]] = []
    _ = rig.view.delegate.fileRequested.connect(lambda pth, ln: calls.append((pth, ln)))
    assert _click_rect(rig, bid, entry.anchors[0][0])
    assert calls == [("/proj/src/app.py", 12)]
    # the URL token must NOT be linkified
    assert not any("ex.com" in href for _r, href in entry.anchors)


def test_header_path_chip_click_opens_without_toggling(qapp: QApplication) -> None:
    rig = _file_rig(qapp)
    bid = _block_id_by_kind(rig, BlockKind.TOOL)
    _opt, entry = rig.entry(bid)
    assert entry.path_rect is not None, "TOOL header path should be clickable"
    calls: list[tuple[str, int]] = []
    _ = rig.view.delegate.fileRequested.connect(lambda pth, ln: calls.append((pth, ln)))
    assert _click_rect(rig, bid, entry.path_rect)
    assert calls == [("/proj/src/app.py", 0)]
    # collapse state must not change on a path click
    _opt2, entry2 = rig.entry(bid)
    assert entry2.block.collapsed == entry.block.collapsed
    # a DIFF header carries the same clickable path
    dbid = _block_id_by_kind(rig, BlockKind.DIFF)
    _o, dentry = rig.entry(dbid)
    assert dentry.path_rect is not None
    calls.clear()
    assert _click_rect(rig, dbid, dentry.path_rect)
    assert calls == [("/proj/src/app.py", 0)]


def test_header_toggle_still_works_with_path_link(qapp: QApplication) -> None:
    rig = _file_rig(qapp)
    bid = _block_id_by_kind(rig, BlockKind.DIFF)  # large-ish diff: collapsible
    toggled: list[str] = []
    rig.view.delegate.set_on_toggle(lambda b: toggled.append(b))
    _opt, entry = rig.entry(bid)
    assert entry.header is not None and entry.path_rect is not None
    header = entry.header
    left = header.left() + 4  # marker area, well before the path text
    opt, _e = rig.entry(bid)
    pos = opt.rect.topLeft() + QPoint(left, header.center().y())
    event = _mouse(QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton)
    assert rig.view.delegate.editorEvent(
        event, rig.model, opt, rig.model.index(rig.row_of_block(bid))
    )  # consumed: card presses never reach the view (no current-index jump)
    assert toggled == [bid]


def test_no_base_dir_means_no_text_links_but_header_chip_keeps_raw(qapp: QApplication) -> None:
    rig = Rig(qapp, history=FILE_HISTORY)  # no set_base_dir call
    bid = _block_id_by_kind(rig, BlockKind.TEXT, "src/app.py")
    _opt, entry = rig.entry(bid)
    assert entry.anchors == []
    tbid = _block_id_by_kind(rig, BlockKind.TOOL)
    _o, tool = rig.entry(tbid)
    assert tool.path_rect is not None
    calls: list[tuple[str, int]] = []
    _ = rig.view.delegate.fileRequested.connect(lambda pth, ln: calls.append((pth, ln)))
    assert _click_rect(rig, tbid, tool.path_rect)
    assert calls == [("src/app.py", 0)]  # unresolved without a base dir


def test_hover_shows_hand_over_link_and_path(qapp: QApplication) -> None:
    rig = _file_rig(qapp)
    bid = _block_id_by_kind(rig, BlockKind.TEXT, "src/app.py")
    opt, entry = rig.entry(bid)
    row = rig.row_of_block(bid)
    idx = rig.model.index(row)

    center = entry.anchors[0][0].center()
    pos = opt.rect.topLeft() + QPoint(int(center.x()), int(center.y()))
    _ = rig.view.delegate.editorEvent(_mouse(QEvent.Type.MouseMove, pos), rig.model, opt, idx)
    assert rig.view.delegate._hover is not None
    assert rig.view.delegate._hover[2] == "link"
    assert rig.view.delegate._hover_anchor is not None

    tbid = _block_id_by_kind(rig, BlockKind.TOOL)
    topt, tool = rig.entry(tbid)
    assert tool.path_rect is not None
    ppos = topt.rect.topLeft() + tool.path_rect.center()
    _ = rig.view.delegate.editorEvent(
        _mouse(QEvent.Type.MouseMove, ppos),
        rig.model,
        topt,
        rig.model.index(rig.row_of_block(tbid)),
    )
    assert rig.view.delegate._hover is not None
    assert rig.view.delegate._hover[2] == "path"


# ------------------------------------------------------ attachment chips (5.4)
ATTACH_HISTORY: list[dict[str, Any]] = [
    {
        "id": "msg_au",
        "type": "user",
        "text": "context please",
        "time": {"created": 5},
        "files": [
            {"uri": "file:///srv/src/mod.py?start=8&end=9", "name": "mod.py"},
            {"uri": "data:text/plain;base64,QkFELURFQlVH", "name": "diagnostics.txt"},
        ],
    }
]


def _attach_chips(rig: Rig) -> list[tuple[str, Any]]:
    chips = []
    for card in rig.model.cards():
        for bid, block, _p in iter_blocks(card):
            if block.kind is BlockKind.ATTACH:
                chips.append((bid, block))
    return chips


def test_user_attachment_chip_click(qapp: QApplication) -> None:
    rig = Rig(qapp, history=ATTACH_HISTORY)
    chips = _attach_chips(rig)
    assert len(chips) == 2
    calls: list[tuple[str, int]] = []
    _ = rig.view.delegate.fileRequested.connect(lambda pth, ln: calls.append((pth, ln)))

    bid, block = chips[0]
    assert block.refs["abs"] == "/srv/src/mod.py" and block.refs["line"] == 8
    _opt, entry = rig.entry(bid)
    assert entry.path_rect is not None  # file:// chip paints its name as a link
    assert _click_rect(rig, bid, entry.path_rect)
    assert calls == [("/srv/src/mod.py", 8)]

    bid2, block2 = chips[1]
    opt2, entry2 = rig.entry(bid2)
    assert entry2.path_rect is None  # data: chip stays plain text
    assert block2.refs == {}
    row2 = rig.row_of_block(bid2)
    pos = opt2.rect.topLeft() + opt2.rect.bottomLeft() + QPoint(30, -5)
    consumed = rig.view.delegate.editorEvent(
        _mouse(QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton),
        rig.model,
        opt2,
        rig.model.index(row2),
    )
    assert consumed  # press is swallowed so the view never jumps...
    # ...but a plain chip does nothing: no path_rect, no refs (asserted above)
    assert calls == [("/srv/src/mod.py", 8)]


def test_anchor_outside_first_block_is_clickable(qapp: QApplication) -> None:
    """Regression (segfault): block.layout() lineForTextPosition is BLOCK-relative;
    tokens in the 2nd+ block/paragraph used to hit invalid QTextLine objects."""
    history: list[dict[str, Any]] = [
        {
            "id": "msg_multi",
            "type": "assistant",
            "agent": "build",
            "model": {"providerID": "p", "id": "m"},
            "finish": "stop",
            "time": {"created": 30},
            "content": [
                {
                    "type": "text",
                    "text": "first paragraph about alpha.txt here\n\n"
                    "second paragraph mentions src/deep.py:7 deep down",
                },
                {
                    "type": "tool",
                    "id": "call_grep",
                    "name": "grep",
                    "executed": True,
                    "state": {
                        "status": "completed",
                        "input": {"pattern": "x"},
                        "content": [
                            {"type": "text", "text": "no match for alpha\nbeta.rs:3 matched"}
                        ],
                        "metadata": {},
                    },
                },
            ],
        }
    ]
    rig = Rig(qapp, history=history)
    rig.view.set_base_dir("/proj")
    calls: list[tuple[str, int]] = []
    _ = rig.view.delegate.fileRequested.connect(lambda pth, ln: calls.append((pth, ln)))

    tbid = _block_id_by_kind(rig, BlockKind.TEXT, "src/deep.py")
    _opt, entry = rig.entry(tbid)
    assert any(h.endswith("src/deep.py?start=7&end=7") for _r, h in entry.anchors)
    anchor = next((r, h) for r, h in entry.anchors if h.endswith("deep.py?start=7&end=7"))
    assert _click_rect(rig, tbid, anchor[0])
    assert calls == [("/proj/src/deep.py", 7)]

    gbid = _block_id_by_kind(rig, BlockKind.TOOL, "beta.rs")
    # the grep tool folds by default (ROADMAP B7): expand so its output lines
    # (2nd+ block) become layout-able/clickable
    _ = rig.controller.toggle_collapse(gbid)
    rig.controller.sync_now()
    _o, gentry = rig.entry(gbid)
    assert gentry.anchors, "grep output lines (2nd pre block) must be linkified too"
    target = next((r, h) for r, h in gentry.anchors if h.endswith("beta.rs?start=3&end=3"))
    assert _click_rect(rig, gbid, target[0])
    assert calls[-1] == ("/proj/beta.rs", 3)


def test_oversized_card_is_capped_and_following_rows_survive(qapp: QApplication) -> None:
    """Regression: cards taller than QListView's 32767px qint16 row clamp used
    to get clamped view rects while the delegate painted the full height -
    highlights/clicks desynchronized for that row and everything below it."""
    from PySide6.QtWidgets import QVBoxLayout, QWidget

    from opencode_qt.chat_delegate import MAX_LAY_HEIGHT

    parts = [{"type": "text", "text": "x" * 7900} for _ in range(25)]  # ~1700px each
    history: list[dict[str, Any]] = [
        {
            "id": "msg_fat",
            "type": "assistant",
            "agent": "build",
            "model": {"providerID": "p", "id": "m"},
            "finish": "stop",
            "time": {"created": 10},
            "content": parts,
        },
        {
            "id": "msg_after",
            "type": "assistant",
            "agent": "build",
            "model": {"providerID": "p", "id": "m"},
            "finish": "stop",
            "time": {"created": 20},
            "content": [
                {
                    "type": "tool",
                    "id": "t1",
                    "name": "grep",
                    "executed": True,
                    "state": {
                        "status": "completed",
                        "input": {},
                        "content": [{"type": "text", "text": "after card"}],
                        "metadata": {},
                    },
                }
            ],
        },
    ]
    history.insert(
        1, {"id": "msg_sep", "type": "user", "text": "separator card", "time": {"created": 15}}
    )
    rig = Rig(qapp, history=history)
    rig.view.show()
    top = QWidget()
    top.resize(700, 600)
    QVBoxLayout(top).addWidget(rig.view)
    top.show()
    qapp.processEvents()
    rig.view.relayout_now()
    qapp.processEvents()

    fat_row = rig.row_of_block("msg_fat#0")
    idx = rig.model.index(fat_row)
    opt = rig.view.item_option(idx)
    lay = rig.view.delegate.layout_for(idx, opt)
    assert lay is not None
    hint = rig.view.delegate.sizeHint(opt, idx)
    assert lay.height >= MAX_LAY_HEIGHT, "fixture must actually exceed the clamp"
    assert hint.height() < 32768, "sizeHint must never reach the qint16 clamp"
    assert lay.entries[-1].block.kind is BlockKind.NOTICE  # truncation notice
    vr = rig.view.visualRect(idx)
    assert vr.height() == hint.height()  # view kept the full (capped) height

    after_row = rig.row_of_block("msg_after#0")
    aidx = rig.model.index(after_row)
    aopt = rig.view.item_option(aidx)
    alay = rig.view.delegate.layout_for(aidx, aopt)
    assert alay is not None
    assert rig.view.visualRect(aidx).height() == alay.height + 1
    # the row after the monster must still toggle on its header
    hdr = next(e.header for e in alay.entries if e.header and e.block.clickable)
    pos = rig.view.visualRect(aidx).topLeft() + QPoint(hdr.left() + 8, hdr.center().y())
    opt2 = rig.view.item_option(aidx)
    toggled: list[str] = []
    rig.view.delegate.set_on_toggle(lambda b: toggled.append(b))
    consumed = rig.view.delegate.editorEvent(
        _mouse(QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton),
        rig.model,
        opt2,
        aidx,
    )
    assert consumed  # every card press is consumed (no view jump)
    assert toggled, "header click below the monster card must still toggle"


def test_streamed_giant_block_auto_folds_when_finished(rig: Rig) -> None:
    """Regression (live user report): the collapse default was pinned at a
    block's first sight - a block that streamed in unfolded kept its
    unfolded default forever, so finished monster cards stayed huge until
    app restart. Now a change in the mapper's own preference re-asserts the
    default; explicit user toggles still win while the mapper's mind stands."""
    from opencode_qt.cards import TEXT_COLLAPSE_CHARS

    base = {"sessionID": "ses_1", "assistantMessageID": "msg_live", "ordinal": 0}
    rig.store._on_raw_event(ev("s1", "session.text.started", base))
    big = "x" * (TEXT_COLLAPSE_CHARS + 50)
    rig.store._on_raw_event(ev("s2", "session.text.delta", {**base, "delta": big}))
    rig.controller.sync_now()

    def target_bid() -> str:
        for card in rig.model.cards():
            for bid, block, _p in iter_blocks(card):
                if block.kind == BlockKind.TEXT and len(block.text or "") > TEXT_COLLAPSE_CHARS:
                    return bid
        raise AssertionError("streamed text block not found")

    bid = target_bid()
    live = rig.controller.find_block(bid)
    assert live is not None and not live.collapsed  # streaming: must stay visible

    rig.store._on_raw_event(ev("s3", "session.text.ended", base))
    rig.controller.sync_now()
    done = rig.controller.find_block(bid)
    assert done is not None and done.collapsed, "finished monster must auto-fold"

    # user re-expand survives subsequent rebuilds while the mapper's mind stands
    rig.controller.set_collapsed(bid, False)
    rig.controller.sync_now()
    again = rig.controller.find_block(bid)
    assert again is not None and not again.collapsed


def test_streaming_row_growth_updates_rect(qapp: QApplication) -> None:
    """Regression (user report: frame/selection shorter than the card's text,
    gap growing with item height): a card that grows inside its existing row
    (streaming deltas, no rowsInserted) keeps re-emitting dataChanged - but
    QListView only re-queries row sizeHints (DetectSizes) when the emitted
    roles fall in that branch. DisplayRole/SizeHintRole do NOT, so the row
    rect froze at the insert-time height while the delegate painted more and
    more content below the stale frame."""
    rig = Rig(qapp)
    # grow the existing assistant card (msg_a1) in place - exactly what a
    # streaming turn does to the tail row: deltas, no insertions
    base = {"sessionID": "ses_1", "assistantMessageID": "msg_a1", "ordinal": 9}
    row = next(
        (
            r
            for r in range(rig.model.rowCount())
            if (c := rig.model.card_at(r)) and c.id == "msg_a1"
        ),
        -1,
    )
    assert row >= 0, "assistant card row missing"
    idx = rig.model.index(row)
    rig.app.processEvents()
    h0 = rig.view.visualRect(idx).height()

    # grow ONLY this card's content - no model insertions at all
    # (keep the new text under TEXT_COLLAPSE_CHARS so it stays unfolded)
    for i in range(30):
        rig.store._on_raw_event(
            ev(f"d{i}", "session.text.delta", {**base, "delta": (f"word {i} " * 40)})
        )
    rig.controller.sync_now()
    for _ in range(6):
        rig.app.processEvents()
        QTest.qWait(20)

    opt = rig.view.item_option(idx)
    lay = rig.view.delegate.layout_for(idx, opt)
    assert lay is not None
    h_new = rig.view.visualRect(idx).height()
    assert h_new > h0, "row height never followed the streaming growth"
    assert h_new == lay.height + 1, f"stale row rect: view={h_new} delegate={lay.height + 1}"


def test_single_canonical_layout_regardless_of_option_width(rig: Rig) -> None:
    """Regression (user report: frame/selection shorter than painted text by a
    margin that grows with card height): QListView feeds the delegate three
    different rect widths - viewport width for sizeHint and mouse events,
    but viewport-2*spacing for paintEvent. Each width wrapped text
    differently, so the row was MEASURED with one layout variant, PAINTED
    with another and CLICK-MAPPED with a third. The delegate now canonicalizes
    its layout width, so every call site shares one layout object."""
    from PySide6.QtWidgets import QStyleOptionViewItem

    row = rig.row_of_block("msg_a1#2")
    idx = rig.model.index(row)
    base = rig.view.item_option(idx)

    def opt_w(w: int) -> QStyleOptionViewItem:
        o = QStyleOptionViewItem(base)
        o.rect = QRect(0, 0, w, 100)
        return o

    vp = rig.view.viewport().width()
    wide = rig.view.delegate.layout_for(idx, opt_w(vp + 40))
    exact = rig.view.delegate.layout_for(idx, opt_w(vp))
    painted = rig.view.delegate.layout_for(idx, opt_w(vp - 2 * rig.view.spacing()))
    assert wide is exact is painted, "width variants must collapse to one layout"
    assert rig.view.delegate.sizeHint(opt_w(vp + 40), idx).height() == (
        rig.view.delegate.sizeHint(opt_w(vp - 2 * rig.view.spacing()), idx).height()
    ), "measured row height must not depend on the option width"


# ------------------------------------------------- wrapped file-path anchors
WRAP_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20, "completed": 30},
        "content": [
            {
                "type": "text",
                "text": "See docs/super-long-directory/"
                + "nested_" * 14
                + "final_folder/module_file.py:42 for the context.",
            }
        ],
    },
]


def test_wrapped_path_anchor_covers_every_visual_line(qapp: QApplication) -> None:
    """Regression (user report: "clicks on files do not always map"): a long
    path that the document layout wraps across several visual lines used to
    get ONE anchor rect covering only its first line - clicks on the wrapped
    tail hit nothing. Every line the token spans must be clickable."""
    rig = Rig(qapp, history=WRAP_HISTORY)
    rig.view.set_base_dir("/proj")
    # narrow view: the long path must wrap across 2+ lines
    rig.view.resize(300, 500)
    rig.view.relayout_now()
    qapp.processEvents()

    row = rig.model.row_of("msg_a1")
    idx = rig.model.index(row)
    opt = rig.option_for(row)
    lay = rig.view.delegate.layout_for(idx, opt)
    assert lay is not None
    hrefs = [href for entry in lay.entries for _r, href in entry.anchors]
    assert hrefs, "path token must still be linkified"
    # the wrapped token yields several rects all pointing at the same href
    same = [r for entry in lay.entries for r, h in entry.anchors if h == hrefs[0]]
    assert len(same) >= 2, f"wrapped token must expose one rect per line, got {same}"

    # clicking each fragment resolves the SAME file (QTest through the view)
    from PySide6.QtCore import QPoint

    opened: list[tuple[str, int]] = []
    _conn = rig.view.delegate.fileRequested.connect(lambda p, ln: opened.append((p, ln)))
    try:
        vr = rig.view.visualRect(idx)
        for i, rect in enumerate(same):
            opened.clear()
            pt = vr.topLeft() + QPoint(int(rect.center().x()), int(rect.center().y()))
            QTest.mouseClick(
                rig.view.viewport(),
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
                pt,
            )
            qapp.processEvents()
            assert opened, f"click on fragment {i} ({rect.toRect()}) must open the file"
            assert opened[0] == (
                "/proj/docs/super-long-directory/" + "nested_" * 14 + "final_folder/module_file.py",
                42,
            )
    finally:
        rig.view.delegate.fileRequested.disconnect(_conn)


# ------------------------------------------------ tool-family rendering (C18)
def test_diff_word_level_emphasis_and_index_headers() -> None:
    """Paired -/+ lines: only the really changed words go bold+emph; the
    equal prefix stays dim. git Index/==== headers take the hunk color."""
    html = diff_to_qthtml(
        "Index: a.py\n====\n@@ -1,2 +1,2 @@\n keep\n-keep removed\n+keep replaced\n tail",
        dark=True,
    )
    assert "<b><font" in html, "changed words emphasized"
    assert "<b>keep" not in html and "<b> tail" not in html, "equal parts stay plain"
    assert html.count("#d2a8ff") >= 2, "Index: and ==== colored like hunks"


def test_diff_file_header_lines_never_word_pair() -> None:
    html = diff_to_qthtml("--- a.py\n+++ a.py\n@@ -1 +1 @@\n-x\n+y")
    assert "<b>" not in html.split("@@")[0], "---/+++ names are not word-diffed"


def test_highlight_code_inline_only() -> None:
    from opencode_qt.chat_delegate import highlight_code

    html = highlight_code("ls -la && echo hi", "shell", True)
    assert "<font" in html, "pygments colors land inline"
    assert "<pre" not in html and "<div" not in html, "no block wrappers"


def test_shell_tool_body_uses_language_tag(qapp: QApplication) -> None:
    rig = Rig(qapp)  # fakes HISTORY: bash tool, command "ls", output "file"
    folded = rig.controller.find_block("msg_a1#2")
    assert folded is not None
    assert folded.language == "shell" and folded.text == "$ ls\nfile"
    rig.controller.toggle_collapse("msg_a1#2")
    rig.controller.sync_now()
    block = rig.controller.find_block("msg_a1#2")
    assert block is not None
    doc, _pairs = rig.view.delegate._make_doc(block, rig.option_for(1))
    assert doc.toPlainText().startswith("$ ls"), "the prompt line survives coloring"
    assert "file" in doc.toPlainText()


def test_no_stray_angle_bracket_in_highlighted_text() -> None:
    """Regression (C18 preview find): the span->font conversion matched the
    tag up to its closing quote but not the ">", leaving a stray symbol after
    every colored token - invisible in tests (color assertions only) and in
    markdown fenced code, visible at last in the shell body."""
    from PySide6.QtGui import QTextDocument

    from opencode_qt.chat_delegate import highlight_code

    doc = QTextDocument()
    doc.setHtml(highlight_code("ls && echo hi", "shell", True))
    assert doc.toPlainText() == "ls && echo hi"
    doc2 = QTextDocument()
    doc2.setHtml(markdown_to_qthtml("```python\nx = 1\n```", True))
    assert doc2.toPlainText().strip() == "x = 1"


def test_shell_body_non_ascii_survives_verbatim(qapp: QApplication) -> None:
    """The shell body renders command + output VERBATIM: Cyrillic/em-dash/«»
    in the command pass through the bash-Pygments + span->font pipeline and
    `cat -A`-style byte escapes (M-PM-2 = raw UTF-8 by design) in the output
    are displayed as-is - the widget never re-encodes tool output."""
    command = (
        "sed -n '199,206p' ROADMAP.md | cat -A\n"
        'git commit -m "feat: C19 — контекстное меню (правый клик)"'
    )
    output = (
        "M-PM-2M-QM-^KM-QM-^@M-PM->M-PM-=M-PM-5M-PM-:M-QM-^B «контекстное» — меню\n"
        "19. **Контекстное меню — сделано (C19):** состав действий по"
    )
    hist: list[dict[str, Any]] = [
        {
            "id": "msg_a1",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 20},
            "content": [
                {
                    "type": "tool",
                    "id": "t1",
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": command},
                        "content": [{"type": "text", "text": output}],
                        "metadata": {},
                    },
                }
            ],
        }
    ]
    rig = Rig(qapp, history=hist)
    rig.controller.toggle_collapse("msg_a1#0")
    rig.controller.sync_now()
    block = rig.controller.find_block("msg_a1#0")
    assert block is not None and block.text == f"$ {command}\n{output}"
    doc, _pairs = rig.view.delegate._make_doc(block, rig.option_for(0))
    assert doc.toPlainText() == f"$ {command}\n{output}"


# ----------------------------------------------------------- context menu (C19)
def _menu_map(menu: QMenu) -> dict[str, bool]:
    return {a.text(): a.isEnabled() for a in menu.actions()}


def _menu_action(menu: QMenu, text: str):
    return next(a for a in menu.actions() if a.text() == text)


def _pos_of(rig: Rig, block_id: str, part: str = "header") -> QPoint:
    opt, entry = rig.entry(block_id)
    rect = entry.body_rect if part == "body" else entry.header
    assert rect is not None
    return opt.rect.topLeft() + rect.center()


def test_context_menu_block_header_toggle(qapp: QApplication) -> None:
    rig = Rig(qapp)
    menu = rig.view._menu_at(_pos_of(rig, "msg_a1#2"))  # B7-folded bash tool
    assert menu is not None
    assert _menu_map(menu) == {
        "Expand": True,
        "Collapse": False,
        "Expand card": False,
        "Collapse card": True,
        "Copy": True,
    }
    _menu_action(menu, "Expand").trigger()
    rig.controller.sync_now()
    _opt, entry = rig.entry("msg_a1#2")
    assert entry.body_rect is not None, "Expand opened the body"
    again = rig.view._menu_at(_pos_of(rig, "msg_a1#2"))
    assert again is not None
    assert _menu_map(again)["Collapse"] is True and _menu_map(again)["Expand"] is False


def test_context_menu_group_single_vs_subtree(qapp: QApplication) -> None:
    """Expand = one level (children stay B7-folded); Expand all = subtree."""
    rig = Rig(qapp, history=ACTIVITY_HISTORY)
    menu = rig.view._menu_at(_pos_of(rig, "msg_a1#1"))  # collapsed ACTIVITY
    assert menu is not None
    first = _menu_map(menu)
    assert first["Expand"] and not first["Collapse"] and first["Expand all"]
    assert "Copy" not in first, "a group has no body of its own"

    _menu_action(menu, "Expand").trigger()
    rig.controller.sync_now()
    assert "msg_a1#1/0" in _entry_ids(rig), "one level opened"
    _opt, child = rig.entry("msg_a1#1/0")
    assert child.body_rect is None, "two-stage folding: B7 tool fold intact"

    deeper = rig.view._menu_at(_pos_of(rig, "msg_a1#1"))
    assert deeper is not None and _menu_map(deeper)["Expand all"]
    _menu_action(deeper, "Expand all").trigger()
    rig.controller.sync_now()
    _opt, child = rig.entry("msg_a1#1/0")
    assert child.body_rect is not None, "subtree escape hatch opens everything inside"


def test_context_menu_card_scope(qapp: QApplication) -> None:
    rig = Rig(qapp, history=ACTIVITY_HISTORY)
    opt = rig.option_for(1)
    pos = opt.rect.topLeft() + QPoint(2, 2)  # card chrome, no block under cursor
    assert rig.view.delegate.hit_test(rig.model.index(1), opt, pos) is None
    menu = rig.view._menu_at(pos)
    assert menu is not None
    assert _menu_map(menu) == {
        "Expand card": False,
        "Collapse card": True,
        "Expand all in card": True,
        "Collapse all in card": False,
        "Copy card": True,
    }
    _menu_action(menu, "Expand all in card").trigger()
    rig.controller.sync_now()
    _opt, child = rig.entry("msg_a1#1/0")
    assert child.body_rect is not None, "everything foldable in THIS card opened"
    # the other card is untouched: its TEXT block was never foldable
    assert not any(b.clickable for c in rig.model.cards() if c.id == "msg_u1" for b in c.blocks)


def test_context_menu_session_scope(qapp: QApplication) -> None:
    rig = Rig(qapp, history=ACTIVITY_HISTORY)

    def below_cards() -> QPoint:
        # recompute: expanding makes rows grow, old positions fall INSIDE them
        last = rig.model.index(rig.model.rowCount() - 1)
        return QPoint(20, rig.view.visualRect(last).bottom() + 4)

    menu = rig.view._menu_at(below_cards())  # empty viewport under the cards
    assert menu is not None
    assert _menu_map(menu) == {
        "Expand all": True,
        "Collapse all": False,
        "Expand all cards": False,
        "Collapse all cards": True,
    }
    _menu_action(menu, "Expand all").trigger()
    rig.controller.sync_now()
    _opt, child = rig.entry("msg_a1#1/0")
    assert child.body_rect is not None
    # now everything is expanded: the menu inverts availability
    flipped = rig.view._menu_at(below_cards())
    assert flipped is not None
    assert _menu_map(flipped) == {
        "Expand all": False,
        "Collapse all": True,
        "Expand all cards": False,
        "Collapse all cards": True,
    }


def test_context_menu_copy_and_open_file(qapp: QApplication) -> None:
    hist: list[dict[str, Any]] = [
        {
            "id": "msg_a1",
            "type": "assistant",
            "finish": "stop",
            "time": {"created": 20},
            "content": [
                {
                    "type": "tool",
                    "id": "t1",
                    "name": "edit",
                    "state": {
                        "status": "completed",
                        "input": {"path": "/x/a.py", "diff": "--- a\n+++ b\n+x"},
                        "content": [{"type": "text", "text": "Edited a.py"}],
                        "metadata": {},
                    },
                }
            ],
        }
    ]
    rig = Rig(qapp, history=hist)
    seen: list[tuple[str, int]] = []
    _ = rig.view.fileRequested.connect(lambda p, ln: seen.append((p, ln)))
    menu = rig.view._menu_at(_pos_of(rig, "msg_a1#1"))  # the TOOL header (Diff is #0)
    assert menu is not None
    m = _menu_map(menu)
    assert m["Expand"] and m["Copy"] and m["Open file"] and m["Copy path"]
    _menu_action(menu, "Open file").trigger()
    assert seen == [("/x/a.py", 0)], "same resolution path as a header-path click"
    block = rig.controller.find_block("msg_a1#1")
    assert block is not None
    _menu_action(menu, "Copy").trigger()
    assert QApplication.clipboard().text() == block.text
    _menu_action(menu, "Copy path").trigger()
    assert QApplication.clipboard().text() == "/x/a.py"


def test_context_menu_right_press_consumed_without_action(qapp: QApplication) -> None:
    """The RIGHT press is consumed exactly like the left one (QListView must
    not change the current index / re-anchor rows taller than the viewport),
    but performs NO action - the menu itself arrives as a ContextMenu event."""
    rig = Rig(qapp)
    pos = _pos_of(rig, "msg_a1#2")
    opt = rig.option_for(1)
    event = _mouse(QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.RightButton)
    assert rig.view.delegate.editorEvent(event, rig.model, opt, rig.model.index(1)) is True
    block = rig.controller.find_block("msg_a1#2")
    assert block is not None and block.collapsed is True, "right press must not toggle"
    assert rig.view.delegate.hit_test(rig.model.index(1), opt, pos) == ("msg_a1#2", "header")


def test_context_menu_event_opens_block_menu(qapp: QApplication) -> None:
    """Qt synthesizes the ContextMenu event on right release: it enters the
    viewport (DefaultContextMenu policy), propagates up to the view
    (CustomContextMenu) and fires customContextMenuRequested -> the block
    menu is composed for the element under the cursor. QTest window-level
    delivery segfaults ANY offscreen scroll area (PySide6 6.12), so the
    event is delivered via sendEvent instead of synthetic mouse input."""
    rig = Rig(qapp)
    shown: list[QMenu] = []
    rig.view._show_menu = lambda menu, global_pos: shown.append(menu)  # popup seam
    pos = _pos_of(rig, "msg_a1#2")
    handled = QApplication.sendEvent(
        rig.view.viewport(), QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, pos)
    )
    assert handled is True
    assert len(shown) == 1, "customContextMenuRequested must fire on right release"
    assert _menu_map(shown[0]) == {
        "Expand": True,
        "Collapse": False,
        "Expand card": False,
        "Collapse card": True,
        "Copy": True,
    }
    block = rig.controller.find_block("msg_a1#2")
    assert block is not None and block.collapsed is True, "the menu opens without toggling"


# ------------------------------------------------------------- card fold (C20)
GIANT_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20},
        "content": [
            {"type": "text", "text": "plan"},
            *[
                {
                    "type": "tool",
                    "id": f"t{i}",
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": f"ls {i}"},
                        "content": [{"type": "text", "text": "ok"}],
                    },
                }
                for i in range(6)
            ],
            {"type": "text", "text": "final wrap"},
        ],
    },
]


def _row_layout(rig: Rig, row: int):
    opt = rig.option_for(row)
    lay = rig.view.delegate.layout_for(rig.model.index(row), opt)
    assert lay is not None
    return lay


def test_card_fold_default_collapses_giant_turn(qapp: QApplication) -> None:
    rig = Rig(qapp, history=GIANT_HISTORY)
    card = rig.model.cards()[1]
    assert card.id == "msg_a1" and card.collapsed, "giant finished turn folds by default"
    lay = _row_layout(rig, 1)
    assert [e.block_id for e in lay.entries] == ["msg_a1"], "one synthetic summary line"
    assert "6 commands" in lay.entries[0].block.title
    folded_h = lay.height
    rig.controller.set_card_collapsed("msg_a1", False)
    expanded = _row_layout(rig, 1)
    # (the real space win is measured on the real session, see ROADMAP C20;
    # here the inner blocks are themselves B7/C17-folded, so the card unfold
    # only reveals headers)
    assert expanded.height > folded_h + 20, "the folded card is strictly shorter"
    assert len(expanded.entries) > 1
    assert any(lo <= 1 <= hi for lo, hi in rig.changed), "the fold bit rides the revision"


def test_card_fold_summary_click_toggles(qapp: QApplication) -> None:
    """The summary line addresses the CARD: its entry id is the bare card id
    (no '#'), routed to the card override by ChatController.toggle_collapse."""
    rig = Rig(qapp, history=GIANT_HISTORY)
    assert rig.click("msg_a1", "header") is True
    assert rig.model.cards()[1].collapsed is False, "clicking the line expands the turn"
    assert len(_row_layout(rig, 1).entries) > 1


def test_card_fold_user_state_survives_mapper_rebuilds(qapp: QApplication) -> None:
    rig = Rig(qapp, history=GIANT_HISTORY)
    rig.controller.set_card_collapsed("msg_a1", False)
    for _ in range(3):
        rig.controller.schedule(immediate=True)  # the mapper keeps re-folding
    assert rig.model.cards()[1].collapsed is False, "user override beats the default"
    # the other direction: a user FOLD of a small turn also survives
    rig2 = Rig(qapp, history=ACTIVITY_HISTORY)
    rig2.controller.set_card_collapsed("msg_a1", True)
    rig2.controller.schedule(immediate=True)
    assert rig2.model.cards()[1].collapsed is True


def test_expand_all_in_card_opens_a_folded_card_too(qapp: QApplication) -> None:
    """ "Expand all in card" on a FOLDED card (C20) used to expand blocks the
    reader cannot see - the card stays at header + summary and the action
    reads as dead. It now takes the card fold open with it, and stays enabled
    even when nothing inside is folded but the card itself is. The layers
    remain separate in the other direction: "Collapse all in card" never
    folds the card itself."""
    rig = Rig(qapp, history=GIANT_HISTORY)
    assert rig.model.cards()[1].id == "msg_a1" and rig.model.cards()[1].collapsed

    def card_menu() -> QMenu:
        opt = rig.option_for(1)
        pos = opt.rect.topLeft() + QPoint(2, 2)  # card chrome / summary line
        menu = rig.view._menu_at(pos)
        assert menu is not None
        return menu

    # folded card, folded blocks inside: one action opens the card AND all in it
    assert _menu_map(card_menu())["Expand all in card"] is True
    _menu_action(card_menu(), "Expand all in card").trigger()
    rig.controller.sync_now()
    assert rig.model.cards()[1].collapsed is False, "the card fold opened with the blocks"
    assert len(_row_layout(rig, 1).entries) > 1, "and everything inside is laid out"

    # refold the card alone: nothing folded remains inside, yet the action is
    # still offered (it would otherwise sit disabled while the reader sees
    # just the summary line) and opens the card on its own
    rig.controller.set_card_collapsed("msg_a1", True)
    rig.controller.sync_now()
    assert rig.model.cards()[1].collapsed is True
    assert _menu_map(card_menu())["Expand all in card"] is True, "card fold rescues the enablement"
    _menu_action(card_menu(), "Expand all in card").trigger()
    rig.controller.sync_now()
    assert rig.model.cards()[1].collapsed is False, "the card opened on its own"

    # the other direction stays untouched: collapsing every block in an OPEN
    # card must not fold the card itself
    rig.controller.set_collapsed_card("msg_a1", True)
    rig.controller.sync_now()
    assert rig.model.cards()[1].collapsed is False, "collapse-all leaves the card open"


def test_collapse_card_realigns_a_selection_that_fell_out_of_view(
    qapp: QApplication,
) -> None:
    """(user requirement) "Collapse card" must not leave the selected card
    outside the viewport. QListView rewrites the geometry/scrollbar over
    several event turns after a fold (deferred DetectSizes, its own
    compensation, the view's follow-bottom sticky snap), and on tall cards
    those later turns can park the bar so the collapsed card ends up
    entirely above or below the viewport. The action arms realignment
    passes across that window: when the current card is found out of view
    it is brought back with its top edge at the top of the viewport (the
    simulation below forces exactly that late drop so the pass is
    exercised deterministically). Any reader input cancels the passes."""
    hist: list[dict[str, Any]] = list(GIANT_HISTORY) + [
        {"id": f"msg_t{i}", "type": "user", "text": f"tail {i}", "time": {"created": 100 + i}}
        for i in range(15)
    ]
    rig = Rig(qapp, history=hist)
    rig.view.setGeometry(0, 0, 720, 150)  # viewport far shorter than the card
    rig.view.relayout_now()
    qapp.processEvents()
    model, view = rig.model, rig.view
    card_row = model.row_of("msg_a1")
    assert card_row >= 0

    rig.controller.set_card_collapsed("msg_a1", False)  # open the C20 fold
    rig.controller.set_collapsed_card("msg_a1", False)  # ...and all inner blocks
    rig.controller.sync_now()
    qapp.processEvents()
    bar = view.verticalScrollBar()
    assert _settle(rig, lambda: bar.maximum() > 500, timeout_ms=1000)
    view.setCurrentIndex(model.index(card_row, 0))

    view._collapse_card_action("msg_a1")
    assert view._fold_fix is not None, "the fold arms its realignment window"

    # simulate the late drop: a deferred pass of the view parks the bar at
    # the very bottom - the collapsed card flies a thousand px above the
    # viewport, the selected card vanishes from the view
    bar.setValue(bar.maximum())
    view.doItemsLayout()
    vp = view.viewport().rect()
    vr = view.visualRect(model.index(card_row, 0))
    assert vr.bottom() < vp.top(), "the selection fell out of view above"

    # a top-aligned row's visualRect sits one row-spacing (6 px) below the
    # viewport edge; the scheduled passes must land inside their window
    def top_aligned() -> bool:
        vr = view.visualRect(model.index(card_row, 0))
        return vr.isValid() and -2 <= vr.top() - vp.top() <= 10

    assert _settle(rig, top_aligned, timeout_ms=1000), (
        "the fell-out-of-view selection was realigned to the top"
    )
    # and it stays: no oscillation against the view's own passes
    for _ in range(4):
        QTest.qWait(25)
        qapp.processEvents()
    assert top_aligned(), "the realigned card holds its place"

    # reader input wins: a deliberate key press cancels any pending pass
    rig.controller.set_card_collapsed("msg_a1", False)
    rig.controller.sync_now()
    qapp.processEvents()
    view._collapse_card_action("msg_a1")
    assert view._fold_fix is not None
    QTest.keyPress(view, Qt.Key.Key_B, Qt.KeyboardModifier.NoModifier)
    assert view._fold_fix is None, "key navigation takes the wheel off the fold"


def test_collapse_card_in_view_does_not_move_the_scrollbar(
    qapp: QApplication,
) -> None:
    """The no-op half of the same requirement: a fold that keeps the selected
    card (even partially) visible must not scroll the view - QListView's own
    compensation result is left untouched."""
    hist: list[dict[str, Any]] = list(GIANT_HISTORY) + [
        {"id": f"msg_t{i}", "type": "user", "text": f"tail {i}", "time": {"created": 100 + i}}
        for i in range(15)
    ]
    rig = Rig(qapp, history=hist)
    rig.view.setGeometry(0, 0, 720, 150)
    rig.view.relayout_now()
    qapp.processEvents()
    model, view = rig.model, rig.view
    card_row = model.row_of("msg_a1")

    rig.controller.set_card_collapsed("msg_a1", False)
    rig.controller.set_collapsed_card("msg_a1", False)
    rig.controller.sync_now()
    qapp.processEvents()
    view._set_pinned(False)  # the reader scrolled away from the bottom
    bar = view.verticalScrollBar()
    assert _settle(rig, lambda: bar.maximum() > 500, timeout_ms=1000)
    bar.setValue(100)
    assert _settle(
        rig,
        lambda: view.visualRect(model.index(card_row, 0)).intersects(view.viewport().rect()),
        timeout_ms=1000,
    )
    view.setCurrentIndex(model.index(card_row, 0))
    was = bar.value()

    view._collapse_card_action("msg_a1")

    # settle through the deferred-geometry window: the card stays visible and
    # the bar never moves (Qt keeps it anchored mid-card, our passes abstain)
    for _ in range(12):
        QTest.qWait(25)
        qapp.processEvents()
    assert bar.value() == was, "an in-view fold does not move the reader"
    vr = view.visualRect(model.index(card_row, 0))
    assert vr.isValid() and vr.intersects(view.viewport().rect()), "card stays in view"


def test_card_fold_keeps_inner_block_fold_state(qapp: QApplication) -> None:
    """Card fold and block fold are orthogonal layers: folding the turn hides
    the entries but not their state; unfolding restores every inner toggle."""
    rig = Rig(qapp, history=GIANT_HISTORY)
    rig.controller.set_card_collapsed("msg_a1", False)
    rig.controller.toggle_collapse("msg_a1#1")  # open the C17 group
    rig.controller.set_card_collapsed("msg_a1", True)
    assert _row_layout(rig, 1).entries[0].block_id == "msg_a1"
    rig.controller.set_card_collapsed("msg_a1", False)
    ids = [e.block_id for e in _row_layout(rig, 1).entries]
    assert "msg_a1#1" in ids and "msg_a1#1/0" in ids, "inner expansion was restored"


def test_card_fold_menu_pair_on_collapsed_card(qapp: QApplication) -> None:
    rig = Rig(qapp, history=GIANT_HISTORY)
    opt = rig.option_for(1)
    pos = opt.rect.topLeft() + QPoint(2, 2)  # collapsed chrome
    menu = rig.view._menu_at(pos)
    assert menu is not None
    m = _menu_map(menu)
    assert m["Expand card"] and not m["Collapse card"]
    _menu_action(menu, "Expand card").trigger()
    again = rig.view._menu_at(pos)
    assert again is not None
    m2 = _menu_map(again)
    assert m2["Collapse card"] and not m2["Expand card"]
    _menu_action(again, "Collapse card").trigger()
    assert rig.model.cards()[1].collapsed, "the menu pair re-folded the turn"


def test_session_fold_all_cards_menu(qapp: QApplication) -> None:
    rig = Rig(qapp, history=ACTIVITY_HISTORY)

    def below_cards() -> QPoint:
        last = rig.model.index(rig.model.rowCount() - 1)
        return QPoint(20, rig.view.visualRect(last).bottom() + 4)

    menu = rig.view._menu_at(below_cards())
    assert menu is not None
    _menu_action(menu, "Collapse all cards").trigger()
    for card in rig.model.cards():
        if card.role == "assistant":
            assert card.collapsed
        else:
            assert not card.collapsed, "only turn cards fold"
    assert [e.block_id for e in _row_layout(rig, 1).entries] == ["msg_a1"]
    again = rig.view._menu_at(below_cards())
    assert again is not None
    assert _menu_map(again)["Expand all cards"], "availability flipped after folding"
    _menu_action(again, "Expand all cards").trigger()
    assert all(not c.collapsed for c in rig.model.cards())


# ------------------------------------------------------- question tool (C21)
QUESTION_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20},
        "content": [
            {
                "type": "tool",
                "id": "call_q",
                "name": "question",
                "executed": False,
                "state": {
                    "status": "completed",
                    "input": {
                        "questions": [
                            {
                                "header": "P3",
                                "question": "Pick?",
                                "options": [
                                    {"label": "One", "description": "first"},
                                    {"label": "Two"},
                                ],
                            }
                        ]
                    },
                    "content": [
                        {"type": "text", "text": 'User has answered your questions: "Pick?"="Two".'}
                    ],
                    "metadata": {"answers": [["Two"]], "truncated": False},
                },
            }
        ],
    },
]


def test_question_block_painting_marks_the_answer(qapp: QApplication) -> None:
    rig = Rig(qapp, history=QUESTION_HISTORY)
    block = rig.controller.find_block("msg_a1#0")
    assert block is not None and block.language == "question"
    doc, _pairs = rig.view.delegate._make_doc(block, rig.option_for(1))
    text = doc.toPlainText()
    assert "P3: Pick?" in text and "✓ Two" in text and "· One" in text
    assert "User has answered" not in text, "boilerplate never reaches the paint"
    html = doc.toHtml()
    assert "#3fb950" in html or "#1a7f37" in html, "the chosen option paints green"
    assert "One" in html  # the unchosen option line is still there


# ---------------------------------------------------- C10: layout-cache budget
def test_budget_scales_with_rows(rig: Rig) -> None:
    """The delegate's cache must cover the live working set: a budget below
    the row count is what made 656-card sessions thrash (C10 bench)."""
    delegate = rig.view.delegate
    n = rig.model.rowCount()
    assert n > 0
    assert delegate.cache_budget() >= 2 * n
    assert delegate.cache_budget() >= CACHE_LIMIT  # floor respected too


def test_up_scroll_never_rebuilds(rig: Rig) -> None:
    """Monotone down then up over all rows: with a row-sized budget the return
    sweep must be a pure cache hit (measured thrash was 69% before C10)."""
    delegate = rig.view.delegate
    opt = rig.option_for(0)
    for row in range(rig.model.rowCount()):
        delegate.layout_for(rig.model.index(row), opt)
    n_before = len(delegate._cache)
    for row in range(rig.model.rowCount() - 1, -1, -1):
        assert delegate.layout_for(rig.model.index(row), opt) is not None
    assert len(delegate._cache) == n_before


def test_revision_bump_reclaims_old_layout(rig: Rig) -> None:
    """A re-keyed card must not leave its previous revision squatting in the
    budget - long streaming turns re-key per token. (Revisions are content
    hashes, so start from the model's current value, not 0.)"""
    delegate = rig.view.delegate
    card = rig.model.index(1).data(CardRole)
    rev0 = rig.model.revision_of(card.id)
    idx = rig.model.index(1)
    delegate.sizeHint(rig.option_for(1), idx)
    assert any(k[0] == card.id and k[1] == rev0 for k in delegate._cache)
    rig.model._revisions[card.id] = rev0 + 1
    delegate.sizeHint(rig.option_for(1), idx)
    keys = [k for k in delegate._cache if k[0] == card.id]
    assert keys and all(k[1] == rev0 + 1 for k in keys), "old-revision entry reclaimed"


def test_budget_shrink_trims_immediately(rig: Rig) -> None:
    """An actual budget shrink trims the coldest entries at once (dead-weight
    bookkeeping), never the hot end. Fake tail entries make the over-budget
    state reachable: the production floor (200) sits above small-model
    caches, so real trims only bite on big sessions."""
    delegate = rig.view.delegate
    delegate.clear_cache()
    hot = delegate.layout_for(rig.model.index(1), rig.option_for(1))
    assert hot is not None
    for i in range(CACHE_LIMIT + 5):  # coldest: inserted first, never touched
        delegate._cache[(f"ghost{i}", 0, 722, True)] = hot
    assert delegate.layout_for(rig.model.index(1), rig.option_for(1)) is hot  # touch: hot end
    delegate.set_layout_budget(1)  # floor 200: trims everything colder
    assert delegate.cache_size() == CACHE_LIMIT
    assert delegate.layout_for(rig.model.index(1), rig.option_for(1)) is hot
    assert len(delegate._cache) == CACHE_LIMIT


def test_lru_flushes_dead_entries_naturally(rig: Rig) -> None:
    """No O(cache) garbage sweep needed: entries nobody asks for again fall out
    of the budget in LRU order while the new working set fills in."""
    delegate = rig.view.delegate
    delegate.clear_cache()
    delegate._budget = 1
    seen: list[Any] = []
    for row in range(rig.model.rowCount()):
        seen.append(delegate.layout_for(rig.model.index(row), rig.option_for(row)))
    assert delegate.cache_size() == 1
    assert seen[-1] is not None
    # the surviving entry is the LAST touched one (dead ones flushed themselves)
    survivor = next(iter(delegate._cache.values()))
    assert survivor is seen[-1]


def test_budget_shrink_evicts_cold_not_hot(rig: Rig) -> None:
    delegate = rig.view.delegate
    n = rig.model.rowCount()
    assert n >= 2
    # force an over-budget state from scratch (the floor makes normal wiring
    # unable to exceed the budget): rebuild the cold end first, hot last
    delegate.clear_cache()
    delegate._budget = 1
    for row in range(n):
        assert delegate.layout_for(rig.model.index(row), rig.option_for(row)) is not None
        assert delegate.cache_size() <= 1, "eviction keeps pace on every insert"
    kept = list(delegate._cache.values())
    last = delegate.layout_for(rig.model.index(n - 1), rig.option_for(n - 1))
    assert last in kept, "the most recent layout survives"


def test_md_html_memo_skips_reconversion() -> None:
    """The same block text re-converted per width/fold miss was ~40% of a cold
    layout pass (C10 profile); the memo must collapse repeats. The marker text
    is unique (immune to cache warmth from earlier tests) and carries fenced
    code so the palette actually changes the output."""
    marker = "унікальний-c10-marker\n```python\nx = 42  # унікальний-c10-marker\n```"
    real = chat_delegate._markdown_for
    calls: list[int] = []

    def counting(dark: bool) -> Any:
        md = real(dark)
        orig = md.convert

        def convert(source: str) -> str:
            calls.append(1)
            return orig(source)

        md.convert = convert  # type: ignore[method-assign]
        return md

    with patch.object(chat_delegate, "_markdown_for", counting):
        first = markdown_to_qthtml(marker, False)
        second = markdown_to_qthtml(marker, False)
        dark_html = markdown_to_qthtml(marker, True)
    assert first == second
    assert len(calls) == 2, "light once + dark once; the repeat came from the memo"
    assert dark_html != first, "the palette is part of the memo key"


def test_md_html_memo_stays_bounded() -> None:
    memo = chat_delegate._MD_HTML_CACHE
    n0 = len(memo)
    for i in range(_MD_HTML_LIMIT + 50):
        _ = markdown_to_qthtml(f"bounded-{i}", False)
    assert len(memo) <= _MD_HTML_LIMIT
    assert len(memo) >= n0  # sanity: work actually happened


# ------------------------------------------------ C10b: lazy relayout (resize storm)

MANY_HISTORY: list[dict[str, Any]] = [
    {
        "id": f"msg_m{i:03d}",
        "type": "user",
        "text": f"message number {i:03d} of the storm session",
        "time": {"created": 1000 + i},
    }
    for i in range(40)
]


def _spy_builds(delegate: Any) -> list[int]:
    """Count delegate layout builds; records the width of every rebuild."""
    calls: list[int] = []
    orig = delegate._build_layout

    def spy(card: Any, option: Any, width: int) -> Any:
        calls.append(width)
        return orig(card, option, width)

    delegate._build_layout = spy  # type: ignore[method-assign]
    return calls


def test_resize_does_not_rebuild_offscreen_rows(qapp: QApplication) -> None:
    """The C10b storm guard: a width change must re-flow the VISIBLE rows
    only. The old clear_cache+touch_all made QListView.Adjust re-query every
    row (656 rebuilds / 2.4 s on the record session, bench line 4) - the
    whole list must not go through _build_layout in one resize."""
    rig = Rig(qapp, history=MANY_HISTORY)
    n = rig.model.rowCount()
    assert n >= 40
    delegate = rig.view.delegate
    calls = _spy_builds(delegate)
    rig.view.setGeometry(0, 0, 400, 260)  # far narrower AND shorter
    rig.app.processEvents()
    QTest.qWait(300)  # 120 ms relayout debounce + margin
    assert calls, "visible rows must be re-flowed to the new width"
    # viewport ~260 px tall, cards >= ~70 px: a handful visible, not ~40
    assert len(calls) <= 16, f"resize rebuilt {len(calls)} rows, viewport shows ~4"
    assert len(calls) < n, "the full-list relayout storm is back"
    # a deep off-screen row must be answerable WITHOUT a build: height memory
    # + estimator, and no new-width layout entry for that card in the cache
    # (row 0: the rig is pinned at the bottom, so the top row is definitely
    # off-screen after the resize)
    far = rig.model.index(0)
    card = far.data(CardRole)
    canon = rig.view.delegate._effective_width(rig.view.item_option(far))
    assert rig.view.delegate._estimated_height(card.id, canon) is not None
    assert all(not (k[0] == card.id and k[2] == canon) for k in rig.view.delegate._cache), (
        "off-screen row was rebuilt during resize"
    )


def test_offscreen_rows_self_heal_when_scrolled_into_view(qapp: QApplication) -> None:
    """Lazy means DEFERRED, not wrong: rows painted into stale pre-resize
    slots must self-heal (delegate.layoutStale -> debounced touch) so the
    view's geometry and the delegate's layout agree once a row is looked at.
    Deep-scrolling a resized list must not leave mismatched row slots."""
    rig = Rig(qapp, history=MANY_HISTORY)
    n = rig.model.rowCount()
    rig.view.setGeometry(0, 0, 400, 260)
    rig.app.processEvents()
    QTest.qWait(300)  # resize settles: only the visible rows re-flowed
    bar = rig.view.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())  # jump to the end: rows with old slots scroll in
    rig.app.processEvents()
    QTest.qWait(300)  # stale flag + 80 ms debounce + re-layout
    delegate = rig.view.delegate
    for row in (n - 1, n - 2, n - 3):
        idx = rig.model.index(row)
        lay = delegate.layout_for(idx, rig.view.item_option(idx))
        assert lay is not None
        assert rig.view.visualRect(idx).height() == lay.height + 1, f"row {row} still stale"
    # the self-heal rebuilt at the canonical width AND reclaimed that card's
    # old-width entry (targeted prune, not a cache clear)
    canonical = delegate._effective_width(rig.view.item_option(rig.model.index(n - 1)))
    card = rig.model.index(n - 1).data(CardRole)
    widths = {k[2] for k in delegate._cache if k[0] == card.id}
    assert widths == {canonical}, "stale-width entries must be reclaimed on rebuild"


# ------------------------------------------------- live-turn fold flicker (user report)
def test_giant_tail_turn_folds_only_when_execution_goes_idle(qapp: QApplication) -> None:
    """End-to-end anti-flicker: while the session runs, the expanded giant
    tail card must never fold/unfold between messages; the mapper's final
    fold lands exactly once, on the agent going idle - which arrives WITHOUT
    any message event, so only the controller's agentStateChanged wiring can
    deliver it to the model."""
    from opencode_qt.cards import MessageCard

    tools: list[dict[str, Any]] = [
        {
            "type": "tool",
            "id": f"call_{i}",
            "name": "bash",
            "executed": True,
            "state": {
                "status": "completed",
                "input": {"command": f"ls {i}"},
                "content": [{"type": "text", "text": "ok"}],
                "metadata": {},
            },
        }
        for i in range(6)
    ]
    rig = Rig(
        qapp,
        history=[
            {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
            {
                "id": "msg_a1",
                "type": "assistant",
                "agent": "build",
                "model": {"providerID": "p", "id": "m"},
                "finish": "stop",
                "time": {"created": 20},
                "content": tools,
            },
        ],
    )

    def turn() -> MessageCard:
        return next(c for c in rig.model.cards() if c.role == "assistant")

    settle = 200  # 70 ms refresh debounce + margin
    assert turn().collapsed, "idle load: a finished giant turn folds (C20)"

    rig.store._on_raw_event(ev("e1", "session.execution.started", {"sessionID": "ses_1"}))
    QTest.qWait(settle)
    assert not turn().collapsed, "a running session must re-open the tail turn"

    # the reported flicker dance: a message lands, streams, ENDS (all blocks
    # completed, no streaming flag) - that gap must NOT pre-fold the card
    rig.store._on_raw_event(
        ev("e2", "session.step.started", {"sessionID": "ses_1", "assistantMessageID": "msg_a2"})
    )
    QTest.qWait(settle)
    rig.store._on_raw_event(
        ev("e3", "session.step.ended", {"sessionID": "ses_1", "assistantMessageID": "msg_a2"})
    )
    QTest.qWait(settle)
    assert not turn().collapsed, "the fold/expand dance between messages must not happen"

    # execution over: the fold arrives exactly once - note NO messageChanged
    # accompanies execution.succeeded (the store only flips agent state)
    rig.store._on_raw_event(ev("e4", "session.execution.succeeded", {"sessionID": "ses_1"}))
    QTest.qWait(settle)
    assert turn().collapsed, "final fold lands when the session goes idle"


# ------------------------------------------------- lazy history (ROADMAP item 10)
def _settle(rig: Rig, pred, timeout_ms: int = 1500) -> bool:
    """Pump the loop (qWait + processEvents) until pred() or the deadline:
    the lazy-history timers are debounced and coexist with the view's own
    posted-event stream, so fixed short waits are flaky."""
    for _ in range(timeout_ms // 25 + 2):
        QTest.qWait(25)
        rig.app.processEvents()
        if pred():
            return True
    return pred()


def test_older_page_prepends_rows_without_model_reset(qapp: QApplication) -> None:
    rig = Rig(qapp, history=long_history(250))
    resets: list[int] = []
    _ = rig.model.modelReset.connect(lambda: resets.append(1))
    old_ids = [c.id for c in rig.model.cards()]
    assert len(old_ids) == 200 and old_ids[0] == "msg_h50"

    assert rig.controller.load_older() == 50  # synchronous fetch path

    new_ids = [c.id for c in rig.model.cards()]
    assert new_ids == [f"msg_h{i}" for i in range(50)] + old_ids
    assert not resets, "scroll safety: an older page never resets the model"
    assert rig.inserted == [(0, 49)], "head insert only"
    assert not rig.removed


def test_older_page_merging_a_partial_turn_rekeys_the_head(qapp: QApplication) -> None:
    turn_hist: list[dict[str, object]] = [
        {"id": "msg_u1", "type": "user", "text": "one", "time": {"created": 10}},
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": [{"type": "text", "text": "part 1"}],
        },
        {
            "id": "msg_a2",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 12},
            "content": [{"type": "text", "text": "part 2"}],
        },
        {
            "id": "msg_a3",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 13},
            "content": [{"type": "text", "text": "part 3"}],
        },
        {"id": "msg_u2", "type": "user", "text": "two", "time": {"created": 20}},
    ]
    rig = Rig(qapp, history=turn_hist)  # type: ignore[arg-type]
    # reopen the same session with a window starting mid-turn: [a2, a3, u2]
    rig.store.load_session("ses_1", force=True, window=3)
    assert [c.id for c in rig.model.cards()] == ["msg_a2", "msg_u2"]
    assert rig.view.can_load_older() is True
    rig.inserted.clear()
    rig.removed.clear()
    resets: list[int] = []
    _ = rig.model.modelReset.connect(lambda: resets.append(1))

    assert rig.controller.load_older() == 2  # the [u1, a1] half

    # the stub head merged back into the turn's real first card, older cards
    # landed in front - and the model still never reset
    assert [c.id for c in rig.model.cards()] == ["msg_u1", "msg_a1", "msg_u2"]
    merged = rig.model.card_at(1)
    assert merged is not None and merged.message_ids == ["msg_a1", "msg_a2", "msg_a3"]
    assert not resets, "the re-key path inserts + removes, never resets"
    assert rig.inserted == [(1, 2)]
    assert rig.removed == [(0, 0)]


def test_older_page_keeps_the_read_position_anchored(qapp: QApplication) -> None:
    rig = Rig(qapp, history=long_history(450))  # window 200: rows h250..h449
    bar = rig.view.verticalScrollBar()
    assert bar.maximum() > 0, "rows must overflow the offscreen viewport"
    assert rig.view.can_load_older() is True
    # park mid-list, out of the prefetch zone, so the trigger itself is tested
    captured: list[tuple[str, int]] = []

    def fetch_with_snapshot() -> None:
        # the view captures its own anchor on rowsAboutBeInserted, i.e. inside
        # the load_older call below - so a same-turn read with the view's own
        # helper (same probe fallbacks, same doItemsLayout refresh) equals the
        # view's capture BY CONSTRUCTION; a raw indexAt probe right after a
        # programmatic setValue misses rows (stale coordinate table), and
        # spinning the event loop here would capture a differently healed
        # geometry than the view will read one turn later
        ids, top_px = rig.view._visible_read()
        assert ids
        captured.append((ids[0], top_px))
        rig.controller.load_older()  # synchronous apply inside the fetch window

    rig.view.set_older_fetcher(fetch_with_snapshot)
    bar.setValue(300)  # inside OLDER_PREFETCH_PX -> exactly one queued page

    assert _settle(rig, lambda: rig.model.rowCount() == 400), "the trigger fired once"
    assert _settle(rig, lambda: bar.value() > 300), (
        "the scroll range grew upward and the anchor restored the value"
    )
    assert captured, "the fetcher ran exactly once"
    anchor_id, anchor_top = captured[0]
    row = rig.model.row_of(anchor_id)
    assert row >= 0
    got_top = rig.view.visualRect(rig.model.index(row, 0)).top()
    # tolerance = two row spacings: QListView's follow-up Adjust pass nudges
    # the value a little after our restore (the content itself holds its place)
    assert abs(got_top - anchor_top) <= 12, "the anchor card held its place"
    # the top probe can sit in inter-card spacing (the anchor is then the
    # center-probed fallback card) and can slip across an edge inside the
    # tolerance; what must hold is that the read window's top stayed put -
    # nothing that was above the anchor crept below it
    assert rig.view.indexAt(QPoint(24, 4)).row() <= row, "nothing above crept below"


def test_scroll_to_top_prefetches_one_page_per_burst(qapp: QApplication) -> None:
    rig = Rig(qapp, history=long_history(450))  # 200 window, older in 200-pages
    bar = rig.view.verticalScrollBar()
    assert bar.maximum() > 0
    # Ctrl+Home lands in the prefetch zone (view has no fetcher -> sync path)
    _key(rig, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
    assert _settle(rig, lambda: rig.model.rowCount() == 400), "one burst pulls exactly one page"
    # anchoring parked us at the previous top (row 200, far below the zone):
    # no runaway auto-fetch chain
    _settle(rig, lambda: True, timeout_ms=150)
    assert rig.model.rowCount() == 400
    bar.setValue(0)  # the user climbs to the true top: the next page arrives
    assert _settle(rig, lambda: rig.model.rowCount() == 450)
    assert rig.view.can_load_older() is False
    _settle(rig, lambda: True, timeout_ms=150)
    assert rig.model.rowCount() == 450, "an exhausted cursor fetches nothing further"


def _giant_head_history() -> list[dict[str, object]]:
    """450 messages whose oldest-IN-WINDOW card (msg index 250 of a 200-window)
    unfolds ~1800 px tall: above the 500 px viewport plus the 600 px prefetch
    zone, so an upward key step parks it exactly on the viewport's bottom edge
    - the bar freezes above the px zone forever."""
    hist: list[dict[str, object]] = [
        {"id": f"msg_p{i}", "type": "user", "text": f"pre {i}", "time": {"created": i}}
        for i in range(250)
    ]
    body = "giant line " + ("abcdefghij " * 12)
    parts = [{"type": "text", "text": "\n".join(body for _ in range(15))} for _ in range(5)]
    # 5 text blocks x ~15 wrapped lines: the CARD escapes the C20 fold (units
    # < CARD_FOLD_UNITS=6) and each block stays under TEXT_COLLAPSE_CHARS, so
    # the head card unfolds at ~1800 px - above viewport + prefetch zone.
    hist.append(
        {
            "id": "msg_big",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 1000},
            "content": parts,
        }
    )
    hist.extend(
        {
            "id": f"msg_q{i}",
            "type": "user",
            "text": f"post {i}",
            "time": {"created": 2000 + i},
        }
        for i in range(199)
    )
    return hist


def test_up_key_at_giant_head_card_bottom_still_fetches(qapp: QApplication) -> None:
    """The stuck-at-head case: current already at row 0, QListView cannot walk
    further - the key press moves nothing and emits no valueChanged. The press
    itself must count as "higher, please": the gate opens on the head card
    being visible even though the bar never enters the px zone."""
    rig = Rig(qapp, history=_giant_head_history())  # type: ignore[arg-type]
    model, view = rig.model, rig.view
    bar = view.verticalScrollBar()
    assert model.rowCount() == 200 and view.can_load_older() is True
    consumed: list[int] = []
    view.set_older_fetcher(lambda: consumed.append(1))  # absorb the moving trigger
    # park the head card exactly where a native upward cursor move parks an
    # oversized current: its bottom edge at the viewport bottom. Computed in
    # content coordinates (visualRect is viewport-relative at the current bar
    # position; scrollTo's position hints do not express this landing).
    view.setCurrentIndex(model.index(0))
    vr0 = view.visualRect(model.index(0))
    bar.setValue(vr0.top() + bar.value() + vr0.height() + 1 - view.viewport().height())
    assert _settle(rig, lambda: bool(consumed)), "head visible opened the gate"
    assert bar.value() > OLDER_PREFETCH_PX, "stuck above the px prefetch zone"
    assert model.rowCount() == 200, "the absorbed fetcher applied no page"
    view.set_older_fetcher(None)  # controller synchronous path

    # Up at row 0: QAbstractItemView cannot move further, so it IGNORES the
    # event entirely (the literal "lost key press") - the view-level check
    # after super() still has to open the gate
    up = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
    view.keyPressEvent(up)
    assert _settle(rig, lambda: model.rowCount() == 400), "a stuck press still loads"
    assert view.can_load_older() is True, "the fake walk needs one more page"
    fcard = model.card_at(view.currentIndex().row())
    assert fcard is not None and "msg_big" in fcard.message_ids, (
        "the re-key prepend must re-map card focus onto the merged turn card"
    )

    # from there navigation walks normally again (current shifted down with
    # the prepend); reaching the top by wheel-style jump pulls the last page
    bar.setValue(0)
    assert _settle(rig, lambda: model.rowCount() == 450)
    assert view.can_load_older() is False


def _giant_boundary_history() -> list[dict[str, object]]:
    """A turn whose unfolded card is taller than the viewport, opening exactly
    at an older-page boundary: the page ends with the giant record, the window
    starts on the boundary interlude + turn stub behind it (the QMN merge
    shape). 65 records; window=63 opens the window on msg_syn."""
    body = "giant line " + ("abcdefghij " * 12)
    parts = [{"type": "text", "text": "\n".join(body for _ in range(15))} for _ in range(5)]
    out: list[dict[str, object]] = [
        # older page (arrives with load_older): the turn starts with the giant
        {"id": "msg_u0", "type": "user", "text": "kick", "time": {"created": 10}},
        {
            "id": "msg_big",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": parts,
        },
        # window head: the interlude card and the turn stub behind it
        {
            "id": "msg_syn",
            "type": "synthetic",
            "text": "injected context",
            "time": {"created": 12},
        },
        {
            "id": "msg_b1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 13},
            "content": [{"type": "text", "text": "tail"}],
        },
        # tail: enough small cards that the window overflows the viewport
        {"id": "msg_u1", "type": "user", "text": "one", "time": {"created": 20}},
    ]
    for i in range(60):
        out.append(
            {"id": f"msg_q{i}", "type": "user", "text": f"post {i}", "time": {"created": 30 + i}}
        )
    return out


def test_up_walk_through_a_re_keyed_giant_turn_hands_the_cursor_to_the_view(
    qapp: QApplication,
) -> None:
    """The reported single frozen spot, in miniature (the live session runs the
    same shape inside 200-card windows): the Up walk carries the cursor onto
    the window head card while the read position stays lower; an older page
    merges that head card (an interlude + a turn stub) into the page's giant
    unfolded turn card - a row TALLER than the viewport sitting entirely
    above the read position. QListView answers no further Up (nothing above
    row 0 to offer) and the prefetch gate reads the far-below anchor row, so
    the walk froze until Down dragged the cursor back. The anchor restore must
    hand the cursor to the restored top card, and the next Up must move it."""
    rig = Rig(qapp, history=_giant_boundary_history())  # type: ignore[arg-type]
    rig.store.load_session("ses_1", force=True, window=63)
    model, view = rig.model, rig.view
    bar = view.verticalScrollBar()
    assert [c.id for c in model.cards()][:3] == ["msg_syn", "msg_b1", "msg_u1"]
    assert bar.maximum() > 0, "the window must overflow the viewport"

    # walk steady state: cursor on the head card, read position lower down
    view.setCurrentIndex(model.index(0))
    bar.setValue(bar.maximum() // 2)
    view.doItemsLayout()
    assert view.visualRect(model.index(0)).bottom() < 0, "head card entirely above"

    assert rig.controller.load_older() == 2  # [msg_u0, msg_big]
    merged = model.card_at(1)
    assert merged is not None
    assert merged.message_ids == ["msg_big", "msg_syn", "msg_b1"], "both heads absorbed"

    # the frozen state was: currentIndex on the merged giant, invisible. The
    # hand-off parks it on the restored top card instead - wait for the
    # deferred restore slot AND the geometry heal to settle (freshly measured
    # rows above still move the visualRect slots for a beat), then assert.
    def cursor_on_screen() -> bool:
        cur = view.currentIndex()
        if not cur.isValid() or view._anchor_ids:
            return False
        vr = view.visualRect(cur)
        vp = view.viewport().rect()
        return vr.isValid() and vr.bottom() >= vp.top() and vr.top() <= vp.bottom()

    assert _settle(rig, cursor_on_screen), "the cursor was handed onto the read position"
    cur = view.currentIndex()
    assert cur.row() > 1, "the cursor was handed off the merged head card"

    # and the walk continues on the very next press
    row = cur.row()
    _key(rig, Qt.Key.Key_Up)
    assert view.currentIndex().row() != row, "the next Up moves the walk"


def test_mid_window_key_navigation_never_prefetches(qapp: QApplication) -> None:
    """The other side of the gate: arrow keys walking currentIndex through the
    middle of the window must not pull pages, even though every press re-runs
    the check."""
    rig = Rig(qapp, history=long_history(450))
    calls: list[int] = []
    rig.view.set_older_fetcher(lambda: calls.append(1))
    rig.view.setCurrentIndex(rig.model.index(100, 0))
    bar = rig.view.verticalScrollBar()
    assert 0 < bar.value() < bar.maximum(), "row 100 parks mid-range"

    for _ in range(4):
        _key(rig, Qt.Key.Key_Up)
    _key(rig, Qt.Key.Key_Down)
    _settle(rig, lambda: True, timeout_ms=150)

    assert rig.model.rowCount() == 200, "no page from middle navigation"
    assert not calls, "the gate stayed closed mid-window"


def test_rekeyed_head_prepend_keeps_card_focus(qapp: QApplication) -> None:
    """Card focus (currentIndex - item focus exists despite NoSelection, the
    Up/Down cursor walks it) must follow the card across a re-key prepend:
    QListView shifts by RAW rows, and the re-key diff (insert prefix at 1,
    remove stub at 0) nets the cursor onto a different card. The view must
    re-map it to the merged turn card."""
    turn_hist: list[dict[str, object]] = [
        {"id": "msg_u1", "type": "user", "text": "one", "time": {"created": 10}},
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": [{"type": "text", "text": "part 1"}],
        },
        {
            "id": "msg_a2",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 12},
            "content": [{"type": "text", "text": "part 2"}],
        },
        {
            "id": "msg_a3",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 13},
            "content": [{"type": "text", "text": "part 3"}],
        },
        {"id": "msg_u2", "type": "user", "text": "two", "time": {"created": 20}},
    ]
    rig = Rig(qapp, history=turn_hist)  # type: ignore[arg-type]
    rig.store.load_session("ses_1", force=True, window=3)  # head stub: [a2, a3]
    model, view = rig.model, rig.view
    assert [c.id for c in model.cards()] == ["msg_a2", "msg_u2"]
    view.setCurrentIndex(model.index(0, 0))  # card focus on the stub head

    assert rig.controller.load_older() == 2

    QTest.qWait(80)
    rig.app.processEvents()
    cur = view.currentIndex()
    assert cur.isValid(), "the card focus must not be dropped"
    card = model.card_at(cur.row())
    assert card is not None and card.id == "msg_a1", "focus follows the stub into its merged card"
    assert "msg_a2" in card.message_ids


def test_plain_prepend_keeps_card_focus_on_the_same_card(qapp: QApplication) -> None:
    """The view's focus re-map must not interfere with the shift QListView
    performs correctly itself: a pure head insertion walks currentIndex by the
    page size and the cursor lands on the SAME card it started on."""
    rig = Rig(qapp, history=long_history(250))
    rig.view.setCurrentIndex(rig.model.index(0, 0))
    head = rig.model.card_at(0)
    assert head is not None and head.id == "msg_h50"

    assert rig.controller.load_older() == 50

    QTest.qWait(80)
    rig.app.processEvents()
    cur = rig.view.currentIndex()
    assert cur.row() == 50
    card = rig.model.card_at(cur.row())
    assert card is not None and card.id == "msg_h50"


def _boundary_history() -> list[dict[str, object]]:
    """Injected record at a turn boundary + a turn stub behind it: the window
    head is a standalone interlude card (see the absorb tests)."""
    return [
        {"id": "msg_u0", "type": "user", "text": "zero", "time": {"created": 10}},
        {
            "id": "msg_a0",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": [{"type": "text", "text": "part one"}],
        },
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 12},
            "content": [{"type": "text", "text": "part two"}],
        },
        {"id": "msg_syn", "type": "synthetic", "text": "injected context", "time": {"created": 13}},
        {
            "id": "msg_a2",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 14},
            "content": [{"type": "text", "text": "part three"}],
        },
        {
            "id": "msg_a3",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 15},
            "content": [{"type": "text", "text": "part four"}],
        },
        {"id": "msg_idle0", "type": "idle", "time": {"created": 16}},
        {"id": "msg_u1", "type": "user", "text": "one", "time": {"created": 20}},
        {
            "id": "msg_a4",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 21},
            "content": [{"type": "text", "text": "answer two"}],
        },
        {"id": "msg_idle1", "type": "idle", "time": {"created": 22}},
    ]


def _chain_history() -> list[dict[str, object]]:
    """Twenty records whose window head swallows two head cards at the page
    boundary, with enough older records left for a second page to follow."""

    def asst(mid: str, created: int, text: str = "answer") -> dict[str, object]:
        return {
            "id": mid,
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": created},
            "content": [{"type": "text", "text": text}],
        }

    out: list[dict[str, object]] = [
        {"id": "msg_u0", "type": "user", "text": "q0", "time": {"created": 10}},
        asst("msg_a0", 11),
        asst("msg_a1", 12),
        {"id": "msg_idle0", "type": "idle", "time": {"created": 13}},
        {"id": "msg_u1", "type": "user", "text": "q1", "time": {"created": 20}},
        asst("msg_a2", 21),
        {"id": "msg_syn", "type": "synthetic", "text": "injected", "time": {"created": 22}},
        asst("msg_a3", 23),
        {"id": "msg_c2", "type": "compaction", "time": {"created": 24}},
        asst("msg_a4", 25),
        {"id": "msg_idle1", "type": "idle", "time": {"created": 26}},
        {"id": "msg_u2", "type": "user", "text": "q2", "time": {"created": 30}},
        asst("msg_a5", 31),
        asst("msg_a6", 32),
        {"id": "msg_idle2", "type": "idle", "time": {"created": 33}},
        {"id": "msg_u3", "type": "user", "text": "q3", "time": {"created": 40}},
        asst("msg_a7", 41),
        {"id": "msg_syn2", "type": "synthetic", "text": "injected again", "time": {"created": 42}},
        asst("msg_a8", 43),
        {"id": "msg_idle3", "type": "idle", "time": {"created": 44}},
    ]
    return out


def test_older_page_absorbs_interlude_card_and_turn_stub_at_the_boundary(
    qapp: QApplication,
) -> None:
    """The boundary a giant session keeps producing: the window opens ON a
    boundary interlude record, so that record renders as its own standalone card
    and the turn stub behind it is a second card. An older page opens that same
    turn earlier, and the mapper folds the interlude AND the stub into the page's
    turn card - TWO head cards vanish into one. Tolerating only a single
    re-keyed head (the original item-10 shape) pushed this into the fallback
    diff: a modelReset, which throws away the card focus and the read position
    (the "focus disappears on the interlude card" report)."""
    boundary_hist: list[dict[str, object]] = [
        {"id": "msg_u0", "type": "user", "text": "zero", "time": {"created": 10}},
        {
            "id": "msg_a0",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": [{"type": "text", "text": "part one"}],
        },
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 12},
            "content": [{"type": "text", "text": "part two"}],
        },
        {"id": "msg_syn", "type": "synthetic", "text": "injected context", "time": {"created": 13}},
        {
            "id": "msg_a2",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 14},
            "content": [{"type": "text", "text": "part three"}],
        },
        {
            "id": "msg_a3",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 15},
            "content": [{"type": "text", "text": "part four"}],
        },
        {"id": "msg_idle0", "type": "idle", "time": {"created": 16}},
        {"id": "msg_u1", "type": "user", "text": "one", "time": {"created": 20}},
        {
            "id": "msg_a4",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 21},
            "content": [{"type": "text", "text": "answer two"}],
        },
        {"id": "msg_idle1", "type": "idle", "time": {"created": 22}},
    ]
    rig = Rig(qapp, history=boundary_hist)  # type: ignore[arg-type]
    # window starts exactly on the injected record: [syn][a2,a3 stub][u1][a4]
    rig.store.load_session("ses_1", force=True, window=7)
    assert [c.id for c in rig.model.cards()] == ["msg_syn", "msg_a2", "msg_u1", "msg_a4"]
    rig.inserted.clear()
    rig.removed.clear()
    resets: list[int] = []
    _ = rig.model.modelReset.connect(lambda: resets.append(1))

    assert rig.controller.load_older() == 3  # [u0, a0, a1]

    assert [c.id for c in rig.model.cards()] == ["msg_u0", "msg_a0", "msg_u1", "msg_a4"]
    merged = rig.model.card_at(1)
    assert merged is not None
    assert merged.message_ids == ["msg_a0", "msg_a1", "msg_syn", "msg_a2", "msg_a3"]
    assert not resets, "the absorbed head run inserts + removes, never resets"
    assert rig.inserted == [(1, 2)]
    assert rig.removed == [(0, 0), (2, 2)], "the swallowed heads drop after the prefix lands"


def test_card_focus_follows_a_card_absorbed_at_the_boundary(qapp: QApplication) -> None:
    """Card focus must follow a card that stopped existing as a row: the turn
    stub (and the interlude in front of it) both fold into the page's turn card,
    and currentIndex re-parks on that merged card instead of dying with the
    removed rows."""
    rig = Rig(qapp, history=_boundary_history())  # type: ignore[arg-type]
    rig.store.load_session("ses_1", force=True, window=7)
    model, view = rig.model, rig.view
    row = model.row_of("msg_a2")  # the absorbed turn stub
    assert row == 1
    view.setCurrentIndex(model.index(row, 0))

    assert rig.controller.load_older() == 3

    assert _settle(rig, lambda: view.currentIndex().row() == 1)
    card = model.card_at(view.currentIndex().row())
    assert card is not None and card.id == "msg_a0"
    assert "msg_a2" in card.message_ids


def test_chained_page_applies_keep_the_merged_card_focus(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages can arrive faster than the debounced re-anchor slot runs (the view
    prefetches as soon as the head card is visible). The card captured for the
    first apply still names the reader's card after the second one - it lives on
    inside the merged turn card - so the second diff must NOT re-capture from the
    row Qt parked at the removal position: re-capturing there is what dropped the
    cursor many turns away from where it was reading."""
    monkeypatch.setattr(store_mod, "HISTORY_WINDOW", 4)  # page size: 4 records
    rig = Rig(qapp, history=_chain_history())  # type: ignore[arg-type]
    rig.store.load_session("ses_1", force=True, window=12)
    model, view = rig.model, rig.view
    assert [c.id for c in model.cards()] == [
        "msg_c2",
        "msg_a4",
        "msg_u2",
        "msg_a5",
        "msg_u3",
        "msg_a7",
    ]
    view.setCurrentIndex(model.index(model.row_of("msg_a4"), 0))
    resets: list[int] = []
    _ = model.modelReset.connect(lambda: resets.append(1))

    assert rig.controller.load_older() == 4  # boundary absorb (k=2)
    assert rig.controller.load_older() == 4  # plain prepend, both before settling

    assert _settle(rig, lambda: view.currentIndex().isValid())
    card = model.card_at(view.currentIndex().row())
    assert card is not None and card.id == "msg_a2", "focus stayed with the turn it was in"
    assert "msg_a4" in card.message_ids
    assert not resets


def test_fallback_model_reset_restores_card_focus_and_read_position(
    qapp: QApplication,
) -> None:
    """Any full reset (the diff's mid-list-divergence fallback, a forced
    re-load) throws currentIndex away and parks the scrollbar wherever Qt likes -
    the view snapshots the read position and the focused card while the rows are
    still alive and re-applies both against the rebuilt list, by card id."""
    rig = Rig(qapp, history=long_history(300))
    model, view = rig.model, rig.view
    view._maybe_load_older = lambda: None  # this test pages nothing: pure reset
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)  # mid-read: not pinned to the tail
    assert _settle(rig, lambda: not view._is_pinned())
    view.doItemsLayout()  # a programmatic setValue desyncs indexAt (see above)
    vp_h = view.viewport().height()
    # the read position as the VIEW itself reads it (the very call a reset
    # snapshot makes): the probe point can miss when a card edge or the 10px
    # card spacing sits under it - then the center row is the anchor
    vp = view.viewport().rect()
    anchor_row = view.indexAt(QPoint(vp.left() + 24, vp.top() + 4)).row()
    if anchor_row < 0:
        anchor_row = view.indexAt(vp.center()).row()
    assert 5 < anchor_row < model.rowCount() - 5, "the mid-list read sits mid-list"
    anchor_top = view.visualRect(model.index(anchor_row, 0)).top()
    # (the top probe row may hang 10px above the edge - the snapshot stores that
    # negative offset and the restore reproduces the very same clipping)
    assert anchor_top < vp_h, "the anchor card is inside the read"
    anchor_card = model.card_at(anchor_row)
    assert anchor_card is not None
    anchor_id = str(anchor_card.id)
    focus_row = anchor_row + 2
    view.setCurrentIndex(model.index(focus_row, 0))
    focus_card = model.card_at(focus_row)
    assert focus_card is not None
    saved_id = str(focus_card.id)
    dropped_row = anchor_row - 3  # well above the read position
    assert dropped_row > 0

    # a divergent rebuild: a card well ABOVE the read position disappears - the
    # shape the structural prepend pass refuses (nothing above it absorbed it),
    # so the diff falls back to a full reset
    cards = model.cards()
    rebuilt = [*cards[:dropped_row], *cards[dropped_row + 1 :]]
    model.set_rows(rebuilt, {c.id: 0 for c in rebuilt})
    assert not view.currentIndex().isValid(), "Qt drops the current index on a reset"

    assert _settle(rig, lambda: view.currentIndex().isValid())
    card = model.card_at(view.currentIndex().row())
    assert card is not None and card.id == saved_id, "the reset kept the focused card"
    row = model.row_of(anchor_id)
    assert row == anchor_row - 1, "the removed row shifted everything below it once"
    assert model.row_of(saved_id) == focus_row - 1, "the focus shift was not applied twice"
    # the read position survived: the anchor card is back at the very spot it
    # held before the reset (QListView's follow-up Adjust pass may still nudge
    # the scrollbar a little after our restore - same tolerance as above)
    assert _settle(
        rig,
        lambda: abs(view.visualRect(model.index(row, 0)).top() - anchor_top) <= 12,
    ), "the anchor card held its place on screen"
    got = view.indexAt(QPoint(vp.left() + 24, vp.top() + 4)).row()
    if got < 0:
        got = view.indexAt(vp.center()).row()
    assert got == row, "the same card is at the top of the read again"


def test_head_gone_accepts_only_absorbed_or_vanished_cards() -> None:
    """The safety property of the widened structural pass: head rows may be
    dropped only when the merged card ahead of the surviving run carries their
    message ids, or when their ids left the rebuilt list entirely. An id that
    reappears elsewhere means a reshuffle - and that must keep going through the
    reset path, never silently deleting rows."""
    from opencode_qt.cards import MessageCard

    gone = [MessageCard(id="msg_x", role="synthetic", message_ids=["msg_x"])]
    pos = {"msg_x": 3, "msg_p": 0, "msg_q": 1}
    merged = MessageCard(id="msg_p", role="assistant", message_ids=["msg_p", "msg_x"])
    assert ChatController._head_gone(merged, gone, pos), "absorbed into the turn card"
    assert ChatController._head_gone(None, [MessageCard(id="msg_gone", role="user")], pos)
    assert not ChatController._head_gone(None, gone, pos), "id reappears elsewhere"
    not_a_turn = MessageCard(id="msg_p", role="user", message_ids=["msg_p", "msg_x"])
    assert not ChatController._head_gone(not_a_turn, gone, pos), "only turn cards absorb"


def test_older_page_repaints_nothing_but_the_prepended_block(qapp: QApplication) -> None:
    """Perf (the live «стопится» report): on a page of older records the
    unchanged stretch of the feed comes back from the segment mapper cache as
    the SAME card objects, so the controller reuses their revisions - no
    re-hash of 25k blocks, no dataChanged storm over rows the user is
    reading; older rows land as a pure insertion."""
    rig = Rig(qapp, history=long_history(120))
    rig.store.load_session("ses_1", force=True, window=60)
    rig.controller.sync_now()
    model = rig.model
    before_cards = {c.id: c for c in model.cards()}
    before_revs = {cid: model.revision_of(cid) for cid in before_cards}
    rig.changed.clear()
    rig.inserted.clear()

    assert rig.controller.load_older() == 60

    after = {c.id: c for c in model.cards()}
    assert len(after) == 120
    for cid, card in before_cards.items():
        assert after[cid] is card, "unchanged cards are the same objects"
        assert model.revision_of(cid) == before_revs[cid], "revisions carried over"
    assert rig.changed == [], "no repaint signals outside the prepended region"
    assert rig.inserted, "older rows arrived as an insertion, not a reset"


def test_user_fold_survives_older_page_on_a_cached_card(qapp: QApplication) -> None:
    """The _touched journal behind the stable-card skip: a card the user
    just folded is recomputed by the full pristine-reset + override machinery
    on the next rebuild even though the segment cache hands back the same
    object - a page of older records must never quietly rewrite fold state."""
    hist: list[dict[str, Any]] = [
        *long_history(40),
        {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 900}},
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 901},
            "content": [
                {
                    "type": "tool",
                    "id": f"t{i}",
                    "name": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": f"ls {i}"},
                        "content": [{"type": "text", "text": "ok"}],
                    },
                }
                for i in range(6)
            ],
        },
    ]
    rig = Rig(qapp, history=hist)
    rig.store.load_session("ses_1", force=True, window=3)
    rig.controller.sync_now()
    assert rig.controller.set_card_collapsed("msg_a1", False) is None
    card = next(c for c in rig.model.cards() if c.id == "msg_a1")
    assert not card.collapsed, "the user expanded the folded giant turn"

    assert rig.controller.load_older() == 39  # 42 records, window 3 → the rest

    after = next(c for c in rig.model.cards() if c.id == "msg_a1")
    assert after is card and not after.collapsed, "the older page kept the user's fold"
    assert any(c.id == "msg_h0" for c in rig.model.cards()), "the full walk applied"


# ---------------------------------------------------- drag-text selection (clipboard)
SELECT_LONG = "Выделение текста мышью в карточке автоматически кладёт диапазон в клипборд."


def _body_points(rig: Rig, row: int = 0) -> tuple[QPoint, QPoint]:
    opt = rig.option_for(row)
    lay = rig.view.delegate.layout_for(rig.model.index(row), opt)
    assert lay is not None and lay.entries and lay.entries[0].body_rect is not None
    br = lay.entries[0].body_rect
    base = opt.rect.topLeft() + br.topLeft()
    return base + QPoint(6, 6), base + QPoint(96, 6)


def _send(vp, pos: QPoint, et: QEvent.Type, button=Qt.MouseButton.NoButton) -> None:
    _ = QApplication.sendEvent(vp, _mouse(et, pos, button))


def test_drag_selection_copies_range(qapp: QApplication) -> None:
    rig = Rig(
        qapp,
        history=[{"id": "msg_l1", "type": "user", "text": SELECT_LONG, "time": {"created": 10}}],
    )
    copied: list[int] = []
    _ = rig.view.copied.connect(copied.append)
    p0, p1 = _body_points(rig)
    vp = rig.view.viewport()
    _send(vp, p0, QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
    _send(vp, p1, QEvent.Type.MouseMove, Qt.MouseButton.LeftButton)
    _send(vp, p1, QEvent.Type.MouseButtonRelease, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    clip = QApplication.clipboard().text()
    assert clip in SELECT_LONG and len(clip) > 3, f"copied {clip!r}"
    assert copied == [len(clip)]
    # the wash stays visible after release so the reader sees what was copied
    assert rig.view.delegate._sel is not None


def test_click_in_body_clears_and_never_copies(qapp: QApplication) -> None:
    rig = Rig(
        qapp,
        history=[{"id": "msg_l1", "type": "user", "text": SELECT_LONG, "time": {"created": 10}}],
    )
    QApplication.clipboard().setText("SENTINEL")
    p0, _p1 = _body_points(rig)
    vp = rig.view.viewport()
    _send(vp, p0, QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
    _send(vp, p0, QEvent.Type.MouseButtonRelease, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert QApplication.clipboard().text() == "SENTINEL"
    assert rig.view.delegate._sel is None


def test_drag_from_first_char_includes_it(qapp: QApplication) -> None:
    """Regression (user report 2026-12-27): the anchor search used to land on
    the right boundary of the pressed cell, so a press on character k always
    anchored at k+1 - the first character of a line could never enter the
    selection. Now the press anchors to the nearer boundary."""
    from opencode_qt.chat_delegate import _token_rects

    rig = Rig(
        qapp,
        history=[{"id": "msg_l1", "type": "user", "text": SELECT_LONG, "time": {"created": 10}}],
    )
    opt = rig.option_for(0)
    lay = rig.view.delegate.layout_for(rig.model.index(0), opt)
    assert lay is not None and lay.entries
    entry = lay.entries[0]
    doc = entry.doc
    br = entry.body_rect
    assert doc is not None and br is not None
    r0 = _token_rects(doc, 0, len(SELECT_LONG))[0]
    p0 = opt.rect.topLeft() + br.topLeft() + r0.topLeft().toPoint() + QPoint(1, 1)
    vp = rig.view.viewport()
    _send(vp, p0, QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
    _send(vp, p0 + QPoint(60, 0), QEvent.Type.MouseMove, Qt.MouseButton.LeftButton)
    _send(vp, p0 + QPoint(60, 0), QEvent.Type.MouseButtonRelease, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    clip = QApplication.clipboard().text()
    assert clip.startswith(SELECT_LONG[0]), f"first char lost: {clip!r}"


def test_selection_wash_aligns_with_ink_on_indented_list_lines(qapp: QApplication) -> None:
    """Pixel-level guard (user report 2026-12-27): the highlight wash used to
    double-count the line indent on list blocks (cursorToX already reports
    positions on the line's drawn offset), shifting every band right of the
    ink. Render the doc headless and compare band left edges against glyph ink."""
    from PySide6.QtGui import QImage, QPainter

    from opencode_qt.chat_delegate import _token_rects

    md = (
        "- вложенный пункт из длинного текста, который гарантированно переносится "
        "на вторую строку здесь и дальше,\n"
        "  - подпункт второго уровня ещё длиннее, чтобы он тоже перенёсся.\n"
    )
    rig = Rig(
        qapp,
        history=[
            {
                "id": "m1",
                "type": "assistant",
                "content": [{"type": "text", "text": md}],
                "time": {"created": 10},
            }
        ],
    )
    opt = rig.option_for(0)
    lay = rig.view.delegate.layout_for(rig.model.index(0), opt)
    assert lay is not None and lay.entries
    doc = lay.entries[0].doc
    assert doc is not None
    doc.setTextWidth(860)  # wrap like the card column so lines match the wash rects
    img = QImage(900, 700, QImage.Format.Format_RGB32)
    # black backdrop: the rig's palette may be dark (white ink), light unknown
    img.fill(Qt.GlobalColor.black)
    painter = QPainter(img)
    doc.drawContents(painter)
    painter.end()
    checked = 0
    block = doc.firstBlock()
    while block.isValid():
        layout = block.layout()
        br = doc.documentLayout().blockBoundingRect(block)
        if layout is not None and layout.lineCount():  # pyright: ignore[reportUnnecessaryComparison] - stubs lie
            rects = _token_rects(doc, block.position(), block.length() - 1)
            for i in range(layout.lineCount()):
                ln = layout.lineAt(i)
                if not ln.isValid() or ln.textLength() == 0:
                    continue
                y = int(br.y() + ln.y() + ln.height() / 2)
                band = next((r for r in rects if abs(r.y() - (br.y() + ln.y())) < 2), None)
                assert band is not None, f"line {i} has no wash rect"
                ink = next(
                    (
                        x
                        for x in range(int(ln.x()), img.width())
                        if img.pixelColor(x, y).lightness() > 128
                    ),
                    None,
                )
                assert ink is not None, f"line {i} has no ink"
                assert abs(band.x() - ink) <= 3, f"line {i}: band {band.x():.0f} vs ink {ink}"
                checked += 1
        block = block.next()
    assert checked >= 2, "need wrapped list lines for the indent to show up"
