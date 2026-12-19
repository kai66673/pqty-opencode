"""Pytest environment for the whole suite: headless Qt + one QApplication."""

import os

import pytest
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    # hard override: the Omarchy desktop exports QT_QPA_PLATFORM=wayland;xcb
    # and popups/top-level geometry are not deterministic there
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication()
    return app
