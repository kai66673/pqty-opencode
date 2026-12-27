# pyright: reportPrivateUsage=false
"""Shared test doubles: a StoreClient fake + canned session history."""

import copy
import time
from collections.abc import Iterator
from typing import Any

from opencode_qt.store import OpenCodeSessionStore


def ev(event_id: str, etype: str, data: dict[str, Any], *, created: int = 1000) -> dict[str, Any]:
    return {
        "id": event_id,
        "type": etype,
        "created": created,
        "location": {"directory": "/proj"},
        "data": data,
    }


HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u1", "type": "user", "text": "hi", "time": {"created": 10}},
    {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "strata", "id": "fake-model"},
        "finish": "stop",
        "cost": 0.02,
        "tokens": {
            "input": 120,
            "output": 30,
            "reasoning": 10,
            "cache": {"read": 500, "write": 20},
        },
        "time": {"created": 20},
        "content": [
            {"type": "reasoning", "text": "R"},
            {"type": "text", "text": "AB"},
            {
                "type": "tool",
                "id": "call_9",
                "name": "bash",
                "executed": True,
                "state": {
                    "status": "completed",
                    "input": {"command": "ls"},
                    "content": [{"type": "text", "text": "file"}],
                    "metadata": {},
                },
            },
        ],
    },
]


TASK_HISTORY: list[dict[str, Any]] = [
    {"id": "msg_u2", "type": "user", "text": "delegate please", "time": {"created": 30}},
    {
        "id": "msg_a9",
        "type": "assistant",
        "agent": "build",
        "finish": "stop",
        "time": {"created": 40},
        "content": [
            {
                "type": "tool",
                "id": "call_t1",
                "name": "task",
                "executed": True,
                "state": {
                    "status": "completed",
                    "input": {"prompt": "search"},
                    "content": [{"type": "text", "text": "done"}],
                    "metadata": {},
                },
            },
        ],
    },
]

CHILD_SESSION: dict[str, Any] = {"id": "ses_c1", "title": "sub", "time": {"created": 35}}

CHILD_HISTORY: list[dict[str, Any]] = [
    {
        "id": "msg_c1",
        "type": "assistant",
        "agent": "explore",
        "finish": "stop",
        "time": {"created": 36},
        "content": [{"type": "text", "text": "child says hi"}],
    },
]


class FakeFormAPIError(RuntimeError):
    """Mimics OpenCodeAPIError for form replies (status_code drives the
    store's settled-elsewhere path)."""

    status_code: int
    tag: str

    def __init__(self, status_code: int, tag: str):
        super().__init__(f"HTTP {status_code} {tag}")
        self.status_code = status_code
        self.tag = tag


class FakeClient:
    def __init__(
        self,
        history=None,
        message_map=None,
        permissions=(),
        forms=(),
        active=(),
        during_fetch_events=(),
        child_sessions=None,
        child_histories=None,
        fetch_delay=0.0,
        sessions=None,
    ):
        self.history: list[dict[str, Any]] = copy.deepcopy(
            history if history is not None else HISTORY
        )
        self.child_sessions: dict[str, list[dict[str, Any]]] = copy.deepcopy(child_sessions or {})
        self.child_histories: dict[str, list[dict[str, Any]]] = copy.deepcopy(child_histories or {})
        #: recorded interactions for widget tests
        self.prompts: list[tuple[str, str, dict[str, Any]]] = []
        self.interrupts: list[tuple[str, bool]] = []
        self.replies: list[tuple[str, str, str]] = []
        self.created: list[dict[str, Any]] = []
        self.fail_prompt: bool = False  # set True to make prompt POST explode
        #: mutable session rows (the V2 list); seeded, deletable, renameable
        _now_ms = int(time.time() * 1000)
        self.sessions: list[dict[str, Any]] = copy.deepcopy(
            sessions
            if sessions is not None
            else [
                # ses_1 is the *most recently active* row: the default demo
                # ordering (activity desc) must surface it first
                {
                    "id": "ses_1",
                    "title": "one",
                    # server sends the working folder per session (location)
                    "location": {"directory": "/proj"},
                    "time": {"created": _now_ms - 7_200_000, "updated": _now_ms - 3_600_000},
                },
                {
                    "id": "ses_9",
                    "title": "nine",
                    "time": {"created": _now_ms - 200_000_000, "updated": _now_ms - 90_000_000},
                },
            ]
        )
        self.renames: list[tuple[str, str]] = []
        self.model_sets: list[tuple[str, str, str]] = []
        self.deletions: list[str] = []
        #: per-session REST call counters (cache-effectiveness tests)
        self.message_calls: dict[str, int] = {}
        self.fetch_delay: float = fetch_delay
        #: when True, paged fetches explode (older-page retry tests)
        self.fail_pages: bool = False
        self.child_calls: dict[str, int] = {}
        self.message_map: dict[str, dict[str, Any]] = dict(message_map or {})
        self.permissions: list[dict[str, Any]] = list(permissions)
        self.forms: list[dict[str, Any]] = list(forms)
        self.form_replies: list[tuple[str, str, dict[str, Any]]] = []
        self.form_reply_errors: list[Exception] = []
        self.active: set[str] = set(active)
        self.store: OpenCodeSessionStore | None = None
        self.during_fetch_events: list[dict[str, Any]] = list(during_fetch_events)

    # -- store-facing surface (duck-typed OpenCodeClient) --------------------
    def list_messages(self, sid: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.message_calls[sid] = self.message_calls.get(sid, 0) + 1
        if self.fetch_delay:  # stay inside the async-load window on purpose
            time.sleep(self.fetch_delay)
        if sid in self.child_histories:
            return copy.deepcopy(self.child_histories[sid])
        result = copy.deepcopy(self.history)
        if self.store is not None:
            for event in self.during_fetch_events:
                self.store._on_raw_event(copy.deepcopy(event))
        return result

    def list_messages_page(
        self,
        sid: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
        order: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Paging mirror of V2 (lazy history, item 10): pages are newest
        first, ``cursor.next`` walks further BACK; a ``p<hi>`` cursor is the
        exclusive upper bound into the chronological list (order is fixed by
        the first request, so ``order``+``cursor`` never mix - the fake just
        ignores a stray order with a cursor like the server effectively does).
        """
        self.message_calls[sid] = self.message_calls.get(sid, 0) + 1
        if self.fail_pages:
            raise RuntimeError("page fetch boom")
        full = self.child_histories.get(sid, self.history)
        hi = int(cursor[1:]) if cursor else len(full)
        lo = max(0, hi - limit)
        page = list(reversed(full[lo:hi]))
        return copy.deepcopy(page), f"p{lo}" if lo > 0 else None

    def list_messages_tail(
        self, sid: str, *, limit: int = 200
    ) -> tuple[list[dict[str, Any]], str | None]:
        self.message_calls[sid] = self.message_calls.get(sid, 0) + 1
        if self.fetch_delay:  # stay inside the async-load window on purpose
            time.sleep(self.fetch_delay)
        full = self.child_histories.get(sid, self.history)
        hi, lo = len(full), max(0, len(full) - limit)
        if self.store is not None and sid not in self.child_histories:
            for event in self.during_fetch_events:
                self.store._on_raw_event(copy.deepcopy(event))
        return copy.deepcopy(full[lo:hi]), f"p{lo}" if lo > 0 else None

    def get_message(self, sid: str, mid: str) -> dict[str, Any]:
        return copy.deepcopy(self.message_map.get(mid, {}))

    def list_permissions(self, sid: str) -> list[dict[str, Any]]:
        return list(self.permissions)

    def list_forms(self, sid: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self.forms)

    def reply_form(self, sid: str, form_id: str, answer: dict[str, Any]) -> None:
        self.form_replies.append((sid, form_id, answer))
        if self.form_reply_errors:
            raise self.form_reply_errors.pop(0)

    def list_models(self) -> list[dict[str, Any]]:
        return [{"id": "fake-model", "modelID": "fake-model", "limit": {"context": 100000}}]

    def active_sessions(self) -> set[str]:
        return set(self.active)

    def list_child_sessions(self, sid: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.child_calls[sid] = self.child_calls.get(sid, 0) + 1
        return copy.deepcopy(self.child_sessions.get(sid, []))

    def iter_sessions(self, **kwargs: Any) -> Iterator[dict[str, Any]]:
        return iter(copy.deepcopy(self.sessions))

    # recorded interactions for the interactive widget tests
    def prompt(self, _sid: str, text: str, **kwargs: Any) -> dict[str, Any]:
        if self.fail_prompt:
            raise RuntimeError("prompt boom")
        self.prompts.append((_sid, text, kwargs))
        return {"id": kwargs.get("message_id") or "msg_fake", "sessionID": _sid, "text": text}

    def interrupt(self, sid: str, *, resume: bool = False) -> dict[str, Any]:
        self.interrupts.append((sid, resume))
        return {"interrupted": True}

    def create_session(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        info = {"id": f"ses_new{len(self.created)}", "title": kwargs.get("title") or ""}
        self.sessions.append(info)
        return info

    def rename_session(self, sid: str, title: str) -> None:
        self.renames.append((sid, title))
        for row in self.sessions:
            if row.get("id") == sid:
                row["title"] = title

    def set_session_model(self, sid: str, provider_id: str, model_id: str) -> None:
        self.model_sets.append((sid, provider_id, model_id))

    def delete_session(self, sid: str) -> None:
        self.deletions.append(sid)
        self.sessions = [row for row in self.sessions if row.get("id") != sid]

    def reply_permission(
        self, sid: str, request_id: str, decision: str, message: str | None = None
    ) -> None:
        self.replies.append((sid, request_id, decision))


def long_history(n: int) -> list[dict[str, Any]]:
    """Plain user-message history of length ``n`` (deterministic ids/text)."""
    return [
        {
            "id": f"msg_h{i}",
            "type": "user",
            "text": f"question number {i}",
            "time": {"created": 1000 + i},
        }
        for i in range(n)
    ]
