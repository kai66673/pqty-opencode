"""Shared message/content model used by the store and the card mapper.

Pure data (no Qt, no HTTP): the single place where raw API message dicts are
normalized and where segment index keys (``text:o<i>`` / ``reasoning:o<i>`` /
``tool:<call_id>``) are defined.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any


def seg_key_text(ordinal: int) -> str:
    return f"text:o{ordinal}"


def seg_key_reasoning(ordinal: int) -> str:
    return f"reasoning:o{ordinal}"


def seg_key_tool(tool_id: str) -> str:
    return f"tool:{tool_id}"


def stream_key(kind: str, ordinal: int) -> str:
    return seg_key_text(ordinal) if kind == "text" else seg_key_reasoning(ordinal)


@dataclass
class ContentSegment:
    """One streamed/history content block of an assistant message."""

    kind: str  # 'text' | 'reasoning' | 'tool'
    key: str  # stable index key within the message
    ordinal: int | None = None  # stream ordinal for text/reasoning
    tool_id: str | None = None
    tool_name: str | None = None
    status: str = "streaming"  # text-ish: streaming|completed;
    # tool: streaming|running|completed|error
    text: str = ""  # streamed/full text for text-ish kinds
    input: dict[str, Any] | None = None  # parsed tool input
    input_raw: str = ""  # raw streamed tool input JSON
    output_items: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    executed: bool | None = None
    full: bool = False  # content came from history/refetch (authoritative)

    @property
    def output_text(self) -> str:
        parts = [item.get("text", "") for item in self.output_items if item.get("type") == "text"]
        if self.error:
            parts.append(self.error)
        return "\n".join(p for p in parts if p)

    def as_plain(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key": self.key,
            "ordinal": self.ordinal,
            "tool_id": self.tool_id,
            "tool_name": self.tool_name,
            "status": self.status,
            "text": self.text,
            "input": self.input,
            "input_raw": self.input_raw,
            "output": self.output_text,
            "output_items": self.output_items,
            "meta": self.meta,
            "error": self.error,
            "executed": self.executed,
        }


@dataclass
class MessageRecord:
    """Normalized message state, indexed by ``id`` inside a session."""

    id: str
    type: str  # user|assistant|system|shell|synthetic|...
    order: float = 0.0
    text: str = ""  # user/system plain text
    agent: str | None = None
    model: dict[str, Any] | None = None
    finish: str | None = None
    cost: float | None = None
    tokens: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    files: list[str] = field(default_factory=list)
    pending: bool = False  # queued in inbox, not yet part of history
    streaming: bool = False
    content: list[ContentSegment] = field(default_factory=list)
    attachments: dict[str, list[Any]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    def segment(self, key: str) -> ContentSegment | None:
        for seg in self.content:
            if seg.key == key:
                return seg
        return None

    def ensure_segment(self, kind: str, key: str, **defaults: Any) -> ContentSegment:
        seg = self.segment(key)
        if seg is None:
            seg = ContentSegment(kind=kind, key=key, **defaults)
            self.content.append(seg)
        return seg

    def as_plain(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "created": self.order,
            "text": self.text,
            "agent": self.agent,
            "model": self.model,
            "finish": self.finish,
            "cost": self.cost,
            "tokens": self.tokens,
            "error": self.error,
            "files": self.files,
            "pending": self.pending,
            "streaming": self.streaming,
            "attachments": self.attachments,
            "content": [seg.as_plain() for seg in self.content],
        }


def normalize_raw(raw: dict[str, Any]) -> MessageRecord:
    """Normalize one raw API message dict into a :class:`MessageRecord`.

    Assistant content keys follow the per-kind ordinal scheme used by the store
    (``text:o0`` = first text part, ``reasoning:o1`` = second reasoning part,
    ``tool:<id>``), which keeps history and live streaming indexable together.
    """
    rec = MessageRecord(
        id=raw.get("id", ""),
        type=raw.get("type", "user"),
        order=float((raw.get("time") or {}).get("created") or 0),
        text=raw.get("text", "") or "",
        agent=raw.get("agent"),
        model=raw.get("model"),
        finish=raw.get("finish"),
        cost=raw.get("cost"),
        tokens=raw.get("tokens"),
        error=raw.get("error"),
        files=((raw.get("snapshot") or {}).get("files")) or [],
        raw=raw,
    )
    for kind in ("files", "agents", "skills"):
        if raw.get(kind):
            rec.attachments[kind] = raw[kind]
    if rec.type == "assistant":
        per_kind: dict[str, int] = {"text": 0, "reasoning": 0}
        for item in raw.get("content", []) or []:
            kind = item.get("type")
            if kind in ("text", "reasoning"):
                ordinal = per_kind[kind]
                per_kind[kind] += 1
                rec.content.append(
                    ContentSegment(
                        kind=kind,
                        key=stream_key(kind, ordinal),
                        ordinal=ordinal,
                        text=item.get("text", "") or "",
                        status="completed",
                        full=True,
                    )
                )
            elif kind == "tool":
                rec.content.append(tool_segment_from_raw(item))
        if not rec.finish:
            rec.streaming = True
    return rec


def tool_segment_from_raw(item: dict[str, Any]) -> ContentSegment:
    state = item.get("state") or {}
    seg = ContentSegment(
        kind="tool",
        key=seg_key_tool(item.get("id", "")),
        tool_id=item.get("id", ""),
        tool_name=item.get("name"),
        status=state.get("status", "completed"),
        input=state.get("input"),
        input_raw=json.dumps(state.get("input"), ensure_ascii=False)
        if state.get("input") is not None
        else "",
        # canonical result carrier in V2 is state.content[] (measured 644/645
        # real completed tools; state.output string is always empty there but
        # declared in the types) - fall back to it when a server variant sets
        # only the string, so tool output can never silently vanish
        output_items=(state.get("content") or [])
        or (
            [{"type": "text", "text": state["output"]}]
            if isinstance(state.get("output"), str) and state["output"]
            else []
        ),
        meta=state.get("metadata") or {},
        executed=item.get("executed"),
        full=True,
    )
    if state.get("status") == "error":
        err = state.get("error")
        seg.error = (err.get("message") if isinstance(err, dict) else str(err)) or "error"
    return seg


def now_ms() -> float:
    return time.time() * 1000
