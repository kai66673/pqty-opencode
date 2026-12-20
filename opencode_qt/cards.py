"""Turn grouping and part→block mapping (Этап 2).

Pure data layer: consumes normalized message dicts (``MessageRecord.as_plain()``
from :mod:`opencode_qt.store`, or raw API dicts auto-normalized on the fly) and
produces a card tree that the GUI delegate (Этап 3) will paint:

* user messages become simple one-text cards;
* consecutive assistant messages of one turn merge into a single assistant card
  whose blocks follow the streamed order;
* ``text`` -> markdown TEXT block, ``reasoning`` -> REASONING block collapsed by
  default, ``tool`` -> TOOL block with running/completed/error status and
  auto-collapse for long output;
* file tools (``edit``/``write``/``apply_patch``...) additionally get a DIFF
  block when the tool input carries a unified diff, with changed-file refs for
  click-to-open (Этап 5);
* subagent child sessions are attached as SUBAGENT blocks whose ``children``
  are the child card's L2 blocks (level 3+).

Topology and terminology (fixed 2026-12-20; the code names are canonical):

* L1 cards (:class:`MessageCard`) - roles are message types: ``user`` /
  ``assistant`` (one whole turn: several merged messages, compaction/synthetic
  interludes folded in) / ``system``, plus standalone boundary cards
  (``role=compaction|synthetic``) for interludes outside an open turn;
* L2 blocks (``card.blocks``, a flat list) - structural blocks TEXT (answer
  text / injected synthetic), NOTICE (Compaction marker / Step error) and
  ACTIVITY (a grouped run), PLUS bare step blocks (TOOL/REASONING and their
  satellites) whenever a run is shorter than MIN_GROUP_UNITS - a lone step
  never gets a phantom one-unit group;
* L3 - children of ACTIVITY (the run's steps), and children of SUBAGENT
  (the subagent card's L2 blocks grafted in);
* deeper - grouping reruns inside child cards, so SUBAGENT -> ACTIVITY ->
  TOOL (L3 -> L4 -> L5): depth is unbounded, bounded only by subagent
  recursion; block ids ``<card_id>#i/j/k`` ARE the level path (collapse
  overrides and hit tests address any depth);
* DIFF and SUBAGENT are satellites: siblings of their TOOL block sharing
  ``refs["tool_id"]`` - one API part unfolds into sibling blocks, never an
  intra-block tree;
* ``BlockNode.language`` is the mapper's presentation tag for the delegate's
  body paint (``"diff"``, ``"shell"``, ``"question"``): tool NAMES never reach
  the delegate (C18) - the mapper decides per family, the delegate branches on
  kind+tag and shares one layout for everything;
* L1 fold (C20): an assistant card carries a one-line ``summary`` (the C17
  baskets over the whole turn + the last answer excerpt) and a mapper fold
  DEFAULT on ``card.collapsed``; the GUI folds the card to head+summary and
  keeps user toggles keyed by the STABLE card id (``ChatController``), so a
  card-level fold survives every mapper rebuild (path-id churn cannot touch
  it). The card's own blocks are untouched: expanding restores every inner
  fold exactly as it was.
"""

from __future__ import annotations

import difflib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

FILE_TOOLS = {
    "edit",
    "write",
    "apply_patch",
    "multitask_edit",
    "multiedit",
    "notebook_edit",
    "patch",
}
TASK_TOOLS = {"task", "subagent", "agent", "explore", "general"}
#: tools whose finished bodies are noise by default (ROADMAP B7): the header
#: already shows the command/path and status. `shell`/`read` verified against
#: a real session; `grep`/`bash`/`local_shell` are belt-and-braces spellings.
COLLAPSE_BY_DEFAULT_TOOLS = {"shell", "bash", "local_shell", "grep", "read"} | FILE_TOOLS
#: tool output longer than this is collapsed by the mapper itself
TOOL_COLLAPSE_CHARS = 1200
#: plain text bodies longer than this start collapsed: a single QListView
#: row taller than 32767 px (qint16 line height in the view's layout math)
#: desynchronizes view rects from the delegate - clicks and highlights go
#: haywire from that row downward, so huge text is folded by default
TEXT_COLLAPSE_CHARS = 8000


class BlockKind(str, Enum):
    TEXT = "text"
    REASONING = "reasoning"
    TOOL = "tool"
    DIFF = "diff"
    SUBAGENT = "subagent"
    NOTICE = "notice"
    ACTIVITY = "activity"
    ATTACH = "attach"  # user-message attachment chip (Этап 5.4)


@dataclass
class BlockNode:
    kind: BlockKind
    title: str = ""
    text: str = ""
    language: str | None = None
    status: str | None = None  # running|completed|error|streaming
    collapsed: bool = False
    clickable: bool = True  # delegate: header toggles collapse
    children: list[BlockNode] = field(default_factory=list)
    refs: dict[str, Any] = field(default_factory=dict)  # file paths, tool_id...

    def plain(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "title": self.title,
            "text": self.text,
            "status": self.status,
            "collapsed": self.collapsed,
            "refs": dict(self.refs),
            "children": [c.plain() for c in self.children],
        }


@dataclass
class MessageCard:
    id: str
    role: str  # 'user' | 'assistant' | 'system'
    blocks: list[BlockNode] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    # ids of the underlying messages (assistant turns merge several)
    message_ids: list[str] = field(default_factory=list)
    # whole-turn fold (C20): one-line digest (C17 baskets + last answer
    # excerpt) shown when the card is collapsed, and the mapper's fold
    # PREFERENCE - the controller layers user overrides on top, keyed by id
    summary: str = ""
    collapsed: bool = False

    def plain(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "meta": self.meta,
            "message_ids": self.message_ids,
            "summary": self.summary,
            "collapsed": self.collapsed,
            "blocks": [b.plain() for b in self.blocks],
        }


# ---------------------------------------------------------------- mapper API
#: Interlude handling (ROADMAP C16). ``idle`` is an agent-turn-end state event,
#: not content: it closes the open assistant card but is never rendered (in
#: real history every idle is followed by user/system, so closing matches the
#: old split behaviour minus the noise rows). ``compaction`` (context was
#: compressed mid-turn) and ``synthetic`` (injected background result) sit
#: INSIDE one turn and fold into the open card as blocks; at a turn boundary
#: (no open card) they keep their own small card.
INTERLUDE_TYPES = frozenset({"compaction", "synthetic"})


def build_cards(
    messages: Iterable[dict[str, Any]],
    *,
    children_by_tool: dict[str, list[MessageCard]] | None = None,
    turn_live: bool = False,
) -> list[MessageCard]:
    """Group normalized messages into cards.

    Consecutive assistant messages merge into one card (one agent turn);
    ``INTERLUDE_TYPES`` do not break the merge, ``idle`` closes the run but
    renders nothing.

    ``children_by_tool`` maps a parent tool-call id to pre-built child-session
    cards (subagent sessions), producing nested SUBAGENT blocks.

    ``turn_live`` says the session is still running right now: the TAIL
    assistant turn then stays exempt from the mapper's auto-fold. Between two
    messages of one turn (step_ended fired, next step_started not yet) every
    block reads completed and no streaming flag is set - the fold rules would
    mistake that gap for a finished turn and collapse the card the user is
    watching, re-expanding it when the next message lands: the live-turn
    collapse/expand flicker (user report). The final fold still comes, exactly
    once, when the execution truly ends (agent state back to idle).
    """
    cards: list[MessageCard] = []
    current: MessageCard | None = None
    for msg in messages:
        msg = _ensure_plain(msg)
        mtype = msg.get("type", "user")
        if mtype == "assistant":
            if current is None:
                current = MessageCard(id=msg.get("id", ""), role="assistant")
                cards.append(current)
            _extend_assistant_card(current, msg, children_by_tool or {})
        elif mtype == "idle":
            current = None
        elif mtype in INTERLUDE_TYPES:
            if current is not None:
                _inject_interlude(current, msg)
            else:
                cards.append(_simple_card(msg))
        else:
            current = None
            cards.append(_simple_card(msg))
    if turn_live:
        # everything after the LAST user message is the turn in flight
        cut = max((i for i, c in enumerate(cards) if c.role == "user"), default=-1)
        for card in cards[cut + 1 :]:
            if card.role == "assistant":
                card.meta["turn_live"] = True
    for card in cards:
        if card.role == "assistant":
            card.blocks = _group_activity_runs(card.blocks, bool(card.meta.get("turn_live")))
            _fold_summary(card)
    return cards


def _inject_interlude(card: MessageCard, msg: dict[str, Any]) -> None:
    """Fold an in-run interlude message into the open assistant card.

    Path-based block ids (``<card_id>#0/2``) shift for the blocks that used to
    live in the post-interlude card - user collapse overrides on them are
    dropped (same accepted trade-off as mid-list block removal, chat_model
    .iter_blocks docstring).
    """
    mtype = msg.get("type", "")
    text = msg.get("text") or ""
    mid = msg.get("id", "")
    if mid:
        card.message_ids.append(mid)
    if mtype == "synthetic" and text:
        big = len(text) > TEXT_COLLAPSE_CHARS
        card.blocks.append(
            BlockNode(
                kind=BlockKind.TEXT,
                text=text,
                clickable=big,
                collapsed=big,
                title=(f"injected text ({len(text)} chars)" if big else "Injected context"),
                refs={"message_id": mid},
            )
        )
    else:
        card.blocks.append(
            BlockNode(
                kind=BlockKind.NOTICE,
                title="Compaction" if mtype == "compaction" else f"[{mtype}]",
                text=text,
                clickable=False,
            )
        )


def _ensure_plain(msg: dict[str, Any]) -> dict[str, Any]:
    """Accept store-plain dicts or raw API message dicts."""
    content = msg.get("content")
    if (
        isinstance(content, list)
        and content
        and isinstance(content[0], dict)
        and "type" in content[0]
        and "kind" not in content[0]
    ):
        from .models import normalize_raw

        return normalize_raw(msg).as_plain()
    return msg


def _attachment_paths(items: Any) -> list[str]:
    """Best-effort display names for prompt file attachments."""
    out: list[str] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        source = item.get("source") or {}
        for value in (
            item.get("name"),
            source.get("path") if isinstance(source, dict) else None,
            source.get("uri") if isinstance(source, dict) else None,
            item.get("path"),
            item.get("uri"),
        ):
            if isinstance(value, str) and value:
                out.append(value)
                break
    return out


def parse_file_href(href: str) -> tuple[str, int]:
    """``file:///abs/a.py?start=7&end=7`` -> ``(/abs/a.py, 7)`` (0 = no line)."""
    parts = urlparse(href)
    path = unquote(parts.path)
    line = 0
    bounds = parse_qs(parts.query).get("start") or []
    if bounds:
        try:
            line = int(bounds[0])
        except ValueError:
            line = 0
    return path, line


def _attachment_chip(item: Any) -> BlockNode | None:
    """One ``📎 name`` chip block for a prompt ``files[]`` entry.

    ``file://`` sources get clickable refs (abs path + optional line, the
    delegate paints the name as a link); ``data:``/inline sources stay plain
    text - there is nothing for click-to-open to open.
    """
    if not isinstance(item, dict):
        return None
    uri = item.get("uri")
    if not isinstance(uri, str) or not uri:
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        raw_source = source.get("uri") if isinstance(source, dict) else None
        uri = raw_source if isinstance(raw_source, str) else ""
    name = item.get("name")
    if not isinstance(name, str) or not name:
        name = uri.partition("?")[0].rsplit("/", 1)[-1] if uri else ""
    if not name:
        name = "attachment"
    if uri.startswith("file://"):
        path, line = parse_file_href(uri)
        title = f"\U0001f4ce {name}" + (f":{line}" if line else "")
        return BlockNode(
            kind=BlockKind.ATTACH,
            title=title,
            clickable=False,
            refs={"path": name, "abs": path, "line": line},
        )
    mime = item.get("mime")
    suffix = f" ({mime})" if isinstance(mime, str) and mime else ""
    return BlockNode(kind=BlockKind.ATTACH, title=f"\U0001f4ce {name}{suffix}", clickable=False)


#: TUI-parity activity grouping (ROADMAP C17, mirrors opencode's low-detail
#: transcript: packages/tui activity-summary.ts / grouping/session.ts). Every
#: run of consecutive tool/thought blocks inside an assistant card (i.e.
#: between the visible TEXT answers) collapses into ONE summary block titled
#: with per-bucket counts: "10 commands, 1 edit, 11 thoughts". Runs shorter
#: than MIN_GROUP_UNITS units stay as-is (a lone tool call reads better by its
#: own header than as "1 tool"); TEXT/NOTICE blocks break a run. DIFF and
#: SUBAGENT are satellites of their TOOL block - not counted twice.
MIN_GROUP_UNITS = 2
GROUPABLE_KINDS = frozenset(
    {BlockKind.TOOL, BlockKind.DIFF, BlockKind.REASONING, BlockKind.SUBAGENT}
)
_COMMAND_TOOLS = {"shell", "bash", "local_shell"}
_SEARCH_TOOLS = {"grep", "glob"}
_AGENT_TOOLS = {"task", "subagent"}
#: the interactive questions tool (V2): intercepted by the server into a form;
#: its TOOL part answers via ``meta["answers"]`` (verified live, v2.6.4)
_QUESTION_TOOLS = {"question"}
#: bucket order for the summary label (TUI: command, edit, thought, read, ...)
_ACTIVITY_BUCKETS = ("command", "edit", "thought", "read", "search", "agent", "question", "tool")


def _activity_bucket(tool_name: str) -> str:
    if tool_name in _COMMAND_TOOLS:
        return "command"
    if tool_name in FILE_TOOLS:
        return "edit"
    if tool_name == "read":
        return "read"
    if tool_name in _SEARCH_TOOLS:
        return "search"
    if tool_name in _AGENT_TOOLS:
        return "agent"
    if tool_name in _QUESTION_TOOLS:
        return "question"
    return "tool"


def _group_activity_runs(blocks: list[BlockNode], turn_live: bool = False) -> list[BlockNode]:
    """Wrap each groupable run (>= MIN_GROUP_UNITS units) in one ACTIVITY node.

    ``turn_live`` (the tail turn of a still-executing session): a run whose
    every child happens to be finished is NOT a finished run then - the turn
    goes on with the next message, and folding the group now means re-opening
    it when that next tool starts: part of the live-turn flicker (user report).
    """
    out: list[BlockNode] = []
    run: list[BlockNode] = []

    def flush() -> None:
        units = sum(
            1
            for b in run
            if b.kind in (BlockKind.TOOL, BlockKind.REASONING)  # DIFF/SUBAGENT ride along
        )
        if units >= MIN_GROUP_UNITS:
            out.append(_activity_block(run, turn_live))
        else:
            out.extend(run)
        run.clear()

    for block in blocks:
        if block.kind in GROUPABLE_KINDS:
            run.append(block)
        else:
            flush()
            out.append(block)
    flush()
    return out


def _bucket_label(counts: dict[str, int]) -> str:
    return ", ".join(
        f"{n} {bucket}{'' if n == 1 else 's' if bucket != 'search' else 'es'}"
        for bucket, n in counts.items()
        if n > 0
    )


def _activity_block(run: list[BlockNode], turn_live: bool = False) -> BlockNode:
    """One collapsed summary for a finished run; expanded while any child is
    running or errored (B7 rule: live/failing work stays visible). Counts
    mirror the TUI: finished units only, running ones ride the status.
    ``turn_live`` keeps the group open on the all-finished GAP between two
    messages of a still-executing turn (live-turn flicker, user report).
    NB: not called ``live`` - that name is the per-child flag in the loop."""
    counts: dict[str, int] = dict.fromkeys(_ACTIVITY_BUCKETS, 0)
    running = errored = 0
    busy_noun = ""
    for block in run:
        live = (block.status or "") in ("running", "streaming")
        if block.kind is BlockKind.REASONING:
            if live:
                running += 1
            elif block.text and (block.status or "") != "error":
                counts["thought"] += 1
            elif (block.status or "") == "error":
                errored += 1
            continue
        if block.kind is not BlockKind.TOOL:
            continue  # DIFF/SUBAGENT satellites: counted with their TOOL block
        name = str(block.refs.get("tool_name") or "tool")
        if live:
            running += 1
            if not busy_noun:
                busy_noun = "command" if name in _COMMAND_TOOLS else name
        elif (block.status or "") == "error":
            errored += 1
        else:
            counts[_activity_bucket(name)] += 1
    label = _bucket_label(counts)
    if not label and running:
        label = f"Running {busy_noun}…" if busy_noun else "Thinking…"
    if not label:
        label = "steps"
    status = "running" if running else ("error" if errored else None)
    return BlockNode(
        kind=BlockKind.ACTIVITY,
        title=label + ("  ⋯" if running else ""),
        status=status,
        collapsed=not (running or errored) and not turn_live,
        clickable=True,
        children=list(run),
        refs={"group": "activity"},
    )


#: Whole-turn fold (C20, ROADMAP): an assistant turn carrying at least this
#: many TOOL/REASONING leaves gets ``card.collapsed = True`` by default - the
#: GUI paints just the head strip + the one-line summary. Family rule, same
#: as B7/C17: giants self-fold when FINISHED, live or errored turns never
#: fold themselves (a user fold of a running card is still honored).
CARD_FOLD_UNITS = 6
#: the last answer excerpt in the summary is capped here
EXCERPT_CHARS = 90


def _excerpt(text: str) -> str:
    for line in text.splitlines():
        s = " ".join(line.split())
        if s:
            return s if len(s) <= EXCERPT_CHARS else s[: EXCERPT_CHARS - 1].rstrip() + "…"
    return ""


def _card_digest(blocks: list[BlockNode]) -> tuple[dict[str, int], int, int, int, str, str]:
    """Flatten a card tree for the turn summary: basket counts, TOOL/REASONING
    leaf units, running/errored leaves, first busy tool name, and the excerpt
    of the LAST main-thread TEXT answer. SUBAGENT subtrees stay invisible (the
    parent's ``task`` tool already counts as the "agent" bucket)."""
    counts: dict[str, int] = dict.fromkeys(_ACTIVITY_BUCKETS, 0)
    units = running = errored = 0
    busy_noun = excerpt = ""
    stack: list[BlockNode] = list(reversed(blocks))
    while stack:
        block = stack.pop()
        if block.kind in (BlockKind.SUBAGENT, BlockKind.DIFF, BlockKind.NOTICE):
            continue  # satellites/notes contribute nothing to the digest
        stack.extend(reversed(block.children))  # ACTIVITY: count the run's leaves
        if block.kind is BlockKind.TEXT and block.text.strip():
            ex = _excerpt(block.text)
            if ex:
                excerpt = ex
            continue
        live = (block.status or "") in ("running", "streaming")
        if block.kind is BlockKind.REASONING:
            units += 1
            if live:
                running += 1
            elif (block.status or "") == "error":
                errored += 1
            elif block.text:
                counts["thought"] += 1
        elif block.kind is BlockKind.TOOL:
            units += 1
            if live:
                running += 1
                if not busy_noun:
                    name = str(block.refs.get("tool_name") or "")
                    busy_noun = "command" if name in _COMMAND_TOOLS else (name or "tool")
            elif (block.status or "") == "error":
                errored += 1
            else:
                counts[_activity_bucket(str(block.refs.get("tool_name") or "tool"))] += 1
    return counts, units, running, errored, busy_noun, excerpt


def _fold_summary(card: MessageCard) -> None:
    """Compute the one-line turn digest and the mapper's fold preference.
    Presentation content only - the effective collapse is the controller's."""
    counts, units, running, errored, busy_noun, excerpt = _card_digest(card.blocks)
    label = _bucket_label(counts)
    if not label:
        label = (
            f"Running {busy_noun}…"
            if running and busy_noun
            else ("Thinking…" if running else "no content")
        )
    card.summary = f"{label}  ·  {excerpt}" if excerpt else label
    card.collapsed = bool(
        units >= CARD_FOLD_UNITS
        and not running
        and not errored
        and not card.meta.get("streaming")
        and not card.meta.get("error")
        # the tail turn of a session that is still executing (agent state not
        # idle): between two of its messages nothing streams and everything
        # reads completed - a false "turn is over"; folding here is the
        # live-turn flicker the user reported
        and not card.meta.get("turn_live")
    )


def _simple_card(msg: dict[str, Any]) -> MessageCard:
    mtype = msg.get("type", "user")
    text = msg.get("text") or ""
    card = MessageCard(id=msg.get("id", ""), role=mtype, message_ids=[msg.get("id", "")])
    if text:
        big = len(text) > TEXT_COLLAPSE_CHARS
        card.blocks.append(
            BlockNode(
                kind=BlockKind.TEXT,
                text=text,
                clickable=big,
                collapsed=big,
                title=(f"text ({len(text)} chars)" if big else ""),
            )
        )
    attachments = msg.get("attachments") or {}
    files_raw = attachments.get("files")
    if not files_raw:  # raw API shape: files[] sits at the top level
        top = msg.get("files")
        if isinstance(top, list) and any(isinstance(x, dict) for x in top):
            files_raw = top
    files = _attachment_paths(files_raw)
    for item in files_raw or []:
        chip = _attachment_chip(item)
        if chip is not None:
            card.blocks.append(chip)
    card.meta = {
        "created": msg.get("created"),
        "pending": bool(msg.get("pending")),
        "files": files,
        "attachments": {k: len(v) for k, v in attachments.items() if isinstance(v, list)},
        "error": msg.get("error"),
        "text_preview": text[:120],
    }
    if mtype not in ("user", "system") and not text:
        card.blocks.append(BlockNode(kind=BlockKind.NOTICE, title=f"[{mtype}]", clickable=False))
    return card


def _extend_assistant_card(
    card: MessageCard, msg: dict[str, Any], children_by_tool: dict[str, list[MessageCard]]
) -> None:
    mid = msg.get("id", "")
    if mid:
        card.message_ids.append(mid)
    meta = card.meta
    meta["agent"] = msg.get("agent") or meta.get("agent")
    meta["model"] = msg.get("model") or meta.get("model")
    if msg.get("cost") is not None:
        meta["cost"] = (meta.get("cost") or 0.0) + float(msg["cost"])
    tokens = msg.get("tokens")
    if isinstance(tokens, dict):
        acc = meta.setdefault("tokens", {"input": 0, "output": 0, "reasoning": 0})
        for k in ("input", "output", "reasoning"):
            acc[k] = acc.get(k, 0) + int(tokens.get(k) or 0)
    meta["streaming"] = bool(meta.get("streaming")) or bool(msg.get("streaming"))
    if msg.get("error"):
        meta["error"] = msg["error"]
    for path in msg.get("files") or []:
        files = meta.setdefault("files", [])
        if path not in files:
            files.append(path)

    for seg in msg.get("content") or []:
        kind = seg.get("kind")
        if kind == "text":
            text = seg.get("text", "")
            status = seg.get("status")
            # never fold text that is still streaming; giant finished text
            # starts collapsed (row-height clamp, see TEXT_COLLAPSE_CHARS)
            big = len(text) > TEXT_COLLAPSE_CHARS and status not in ("streaming", "running")
            card.blocks.append(
                BlockNode(
                    kind=BlockKind.TEXT,
                    text=text,
                    status=status,
                    clickable=big,
                    collapsed=big,
                    title=(f"text ({len(text)} chars)" if big else ""),
                    refs={"message_id": mid},
                )
            )
        elif kind == "reasoning":
            card.blocks.append(
                BlockNode(
                    kind=BlockKind.REASONING,
                    title="Reasoning",
                    text=seg.get("text", ""),
                    status=seg.get("status"),
                    collapsed=True,
                    refs={"message_id": mid},
                )
            )
        elif kind == "tool":
            card.blocks.extend(_tool_blocks(seg, mid, children_by_tool))
    if msg.get("error"):
        err = msg["error"]
        card.blocks.append(
            BlockNode(
                kind=BlockKind.NOTICE,
                title="Step error",
                text=err.get("message", str(err)) if isinstance(err, dict) else str(err),
                status="error",
            )
        )


def _tool_blocks(
    seg: dict[str, Any], message_id: str, children_by_tool: dict[str, list[MessageCard]]
) -> list[BlockNode]:
    tool_name = (seg.get("tool_name") or "tool").lower()
    tool_id = seg.get("tool_id") or ""
    status = seg.get("status") or "running"
    tool_input = seg.get("input") if isinstance(seg.get("input"), dict) else None
    output = seg.get("output") or ""
    meta = seg.get("meta") or {}
    refs: dict[str, Any] = {"tool_id": tool_id, "message_id": message_id, "tool_name": tool_name}

    path = _tool_path(tool_input)
    if path:
        refs["path"] = path

    # C18 family content policy (title wording, diff source, body shape,
    # language tag) - the block COUNT of a tool call (optional DIFF satellite
    # + TOOL + optional SUBAGENT satellite) is unchanged on purpose: clearer
    # rendering must never mean more fold regions.
    title = _tool_title(tool_name, tool_input, path)
    if status in ("running", "streaming"):
        title += "  ⋯"

    diff_text, additions, deletions = _diff_source(tool_name, tool_input, meta, path)
    stat = _stat_suffix(additions, deletions)
    blocks: list[BlockNode] = []
    if diff_text:
        diff_title = f"Diff: {path or tool_name}"
        # +/- counters ride the header; write shows them on its own tool
        # header instead (one number pair per call, never doubled)
        if stat and tool_name != "write":
            diff_title += " " + stat
        blocks.append(
            BlockNode(
                kind=BlockKind.DIFF,
                title=diff_title,
                text=diff_text,
                language="diff",
                status=status,
                collapsed=(
                    status in ("completed", "error")
                    and (
                        len(diff_text) > TOOL_COLLAPSE_CHARS
                        or tool_name in COLLAPSE_BY_DEFAULT_TOOLS
                    )
                ),
                refs=refs,
            )
        )
    language, body = _tool_body(tool_name, tool_input, output, diff_text, seg.get("error"), meta)
    if tool_name == "write" and stat:
        title += " " + stat
    # finished noisy tools (shell/edit/read/grep) fold regardless of size;
    # this only changes the mapper preference - a user toggle still wins
    # until the mapper re-folds (see ChatController._apply_overrides)
    foldable = tool_name in COLLAPSE_BY_DEFAULT_TOOLS
    collapsed = status in ("completed", "error") and (
        len(body) > TOOL_COLLAPSE_CHARS or bool(meta.get("truncated")) or foldable
    )
    blocks.append(
        BlockNode(
            kind=BlockKind.TOOL,
            title=title,
            text=body,
            language=language,
            status=status,
            collapsed=collapsed,
            refs=refs,
        )
    )
    # Subagent attachment (level 2+)
    child_cards = children_by_tool.get(tool_id)
    if child_cards:
        blocks.append(
            BlockNode(
                kind=BlockKind.SUBAGENT,
                title=f"Subagent: {tool_name}" + (f" ({path})" if path else ""),
                status=status,
                collapsed=False,
                children=[b for c in child_cards for b in c.blocks],
                refs={**refs, "sessions": [c.id for c in child_cards]},
            )
        )
    return blocks


def _tool_path(tool_input: dict[str, Any] | None) -> str:
    if not tool_input:
        return ""
    for key in ("path", "filePath", "file_path", "file", "filename"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _tool_title(tool_name: str, tool_input: dict[str, Any] | None, path: str) -> str:
    # search tools: the pattern is the informative bit, the path is secondary
    if tool_name in _SEARCH_TOOLS and isinstance(tool_input, dict):
        pattern = tool_input.get("pattern")
        if isinstance(pattern, str) and pattern:
            head = f"{tool_name}: {pattern[:60]}"
            return f"{head}  in {path}" if path else head
    # questions tool: the question header names the block (TUI: "Questions")
    if tool_name in _QUESTION_TOOLS and isinstance(tool_input, dict):
        questions = tool_input.get("questions")
        if isinstance(questions, list) and questions:
            first = questions[0] if isinstance(questions[0], dict) else {}
            head = str(first.get("header") or first.get("question") or "").strip()
            head = " ".join(head.split())[:60]
            base = f"question: {head}" if head else "question"
            if len(questions) > 1:
                return f"questions ({len(questions)})"
            return base
    return f"{tool_name}: {path}" if path else tool_name


def _diff_source(
    tool_name: str, tool_input: dict[str, Any] | None, meta: dict[str, Any], path: str
) -> tuple[str, int | None, int | None]:
    """(diff text, additions, deletions) - presentation only, no semantics.

    Priority: server-computed git patches in ``meta.files[].patch`` (REAL
    hunks with true line numbers - the canonical source), explicit input
    diff/patch fields, then synthesis: write -> all-additions new-file patch
    of the content; other file tools -> difflib over old/new fragments (hunk
    numbers are fragment-relative here, the honest fallback when the server
    sent no patch metadata).
    """
    if tool_name in FILE_TOOLS:
        files = meta.get("files")
        patches: list[str] = []
        adds = dels = 0
        have_stat = False
        if isinstance(files, list):
            for entry in files:
                if not isinstance(entry, dict):
                    continue
                patch = entry.get("patch")
                if isinstance(patch, str) and patch.strip():
                    patches.append(patch.rstrip("\n"))
                for key, acc in (("additions", "a"), ("deletions", "d")):
                    value = entry.get(key)
                    if isinstance(value, int):
                        have_stat = True
                        if acc == "a":
                            adds += value
                        else:
                            dels += value
        if patches:
            return (
                "\n".join(patches),
                (adds if have_stat else None),
                (dels if have_stat else None),
            )
    if not tool_input:
        return "", None, None
    for key in ("diff", "patch", "unified_diff", "unifiedDiff"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value, None, None
    if tool_name == "write":
        content = tool_input.get("content")
        if isinstance(content, str) and content.strip():
            lines = content.replace("\r\n", "\n").rstrip("\n").split("\n")
            plus = "\n".join(f"+{line}" for line in lines)
            header = f"--- /dev/null\n+++ b/{path or tool_name}\n@@ -0,0 +1,{len(lines)} @@"
            return f"{header}\n{plus}", len(lines), 0
    if tool_name in FILE_TOOLS:
        old = tool_input.get("oldString") or tool_input.get("old_string") or ""
        new = tool_input.get("newString") or tool_input.get("new_string") or ""
        if old or new:
            name = path or "fragment"
            frag = difflib.unified_diff(
                old.replace("\r\n", "\n").splitlines(),
                new.replace("\r\n", "\n").splitlines(),
                fromfile=name,
                tofile=name,
                lineterm="",
            )
            return "\n".join(frag), None, None
    return "", None, None


def _stat_suffix(additions: int | None, deletions: int | None) -> str:
    if additions is None and deletions is None:
        return ""
    a, d = additions or 0, deletions or 0
    if a and d:
        return f"(+{a} -{d})"
    if a:
        return f"(+{a})"
    if d:
        return f"(-{d})"
    return ""


def _question_lines(q: dict[str, Any], answer: Any) -> list[str]:
    """One question: header+text line, then option lines marked by answer.

    ``answer`` is ``meta["answers"][i]`` (list of option values; verified live:
    ``["Beta"]`` / multi ``["X", "Y"]``). Selected options get ``✓``, others
    ``·``; answers that match no option (custom typed text) get their own line.
    """
    question = " ".join(str(q.get("question") or "").split())
    header = " ".join(str(q.get("header") or "").split())
    lines = [
        f"{header}: {question}"
        if header and question and header != question
        else header or question
    ]
    chosen: list[str] = []
    if isinstance(answer, list):
        chosen = [str(a) for a in answer if str(a)]
    elif answer:
        chosen = [str(answer)]
    matched: set[str] = set()
    for opt in q.get("options") or []:
        if not isinstance(opt, dict):
            continue
        label = str(opt.get("label") or opt.get("value") or "")
        value = str(opt.get("value") or "")
        desc = " ".join(str(opt.get("description") or "").split())
        picked = (value and value in chosen) or (label and label in chosen)
        matched.update(x for x in (label, value) if x)
        tail = f"  — {desc}" if desc else ""
        lines.append(f"  {'✓' if picked else '·'} {label}{tail}")
    for value in chosen:  # custom/typed answers match no option
        if value not in matched:
            lines.append(f"  ✓ {value}")
    return [ln for ln in lines if ln]


def _question_body(tool_input: dict[str, Any] | None, meta: dict[str, Any]) -> str:
    if not isinstance(tool_input, dict):
        return ""
    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions:
        return ""
    answers = meta.get("answers")
    answers = answers if isinstance(answers, list) else []
    groups: list[str] = []
    for i, q in enumerate(questions):
        if not isinstance(q, dict):
            return ""  # unexpected shape: the generic JSON body renders instead
        groups.append("\n".join(_question_lines(q, answers[i] if i < len(answers) else None)))
    return "\n\n".join(groups)


def _tool_body(
    tool_name: str,
    tool_input: dict[str, Any] | None,
    output: str,
    diff_text: str,
    error: Any,
    meta: dict[str, Any],
) -> tuple[str | None, str]:
    """Body text + paint tag (``language``) for the TOOL block.

    ``shell`` tag = the delegate colorizes the leading "$ cmd" line; JSON
    input dumps stay only for tools with no better rendering (generic).
    ``read`` drops the JSON: its only field is the path, already in the
    header (and clickable through it).
    ``question`` tag = the questions tool rendered from input+answers
    (C18 family policy): the server's "User has answered..." boilerplate
    output is dropped, chosen options are marked instead.
    """
    parts: list[str] = []
    language: str | None = None
    if tool_name in _QUESTION_TOOLS:
        qbody = _question_body(tool_input, meta)
        if qbody:
            language = "question"
            parts.append(qbody)
            if error:
                parts.append(str(error))
            return language, "\n".join(parts)
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if tool_name in _COMMAND_TOOLS and isinstance(command, str) and command.strip():
        parts.append("$ " + command)
        language = "shell"
    elif tool_name != "read" and tool_input is not None and not diff_text:
        parts.append(json.dumps(tool_input, ensure_ascii=False, indent=None)[:800])
    if output:
        parts.append(output)
    if error:
        parts.append(str(error))
    return language, "\n".join(p for p in parts if p)


# ------------------------------------------------------------- console debug
def render_cards(
    cards: list[MessageCard],
    *,
    width: int = 96,
    expand_collapsed: bool = False,
    preview_chars: int = 150,
) -> str:
    """ASCII rendering used by the CLI demo and tests (the GUI delegate paints
    the same tree in Этап 3)."""

    def clip(text: str) -> str:
        text = text.replace("\r", "")
        first = text.splitlines()
        out = first[0][:preview_chars]
        if len(text) > len(out) or len(first) > 1:
            out += f"… (+{len(text) - len(first[0])} chars)"
        return out

    lines: list[str] = []

    def render_block(block: BlockNode, indent: str) -> None:
        marker = "▾" if (not block.collapsed or expand_collapsed) else "▸"
        head = f"{indent}{marker} {block.title or block.kind.value}"
        if block.status:
            head += f" [{block.status}]"
        lines.append(head)
        if block.collapsed and not expand_collapsed:
            return
        inner = indent + "  "
        if block.kind in (
            BlockKind.TEXT,
            BlockKind.REASONING,
            BlockKind.TOOL,
            BlockKind.DIFF,
            BlockKind.NOTICE,
        ):
            for line in (block.text or "").splitlines() or [""]:
                lines.append(f"{inner}{line[:width]}")
        for child in block.children:
            render_block(child, inner)

    for card in cards:
        meta_bits = []
        if card.meta.get("agent"):
            meta_bits.append(str(card.meta["agent"]))
        model = card.meta.get("model")
        if isinstance(model, dict):
            model_id = model.get("id") or model.get("modelID") or model.get("providerID")
            if model_id:
                meta_bits.append(str(model_id))
        if card.meta.get("cost"):
            meta_bits.append(f"${card.meta['cost']:.4f}")
        if card.meta.get("pending"):
            meta_bits.append("queued")
        if card.meta.get("streaming"):
            meta_bits.append("streaming")
        header = f"■ [{card.role}]" + (" " + " · ".join(meta_bits) if meta_bits else "")
        lines.append(header)
        if card.role in ("user", "system") and card.blocks:
            for block in card.blocks:
                lines.append(f"  {clip(block.text) or block.title}")
        else:
            for block in card.blocks:
                render_block(block, "  ")
        if card.meta.get("files"):
            lines.append(f"  · files: {', '.join(card.meta['files'])}")
    return "\n".join(lines)
