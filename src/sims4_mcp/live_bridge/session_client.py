"""Duplex loopback JSON-lines IPC hub and RPC client for Sims 4-ST.

The TS4 Bridge Mod (or CLI Mock Bridge) connects as a persistent TCP client
to ``BridgeSessionHub`` (default ``127.0.0.1:45792``).  Both sides exchange
newline-delimited JSON envelopes:

- ``{"type": "hello", "token": "...", "game_version": "...", "adapters": [...]}``
- ``{"type": "hello_ack", "ok": true, "ui_mode": "notification", ...}``
- ``{"type": "rpc", "id": "<uuid>", "method": "...", "params": {...}}``
- ``{"type": "rpc_result", "id": "<uuid>", "ok": true, "result": {...}}``
- ``{"type": "event", "event": "player_input", "data": {...}}``

An optional local control-plane listener (default ``127.0.0.1:45793``) lets
external processes (such as ``sims4-tc-mcp`` running over stdio/HTTP) forward
RPC calls to the active bridge managed by ``sims4-st-daemon``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from typing import Any, Awaitable, Callable

DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 45792
DEFAULT_CONTROL_PORT = 45793


def escape_scaleform_text(text: str) -> str:
    """Escape characters that break TS4 Scaleform HTML text widgets."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def paginate_reply(text: str, max_chars: int = 420) -> list[str]:
    """Split long replies cleanly on sentence/word boundaries for TS4 dialogs."""
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return [""]
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return [cleaned]

    pages: list[str] = []
    remaining = cleaned
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        split_at = -1
        for punct in (". ", "! ", "? ", "; ", "\n"):
            idx = window.rfind(punct)
            if idx >= max_chars // 3:
                split_at = max(split_at, idx + 1)
        if split_at == -1:
            idx = window.rfind(" ")
            split_at = idx if idx >= max_chars // 3 else max_chars
        pages.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        pages.append(remaining)
    return pages


class BridgeSessionHub:
    """Async TCP hub managing the connected TS4 Bridge (or CLI mock) and control port."""

    def __init__(
        self,
        host: str = DEFAULT_BRIDGE_HOST,
        port: int = DEFAULT_BRIDGE_PORT,
        control_port: int | None = DEFAULT_CONTROL_PORT,
        token: str = "",
        on_event: Callable[[str, dict], Awaitable[None]] | None = None,
        on_control: Callable[[str, dict], Awaitable[dict | None]] | None = None,
        ui_mode: str = "notification",
        observe_player_actions: bool = True,
        observe_cooldown_s: float = 3.0,
    ) -> None:
        self.host = host
        self.port = port
        self.control_port = control_port
        self.token = token
        self.on_event = on_event
        self.on_control = on_control
        self.ui_mode = ui_mode
        self.observe_player_actions = bool(observe_player_actions)
        self.observe_cooldown_s = max(0.0, float(observe_cooldown_s))

        self._bridge_server: asyncio.AbstractServer | None = None
        self._control_server: asyncio.AbstractServer | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[str, tuple[asyncio.Future, asyncio.StreamWriter]] = {}
        self._adapters: list[str] = []
        self._game_version: str = "unknown"
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    @property
    def adapters(self) -> list[str]:
        return list(self._adapters)

    @property
    def actual_port(self) -> int:
        if self._bridge_server and self._bridge_server.sockets:
            return self._bridge_server.sockets[0].getsockname()[1]
        return self.port

    @property
    def actual_control_port(self) -> int | None:
        if self._control_server and self._control_server.sockets:
            return self._control_server.sockets[0].getsockname()[1]
        return self.control_port

    async def start(self) -> None:
        if self.host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("BridgeSessionHub must bind loopback only")
        self._loop = asyncio.get_running_loop()
        max_line = 16 * 1024 * 1024
        self._bridge_server = await asyncio.start_server(
            self._handle_bridge_conn, self.host, self.port, limit=max_line
        )
        if self.control_port is not None:
            self._control_server = await asyncio.start_server(
                self._handle_control_conn, self.host, self.control_port, limit=max_line
            )

    def _fail_pending_for_writer(self, writer: asyncio.StreamWriter, reason: str) -> None:
        for req_id, (fut, owner) in list(self._pending.items()):
            if owner is writer:
                if not fut.done():
                    fut.set_exception(ConnectionError(reason))
                self._pending.pop(req_id, None)

    async def stop(self) -> None:
        for fut, _owner in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("hub stopping"))
        self._pending.clear()
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._writer = None
        for srv in (self._bridge_server, self._control_server):
            if srv is not None:
                srv.close()
                await srv.wait_closed()
        self._bridge_server = None
        self._control_server = None

    async def _send_line(self, writer: asyncio.StreamWriter, payload: dict) -> None:
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        writer.write(raw)
        await writer.drain()

    async def _handle_bridge_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            first_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not first_line:
                writer.close()
                return
            hello = json.loads(first_line.decode("utf-8"))
            if hello.get("type") != "hello":
                await self._send_line(writer, {"type": "hello_ack", "ok": False, "error": "expected_hello"})
                writer.close()
                return
            if self.token and hello.get("token") != self.token:
                await self._send_line(writer, {"type": "hello_ack", "ok": False, "error": "unauthorized"})
                writer.close()
                return

            async with self._lock:
                old_writer = self._writer
                if old_writer is not None and old_writer is not writer:
                    self._fail_pending_for_writer(old_writer, "bridge replaced by new connection")
                    if not old_writer.is_closing():
                        old_writer.close()
                self._writer = writer
                self._adapters = list(hello.get("adapters") or [])
                self._game_version = str(hello.get("game_version") or "unknown")

            async with self._write_lock:
                await self._send_line(
                    writer,
                    {
                        "type": "hello_ack",
                        "ok": True,
                        "ui_mode": self.ui_mode,
                        "observe_player_actions": self.observe_player_actions,
                        "observe_cooldown_s": self.observe_cooldown_s,
                    },
                )

            while True:
                line = await reader.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                msg = json.loads(line.decode("utf-8"))
                mtype = msg.get("type")
                if mtype == "rpc_result":
                    req_id = msg.get("id")
                    entry = self._pending.pop(req_id, None)
                    if entry is not None:
                        fut, _owner = entry
                        if not fut.done():
                            fut.set_result(msg)
                elif mtype == "event" and self.on_event is not None:
                    asyncio.create_task(
                        self.on_event(str(msg.get("event", "")), msg.get("data") or {})
                    )
        except Exception:  # noqa: BLE001
            pass
        finally:
            if self._writer is writer:
                self._writer = None
                self._fail_pending_for_writer(writer, "bridge disconnected")
            writer.close()

    async def _handle_control_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not line:
                return
            req = json.loads(line.decode("utf-8"))
            if self.token and req.get("token") != self.token:
                await self._send_line(writer, {"ok": False, "error": "unauthorized"})
                return
            method = str(req.get("method", ""))
            params = req.get("params") or {}
            if self.on_control is not None:
                handled = await self.on_control(method, params)
                if handled is not None:
                    await self._send_line(writer, handled)
                    return
            res = await self.rpc(method, params, timeout=float(req.get("timeout", 15.0)))
            await self._send_line(writer, res)
        except Exception as exc:  # noqa: BLE001
            try:
                await self._send_line(writer, {"ok": False, "error": str(exc)})
            except Exception:  # noqa: BLE001
                pass
        finally:
            writer.close()

    async def rpc(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        """Send an RPC to the connected TS4 bridge and await its response."""
        writer = self._writer
        if writer is None or writer.is_closing():
            return {
                "ok": False,
                "error": "no_bridge_connected",
                "hint": "Start sims4-st-mock or launch The Sims 4 with the Sims 4-ST bridge mod",
            }
        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = (fut, writer)
        try:
            async with self._write_lock:
                await self._send_line(
                    writer,
                    {"type": "rpc", "id": req_id, "method": method, "params": params or {}},
                )
            msg = await asyncio.wait_for(fut, timeout=timeout)
            if msg.get("ok"):
                return {"ok": True, **(msg.get("result") or {})}
            return {"ok": False, "error": msg.get("error") or "rpc_failed", **(msg.get("result") or {})}
        except asyncio.TimeoutError:
            return {"ok": False, "error": "bridge_timeout", "method": method}
        except ConnectionError as exc:
            return {"ok": False, "error": str(exc), "method": method}
        finally:
            self._pending.pop(req_id, None)


class BridgeRPCClient:
    """Synchronous/asynchronous facade used by MCP tools and the roleplay harness."""

    def __init__(
        self,
        hub: BridgeSessionHub | None = None,
        control_host: str | None = None,
        control_port: int | None = None,
        token: str | None = None,
    ) -> None:
        self._hub = hub
        self._local_handler: Callable[[str, dict], Any] | None = None
        self.control_host = control_host or os.environ.get("SIMS4_ST_BRIDGE_HOST", DEFAULT_BRIDGE_HOST)
        self.control_port = control_port or int(os.environ.get("SIMS4_ST_CONTROL_PORT", DEFAULT_CONTROL_PORT))
        self.token = token if token is not None else os.environ.get("SIMS4_ST_BRIDGE_TOKEN", "")

    def bind_hub(self, hub: BridgeSessionHub | None) -> None:
        self._hub = hub

    def bind_local_handler(self, handler: Callable[[str, dict], Any] | None) -> None:
        self._local_handler = handler

    async def call_async(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        if self._hub is not None:
            return await self._hub.rpc(method, params or {}, timeout=timeout)
        if self._local_handler is not None:
            res = self._local_handler(method, params or {})
            if asyncio.iscoroutine(res):
                res = await res
            return res
        return await asyncio.to_thread(self.call_sync, method, params or {}, timeout)

    def call_sync(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        if self._local_handler is not None:
            res = self._local_handler(method, params or {})
            if asyncio.iscoroutine(res):
                return asyncio.run(res)
            return res
        if self._hub is not None:
            hub_loop = self._hub._loop
            if hub_loop is not None and hub_loop.is_running():
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is hub_loop:
                    raise RuntimeError("call_sync() cannot block on the active hub event loop; use call_async()")
                return asyncio.run_coroutine_threadsafe(
                    self._hub.rpc(method, params or {}, timeout=timeout),
                    hub_loop,
                ).result(timeout=timeout + 1.0)
            return asyncio.run(self._hub.rpc(method, params or {}, timeout=timeout))
        payload = json.dumps(
            {"token": self.token, "method": method, "params": params or {}, "timeout": timeout}
        ) + "\n"
        try:
            with socket.create_connection((self.control_host, self.control_port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                sock.sendall(payload.encode("utf-8"))
                fh = sock.makefile("rb")
                line = fh.readline()
            if not line:
                return {"ok": False, "error": "empty_control_reply"}
            return json.loads(line.decode("utf-8"))
        except TimeoutError:
            return {"ok": False, "error": "bridge_timeout", "method": method}
        except OSError:
            return {
                "ok": False,
                "error": "no_bridge_connected",
                "hint": "Start sims4-st-daemon + sims4-st-mock (or The Sims 4 bridge mod)",
            }


def send_control_request(
    method: str,
    params: dict | None = None,
    *,
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_CONTROL_PORT,
    token: str = "",
    timeout: float = 60.0,
) -> dict:
    """Send a JSON control request to the local daemon control socket."""
    payload = json.dumps(
        {"token": token, "method": method, "params": params or {}, "timeout": timeout}
    ) + "\n"
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload.encode("utf-8"))
            fh = sock.makefile("rb")
            line = fh.readline()
        if not line:
            return {"ok": False, "error": "empty_control_reply"}
        return json.loads(line.decode("utf-8"))
    except TimeoutError:
        return {"ok": False, "error": "control_timeout"}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return {"ok": False, "error": "daemon_not_running", "detail": str(exc)}


_ACTIVE_CLIENT = BridgeRPCClient()


def get_bridge_client() -> BridgeRPCClient:
    """Return the process-wide bridge RPC client used by MCP tools."""
    return _ACTIVE_CLIENT


def set_active_hub(hub: BridgeSessionHub | None) -> None:
    _ACTIVE_CLIENT.bind_hub(hub)


def set_local_bridge_handler(handler: Callable[[str, dict], Any] | None) -> None:
    _ACTIVE_CLIENT.bind_local_handler(handler)
