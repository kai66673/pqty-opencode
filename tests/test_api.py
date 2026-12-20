# pyright: reportPrivateUsage=false
"""HTTP-surface tests for OpenCodeClient via httpx.MockTransport (no server).

Focus: the B9 verbs - PATCH-rename and DELETE against the V2 contract
(live-probed on 2.6.4: 204 empty bodies; 404 carries a tagged JSON error).
"""

import json

import httpx
import pytest

from opencode_qt.api import OpenCodeAPIError, OpenCodeClient
from opencode_qt.server import ServerInfo


def _client(handler) -> OpenCodeClient:
    client = OpenCodeClient(ServerInfo(url="http://srv"))
    client._client = httpx.Client(base_url="http://srv", transport=httpx.MockTransport(handler))
    return client


def test_rename_session_patches_title_and_accepts_204() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(204)

    _client(handler).rename_session("ses_1", "новое имя")
    assert seen == {
        "method": "PATCH",
        "path": "/api/session/ses_1",
        "body": {"title": "новое имя"},
    }


def test_rename_session_surfaces_404_as_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "_tag": "SessionNotFoundError",
                "sessionID": "ses_gone",
                "message": "Session not found",
            },
        )

    with pytest.raises(OpenCodeAPIError) as excinfo:
        _client(handler).rename_session("ses_gone", "x")
    assert excinfo.value.status_code == 404
    assert excinfo.value.tag == "SessionNotFoundError"


def test_delete_session_accepts_204() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url.path}")
        return httpx.Response(204)

    _client(handler).delete_session("ses_9")
    assert seen == ["DELETE /api/session/ses_9"]


# ------------------------------------------------- lazy history paging (item 10)
def test_list_messages_tail_requests_desc_window_and_returns_chronological() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        # server shape (live-probed 2.6.6): newest first + cursor.next walks back
        return httpx.Response(
            200,
            json={"data": [{"id": "m3"}, {"id": "m2"}], "cursor": {"next": "CUR-OLD"}},
        )

    msgs, older = _client(handler).list_messages_tail("ses_1", limit=2)
    assert seen == [{"limit": "2", "order": "desc"}]
    assert [m["id"] for m in msgs] == ["m2", "m3"], "chronological for the store"
    assert older == "CUR-OLD"


def test_list_messages_page_sends_cursor_without_order() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [{"id": "m1"}], "cursor": {}})

    # order is offered but must be dropped: order+cursor together is 400
    page, older = _client(handler).list_messages_page(
        "ses_1", limit=100, cursor="CUR-OLD", order="asc"
    )
    assert seen == [{"limit": "100", "cursor": "CUR-OLD"}]
    assert [m["id"] for m in page] == ["m1"]
    assert older is None


def test_list_messages_paging_caps_limit_at_the_server_hard_stop() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [], "cursor": {}})

    _ = _client(handler).list_messages_tail("ses_1", limit=500)
    assert seen == [{"limit": "200", "order": "desc"}], (
        "2.6.6 rejects limit>200 with InvalidRequestError"
    )
