# pyright: reportPrivateUsage=false
# pyright: reportUnusedCallResult=false
"""D24: diagnostics (press-dbg / rect-dbg) run through logging, not print.

The package itself must only EMIT records (library rule: handlers are the
host's job); `setup_logging` is the host-side turnkey, with OPENCODE_QT_DEBUG
as its default switch. The audit timer keys off the effective log level, so
any proper logging setup - not just our helper - enables the diagnostics.
"""

import logging
from collections.abc import Iterator

import pytest
from fakes import FakeClient
from PySide6.QtWidgets import QApplication
from test_chat import KB_HISTORY, Rig

from opencode_qt import ChatController, OpenCodeSessionStore, setup_logging
from opencode_qt.chat_view import ChatListView

PKG = "opencode_qt"


@pytest.fixture()
def pkg_logger() -> Iterator[logging.Logger]:
    """Isolate the package logger: tests must not leak handlers/levels into
    each other (pytest-randomly shuffles order)."""
    lg = logging.getLogger(PKG)
    saved_handlers, saved_level = list(lg.handlers), lg.level
    lg.handlers.clear()
    lg.setLevel(logging.NOTSET)
    yield lg
    for h in list(lg.handlers):
        if h not in saved_handlers:
            h.close()
    lg.handlers[:] = saved_handlers
    lg.setLevel(saved_level)


def test_env_knob_turns_debug_on(
    pkg_logger: logging.Logger, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OPENCODE_QT_DEBUG", "1")
    lg = setup_logging()
    assert lg.level == logging.DEBUG
    caplog.set_level(logging.DEBUG)
    lg.debug("marker-dbg")
    assert any("marker-dbg" in r.getMessage() for r in caplog.records)
    # the debug format carries milliseconds (thread names are set up in the
    # formatter; SSE vs GUI tellability) - prove the formatter is installed
    fmt = lg.handlers[0].formatter
    assert fmt is not None
    assert isinstance(fmt._fmt, str) and "%(msecs)03d" in fmt._fmt


def test_default_is_warnings_only(
    pkg_logger: logging.Logger, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("OPENCODE_QT_DEBUG", raising=False)
    lg = setup_logging()
    assert lg.level == logging.WARNING
    caplog.set_level(logging.DEBUG)
    lg.debug("[press-dbg] noise")
    lg.warning("[store] real problem")
    messages = [r.getMessage() for r in caplog.records]
    assert not any("press-dbg" in m for m in messages)
    assert any("real problem" in m for m in messages)


def test_setup_is_idempotent(pkg_logger: logging.Logger) -> None:
    setup_logging(debug=True)
    setup_logging(debug=True)
    assert len(pkg_logger.handlers) == 1


def test_library_adds_no_handlers_on_import() -> None:
    """The library never configures itself on import (embedding hosts stay
    in charge of handlers/levels)."""
    assert logging.getLogger(PKG).handlers == []


def test_audit_timer_follows_log_level(qapp: QApplication, pkg_logger: logging.Logger) -> None:
    """The geometry audit (the old env-gated print loop) exists exactly when
    DEBUG is enabled on the package logger - by ANY proper setup."""
    controller = ChatController(OpenCodeSessionStore(FakeClient()))
    pkg_logger.setLevel(logging.DEBUG)  # not via setup_logging: pure level
    view_on = ChatListView(controller)
    assert hasattr(view_on, "_dbg_timer")
    pkg_logger.setLevel(logging.WARNING)
    view_off = ChatListView(controller)
    assert not hasattr(view_off, "_dbg_timer")


def test_rect_dbg_streams_through_logging(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    """A stale geometry mismatch (narrowed view, no relayout yet) surfaces as
    a DEBUG RECORD, not as a stderr print."""
    rig = Rig(qapp, history=KB_HISTORY)
    pkg = logging.getLogger(PKG)
    pkg.setLevel(logging.DEBUG)
    try:
        caplog.set_level(logging.DEBUG)
        rig.view.resize(300, 500)  # long wrapped text: new width costs real height
        # NO event pump: the debounced relayout must not have settled yet, and
        # the audit sees exactly the transient the self-heal later fixes
        rig.view._audit_rects()
        assert any("[rect-dbg]" in r.getMessage() for r in caplog.records)
    finally:
        pkg.setLevel(logging.NOTSET)


def test_press_dbg_streams_through_logging(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(qapp)
    pkg = logging.getLogger(PKG)
    pkg.setLevel(logging.DEBUG)
    try:
        caplog.set_level(logging.DEBUG)
        assert rig.click("msg_a1#2", "copy")
        assert any("[press-dbg]" in r.getMessage() for r in caplog.records)
    finally:
        pkg.setLevel(logging.NOTSET)
