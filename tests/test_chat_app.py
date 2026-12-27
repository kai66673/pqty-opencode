"""Tests for the demo host application (ChatDemoWindow shell, no worker).

Everything runs offscreen; the fake client answers REST on a pool thread,
so assertions wait via the event loop rather than fixed sleeps.
"""

# pyright: reportPrivateUsage=false
# pyright: reportUnusedCallResult=false
from __future__ import annotations

import time
from typing import Any

from fakes import FakeClient, long_history
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QInputDialog,
    QListWidgetItem,
    QMessageBox,
)

from opencode_qt.chat_app import (
    SETTINGS_APP,
    SETTINGS_ORG,
    ChatDemoWindow,
    _ago_label,
)
from opencode_qt.store import OpenCodeSessionStore


def _wait_until(app: QApplication, predicate: Any, timeout_ms: int = 3000) -> bool:
    for _ in range(timeout_ms // 25 + 1):
        app.processEvents()
        QTest.qWait(25)
        if predicate():
            return True
    return predicate()


def test_sidebar_lists_sessions_and_auto_opens_first(qapp: QApplication) -> None:
    client = FakeClient(history=long_history(6))
    store = OpenCodeSessionStore(client, directory="/proj")
    win = ChatDemoWindow(store, server_label="http://test (v2)")
    win.resize(900, 600)
    win.show()
    qapp.processEvents()

    win.refresh_sessions()
    assert _wait_until(qapp, lambda: win.sessions.count() == 2), "sidebar not filled"
    assert win.sessions.item(0).text().startswith("one"), "activity stamp after the title"
    assert _wait_until(qapp, lambda: win.chat.session_id == "ses_1"), "auto-open failed"
    assert "one" in win.windowTitle()


def test_clicking_sidebar_switches_session(qapp: QApplication) -> None:
    client = FakeClient(history=long_history(6))
    store = OpenCodeSessionStore(client, directory="/proj")
    win = ChatDemoWindow(store)
    win.show()
    qapp.processEvents()

    win.refresh_sessions()
    assert _wait_until(qapp, lambda: win.sessions.count() == 2)

    item = win.sessions.item(1)
    win.sessions.itemClicked.emit(item)  # exercise the wired handler
    assert _wait_until(qapp, lambda: win.chat.session_id == "ses_9")
    assert "nine" in win.windowTitle()
    assert win.sessions.currentItem() is item


def test_status_bar_tracks_connection_state(qapp: QApplication) -> None:
    client = FakeClient(history=long_history(4))
    store = OpenCodeSessionStore(client, directory="/proj")
    win = ChatDemoWindow(store)
    win.show()
    qapp.processEvents()

    store.connectionChanged.emit("connected")
    qapp.processEvents()
    assert "connected" in win.conn_label.text()
    store.connectionChanged.emit("reconnecting")
    qapp.processEvents()
    assert "reconnecting" in win.conn_label.text()


# ------------------------------------------------- file viewer + provider (5.5)
def _viewer_window(qapp: QApplication, tmp_path: Any) -> ChatDemoWindow:
    client = FakeClient(history=long_history(6))
    store = OpenCodeSessionStore(client, directory=str(tmp_path))
    win = ChatDemoWindow(store)
    win.resize(900, 600)
    win.show()
    qapp.processEvents()
    return win


def test_file_requested_opens_viewer_and_focuses_line(qapp: QApplication, tmp_path: Any) -> None:
    f = tmp_path / "hello.py"
    _ = f.write_text("l1\nl2\nl3\n")
    win = _viewer_window(qapp, tmp_path)
    try:
        assert win.file_dock.isHidden()  # hidden until the first open
        win.chat.fileRequested.emit(str(f), 2)
        qapp.processEvents()
        assert win.viewer.toPlainText() == "l1\nl2\nl3\n"
        assert not win.file_dock.isHidden()
        assert ":2" in win.file_dock.windowTitle()
        assert "hello.py" in win.file_dock.windowTitle()
        assert len(win.viewer.extraSelections()) == 1  # target line highlighted
        assert win.current_file() == str(f)
    finally:
        win.deleteLater()
        qapp.processEvents()


def test_missing_and_oversized_files_are_refused(
    qapp: QApplication, tmp_path: Any, monkeypatch: Any
) -> None:
    from opencode_qt import chat_app as host

    win = _viewer_window(qapp, tmp_path)
    try:
        win.chat.fileRequested.emit(str(tmp_path / "nope.py"), 3)
        qapp.processEvents()
        assert win.current_file() is None and win.file_dock.isHidden()

        big = tmp_path / "big.txt"
        _ = big.write_bytes(b"x" * 120)
        monkeypatch.setattr(host, "MAX_VIEWER_BYTES", 100)
        win.chat.fileRequested.emit(str(big), 0)
        qapp.processEvents()
        assert win.current_file() is None and win.viewer.toPlainText() == ""
    finally:
        win.deleteLater()
        qapp.processEvents()


def test_provider_reports_viewer_state(qapp: QApplication, tmp_path: Any) -> None:
    f = tmp_path / "mod.py"
    _ = f.write_text("l1\nl2\nl3\nl4\nl5\n")
    win = _viewer_window(qapp, tmp_path)
    try:
        assert win.selection() is None and win.current_file() is None
        assert win.diagnostics() == []

        win.open_file(str(f), 0)
        assert win.selection() is None  # caret only, no selection

        cursor = win.viewer.textCursor()
        _ = cursor.movePosition(cursor.MoveOperation.Start)
        _ = cursor.movePosition(cursor.MoveOperation.Down, cursor.MoveMode.KeepAnchor, 2)
        _ = cursor.movePosition(cursor.MoveOperation.Right, cursor.MoveMode.KeepAnchor)
        win.viewer.setTextCursor(cursor)
        sel = win.selection()
        assert sel is not None
        assert sel.path == str(f)
        assert (sel.start_line, sel.end_line) == (1, 3)  # col-0 end line not included
    finally:
        win.deleteLater()
        qapp.processEvents()


def test_send_carries_host_selection_attachment(qapp: QApplication, tmp_path: Any) -> None:
    from urllib.parse import quote

    f = tmp_path / "sel.py"
    _ = f.write_text("aaa\nbbb\nccc\nddd\n")
    client = FakeClient(history=long_history(6))
    store = OpenCodeSessionStore(client, directory=str(tmp_path))
    win = ChatDemoWindow(store)
    win.resize(900, 600)
    win.show()
    qapp.processEvents()
    try:
        win.refresh_sessions()
        assert _wait_until(qapp, lambda: win.chat.session_id == "ses_1")
        win.open_file(str(f), 0)
        cursor = win.viewer.textCursor()
        _ = cursor.movePosition(cursor.MoveOperation.Start)
        _ = cursor.movePosition(cursor.MoveOperation.Down, cursor.MoveMode.KeepAnchor, 2)
        win.viewer.setTextCursor(cursor)

        win.chat.input.setPlainText("check these lines")
        win.chat.send()
        assert _wait_until(qapp, lambda: bool(client.prompts)), "prompt not sent"
        _sid, text, kwargs = client.prompts[0]
        assert text == "check these lines"
        files = kwargs.get("files")
        assert files, "host selection must ride along as a file attachment"
        uri = files[0]["uri"]
        assert uri == f"file://{quote(str(f))}?start=1&end=2"
    finally:
        win.deleteLater()
        qapp.processEvents()


# ------------------------------------------------------- B9: session list UX
def _visible_rows(win: ChatDemoWindow) -> list[QListWidgetItem]:
    return [
        win.sessions.item(r)
        for r in range(win.sessions.count())
        if not win.sessions.item(r).isHidden()
    ]


def _sidebar_window(
    qapp: QApplication, sessions: list[dict[str, Any]] | None = None
) -> tuple[ChatDemoWindow, FakeClient]:
    client = FakeClient(history=long_history(6), sessions=sessions)
    store = OpenCodeSessionStore(client, directory="/proj")
    win = ChatDemoWindow(store)
    win.resize(900, 600)
    win.show()
    qapp.processEvents()
    win.refresh_sessions()
    assert _wait_until(qapp, lambda: win.sessions.count() > 0), "sidebar not filled"
    return win, client


def test_search_filters_rows_by_title(qapp: QApplication) -> None:
    win, _ = _sidebar_window(qapp)
    win.session_search.setText("NINE")  # case-insensitive substring
    assert [i.data(Qt.ItemDataRole.UserRole) for i in _visible_rows(win)] == ["ses_9"]
    win.session_search.setText("")
    assert len(_visible_rows(win)) == 2, "clear button empties the needle"


def test_rows_sort_by_activity_and_stamp_the_time(qapp: QApplication) -> None:
    now = int(time.time() * 1000)
    win, _ = _sidebar_window(
        qapp,
        sessions=[
            {"id": "ses_a", "title": "old", "time": {"updated": now - 30 * 86_400_000}},
            {"id": "ses_b", "title": "fresh", "time": {"updated": now - 600_000}},
            {"id": "ses_c", "title": "mid", "time": {"updated": now - 3 * 3_600_000}},
        ],
    )
    texts = [win.sessions.item(r).text() for r in range(win.sessions.count())]
    assert [t.split("  ·  ")[0] for t in texts] == ["fresh", "mid", "old"]
    assert texts[0].endswith("10 мин"), "fresh = 10 minutes ago"
    assert "ч" in texts[1] and "д" in texts[2]
    assert "активность:" in (win.sessions.item(0).toolTip() or "")


def test_rename_reaches_the_server_and_relables_the_row(qapp: QApplication, monkeypatch) -> None:
    win, client = _sidebar_window(qapp)
    monkeypatch.setattr(
        QInputDialog,
        "getText",
        staticmethod(lambda *a, **k: ("новое имя", True)),
    )
    item = win._item_for_sid("ses_9")
    assert item is not None
    win._rename_session(item)
    assert client.renames == [("ses_9", "новое имя")]
    assert item.text().startswith("новое имя")  # optimistic re-label, stamp kept
    assert item.data(Qt.ItemDataRole.UserRole + 1) == "новое имя"


def test_rename_cancelled_is_a_noop(qapp: QApplication, monkeypatch) -> None:
    win, client = _sidebar_window(qapp)
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("x", False)))
    item = win._item_for_sid("ses_9")
    assert item is not None
    win._rename_session(item)
    assert client.renames == [] and item.text().startswith("nine")


def test_delete_current_detaches_combo_no_auto_hop(qapp: QApplication, monkeypatch) -> None:
    """User requirement 2026-12-27: deleting the OPEN session must leave the
    chat combo unselected (currentIndex -1) - no auto-hop to another row, and
    the debounced list refresh must not re-select anything either."""
    win, client = _sidebar_window(qapp)
    assert _wait_until(qapp, lambda: win.chat.session_id == "ses_1"), "auto-open failed"
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )
    item = win._item_for_sid("ses_1")
    assert item is not None
    win._delete_session(item)
    assert client.deletions == ["ses_1"]
    assert win.sessions.count() == 1
    assert win.chat.session_id is None, "chat must detach from a deleted session"
    assert win.chat.combo.currentIndex() == -1, "combo must stay unselected"
    # the 800ms debounce refills the combo without ses_1 (count 2 -> 1); the
    # selection must stay empty then too (current=None -> no sync, and the
    # QComboBox first-item promotion is suppressed in _populate_combo)
    assert _wait_until(qapp, lambda: win.chat.combo.count() == 1), "combo never refilled"
    assert win.chat.combo.currentIndex() == -1
    assert win.chat.combo.currentData() is None
    assert win.windowTitle() == "OpenCode Qt — demo host"


def test_delete_declined_changes_nothing(qapp: QApplication, monkeypatch) -> None:
    win, client = _sidebar_window(qapp)
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
    )
    item = win._item_for_sid("ses_1")
    assert item is not None
    win._delete_session(item)
    assert client.deletions == []
    assert win.sessions.count() == 2
    assert win.chat.session_id == "ses_1"


def test_deleting_the_last_session_detaches_the_chat(qapp: QApplication, monkeypatch) -> None:
    win, client = _sidebar_window(qapp)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )
    for sid in ("ses_1", "ses_9"):
        item = win._item_for_sid(sid)
        assert item is not None
        win._delete_session(item)
    assert win.sessions.count() == 0 and client.deletions == ["ses_1", "ses_9"]
    assert win.chat.session_id is None, "widget must detach from a deleted session"
    assert win.windowTitle() == "OpenCode Qt — demo host"


def test_remembered_session_beats_the_newest_on_next_run(qapp: QApplication) -> None:
    win, _ = _sidebar_window(qapp)
    assert _wait_until(qapp, lambda: win.chat.session_id == "ses_1")
    win.chat.set_session("ses_9")  # the user picks the older row...
    assert _wait_until(qapp, lambda: win.chat.session_id == "ses_9")
    win.close()  # closeEvent persists last_session + layout

    st = QSettings(SETTINGS_ORG, SETTINGS_APP)
    assert st.value("last_session") == "ses_9"

    # next app run: auto-open must resume the remembered session even though
    # the FIRST row (activity sort) is ses_1
    win2, _ = _sidebar_window(qapp)
    assert _wait_until(qapp, lambda: win2.chat.session_id == "ses_9"), "resume failed"
    assert win2.sessions.item(0).data(Qt.ItemDataRole.UserRole) == "ses_1"


def test_ago_label_units() -> None:
    now = 1_797_000_000_000.0
    assert _ago_label(None, now) == ""
    assert _ago_label(now - 10_000, now) == "только что"
    assert _ago_label(now - 5 * 60_000, now) == "5 мин"
    assert _ago_label(now - 120 * 60_000, now) == "2 ч"
    assert _ago_label(now - 3 * 86_400_000, now) == "3 д"
