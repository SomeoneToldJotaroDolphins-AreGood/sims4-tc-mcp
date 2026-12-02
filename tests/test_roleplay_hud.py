"""Tests for the GNOME Wayland floating HUD (`sims4-st-hud`) and daemon control API."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import warnings

from sims4_mcp.live_bridge.mock_bridge import MockWorldState
from sims4_mcp.roleplay.config import init_workspace
from sims4_mcp.roleplay.daemon import RoleplayDaemon
from sims4_mcp.roleplay.hud import (
    HUDClient,
    _build_hud_app_and_window,
    format_action_summary,
    format_sim_label,
    select_default_target_sim,
)


def test_hud_pure_helpers():
    sims = [
        {"sim_id": 1001, "name": "", "mood": "Mood_Fine"},
        {"sim_id": 2001, "name": "Jane Doe", "mood": "Mood_Happy"},
    ]
    assert format_sim_label(sims[0], is_active=True) == "Sim 1001 (Fine) [You]"
    assert format_sim_label(sims[1], is_active=False) == "Jane Doe (Happy)"
    assert select_default_target_sim(sims, 1001) == 2001
    assert select_default_target_sim([sims[0]], 1001) == 1001
    assert select_default_target_sim([], 1001) is None

    summary = format_action_summary(
        [{"fallback_gesture": "smile", "status": "queued"}],
        [{"relationships": {"friendship": 37.0}, "buffs_added": [12837]}],
    )
    assert "smile" in summary
    assert "friendship: 37.0" in summary
    assert "+buff 12837" in summary


def test_daemon_control_plane_hud_mode_suppresses_game_popups(tmp_path):
    async def _run() -> None:
        home = init_workspace(tmp_path / "st_hud_home")
        daemon = RoleplayDaemon(
            home=home,
            host="127.0.0.1",
            port=0,
            control_port=0,
            ui_mode="hud",
            dry_run=True,
        )
        await daemon.start()

        world = MockWorldState(with_ww_mock=False)
        rpc_calls: list[str] = []

        async def _mock_bridge() -> None:
            reader, writer = await asyncio.open_connection(daemon.hub.host, daemon.hub.actual_port)
            writer.write(json.dumps({"type": "hello", "token": "", "adapters": []}).encode("utf-8") + b"\n")
            await writer.drain()
            await reader.readline()
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    msg = json.loads(line.decode("utf-8"))
                    if msg.get("type") == "rpc":
                        method = str(msg.get("method", ""))
                        rpc_calls.append(method)
                        res = world.handle_rpc(method, msg.get("params") or {})
                        env = {"type": "rpc_result", "id": msg["id"], "ok": True, "result": res}
                        writer.write(json.dumps(env).encode("utf-8") + b"\n")
                        await writer.drain()
            finally:
                writer.close()

        bridge_task = asyncio.create_task(_mock_bridge())
        try:
            for _ in range(50):
                if daemon.hub.is_connected:
                    break
                await asyncio.sleep(0.02)
            assert daemon.hub.is_connected

            cport = int(daemon.hub.actual_control_port or 0)
            client = HUDClient(host="127.0.0.1", control_port=cport)

            st = await asyncio.to_thread(client.status)
            assert st["ok"] is True
            assert st["connected"] is True
            assert st["ui_mode"] == "hud"

            sc = await asyncio.to_thread(client.scene)
            assert sc["ok"] is True
            assert len(sc["scene"]["sims"]) >= 2

            chat_res = await asyncio.to_thread(
                client.chat,
                '"Hi!" *smiles while drinking water*',
                actor_sim_id=1001,
                target_sim_id=2001,
            )
            assert chat_res["ok"] is True
            assert chat_res["reply_text"]
            assert "show_reply" not in rpc_calls
            assert "show_thinking" not in rpc_calls
            assert "execute_sim_actions" in rpc_calls

            hist = await asyncio.to_thread(client.history)
            assert hist["ok"] is True and len(hist["turns"]) == 2

            prof = await asyncio.to_thread(client.switch_profile, "openrouter_balanced")
            assert prof["ok"] is True and prof["profile"] == "openrouter_balanced"

            prof_back = await asyncio.to_thread(client.switch_profile, "dry_run")
            assert prof_back["ok"] is True

            card_res = await asyncio.to_thread(client.assign_card, "jane_doe")
            assert card_res["ok"] is True

            end_res = await asyncio.to_thread(client.end_scene, sim_id=2001)
            assert end_res["ok"] is True
            hist_after = await asyncio.to_thread(client.history)
            assert hist_after["turns"] == []
        finally:
            bridge_task.cancel()
            try:
                await bridge_task
            except asyncio.CancelledError:
                pass
            await daemon.stop()

    asyncio.run(_run())


def test_qt_hud_window_offscreen(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    home = init_workspace(tmp_path / "st_hud_qt")
    ready = threading.Event()
    holder: dict[str, object] = {}

    async def _daemon_coro() -> None:
        d = RoleplayDaemon(home=home, host="127.0.0.1", port=0, control_port=0, ui_mode="hud", dry_run=True)
        holder["daemon"] = d
        holder["loop"] = asyncio.get_running_loop()
        holder["stop"] = asyncio.Event()
        await d.start()
        ready.set()
        try:
            await holder["stop"].wait()
        finally:
            await d.stop()

    t = threading.Thread(target=lambda: asyncio.run(_daemon_coro()), daemon=True)
    t.start()
    assert ready.wait(timeout=5.0)
    daemon = holder["daemon"]
    client = HUDClient(host="127.0.0.1", control_port=int(daemon.hub.actual_control_port))

    app, win = _build_hud_app_and_window(client)
    try:
        # Let startup worker signals flush briefly
        deadline = time.monotonic() + 2.0
        while win.card_combo.count() == 0 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)

        assert win.windowTitle() == "Sims 4-ST HUD"
        assert win.card_combo.count() >= 1
        assert win.input_box.isEnabled()

        win.toggle_collapsed()
        assert win.transcript.isHidden() is True
        assert win.collapse_btn.text() == "▴"

        win.toggle_collapsed()
        assert win.transcript.isHidden() is False
        assert win.collapse_btn.text() == "▾"
    finally:
        win.close()
        app.processEvents()
        holder["loop"].call_soon_threadsafe(holder["stop"].set)
        t.join(timeout=3.0)


def test_qt_hud_handles_unsigned_64bit_sims4_ids(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    sim_active = 0x8000000000001001
    sim_target = 0x8000000000002002

    class _FakeHUDClient:
        def __init__(self) -> None:
            self.chat_calls: list[dict] = []
            self.end_scene_calls: list[int | None] = []

        def history(self, *, card_id=None, persona_id=None, limit: int = 20) -> dict:
            return {"ok": True, "turns": []}

        def scene(self, radius: float = 16.0) -> dict:
            return {
                "ok": True,
                "connected": True,
                "characters": ["jane_doe"],
                "active_character": "jane_doe",
                "scene": {
                    "lot": {
                        "zone_id": 0x9000000000000001,
                        "name": "Willow Creek",
                        "sim_time_hhmm": "14:30",
                    },
                    "sims": [
                        {
                            "sim_id": sim_active,
                            "name": "Player Sim",
                            "mood": "Mood_Fine",
                            "traits": [0xDEADBEEFCAFEBABE],
                            "active_buffs": [{"id": 0xF000000000000001, "name": "Buff_Custom"}],
                        },
                        {
                            "sim_id": sim_target,
                            "name": "Jane Doe",
                            "mood": "Mood_Happy",
                            "traits": [0xDEADBEEFCAFEBABE],
                            "active_buffs": [{"id": 0xF000000000000001, "name": "Buff_Custom"}],
                        },
                    ],
                    "objects": [
                        {
                            "object_id": 0xCAFEBABE12345678,
                            "definition_id": 0xFFFFFFFF00000001,
                            "name": "Sofa",
                        }
                    ],
                },
            }

        def chat(
            self,
            text: str,
            *,
            actor_sim_id=None,
            target_sim_id=None,
            card_id=None,
            persona_id=None,
        ) -> dict:
            self.chat_calls.append(
                {
                    "text": text,
                    "actor_sim_id": actor_sim_id,
                    "target_sim_id": target_sim_id,
                    "card_id": card_id,
                    "persona_id": persona_id,
                }
            )
            return {
                "ok": True,
                "speaker_name": "Jane",
                "reply_text": "Hi",
                "actions_dispatched": [{"affordance_id": 0x8000000000009999}],
                "mutations_applied": [{"buffs_added": [0xF000000000000001]}],
            }

        def end_scene(self, *, sim_id=None) -> dict:
            self.end_scene_calls.append(sim_id)
            return {"ok": True, "sim_id": sim_id}

    fake_client = _FakeHUDClient()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app, win = _build_hud_app_and_window(fake_client)  # type: ignore[arg-type]
        try:
            deadline = time.monotonic() + 2.0
            while win.target_combo.count() < 2 and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)

            assert win.target_combo.count() == 2
            assert win._active_sim_id == sim_active
            assert win._selected_target_sim_id() == sim_target

            win.input_box.setText("Hello there!")
            win._send_chat()

            deadline = time.monotonic() + 2.0
            while not win.input_box.isEnabled() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)

            assert win.input_box.isEnabled()
            assert len(fake_client.chat_calls) == 1
            assert fake_client.chat_calls[0]["actor_sim_id"] == sim_active
            assert fake_client.chat_calls[0]["target_sim_id"] == sim_target

            win._on_end_scene()
            deadline = time.monotonic() + 2.0
            while not fake_client.end_scene_calls and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()

            assert fake_client.end_scene_calls == [sim_target]
        finally:
            win.close()
            app.processEvents()

    overflow_warnings = [
        str(w.message)
        for w in caught
        if issubclass(w.category, RuntimeWarning)
        and ("libshiboken" in str(w.message) or "Overflow" in str(w.message))
    ]
    assert overflow_warnings == []


def test_configure_qt_platform_suppresses_portal_spam_without_clobbering(monkeypatch):
    from sims4_mcp.roleplay.hud import _configure_qt_platform

    monkeypatch.delenv("QT_LOGGING_RULES", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    _configure_qt_platform()
    assert os.environ["QT_QPA_PLATFORM"] == "wayland;xcb"
    assert os.environ["QT_LOGGING_RULES"] == "qt.qpa.services.warning=false"

    monkeypatch.setenv("QT_LOGGING_RULES", "custom.rule=true")
    _configure_qt_platform()
    assert os.environ["QT_LOGGING_RULES"] == "custom.rule=true"
