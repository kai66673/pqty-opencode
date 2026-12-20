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
