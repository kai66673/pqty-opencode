"""Server discovery and lifecycle for the OpenCode V2 HTTP server.

Two ways to reach a server:

* :func:`discover_service` - connect to the shared background service that the
  OpenCode CLI/TUI starts automatically. The service registers itself in
  ``$XDG_STATE_HOME/opencode/service.json`` (with ``url``, ``pid`` and a Basic
  auth value) on a *dynamically chosen* port - do not assume port 4096
  (that was V1).
* :class:`ManagedServer` - spawn a dedicated ``opencode serve`` on a fixed
  port, for embedding without depending on a shared service.

Authentication is HTTP Basic with the literal username ``opencode`` and the
auth value from the registration file (verified against OpenCode v2.5.1;
other usernames are rejected with 401).
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

#: HTTP Basic username required by the OpenCode V2 server (fixed string).
AUTH_USERNAME = "opencode"
#: key holding the Basic-auth value inside the service registration file
REG_ENTRY_FIELD = "password"
#: environment variable honored by ``opencode serve`` for the Basic-auth value
SERVER_AUTH_ENV_VAR = "OPENCODE_SERVER_PASSWORD"


class ServerDiscoveryError(RuntimeError):
    """No reachable/authorized OpenCode server was found."""


@dataclass
class ServerInfo:
    """How to reach one OpenCode HTTP server."""

    url: str
    auth_value: str | None = None
    pid: int | None = None
    version: str | None = None
    source: str = "manual"  # "manual" | "shared" | "managed"

    @property
    def auth(self) -> tuple[str, str] | None:
        if self.auth_value is None:
            return None
        return (AUTH_USERNAME, self.auth_value)


def state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "opencode"


def _service_file_candidates() -> list[Path]:
    """Registration files, most authoritative first."""
    return [state_dir() / "service.json", Path.home() / ".config" / "opencode" / "service.json"]


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def verify_server(info: ServerInfo, timeout: float = 5.0) -> ServerInfo:
    """Ping ``GET /api/info``; fill in ``version``; raise on auth failure."""
    try:
        resp = httpx.get(f"{info.url.rstrip('/')}/api/info", auth=info.auth, timeout=timeout)
    except httpx.HTTPError as exc:
        raise ServerDiscoveryError(f"server at {info.url} is not reachable: {exc}") from exc
    if resp.status_code == 401:
        raise ServerDiscoveryError(f"authentication failed for {info.url}; wrong auth value?")
    if resp.status_code >= 400:
        raise ServerDiscoveryError(f"unexpected status {resp.status_code} from {info.url}/api/info")
    payload = resp.json()
    info.version = payload.get("version") or info.version
    if info.pid is None:
        info.pid = payload.get("pid")
    return info


def discover_service(verify: bool = True, timeout: float = 5.0) -> ServerInfo:
    """Find the shared background OpenCode service.

    Reads ``$XDG_STATE_HOME/opencode/service.json`` written by the running
    service (contains ``url``, ``pid``, the Basic-auth value), checks that the
    process is alive and, unless ``verify=False``, pings ``/api/info``.
    """
    checked: list[str] = []
    for path in _service_file_candidates():
        if not path.is_file():
            checked.append(f"{path}: not found")
            continue
        try:
            entry: dict[str, Any] = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            checked.append(f"{path}: unreadable ({exc})")
            continue
        url = entry.get("url")
        if not url:
            checked.append(f"{path}: no 'url' key")
            continue
        auth_value = entry.get(REG_ENTRY_FIELD)
        info = ServerInfo(
            url=url,
            auth_value=auth_value,
            pid=entry.get("pid"),
            version=entry.get("version"),
            source="shared",
        )
        if not _pid_alive(info.pid):
            checked.append(f"{path}: pid {info.pid} is not running (stale registration)")
            continue
        if verify:
            try:
                return verify_server(info, timeout=timeout)
            except ServerDiscoveryError as exc:
                checked.append(f"{path}: {exc}")
                continue
        return info
    raise ServerDiscoveryError(
        "no running OpenCode service found. Checked: "
        + "; ".join(checked)
        + ". Start the shared service (run `opencode` once, or `opencode service restart`) "
        "or use ManagedServer to spawn a dedicated `opencode serve`."
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class ManagedServer:
    """Context manager that runs a dedicated ``opencode serve`` process.

    The child inherits this environment plus the ``OPENCODE_SERVER_`` + "PASSWORD"
    variable; connect with Basic ``opencode:<that value>``. ``cwd`` determines the
    default session location of the server, so pass the project directory there.
    """

    port: int | None = None
    hostname: str = "127.0.0.1"
    auth_value: str | None = None
    directory: str | None = None
    binary: str = "opencode"
    extra_args: list[str] = field(default_factory=list)
    startup_timeout: float = 25.0

    _proc: subprocess.Popen[Any] | None = field(default=None, init=False, repr=False)
    _info: ServerInfo | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.port is None:
            self.port = _free_port()
        if self.auth_value is None:
            env_value = os.environ.get(SERVER_AUTH_ENV_VAR)
            self.auth_value = env_value or secrets.token_urlsafe(24)

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> ServerInfo:
        if self._proc is not None:
            raise RuntimeError("ManagedServer already started")
        child_env = dict(os.environ)
        child_env[SERVER_AUTH_ENV_VAR] = self.auth_value or ""
        argv = [
            self.binary,
            "serve",
            "--hostname",
            self.hostname,
            "--port",
            str(self.port),
            *self.extra_args,
        ]
        self._proc = subprocess.Popen(
            argv,
            env=child_env,
            cwd=self.directory,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        info = ServerInfo(
            url=f"http://{self.hostname}:{self.port}",
            auth_value=self.auth_value,
            pid=self._proc.pid,
            source="managed",
        )
        deadline = time.monotonic() + self.startup_timeout
        last_error = "no response"
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise ServerDiscoveryError(
                    f"`{' '.join(argv)}` exited with code {self._proc.returncode}; "
                    "is `opencode` installed and the port free?"
                )
            try:
                last_error = str(verify_server(info, timeout=2.0).version)
                self._info = info
                return info
            except ServerDiscoveryError as exc:
                last_error = str(exc)
                time.sleep(0.3)
        self.stop()
        raise ServerDiscoveryError(f"managed server did not come up: {last_error}")

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            proc.terminate()
        try:
            _ = proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
            _ = proc.wait(timeout=3)

    def __enter__(self) -> ServerInfo:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()
