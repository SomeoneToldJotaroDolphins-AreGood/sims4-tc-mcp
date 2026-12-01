"""Tests for Layer 2 config, Character Cards (JSON/PNG), Worldbooks, Router, and Harness."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib

from sims4_mcp.live_bridge.mock_bridge import MockWorldState
from sims4_mcp.live_bridge.session_client import BridgeRPCClient
from sims4_mcp.roleplay.cards import (
    build_cas_blueprint,
    find_character_card,
    load_character_card,
)
from sims4_mcp.roleplay.config import init_workspace, load_config
from sims4_mcp.roleplay.harness import RoleplayHarness
from sims4_mcp.roleplay.llm_client import DryRunLLMClient, OpenAICompatClient
from sims4_mcp.roleplay.memory import SessionStore
from sims4_mcp.roleplay.router import classify_turn, heuristic_classify
from sims4_mcp.roleplay.worldbook import parse_worldbook_dict, scan_worldbooks


def _make_png_with_chara(card_dict: dict) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    b64 = base64.b64encode(json.dumps(card_dict).encode("utf-8"))
    text_chunk = b"chara\x00" + b64
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"tEXt", text_chunk)
        + chunk(b"IEND", b"")
    )


def test_workspace_init_and_providers(tmp_path):
    home = init_workspace(tmp_path / "st_home")
    cfg = load_config(home)
    assert "openrouter" in cfg.providers
    assert "nanogpt" in cfg.providers
    assert cfg.providers["openrouter"].api_key_env == "OPENROUTER_API_KEY"
    assert cfg.providers["nanogpt"].api_key_env == "NANOGPT_API_KEY"
    assert cfg.ui.reply_ui_mode == "notification"

    card = find_character_card("jane_doe", home)
    assert card.name == "Jane Doe"
    assert card.sidecar.sim_id == 2001
    bp = build_cas_blueprint(card)
    assert bp["traits"]
    assert "hair" in bp["cas_parts_by_slot"]


def test_png_chara_card_loader(tmp_path):
    card_path = tmp_path / "bella.png"
    card_path.write_bytes(
        _make_png_with_chara({
            "spec": "chara_card_v2",
            "data": {"name": "Bella Goth", "personality": "Mysterious and poised", "tags": ["glamour"]},
        })
    )
    loaded = load_character_card(card_path)
    assert loaded.name == "Bella Goth"
    assert "Mysterious" in loaded.personality


def test_worldbook_constant_selective_and_budget():
    wb = parse_worldbook_dict({
        "name": "TestBook",
        "entries": [
            {"uid": 1, "constant": True, "order": 1, "content": "Always present lore."},
            {"uid": 2, "key": ["coffee"], "keysecondary": ["cafe"], "selective": True, "order": 2,
             "content": "Cafe coffee ritual lore."},
            {"uid": 3, "key": ["water"], "order": 3, "content": "Water glass lore."},
            {"uid": 4, "key": ["water"], "order": 4, "content": "X " * 400},
        ],
    })
    hits = scan_worldbooks([wb], "She drinks water", scene_tags=["coffee"], token_budget=60)
    contents = [h.content for h in hits]
    assert "Always present lore." in contents
    assert "Water glass lore." in contents
    assert "Cafe coffee ritual lore." not in contents  # secondary key "cafe" absent
    assert all(len(c) < 300 for c in contents)  # huge entry skipped by budget


def test_router_heuristic_and_mocked_openai_compat(tmp_path, monkeypatch):
    home = init_workspace(tmp_path / "st_home")
    cfg = load_config(home)
    cfg.active_profile = "nanogpt_balanced"

    h1 = heuristic_classify('"Hello!" *waves warmly*')
    assert h1.interaction_type == "physical_scene"
    assert h1.recommended_tier == "standard"

    h2 = heuristic_classify('"I love you!" *confesses feelings*')
    assert h2.interaction_type == "emotional_milestone"
    assert h2.recommended_tier == "premium"

    # Test OpenAICompatClient with mocked HTTP transport (no network call)
    monkeypatch.setenv("NANOGPT_API_KEY", "test-nanogpt-key")
    seen_calls: list[dict] = []

    def fake_transport(url, headers, body, timeout_s):
        seen_calls.append({"url": url, "headers": headers, "body": body})
        if body.get("response_format"):
            return {
                "model": body["model"],
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "interaction_type": "physical_scene",
                            "recommended_tier": "standard",
                            "needs_catalog_lookup": True,
                            "action_cues": [{"actor": "persona", "intent": "drink water", "requires_object": "water"}],
                            "needs_state_mutation": False,
                            "reasoning": "mocked",
                        })
                    }
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 12},
            }
        return {
            "model": body["model"],
            "choices": [{"message": {"content": '*smiles* "Doing great!"'}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 15},
        }

    client = OpenAICompatClient(transport=fake_transport)
    decision = asyncio.run(
        classify_turn('*drinks water* "Hi!"', {"lot": {"name": "Home"}, "adapters": []}, cfg, client)
    )
    assert decision.interaction_type == "physical_scene"
    assert seen_calls[0]["url"].startswith("https://nano-gpt.com/api/v1")
    assert seen_calls[0]["headers"]["Authorization"] == "Bearer test-nanogpt-key"


def test_full_harness_turn_dry_run_and_memory(tmp_path):
    home = init_workspace(tmp_path / "st_home")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.memory.summarize_every = 2

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    harness = RoleplayHarness(cfg, bridge, home=home, llm=DryRunLLMClient())

    res1 = asyncio.run(harness.process_turn('"Hey, how are you doing?" *Smiles at Jane while drinking water*'))
    assert res1.router_decision.interaction_type == "physical_scene"
    assert res1.ui_mode == "notification"
    assert any(a.get("target_object") == "Water Glass" for a in res1.actions_dispatched)
    assert len(world.rendered_replies) == 1
    assert world.sims[2001].friendship == 37

    # Second turn triggers emotional milestone -> premium tier + romance mutation + summary
    res2 = asyncio.run(harness.process_turn('"Jane, I think I love you." *takes her hand*'))
    assert res2.router_decision.recommended_tier == "premium"
    assert world.sims[2001].romance > 10

    mem = SessionStore("default__jane_doe", home).load_memory()
    assert mem.beat_count == 2
    assert mem.rolling_summary != ""
