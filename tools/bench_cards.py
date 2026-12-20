# pyright: reportCallIssue=false, reportUnusedCallResult=false, reportUnknownVariableType=false
# pyright: reportPrivateUsage=false, reportAttributeAccessIssue=false, reportAssignmentType=false
"""C10 bench: layout-cache hit-rate and sizeHint storms on a real session.

Usage: uv run python tools/bench_cards.py [HISTORY_JSON]
HISTORY_JSON is a local artifact (dump of GET .../message for a real
session); intentionally not committed.

Measures, offscreen at a fixed width:
  1. mapper cost (build_cards) + card/block counts, with C20 fold stats;
  2. layout build cost: cold pass over every row, warm pass (pure cache);
  3. scroll sweep (monotonic down, then back up): misses on the return
     sweep are the LRU thrash gauge - layouts that existed moments ago;
  4. relayout_now() storm: how many layouts get rebuilt after one resize.
"""

import json
import os
import pathlib
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from PySide6 import QtWidgets
from PySide6.QtTest import QTest

from opencode_qt import cards as cardsmod
from opencode_qt.chat_delegate import CACHE_LIMIT
from opencode_qt.chat_widget import OpenCodeChatWidget
from opencode_qt.store import OpenCodeSessionStore
from tests.fakes import FakeClient

app = QtWidgets.QApplication([])
HISTORY = sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/real_history.json"
BASE_DIR = str(pathlib.Path(__file__).resolve().parent.parent)
with open(HISTORY, encoding="utf-8") as _fh:
    hist = json.load(_fh)

# ---- 1. mapper cost ---------------------------------------------------------
t0 = time.perf_counter()
cards = cardsmod.build_cards(hist)
build_ms = (time.perf_counter() - t0) * 1000


def walk(nodes):
    for b in nodes:
        yield b
        yield from walk(b.children)


n_blocks = sum(1 for c in cards for _ in walk(c.blocks))
folded = sum(1 for c in cards if c.collapsed)
print(
    f"messages={len(hist)} cards={len(cards)} blocks={n_blocks} "
    f"mapper={build_ms:.0f}ms folded_cards={folded}"
)

# ---- widget setup ------------------------------------------------------------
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
w.set_session("ses_bench", background=False)
for _ in range(200):
    app.processEvents()
    QTest.qWait(20)
    if w.view.model().rowCount() > 0:
        break
m = w.view.model()
n_rows = m.rowCount()
print(f"rows={n_rows} cache_limit={CACHE_LIMIT}")

d = w.view._delegate
option = w.view.item_option(m.index(0))

# instrument layout builds
builds = {"n": 0, "ms": 0.0}
_orig = d._build_layout


def counting_build(card, opt, width):
    t = time.perf_counter()
    out = _orig(card, opt, width)
    builds["n"] += 1
    builds["ms"] += (time.perf_counter() - t) * 1000
    return out


d._build_layout = counting_build  # type: ignore[method-assign]

# ---- 2. cold/warm full pass ---------------------------------------------------
builds["n"] = builds["ms"] = 0
d.clear_cache()
t0 = time.perf_counter()
for r in range(n_rows):
    d.layout_for(m.index(r), option)
cold_s = time.perf_counter() - t0
print(f"cold pass: builds={builds['n']} build_cpu={builds['ms']:.0f}ms wall={cold_s * 1000:.0f}ms")

builds["n"] = builds["ms"] = 0
t0 = time.perf_counter()
for r in range(n_rows):
    d.layout_for(m.index(r), option)
warm_s = time.perf_counter() - t0
print(
    f"warm pass (LRU={CACHE_LIMIT} vs rows={n_rows}): rebuilds={builds['n']} "
    f"wall={warm_s * 1000:.0f}ms cached_now={len(d._cache)}"
)

# ---- 3. scroll sweep down then up ---------------------------------------------
# pre-warm to a steady LRU state, then sweep monotonically
for r in range(n_rows):
    d.layout_for(m.index(r), option)
builds["n"] = builds["ms"] = 0
for r in range(n_rows):
    d.layout_for(m.index(r), option)
down_rebuilds = builds["n"]
builds["n"] = builds["ms"] = 0
for r in range(n_rows - 1, -1, -1):
    d.layout_for(m.index(r), option)
up_rebuilds = builds["n"]
print(
    f"sweep: down_rebuilds={down_rebuilds} up_rebuilds={up_rebuilds} "
    f"({up_rebuilds * 100 // max(1, n_rows)}% of the up-sweep was refetched, not kept)"
)

# ---- 4. real resize storm (C10b) -----------------------------------------------
# shrink the window 760 -> 700 and let the debounced relayout run: QListView
# re-asks sizeHint for ALL rows (its Adjust re-flow), the delegate must answer
# from height memory for the off-screen hundreds and build only the visible.
# (760 -> 2.38 s / 656 rebuilds before C10; the estimator is what changed that.)
builds["n"] = builds["ms"] = 0
t0 = time.perf_counter()
top.setFixedWidth(700)
for _ in range(30):
    app.processEvents()
    QTest.qWait(20)  # covers the 120 ms debounce + re-flows
resize_s = time.perf_counter() - t0
print(
    f"resize 760->700: rebuilds={builds['n']} build_cpu={builds['ms']:.0f}ms "
    f"wall={resize_s * 1000:.0f}ms (wall floors at the 600 ms event pump)"
)
top.setFixedWidth(760)
for _ in range(20):
    app.processEvents()
    QTest.qWait(20)
builds["n"] = builds["ms"] = 0

# ---- 4b. relayout_now steady-state pass ----------------------------------------
for r in range(n_rows):  # back to a full steady cache before the storm
    d.layout_for(m.index(r), option)
builds["n"] = builds["ms"] = 0
t0 = time.perf_counter()
w.view.relayout_now()
for _ in range(30):
    app.processEvents()
    QTest.qWait(20)
storm_s = time.perf_counter() - t0
print(
    f"relayout_now steady cache: rebuilds={builds['n']} build_cpu={builds['ms']:.0f}ms "
    f"wall={storm_s * 1000:.0f}ms"
)

# ---- 5. working set: keys after a fresh monotonic pass -------------------------
d.clear_cache()
for r in range(n_rows):
    d.layout_for(m.index(r), option)
print(
    f"working set after full pass: {len(d._cache)} distinct layouts in cache (limit {CACHE_LIMIT})"
)
