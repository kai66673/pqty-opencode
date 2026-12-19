"""ChatListView - QListView tuned for chat cards (Этап 3).

Wires ``ChatController.model`` + ``RecursiveCardDelegate`` and provides the
resize → debounced relayout path: on width change the delegate's layout cache
is dropped and every row is ``dataChanged``-touched with SizeHintRole so the
view re-queries heights for the new width.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from PySide6.QtCore import QEvent, QModelIndex, Qt, QTimer, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QListView,
    QStyleOptionViewItem,
    QToolButton,
)

from .chat_controller import ChatController
from .chat_delegate import RecursiveCardDelegate

RELAYOUT_DEBOUNCE_MS = 120
STICKY_SLACK_PX = 40


class ChatListView(QListView):
    #: a path/link inside a card was clicked: (absolute path, 1-based line or 0)
    fileRequested: Signal = Signal(str, int)

    def __init__(self, controller: ChatController, parent: Any | None = None) -> None:
        super().__init__(parent)
        self._controller: ChatController = controller
        self._pinned: bool = True
        self._delegate: RecursiveCardDelegate = RecursiveCardDelegate(
            on_toggle=controller.toggle_collapse, parent=self
        )
        self.setItemDelegate(self._delegate)
        self.setModel(controller.model)
        _ = self._delegate.fileRequested.connect(self.fileRequested.emit)

        self.setWrapping(False)
        self.setFlow(QListView.Flow.TopToBottom)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        # rows are NOT selectable on purpose (user report): selecting a row on
        # click made QListView scroll the current (often taller than viewport)
        # row to the top - every click jumped the view; and nothing downstream
        # consumed the selection anyway - cards act purely via the delegate
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setUniformItemSizes(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setSpacing(6)
        self.setMouseTracking(True)

        self._relayout_timer: QTimer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(RELAYOUT_DEBOUNCE_MS)
        _ = self._relayout_timer.timeout.connect(self.relayout_now)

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
        _ = bar.valueChanged.connect(lambda _v: self._update_badge())  # pyright: ignore[reportUnknownLambdaType]
        _ = bar.rangeChanged.connect(self._on_range_changed)
        # model() is set above; stubs type it non-None, the guard is noise
        _ = self.model().rowsInserted.connect(self._on_rows_inserted)
        # empty-area presses still reach the view; presses INSIDE cards are
        # consumed by the delegate (see ChatListView.eventFilter for unpinning)
        _ = self.pressed.connect(lambda _i: self._set_pinned(False))  # pyright: ignore[reportUnknownLambdaType]
        self.viewport().installEventFilter(self)

        # env-gated diagnostics: periodic view-vs-delegate geometry audit
        if os.environ.get("OPENCODE_QT_DEBUG"):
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

    def _on_rows_inserted(self, _parent: QModelIndex, first: int, last: int) -> None:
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
        if (
            maximum > self._bar_max
            and self._pinned
            and bar.value() >= self._bar_max - STICKY_SLACK_PX
        ):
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
        if at_bottom or self._new_below == 0:
            self._down_btn.hide()
        else:
            self._down_btn.setText(f"\u2193 {self._new_below}")
            self._down_btn.adjustSize()
            vp = self.viewport()
            self._down_btn.move(
                vp.width() - self._down_btn.width() - 12,
                vp.height() - self._down_btn.height() - 12,
            )
            self._down_btn.show()
            self._down_btn.raise_()

    # -- resize handling -----------------------------------------------------------
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._relayout_timer.start()
        self._update_badge()

    # -- press routing ------------------------------------------------------------
    def eventFilter(self, obj: Any, event: QEvent) -> bool:
        # presses inside cards are consumed by the delegate before the view
        # sees them (no current-index/scroll side effects), so the sticky
        # scroll must be unpinned here, on the raw viewport press
        if obj is self.viewport() and event.type() == QEvent.Type.MouseButtonPress:
            self._set_pinned(False)
        return super().eventFilter(obj, event)

    # -- diagnostics (OPENCODE_QT_DEBUG=1) ------------------------------------------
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
                print(
                    f"[rect-dbg] row={i} MISMATCH "
                    f"view={vr.width()}x{vr.height()} delegate={lay.height + 1}",
                    file=sys.stderr,
                )

    def relayout_now(self) -> None:
        """Recompute cached layouts/heights for the current width."""
        self._relayout_timer.stop()
        self._delegate.clear_cache()
        self._controller.model.touch_all()
        _ = self.scheduleDelayedItemsLayout()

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
