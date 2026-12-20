"""Tests for the GTK4/Libadwaita floating HUD (`sims4-st-hud`) and daemon control API."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import warnings

import pytest

from sims4_mcp.live_bridge.mock_bridge import MockWorldState
from sims4_mcp.roleplay.config import init_workspace, load_config
from sims4_mcp.roleplay.daemon import RoleplayDaemon
from sims4_mcp.roleplay.hud import (
    HUDClient,
    _build_hud_app_and_window,
    build_action_trace_entry,
    filter_model_dicts,
    format_action_summary,
    format_live_sim_queue_line,
    format_message_model_label,
    format_model_pill_label,
    format_roleplay_pango,
    format_sim_label,
    select_default_target_sim,
    short_model_name,
)
from sims4_mcp.roleplay.llm_client import DryRunLLMClient, OpenAICompatClient


def _find_free_broadway_display() -> str:
    for disp in range(90, 120):
        port = 8080 + disp
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return f":{disp}"
            except OSError:
                continue
    return ":97"


@pytest.fixture(scope="module")
def gtk_offscreen():
    pytest.importorskip("gi")
    broadway = shutil.which("gtk4-broadwayd")
    proc = None
    prev_backend = os.environ.get("GDK_BACKEND")
    prev_disp = os.environ.get("BROADWAY_DISPLAY")

    if broadway:
        disp = _find_free_broadway_display()
        proc = subprocess.Popen(
            [broadway, disp],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.25)
        os.environ["GDK_BACKEND"] = "broadway"
        os.environ["BROADWAY_DISPLAY"] = disp
    elif not os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        pytest.skip("No display server or gtk4-broadwayd available for GTK4 HUD tests")

    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib

    def _pump() -> None:
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)

    try:
        yield _pump
    finally:
        _pump()
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        if prev_backend is None:
            os.environ.pop("GDK_BACKEND", None)
        else:
            os.environ["GDK_BACKEND"] = prev_backend
        if prev_disp is None:
            os.environ.pop("BROADWAY_DISPLAY", None)
        else:
            os.environ["BROADWAY_DISPLAY"] = prev_disp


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

    sims_multi = [
        {"sim_id": 1001, "name": "Nova Curious", "mood": "Mood_Happy"},
        {"sim_id": 2002, "name": "Alex Solano", "mood": "Mood_Fine"},
        {"sim_id": 3003, "name": "Jane Doe", "mood": "Mood_Flirty"},
    ]
    assert select_default_target_sim(sims_multi, 1001, preferred_name="Jane Doe") == 3003
    assert select_default_target_sim(sims_multi, 1001, preferred_sim_id=3003) == 3003
    assert select_default_target_sim(sims_multi, 1001, preferred_sim_id=9999, preferred_name="Jane") == 3003
    assert select_default_target_sim(sims_multi, 1001, preferred_sim_id=1001) == 2002

    summary = format_action_summary(
        [{"fallback_gesture": "smile", "status": "queued"}],
        [{"relationships": {"friendship": 37.0}, "buffs_added": [12837]}],
    )
    assert "smile" in summary
    assert "friendship: 37.0" in summary
    assert "+buff 12837" in summary

    # Model name / pill label helpers
    assert short_model_name("deepseek/deepseek-chat-v3-0324") == "deepseek-chat-v3-0324"
    assert len(short_model_name("org/very-long-model-name-that-exceeds-the-pill-width-limit", max_len=20)) <= 20
    assert format_message_model_label("") == ""
    assert format_message_model_label("deepseek/deepseek-chat-v3-0324") == "Model: deepseek/deepseek-chat-v3-0324"
    assert format_message_model_label("deepseek/deepseek-chat-v3-0324", router_tier="standard") == (
        "Model: deepseek/deepseek-chat-v3-0324 · standard"
    )
    long_footer = format_message_model_label(
        "provider/an-extremely-long-model-identifier-name-for-testing-truncation",
        max_len=20,
    )
    assert long_footer.startswith("Model: ")
    assert len(long_footer) <= len("Model: ") + 20
    assert format_model_pill_label(
        "openrouter_balanced",
        {
            "cheap": {"model": "deepseek/deepseek-chat-v3"},
            "standard": {"model": "deepseek/deepseek-chat-v3"},
            "premium": {"model": "deepseek/deepseek-chat-v3"},
        },
    ) == "deepseek/deepseek-chat-v3"
    assert "mixed" in format_model_pill_label(
        "openrouter_balanced",
        {
            "cheap": {"model": "google/gemini-2.0-flash"},
            "standard": {"model": "deepseek/deepseek-chat-v3"},
            "premium": {"model": "anthropic/claude-3.7-sonnet"},
        },
    )
    assert format_model_pill_label("dry_run", {}) == "dry_run"

    # Pango formatting & escaping
    pango_out = format_roleplay_pango('Hi <Alex> & co! *smiles warmly* and *unclosed')
    assert "&lt;Alex&gt;" in pango_out
    assert "&amp;" in pango_out
    assert '<span style="italic" alpha="78%">*smiles warmly*</span>' in pango_out
    assert "*unclosed" in pango_out
    assert pango_out.count("<span") == 1
    assert pango_out.count("</span>") == 1

    # Model dict filter
    models = [
        {"id": "deepseek/deepseek-chat-v3", "name": "DeepSeek V3", "owned_by": "deepseek", "tool_calling": True},
        {"id": "deepseek/deepseek-r1", "name": "DeepSeek R1", "owned_by": "deepseek", "tool_calling": False},
        {"id": "anthropic/claude-3.7-sonnet", "name": "Claude", "owned_by": "anthropic", "tool_calling": True},
    ]
    assert [m["id"] for m in filter_model_dicts(models, "deepseek v3")] == ["deepseek/deepseek-chat-v3"]
    assert [m["id"] for m in filter_model_dicts(models, "deepseek", tool_calling_only=True)] == [
        "deepseek/deepseek-chat-v3"
    ]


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
            assert "providers" in st
            assert "active_tiers" in st
            assert set(st["active_tiers"].keys()) == {
                "router", "action_recognizer", "cheap", "standard", "premium", "summarizer"
            }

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


def test_daemon_list_models_and_set_model_hot_swap(tmp_path):
    async def _run() -> None:
        home = init_workspace(tmp_path / "st_hotswap")
        daemon = RoleplayDaemon(
            home=home,
            host="127.0.0.1",
            port=0,
            control_port=0,
            ui_mode="hud",
            dry_run=True,
        )
        await daemon.start()
        try:
            assert isinstance(daemon.harness.llm, DryRunLLMClient)

            # list_models for dry_run succeeds and caches
            res1 = await daemon.handle_control("daemon.list_models", {"provider": "dry_run"})
            assert res1["ok"] is True
            assert res1["cached"] is False
            assert res1["models"][0]["id"] == "dry-run-local"

            res2 = await daemon.handle_control("daemon.list_models", {"provider": "dry_run"})
            assert res2["ok"] is True
            assert res2["cached"] is True

            # Hot-swap dialogue tiers from dry_run to real provider swaps harness.llm
            swap1 = await daemon.handle_control(
                "daemon.set_model",
                {
                    "provider": "openrouter",
                    "model": "deepseek/deepseek-chat-v3-0324",
                    "tiers": "dialogue",
                },
            )
            assert swap1["ok"] is True
            assert swap1["updated_tiers"] == ["cheap", "standard", "premium"]
            assert swap1["active_tiers"]["cheap"]["model"] == "deepseek/deepseek-chat-v3-0324"
            assert swap1["active_tiers"]["standard"]["model"] == "deepseek/deepseek-chat-v3-0324"
            assert swap1["active_tiers"]["premium"]["model"] == "deepseek/deepseek-chat-v3-0324"
            assert isinstance(daemon.harness.llm, OpenAICompatClient)

            # Single-tier reasoning swap applies token/timeout floors and persists to config.toml
            swap2 = await daemon.handle_control(
                "daemon.set_model",
                {
                    "provider": "openrouter",
                    "model": "deepseek/deepseek-r1",
                    "tiers": "premium",
                    "reasoning": True,
                    "persist": True,
                },
            )
            assert swap2["ok"] is True
            assert swap2["persisted"] is True
            assert swap2["active_tiers"]["premium"]["model"] == "deepseek/deepseek-r1"
            assert swap2["active_tiers"]["premium"]["max_tokens"] >= 3072
            reloaded = load_config(home)
            assert reloaded.profiles["dry_run"].premium.model == "deepseek/deepseek-r1"

            # Switching all dialogue tiers back to dry_run restores DryRunLLMClient
            swap_dry = await daemon.handle_control(
                "daemon.set_model",
                {"provider": "dry_run", "model": "dry-run-local", "tiers": "dialogue"},
            )
            assert swap_dry["ok"] is True
            assert isinstance(daemon.harness.llm, DryRunLLMClient)

            # Unknown provider / empty model return ok=False
            bad = await daemon.handle_control("daemon.set_model", {"model": "   "})
            assert bad["ok"] is False
            bad_prov = await daemon.handle_control(
                "daemon.set_model", {"provider": "nope", "model": "foo"}
            )
            assert bad_prov["ok"] is False
        finally:
            await daemon.stop()

    asyncio.run(_run())


def test_gtk_hud_window_offscreen_and_model_hotswap(tmp_path, gtk_offscreen):
    pump = gtk_offscreen
    home = init_workspace(tmp_path / "st_hud_gtk")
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

    _app, win = _build_hud_app_and_window(client)
    try:
        deadline = time.monotonic() + 3.0
        while win.card_combo.get_model().get_n_items() == 0 and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        import gi

        gi.require_version("Adw", "1")
        from gi.repository import Adw

        assert isinstance(win, Adw.ApplicationWindow)
        assert isinstance(win.toast_overlay, Adw.ToastOverlay)
        assert isinstance(win.toolbar_view, Adw.ToolbarView)
        assert isinstance(win.header_bar, Adw.HeaderBar)
        assert isinstance(win.profile_dropdown, Adw.ComboRow)
        assert isinstance(win.persist_check, Adw.SwitchRow)

        assert win.get_title() == "Sims 4-ST HUD"
        assert win.card_combo.get_model().get_n_items() >= 1
        assert win.profile_dropdown.get_model().get_n_items() >= 1
        assert win.input_box.get_sensitive()

        # Collapse / expand
        win.toggle_collapsed()
        assert win.is_collapsed is True
        assert win.transcript_scroll.get_visible() is False
        assert win.collapse_btn.get_icon_name() == "pan-up-symbolic"

        win.toggle_collapsed()
        assert win.is_collapsed is False
        assert win.transcript_scroll.get_visible() is True
        assert win.collapse_btn.get_icon_name() == "pan-down-symbolic"

        # Hot-swap profile via dropdown
        prof_list = list(win._profile_items)
        target_prof = "openrouter_balanced"
        assert target_prof in prof_list
        win.profile_dropdown.set_selected(prof_list.index(target_prof))

        deadline = time.monotonic() + 3.0
        while win._active_profile != target_prof and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)
        assert win._active_profile == target_prof

        # Hot-swap model via popover entry + Swap button
        win.model_search_entry.set_text("custom/test-model-9b")
        win._on_swap_model()
        deadline = time.monotonic() + 3.0
        while (
            win._active_tiers.get("standard", {}).get("model") != "custom/test-model-9b"
            and time.monotonic() < deadline
        ):
            pump()
            time.sleep(0.02)
        assert win._active_tiers["standard"]["model"] == "custom/test-model-9b"
        assert "test-model-9b" in win.model_pill_label
    finally:
        win.close()
        pump()
        holder["loop"].call_soon_threadsafe(holder["stop"].set)
        t.join(timeout=3.0)


def test_gtk_hud_handles_unsigned_64bit_sims4_ids(gtk_offscreen):
    pump = gtk_offscreen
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
                "profile": "openrouter_balanced",
                "profiles": ["openrouter_balanced", "dry_run"],
                "providers": {"openrouter": {"protocol": "openai", "base_url": "https://openrouter.ai/api/v1", "has_key": True}},
                "active_tiers": {
                    "standard": {"provider": "openrouter", "model": "deepseek/deepseek-chat-v3"},
                    "cheap": {"provider": "openrouter", "model": "deepseek/deepseek-chat-v3"},
                    "premium": {"provider": "openrouter", "model": "deepseek/deepseek-chat-v3"},
                },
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
                        },
                        {
                            "sim_id": sim_target,
                            "name": "Jane Doe",
                            "mood": "Mood_Happy",
                        },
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
                "reply_text": "Hi *waves warmly* <friend>!",
                "model_used": "deepseek/deepseek-chat-v3",
                "actions_dispatched": [{"affordance_id": 0x8000000000009999}],
                "mutations_applied": [{"buffs_added": [0xF000000000000001]}],
            }

        def end_scene(self, *, sim_id=None) -> dict:
            self.end_scene_calls.append(sim_id)
            return {"ok": True, "sim_id": sim_id}

    fake_client = _FakeHUDClient()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _app, win = _build_hud_app_and_window(fake_client)  # type: ignore[arg-type]
        try:
            deadline = time.monotonic() + 3.0
            while win.target_combo.get_model().get_n_items() < 2 and time.monotonic() < deadline:
                pump()
                time.sleep(0.02)

            assert win.target_combo.get_model().get_n_items() == 2
            assert win._active_sim_id == sim_active
            assert win._selected_target_sim_id() == sim_target

            win.input_box.set_text("Hello there!")
            win._send_chat()

            deadline = time.monotonic() + 3.0
            while not win.input_box.get_sensitive() and time.monotonic() < deadline:
                pump()
                time.sleep(0.02)

            assert win.input_box.get_sensitive()
            assert len(fake_client.chat_calls) == 1
            assert fake_client.chat_calls[0]["actor_sim_id"] == sim_active
            assert fake_client.chat_calls[0]["target_sim_id"] == sim_target

            win._on_end_scene()
            deadline = time.monotonic() + 3.0
            while not fake_client.end_scene_calls and time.monotonic() < deadline:
                pump()
                time.sleep(0.02)
            pump()

            assert fake_client.end_scene_calls == [sim_target]
        finally:
            win.close()
            pump()

    overflow_warnings = [
        str(w.message)
        for w in caught
        if issubclass(w.category, (RuntimeWarning, OverflowError))
    ]
    assert overflow_warnings == []


def test_send_control_request_distinguishes_timeout_from_offline():
    from sims4_mcp.live_bridge.session_client import send_control_request

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    accepted: list[socket.socket] = []

    def _stall() -> None:
        conn, _ = srv.accept()
        accepted.append(conn)
        time.sleep(0.5)

    t = threading.Thread(target=_stall, daemon=True)
    t.start()
    try:
        res = send_control_request("daemon.status", {}, host="127.0.0.1", port=port, timeout=0.1)
        assert res["ok"] is False
        assert res["error"] == "control_timeout"
    finally:
        for c in accepted:
            c.close()
        srv.close()
        t.join(timeout=1.0)


def test_hud_status_states_and_daemon_log(tmp_path, monkeypatch, gtk_offscreen):
    pump = gtk_offscreen
    from sims4_mcp import server

    class _StatusTestClient:
        def __init__(self) -> None:
            self.scene_calls = 0

        def history(self, *, limit: int = 12) -> dict:
            return {"ok": True, "turns": []}

        def scene(self, *, radius: float = 16.0) -> dict:
            self.scene_calls += 1
            return {"ok": True, "connected": False, "scene": {"sims": [], "lot": {}}}

    client = _StatusTestClient()
    _app, win = _build_hud_app_and_window(client)  # type: ignore[arg-type]
    try:
        pump()
        win._on_scene({"ok": False, "error": "control_timeout"})
        assert "busy" in win.status_text.lower()

        win._on_scene({"ok": False, "error": "daemon_not_running"})
        assert "offline" in win.status_text.lower()

        win._on_scene({
            "ok": True,
            "connected": True,
            "scene": {"ok": False, "error": "bridge_timeout", "lot": {}, "sims": []},
        })
        assert "paused" in win.status_text.lower()

        before = client.scene_calls
        win._chat_in_flight = True
        win.refresh_scene()
        assert client.scene_calls == before
    finally:
        win.close()
        pump()

    # Daemon chat writes daemon.log and diagnose_bridge surfaces daemon_log_tail
    rp_home = tmp_path / "rp_home"
    init_workspace(rp_home)
    monkeypatch.setenv("SIMS4_ST_HOME", str(rp_home))
    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("SIMS4_MODS_DIR", str(tmp_path / "mods"))

    async def _run() -> None:
        daemon = RoleplayDaemon(home=rp_home, port=0, control_port=0, ui_mode="hud", dry_run=True)
        await daemon.start()
        try:
            chat_res = await daemon.handle_control("daemon.chat", {"text": "Hello Jane!"})
            assert chat_res["ok"] is True
        finally:
            await daemon.stop()

    asyncio.run(_run())
    log_file = rp_home / "daemon.log"
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "daemon started" in log_text
    assert "daemon.chat ok" in log_text

    diag = server.diagnose_bridge()
    assert diag["ok"] is True
    assert diag["daemon_log_tail"]
    assert any("daemon.chat ok" in line for line in diag["daemon_log_tail"])


def test_hud_imports_with_stdlib_only():
    import sys
    from pathlib import Path

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    code = (
        f"import sys; sys.path.insert(0, {src_dir!r}); "
        "import sims4_mcp.roleplay.hud as h; "
        "assert 'pydantic' not in sys.modules; "
        "assert 'gi' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_launch_hud_falls_back_to_system_python(monkeypatch):
    from pathlib import Path
    from sims4_mcp.roleplay import hud as hud_mod

    monkeypatch.delenv("SIMS4_ST_HUD_NO_REEXEC", raising=False)
    monkeypatch.setattr(hud_mod, "_has_inprocess_gtk4", lambda: False)
    monkeypatch.setattr(hud_mod, "_find_system_gtk4_python", lambda: "/usr/bin/python3")

    captured: dict = {}

    class _FakeProc:
        returncode = 0

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    def _fake_popen(cmd, env=None):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env or {})
        return _FakeProc()

    monkeypatch.setattr(hud_mod.subprocess, "Popen", _fake_popen)

    closed = []
    client = HUDClient(host="127.0.0.1", control_port=45799, token="super-secret-token")
    rc = hud_mod.launch_hud(client, on_close=lambda: closed.append(True))

    assert rc == 0
    assert closed == [True]
    cmd = captured["cmd"]
    assert cmd == [
        "/usr/bin/python3",
        "-m",
        "sims4_mcp.roleplay.hud",
        "--attach-direct",
        "--host",
        "127.0.0.1",
        "--control-port",
        "45799",
    ]
    assert "super-secret-token" not in " ".join(cmd)
    env = captured["env"]
    assert env["SIMS4_ST_HUD_TOKEN"] == "super-secret-token"
    assert env["SIMS4_ST_HUD_NO_REEXEC"] == "1"
    expected_src = str(Path(hud_mod.__file__).resolve().parents[2])
    assert expected_src in env["PYTHONPATH"].split(os.pathsep)


def test_launch_hud_raises_when_no_gtk4_available(monkeypatch):
    from sims4_mcp.roleplay import hud as hud_mod

    monkeypatch.delenv("SIMS4_ST_HUD_NO_REEXEC", raising=False)
    monkeypatch.setattr(hud_mod, "_has_inprocess_gtk4", lambda: False)
    monkeypatch.setattr(hud_mod, "_find_system_gtk4_python", lambda: None)

    client = HUDClient(host="127.0.0.1", control_port=45799, token="")
    with pytest.raises(RuntimeError) as exc_info:
        hud_mod.launch_hud(client)
    msg = str(exc_info.value)
    assert "uv sync --extra hud" in msg
    assert "sims4-st-daemon" in msg


def test_hud_main_attach_direct_skips_config(monkeypatch):
    from sims4_mcp.roleplay import config as config_mod
    from sims4_mcp.roleplay import hud as hud_mod

    monkeypatch.setenv("SIMS4_ST_HUD_TOKEN", "secret")
    monkeypatch.setattr(
        config_mod,
        "load_config",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("load_config should not be called")),
    )

    seen: dict = {}

    def _fake_launch(client, *, on_close=None):
        seen["host"] = client.host
        seen["control_port"] = client.control_port
        seen["token"] = client.token
        return 0

    monkeypatch.setattr(hud_mod, "launch_hud", _fake_launch)

    rc = hud_mod.main(["--attach-direct", "--host", "127.0.0.1", "--control-port", "45799"])
    assert rc == 0
    assert seen == {"host": "127.0.0.1", "control_port": 45799, "token": "secret"}


def test_gtk_hud_spawn_autoselect_and_departed_target_fallback(gtk_offscreen):
    pump = gtk_offscreen

    class _FakeHUDClient:
        def __init__(self) -> None:
            self.scene_data = {
                "ok": True,
                "connected": True,
                "profile": "nanogpt_balanced",
                "ui_mode": "hud",
                "active_character": "jane_doe",
                "active_character_name": "Jane Doe",
                "bound_target_sim_id": None,
                "characters": ["jane_doe"],
                "profiles": ["nanogpt_balanced"],
                "providers": {"nanogpt": {"protocol": "openai", "base_url": "https://nano-gpt.com/api/v1", "has_key": True}},
                "active_tiers": {},
                "scene": {
                    "ok": True,
                    "lot": {"name": "Streamlet Single", "sim_time_hhmm": "12:00"},
                    "sims": [
                        {"sim_id": 1001, "name": "Nova Curious", "mood": "Mood_Happy"},
                        {"sim_id": 2002, "name": "Alex Solano", "mood": "Mood_Fine"},
                    ],
                },
            }

        def history(self, **_kw) -> dict:
            return {"ok": True, "turns": []}

        def scene(self, radius: float = 16.0) -> dict:
            return self.scene_data

        def spawn_card(self, card_id=None) -> dict:
            return {"ok": True, "sim_id": 3003, "full_name": "Jane Doe"}

    fake_client = _FakeHUDClient()
    _app, win = _build_hud_app_and_window(fake_client)  # type: ignore[arg-type]
    try:
        deadline = time.monotonic() + 3.0
        while win.target_combo.get_model().get_n_items() < 2 and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        assert win._active_sim_id == 1001
        assert win._selected_target_sim_id() == 2002

        # Spawn Jane Doe (3003) -> preferred target set to 3003, auto-selected once instanced
        win._on_spawn_done({"ok": True, "sim_id": 3003, "full_name": "Jane Doe"}, "Spawned jane_doe")
        assert win._preferred_target_sim_id == 3003

        fake_client.scene_data["bound_target_sim_id"] = 3003
        fake_client.scene_data["scene"]["sims"] = [
            {"sim_id": 1001, "name": "Nova Curious", "mood": "Mood_Happy"},
            {"sim_id": 2002, "name": "Alex Solano", "mood": "Mood_Fine"},
            {"sim_id": 3003, "name": "Jane Doe", "mood": "Mood_Flirty"},
        ]
        win._on_scene(fake_client.scene_data)
        assert win._selected_target_sim_id() == 3003

        # If Jane departs, fall back to Alex (2002), never [You] (1001)
        fake_client.scene_data["bound_target_sim_id"] = None
        fake_client.scene_data["scene"]["sims"] = [
            {"sim_id": 1001, "name": "Nova Curious", "mood": "Mood_Happy"},
            {"sim_id": 2002, "name": "Alex Solano", "mood": "Mood_Fine"},
        ]
        win._on_scene(fake_client.scene_data)
        assert win._selected_target_sim_id() == 2002
    finally:
        win.close()
        pump()


def _make_chara_png(payload: dict | None, *, keyword: bytes = b"chara") -> bytes:
    """Build a minimal valid PNG, optionally embedding a SillyTavern tEXt chunk."""
    import base64
    import struct
    import zlib

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if payload is not None:
        encoded = base64.b64encode(json.dumps(payload).encode("utf-8"))
        parts.append(_chunk(b"tEXt", keyword + b"\x00" + encoded))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def test_import_character_card_file_json_png_and_errors(tmp_path):
    from sims4_mcp.roleplay import cards as cards_mod

    rp_home = tmp_path / "rp_home"
    src_dir = tmp_path / "incoming"
    src_dir.mkdir()

    # 1. Valid V2 JSON card + companion sidecar
    json_src = src_dir / "Aria Vance.json"
    json_src.write_text(
        json.dumps({"spec": "chara_card_v2", "data": {"name": "Aria Vance", "description": "Pilot"}}),
        encoding="utf-8",
    )
    (src_dir / "Aria Vance.sims4.json").write_text(
        json.dumps({"age": "young_adult", "gender": "female"}),
        encoding="utf-8",
    )
    card1, dest1 = cards_mod.import_character_card_file(json_src, rp_home)
    assert card1.card_id == "Aria_Vance"
    assert card1.name == "Aria Vance"
    assert dest1 == rp_home / "characters" / "Aria_Vance.json"
    assert (rp_home / "characters" / "Aria_Vance.sims4.json").is_file()

    # 2. Duplicate disambiguation (_2) vs overwrite=True
    card2, dest2 = cards_mod.import_character_card_file(json_src, rp_home)
    assert card2.card_id == "Aria_Vance_2"
    assert dest2 == rp_home / "characters" / "Aria_Vance_2.json"

    json_src.write_text(
        json.dumps({"spec": "chara_card_v2", "data": {"name": "Aria Updated", "description": "Ace"}}),
        encoding="utf-8",
    )
    card_ow, dest_ow = cards_mod.import_character_card_file(json_src, rp_home, overwrite=True)
    assert dest_ow == dest1
    assert card_ow.name == "Aria Updated"

    # 3. Valid PNG card with tEXt chara chunk
    png_src = src_dir / "mara.png"
    png_src.write_bytes(_make_chara_png({"spec": "chara_card_v2", "data": {"name": "Mara Jade"}}))
    card_png, dest_png = cards_mod.import_character_card_file(png_src, rp_home)
    assert card_png.card_id == "mara"
    assert card_png.name == "Mara Jade"
    assert dest_png.suffix == ".png"

    # 4. Error cases (nothing bad copied into characters/)
    bad_png = src_dir / "no_chara.png"
    bad_png.write_bytes(_make_chara_png(None))
    with pytest.raises(ValueError, match="chara"):
        cards_mod.import_character_card_file(bad_png, rp_home)
    assert not (rp_home / "characters" / "no_chara.png").exists()

    sidecar_src = src_dir / "extra.sims4.json"
    sidecar_src.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Sidecar"):
        cards_mod.import_character_card_file(sidecar_src, rp_home)

    bad_ext = src_dir / "note.txt"
    bad_ext.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported"):
        cards_mod.import_character_card_file(bad_ext, rp_home)

    list_json = src_dir / "list.json"
    list_json.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError, match="top-level object"):
        cards_mod.import_character_card_file(list_json, rp_home)


def test_daemon_import_card_json_and_png(tmp_path):
    rp_home = tmp_path / "rp_home"
    src_dir = tmp_path / "incoming"
    src_dir.mkdir()

    json_src = src_dir / "nova.json"
    json_src.write_text(
        json.dumps({"spec": "chara_card_v2", "data": {"name": "Nova Star"}}),
        encoding="utf-8",
    )
    png_src = src_dir / "kaelen.png"
    png_src.write_bytes(_make_chara_png({"spec": "chara_card_v2", "data": {"name": "Kaelen Vos"}}))

    daemon = RoleplayDaemon(home=rp_home, dry_run=True)

    res_missing = asyncio.run(daemon.handle_control("daemon.import_card", {}))
    assert res_missing["ok"] is False

    res_bad = asyncio.run(daemon.handle_control("daemon.import_card", {"path": str(src_dir / "nope.json")}))
    assert res_bad["ok"] is False

    res_json = asyncio.run(daemon.handle_control("daemon.import_card", {"path": str(json_src)}))
    assert res_json["ok"] is True
    assert res_json["card_id"] == "nova"
    assert res_json["name"] == "Nova Star"
    assert daemon.config.active_character == "nova"
    assert "nova" in res_json["characters"]

    res_png = asyncio.run(daemon.handle_control("daemon.import_card", {"path": str(png_src)}))
    assert res_png["ok"] is True
    assert res_png["card_id"] == "kaelen"
    assert res_png["name"] == "Kaelen Vos"
    assert daemon.config.active_character == "kaelen"
    assert {"nova", "kaelen"}.issubset(set(res_png["characters"]))


def test_hud_client_import_card_and_gtk_button(gtk_offscreen, monkeypatch):
    pump = gtk_offscreen

    seen: list[tuple[str, dict]] = []
    client = HUDClient()
    monkeypatch.setattr(client, "_call", lambda m, p, timeout=10.0: (seen.append((m, p)) or {"ok": True}))
    client.import_card("/tmp/mara.png", card_id="mara", activate=True, overwrite=True)
    assert seen == [(
        "daemon.import_card",
        {"path": "/tmp/mara.png", "activate": True, "overwrite": True, "card_id": "mara"},
    )]

    class _FakeHUDClient:
        def __init__(self) -> None:
            self.imported_paths: list[str] = []
            self.cards = ["jane_doe"]
            self.active = "jane_doe"

        def history(self, **_kw) -> dict:
            return {"ok": True, "turns": []}

        def scene(self, radius: float = 16.0) -> dict:
            return {
                "ok": True,
                "connected": True,
                "profile": "dry_run",
                "ui_mode": "hud",
                "active_character": self.active,
                "active_character_name": self.active,
                "characters": list(self.cards),
                "profiles": ["dry_run"],
                "providers": {},
                "active_tiers": {},
                "scene": {"ok": True, "lot": {"name": "Lot"}, "sims": []},
            }

        def import_card(self, path: str, *, activate: bool = True, **_kw) -> dict:
            self.imported_paths.append(path)
            if "mara" in path:
                if "mara" not in self.cards:
                    self.cards.append("mara")
                if activate:
                    self.active = "mara"
                return {
                    "ok": True,
                    "card_id": "mara",
                    "name": "Mara Jade",
                    "characters": list(self.cards),
                    "active_character": self.active,
                }
            return {"ok": False, "error": "invalid card"}

    fake_client = _FakeHUDClient()
    _app, win = _build_hud_app_and_window(fake_client)  # type: ignore[arg-type]
    try:
        assert hasattr(win, "add_card_btn")
        deadline = time.monotonic() + 3.0
        while win.card_combo.get_model().get_n_items() < 1 and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        assert win._selected_card_id() == "jane_doe"
        win._import_card_path("/tmp/mara.png")
        deadline = time.monotonic() + 3.0
        while win._selected_card_id() != "mara" and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        assert fake_client.imported_paths == ["/tmp/mara.png"]
        assert win._card_items == ["jane_doe", "mara"]
        assert win._selected_card_id() == "mara"
        assert hasattr(win, "auto_look_btn")
        assert hasattr(win, "import_tray_btn")
    finally:
        win.close()
        pump()


def test_hud_client_auto_generate_look_payload(monkeypatch):
    seen: list[tuple[str, dict, float]] = []
    client = HUDClient()
    monkeypatch.setattr(
        client,
        "_call",
        lambda m, p, timeout=10.0: (seen.append((m, p, timeout)) or {"ok": True}),
    )
    res = client.auto_generate_look(
        "elena",
        style_prompt="gothic glasses",
        apply_to_sim_id=2001,
        replace=True,
        switch_to_outfit="FORMAL",
    )
    assert res["ok"] is True
    assert seen == [(
        "daemon.auto_generate_look",
        {
            "style_prompt": "gothic glasses",
            "replace": True,
            "card_id": "elena",
            "apply_to_sim_id": 2001,
            "switch_to_outfit": "FORMAL",
        },
        90.0,
    )]


def test_action_tracker_pure_helpers():
    # Float rounding + delta + named buff + mood + fallback/adapted/skipped/failed badges
    summary_fb = format_action_summary(
        [
            {
                "sim_id": 1001,
                "fallback_gesture": "sim_Chat",
                "fallback_used": True,
                "status": "fallback_queued",
            },
            {
                "sim_id": 2001,
                "affordance": "seating_Sit",
                "target_object": "Modern Sofa",
                "adapted": True,
                "status": "queued",
            },
            {
                "sim_id": 2001,
                "status": "skipped_duplicate_social",
            },
        ],
        [
            {
                "relationships": {"friendship": 8.399999999999, "romance": 4.0},
                "relationship_deltas": {"friendship": 3, "romance": 4},
                "mood_requested": "flirty",
                "buffs_added": [10655],
                "buff_names_added": ["Happy Conversation"],
            }
        ],
    )
    assert "fallback:sim_Chat" in summary_fb
    assert "~seating_Sit@Modern Sofa" in summary_fb
    assert "skipped:dup_social" in summary_fb
    assert "friendship: 8.4 (+3)" in summary_fb
    assert "8.399999999999" not in summary_fb
    assert "mood:flirty" in summary_fb
    assert "+buff Happy Conversation" in summary_fb

    # Live Sim queue formatting
    active_line = format_live_sim_queue_line(
        {
            "sim_id": 1001,
            "name": "Alex",
            "mood": "Mood_Happy",
            "posture": "Standing",
            "friendship": 10.0,
            "running_interactions": ["sim_Chat"],
            "autonomy_held": True,
        },
        is_active=True,
    )
    assert "Alex [You]" in active_line
    assert "Happy" in active_line
    assert "Friend" not in active_line
    assert "Lock: ON" in active_line
    assert "Queue: sim_Chat" in active_line

    target_line = format_live_sim_queue_line(
        {
            "sim_id": 2001,
            "name": "Jane Doe",
            "mood": "Mood_Flirty",
            "posture": "Seated",
            "friendship": 8.399999999999,
            "romance": 12.0,
            "running_interactions": [],
        },
        is_active=False,
    )
    assert "Friend 8.4" in target_line
    assert "Rom 12.0" in target_line
    assert "Queue: idle" in target_line

    # Trace entries across key statuses + unsigned 64-bit IDs
    trace_fb = build_action_trace_entry(
        turn_index=1,
        speaker="Jane Doe",
        player_text="*I hug her*",
        actions=[
            {
                "sim_id": 0x8000000000001234,
                "sim_name": "Alex",
                "target_sim_id": 0xF000000000005678,
                "target_sim_name": "Jane Doe",
                "requested_affordance_id": 316225,
                "requested_display_name": "Warm Hug",
                "fallback_affordance_id": 13998,
                "fallback_affordance": "sim_Chat",
                "fallback_gesture": "sim_Chat",
                "fallback_reason": "mixer_test_failed",
                "status": "fallback_queued",
                "fallback_used": True,
            }
        ],
        mutations=[
            {
                "sim_id": 0xF000000000005678,
                "sim_name": "Jane Doe",
                "relationships": {"friendship": 8.399999999999},
                "relationship_deltas": {"friendship": 3},
                "mood_requested": "happy",
                "current_mood": "Mood_Happy",
                "buffs_added": [10655],
                "buff_names_added": ["Happy Conversation"],
                "buffs_missing": [999999],
            }
        ],
        router_decision={"interaction_type": "physical_scene", "recommended_tier": "standard", "action_cues": ["hug her"]},
        action_model="jev-systemone",
        elapsed_ms=420,
    )
    assert trace_fb["status"] == "fallback"
    assert trace_fb["status_level"] == "warning"
    assert "Friendship: 8.4 (+3)" in trace_fb["plain_tooltip"]
    assert "-100 to +100" in trace_fb["plain_tooltip"]
    assert "mixer_test_failed" in trace_fb["plain_tooltip"]
    assert "missing buff IDs 999999" in trace_fb["plain_tooltip"]

    trace_gated = build_action_trace_entry(
        turn_index=2,
        speaker="Jane Doe",
        router_decision={"interaction_type": "casual_banter", "recommended_tier": "cheap", "gate_skipped": True},
        action_gate_skipped=True,
    )
    assert trace_gated["status"] == "skipped_by_router"
    assert "gated" in trace_gated["router_summary"]

    trace_err = build_action_trace_entry(
        turn_index=3,
        speaker="Jane Doe",
        action_error="TimeoutError: request timed out",
    )
    assert trace_err["status"] == "error"
    assert trace_err["status_level"] == "error"


def test_gtk_hud_action_tracker_drawer_and_chip_click(gtk_offscreen):
    pump = gtk_offscreen

    class _TrackerFakeClient:
        def status(self):
            return {"ok": True, "connected": True}

        def history(self, limit=12):
            return {"ok": True, "turns": []}

        def scene(self, radius=16.0):
            return {
                "ok": True,
                "connected": True,
                "active_character": "jane_doe",
                "characters": ["jane_doe"],
                "scene": {
                    "lot": {"name": "Park", "sim_time_hhmm": "14:00"},
                    "sims": [
                        {
                            "sim_id": 1001,
                            "name": "Alex",
                            "mood": "Mood_Happy",
                            "posture": "Standing",
                            "running_interactions": ["sim_Chat"],
                            "autonomy_held": True,
                        },
                        {
                            "sim_id": 2001,
                            "name": "Jane Doe",
                            "mood": "Mood_Flirty",
                            "posture": "Standing",
                            "friendship": 8.399999999999,
                            "romance": 4.0,
                            "running_interactions": [],
                        },
                    ],
                },
            }

        def chat(self, text, **_kw):
            return {
                "ok": True,
                "speaker_name": "Jane Doe",
                "reply_text": "Hey there! *smiles*",
                "model_used": "deepseek/deepseek-chat-v3",
                "action_model_used": "jev-systemone",
                "action_status": "fallback",
                "elapsed_ms": 250,
                "router_decision": {"interaction_type": "physical_scene", "recommended_tier": "standard"},
                "actions_dispatched": [
                    {
                        "sim_id": 1001,
                        "sim_name": "Alex",
                        "target_sim_id": 2001,
                        "target_sim_name": "Jane Doe",
                        "requested_affordance_id": 316225,
                        "requested_display_name": "Warm Hug",
                        "fallback_gesture": "sim_Chat",
                        "fallback_reason": "test_failed",
                        "status": "fallback_queued",
                        "fallback_used": True,
                    }
                ],
                "mutations_applied": [
                    {
                        "sim_id": 2001,
                        "sim_name": "Jane Doe",
                        "relationships": {"friendship": 8.399999999999},
                        "relationship_deltas": {"friendship": 3},
                        "buffs_added": [10655],
                        "buff_names_added": ["Happy Conversation"],
                    }
                ],
            }

    _app, win = _build_hud_app_and_window(_TrackerFakeClient())  # type: ignore[arg-type]
    try:
        assert win.is_tracker_visible is False
        deadline = time.monotonic() + 3.0
        while win.target_combo.get_model().get_n_items() < 2 and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        win.input_box.set_text("*I hug her*")
        win._send_chat()
        deadline = time.monotonic() + 3.0
        while not win._action_traces and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)
        pump()

        assert len(win._action_traces) == 1
        assert win._action_traces[0]["status"] == "fallback"
        assert "8.4" in win._action_traces[0]["plain_tooltip"]
        assert "8.399999999999" not in win._action_traces[0]["plain_tooltip"]

        # Toggle tracker open/closed via API and header button
        win.toggle_action_tracker(True)
        pump()
        assert win.is_tracker_visible is True
        assert win.tracker_btn.get_active() is True

        # Collapse hides both transcript and tracker revealer cleanly
        win.toggle_collapsed()
        pump()
        assert win.transcript_scroll.get_visible() is False
        assert win.tracker_revealer.get_visible() is False

        win.toggle_collapsed()
        pump()
        assert win.transcript_scroll.get_visible() is True
        assert win.tracker_revealer.get_visible() is True

        # Clear button resets traces
        win._clear_action_traces()
        pump()
        assert win._action_traces == []
    finally:
        win.close()
        pump()


def test_hud_renders_model_label_under_messages(gtk_offscreen):
    pump = gtk_offscreen
    from gi.repository import Gtk

    class _ModelLabelClient:
        def scene(self, radius=16.0):
            return {
                "ok": True,
                "connected": True,
                "profile": "openrouter_balanced",
                "active_character": "jane_doe",
                "characters": ["jane_doe"],
                "profiles": ["openrouter_balanced"],
                "providers": {"openrouter": {"protocol": "openai", "has_key": True}},
                "active_tiers": {
                    "standard": {"provider": "openrouter", "model": "deepseek/deepseek-chat-v3-0324"},
                },
                "scene": {
                    "lot": {"name": "Park", "sim_time_hhmm": "12:00"},
                    "sims": [
                        {"sim_id": 1001, "name": "Alex", "mood": "Fine", "instanced": True},
                        {"sim_id": 2001, "name": "Jane Doe", "mood": "Happy", "instanced": True},
                    ],
                },
            }

        def history(self, limit=12):
            return {
                "ok": True,
                "turns": [
                    {"role": "user", "speaker": "Alex", "content": "Hi Jane!"},
                    {
                        "role": "assistant",
                        "speaker": "Jane Doe",
                        "content": "*waves* Hey Alex!",
                        "model_used": "google/gemini-2.0-flash-001",
                        "router_tier": "cheap",
                    },
                ],
            }

        def chat(self, text, **_kw):
            return {
                "ok": True,
                "speaker_name": "Jane Doe",
                "reply_text": "*smiles* Good to see you!",
                "model_used": "deepseek/deepseek-chat-v3-0324",
                "action_model_used": "typesafe/jev-latest",
                "router_decision": {"interaction_type": "physical_scene", "recommended_tier": "standard"},
                "actions_dispatched": [],
                "mutations_applied": [],
            }

    def _find_model_footers(root):
        found = []
        stack = [root]
        while stack:
            w = stack.pop()
            if isinstance(w, Gtk.Label) and w.has_css_class("msg-model-footer"):
                found.append((w.get_text(), w.get_tooltip_text() or ""))
            child = w.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        return found

    _app, win = _build_hud_app_and_window(_ModelLabelClient())  # type: ignore[arg-type]
    try:
        deadline = time.monotonic() + 3.0
        while not _find_model_footers(win.messages_box) and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        hist_footers = _find_model_footers(win.messages_box)
        assert len(hist_footers) == 1
        assert "Model: google/gemini-2.0-flash-001" in hist_footers[0][0]
        assert "cheap" in hist_footers[0][0]
        assert "google/gemini-2.0-flash-001" in hist_footers[0][1]

        win.input_box.set_text("*waves back*")
        win._send_chat()
        deadline = time.monotonic() + 3.0
        while len(_find_model_footers(win.messages_box)) < 2 and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)
        pump()

        all_footers = _find_model_footers(win.messages_box)
        assert len(all_footers) == 2
        texts = [t for t, _tt in all_footers]
        tooltips = [tt for _t, tt in all_footers]
        assert any("Model: deepseek/deepseek-chat-v3-0324" in t and "standard" in t for t in texts)
        assert any(
            "deepseek/deepseek-chat-v3-0324" in tt and "typesafe/jev-latest" in tt
            for tt in tooltips
        )
    finally:
        win.close()
        pump()


def test_duplicate_sim_label_and_daemon_delete_sim(tmp_path):
    from sims4_mcp.roleplay.hud import format_sim_label

    # 1. Pure helper disambiguates duplicates only when requested
    assert format_sim_label({"sim_id": 669092035444998199, "name": "Jane Doe", "mood": "Flirty"}) == "Jane Doe (Flirty)"
    assert (
        format_sim_label(
            {"sim_id": 669092035444998199, "name": "Jane Doe", "mood": "Flirty"},
            show_id_suffix=True,
        )
        == "Jane Doe #8199 (Flirty)"
    )

    # 2. Daemon + harness unbind + MockWorldState delete_sim over live control socket
    async def _run_daemon_test() -> None:
        home = init_workspace(tmp_path / "rp_home")
        (home / "characters" / "jane_doe.json").write_text(
            json.dumps({"spec": "chara_card_v2", "spec_version": "2.0", "data": {"name": "Jane Doe"}}),
            encoding="utf-8",
        )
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
                        res = world.handle_rpc(str(msg.get("method", "")), msg.get("params") or {})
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

            dup = world.handle_rpc("generate_sim_from_card", {"mode": "spawn", "full_name": "Jane Doe"})
            dup_id = int(dup["sim_id"])
            daemon.harness.bind_card_sim("jane_doe", dup_id)
            assert daemon.harness.get_bound_sim_id("jane_doe") == dup_id

            res_active = await asyncio.to_thread(client.delete_sim, 1001)
            assert res_active["ok"] is False
            assert res_active["error"] == "cannot_delete_active_sim"

            res_ok = await asyncio.to_thread(client.delete_sim, dup_id)
            assert res_ok["ok"] is True
            assert res_ok["deleted"] is True
            assert dup_id not in world.sims
            assert daemon.harness.get_bound_sim_id("jane_doe") is None
        finally:
            bridge_task.cancel()
            await daemon.stop()

    asyncio.run(_run_daemon_test())


def test_gtk_hud_duplicate_disambiguation_and_delete_sim(gtk_offscreen):
    pump = gtk_offscreen
    deleted_calls = []

    class _DupSimsClient:
        def __init__(self):
            self.sims = [
                {"sim_id": 1001, "name": "Nova Curious", "mood": "Flirty", "instanced": True},
                {"sim_id": 669092035444998199, "name": "Jane Doe", "mood": "Flirty", "instanced": True},
                {"sim_id": 669092034750054450, "name": "Jane Doe", "mood": "Energized", "instanced": True},
            ]

        def scene(self, radius=16.0):
            return {
                "ok": True,
                "connected": True,
                "profile": "nanogpt_balanced",
                "active_character": "jane_doe",
                "characters": ["jane_doe"],
                "profiles": ["nanogpt_balanced"],
                "providers": {},
                "active_tiers": {},
                "scene": {"lot": {"name": "Streamlet Single", "sim_time_hhmm": "12:35"}, "sims": list(self.sims)},
            }

        def history(self, limit=12):
            return {"ok": True, "turns": []}

        def delete_sim(self, sim_id):
            deleted_calls.append(int(sim_id))
            self.sims = [s for s in self.sims if int(s["sim_id"]) != int(sim_id)]
            return {"ok": True, "sim_id": int(sim_id), "full_name": "Jane Doe", "deleted": True}

    client = _DupSimsClient()
    _app, win = _build_hud_app_and_window(client)  # type: ignore[arg-type]
    try:
        deadline = time.monotonic() + 3.0
        while len(win._target_items) < 3 and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        labels = [lbl for _sid, lbl in win._target_items]
        assert labels[0] == "Nova Curious (Flirty) [You]"
        assert "Jane Doe #8199 (Flirty)" in labels
        assert "Jane Doe #4450 (Energized)" in labels
        assert hasattr(win, "delete_sim_btn")

        win._delete_sim_confirmed(669092034750054450, "Jane Doe #4450 (Energized)")
        deadline = time.monotonic() + 3.0
        while (not deleted_calls or len(win._target_items) > 2) and time.monotonic() < deadline:
            pump()
            time.sleep(0.02)

        assert deleted_calls == [669092034750054450]
        remaining_labels = [lbl for _sid, lbl in win._target_items]
        assert remaining_labels == ["Nova Curious (Flirty) [You]", "Jane Doe (Flirty)"]
    finally:
        win.close()
        pump()


def test_format_live_sim_queue_line_with_and_without_pronouns():
    from sims4_mcp.roleplay.hud import format_live_sim_queue_line

    plain = format_live_sim_queue_line(
        {"sim_id": 1001, "name": "Nova Curious", "mood": "Mood_Fine", "posture": "Standing"},
        is_active=True,
    )
    assert plain.startswith("Nova Curious [You] · Fine · Standing")

    with_pronouns = format_live_sim_queue_line(
        {
            "sim_id": 1001,
            "name": "Nova Curious",
            "pronouns": {"label": "they/them", "custom": True},
            "mood": "Mood_Flirty",
            "posture": "Standing",
        },
        is_active=True,
    )
    assert with_pronouns.startswith("Nova Curious (they/them) [You] · Flirty · Standing")


def test_daemon_game_action_reaction_poll_toggle_and_coalesce(tmp_path):
    async def _run() -> None:
        home = init_workspace(tmp_path / "st_react_daemon")
        cfg = load_config(home)
        cfg.ui.game_action_cooldown_s = 0.0
        cfg.ui.react_to_game_actions = True
        cfg.active_profile = "dry_run"

        daemon = RoleplayDaemon(
            home=home,
            config=cfg,
            host="127.0.0.1",
            port=0,
            control_port=0,
            ui_mode="hud",
            dry_run=True,
        )
        await daemon.start()

        world = MockWorldState(with_ww_mock=False)
        rpc_log: list[tuple[str, dict]] = []

        async def _mock_bridge() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            reader, writer = await asyncio.open_connection(daemon.hub.host, daemon.hub.actual_port)
            writer.write(json.dumps({"type": "hello", "token": "", "adapters": []}).encode("utf-8") + b"\n")
            await writer.drain()
            ack_line = await reader.readline()
            ack = json.loads(ack_line.decode("utf-8"))
            assert ack["observe_player_actions"] is True

            async def _pump() -> None:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    msg = json.loads(line.decode("utf-8"))
                    if msg.get("type") == "rpc":
                        rpc_log.append((msg["method"], msg.get("params") or {}))
                        res = world.handle_rpc(msg["method"], msg.get("params") or {})
                        writer.write(
                            json.dumps({"type": "rpc_result", "id": msg["id"], "ok": True, "result": res}).encode("utf-8")
                            + b"\n"
                        )
                        await writer.drain()

            asyncio.create_task(_pump())
            return reader, writer

        _reader, writer = await _mock_bridge()
        try:
            # 1. Select target Sim via control RPC
            sel_res = await daemon.handle_control("daemon.select_target", {"target_sim_id": 2001})
            assert sel_res == {"ok": True, "selected_target_sim_id": 2001}

            # 2. Emit player_action from mock bridge -> daemon emits reaction_started + reaction_turn
            writer.write(
                json.dumps({
                    "type": "event",
                    "event": "player_action",
                    "data": {
                        "interaction_id": 1001,
                        "actor_sim_id": 1001,
                        "actor_name": "Alex",
                        "affordance_id": 28612,
                        "affordance_name": "mixer_social_Kiss_targeted_romance_middleScore",
                        "interaction_kind": "social_mixer",
                        "is_social": True,
                        "target_sim_id": 2001,
                        "target_sim_name": "Jane Doe",
                        "pie_category": "Romance",
                    },
                }).encode("utf-8")
                + b"\n"
            )
            await writer.drain()

            deadline = time.monotonic() + 5.0
            polled = {"events": []}
            while time.monotonic() < deadline:
                polled = await daemon.handle_control("daemon.poll_updates", {"after_seq": 0})
                if len(polled["events"]) >= 2:
                    break
                await asyncio.sleep(0.05)
            assert [e["type"] for e in polled["events"]] == ["reaction_started", "reaction_turn"]
            assert polled["events"][0]["data"]["action_text"] == "*[In-Game] Kiss → Jane Doe*"
            assert polled["events"][1]["data"]["turn"]["trigger_source"] == "game_action"
            last_seq = polled["latest_seq"]

            # 3. Coalescing: 3 rapid overlapping actions execute first + latest (at most 2 turns)
            orig_proc = daemon.harness.process_game_action
            seen_affs: list[int] = []

            async def _slow_proc(action_data, **kw):
                seen_affs.append(int(action_data["affordance_id"]))
                await asyncio.sleep(0.15)
                return await orig_proc(action_data, **kw)

            daemon.harness.process_game_action = _slow_proc  # type: ignore[method-assign]
            t1 = asyncio.create_task(
                daemon._handle_player_action_event(
                    {"actor_sim_id": 1001, "affordance_id": 26162, "affordance_name": "Flirt", "is_social": True, "target_sim_id": 2001}
                )
            )
            await asyncio.sleep(0.03)
            t2 = asyncio.create_task(
                daemon._handle_player_action_event(
                    {"actor_sim_id": 1001, "affordance_id": 25864, "affordance_name": "OfferRose", "is_social": True, "target_sim_id": 2001}
                )
            )
            t3 = asyncio.create_task(
                daemon._handle_player_action_event(
                    {"actor_sim_id": 1001, "affordance_id": 97070, "affordance_name": "KissCheek", "is_social": True, "target_sim_id": 2001}
                )
            )
            await asyncio.gather(t1, t2, t3)
            daemon.harness.process_game_action = orig_proc  # type: ignore[method-assign]
            assert seen_affs == [26162, 97070]  # middle (25864) coalesced away!

            # 4. Toggle OFF forwards set_action_observer RPC, persists to TOML, and suppresses actions
            st = await daemon.handle_control(
                "daemon.set_react_mode",
                {"enabled": False, "scope": "character_only", "cooldown_s": 2.5, "persist": True},
            )
            assert st["react_to_game_actions"] is False
            assert st["game_action_scope"] == "character_only"
            assert st["game_action_cooldown_s"] == 2.5
            assert any(m == "set_action_observer" and p.get("enabled") is False for m, p in rpc_log)
            assert world.observe_player_actions is False

            reloaded = load_config(home)
            assert reloaded.ui.react_to_game_actions is False
            assert reloaded.ui.game_action_scope == "character_only"
            assert reloaded.ui.game_action_cooldown_s == 2.5

            prev_seq = daemon._hud_event_seq
            await daemon._handle_player_action_event(
                {"actor_sim_id": 1001, "affordance_id": 28612, "affordance_name": "Kiss", "is_social": True, "target_sim_id": 2001}
            )
            assert daemon._hud_event_seq == prev_seq
            assert last_seq < prev_seq
        finally:
            writer.close()
            await daemon.stop()

    asyncio.run(_run())


def test_hud_error_handling_restart_seq_and_empty_scene(gtk_offscreen):
    pump = gtk_offscreen

    class _RegClient:
        def history(self, *, limit: int = 12) -> dict:
            return {"ok": True, "turns": []}

        def scene(self, *, radius: float = 16.0) -> dict:
            return {"ok": True, "connected": True, "scene": {"sims": [], "lot": {}}}

    _app, win = _build_hud_app_and_window(_RegClient())  # type: ignore[arg-type]
    try:
        pump()

        # 1. _on_action / _on_spawn_done treat ok=False with sim_id as failure
        before_pref = win._preferred_target_sim_id
        win._on_spawn_done({"ok": False, "sim_id": 2001, "error": "boom"}, "Spawned")
        assert win._preferred_target_sim_id == before_pref
        win._on_action({"ok": False, "sim_id": 2001, "error": "boom"}, "Should fail")

        # 2. _on_events_polled recovers after daemon restart and preserves active chat thinking row
        win._event_seq_initialized = True
        win._last_event_seq = 50
        win._chat_in_flight = True
        win._show_thinking()
        assert win._thinking_row is not None
        win._on_events_polled({
            "ok": True,
            "latest_seq": 2,
            "events": [{
                "seq": 2,
                "type": "reaction_error",
                "data": {"error": "temp"},
            }],
        })
        assert win._last_event_seq == 2
        assert win._thinking_row is not None  # preserved while _chat_in_flight=True
        win._chat_in_flight = False
        win._clear_thinking()

        # 3. _on_scene clears target_combo when sims becomes empty
        win._on_scene({
            "ok": True,
            "connected": True,
            "scene": {
                "lot": {"name": "Home"},
                "sims": [{"sim_id": 101, "name": "Alice", "is_active": True}],
            },
        })
        assert win.target_combo.get_model().get_n_items() == 1
        win._on_scene({
            "ok": True,
            "connected": True,
            "scene": {"lot": {"name": "Home"}, "sims": []},
        })
        assert win._target_items == []
        assert win.target_combo.get_model().get_n_items() == 0
    finally:
        win.close()
        pump()




