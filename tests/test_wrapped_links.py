"""Regression tests: file-path links that the layout wraps across visual lines.

User report: "clicks on files do not always map correctly". A long path token
that QTextDocument wrapped onto 2+ lines used to get ONE anchor rect covering
only its first line - clicks on the wrapped tail hit nothing (or, worse, a
single fat rect could cover unrelated text). Every visual line the token
spans must carry its own clickable rect.
"""

from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from test_chat import Rig

_PATH = "docs/super-long-directory/" + "nested_" * 14 + "final_folder/module_file.py"

WRAP_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 20, "completed": 30},
        "content": [{"type": "text", "text": f"See {_PATH}:42 for the context."}],
    },
]


@pytest.fixture()
def wrap_rig(qapp: QApplication) -> Rig:
    rig = Rig(qapp, history=WRAP_HISTORY)
    rig.view.set_base_dir("/proj")  # session dir: relative paths get linkified
    rig.view.resize(300, 500)  # narrow: the long path wraps across lines
    rig.view.relayout_now()
    qapp.processEvents()
    return rig


def _anchors(rig: Rig) -> list[tuple[Any, str]]:
    idx = rig.model.index(rig.model.row_of("msg_a1"))
    lay = rig.view.delegate.layout_for(idx, rig.view.item_option(idx))
    assert lay is not None
    return [(r, h) for e in lay.entries for (r, h) in e.anchors]


def test_wrapped_path_has_one_anchor_rect_per_visual_line(wrap_rig: Rig) -> None:
    anchors = _anchors(wrap_rig)
    assert anchors, "path token must be linkified"
    ys = {int(r.top()) for r, _h in anchors}
    assert len(ys) >= 2, f"wrapped token needs a rect per visual line, got {anchors}"
    hrefs = {h for _r, h in anchors}
    assert len(hrefs) == 1 and _PATH in next(iter(hrefs))
    # the fragments must tile the token - no fat rect spanning whole lines between
    for r, _h in anchors:
        assert r.width() < 300  # each fragment is bounded, not the full line
        # a fragment thinner than a couple of glyphs means the x-mapping broke
        # (cursorToX scale / wrong find-start) even though per-line rects exist:
        # clicking such a rect "passes" a center-based test while the real
        # painted text is NOT clickable. Guard against degenerate rects.
        assert r.width() >= 8.0, f"anchor fragment is degenerate (x-mapping bug): {r}"


def test_clicking_every_wrapped_fragment_opens_the_file(wrap_rig: Rig) -> None:
    rig = wrap_rig
    opened: list[tuple[str, int]] = []

    def _cap(path: str, line: int) -> None:
        opened.append((path, line))

    _conn = rig.view.delegate.fileRequested.connect(_cap)
    try:
        idx = rig.model.index(rig.model.row_of("msg_a1"))
        vr = rig.view.visualRect(idx)
        for i, (rect, _href) in enumerate(_anchors(rig)):
            opened.clear()
            pt = vr.topLeft() + QPoint(int(rect.center().x()), int(rect.center().y()))
            QTest.mouseClick(
                rig.view.viewport(),
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
                pt,
            )
            rig.app.processEvents()
            assert opened, f"click on fragment {i} ({rect.toRect()}) must open the file"
            assert opened[0][0].endswith("final_folder/module_file.py")
            assert opened[0][1] == 42
    finally:
        _ = rig.view.delegate.fileRequested.disconnect(_conn)
