"""Background SSE subscriber (Этап 1.2).

``SSEWorker`` keeps a long-lived ``GET /api/event`` connection via
``httpx.stream`` inside a ``QThread`` and re-emits every parsed event as a Qt
signal. Stopping never uses ``QThread.terminate()``: a flag plus closing the
HTTP client (backstopped by a read timeout) ends the loop cleanly.

Note (verified against the v2.5.1 server): the V2 ``/api/event`` stream has no
``directory`` query filter and covers *all* server locations - filter by
``event["location"]["directory"]`` on the client (the store does this). The
stream is "volatile": a slow consumer or a network blip drops events, so
auto-reconnect plus store-side reconciliation (see :mod:`opencode_qt.store`)
is mandatory.
"""

from __future__ import annotations

import contextlib
import json
import threading
from typing import Any

import httpx
from PySide6.QtCore import QThread, Signal


class SSEWorker(QThread):
    """Emits ``eventReceived(dict)`` for every SSE event payload:
    ``{"id", "type", "created", "location", "data", ...}``.
    """

    eventReceived: Signal = Signal(dict)  # one parsed SSE event
    connectionChanged: Signal = Signal(str)  # "connected" | "reconnecting" | "stopped"

    _client: httpx.Client
    _params: dict[str, str | list[str]] | None
    _read_timeout: float
    _max_backoff: float
    _stop: threading.Event

    def __init__(
        self,
        client: httpx.Client,
        *,
        types: list[str] | None = None,
        read_timeout: float = 20.0,
        max_backoff: float = 10.0,
        parent: Any | None = None,
    ):
        super().__init__(parent)
        self._client = client
        self._params = {"types": types} if types else None
        self._read_timeout = read_timeout
        self._max_backoff = max_backoff
        self._stop = threading.Event()

    # -- QThread ------------------------------------------------------------
    def run(self) -> None:
        backoff = 0.5
        while not self._stop.is_set():
            try:
                with self._client.stream("GET", "/api/event", params=self._params) as resp:
                    _ = resp.raise_for_status()
                    self.connectionChanged.emit("connected")
                    backoff = 0.5
                    for line in resp.iter_lines():
                        if self._stop.is_set():
                            break
                        if not line or not line.startswith("data:"):
                            continue  # keep-alives / comments / multi-line fields
                        try:
                            event = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        if isinstance(event, dict):
                            self.eventReceived.emit(event)
            except Exception:
                pass  # fall through to reconnect handling below
            if self._stop.is_set():
                break
            self.connectionChanged.emit("reconnecting")
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 2.0, self._max_backoff)
        self.connectionChanged.emit("stopped")

    def stop(self, wait_ms: int = 15000) -> bool:
        """Request shutdown and wait. Safe to call from any thread.

        The OpenCode server emits ``: heartbeat`` SSE comments roughly every
        10s, so the blocked read wakes up soon and the loop exits via the
        stop flag - no ``terminate()`` needed.
        """
        self._stop.set()
        # Closing the pool closes the socket, which unblocks ``iter_lines``;
        # the read timeout is the backstop if that doesn't interrupt the recv.
        with contextlib.suppress(Exception):
            self._client.close()
        return self.wait(wait_ms)
