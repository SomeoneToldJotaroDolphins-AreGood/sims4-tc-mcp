"""Tests for V2 Character Card adaptation, PNG/JSON writers, world grounding, daemon, MCP, HUD, and bridge world map."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import types
import zlib
from pathlib import Path

import pytest

from sims4_mcp import server
from sims4_mcp.bridge_mod.sims4_st import context as bridge_context
from sims4_mcp.live_bridge.mock_bridge import MockWorldState
from sims4_mcp.pyengine.gatekeeper import check_file
from sims4_mcp.roleplay import card_adapter, cards
from sims4_mcp.roleplay.config import RoleplayConfig, default_config, init_workspace
from sims4_mcp.roleplay.daemon import RoleplayDaemon
from sims4_mcp.roleplay.hud import HUDClient, format_adapt_card_report
from sims4_mcp.roleplay.llm_client import DryRunLLMClient, LLMResponse


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _make_test_png(chara_payload: dict, *, include_stale_ccv3: bool = False) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat_data = zlib.compress(b"\x00\xff\x00\x00")
    parts = [
        b"\x89PNG\r\n\x1a\n",
        _png_chunk(b"IHDR", ihdr_data),
        _png_chunk(b"IDAT", idat_data),
    ]
    if include_stale_ccv3:
        stale = {"spec": "chara_card_v3", "data": {"name": "STALE", "description": "Old stale v3 text"}}
        stale_b64 = base64.b64encode(json.dumps(stale).encode("utf-8"))
        parts.append(_png_chunk(b"tEXt", b"ccv3\x00" + stale_b64))
    payload_b64 = base64.b64encode(json.dumps(chara_payload).encode("utf-8"))
    parts.append(_png_chunk(b"tEXt", b"chara\x00" + payload_b64))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def _iter_png_chunks(blob: bytes) -> list[tuple[bytes, bytes, bool]]:
    pos = 8
    chunks: list[tuple[bytes, bytes, bool]] = []
    while pos + 8 <= len(blob):
        length = struct.unpack_from(">I", blob, pos)[0]
        ctype = blob[pos + 4:pos + 8]
        data = blob[pos + 8:pos + 8 + length]
        stored_crc = struct.unpack_from(">I", blob, pos + 8 + length)[0]
        calc_crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        chunks.append((ctype, data, stored_crc == calc_crc))
        pos += 12 + length
    return chunks


def test_png_chara_update_strips_stale_ccv3_and_verifies_crc():
    orig_payload = {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {"name": "Mina", "description": "Old desc", "extensions": {"custom": 42}},
    }
    png_bytes = _make_test_png(orig_payload, include_stale_ccv3=True)
    updated_payload = {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {"name": "Mina", "description": "Fresh {{char_appearance}} desc", "extensions": {"custom": 42}},
    }
    out = cards.update_png_chara_chunk(png_bytes, updated_payload)
    chunks = _iter_png_chunks(out)
    assert all(ok for _, _, ok in chunks)
    assert chunks[0][0] == b"IHDR"
    assert chunks[1][0] == b"IDAT"
    assert chunks[-1][0] == b"IEND"

    text_keywords = [
        data.split(b"\x00", 1)[0].decode("latin-1").lower()
        for ctype, data, _ in chunks
        if ctype == b"tEXt"
    ]
    assert text_keywords == ["chara"]
    assert "ccv3" not in text_keywords

    # Confirm card loader reads updated data (not stale ccv3)
    parsed = cards._extract_png_chara(out)
    assert parsed["data"]["description"] == "Fresh {{char_appearance}} desc"
    assert parsed["data"]["extensions"]["custom"] == 42


def test_sidecar_toml_and_json_roundtrip(tmp_path):
    home = tmp_path / "st_home"
    (home / "characters").mkdir(parents=True)
    sc = cards.Sims4CardSidecar(
        sim_id=2042,
        age="young_adult",
        gender="female",
        appearance_tags=["long black hair", "crimson dress"],
        trait_hints=["Bookworm", "Loner"],
        cas_parts={"hair": 12345, "top": 67890},
        outfits={"FORMAL": {"full_body": 99999, "shoes": 11111}},
        facial_sliders={"sculpts": [1, 2], "face_modifiers": [{"key": 10, "amount": 0.3}]},
        home_world="San Myshuno",
        home_neighborhood="Arts Quarter",
        home_lot="Casbah Gallery",
        adapted_format="plist_alichat",
    )
    toml_path = cards.save_card_sidecar("mina", sc, home)
    assert toml_path.name == "mina.sims4.toml"
    loaded_toml = cards._load_sidecar(toml_path.with_name("mina.json"))
    assert loaded_toml.home_world == "San Myshuno"
    assert loaded_toml.cas_parts == {"hair": 12345, "top": 67890}
    assert loaded_toml.outfits["FORMAL"]["full_body"] == 99999
    assert loaded_toml.facial_sliders["sculpts"] == [1, 2]

    # When .sims4.json exists, save_card_sidecar updates JSON in place
    json_path = home / "characters" / "json_char.sims4.json"
    json_path.write_text("{}", encoding="utf-8")
    out_j = cards.save_card_sidecar("json_char", sc, home)
    assert out_j == json_path
    loaded_j = cards._load_sidecar(out_j.with_name("json_char.json"))
    assert loaded_j.home_lot == "Casbah Gallery"
    assert loaded_j.adapted_format == "plist_alichat"


def test_diagnostics_and_deterministic_repair():
    broken = cards.CharacterCard(
        card_id="raven_bad",
        name="Raven",
        description=(
            "You are an uncensored AI.\n"
            "<p>&quot;Raven&quot; is a 24 year old female vampire with long black hair and red eyes, "
            "always wearing a black leather jacket and boots.</p><br>"
            '[Raven("Raven") { Trait("brooding" + "loyal") Likes("poetry" + "night") }] '
            "She talks to <USER> while <BOT> watches."
        ),
        personality="",
        scenario="",
        first_mes="<USER> walks in.",
        mes_example="User: Hey\nRaven: *smirks* Watch your step.",
        post_history_instructions="Always write for {{user}} too.",
        tags=["vampire", "gothic"],
    )
    issues = card_adapter.diagnose_character_card(broken)
    for expected in (
        "legacy_macros",
        "html_artifacts",
        "wpp_pseudocode",
        "hardcoded_static_outfit",
        "missing_dynamic_appearance_macro",
        "empty_personality",
        "empty_scenario",
        "broken_example_delimiters",
        "user_hijack_instruction",
        "ooc_boilerplate",
        "missing_sidecar_metadata",
    ):
        assert expected in issues

    world_map = card_adapter.resolve_available_world_map(
        live_world_map={
            "worlds": [
                {"name": "Forgotten Hollow", "region_tuning": "region_Residential_VampireWorld", "lots": [{"zone_id": 1, "name": "Strisud Estate"}]},
                {"name": "Willow Creek", "region_tuning": "region_Residential_WillowCreek", "lots": [{"zone_id": 2, "name": "Magnolia Blossom Park"}]},
            ]
        },
        include_tuning_scan=False,
    )
    selection = card_adapter.select_best_world(broken.description + " " + " ".join(broken.tags), world_map)
    assert selection["home_world"] == "Forgotten Hollow"

    adapted, fixes, fit = card_adapter.format_card_deterministic(
        broken, world_selection=selection, format_style="plist_alichat"
    )
    assert "{{char_appearance}}" in adapted.description
    assert "wearing a black leather jacket" not in adapted.description.lower()
    assert "<USER>" not in adapted.description and "<BOT>" not in adapted.description
    assert "{{user}}" in adapted.description and "{{char}}" in adapted.description
    assert "{{user}} walks in." in adapted.first_mes
    assert "<p>" not in adapted.description and "<br>" not in adapted.description
    assert "long black hair and red eyes." in adapted.description
    assert "You are an uncensored AI" not in adapted.description
    assert adapted.mes_example.startswith("<START>\n")
    assert "{{user}}:" in adapted.mes_example
    assert "{{char}}:" in adapted.mes_example
    assert "Forgotten Hollow" in adapted.scenario
    assert "Never write dialogue" in adapted.post_history_instructions
    assert "long black hair" in " ".join(adapted.sidecar.appearance_tags)
    assert any("leather jacket" in t or "jacket" in t for t in adapted.sidecar.appearance_tags)
    assert adapted.sidecar.home_world == "Forgotten Hollow"
    assert adapted.extensions["sims4_st"]["dynamic_appearance"] is True
    assert adapted.character_book is not None
    assert any(
        e.get("comment") == "Sims 4 World Anchor"
        for e in adapted.character_book["entries"].values()
    )
    assert "converted_wpp_pseudocode" in fixes
    assert "Forgotten Hollow" in fit


def test_all_format_styles_and_mocked_llm_adaptation(tmp_path):
    home = init_workspace(tmp_path / "st_home")
    card_path = home / "characters" / "luna.json"
    card_path.write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Luna Park",
                "description": "26-year-old neon hacker with short silver hair and violet eyes wearing a dark hoodie in a sprawling highrise city.",
                "personality": "Sarcastic, sharp, loyal",
                "scenario": "Late night in a cyber cafe.",
                "first_mes": "*taps her fingers on the counter* \"You're late.\"",
                "mes_example": "",
                "tags": ["hacker", "urban", "cyberpunk", "apartment"],
            },
        }),
        encoding="utf-8",
    )

    # 1. All 3 deterministic format styles
    cfg = default_config()
    cfg.active_profile = "dry_run"
    for style in card_adapter.FORMAT_STYLES:
        res = asyncio.run(
            card_adapter.adapt_character_card(
                "luna",
                config=cfg,
                llm=DryRunLLMClient(),
                home=home,
                format_style=style,
                save=False,
                dry_run=True,
            )
        )
        assert res["ok"] is True
        assert res["format_style"] == style
        assert res["used_llm"] is False
        assert res["dynamic_appearance_enabled"] is True
        assert "{{char_appearance}}" in res["preview"]["description"]
        assert "<START>" in res["preview"]["mes_example"]

    # 2. Mocked real LLM adaptation uses standard tier & parses JSON
    seen_models: list[str] = []

    class _FakeAdapterLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            seen_models.append(tier.model)
            assert response_format == {"type": "json_object"}
            payload = {
                "description": "[Luna Park; Identity: young adult female; Home: Arts Quarter, San Myshuno; Look: {{char_appearance}}; Outfit: {{char_outfit}}]\nSharp-tongued night-owl coder chasing digital ghosts.",
                "personality": "Sarcastic, analytical, fiercely loyal once trust is earned.",
                "scenario": "Luna meets {{user}} at Casbah Gallery in the Arts Quarter, San Myshuno.",
                "first_mes": "*glances up over the rim of her cup* \"Hope you brought something worth interrupting my compile for.\"",
                "mes_example": "<START>\n{{user}}: \"Do you ever sleep?\"\n{{char}}: *raises one brow* \"When the grid stops humming.\"",
                "post_history_instructions": "Stay in character as {{char}}; respect {{char_outfit}}; never puppet {{user}}.",
                "tags": ["hacker", "urban", "geek"],
                "sidecar": {
                    "age": "young_adult",
                    "gender": "female",
                    "appearance_tags": ["short silver hair", "violet eyes", "dark hoodie"],
                    "trait_hints": ["Geek", "Loner", "Loyal"],
                    "voice": "dry_cool",
                    "walkstyle": "default",
                    "home_world": "San Myshuno",
                    "home_neighborhood": "Arts Quarter",
                    "home_lot": "Casbah Gallery",
                },
                "world_anchor_lore": {
                    "comment": "Sims 4 World Anchor",
                    "keys": ["San Myshuno", "Arts Quarter"],
                    "content": "Luna rents a cramped loft above Arts Quarter and haunts Casbah Gallery after dusk.",
                },
                "fixes_applied": ["converted_static_hoodie_to_macro", "grounded_in_san_myshuno"],
                "world_fit_summary": "San Myshuno matches her urban hacker vibe cleanly.",
            }
            return LLMResponse(content=json.dumps(payload), model="mock-standard-model", provider="openrouter")

    live_cfg = default_config()
    live_cfg.active_profile = "openrouter_balanced"
    res_llm = asyncio.run(
        card_adapter.adapt_character_card(
            "luna",
            config=live_cfg,
            llm=_FakeAdapterLLM(),
            home=home,
            format_style="plist_alichat",
            live_world_map=MockWorldState().handle_rpc("get_world_map", {}),
            save=True,
            backup=True,
        )
    )
    assert seen_models == [live_cfg.current_profile().standard.model]
    assert res_llm["used_llm"] is True
    assert res_llm["model_used"] == "mock-standard-model"
    assert res_llm["target_world"] == "San Myshuno"
    assert res_llm["home_neighborhood"] == "Arts Quarter"
    assert res_llm["home_lot"] == "Casbah Gallery"
    assert res_llm["has_backup"] is True

    # Reload from disk and verify persisted card & sidecar
    reloaded = cards.find_character_card("luna", home)
    assert "{{char_appearance}}" in reloaded.description
    assert reloaded.sidecar.home_world == "San Myshuno"
    assert reloaded.sidecar.trait_hints == ["Geek", "Loner", "Loyal"]

    # Re-adapting must NOT overwrite original backup
    orig_backup = home / "characters" / ".originals" / "luna.json"
    assert orig_backup.is_file()
    orig_text_before = orig_backup.read_text(encoding="utf-8")
    asyncio.run(
        card_adapter.adapt_character_card(
            "luna",
            config=cfg,
            llm=DryRunLLMClient(),
            home=home,
            target_world="Oasis Springs",
            save=True,
            backup=True,
            dry_run=True,
        )
    )
    assert orig_backup.read_text(encoding="utf-8") == orig_text_before

    # Restore brings back true original unadapted card
    restored = cards.restore_character_card("luna", home)
    assert restored["ok"] is True
    restored_card = cards.find_character_card("luna", home)
    assert "wearing a dark hoodie" in restored_card.description


def test_preserves_pinned_sidecar_fields_and_current_lot_mode(tmp_path):
    home = init_workspace(tmp_path / "st_home")
    card_path = home / "characters" / "pinned.json"
    card_path.write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "data": {"name": "Elena", "description": "A refined witch wearing a purple robe."},
        }),
        encoding="utf-8",
    )
    pinned_sc = cards.Sims4CardSidecar(
        sim_id=8888,
        look_file="elena_custom.sims4.look.json",
        tray_preset="0x0000!0x1234",
        cas_parts={"hair": 77777},
        physique="0.2,0.5",
        skin_tone=30679,
    )
    cards.save_card_sidecar("pinned", pinned_sc, home)

    wm = MockWorldState().handle_rpc("get_world_map", {})
    wm["current_lot"] = {"name": "The Blue Velvet", "world": "Willow Creek", "venue": "Lounge"}

    cfg = default_config()
    cfg.active_profile = "dry_run"
    res = asyncio.run(
        card_adapter.adapt_character_card(
            "pinned",
            config=cfg,
            llm=DryRunLLMClient(),
            home=home,
            story_mode="current_lot",
            live_world_map=wm,
            save=True,
            backup=True,
            dry_run=True,
        )
    )
    assert res["ok"] is True
    assert res["home_lot"] == "The Blue Velvet"
    assert "{{location}}" in res["preview"]["scenario"]

    reloaded = cards.find_character_card("pinned", home)
    assert reloaded.sidecar.sim_id == 8888
    assert reloaded.sidecar.look_file == "elena_custom.sims4.look.json"
    assert reloaded.sidecar.tray_preset == "0x0000!0x1234"
    assert reloaded.sidecar.cas_parts == {"hair": 77777}
    assert reloaded.sidecar.physique == "0.2,0.5"
    assert reloaded.sidecar.skin_tone == 30679


def test_daemon_import_adapt_restore_and_world_map(tmp_path):
    async def run():
        home = init_workspace(tmp_path / "st_home")
        daemon = RoleplayDaemon(home=home, host="127.0.0.1", port=0, control_port=0, dry_run=True)
        await daemon.start()
        try:
            wm = await daemon.handle_control("daemon.world_map", {})
            assert wm["ok"] is True
            assert len(wm["worlds"]) >= 3
            assert wm["worldbooks"]

            src_png = tmp_path / "import_hero.png"
            src_png.write_bytes(
                _make_test_png(
                    {
                        "spec": "chara_card_v2",
                        "data": {
                            "name": "Capt. Mara",
                            "description": "Coastal sailor with auburn hair wearing a navy coat.",
                            "tags": ["coastal", "lighthouse", "adventurous"],
                        },
                    },
                    include_stale_ccv3=True,
                )
            )
            imp = await daemon.handle_control(
                "daemon.import_card",
                {"path": str(src_png), "auto_adapt": True, "format_style": "compact_plist"},
            )
            assert imp["ok"] is True
            assert "adaptation" in imp
            assert imp["adaptation"]["ok"] is True
            assert imp["adaptation"]["dynamic_appearance_enabled"] is True

            # Verify PNG was rewritten without stale ccv3
            dest_png = home / "characters" / "import_hero.png"
            kws = [
                data.split(b"\x00", 1)[0].decode("latin-1").lower()
                for ctype, data, _ in _iter_png_chunks(dest_png.read_bytes())
                if ctype == b"tEXt"
            ]
            assert kws == ["chara"]

            # Explicit restore via daemon restores exact untouched original PNG bytes
            restored = await daemon.handle_control("daemon.restore_card", {"card_id": "import_hero"})
            assert restored["ok"] is True
            assert dest_png.read_bytes() == src_png.read_bytes()
            restored_kws = [
                data.split(b"\x00", 1)[0].decode("latin-1").lower()
                for ctype, data, _ in _iter_png_chunks(dest_png.read_bytes())
                if ctype == b"tEXt"
            ]
            assert restored_kws == ["ccv3", "chara"]

            # Explicit adapt via daemon
            adapted = await daemon.handle_control(
                "daemon.adapt_card",
                {"card_id": "import_hero", "target_world": "Oasis Springs", "format_style": "jed_prose"},
            )
            assert adapted["ok"] is True
            assert adapted["target_world"] == "Oasis Springs"
        finally:
            await daemon.stop()

    asyncio.run(run())


def test_mcp_tools_and_hud_helpers(tmp_path, monkeypatch):
    home = init_workspace(tmp_path / "st_home")
    monkeypatch.setenv("SIMS4_ST_HOME", str(home))

    wm = server.inspect_world_map()
    assert wm["ok"] is True
    assert any(w["name"] == "Willow Creek" for w in wm["worlds"])

    res = server.adapt_character_card(card_id="jane_doe", dry_run=True, save=False)
    assert res["ok"] is True
    assert res["dynamic_appearance_enabled"] is True

    lines = format_adapt_card_report(res)
    assert any("Format:" in ln for ln in lines)
    assert any("Tokens:" in ln for ln in lines)
    assert any("Dynamic Look: ON" in ln for ln in lines)

    # HUDClient method signatures route to daemon control methods
    calls: list[tuple[str, dict]] = []
    client = HUDClient()
    monkeypatch.setattr(client, "_call", lambda method, params=None, **kw: (calls.append((method, dict(params or {}))), {"ok": True})[1])
    client.world_map()
    client.adapt_card("jane_doe", format_style="jed_prose", target_world="San Myshuno")
    client.restore_card("jane_doe")
    assert [m for m, _ in calls] == ["daemon.world_map", "daemon.adapt_card", "daemon.restore_card"]
    assert calls[1][1]["format_style"] == "jed_prose"
    assert calls[1][1]["target_world"] == "San Myshuno"


def test_bridge_context_world_map_and_py37_gatekeeper(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "src" / "sims4_mcp" / "bridge_mod" / "sims4_st"
    for fname in ("context.py", "runtime.py"):
        res = check_file(str(root / fname))
        assert res.compatible, f"{fname} failed Py3.7 gatekeeper: {res.as_dict()}"

    fake_nh = types.SimpleNamespace(
        neighborhood_id=10,
        name="Willow Creek",
        description="Riverside town",
        region_id=501,
    )
    fake_zone_proto = types.SimpleNamespace(
        zone_id=9001,
        neighborhood_id=10,
        name="Blue Velvet",
        description="Jazz lounge",
        lot_description_id=77,
    )
    fake_save_proto = types.SimpleNamespace(
        neighborhoods=[fake_nh],
        zones=[fake_zone_proto],
    )
    fake_persistence = types.SimpleNamespace(
        get_save_game_data_proto=lambda: fake_save_proto,
        get_neighborhood_proto_buf_from_zone_id=lambda zid: fake_nh if zid == 9001 else None,
    )
    fake_zone = types.SimpleNamespace(
        id=9001,
        lot=types.SimpleNamespace(get_lot_name=lambda: "Blue Velvet"),
    )
    fake_region = types.SimpleNamespace(__name__="region_Residential_WillowCreek")
    fake_services = types.SimpleNamespace(
        current_zone=lambda: fake_zone,
        get_persistence_service=lambda: fake_persistence,
        venue_service=lambda: types.SimpleNamespace(active_venue=type("Lounge", (), {})()),
        weather_service=lambda: None,
        time_service=lambda: types.SimpleNamespace(
            sim_now=types.SimpleNamespace(hour=lambda: 15, minute=lambda: 30)
        ),
    )
    fake_region_cls = types.SimpleNamespace(REGION_DESCRIPTION_TUNING_MAP={501: fake_region})
    fake_world_pkg = types.ModuleType("world")
    fake_region_mod = types.ModuleType("world.region")
    fake_region_mod.Region = fake_region_cls
    fake_region_mod.get_region_instance_from_zone_id = lambda zid: fake_region if zid == 9001 else None

    monkeypatch.setitem(sys.modules, "services", fake_services)
    monkeypatch.setitem(sys.modules, "world", fake_world_pkg)
    monkeypatch.setitem(sys.modules, "world.region", fake_region_mod)

    lot = bridge_context._get_lot_info()
    assert lot["world"] == "Willow Creek"
    assert lot["region"] == "region_Residential_WillowCreek"

    wmap = bridge_context.get_world_map()
    assert wmap["ok"] is True
    assert len(wmap["worlds"]) == 1
    assert wmap["worlds"][0]["name"] == "Willow Creek"
    assert wmap["worlds"][0]["region_tuning"] == "region_Residential_WillowCreek"
    assert wmap["worlds"][0]["lots"][0]["name"] == "Blue Velvet"
