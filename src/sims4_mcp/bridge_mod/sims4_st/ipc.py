# -*- coding: utf-8 -*-
"""Non-blocking loopback TCP client and main-thread queue pump (Python 3.7 stdlib)."""

import json
import queue
import socket
import threading
import time

from .config import log_exception, log_info, log_warn


class BridgeIPCClient(object):
    """Duplex JSON-lines client running socket I/O on a daemon thread.

    Inbound RPCs are queued onto ``_inbound_queue`` and drained exclusively on
    the main game thread via ``pump_main_thread()`` so TS4 simulation and UI
    APIs are never touched from a background thread.
    """

    def __init__(self, host="127.0.0.1", port=45792, token="",
                 game_version="ts4-py37", adapters_provider=None,
                 rpc_dispatcher=None, on_connected=None, on_tick=None):
        self.host = host
        self.port = int(port)
        self.token = token
        self.game_version = game_version
        self._adapters_provider = adapters_provider
        self._rpc_dispatcher = rpc_dispatcher
        self._on_connected = on_connected
        self._on_tick = on_tick

        self._inbound_queue = queue.Queue()
        self._outbound_queue = queue.Queue(256)
        self._running = False
        self._connected = False
        self._thread = None
        self._sock = None
        self._last_pump_ts = 0.0
        self._zone_hooked = False
        self.ui_mode = "notification"

    @property
    def is_connected(self):
        return self._connected

    def set_dispatcher(self, dispatcher):
        self._rpc_dispatcher = dispatcher

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._io_loop, name="Sims4ST-IPC")
        self._thread.daemon = True
        self._thread.start()
        log_info("IPC client background thread started")

    def _drain_stale_queues(self):
        """Discard stale RPCs/results from a disconnected session."""
        while True:
            try:
                self._inbound_queue.get_nowait()
            except queue.Empty:
                break
        while True:
            try:
                self._outbound_queue.get_nowait()
            except queue.Empty:
                break

    def _uninstall_zone_pump(self):
        if not self._zone_hooked:
            return
        try:
            import zone
            orig = getattr(zone.Zone, "_sims4st_orig_update", None)
            if orig is not None:
                zone.Zone.update = orig
                try:
                    delattr(zone.Zone, "_sims4st_orig_update")
                except Exception:
                    pass
        except Exception:
            pass
        self._zone_hooked = False

    def stop(self):
        self._running = False
        self._connected = False
        self._uninstall_zone_pump()
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self._drain_stale_queues()

    def reconnect(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        self._connected = False

    def send_event(self, event_name, data=None):
        """Queue an event envelope for the daemon (safe from any thread)."""
        payload = {
            "type": "event",
            "event": str(event_name),
            "data": data if isinstance(data, dict) else {},
        }
        try:
            self._outbound_queue.put_nowait(payload)
        except queue.Full:
            pass

    def _get_adapters(self):
        if self._adapters_provider is not None:
            try:
                return list(self._adapters_provider())
            except Exception:
                return []
        return []

    def _send_line(self, sock, payload):
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        sock.sendall(raw)

    def _flush_outbound(self, sock):
        while not self._outbound_queue.empty():
            try:
                item = self._outbound_queue.get_nowait()
            except queue.Empty:
                break
            self._send_line(sock, item)

    def _io_loop(self):
        backoff = 1.0
        while self._running:
            sock = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=5.0)
                self._sock = sock
                hello = {
                    "type": "hello",
                    "token": self.token,
                    "game_version": self.game_version,
                    "adapters": self._get_adapters(),
                }
                self._send_line(sock, hello)
                sock.settimeout(5.0)
                buf = b""
                while b"\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionError("Daemon closed connection during handshake")
                    buf += chunk
                ack_line, buf = buf.split(b"\n", 1)
                ack = json.loads(ack_line.decode("utf-8"))
                if not ack.get("ok"):
                    raise ConnectionError("Handshake rejected: {}".format(ack))

                self.ui_mode = str(ack.get("ui_mode") or self.ui_mode)
                self._connected = True
                backoff = 1.0
                log_info("IPC connected to {}:{} (ui_mode={})".format(self.host, self.port, self.ui_mode))
                if self._on_connected is not None:
                    self._inbound_queue.put({"type": "_internal_connected", "ack": ack})

                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    self._inbound_queue.put(json.loads(line.decode("utf-8")))

                sock.settimeout(0.1)
                while self._running:
                    self._flush_outbound(sock)
                    try:
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise ConnectionError("Daemon closed connection")
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            line = line.strip()
                            if not line:
                                continue
                            msg = json.loads(line.decode("utf-8"))
                            self._inbound_queue.put(msg)
                    except socket.timeout:
                        continue
            except Exception as exc:
                self._connected = False
                log_warn("IPC disconnected ({}); retrying in {}s".format(exc, backoff))
            finally:
                self._connected = False
                self._drain_stale_queues()
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                self._sock = None

            slept = 0.0
            while self._running and slept < backoff:
                time.sleep(0.25)
                slept += 0.25
            backoff = min(3.0, backoff * 1.5)

    def pump_main_thread(self, max_budget_s=0.004):
        """Drain queued RPCs on the main game thread within a time budget."""
        deadline = time.monotonic() + max_budget_s
        processed = 0
        while time.monotonic() < deadline:
            try:
                msg = self._inbound_queue.get_nowait()
            except queue.Empty:
                break

            mtype = msg.get("type")
            if mtype == "_internal_connected":
                if self._on_connected is not None:
                    try:
                        self._on_connected(msg.get("ack") or {})
                    except Exception as exc:
                        log_exception("on_connected error", exc)
                processed += 1
                continue

            if mtype == "rpc":
                req_id = msg.get("id")
                method = str(msg.get("method") or "")
                params = msg.get("params") or {}
                if self._rpc_dispatcher is None:
                    self._outbound_queue.put({
                        "type": "rpc_result",
                        "id": req_id,
                        "ok": False,
                        "error": "no_dispatcher",
                    })
                else:
                    try:
                        res = self._rpc_dispatcher(method, params)
                        self._outbound_queue.put({
                            "type": "rpc_result",
                            "id": req_id,
                            "ok": True,
                            "result": res if isinstance(res, dict) else {"value": res},
                        })
                    except Exception as exc:
                        log_exception("RPC error in {}".format(method), exc)
                        self._outbound_queue.put({
                            "type": "rpc_result",
                            "id": req_id,
                            "ok": False,
                            "error": "{}: {}".format(type(exc).__name__, exc),
                        })
            processed += 1
        if self._on_tick is not None:
            try:
                self._on_tick()
            except Exception as exc:
                log_exception("on_tick error", exc)
        return processed

    def install_zone_pump(self):
        """Attach a throttled Zone.update hook to run pump_main_thread on the sim thread."""
        if self._zone_hooked:
            return True
        try:
            import zone
        except ImportError:
            return False

        original_update = getattr(zone.Zone, "update", None)
        if original_update is None:
            return False

        client = self

        def _wrapped_update(zone_self, *args, **kwargs):
            result = original_update(zone_self, *args, **kwargs)
            if not client._running:
                return result
            now = time.monotonic()
            if now - client._last_pump_ts >= 0.05:
                client._last_pump_ts = now
                try:
                    client.pump_main_thread()
                except Exception as exc:
                    log_exception("Zone pump failed", exc)
            return result

        zone.Zone._sims4st_orig_update = original_update
        zone.Zone.update = _wrapped_update
        self._zone_hooked = True
        log_info("Installed Zone.update main-thread IPC pump")
        return True
