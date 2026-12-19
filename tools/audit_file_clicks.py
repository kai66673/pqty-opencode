# pyright: reportCallIssue=false, reportUnusedCallResult=false, reportUnknownLambdaType=false
"""Click audit: every file-link anchor center; report misses/wrong targets.

Usage: uv run python tools/audit_file_clicks.py [HISTORY_JSON] [SESSION_ID]
HISTORY_JSON is a local artifact (dump of GET .../message for a real
session); it is intentionally not committed. Expects an OpenCode
shared-service running (discovery via ~/.local/state/opencode/service.json).
"""

import json
import os
import pathlib
import sys
from urllib.parse import parse_qs, unquote

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from PySide6 import QtCore, QtWidgets
from PySide6.QtTest import QTest

from opencode_qt.chat_widget import OpenCodeChatWidget
from opencode_qt.store import OpenCodeSessionStore
from tests.fakes import FakeClient

app = QtWidgets.QApplication(sys.argv)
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
top.setFixedWidth(760)  # chat width ~734 like the live window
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
d = w.view.delegate
print("rows:", m.rowCount(), "vp:", w.view.viewport().width())

opened: list[tuple[str, int]] = []
_ = d.fileRequested.connect(lambda p, ln: opened.append((p, ln)))


def click(x: int, y: int) -> None:
    QTest.mouseClick(
        w.view.viewport(),
        QtCore.Qt.MouseButton.LeftButton,
        QtCore.Qt.KeyboardModifier.NoModifier,
        QtCore.QPoint(x, y),
    )
    app.processEvents()
    QTest.qWait(50)


def want_of(href: str) -> tuple[str, int]:
    # href: file:///abs?start=N&end=N  (quote()'d)
    rest = href[len("file://") :]
    path, _, q = rest.partition("?")
    line = 0
    if q:
        params = parse_qs(q)
        if params.get("start"):
            line = int(params["start"][0])
    return unquote(path), line


ok, miss, wrong = 0, 0, []
for row in range(m.rowCount()):
    idx = m.index(row)
    opt = w.view.item_option(idx)
    lay = d.layout_for(idx, opt)
    if lay is None:
        continue
    for e in lay.entries:
        for ai, (rect, href) in enumerate(e.anchors):
            # bring the anchor fully into view
            y = -1
            for _ in range(3):
                vr = w.view.visualRect(idx)
                y = vr.top() + int(rect.center().y())
                if 0 <= y < w.view.viewport().height():
                    break
                sb = w.view.verticalScrollBar()
                sb.setValue(max(0, vr.top() + int(rect.top()) - 8))
                app.processEvents()
                QTest.qWait(30)
            if not (0 <= y < w.view.viewport().height()):
                continue
            x = int(rect.center().x())
            opened.clear()
            click(x, y)
            wp, wl = want_of(href)
            if not opened:
                miss += 1
                wrong.append(("MISS", row, e.block_id, ai, rect.toRect(), href[:70]))
            else:
                gp, gl = opened[0]
                if gp != wp or gl != wl:
                    wrong.append(
                        (
                            "WRONG",
                            row,
                            e.block_id,
                            ai,
                            rect.toRect(),
                            f"want {wp}:{wl} got {gp}:{gl}",
                        )
                    )
                else:
                    ok += 1
print(f"anchor clicks: ok={ok} miss={miss} wrong={len([x for x in wrong if x[0] == 'WRONG'])}")
for x in wrong[:25]:
    print("  ", x)
