"""OpenCodeChatWidget - the embeddable interactive chat (Этап 4).

Composition: :class:`ChatListView`, inline permission and question-form bars
(not modals), a prompt input (Enter sends, Shift+Enter inserts a newline, Esc
interrupts) and the session FOOTER at the very bottom (combo + new session +
abort + context meter + state dot): the reading column starts at the top and
the whole strip must fit a 200 px-wide dock (user request 2026-12-26) -
below 280 px the combo and the meter give way to an icon picker and hide.
History and session lists are fetched on a background thread
pool - httpx clients are thread-safe, so workers only do REST and hand
results back via queued Qt signals; all store/model mutation stays on the GUI
thread.
"""

# pyright: reportUnusedCallResult=false
# (widget.add*/connect/setEnabled-style calls returning values we ignore)
# pyright: reportUnannotatedClassAttribute=false
# pyright: reportUnknownLambdaType=false

from __future__ import annotations

import itertools
import logging
import os
import time
from collections.abc import Callable, Iterable
from typing import Any

from PySide6.QtCore import (
    QObject,
    QPoint,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
    QPalette,
    QResizeEvent,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .chat_controller import ChatController
from .chat_delegate import mix
from .chat_view import ChatListView
from .context import (
    ChatContextProvider,
    ContextAttachment,
    ContextPolicy,
    build_attachments,
    file_attachment,
)
from .store import HISTORY_WINDOW, AgentState, OpenCodeSessionStore

logger = logging.getLogger(__name__)


def _fmt_tokens(n: int) -> str:
    if n < 1_000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"


_CTX_STYLES = {
    "normal": "QProgressBar::chunk { background: #3d8ec9; }",
    "warm": "QProgressBar::chunk { background: #d9a13c; }",
    "hot": "QProgressBar::chunk { background: #cf4d45; }",
}

#: footer state-dot colour per agent state (the word itself lives in the
#: dot's tooltip - the text label is gone, the colour carries the glance)
_STATE_DOT = {
    AgentState.IDLE.value: "#7f8c8d",
    AgentState.RUNNING.value: "#2f81f7",
    AgentState.WAITING_PERMISSION.value: "#e8833a",
    AgentState.WAITING_FORM.value: "#8e6cc3",
}

#: footer width below which the session combo steps aside for an icon
#: picker and the fixed 90 px context meter hides (200 px dock budget)
_NARROW_FOOTER_PX = 280

#: slash commands (user request 2026-12-27): name -> help text shown in the
#: autocomplete popup and the /help palette. A message starting with "/"
#: never reaches the server - send() dispatches it here instead.
_COMMAND_HELP = {
    "rename": "переименовать сессию: /rename <заголовок>",
    "models": "список моделей — выбор ставит модель следующего промта",
    "new": "новая сессия; аргумент — рабочая папка",
    "stop": "прервать ответ агента",
    "delete": "удалить текущую сессию (нужно подтверждение)",
    "help": "этот список команд",
}

_msg_seq = itertools.count(1)


def _new_prompt_id() -> str:
    """Stable msg_-prefixed id so retried sends stay idempotent."""
    return f"msg_q{int(time.time() * 1000)}x{next(_msg_seq)}"


# ---------------------------------------------------------------- background fetch
class _FetchSignals(QObject):
    finished = Signal(str, object, object, object)  # sid, messages, permissions, error


class _HistoryFetchSignals(QObject):
    finished = Signal(str, object, object, object, object, object)
    # sid, msgs (tail window), perms, forms, older-cursor, error


class _HistoryTask(QRunnable):
    """REST only (thread pool); never touches store state."""

    def __init__(self, store: OpenCodeSessionStore, session_id: str) -> None:
        super().__init__()
        self._store = store
        self._sid = session_id
        self.signals = _HistoryFetchSignals()

    def run(self) -> None:
        try:
            # lazy history: fetch the newest window, keep the older-page cursor
            messages, older = self._store.client.list_messages_tail(self._sid, limit=HISTORY_WINDOW)
            permissions = self._store.client.list_permissions(self._sid)
            forms = self._store.client.list_forms(self._sid)
            error: str | None = None
        except Exception as exc:
            messages, permissions, forms, older, error = None, None, None, None, str(exc)
        self.signals.finished.emit(self._sid, messages, permissions, forms, older, error)


class _OlderFetchSignals(QObject):
    finished = Signal(str, object, object, object, object)
    # sid, cursor-used, page, next-cursor, error


class _OlderTask(QRunnable):
    """One older history page; REST only on a pool thread (item 10). The page
    is handed back to ``store.apply_older_page`` on the store's thread."""

    def __init__(self, client: Any, session_id: str, cursor: str, limit: int) -> None:
        super().__init__()
        self._client = client
        self._sid = session_id
        self._cursor = cursor
        self._limit = limit
        self.signals = _OlderFetchSignals()

    def run(self) -> None:
        try:
            page, next_cursor = self._client.list_messages_page(
                self._sid, limit=self._limit, cursor=self._cursor
            )
            error = ""
        except Exception as exc:
            page, next_cursor, error = None, None, str(exc)
        self.signals.finished.emit(self._sid, self._cursor, page, next_cursor, error)


class _ListTask(QRunnable):
    def __init__(self, store: OpenCodeSessionStore) -> None:
        super().__init__()
        self._store = store
        self.signals = _FetchSignals()

    def run(self) -> None:
        try:
            # client only - store state must not be touched from this thread
            sessions = list(self._store.client.iter_sessions(directory=self._store.directory))
            error = None
        except Exception as exc:
            sessions, error = None, str(exc)
        self.signals.finished.emit("__list__", sessions, None, error)


class _PromptSignals(QObject):
    finished = Signal(str, str, str)  # sid, message_id, error ("" = ok)


class _PromptTask(QRunnable):
    """POST /prompt on a pool thread: with context attachments the payload
    (base64 diagnostics etc.) is no longer trivially small, so the GUI
    thread must not block on it."""

    def __init__(
        self,
        store: OpenCodeSessionStore,
        session_id: str,
        text: str,
        message_id: str,
        files: list[dict[str, object]] | None,
    ) -> None:
        super().__init__()
        self._store = store
        self._sid = session_id
        self._text = text
        self._mid = message_id
        self._files = files
        self.signals = _PromptSignals()

    def run(self) -> None:
        kwargs: dict[str, Any] = {"message_id": self._mid}
        if self._files:
            kwargs["files"] = self._files
        try:
            self._store.send_prompt(self._sid, self._text, **kwargs)
            error = ""
        except Exception as exc:
            error = str(exc)
        self.signals.finished.emit(self._sid, self._mid, error)


# ---------------------------------------------------------------- input
class ChatInput(QPlainTextEdit):
    sendRequested = Signal()
    abortRequested = Signal()
    #: absolute local paths dropped onto the input (C23: user file attachments)
    filesDropped = Signal(list)

    def __init__(self, parent: Any | None = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText(
            "Вопрос агенту… Enter — отправить, Shift+Enter — строка, Esc — abort"
        )
        self.setFixedHeight(64)
        # C23: drop files straight onto the input to attach them. The events
        # are gated by the scroll area's viewport (QAbstractScrollArea
        # ignores drags unless its viewport accepts them); QPlainTextEdit is
        # not an item view, so no drag-drop mode exists - acceptDrops plus
        # our overrides do the work.
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        # slash-command popup (user request 2026-12-27): a NoFocus CHILD list
        # overlay above the input - NOT a top-level Qt.Popup window. A real
        # popup window grabs keyboard focus on show (live report: Enter did
        # nothing), and the WA_ShowWithoutActivating workaround breaks show()
        # outright on wayland/offscreen ("Failed to create grabbing popup").
        # A NoFocus child keeps the input focused: keyPressEvent routing
        # stays authoritative (Enter/Tab/Esc/arrows) and mouse picks work.
        host = self.parentWidget() or self
        self._cmd_host = host
        self._cmd_popup = QListWidget(host)
        self._cmd_popup.setObjectName("command-popup")
        self._cmd_popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # an unshown child list still turns visible together with the window
        # (Qt quirk, probe-verified) - park it hidden explicitly
        self._cmd_popup.hide()
        self._cmd_popup.itemClicked.connect(self._cmd_pick_item)
        self.textChanged.connect(self._refresh_cmd_popup)

    # -- slash-command popup ----------------------------------------------------
    def _refresh_cmd_popup(self) -> None:
        first = self.toPlainText().lstrip().split("\n", 1)[0]
        if not first.startswith("/") or " " in first:
            self._hide_cmd_popup()
            return
        names = [f"/{n}" for n in sorted(_COMMAND_HELP) if f"/{n}".startswith(first)]
        if not names or names == [first]:  # nothing left to complete
            self._hide_cmd_popup()
            return
        popup = self._cmd_popup
        popup.clear()
        popup.addItems(names)
        popup.setCurrentRow(0)
        row_h = popup.sizeHintForRow(0) or 24
        height = row_h * len(names) + 6
        popup.setFixedSize(self.width(), height)
        # child overlay: place above the input in host coordinates and raise
        # it over the list behind (the host is the chat widget itself)
        top = self.mapTo(self._cmd_host, QPoint(0, 0))
        popup.move(top.x(), max(top.y() - height, 0))
        popup.raise_()
        popup.show()

    def _cmd_pick_item(self, item: QListWidgetItem) -> None:
        self.insert_command(item.text())

    def insert_command(self, text: str) -> None:
        """Put a command in the input ready for its argument: setPlainText
        parks the cursor at 0, so move it to the end (live report
        2026-12-27); textChanged re-hides the popup."""
        self.setPlainText(text + " ")
        self.moveCursor(QTextCursor.MoveOperation.End)
        self.setFocus()

    def focusOutEvent(self, event: Any) -> None:
        self._hide_cmd_popup()
        super().focusOutEvent(event)

    def _pick_cmd(self) -> None:
        if self._cmd_popup.count():
            self._cmd_pick_item(self._cmd_popup.currentItem())

    def _hide_cmd_popup(self) -> None:
        self._cmd_popup.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if self._cmd_popup.isVisible():
            count = self._cmd_popup.count()
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and count:
                step = 1 if key == Qt.Key.Key_Down else -1
                self._cmd_popup.setCurrentRow((self._cmd_popup.currentRow() + step) % count)
                event.accept()
                return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab):
                self._pick_cmd()
                event.accept()
                return
            if key == Qt.Key.Key_Escape:
                self._hide_cmd_popup()
                event.accept()
                return
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not shift:
            self.sendRequested.emit()
            return
        if key == Qt.Key.Key_Escape:
            self.abortRequested.emit()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        md = event.mimeData()
        if md.hasUrls() and any(u.isLocalFile() for u in md.urls()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        md = event.mimeData()
        if md.hasUrls() and any(u.isLocalFile() for u in md.urls()):
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        md = event.mimeData()
        paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
        if paths:
            self.filesDropped.emit(paths)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


# ---------------------------------------------------------------- permissions bar
class PermissionsBar(QWidget):
    """Inline (non-modal) pending permission requests for one session."""

    def __init__(self, store: OpenCodeSessionStore, parent: Any | None = None) -> None:
        super().__init__(parent)
        self._store = store
        self._sid: str | None = None
        self._box = QVBoxLayout(self)
        self._box.setContentsMargins(6, 4, 6, 4)
        self._box.setSpacing(4)
        self.hide()

    def set_session(self, session_id: str | None) -> None:
        self._sid = session_id
        self.rebuild()

    @Slot()
    def notify(self) -> None:
        QTimer.singleShot(0, self.rebuild)

    def rebuild(self) -> None:
        while self._box.count():
            item = self._box.takeAt(0)
            row = item.widget() if item is not None else None
            if row is not None:
                row.deleteLater()
        requests = self._store.pending_permissions(self._sid) if self._sid else []
        for req in requests:
            self._box.addWidget(self._make_row(req))
        self.setVisible(bool(requests))

    def _make_row(self, req: dict[str, Any]) -> QWidget:
        row = QWidget(self)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        action = str(req.get("action") or "permission")
        resources = req.get("resources") or req.get("patterns") or []
        if isinstance(resources, list) and resources:
            action += ": " + ", ".join(str(r) for r in resources[:4])
        message = req.get("message")
        if message:
            action += f" — {message}"
        label = QLabel(action, row)
        label.setWordWrap(True)
        lay.addWidget(label, 1)
        rid = str(req.get("id") or "")
        choices = (("once", "Разрешить"), ("always", "Всегда"), ("reject", "Отклонить"))
        for decision, text in choices:
            btn = QPushButton(text, row)
            btn.setProperty("decision", decision)
            btn.clicked.connect(lambda _checked=False, r=rid, d=decision: self._reply(r, d))
            lay.addWidget(btn)
        return row

    def _reply(self, request_id: str, decision: str) -> None:
        if self._sid is None or not request_id:
            return
        try:
            self._store.reply_permission(self._sid, request_id, decision)
        except Exception as exc:
            self._store.storeError.emit(f"permission reply failed: {exc}")


# ---------------------------------------------------------------- question forms
class FormsBar(QWidget):
    """Inline (non-modal) pending answer forms for one session (C21).

    The agent's ``question`` tool materializes server-side as a ``Form``:
    ``fields`` carry V2 field kinds (verified live on v2.6.4): string with
    ``options`` + ``custom`` (single question) renders as a choice combo
    with a free-text line; ``multiple: true`` questions arrive as
    ``multiselect`` (checkbox list); boolean/number/integer get the
    matching editors; ``external`` fields are display-only. Every field
    keeps an extractor into the ``answer`` record keyed by ``field.key``;
    ``when`` conditions (eq/neq against sibling values) toggle row
    visibility, and Submit stays disabled until each field resolves to a
    usable value (option-chosen strings included - a placeholder combo
    selection is not an answer).

    Layout mirrors the TUI's ``form.tsx``: a ``single()`` form (exactly one
    boolean or string-with-options field - the ordinary one-question case)
    renders flat; anything with more fields becomes ONE TAB PER QUESTION plus
    a final answer tab (``tabs = fields + 1``) carrying the live review and
    the submit button. ``when``-inactive fields hide their tab and leave the
    answer record - they are not questions anymore (the TUI filters
    ``fields()`` the same way).
    """

    _PLACEHOLDER = "\u0000choose\u0000"  # unselectable sentinel item data

    def __init__(self, store: OpenCodeSessionStore, parent: Any | None = None) -> None:
        super().__init__(parent)
        self._store = store
        self._sid: str | None = None
        self._box = QVBoxLayout(self)
        self._box.setContentsMargins(6, 4, 6, 4)
        self._box.setSpacing(6)
        self.hide()

    def set_session(self, session_id: str | None) -> None:
        self._sid = session_id
        self.rebuild()

    @Slot()
    def notify(self) -> None:
        QTimer.singleShot(0, self.rebuild)

    def rebuild(self) -> None:
        while self._box.count():
            item = self._box.takeAt(0)
            row = item.widget() if item is not None else None
            if row is not None:
                row.deleteLater()
        forms = self._store.pending_forms(self._sid) if self._sid else []
        for form in forms:
            self._box.addWidget(self._make_form(form))
        self.setVisible(bool(forms))

    def _make_form(self, form: dict[str, Any]) -> QWidget:
        fid = str(form.get("id") or "")
        panel = QWidget(self)
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(2)

        title = str(form.get("title") or "Question")
        submit = QPushButton("Ответить", panel)
        submit.setProperty("form_id", fid)
        head = QHBoxLayout()
        cap = QLabel(title, panel)
        font = cap.font()
        font.setBold(True)
        cap.setFont(font)
        head.addWidget(cap, 1)

        rows: list[tuple[dict[str, Any], QWidget, Any]] = []
        for raw in form.get("fields") or []:
            if not isinstance(raw, dict):
                continue
            made = self._make_field(panel, raw)
            if made is None:
                continue
            row, extract = made
            rows.append((raw, row, extract))

        single = len(rows) == 1 and self._is_single_field(rows[0][0])
        tab_bar: QTabBar | None = None
        review: QLabel | None = None
        confirm_index = -1
        if single:
            head.addWidget(submit)
            outer.addLayout(head)
            outer.addWidget(rows[0][1])
        else:
            # TUI shape: one tab per field + a final review/answer tab that
            # carries the submit button (form.tsx: tabs = fields + 1)
            outer.addLayout(head)
            tabs_w = QTabBar(panel)
            tabs_w.setExpanding(False)
            stack_w = QStackedWidget(panel)
            for _raw, row, _extract in rows:
                _ = tabs_w.addTab(self._field_label(_raw))
                _ = stack_w.addWidget(row)
            confirm_index = tabs_w.count()
            review_w = QLabel(panel)
            review_w.setObjectName("form_review")
            review_w.setWordWrap(True)
            review_page = QWidget(panel)
            rlay = QVBoxLayout(review_page)
            rlay.setContentsMargins(0, 4, 0, 0)
            rlay.setSpacing(4)
            rlay.addWidget(review_w)
            rlay.addWidget(submit)
            _ = tabs_w.addTab("Ответить")
            _ = stack_w.addWidget(review_page)
            tab_bar, review = tabs_w, review_w

            def on_tab(index: int) -> None:
                stack_w.setCurrentIndex(index)
                refresh()

            _ = tabs_w.currentChanged.connect(on_tab)
            outer.addWidget(tabs_w)
            outer.addWidget(stack_w)

        def values() -> dict[str, Any]:
            current: dict[str, Any] = {}
            for raw, _row, extract in rows:
                if extract is not None and isinstance(raw.get("key"), str):
                    current[str(raw["key"])] = extract()
            # when-inactive fields answer nothing (TUI drops them too)
            return {
                key: value
                for key, value in current.items()
                if any(
                    str(raw.get("key")) == key and self._when_ok(raw, current)
                    for raw, _row, _e in rows
                )
            }

        def refresh() -> None:
            current = values()
            active = [raw for raw, _row, _e in rows if self._when_ok(raw, current)]
            answered = sum(
                1 for raw in active if self._field_answered(raw, current.get(str(raw.get("key"))))
            )
            submit.setEnabled(bool(active) and answered == len(active))
            if single and rows:
                _ = rows[0][1].setVisible(self._when_ok(rows[0][0], current))
            if tab_bar is not None:
                for i, (raw, _row, _e) in enumerate(rows):
                    _ = tab_bar.setTabVisible(i, self._when_ok(raw, current))
                idx = tab_bar.currentIndex()
                if 0 <= idx < len(rows) and not self._when_ok(rows[idx][0], current):
                    _ = tab_bar.setCurrentIndex(confirm_index)  # tab went inactive under the user
                if confirm_index >= 0:
                    label = f"Ответить ({answered}/{len(active)})" if active else "Ответить"
                    if tab_bar.tabText(confirm_index) != label:
                        _ = tab_bar.setTabText(confirm_index, label)
            if review is not None:
                review.setText(self._review_text(active, current))

        for _raw, row, _extract in rows:
            _ = self._connect_any_change(row, refresh)
        refresh()  # initial: when-conditions + default-driven validity

        def send(_checked: bool = False) -> None:
            if self._sid is None or not fid:
                return
            try:
                self._store.reply_form(self._sid, fid, values())
            except Exception as exc:
                self._store.storeError.emit(f"form reply failed: {exc}")

        _ = submit.clicked.connect(send)
        return panel

    # -- field editors ------------------------------------------------------------
    def _make_field(self, parent: QWidget, fld: dict[str, Any]) -> tuple[QWidget, Any] | None:
        """One editor row + answer extractor (None extractor = display-only)."""
        ftype = str(fld.get("type") or "")
        title = " ".join(str(fld.get("title") or "").split())
        desc = " ".join(str(fld.get("description") or "").split())
        options = [o for o in (fld.get("options") or []) if isinstance(o, dict)]
        row = QWidget(parent)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        if ftype == "external":
            label = QLabel(f"{title or desc or fld.get('key', '')}  ({fld.get('url', '')})", row)
            label.setWordWrap(True)
            lay.addWidget(label, 1)
            return row, None

        prompt = desc or title
        if ftype == "boolean":
            box = QCheckBox(prompt or title, row)
            box.setChecked(bool(fld.get("default") or False))
            lay.addWidget(box, 1)
            return row, box.isChecked

        if ftype in ("number", "integer"):
            lo, hi = fld.get("minimum"), fld.get("maximum")
            value = fld.get("default")
            if ftype == "integer":
                spin_i = QSpinBox()
                if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
                    spin_i.setRange(int(lo), int(hi))
                if isinstance(value, (int, float)):
                    spin_i.setValue(int(value))
                editor: QWidget = spin_i
                read = spin_i.value
            else:
                spin_f = QDoubleSpinBox()
                if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
                    spin_f.setRange(float(lo), float(hi))
                if isinstance(value, (int, float)):
                    spin_f.setValue(float(value))
                editor = spin_f
                read = spin_f.value
            lay.addWidget(QLabel(prompt or title, row))
            lay.addWidget(editor)
            return row, read

        if ftype == "multiselect":
            holder = QWidget(row)
            vlay = QVBoxLayout(holder)
            vlay.setContentsMargins(0, 0, 0, 0)
            vlay.setSpacing(1)
            vlay.addWidget(QLabel(prompt or title, holder))
            boxes: list[QCheckBox] = []
            for opt in options:
                value = str(opt.get("value") or opt.get("label") or "")
                box = QCheckBox(self._option_text(opt), holder)
                box.setProperty("value", value)
                box.setChecked(value in {str(x) for x in (fld.get("default") or [])})
                vlay.addWidget(box)
                boxes.append(box)
            extra_edit: QLineEdit | None = None
            if fld.get("custom"):
                extra_edit = QLineEdit(holder)
                extra_edit.setPlaceholderText("свой вариант")
                vlay.addWidget(extra_edit)

            def collect() -> list[str]:
                picked = [str(b.property("value")) for b in boxes if b.isChecked()]
                if extra_edit is not None:
                    extra = extra_edit.text().strip()
                    if extra:
                        picked.append(extra)
                return picked

            lay.addWidget(holder, 1)
            return row, collect

        # string: options+custom (the question-tool shape) -> combo + free text;
        # bare string -> plain line edit
        if options:
            combo = QComboBox(row)
            combo.addItem("— выберите —", self._PLACEHOLDER)
            for opt in options:
                combo.addItem(
                    self._option_text(opt), str(opt.get("value") or opt.get("label") or "")
                )
            custom_edit: QLineEdit | None = None
            if fld.get("custom"):
                combo.addItem("свой вариант…", self._PLACEHOLDER)
                custom_edit = QLineEdit(row)
                custom_edit.setPlaceholderText("свой вариант")
                custom_edit.setVisible(False)
                lay.addWidget(custom_edit)
                _ = combo.currentIndexChanged.connect(
                    lambda _i, e=custom_edit, c=combo: e.setVisible(
                        c.currentData() == self._PLACEHOLDER
                    )
                )
            default = fld.get("default")
            want = combo.findData(default) if isinstance(default, str) else -1
            combo.setCurrentIndex(want if want >= 0 else 0)
            if prompt or title:
                lay.addWidget(QLabel(prompt or title, row), 1)
            lay.addWidget(combo)

            def picked() -> str:
                text = custom_edit.text().strip() if custom_edit is not None else ""
                if text:
                    return text
                data = combo.currentData()
                return "" if data == self._PLACEHOLDER else str(data or "")

            return row, picked
        edit = QLineEdit(row)
        if prompt:
            edit.setPlaceholderText(prompt)
        default = fld.get("default")
        if isinstance(default, str):
            edit.setText(default)
        if title and prompt and title != prompt:
            lay.addWidget(QLabel(title, row))
        lay.addWidget(edit, 1)
        return row, (lambda: edit.text().strip())

    @staticmethod
    def _option_text(opt: dict[str, Any]) -> str:
        label = " ".join(str(opt.get("label") or opt.get("value") or "").split())
        desc = " ".join(str(opt.get("description") or "").split())
        return f"{label}  —  {desc}" if desc else label

    @staticmethod
    def _is_single_field(fld: dict[str, Any]) -> bool:
        # verbatim TUI single() rule: one boolean or one string-with-options
        # renders without tabs (the ordinary one-question case)
        ftype = str(fld.get("type") or "")
        return ftype == "boolean" or (ftype == "string" and fld.get("options") is not None)

    @staticmethod
    def _field_label(fld: dict[str, Any]) -> str:
        # tab labels mirror TUI formLabel truncation (24 columns)
        label = " ".join(
            str(fld.get("title") or fld.get("description") or fld.get("key") or "").split()
        )
        return label[:24] + "…" if len(label) > 24 else label

    @staticmethod
    def _review_text(active: list[dict[str, Any]], current: dict[str, Any]) -> str:
        lines: list[str] = []
        for raw in active:
            value = current.get(str(raw.get("key") or ""))
            if isinstance(value, list):
                shown = ", ".join(str(v) for v in value) or "—"
            elif isinstance(value, bool):
                shown = "да" if value else "нет"
            else:
                shown = str(value) if value else "—"
            lines.append(f"{FormsBar._field_label(raw)}: {shown}")
        return "   ·   ".join(lines) if lines else "(полей для ответа нет)"

    @staticmethod
    def _when_ok(fld: dict[str, Any], values: dict[str, Any]) -> bool:
        for cond in fld.get("when") or []:
            if not isinstance(cond, dict):
                continue
            got = values.get(str(cond.get("key") or ""))
            want = cond.get("value")
            op = cond.get("op")
            if op == "eq" and str(got) != str(want):
                return False
            if op == "neq" and str(got) == str(want):
                return False
        return True

    def _field_answered(self, fld: dict[str, Any], value: Any) -> bool:
        ftype = str(fld.get("type") or "")
        if ftype == "external":
            return True  # not answerable by us; never blocks Submit
        if ftype == "boolean":
            return True
        if ftype in ("number", "integer"):
            return True
        if ftype == "multiselect":
            lo = fld.get("minItems")
            picked = value if isinstance(value, list) else []
            return len(picked) >= (lo if isinstance(lo, int) else 0)
        if bool(fld.get("required")) or (ftype == "string" and fld.get("options")):
            return bool(value)
        return True

    @staticmethod
    def _connect_any_change(widget: QWidget, slot: Any) -> None:
        """Hook the common value-changed signals of an editor row.

        Connections live and die with the child widgets (same parent chain as
        the form row) - nothing to keep in a side list.
        """
        for child in (widget, *widget.findChildren(QWidget)):
            if isinstance(child, QComboBox):
                _ = child.currentIndexChanged.connect(slot)
            elif isinstance(child, QCheckBox):
                _ = child.toggled.connect(slot)
            elif isinstance(child, QLineEdit):
                _ = child.textChanged.connect(slot)
            elif isinstance(child, (QSpinBox, QDoubleSpinBox)):
                _ = child.valueChanged.connect(slot)


# ---------------------------------------------------------------- the composite
class OpenCodeChatWidget(QWidget):
    """Drop-in chat panel bound to a configured :class:`OpenCodeSessionStore`
    (SSE worker must already be attached)."""

    sessionChanged = Signal(str)
    #: a path/link inside a card was clicked: (absolute path, 1-based line or 0)
    fileRequested = Signal(str, int)
    #: the agent state of the CURRENT session changed (AgentState value:
    #: "idle" / "running" / "waiting_permission" / "waiting_form") - host-side
    #: gating UI
    agentStateChanged = Signal(str)
    #: a prompt submitted through this widget finished: (message_id, error;
    #: error is "" on success). Lets a programmatic sender await outcomes
    promptFinished = Signal(str, str)
    #: the user-attachment draft changed (C23): the widget has re-rendered
    #: its chips - hosts mirroring the state just need to re-read attached_files()
    attachmentsChanged = Signal()

    def __init__(
        self,
        store: OpenCodeSessionStore,
        controller: ChatController | None = None,
        *,
        parent: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._controller = controller or ChatController(store)
        self._sid: str | None = None
        self._pool = QThreadPool.globalInstance()
        # strong refs: PySide drops the Python wrapper (and its signals
        # QObject) of a QRunnable once our own refs die, even mid-run
        self._tasks: set[_HistoryTask | _ListTask | _PromptTask | _OlderTask] = set()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        self.combo = QComboBox(self)
        self.combo.setAccessibleName("session-picker")
        # footer budget (200 px dock): the picker is the stretch element and
        # the only one that gives way - long titles elide on their own (the
        # style ellipses what does not fit; the full name lives in the
        # tooltip), and below _NARROW_FOOTER_PX it steps aside for the icon
        # picker (resizeEvent), so nothing forces a wide floor
        self.combo.activated.connect(self._on_combo_pick)
        self.sess_btn = QToolButton(self)
        self.sess_btn.setObjectName("session-menu-button")
        self.sess_btn.setText("☰")
        self.sess_btn.setAccessibleName("session-menu")
        self.sess_btn.setToolTip("Сессии")
        self.sess_btn.clicked.connect(self._fill_sess_menu)
        self.sess_btn.setVisible(False)  # resizeEvent flips it in narrow mode
        self.new_btn = QPushButton("+", self)
        self.new_btn.setAccessibleName("new-session")
        self.new_btn.setToolTip("Новая сессия")
        self.new_btn.clicked.connect(self._open_dir_menu)
        self.stop_btn = QPushButton("■", self)
        self.stop_btn.setAccessibleName("abort")
        self.stop_btn.setToolTip("Прервать ответ агента")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.abort)
        # square fixed-size glyph buttons (user request 2026-12-27): a stable
        # footer rhythm at any width - the glyphs never re-flow the row, and
        # the icon picker (narrow mode) keeps the same footprint
        _side = 28
        self.new_btn.setFixedSize(_side, _side)
        self.stop_btn.setFixedSize(_side, _side)
        self.sess_btn.setFixedSize(_side, _side)
        self.state_label = QLabel("", self)
        self.state_label.setObjectName("agent-state")
        self._set_state_dot("idle")
        # context-window meter: fill bar + compact numbers + breakdown tooltip
        self.ctx_bar = QProgressBar(self)
        self.ctx_bar.setObjectName("ctx-bar")
        self.ctx_bar.setRange(0, 1000)  # permille: 0.1% resolution
        self.ctx_bar.setTextVisible(False)
        self.ctx_bar.setFixedWidth(90)
        self.ctx_bar.setFixedHeight(10)
        self.ctx_bar.setStyleSheet(_CTX_STYLES["normal"])
        self.ctx_label = QLabel("ctx —", self)
        self.ctx_label.setObjectName("ctx-label")
        self.ctx_label.setVisible(False)  # numbers live in the bar's tooltip
        self._ctx_wanted = True
        self._ctx_timer: QTimer = QTimer(self)
        self._ctx_timer.setSingleShot(True)
        self._ctx_timer.setInterval(300)
        _ = self._ctx_timer.timeout.connect(self._refresh_ctx)
        self.status_label = QLabel("", self)  # transient errors land here
        self.status_label.setObjectName("chat-status")
        self.status_label.setWordWrap(False)

        self.view = ChatListView(self._controller, self)
        root.addWidget(self.view, 1)
        # click-to-open (Этап 5.3): delegate -> view -> widget public signal
        _ = self.view.fileRequested.connect(self.fileRequested.emit)
        # drag-text selection auto-copy (user request 2026-12-27): the delegate
        # puts the range on the clipboard; the footer confirms the size
        _ = self.view.copied.connect(lambda n: self._status(f"скопировано: {n} симв."))
        # lazy history (item 10): pool-thread REST, applied via the store
        self.view.set_older_fetcher(self._start_older_fetch)

        self.permissions = PermissionsBar(store, self)
        _ = store.permissionAsked.connect(self._on_permission_event)
        _ = store.permissionResolved.connect(lambda _sid, _rid: self.permissions.notify())
        root.addWidget(self.permissions)

        # agent question forms (C21): same inline pattern as permissions
        self.forms = FormsBar(store, self)
        _ = store.formAsked.connect(self._on_form_event)
        _ = store.formResolved.connect(lambda _sid, _rid: self.forms.notify())
        root.addWidget(self.forms)

        # host-context chips strip (Этап 5.2): shows the attachments a send
        # would carry; each chip toggles its attachment off/on for this send.
        # C23 rides on the same strip: a 📎 button (file picker, multi-select)
        # and dropped files become USER attachments - removable chips with ✕,
        # auto-cleared after a send is accepted by the server.
        self.chips_bar = QFrame(self)
        self.chips_bar.setObjectName("context-chips")
        # C23 follow-up (live Wayland finding): Fusion draws plain QToolButtons
        # flat and the 📎 color-emoji glyph lands dark-on-dark - on a real
        # desktop the strip read as "no layout at all". Panel + button chrome
        # from palette mixes (same language as the card tints), emoji kept as
        # decoration only, never as sole content.
        self._apply_chips_strip_style()
        self._chips_lay = QHBoxLayout(self.chips_bar)
        self._chips_lay.setContentsMargins(8, 4, 8, 4)
        self._chips_lay.setSpacing(6)
        self.attach_btn = QToolButton(self.chips_bar)
        self.attach_btn.setObjectName("attach-button")
        self.attach_btn.setText("📎 файл")
        self.attach_btn.setAccessibleName("attach-files")
        self.attach_btn.setToolTip(
            "Прикрепить файлы к следующему сообщению (можно несколько или перетащить)"
        )
        _ = self.attach_btn.clicked.connect(self._pick_attachments)
        self._chips_lay.insertWidget(0, self.attach_btn)
        self._attach_clear_btn = QToolButton(self.chips_bar)
        self._attach_clear_btn.setObjectName("clear-attachments-button")
        self._attach_clear_btn.setText("очистить")
        self._attach_clear_btn.setAccessibleName("clear-attachments")
        self._attach_clear_btn.setToolTip("Убрать все прикреплённые файлы")
        self._attach_clear_btn.setVisible(False)
        _ = self._attach_clear_btn.clicked.connect(self.clear_attached_files)
        self.chips_bar.setVisible(False)
        root.addWidget(self.chips_bar)
        self._context_provider: ChatContextProvider | None = None
        self._context_policy = ContextPolicy()
        self._chips_off: set[tuple[str, str]] = set()  # (kind, uri) toggled off
        # C23: the user-attachment draft (ordered absolute paths). It is a
        # per-widget draft: survives session switches, dies on a successful
        # send (or the ✕ / clear).
        self._user_files: list[str] = []
        self._user_files_set: set[str] = set()
        self._attach_last_dir: str = os.path.expanduser("~")
        self._chips_timer = QTimer(self)  # debounce after input edits
        self._chips_timer.setSingleShot(True)
        self._chips_timer.setInterval(400)
        _ = self._chips_timer.timeout.connect(self._refresh_chips)
        self._chips_poll = QTimer(self)  # host selection can change "silently"
        self._chips_poll.setInterval(1500)
        _ = self._chips_poll.timeout.connect(self._refresh_chips)

        self.input = ChatInput(self)
        self.input.sendRequested.connect(self.send)
        self.input.abortRequested.connect(self.abort)
        _ = self.input.filesDropped.connect(self.attach_files)  # C23 drag & drop
        _ = self.input.textChanged.connect(lambda: self._chips_timer.start())
        # last picked working folder for new sessions (dialog default + menu)
        self._last_dir: str | None = None
        # slash commands (user request 2026-12-27): registry; the popup
        # lives in ChatInput (QCompleter does not attach to QPlainTextEdit)
        self._cmd_handlers: dict[str, Callable[[str], None]] = {
            "rename": self._cmd_rename,
            "models": self._cmd_models,
            "new": self._cmd_new,
            "stop": lambda _args: self.abort(),
            "delete": self._cmd_delete,
            "help": self._cmd_help,
        }
        root.addWidget(self.input)

        # FOOTER (user request 2026-12-26): the session strip moved from the
        # top to the very bottom - the reading column starts at the top and
        # the controls ride under the input. One row that must survive a
        # 200 px dock: combo elides (icon picker + hidden meter below
        # _NARROW_FOOTER_PX via resizeEvent), new/abort are glyphs, state is
        # a dot, status stretches and ellipses with the full text in its
        # tooltip.
        footer = QHBoxLayout()
        footer.setContentsMargins(6, 2, 6, 4)
        footer.addWidget(self.combo, 1)
        footer.addWidget(self.sess_btn)
        footer.addWidget(self.new_btn)
        footer.addWidget(self.stop_btn)
        footer.addWidget(self.ctx_bar)
        footer.addWidget(self.state_label)
        footer.addWidget(self.status_label, 1)
        root.addLayout(footer)

        _ = store.agentStateChanged.connect(self._on_agent_state)
        # per-message tokens land through step.ended / history -> the model's
        # messageChanged; session-cumulative usage only refreshes the tooltip.
        # Debounce so a burst of updates redraws once.
        _ = store.messageChanged.connect(
            lambda sid, _mid: self._ctx_timer.start() if sid == self._sid else None
        )
        _ = store.usageUpdated.connect(self._on_usage_tick)
        _ = store.sessionListChanged.connect(lambda: self._list_timer.start())
        _ = store.storeError.connect(self._show_error)

        # the list refresh is debounced; while the combo popup is open we
        # never rebuild it (that would eat the user's click mid-select) -
        # the timer simply re-arms itself until the popup closes
        self._list_timer: QTimer = QTimer(self)
        self._list_timer.setSingleShot(True)
        self._list_timer.setInterval(800)
        _ = self._list_timer.timeout.connect(lambda: self._refresh_sessions(background=True))
        # seed the combo at startup: sessionListChanged only fires on
        # create/delete/rename, so a fresh window would otherwise show just
        # the fallback id entry for the current session
        self._list_timer.start()

    # -- session management ------------------------------------------------------
    @property
    def session_id(self) -> str | None:
        return self._sid

    def set_session(self, session_id: str, *, background: bool = True) -> None:
        if session_id == self._sid:
            return
        prev = self._sid
        self._sid = session_id
        if prev is not None:
            self._store.abort_load(prev)  # abandon an in-flight fetch's gating
        # relative paths in card text resolve against the session's directory
        self._apply_base_dir(session_id)
        # background mode: no synchronous REST on the GUI thread; the fetch
        # task hands us (messages, permissions, forms) and we feed store.load_session
        self._controller.set_session(session_id, load=not background)
        self.permissions.set_session(session_id)
        self.forms.set_session(session_id)
        self._sync_combo(session_id)
        self.status_label.setText("")
        # stale state must not linger: store only emits on *transitions*, so
        # re-read the actual value once the load completes (helpers below)
        self._set_state_dot("...")
        self.stop_btn.setEnabled(False)
        self.sessionChanged.emit(session_id)
        if background:
            # gate events from NOW so they cannot race (and be wiped by) the
            # snapshot the worker thread is about to take
            self._store.begin_load(session_id)
            self._spawn(_HistoryTask(self._store, session_id), self._on_history)
        else:  # synchronous path (tests, embedders that already have the data)
            self._store.load_session(session_id)
            self._refresh_state()
            self._refresh_ctx()
            self.view.scroll_to_bottom()

    def clear_session(self) -> None:
        """Detach from the opened session (B9: the host just deleted it on the
        server): view, combo and the permission/form bars go back to empty."""
        prev = self._sid
        if prev is None:
            return
        self._sid = None
        self._store.abort_load(prev)
        self._controller.set_session(None)
        self.permissions.set_session(None)
        self.forms.set_session(None)
        self._sync_combo(None)
        self.status_label.setText("")
        self.state_label.setText("")
        self.state_label.setToolTip("")
        self.stop_btn.setEnabled(False)
        self.sessionChanged.emit("")

    def _spawn(
        self, task: _HistoryTask | _ListTask | _PromptTask | _OlderTask, handler: object
    ) -> None:
        self._tasks.add(task)

        def _release(*_args: object) -> None:
            self._tasks.discard(task)

        _ = task.signals.finished.connect(handler)  # queued: receiver is self
        _ = task.signals.finished.connect(_release)  # housekeeping, direct
        self._pool.start(task)

    def _on_history(
        self, sid: str, messages: Any, permissions: Any, forms: Any, older: Any, error: Any
    ) -> None:
        if sid != self._sid:  # a newer switch won the race
            if logger.isEnabledFor(logging.DEBUG):
                # [life-dbg] history arrived for a session that is no longer
                # open - without this line a lost hop looks like "empty view"
                logger.debug("[life-dbg] history for %s dropped (current=%s)", sid, self._sid)
            return
        if error:
            self._show_error(str(error))
            return
        prefetched = (
            (messages, permissions, forms, older) if messages is not None else None
        )  # 4-tuple: windowed tail + the older-page cursor (item 10)
        self._store.load_session(sid, prefetched=prefetched)  # type: ignore[arg-type]
        if self._store.is_loaded(sid):
            # already loaded before: load_session returns silently (no
            # historyLoaded), so the controller needs an explicit nudge
            self._controller.schedule(immediate=True)
        self._refresh_state()
        self._refresh_ctx()
        self.view.scroll_to_bottom()

    # -- lazy history (ROADMAP item 10) ------------------------------------------
    def _start_older_fetch(self) -> None:
        """Older-page strategy injected into the view: reserve the page
        (store-side single-flight guard), run the REST on the pool; the page
        is applied on the main thread by ``_on_older``."""
        sid = self._sid
        if sid is None:
            return
        reserved = self._store.begin_older_fetch(sid)
        if reserved is None:
            if logger.isEnabledFor(logging.DEBUG):
                # [older-dbg] the view wanted a page but the store refused
                # (no cursor / not loaded / one already in flight)
                logger.debug("[older-dbg] fetch refused for %s", sid)
            return
        cursor, limit = reserved
        self._spawn(_OlderTask(self._store.client, sid, cursor, limit), self._on_older)

    def _on_older(self, sid: str, cursor: Any, page: Any, next_cursor: Any, error: Any) -> None:
        # applies to ANY session the store still tracks (a page for a
        # switched-away session lands in that session's window just fine; a
        # deleted/reloaded session is dropped by the store's cursor guard)
        _ = self._store.apply_older_page(
            sid, str(cursor), page, next_cursor, error=str(error) if error else None
        )

    def can_load_older(self) -> bool:
        """True while an older history page is reachable for the open session."""
        return self._controller.has_older()

    def load_older_messages(self) -> None:
        """Public nudge: fetch one older page now (the view auto-prefetches
        on its own when the user nears the top)."""
        self.view.load_older_now()

    # -- context-window meter ---------------------------------------------------
    def _on_usage_tick(self, session_id: str) -> None:
        if session_id == self._sid:  # cumulative usage only feeds the tooltip
            self._ctx_timer.start()

    def minimumSizeHint(self) -> QSize:
        """(user request 2026-12-26) the footer must survive a 200 px dock.
        The WIDE-mode hints (combo floor + fixed 90 px meter) must not pin
        the widget above that: narrow mode swaps the combo for an icon and
        hides the meter, and the real footprint at 200 px is far below."""
        hint = super().minimumSizeHint()
        return QSize(200, hint.height())

    # -- footer helpers (user request 2026-12-26: bottom strip, 200 px) -------
    def _set_state_dot(self, word: str, color: str | None = None) -> None:
        """The state indicator is a coloured dot; the word itself lives in
        the tooltip (a text label does not fit the 200 px budget)."""
        self.state_label.setText("●")
        self.state_label.setStyleSheet(f"color: {color or '#7f8c8d'};")
        self.state_label.setToolTip(word)

    def _apply_ctx_meter(self) -> None:
        """The fixed 90 px meter is the one footer element that does not
        squeeze - below the narrow threshold it steps aside (the numbers
        live in its tooltip)."""
        self.ctx_bar.setVisible(self._ctx_wanted and self.width() >= _NARROW_FOOTER_PX)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        narrow = self.width() < _NARROW_FOOTER_PX
        # the picker flips with the meter: long session titles cannot elide
        # into 200 px, so narrow mode swaps the combo for an icon that opens
        # the same list as a popup menu
        self.combo.setVisible(not narrow)
        self.sess_btn.setVisible(narrow)
        self._apply_ctx_meter()

    def _fill_sess_menu(self, _button: QToolButton) -> None:
        menu = QMenu(self.sess_btn)
        menu.setAccessibleName("session-menu-popup")
        for i in range(self.combo.count()):
            sid = self.combo.itemData(i)
            act = menu.addAction(self.combo.itemText(i))
            act.setToolTip(str(sid))
            act.triggered.connect(
                lambda _checked=False, d=sid: (
                    self.set_session(str(d)) if isinstance(d, str) else None
                )
            )
        _ = menu.exec(self.sess_btn.mapToGlobal(self.sess_btn.rect().bottomLeft()))

    def _refresh_ctx(self) -> None:
        stats = self._store.context_stats(self._sid) if self._sid else None
        if stats is None:
            self.ctx_label.setText("ctx —")
            self._ctx_wanted = True
            self._apply_ctx_meter()
            self.ctx_bar.setValue(0)
            self.ctx_bar.setToolTip("")
            self.ctx_label.setToolTip("")
            return
        limit = stats.get("limit")
        used = int(stats.get("used") or 0)
        if limit:
            pct = used / limit * 100.0
            self._ctx_wanted = True
            self._apply_ctx_meter()
            self.ctx_label.setText(f"ctx {_fmt_tokens(used)}/{_fmt_tokens(limit)} {pct:.0f}%")
            self.ctx_bar.setValue(min(1000, int(pct * 10)))  # bar clamps, text does not
            bucket = "hot" if pct >= 90 else "warm" if pct >= 70 else "normal"
            self.ctx_bar.setStyleSheet(_CTX_STYLES[bucket])
        else:
            # unknown model limit: no bar at all (an empty thin frame just
            # looks like a broken widget)
            self._ctx_wanted = False
            self._apply_ctx_meter()
            self.ctx_label.setText(f"ctx {_fmt_tokens(used)} / ?")
        model = stats.get("model") or "?"
        cost = stats.get("cost")
        cost_s = f"${cost:.4f}" if isinstance(cost, (int, float)) else "—"
        limit_s = f"{limit:,}" if limit else "неизвестен"
        rows = [
            f"<tr><td>заполнено контекста</td><td align=right>{used:,}</td></tr>",
            f"<tr><td>лимит модели</td><td align=right>{limit_s}</td></tr>",
            f"<tr><td>prompt input</td><td align=right>{stats['input']:,}</td></tr>",
            f"<tr><td>cache read</td><td align=right>{stats['cache_read']:,}</td></tr>",
            f"<tr><td>cache write</td><td align=right>{stats['cache_write']:,}</td></tr>",
            f"<tr><td>вывод (output)</td><td align=right>{stats['output']:,}</td></tr>",
            f"<tr><td>reasoning</td><td align=right>{stats['reasoning']:,}</td></tr>",
            f"<tr><td>стоимость хода</td><td align=right>{cost_s}</td></tr>",
        ]
        # session-cumulative totals from session.usage.updated (all calls)
        cum = self._store.session_usage(self._sid or "") if self._sid else None
        if isinstance(cum, dict):
            ct = cum.get("tokens") or {}
            cc = ct.get("cache") or {}

            def _n(v: Any) -> int:
                return int(v) if isinstance(v, (int, float)) else 0

            ccost = cum.get("cost")
            cum_cost = f"${ccost:.4f}" if isinstance(ccost, (int, float)) else "—"
            rows.append(
                f"<tr><td colspan=2><i>итог по сессии (накоплено):</i></td></tr>"
                f"<tr><td>input / output</td><td align=right>"
                f"{_n(ct.get('input')):,} / {_n(ct.get('output')):,}</td></tr>"
                f"<tr><td>cache read</td><td align=right>{_n(cc.get('read')):,}</td></tr>"
                f"<tr><td>стоимость сессии</td><td align=right>{cum_cost}</td></tr>"
            )
        tip = f"<b>{model}</b><br><table>" + "".join(rows) + "</table>"
        self.ctx_label.setToolTip(tip)
        self.ctx_bar.setToolTip(tip)

    def _refresh_state(self) -> None:
        if self._sid is not None:
            self._on_agent_state(self._sid, self._store.agent_state(self._sid).value)

    def _refresh_sessions(self, *, background: bool) -> None:
        if self.combo.view().isVisible():  # popup open: retry after it closes
            self._list_timer.start()
            return
        if not background:
            self._populate_combo(self._store.refresh_session_list(force=True))
            self._apply_base_dir(self._sid)
            return
        task = _ListTask(self._store)
        # bound slot on a QObject receiver: auto-connect queues onto the GUI
        # thread (a bare lambda would run in the worker thread)
        self._spawn(task, self._on_list)

    @Slot(str, object, object, object)
    def _on_list(self, _tag: str, sessions: object, _permissions: object, error: object) -> None:
        if error or not isinstance(sessions, list):
            if error:
                self._show_error(f"session list failed: {error}")
            return
        payloads = [dict(s) for s in sessions]
        self._store.adopt_session_list(payloads)  # fuels session_directory()
        self._apply_base_dir(self._sid)
        self._populate_combo(payloads)

    def _populate_combo(self, sessions: list[dict[str, Any]]) -> None:
        current = self._sid
        self.combo.blockSignals(True)
        self.combo.clear()
        for info in sessions:
            sid = str(info.get("id") or "")
            title = str(info.get("title") or sid)
            self.combo.addItem(title, sid)
        if current:
            ids = {str(info.get("id") or "") for info in sessions}
            if current not in ids:
                # the opened session died elsewhere (SSE/host delete): detach
                # fully (combo currentIndex -1, state cleared) instead of
                # parking on the fallback item with no cards ever loaded
                if logger.isEnabledFor(logging.DEBUG):
                    # [life-dbg] refresh without the current sid -> detach
                    logger.debug(
                        "[life-dbg] detach: current %s missing from %d-item payload",
                        current,
                        len(sessions),
                    )
                self.combo.blockSignals(False)
                self.clear_session()
                return
            self._sync_combo(current)
        else:
            # QComboBox promotes the first item added to an empty combo; with
            # no session open (detached after a host delete - user requirement
            # 2026-12-27: «после удаления нет выбора») stay unselected
            self.combo.setCurrentIndex(-1)
        self.combo.blockSignals(False)

    def _sync_combo(self, session_id: str | None) -> None:
        if session_id is None:  # detached (e.g. the host deleted the session)
            self.combo.blockSignals(True)
            self.combo.setCurrentIndex(-1)
            self.combo.blockSignals(False)
            return
        for i in range(self.combo.count()):
            if self.combo.itemData(i) == session_id:
                self.combo.setCurrentIndex(i)
                self._update_dir_tooltip()
                return
        self.combo.blockSignals(True)
        self.combo.addItem(session_id, session_id)
        self.combo.setCurrentIndex(self.combo.count() - 1)
        self._update_dir_tooltip()
        self.combo.blockSignals(False)

    def _on_combo_pick(self, index: int) -> None:
        sid = self.combo.itemData(index)
        if isinstance(sid, str):
            self.set_session(sid)

    def new_session(self) -> None:
        self._create_session(None)

    # -- optional working-folder attribute (user request 2026-12-27) -------------
    def _create_session(self, directory: str | None) -> None:
        try:
            info = self._store.create_session(title="chat widget", directory=directory)
        except Exception as exc:
            self._show_error(f"create failed: {exc}")
            return
        sid = str(info.get("id") or "")
        if not sid:
            return
        if directory:
            self._last_dir = directory
        self.set_session(sid)  # rebuild clears the status line: confirm after it
        if directory:
            self._status(f"сессия создана в {directory}")

    def _recent_directories(self) -> list[str]:
        seen: list[str] = []
        for d in [self._last_dir, *self._store.known_directories()]:
            if d and d not in seen:
                seen.append(d)
        return seen[:5]

    def _dir_menu(self) -> QMenu:
        """Folder picker popup for new sessions: recent/known directories,
        the store default, and a full browse. Existing sessions keep their
        folder - PATCH has no location verb, so it is creation-time only."""
        menu = QMenu(self)
        menu.setAccessibleName("dir-menu")
        for d in self._recent_directories():
            act = menu.addAction(d)
            act.triggered.connect(lambda _checked=False, dd=d: self._create_session(dd))
        base = self._store.directory
        if base and base not in self._recent_directories():
            act = menu.addAction(f"по умолчанию: {base}")
            act.triggered.connect(lambda _checked=False: self._create_session(base))
        pick = menu.addAction("выбрать другую папку…")
        pick.triggered.connect(self._pick_dir_then_create)
        return menu

    def _open_dir_menu(self) -> None:
        menu = self._dir_menu()
        pos = self.new_btn.mapToGlobal(QPoint(0, self.new_btn.height()))
        menu.exec(pos)

    def _pick_dir_then_create(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Рабочая папка сессии", self._last_dir or "")
        if d:
            self._create_session(d)

    def _cmd_new(self, args: str) -> None:
        path = args.strip()
        if not path:
            self._open_dir_menu()
            return
        if not os.path.isdir(path):
            self._status(f"нет такой папки: {path}", error=True)
            return
        self._create_session(path)

    def _update_dir_tooltip(self) -> None:
        """Combo tooltip: session title + its working folder (the folder is a
        server-side attribute fixed at creation, display-only afterwards)."""
        idx = self.combo.currentIndex()
        if idx < 0:
            return
        title = self.combo.itemText(idx)
        sid = self.combo.itemData(idx)
        d = self._store.session_directory(str(sid)) if isinstance(sid, str) else None
        self.combo.setToolTip(f"{title} — {d}" if d else title)

    # -- host context (Этап 5.2) --------------------------------------------------
    def set_context_provider(
        self, provider: ChatContextProvider | None, *, policy: ContextPolicy | None = None
    ) -> None:
        """Give the widget a view of the embedding app (file/selection/diags).

        Passing ``None`` disables the attachment pipeline entirely.
        """
        self._context_provider = provider
        if policy is not None:
            self._context_policy = policy
        self._chips_off.clear()
        if provider is not None:
            self._chips_poll.start()
        else:
            self._chips_poll.stop()
        self._refresh_chips()

    def pending_attachments(self) -> list[ContextAttachment]:
        """Attachments the current send would carry: user picks first, then
        provider context (chips minus toggles, minus paths the user already
        attached themselves)."""
        others = (
            [
                a
                for a in build_attachments(self._context_provider, self._context_policy)
                if (a.kind, a.uri) not in self._chips_off
                and (a.path is None or a.path not in self._user_files_set)
            ]
            if self._context_provider is not None
            else []
        )
        return self._pending_user_attachments() + others

    def _apply_base_dir(self, session_id: str | None) -> None:
        directory = self._store.session_directory(session_id or "") if session_id else None
        self.view.set_base_dir(directory or self._store.directory)

    def _apply_chips_strip_style(self) -> None:
        """Palette-derived QSS for the attachment strip (mirrors the delegate's
        card tints): a slightly recessed panel, pill-framed chips, and real
        button chrome for every control in it. Addressed by objectName, not
        by element type: a descendant `QToolButton` selector leaks into the
        composite user-chip widgets and wrecks their child geometry."""
        pal = self.palette()
        base = pal.color(QPalette.ColorRole.Base)
        window = pal.color(QPalette.ColorRole.Window)
        text = pal.color(QPalette.ColorRole.Text)
        bg = mix(base, window, 0.5).name()
        border = mix(text, base, 0.66).name()
        self.chips_bar.setStyleSheet(
            f"#context-chips {{ background: {bg}; border-bottom: 1px solid {border}; }}"
            "#context-chip {"  # composite user chip: pill around label + ✕
            f" border: 1px solid {border}; border-radius: 8px; padding: 0 4px; }}"
            f"#attach-button, #clear-attachments-button, #provider-chip,"
            f"#detach-file-button {{ border: 1px solid {border};"
            " border-radius: 4px; padding: 1px 7px; }"
            f"#provider-chip:checked {{ background: {border}; }}"
        )

    def _refresh_chips(self) -> None:
        # Rebuild only the DYNAMIC part of the strip. The persistent 📎
        # button stays the layout's first item forever: takeAt'ing a
        # persistent button without a matching re-insert leaves it parented
        # but layout-less, and Qt parks such orphans at (0,0) - invisible in
        # geometry yet painted ON TOP of the chips (found live on Wayland:
        # the 📎 glyph drew over the first chip's label, and with an empty
        # draft the strip read as "no layout at all"). The "очистить" button
        # moves: it is taken from the tail and re-added after the chips.
        lay = self._chips_lay
        if lay.indexOf(self.attach_btn) != 0:  # (re)anchor the picker at the head
            lay.insertWidget(0, self.attach_btn)
        clear = self._attach_clear_btn
        while lay.count() > 1:  # index 0: the attach button stays in place
            item = lay.takeAt(1)
            if item is None:
                break
            widget = item.widget()
            if widget is clear:
                continue  # re-added after the new chips below
            if widget is not None:
                # immediate unlink: deleteLater alone would leave stale
                # children visible to findChildren until the next loop pass
                widget.setParent(None)
                widget.deleteLater()
        provider = self._context_provider
        provider_attachments: list[ContextAttachment] = []
        if provider is not None:
            provider_attachments = build_attachments(provider, self._context_policy)
            # a user-attached file supersedes the provider's own chip for the
            # same path (one chip, one way to remove it)
            provider_attachments = [
                a
                for a in provider_attachments
                if a.path is None or a.path not in self._user_files_set
            ]
        for a in self._pending_user_attachments():
            chip = self._make_close_chip(a)
            chip.show()  # composite chip is a plain QWidget: it must be shown
            self._chips_lay.addWidget(chip)
        for a in provider_attachments:
            key = (a.kind, a.uri)
            chip = QToolButton(self.chips_bar)
            chip.setObjectName("provider-chip")
            chip.setCheckable(True)
            chip.setChecked(key not in self._chips_off)
            chip.setText("📎 " + a.name)
            tip = a.uri if not a.uri.startswith("data:") else "data:text/plain (diagnostics)"
            chip.setToolTip(f"{a.kind}: {tip}" if len(tip) < 200 else f"{a.kind}: {tip[:80]}…")
            _ = chip.toggled.connect(lambda on, k=key: self._on_chip_toggled(k, on))
            chip.show()
            self._chips_lay.addWidget(chip)
        self._attach_clear_btn.setVisible(bool(self._user_files))
        self._chips_lay.addWidget(self._attach_clear_btn)
        self._chips_lay.addStretch(1)
        # visible when there is anything to show - chips or a user draft (the
        # picker button rides along and stays reachable); a provider that
        # yields no attachments under the current policy does NOT hold the
        # strip open empty
        self.chips_bar.setVisible(bool(provider_attachments or self._user_files))

    def _make_close_chip(self, a: ContextAttachment) -> QWidget:
        """User attachment: label + a real ✕ button (no close-button API in PySide
        6.12, so the chip is composed). Clicking ✕ removes it for good -
        unlike a provider chip, which only toggles off for this send."""
        chip = QWidget(self.chips_bar)
        chip.setObjectName("context-chip")
        lay = QHBoxLayout(chip)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        label = QLabel("📎 " + a.name, chip)
        label.setToolTip(f"прикреплённый пользователем файл: {a.path}")
        close = QToolButton(chip)
        close.setObjectName("detach-file-button")
        close.setText("✕")  # ✕ (ruff flags the multiplication sign as ambiguous)
        close.setAccessibleName("detach-file")
        close.setToolTip("убрать файл из аттача")
        _ = close.clicked.connect(lambda _c, p=a.path: self.remove_attached_file(p or ""))
        lay.addWidget(label)
        lay.addWidget(close)
        return chip

    def _on_chip_toggled(self, key: tuple[str, str], on: bool) -> None:
        if on:
            self._chips_off.discard(key)
        else:
            self._chips_off.add(key)

    # -- user file attachments (C23) ------------------------------------------------
    MAX_USER_ATTACHMENTS = 12  # hard UI guard: 12+ file chips are unusable anyway

    def attached_files(self) -> list[str]:
        """The current attachment draft (ordered absolute paths)."""
        return list(self._user_files)

    def attach_files(self, paths: Iterable[str]) -> None:
        """Attach local files (picker/drop/host API). Idempotent: re-attaching
        the same path does not duplicate the chip; directories are skipped."""
        added = False
        for raw in paths:
            path = os.path.abspath(os.path.expanduser(str(raw)))
            if not os.path.isfile(path) or path in self._user_files_set:
                continue
            if len(self._user_files) >= self.MAX_USER_ATTACHMENTS:
                self._show_error(f"не больше {self.MAX_USER_ATTACHMENTS} файлов на одно сообщение")
                break
            self._user_files.append(path)
            self._user_files_set.add(path)
            added = True
        if added:
            self._refresh_chips()
            self.attachmentsChanged.emit()

    def remove_attached_file(self, path: str) -> None:
        path = os.path.abspath(os.path.expanduser(path))
        if path in self._user_files_set:
            self._user_files.remove(path)
            self._user_files_set.discard(path)
            self._refresh_chips()
            self.attachmentsChanged.emit()

    def clear_attached_files(self) -> None:
        if self._user_files:
            self._user_files.clear()
            self._user_files_set.clear()
            self._refresh_chips()
            self.attachmentsChanged.emit()

    def _pending_user_attachments(self) -> list[ContextAttachment]:
        return [file_attachment(p) for p in self._user_files]

    def _pick_attachments(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Прикрепить файлы", self._attach_last_dir)
        if paths:
            self._attach_last_dir = os.path.dirname(paths[0])
            self.attach_files(paths)

    # -- actions ------------------------------------------------------------------
    def send_prompt(
        self, text: str, attachments: Iterable[ContextAttachment] | None = None
    ) -> str | None:
        """Send a prompt programmatically (host -> chat half of the API).

        ``attachments=None`` carries the current chip selection, exactly like
        the send button; an explicit iterable overrides it (nothing is pushed
        into the chip bar - per-send injection). Returns the stable client-side
        prompt id, or ``None`` when rejected (empty text / no session open).
        """
        text = text.strip()
        if not text or self._sid is None:
            return None
        mid = _new_prompt_id()
        pending = self.pending_attachments() if attachments is None else list(attachments)
        files: list[dict[str, object]] | None = (
            [a.to_prompt_file() for a in pending] if pending else None
        )
        task = _PromptTask(self._store, self._sid, text, mid, files)
        # bound slot receiver: _spawn queues the finished() signal onto the GUI
        # thread and keeps a reference until it fires (no GC race)
        self._spawn(task, self._on_prompt_sent)
        return mid

    def send(self) -> None:
        text = self.input.toPlainText()
        if text.lstrip().startswith("/"):
            # slash command (user request 2026-12-27): executed here, never
            # sent to the server as a prompt
            self.input.clear()
            self._run_command(text.strip())
            return
        if self.send_prompt(text) is not None:
            self.input.clear()

    def _run_command(self, line: str) -> None:
        """ "/name args" dispatch: the name is looked up in the command
        registry, the rest of the line rides along as the argument string."""
        head, _, rest = line[1:].partition(" ")
        handler = self._cmd_handlers.get(head.lower())
        if handler is None:
            self._status(f"неизвестная команда «/{head}» — /help для списка", error=True)
            return
        handler(rest)

    # -- slash commands ---------------------------------------------------------
    def _cmd_rename(self, args: str) -> None:
        title = args.strip()
        if not title or self._sid is None:
            self._status("/rename: укажите заголовок: /rename <текст>", error=True)
            return
        try:
            self._store.rename_session(self._sid, title)
        except Exception as exc:
            self._show_error(f"rename failed: {exc}")
            return
        # mirror the rename locally at once (the SSE session.renamed refresh
        # follows and re-confirms it)
        for i in range(self.combo.count()):
            if self.combo.itemData(i) == self._sid:
                self.combo.setItemText(i, title)
                self._update_dir_tooltip()
                break
        self._status(f"сессия переименована: {title}")

    def _cmd_models(self, _args: str) -> None:
        menu = self._models_menu()
        pos = self.input.mapToGlobal(QPoint(0, 0))
        menu.exec(pos - QPoint(0, menu.sizeHint().height()))

    def _models_menu(self) -> QMenu:
        """Popup picker for /models: choosing a model switches the session
        model right away (POST /api/session/{id}/model)."""
        menu = QMenu(self.input)
        menu.setAccessibleName("models-menu")
        try:
            models = self._store.list_models()
        except Exception as exc:
            self._show_error(f"models failed: {exc}")
            return menu
        for m in models:
            pid = str(m.get("providerID") or "")
            mid = str(m.get("id") or m.get("modelID") or "")
            label = str(m.get("name") or "") or (f"{pid}/{mid}" if pid and mid else str(m))
            act = menu.addAction(label)
            act.setData((pid, mid))
            act.triggered.connect(lambda _checked=False, p=pid, i=mid: self._on_model_pick(p, i))
        if not menu.actions():
            menu.addAction("нет доступных моделей").setEnabled(False)
        return menu

    def _on_model_pick(self, provider_id: str, model_id: str) -> None:
        """/models pick: switch the session model NOW (POST /api/session/
        {id}/model) - the server has no per-prompt model field, so arming the
        next prompt would silently do nothing (live report)."""
        if self._sid is None:
            return
        try:
            self._store.set_session_model(self._sid, provider_id, model_id)
        except Exception as exc:
            self._show_error(f"model switch failed: {exc}")
            return
        label = f"{provider_id}/{model_id}" if provider_id else model_id
        self._status(f"модель сессии: {label}")

    def _cmd_help(self, _args: str) -> None:
        menu = self._help_menu()
        pos = self.input.mapToGlobal(QPoint(0, 0))
        menu.exec(pos - QPoint(0, menu.sizeHint().height()))

    def _help_menu(self) -> QMenu:
        menu = QMenu(self.input)
        menu.setAccessibleName("help-menu")
        for name in sorted(_COMMAND_HELP):
            act = menu.addAction(f"/{name} — {_COMMAND_HELP[name]}")
            act.triggered.connect(lambda _checked=False, n=name: self.input.insert_command(f"/{n}"))
        return menu

    def _cmd_delete(self, _args: str) -> None:
        if self._sid is None:
            return
        resp = QMessageBox.question(
            self,
            "Удалить сессию?",
            "Сессия и её история будут удалены на сервере. Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if resp != QMessageBox.StandardButton.Yes:
            return
        try:
            self._store.delete_session(self._sid)
        except Exception as exc:
            self._show_error(f"delete failed: {exc}")
            return
        self.clear_session()

    def _status(self, text: str, *, error: bool = False) -> None:
        """One-line footer status: transient errors land here red, plain
        confirmations here unstyled; the full text rides in the tooltip."""
        self.status_label.setText(text)
        self.status_label.setToolTip(text)
        self.status_label.setProperty("error", error)
        style = self.status_label.style()
        style.unpolish(self.status_label)
        style.polish(self.status_label)

    def input_text(self) -> str:
        """What the user has typed (pre-fill/inspect from the host app)."""
        return self.input.toPlainText()

    def set_input_text(self, text: str) -> None:
        self.input.setPlainText(text)

    @Slot(str, str, str)
    def _on_prompt_sent(self, session_id: str, message_id: str, error: str) -> None:
        if session_id != self._sid:
            return
        self.promptFinished.emit(message_id, error)
        if error:
            self._show_error(f"send failed: {error}")
            # a failed send keeps the attachment draft: retrying must not
            # silently drop the files the user picked
        else:
            # C23 auto-clear: the server accepted the message with its files -
            # the draft is consumed, the next send starts clean
            self.clear_attached_files()

    def abort(self) -> None:
        if self._sid is None:
            return
        try:
            self._store.interrupt(self._sid)
        except Exception as exc:
            self._show_error(f"abort failed: {exc}")

    # -- signals ------------------------------------------------------------------
    def _on_permission_event(self, req: dict[str, Any]) -> None:
        if self._sid is not None and req.get("sessionID") in (self._sid, None):
            self.permissions.notify()

    def _on_form_event(self, form: dict[str, Any]) -> None:
        if self._sid is not None and form.get("sessionID") in (self._sid, None):
            self.forms.notify()

    def _on_agent_state(self, sid: str, state: str) -> None:
        if sid != self._sid:
            return
        glyph = {
            AgentState.IDLE.value: "idle",
            AgentState.RUNNING.value: "running…",
            AgentState.WAITING_PERMISSION.value: "waiting permission",
            AgentState.WAITING_FORM.value: "waiting answer",
        }
        self._set_state_dot(glyph.get(state, state), _STATE_DOT.get(state))
        self.stop_btn.setEnabled(state != AgentState.IDLE.value)
        self.agentStateChanged.emit(state)

    def _show_error(self, message: str) -> None:
        self._status(message, error=True)
