# pyright: reportCallIssue=false, reportUnusedCallResult=false
"""Scroll probe: click dead zones inside tall cards; measure scroll deltas.

Usage: uv run python tools/scroll_probe.py [HISTORY_JSON] [SESSION_ID]
HISTORY_JSON is a local artifact (dump of GET .../message for a real
session); it is intentionally not committed. Expects an OpenCode
shared-service running (discovery via ~/.local/state/opencode/service.json).
"""

import json
import os
import pathlib
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from PySide6 import QtCore, QtWidgets
from PySide6.QtTest import QTest

from opencode_qt.chat_widget import OpenCodeChatWidget
from opencode_qt.store import OpenCodeSessionStore
from tests.fakes import FakeClient

app = QtWidgets.QApplication([])
HISTORY = sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/real_history.json"
SESSION = sys.argv[2] if len(sys.argv) > 2 else "ses_d84581c42ffex52TBwT5dTLDFD"
BASE_DIR = "/home/kai/kaigit/pqty-opencode"
with open(HISTORY, encoding="utf-8") as _fh:
    hist = json.load(_fh)
client = FakeClient(history=hist)
store = OpenCodeSessionStore(client, directory=BASE_DIR)
w = OpenCodeChatWidget(store)
top = QtWidgets.QWidget()
top.resize(1010, 824)
lay = QtWidgets.QVBoxLayout(top)
lay.setContentsMargins(0, 0, 0, 0)
lay.addWidget(w)
top.setFixedWidth(760)
top.show()
app.processEvents()
w.set_session(SESSION, background=False)
for _ in range(150):
    app.processEvents()
    QTest.qWait(25)
    if w.view.model().rowCount() > 0:
        break
m = w.view.model()
w.view.relayout_now()
app.processEvents()
QTest.qWait(300)
bar = w.view.verticalScrollBar()
d = w.view.delegate


def click(x: int, y: int) -> None:
    QTest.mouseClick(
        w.view.viewport(),
        QtCore.Qt.MouseButton.LeftButton,
        QtCore.Qt.KeyboardModifier.NoModifier,
        QtCore.QPoint(x, y),
    )
    app.processEvents()
    QTest.qWait(50)


def visible_click(row: int, local_x: int, local_y: int) -> tuple[int, str]:
    idx = m.index(row)
    # bring the click point to the viewport's vertical middle (dead-zone clicks
    # usually land in the middle of the visible area, not near its edges)
    tgt = w.view.viewport().height() // 2
    vr = w.view.visualRect(idx)
    bar_old = bar.value()
    bar_new = bar_old + vr.top() + local_y - tgt
    bar.setValue(bar_new)
    app.processEvents()
    QTest.qWait(60)
    vr = w.view.visualRect(idx)
    y = vr.top() + local_y
    if not (0 <= y < w.view.viewport().height()):
        print(
            f"  DBG row={row} bar {bar_old}->{bar.value()} (want {bar_new}) "
            f"vr.top {vr.top()} local_y {local_y} y {y} vp_h {w.view.viewport().height()} "
            f"bar_max {bar.maximum()}"
        )
        return -1, "off-viewport"
    before = bar.value()
    cur_before = w.view.currentIndex().row()
    hit = d.hit_test(idx, w.view.item_option(idx), QtCore.QPoint(local_x, local_y))
    click(local_x + vr.left(), y)
    app.processEvents()
    QTest.qWait(30)
    delta = bar.value() - before
    note = f"hit={hit} cur {cur_before}->{w.view.currentIndex().row()}"
    return delta, note


# find rows of moderate height to click inside (not the 30k monster)
rows_by_h = []
for row in range(m.rowCount()):
    idx = m.index(row)
    vr = w.view.visualRect(idx)
    if 300 < vr.height() < 15000:
        rows_by_h.append((row, vr.height()))
print("candidates:", [(r, h) for r, h in rows_by_h][:12])

for row, h in rows_by_h[:6]:
    # scroll so that the row fills the viewport; click its body middle & near bottom
    idx = m.index(row)
    vr = w.view.visualRect(idx)
    # put row top 40px above viewport top: value is model-coord based
    bar.setValue(bar.value() + vr.top() + 40)
    app.processEvents()
    QTest.qWait(60)
    opt = w.view.item_option(idx)
    lay2 = d.layout_for(idx, opt)
    bodies = [e.body_rect for e in (lay2.entries if lay2 else []) if e.body_rect]
    heads = [(e.header, e.block.clickable) for e in (lay2.entries if lay2 else []) if e.header]
    pts: list[tuple[str, int, int]] = []
    if bodies:
        b = bodies[len(bodies) // 2]
        local_y = max(10, min(h - 30, b.top() + 30))
        pts.append(("body-top", b.left() + 40, local_y))
        pts.append(("body-mid", b.left() + 60, max(10, min(h - 30, (b.top() + b.bottom()) // 2))))
    for hdr, _clickable in heads:
        if hdr.left() > 8:
            pts.append(("gap-before-header", 4, hdr.center().y()))
    for name, lx, ly in pts:
        vr = w.view.visualRect(idx)
        delta, note = visible_click(row, lx + vr.left() * 0, ly)
        # visible_click adds vr.left() itself for x: pass local x, handled inside
        print(f"row={row} h={h} {name}: delta={delta} {note}")
    print("-" * 40)
