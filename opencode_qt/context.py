"""Host-context protocol and prompt-attachment builder (Этап 5.1).

The embedding application exposes what the user is looking at through a
structural protocol (:class:`ChatContextProvider`); on send, the widget turns
that into native V2 prompt attachments (verified live, see
``docs/api-v2-notes.md`` - "prompt-вложения"):

* a line selection -> ``file:///abs/path?start=N&end=M`` (the *server* reads
  the range itself - nothing is uploaded over the wire);
* the current file -> ``file:///abs/path`` (size-capped locally);
* diagnostics -> one ``data:text/plain;base64,...`` attachment.

Paths are resolved on the SERVER side (the server opens its own files), which
is fine for a same-machine shared server; for remote servers the semantics
are documented in ``docs/stage5-design.md``.
"""

from __future__ import annotations

import base64
import contextlib
import os
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote


@dataclass(frozen=True)
class ContextSelection:
    """A 1-based inclusive line range in ``path`` (absolute path)."""

    path: str
    start_line: int
    end_line: int
    text: str = ""  # optional: for chips/tooltips only, never sent


@dataclass(frozen=True)
class ContextDiagnostic:
    path: str
    line: int
    severity: str = "error"
    message: str = ""


@runtime_checkable
class ChatContextProvider(Protocol):
    """What the host editor knows about the user's focus at send-time."""

    def current_file(self) -> str | None: ...

    def selection(self) -> ContextSelection | None: ...

    def diagnostics(self) -> list[ContextDiagnostic]: ...


@dataclass
class ContextPolicy:
    attach_selection: bool = True
    #: whole current file. Off by default (user call on the C23 demo): opening
    #: a file to READ it (click-to-open) must not silently become a prompt
    #: attachment - explicit user attachments (📎/drop) are the way. Hosts that
    #: want IDE-style ambient context opt in with ``attach_current_file=True``.
    attach_current_file: bool = False
    attach_diagnostics: bool = True
    #: local pre-check for whole-file attachments (bytes)
    max_file_bytes: int = 512_000
    max_attachments: int = 4


@dataclass(frozen=True)
class ContextAttachment:
    """A resolved, sendable attachment (also what the chip strip renders)."""

    uri: str
    name: str  # short human label for the UI
    kind: str  # "selection" | "file" | "diagnostics"
    path: str | None = None
    start_line: int | None = None
    end_line: int | None = None

    def to_prompt_file(self) -> dict[str, Any]:
        """Wire form for ``POST /api/session/{id}/prompt`` ``files[]``."""
        return {"uri": self.uri, "name": self.name}


def _file_uri(path: str) -> str:
    return "file://" + quote(os.path.abspath(os.path.expanduser(path)))


def _label(path: str) -> str:
    return os.path.basename(path.rstrip("/")) or path


def file_attachment(path: str) -> ContextAttachment:
    """Send-ready attachment for one user-picked local file (C23): an
    absolute ``file://`` URI. Server side verified live: ``file://`` files
    outside the session directory are read and injected into the prompt."""
    abspath = os.path.abspath(os.path.expanduser(path))
    return ContextAttachment(_file_uri(abspath), _label(abspath), "file", abspath)


def build_attachments(
    provider: ChatContextProvider, policy: ContextPolicy | None = None
) -> list[ContextAttachment]:
    """Turn provider state into send-ready attachments (deterministic order:
    selection -> current file -> diagnostics).

    Pure and Qt-free so it is unit-testable in isolation. A provider method
    that raises is treated as "no context" (the editor must never break send).
    """
    pol = policy or ContextPolicy()
    out: list[ContextAttachment] = []
    selection_paths: set[str] = set()

    def _call(name: str, default: Any) -> Any:
        with contextlib.suppress(Exception):
            return getattr(provider, name)()
        return default

    if pol.attach_selection:
        sel = _call("selection", None)
        if sel is not None and sel.path:
            path = os.path.abspath(os.path.expanduser(sel.path))
            a, b = int(sel.start_line), int(sel.end_line)
            if a > b:
                a, b = b, a
            if a >= 1:
                uri = _file_uri(path)
                if b >= a:
                    uri += f"?start={a}&end={b}"
                else:  # degenerate single line
                    uri += f"?start={a}&end={a}"
                lines = f":L{a}-{b}" if b > a else f":L{a}"
                out.append(
                    ContextAttachment(uri, f"{_label(path)}{lines}", "selection", path, a, b)
                )
                selection_paths.add(path)

    if pol.attach_current_file:
        cur = _call("current_file", None)
        if cur:
            path = os.path.abspath(os.path.expanduser(cur))
            if (
                path not in selection_paths
                and os.path.isfile(path)
                and os.path.getsize(path) <= pol.max_file_bytes
            ):
                out.append(ContextAttachment(_file_uri(path), _label(path), "file", path))

    if pol.attach_diagnostics:
        diags = _call("diagnostics", []) or []
        if diags:
            body = "\n".join(
                f"{d.path}:{d.line}: {d.severity}: {d.message}".rstrip(": ") for d in diags
            )
            b64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
            out.append(
                ContextAttachment(f"data:text/plain;base64,{b64}", "diagnostics.txt", "diagnostics")
            )

    if pol.max_attachments > 0:
        out = out[: pol.max_attachments]
    return out
