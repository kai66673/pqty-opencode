"""Tests for the demo host application (ChatDemoWindow shell, no worker).

Everything runs offscreen; the fake client answers REST on a pool thread,
so assertions wait via the event loop rather than fixed sleeps.
"""

from __future__ import annotations

from typing import Any

from fakes import FakeClient, long_history
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from opencode_qt.chat_app import ChatDemoWindow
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
    assert win.sessions.item(0).text() == "one"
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
