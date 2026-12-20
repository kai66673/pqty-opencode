"""ChatController - sole owner of GUI-side card state (Этап 3).

Bridges ``OpenCodeSessionStore`` -> ``CardListModel``:

* rebuilds cards via the store's mapper and applies *collapse overrides*
  here (the mapper only supplies defaults), so streaming rebuilds never
  lose the user's expand/collapse state - overrides are keyed by the stable
  ``iter_blocks`` block id; pristine mapper defaults are recorded on first
  sight because cached/rebuilt card objects are mutable;
* computes a cheap per-card *revision* (kind/title/status/text length/collapse
  bits); a revision change is what triggers ``dataChanged`` + layout rebuild;
* diffs the rebuilt list into minimal model signals - append tail / insert
  head (lazy-history pages, ROADMAP item 10) / remove tail / in-place row
  replacements; only session switches (or mid-list divergence) do a full
  reset, so scroll position survives streaming and older pages;
* debounces store notifications (~70 ms) so SSE delta storms cause one
  rebuild, not hundreds;
* card-level fold (C20): the mapper's default for giant finished turns plus
  user toggles keyed by the STABLE card id - a separate override dict that
  cannot drift the way block path-ids do.

The delegate talks back through :meth:`toggle_collapse` (single header click)
and the view drives the context-menu batch operations (:meth:`set_collapsed_subtree`,
:meth:`set_collapsed_card`, :meth:`set_collapsed_all`, :meth:`foldable_flags`).
"""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import QObject, QTimer

from .cards import BlockKind, BlockNode, MessageCard
from .chat_model import CardListModel, iter_blocks
from .store import OpenCodeSessionStore

#: module diagnostics logger (see opencode_qt.setup_logging)
logger = logging.getLogger(__name__)

REFRESH_DEBOUNCE_MS = 70


def card_revision(card: MessageCard) -> int:
    """Fingerprint deciding whether a card needs repaint/relayout.

    Deliberately cheap: hashes block identity + lengths + statuses + collapse
    bits, not full text (trade-off agreed in PLAN.md - equal-length in-place
    text edits resurface at the next mapper change).
    """
    acc: list[Any] = [card.id, card.role, len(card.message_ids), card.collapsed]
    for _bid, block, _path in iter_blocks(card):
        acc.append(
            (
                block.kind.value,
                block.title,
                block.status or "",
                len(block.text),
                bool(block.collapsed),
                len(block.children),
            )
        )
    meta = card.meta
    acc.append(bool(meta.get("streaming")))
    acc.append(bool(meta.get("error")))
    acc.append(len(meta.get("files") or []))
    return hash(tuple(acc))


class ChatController(QObject):
    model: CardListModel

    def __init__(self, store: OpenCodeSessionStore, *, parent: Any | None = None) -> None:
        super().__init__(parent)
        self._store: OpenCodeSessionStore = store
        self.model = CardListModel(self)

        self._session_id: str | None = None
        #: block id -> user override (absence = mapper default)
        self._overrides: dict[str, bool] = {}
        #: block id -> the mapper's own collapse preference that the CURRENT
        #: collapse was derived from. When the mapper changes its mind (text
        #: finishes streaming and crosses the fold threshold) the default
        #: re-asserts itself; explicit user toggles in _overrides always win.
        #: (Shared, mutable child-card objects from the store cache are reset
        #: from the pristine mapper block, so defaults must stay recoverable.)
        self._block_defaults: dict[str, bool] = {}
        #: whole-card fold (C20): STABLE card id -> user toggle; the mapper
        #: only supplies the default for giant finished turns. Card ids never
        #: shift mid-stream (C16 turn cards), so unlike block path-ids these
        #: overrides cannot drift when the card grows.
        self._card_overrides: dict[str, bool] = {}
        self._card_defaults: dict[str, bool] = {}
        #: child sessions feeding SUBAGENT blocks (their events also refresh)
        self._child_sids: set[str] = set()
        self._dirty: bool = False

        self._timer: QTimer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(REFRESH_DEBOUNCE_MS)
        _ = self._timer.timeout.connect(self._flush)

        _ = store.messageChanged.connect(self._on_message)
        _ = store.historyLoaded.connect(self._on_history)
        _ = store.historyPrepended.connect(self._on_history_prepended)
        _ = store.permissionAsked.connect(self._on_permission_asked)
        _ = store.permissionResolved.connect(self._on_permission_resolved)
        # agent-state transitions move the mapper's turn_live exemption: the
        # final card fold of a giant turn lands exactly when the execution
        # goes idle (and unfolds again if the session catches a new run)
        _ = store.agentStateChanged.connect(self._on_agent_state)

    # -- session management ---------------------------------------------------
    @property
    def session_id(self) -> str | None:
        return self._session_id

    def set_session(self, session_id: str | None, *, load: bool = True) -> None:
        """Switch the displayed session (resets the model).

        ``load=False`` skips the synchronous history fetch: the embedder
        promises to call ``store.load_session`` itself (background prefetched
        path in OpenCodeChatWidget) - until then the view stays empty.
        """
        if session_id == self._session_id:
            return
        self._session_id = session_id
        self._dirty = False
        self._timer.stop()
        self.model.set_rows([], {})
        if session_id and load:
            self._store.load_session(session_id)  # historyLoaded -> sync

    # -- lazy history (ROADMAP item 10) ---------------------------------------------
    def has_older(self) -> bool:
        """True while older pages of the current session are reachable."""
        return bool(self._session_id) and self._store.has_older(self._session_id or "")

    def load_older(self) -> int:
        """Synchronously fetch+prepend one older page (embedders without a
        background pool; :class:`OpenCodeChatWidget` prefetches on a pool
        thread and applies through the store, arriving here via signal)."""
        if not self._session_id:
            return 0
        return self._store.load_older(self._session_id)

    # -- refresh scheduling ----------------------------------------------------
    def schedule(self, *, immediate: bool = False) -> None:
        if not self._session_id:
            return
        self._dirty = True
        if immediate:
            self._timer.stop()
            self._flush()
        else:
            self._timer.start()

    def sync_now(self) -> None:
        """Force a debounced-pending rebuild (also used by tests)."""
        if self._dirty and self._session_id:
            self._timer.stop()
            self._flush()

    def _on_message(self, sid: str, _mid: str) -> None:
        if sid == self._session_id or sid in self._child_sids:
            self.schedule()

    def _on_history(self, sid: str) -> None:
        if sid == self._session_id:
            self.schedule(immediate=True)

    def _on_history_prepended(self, sid: str, _count: int) -> None:
        if sid == self._session_id:
            self.schedule(immediate=True)

    def _on_permission_asked(self, _payload: dict[str, Any]) -> None:
        self.schedule()

    def _on_permission_resolved(self, _sid: str, _rid: str) -> None:
        self.schedule()

    def _on_agent_state(self, sid: str, _state: str) -> None:
        if sid == self._session_id or sid in self._child_sids:
            self.schedule()

    # -- rebuild + diff ---------------------------------------------------------
    def _rebuild(self) -> list[MessageCard]:
        assert self._session_id is not None
        cards = self._store.build_cards(self._session_id, include_children=True)
        self._apply_overrides(cards)
        self._apply_card_folds(cards)
        self._child_sids = self._collect_child_sids(cards)
        return cards

    @staticmethod
    def _collect_child_sids(cards: list[MessageCard]) -> set[str]:
        out: set[str] = set()
        for card in cards:
            for _bid, block, _path in iter_blocks(card):
                if block.kind is BlockKind.SUBAGENT:
                    out.update(str(s) for s in (block.refs.get("sessions") or []))
        return out

    def _apply_overrides(self, cards: list[MessageCard]) -> None:
        for card in cards:
            for bid, block, _path in iter_blocks(card):
                # the block arriving here carries the mapper's fresh
                # preference (e.g. an unfolded streaming block that is now
                # finished and huge must fold - pinning the very first
                # default used to keep streamed monsters expanded forever).
                # A user toggle wins only while nothing has re-folded the
                # mapper's own mind since that toggle.
                mapper_pref = block.collapsed
                known = self._block_defaults.get(bid)
                if known is None or known != mapper_pref:
                    self._block_defaults[bid] = mapper_pref
                    _ = self._overrides.pop(bid, None)
                block.collapsed = self._overrides.get(bid, mapper_pref)

    def _apply_card_folds(self, cards: list[MessageCard]) -> None:
        """Card-level fold (C20): same pristine-default dance as blocks -
        the mapper re-asserts its preference when it changes its mind (a
        finished giant turn), a user toggle wins while that preference holds.
        Card ids are stable, so no path-id drift by construction."""
        for card in cards:
            if card.role != "assistant":
                card.collapsed = False  # fold affordance is a turn-card thing
                continue
            mapper_pref = card.collapsed
            known = self._card_defaults.get(card.id)
            if known is None or known != mapper_pref:
                if known is not None and logger.isEnabledFor(logging.DEBUG):
                    # live anti-flicker probe: any mid-run flip of the mapper
                    # fold preference shows up here (should only happen when
                    # the execution genuinely crosses the idle boundary)
                    logger.debug(
                        "[fold-dbg] card=%s mapper pref %s->%s override=%s state=%s",
                        card.id,
                        known,
                        mapper_pref,
                        self._card_overrides.get(card.id),
                        self._store.agent_state(self._session_id or "").value,
                    )
                self._card_defaults[card.id] = mapper_pref
                _ = self._card_overrides.pop(card.id, None)
            card.collapsed = self._card_overrides.get(card.id, mapper_pref)

    def _flush(self) -> None:
        if not self._dirty or not self._session_id:
            return
        self._dirty = False
        cards = self._rebuild()
        revisions = {card.id: card_revision(card) for card in cards}
        self._apply_diff(cards, revisions)

    def _apply_diff(self, cards: list[MessageCard], revisions: dict[str, int]) -> None:
        model = self.model
        old_cards = model.cards()
        old_ids = [c.id for c in old_cards]
        new_ids = [c.id for c in cards]

        if not old_ids:
            model.append_rows(cards, revisions)
            return

        # lazy history (ROADMAP item 10): older pages keep the old rows in
        # place - a full reset would jump the scroll and drop the view's
        # prepend anchoring, so try the structural pass first
        if self._apply_prepended(cards, revisions):
            return

        # longest common id-prefix: rows there can only be content edits
        i = 0
        changed: list[int] = []
        while i < len(old_ids) and i < len(new_ids) and old_ids[i] == new_ids[i]:
            if revisions[old_ids[i]] != model.revision_of(old_ids[i]):
                changed.append(i)
            i += 1

        if i < len(old_ids) or i < len(new_ids):
            if i == len(old_ids):
                model.append_rows(cards[i:], revisions)
            elif i == len(new_ids):
                model.remove_rows(i, len(old_ids) - i)
            else:
                # mid-list divergence (rare) - the only case we reset
                model.set_rows(cards, revisions)
                return

        for row in changed:
            model.replace_row(row, cards[row], revisions[cards[row].id])
        if changed:
            model.touch_rows(changed)

    def _apply_prepended(self, cards: list[MessageCard], revisions: dict[str, int]) -> bool:
        """Structural pass for older pages: the old card run must survive as a
        contiguous block inside the new list (ids unique per rebuild, so at
        most one offset matches). The single tolerated exception is a RE-KEYED
        head: the window started mid-turn, and an older page merges that stub
        into the turn's real first card (card ids follow the first message).

        Handles prepend and prepend+tail-append (a streaming flush landing in
        the same debounce window as the page). Returns False for any other
        shape - the caller then falls back to the prefix diff/reset.
        """
        model = self.model
        old_ids = [c.id for c in model.cards()]
        new_ids = [c.id for c in cards]
        n = len(old_ids)
        if n == 0 or new_ids == old_ids or len(new_ids) < n - 1:
            return False
        j, drop_head = -1, 0
        for cand in range(len(new_ids) - n + 1):
            if new_ids[cand : cand + n] == old_ids:
                j, drop_head = cand, 0
                break
        if j < 0 and n >= 2:
            m = n - 1
            for cand in range(len(new_ids) - m + 1):
                if new_ids[cand : cand + m] == old_ids[1:]:
                    j, drop_head = cand, 1
                    break
        if j < 0:
            return False

        prefix = cards[:j]
        tail = cards[j + n :] if not drop_head else cards[j + n - 1 :]
        if not drop_head:
            model.insert_rows(0, prefix, revisions)
        else:
            # insert the older cards + merged turn card just after the stub,
            # then drop the stub head (its content now lives in the merged card)
            model.insert_rows(1, prefix, revisions)
            model.remove_rows(0, 1)
        if tail:
            model.append_rows(tail, revisions)

        # content edits can ride along with the page: re-check the surviving run
        touched: list[int] = []
        for i in range(drop_head, n):
            row = j + i - drop_head
            cid = old_ids[i]
            if cid in revisions and revisions[cid] != model.revision_of(cid):
                model.replace_row(row, cards[row], revisions[cid])
                touched.append(row)
        if touched:
            model.touch_rows(touched)
        return True

    # -- delegate callbacks -----------------------------------------------------
    def toggle_collapse(self, block_id: str) -> None:
        if "#" not in block_id:
            # the collapsed-card summary line addresses the CARD (C20): its
            # layout-entry id is the bare card id (block ids always carry '#')
            self.toggle_card_collapse(block_id)
            return
        block = self.find_block(block_id)
        if block is None or not block.clickable:
            return
        self._overrides[block_id] = not block.collapsed
        self.schedule(immediate=True)

    # -- card-level fold (C20) ----------------------------------------------------
    def find_card(self, card_id: str) -> MessageCard | None:
        return next((c for c in self.model.cards() if c.id == card_id), None)

    @staticmethod
    def card_foldable(card: MessageCard) -> bool:
        return card.role == "assistant" and bool(card.blocks)

    def toggle_card_collapse(self, card_id: str) -> None:
        card = self.find_card(card_id)
        if card is None or not self.card_foldable(card):
            return
        self._card_overrides[card_id] = not card.collapsed
        self.schedule(immediate=True)

    def set_card_collapsed(self, card_id: str, collapsed: bool) -> None:
        card = self.find_card(card_id)
        if card is None or not self.card_foldable(card):
            return
        self._card_overrides[card_id] = collapsed
        self.schedule(immediate=True)

    def set_all_cards_collapsed(self, collapsed: bool) -> None:
        for card in self.model.cards():
            if self.card_foldable(card):
                self._card_overrides[card.id] = collapsed
        self.schedule(immediate=True)

    def set_collapsed(self, block_id: str, collapsed: bool) -> None:
        self._overrides[block_id] = collapsed
        self.schedule(immediate=True)

    # -- batch collapse operations (context menu, C19) ---------------------------
    @staticmethod
    def _foldable(block: BlockNode) -> bool:
        """A block the user can meaningfully expand/collapse at all."""
        return block.clickable and bool(block.text or block.children)

    def set_collapsed_subtree(self, block_id: str, collapsed: bool) -> None:
        """One gesture for a whole block subtree ("Expand all inside").
        The two-stage folding (C17 group -> B7 tool fold) is the readable
        default; this is the explicit escape hatch out of it."""
        card = self._card_of(block_id)
        if card is None:
            return
        for bid, block, _path in iter_blocks(card):
            if (bid == block_id or bid.startswith(f"{block_id}/")) and self._foldable(block):
                self._overrides[bid] = collapsed
        self.schedule(immediate=True)

    def set_collapsed_card(self, card_id: str, collapsed: bool) -> None:
        for card in self.model.cards():
            if card.id != card_id:
                continue
            for bid, block, _path in iter_blocks(card):
                if self._foldable(block):
                    self._overrides[bid] = collapsed
        self.schedule(immediate=True)

    def set_collapsed_all(self, collapsed: bool) -> None:
        for card in self.model.cards():
            for bid, block, _path in iter_blocks(card):
                if self._foldable(block):
                    self._overrides[bid] = collapsed
        self.schedule(immediate=True)

    def foldable_flags(
        self, *, card_id: str | None = None, subtree_id: str | None = None
    ) -> tuple[bool, bool]:
        """(has_collapsed, has_expanded) among the foldable blocks of a scope
        (whole session / one card / one subtree) - drives menu enabling."""
        any_collapsed = any_expanded = False
        for card in self.model.cards():
            if card_id is not None and card.id != card_id:
                continue
            for bid, block, _path in iter_blocks(card):
                if (
                    subtree_id is not None
                    and bid != subtree_id
                    and not bid.startswith(f"{subtree_id}/")
                ):
                    continue
                if self._foldable(block):
                    if block.collapsed:
                        any_collapsed = True
                    else:
                        any_expanded = True
        return any_collapsed, any_expanded

    def _card_of(self, block_id: str) -> MessageCard | None:
        card_id = block_id.split("#", 1)[0]
        return next((c for c in self.model.cards() if c.id == card_id), None)

    def find_block(self, block_id: str) -> BlockNode | None:
        for card in self.model.cards():
            for bid, block, _path in iter_blocks(card):
                if bid == block_id:
                    return block
        return None
