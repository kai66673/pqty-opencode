"""Unit tests for the card mapper (Этап 2) using raw-API-shaped fixtures."""

from typing import Any

import pytest

from opencode_qt.cards import CARD_FOLD_UNITS, BlockKind, build_cards, render_cards


def _user(mid: str = "msg_u1", text: str = "hello") -> dict[str, Any]:
    return {"id": mid, "type": "user", "text": text, "time": {"created": 50}}


def _assistant(
    mid: str = "msg_a1", content: list[dict[str, Any]] | None = None, finish: str | None = "stop"
) -> dict[str, Any]:
    return {
        "id": mid,
        "type": "assistant",
        "agent": "build",
        "model": {"providerID": "p", "id": "m"},
        "content": content or [],
        "finish": finish,
        "cost": 0.01,
        "tokens": {"input": 1, "output": 2, "reasoning": 3, "cache": {"read": 0, "write": 0}},
        "time": {"created": 100},
        "snapshot": {"files": ["a.py"]},
    }


def _tool(
    tid: str,
    name: str,
    status: str = "completed",
    input: dict[str, Any] | None = None,
    output: str = "ok",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "type": "tool",
        "id": tid,
        "name": name,
        "executed": True,
        "state": {
            "status": status,
            "input": input or {},
            "content": [{"type": "text", "text": output}],
            "metadata": meta or {},
        },
    }


def test_turn_grouping_and_part_mapping():
    history = [
        _user(),
        _assistant(
            "msg_a1",
            [
                {"type": "reasoning", "text": "thinking..."},
                {"type": "text", "text": "Hello!"},
                _tool("call_1", "edit", input={"path": "a.py", "diff": "--- a\n+++ b\n+print()\n"}),
            ],
        ),
        _assistant("msg_a2", [{"type": "text", "text": "done"}]),
    ]
    cards = build_cards(history)
    assert [c.role for c in cards] == ["user", "assistant"]
    assistant_card = cards[1]
    # consecutive assistant messages merge into one turn card
    assert assistant_card.message_ids == ["msg_a1", "msg_a2"]
    kinds = [b.kind for b in assistant_card.blocks]
    assert kinds == [
        BlockKind.REASONING,
        BlockKind.TEXT,
        BlockKind.DIFF,
        BlockKind.TOOL,
        BlockKind.TEXT,
    ]
    reasoning = assistant_card.blocks[0]
    assert reasoning.collapsed is True
    tool = assistant_card.blocks[3]
    assert tool.status == "completed"
    assert "a.py" in tool.refs["path"]
    diff = assistant_card.blocks[2]
    assert diff.language == "diff" and "+print()" in diff.text
    assert assistant_card.meta["files"] == ["a.py"]


def test_long_tool_output_auto_collapses():
    history = [_assistant("msg_a1", [_tool("call_1", "bash", output="x" * 5000)])]
    card = build_cards(history)[0]
    tool = card.blocks[0]
    assert tool.kind == BlockKind.TOOL and tool.collapsed is True


# ROADMAP B7: shell/edit/read/grep families fold by default even with a tiny
# body; unknown tools keep the old expand-by-default behavior
@pytest.mark.parametrize("name", ["shell", "bash", "read", "grep", "edit", "write", "apply_patch"])
def test_noisy_tools_collapse_by_default(name: str) -> None:
    inp: dict[str, Any] = {"path": "a.py", "command": "ls"}
    if name == "edit":
        inp = {"path": "a.py", "diff": "--- a\n+++ b\n+print()\n"}
    seg = _tool("call_1", name, input=inp, output="tiny")
    history = [_assistant("msg_a1", [seg])]
    blocks = build_cards(history)[0].blocks
    tool = next(b for b in blocks if b.kind is BlockKind.TOOL)
    assert tool.collapsed is True
    if name == "edit":  # the attached diff folds too, so the fold reads as one unit
        diff = next(b for b in blocks if b.kind is BlockKind.DIFF)
        assert diff.collapsed is True


@pytest.mark.parametrize("status,expected", [("running", False), ("completed", True)])
def test_noisy_tool_folds_only_when_finished(status: str, expected: bool) -> None:
    history = [_assistant("msg_a1", [_tool("call_1", "shell", status=status)])]
    tool = build_cards(history)[0].blocks[0]
    assert tool.collapsed is expected


def test_unknown_tool_stays_expanded() -> None:
    history = [_assistant("msg_a1", [_tool("call_1", "web_search", output="tiny result")])]
    tool = build_cards(history)[0].blocks[0]
    assert tool.kind == BlockKind.TOOL and tool.collapsed is False


def test_running_tool_shows_status_and_stays_expanded():
    history = [
        _assistant(
            "msg_a1", [_tool("call_1", "bash", status="running", output="partial")], finish=None
        )
    ]
    card = build_cards(history)[0]
    tool = card.blocks[0]
    assert tool.status == "running" and tool.collapsed is False
    assert card.meta["streaming"] is True


def test_subagent_nesting_under_task_tool():
    parent = [
        _assistant(
            "msg_a1",
            [
                {
                    "type": "tool",
                    "id": "call_task",
                    "name": "task",
                    "executed": True,
                    "state": {
                        "status": "completed",
                        "input": {"subagent_type": "explore", "prompt": "dig"},
                        "content": [{"type": "text", "text": "found"}],
                        "metadata": {},
                    },
                },
            ],
        )
    ]
    child_cards = build_cards(
        [_user("msg_c1", "dig"), _assistant("msg_c2", [{"type": "text", "text": "found!"}])]
    )
    cards = build_cards(parent, children_by_tool={"call_task": child_cards})
    blocks = cards[0].blocks
    subagent = next(b for b in blocks if b.kind == BlockKind.SUBAGENT)
    assert subagent.children, "nested level-2 blocks expected"
    assert any("found!" in c.text for c in subagent.children)
    assert subagent.refs["sessions"] == ["msg_c1", "msg_c2"]  # nested card ids
    # rendered at level 2 (nested blocks appear in the ASCII render)
    rendered = render_cards(cards)
    assert "Subagent" in rendered


def test_render_cards_smoke():
    cards = build_cards([_user()])
    text = render_cards(cards)
    assert "[user]" in text and "hello" in text


# ------------------------------------------------------- attachment chips (5.4)
def test_user_attachment_chips() -> None:
    msg = {
        "id": "msg_ua",
        "type": "user",
        "text": "look at this",
        "time": {"created": 60},
        "files": [
            {"uri": "file:///%20dir/main.py?start=10&end=14", "name": "main.py"},
            {"uri": "data:text/plain;base64,AAA", "name": "diagnostics.txt", "mime": "text/plain"},
        ],
    }
    cards = build_cards([msg])
    chips = [b for b in cards[0].blocks if b.kind == BlockKind.ATTACH]
    assert len(chips) == 2
    first, second = chips
    assert "main.py" in first.title and ":10" in first.title
    assert first.refs == {"path": "main.py", "abs": "/ dir/main.py", "line": 10}
    assert first.clickable is False  # header must not toggle, only the path opens
    assert "diagnostics.txt" in second.title and "text/plain" in second.title
    assert second.refs == {}  # data: source -> not clickable
    # display names still land in meta (existing behaviour)
    assert cards[0].meta["files"] == ["main.py", "diagnostics.txt"]


def test_no_chips_without_attachments() -> None:
    cards = build_cards([_user()])
    assert not [b for b in cards[0].blocks if b.kind == BlockKind.ATTACH]


def test_attachment_change_bumps_revision() -> None:
    from opencode_qt.chat_controller import card_revision

    plain_no = {"id": "m", "type": "user", "text": "t", "attachments": {}}
    plain_with = {
        "id": "m",
        "type": "user",
        "text": "t",
        "attachments": {"files": [{"uri": "file:///a/x.py", "name": "x.py"}]},
    }
    r0 = card_revision(build_cards([plain_no])[0])
    r1 = card_revision(build_cards([plain_with])[0])
    assert r0 != r1


def test_giant_text_blocks_start_collapsed() -> None:
    from opencode_qt.cards import TEXT_COLLAPSE_CHARS

    big = "x " * (TEXT_COLLAPSE_CHARS)  # spaced words: wraps like prose
    msg = {
        "id": "msg_a",
        "type": "assistant",
        "agent": "b",
        "model": {"providerID": "p", "id": "m"},
        "finish": "stop",
        "time": {"created": 1},
        "content": [
            {"type": "text", "text": big, "status": "completed"},
            {"type": "text", "text": "short one", "status": "completed"},
        ],
    }
    cards = build_cards([msg])
    texts = [b for b in cards[0].blocks if b.kind == BlockKind.TEXT]
    assert texts[0].collapsed and texts[0].clickable  # foldable monster
    assert texts[0].title and "chars" in texts[0].title
    assert not texts[1].collapsed and not texts[1].clickable
    # streaming text is never folded (the user must see it arrive): store-plain
    # shaped message with the segment status left as "streaming"
    plain = {
        "id": "msg_b",
        "type": "assistant",
        "text": "",
        "content": [
            {
                "kind": "text",
                "key": "text:o0",
                "ordinal": 0,
                "text": big,
                "status": "streaming",
                "full": True,
            },
        ],
    }
    cards2 = build_cards([plain])
    t2 = [b for b in cards2[0].blocks if b.kind == BlockKind.TEXT]
    assert not t2[0].collapsed


def test_giant_user_text_collapsed() -> None:
    from opencode_qt.cards import TEXT_COLLAPSE_CHARS

    msg = {"id": "u1", "type": "user", "text": "y " * TEXT_COLLAPSE_CHARS, "time": {"created": 1}}
    card = build_cards([msg])[0]
    assert card.blocks[0].collapsed and card.blocks[0].clickable


# ------------------------------------------------ turn grouping (C16)
def _interlude(mid: str, mtype: str, text: str = "") -> dict[str, Any]:
    return {"id": mid, "type": mtype, "text": text, "time": {"created": 120}}


def test_idle_closes_run_but_is_never_rendered() -> None:
    msgs = [
        _assistant("msg_a1"),
        _interlude("msg_i1", "idle"),
        _assistant("msg_a2"),
    ]
    cards = build_cards(msgs)
    assert [c.id for c in cards] == ["msg_a1", "msg_a2"], "idle hides AND splits"
    cards2 = build_cards([_user(), _interlude("msg_i2", "idle"), _assistant("msg_a3")])
    assert [c.role for c in cards2] == ["user", "assistant"], "boundary idle drops silently"


def test_compaction_and_synthetic_fold_into_the_open_card() -> None:
    msgs = [
        _assistant("msg_a1", [{"type": "text", "text": "one"}]),
        _interlude("msg_c1", "compaction"),
        _assistant("msg_a2", [{"type": "text", "text": "two"}]),
        _interlude("msg_s1", "synthetic", "injected background"),
        _assistant("msg_a3", [{"type": "text", "text": "three"}]),
    ]
    cards = build_cards(msgs)
    assert len(cards) == 1, "one turn survives compaction/synthetic splits"
    card = cards[0]
    assert card.message_ids == ["msg_a1", "msg_c1", "msg_a2", "msg_s1", "msg_a3"]
    kinds = [b.kind for b in card.blocks]
    texts = [b.text for b in card.blocks if b.kind == BlockKind.TEXT]
    assert texts == ["one", "two", "injected background", "three"]
    notices = [b for b in card.blocks if b.kind == BlockKind.NOTICE]
    assert [b.title for b in notices] == ["Compaction"]
    assert kinds.count(BlockKind.TEXT) == 4


def test_boundary_interludes_keep_their_own_card() -> None:
    msgs = [_user(), _interlude("msg_c1", "compaction"), _assistant("msg_a1")]
    cards = build_cards(msgs)
    assert [c.role for c in cards] == ["user", "compaction", "assistant"]
    notice = [b for b in cards[1].blocks if b.kind == BlockKind.NOTICE]
    assert notice and notice[0].title == "[compaction]"


# ------------------------------------------- activity grouping (C17, TUI-parity)
def test_activity_run_collapses_with_tui_counts() -> None:
    msgs = [
        _assistant(
            "msg_a1",
            [
                {"type": "text", "text": "working"},
                _tool("t1", "shell", input={"command": "ls"}),
                {"type": "reasoning", "text": "hmm"},
                _tool("t2", "bash", input={"command": "ls -l"}),
                {"type": "text", "text": "done"},
            ],
        )
    ]
    card = build_cards(msgs)[0]
    kinds = [b.kind for b in card.blocks]
    assert kinds == [BlockKind.TEXT, BlockKind.ACTIVITY, BlockKind.TEXT], "run between texts folds"
    grp = card.blocks[1]
    assert grp.title == "2 commands, 1 thought"
    assert grp.collapsed and grp.clickable and not grp.text
    assert len(grp.children) == 3


def test_activity_threshold_and_buckets() -> None:
    msgs = [
        _assistant(
            "msg_a1",
            [
                _tool("t1", "shell", input={"command": "ls"}),  # lone unit: not grouped
                {"type": "text", "text": "note"},
                _tool("t2", "edit", input={"path": "/a", "diff": "--- a\n+++ b\n+x"}),
                _tool("t3", "read", input={"path": "/b"}),
                _tool("t4", "weird", input={}),
                {"type": "reasoning", "text": "deep"},
                {"type": "reasoning", "text": "deeper"},
            ],
        )
    ]
    card = build_cards(msgs)[0]
    assert [b.kind for b in card.blocks] == [
        BlockKind.TOOL,
        BlockKind.TEXT,
        BlockKind.ACTIVITY,
    ]
    grp = card.blocks[2]
    # the edit call yields DIFF + TOOL: counted once as "1 edit"
    assert grp.title == "1 edit, 2 thoughts, 1 read, 1 tool"
    assert len(grp.children) == 6  # DIFF rides along uncounted


def test_activity_expanded_for_running_or_error_children() -> None:
    msgs = [
        _assistant(
            "msg_a1",
            [
                _tool("t1", "shell", status="running", input={"command": "sleep"}),
                {"type": "reasoning", "text": "planning"},
                {"type": "text", "text": "then"},
                _tool("t2", "shell", status="error", input={}, output="boom"),
                _tool("t3", "shell", input={"command": "ls"}, output="ok"),
            ],
        )
    ]
    card = build_cards(msgs)[0]
    assert [b.kind for b in card.blocks] == [BlockKind.ACTIVITY, BlockKind.TEXT, BlockKind.ACTIVITY]
    live, broke = card.blocks[0], card.blocks[2]
    assert live.status == "running" and not live.collapsed
    assert live.title == "1 thought  ⋯", "running units are excluded from counts"
    assert broke.status == "error" and not broke.collapsed
    assert broke.title == "1 command"


def test_activity_interlude_breaks_runs() -> None:
    msgs = [
        _assistant("msg_a1", [_tool("t1", "shell", input={"command": "ls"})]),
        _interlude("msg_s1", "synthetic", "context"),
        _assistant("msg_a2", [_tool("t2", "shell", input={"command": "ls"})]),
    ]
    card = build_cards(msgs)[0]
    assert all(b.kind is not BlockKind.ACTIVITY for b in card.blocks), "runs of 1 stay flat"
    assert [b.kind for b in card.blocks] == [
        BlockKind.TOOL,
        BlockKind.TEXT,
        BlockKind.TOOL,
    ]


# ------------------------------------------------ tool-family rendering (C18)
def _raw_tool(tid: str, name: str, state: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "msg_a1",
        "type": "assistant",
        "time": {"created": 20},
        "content": [{"type": "tool", "id": tid, "name": name, "state": state}],
    }


def test_edit_diff_prefers_server_patch_with_stats() -> None:
    patch = "Index: a.py\n====\n--- a.py\n+++ a.py\n@@ -137,13 +137,8 @@\n ctx\n-x\n+y"
    msg = _raw_tool(
        "t1",
        "edit",
        {
            "status": "completed",
            "input": {"path": "a.py", "oldString": "x", "newString": "y"},
            "content": [{"type": "text", "text": "Edited a.py"}],
            "metadata": {
                "files": [
                    {
                        "file": "a.py",
                        "patch": patch,
                        "additions": 1,
                        "deletions": 1,
                        "status": "modified",
                    }
                ]
            },
        },
    )
    blocks = build_cards([msg])[0].blocks
    diff = next(b for b in blocks if b.kind is BlockKind.DIFF)
    assert diff.text == patch, "canonical source: the REAL server patch with true line numbers"
    assert diff.title == "Diff: a.py (+1 -1)", "meta counters ride the diff header"
    tool = next(b for b in blocks if b.kind is BlockKind.TOOL)
    assert "oldString" not in tool.text and tool.text == "Edited a.py"


def test_edit_falls_back_to_honest_difflib_without_meta_patch() -> None:
    msg = _raw_tool(
        "t1",
        "edit",
        {
            "status": "completed",
            "input": {"path": "a.py", "oldString": "keep\nx", "newString": "keep\ny"},
            "content": [{"type": "text", "text": "ok"}],
            "metadata": {},
        },
    )
    blocks = build_cards([msg])[0].blocks
    diff = next(b for b in blocks if b.kind is BlockKind.DIFF)
    assert diff.text.startswith("--- a.py") and diff.text.count("\n") >= 4
    assert any(line.startswith("-x") for line in diff.text.splitlines())
    assert any(line.startswith("+y") for line in diff.text.splitlines())


def test_write_becomes_new_file_diff_with_stat() -> None:
    msg = _raw_tool(
        "t1",
        "write",
        {
            "status": "completed",
            "input": {"path": "p.py", "content": "line1\nline2"},
            "content": [{"type": "text", "text": "Created"}],
            "metadata": {},
        },
    )
    blocks = build_cards([msg])[0].blocks
    tool = next(b for b in blocks if b.kind is BlockKind.TOOL)
    diff = next(b for b in blocks if b.kind is BlockKind.DIFF)
    assert tool.title == "write: p.py (+2)", "the stat lives on ONE header, never both"
    assert diff.title == "Diff: p.py"
    assert [
        pl for pl in diff.text.splitlines() if pl.startswith("+") and not pl.startswith("+++")
    ] == [
        "+line1",
        "+line2",
    ]
    assert tool.text == "Created", "no content JSON dump: the diff shows it"


def test_shell_body_is_command_and_gets_language_tag() -> None:
    msg = _raw_tool(
        "t1",
        "shell",
        {
            "status": "completed",
            "input": {"command": "ls -la", "timeout": 30},
            "content": [{"type": "text", "text": "total 12"}],
            "metadata": {},
        },
    )
    tool = next(b for b in build_cards([msg])[0].blocks if b.kind is BlockKind.TOOL)
    assert tool.text == "$ ls -la\ntotal 12", "shell reads as a prompt, not as input JSON"
    assert tool.language == "shell", "presentation tag for the delegate"


def test_read_body_drops_input_json() -> None:
    msg = _raw_tool(
        "t1",
        "read",
        {
            "status": "completed",
            "input": {"path": "/x/a.py"},
            "content": [{"type": "text", "text": "1: import os"}],
            "metadata": {},
        },
    )
    tool = next(b for b in build_cards([msg])[0].blocks if b.kind is BlockKind.TOOL)
    assert tool.text == "1: import os", "read's only input field (path) is already the title"
    assert tool.title == "read: /x/a.py"


def test_search_title_uses_pattern() -> None:
    msg = _raw_tool(
        "t1",
        "grep",
        {
            "status": "completed",
            "input": {"pattern": "TODO", "path": "/src"},
            "content": [{"type": "text", "text": "a.py:1: TODO"}],
            "metadata": {},
        },
    )
    tool = next(b for b in build_cards([msg])[0].blocks if b.kind is BlockKind.TOOL)
    assert tool.title == "grep: TODO  in /src"


def test_tool_output_string_fallback():
    """state.content[] is the canonical V2 result carrier (measured on real
    history), but state.output is still declared in the types: a variant that
    sets only the string must not silently lose the tool output."""
    msg = _assistant(
        "msg_a9",
        [
            {
                "type": "tool",
                "id": "t9",
                "name": "bash",
                "state": {
                    "status": "completed",
                    "input": {"command": "cat -A file"},
                    "output": "M-PM-2M-QM-^KM-QM-^@ raw bytes",
                },
            }
        ],
    )
    tool = next(b for b in build_cards([msg])[0].blocks if b.kind is BlockKind.TOOL)
    assert "$ cat -A file" in tool.text and "M-PM-2M-QM-^KM-QM-^@ raw bytes" in tool.text


def test_tool_output_content_wins_over_string():
    msg = _assistant(
        "msg_a9",
        [
            {
                "type": "tool",
                "id": "t9",
                "name": "bash",
                "state": {
                    "status": "completed",
                    "input": {"command": "ls"},
                    "content": [{"type": "text", "text": "canon"}],
                    "output": "shadow",
                },
            }
        ],
    )
    tool = next(b for b in build_cards([msg])[0].blocks if b.kind is BlockKind.TOOL)
    assert "canon" in tool.text and "shadow" not in tool.text


# ------------------------------------------------------------- turn fold (C20)
def test_card_fold_default_for_giant_turn():
    content: list[dict[str, Any]] = [{"type": "text", "text": "plan first"}]
    content += [_tool(f"t{i}", "bash", input={"command": f"ls {i}"}) for i in range(6)]
    content += [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": "done"}]
    turn = build_cards([_user(), _assistant(content=content)])[-1]
    assert turn.role == "assistant" and turn.collapsed, "giant finished turn folds by default"
    assert "6 commands" in turn.summary and "1 thought" in turn.summary
    assert turn.summary.endswith("done"), "the LAST answer is the excerpt"


def test_card_fold_threshold_and_small_summary():
    content = [_tool(f"t{i}", "bash") for i in range(CARD_FOLD_UNITS - 1)]
    content += [{"type": "text", "text": "a short answer"}]
    turn = build_cards([_assistant(content=content)])[-1]
    assert not turn.collapsed, "one unit below the threshold stays open"
    assert turn.summary == "5 commands  ·  a short answer", (
        "summary is computed for every turn (the menu can fold small ones too)"
    )


def test_card_fold_never_default_for_live_or_errored():
    live = _assistant(
        content=[
            _tool(f"t{i}", "bash", status="running" if i == 0 else "completed") for i in range(6)
        ]
    )
    assert not build_cards([live])[-1].collapsed, "running turn never self-folds"
    errored = _assistant(
        content=[
            _tool("t0", "bash", status="error"),
            *[_tool(f"t{i}", "bash") for i in range(1, 6)],
        ]
    )
    assert not build_cards([errored])[-1].collapsed, "failed turn never self-folds"
    unfinished = _assistant(content=[_tool(f"t{i}", "bash") for i in range(6)], finish=None)
    assert not build_cards([unfinished])[-1].collapsed, "streaming turn never self-folds"


def test_card_fold_digest_skips_satellites():
    # edit: TOOL + DIFF satellite must count as ONE unit; reasoning with no
    # text counts as a unit but not a thought; subagent subtree is invisible
    content = [
        _tool(f"t{i}", "edit", input={"path": f"f{i}.py", "diff": "@@\n-a\n+b"}) for i in range(6)
    ]
    turn = build_cards([_assistant(content=content)])[-1]
    assert turn.collapsed and "6 edits" in turn.summary and "Diff" not in turn.summary
    units_only = _assistant(
        content=[_tool(f"t{i}", "bash") for i in range(6)] + [{"type": "reasoning", "text": ""}]
    )
    turn = build_cards([units_only])[-1]
    assert turn.collapsed and turn.summary.split("  ·  ")[0] == "6 commands"


def test_card_fold_skips_live_tail_turn_gap():
    # flicker regression (user report): BETWEEN two messages of the running
    # turn every block reads completed and no streaming flag is set; the
    # mapper must not mistake that gap for the end of the turn and pre-fold
    # the card the user is watching (turn_live = session is still executing)
    def giant(mid: str) -> dict[str, Any]:
        return _assistant(mid, [_tool(f"t{i}", "bash") for i in range(6)])

    history = [_user("msg_u1"), giant("msg_a1"), _user("msg_u2"), giant("msg_a2")]
    running = build_cards(history, turn_live=True)
    assert running[1].collapsed, "turn_live marks only the TAIL turn: older finished turns fold"
    assert not running[3].collapsed, "gap state of the live tail turn must never pre-fold"
    idle_cards = build_cards(history)
    assert idle_cards[3].collapsed, "the same history on an idle session folds as before"


def test_activity_group_open_on_live_tail_gap():
    # second flicker layer: a run whose children all happen to be finished in
    # the gap must not group-fold either - the next message would re-open it
    run = _assistant(content=[_tool(f"t{i}", "bash") for i in range(6)])
    folded = build_cards([run])[0].blocks[0]
    assert folded.kind is BlockKind.ACTIVITY and folded.collapsed, "finished runs still group-fold"
    live = build_cards([run], turn_live=True)[0].blocks[0]
    assert live.kind is BlockKind.ACTIVITY and not live.collapsed, (
        "the executing turn keeps its activity group open across the gap"
    )


# ------------------------------------------------------- questions (C21)
_Q_ONE: dict[str, Any] = {
    "header": "P3",
    "question": "Pick?",
    "options": [
        {"label": "One", "description": "first opt"},
        {"label": "Two"},
    ],
}
_Q_MULTI: dict[str, Any] = {
    "header": "PM",
    "question": "Pick many?",
    "multiple": True,
    "options": [{"label": "X"}, {"label": "Y"}],
}


def _q_tool(
    questions: list[dict[str, Any]],
    answers: list[Any] | None = None,
    status: str = "completed",
    tid: str = "call_q",
) -> dict[str, Any]:
    """The real server shape (executed:false, boilerplate output, answers meta)."""
    return {
        "type": "tool",
        "id": tid,
        "name": "question",
        "executed": False,
        "state": {
            "status": status,
            "input": {"questions": questions},
            "content": [
                {"type": "text", "text": 'User has answered your questions: "Pick?"="Two".'}
            ],
            "metadata": {"answers": answers or [], "truncated": False},
        },
    }


def test_question_tool_reads_as_dialog():
    turn = build_cards([_assistant(content=[_q_tool([_Q_ONE], [["One"]])])])[-1]
    blk = next(b for b in turn.blocks if b.kind is BlockKind.TOOL)
    assert blk.title == "question: P3"
    assert blk.language == "question"
    assert "P3: Pick?" in blk.text
    assert "  ✓ One  — first opt" in blk.text
    assert "  · Two" in blk.text
    assert "User has answered" not in blk.text, "boilerplate output replaced by marks"
    assert "{" not in blk.text, "no JSON dump for a known family"


def test_question_multi_and_typed_answers():
    turn = build_cards(
        [_assistant(content=[_q_tool([_Q_ONE, _Q_MULTI], [["typed!"], ["X", "Y"]])])]
    )[-1]
    blk = next(b for b in turn.blocks if b.kind is BlockKind.TOOL)
    assert blk.title == "questions (2)"
    assert "PM: Pick many?" in blk.text
    assert "  ✓ X" in blk.text and "  ✓ Y" in blk.text
    assert "  · One" in blk.text, "unpicked options stay visible"
    assert "  ✓ typed!" in blk.text, "an answer matching no option gets its own line"


def test_question_pending_stays_expanded_with_open_options():
    turn = build_cards([_assistant(content=[_q_tool([_Q_ONE], None, status="running")])])[-1]
    blk = next(b for b in turn.blocks if b.kind is BlockKind.TOOL)
    assert blk.title.endswith("  ⋯"), "running marker"
    assert blk.status == "running" and not blk.collapsed, "the live question stays visible"
    assert "  · One" in blk.text and "✓" not in blk.text, "nothing marked yet"


def test_question_bucket_in_group_and_turn_summary():
    content: list[dict[str, Any]] = [
        {"type": "text", "text": "plan"},
        _tool("t1", "shell", input={"command": "ls"}),
        _tool("t2", "shell", input={"command": "pwd"}),
        _q_tool([_Q_ONE], [["One"]]),
        {"type": "text", "text": "done"},
    ]
    turn = build_cards([_assistant(content=content)])[-1]
    group = next(b for b in turn.blocks if b.kind is BlockKind.ACTIVITY)
    assert group.title == "2 commands, 1 question"
    assert turn.summary.startswith("2 commands, 1 question  ·  done")


def test_question_two_questions_plural_bucket():
    content = [
        _tool("t1", "shell", input={"command": "ls"}),
        _q_tool([_Q_ONE, _Q_MULTI], [["One"], ["X"]]),
    ]
    turn = build_cards([_assistant(content=content)])[-1]
    group = next(b for b in turn.blocks if b.kind is BlockKind.ACTIVITY)
    assert group.title == "1 command, 1 question"  # second call = ONE tool unit
    # a run of TWO question calls pluralizes:
    content2 = [_q_tool([_Q_ONE], [["One"]], tid="a"), _q_tool([_Q_MULTI], [["X"]], tid="b")]
    turn2 = build_cards([_assistant(content=content2)])[-1]
    group2 = next(b for b in turn2.blocks if b.kind is BlockKind.ACTIVITY)
    assert group2.title == "2 questions"
