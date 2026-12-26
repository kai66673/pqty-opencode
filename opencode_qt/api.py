"""Synchronous REST client for the OpenCode V2 HTTP API (verified against v2.5.1).

All endpoints live under ``/api/...`` (the V1-style ``/session`` paths are gone).
Key operations used by the widget:

* ``GET  /api/session``                     - list sessions (cursor pagination,
  ``parentID=null`` keeps top-level sessions only; ``search=`` filters by title,
  ``order=asc|desc`` sorts by ``time.updated`` - NOT by id/created)
* ``POST /api/session``                     - create session (``location.directory``
  picks the project; retries with the same ``id`` are safe)
* ``PATCH /api/session/{id}``               - rename (``{"title": ...}`` -> 204
  empty body; live probe 2.6.4; ``PUT`` is not routed)
* ``DELETE /api/session/{id}``              - delete (204; SSE then emits
  ``session.renamed`` / ``session.deleted`` - live probe 2.6.4)
* ``GET  /api/session/{id}/message``        - message history (content parts;
  cursor pagination: default order ``desc`` (newest first), ``cursor.next``
  continues in the first request's order, ``limit`` <= 200, ``order``+``cursor``
  together is 400 - see ``list_messages_tail``/``list_messages_page``)
* ``POST /api/session/{id}/prompt``         - queue a user message, start agent
  (returns immediately - "async" in V1 terms)
* ``POST /api/session/{id}/interrupt``      - stop generation ("abort" in V1 terms)
* ``GET  /api/session/{id}/permission``     - pending permission requests
* ``POST /api/session/{id}/permission/{rid}/reply`` - once / always / reject
* ``GET  /api/session/{id}/form``           - pending forms (agent questions)
* ``POST /api/session/{id}/form/{fid}/reply`` - ``{"answer": {key: value}}``
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx

from .server import ServerInfo

DEFAULT_MESSAGE_PAGE = 100
#: server-side hard cap of the ``limit`` query param on ``…/message``
#: (live probe 2.6.6: ``limit=250`` -> InvalidRequestError
#: "Expected a value less than or equal to 200")
MAX_MESSAGE_PAGE = 200


class OpenCodeAPIError(RuntimeError):
    """HTTP error from the OpenCode server (``_tag``/``message`` payload)."""

    status_code: int
    tag: str | None
    body: Any

    def __init__(self, status_code: int, tag: str | None, message: str, body: Any = None):
        super().__init__(f"HTTP {status_code} {tag or ''}: {message}".strip())
        self.status_code = status_code
        self.tag = tag
        self.body = body


def _check(resp: httpx.Response) -> httpx.Response:
    if resp.status_code < 400:
        return resp
    tag: str | None = None
    message = resp.reason_phrase or "error"
    body: Any = None
    try:
        body = resp.json()
        if isinstance(body, dict):
            tag = body.get("_tag")
            message = body.get("message") or message
    except ValueError:
        message = resp.text[:300] or message
    raise OpenCodeAPIError(resp.status_code, tag, message, body)


class OpenCodeClient:
    """Thin typed wrapper over ``httpx.Client``; thread-safety: use one client
    per thread (the SSE worker creates its own via :meth:`stream_client`)."""

    server: ServerInfo
    _client: httpx.Client

    def __init__(self, info: ServerInfo, timeout: float = 30.0):
        self.server = info
        self._client = httpx.Client(
            base_url=info.url.rstrip("/"),
            auth=info.auth,
            timeout=timeout,
        )

    # -- plumbing ------------------------------------------------------------
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenCodeClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return _check(self._client.get(path, params=_clean(params)))

    def _post(
        self, path: str, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None
    ) -> Any:
        return _check(self._client.post(path, params=_clean(params), json=_clean(body) or {}))

    def stream_client(self, read_timeout: float = 20.0) -> httpx.Client:
        """A separate client for the long-lived SSE stream.
        ``read_timeout`` must comfortably exceed the server's ~10s heartbeat."""
        return httpx.Client(
            base_url=self.server.url.rstrip("/"),
            auth=self.server.auth,
            timeout=httpx.Timeout(connect=10.0, read=read_timeout, write=10.0, pool=10.0),
        )

    # -- server --------------------------------------------------------------
    def fetch_info(self) -> dict[str, Any]:
        return self._get("/api/info").json()

    # -- sessions ------------------------------------------------------------
    def list_sessions(
        self,
        *,
        limit: int = 50,
        order: str = "desc",
        search: str | None = None,
        directory: str | None = None,
        top_level_only: bool = True,
        archived: bool = False,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of sessions. Returns ``(items, next_cursor_or_None)``.

        ``top_level_only`` sends ``parentID=null`` so child (subagent) sessions
        are excluded, matching the plan's "filter nested parentID".
        """
        params: dict[str, Any] = {
            "limit": str(limit),
            "archived": "true" if archived else "false",
        }
        if not cursor:  # the server rejects order + cursor together
            params["order"] = order
        if search:
            params["search"] = search
        if directory:
            params["directory"] = directory
        if top_level_only:
            params["parentID"] = "null"
        if cursor:
            params["cursor"] = cursor
        payload = self._get("/api/session", params).json()
        data = payload.get("data", [])
        next_cursor = (payload.get("cursor") or {}).get("next")
        return data, next_cursor

    def iter_sessions(self, **kwargs: Any) -> Iterator[dict[str, Any]]:
        cursor: str | None = None
        while True:
            page, cursor = self.list_sessions(cursor=cursor, **kwargs)
            yield from page
            if not cursor or not page:
                return

    def list_child_sessions(
        self, parent_id: str, *, directory: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"parentID": parent_id, "limit": str(limit)}
        if directory:
            params["directory"] = directory
        return self._get("/api/session", params).json().get("data", [])

    def create_session(
        self,
        *,
        session_id: str | None = None,
        title: str | None = None,
        parent_id: str | None = None,
        directory: str | None = None,
        agent: str | None = None,
        model: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": session_id,
            "parentID": parent_id,
            "title": title,
            "agent": agent,
            "model": model,
            "metadata": metadata,
        }
        if directory:
            body["location"] = {"directory": directory}
        return self._post("/api/session", body).json()["data"]

    def rename_session(self, session_id: str, title: str) -> None:
        """Rename via ``PATCH /api/session/{id}`` ``{"title": ...}`` - 204,
        empty body (live probe on 2.6.4; the SSE ``session.renamed`` event
        follows). ``PUT`` returns 404, PATCH is the only rename verb."""
        _ = _check(self._client.patch(f"/api/session/{session_id}", json={"title": title}))

    def delete_session(self, session_id: str) -> None:
        _ = _check(self._client.delete(f"/api/session/{session_id}"))

    def set_session_model(self, session_id: str, provider_id: str, model_id: str) -> None:
        """Switch the session's model: ``POST /api/session/{id}/model`` with
        ``{"model": {"id", "providerID"}}`` (live OpenAPI on 2.6.7). The prompt
        endpoint carries no model field, so a session-level switch is the only
        verb - the pick must fire here, not ride the next prompt."""
        _ = _check(
            self._client.post(
                f"/api/session/{session_id}/model",
                json={"model": {"id": model_id, "providerID": provider_id}},
            )
        )

    def list_models(self) -> list[dict[str, Any]]:
        return self._get("/api/model").json().get("data", [])

    def active_sessions(self) -> set[str]:
        payload = self._get("/api/session/active").json()
        return set(payload.get("data", {}).keys())

    # -- messages ------------------------------------------------------------
    def list_messages_page(
        self,
        session_id: str,
        *,
        limit: int = DEFAULT_MESSAGE_PAGE,
        order: str | None = None,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of history: ``(items, next_cursor_or_None)``.

        Live-probed on 2.6.6: the default order is ``desc`` (newest first);
        the cursor object carries ``{previous, next}`` and ``next`` continues
        in the ORDER OF THE FIRST REQUEST (the cursor embeds it) - so walking
        ``next`` after an ``order=desc`` page walks older and older messages.
        ``order``+``cursor`` together is 400, hence ``order`` is only sent
        when there is no cursor; ``limit`` is capped at 200 server-side.
        """
        params: dict[str, Any] = {"limit": str(min(limit, MAX_MESSAGE_PAGE))}
        if not cursor and order:  # the server rejects order + cursor together
            params["order"] = order
        if cursor:
            params["cursor"] = cursor
        payload = self._get(f"/api/session/{session_id}/message", params).json()
        return payload.get("data", []), (payload.get("cursor") or {}).get("next")

    def list_messages_tail(
        self, session_id: str, *, limit: int = MAX_MESSAGE_PAGE
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Newest ``limit`` messages in chronological order, plus the cursor
        that walks further BACK (``None`` when the tail already reaches the
        session start) - the lazy-history entry point (ROADMAP item 10)."""
        page, older = self.list_messages_page(session_id, limit=limit, order="desc")
        return list(reversed(page)), older

    def list_messages(
        self,
        session_id: str,
        *,
        limit: int = DEFAULT_MESSAGE_PAGE,
        order: str = "asc",
        max_total: int = 20000,
    ) -> list[dict[str, Any]]:
        """Full history, transparently following ``cursor.next``."""
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(out) < max_total:
            page, cursor = self.list_messages_page(
                session_id, limit=min(limit, max_total - len(out)), order=order, cursor=cursor
            )
            out.extend(page)
            if not cursor or not page:
                break
        return out

    def get_message(self, session_id: str, message_id: str) -> dict[str, Any]:
        payload = self._get(f"/api/session/{session_id}/message/{message_id}").json()
        return payload.get("data", payload)

    # -- running the agent ---------------------------------------------------
    def prompt(
        self,
        session_id: str,
        text: str,
        *,
        message_id: str | None = None,
        files: list[dict[str, Any]] | None = None,
        agents: list[dict[str, Any]] | None = None,
        skills: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Queue a user message and start the agent; returns once queued.

        Pass a stable ``message_id`` (``msg_``-prefixed) to make retries idempotent."""
        body: dict[str, Any] = {"text": text}
        if message_id:
            body["id"] = message_id
        if files:
            body["files"] = files
        if agents:
            body["agents"] = agents
        if skills:
            body["skills"] = skills
        return self._post(f"/api/session/{session_id}/prompt", body).json()["data"]

    def interrupt(self, session_id: str, *, resume: bool = False) -> dict[str, Any]:
        return self._post(
            f"/api/session/{session_id}/interrupt", params={"resume": "true" if resume else "false"}
        ).json()

    # -- permissions ---------------------------------------------------------
    def list_permissions(self, session_id: str) -> list[dict[str, Any]]:
        return self._get(f"/api/session/{session_id}/permission").json().get("data", [])

    def reply_permission(
        self, session_id: str, request_id: str, decision: str, message: str | None = None
    ) -> None:
        if decision not in ("once", "always", "reject"):
            raise ValueError(f"invalid permission decision: {decision!r}")
        body: dict[str, Any] = {"decision": decision}
        if message is not None:
            body["message"] = message
        self._post(f"/api/session/{session_id}/permission/{request_id}/reply", body)

    # -- forms (agent questions; verified live against v2.6.4) -----------------
    def list_forms(self, session_id: str) -> list[dict[str, Any]]:
        """Pending (unanswered) forms of a session - ``Form.Info[]``."""
        return self._get(f"/api/session/{session_id}/form").json().get("data", [])

    def get_form(self, session_id: str, form_id: str) -> dict[str, Any]:
        """One form with its settled state (``Form.Detail``) - for history checks."""
        return self._get(f"/api/session/{session_id}/form/{form_id}").json()["data"]

    def reply_form(self, session_id: str, form_id: str, answer: dict[str, Any]) -> None:
        """Submit answers keyed by ``field.key``; server answers 204-no-content."""
        self._post(f"/api/session/{session_id}/form/{form_id}/reply", {"answer": answer})


def _clean(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if data is None:
        return None
    return {k: v for k, v in data.items() if v is not None}
