# pyright: reportUnannotatedClassAttribute=false
# pyright: reportUnknownLambdaType=false
# pyright: reportUnusedCallResult=false
"""Этап 4 widget tests (offscreen): session switching, prompt send/abort,
permission bar, sticky scroll, background history loading."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeClient, ev, long_history
from PySide6.QtCore import QEvent, QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent, QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from opencode_qt import (
    ContextAttachment,
    ContextDiagnostic,
    ContextPolicy,
    ContextSelection,
    OpenCodeChatWidget,
    OpenCodeSessionStore,
)


class WRig:
    def __init__(
        self, app: QApplication, n_messages: int = 40, client: FakeClient | None = None
    ) -> None:
        self.app = app
        self.client = client if client is not None else FakeClient(history=long_history(n_messages))
        self.store = OpenCodeSessionStore(self.client, directory="/proj")
        self.widget = OpenCodeChatWidget(self.store)
        # child widget in a fixed container (offscreen re-grows top-levels)
        self.window = QWidget()
        self.window.resize(720, 500)
        lay = QVBoxLayout(self.window)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.widget)
        self.window.show()
        app.processEvents()

    def wait(self, ms: int = 200) -> None:
        QTest.qWait(ms)

    def wait_until(self, predicate, message: str = "", timeout_ms: int = 3000) -> bool:
        _ = message
        """Poll the Qt event loop until predicate() or deadline (anti-flake)."""
        deadline = timeout_ms // 25 + 1
        for _ in range(deadline):
            QTest.qWait(25)
            if predicate():
                return True
        return predicate()

    def open(self, sid: str = "ses_1") -> None:
        self.widget.set_session(sid, background=False)
        self.wait(50)

    @property
    def bar(self):
        return self.widget.view.verticalScrollBar()


@pytest.fixture()
def wrig(qapp: QApplication) -> Iterator[WRig]:
    rig = WRig(qapp)
    yield rig
    rig.window.deleteLater()
    _ = qapp.processEvents()


# ---------------------------------------------------------------- sessions
def test_set_session_sync_loads_rows(wrig: WRig) -> None:
    wrig.open()
    assert wrig.widget.view.model().rowCount() == 40
    assert wrig.widget.session_id == "ses_1"
    assert wrig.widget.combo.currentData() == "ses_1"


def test_set_session_background_fetch(qapp: QApplication) -> None:
    rig = WRig(qapp)
    try:
        rig.widget.set_session("ses_1", background=True)
        for _ in range(20):  # pool worker -> queued signal -> load
            rig.wait(50)
            if rig.widget.view.model().rowCount() == 40:
                break
        assert rig.widget.view.model().rowCount() == 40
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


def test_combo_seeds_itself_at_startup(qapp: QApplication) -> None:
    """Fresh window must populate the combo itself (no sessionListChanged needed)."""
    wrig = WRig(qapp, client=FakeClient())
    try:
        wrig.open()  # auto fallback entry: raw session id
        assert wrig.wait_until(lambda: wrig.widget.combo.count() >= 2)
        texts = [wrig.widget.combo.itemText(i) for i in range(wrig.widget.combo.count())]
        assert "one" in texts and "nine" in texts
        assert wrig.widget.combo.currentText() == "one"  # ses_1 rendered by title
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


def test_combo_switch_and_new_session(wrig: WRig) -> None:
    wrig.widget._populate_combo([{"id": "ses_1", "title": "one"}, {"id": "ses_9", "title": "nine"}])
    assert wrig.widget.combo.count() == 2
    wrig.widget.combo.setCurrentIndex(1)
    wrig.widget._on_combo_pick(1)
    assert wrig.widget.session_id == "ses_9"
    # «+» opens the folder picker menu now; tests drive its actions directly
    # (clicking it runs a modal loop, which offscreen pytest cannot settle)
    acts = wrig.widget._dir_menu().actions()
    assert "/proj" in acts[0].text()  # recent dir or the store default
    acts[0].trigger()
    assert wrig.widget.session_id == "ses_new1"
    assert wrig.client.created  # create_session was called


# ---------------------------------------------------------------- send/abort
def test_send_records_prompt_with_stable_id(wrig: WRig) -> None:
    wrig.open()
    wrig.widget.input.setPlainText("hello agent")
    wrig.widget.send()
    assert wrig.wait_until(lambda: bool(wrig.client.prompts)), "client.prompt not called"
    sid, text, kwargs = wrig.client.prompts[0]
    assert sid == "ses_1" and text == "hello agent"
    assert str(kwargs["message_id"]).startswith("msg_q")
    assert wrig.widget.input.toPlainText() == ""


# ---------------------------------------------------------------- public API (host <-> chat)
def test_send_prompt_programmatic(wrig: WRig) -> None:
    """host -> chat: send_prompt returns the stable id, carries it on the
    wire, leaves the input box alone, and reports the outcome on signal."""
    wrig.open()
    wrig.widget.set_input_text("draft kept intact")
    seen: list[tuple[str, str]] = []
    _ = wrig.widget.promptFinished.connect(lambda mid, err: seen.append((mid, err)))
    mid = wrig.widget.send_prompt("  from the host  ")
    assert mid is not None and str(mid).startswith("msg_q")
    assert wrig.wait_until(lambda: bool(wrig.client.prompts)), "client.prompt not called"
    sid, text, kwargs = wrig.client.prompts[0]
    assert sid == "ses_1" and text == "from the host"
    assert kwargs["message_id"] == mid
    assert wrig.widget.input_text() == "draft kept intact"  # untouched by programmatic send
    assert wrig.wait_until(lambda: bool(seen)), "promptFinished not emitted"
    assert seen[0] == (mid, "")


def test_send_prompt_rejections(wrig: WRig) -> None:
    # blank text is rejected (nothing queued)...
    wrig.open()
    assert wrig.widget.send_prompt("   ") is None
    assert wrig.client.prompts == []
    # ...as is any send without an open session
    fresh = OpenCodeChatWidget(OpenCodeSessionStore(FakeClient(), directory="/proj"))
    assert fresh.send_prompt("hello") is None
    fresh.deleteLater()


def test_send_prompt_with_explicit_attachments(wrig: WRig) -> None:
    """Per-send injection: explicit attachments go on the wire but never
    touch the chip pipeline (pending stays provider-driven)."""
    wrig.open()
    att = ContextAttachment(
        uri="file:///proj/a.py?start=3&end=9",
        name="a.py 3-9",
        kind="selection",
        path="/proj/a.py",
        start_line=3,
        end_line=9,
    )
    mid = wrig.widget.send_prompt("look here", attachments=[att])
    assert mid is not None
    assert wrig.wait_until(lambda: bool(wrig.client.prompts))
    _sid, _text, kwargs = wrig.client.prompts[0]
    assert kwargs["files"] == [{"uri": att.uri, "name": att.name}]
    assert wrig.widget.pending_attachments() == []  # chips untouched


def test_agent_state_signal_forwarded(wrig: WRig) -> None:
    wrig.open()
    states: list[str] = []
    _ = wrig.widget.agentStateChanged.connect(states.append)
    wrig.store.agentStateChanged.emit("ses_other", "running")  # filtered: other session
    wrig.store.agentStateChanged.emit("ses_1", "running")
    wrig.store.agentStateChanged.emit("ses_1", "idle")
    assert states == ["running", "idle"]


def test_prompt_finished_reports_error(wrig: WRig) -> None:
    wrig.client.fail_prompt = True
    wrig.open()
    seen: list[tuple[str, str]] = []
    _ = wrig.widget.promptFinished.connect(lambda mid, err: seen.append((mid, err)))
    mid = wrig.widget.send_prompt("doomed")
    assert mid is not None
    assert wrig.wait_until(lambda: bool(seen)), "promptFinished not emitted"
    assert seen[0][0] == mid and seen[0][1] != ""


def _key(
    widget,
    key: Qt.Key,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> bool:
    """Feed one key event through the widget's keyPressEvent chain."""
    text = "\r" if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) else ""
    event = QKeyEvent(QEvent.Type.KeyPress, key, modifiers, text)
    return widget.event(event)


def test_enter_sends_shift_enter_newline(wrig: WRig) -> None:
    wrig.open()
    wrig.widget.input.setPlainText("first line")
    _key(wrig.widget.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    wrig.wait(150)  # background send would have landed by now
    assert not wrig.client.prompts, "Shift+Enter must not send"
    _key(wrig.widget.input, Qt.Key.Key_Return)
    assert wrig.wait_until(lambda: len(wrig.client.prompts) == 1)


def test_escape_aborts(wrig: WRig) -> None:
    wrig.open()
    _key(wrig.widget.input, Qt.Key.Key_Escape)
    assert wrig.client.interrupts == [("ses_1", False)]


# ------------------------------------------------------ host context attachments
class _CtxProvider:
    """Minimal host: one file open, lines [a, b] selected, no diagnostics."""

    def __init__(self, path: str, a: int, b: int) -> None:
        self._path, self._a, self._b = path, a, b

    def current_file(self) -> str | None:
        return self._path

    def selection(self) -> ContextSelection | None:
        return ContextSelection(self._path, self._a, self._b)

    def diagnostics(self) -> list[ContextDiagnostic]:
        return []


class _NoFileProvider:
    """Host with context enabled but nothing open: no chips would be built."""

    def current_file(self) -> str | None:
        return None

    def selection(self) -> ContextSelection | None:
        return None

    def diagnostics(self) -> list[ContextDiagnostic]:
        return []


def _chips(widget: OpenCodeChatWidget) -> list[QToolButton]:
    """Provider chips only: checkable toggle buttons in the strip (the 📎
    picker, the ✕ on user chips and "очистить" are not checkable)."""
    return [c for c in widget.chips_bar.findChildren(QToolButton) if c.isCheckable()]


def _attach_btn(widget: OpenCodeChatWidget) -> QToolButton:
    btn = widget.chips_bar.findChild(QToolButton, "attach-button")
    assert btn is not None
    return btn


def _close_btns(widget: OpenCodeChatWidget) -> list[QToolButton]:
    return [b for b in widget.chips_bar.findChildren(QToolButton) if b.text() == "✕"]


def _clear_btn(widget: OpenCodeChatWidget) -> QToolButton | None:
    return widget.chips_bar.findChild(QToolButton, "clear-attachments-button")


def _cleanup(wrig: WRig, qapp: QApplication) -> None:
    wrig.window.deleteLater()
    qapp.processEvents()


def test_send_attaches_context_selection(tmp_path: Path, qapp: QApplication) -> None:
    f = tmp_path / "main.py"
    _ = f.write_text("1\n2\n3\n", encoding="utf-8")
    client = FakeClient()
    wrig = WRig(qapp, client=client)
    try:
        wrig.open()
        wrig.widget.set_context_provider(_CtxProvider(str(f), 2, 3))
        assert wrig.wait_until(lambda: wrig.widget.chips_bar.isVisible())
        assert any("main.py:L2-3" in c.text() for c in _chips(wrig.widget))
        wrig.widget.input.setPlainText("explain")
        wrig.widget.send()
        assert wrig.wait_until(lambda: bool(client.prompts)), "prompt not recorded"
        _sid, _text, kwargs = client.prompts[-1]
        files = kwargs["files"]
        assert files is not None
        assert files[0]["uri"] == f"file://{f}?start=2&end=3"
        assert files[0]["name"] == "main.py:L2-3"
    finally:
        _cleanup(wrig, qapp)


def test_chip_toggle_removes_attachment(tmp_path: Path, qapp: QApplication) -> None:
    f = tmp_path / "mod.py"
    _ = f.write_text("x\ny\n", encoding="utf-8")
    client = FakeClient()
    wrig = WRig(qapp, client=client)
    try:
        wrig.open()
        wrig.widget.set_context_provider(_CtxProvider(str(f), 1, 2))
        assert wrig.wait_until(lambda: bool(_chips(wrig.widget)))
        chips = _chips(wrig.widget)
        assert len(chips) == 1
        chips[0].click()  # -> unchecked, attachment off for this send
        assert not wrig.widget.pending_attachments()
        wrig.widget.input.setPlainText("hi")
        wrig.widget.send()
        assert wrig.wait_until(lambda: bool(client.prompts))
        assert "files" not in client.prompts[-1][2]
        # re-toggling brings the attachment back
        _chips(wrig.widget)[0].click()
        assert wrig.widget.pending_attachments()
    finally:
        _cleanup(wrig, qapp)


def test_send_failure_surfaces_without_blocking(tmp_path: Path, qapp: QApplication) -> None:
    client = FakeClient()
    client.fail_prompt = True
    wrig = WRig(qapp, client=client)
    try:
        wrig.open()
        wrig.widget.input.setPlainText("boom")
        wrig.widget.send()
        # the GUI keeps running (we are pumping) and the error shows up
        assert wrig.wait_until(
            lambda: "send failed" in wrig.widget.status_label.text(),
            timeout_ms=2000,
        )
    finally:
        _cleanup(wrig, qapp)


def test_stop_button_reflects_agent_state(wrig: WRig) -> None:
    wrig.open()
    assert not wrig.widget.stop_btn.isEnabled()
    wrig.store._on_raw_event(ev("s1", "session.execution.started", {"sessionID": "ses_1"}))
    wrig.wait(20)
    assert wrig.widget.stop_btn.isEnabled()
    assert "running" in wrig.widget.state_label.toolTip()  # dot: word in tooltip
    wrig.widget.stop_btn.click()
    assert wrig.client.interrupts
    wrig.store._on_raw_event(ev("s2", "session.execution.succeeded", {"sessionID": "ses_1"}))
    wrig.wait(20)
    assert not wrig.widget.stop_btn.isEnabled()


# ---------------------------------------------------------------- permissions
PERM = {
    "id": "per_1",
    "sessionID": "ses_1",
    "action": "bash",
    "resources": ["ls -la"],
    "metadata": {},
    "message": "run ls?",
}


def _ask(wrig: WRig) -> None:
    wrig.store._on_raw_event(ev("p1", "permission.asked", dict(PERM)))
    wrig.wait(50)  # bar rebuild is queued via singleShot(0)


def test_permission_bar_appears_and_replies(wrig: WRig) -> None:
    wrig.open()
    assert not wrig.widget.permissions.isVisible()
    _ask(wrig)
    bar = wrig.widget.permissions
    assert bar.isVisible()
    buttons = bar.findChildren(QPushButton)
    assert [b.property("decision") for b in buttons] == ["once", "always", "reject"]
    label = bar.findChild(QLabel)
    assert label is not None and "bash" in label.text() and "ls -la" in label.text()
    buttons[0].click()
    assert wrig.client.replies == [("ses_1", "per_1", "once")]
    wrig.wait(50)
    assert not bar.isVisible()  # optimistic resolve hides the row


def test_permission_for_other_session_is_ignored(wrig: WRig) -> None:
    wrig.open()
    other = dict(PERM, id="per_x", sessionID="ses_other")
    wrig.store._on_raw_event(ev("p2", "permission.asked", other))
    wrig.wait(50)
    assert not wrig.widget.permissions.isVisible()


# ---------------------------------------------------------------- sticky scroll
def test_sticky_autoscroll_and_badge(wrig: WRig) -> None:
    wrig.open()
    bar = wrig.bar
    assert wrig.wait_until(lambda: bar.maximum() > 0), "history must overflow the viewport"
    bar.setValue(bar.maximum())
    assert wrig.wait_until(lambda: bar.value() >= bar.maximum() - 1)

    def enqueue(nid: str) -> None:
        wrig.store._on_raw_event(
            ev(
                nid,
                "session.inbox.enqueued",
                {
                    "sessionID": "ses_1",
                    "inboxID": f"msg_{nid}",
                    "item": {"type": "user", "payload": {"text": "new"}},
                },
                created=9000,
            )
        )
        wrig.widget._controller.sync_now()

    # pinned: new rows keep the view at the bottom, no badge
    enqueue("e1")
    assert wrig.wait_until(lambda: bar.value() >= bar.maximum() - 1)
    assert not wrig.widget.view._down_btn.isVisible()

    # scrolled up: new rows must NOT yank us down; badge counts them
    bar.setValue(0)
    QTest.qWait(25)
    enqueue("e2")
    enqueue("e3")
    badge = wrig.widget.view._down_btn
    assert wrig.wait_until(
        lambda: badge.isVisible() and "2" in badge.text(),
        "jump-down button must appear above new rows",
    )
    assert bar.value() <= 10, "unpinned view must stay at the top"

    badge.click()
    wrig.wait(50)
    assert bar.value() >= bar.maximum() - 1
    assert not badge.isVisible()


def test_jump_btn_shows_on_quiet_scroll_up(wrig: WRig) -> None:
    """Regression (user report 2026-12-27): the button used to need a new-row
    counter, so scrolling up in a quiet session (or after messages that landed
    while pinned) left it hidden with the way down obviously there."""
    wrig.open()
    wrig.wait(100)
    bar = wrig.bar
    btn = wrig.widget.view._down_btn
    assert not btn.isVisible(), "at the bottom on open: no button"
    bar.setValue(0)
    assert wrig.wait_until(lambda: btn.isVisible()), "quiet scroll-up must show it"
    assert btn.text() == "\u2193"  # no counter: nothing new landed below
    bar.setValue(bar.maximum())
    assert wrig.wait_until(lambda: not btn.isVisible())


def test_pressing_row_unpins(wrig: WRig) -> None:
    wrig.open()
    wrig.wait(100)
    bar = wrig.bar
    bar.setValue(bar.maximum())
    wrig.wait(20)
    wrig.bar.setValue(0)
    wrig.wait(20)
    idx = wrig.widget.view.model().index(0, 0)
    wrig.widget.view.pressed.emit(idx)
    wrig.store._on_raw_event(
        ev(
            "e9",
            "session.inbox.enqueued",
            {
                "sessionID": "ses_1",
                "inboxID": "msg_e9",
                "item": {"type": "user", "payload": {"text": "x"}},
            },
            created=9001,
        )
    )
    wrig.widget._controller.sync_now()
    wrig.wait(50)
    assert bar.value() <= 10, "pin must survive only while at the bottom"


# ---------------------------------------------------- switching regressions
def test_background_switch_never_touches_rest_on_gui_thread(qapp: QApplication) -> None:
    """Regression: controller.set_session used to load synchronously, which
    froze the GUI on big sessions and made the prefetch a second wasted REST."""
    rig = WRig(qapp, n_messages=60)
    try:
        rig.widget.set_session("ses_1")  # background=True by default
        # immediately: no REST happened yet, no rows yet
        assert rig.client.message_calls.get("ses_1") is None
        assert rig.widget.view.model().rowCount() == 0
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 60)
        QTest.qWait(200)  # give any stray duplicate fetch a chance
        assert rig.client.message_calls.get("ses_1") == 1, "exactly one history fetch"
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


def test_switch_streams_and_back(qapp: QApplication) -> None:
    other = {"id": "msg_b1", "type": "user", "text": "B-ONLY-MESSAGE", "time": {"created": 5}}
    client = FakeClient(history=long_history(10), child_histories={"ses_b": [other]})
    rig = WRig(qapp, client=client)
    try:
        rig.widget.set_session("ses_1")
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 10)

        # live-stream into session A
        rig.store._on_raw_event(
            ev(
                "x1",
                "session.step.started",
                {
                    "sessionID": "ses_1",
                    "agent": "build",
                    "assistantMessageID": "msg_live",
                    "model": {},
                },
            )
        )
        rig.store._on_raw_event(
            ev(
                "x2",
                "session.text.delta",
                {
                    "sessionID": "ses_1",
                    "assistantMessageID": "msg_live",
                    "ordinal": 0,
                    "delta": "LIVE-MARK",
                },
            )
        )
        assert rig.wait_until(
            lambda: any(
                "LIVE-MARK" in (c.text or "")
                for card in (rig.widget._controller.model.cards())
                for c in card.blocks
            )
        )

        # switch to B: rows must fully swap, no A residue
        def b_loaded() -> bool:
            model = rig.widget._controller.model
            card = model.card_at(0)
            return (
                model.rowCount() == 1
                and card is not None
                and (card.blocks[0].text or "").count("B-ONLY-MESSAGE") > 0
            )

        rig.widget.set_session("ses_b")
        assert rig.wait_until(b_loaded)
        # the state dot must never carry the previous session's state
        assert rig.widget.state_label.toolTip() == "idle", (
            f"stale state dot: {rig.widget.state_label.toolTip()!r}"
        )

        # and back: A keeps its streamed content (already-loaded path)
        rig.widget.set_session("ses_1")
        assert rig.wait_until(
            lambda: (
                rig.widget.view.model().rowCount() == 11
                and any(
                    "LIVE-MARK" in (c.text or "")
                    for card in rig.widget._controller.model.cards()
                    for c in card.blocks
                )
            )
        )
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


def test_combo_not_rebuilt_while_popup_open(wrig: WRig) -> None:
    wrig.widget._populate_combo([{"id": "ses_1", "title": "one"}])
    before = wrig.widget.combo.count()
    wrig.widget.combo.showPopup()
    QTest.qWait(50)
    assert wrig.widget.combo.view().isVisible(), "popup should be open offscreen"
    # dirty the list (create_session -> sessionListChanged -> debounce 800ms)
    wrig.store.create_session(title="z")
    wrig.wait(400)  # within the debounce+retry window nothing may swap under us
    assert wrig.widget.combo.count() == before
    wrig.widget.combo.hidePopup()
    assert wrig.wait_until(lambda: wrig.widget.combo.findData("ses_new1") >= 0, timeout_ms=3000), (
        "list must refresh once the popup closes"
    )


def test_events_during_async_window_survive_snapshot(qapp: QApplication) -> None:
    """Regression: an SSE event landing between switch-init and the prefetched
    snapshot used to be processed live and then wiped by _apply_history."""
    client = FakeClient(history=[], fetch_delay=0.4)
    rig = WRig(qapp, client=client)
    try:
        rig.widget.set_session("ses_late")  # background; worker now sleeping
        # an event for the session arrives while the fetch is in flight
        rig.store._on_raw_event(
            ev(
                "late1",
                "session.inbox.enqueued",
                {
                    "sessionID": "ses_late",
                    "inboxID": "msg_late",
                    "item": {"type": "user", "payload": {"text": "ARRIVED-IN-WINDOW"}},
                },
                created=777,
            )
        )
        assert rig.wait_until(
            lambda: (
                rig.widget.view.model().rowCount() == 1
                and any(
                    "ARRIVED-IN-WINDOW" in (c.text or "")
                    for card in rig.widget._controller.model.cards()
                    for c in card.blocks
                )
            ),
            timeout_ms=4000,
        ), "event buffered during the load window must be replayed after it"
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------- context meter
def test_context_meter_in_footer(qapp: QApplication) -> None:
    wrig = WRig(qapp, client=FakeClient())  # default HISTORY carries tokens
    try:
        wrig.open()
        assert wrig.widget.ctx_label.text() == "ctx 640/100k 1%"
        assert wrig.widget.ctx_bar.value() == 6  # permille
        assert "prompt input" in wrig.widget.ctx_label.toolTip()
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


def test_footer_at_bottom_and_narrow_mode(qapp: QApplication) -> None:
    """(user request 2026-12-26) the session strip moved from the top to the
    very bottom of the widget (below the input) and must survive a 200 px
    dock: below the narrow threshold the combo steps aside for an icon
    picker and the fixed-width context meter hides."""
    wrig = WRig(qapp)
    try:
        wrig.open()
        w = wrig.widget
        # the footer is the last row: the picker sits below the input
        assert w.combo.y() > w.input.y(), "session strip moved below the input"
        assert w.combo.minimumWidth() < 200, "no wide floor on the picker"
        # glyph buttons are fixed squares (user request 2026-12-27)
        assert w.new_btn.width() == w.new_btn.height() == 28
        assert w.stop_btn.width() == w.stop_btn.height() == 28
        # wide: combo visible, meter visible, icon picker hidden
        assert w.combo.isVisible() and not w.sess_btn.isVisible()
        assert w.ctx_bar.isVisible()
        # narrow: the picker flips to its icon, the meter gives way
        wrig.window.resize(200, 500)
        qapp.processEvents()
        assert not w.combo.isVisible()
        assert w.sess_btn.isVisible()
        assert not w.ctx_bar.isVisible()
        assert w.new_btn.isVisible() and w.stop_btn.isVisible()
        assert w.state_label.isVisible()
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


def test_context_meter_updates_on_step_ended(qapp: QApplication) -> None:
    wrig = WRig(qapp, client=FakeClient())
    try:
        wrig.open()
        assert wrig.widget.ctx_label.text() == "ctx 640/100k 1%"
        wrig.store._on_raw_event(
            ev(
                "s1",
                "session.step.ended",
                {
                    "sessionID": "ses_1",
                    "assistantMessageID": "msg_a1",
                    "finish": "stop",
                    "cost": 1.25,
                    "tokens": {
                        "input": 200000,
                        "output": 4000,
                        "reasoning": 800,
                        "cache": {"read": 45000, "write": 1000},
                    },
                },
            )
        )
        # per-message tokens: 200k + 45k + 1k = 246k vs 100k limit -> overfull,
        # the bar clamps at full but the text tells the real story
        assert wrig.wait_until(
            lambda: wrig.widget.ctx_label.text().startswith("ctx 246k/100k 246%")
        )
        assert wrig.widget.ctx_bar.value() == 1000
        assert wrig.widget.ctx_bar.isVisible()
        assert "#cf4d45" in wrig.widget.ctx_bar.styleSheet()  # hot bucket
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


def test_context_meter_ignores_cumulative_usage(qapp: QApplication) -> None:
    """Regression: session-cumulative usage used to wreck the meter (64M)."""
    wrig = WRig(qapp, client=FakeClient())
    try:
        wrig.open()
        before = wrig.widget.ctx_label.text()
        wrig.store._on_raw_event(
            ev(
                "u2",
                "session.usage.updated",
                {
                    "sessionID": "ses_1",
                    "cost": 1.25,
                    "tokens": {
                        "input": 291643,
                        "output": 484358,
                        "reasoning": 0,
                        "cache": {"read": 63920000, "write": 0},
                    },
                },
            )
        )
        wrig.wait(700)  # past the meter debounce; recomputes must be no-ops
        assert wrig.widget.ctx_label.text() == before
        assert wrig.widget.ctx_bar.value() == 6
        cum = wrig.store.session_usage("ses_1")
        assert cum is not None and cum["tokens"]["cache"]["read"] == 63920000
        # the session totals only surface in the tooltip, never as fill
        assert "итог по сессии" in wrig.widget.ctx_label.toolTip()
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


def test_context_meter_unknown_limit_hides_bar(qapp: QApplication) -> None:
    wrig = WRig(qapp, client=FakeClient())
    try:
        wrig.open()
        rec = wrig.store._record("ses_1", "msg_a1")
        assert rec is not None
        rec.model = {"id": "ghost-model"}  # not in FakeClient.list_models
        wrig.widget._refresh_ctx()
        assert not wrig.widget.ctx_bar.isVisible()
        assert wrig.widget.ctx_label.text() == "ctx 640 / ?"
        assert "неизвестен" in wrig.widget.ctx_label.toolTip()
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


# ------------------------------------------------------------- click-to-open (5.3)
def test_file_requested_is_relayed_to_the_host(qapp: QApplication) -> None:
    wrig = WRig(qapp, client=FakeClient())
    try:
        wrig.open()
        got: list[tuple[str, int]] = []
        wrig.widget.fileRequested.connect(lambda pth, ln: got.append((pth, ln)))
        wrig.widget.view.fileRequested.emit("/home/x/a.py", 5)
        assert got == [("/home/x/a.py", 5)]
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


def test_session_directory_flows_into_the_delegate(qapp: QApplication) -> None:
    client = FakeClient()
    wrig = WRig(qapp, client=client)  # store.directory == "/proj"
    try:
        wrig.open()
        # ses_1 payload has no location -> fall back to the configured directory
        assert wrig.wait_until(lambda: wrig.widget.view.delegate.base_dir == "/proj")
        # once a list with location arrives, it wins
        wrig.store.adopt_session_list(
            [{"id": "ses_1", "title": "one", "location": {"directory": "/work/x"}}]
        )
        wrig.widget._apply_base_dir(wrig.widget.session_id)
        assert wrig.widget.view.delegate.base_dir == "/work/x"
    finally:
        wrig.window.deleteLater()
        qapp.processEvents()


# ------------------------------------------------------- question forms (C21)
QFORM = {
    "id": "frm_q1",
    "sessionID": "ses_1",
    "title": "Questions",
    "metadata": {"kind": "question", "tool": {"messageID": "msg_a1", "id": "call_q"}},
    "fields": [
        {
            "key": "q0",
            "title": "P3",
            "description": "Pick?",
            "type": "string",
            "options": [
                {"value": "Alpha", "label": "Alpha", "description": "first"},
                {"value": "Beta", "label": "Beta"},
            ],
            "custom": True,
        },
        {
            "key": "q1",
            "title": "PM",
            "type": "multiselect",
            "options": [{"value": "X", "label": "X"}, {"value": "Y", "label": "Y"}],
            "minItems": 1,
        },
    ],
}


def _askq(wrig: WRig) -> None:
    wrig.store._on_raw_event(ev("q1", "form.created", {"form": dict(QFORM)}))
    wrig.wait(50)  # bar rebuild is queued via singleShot(0)


def _submit(bar: QWidget) -> QPushButton:
    btns = [b for b in bar.findChildren(QPushButton) if b.property("form_id") == "frm_q1"]
    assert len(btns) == 1
    return btns[0]


def test_form_bar_appears_validates_and_replies(wrig: WRig) -> None:
    wrig.open()
    assert not wrig.widget.forms.isVisible()
    _askq(wrig)
    bar = wrig.widget.forms
    assert bar.isVisible()
    assert "waiting answer" in wrig.widget.state_label.toolTip()
    submit = _submit(bar)
    assert not submit.isEnabled(), "the placeholder combo selection is not an answer"
    combo = bar.findChild(QComboBox)
    assert combo is not None
    combo.setCurrentIndex(combo.findData("Beta"))
    assert not submit.isEnabled(), "multiselect minItems=1 blocks until something is checked"
    boxes = bar.findChildren(QCheckBox)
    assert len(boxes) == 2
    boxes[0].setChecked(True)  # option X
    assert submit.isEnabled()
    submit.click()
    assert wrig.client.form_replies == [("ses_1", "frm_q1", {"q0": "Beta", "q1": ["X"]})]
    wrig.wait(50)
    assert not bar.isVisible()  # optimistic resolve hides the form
    assert "running" not in wrig.widget.state_label.toolTip()


def test_form_bar_custom_option_beats_combo(wrig: WRig) -> None:
    wrig.open()
    _askq(wrig)
    bar = wrig.widget.forms
    combo = bar.findChild(QComboBox)
    assert combo is not None
    combo.setCurrentIndex(combo.count() - 1)  # the "свой вариант…" sentinel item
    edits = [e for e in bar.findChildren(QLineEdit) if e.placeholderText() == "свой вариант"]
    assert edits and edits[0].isVisible(), "choosing the custom item reveals the text line"
    edits[0].setText("Omega")
    for box in bar.findChildren(QCheckBox):
        if box.text().startswith("Y"):
            box.setChecked(True)
    submit = _submit(bar)
    assert submit.isEnabled()
    submit.click()
    assert wrig.client.form_replies == [("ses_1", "frm_q1", {"q0": "Omega", "q1": ["Y"]})]


def test_form_bar_when_conditions_and_field_kinds(wrig: WRig) -> None:
    form = {
        "id": "frm_2",
        "sessionID": "ses_1",
        "title": "Setup",
        "fields": [
            {
                "key": "mode",
                "title": "Mode",
                "type": "string",
                "options": [{"value": "auto"}, {"value": "manual"}],
            },
            {"key": "flag", "title": "Confirm?", "type": "boolean", "default": True},
            {
                "key": "count",
                "title": "Count",
                "type": "integer",
                "minimum": 1,
                "maximum": 5,
                "default": 2,
                "when": [{"key": "mode", "op": "eq", "value": "manual"}],
            },
        ],
    }
    wrig.open()
    wrig.store._on_raw_event(ev("q2", "form.created", {"form": form}))
    wrig.wait(50)
    bar = wrig.widget.forms
    spin = bar.findChild(QSpinBox)
    assert spin is not None
    tabs = bar.findChild(QTabBar)
    assert tabs is not None and tabs.count() == 4, "3 field tabs + answer tab"
    assert not tabs.isTabVisible(2), "when-condition hides the field's tab initially"
    assert spin.value() == 2
    combo = bar.findChild(QComboBox)
    assert combo is not None
    submit = next(b for b in bar.findChildren(QPushButton) if b.property("form_id") == "frm_2")
    assert tabs.tabText(3) == "Ответить (1/2)", "gated field not a question yet"
    assert not submit.isEnabled(), "required choice pending"
    combo.setCurrentIndex(combo.findData("manual"))
    assert tabs.isTabVisible(2), "when-condition re-evaluated on change"
    assert tabs.tabText(3) == "Ответить (3/3)", "gated field counted once active"
    assert submit.isEnabled()  # boolean default + integer default answer themselves
    submit.click()
    assert wrig.client.form_replies == [
        ("ses_1", "frm_2", {"mode": "manual", "flag": True, "count": 2})
    ]


def test_pending_forms_surfaced_on_open(wrig: WRig) -> None:
    """A question asked BEFORE the widget opened must show up: the background
    history fetch also carries the prefetched forms (3-tuple regression)."""
    wrig.client.forms.append(dict(QFORM))
    wrig.open()
    assert wrig.wait_until(lambda: wrig.widget.forms.isVisible())
    assert wrig.client.form_replies == []


def test_form_for_other_session_is_ignored(wrig: WRig) -> None:
    wrig.open()
    other = dict(QFORM, id="frm_x", sessionID="ses_other")
    wrig.store._on_raw_event(ev("q9", "form.created", {"form": other}))
    wrig.wait(50)
    assert not wrig.widget.forms.isVisible()


def test_multi_field_form_gets_tui_tabs(wrig: WRig) -> None:
    """>=2 fields (the multi-question case): TUI form.tsx shape - one tab per
    question + a final answer tab with the live review and Submit."""
    wrig.open()
    _askq(wrig)  # QFORM: string-with-options + multiselect => 2 fields
    bar = wrig.widget.forms
    tabs = bar.findChild(QTabBar)
    assert tabs is not None
    assert tabs.count() == 3, "two question tabs + answer tab"
    assert tabs.tabText(2) == "Ответить (0/2)", "answer tab counts answered/active"
    pages = bar.findChild(QStackedWidget)
    assert pages is not None and pages.currentIndex() == 0
    combo = bar.findChild(QComboBox)
    assert combo is not None and combo.count() >= 3, "placeholder + 2 options + custom"
    tabs.setCurrentIndex(2)
    assert pages.currentIndex() == 2, "answer tab switches the stack"
    review = bar.findChild(QLabel, "form_review")
    assert review is not None and "P3" in review.text()
    tabs.setCurrentIndex(1)
    assert pages.currentIndex() == 1


def test_single_question_form_renders_flat_no_tabs(wrig: WRig) -> None:
    """The ordinary one-question case (single string-with-options field) stays
    tabless - the TUI single() rule."""
    form = {
        "id": "frm_1q",
        "sessionID": "ses_1",
        "title": "Questions",
        "fields": [
            {
                "key": "q0",
                "title": "One?",
                "type": "string",
                "options": [{"value": "A"}, {"value": "B"}],
                "custom": True,
            }
        ],
    }
    wrig.open()
    wrig.store._on_raw_event(ev("s1", "form.created", {"form": form}))
    wrig.wait(50)
    bar = wrig.widget.forms
    assert bar.findChild(QTabBar) is None, "single() form: no tab strip"
    combo = bar.findChild(QComboBox)
    assert combo is not None and combo.isVisible()
    submit = next(b for b in bar.findChildren(QPushButton) if b.property("form_id") == "frm_1q")
    assert not submit.isEnabled()
    combo.setCurrentIndex(combo.findData("A"))
    assert submit.isEnabled()
    submit.click()
    assert wrig.client.form_replies == [("ses_1", "frm_1q", {"q0": "A"})]


def test_tab_hidden_by_when_while_viewed_jumps_to_answer(wrig: WRig) -> None:
    """User sits on a when-gated tab, changes the gating answer elsewhere ->
    the tab disappears and the view moves to the answer tab (no dead page)."""
    form = {
        "id": "frm_w",
        "sessionID": "ses_1",
        "title": "Setup",
        "fields": [
            {
                "key": "mode",
                "title": "Mode",
                "type": "string",
                "options": [{"value": "auto"}, {"value": "manual"}],
            },
            {
                "key": "count",
                "title": "Count",
                "type": "integer",
                "default": 2,
                "when": [{"key": "mode", "op": "eq", "value": "manual"}],
            },
        ],
    }
    wrig.open()
    wrig.store._on_raw_event(ev("w1", "form.created", {"form": form}))
    wrig.wait(50)
    bar = wrig.widget.forms
    tabs = bar.findChild(QTabBar)
    pages = bar.findChild(QStackedWidget)
    assert tabs is not None and pages is not None
    assert not tabs.isTabVisible(1), "count is gated behind mode=manual"
    combo = bar.findChild(QComboBox)
    assert combo is not None
    combo.setCurrentIndex(combo.findData("manual"))
    assert tabs.isTabVisible(1)
    tabs.setCurrentIndex(1)
    assert pages.currentIndex() == 1
    combo.setCurrentIndex(combo.findData("auto"))  # gate closes under the user
    assert not tabs.isTabVisible(1)
    assert pages.currentIndex() == tabs.count() - 1, "moved to the answer tab"
    combo.setCurrentIndex(combo.findData("manual"))  # reopen: user can revisit
    assert tabs.isTabVisible(1)


def test_answer_tab_gated_and_review_shows_choices(wrig: WRig) -> None:
    wrig.open()
    _askq(wrig)
    bar = wrig.widget.forms
    tabs = bar.findChild(QTabBar)
    pages = bar.findChild(QStackedWidget)
    assert tabs is not None and pages is not None
    submit = _submit(bar)
    assert not submit.isEnabled()
    combo = bar.findChild(QComboBox)
    assert combo is not None
    combo.setCurrentIndex(combo.findData("Alpha"))
    boxes = bar.findChildren(QCheckBox)
    boxes[1].setChecked(True)  # option Y
    assert tabs.tabText(2) == "Ответить (2/2)"
    tabs.setCurrentIndex(2)
    review = bar.findChild(QLabel, "form_review")
    assert review is not None
    assert "Alpha" in review.text() and "Y" in review.text()
    assert submit.isEnabled()
    submit.click()
    assert wrig.client.form_replies == [("ses_1", "frm_q1", {"q0": "Alpha", "q1": ["Y"]})]


def test_form_answered_by_other_client_just_vanishes(wrig: WRig) -> None:
    """409 FormAlreadySettledError (another client answered first): no error
    dialog, the bar simply closes and the waiting chip clears."""
    from fakes import FakeFormAPIError

    wrig.open()
    _askq(wrig)
    wrig.client.form_reply_errors = [FakeFormAPIError(409, "FormAlreadySettledError")]
    bar = wrig.widget.forms
    combo = bar.findChild(QComboBox)
    assert combo is not None
    combo.setCurrentIndex(combo.findData("Beta"))
    for box in bar.findChildren(QCheckBox):
        box.setChecked(True)
    submit = _submit(bar)
    assert submit.isEnabled()
    submit.click()
    wrig.wait(50)
    assert not bar.isVisible(), "settled-elsewhere is not a user error"
    assert "waiting answer" not in wrig.widget.state_label.toolTip()


def test_form_reply_transport_error_keeps_bar(wrig: WRig) -> None:
    """A dead transport is NOT a settlement: the form stays pending, the bar
    stays up, and the failure surfaces via storeError for the user to retry."""
    from fakes import FakeFormAPIError

    wrig.open()
    _askq(wrig)
    wrig.client.form_reply_errors = [FakeFormAPIError(400, "InvalidRequestError")]
    errors: list[str] = []
    _ = wrig.store.storeError.connect(errors.append)
    bar = wrig.widget.forms
    combo = bar.findChild(QComboBox)
    assert combo is not None
    combo.setCurrentIndex(combo.findData("Beta"))
    for box in bar.findChildren(QCheckBox):
        box.setChecked(True)
    _submit(bar).click()
    wrig.wait(50)
    assert bar.isVisible()
    assert any("form reply failed" in e for e in errors)


# ------------------------------------------------ user file attachments (C23)
def test_chip_rebuilds_keep_layout_intact(tmp_path: Path, wrig: WRig) -> None:
    """Regression (live Wayland report "the strip has no layout"): takeAt'ing
    the persistent 📎 button without re-inserting it leaves it parented but
    layout-less - Qt parks it at (0,0) and paints it OVER the chips, while
    the empty draft makes the strip look layout-less. Also: a composite chip
    is a plain QWidget and must be shown, or addWidget leaves it invisible."""
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    for f in (a, b):
        _ = f.write_text("x\n", encoding="utf-8")
    wrig.open()
    wrig.widget.attach_files([str(a), str(b)])  # strip visible -> layout active
    wrig.wait(50)
    lay = wrig.widget.chips_bar.layout()
    assert lay is not None
    assert wrig.widget.attach_btn.geometry().x() > 0, "layout must place the picker"
    for _ in range(3):
        wrig.widget._refresh_chips()
    wrig.wait(50)
    assert lay.indexOf(wrig.widget.attach_btn) == 0, "picker stays the first item"
    # nothing may sit at (0,0): a layout-less orphan is parked there and
    # painted over the strip (children *inside* a chip legitimately live at
    # (0,0) of the chip, so only direct strip children are checked)
    for child in wrig.widget.chips_bar.findChildren(
        QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly
    ):
        assert child.geometry().x() > 0, f"(0,0) orphan: {child.objectName()}"
    assert lay.indexOf(wrig.widget._attach_clear_btn) == 3  # after both chips
    for chip in wrig.widget.chips_bar.findChildren(QWidget):
        if chip is not wrig.widget.chips_bar:
            assert chip.isVisible(), f"{chip.objectName()} hidden inside a visible strip"
    wrig.widget.clear_attached_files()
    wrig.widget._refresh_chips()
    assert lay.indexOf(wrig.widget.attach_btn) == 0
    assert lay.indexOf(wrig.widget._attach_clear_btn) == 1


def test_attach_multiple_files_dedups_and_sends(tmp_path: Path, wrig: WRig) -> None:
    a, b = tmp_path / "one.py", tmp_path / "two.py"
    _ = a.write_text("A\n", encoding="utf-8")
    _ = b.write_text("B\n", encoding="utf-8")
    wrig.open()
    wrig.widget.attach_files([str(a), str(b), str(a)])  # dedup on repeats
    assert wrig.widget.attached_files() == [str(a), str(b)]
    wrig.widget._refresh_chips()
    assert wrig.widget.chips_bar.isVisible()
    assert len(_close_btns(wrig.widget)) == 2
    assert wrig.widget.attach_btn.isVisible()
    sig: list[int] = []
    _ = wrig.widget.attachmentsChanged.connect(lambda: sig.append(1))
    wrig.widget.attach_files([str(b)])
    assert sig == [], "a pure duplicate attach is a no-op, not a change"
    wrig.widget.input.setPlainText("use them")
    wrig.widget.send()
    assert wrig.wait_until(lambda: bool(wrig.client.prompts))
    files = wrig.client.prompts[-1][2]["files"]
    assert [f["uri"] for f in files] == [f"file://{a}", f"file://{b}"]
    assert [f["name"] for f in files] == ["one.py", "two.py"]


def test_attachment_auto_clears_after_send(tmp_path: Path, wrig: WRig) -> None:
    a = tmp_path / "f.py"
    _ = a.write_text("x\n", encoding="utf-8")
    wrig.open()
    wrig.widget.attach_files([str(a)])
    wrig.widget.input.setPlainText("hi")
    wrig.widget.send()
    assert wrig.wait_until(lambda: wrig.widget.attached_files() == [])
    wrig.widget._refresh_chips()
    assert not wrig.widget.chips_bar.isVisible()
    # and the NEXT send carries no files at all
    wrig.widget.input.setPlainText("again")
    wrig.widget.send()
    assert wrig.wait_until(lambda: len(wrig.client.prompts) == 2)
    assert "files" not in wrig.client.prompts[-1][2]


def test_failed_send_keeps_the_attachment_draft(tmp_path: Path, wrig: WRig) -> None:
    a = tmp_path / "f.py"
    _ = a.write_text("x\n", encoding="utf-8")
    wrig.open()
    wrig.widget.attach_files([str(a)])
    wrig.client.fail_prompt = True
    finished: list[tuple[str, str]] = []
    _ = wrig.widget.promptFinished.connect(lambda mid, err: finished.append((mid, err)))
    wrig.widget.input.setPlainText("boom")
    wrig.widget.send()
    assert wrig.wait_until(lambda: bool(finished) and finished[0][1]), "error outcome must arrive"
    assert "send failed" in wrig.widget.status_label.text()
    assert wrig.widget.attached_files() == [str(a)], "retry must keep the draft"


def test_remove_chip_closes_draft_when_last(tmp_path: Path, wrig: WRig) -> None:
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    for f in (a, b):
        _ = f.write_text("x\n", encoding="utf-8")
    wrig.open()
    wrig.widget.attach_files([str(a), str(b)])
    wrig.widget._refresh_chips()
    closes = _close_btns(wrig.widget)
    assert len(closes) == 2
    closes[0].click()  # removes the first path
    assert wrig.widget.attached_files() == [str(b)]
    wrig.widget._refresh_chips()
    assert len(_close_btns(wrig.widget)) == 1
    _close_btns(wrig.widget)[0].click()
    assert wrig.widget.attached_files() == []
    wrig.widget._refresh_chips()
    assert not wrig.widget.chips_bar.isVisible()


def test_attach_picker_button_is_exposed(tmp_path: Path, wrig: WRig) -> None:
    """The 📎 button lives in the strip with an accessible name and a tooltip
    (the drag path itself is covered by test_drop_files_on_input_attaches)."""
    wrig.open()
    a = tmp_path / "keep.py"
    _ = a.write_text("x\n", encoding="utf-8")
    wrig.widget.attach_files([str(a)])
    btn = _attach_btn(wrig.widget)
    assert btn.accessibleName() == "attach-files"
    assert btn.toolTip(), "the picker needs a tooltip"


def test_strip_opens_for_picker_with_a_provider(tmp_path: Path, wrig: WRig) -> None:
    """A host that feeds real context chips keeps the strip open, so the 📎
    picker is reachable by click; a provider that yields nothing under the
    policy (or none at all) does not hold an empty strip open - attach then
    goes through drag&drop."""
    f = tmp_path / "later.py"
    _ = f.write_text("line1\nline2\n", encoding="utf-8")
    wrig.open()
    wrig.widget.set_context_provider(_CtxProvider(str(f), 1, 2))  # a live selection chip
    assert wrig.wait_until(lambda: wrig.widget.chips_bar.isVisible()), (
        "strip must open alongside its chips"
    )
    assert _attach_btn(wrig.widget).isVisible()
    assert _chips(wrig.widget) != [] and _close_btns(wrig.widget) == []
    wrig.widget.attach_files([str(f)])
    assert len(_close_btns(wrig.widget)) == 1
    wrig.widget.set_context_provider(_NoFileProvider())  # provider yields nothing
    wrig.widget.clear_attached_files()
    wrig.widget._refresh_chips()
    assert not wrig.widget.chips_bar.isVisible()


def test_clear_button_drops_the_whole_draft(tmp_path: Path, wrig: WRig) -> None:
    a = tmp_path / "a.py"
    _ = a.write_text("x\n", encoding="utf-8")
    wrig.open()
    wrig.widget.attach_files([str(a)])
    wrig.widget._refresh_chips()
    clear = _clear_btn(wrig.widget)
    assert clear is not None and clear.isVisible()
    clear.click()
    assert wrig.widget.attached_files() == []
    wrig.widget._refresh_chips()
    assert not wrig.widget.chips_bar.isVisible()


def test_user_attachment_supersedes_provider_chip(tmp_path: Path, wrig: WRig) -> None:
    f = tmp_path / "both.py"
    _ = f.write_text("line1\nline2\n", encoding="utf-8")
    wrig.open()
    # ambient whole-file context is opt-in on the policy (default is off)
    _ = wrig.widget.set_context_provider(
        _CtxProvider(str(f), 0, 0), policy=ContextPolicy(attach_current_file=True)
    )
    assert wrig.wait_until(lambda: wrig.widget.chips_bar.isVisible())
    assert len(_chips(wrig.widget)) == 1  # provider's file chip
    wrig.widget.attach_files([str(f)])
    wrig.widget._refresh_chips()
    assert len(_close_btns(wrig.widget)) == 1, "one chip, removable"
    assert len(_chips(wrig.widget)) == 0, "provider chip for the same path is gone"
    pending = wrig.widget.pending_attachments()
    assert len(pending) == 1 and pending[0].path == str(f)


def test_current_file_not_attached_by_default(tmp_path: Path, wrig: WRig) -> None:
    """A host that merely has a file OPEN (link-click -> viewer dock) must not
    put it into the strip or the send: opening to read is not attaching. The
    same provider attached explicitly by the user still goes through."""
    f = tmp_path / "opened.py"
    _ = f.write_text("line1\nline2\n", encoding="utf-8")
    wrig.open()
    wrig.widget.set_context_provider(_CtxProvider(str(f), 0, 0))  # default policy
    wrig.widget._refresh_chips()
    assert not wrig.widget.chips_bar.isVisible()  # nothing to show
    assert wrig.widget.pending_attachments() == []
    wrig.widget.input.setPlainText("look")
    wrig.widget.send()
    assert wrig.wait_until(lambda: bool(wrig.client.prompts))
    assert "files" not in wrig.client.prompts[-1][2], "no ambient file attachment"


def test_attach_directory_and_missing_paths_ignored(tmp_path: Path, wrig: WRig) -> None:
    d = tmp_path / "adir"
    _ = d.mkdir()
    wrig.open()
    wrig.widget.attach_files([str(d), str(tmp_path / "nope.py")])
    assert wrig.widget.attached_files() == []
    assert not wrig.widget.chips_bar.isVisible()


def test_drop_files_on_input_attaches(tmp_path: Path, wrig: WRig) -> None:
    a = tmp_path / "drop.py"
    _ = a.write_text("x\n", encoding="utf-8")
    wrig.open()
    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(str(a))])
    ev_ = QDropEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    wrig.widget.input.dropEvent(ev_)
    assert ev_.isAccepted()
    assert wrig.widget.attached_files() == [str(a)]


def test_real_drag_enter_on_input_is_accepted(tmp_path: Path, wrig: WRig) -> None:
    """The drop pipeline must survive Qt's real event routing (a directly
    constructed dropEvent bypasses the dragEnter gating that gates the
    cursor feedback)."""
    from PySide6.QtGui import QDragEnterEvent

    wrig.open()
    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(str(tmp_path))])
    ev_ = QDragEnterEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    # Qt delivers drags to the scroll area's viewport (the outer widget alone
    # never sees them - this is what a real X11 drag does too)
    QApplication.sendEvent(wrig.widget.input.viewport(), ev_)
    assert ev_.isAccepted(), "acceptDrops + hasUrls: the input must accept file drags"


# ------------------------------------------------- lazy history (ROADMAP item 10)
def test_background_open_loads_window_with_older_pending(qapp: QApplication) -> None:
    rig = WRig(qapp, n_messages=250)
    try:
        rig.widget.set_session("ses_1", background=True)
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 200), (
            "a 250-message session opens with the 200-message tail window"
        )
        assert rig.widget.can_load_older() is True
        assert rig.client.message_calls["ses_1"] == 1, "one tail fetch, no full walk"
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


def test_scroll_up_triggers_pool_fetch_and_prepends(qapp: QApplication) -> None:
    rig = WRig(qapp, n_messages=250)
    try:
        rig.widget.set_session("ses_1", background=True)
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 200)
        # offscreen cold load can leave the view without a laid-out scroll
        # range: valueChanged would not fire at all and the prefetch never
        # arms - force the layout and wait for the range (as Rig's settle does)
        rig.widget.view.relayout_now()
        assert rig.wait_until(lambda: rig.bar.maximum() > 0), "scroll geometry settled"
        rig.bar.setValue(0)  # the user is at the top of the window
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 250, timeout_ms=4000), (
            "the older page arrives via the pool path"
        )
        assert rig.client.message_calls["ses_1"] == 2, "tail + exactly one older page"
        cards = rig.widget._controller.model.cards()
        assert cards[0].id == "msg_h0" and cards[-1].id == "msg_h249"
        assert rig.widget.can_load_older() is False
        rig.wait(150)
        assert len(rig.widget._controller.model.cards()) == 250, "no runaway refetching"
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


def test_public_load_older_messages(wrig: WRig) -> None:
    """The embedder-facing nudge works on the default 40-message fake:
    the window already reached the session start, so nothing is pending."""
    wrig.open()
    assert wrig.widget.can_load_older() is False
    wrig.widget.load_older_messages()
    wrig.wait(100)
    assert wrig.widget.view.model().rowCount() == 40


def test_older_page_for_switched_away_session_still_lands(qapp: QApplication) -> None:
    """The in-flight page belongs to its session, not to whatever is open:
    the store merges it there; the open view stays untouched."""
    rig = WRig(qapp, n_messages=250)
    try:
        rig.widget.set_session("ses_1", background=True)
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 200)
        reserved = rig.store.begin_older_fetch("ses_1")
        assert reserved is not None
        cursor, limit = reserved
        page, nxt = rig.client.list_messages_page("ses_1", limit=limit, cursor=cursor)
        rig.widget.new_session()  # switch away mid-fetch
        assert rig.wait_until(lambda: rig.widget.session_id not in (None, "ses_1"))
        rig.store.apply_older_page("ses_1", cursor, page, nxt)
        assert rig.store.is_loaded("ses_1")
        assert len(rig.store.plain_messages("ses_1")) == 250
        assert rig.widget.view.model().rowCount() != 250, (
            "the switched-away session's page must not leak into the open view"
        )
    finally:
        rig.window.deleteLater()
        qapp.processEvents()


# ------------------------------------------------------------ slash commands
def test_slash_rename_renames_session(wrig: WRig) -> None:
    """(user request 2026-12-27) "/rename <title>" renames via the store and
    mirrors the new title in the combo; the text never becomes a prompt."""
    wrig.open()
    wrig.widget.input.setPlainText("/rename новое имя")
    wrig.widget.send()
    assert wrig.client.renames == [("ses_1", "новое имя")]
    assert wrig.client.prompts == []
    assert wrig.widget.input.toPlainText() == ""
    texts = [wrig.widget.combo.itemText(i) for i in range(wrig.widget.combo.count())]
    assert "новое имя" in texts


def test_slash_unknown_command_never_reaches_server(wrig: WRig) -> None:
    wrig.open()
    wrig.widget.input.setPlainText("/nope")
    wrig.widget.send()
    assert "неизвестная команда" in wrig.widget.status_label.text()
    assert wrig.client.prompts == []


def test_slash_popup_opens_completes_and_closes(wrig: WRig) -> None:
    """The leading "/" pops the command list; Enter/Tab completes, Esc
    closes, and a space kills the popup (the rest is an argument)."""
    wrig.open()
    inp = wrig.widget.input
    inp.setFocus()
    inp.setPlainText("/r")
    qapp = wrig.app
    qapp.processEvents()
    assert inp._cmd_popup.isVisible()
    items = [inp._cmd_popup.item(i).text() for i in range(inp._cmd_popup.count())]
    assert items == ["/rename"]
    QTest.keyClick(inp, Qt.Key.Key_Return)
    qapp.processEvents()
    assert inp.toPlainText() == "/rename "
    # cursor lands at the end, not at 0 (live report 2026-12-27)
    assert inp.textCursor().position() == len("/rename ")
    assert not inp._cmd_popup.isVisible()
    inp.setPlainText("/no")
    qapp.processEvents()
    assert not inp._cmd_popup.isVisible()  # no match: no popup
    inp.setPlainText("/")
    qapp.processEvents()
    assert inp._cmd_popup.isVisible()  # bare slash: the whole list
    QTest.keyClick(inp, Qt.Key.Key_Escape)
    qapp.processEvents()
    assert not inp._cmd_popup.isVisible()


def test_slash_help_and_models_menus(wrig: WRig) -> None:
    wrig.open()
    w = wrig.widget
    texts = [a.text() for a in w._help_menu().actions()]
    assert any(t.startswith("/rename") for t in texts)
    assert any(t.startswith("/models") for t in texts)
    menu = w._models_menu()
    acts = [a for a in menu.actions() if a.isEnabled()]
    assert acts, "FakeClient carries one model"
    acts[0].trigger()  # pick switches the session model right away
    # FakeClient's model carries no providerID -> ("", "fake-model")
    assert wrig.client.model_sets == [("ses_1", "", "fake-model")]
    assert "fake-model" in w.status_label.text()


def test_models_pick_never_rides_the_prompt(wrig: WRig) -> None:
    """Regression for the live report: the server prompt endpoint carries no
    model field (OpenAPI 2.6.7) - a pick must switch the session model via
    the dedicated endpoint, not arm the next prompt."""
    wrig.open()
    w = wrig.widget
    captured: list[Any] = []
    w._spawn = lambda task, handler: captured.append(task)  # type: ignore[method-assign]
    acts = [a for a in w._models_menu().actions() if a.isEnabled()]
    acts[0].trigger()
    w.send_prompt("hi")
    assert wrig.client.model_sets  # the switch fired at pick time
    task = captured[0]
    assert not hasattr(task, "_model"), "no per-prompt model plumbing left"


# --------------------------------------------- optional working-folder attribute
def test_new_command_with_path_creates_in_dir(wrig: WRig) -> None:
    """`/new <path>` carries the folder into POST /api/session (location)."""
    import os

    wrig.open()
    cwd = os.getcwd()
    wrig.widget.input.setPlainText(f"/new {cwd}")
    wrig.widget.send()
    assert any(kw.get("directory") == cwd for kw in wrig.client.created)
    assert cwd in wrig.widget.status_label.text()


def test_new_command_bad_dir_errors_without_creating(wrig: WRig) -> None:
    before = len(wrig.client.created)
    wrig.open()
    wrig.widget.input.setPlainText("/new /definitely-not-here")
    wrig.widget.send()
    assert "нет такой папки" in wrig.widget.status_label.text()
    assert len(wrig.client.created) == before


def test_dir_menu_lists_recent_known_and_default(wrig: WRig) -> None:
    wrig.open()
    w = wrig.widget
    w._last_dir = "/somewhere"
    texts = [a.text() for a in w._dir_menu().actions()]
    assert texts[0] == "/somewhere"  # last pick first
    assert "по умолчанию: /proj" in texts  # store directory
    assert texts[-1] == "выбрать другую папку…"


def test_combo_tooltip_shows_session_folder(wrig: WRig) -> None:
    wrig.open()
    # the host loads the session list on init; the rig drives it by hand
    wrig.widget._refresh_sessions(background=False)
    assert "/proj" in wrig.widget.combo.toolTip()


def test_delete_open_session_hops_to_first_with_history(qapp: QApplication) -> None:
    """User report 2026-12-27: host-style delete of the OPEN session must hop
    to the first remaining one and actually load its history (background
    fetch + a concurrent list refresh, like the 800ms debounce does)."""
    rig = WRig(qapp)
    try:
        rig.open()  # ses_1, sync path
        rig.client.delete_session("ses_1")  # server-side gone first...
        rig.widget._store.delete_session("ses_1")  # ...then the host store call
        rig.widget.set_session("ses_9")  # host hop: background by default
        rig.widget._refresh_sessions(background=True)  # debounce fires mid-flight
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 40)
        assert rig.widget.session_id == "ses_9"
        assert rig.widget.combo.currentData() == "ses_9"
    finally:
        rig.window.deleteLater()
        _ = qapp.processEvents()


def test_delete_open_session_hop_to_loaded_keeps_history(qapp: QApplication) -> None:
    """Same report, subtler variant: the hop target was ALREADY loaded earlier
    (store cache hit -> load_session returns silently; the widget must nudge
    the controller so the reset model gets refilled, not left empty)."""
    rig = WRig(qapp)
    try:
        rig.open()  # ses_1
        rig.widget.set_session("ses_9", background=False)  # visit -> cached
        rig.wait(50)
        rig.widget.set_session("ses_1", background=False)
        rig.wait(50)
        rig.client.delete_session("ses_1")
        rig.widget._store.delete_session("ses_1")
        rig.widget.set_session("ses_9")  # hop onto a _loaded session
        assert rig.wait_until(lambda: rig.widget.view.model().rowCount() == 40)
        assert rig.widget.session_id == "ses_9"
        assert rig.widget.combo.currentData() == "ses_9"
    finally:
        rig.window.deleteLater()
        _ = qapp.processEvents()


def test_dead_current_session_detaches_on_refresh(wrig: WRig) -> None:
    """User report 2026-12-27: a session deleted elsewhere (SSE/host) used to
    leave the combo parked on a fallback item with no cards loaded - the
    refresh now detaches fully (currentIndex -1, state cleared)."""
    wrig.open()
    rig = wrig
    rig.client.delete_session("ses_1")  # server-side gone, widget not told yet
    wrig.widget._refresh_sessions(background=False)
    assert wrig.widget.session_id is None
    assert wrig.widget.combo.currentIndex() == -1
