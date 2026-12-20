"""Unit tests for the host-context protocol / attachment builder (no Qt)."""

from __future__ import annotations

import base64
from pathlib import Path

from opencode_qt.context import (
    ChatContextProvider,
    ContextDiagnostic,
    ContextPolicy,
    ContextSelection,
    build_attachments,
)


class FakeProvider:
    def __init__(
        self,
        current: str | None = None,
        sel: ContextSelection | None = None,
        diags: list[ContextDiagnostic] | None = None,
    ) -> None:
        self._current: str | None = current
        self._sel: ContextSelection | None = sel
        self._diags: list[ContextDiagnostic] = diags or []

    def current_file(self) -> str | None:
        return self._current

    def selection(self) -> ContextSelection | None:
        return self._sel

    def diagnostics(self) -> list[ContextDiagnostic]:
        return list(self._diags)


class BrokenProvider(FakeProvider):
    def selection(self) -> ContextSelection | None:
        raise RuntimeError("editor exploded")

    def current_file(self) -> str | None:
        raise RuntimeError("editor exploded")


def test_empty_provider_no_attachments() -> None:
    assert build_attachments(FakeProvider()) == []
    assert isinstance(FakeProvider(), ChatContextProvider)


def test_provider_protocol_is_structural() -> None:
    class Duck:
        def current_file(self) -> str | None:
            return None

        def selection(self) -> ContextSelection | None:
            return None

        def diagnostics(self) -> list[ContextDiagnostic]:
            return []

    assert isinstance(Duck(), ChatContextProvider)
    assert not isinstance(object(), ChatContextProvider)


def test_selection_becomes_range_uri(tmp_path: Path) -> None:
    f = tmp_path / "mod.py"
    _ = f.write_text("a\nb\nc\n", encoding="utf-8")
    att = build_attachments(FakeProvider(sel=ContextSelection(str(f), 2, 3, text="b\nc")))
    assert len(att) == 1
    a = att[0]
    assert a.kind == "selection"
    assert a.uri == f"file://{f}?start=2&end=3"
    assert a.name == "mod.py:L2-3"
    assert a.to_prompt_file() == {"uri": a.uri, "name": "mod.py:L2-3"}
    # the same file is NOT additionally attached whole (opt-in ambient policy)
    att2 = build_attachments(
        FakeProvider(current=str(f), sel=ContextSelection(str(f), 1, 2)),
        ContextPolicy(attach_current_file=True),
    )
    assert [x.kind for x in att2] == ["selection"]
    # ...and under the DEFAULT policy an open file alone attaches nothing
    assert build_attachments(FakeProvider(current=str(f))) == []


def test_swapped_and_single_line_selections(tmp_path: Path) -> None:
    f = tmp_path / "one.txt"
    _ = f.write_text("x\ny\n", encoding="utf-8")
    a = build_attachments(FakeProvider(sel=ContextSelection(str(f), 5, 2)))[0]
    assert a.uri.endswith("?start=2&end=5")
    b = build_attachments(FakeProvider(sel=ContextSelection(str(f), 2, 2)))[0]
    assert b.uri.endswith("?start=2&end=2")
    assert b.name.endswith(":L2")


def test_path_with_spaces_is_percent_encoded(tmp_path: Path) -> None:
    f = tmp_path / "with space.md"
    _ = f.write_text("x\n", encoding="utf-8")
    pol = ContextPolicy(attach_current_file=True)
    a = build_attachments(FakeProvider(current=str(f)), pol)[0]
    assert " " not in a.uri
    assert a.uri == f"file://{tmp_path}/with%20space.md"


def test_whole_file_only_when_missing_or_small(tmp_path: Path) -> None:
    big = tmp_path / "big.py"
    _ = big.write_bytes(b"x" * 2000)
    pol = ContextPolicy(max_file_bytes=1000, attach_current_file=True)
    assert build_attachments(FakeProvider(current=str(big)), pol) == []
    assert (
        build_attachments(
            FakeProvider(current=str(big)), ContextPolicy(attach_current_file=True)
        ).__len__()
        == 1
    )
    # missing/deleted file is skipped
    assert (
        build_attachments(
            FakeProvider(current=str(tmp_path / "gone.py")), ContextPolicy(attach_current_file=True)
        )
        == []
    )


def test_diagnostics_data_uri_roundtrip() -> None:
    diags = [
        ContextDiagnostic("src/a.py", 10, "error", "undefined name"),
        ContextDiagnostic("src/a.py", 12, "warn", ""),
    ]
    a = build_attachments(FakeProvider(diags=diags))[0]
    assert a.kind == "diagnostics" and a.name == "diagnostics.txt"
    assert a.uri.startswith("data:text/plain;base64,")
    body = base64.b64decode(a.uri.split(",", 1)[1]).decode("utf-8")
    assert body.splitlines() == [
        "src/a.py:10: error: undefined name",
        "src/a.py:12: warn",
    ]


def test_deterministic_order_and_truncation(tmp_path: Path) -> None:
    f = tmp_path / "s.py"
    _ = f.write_text("1\n2\n", encoding="utf-8")
    provider = FakeProvider(
        current=str(f),
        sel=ContextSelection(str(tmp_path / "other.py"), 1, 1),
        diags=[ContextDiagnostic("x", 1, "err", "m")],
    )
    full = build_attachments(provider, ContextPolicy(attach_current_file=True))
    assert [a.kind for a in full] == ["selection", "file", "diagnostics"]
    pol = ContextPolicy(max_attachments=2, attach_current_file=True)
    assert [a.kind for a in build_attachments(provider, pol)] == ["selection", "file"]


def test_policy_switches_and_broken_provider(tmp_path: Path) -> None:
    f = tmp_path / "p.py"
    _ = f.write_text("q\n", encoding="utf-8")
    pol = ContextPolicy(attach_selection=False, attach_diagnostics=False, attach_current_file=True)
    only_file = build_attachments(
        FakeProvider(current=str(f), sel=ContextSelection(str(f), 1, 1)), pol
    )
    assert [a.kind for a in only_file] == ["file"]
    # provider exceptions must never break send
    assert build_attachments(BrokenProvider(diags=[ContextDiagnostic("x", 1)])) == (
        build_attachments(FakeProvider(diags=[ContextDiagnostic("x", 1)]))
    )
