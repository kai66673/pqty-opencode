"""Standalone demo host application for OpenCodeChatWidget (Этап 5 reference).

A real top-level window around the widget: session sidebar dock, a read-only
file viewer dock (click-to-open target *and* the context provider feeding
selections/current file into prompt attachments), status bar (SSE state,
server, errors), and a menu bar (new session / refresh / about).
Run it against the shared OpenCode service::

    uv run python -m opencode_qt.chat_app                    # last session
    uv run python -m opencode_qt.chat_app --session ses_...  # explicit one
    uv run python -m opencode_qt.chat_app --managed          # spawn own server

or via the installed console script ``opencode-chat``.
"""

# pyright: reportUnusedCallResult=false
# pyright: reportUnannotatedClassAttribute=false
# pyright: reportUnknownLambdaType=false

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from typing import Any

from PySide6.QtCore import (
    QDateTime,
    QEvent,
    QObject,
    QRunnable,
    QSettings,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QCloseEvent, QColor, QFont, QKeyEvent, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QDockWidget,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .chat_widget import OpenCodeChatWidget
from .context import ContextDiagnostic, ContextPolicy, ContextSelection
from .logging_setup import setup_logging
from .store import OpenCodeSessionStore

#: hard cap for the demo viewer - beyond this we refuse to slurp the file
MAX_VIEWER_BYTES = 2 * 1024 * 1024

logger = logging.getLogger(__name__)

#: B9: the demo host persists its window/docks layout and the last opened
#: session; single funnel so tests can redirect the whole storage per-test
SETTINGS_ORG = "pqty"
SETTINGS_APP = "opencode-chat"


def _settings() -> QSettings:
    return QSettings(SETTINGS_ORG, SETTINGS_APP)


def _ago_label(updated_ms: float | None, now_ms: float | None = None) -> str:
    """Compact activity stamp for sidebar rows ('только что'/'5 мин'/'2 ч'/'3 д').

    ``updated_ms`` arrives on the server clock (epoch ms); ``now_ms`` is
    injectable for deterministic tests."""
    if not updated_ms:
        return ""
    now = time.time() * 1000.0 if now_ms is None else now_ms
    minutes = max(0.0, now - updated_ms) / 60_000.0
    if minutes < 1.5:
        return "только что"
    if minutes < 60:
        return f"{int(minutes)} мин"
    hours = minutes / 60.0
    if hours < 24:
        return f"{int(hours)} ч"
    return f"{int(hours / 24)} д"


# ---------------------------------------------------------------- sidebar fetch
class _ListReady(QObject):
    done = Signal(list, str)  # session payloads, error ("" = none)


class _FetchSessions(QRunnable):
    """REST only; results are queued back onto the GUI thread by Qt."""

    def __init__(self, store: OpenCodeSessionStore) -> None:
        super().__init__()
        self._store = store
        self.ready = _ListReady()

    def run(self) -> None:
        try:
            sessions = list(self._store.client.iter_sessions(directory=self._store.directory))
            error = ""
        except Exception as exc:  # surfaced in the status bar
            sessions, error = [], str(exc)
        self.ready.done.emit(sessions, error)


# ---------------------------------------------------------------- window
class ChatDemoWindow(QMainWindow):
    def __init__(
        self,
        store: OpenCodeSessionStore,
        *,
        worker: Any | None = None,
        server_label: str = "",
        parent: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._worker = worker
        self._pool = QThreadPool.globalInstance()

        self.setWindowTitle("OpenCode Qt — demo host")
        self.resize(1180, 760)

        self.chat = OpenCodeChatWidget(store, parent=self)
        self.setCentralWidget(self.chat)

        self.sessions = QListWidget(self)
        self.sessions.setAccessibleName("session-list")
        _ = self.sessions.itemClicked.connect(self._on_session_clicked)
        # B9: search box, context menu (rename/delete), F2/Del keys, rows
        # stamped with activity time and sorted most-recent-first
        self.sessions.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        _ = self.sessions.customContextMenuRequested.connect(self._session_context_menu)
        _ = self.sessions.installEventFilter(self)
        self.session_search = QLineEdit(self)
        self.session_search.setAccessibleName("session-search")
        self.session_search.setPlaceholderText("поиск по названию…")
        self.session_search.setClearButtonEnabled(True)
        _ = self.session_search.textChanged.connect(self._filter_sessions)
        side = QWidget(self)
        side_lay = QVBoxLayout(side)
        side_lay.setContentsMargins(0, 0, 0, 0)
        side_lay.setSpacing(0)
        side_lay.addWidget(self.session_search)
        side_lay.addWidget(self.sessions)
        dock = QDockWidget("Сессии", self)
        dock.setAccessibleName("session-dock")
        dock.setObjectName("session-dock")  # saveState()/restoreState() anchor
        dock.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea)
        dock.setWidget(side)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)
        self._sessions_dock = dock

        # read-only file viewer dock (Этап 5.5): target of click-to-open and
        # the context provider feeding selection/current-file into sends
        self.viewer = QPlainTextEdit(self)
        self.viewer.setObjectName("file-viewer")
        self.viewer.setReadOnly(True)
        self.viewer.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.viewer.setAccessibleName("file-viewer")
        mono = QFont("monospace")
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self.viewer.setFont(mono)
        self._viewer_path: str | None = None
        self.file_dock = QDockWidget("Файл", self)
        self.file_dock.setObjectName("file-dock")
        self.file_dock.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea)
        self.file_dock.setWidget(self.viewer)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.file_dock)
        self.file_dock.setVisible(False)
        _ = self.chat.fileRequested.connect(self.open_file)
        _ = self.viewer.copyAvailable.connect(
            lambda ok: self.statusBar().showMessage(
                f"выделено строк: {self._selection_lines()}" if ok else "", 4000
            )
        )
        # provider feeds the viewer's SELECTION into sends (an explicit user
        # gesture); a plain link-click only emits fileRequested + opens the
        # dock to read - it no longer turns the opened file into an attachment
        # (ContextPolicy.attach_current_file is off by default since the C23
        # field report; hosts wanting ambient IDE context opt in explicitly)
        self.chat.set_context_provider(self, policy=ContextPolicy(attach_current_file=False))

        self.conn_label = QLabel("SSE: —", self)
        self.server_label = QLabel(server_label, self)
        sb = self.statusBar()
        sb.addPermanentWidget(self.server_label)
        sb.addPermanentWidget(self.conn_label)

        self._build_menu()

        self._list_timer = QTimer(self)
        self._list_timer.setSingleShot(True)
        self._list_timer.setInterval(600)
        _ = self._list_timer.timeout.connect(self.refresh_sessions)

        _ = store.connectionChanged.connect(self._on_connection)
        _ = store.storeError.connect(lambda msg: sb.showMessage(msg, 8000))
        _ = store.sessionListChanged.connect(self._list_timer.start)
        _ = self.chat.sessionChanged.connect(self._on_session_changed)

        self._auto_open_pending = True
        self._restore_ui_state()

    # -- menu ---------------------------------------------------------------------
    def _build_menu(self) -> None:
        bar = self.menuBar()
        file_menu = bar.addMenu("&Файл")
        new_action = file_menu.addAction("&Новая сессия", self.chat.new_session)
        _ = new_action.setShortcut("Ctrl+N")
        refresh_action = file_menu.addAction("&Обновить список сессий", self.refresh_sessions)
        _ = refresh_action.setShortcut("Ctrl+R")
        attach_action = file_menu.addAction("&Прикрепить текущий файл", self._attach_current_file)
        _ = attach_action.setShortcut("Ctrl+T")
        quit_action = file_menu.addAction("&Выход", self.close)
        _ = quit_action.setShortcut("Ctrl+Q")
        help_menu = bar.addMenu("&Справка")
        _ = help_menu.addAction(
            "О программе",  # noqa: RUF001 - standalone Cyrillic preposition
            lambda: QMessageBox.about(
                self,
                "Справка",
                "\n".join(
                    (
                        "Демо-хост виджета чата.",
                        "Сайдбар сессий, строка состояния, меню.",
                        "HTTP + SSE, API V2, PySide6.",
                    )
                ),
            ),
        )

    # -- session list --------------------------------------------------------------
    def refresh_sessions(self) -> None:
        task = _FetchSessions(self._store)
        _ = task.ready.done.connect(self._on_sessions)  # bound slot: queued to GUI
        self._pool.start(task)

    @Slot(list, str)
    def _on_sessions(self, sessions: list[dict[str, Any]], error: str) -> None:
        if error:
            self.statusBar().showMessage(f"session list failed: {error}", 6000)
            return
        current = self.chat.session_id
        # activity first: V2 order=desc sorts by time.updated on the server,
        # the host re-sorts anyway (cache pages / fake transports stay honest)
        rows = sorted(
            sessions,
            key=lambda info: float((info.get("time") or {}).get("updated") or 0.0),
            reverse=True,
        )
        self.sessions.clear()
        for info in rows:
            sid = str(info.get("id") or "")
            title = str(info.get("title") or sid)
            updated = float((info.get("time") or {}).get("updated") or 0.0)
            ago = _ago_label(updated)
            item = QListWidgetItem(title + (f"  ·  {ago}" if ago else ""), self.sessions)
            item.setData(Qt.ItemDataRole.UserRole, sid)
            item.setData(Qt.ItemDataRole.UserRole + 1, title)
            item.setData(Qt.ItemDataRole.UserRole + 2, updated)
            if updated:
                stamp = QDateTime.fromMSecsSinceEpoch(int(updated)).toString("yyyy-MM-dd HH:mm")
                item.setToolTip(f"активность: {stamp}")
            if sid == current:
                self.sessions.setCurrentItem(item)
                # --session was given before the sidebar loaded: re-decorate
                # the window title now that we know the friendly name
                self.setWindowTitle(f"OpenCode Qt — {title}")
        self._filter_sessions()  # a refresh must keep an active search applied
        if self._auto_open_pending and current is None:
            # B9: prefer the session remembered from the previous run over
            # the mere newest row - the user resumes where they left off
            wanted = str(_settings().value("last_session", "") or "")
            item = self._item_for_sid(wanted) or self._first_visible_item()
            if item is not None:
                sid = item.data(Qt.ItemDataRole.UserRole)
                if isinstance(sid, str):
                    self.chat.set_session(sid)

    def _item_for_sid(self, sid: str) -> QListWidgetItem | None:
        if not sid:
            return None
        for row in range(self.sessions.count()):
            item = self.sessions.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == sid:
                return item
        return None

    def _first_visible_item(self) -> QListWidgetItem | None:
        for row in range(self.sessions.count()):
            item = self.sessions.item(row)
            if not item.isHidden():
                return item
        return None

    def _filter_sessions(self, _needle: str = "") -> None:
        needle = self.session_search.text().strip().casefold()
        for row in range(self.sessions.count()):
            item = self.sessions.item(row)
            title = str(item.data(Qt.ItemDataRole.UserRole + 1) or item.text())
            item.setHidden(bool(needle) and needle not in title.casefold())

    # -- session actions (B9: rename/delete) ----------------------------------------
    def _session_context_menu(self, pos) -> None:
        item = self.sessions.itemAt(pos)
        if item is None:
            return
        self.sessions.setCurrentItem(item)
        menu = QMenu(self)
        menu.addAction("Открыть", lambda: self._on_session_clicked(item))
        menu.addAction("Переименовать…  (F2)", lambda: self._rename_session(item))
        menu.addSeparator()
        drop = menu.addAction("Удалить…  (Del)", lambda: self._delete_session(item))
        _ = drop.setToolTip("удаляет сессию на сервере — без возможности вернуть")
        _ = menu.exec(self.sessions.mapToGlobal(pos))

    def _current_session_item(self) -> QListWidgetItem | None:
        item = self.sessions.currentItem()
        # stubs lie: Qt returns None with no selection (pyright sees str-only)
        if item is None:  # pyright: ignore[reportUnnecessaryComparison]
            return None
        return item

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.sessions
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
        ):
            if event.key() == Qt.Key.Key_F2:
                item = self._current_session_item()
                if item is not None:
                    self._rename_session(item)
                return True
            if event.key() == Qt.Key.Key_Delete:
                item = self._current_session_item()
                if item is not None:
                    self._delete_session(item)
                return True
        return super().eventFilter(watched, event)

    def _rename_session(self, item: QListWidgetItem) -> None:
        sid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        title = str(item.data(Qt.ItemDataRole.UserRole + 1) or item.text())
        new, ok = QInputDialog.getText(
            self,
            "Переименовать сессию",
            "Новое название:",
            text=title,
        )
        new = new.strip()
        if not ok or not new or new == title:
            return
        try:
            self._store.rename_session(sid, new)
        except Exception as exc:  # network/server failure: keep the old label
            self.statusBar().showMessage(f"переименование не удалось: {exc}", 6000)
            return
        # optimistic re-label NOW (the SSE session.renamed + store cache
        # invalidation refresh the list authoritatively moments later)
        item.setData(Qt.ItemDataRole.UserRole + 1, new)
        updated = float(item.data(Qt.ItemDataRole.UserRole + 2) or 0.0)
        ago = _ago_label(updated)
        item.setText(new + (f"  ·  {ago}" if ago else ""))
        if self.chat.session_id == sid:
            self.setWindowTitle(f"OpenCode Qt — {new}")

    def _delete_session(self, item: QListWidgetItem) -> None:
        sid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        title = str(item.data(Qt.ItemDataRole.UserRole + 1) or item.text())
        answer = QMessageBox.question(
            self,
            "Удалить сессию?",
            f"Удалить «{title}» с сервера? История сессии теряется безвозвратно.",  # noqa: RUF001
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,  # irreversible: default on "No"
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._store.delete_session(sid)
        except Exception as exc:
            self.statusBar().showMessage(f"удаление не удалось: {exc}", 6000)
            return
        _ = self.sessions.takeItem(self.sessions.row(item))
        if logger.isEnabledFor(logging.DEBUG):
            # [life-dbg] deletion chain: what the host deleted and where it
            # hops next (None -> detach); pairs with the widget's [life-dbg]
            nxt = self._first_visible_item() if self.chat.session_id == sid else None
            logger.debug(
                "[life-dbg] delete %s (open=%s) hop-> %s",
                sid,
                self.chat.session_id == sid,
                (nxt.data(Qt.ItemDataRole.UserRole) if nxt is not None else None),
            )
        if self.chat.session_id == sid:
            # the chat must not point at a dead session: hop to the next
            # (visible) row, or detach the widget when the list ran out
            nxt = self._first_visible_item()
            if nxt is not None:
                self.chat.set_session(str(nxt.data(Qt.ItemDataRole.UserRole)))
            else:
                self.chat.clear_session()

    # -- persisted UI state (B9) -----------------------------------------------------
    def _restore_ui_state(self) -> None:
        st = _settings()
        geometry = st.value("ui/geometry")
        if geometry is not None:
            _ = self.restoreGeometry(geometry)
        # docks: visibility, sizes, floating state (session dock included)
        window_state = st.value("ui/window_state")
        if window_state is not None:
            _ = self.restoreState(window_state)

    def closeEvent(self, event: QCloseEvent) -> None:
        st = _settings()
        st.setValue("ui/geometry", self.saveGeometry())
        st.setValue("ui/window_state", self.saveState())
        st.setValue("last_session", self.chat.session_id or "")
        super().closeEvent(event)

    def _on_session_clicked(self, item: QListWidgetItem) -> None:
        sid = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(sid, str):
            self.chat.set_session(sid)

    @Slot(str)
    def _on_session_changed(self, session_id: str) -> None:
        self._auto_open_pending = False
        _settings().setValue("last_session", session_id)  # resume where left off
        if not session_id:
            self.setWindowTitle("OpenCode Qt — demo host")
            return
        for row in range(self.sessions.count()):
            item = self.sessions.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == session_id:
                self.sessions.setCurrentItem(item)
                self.setWindowTitle(f"OpenCode Qt — {item.text()}")
                return
        self.setWindowTitle(f"OpenCode Qt — {session_id}")

    # -- file viewer + context provider (Этап 5.5) ------------------------------------
    def open_file(self, path: str, line: int = 0) -> None:
        """Load ``path`` (≤ MAX_VIEWER_BYTES) into the dock and jump to ``line``."""
        try:
            size = os.path.getsize(path)
        except OSError:
            self.statusBar().showMessage(f"нет такого файла: {path}", 5000)
            return
        if not os.path.isfile(path):
            self.statusBar().showMessage(f"не файл: {path}", 5000)
            return
        if size > MAX_VIEWER_BYTES:
            self.statusBar().showMessage(
                f"файл больше {MAX_VIEWER_BYTES // (1024 * 1024)} MiB, не показываю", 5000
            )
            return
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            self.statusBar().showMessage(f"не смог прочитать {path}: {exc}", 5000)
            return
        self._viewer_path = path
        self.viewer.setPlainText(data.decode("utf-8", errors="replace"))
        self._focus_line(line)
        title = f"Файл — {os.path.basename(path)}" + (f" :{line}" if line else "")
        self.file_dock.setWindowTitle(title)
        self.file_dock.setVisible(True)

    def _focus_line(self, line: int) -> None:
        if line < 1:
            return
        block = self.viewer.document().findBlockByNumber(line - 1)
        if not block.isValid():
            return
        cursor = QTextCursor(block)
        cursor.select(QTextCursor.SelectionType.LineUnderCursor)
        sel = QTextEdit.ExtraSelection()
        sel.cursor = cursor
        bg = QColor(self.viewer.palette().highlight().color())
        bg.setAlpha(110)
        sel.background = bg  # pyright: ignore[reportAttributeAccessIssue] - runtime-writable, stubs lie
        self.viewer.setExtraSelections([sel])
        caret = QTextCursor(block)
        self.viewer.setTextCursor(caret)
        self.viewer.centerCursor()

    # ChatContextProvider (structural protocol, see context.py)
    def current_file(self) -> str | None:
        return self._viewer_path

    def _attach_current_file(self) -> None:
        """Deliberate attach of the file open in the dock (menu Файл ->
        Прикрепить, Ctrl+T): link-clicks only open files for reading, so the
        only way an opened file reaches a send is this explicit gesture."""
        path = self._viewer_path
        if path is None:
            self.statusBar().showMessage("в доке «Файл» нет открытого файла", 4000)
            return
        self.chat.attach_files([path])

    def _selection_lines(self) -> int:
        lines = self._cursor_selection()
        return 0 if lines is None else lines[1] - lines[0] + 1

    def _cursor_selection(self) -> tuple[int, int] | None:
        cursor = self.viewer.textCursor()
        if not cursor.hasSelection():
            return None
        doc = self.viewer.document()
        start = doc.findBlock(cursor.selectionStart()).blockNumber() + 1
        end_block = doc.findBlock(cursor.selectionEnd())
        end = end_block.blockNumber() + 1
        if cursor.selectionEnd() == end_block.position() and end > start:
            end -= 1  # selection stopped at col 0: that line is not included
        return start, end

    def selection(self) -> ContextSelection | None:
        if self._viewer_path is None:
            return None
        lines = self._cursor_selection()
        if lines is None:
            return None
        start, end = lines
        cursor = self.viewer.textCursor()
        return ContextSelection(
            path=self._viewer_path,
            start_line=start,
            end_line=end,
            text=cursor.selectedText().replace("\u2029", "\n")[:400],
        )

    def diagnostics(self) -> list[ContextDiagnostic]:
        return []

    # -- status --------------------------------------------------------------------
    @Slot(str)
    def _on_connection(self, state: str) -> None:
        glyph = {"connected": "●", "reconnecting": "◐", "stopped": "○"}.get(state, "?")
        self.conn_label.setText(f"SSE: {glyph} {state}")


# ---------------------------------------------------------------- entry point
def main(argv: list[str] | None = None) -> int:
    from .api import OpenCodeClient
    from .server import ManagedServer, discover_service
    from .sse import SSEWorker

    parser = argparse.ArgumentParser(
        prog="opencode-chat",
        description="Demo host application for the opencode-qt chat widget.",
    )
    parser.add_argument("--session", help="session id to open (default: most recent)")
    parser.add_argument("--managed", action="store_true", help="spawn own `opencode serve`")
    args = parser.parse_args(argv)

    # D24: the OPENCODE_QT_DEBUG knob now configures real logging (stderr,
    # DEBUG with timestamps/threads); embedders are free to configure the
    # "opencode_qt" logger subtree themselves instead
    setup_logging()

    app = QApplication.instance() or QApplication(sys.argv)
    managed: ManagedServer | None = None
    try:
        if args.managed:
            managed = ManagedServer()
            info = managed.start()
        else:
            info = discover_service()
    except Exception as exc:
        print(f"opencode-chat: cannot reach an OpenCode server: {exc}", file=sys.stderr)
        return 2

    client = OpenCodeClient(info)
    store = OpenCodeSessionStore(client)
    worker = SSEWorker(client.stream_client())
    store.attach_worker(worker)
    window = ChatDemoWindow(
        store,
        worker=worker,
        server_label=f"{info.url} (v{info.version})",
    )
    worker.start()
    window.show()
    window.refresh_sessions()
    if args.session:
        window.chat.set_session(args.session)

    exit_code = 0
    try:
        exit_code = app.exec()
    finally:
        worker.stop()
        client.close()
        if managed is not None:
            managed.stop()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
