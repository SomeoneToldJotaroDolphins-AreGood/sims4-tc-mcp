"""Tests for the GNOME Wayland floating HUD (`sims4-st-hud`) and daemon control API."""

from __future__ import annotations

import asyncio
import json
import threading
import time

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
