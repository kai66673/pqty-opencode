"""Console demo for the OpenCode V2 client (no GUI): connect, stream events,
build cards. Этап 1+2 acceptance demo.

Run against the shared OpenCode service::

    python -m opencode_qt.demo                      # list sessions, show one history
    python -m opencode_qt.demo --session ses_...    # explicit session
    python -m opencode_qt.demo --prompt "2+2?"     # throwaway session + live prompt
    python -m opencode_qt.demo --managed           # spawn `opencode serve` instead

Readiness criteria from the plan: the app reaches the server, receives events
in the console **without duplicates**, and any session history decomposes into
nested blocks (subagents with ``--children``).
"""

# pyright: reportUnusedCallResult=false
# (argparse.add_argument / QCoreApplication.exec / signal .connect all
#  return values we intentionally ignore)

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

from PySide6.QtCore import QCoreApplication, QTimer

from .api import OpenCodeClient
from .cards import render_cards
from .logging_setup import setup_logging
from .server import ManagedServer, ServerDiscoveryError, ServerInfo, discover_service
from .sse import SSEWorker
from .store import OpenCodeSessionStore


def _compact(data: dict[str, Any], limit: int = 60) -> str:
    for key in ("delta", "text", "message", "title"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return repr(value[:limit])
    keys = [k for k in data if k != "sessionID"]
    return ",".join(keys[:4])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="opencode_qt.demo", description=__doc__)
    parser.add_argument("--url", help="explicit server URL (skips discovery)")
    parser.add_argument(
        "--server-password",
        dest="server_pw",
        default=None,
        help="server Basic-auth value (with --url)",
    )
    parser.add_argument("--managed", action="store_true", help="spawn a dedicated `opencode serve`")
    parser.add_argument(
        "--directory", default=None, help="project directory to scope sessions/events"
    )
    parser.add_argument("--session", help="session id to load")
    parser.add_argument("--new", action="store_true", help="create a throwaway session")
    parser.add_argument("--keep", action="store_true", help="do not delete --new session")
    parser.add_argument("--prompt", help="prompt to send to the session")
    parser.add_argument(
        "--children", action="store_true", help="also load subagent child sessions (level 2 cards)"
    )
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--read-timeout", type=float, default=20.0)
    parser.add_argument(
        "--quiet-events", action="store_true", help="do not print delta events one per line"
    )
    parser.add_argument("--gui", action="store_true", help="open the live chat view (Этап 3)")
    parser.add_argument(
        "--chat",
        action="store_true",
        help="with --gui: interactive widget with input/permissions (Этап 4)",
    )
    parser.add_argument(
        "--screenshot",
        metavar="PATH",
        default=None,
        help="with --gui: grab the widget after ~6s, save it and quit",
    )
    args = parser.parse_args(argv)
    if (args.screenshot and not args.gui) or (args.chat and not args.gui):
        parser.error("--screenshot requires --gui")
    # the demo's own console narration stays print (it IS its UI); this only
    # wires the library's own diagnostics (D24), relevant once --gui mounts
    # real widgets and their DEBUG paths (press/audit) start firing
    setup_logging()

    if args.gui:
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication(sys.argv)
    else:
        app = QCoreApplication.instance() or QCoreApplication(sys.argv)

    # ---- connect -----------------------------------------------------------
    managed: ManagedServer | None = None
    info: ServerInfo
    try:
        if args.url:
            info = ServerInfo(url=args.url, auth_value=args.server_pw or None, source="manual")
        elif args.managed:
            managed = ManagedServer(directory=args.directory)
            info = managed.start()
        else:
            info = discover_service()
    except ServerDiscoveryError as exc:
        print(f"[demo] server discovery failed: {exc}", file=sys.stderr)
        return 2
    print(f"[demo] server: {info.url} (source={info.source}, version={info.version})")

    client = OpenCodeClient(info)
    store = OpenCodeSessionStore(client, directory=args.directory)
    worker = SSEWorker(client.stream_client(read_timeout=args.read_timeout))
    store.attach_worker(worker)

    state: dict[str, Any] = {"session": None, "new_session": None, "stream_chars": 0}

    def on_connection(status: str) -> None:
        print(f"[sse] {status}")

    def on_event(evt: dict[str, Any]) -> None:
        etype = evt.get("type", "")
        data = evt.get("data") or {}
        sid = data.get("sessionID") or ""
        if args.quiet_events and etype.endswith(".delta"):
            return
        print(f"[evt] {etype:38s} {sid[:22]:22s} {_compact(data)}")
        if etype == "session.text.delta" and (not state["session"] or sid == state["session"]):
            delta = str(data.get("delta", ""))
            state["stream_chars"] += len(delta)
            sys.stdout.write(delta)
            sys.stdout.flush()
        target = state["session"]
        if (
            target
            and sid == target
            and etype
            in (
                "session.execution.succeeded",
                "session.execution.failed",
                "session.execution.interrupted",
            )
        ):
            QTimer.singleShot(300, app.quit)

    def on_error(message: str) -> None:
        print(f"[store-error] {message}", file=sys.stderr)

    store.connectionChanged.connect(on_connection)
    store.eventReceived.connect(on_event)
    store.storeError.connect(on_error)

    # ---- session list ------------------------------------------------------
    try:
        sessions = store.refresh_session_list(force=True)
    except Exception as exc:
        print(f"[demo] cannot list sessions: {exc}", file=sys.stderr)
        return 3
    print(f"[demo] top-level sessions ({len(sessions)}):")
    for s in sessions[:15]:
        title = (s.get("title") or "").strip() or "<untitled>"
        print(f"  {s['id']}  {title[:50]}")

    # ---- pick / create session ---------------------------------------------
    session_id: str | None = args.session
    if args.new:
        created = client.create_session(
            title=f"oc-qt-demo {int(time.time())}", directory=args.directory
        )
        state["new_session"] = created["id"]
        session_id = created["id"]
        print(f"[demo] created session {session_id}")
    if not session_id and not args.prompt:
        session_id = sessions[0]["id"] if sessions else None
        if session_id:
            print(f"[demo] using latest session {session_id}")
    state["session"] = session_id

    worker.start()

    def dump_cards(sid: str) -> None:
        cards = store.build_cards(sid, include_children=args.children)
        print("\n[demo] cards:")
        print(render_cards(cards))

    if session_id:
        store.load_session(session_id)
        dump_cards(session_id)

    # ---- optional live GUI (Этап 3) -----------------------------------------
    if args.gui:
        from .chat_controller import ChatController
        from .chat_view import ChatListView

        controller = ChatController(store)
        if session_id:
            controller.set_session(session_id)
            controller.schedule(immediate=True)  # history may already be loaded
        from PySide6.QtWidgets import QVBoxLayout, QWidget

        window = QWidget()
        window.setWindowTitle("opencode-qt demo")
        window.resize(900, 680)
        # a real layout, not fixed geometry: tiling WMs force the window to
        # the workspace size and the view must follow
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        if args.chat:
            from .chat_widget import OpenCodeChatWidget

            chat = OpenCodeChatWidget(store, controller)
            layout.addWidget(chat)
            if session_id:
                chat.set_session(session_id)
        else:
            chat_view = ChatListView(controller)
            layout.addWidget(chat_view)
        window.show()
        if args.screenshot:

            def _snap() -> None:
                pixmap = window.grab()
                pixmap.save(args.screenshot)
                print(
                    f"[demo] screenshot -> {args.screenshot} ({pixmap.width()}x{pixmap.height()})"
                )
                app.quit()

            QTimer.singleShot(int(min(args.timeout, 6.0) * 1000), _snap)

    if args.prompt and session_id:
        client.prompt(session_id, args.prompt)
        print(f"[demo] prompt queued for {session_id}, streaming:")

    # a plain --gui window must stay open until the user closes it; the
    # screenshot mode and the console demo keep the timeout-based exit
    if not args.gui or args.screenshot:
        QTimer.singleShot(int(args.timeout * 1000), app.quit)
    try:
        app.exec()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop()
        if state["new_session"] and not args.keep:
            try:
                client.delete_session(state["new_session"])
                print(f"[demo] deleted throwaway session {state['new_session']}")
            except Exception:
                pass
        client.close()
        if managed is not None:
            managed.stop()
    if args.prompt and state["session"]:
        print("\n[demo] final state:")
        dump_cards(state["session"])
        print(
            f"[demo] streamed {state['stream_chars']} chars live; "
            "compare with the TEXT blocks above for duplicates/losses"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
