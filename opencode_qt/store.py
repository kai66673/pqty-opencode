"""Session state store with anti-race reconciliation (Этап 1.3).

The store owns all mutable OpenCode state and is the single source of truth for
the GUI layer:

* messages are indexed by id (``messages[session][message_id]``) and content
  blocks by stable keys (``text:o<i>`` / ``reasoning:o<i>`` / ``tool:<tool_id>``)
  so updates are idempotent - not just delta stitching;
* SSE events that arrive while ``GET /api/session/{id}/message`` history is in
  flight are buffered and replayed after the snapshot is applied, with a
  duplicate guard: buffered deltas whose ordinal is already covered by the
  snapshot are skipped (they would double-append text);
* every finished assistant step is *reconciled* by re-fetching the message
  (``GET /api/session/{id}/message/{messageID}``), so the final text is exact
  even when the volatile SSE stream dropped or duplicated deltas;
* pending permission requests are fetched right after loading history and kept
  current by ``permission.asked`` / ``permission.replied`` events;
* pending forms (the agent's ``question`` tool - see docs/api-v2-notes.md) work
  the same way: fetched after history load, tracked by ``form.created`` /
  ``form.replied`` / ``form.cancelled`` events. CAREFUL: ``form.created`` has
  NO ``data.sessionID`` - the payload nests everything under ``data.form``,
  so event routing must look at ``data.form.sessionID`` too;
* agent state per session: ``running`` / ``waiting_permission`` /
  ``waiting_form`` / ``idle``.

Threading model: the SSE worker lives in its own QThread; Qt's auto-queued
connections deliver its signals to the store's (main) thread, so all state
mutation happens on one thread and no locks are needed.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from PySide6.QtCore import QObject, Signal

if TYPE_CHECKING:
    from .cards import MessageCard

from .models import (
    ContentSegment,
    MessageRecord,
    normalize_raw,
    now_ms,
    seg_key_tool,
    stream_key,
)
from .sse import SSEWorker

logger = logging.getLogger(__name__)

#: Buffer limit for events that arrive during a history load (per session).
BUFFER_LIMIT = 4000
#: How many SSE event ids we remember to drop duplicates (bounded LRU).
SEEN_LIMIT = 8192
#: Lazy history (ROADMAP item 10): messages loaded around session open, and the
#: page size when walking older. 200 is the server's hard ``limit`` cap
#: (live probe 2.6.6); a 200-message tail also fills any sane viewport, so
#: the lazy view never looks empty.
HISTORY_WINDOW = 200

#: Tool names that modify files (candidate diff blocks in the mapper).
FILE_TOOLS = {
    "edit",
    "write",
    "apply_patch",
    "multitask_edit",
    "multiedit",
    "notebook_edit",
    "patch",
}
#: Tool names that spawn subagent child sessions.
TASK_TOOLS = {"task", "subagent", "agent", "explore", "general"}


class AgentState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING_PERMISSION = "waiting_permission"
    WAITING_FORM = "waiting_form"


class StoreClient(Protocol):
    """Structural type for the REST surface the store depends on.

    :class:`~opencode_qt.api.OpenCodeClient` satisfies it; tests can pass a
    lightweight fake without subclassing.
    """

    def list_messages(self, session_id: str, /) -> list[dict[str, Any]]: ...

    def list_messages_tail(
        self, session_id: str, /, *, limit: int
    ) -> tuple[list[dict[str, Any]], str | None]: ...

    def list_messages_page(
        self, session_id: str, /, *, limit: int, cursor: str
    ) -> tuple[list[dict[str, Any]], str | None]: ...

    def get_message(self, session_id: str, message_id: str, /) -> dict[str, Any]: ...

    def list_permissions(self, session_id: str, /) -> list[dict[str, Any]]: ...

    def active_sessions(self) -> set[str]: ...

    def list_models(self) -> list[dict[str, Any]]: ...

    def list_child_sessions(
        self,
        parent_id: str,
        /,
        *,
        directory: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def iter_sessions(self, *, directory: str | None = None) -> Iterator[dict[str, Any]]: ...

    def prompt(
        self,
        session_id: str,
        text: str,
        /,
        *,
        message_id: str | None = None,
        files: list[dict[str, Any]] | None = None,
        agents: list[dict[str, Any]] | None = None,
        skills: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...

    def interrupt(self, session_id: str, /, *, resume: bool = False) -> dict[str, Any]: ...

    def create_session(
        self,
        /,
        *,
        title: str | None = None,
        directory: str | None = None,
    ) -> dict[str, Any]: ...

    def rename_session(self, session_id: str, title: str, /) -> None: ...

    def set_session_model(self, session_id: str, provider_id: str, model_id: str, /) -> None: ...

    def delete_session(self, session_id: str, /) -> None: ...

    def reply_permission(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        /,
        message: str | None = None,
    ) -> None: ...

    def list_forms(self, session_id: str, /) -> list[dict[str, Any]]: ...

    def reply_form(self, session_id: str, form_id: str, answer: dict[str, Any], /) -> None: ...


def _child_created_ms(child: dict[str, Any]) -> int:
    created = (child.get("time") or {}).get("created")
    return int(created) if isinstance(created, (int, float)) else 0


def _record_fingerprint(m: dict[str, Any]) -> tuple[Any, ...]:
    """Cheap content fingerprint of ONE plain message (segment cache key part)."""

    def seg_sig(seg: dict[str, Any]) -> tuple[Any, ...]:
        return (
            seg.get("kind"),
            len(seg.get("text") or ""),
            len(str(seg.get("output") or "")),
            str(seg.get("input") and 1),
            seg.get("status"),
            bool(seg.get("error")),
        )

    return (
        m.get("id"),
        len(m.get("text") or ""),  # user/system records carry top-level text
        len(m.get("content") or []),
        tuple(map(seg_sig, m.get("content") or [])),
    )


def _messages_fingerprint(messages: list[dict[str, Any]]) -> tuple[Any, ...]:
    """Cheap content fingerprint of plain messages (cache key for built cards)."""
    return tuple(_record_fingerprint(m) for m in messages)


class OpenCodeSessionStore(QObject):
    # -- signals consumed by the GUI layer -----------------------------------
    eventReceived: Signal = Signal(dict)  # every accepted (deduped) SSE event
    messageChanged: Signal = Signal(str, str)  # sessionID, messageID
    usageUpdated: Signal = Signal(str)  # sessionID (session-cumulative cost/tokens)
    historyLoaded: Signal = Signal(str)  # sessionID
    historyPrepended: Signal = Signal(str, int)  # sessionID, prepended record count
    agentStateChanged: Signal = Signal(str, str)  # sessionID, AgentState value
    permissionAsked: Signal = Signal(dict)  # Permission.Request payload
    permissionResolved: Signal = Signal(str, str)  # sessionID, requestID
    formAsked: Signal = Signal(dict)  # Form.Info payload (agent question form)
    formResolved: Signal = Signal(str, str)  # sessionID, formID
    sessionListChanged: Signal = Signal()
    connectionChanged: Signal = Signal(str)  # SSE worker connection state
    storeError: Signal = Signal(str)

    def __init__(
        self, client: StoreClient, *, directory: str | None = None, parent: QObject | None = None
    ):
        super().__init__(parent)
        #: structural REST surface (OpenCodeClient in production)
        self._client: StoreClient = client
        self._directory: str | None = directory

        #: sessionID -> {messageID -> MessageRecord}
        self._messages: dict[str, dict[str, MessageRecord]] = {}
        #: sessionID -> message ids in display order
        self._order: dict[str, list[str]] = {}
        self._loaded: set[str] = set()
        self._loading: dict[str, bool] = {}
        #: sessionID -> cursor to the NEXT OLDER history page (``None`` = the
        #: load already reached the session start / the session is not loaded)
        self._older: dict[str, str | None] = {}
        #: sessions whose older-page fetch is in flight (one page at a time)
        self._older_busy: set[str] = set()
        #: events buffered per session while its history is loading
        self._buffer: dict[str, deque[dict[str, Any]]] = {}
        #: active during buffer replay: messageID -> {"text": n, "reasoning": n}
        #: already covered by the snapshot; deltas below that ordinal are skipped
        self._skip_ords: dict[str, dict[str, int]] | None = None
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._session_cache: list[dict[str, Any]] | None = None
        self._model_cache: list[dict[str, Any]] | None = None
        self._session_usage: dict[str, dict[str, Any]] = {}
        #: child session id -> (message fingerprint, built cards) - keeps GUI
        #: rebuilds from re-mapping subagent history every refresh
        self._child_card_cache: dict[str, tuple[Any, list[MessageCard]]] = {}
        #: child session id -> normalized history as first seen (finished
        #: children never change; live ones take the local-store path instead)
        self._child_raw_cache: dict[str, list[dict[str, Any]]] = {}
        #: parent session id -> child session list (invalidated on session.* events)
        self._child_list_cache: dict[str, list[dict[str, Any]]] = {}
        #: child session id -> its message fingerprint, keyed by the PARENT tool
        #: call it is bound to (feeds the parent segment cache keys below)
        self._child_tool_fp: dict[str, Any] = {}
        #: parent session id -> segment key -> (fingerprint, turn_live,
        #: child fps, built cards). Lazy pagination (item 10) prepends records
        #: forever; re-mapping the WHOLE loaded history per flush froze the GUI
        #: for seconds (live report "still stalls", QMN session at 9k records:
        #: build_cards alone was ~0.6s and growing). Cards can never cross a
        #: record that closes the mapper's open turn (user/system/idle/... -
        #: only assistant and interlude records keep it open), so the history
        #: splits into segments that rebuild independently: an older page
        #: re-maps only its boundary segment, and a streaming flush only the
        #: tail one. Reused card objects keep their model revisions (no repaint
        #: churn) and their collapse state (controller overrides re-apply).
        self._segment_cards: dict[str, dict[Any, Any]] = {}
        #: message id -> its content fingerprint from the LAST build (the
        #: segment cache hashes records through this memo: a streaming flush
        #: re-hashes only the touched record - _process drops the id's entry
        #: on every message event, _apply_history replaces the map wholesale)
        self._rec_fp: dict[str, Any] = {}
        #: message id -> its as_plain() dict from the LAST plain_messages call
        #: (the segment cache makes build_cards run per page/flush: re-copying
        #: 10k+ records every time dominated the apply once mapping itself was
        #: cached). Same invalidation contract as _rec_fp - every mutation of
        #: a record drops both entries, so the cached dict is never stale.
        self._rec_plain: dict[str, dict[str, Any]] = {}

        self._permissions: dict[str, dict[str, dict[str, Any]]] = {}
        self._forms: dict[str, dict[str, dict[str, Any]]] = {}
        self._running: set[str] = set()
        self._agent_state: dict[str, AgentState] = {}

        self._handlers: dict[str, Callable[[str, dict[str, Any], dict[str, Any]], None]] = {
            "session.step.started": self._on_step_started,
            "session.step.streamed": self._on_step_streamed,
            "session.step.ended": self._on_step_ended,
            "session.step.failed": self._on_step_ended,
            "session.text.started": self._make_stream_started("text"),
            "session.reasoning.started": self._make_stream_started("reasoning"),
            "session.text.delta": self._make_stream_delta("text"),
            "session.reasoning.delta": self._make_stream_delta("reasoning"),
            "session.text.ended": self._make_stream_ended("text"),
            "session.reasoning.ended": self._make_stream_ended("reasoning"),
            "session.tool.input.started": self._on_tool_input_started,
            "session.tool.input.delta": self._on_tool_input_delta,
            "session.tool.input.ended": self._on_tool_input_ended,
            "session.tool.called": self._on_tool_called,
            "session.tool.progress": self._on_tool_progress,
            "session.tool.success": self._make_tool_result("completed"),
            "session.tool.failed": self._make_tool_result("error"),
            "session.inbox.enqueued": self._on_inbox_enqueued,
            "session.inbox.cancelled": self._on_inbox_cancelled,
            "session.execution.started": self._on_execution_started,
            "session.execution.succeeded": self._on_execution_finished,
            "session.execution.failed": self._on_execution_finished,
            "session.execution.interrupted": self._on_execution_finished,
            "session.idle": self._on_execution_finished,
            "permission.asked": self._on_permission_asked,
            "permission.replied": self._on_permission_replied,
            "form.created": self._on_form_created,
            "form.replied": self._on_form_resolved,
            "form.cancelled": self._on_form_resolved,
            "session.created": self._on_sessions_dirty,
            "session.deleted": self._on_sessions_dirty,
            "session.renamed": self._on_sessions_dirty,
            "session.archived": self._on_sessions_dirty,
            "session.unarchived": self._on_sessions_dirty,
            "session.forked": self._on_sessions_dirty,
            "session.moved": self._on_sessions_dirty,
            "session.usage.updated": self._on_usage_updated,
        }

    # ------------------------------------------------------------------ api
    @property
    def directory(self) -> str | None:
        return self._directory

    @property
    def client(self) -> StoreClient:
        """REST surface (prompt/interrupt are already wrapped below; this is
        for session CRUD used by the interactive widget)."""
        return self._client

    def attach_worker(self, worker: SSEWorker) -> None:
        """Wire an :class:`~opencode_qt.sse.SSEWorker` into the store.

        Connections are auto-queued: the worker emits from its QThread and the
        store mutates state on its own (main) thread only - hence no locks.
        """
        _ = worker.eventReceived.connect(self._on_raw_event)
        _ = worker.connectionChanged.connect(self.connectionChanged.emit)

    def refresh_session_list(self, *, force: bool = False) -> list[dict[str, Any]]:
        if self._session_cache is None or force:
            self._session_cache = list(self._client.iter_sessions(directory=self._directory))
        return self._session_cache

    def adopt_session_list(self, sessions: list[dict[str, Any]]) -> None:
        """Seed the session cache from an out-of-band fetch (no signal, no REST)."""
        self._session_cache = list(sessions)

    def known_directories(self) -> list[str]:
        """Unique working directories seen in the cached session list - the
        recent-folders source for the new-session folder picker."""
        out: list[str] = []
        for info in self._session_cache or []:
            d = (info.get("location") or {}).get("directory")
            if isinstance(d, str) and d and d not in out:
                out.append(d)
        return out

    def session_directory(self, session_id: str) -> str | None:
        """Server-side working directory of a session (from the cached list)."""
        for info in self._session_cache or []:
            if info.get("id") == session_id:
                directory = (info.get("location") or {}).get("directory")
                return str(directory) if directory else None
        return None

    def begin_load(self, session_id: str) -> None:
        """Pre-mark a session as loading before an asynchronous fetch starts.

        Events arriving between this call and ``load_session`` must go to the
        buffer: without this, live events processed in that window get wiped
        by the (older) snapshot ``_apply_history`` installs.
        """
        if session_id in self._loaded:
            return
        self._loading[session_id] = True
        if session_id not in self._buffer:
            self._buffer[session_id] = deque(maxlen=BUFFER_LIMIT)

    def abort_load(self, session_id: str) -> None:
        """Give up on a pending load; replay anything buffered, live."""
        if self._loading.pop(session_id, None) is None:
            return
        buffer = self._buffer.pop(session_id, None)
        if buffer:
            self._skip_ords = self._snapshot_kind_counts(self.plain_messages(session_id))
            try:
                for event in list(buffer):
                    self._process(event)
            finally:
                self._skip_ords = None

    def load_session(
        self,
        session_id: str,
        *,
        force: bool = False,
        prefetched: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]
        | tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str | None]
        | None = None,
        window: int | None = HISTORY_WINDOW,
    ) -> None:
        """Fetch history while buffering concurrent SSE events, then replay.

        Lazy history (ROADMAP item 10): by default only the newest ``window``
        messages are fetched (``order=desc`` page) and the server's ``next``
        cursor is remembered for ``load_older``; pass ``window=None`` for the
        old full-history walk.

        ``prefetched`` (messages, permissions, forms[, older-cursor]) lets a
        background fetcher hand over REST results so the main thread only does
        local work; a bare 3-tuple is read as a full (unwindowed) history.
        """
        if session_id in self._loaded and not force:
            return
        self._loading[session_id] = True
        buffer = self._buffer.setdefault(session_id, deque(maxlen=BUFFER_LIMIT))
        if prefetched is not None:
            history, prefetched_permissions, prefetched_forms = prefetched[:3]
            older = prefetched[3] if len(prefetched) > 3 else None
            forms_snapshot: list[dict[str, Any]] | None = list(prefetched_forms)
        else:
            prefetched_permissions = None
            forms_snapshot = None
            try:
                if window is None:
                    history, older = self._client.list_messages(session_id), None
                else:
                    history, older = self._client.list_messages_tail(session_id, limit=window)
            except Exception as exc:
                _ = self._loading.pop(session_id, None)
                self.storeError.emit(f"history load failed for {session_id}: {exc}")
                return
            # the pending-forms snapshot must be taken BEFORE the buffer is
            # replayed: everything the server lists at snapshot time is
            # authoritative (settled-elsewhile entries get pruned below), and
            # forms created after the snapshot are protected via their
            # buffered form.created events - no create/prune race
            try:
                forms_snapshot = self._client.list_forms(session_id)
            except Exception as exc:
                self.storeError.emit(f"form fetch failed for {session_id}: {exc}")
        self._apply_history(session_id, history)
        self._older[session_id] = older  # ``None``: the window reaches the start
        snapshot = self._snapshot_kind_counts(history)
        _ = self._loading.pop(session_id, None)
        pending_events = list(buffer)
        buffer.clear()
        bucket = self._forms.setdefault(session_id, {})
        # None snapshot (list_forms failed): keep what we carry, prune nothing
        snapshot_ids: set[str] = set(bucket) if forms_snapshot is None else set()
        if forms_snapshot:
            for form in forms_snapshot:
                fid = str(form.get("id") or "")
                if not fid:
                    continue
                snapshot_ids.add(fid)
                if fid not in bucket:
                    bucket[fid] = form
                    self.formAsked.emit(form)
        buffered_creations = {
            str(((event.get("data") or {}).get("form") or {}).get("id") or "")
            for event in pending_events
            if event.get("type") == "form.created"
        }
        self._skip_ords = snapshot
        try:
            for event in pending_events:
                self._process(event)
        finally:
            self._skip_ords = None
        self._loaded.add(session_id)
        # Pending permissions must be re-read right after (re)loading history.
        try:
            requests = (
                prefetched_permissions
                if prefetched_permissions is not None
                else self._client.list_permissions(session_id)
            )
            for req in requests:
                self._permissions.setdefault(session_id, {})[req["id"]] = req
                self.permissionAsked.emit(req)
        except Exception as exc:
            self.storeError.emit(f"permission fetch failed for {session_id}: {exc}")
        # Prune stale forms: an answer that arrived while our SSE stream was
        # blind leaves entries the (re)fetched pending list no longer contains.
        for fid in [f for f in bucket if f not in snapshot_ids and f not in buffered_creations]:
            _ = bucket.pop(fid, None)
        self._seed_agent_state(session_id)
        self.historyLoaded.emit(session_id)

    def is_loaded(self, session_id: str) -> bool:
        return session_id in self._loaded

    # -- lazy history (ROADMAP item 10) ------------------------------------------
    def has_older(self, session_id: str) -> bool:
        """True while an older history page is reachable via the load cursor."""
        return bool(self._older.get(session_id))

    def begin_older_fetch(self, session_id: str) -> tuple[str, int] | None:
        """Reserve one older-page fetch: ``(cursor, limit)`` for a worker task
        (REST only - the task must not touch store state), or ``None`` when
        there is nothing to fetch / one page is already in flight."""
        cursor = self._older.get(session_id)
        if logger.isEnabledFor(logging.DEBUG):
            # [older-dbg] reserve diagnostics (user report 2026-12-27: pages
            # stop loading): which guard swallows the reservation
            logger.debug(
                "[older-dbg] reserve %s: cursor=%s loaded=%s busy=%s",
                session_id,
                bool(cursor),
                session_id in self._loaded,
                session_id in self._older_busy,
            )
        if not cursor or session_id not in self._loaded or session_id in self._older_busy:
            return None
        self._older_busy.add(session_id)
        return cursor, HISTORY_WINDOW

    def apply_older_page(
        self,
        session_id: str,
        cursor: str,
        page: list[dict[str, Any]] | None,
        next_cursor: str | None,
        *,
        error: str | None = None,
    ) -> int:
        """Merge a worker-fetched older page (prepend at the head); returns the
        number of records prepended. A failed fetch keeps the cursor (retry is
        possible); a page that raced a session reload (its cursor is no longer
        current) is dropped - only the busy flag is cleared."""
        if session_id not in self._older_busy:
            return 0
        self._older_busy.discard(session_id)
        if logger.isEnabledFor(logging.DEBUG):
            # [older-dbg] page-apply diagnostics: error/stale/applied and the
            # cursor the walk continues from (None = window reached the start)
            logger.debug(
                "[older-dbg] apply %s: err=%s page=%s cursor_cur=%s cursor_used=%s",
                session_id,
                error,
                page is not None,
                self._older.get(session_id),
                cursor,
            )
        if error is not None:
            self.storeError.emit(f"older history load failed for {session_id}: {error}")
            return 0
        if page is None or self._older.get(session_id) != cursor:
            return 0  # stale: the session was (re)loaded under the fetch
        count = self._prepend_history(session_id, page)
        # advance the walk; stop on an empty/exhausted or stuck cursor
        self._older[session_id] = next_cursor if page and next_cursor != cursor else None
        if count:
            self.historyPrepended.emit(session_id, count)
        return count

    def load_older(self, session_id: str) -> int:
        """Synchronous older page fetch (embedders without a background pool;
        :class:`OpenCodeChatWidget` runs the REST on its QThreadPool instead)."""
        reserved = self.begin_older_fetch(session_id)
        if reserved is None:
            return 0
        cursor, limit = reserved
        try:
            page, next_cursor = self._client.list_messages_page(
                session_id, limit=limit, cursor=cursor
            )
        except Exception as exc:
            return self.apply_older_page(session_id, cursor, None, None, error=str(exc))
        return self.apply_older_page(session_id, cursor, page, next_cursor)

    def list_models(self, *, force: bool = False) -> list[dict[str, Any]]:
        if self._model_cache is None or force:
            try:
                self._model_cache = list(self._client.list_models())
            except Exception:
                self._model_cache = []
        return self._model_cache

    def model_limit(self, model_id: str | None) -> int | None:
        if not model_id:
            return None
        for model in self.list_models():
            if model.get("id") == model_id or model.get("modelID") == model_id:
                ctx = (model.get("limit") or {}).get("context")
                return int(ctx) if isinstance(ctx, (int, float)) else None
        return None

    def session_usage(self, session_id: str) -> dict[str, Any] | None:
        """Session-cumulative ``{cost, tokens}`` from ``session.usage.updated``."""
        return self._session_usage.get(session_id)

    def context_stats(self, session_id: str) -> dict[str, Any] | None:
        """Context-window fill for the session's last tokened message:
        prompt-side tokens (input + cache read/write) vs the model limit."""
        bucket = self._messages.get(session_id, {})
        for mid in reversed(self._order.get(session_id, [])):
            rec = bucket.get(mid)
            if rec is None or not rec.tokens:
                continue
            tokens = rec.tokens
            cache = tokens.get("cache") or {}

            def _int(value: Any) -> int:
                return int(value) if isinstance(value, (int, float)) else 0

            used = _int(tokens.get("input")) + _int(cache.get("read")) + _int(cache.get("write"))
            model = rec.model if isinstance(rec.model, dict) else {}
            return {
                "used": used,
                "limit": self.model_limit(str(model.get("id") or "")),
                "model": str(model.get("id") or ""),
                "input": _int(tokens.get("input")),
                "output": _int(tokens.get("output")),
                "reasoning": _int(tokens.get("reasoning")),
                "cache_read": _int(cache.get("read")),
                "cache_write": _int(cache.get("write")),
                "cost": rec.cost,
            }
        return None

    def plain_messages(self, session_id: str) -> list[dict[str, Any]]:
        """Normalized messages for the card mapper (Этап 2).

        The per-record dict is memoized (``_rec_plain``): the mapper and the
        segment cache READ these dicts and never mutate them, while records
        themselves change only through event handlers that drop the entry.
        """
        records = self._messages.get(session_id, {})
        out: list[dict[str, Any]] = []
        for mid in self._order.get(session_id, []):
            if mid not in records:
                continue
            hit = self._rec_plain.get(mid)
            if hit is None:
                hit = records[mid].as_plain()
                self._rec_plain[mid] = hit
            out.append(hit)
        return out

    def build_cards(
        self,
        session_id: str,
        *,
        include_children: bool = False,
        child_match: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    ) -> list[MessageCard]:
        """Convenience: build the ``MessageCard`` list for a session.

        ``turn_live``: while the agent is NOT idle (running / waiting for a
        permission / waiting for a form answer) the tail turn is still in
        flight - the mapper keeps it out of the C20 auto-fold (live-turn
        flicker, user report).

        Segment-cached (see ``_segment_cards``): the history is split at every
        record type that CLOSES the mapper's open turn, each segment is mapped
        standalone (exactly what the whole-list pass does at those points), and
        only segments whose fingerprint (or bound child cards, or live-turn
        status) moved are rebuilt.
        """
        from .cards import INTERLUDE_TYPES, build_cards  # late import avoids a cycle
        from .chat_model import iter_blocks  # late import avoids a cycle

        children = self._collect_child_cards(session_id, child_match) if include_children else None
        turn_live = self.agent_state(session_id) is not AgentState.IDLE
        history = self.plain_messages(session_id)

        # a segment starts at a closing record (it leads) and runs through the
        # open-turn records behind it: assistant + interludes keep a run open,
        # everything else (user/system/idle/agent-switched/unknown) closes it
        segments: list[list[dict[str, Any]]] = []
        for rec in history:
            mtype = rec.get("type", "user")
            if not segments or (mtype != "assistant" and mtype not in INTERLUDE_TYPES):
                segments.append([rec])
            else:
                segments[-1].append(rec)

        # the mapper's live region is "cards after the LAST user card". A
        # segment starts at its closing record (the user leads its own
        # segment), so that region spans the user's segment and every segment
        # behind it (an idle record + a fresh run form later segments that are
        # still after the last user card). No user at all: the whole history
        # is live, exactly as the whole-list mapper's cut of -1.
        tail = 0
        for i in range(len(segments) - 1, -1, -1):
            if any(rec.get("type", "user") == "user" for rec in segments[i]):
                tail = i
                break

        known_tools = set(children) if children else set()

        def child_fps(seg: list[dict[str, Any]]) -> tuple[Any, ...]:
            if not children:
                return ()
            out: list[Any] = []
            for rec in seg:
                for part in rec.get("content") or ():
                    if part.get("tool_id") in known_tools:
                        out.append(self._child_tool_fp.get(str(part.get("tool_id"))))
            return tuple(sorted(map(repr, out)))

        old_cache = self._segment_cards.get(session_id, {})

        def rec_fp(rec: dict[str, Any]) -> Any:
            mid = str(rec.get("id") or "")
            if not mid:
                return _record_fingerprint(rec)
            hit = self._rec_fp.get(mid)
            if hit is None:
                hit = _record_fingerprint(rec)
                self._rec_fp[mid] = hit
            return hit

        # cache entry: (segment record fps, live bit, child-card fps, the
        # mapped cards, per-card pristine block fold bits, pristine card bits)
        fresh: dict[
            tuple[Any, ...],
            tuple[
                Any,
                bool,
                tuple[Any, ...],
                list[MessageCard],
                dict[str, dict[tuple[int, ...], tuple[str, bool]]],
                dict[str, bool],
            ],
        ] = {}
        cards: list[MessageCard] = []
        for i, seg in enumerate(segments):
            live = turn_live and i >= tail
            fp = tuple(rec_fp(rec) for rec in seg)
            cfp = child_fps(seg)
            key = (seg[0].get("id"),)
            hit = fresh.get(key) or old_cache.get(key)
            if hit is not None and hit[0] == fp and hit[1] == live and hit[2] == cfp:
                built, pristine, card_bits = hit[3], hit[4], hit[5]
            else:
                # turn_live is applied PER segment here - the mapper's global
                # "after the last user" cut lands inside this very segment by
                # the tail choice above, so the results are identical
                built = build_cards(seg, children_by_tool=children, turn_live=live)
                # snapshot the mapper's mutable bits while they are pristine:
                # the controller toggles collapse ON these very objects (the
                # model rows are the same ones), so a later rebuild of this
                # segment must reset them before the controller re-derives
                # fold defaults - a user toggle must never be mistaken for
                # "the mapper changed its mind". Per-CARD maps: block paths
                # repeat across the cards of one segment.
                pristine = {
                    card.id: {
                        path: (block.kind.value, block.collapsed)
                        for _bid, block, path in iter_blocks(card)
                    }
                    for card in built
                }
                card_bits = {card.id: card.collapsed for card in built}
            fresh[key] = (fp, live, cfp, built, pristine, card_bits)
            cards.extend(built)
        self._segment_cards[session_id] = fresh
        return cards

    def segment_pristine(
        self, session_id: str
    ) -> dict[str, dict[tuple[int, ...], tuple[str, bool]]]:
        """``card id -> {block path: (kind, mapper collapse bit)}`` for every
        block of the last ``build_cards`` result - the mapper's fold
        preferences as THEY WERE emitted, immune to the controller's in-place
        user toggles on the shared card objects (see ``build_cards``)."""
        out: dict[str, dict[tuple[int, ...], tuple[str, bool]]] = {}
        for entry in self._segment_cards.get(session_id, {}).values():
            out.update(entry[4])
        return out

    def pristine_cards(self, session_id: str) -> dict[str, bool]:
        """``card id -> mapper collapse bit`` as emitted by the mapper (the
        card-level twin of ``segment_pristine``)."""
        out: dict[str, bool] = {}
        for entry in self._segment_cards.get(session_id, {}).values():
            out.update(entry[5])
        return out

    # ------------------------------------------------------------ actions
    def send_prompt(self, session_id: str, text: str, **kwargs: Any) -> dict[str, Any]:
        return self._client.prompt(session_id, text, **kwargs)

    def interrupt(self, session_id: str, *, resume: bool = False) -> dict[str, Any]:
        return self._client.interrupt(session_id, resume=resume)

    def create_session(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("directory", self._directory)
        info = self._client.create_session(**kwargs)
        self._session_cache = None
        self.sessionListChanged.emit()
        return info

    def rename_session(self, session_id: str, title: str) -> None:
        """Title-only rename (V2 PATCH -> 204). The SSE ``session.renamed``
        also dirties the list when a worker is attached; the invalidation
        here covers SSE lag/absence, so the host's list refreshes either way.
        Records of the session itself are untouched (it keeps existing)."""
        self._client.rename_session(session_id, title)
        self._session_cache = None
        self.sessionListChanged.emit()

    def set_session_model(self, session_id: str, provider_id: str, model_id: str) -> None:
        """Switch the session's model (POST /api/session/{id}/model on 2.6.7).
        Session-level state on the server: the next prompt runs on the new
        model; nothing in-memory to invalidate (the model rides messages)."""
        self._client.set_session_model(session_id, provider_id, model_id)

    def delete_session(self, session_id: str) -> None:
        """V2 DELETE -> 204 (``session.deleted`` follows via SSE, like above).
        All in-memory state for the now-dead session is dropped, so a reused
        id (server ids are never reused, but hosts may re-load) starts clean."""
        self._client.delete_session(session_id)
        for mid in self._messages.get(session_id, {}):
            _ = self._rec_fp.pop(mid, None)
            _ = self._rec_plain.pop(mid, None)
        _ = self._messages.pop(session_id, None)
        _ = self._order.pop(session_id, None)
        _ = self._older.pop(session_id, None)
        self._older_busy.discard(session_id)
        _ = self._child_list_cache.pop(session_id, None)
        _ = self._segment_cards.pop(session_id, None)
        self._running.discard(session_id)
        _ = self._permissions.pop(session_id, None)
        _ = self._forms.pop(session_id, None)
        _ = self._agent_state.pop(session_id, None)
        self._session_cache = None
        self.sessionListChanged.emit()

    def pending_permissions(self, session_id: str) -> list[dict[str, Any]]:
        return list(self._permissions.get(session_id, {}).values())

    def reply_permission(
        self, session_id: str, request_id: str, decision: str, message: str | None = None
    ) -> None:
        self._client.reply_permission(session_id, request_id, decision, message)
        # The server also emits permission.replied; apply optimistically for snappy UX.
        bucket = self._permissions.get(session_id, {})
        if bucket.pop(request_id, None) is not None:
            self.permissionResolved.emit(session_id, request_id)
            self._update_agent_state(session_id)

    def pending_forms(self, session_id: str) -> list[dict[str, Any]]:
        return list(self._forms.get(session_id, {}).values())

    def reply_form(self, session_id: str, form_id: str, answer: dict[str, Any]) -> bool:
        """Deliver an answer; True when the server accepted it.

        Multi-client reality (verified live): another client may have answered
        first - the server then answers 409 ``FormAlreadySettledError`` (or 404
        ``FormNotFoundError``). That is not a user error: the form simply
        resolved elsewhere, so drop it locally and report False (the bar
        rebuilds via ``formResolved``). A 400 (bad answer) or a transport
        error keeps the form pending and re-raises.
        """
        try:
            self._client.reply_form(session_id, form_id, answer)
        except Exception as exc:
            if getattr(exc, "status_code", None) in (404, 409):
                bucket = self._forms.get(session_id, {})
                if bucket.pop(form_id, None) is not None:
                    self.formResolved.emit(session_id, form_id)
                    self._update_agent_state(session_id)
                return False
            raise
        # optimistic: form.replied usually loops back over SSE, but do not wait
        bucket = self._forms.get(session_id, {})
        if bucket.pop(form_id, None) is not None:
            self.formResolved.emit(session_id, form_id)
            self._update_agent_state(session_id)
        return True

    def agent_state(self, session_id: str) -> AgentState:
        return self._agent_state.get(session_id, AgentState.IDLE)

    # -------------------------------------------------------------- events
    @staticmethod
    def _event_session_id(event: dict[str, Any]) -> str:
        """Session routing for any event type.

        CAREFUL: ``form.created`` carries NO top-level ``data.sessionID`` -
        the whole payload (including the session id) nests under
        ``data.form``; without the fallback the event would escape buffering
        and session filtering entirely (verified live on v2.6.4).
        """
        data = event.get("data") or {}
        sid = data.get("sessionID") or (data.get("form") or {}).get("sessionID")
        return str(sid or "")

    def _on_raw_event(self, event: dict[str, Any]) -> None:
        event_id = event.get("id")
        if event_id:
            if event_id in self._seen:
                return  # duplicate delivery (e.g. resync overlap) - drop
            self._seen[event_id] = None
            while len(self._seen) > SEEN_LIMIT:
                _ = self._seen.popitem(last=False)
        if self._directory:
            location = event.get("location") or {}
            if location.get("directory") and location["directory"] != self._directory:
                return
        sid = self._event_session_id(event)
        if sid and self._loading.get(sid):
            # history load in flight: buffer, merge after the snapshot is applied
            self._buffer.setdefault(sid, deque(maxlen=BUFFER_LIMIT)).append(event)
        self.eventReceived.emit(event)
        if event.get("type") == "server.connected" and self._loaded and not self._loading:
            # reconnect may have missed volatile events: resync loaded sessions
            for resync_sid in list(self._loaded):
                self.load_session(resync_sid, force=True)
        if not (sid and self._loading.get(sid)):
            self._process(event)

    def _process(self, event: dict[str, Any]) -> None:
        etype = event.get("type", "")
        handler = self._handlers.get(etype)
        if handler is None:
            return
        data = event.get("data") or {}
        sid = self._event_session_id(event)
        # the record's content is about to move: drop its fingerprint memo so
        # the segment cache sees the new state (all content-carrying events
        # name their message via assistantMessageID/messageID)
        mid = data.get("assistantMessageID") or data.get("messageID")
        if mid:
            _ = self._rec_fp.pop(str(mid), None)
            _ = self._rec_plain.pop(str(mid), None)
        try:
            handler(sid, data, event)
        except Exception as exc:
            self.storeError.emit(f"event {etype} failed: {exc}")

    # curried stream handlers -------------------------------------------------
    def _make_stream_started(self, kind: str):
        def handle(sid: str, data: dict[str, Any], _event: dict[str, Any]) -> None:
            mid = data.get("assistantMessageID")
            if not mid:
                return
            rec = self._ensure_assistant(sid, mid)
            key = stream_key(kind, int(data.get("ordinal", 0)))
            seg = rec.ensure_segment(kind, key, ordinal=int(data.get("ordinal", 0)))
            if seg.status != "completed":
                seg.status = "streaming"
            rec.streaming = True
            self.messageChanged.emit(sid, mid)

        return handle

    def _make_stream_delta(self, kind: str):
        def handle(sid: str, data: dict[str, Any], _event: dict[str, Any]) -> None:
            mid = data.get("assistantMessageID")
            if not mid:
                return
            if self._skip_ords is not None:
                covered = self._skip_ords.get(mid, {}).get(kind, 0)
                if int(data.get("ordinal", 0)) < covered:
                    return  # already part of the history snapshot - no double-append
            rec = self._ensure_assistant(sid, mid)
            key = stream_key(kind, int(data.get("ordinal", 0)))
            seg = rec.ensure_segment(kind, key, ordinal=int(data.get("ordinal", 0)))
            if seg.status != "completed":
                seg.text += str(data.get("delta", ""))
            rec.streaming = True
            self.messageChanged.emit(sid, mid)

        return handle

    def _make_stream_ended(self, kind: str):
        def handle(sid: str, data: dict[str, Any], _event: dict[str, Any]) -> None:
            mid = data.get("assistantMessageID")
            rec = self._record(sid, mid or "")
            if rec is None:
                return
            seg = rec.segment(stream_key(kind, int(data.get("ordinal", 0))))
            if seg is not None:
                seg.status = "completed"
            self.messageChanged.emit(sid, mid)

        return handle

    # ---------------------------------------------------- record helpers
    def _record(self, sid: str, mid: str) -> MessageRecord | None:
        return self._messages.get(sid, {}).get(mid)

    def _ensure_assistant(self, sid: str, mid: str) -> MessageRecord:
        rec = self._record(sid, mid)
        if rec is None:
            rec = self._add_record(
                MessageRecord(id=mid, type="assistant", order=now_ms(), streaming=True), sid
            )
        return rec

    def _add_record(self, rec: MessageRecord, sid: str) -> MessageRecord:
        self._messages.setdefault(sid, {})[rec.id] = rec
        self._order.setdefault(sid, []).append(rec.id)
        return rec

    # -------------------------------------------------- history snapshot
    def _apply_history(self, sid: str, history: list[dict[str, Any]]) -> None:
        """Replace the session's message map with the (authoritative) history.

        Live records created before the load are superseded: any volatile text
        they accumulated is re-covered by the snapshot or repaired by the
        step-finish reconciliation.
        """
        bucket: dict[str, MessageRecord] = {}
        order: list[str] = []
        for raw in history:
            bucket[raw.get("id", "")] = normalize_raw(raw)
            order.append(raw.get("id", ""))
        self._messages[sid] = bucket
        self._order[sid] = order
        # authoritative snapshot: the memo may predate a missed event window
        for mid in order:
            _ = self._rec_fp.pop(mid, None)
            _ = self._rec_plain.pop(mid, None)

    def _prepend_history(self, sid: str, page: list[dict[str, Any]]) -> int:
        """Merge an OLDER page (server order: newest first) under the head of
        the loaded window. Existing records win on id collision: a racing
        cursor can only overlap, never regress a live or snapshot record."""
        bucket = self._messages.setdefault(sid, {})
        order = self._order.setdefault(sid, [])
        fresh = [raw for raw in reversed(page) if raw.get("id", "") not in bucket]
        for raw in fresh:
            rec = normalize_raw(raw)
            bucket[rec.id] = rec
        order[:0] = [raw.get("id", "") for raw in fresh]
        return len(fresh)

    @staticmethod
    def _snapshot_kind_counts(history: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
        """How many text/reasoning parts each history message already persisted."""
        counts: dict[str, dict[str, int]] = {}
        for raw in history:
            if raw.get("type") != "assistant":
                continue
            per = counts.setdefault(raw.get("id", ""), {"text": 0, "reasoning": 0})
            for item in raw.get("content", []) or []:
                kind = item.get("type")
                if kind in ("text", "reasoning"):
                    per[kind] += 1
        return counts

    # ------------------------------------------------------- live events
    def _on_step_started(self, sid: str, data: dict[str, Any], _event: dict[str, Any]) -> None:
        mid = data.get("assistantMessageID")
        if not mid:
            return
        rec = self._ensure_assistant(sid, mid)
        rec.agent = rec.agent or data.get("agent")
        rec.model = data.get("model") or rec.model
        rec.streaming = True
        self.messageChanged.emit(sid, mid)

    def _on_step_streamed(self, sid: str, data: dict[str, Any], _event: dict[str, Any]) -> None:
        mid = data.get("assistantMessageID")
        if mid:
            self.messageChanged.emit(sid, mid)

    def _on_step_ended(self, sid: str, data: dict[str, Any], _event: dict[str, Any]) -> None:
        mid = data.get("assistantMessageID")
        rec = self._record(sid, mid or "")
        if rec is None or not mid:
            return
        rec.streaming = False
        rec.finish = data.get("finish") or rec.finish
        rec.cost = data.get("cost", rec.cost)
        rec.tokens = data.get("tokens") or rec.tokens
        if data.get("error"):
            rec.error = data["error"]
        if data.get("files"):
            rec.files = data["files"]
        # Reconcile with the authoritative message: volatile deltas may have
        # been lost or duplicated - the stored message is ground truth.
        try:
            authoritative = self._client.get_message(sid, mid)
            if authoritative.get("id") == mid:
                merged = normalize_raw(authoritative)
                merged.order = rec.order
                self._messages.setdefault(sid, {})[mid] = merged
        except Exception as exc:
            self.storeError.emit(f"reconcile failed for {sid}/{mid}: {exc}")
        self.messageChanged.emit(sid, mid)

    def _ensure_tool_segment(
        self,
        sid: str,
        mid: str | None,
        data: dict[str, Any],
    ) -> ContentSegment | None:
        if not mid:
            return None
        rec = self._ensure_assistant(sid, mid)
        seg = rec.ensure_segment(
            "tool", seg_key_tool(data.get("id") or ""), tool_id=data.get("id") or ""
        )
        if seg.status in ("completed", "error"):
            return seg  # late/replayed event: do not resurrect a finished tool block
        seg.status = "running"
        rec.streaming = True
        return seg

    def _on_tool_input_started(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        seg = self._ensure_tool_segment(sid, data.get("assistantMessageID"), data)
        if seg is not None and data.get("name"):
            seg.tool_name = data["name"]
        self.messageChanged.emit(sid, data.get("assistantMessageID") or "")

    def _on_tool_input_delta(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        seg = self._ensure_tool_segment(sid, data.get("assistantMessageID"), data)
        if seg is not None:
            seg.input_raw += str(data.get("delta", data.get("text", "")))
        self.messageChanged.emit(sid, data.get("assistantMessageID") or "")

    def _on_tool_input_ended(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        seg = self._ensure_tool_segment(sid, data.get("assistantMessageID"), data)
        if seg is not None:
            seg.input_raw = data.get("text", "") or seg.input_raw
            try:
                parsed = json.loads(seg.input_raw) if seg.input_raw else None
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                seg.input = parsed
        self.messageChanged.emit(sid, data.get("assistantMessageID") or "")

    def _on_tool_called(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        seg = self._ensure_tool_segment(sid, data.get("assistantMessageID"), data)
        if seg is not None:
            seg.input = data.get("input") or seg.input
            seg.executed = data.get("executed")
        self.messageChanged.emit(sid, data.get("assistantMessageID") or "")

    def _on_tool_progress(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        mid = data.get("assistantMessageID")
        rec = self._record(sid, mid or "")
        seg = rec.segment(seg_key_tool(data.get("id", ""))) if rec else None
        if seg is not None:
            seg.meta.update(data.get("metadata") or {})
        self.messageChanged.emit(sid, mid or "")

    def _make_tool_result(self, status: str):
        def handle(sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
            mid = data.get("assistantMessageID")
            if not mid:
                return
            rec = self._ensure_assistant(sid, mid)
            seg = rec.ensure_segment(
                "tool", seg_key_tool(data.get("id") or ""), tool_id=data.get("id") or ""
            )
            seg.status = status
            seg.output_items = data.get("content") or seg.output_items
            seg.meta.update(data.get("metadata") or {})
            if "executed" in data:
                seg.executed = data["executed"]
            err = data.get("error")
            if isinstance(err, dict):
                seg.error = err.get("message") or str(err)
            elif err:
                seg.error = str(err)
            self.messageChanged.emit(sid, mid)

        return handle

    def _on_inbox_enqueued(self, sid: str, data: dict[str, Any], event: dict[str, Any]) -> None:
        item = data.get("item") or {}
        if item.get("type") != "user":
            return
        payload = item.get("payload") or {}
        mid = data.get("inboxID") or payload.get("id") or ""
        if not mid or self._record(sid, mid):
            return
        rec = MessageRecord(
            id=mid,
            type="user",
            order=float(event.get("created") or now_ms()),
            text=payload.get("text", "") or "",
            pending=True,
        )
        for kind in ("files", "agents", "skills"):
            if payload.get(kind):
                rec.attachments[kind] = payload[kind]
        _ = self._add_record(rec, sid)
        self.messageChanged.emit(sid, mid)

    def _on_inbox_cancelled(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        mid = data.get("inboxID")
        rec = self._record(sid, mid or "")
        if rec is not None and rec.pending:
            self._drop_record(sid, mid or "")

    def _on_execution_started(self, sid: str, _data: dict[str, Any], _e: dict[str, Any]) -> None:
        self._running.add(sid)
        self._update_agent_state(sid)

    def _on_execution_finished(self, sid: str, _data: dict[str, Any], _e: dict[str, Any]) -> None:
        self._running.discard(sid)
        for rec in self._messages.get(sid, {}).values():
            if rec.streaming and rec.type == "assistant":
                rec.streaming = False  # stream is over; finished messages were reconciled
                # the sweep names no message id - and the mapper reads the
                # streaming bit (fold decisions, meta), so both memos of every
                # swept record must go
                _ = self._rec_fp.pop(rec.id, None)
                _ = self._rec_plain.pop(rec.id, None)
        self._update_agent_state(sid)
        self.sessionListChanged.emit()

    def _on_permission_asked(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        if not data.get("id"):
            return
        self._permissions.setdefault(sid, {})[data["id"]] = data
        self.permissionAsked.emit(data)
        self._update_agent_state(sid)

    def _on_permission_replied(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        rid = data.get("id") or data.get("requestID") or ""
        if self._permissions.get(sid, {}).pop(rid, None) is not None:
            self.permissionResolved.emit(sid, rid)
        self._update_agent_state(sid)

    def _on_form_created(self, _sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        # sid arrives empty here for form.created (payload nests under "form");
        # _process resolved the real one via _event_session_id for routing,
        # but re-derive defensively for the state mutation below.
        form = data.get("form") or {}
        sid = str(form.get("sessionID") or "")
        fid = str(form.get("id") or "")
        if not fid or not sid:
            return
        self._forms.setdefault(sid, {})[fid] = form
        self.formAsked.emit(form)
        self._update_agent_state(sid)

    def _on_form_resolved(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        fid = str(data.get("id") or "")
        if fid and self._forms.get(sid, {}).pop(fid, None) is not None:
            self.formResolved.emit(sid, fid)
        self._update_agent_state(sid)

    def _on_sessions_dirty(self, *_args: Any) -> None:
        self._session_cache = None
        self.sessionListChanged.emit()
        self._child_list_cache.clear()
        self._child_raw_cache.clear()
        self._child_card_cache.clear()
        self._child_tool_fp.clear()
        self._segment_cards.clear()

    def _on_usage_updated(self, sid: str, data: dict[str, Any], _e: dict[str, Any]) -> None:
        # CAREFUL: ``session.usage.updated`` carries *session-cumulative*
        # totals (verified live: input/output/cache are summed across every
        # LLM call; one busy session reported 64M cache-read against a 262k
        # window). Folding it into a message record wrecked the context
        # meter - keep it strictly session-level. Per-message tokens arrive
        # via ``session.step.ended`` / history instead.
        usage: dict[str, Any] = {}
        if data.get("cost") is not None:
            usage["cost"] = data["cost"]
        if isinstance(data.get("tokens"), dict):
            usage["tokens"] = copy.deepcopy(data["tokens"])
        if not usage:
            return
        self._session_usage[sid] = {**self._session_usage.get(sid, {}), **usage}
        self.usageUpdated.emit(sid)

    # --------------------------------------------------------- state misc
    def _seed_agent_state(self, sid: str) -> None:
        with contextlib.suppress(Exception):
            self._running = self._client.active_sessions()
        self._update_agent_state(sid)

    def _update_agent_state(self, sid: str) -> None:
        if self._permissions.get(sid):
            state = AgentState.WAITING_PERMISSION
        elif self._forms.get(sid):
            state = AgentState.WAITING_FORM
        elif sid in self._running:
            state = AgentState.RUNNING
        else:
            state = AgentState.IDLE
        if self._agent_state.get(sid) != state:
            self._agent_state[sid] = state
            self.agentStateChanged.emit(sid, state.value)

    def _drop_record(self, sid: str, mid: str) -> None:
        if self._messages.get(sid, {}).pop(mid, None) is not None:
            order = self._order.get(sid, [])
            if mid in order:
                order.remove(mid)
            self.messageChanged.emit(sid, mid)

    # -------------------------------------------------- subagent binding
    def _collect_child_cards(
        self,
        parent_sid: str,
        match: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    ) -> dict[str, list[MessageCard]]:
        """Load child (subagent) sessions and map their cards to parent tool blocks.

        ``match(child_info, plain_segment) -> bool`` customizes the binding; by
        default children are tied to task-tool segments in creation order.
        """
        from .cards import build_cards

        children = self._child_list_cache.get(parent_sid)
        if children is None:
            try:
                children = self._client.list_child_sessions(parent_sid, directory=self._directory)
            except Exception:
                return {}
            self._child_list_cache[parent_sid] = children
        task_segments = [
            seg.as_plain()
            for rec in self._messages.get(parent_sid, {}).values()
            for seg in rec.content
            if seg.kind == "tool" and (seg.tool_name or "").lower() in TASK_TOOLS and seg.tool_id
        ]
        result: dict[str, list[MessageCard]] = {}
        used: set[str] = set()
        for child in sorted(children, key=_child_created_ms):
            cid = child.get("id")
            if not cid:
                continue
            # live-streamed children already have records in the store - use
            # them; only never-seen children need a REST history fetch.
            if cid in self._messages:
                messages = self.plain_messages(cid)
                raw = self._child_raw_cache.get(cid)
                if raw is not None:
                    # child became live mid-session: prepend the older REST
                    # snapshot parts the store never saw (append-only merge)
                    known = {m.get("id") for m in messages}
                    messages = [m for m in raw if m.get("id") not in known] + messages
            elif cid in self._child_raw_cache:
                messages = self._child_raw_cache[cid]
            else:
                messages = [normalize_raw(m).as_plain() for m in self._client.list_messages(cid)]
                self._child_raw_cache[cid] = messages
            fp = _messages_fingerprint(messages)
            cached = self._child_card_cache.get(cid)
            if cached is not None and cached[0] == fp:
                cards = cached[1]
            else:
                cards = build_cards(messages)
                self._child_card_cache[cid] = (fp, cards)
            tool_id: str | None = None
            if match is not None:
                for seg in task_segments:
                    if seg["tool_id"] not in used and match(child, seg):
                        tool_id = seg["tool_id"]
                        break
            else:
                for seg in task_segments:
                    if seg["tool_id"] not in used:
                        tool_id = seg["tool_id"]
                        break
            if tool_id is not None:
                used.add(tool_id)
                result[tool_id] = cards
                self._child_tool_fp[tool_id] = fp
        return result
