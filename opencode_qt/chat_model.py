# pyright: reportCallInDefaultInitializer=false
# (Qt idiom: QModelIndex() defaults on model overrides)

"""Qt list model over ``MessageCard`` rows (Этап 3).

Each row is one card of the current session. The model itself is a dumb
container: the ChatController diffs rebuilt cards into the smallest set of
model signals (append / insert-head / remove-tail / dataChanged), and this
class only provides the begin/end mutators plus the custom roles the
delegate reads:

* ``CardRole``     - the ``MessageCard`` object for the row
* ``RevisionRole`` - the controller-computed revision int (changes whenever
  the card's rendered content or collapse state changes)

``iter_blocks`` is shared by the controller (collapse overrides) and the
delegate (click hit-testing), so block ids always line up.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from PySide6.QtCore import QAbstractListModel, QModelIndex, QPersistentModelIndex, Qt

from .cards import BlockNode, MessageCard

CardRole: int = Qt.ItemDataRole.UserRole + 1
RevisionRole: int = Qt.ItemDataRole.UserRole + 2

#: roles emitted by touch_rows()/touch_all()
#:
#: QListView quirk (qtbase qlistview.cpp, QListView::dataChanged): the view
#: re-detects row sizes (DetectSizes -> re-query delegate sizeHint) ONLY when
#: the emitted role list omits the "content" roles - DisplayRole, SizeHintRole,
#: FontRole, BackgroundRole etc. merely schedule a repaint. Emitting
#: SizeHintRole itself therefore never updates a row's cached height, and a
#: card growing inside one row (streaming) desynchronizes from its slot:
#: painted content spills below the (stale) frame/selection. RevisionRole is a
#: custom role, falls into the DetectSizes branch, and the row region is
#: repainted by QListView either way.
_SIZE_HINT_ROLES: tuple[int, ...] = (RevisionRole,)


def iter_blocks(
    card: MessageCard,
) -> Iterator[tuple[str, BlockNode, tuple[int, ...]]]:
    """Yield ``(block_id, block, path)`` for the whole card, pre-order.

    ``block_id`` is path-based (``<card_id>#0/2/1``). It is stable while the
    card only grows or re-renders (the common streaming case); a mid-list
    block *removal* would shift ids - accepted trade-off, collapse defaults
    then still come from the mapper.
    """

    def walk(
        blocks: list[BlockNode], path: tuple[int, ...]
    ) -> Iterator[tuple[str, BlockNode, tuple[int, ...]]]:
        for i, block in enumerate(blocks):
            child_path = (*path, i)
            yield card.id + "#" + "/".join(str(x) for x in child_path), block, child_path
            yield from walk(block.children, child_path)

    yield from walk(card.blocks, ())


class CardListModel(QAbstractListModel):
    """Rows = display-order ``MessageCard`` list for a single session."""

    def __init__(self, parent: Any | None = None) -> None:
        super().__init__(parent)
        self._rows: list[MessageCard] = []
        self._revisions: dict[str, int] = {}

    # -- Qt overrides --------------------------------------------------------
    def rowCount(
        self,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),  # noqa: B008
    ) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        card = self._rows[index.row()]
        if role == CardRole:
            return card
        if role == RevisionRole:
            return self._revisions.get(card.id, 0)
        return None

    # -- read accessors (delegate / tests) ------------------------------------
    def cards(self) -> list[MessageCard]:
        return list(self._rows)

    def card_at(self, row: int) -> MessageCard | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def row_of(self, card_id: str) -> int:
        for i, card in enumerate(self._rows):
            if card.id == card_id:
                return i
        return -1

    def revision_of(self, card_id: str) -> int:
        return self._revisions.get(card_id, 0)

    # -- mutators (called only from ChatController's diff) --------------------
    def set_rows(self, cards: list[MessageCard], revisions: dict[str, int]) -> None:
        _ = self.beginResetModel()
        self._rows = list(cards)
        self._revisions = dict(revisions)
        _ = self.endResetModel()

    def append_rows(self, cards: Iterable[MessageCard], revisions: dict[str, int]) -> None:
        self.insert_rows(len(self._rows), cards, revisions)

    def insert_rows(
        self, pos: int, cards: Iterable[MessageCard], revisions: dict[str, int]
    ) -> None:
        """Insert rows before ``pos`` (prepend for lazy history pages, item 10)."""
        cards = list(cards)
        if not cards:
            return
        first = max(0, min(pos, len(self._rows)))
        _ = self.beginInsertRows(QModelIndex(), first, first + len(cards) - 1)
        self._rows[first:first] = cards
        self._revisions.update({c.id: revisions.get(c.id, 0) for c in cards})
        _ = self.endInsertRows()

    def prepend_rows(self, cards: Iterable[MessageCard], revisions: dict[str, int]) -> None:
        self.insert_rows(0, cards, revisions)

    def remove_rows(self, start: int, count: int) -> None:
        if count <= 0:
            return
        _ = self.beginRemoveRows(QModelIndex(), start, start + count - 1)
        for card in self._rows[start : start + count]:
            _ = self._revisions.pop(card.id, None)
        del self._rows[start : start + count]
        _ = self.endRemoveRows()

    def replace_row(self, row: int, card: MessageCard, revision: int) -> None:
        if 0 <= row < len(self._rows):
            old = self._rows[row]
            if old.id != card.id:  # defensive: replacements keep ids aligned
                return
            self._rows[row] = card
            self._revisions[card.id] = revision

    def touch_rows(self, rows: Iterable[int]) -> None:
        for r in rows:
            if 0 <= r < len(self._rows):
                self.dataChanged.emit(self.index(r), self.index(r), _SIZE_HINT_ROLES)

    def touch_all(self) -> None:
        if self._rows:
            self.dataChanged.emit(self.index(0), self.index(len(self._rows) - 1), _SIZE_HINT_ROLES)
