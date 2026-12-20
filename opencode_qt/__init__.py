"""PySide6 widget for embedding an OpenCode agent (OpenCode V2 HTTP/SSE API).

Roadmap (see plan.txt):
  Этап 1 - server discovery + REST client + SSE worker + state store   [done]
  Этап 2 - turn grouping / part->block mapper (MessageCard/BlockNode)  [done]
  Этап 3 - chat view: model/controller/delegate/list                 [done]
  Этап 4 - session panel, permissions UX, sticky scroll               [done]
  Этап 5 - app integration (context attachments, click-to-open)       [in progress]
"""

from .api import OpenCodeAPIError, OpenCodeClient
from .cards import BlockKind, BlockNode, MessageCard, build_cards, render_cards
from .chat_app import ChatDemoWindow
from .chat_controller import ChatController
from .chat_delegate import RecursiveCardDelegate
from .chat_model import CardListModel, iter_blocks
from .chat_view import ChatListView
from .chat_widget import OpenCodeChatWidget
from .context import (
    ChatContextProvider,
    ContextAttachment,
    ContextDiagnostic,
    ContextPolicy,
    ContextSelection,
    build_attachments,
)
from .logging_setup import setup_logging
from .models import ContentSegment, MessageRecord, normalize_raw
from .server import (
    AUTH_USERNAME,
    ManagedServer,
    ServerDiscoveryError,
    ServerInfo,
    discover_service,
    verify_server,
)
from .sse import SSEWorker
from .store import AgentState, OpenCodeSessionStore, StoreClient

__all__ = [
    "AUTH_USERNAME",
    "AgentState",
    "BlockKind",
    "BlockNode",
    "CardListModel",
    "ChatContextProvider",
    "ChatController",
    "ChatDemoWindow",
    "ChatListView",
    "ContentSegment",
    "ContextAttachment",
    "ContextDiagnostic",
    "ContextPolicy",
    "ContextSelection",
    "ManagedServer",
    "MessageCard",
    "MessageRecord",
    "OpenCodeAPIError",
    "OpenCodeChatWidget",
    "OpenCodeClient",
    "OpenCodeSessionStore",
    "RecursiveCardDelegate",
    "SSEWorker",
    "ServerDiscoveryError",
    "ServerInfo",
    "StoreClient",
    "build_attachments",
    "build_cards",
    "discover_service",
    "iter_blocks",
    "normalize_raw",
    "render_cards",
    "setup_logging",
    "verify_server",
]

__version__ = "0.1.0"
