"""ChatListView - QListView tuned for chat cards (Этап 3).

Wires ``ChatController.model`` + ``RecursiveCardDelegate`` and provides the
resize → debounced relayout path: on width change the delegate's layout cache
is dropped and every row is ``dataChanged``-touched with SizeHintRole so the
view re-queries heights for the new width. Also owns the right-click context
menu (C19): the action set is composed per hit target - block -> card ->
empty viewport - reusing the delegate's layout for hit testing. A folded
turn card (C20) paints head + one synthetic summary line whose entry id is
the bare card id, so clicks and menus address the card, not a block. Lazy
history (ROADMAP item 10): nearing the top, the view requests the next older
page and anchors the read position across the head insertion (capture while
the model is intact, re-anchor once the new rows are laid out).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from typing import Any

from PySide6.QtCore import (
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QKeyEvent, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QListView,
    QMenu,
    QStyleOptionViewItem,
    QToolButton,
)

from .cards import MessageCard
from .chat_controller import HEAD_ABSORB_MAX, ChatController
from .chat_delegate import RecursiveCardDelegate
from .chat_model import iter_blocks

#: module diagnostics logger (D24): DEBUG enables the geometry audit timer
logger = logging.getLogger(__name__)
RELAYOUT_DEBOUNCE_MS = 120
#: C10b: how long stale row slots wait for a batched touch after paint
#: flagged them (one model signal per scroll burst, not per row)
STALE_TOUCH_DEBOUNCE_MS = 80
STICKY_SLACK_PX = 40
#: lazy history (ROADMAP item 10): how close to the top of the scroll a page
#: of older messages starts prefetching (a few cards of lead time)
OLDER_PREFETCH_PX = 600
#: debounce for both halves of the lazy-history cycle (request the page /
#: re-anchor after it lands); 0ms variants proved flaky under a busy view
OLDER_LOAD_DEBOUNCE_MS = 25
#: how many card ids from the top edge act as anchor candidates when an older
#: page re-keys / swallows the window's head cards (C16: a mid-turn window
#: start merges into the turn's first card, and a boundary interlude card in
#: front of that stub is swallowed with it); the first candidate still present
#: wins, so the list must outlast the widest swallow the controller accepts
_ANCHOR_CANDIDATES = HEAD_ABSORB_MAX + 2


class ChatListView(QListView):
    #: a path/link inside a card was clicked: (absolute path, 1-based line or 0)
    fileRequested: Signal = Signal(str, int)
    #: drag-selection in a card was released on a range: copied char count
    copied: Signal = Signal(int)

    def __init__(self, controller: ChatController, parent: Any | None = None) -> None:
        super().__init__(parent)
        self._controller: ChatController = controller
        self._pinned: bool = True
        # (card id, was-visible-before) while a "Collapse card" fold still
        # owes a selection-realignment pass (cleared by any reader input)
        self._fold_fix: tuple[str, bool, int] | None = None
        self._delegate: RecursiveCardDelegate = RecursiveCardDelegate(
            on_toggle=controller.toggle_collapse, parent=self
        )
        self.setItemDelegate(self._delegate)
        self.setModel(controller.model)
        _ = self._delegate.fileRequested.connect(self.fileRequested.emit)
        _ = self._delegate.copied.connect(self.copied.emit)

        self.setWrapping(False)
        self.setFlow(QListView.Flow.TopToBottom)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        # rows are NOT selectable on purpose (user report): selecting a row on
        # click made QListView scroll the current (often taller than viewport)
        # row to the top - every click jumped the view; and nothing downstream
        # consumed the selection anyway - cards act purely via the delegate.
        # Click-selection exists now but stays off the Qt selection machinery:
        # it moves currentIndex directly with the bar parked (see
        # _select_card_at), so the same jump cannot come back
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setUniformItemSizes(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setSpacing(6)
        self.setMouseTracking(True)
        # C19: the action set depends on the element under the cursor
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        _ = self.customContextMenuRequested.connect(self._on_context_menu)

        self._relayout_timer: QTimer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(RELAYOUT_DEBOUNCE_MS)
        _ = self._relayout_timer.timeout.connect(self.relayout_now)

        # C10b self-heal inbox: rows whose paint (via delegate.layoutStale)
        # showed the view's row slot lagging the fresh layout. Paint events
        # must not call into the model (re-entrancy), so rows accumulate here
        # and one debounced touch re-flows the whole batch at once.
        self._stale_rows: set[int] = set()
        self._stale_timer: QTimer = QTimer(self)
        self._stale_timer.setSingleShot(True)
        self._stale_timer.setInterval(STALE_TOUCH_DEBOUNCE_MS)
        _ = self._stale_timer.timeout.connect(self._flush_stale_rows)
        _ = self._delegate.layoutStale.connect(self._on_layout_stale)

        # --- sticky scroll: stay pinned at the bottom while new cards land,
        # otherwise offer a floating "jump down" button with a counter
        self._new_below: int = 0
        self._down_btn: QToolButton = QToolButton(self)
        self._down_btn.setText("\u2193")
        self._down_btn.setAccessibleName("scroll-to-bottom")
        self._down_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._down_btn.hide()
        _ = self._down_btn.clicked.connect(self._jump_to_bottom)
        bar = self.verticalScrollBar()
        self._bar_max: int = 0
        _ = bar.valueChanged.connect(self._on_bar_value)
        _ = bar.rangeChanged.connect(self._on_range_changed)
        # model() is set above; stubs type it non-None, the guard is noise
        _ = self.model().rowsInserted.connect(self._on_rows_inserted)
        # lazy history (ROADMAP item 10): remember the read position right
        # before an older page splices in, re-anchor once the new rows laid out
        self._older_fetcher: Callable[[], None] | None = None
        self._older_pending: bool = False
        self._anchor_ids: list[str] = []
        self._anchor_top_px: int = 0
        # 25ms debounce timers (not 0ms: a zero-interval timer started from
        # inside the model-change cascade can starve behind the view's own
        # posted-event stream - empirically it fired only much later)
        self._older_load_timer: QTimer = QTimer(self)
        self._older_load_timer.setSingleShot(True)
        self._older_load_timer.setInterval(OLDER_LOAD_DEBOUNCE_MS)
        _ = self._older_load_timer.timeout.connect(self._load_older)
        self._older_restore_timer: QTimer = QTimer(self)
        self._older_restore_timer.setSingleShot(True)
        self._older_restore_timer.setInterval(OLDER_LOAD_DEBOUNCE_MS)
        _ = self._older_restore_timer.timeout.connect(self._restore_anchor)
        _ = self.model().rowsAboutToBeInserted.connect(self._capture_anchor)
        _ = self.model().modelReset.connect(self._clear_anchor)
        # card focus (currentIndex): rows spliced by a page apply shift it by
        # RAW ROW position - the re-key branch (insert prefix at 1, then
        # remove stub head at 0) nets out on a different card. Remember which
        # card current was BEFORE Qt's row bookkeeping touches it, re-map in
        # the deferred slot (item focus exists despite NoSelection: the
        # Up/Down cursor walks it, and the user calls it the card focus).
        # ``_focus_captured`` = "this diff already recorded its card" (a diff
        # splices several times; only the first mutation sees the unshifted
        # row); ``_focus_lost_id`` = the card the deferred slot still owes a
        # re-map to. The two must stay independent: sharing one field made a
        # previous burst's pending id swallow the NEXT diff's capture (a chained
        # page apply remapped a stale card - the "focus jumps to an older card"
        # report), and ``_focus_resolves`` keeps that target while it still
        # exists (directly or inside a merged card) instead of letting a later
        # diff overwrite it with whatever row Qt parked at the removal site.
        self._focus_lost_id: str = ""
        self._focus_captured: bool = False
        self._focus_from_reset: bool = False
        # one capture per DIFF, not per debounce window: the controller brackets
        # every diff it writes into the model, so back-to-back diffs (a forced
        # re-load straight into a page apply) each get a fresh capture while the
        # several row mutations of ONE diff keep the first one
        _ = self._controller.diffStarted.connect(self._begin_diff_capture)
        _ = self.model().rowsAboutToBeInserted.connect(self._capture_focus_card)
        _ = self.model().rowsAboutToBeRemoved.connect(self._capture_focus_card)
        # The fallback diff (mid-list divergence) and any forced re-load do a
        # full modelReset: QListView throws currentIndex away and parks the
        # scrollbar wherever it likes - the read position AND the card focus
        # both die with it. Take one last snapshot while the rows are alive and
        # re-apply it in the same deferred slot used for page applies: cards
        # that survived the reset by id keep their reader (a session switch
        # matches nothing and stays the clean jump it should be).
        self._reset_snapshot: tuple[list[str], int, str] | None = None
        _ = self.model().modelAboutToBeReset.connect(self._capture_reset_snapshot)
        _ = self.model().modelReset.connect(self._rearm_after_reset)
        # C10: the delegate's layout cache must cover the live working set -
        # a budget below the row count makes the LRU evict layouts QListView
        # is about to ask for again (thrash + resize storms). Just re-aim the
        # budget on model shape changes: layouts made dead by a session
        # switch or a re-keyed card are never touched again, so LRU eviction
        # flushes them on its own - no O(cache) garbage sweep on the UI thread.
        _ = self.model().modelReset.connect(self._sync_cache_budget)
        _ = self.model().rowsInserted.connect(self._sync_cache_budget)
        _ = self.model().rowsRemoved.connect(self._sync_cache_budget)
        self._sync_cache_budget()
        # empty-area presses still reach the view; presses INSIDE cards are
        # consumed by the delegate (see ChatListView.eventFilter for unpinning)
        _ = self.pressed.connect(lambda _i: self._set_pinned(False))  # pyright: ignore[reportUnknownLambdaType]
        self.viewport().installEventFilter(self)

        # level-gated diagnostics (D24): periodic view-vs-delegate geometry
        # audit; enabled when the host configures opencode_qt logging for
        # DEBUG (setup_logging / OPENCODE_QT_DEBUG via the hosts)
        if logger.isEnabledFor(logging.DEBUG):
            self._dbg_timer: QTimer = QTimer(self)
            self._dbg_timer.setInterval(4000)
            _ = self._dbg_timer.timeout.connect(self._audit_rects)
            self._dbg_timer.start()

    # -- sticky scroll ---------------------------------------------------------
    def _is_pinned(self) -> bool:
        bar = self.verticalScrollBar()
        return bar.maximum() - bar.value() <= STICKY_SLACK_PX

    def _set_pinned(self, pinned: bool) -> None:
        self._pinned = pinned
        if pinned:
            self._new_below = 0

    def _sync_cache_budget(self, *_: Any) -> None:
        """Re-aim the delegate's layout-cache budget at the model (C10)."""
        rows = getattr(self.model(), "_rows", [])
        self._delegate.set_layout_budget(len(rows))

    def _on_rows_inserted(self, _parent: QModelIndex, first: int, last: int) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            bar = self.verticalScrollBar()
            # [older-dbg] splice diagnostics: head inserts are the older pages
            logger.debug(
                "[older-dbg] rowsInserted %d..%d val=%d max=%d pinned=%s below=%d",
                first,
                last,
                bar.value(),
                bar.maximum(),
                self._pinned,
                self._new_below,
            )
        if self._anchor_ids:
            # rows exist but are not laid out yet: re-anchor once the view has
            # settled them (the 0ms debounce coalesces one restore per batch)
            self._older_restore_timer.start()
        pinned = self._pinned and self._is_pinned()
        if pinned:
            # rows exist but the view has not laid them out yet: scroll now to
            # the old bottom and let _on_range_changed snap again afterwards
            QTimer.singleShot(0, self.scroll_to_bottom)
            self._new_below = 0
        else:
            bottom_row = self.indexAt(self.viewport().rect().bottomLeft()).row()
            added = last - first + 1
            if bottom_row < 0 or first > bottom_row:
                self._new_below += added
        self._update_badge()

    def _on_range_changed(self, _minimum: int, maximum: int) -> None:
        # growth-driven stickiness: if the range grew while we were parked at
        # the (old) bottom, snap to the new bottom once layout settles
        bar = self.verticalScrollBar()
        snap = (
            maximum > self._bar_max
            and self._pinned
            and bar.value() >= self._bar_max - STICKY_SLACK_PX
        )
        if logger.isEnabledFor(logging.DEBUG):
            # [older-dbg] range/snap diagnostics: a snap fired while the
            # reader was NOT at the old bottom is the "view jumps away on its
            # own" shape (user report 2026-12-27)
            logger.debug(
                "[older-dbg] range max=%d barmax=%d val=%d pinned=%s snap=%s",
                maximum,
                self._bar_max,
                bar.value(),
                self._pinned,
                snap,
            )
        if snap:
            QTimer.singleShot(0, self.scroll_to_bottom)
        self._bar_max = maximum
        self._update_badge()

    def _jump_to_bottom(self) -> None:
        self._set_pinned(True)
        self.scroll_to_bottom()
        self._update_badge()

    def _update_badge(self) -> None:
        at_bottom = self._is_pinned()
        if at_bottom:
            self._set_pinned(True)
        # show whenever NOT at the bottom (user report 2026-12-27): the old
        # gate also demanded _new_below > 0, so a quiet scroll-up - or a
        # scroll-up after messages that landed while pinned - never showed the
        # button although the way down was obviously there. The counter is
        # only a suffix now
        if at_bottom:
            self._down_btn.hide()
        else:
            self._down_btn.setText(f"\u2193 {self._new_below}" if self._new_below else "\u2193")
            self._down_btn.adjustSize()
            vp = self.viewport()
            self._down_btn.move(
                vp.width() - self._down_btn.width() - 12,
                vp.height() - self._down_btn.height() - 12,
            )
            self._down_btn.show()
            self._down_btn.raise_()

    # -- lazy history (ROADMAP item 10) -------------------------------------------
    def set_older_fetcher(self, fetcher: Callable[[], None] | None) -> None:
        """Inject the older-page strategy: the bundled widget runs the REST
        prefetch on a QThreadPool; left unset, the view fetches synchronously
        through the controller (fine for embedders without a pool)."""
        self._older_fetcher = fetcher

    def can_load_older(self) -> bool:
        """True while the store reports an older page for this session."""
        return self._controller.has_older()

    def load_older_now(self) -> None:
        """Force one older page right now (host affordance, tests)."""
        self._older_pending = False
        self._load_older()

    def _on_bar_value(self, _value: int) -> None:
        self._update_badge()
        self._maybe_load_older()

    def _maybe_load_older(self) -> None:
        bar = self.verticalScrollBar()
        if logger.isEnabledFor(logging.DEBUG):
            # [older-dbg] pagination diagnostics (user report 2026-12-27:
            # "old pages stop loading"): the gate inputs on every scroll tick
            logger.debug(
                "[older-dbg] gate pending=%s val=%d max=%d arow=%d has_older=%s",
                self._older_pending,
                bar.value(),
                bar.maximum(),
                self._anchor_row(),
                self._controller.has_older(),
            )
        if self._older_pending:
            return
        # the px zone is not the whole story: with a head card taller than
        # viewport + OLDER_PREFETCH_PX an upward key step ends exactly on its
        # bottom edge (QListView parks current there), leaving the bar above
        # the zone forever - while the first loaded card already fills the
        # viewport. Head-visible means the user is at the start as far as the
        # list can take them: that is late enough to fetch.
        if bar.value() > OLDER_PREFETCH_PX and self._anchor_row() > 0:
            return
        if not self._controller.has_older():
            return
        self._older_pending = True
        # get out of the scrollbar signal: applying the page mutates the model,
        # and the model mutates the scrollbar - Qt dislikes that re-entrancy
        self._older_load_timer.start()

    def _load_older(self) -> None:
        if self._older_pending:
            self._older_pending = False
        if self._older_fetcher is not None:
            self._older_fetcher()
        else:
            _ = self._controller.load_older()

    # -- read-position anchoring across older pages (item 10) --------------------
    def _capture_anchor(self, _parent: QModelIndex, first: int, _last: int) -> None:
        """Rows spliced ABOVE the last row shift the viewport unless anchored:
        while the model is still intact, remember the topmost visible cards'
        ids and how far the top card's top sits above the viewport (usually a
        negative px offset)."""
        if self._anchor_ids or self._is_pinned():
            return
        if first >= self.model().rowCount() - 1:
            return  # tail append: the read position does not move
        ids, top_px = self._visible_read()
        if not ids:
            return
        self._anchor_ids, self._anchor_top_px = ids, top_px

    def _visible_read(self, refresh: bool = True) -> tuple[list[str], int]:
        """The read position as it currently stands on screen: candidate card
        ids from the top visible card down, plus that card's top offset (its
        viewport-relative y). ``refresh`` re-runs the layout first: a scrollbar
        jump invalidates the view's row-coordinate table until the next layout
        pass - probing without it can miss every row (empirically indexAt -> -1
        right after a programmatic setValue). A reset snapshot needs no
        refresh (nothing moved yet) and must not trigger a layout with the
        model mid-reset."""
        if refresh:
            _ = self.doItemsLayout()
        vp = self.viewport().rect()
        row = self.indexAt(QPoint(vp.left() + 24, vp.top() + 4)).row()
        if row < 0:  # a card edge under the probe: try the center
            row = self.indexAt(vp.center()).row()  # PySide6 stubs want an arg
        if row < 0:
            return [], 0
        cards = self._controller.model.cards()
        ids = [c.id for c in cards[row : row + _ANCHOR_CANDIDATES]]
        if not ids:
            return [], 0
        return ids, self.visualRect(self.model().index(row, 0)).top()

    def _focused_card_id(self) -> str:
        """Which card holds currentIndex ("" when nothing is focused)."""
        cur = self.currentIndex()
        if not cur.isValid():
            return ""
        cards = self._controller.model.cards()
        if not 0 <= cur.row() < len(cards):
            return ""
        return cards[cur.row()].id

    def _capture_reset_snapshot(self) -> None:
        """``modelAboutToBeReset``: this is the last moment the old rows - and
        with them the read position and the focused card - still exist. A view
        pinned to the tail follows new messages instead of holding a read
        position, so only the card focus is kept there."""
        ids, top_px = ([], 0) if self._is_pinned() else self._visible_read(refresh=False)
        fid = self._focused_card_id()
        self._reset_snapshot = (ids, top_px, fid) if ids or fid else None

    def _rearm_after_reset(self, *_: Any) -> None:
        """``modelReset`` already ran and ``_clear_anchor`` wiped the live
        state (connection order guarantees this handler follows it): hand the
        snapshot to the deferred restore slot, which identifies everything by
        card id so it works against the rebuilt list."""
        if self._reset_snapshot is None:
            return
        ids, top_px, fid = self._reset_snapshot
        self._reset_snapshot = None
        self._anchor_ids, self._anchor_top_px = ids, top_px
        if fid:
            # a reset-fallback focus restore must not override a focus the user
            # (or a test) set deliberately right after the reset: it only has
            # to catch the case Qt leaves nothing - an invalid currentIndex
            self._focus_lost_id, self._focus_from_reset = fid, True
        self._older_restore_timer.start()

    def _clear_anchor(self, *_: Any) -> None:
        self._anchor_ids = []
        self._anchor_top_px = 0
        self._focus_lost_id = ""
        self._focus_captured = False
        self._focus_from_reset = False

    def _begin_diff_capture(self) -> None:
        """The controller is starting one diff: re-arm the card-focus capture.
        One diff may splice several times (insert the prefix, then drop the
        swallowed head cards) - only its first mutation records the card."""
        self._focus_captured = False

    def _focus_resolves(self) -> bool:
        """Does the card id captured for the pending re-map still name a card -
        directly or as a message inside a merged turn card? While it does, it is
        the faithful target: a chained page apply (several diffs before the
        deferred slot runs) must not replace it with whatever row Qt parked at
        the removal position - that is how the cursor ended up many turns away
        from the card the reader was on."""
        if not self._focus_lost_id:
            return False
        return any(
            card.id == self._focus_lost_id or self._focus_lost_id in card.message_ids
            for card in self._controller.model.cards()
        )

    def _capture_focus_card(self, _parent: QModelIndex, _first: int, _last: int) -> None:
        """A splice is starting: remember WHICH CARD held currentIndex before
        any row bookkeeping (QListView shifts current by raw rows, which lands
        wrong when the diff both inserts above and removes it). The remove
        signal complements diffs that only remove."""
        if self._focus_captured or self._focus_resolves():
            return
        fid = self._focused_card_id()
        if not fid:
            return
        self._focus_lost_id = fid
        self._focus_captured = True
        self._focus_from_reset = False
        self._older_restore_timer.start()  # coalesces with the anchor restore

    def _restore_focus_card(self, saved_id: str, only_if_unset: bool = False) -> None:
        """Point currentIndex back at the card it was on when the change burst
        started. ``only_if_unset`` (the reset fallback) only fills a hole: a
        focus set deliberately after the reset outranks the snapshot."""
        model = self._controller.model
        cards = model.cards()
        cur = self.currentIndex()
        if cur.isValid():
            if only_if_unset:
                return
            if 0 <= cur.row() < len(cards):
                landed = cards[cur.row()]
                if landed.id == saved_id or saved_id in landed.message_ids:
                    return  # the shift landed right (a plain prepend auto-shifts)
        for row, card in enumerate(cards):
            if card.id == saved_id or saved_id in card.message_ids:
                self.setCurrentIndex(model.index(row, 0))
                return
        # the focused card is gone from the window entirely: no faithful
        # mapping exists, leave whatever QListView decided alone

    def _restore_anchor(self) -> None:
        """Put the anchor card back where it was: QListView keeps the scrollbar
        VALUE on a head insertion, which visually pushes the read content down
        out of the window (the classic reversed-chat jump). Heights are only
        settled after the view lays the new rows out, hence the deferred call.
        A candidate list covers the one structural exception: the window's
        head card re-keys when an older page merges it into its turn."""
        fid, from_reset = self._focus_lost_id, self._focus_from_reset
        self._focus_lost_id, self._focus_from_reset = "", False
        self._focus_captured = False
        if fid:
            # focus first: its EnsureVisible drift loses against the anchor
            # position applied just below
            self._restore_focus_card(fid, only_if_unset=from_reset)
        ids, top_px = self._anchor_ids, self._anchor_top_px
        self._anchor_ids = []
        self._anchor_top_px = 0
        if not ids:
            return
        model = self._controller.model
        row = -1
        for i, cid in enumerate(ids):
            row = model.row_of(cid)
            if row >= 0:
                if i:  # only the original card may keep the sub-card offset
                    top_px = 0
                break
        if row < 0:
            return  # every candidate is gone: leave the position alone
        # the view's own layout pass may still sit behind our singleShot -
        # without settled geometry scrollTo cannot see the new rows at all
        self.doItemsLayout()
        idx = model.index(row, 0)
        self.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtTop)
        if top_px:
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() - top_px)
        # the focus card may now sit ENTIRELY off the top: the window head got
        # absorbed into a merged turn card taller than the screen, and the
        # anchor (its first surviving card) restored below it. A cursor parked
        # above the viewport deadlocks the Up walk: QListView has no row above
        # row 0 to offer, so the press moves neither cursor nor scrollbar, and
        # the lazy-history gate reads "not at the start" (the top visible row
        # is far below 0) and never fetches - the single reported spot where
        # Up froze until Down brought the cursor back and Up resumed the
        # scroll. Hand the cursor to the restored top card instead: the very
        # row the reader is looking at, walk continues on the next press.
        # NoUpdate on purpose: a plain setCurrentIndex would answer with an
        # EnsureVisible nudge of its own and undo the anchor position above -
        # and QListView emits that follow-up scroll from currentChanged even
        # under NoUpdate, so park the bar back on its restored value after.
        cur = self.currentIndex()
        vr = self.visualRect(cur) if cur.isValid() else None
        vp = self.viewport().rect()
        if vr is not None and (
            not vr.isValid() or vr.bottom() < vp.top() or vr.top() > vp.bottom()
        ):
            bar = self.verticalScrollBar()
            bar_after_restore = bar.value()
            _ = self.selectionModel().setCurrentIndex(
                idx, QItemSelectionModel.SelectionFlag.NoUpdate
            )
            if bar.value() != bar_after_restore:
                bar.setValue(bar_after_restore)

    # -- keyboard navigation (ROADMAP B4) --------------------------------------
    def _nudge_to_current(self) -> None:
        """Scroll the shortest distance that reveals currentIndex when a key
        moved it fully outside the viewport. QListView's EnsureVisible stops
        following the cursor past rows taller than the viewport: the cursor
        then sits invisibly above (or below) the read position and the view
        appears frozen."""
        idx = self.currentIndex()
        if not idx.isValid():
            return
        vr = self.visualRect(idx)
        if not vr.isValid():
            return
        vp = self.viewport().rect()
        if vr.bottom() >= vp.top() and vr.top() <= vp.bottom():
            return  # still on screen: QListView handled it
        bar = self.verticalScrollBar()
        # above the viewport: reveal its bottom edge; below: reveal its top edge
        above = vr.bottom() < vp.top()
        delta = vr.bottom() - vp.top() + 1 if above else vr.top() - vp.bottom() - 1
        if delta:
            bar.setValue(max(0, min(bar.maximum(), bar.value() + delta)))

    def _anchor_row(self) -> int:
        """Card keyboard nav acts on the topmost card intersecting the
        viewport (repeated Home/End then walks the card boundaries); the
        viewport center and bottom are fallbacks because a card edge sitting
        under the probe can hide it in the row spacing. currentIndex is
        deliberately NOT used as the anchor: Qt keeps it scroll-driven and it
        can point at a card far from the read position; the probes are
        deterministic, and keyPressEvent re-syncs current afterwards.
        Probes live inside the card body (x + 24), not the horizontal margin."""
        vp = self.viewport().rect()
        for point in (
            QPoint(vp.left() + 24, vp.top() + 4),
            vp.center(),  # PySide6 stubs claim an alignment arg; runtime takes none
            QPoint(vp.left() + 24, vp.bottom() - 4),
        ):
            row = self.indexAt(point).row()
            if row >= 0:
                return row
        return -1

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Home/End align the anchor card's top/bottom with the viewport;
        Ctrl+Home/Ctrl+End jump to the first/last card. Ctrl+End re-pins the
        follow-bottom mode (like the floating button); scrolling up releases
        the pin (re-attained bottoms are re-pinned by _update_badge).

        All four branches move QAbstractItemView.currentIndex: it is the
        formal current item and native keys (arrows, PageUp/PageDown) key off
        it. Left alone, Qt's own scroll-follow leaves it pointing at a stale
        card (empirically row 0 after a Ctrl+End jump to the bottom). The
        current move may itself scroll (EnsureVisible on oversized items), so
        the precise edge alignment is re-applied right after it."""
        self._fold_fix = None  # deliberate key navigation wins over fold passes
        model = self.model()
        key = event.key()
        if model.rowCount() == 0 or key not in (Qt.Key.Key_Home, Qt.Key.Key_End):
            super().keyPressEvent(event)
            # QListView's own scroll-to-current gives up when the cursor lands
            # fully outside the viewport on a navigation move across rows much
            # taller than the screen (giant unfolded turns): the press then
            # feels dropped - the view never follows the cursor again. Do the
            # minimal scroll the navigation key asked for.
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                self._nudge_to_current()
            # a key press that QListView cannot answer moves nothing at all
            # (current already at row 0: no cursor move, no bar change, no
            # valueChanged) - to the user such presses feel dropped. Re-run
            # the lazy-history gate: trying to go further up at the start of
            # the loaded window is itself the request to load more.
            self._maybe_load_older()
            return
        bar = self.verticalScrollBar()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if key == Qt.Key.Key_Home:
                self._set_pinned(False)
                self.setCurrentIndex(model.index(0, 0))
                bar.setValue(0)
            else:
                self.setCurrentIndex(model.index(model.rowCount() - 1, 0))
                self._jump_to_bottom()
            event.accept()
            return
        row = self._anchor_row()
        if row < 0:  # inter-card gap under the probes: consume, no movement
            event.accept()
            return
        idx = model.index(row, 0)
        self.setCurrentIndex(idx)
        # EnsureVisible scroll from the current move may have shifted us:
        # measure and re-aim after it
        vr = self.visualRect(idx)
        value = bar.value()
        if key == Qt.Key.Key_Home:
            target = value + vr.top()
        else:
            # align the card's bottom edge, but never scroll so far up that
            # its top leaves the viewport (a fully visible short card simply
            # re-aligns from its top)
            target = value + max(vr.top(), vr.bottom() + 1 - self.viewport().height())
        self._set_pinned(False)
        bar.setValue(max(0, min(bar.maximum(), target)))
        event.accept()

    # -- resize handling -----------------------------------------------------------
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._relayout_timer.start()
        self._update_badge()

    # -- press routing ------------------------------------------------------------
    def _select_card_at(self, index: QModelIndex) -> None:
        """Select-on-click: move the current-card frame (B4 paint) onto the
        pressed card, keyboard navigation picks up the same anchor. QListView
        answers ANY current-index change with an EnsureVisible scroll - for a
        row taller than the viewport that re-anchors the whole card to the
        top, the historical "every click jumps the view" report that made
        presses dead stops at the delegate. So the move happens HERE, off the
        view's own press path: NoUpdate on the selection model, and the
        follow-up scroll currentChanged emits anyway is undone by parking the
        bar back on its exact value within the same call - not one pixel of
        movement happens, visible or otherwise. The repaint is manual:
        NoUpdate means the selection machinery repaints nothing."""
        if not index.isValid():
            return
        old = self.currentIndex()
        if old.row() == index.row():
            return
        bar = self.verticalScrollBar()
        was = bar.value()
        _ = self.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.NoUpdate)
        if bar.value() != was:
            bar.setValue(was)
        vp = self.viewport()
        if old.isValid():
            vp.update(self.visualRect(old))
        vp.update(self.visualRect(index))

    def eventFilter(self, obj: Any, event: QEvent) -> bool:
        # presses inside cards are consumed by the delegate before the view
        # sees them (no current-index/scroll side effects), so both the
        # sticky-scroll unpinning and the select-on-click live here, on the
        # raw viewport press - BEFORE the delegate runs its collapse/copy hit
        # actions, on either mouse button
        if obj is self.viewport() and isinstance(event, QMouseEvent):
            et = event.type()
            pos = event.position().toPoint()
            if et == QEvent.Type.MouseButtonPress:
                self._set_pinned(False)
                self._fold_fix = None  # the reader acted: realignment hands off
                if event.button() in (
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.RightButton,
                ):
                    self._select_card_at(self.indexAt(pos))
                if event.button() == Qt.MouseButton.LeftButton:
                    idx = self.indexAt(pos)  # drag-text selection anchor
                    if idx.isValid():
                        self._delegate.begin_selection(idx, self.item_option(idx), pos)
            elif et == QEvent.Type.MouseMove and (event.buttons() & Qt.MouseButton.LeftButton):
                idx = self.indexAt(pos)
                if idx.isValid():
                    self._delegate.move_selection(idx, self.item_option(idx), pos)
                    self.viewport().update()  # the wash follows the drag
            elif et == QEvent.Type.MouseButtonRelease and (
                event.button() == Qt.MouseButton.LeftButton
            ):
                _ = self._delegate.end_selection()  # copy range / clear bare click
                self.viewport().update()
        return super().eventFilter(obj, event)

    def wheelEvent(self, event: Any) -> None:
        self._fold_fix = None  # the reader scrolled: realignment hands off
        super().wheelEvent(event)

    # -- context menu (C19) --------------------------------------------------------
    def _on_context_menu(self, pos: QPoint) -> None:
        """Pop up the element-dependent menu (no-op when nothing applies)."""
        menu = self._menu_at(pos)
        if menu is None:
            return
        self._show_menu(menu, self.viewport().mapToGlobal(pos))

    def _show_menu(self, menu: QMenu, global_pos: QPoint) -> None:
        """Modal popup seam - kept separate so tests can grab the composed
        menu without running a nested event loop."""
        _ = menu.exec(global_pos)
        menu.deleteLater()

    def _menu_at(self, pos: QPoint) -> QMenu | None:
        """Compose the menu by hit target: block -> card -> empty viewport.

        Collapse/Expand toggle the block itself (one level, the two-stage
        folding default), "Expand all"/"Collapse all" act on the block's
        subtree, the card scope or the whole session; the "… card" pair folds
        the WHOLE turn card to head + summary line (C20) and "… all cards"
        does it for every turn card; Copy/Open-file actions follow the block's
        refs. Inapplicable actions are shown disabled - the menu shape stays
        stable per element type.
        """
        ctl = self._controller
        index = self.indexAt(pos)
        if not index.isValid():  # empty viewport: session-wide folding
            menu = QMenu(self)
            collapsed, expanded = ctl.foldable_flags()
            self._fold_action(menu, "Expand all", collapsed, lambda: ctl.set_collapsed_all(False))
            self._fold_action(menu, "Collapse all", expanded, lambda: ctl.set_collapsed_all(True))
            cards = ctl.model.cards()
            self._fold_action(
                menu,
                "Expand all cards",
                any(c.collapsed for c in cards),
                lambda: ctl.set_all_cards_collapsed(False),
            )
            self._fold_action(
                menu,
                "Collapse all cards",
                any(ctl.card_foldable(c) and not c.collapsed for c in cards),
                lambda: ctl.set_all_cards_collapsed(True),
            )
            return menu if menu.actions() else None

        opt = self.item_option(index)
        hit = self._delegate.hit_test(index, opt, pos)
        card = ctl.model.cards()[index.row()]
        if hit is None or "#" not in hit[0]:
            # card chrome (padding, header strip) - or the folded summary line
            # itself, whose synthetic entry id is the bare card id (C20)
            return self._card_menu(card)

        bid, _part = hit
        block = ctl.find_block(bid)
        if block is None:
            return None
        menu = QMenu(self)
        if block.clickable and (block.text or block.children):
            self._fold_action(
                menu, "Expand", block.collapsed, lambda: ctl.set_collapsed(bid, False)
            )
            self._fold_action(
                menu, "Collapse", not block.collapsed, lambda: ctl.set_collapsed(bid, True)
            )
            if block.children:
                sub_c, sub_e = ctl.foldable_flags(subtree_id=bid)
                self._fold_action(
                    menu,
                    "Expand all",
                    sub_c,
                    lambda: ctl.set_collapsed_subtree(bid, False),
                )
                self._fold_action(
                    menu,
                    "Collapse all",
                    sub_e,
                    lambda: ctl.set_collapsed_subtree(bid, True),
                )
        if ctl.card_foldable(card):
            self._fold_action(
                menu,
                "Expand card",
                card.collapsed,
                lambda: ctl.set_card_collapsed(card.id, False),
            )
            self._fold_action(
                menu,
                "Collapse card",
                not card.collapsed,
                lambda: self._collapse_card_action(card.id),
            )
        if block.text:
            _ = menu.addAction("Copy", partial(QApplication.clipboard().setText, block.text))
        # a file link under the cursor wins over the block's own refs target
        target = self._delegate.link_target(index, opt, pos) or self._delegate.file_target(block)
        if target is not None:
            fpath, line = target
            _ = menu.addAction("Open file", partial(self.fileRequested.emit, fpath, line))
            _ = menu.addAction("Copy path", partial(QApplication.clipboard().setText, fpath))
        return menu if menu.actions() else None

    def _card_menu(self, card: MessageCard) -> QMenu | None:
        """Menu addressed to the whole card (chrome click or summary line)."""
        ctl = self._controller
        menu = QMenu(self)
        if ctl.card_foldable(card):
            self._fold_action(
                menu,
                "Expand card",
                card.collapsed,
                lambda: ctl.set_card_collapsed(card.id, False),
            )
            self._fold_action(
                menu,
                "Collapse card",
                not card.collapsed,
                lambda: self._collapse_card_action(card.id),
            )
        collapsed, expanded = ctl.foldable_flags(card_id=card.id)
        # a folded card rescues the enablement: with everything already open
        # INSIDE but the card itself folded, the action would sit disabled
        # while the reader still sees only header + summary
        self._fold_action(
            menu,
            "Expand all in card",
            collapsed or card.collapsed,
            lambda: ctl.expand_card_contents(card.id),
        )
        self._fold_action(
            menu,
            "Collapse all in card",
            expanded,
            lambda: ctl.set_collapsed_card(card.id, True),
        )
        if any(b.text.strip() for _bid, b, _p in iter_blocks(card)):
            _ = menu.addAction("Copy card", partial(self._copy_card, card.id))
        return menu if menu.actions() else None

    def _collapse_card_action(self, card_id: str) -> None:
        """ "Collapse card", then keep the selection in view (user
        requirement): a card folded while the reader looked at a block in
        its middle can end up entirely outside the viewport, the selected
        card vanishing from the view; it is then realigned with its top edge
        at the viewport top. QListView's own compensation during the apply
        usually keeps the collapsed stub visible, but its DEFERRED size pass
        (DetectSizes on the next turns) rewrites the scrollbar again - in a
        live-shape repro it parks bar at max and the card flies above the
        viewport - so correction passes run after the view settles as well.
        The controller applies the fold synchronously (immediate schedule),
        so doItemsLayout() materialises the new heights before each check.
        Only a card that was visible before the fold (or the collapsed card
        itself) is followed - an already stale selection is left alone - and
        a card still at least partially visible is never moved."""
        cur = self.currentIndex()
        vr = self.visualRect(cur) if cur.isValid() else None
        was_visible = bool(
            vr is not None and vr.isValid() and vr.intersects(self.viewport().rect())
        )
        self._controller.set_card_collapsed(card_id, True)
        # pass 0 runs inside the action for immediate geometry; Qt's own
        # deferred size pass rewrites the scrollbar on later turns, so
        # backoff passes keep re-checking while the fold is the newest fact
        self._fold_fix = (card_id, was_visible, 0)
        self._fold_realignment_pass()
        _ = QTimer.singleShot(0, self._fold_realignment_pass)
        _ = QTimer.singleShot(150, self._fold_realignment_pass)
        _ = QTimer.singleShot(500, self._fold_realignment_pass)

    def _fold_realignment_pass(self) -> None:
        snap = self._fold_fix
        if snap is None:
            return  # the reader took over (key/press/wheel): hands off
        card_id, was_visible, attempt = snap
        card = self._controller.find_card(card_id)
        if card is None or not card.collapsed:
            self._fold_fix = None  # folded back / gone: nothing to align to
            return
        self.doItemsLayout()
        cur = self.currentIndex()
        if not cur.isValid():
            self._fold_fix = None
            return
        vp = self.viewport().rect()
        vr = self.visualRect(cur)
        if not vr.isValid() or (vr.bottom() >= vp.top() and vr.top() <= vp.bottom()):
            return  # in view (or not measured yet): owed nothing this pass
        if cur.row() != self._controller.model.row_of(card_id) and not was_visible:
            # an unrelated selection that was already out of view before the
            # fold: not this action's business
            self._fold_fix = None
            return
        self.scrollTo(cur, QAbstractItemView.ScrollHint.PositionAtTop)
        if attempt < 3:
            # a pass may act on the OLD height before Qt's deferred size
            # re-detect lands: keep re-aiming (bounded) while the fold is
            # still the newest action and the reader has not touched the view
            self._fold_fix = (card_id, was_visible, attempt + 1)
            _ = QTimer.singleShot(40 + 80 * attempt, self._fold_realignment_pass)

    @staticmethod
    def _fold_action(menu: QMenu, text: str, enabled: bool, slot: Callable[[], None]) -> None:
        act = menu.addAction(text)
        act.setEnabled(enabled)
        _ = act.triggered.connect(slot)

    def _copy_card(self, card_id: str) -> None:
        parts = [
            b.text.strip()
            for card in self._controller.model.cards()
            if card.id == card_id
            for _bid, b, _p in iter_blocks(card)
            if b.text.strip()
        ]
        QApplication.clipboard().setText("\n\n".join(parts))

    # -- diagnostics (log level DEBUG, see logging_setup) ------------------------------
    def _audit_rects(self) -> None:
        """Log rows where the view's cached geometry disagrees with the delegate."""
        for i in range(self.model().rowCount()):
            idx = self.model().index(i, 0)
            vr = self.visualRect(idx)
            opt = self.item_option(idx)
            lay = self._delegate.layout_for(idx, opt)
            if lay is None:
                continue
            if vr.height() != lay.height + 1:
                logger.debug(
                    "[rect-dbg] row=%s MISMATCH view=%dx%d delegate=%d",
                    i,
                    vr.width(),
                    vr.height(),
                    lay.height + 1,
                )

    def relayout_now(self) -> None:
        """Re-flow the visible rows for the current width - off-screen rows
        re-flow on demand (C10b, the rest of C10).

        The old body was ``clear_cache() + touch_all()``: with
        QListView.ResizeMode.Adjust that makes the view re-query sizeHint for
        EVERY row - on the record session (656 cards) a resize rebuilt all
        656 layouts: ~1.6 s of build CPU, ~2.4 s of frozen wall time
        (tools/bench_cards.py "relayout_now" line). Since layouts are keyed
        by (card, revision, width, palette), the new width is simply a new
        key: no cache clear needed. QListView still re-asks sizeHint for the
        whole list on the re-flow, but off-screen rows are answered in O(1)
        from the delegate's height memory (content-scaled estimate, see
        _estimated_height) instead of a rebuild; relayout_now itself only
        touches the rows intersecting the viewport (those must look right
        immediately). Rows scrolled into view self-heal via
        delegate.layoutStale -> _flush_stale_rows: ~2 ms per row spread at
        user scroll speed instead of 2.4 s in one gulp. The scrollbar total
        is estimate-based for untouched rows and converges to exact as they
        are looked at (probe: +0.2% total error on a 760->700 resize).
        """
        self._relayout_timer.stop()
        self._stale_rows.clear()  # paint re-flags anything still mismatched
        vr = self.viewport().rect()
        first = self.indexAt(vr.topLeft()).row()
        last = self.indexAt(vr.bottomRight()).row()
        # if the view can't say what is visible (a re-layout pass is already
        # running under us), do NOT fall back to the whole list - that fallback
        # was itself a storm (it pre-built all 40 debug rows). QListView is
        # re-fetching sizes by itself right now; paint will re-flag whatever
        # still looks wrong via layoutStale.
        if first >= 0 and last >= 0 and first <= last:
            # pre-build the visible rows: QListView's re-fetch (below) then
            # hits the exact layout for everything on screen - the estimator
            # only ever answers for rows nobody is looking at
            model = self.model()
            for r in range(first, last + 1):
                idx = model.index(r, 0)
                _ = self._delegate.layout_for(idx, self.item_option(idx))
            self._controller.model.touch_rows(range(first, last + 1))
        _ = self.scheduleDelayedItemsLayout()

    def _on_layout_stale(self, row: int) -> None:
        """Paint says this row's slot disagrees with the fresh layout."""
        if 0 <= row < self.model().rowCount():
            self._stale_rows.add(row)
            self._stale_timer.start()

    def _flush_stale_rows(self) -> None:
        """One debounced dataChanged for every row paint caught stale."""
        rows = sorted(self._stale_rows)
        self._stale_rows.clear()
        if rows:
            self._controller.model.touch_rows(rows)

    def set_base_dir(self, base_dir: str | None) -> None:
        """Session directory for resolving relative paths in card text."""
        if self._delegate.base_dir == base_dir:
            return
        self._delegate.set_base_dir(base_dir)
        self.relayout_now()

    # -- convenience -----------------------------------------------------------------
    def item_option(self, index: QModelIndex) -> QStyleOptionViewItem:
        """Build the delegate option for one row (viewOptions is not exposed
        by PySide6, so we replicate what it sets)."""
        opt = QStyleOptionViewItem()
        opt.initFrom(self.viewport())  # merges widget state (Enabled/Active/...)
        opt.widget = self.viewport()  # initFrom may leave it None in PySide
        opt.rect = self.visualRect(index)
        return opt

    def scroll_to_bottom(self) -> None:
        self._set_pinned(True)
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())
        self._update_badge()

    @property
    def delegate(self) -> RecursiveCardDelegate:
        return self._delegate
