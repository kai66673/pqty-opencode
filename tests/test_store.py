# pyright: reportPrivateUsage=false
"""Unit tests for the store's anti-race merge, indexing and state machine.

The store is exercised with a fake client; SSE events are pushed through the
same entry point the SSE worker uses (``_on_raw_event``).
"""

import copy
from collections import deque
from typing import Any

import pytest
from fakes import (
    CHILD_HISTORY,
    CHILD_SESSION,
    HISTORY,
    TASK_HISTORY,
    FakeClient,
    FakeFormAPIError,
    ev,
    long_history,
)

from opencode_qt.store import AgentState, OpenCodeSessionStore


@pytest.fixture()
def make_store():
    def _make(client: FakeClient, directory: str | None = "/proj") -> OpenCodeSessionStore:
        store = OpenCodeSessionStore(client, directory=directory)
        client.store = store
        return store

    return _make


def test_history_indexing(make_store):
    store = make_store(FakeClient())
    store.load_session("ses_1")
    messages = store.plain_messages("ses_1")
    assert [m["id"] for m in messages] == ["msg_u1", "msg_a1"]
    assistant = messages[1]
    keys = [c["key"] for c in assistant["content"]]
    assert keys == ["reasoning:o0", "text:o0", "tool:call_9"]


def test_buffered_deltas_do_not_duplicate_snapshot_text(make_store):
    mid = "msg_a1"
    buffered = [
        # delta for text part already fully present in the snapshot -> skip
        ev(
            "evt_1",
            "session.text.delta",
            {"sessionID": "ses_1", "assistantMessageID": mid, "ordinal": 0, "delta": "C"},
        ),
        # duplicate delivery -> dropped by the LRU event-id index
        ev(
            "evt_1",
            "session.text.delta",
            {"sessionID": "ses_1", "assistantMessageID": mid, "ordinal": 0, "delta": "C"},
        ),
        # new part beyond the snapshot -> applied
        ev(
            "evt_2",
            "session.text.delta",
            {"sessionID": "ses_1", "assistantMessageID": mid, "ordinal": 1, "delta": "X"},
        ),
    ]
    store = make_store(FakeClient(during_fetch_events=buffered))
    store.load_session("ses_1")
    assistant = next(m for m in store.plain_messages("ses_1") if m["id"] == mid)
    texts = {c["key"]: c["text"] for c in assistant["content"] if c["kind"] == "text"}
    assert texts == {"text:o0": "AB", "text:o1": "X"}  # 'C' never appended


def test_step_end_reconciles_authoritative_message(make_store):
    reconciled = copy.deepcopy(HISTORY[1])
    reconciled["content"][1]["text"] = "ABCD"  # server truth
    client = FakeClient(message_map={"msg_a1": reconciled})
    store = make_store(client)
    store.load_session("ses_1")
    store._on_raw_event(
        ev(
            "evt_9",
            "session.step.ended",
            {
                "sessionID": "ses_1",
                "assistantMessageID": "msg_a1",
                "finish": "stop",
                "cost": 0.0,
                "tokens": {
                    "input": 0,
                    "output": 0,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
            },
        )
    )
    assistant = next(m for m in store.plain_messages("ses_1") if m["id"] == "msg_a1")
    text = next(c for c in assistant["content"] if c["key"] == "text:o0")
    assert text["text"] == "ABCD"  # replaced, not appended
    assert assistant["finish"] == "stop"


def test_tool_lifecycle_streaming_to_completed(make_store):
    store = make_store(FakeClient())
    base = {"sessionID": "ses_2", "assistantMessageID": "msg_new", "id": "call_1"}
    store._on_raw_event(
        ev(
            "e1",
            "session.step.started",
            {**base, "agent": "build", "model": {"providerID": "p", "id": "m"}, "started": 1},
        )
    )
    store._on_raw_event(ev("e2", "session.tool.input.started", {**base, "name": "bash"}))
    store._on_raw_event(ev("e3", "session.tool.input.ended", {**base, "text": '{"command": "ls"}'}))
    store._on_raw_event(
        ev(
            "e4",
            "session.tool.success",
            {
                **base,
                "content": [{"type": "text", "text": "out!"}],
                "executed": True,
                "metadata": {},
            },
        )
    )
    messages = store.plain_messages("ses_2")
    tool = next(c for c in messages[0]["content"] if c["kind"] == "tool")
    assert tool["tool_name"] == "bash"
    assert tool["status"] == "completed"
    assert tool["input"] == {"command": "ls"}
    assert tool["output"] == "out!"


def test_agent_state_machine_and_permissions(make_store):
    perm = {
        "id": "per_1",
        "sessionID": "ses_3",
        "action": "bash",
        "resources": ["ls"],
        "metadata": {},
        "message": "run ls?",
    }
    store = make_store(FakeClient(permissions=[perm]))
    store.load_session("ses_3")
    assert store.agent_state("ses_3") == AgentState.WAITING_PERMISSION
    assert [p["id"] for p in store.pending_permissions("ses_3")] == ["per_1"]
    # history load must not have happened *without* fetching permissions:
    store._on_raw_event(ev("e5", "session.execution.started", {"sessionID": "ses_3"}))
    assert store.agent_state("ses_3") == AgentState.WAITING_PERMISSION
    store._on_raw_event(
        ev("e6", "permission.replied", {"sessionID": "ses_3", "id": "per_1", "decision": "once"})
    )
    assert store.agent_state("ses_3") == AgentState.RUNNING
    store._on_raw_event(ev("e7", "session.execution.succeeded", {"sessionID": "ses_3"}))
    assert store.agent_state("ses_3") == AgentState.IDLE


def test_live_turn_folds_only_at_execution_end(make_store):
    """Live-turn flicker (user report): while the session executes, the giant
    tail turn must never flip its mapper fold between messages - the "all
    completed, nothing streaming" gap is NOT the turn ending. The C20 fold
    arrives exactly once, when the execution is really over."""
    giant = {
        "id": "msg_a1",
        "type": "assistant",
        "agent": "build",
        "finish": "stop",  # the messages are TRULY finished: turn_live is the only guard
        "time": {"created": 20, "completed": 40},
        "content": [
            {
                "type": "tool",
                "id": f"call_{i}",
                "name": "bash",
                "executed": True,
                "state": {
                    "status": "completed",
                    "input": {"command": f"ls {i}"},
                    "content": [],
                    "metadata": {},
                },
            }
            for i in range(6)
        ],
    }
    client = FakeClient(
        history=[
            {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
            giant,
        ]
    )
    store = make_store(client)
    store.load_session("ses_1")
    assert store.build_cards("ses_1")[-1].collapsed, "C20 baseline: idle giant turn folds"

    store._on_raw_event(ev("e1", "session.execution.started", {"sessionID": "ses_1"}))
    assert not store.build_cards("ses_1")[-1].collapsed, "running session never pre-folds the tail"
    store._on_raw_event(
        ev("e2", "session.step.started", {"sessionID": "ses_1", "assistantMessageID": "msg_a2"})
    )
    store._on_raw_event(
        ev("e3", "session.step.ended", {"sessionID": "ses_1", "assistantMessageID": "msg_a2"})
    )
    assert not store.build_cards("ses_1")[-1].collapsed, "gap after the second message: still open"
    store._on_raw_event(ev("e4", "session.execution.succeeded", {"sessionID": "ses_1"}))
    assert store.agent_state("ses_1") is AgentState.IDLE
    assert store.build_cards("ses_1")[-1].collapsed, "the fold arrives exactly once, at the end"


def test_inbox_user_message_shows_as_pending(make_store):
    store = make_store(FakeClient())
    store._on_raw_event(
        ev(
            "e1",
            "session.inbox.enqueued",
            {
                "sessionID": "ses_4",
                "inboxID": "msg_u9",
                "item": {"type": "user", "payload": {"text": "later?"}},
            },
            created=99,
        )
    )
    messages = store.plain_messages("ses_4")
    assert messages and messages[-1]["text"] == "later?" and messages[-1]["pending"]


def test_duplicate_event_ids_are_dropped(make_store):
    store = make_store(FakeClient())
    event = ev(
        "dup_1",
        "session.text.delta",
        {"sessionID": "ses_5", "assistantMessageID": "msg_x", "ordinal": 0, "delta": "Z"},
    )
    store._on_raw_event(copy.deepcopy(event))
    store._on_raw_event(copy.deepcopy(event))
    text = store.plain_messages("ses_5")[0]["content"][0]
    assert text["text"] == "Z"


def test_subagent_card_caches(make_store):
    client = FakeClient(
        history=TASK_HISTORY,
        child_sessions={"ses_1": [CHILD_SESSION]},
        child_histories={"ses_c1": CHILD_HISTORY},
    )
    store = make_store(client)
    store.load_session("ses_1")

    def subagent_blocks(cards):
        return [b for card in cards for b in card.blocks if b.kind.value == "subagent"]

    cards1 = store.build_cards("ses_1", include_children=True)
    subs1 = subagent_blocks(cards1)
    assert subs1 and subs1[0].children, "child cards must nest under the task tool"
    assert client.message_calls.get("ses_c1") == 1 and client.child_calls.get("ses_1") == 1

    cards2 = store.build_cards("ses_1", include_children=True)
    subs2 = subagent_blocks(cards2)
    assert [b.text for b in subs2[0].children] == [b.text for b in subs1[0].children]
    # raw-history + child-list caches: no new REST calls
    assert client.message_calls.get("ses_c1") == 1
    assert client.child_calls.get("ses_1") == 1

    # child starts streaming live -> local records merge with the snapshot,
    # still without re-fetching over REST
    store._on_raw_event(
        ev(
            "e7",
            "session.step.started",
            {
                "sessionID": "ses_c1",
                "agent": "explore",
                "assistantMessageID": "msg_c2",
                "model": {},
            },
        )
    )
    store._on_raw_event(
        ev(
            "e8",
            "session.text.delta",
            {"sessionID": "ses_c1", "assistantMessageID": "msg_c2", "ordinal": 0, "delta": "live!"},
        )
    )
    cards3 = store.build_cards("ses_1", include_children=True)
    texts = [b.text for b in subagent_blocks(cards3)[0].children]
    assert any("child says hi" in x for x in texts)
    assert any("live!" in x for x in texts)
    assert client.message_calls.get("ses_c1") == 1

    # a session-list dirty event invalidates the caches
    store._on_raw_event(ev("e9", "session.deleted", {"info": {"id": "ses_other"}}))
    store.build_cards("ses_1", include_children=True)
    assert client.child_calls.get("ses_1") == 2


def test_session_directory_and_adopt(make_store) -> None:
    store = make_store(FakeClient())
    assert store.session_directory("ses_1") is None  # no cache yet
    store.adopt_session_list(
        [
            {"id": "ses_1", "location": {"directory": "/work/x"}},
            {"id": "ses_9"},
        ]
    )
    assert store.session_directory("ses_1") == "/work/x"
    assert store.session_directory("ses_9") is None
    assert store.session_directory("missing") is None


def test_context_stats(make_store):
    store = make_store(FakeClient())
    store.load_session("ses_1")
    stats = store.context_stats("ses_1")
    assert stats is not None
    assert stats["used"] == 120 + 500 + 20  # input + cache read + cache write
    assert stats["limit"] == 100000
    assert stats["model"] == "fake-model"
    assert stats["reasoning"] == 10 and stats["cost"] == 0.02
    # session-cumulative usage must NOT fold into per-message context stats:
    # `session.usage.updated` totals every LLM call, so stamping it onto the
    # last record produced the "ctx 64M" nonsense against a 262k window.
    store._on_raw_event(
        ev(
            "u1",
            "session.usage.updated",
            {
                "sessionID": "ses_1",
                "cost": 0.5,
                "tokens": {
                    "input": 40000,
                    "output": 900,
                    "reasoning": 100,
                    "cache": {"read": 60000, "write": 0},
                },
            },
        )
    )
    stats2 = store.context_stats("ses_1")
    assert stats2 is not None and stats2["used"] == 640 and stats2["limit"] == 100000
    cum = store.session_usage("ses_1")
    assert cum is not None and cum["cost"] == 0.5
    assert cum["tokens"]["input"] == 40000
    assert cum["tokens"]["cache"]["read"] == 60000
    assert store.session_usage("ses_none") is None
    assert store.context_stats("ses_none") is None


# ---------------------------------------------------------------- forms (C21)
FORM = {
    "id": "frm_1",
    "sessionID": "ses_3",
    "title": "Questions",
    "metadata": {"kind": "question", "tool": {"messageID": "msg_a1", "id": "call_1"}},
    "fields": [
        {
            "key": "q0",
            "title": "P3",
            "description": "Pick?",
            "type": "string",
            "options": [{"value": "Alpha", "label": "Alpha"}, {"value": "Beta", "label": "Beta"}],
            "custom": True,
        },
        {
            "key": "q1",
            "type": "multiselect",
            "options": [{"value": "X", "label": "X"}, {"value": "Y", "label": "Y"}],
            "custom": True,
        },
    ],
}


def test_form_lifecycle_and_waiting_form_state(make_store):
    client = FakeClient(active=["ses_3"])
    store = make_store(client)
    store.load_session("ses_3")
    assert store.agent_state("ses_3") == AgentState.RUNNING
    # CAREFUL regression: form.created carries NO data.sessionID - the whole
    # payload nests under data.form (verified live v2.6.4). Routing must cope.
    store._on_raw_event(ev("f1", "form.created", {"form": dict(FORM)}))
    assert [f["id"] for f in store.pending_forms("ses_3")] == ["frm_1"]
    assert store.agent_state("ses_3") == AgentState.WAITING_FORM
    # optimistic reply resolves immediately; the SSE echo must stay harmless
    store.reply_form("ses_3", "frm_1", {"q0": "Beta", "q1": ["X", "Y"]})
    assert client.form_replies == [("ses_3", "frm_1", {"q0": "Beta", "q1": ["X", "Y"]})]
    assert not store.pending_forms("ses_3")
    assert store.agent_state("ses_3") == AgentState.RUNNING
    store._on_raw_event(
        ev("f2", "form.replied", {"id": "frm_1", "sessionID": "ses_3", "answer": {"q0": "Beta"}})
    )
    assert store.agent_state("ses_3") == AgentState.RUNNING
    # external cancel (agent gave up) clears too
    store._on_raw_event(ev("f3", "form.created", {"form": dict(FORM)}))
    store._on_raw_event(ev("f4", "form.cancelled", {"id": "frm_1", "sessionID": "ses_3"}))
    assert not store.pending_forms("ses_3")


def test_pending_forms_refetched_on_history_load(make_store):
    store = make_store(FakeClient(forms=[dict(FORM)]))
    asked: list[dict[str, Any]] = []
    _ = store.formAsked.connect(asked.append)
    store.load_session("ses_3")
    assert [f["id"] for f in store.pending_forms("ses_3")] == ["frm_1"]
    assert asked and asked[0]["title"] == "Questions"
    assert store.agent_state("ses_3") == AgentState.WAITING_FORM


def test_event_session_id_handles_nested_form_payload():
    nested = {"type": "form.created", "data": {"form": {"sessionID": "ses_x"}}}
    plain = {"type": "form.replied", "data": {"sessionID": "ses_y", "id": "frm_1"}}
    empty = {"type": "server.connected", "data": {}}
    assert OpenCodeSessionStore._event_session_id(nested) == "ses_x"
    assert OpenCodeSessionStore._event_session_id(plain) == "ses_y"
    assert OpenCodeSessionStore._event_session_id(empty) == ""


# ------------------------------------------------- multi-client form races (C22)
def test_reply_form_conflict_means_resolved_elsewhere(make_store):
    """Another client answered first: 409 FormAlreadySettledError is not a
    user error - drop the form locally, report False, no exception."""
    client = FakeClient(forms=[dict(FORM)])
    client.form_reply_errors = [FakeFormAPIError(409, "FormAlreadySettledError")]
    store = make_store(client)
    store.load_session("ses_3")
    resolved: list[tuple[str, str]] = []

    def on_resolved(sid: str, fid: str) -> None:
        resolved.append((sid, fid))

    _ = store.formResolved.connect(on_resolved)
    assert store.reply_form("ses_3", "frm_1", {"q0": "Alpha"}) is False
    assert store.pending_forms("ses_3") == []
    assert resolved == [("ses_3", "frm_1")]
    assert store.agent_state("ses_3") != AgentState.WAITING_FORM


def test_reply_form_gone_404_is_dropped_too(make_store):
    client = FakeClient(forms=[dict(FORM)])
    client.form_reply_errors = [FakeFormAPIError(404, "FormNotFoundError")]
    store = make_store(client)
    store.load_session("ses_3")
    assert store.reply_form("ses_3", "frm_1", {"q0": "Alpha"}) is False
    assert store.pending_forms("ses_3") == []


def test_reply_form_transport_error_keeps_form_pending(make_store):
    """A transport/400 failure is NOT a settlement: the user may retry."""
    client = FakeClient(forms=[dict(FORM)])
    client.form_reply_errors = [ConnectionError("server gone away")]
    store = make_store(client)
    store.load_session("ses_3")
    with pytest.raises(ConnectionError):
        store.reply_form("ses_3", "frm_1", {"q0": "Alpha"})
    assert [f["id"] for f in store.pending_forms("ses_3")] == ["frm_1"]


def test_load_prunes_forms_answered_while_stream_blind(make_store):
    """Two-client reality: the server's pending list is authoritative on
    (re)load - a form we still carry (because SSE was down when the other
    client answered) must be pruned, while a form created INSIDE the buffered
    events survives even if the snapshot predates it (create/prune race)."""
    client = FakeClient()  # server says: nothing pending
    store = make_store(client)
    store._forms.setdefault("ses_3", {})["frm_stale"] = {"id": "frm_stale"}
    store._buffer["ses_3"] = deque(
        [ev("b1", "form.created", {"form": {"id": "frm_new", "sessionID": "ses_3"}})]
    )
    store.load_session("ses_3")
    ids = {f["id"] for f in store.pending_forms("ses_3")}
    assert ids == {"frm_new"}, "stale form pruned, buffered creation protected"


# ------------------------------------------------------------ B9: rename/delete
def test_rename_and_delete_refresh_the_cache_and_signal(make_store) -> None:
    client = FakeClient()
    store = make_store(client)
    store.load_session("ses_1")  # also seeds the session list cache
    assert {s["id"] for s in store.refresh_session_list()} == {"ses_1", "ses_9"}

    dirtied: list[bool] = []
    store.sessionListChanged.connect(lambda: dirtied.append(True))

    store.rename_session("ses_9", "renamed!")
    assert dirtied == [True], "rename must invalidate + announce (SSE may be absent)"
    ids = {s["id"]: s for s in store.refresh_session_list()}  # refetch (cache was cleared)
    assert ids["ses_9"]["title"] == "renamed!", "the fake client models the PATCH"
    assert client.renames == [("ses_9", "renamed!")]

    store.delete_session("ses_1")
    assert dirtied == [True, True]
    assert {s["id"] for s in store.refresh_session_list()} == {"ses_9"}
    assert client.deletions == ["ses_1"]


def test_delete_purges_in_memory_session_state(make_store) -> None:
    client = FakeClient()
    store = make_store(client)
    store.load_session("ses_1")
    assert store.plain_messages("ses_1") != []
    store._on_raw_event(ev("e1", "session.execution.started", {"sessionID": "ses_1"}))
    assert store.agent_state("ses_1") is AgentState.RUNNING

    store.delete_session("ses_1")
    assert store.plain_messages("ses_1") == [], "records of a dead session are dropped"
    assert store.agent_state("ses_1") is AgentState.IDLE
    assert store.pending_permissions("ses_1") == []


# ------------------------------------------------- lazy history (ROADMAP item 10)
def test_windowed_load_keeps_older_cursor(make_store) -> None:
    store = make_store(FakeClient(history=long_history(250)))
    store.load_session("ses_1")
    msgs = store.plain_messages("ses_1")
    assert len(msgs) == 200, "open loads the tail window, not the walk"
    assert msgs[0]["id"] == "msg_h50" and msgs[-1]["id"] == "msg_h249"
    assert store.has_older("ses_1") is True


def test_small_session_has_no_older_cursor(make_store) -> None:
    store = make_store(FakeClient())
    store.load_session("ses_1")
    assert store.has_older("ses_1") is False, "a window that reaches the start ends the walk"


def test_window_none_walks_the_full_history(make_store) -> None:
    store = make_store(FakeClient(history=long_history(250)))
    store.load_session("ses_1", window=None)
    assert len(store.plain_messages("ses_1")) == 250
    assert store.has_older("ses_1") is False


def test_load_older_walks_back_to_the_session_start(make_store) -> None:
    store = make_store(FakeClient(history=long_history(250)))
    seen: list[tuple[str, int]] = []

    def _rec(sid: str, n: int) -> None:
        seen.append((sid, n))

    _ = store.historyPrepended.connect(_rec)
    store.load_session("ses_1")
    assert store.load_older("ses_1") == 50
    msgs = store.plain_messages("ses_1")
    assert len(msgs) == 250
    assert [m["id"] for m in msgs[:2]] == ["msg_h0", "msg_h1"], "chronological head order"
    assert seen == [("ses_1", 50)]
    assert store.has_older("ses_1") is False
    assert store.load_older("ses_1") == 0, "an exhausted cursor walks no further"


def test_prepend_never_regresses_a_live_record(make_store) -> None:
    store = make_store(FakeClient(history=long_history(250)))
    store.load_session("ses_1")
    # an id from the OLDER page arrives live first (racing cursor overlap):
    # the page record must be skipped, the live record stays where it is
    store._on_raw_event(
        ev(
            "ov1",
            "session.inbox.enqueued",
            {
                "sessionID": "ses_1",
                "inboxID": "msg_h10",
                "item": {"type": "user", "payload": {"text": "LIVE-VERSION"}},
            },
            created=99999,
        )
    )
    assert store.load_older("ses_1") == 49, "existing ids are skipped on prepend"
    order = store._order["ses_1"]
    assert order.count("msg_h10") == 1, "no duplicate id in the display order"
    assert store._messages["ses_1"]["msg_h10"].text == "LIVE-VERSION"
    assert order[-1] == "msg_h10", "the live version keeps the tail spot the event gave it"


def test_older_fetch_error_keeps_the_cursor_for_retry(make_store) -> None:
    client = FakeClient(history=long_history(250))
    store = make_store(client)
    store.load_session("ses_1")
    errors: list[str] = []
    _ = store.storeError.connect(errors.append)
    client.fail_pages = True
    assert store.load_older("ses_1") == 0
    assert any("older history load failed" in e for e in errors)
    assert store.has_older("ses_1"), "cursor kept: scrolling up again can retry"
    client.fail_pages = False
    assert store.load_older("ses_1") == 50, "retry after a transient failure works"


def test_older_page_racing_a_reload_is_dropped(make_store) -> None:
    client = FakeClient(history=long_history(250))
    store = make_store(client)
    store.load_session("ses_1")
    reserved = store.begin_older_fetch("ses_1")
    assert reserved is not None
    cursor, _limit = reserved
    # the session history moved under the in-flight fetch, then was reloaded
    client.history = long_history(300)
    store.load_session("ses_1", force=True)
    stale = [{"id": "msg_OLD", "type": "user", "text": "from the past", "time": {"created": 1}}]
    assert store.apply_older_page("ses_1", cursor, stale, "p0") == 0, "stale cursor -> drop"
    assert all(m["id"] != "msg_OLD" for m in store.plain_messages("ses_1"))
    assert store.load_older("ses_1") == 100, "busy released: fresh cursor fetches fresh page"


def test_begin_older_fetch_is_single_flight(make_store) -> None:
    store = make_store(FakeClient(history=long_history(250)))
    store.load_session("ses_1")
    assert store.begin_older_fetch("ses_1") is not None
    assert store.begin_older_fetch("ses_1") is None, "one page at a time per session"
    assert store.load_older("ses_1") == 0, "the reservation also blocks the sync path"


def test_live_tail_events_survive_an_older_page(make_store) -> None:
    client = FakeClient(history=long_history(250))
    store = make_store(client)
    store.load_session("ses_1")
    reserved = store.begin_older_fetch("ses_1")
    assert reserved is not None
    cursor, limit = reserved
    store._on_raw_event(
        ev(
            "lv1",
            "session.inbox.enqueued",
            {
                "sessionID": "ses_1",
                "inboxID": "msg_live",
                "item": {"type": "user", "payload": {"text": "LIVE-TAIL"}},
            },
            created=99999,
        )
    )
    page, nxt = client.list_messages_page("ses_1", limit=limit, cursor=cursor)
    assert store.apply_older_page("ses_1", cursor, page, nxt) == 50
    order = store._order["ses_1"]
    assert order[0] == "msg_h0", "the page landed at the head"
    assert order[-1] == "msg_live", "the live tail was not pushed around"
    assert len(order) == 251  # 200 window + 1 live + 50 older


def test_delete_session_drops_pagination_state(make_store) -> None:
    store = make_store(FakeClient(history=long_history(250)))
    store.load_session("ses_1")
    assert store.begin_older_fetch("ses_1") is not None  # reserved, never applied
    store.delete_session("ses_1")
    assert store.has_older("ses_1") is False
    assert store.apply_older_page("ses_1", "p200", [{"id": "x", "type": "user"}], None) == 0


def test_prefetched_tail_tuple_threads_the_older_cursor(make_store) -> None:
    # the widget's background path: the 4-tuple carries the cursor straight
    # into the store (a bare 3-tuple stays the legacy full-history shape)
    store = make_store(FakeClient(history=long_history(250)))
    tail = long_history(250)[50:]
    store.load_session("ses_1", prefetched=(tail, [], [], "p50"))
    assert store.is_loaded("ses_1")
    assert store.has_older("ses_1") is True
    assert store.load_older("ses_1") == 50
    legacy = make_store(FakeClient(history=long_history(250)))
    legacy.load_session("ses_1", prefetched=(long_history(250), [], []))
    assert legacy.has_older("ses_1") is False, "3-tuple = full history, no walk pending"


def test_older_page_remaps_only_the_boundary_segment(make_store) -> None:
    """Segment mapper cache (ROADMAP 10 stall fix): an older page must NOT
    re-map the whole loaded window - segments keyed by their leading record
    come back as the SAME card objects, and only the boundary region is
    rebuilt. Object identity here also means stable revisions: no repaint
    storm over rows the user is reading."""
    store = make_store(FakeClient(history=long_history(250)))
    store.load_session("ses_1", window=100)
    first = store.build_cards("ses_1")
    assert [c.id for c in first] == [f"msg_h{i}" for i in range(150, 250)]

    assert store.load_older("ses_1") == 150

    second = store.build_cards("ses_1")
    assert [c.id for c in second] == [f"msg_h{i}" for i in range(250)]
    by_id = {c.id: c for c in first}
    survivors = [c for c in second if c.id in by_id]
    assert len(survivors) == len(first)
    assert all(c is by_id[c.id] for c in survivors), (
        "unchanged segments hand back the very same MessageCard objects"
    )


def test_text_delta_remaps_only_the_touched_record(make_store) -> None:
    """A streaming delta invalidates exactly ONE record's fingerprint: the
    touched turn is re-mapped, every other card survives as the same object -
    the per-record memo is what keeps a live session's flush cheap."""
    hist: list[dict[str, Any]] = [
        {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": [{"type": "text", "text": "one"}],
        },
        *long_history(30),
    ]
    store = make_store(FakeClient(history=hist))
    store.load_session("ses_1")
    first = store.build_cards("ses_1")

    store._on_raw_event(
        ev(
            "e1",
            "session.text.delta",
            {"sessionID": "ses_1", "assistantMessageID": "msg_a1", "ordinal": 5, "delta": "X"},
        )
    )
    second = store.build_cards("ses_1")

    by_id = {c.id: c for c in first}
    touched = next(c for c in second if c.id == "msg_a1")
    assert touched is not by_id["msg_a1"], "the touched segment was re-mapped"
    assert any(b.text == "X" for b in touched.blocks)
    # the segment unit is [msg_u1, msg_a1] (the user leads its turn), so the
    # whole segment re-maps together - but one delta must NOT disturb any
    # card outside it: every other record's memo entry survived the event
    outside = [c for c in second if c.id.startswith("msg_h")]
    assert len(outside) == 30
    assert all(c is by_id[c.id] for c in outside), (
        "the delta event dropped exactly one record from the fingerprint memo"
    )


def test_forced_reload_reseeds_the_fingerprint_memo(make_store) -> None:
    """An authoritative history snapshot can differ from what local events
    reconstructed (a missed SSE window): ``_apply_history`` drops the memo for
    every loaded id, so the segment cache never serves cards mapped from stale
    content."""
    client = FakeClient(history=long_history(50))
    store = make_store(client)
    store.load_session("ses_1")
    first = store.build_cards("ses_1")

    client.history[0]["text"] = "server-side edit"  # same id, new content
    store.load_session("ses_1", force=True)
    second = store.build_cards("ses_1")

    assert second[0] is not first[0]
    assert second[0].blocks[0].text == "server-side edit"


def test_plain_messages_memo_follows_record_mutations(make_store) -> None:
    """The per-record as_plain memo keeps a deep session's flush cheap - and
    its invalidation contract holds: a message event drops exactly the moved
    record's dict, everything else is served as the very same object."""
    hist: list[dict[str, Any]] = [
        {"id": "msg_u1", "type": "user", "text": "go", "time": {"created": 10}},
        {
            "id": "msg_a1",
            "type": "assistant",
            "agent": "build",
            "finish": "stop",
            "time": {"created": 11},
            "content": [{"type": "text", "text": "one"}],
        },
    ]
    store = make_store(FakeClient(history=hist))
    store.load_session("ses_1")
    first = store.plain_messages("ses_1")
    again = store.plain_messages("ses_1")
    assert again[0] is first[0] and again[1] is first[1], "the memo serves same dicts"

    store._on_raw_event(
        ev(
            "e1",
            "session.text.delta",
            {"sessionID": "ses_1", "assistantMessageID": "msg_a1", "ordinal": 7, "delta": "Z"},
        )
    )
    moved = store.plain_messages("ses_1")
    assert moved[0] is first[0], "the untouched record kept its dict"
    assert moved[1] is not first[1], "the delta dropped exactly that record's dict"
    assert any("Z" in (seg.get("text") or "") for seg in moved[1]["content"])
