"""End-to-end tests for duplex loopback TCP IPC, Mock Bridge fallbacks, and new MCP tools."""

from __future__ import annotations

import asyncio
import json

from sims4_mcp import server
from sims4_mcp.live_bridge.mock_bridge import MockBridgeClient, MockWorldState
from sims4_mcp.live_bridge.session_client import (
    escape_scaleform_text,
    paginate_reply,
    set_local_bridge_handler,
)
from sims4_mcp.roleplay.config import init_workspace
from sims4_mcp.roleplay.daemon import RoleplayDaemon
from sims4_mcp.tuning import catalog


def _payload(result) -> dict:
    if result.structured_content:
        sc = result.structured_content
        return sc.get("result", sc)
    return json.loads(result.content[0].text)


def test_scaleform_escaping_and_pagination():
    raw = "<b>Hello & welcome!</b> " + ("This is a sentence about Willow Creek. " * 15)
    escaped = escape_scaleform_text(raw)
    assert "&lt;b&gt;" in escaped and "&amp;" in escaped
    pages = paginate_reply(escaped, max_chars=200)
    assert len(pages) >= 3
    assert all(len(p) <= 200 for p in pages)


def test_real_loopback_tcp_duplex_session_and_fallback(tmp_path):
    async def run():
        home = init_workspace(tmp_path / "st_home")
        daemon = RoleplayDaemon(
            home=home,
            host="127.0.0.1",
            port=0,
            control_port=0,
            dry_run=True,
        )
        await daemon.start()
        world = MockWorldState(with_ww_mock=True)
        client = MockBridgeClient(
            host=daemon.hub.host,
            port=daemon.hub.actual_port,
            world=world,
        )
        try:
            ack = await client.connect()
            assert ack["ok"] is True
            assert daemon.hub.is_connected

            # Turn 1: Water Glass exists on lot -> queued directly
            t1 = await client.send_turn_and_wait(
                '"Hey, how are you doing?" *Smiles at Jane while drinking water*'
            )
            assert t1["ok"] is True
            assert any(a.get("status") == "queued" and a.get("target_object") == "Water Glass"
                       for a in world.action_log)

            # Switch UI mode to modal over IPC
            await client.send_event("set_ui_mode", {"ui_mode": "modal"})
            await asyncio.sleep(0.05)
            assert world.ui_mode == "modal"

            # Remove Water Glass from lot -> Turn 2 triggers graceful fallback
            assert world.remove_object("Water Glass") is True
            t2 = await client.send_turn_and_wait('*drinks water again* "Still thirsty!"')
            assert t2["ok"] is True
            assert t2["reply"]["ui_mode"] == "modal"
            assert any(a.get("fallback_used") is True for a in world.action_log)
        finally:
            await client.close()
            await daemon.stop()

    asyncio.run(run())


def test_new_mcp_tools_registered_and_callable(tmp_path, monkeypatch):
    home = init_workspace(tmp_path / "st_home")
    monkeypatch.setenv("SIMS4_ST_HOME", str(home))
    catalog.seed_builtin_fallback_catalog()

    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    for required in (
        "search_game_catalog",
        "rebuild_catalog_index",
        "get_scene_context",
        "execute_sim_actions",
        "mutate_game_state",
        "generate_sim_from_card",
        "invoke_mod_adapter",
    ):
        assert required in names

    # Test catalog search via MCPServer
    cat_res = _payload(
        asyncio.run(server.mcp.call_tool("search_game_catalog", {"query": "drink water", "kind": "interaction"}))
    )
    assert cat_res["count"] >= 1
    assert cat_res["results"][0]["id"] == 13328

    # Wire mock world handler for live MCP tool calls
    world = MockWorldState(with_ww_mock=True)
    set_local_bridge_handler(world.handle_rpc)
    try:
        ctx = server.get_scene_context(actor_sim_id=1001, target_sim_id=2001)
        assert ctx["lot"]["name"] == "Willow Creek — Cozy Home"
        assert "wickedwhims" in ctx["adapters"]

        act = server.execute_sim_actions([
            {"sim_id": 1001, "affordance_id": 13328, "target_object_tag": "water"},
            {"sim_id": 2001, "affordance_id": 25824, "target_sim_id": 1001},
        ])
        assert len(act["results"]) == 2
        assert act["results"][0]["status"] == "queued"

        mut = server.mutate_game_state(
            sim_id=2001, target_sim_id=1001,
            relationship_deltas={"romance": 15}, add_buffs=[12488],
        )
        assert mut["applied"] is True
        assert mut["romance"] == 25
        assert mut["mood"] == "Flirty"

        spawned = server.generate_sim_from_card("jane_doe", mode="spawn")
        assert spawned["full_name"] == "Jane Doe"
        assert spawned["sim_id"] in world.sims

        ww = server.invoke_mod_adapter("wickedwhims", "get_arousal", '{"sim_id": 2001}')
        assert ww["status"] == "executed"
        missing_mod = server.invoke_mod_adapter("mccc", "ping")
        assert missing_mod["status"] == "adapter_not_loaded"
    finally:
        set_local_bridge_handler(None)

    # Unconnected bridge returns clean structured error
    disconnected = server.get_scene_context()
    assert disconnected["ok"] is False
    assert disconnected["error"] == "no_bridge_connected"


def test_catalog_lookup_by_ids_and_diagnose_bridge_log_filtering(tmp_path, monkeypatch):
    from sims4_mcp import config as mcp_config
    from sims4_mcp.tuning import catalog

    cache_dir = tmp_path / "lookup_cache"
    cache_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("SIMS4_CACHE_DIR", str(cache_dir))

    catalog.upsert_records([
        {
            "record": "casp",
            "instance": 424242,
            "name": "yfTop_Crop_Black",
            "display_name": "Black Crop Top",
            "body_type": 6,
            "colors": ["black"],
            "source": "vanilla:base",
        },
        {
            "record": "tuning",
            "kind": "interaction",
            "instance": 999111,
            "name": "sim_Chat",
            "display_name": "Chat",
            "source": "vanilla:base",
        },
    ])
    casp_hits = catalog.lookup_items_by_ids([424242, 999111, -1, 0], kind="casp")
    assert list(casp_hits.keys()) == [424242]
    assert casp_hits[424242]["display_name"] == "Black Crop Top"
    assert catalog.lookup_items_by_ids([]) == {}

    mods_dir = tmp_path / "Mods"
    st_dir = mods_dir / "Sims4ST"
    st_dir.mkdir(parents=True)
    log_lines = [
        "[INFO] bridge ready",
        "[WARN] action_failed sim=1 reason=gate",
    ] + [
        f"[INFO] IPC disconnected; reconnecting in 5s ({i})"
        for i in range(60)
    ]
    (st_dir / "sims4_st_bridge.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    monkeypatch.setattr(mcp_config, "mods_dir", lambda: mods_dir)
    monkeypatch.setattr(mcp_config, "sims4_user_dir", lambda: tmp_path)
    monkeypatch.setattr(
        "sims4_mcp.live_bridge.session_client.send_control_request",
        lambda *_a, **_kw: {"ok": False},
    )

    diag = server.diagnose_bridge()
    assert diag["bridge_log_disconnects_omitted"] == 60
    assert diag["bridge_log_tail"] == [
        "[INFO] bridge ready",
        "[WARN] action_failed sim=1 reason=gate",
    ]

