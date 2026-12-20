"""Pytest environment for the whole suite: headless Qt + one QApplication."""

import os
from collections.abc import Iterator

import pytest
from PySide6.QtCore import QSettings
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


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The demo host persists window/dock state + last session via QSettings
    (B9): point IniFormat at a throwaway dir and wipe the cached instance, so
    tests never touch the user's real config and never see each other's state
    (QSettings caches instances per org/app for the whole process)."""
    root = tmp_path_factory.mktemp("qsettings")
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    _ = QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(root))
    _ = QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.SystemScope, str(root))
    from opencode_qt.chat_app import SETTINGS_APP, SETTINGS_ORG

    QSettings(SETTINGS_ORG, SETTINGS_APP).clear()
    yield
