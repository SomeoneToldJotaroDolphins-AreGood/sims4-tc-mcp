"""GNOME Wayland-compatible floating HUD chat bar (``sims4-st-hud``).

Runs as an optional native Qt6 (``PySide6-Essentials``) desktop overlay bar
talking to ``sims4-st-daemon`` over its loopback JSON control port. PySide6 is
imported strictly lazily inside GUI launcher functions so importing this module
in headless tests or MCP servers never requires Qt or a display server.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..live_bridge.session_client import (
    DEFAULT_BRIDGE_HOST,
    DEFAULT_CONTROL_PORT,
    send_control_request,
)
from .config import load_config, load_env_file, resolve_home


class HUDClient:
    """Thread-safe control-plane client for ``sims4-st-daemon``."""

    def __init__(
        self,
        host: str = DEFAULT_BRIDGE_HOST,
        control_port: int = DEFAULT_CONTROL_PORT,
        token: str = "",
    ) -> None:
        self.host = host
        self.control_port = control_port
        self.token = token

    def _call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
        return send_control_request(
            method,
            params or {},
            host=self.host,
            port=self.control_port,
            token=self.token,
            timeout=timeout,
        )

    def status(self) -> dict[str, Any]:
        return self._call("daemon.status", timeout=5.0)

    def scene(self, radius: float = 16.0) -> dict[str, Any]:
        return self._call("daemon.scene", {"radius": radius}, timeout=8.0)

    def chat(
        self,
        text: str,
        *,
        actor_sim_id: int | None = None,
        target_sim_id: int | None = None,
        card_id: str | None = None,
        persona_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if actor_sim_id is not None:
            payload["actor_sim_id"] = actor_sim_id
        if target_sim_id is not None:
            payload["target_sim_id"] = target_sim_id
        if card_id is not None:
            payload["card_id"] = card_id
        if persona_id is not None:
            payload["persona_id"] = persona_id
        return self._call("daemon.chat", payload, timeout=90.0)

    def spawn_card(self, card_id: str | None = None) -> dict[str, Any]:
        return self._call("daemon.spawn_card", {"card_id": card_id} if card_id else {}, timeout=15.0)

    def assign_card(self, card_id: str) -> dict[str, Any]:
        return self._call("daemon.assign_card", {"card_id": card_id}, timeout=5.0)

    def switch_profile(self, profile: str) -> dict[str, Any]:
        return self._call("daemon.switch_profile", {"profile": profile}, timeout=5.0)

    def history(self, *, card_id: str | None = None, persona_id: str | None = None, limit: int = 20) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if card_id:
            params["card_id"] = card_id
        if persona_id:
            params["persona_id"] = persona_id
        return self._call("daemon.history", params, timeout=5.0)

    def end_scene(self, *, sim_id: int | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if sim_id is not None:
            params["sim_id"] = sim_id
        return self._call("daemon.end_scene", params, timeout=5.0)


def format_sim_label(sim: dict[str, Any], is_active: bool = False) -> str:
    """Format a concise label for the HUD target Sim dropdown."""
    sid = sim.get("sim_id")
    raw_name = str(sim.get("name") or "").strip()
    name = raw_name if raw_name else (f"Sim {sid}" if sid else "Unknown Sim")
    mood = str(sim.get("mood") or "").replace("Mood_", "").strip()
    parts = [name]
    if mood:
        parts.append(f"({mood})")
    if is_active:
        parts.append("[You]")
    return " ".join(parts)


def select_default_target_sim(sims: list[dict[str, Any]], active_sim_id: int | None) -> int | None:
    """Pick the best default conversation target (preferring a second Sim over self)."""
    first_id: int | None = None
    for sim in sims:
        sid = sim.get("sim_id")
        if sid is None:
            continue
        sid_int = int(sid)
        if first_id is None:
            first_id = sid_int
        if active_sim_id is None or sid_int != int(active_sim_id):
            return sid_int
    return first_id


def format_action_summary(actions: list[dict[str, Any]], mutations: list[dict[str, Any]]) -> str:
    """Render a compact badge summarizing dispatched in-game actions and state changes."""
    chunks: list[str] = []
    for act in actions[:4]:
        if act.get("status") == "failed" and act.get("reason"):
            chunks.append(f"failed:{act['reason']}")
            continue
        aff = act.get("affordance")
        obj = act.get("target_object")
        label = (
            act.get("fallback_gesture")
            or (f"{aff}@{obj}" if aff and obj else None)
            or aff
            or act.get("status")
            or act.get("affordance_id")
        )
        if label:
            chunks.append(str(label))
    for mut in mutations[:3]:
        rels = mut.get("relationships") or {}
        for k, v in rels.items():
            chunks.append(f"{k}: {v}")
        for b in mut.get("buffs_added") or []:
            chunks.append(f"+buff {b}")
    return " | ".join(chunks)


def _configure_qt_platform() -> None:
    if os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "wayland;xcb"
    os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.services.warning=false")


def _build_hud_app_and_window(client: HUDClient, *, on_close: Callable[[], None] | None = None):
    _configure_qt_platform()
    from PySide6.QtCore import QObject, Qt, QTimer, Signal
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QTextEdit,
        QVBoxLayout,
        QWidget,
    )

    existing = QApplication.instance()
    if existing is None:
        QGuiApplication.setDesktopFileName("sims4-st-hud")
        app = QApplication(sys.argv[:1])
    else:
        app = existing

    class _Signals(QObject):
        scene_ready = Signal(object)
        chat_ready = Signal(object, str)
        action_ready = Signal(object, str)
        history_ready = Signal(object)

    class _HudWindow(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.client = client
            self._on_close = on_close
            self._signals = _Signals()
            self._polling = False
            self._chat_in_flight = False
            self._collapsed = False
            self._frameless = False
            self._active_sim_id: int | None = None
            self._expanded_height = 290

            self.setWindowTitle("Sims 4-ST HUD")
            self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            self.setWindowOpacity(0.94)
            self.resize(640, self._expanded_height)
            self.setMinimumSize(460, 84)
            self.setStyleSheet(
                """
                QWidget {
                    background-color: #14161e;
                    color: #eef1f7;
                    font-family: sans-serif;
                    font-size: 12px;
                }
                QComboBox, QLineEdit, QPushButton, QTextEdit {
                    background-color: #1c202c;
                    color: #eef1f7;
                    border: 1px solid #30374a;
                    border-radius: 5px;
                    padding: 4px 7px;
                }
                QPushButton:hover {
                    background-color: #272d3d;
                    border-color: #4f8ef7;
                }
                QPushButton#SendButton {
                    background-color: #2e67c9;
                    border-color: #4f8ef7;
                    font-weight: bold;
                }
                QPushButton#SendButton:hover {
                    background-color: #3a78e0;
                }
                QLabel#StatusLabel {
                    color: #aeb8cc;
                    font-weight: bold;
                }
                """
            )

            root = QVBoxLayout(self)
            root.setContentsMargins(8, 6, 8, 8)
            root.setSpacing(6)

            header = QHBoxLayout()
            header.setSpacing(5)
            self.status_label = QLabel("● Waiting for Sims 4")
            self.status_label.setObjectName("StatusLabel")
            self.target_combo = QComboBox()
            self.target_combo.setMinimumWidth(145)
            self.target_combo.setToolTip("Character Sim to converse with")
            self.card_combo = QComboBox()
            self.card_combo.setMinimumWidth(110)
            self.card_combo.setToolTip("Character Card")
            self.spawn_btn = QPushButton("Spawn")
            self.spawn_btn.setToolTip("Spawn selected Character Card onto lot")
            self.end_btn = QPushButton("End")
            self.end_btn.setToolTip("Clear scene memory & release Sim autonomy")
            self.frameless_btn = QPushButton("Pin")
            self.frameless_btn.setCheckable(True)
            self.frameless_btn.setToolTip("Toggle compact borderless bar")
            self.collapse_btn = QPushButton("▾")
            self.collapse_btn.setFixedWidth(28)
            self.collapse_btn.setToolTip("Collapse/expand chat feed")

            header.addWidget(self.status_label, 1)
            header.addWidget(self.target_combo)
            header.addWidget(self.card_combo)
            header.addWidget(self.spawn_btn)
            header.addWidget(self.end_btn)
            header.addWidget(self.frameless_btn)
            header.addWidget(self.collapse_btn)
            root.addLayout(header)

            self.transcript = QTextEdit()
            self.transcript.setReadOnly(True)
            self.transcript.setMinimumHeight(80)
            root.addWidget(self.transcript, 1)

            bottom = QHBoxLayout()
            bottom.setSpacing(6)
            self.input_box = QLineEdit()
            self.input_box.setPlaceholderText("Type dialogue and *inline actions* — press Enter to send")
            self.send_btn = QPushButton("Send")
            self.send_btn.setObjectName("SendButton")
            bottom.addWidget(self.input_box, 1)
            bottom.addWidget(self.send_btn)
            root.addLayout(bottom)

            self._append_system(
                "Tip (GNOME Wayland): set Sims 4 to Windowed Fullscreen, then right-click "
                "this bar (or press Alt+Space) -> Always on Top."
            )

            self._signals.scene_ready.connect(self._on_scene)
            self._signals.chat_ready.connect(self._on_chat)
            self._signals.action_ready.connect(self._on_action)
            self._signals.history_ready.connect(self._on_history)

            self.input_box.returnPressed.connect(self._send_chat)
            self.send_btn.clicked.connect(self._send_chat)
            self.card_combo.currentIndexChanged.connect(self._on_card_changed)
            self.spawn_btn.clicked.connect(self._on_spawn)
            self.end_btn.clicked.connect(self._on_end_scene)
            self.collapse_btn.clicked.connect(self.toggle_collapsed)
            self.frameless_btn.toggled.connect(self._set_frameless)

            self._poll_timer = QTimer(self)
            self._poll_timer.setInterval(4000)
            self._poll_timer.timeout.connect(self.refresh_scene)
            self._poll_timer.start()

            self._load_history()
            self.refresh_scene()

        def mousePressEvent(self, event) -> None:  # noqa: N802
            if self._frameless and event.button() == Qt.LeftButton:
                handle = self.windowHandle()
                if handle is not None and hasattr(handle, "startSystemMove"):
                    handle.startSystemMove()
            super().mousePressEvent(event)

        def closeEvent(self, event) -> None:  # noqa: N802
            self._poll_timer.stop()
            if self._on_close is not None:
                self._on_close()
            super().closeEvent(event)

        def toggle_collapsed(self) -> None:
            self._collapsed = not self._collapsed
            if self._collapsed:
                self._expanded_height = max(180, self.height())
                self.transcript.hide()
                self.collapse_btn.setText("▴")
                self.setMaximumHeight(92)
                self.resize(self.width(), 86)
            else:
                self.setMaximumHeight(16777215)
                self.transcript.show()
                self.collapse_btn.setText("▾")
                self.resize(self.width(), self._expanded_height)

        def _set_frameless(self, enabled: bool) -> None:
            self._frameless = bool(enabled)
            self.setWindowFlag(Qt.FramelessWindowHint, self._frameless)
            self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            self.show()

        def _append_html(self, line_html: str) -> None:
            self.transcript.append(line_html)

        def _append_system(self, msg: str) -> None:
            self._append_html(f'<span style="color:#8f9bb3;"><i>{html.escape(msg)}</i></span>')

        def _append_turn(self, speaker: str, text: str, *, is_user: bool, badge: str = "") -> None:
            color = "#7cb7ff" if is_user else "#8de4a6"
            body = f'<b style="color:{color};">{html.escape(speaker)}:</b> {html.escape(text)}'
            if badge:
                body += f' <span style="color:#95a1b8; font-size:11px;">[{html.escape(badge)}]</span>'
            self._append_html(body)

        def _spawn_worker(self, fn: Callable[[], None]) -> None:
            threading.Thread(target=fn, daemon=True).start()

        def _load_history(self) -> None:
            self._spawn_worker(lambda: self._signals.history_ready.emit(self.client.history(limit=12)))

        def _on_history(self, data: dict[str, Any]) -> None:
            if not data.get("ok"):
                return
            for turn in data.get("turns") or []:
                badge = format_action_summary(turn.get("actions") or [], turn.get("mutations") or [])
                self._append_turn(
                    str(turn.get("speaker") or turn.get("role") or "Sim"),
                    str(turn.get("content") or ""),
                    is_user=(turn.get("role") == "user"),
                    badge=badge,
                )

        def refresh_scene(self) -> None:
            if self._polling or self._chat_in_flight:
                return
            self._polling = True

            def _work() -> None:
                try:
                    res = self.client.scene(radius=16.0)
                finally:
                    self._polling = False
                self._signals.scene_ready.emit(res)

            self._spawn_worker(_work)

        def _selected_target_sim_id(self) -> int | None:
            raw = self.target_combo.currentData()
            if raw is None or raw == "":
                return None
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None

        def _on_scene(self, data: dict[str, Any]) -> None:
            if not data.get("ok"):
                if data.get("error") == "control_timeout":
                    self.status_label.setText("● Daemon busy…")
                else:
                    self.status_label.setText("● Daemon offline")
                return
            connected = bool(data.get("connected"))
            scene = data.get("scene") or {}
            lot = scene.get("lot") or {}
            lot_name = lot.get("name") or "Active Lot"
            hhmm = lot.get("sim_time_hhmm") or ""
            if connected and scene.get("error") == "bridge_timeout":
                self.status_label.setText("● Live · Paused / Loading")
            elif connected:
                self.status_label.setText(f"● Live · {lot_name} {hhmm}".strip())
            else:
                self.status_label.setText("● Waiting for Sims 4")

            # Sync cards combo without re-triggering assign_card
            cards = list(data.get("characters") or [])
            active_card = str(data.get("active_character") or "")
            existing_cards = [self.card_combo.itemData(i) for i in range(self.card_combo.count())]
            if cards and cards != existing_cards:
                self.card_combo.blockSignals(True)
                self.card_combo.clear()
                for cid in cards:
                    self.card_combo.addItem(cid, cid)
                idx = self.card_combo.findData(active_card)
                if idx >= 0:
                    self.card_combo.setCurrentIndex(idx)
                self.card_combo.blockSignals(False)

            sims = list(scene.get("sims") or [])
            if sims:
                if self._active_sim_id is None:
                    self._active_sim_id = int(sims[0].get("sim_id") or 0) or None
                prev_target = self._selected_target_sim_id()
                self.target_combo.blockSignals(True)
                self.target_combo.clear()
                for s in sims:
                    sid = int(s.get("sim_id") or 0)
                    label = format_sim_label(s, is_active=(self._active_sim_id == sid))
                    self.target_combo.addItem(label, str(sid))
                desired = prev_target if prev_target is not None else select_default_target_sim(sims, self._active_sim_id)
                idx = self.target_combo.findData(str(desired)) if desired is not None else -1
                if idx >= 0:
                    self.target_combo.setCurrentIndex(idx)
                self.target_combo.blockSignals(False)

        def _send_chat(self) -> None:
            text = self.input_box.text().strip()
            if not text:
                return
            self._chat_in_flight = True
            self.input_box.clear()
            self.input_box.setEnabled(False)
            self.send_btn.setEnabled(False)
            self.send_btn.setText("...")
            self._append_turn("You", text, is_user=True)

            target_sim_id = self._selected_target_sim_id()
            card_id = self.card_combo.currentData()
            actor_sim_id = self._active_sim_id

            def _work() -> None:
                res = self.client.chat(
                    text,
                    actor_sim_id=actor_sim_id,
                    target_sim_id=target_sim_id,
                    card_id=card_id,
                )
                self._signals.chat_ready.emit(res, text)

            self._spawn_worker(_work)

        def _on_chat(self, res: dict[str, Any], _raw_text: str) -> None:
            self._chat_in_flight = False
            self.input_box.setEnabled(True)
            self.send_btn.setEnabled(True)
            self.send_btn.setText("Send")
            self.input_box.setFocus()
            if not res.get("ok"):
                self._append_system(f"Error: {res.get('error', 'unknown')}")
                self.refresh_scene()
                return
            if res.get("action_error"):
                self._append_system(f"Action recognizer note: {res['action_error']}")
            badge = format_action_summary(
                res.get("actions_dispatched") or [],
                res.get("mutations_applied") or [],
            )
            self._append_turn(
                str(res.get("speaker_name") or "Character"),
                str(res.get("reply_text") or ""),
                is_user=False,
                badge=badge,
            )
            self.refresh_scene()

        def _on_card_changed(self) -> None:
            cid = self.card_combo.currentData()
            if cid:
                self._spawn_worker(
                    lambda: self._signals.action_ready.emit(self.client.assign_card(str(cid)), f"Card -> {cid}")
                )

        def _on_spawn(self) -> None:
            cid = self.card_combo.currentData()
            self._spawn_worker(
                lambda: self._signals.action_ready.emit(
                    self.client.spawn_card(str(cid) if cid else None),
                    f"Spawned {cid or 'character'}",
                )
            )

        def _on_end_scene(self) -> None:
            sid = self._selected_target_sim_id() or self._active_sim_id
            self._spawn_worker(
                lambda: self._signals.action_ready.emit(
                    self.client.end_scene(sim_id=int(sid) if sid else None),
                    "Scene memory cleared & autonomy restored.",
                )
            )

        def _on_action(self, res: dict[str, Any], ok_msg: str) -> None:
            if res.get("ok") or res.get("spawned") or res.get("sim_id"):
                self._append_system(ok_msg)
                self.refresh_scene()
            else:
                self._append_system(f"Action failed: {res.get('error', 'unknown')}")

    win = _HudWindow()
    return app, win


def launch_hud(client: HUDClient, *, on_close: Callable[[], None] | None = None) -> int:
    """Create and run the Qt6 floating HUD event loop."""
    app, win = _build_hud_app_and_window(client, on_close=on_close)
    win.show()
    return int(app.exec())


def run_daemon_and_hud(
    *,
    home: Path | str | None = None,
    host: str | None = None,
    port: int | None = None,
    control_port: int | None = None,
    profile: str | None = None,
    dry_run: bool = False,
) -> int:
    """Start ``RoleplayDaemon`` in ``hud`` mode on a background thread and show the HUD."""
    from .daemon import RoleplayDaemon, append_daemon_log

    rp_home = resolve_home(home)
    load_env_file(rp_home)
    daemon_holder: dict[str, Any] = {}
    ready_evt = threading.Event()
    err_holder: list[BaseException] = []

    async def _runner() -> None:
        daemon = RoleplayDaemon(
            home=rp_home,
            host=host,
            port=port,
            control_port=control_port,
            profile=profile,
            ui_mode="hud",
            dry_run=dry_run,
        )
        daemon_holder["daemon"] = daemon
        await daemon.start()
        daemon_holder["loop"] = asyncio.get_running_loop()
        daemon_holder["stop_evt"] = asyncio.Event()
        ready_evt.set()
        try:
            await daemon_holder["stop_evt"].wait()
        finally:
            await daemon.stop()

    def _thread_main() -> None:
        import traceback

        try:
            asyncio.run(_runner())
        except BaseException as exc:  # noqa: BLE001
            tb = traceback.format_exc()
            append_daemon_log(rp_home, f"daemon thread crashed: {type(exc).__name__}: {exc}\n{tb}")
            print(f"[sims4-st-daemon] {type(exc).__name__}: {exc}\n{tb}", file=sys.stderr, flush=True)
            err_holder.append(exc)
            ready_evt.set()

    t = threading.Thread(target=_thread_main, daemon=True)
    t.start()
    ready_evt.wait(timeout=10.0)
    if err_holder:
        raise RuntimeError(f"Failed to start RoleplayDaemon: {err_holder[0]}") from err_holder[0]

    daemon = daemon_holder["daemon"]
    client = HUDClient(
        host=daemon.hub.host,
        control_port=int(daemon.hub.actual_control_port or daemon.config.bridge.control_port),
        token=daemon.config.bridge.token,
    )

    def _stop_daemon() -> None:
        loop = daemon_holder.get("loop")
        stop_evt = daemon_holder.get("stop_evt")
        if loop is not None and stop_evt is not None:
            loop.call_soon_threadsafe(stop_evt.set)

    try:
        return launch_hud(client, on_close=_stop_daemon)
    finally:
        _stop_daemon()
        t.join(timeout=3.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sims4-st-hud",
        description="Launch the Sims 4-ST Wayland floating HUD chat bar.",
    )
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--control-port", type=int, default=None)
    parser.add_argument("--profile", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--attach",
        action="store_true",
        help="Attach only to an already-running sims4-st-daemon without starting one.",
    )
    args = parser.parse_args(argv)

    rp_home = resolve_home(args.home)
    load_env_file(rp_home)
    cfg = load_config(rp_home)
    if args.attach:
        client = HUDClient(
            host=args.host or cfg.bridge.host,
            control_port=args.control_port or cfg.bridge.control_port,
            token=cfg.bridge.token,
        )
        return launch_hud(client)

    return run_daemon_and_hud(
        home=rp_home,
        host=args.host,
        port=args.port,
        control_port=args.control_port,
        profile=args.profile,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
