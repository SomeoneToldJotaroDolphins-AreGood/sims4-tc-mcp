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


def test_parallel_action_recognizer_and_dialogue_writer(tmp_path):
    from sims4_mcp.roleplay.llm_client import LLMResponse, ToolCall

    home = init_workspace(tmp_path / "st_parallel")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    prof = cfg.profiles["dry_run"]
    prof.router.model = "router-model"
    prof.standard.model = "dialogue-prose-model"
    prof.action_recognizer.model = "action-tool-model"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    class ParallelSpyLLM:
        def __init__(self) -> None:
            self.in_flight = 0
            self.max_in_flight = 0
            self.calls: list[dict] = []
            self.barrier = asyncio.Barrier(2)

        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            self.calls.append({"model": tier.model, "has_tools": bool(tools), "is_router": bool(response_format)})
            if response_format and response_format.get("type") == "json_object":
                return LLMResponse(
                    content=json.dumps({
                        "interaction_type": "physical_scene",
                        "recommended_tier": "standard",
                        "needs_catalog_lookup": True,
                        "action_cues": [{"actor": "persona", "intent": "smile", "requires_object": None}],
                        "needs_state_mutation": False,
                        "reasoning": "parallel test",
                    }),
                    model=tier.model,
                    provider=tier.provider,
                    usage={"prompt_tokens": 10, "completion_tokens": 10},
                )

            # On the initial parallel fan-out, both dialogue (no tools) and action round 1 wait at the barrier.
            is_followup_tool_msg = bool(messages and messages[-1].get("role") == "tool")
            if not is_followup_tool_msg:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)
                try:
                    await asyncio.wait_for(self.barrier.wait(), timeout=2.0)
                finally:
                    self.in_flight -= 1

            if not tools:
                return LLMResponse(
                    content='*grins warmly* "Good to see you!"',
                    model=tier.model,
                    provider=tier.provider,
                    usage={"prompt_tokens": 30, "completion_tokens": 12},
                )

            if is_followup_tool_msg:
                return LLMResponse(
                    content="OK",
                    model=tier.model,
                    provider=tier.provider,
                    usage={"prompt_tokens": 15, "completion_tokens": 3},
                )

            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="act_1",
                        name="execute_sim_actions",
                        arguments={"actions": [{"sim_id": 1001, "affordance_id": 25824, "target_sim_id": 2001}]},
                    )
                ],
                model=tier.model,
                provider=tier.provider,
                usage={"prompt_tokens": 25, "completion_tokens": 14},
            )

    spy = ParallelSpyLLM()
    harness = RoleplayHarness(cfg, bridge, home=home, llm=spy)
    res = asyncio.run(harness.process_turn('*smiles warmly* "Hey Jane!"', suppress_game_reply=True))

    assert spy.max_in_flight == 2
    assert res.model_used == "dialogue-prose-model"
    assert res.action_model_used == "action-tool-model"
    assert res.action_error == ""
    assert res.reply_text == '*grins warmly* "Good to see you!"'
    assert res.actions_dispatched
    assert res.usage == {"prompt_tokens": 70, "completion_tokens": 29}


def test_action_recognizer_failure_isolated_from_dialogue(tmp_path):
    from sims4_mcp.roleplay.llm_client import LLMResponse

    home = init_workspace(tmp_path / "st_isolated")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.profiles["dry_run"].standard.model = "dialogue-prose-model"
    cfg.profiles["dry_run"].action_recognizer.model = "broken-action-model"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    class FailingActionLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            if response_format:
                return LLMResponse(
                    content=json.dumps({"interaction_type": "physical_scene", "recommended_tier": "standard"}),
                    model=tier.model,
                    provider=tier.provider,
                )
            if tools:
                raise RuntimeError("tool endpoint offline")
            return LLMResponse(
                content="Dialogue still succeeds!",
                model=tier.model,
                provider=tier.provider,
                usage={"prompt_tokens": 12, "completion_tokens": 6},
            )

    harness = RoleplayHarness(cfg, bridge, home=home, llm=FailingActionLLM())
    res = asyncio.run(harness.process_turn("*waves*", suppress_game_reply=True))

    assert res.reply_text == "Dialogue still succeeds!"
    assert res.model_used == "dialogue-prose-model"
    assert res.action_model_used == "broken-action-model"
    assert "RuntimeError: tool endpoint offline" in res.action_error
    assert res.actions_dispatched == []


def test_sit_at_bed_pre_resolve_sim_reconcile_and_dry_run_turn(tmp_path):
    from sims4_mcp.live_bridge.mock_bridge import MockSim
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_bed")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)
    harness = RoleplayHarness(cfg, bridge, home=home, llm=DryRunLLMClient())

    # Ensure starter catalog includes seating_Sit_Bed_YAE even if a prior test populated DB
    catalog.upsert_records([r for r in catalog._STARTER_RECORDS if r.get("instance") == 288609])

    # 1. _pre_resolve_catalog combines intent + requires_object so "sit" is not lost
    decision = heuristic_classify("*I sit at my bed*")
    assert decision.action_cues and decision.action_cues[0].requires_object == "bed"
    pre = harness._pre_resolve_catalog(decision)
    assert "seating_Sit_Bed_YAE" in pre
    assert "288609" in pre

    # 2. End-to-end turn with DryRunLLMClient queues bed sit onto Comfy Bed
    res = asyncio.run(harness.process_turn("*I sit at my bed*", suppress_game_reply=True))
    assert any(
        a.get("affordance_id") == 288609 and a.get("target_object") == "Comfy Bed"
        for a in res.actions_dispatched
    )

    # 3. Sim ID reconciliation when live scene uses real TS4 IDs instead of 1001/2001
    world.sims = {
        618426439654506507: MockSim(sim_id=618426439654506507, name="Nova Curious"),
        618426439654512662: MockSim(sim_id=618426439654512662, name="Nancy Landgraab"),
    }
    res_live_ids = asyncio.run(harness.process_turn("*I sit at my bed*", suppress_game_reply=True))
    assert any(
        a.get("sim_id") == 618426439654506507
        and a.get("affordance_id") == 288609
        and a.get("target_object") == "Comfy Bed"
        for a in res_live_ids.actions_dispatched
    )


def test_openai_compat_reasoning_model_bumps_tokens_and_strips_reasoning(monkeypatch):
    from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig

    monkeypatch.setenv("NANOGPT_API_KEY", "test-key")
    seen: list[dict] = []

    def fake_transport(url, headers, body, timeout_s):
        seen.append({"body": body, "timeout_s": timeout_s})
        return {
            "model": body["model"],
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '*grins warmly* "Hey there!"',
                        "reasoning": "Let me respond warmly as Jane.",
                    },
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 45},
        }

    client = OpenAICompatClient(transport=fake_transport)
    provider = ProviderConfig(base_url="https://nano-gpt.com/api/v1", api_key_env="NANOGPT_API_KEY")

    for model_id in ("google/gemma-4-31b-it:thinking", "xiaomi/mimo-v2.6-pro"):
        tier = TierModelConfig(provider="nanogpt", model=model_id, max_tokens=450, timeout_s=45.0)
        resp = asyncio.run(client.chat(provider, tier, [{"role": "user", "content": "Hi"}]))
        assert resp.content == '*grins warmly* "Hey there!"'
        assert resp.reasoning == "Let me respond warmly as Jane."
        assert resp.finish_reason == "stop"

    assert len(seen) == 2
    assert seen[0]["body"]["max_tokens"] == 2048
    assert seen[0]["timeout_s"] == 60.0
    assert seen[1]["body"]["max_tokens"] == 2048
    assert seen[1]["timeout_s"] == 60.0
    assert "reasoning_effort" not in seen[0]["body"]


def test_openai_compat_unknown_reasoning_model_retries_and_caches(monkeypatch):
    from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig

    monkeypatch.setenv("NANOGPT_API_KEY", "test-key")
    seen_max_tokens: list[int] = []

    def fake_transport(url, headers, body, timeout_s):
        seen_max_tokens.append(body["max_tokens"])
        if body["max_tokens"] < 2048:
            return {
                "model": body["model"],
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "", "reasoning": "still thinking..."},
                    }
                ],
                "usage": {"prompt_tokens": 15, "completion_tokens": 450},
            }
        return {
            "model": body["model"],
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '"Sorry, I spaced out!"', "reasoning": "done thinking"},
                }
            ],
            "usage": {"prompt_tokens": 15, "completion_tokens": 120},
        }

    client = OpenAICompatClient(transport=fake_transport)
    provider = ProviderConfig(base_url="https://nano-gpt.com/api/v1", api_key_env="NANOGPT_API_KEY")
    tier = TierModelConfig(provider="nanogpt", model="vendor/custom-mystery-model", max_tokens=450, timeout_s=45.0)

    resp1 = asyncio.run(client.chat(provider, tier, [{"role": "user", "content": "Hi"}]))
    assert resp1.content == '"Sorry, I spaced out!"'
    assert resp1.reasoning == "done thinking"
    assert resp1.usage == {"prompt_tokens": 30, "completion_tokens": 570}
    assert seen_max_tokens == [450, 2048]

    resp2 = asyncio.run(client.chat(provider, tier, [{"role": "user", "content": "Again"}]))
    assert resp2.content == '"Sorry, I spaced out!"'
    assert seen_max_tokens == [450, 2048, 2048]


def test_openai_compat_strips_inline_and_block_thinking(monkeypatch):
    from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig

    monkeypatch.setenv("NANOGPT_API_KEY", "test-key")
    responses = iter([
        {
            "model": "m1",
            "choices": [{"finish_reason": "stop", "message": {"content": "<think>secret plan</think>Hello!"}}],
        },
        {
            "model": "m2",
            "choices": [{"finish_reason": "length", "message": {"content": "Hi <thought>truncated thoughts"}}],
        },
        {
            "model": "m3",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": "pondering"},
                            {"type": "text", "text": "Actual reply."},
                        ]
                    },
                }
            ],
        },
    ])

    client = OpenAICompatClient(transport=lambda *_a, **_kw: next(responses))
    provider = ProviderConfig(base_url="https://nano-gpt.com/api/v1", api_key_env="NANOGPT_API_KEY")
    tier = TierModelConfig(provider="nanogpt", model="plain-model", max_tokens=256)

    r1 = asyncio.run(client.chat(provider, tier, [{"role": "user", "content": "1"}]))
    assert r1.content == "Hello!"
    assert r1.reasoning == "secret plan"

    r2 = asyncio.run(client.chat(provider, tier, [{"role": "user", "content": "2"}]))
    assert r2.content == "Hi"
    assert r2.reasoning == "truncated thoughts"

    r3 = asyncio.run(client.chat(provider, tier, [{"role": "user", "content": "3"}]))
    assert r3.content == "Actual reply."
    assert r3.reasoning == "pondering"


def test_harness_empty_dialogue_sets_warning_and_skips_history(tmp_path):
    from sims4_mcp.roleplay.llm_client import LLMResponse

    home = init_workspace(tmp_path / "st_empty_dlg")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    class EmptyDialogueLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            if response_format:
                return LLMResponse(
                    content=json.dumps({"interaction_type": "casual_banter", "recommended_tier": "cheap"}),
                    model="router-m",
                    provider=tier.provider,
                )
            if tools:
                return LLMResponse(content="OK", model="act-m", provider=tier.provider)
            return LLMResponse(
                content="",
                reasoning="ran out of budget thinking",
                finish_reason="length",
                model="think-m",
                provider=tier.provider,
                usage={"prompt_tokens": 100, "completion_tokens": 450},
            )

    harness = RoleplayHarness(cfg, bridge, home=home, llm=EmptyDialogueLLM())
    res = asyncio.run(harness.process_turn("Hello Jane", suppress_game_reply=True))

    assert res.reply_text == "*smiles softly and pauses*"
    assert "think-m" in res.dialogue_warning
    assert "finish_reason=length" in res.dialogue_warning
    assert "reasoning_chars=26" in res.dialogue_warning
    assert "completion_tokens=450" in res.dialogue_warning

    store = SessionStore("default__jane_doe", home)
    assert store.recent_turns(10) == []
    mem = store.load_memory()
    assert mem.beat_count == 0
    assert mem.total_completion_tokens == 450


def test_init_workspace_upgrades_legacy_director_preset_only(tmp_path):
    from sims4_mcp.roleplay.config import _LEGACY_STARTER_DIRECTOR_TOMLS, _STARTER_DIRECTOR_TOML

    for idx, legacy_text in enumerate(_LEGACY_STARTER_DIRECTOR_TOMLS):
        home1 = tmp_path / f"st_legacy_{idx}"
        (home1 / "presets").mkdir(parents=True)
        p1 = home1 / "presets" / "marinara_director.toml"
        p1.write_text(legacy_text, encoding="utf-8")

        init_workspace(home1)
        assert p1.read_text(encoding="utf-8") == _STARTER_DIRECTOR_TOML
        assert "execute_sim_actions" not in p1.read_text(encoding="utf-8")
        assert "search_game_catalog" not in p1.read_text(encoding="utf-8")

    home2 = tmp_path / "st_custom"
    (home2 / "presets").mkdir(parents=True)
    p2 = home2 / "presets" / "marinara_director.toml"
    custom = 'name = "My Custom"\nsystem_preamble = "Custom."\npacing_rules = "Short."\n'
    p2.write_text(custom, encoding="utf-8")

    init_workspace(home2)
    assert p2.read_text(encoding="utf-8") == custom


def test_apply_sensible_tier_params_preserves_models_and_upgrades_legacy():
    from sims4_mcp.roleplay.config import apply_sensible_tier_params, default_config

    cfg = default_config()
    prof = cfg.profiles["nanogpt_balanced"]
    prof.router.model = "my/custom-router"
    prof.router.temperature = 0.1
    prof.router.max_tokens = 256
    prof.router.timeout_s = 45.0
    prof.cheap.model = "google/gemma-4-31b-it:thinking"
    prof.cheap.temperature = 0.75
    prof.cheap.max_tokens = 450
    prof.cheap.timeout_s = 45.0
    prof.cheap.top_p = None
    prof.cheap.presence_penalty = None
    prof.cheap.frequency_penalty = None
    prof.standard.model = "xiaomi/mimo-v2.6-pro"
    prof.standard.temperature = 0.8
    prof.standard.max_tokens = 600
    prof.standard.timeout_s = 45.0
    prof.standard.top_p = None
    prof.standard.presence_penalty = None
    prof.standard.frequency_penalty = None
    prof.premium.model = "vendor/custom-premium"
    prof.premium.temperature = 0.85
    prof.premium.max_tokens = 700
    prof.premium.timeout_s = 45.0
    prof.premium.top_p = None
    prof.premium.presence_penalty = None
    prof.premium.frequency_penalty = None
    prof.summarizer.model = "vendor/custom-sum"
    prof.summarizer.temperature = 0.2
    prof.summarizer.max_tokens = 300
    prof.summarizer.timeout_s = 45.0
    prof.summarizer.top_p = None
    prof.action_recognizer.provider = "nanogpt_decisions"
    prof.action_recognizer.model = "typesafe/jev-latest"
    prof.action_recognizer.temperature = 0.1
    prof.action_recognizer.max_tokens = 512
    prof.action_recognizer.timeout_s = 45.0

    assert apply_sensible_tier_params(cfg) is True

    # Models and providers untouched
    assert prof.router.model == "my/custom-router"
    assert prof.cheap.model == "google/gemma-4-31b-it:thinking"
    assert prof.standard.model == "xiaomi/mimo-v2.6-pro"
    assert prof.premium.model == "vendor/custom-premium"
    assert prof.summarizer.model == "vendor/custom-sum"
    assert prof.action_recognizer.model == "typesafe/jev-latest"
    assert prof.action_recognizer.provider == "nanogpt_decisions"

    # Legacy params upgraded + reasoning floors applied
    assert prof.router.temperature == 0.0
    assert prof.router.timeout_s == 20.0
    assert prof.action_recognizer.temperature == 0.0
    assert prof.action_recognizer.max_tokens == 1
    assert prof.action_recognizer.timeout_s == 15.0
    assert prof.cheap.temperature == 0.85
    assert prof.cheap.top_p == 0.95
    assert prof.cheap.presence_penalty == 0.15
    assert prof.cheap.frequency_penalty == 0.1
    assert prof.cheap.max_tokens == 2048
    assert prof.cheap.timeout_s == 60.0
    assert prof.cheap.reasoning_effort == "low"
    assert prof.standard.temperature == 0.9
    assert prof.standard.max_tokens == 2400
    assert prof.standard.timeout_s == 75.0
    assert prof.standard.reasoning_effort == "low"
    assert prof.premium.temperature == 0.95
    assert prof.premium.max_tokens == 2048
    assert prof.premium.timeout_s == 75.0
    assert prof.summarizer.max_tokens == 512
    assert prof.summarizer.top_p == 0.9


def test_openai_compat_optional_params_claude_omit_and_400_fallback(monkeypatch):
    from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig

    monkeypatch.setenv("NANOGPT_API_KEY", "test-key")
    payloads: list[dict] = []

    def fake_transport(url, headers, body, timeout_s):
        payloads.append(dict(body))
        if body["model"] == "vendor/strict-model" and any(
            k in body for k in ("top_p", "presence_penalty", "frequency_penalty", "reasoning_effort")
        ):
            raise RuntimeError("LLM HTTP 400 from https://nano-gpt.com: unsupported parameter")
        return {
            "model": body["model"],
            "choices": [{"finish_reason": "stop", "message": {"content": "Hello!"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        }

    client = OpenAICompatClient(transport=fake_transport)
    provider = ProviderConfig(base_url="https://nano-gpt.com/api/v1", api_key_env="NANOGPT_API_KEY")

    # 1. Normal model gets all optional params
    t1 = TierModelConfig(
        provider="nanogpt",
        model="vendor/open-model",
        temperature=0.9,
        top_p=0.95,
        presence_penalty=0.2,
        frequency_penalty=0.1,
        reasoning_effort="low",
        max_tokens=1024,
    )
    asyncio.run(client.chat(provider, t1, [{"role": "user", "content": "hi"}]))
    assert payloads[0]["top_p"] == 0.95
    assert payloads[0]["presence_penalty"] == 0.2
    assert payloads[0]["frequency_penalty"] == 0.1
    assert payloads[0]["reasoning_effort"] == "low"

    # 2. Claude omits top_p
    t2 = t1.model_copy(update={"model": "anthropic/claude-3.7-sonnet"})
    asyncio.run(client.chat(provider, t2, [{"role": "user", "content": "hi"}]))
    assert "top_p" not in payloads[1]
    assert payloads[1]["presence_penalty"] == 0.2

    # 3. Strict model 400s -> retries minimal and caches
    t3 = t1.model_copy(update={"model": "vendor/strict-model"})
    r3 = asyncio.run(client.chat(provider, t3, [{"role": "user", "content": "hi"}]))
    assert r3.content == "Hello!"
    assert "top_p" in payloads[2]
    assert "top_p" not in payloads[3]
    assert "presence_penalty" not in payloads[3]
    assert "frequency_penalty" not in payloads[3]
    assert "reasoning_effort" not in payloads[3]

    asyncio.run(client.chat(provider, t3, [{"role": "user", "content": "again"}]))
    assert len(payloads) == 5
    assert "top_p" not in payloads[4]


def test_narrative_scene_brief_macros_and_card_examples(tmp_path):
    from sims4_mcp.roleplay.llm_client import LLMResponse

    home = init_workspace(tmp_path / "st_narrative")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.sync_persona_with_active_sim = False

    card_path = home / "characters" / "jane_doe.json"
    card_data = json.loads(card_path.read_text(encoding="utf-8"))
    card_data["data"]["description"] = "{{char}} greets {{user}} warmly."
    card_data["data"]["first_mes"] = "{{char}} waves to {{user}} from the porch."
    card_data["data"]["mes_example"] = "<START>\n{{user}}: Hey!\n{{char}}: *grins* Right on time."
    card_path.write_text(json.dumps(card_data), encoding="utf-8")

    scene = {
        "ok": True,
        "lot": {
            "name": "Streamlet Single",
            "venue": "venue_residential",
            "time_of_day": "Evening",
            "sim_time_hhmm": "19:15",
            "weather": "Clear",
        },
        "sims": [
            {
                "sim_id": 618426439654506507,
                "name": "Nova Curious",
                "age": "YOUNGADULT",
                "mood": "Mood_Stressed",
                "posture": "posture_Sit",
                "motives": {"energy": -40, "hunger": -50},
                "friendship": 0.0,
                "romance": 0.0,
                "has_met": False,
            }
        ],
        "nearby_objects": [
            {
                "object_id": 16434978009707970608,
                "name": "object_sitDecoBenchCE3x1_01",
                "tags": ["buycatss_outdoorbench", "func_ghostnap"],
                "affordances": [{"id": 31564, "name": "seating_Sit"}],
                "distance": 0.0,
            },
            {
                "object_id": 629685533876355588,
                "name": "default_jig",
                "tags": ["func_jig"],
                "affordances": [],
                "distance": 0.0,
            },
            {
                "object_id": 629685533842997257,
                "name": "object_AttractorPoint",
                "tags": ["func_spawner"],
                "affordances": [],
                "distance": 5.0,
            },
        ],
        "adapters": [],
    }

    bridge = BridgeRPCClient()
    bridge.bind_local_handler(lambda m, _p: scene if m == "get_scene_context" else {"ok": True})

    captured: list[list[dict]] = []

    class CaptureDialogueLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            if response_format:
                return LLMResponse(content=json.dumps({"interaction_type": "casual_banter", "recommended_tier": "cheap"}))
            if not tools:
                captured.append(messages)
                return LLMResponse(content='"Hey there."', model="dlg-m")
            return LLMResponse(content="OK", model="act-m")

    harness = RoleplayHarness(cfg, bridge, home=home, llm=CaptureDialogueLLM())
    asyncio.run(harness.process_turn("Hello!", suppress_game_reply=True))

    sys_msg = captured[0][0]["content"]
    assert "{{char}}" not in sys_msg
    assert "{{user}}" not in sys_msg
    assert "Jane Doe greets Alex warmly." in sys_msg
    assert "[Dialogue Voice Examples]" in sys_msg
    assert "Right on time." in sys_msg
    assert "[Opening Beat]" in sys_msg
    assert "Jane Doe waves to Alex from the porch." in sys_msg
    assert "618426439654506507" not in sys_msg
    assert "16434978009707970608" not in sys_msg
    assert "buycatss_outdoorbench" not in sys_msg
    assert "default_jig" not in sys_msg.lower()
    assert "attractorpoint" not in sys_msg.lower()
    assert "Outdoor Bench" in sys_msg
    assert "just met (strangers)" in sys_msg


def test_jev_candidates_live_affordances_full_catalog_baseline_and_solo_guard(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.harness import _REAL_BUFF_BASELINE, _REAL_SOCIAL_BASELINE
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_jev_cand")
    cfg = load_config(home)
    bridge = BridgeRPCClient()
    harness = RoleplayHarness(cfg, bridge, home=home)

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(
        catalog,
        "search_catalog",
        lambda *_a, **kw: {"count": 0, "results": []}
        if kw.get("kind") == "buff"
        else {
            "count": 4,
            "results": [
                {"id": 122421, "kind": "interaction", "name": "clubInteractionGroup_Social_Hug", "display_name": "Club Hug", "class": "ClubInteractionGroup", "target_type": "sim"},
                {"id": 999001, "kind": "interaction", "name": "simPicker_Chat", "display_name": "Picker Chat", "class": "SimPickerInteraction", "target_type": "sim"},
                {"id": 345033, "kind": "interaction", "name": "super_Social_Infant_SmileAtPet", "display_name": "Infant Smile", "class": "SocialSuperInteraction", "target_type": "sim"},
                {"id": 14562, "kind": "interaction", "name": "Wedding_BrideGroom_Flirt", "display_name": "Wedding Flirt", "class": "SocialMixerInteraction", "target_type": "sim"},
            ],
        },
    )

    scene = {
        "nearby_objects": [
            {
                "object_id": 55555,
                "name": "object_sitDecoBenchCE3x1_01",
                "tags": ["buycatss_outdoorbench"],
                "distance": 1.0,
                "affordances": [
                    {"id": 31564, "name": "seating_Sit"},
                    {"id": 276516, "name": "infant_PlayIn_Generic"},
                    {"id": 102633, "name": "Gardening_Ghost_Decay_Plants"},
                ],
            }
        ],
    }

    interactions, buffs = harness._gather_jev_action_candidates(
        player_text="*sits on the bench*",
        scene=scene,
        decision=heuristic_classify("*sits on the bench*"),
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    inter_ids = {int(h["id"]) for h in interactions}
    assert 31564 in inter_ids  # live scene affordance prioritized
    assert interactions[0]["_target_object_id"] == 55555
    assert 122421 not in inter_ids
    assert 999001 not in inter_ids
    assert 345033 not in inter_ids
    assert 14562 not in inter_ids
    assert 276516 not in inter_ids
    assert 102633 not in inter_ids
    assert all(b["id"] in {int(x["id"]) for x in _REAL_BUFF_BASELINE} for b in buffs)
    assert any(h["id"] == _REAL_SOCIAL_BASELINE[0]["id"] for h in interactions)

    # Object payload omits fake social fallback 25824 and keeps exact object_id + intent
    obj_payload = harness._build_sim_action_payload(
        interactions[0],
        actor_sim_id=1001,
        other_sim_id=2001,
        scene=scene,
        intent="sit on bench",
    )
    assert obj_payload["target_object_id"] == 55555
    assert obj_payload["intent"] == "sit on bench"
    assert "fallback_affordance_id" not in obj_payload

    # Solo guard omits sim-targeted actions
    solo_inters, _ = harness._gather_jev_action_candidates(
        player_text="*sits on the bench*",
        scene=scene,
        decision=heuristic_classify("*sits on the bench*"),
        actor_age="YOUNGADULT",
        has_partner=False,
    )
    assert all(h["target_type"] != "sim" for h in solo_inters)


def test_social_baseline_filters_bindings_name_match_and_deconflict(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.cards import CharacterCard
    from sims4_mcp.roleplay.harness import _REAL_SOCIAL_BASELINE
    from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse
    from sims4_mcp.tuning import catalog

    # 1. Baseline excludes SayGoodbye (99778) and greeting-only FriendlyIntroduction (26177) / Greetings_Hug (121385)
    base_ids = {int(h["id"]) for h in _REAL_SOCIAL_BASELINE}
    assert 13998 in base_ids
    assert 99778 not in base_ids
    assert 26177 not in base_ids
    assert 121385 not in base_ids

    # 2. is_playable_interaction_hit filters camelCase InfantToSim, liveEvents, SayGoodbye, Continuation, autonomous
    for bad_name in (
        "socials_InfantToSim_Smile_Friendly_AlwaysOn_STC",
        "liveEvents_EV008_InvestigateBenchLow",
        "mixer_social_SayGoodbye_targeted_Friendly_alwaysOn",
        "Gardening_Harvest_Continuation",
        "Gardening_Water_Unit_autonomous",
    ):
        assert catalog.is_playable_interaction_hit(
            {"name": bad_name, "class": "SocialMixerInteraction"},
            actor_age="YOUNGADULT",
            query_text="smiles warmly",
        ) is False

    # 3. Binding + name match + recovery from self-target
    home = init_workspace(tmp_path / "st_bind")
    cfg = load_config(home)
    harness = RoleplayHarness(cfg, BridgeRPCClient(), home=home)
    card = CharacterCard(card_id="jane_doe", name="Jane Doe")
    sims = [
        {"sim_id": 1001, "name": "Nova Curious", "instanced": True},
        {"sim_id": 2002, "name": "Alex Solano", "instanced": True},
        {"sim_id": 3003, "name": "Jane Doe", "instanced": True},
    ]
    assert harness._resolve_scene_sim_ids(sims, 1001, 1001, card) == (1001, 3003)
    assert harness._resolve_scene_sim_ids(sims, 1001, 2002, card) == (1001, 2002)
    harness.bind_card_sim("jane_doe", 3003)
    assert harness.get_bound_sim_id("jane_doe") == 3003
    assert harness._resolve_scene_sim_ids(sims, 1001, 2002, card) == (1001, 3003)
    assert harness._resolve_scene_sim_ids(sims, 1001, 2002, card, explicit_target_sim_id=2002) == (1001, 2002)

    # 4. De-conflict mutual simultaneous socials in _run_jev_action_selector
    dispatched_batches: list[list[dict]] = []

    class FakeBridge:
        async def call_async(self, method, params=None, timeout=6.0):
            if method == "execute_sim_actions":
                actions = list((params or {}).get("actions") or [])
                dispatched_batches.append(actions)
                return {"results": actions}
            return {"ok": True}

    class FakeSystemOne:
        async def decide(self, **_kw):
            return SystemOneResponse(
                model="typesafe/jev-latest",
                provider="nanogpt_decisions",
                answers={
                    "persona_action": SystemOneAnswer(type="choice", choice="id_13998"),
                    "character_action": SystemOneAnswer(type="choice", choice="id_26913"),
                    "friendship_delta": SystemOneAnswer(type="choice", choice="none"),
                    "romance_delta": SystemOneAnswer(type="choice", choice="none"),
                    "character_buff": SystemOneAnswer(type="choice", choice="none"),
                },
            )

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(catalog, "search_catalog", lambda *_a, **_kw: {"count": 0, "results": []})
    harness2 = RoleplayHarness(cfg, FakeBridge(), home=home, systemone=FakeSystemOne())
    persona = harness2._load_persona(None)

    asyncio.run(
        harness2._run_jev_action_selector(
            player_text="*compliments Jane*",
            scene={"sims": sims, "nearby_objects": [], "lot": {"name": "Lot"}, "adapters": []},
            p_sim_id=1001,
            c_sim_id=3003,
            decision=heuristic_classify("*compliments Jane*"),
            history=[],
            persona=persona,
            card=card,
            tier_cfg=cfg.current_profile().action_recognizer,
            provider_cfg=cfg.providers["nanogpt_decisions"],
        )
    )
    assert len(dispatched_batches) == 1
    assert len(dispatched_batches[0]) == 1
    assert dispatched_batches[0][0]["affordance_id"] == 26913


def test_saved_look_sidecar_blueprint_daemon_and_mcp_tools(tmp_path, monkeypatch):
    from sims4_mcp import server
    from sims4_mcp.roleplay.cards import (
        build_cas_blueprint,
        find_character_card,
        load_character_look,
        save_character_look,
        summarize_character_look,
    )
    from sims4_mcp.roleplay.daemon import RoleplayDaemon
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_look")
    sidecar_path = home / "characters" / "jane_doe.sims4.toml"
    sidecar_path.write_text(
        sidecar_path.read_text(encoding="utf-8")
        + '\nreuse_existing = true\nskin_tone = 555\nphysique = "0.1,0.4"\n[cas_parts]\nhair = 98765\n',
        encoding="utf-8",
    )
    card = find_character_card("jane_doe", home)
    assert card.sidecar.reuse_existing is True
    assert card.sidecar.skin_tone == 555
    assert card.sidecar.cas_parts == {"hair": 98765}

    look_path = save_character_look(
        "jane_doe",
        {
            "source_name": "Jane Doe",
            "outfit_count": 3,
            "outfits_b64": "AAAA",
            "facial_attributes_b64": "BBBB",
            "skin_tone": 111,
            "cas_parts_by_slot": {"hair": 222, "top": 333},
        },
        home,
    )
    assert look_path.is_file()
    loaded = load_character_look(card, home)
    assert loaded is not None and loaded["outfit_count"] == 3
    summary = summarize_character_look(card, home)
    assert summary["has_saved_look"] is True
    assert summary["source_name"] == "Jane Doe"
    assert summary["outfit_count"] == 3

    # When outfits_b64 is present, build_cas_blueprint skips fuzzy CASP catalog lookup,
    # keeps pinned cas_parts, and overlays sidecar skin_tone/physique.
    casp_queries = []
    orig_search = catalog.search_catalog

    def _spy_search(query, *a, **kw):
        if kw.get("kind") == "casp":
            casp_queries.append(query)
        return orig_search(query, *a, **kw)

    monkeypatch.setattr(catalog, "search_catalog", _spy_search)
    bp = build_cas_blueprint(card, home=home)
    assert casp_queries == []
    assert bp["has_saved_look"] is True
    assert bp["reuse_existing"] is True
    assert bp["appearance"]["outfits_b64"] == "AAAA"
    assert bp["appearance"]["skin_tone"] == 555
    assert bp["appearance"]["physique"] == "0.1,0.4"
    assert bp["cas_parts_by_slot"]["hair"]["id"] == 98765

    bp_force = build_cas_blueprint(card, home=home, force_new=True)
    assert bp_force["reuse_existing"] is False

    # Daemon control methods: daemon.save_look, daemon.apply_look, daemon.open_cas, daemon.scene
    async def _run_daemon():
        daemon = RoleplayDaemon(home=home, host="127.0.0.1", port=0, control_port=0, dry_run=True)
        rpc_calls = []

        async def _fake_rpc(method, params=None, timeout=4.0):
            rpc_calls.append((method, params))
            if method == "capture_sim_appearance":
                return {
                    "ok": True,
                    "sim_id": 2001,
                    "full_name": "Jane Doe",
                    "outfit_count": 4,
                    "appearance": {"outfits_b64": "CCCC", "cas_parts_by_slot": {"hair": 444}},
                }
            if method == "apply_sim_appearance":
                return {"ok": True, "sim_id": params["sim_id"], "applied_appearance": ["outfits"]}
            if method == "open_sim_in_cas":
                return {"ok": True, "sim_id": params["sim_id"], "full_edit": True}
            return {"ok": True, "sims": [], "lot": {}}

        daemon.hub.rpc = _fake_rpc
        save_res = await daemon.handle_control("daemon.save_look", {"sim_id": 2001, "card_id": "jane_doe"})
        assert save_res["ok"] is True
        assert save_res["summary"]["outfit_count"] == 4
        assert daemon.harness.get_bound_sim_id("jane_doe") == 2001

        apply_res = await daemon.handle_control("daemon.apply_look", {"sim_id": 2001, "card_id": "jane_doe"})
        assert apply_res["ok"] is True

        cas_res = await daemon.handle_control("daemon.open_cas", {"sim_id": 2001, "full_edit": True})
        assert cas_res["ok"] is True

        scene_res = await daemon.handle_control("daemon.scene", {})
        assert scene_res["active_character_look"]["has_saved_look"] is True
        assert scene_res["active_character_look"]["outfit_count"] == 4

    asyncio.run(_run_daemon())

    # MCP tools: capture_sim_look, apply_card_look, open_sim_in_cas
    mcp_calls = []

    class _FakeMCPBridge:
        def call_sync(self, method, params=None):
            mcp_calls.append((method, params))
            if method == "capture_sim_appearance":
                return {
                    "ok": True,
                    "sim_id": 2001,
                    "full_name": "Jane Doe",
                    "outfit_count": 2,
                    "appearance": {"outfits_b64": "DDDD", "facial_attributes_b64": "EEEE"},
                }
            return {"ok": True, "method": method}

    monkeypatch.setenv("SIMS4_ST_HOME", str(home))
    monkeypatch.setattr(server, "get_bridge_client", lambda: _FakeMCPBridge())
    cap_res = server.capture_sim_look(2001, card_id="jane_doe")
    assert cap_res["ok"] is True
    assert cap_res["outfits_bytes_b64"] == 4
    assert "outfits_b64" not in cap_res

    app_res = server.apply_card_look("jane_doe", 2001)
    assert app_res["ok"] is True
    cas_mcp = server.open_sim_in_cas(2001, full_edit=True)
    assert cas_mcp["ok"] is True
    assert [m for m, _p in mcp_calls] == ["capture_sim_appearance", "apply_sim_appearance", "open_sim_in_cas"]


def test_social_turn_hug_priority_and_router_mood_triggers(tmp_path, monkeypatch):
    from sims4_mcp.tuning import catalog

    # Router heuristic catches hug/plain-action/flirty cues while leaving neutral banter alone
    d_hug_star = heuristic_classify("*I hug her*")
    assert d_hug_star.needs_action is True
    assert d_hug_star.needs_state_mutation is True

    d_hug_plain = heuristic_classify("I hug her")
    assert d_hug_plain.needs_action is True
    assert d_hug_plain.needs_state_mutation is True
    assert len(d_hug_plain.action_cues) == 1

    d_flirt = heuristic_classify("*winks and leans close* You look gorgeous")
    assert d_flirt.needs_action is True
    assert d_flirt.needs_state_mutation is True

    d_neutral = heuristic_classify("How is your afternoon going?")
    assert d_neutral.interaction_type == "casual_banter"
    assert d_neutral.needs_action is False
    assert d_neutral.needs_state_mutation is False

    # Short mood words shouldn't false-match inside unrelated words ("nothing" != "hot")
    d_nothing = heuristic_classify("Nothing much, just reading.")
    assert d_nothing.needs_state_mutation is False

    # Social turn with 12 nearby furniture objects still prioritizes Warm Hug near top (<= 25 total)
    home = init_workspace(tmp_path / "st_hug_prio")
    cfg = load_config(home)
    harness = RoleplayHarness(cfg, BridgeRPCClient(), home=home)

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(catalog, "search_catalog", lambda *_a, **_kw: {"count": 0, "results": []})

    nearby = [
        {
            "object_id": 6000 + i,
            "name": f"object_chair_{i}",
            "tags": ["func_chair"],
            "distance": float(i + 1),
            "affordances": [{"id": 7000 + i, "name": f"seating_Sit_{i}"}],
        }
        for i in range(12)
    ]
    interactions, _buffs = harness._gather_jev_action_candidates(
        player_text="*I hug her*",
        scene={"nearby_objects": nearby},
        decision=d_hug_star,
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    assert len(interactions) <= 25
    inter_ids = [int(h["id"]) for h in interactions]
    assert 316225 in inter_ids  # Warm Hug
    assert inter_ids.index(316225) < 5


def test_classify_turn_action_status_and_trace_enrichment(tmp_path):
    from sims4_mcp.roleplay.harness import classify_turn_action_status
    from sims4_mcp.roleplay.memory import SessionStore

    assert classify_turn_action_status([], [], action_error="boom") == "error"
    assert classify_turn_action_status([], [], gate_skipped=True) == "skipped_by_router"
    assert classify_turn_action_status([], []) == "none_chosen"
    assert classify_turn_action_status([], [{"applied": True}]) == "state_only"
    assert classify_turn_action_status([{"status": "failed"}], []) == "failed"
    assert classify_turn_action_status([{"status": "failed"}, {"status": "queued"}], []) == "partial"
    assert classify_turn_action_status([{"status": "fallback_queued"}], []) == "fallback"
    assert classify_turn_action_status([{"status": "queued", "fallback_used": True}], []) == "fallback"
    assert classify_turn_action_status([{"status": "queued", "adapted": True}], []) == "adapted"
    assert classify_turn_action_status([{"status": "queued"}], []) == "queued"

    home = init_workspace(tmp_path / "st_trace_enrich")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"

    class _NoisyBridge:
        async def call_async(self, method, params=None, timeout=15.0):
            if method == "get_scene_context":
                return {
                    "ok": True,
                    "lot": {"name": "Cafe"},
                    "sims": [
                        {"sim_id": 1001, "name": "Alex Player", "mood": "Fine"},
                        {"sim_id": 2001, "name": "Jane Doe", "mood": "Happy"},
                    ],
                    "nearby_objects": [],
                    "adapters": [],
                }
            if method == "execute_sim_actions":
                return {
                    "results": [
                        {
                            "sim_id": 1001,
                            "target_sim_id": 2001,
                            "requested_affordance_id": 316225,
                            "fallback_affordance_id": 13998,
                            "fallback_gesture": "sim_Chat",
                            "status": "fallback_queued",
                            "fallback_used": True,
                        }
                    ]
                }
            if method == "mutate_game_state":
                return {
                    "applied": True,
                    "sim_id": 2001,
                    "target_sim_id": 1001,
                    "relationships": {"friendship": 8.399999999999},
                    "buffs_added": [10655],
                }
            return {"ok": True}

    harness = RoleplayHarness(cfg, _NoisyBridge(), home=home, llm=DryRunLLMClient())

    async def _run():
        # Force an action + mutation enrichment check directly via helpers & process_turn
        enriched_acts = harness._enrich_action_results(
            [
                {
                    "sim_id": 1001,
                    "requested_affordance_id": 316225,
                    "fallback_gesture": "sim_Chat",
                    "status": "fallback_queued",
                    "fallback_used": True,
                }
            ],
            [{"sim_id": 1001, "target_sim_id": 2001, "affordance_id": 316225, "intent": "hug"}],
            sim_names={1001: "Alex Player", 2001: "Jane Doe"},
        )
        assert enriched_acts[0]["sim_name"] == "Alex Player"
        assert enriched_acts[0]["target_sim_name"] == "Jane Doe"
        assert enriched_acts[0]["requested_display_name"] == "Warm Hug"
        assert enriched_acts[0]["intent"] == "hug"

        enriched_mut = harness._enrich_mutation_result(
            {"applied": True, "sim_id": 2001, "relationships": {"friendship": 8.399999999999}, "buffs_added": [10655]},
            {"sim_id": 2001, "target_sim_id": 1001, "relationship_deltas": {"friendship": 3}, "mood": "happy"},
            sim_names={1001: "Alex Player", 2001: "Jane Doe"},
        )
        assert enriched_mut["sim_name"] == "Jane Doe"
        assert enriched_mut["target_sim_name"] == "Alex Player"
        assert enriched_mut["relationships"]["friendship"] == 8.4
        assert enriched_mut["relationship_deltas"]["friendship"] == 3.0
        assert enriched_mut["mood_requested"] == "happy"
        assert enriched_mut["buff_names_added"] == ["Happy Conversation"]

        res = await harness.process_turn(
            "*smiles warmly*",
            actor_sim_id=1001,
            target_sim_id=2001,
            suppress_game_reply=True,
        )
        assert res.action_status in {"queued", "adapted", "fallback", "partial", "failed", "state_only", "none_chosen"}
        assert res.elapsed_ms >= 0
        store = SessionStore(f"{cfg.active_persona}__{cfg.active_character}", home)
        turns = store.recent_turns(4)
        assistant_turn = turns[-1]
        assert assistant_turn.model_used == res.model_used
        assert assistant_turn.action_status == res.action_status
        assert isinstance(assistant_turn.router_summary, dict)
        assert assistant_turn.router_summary["recommended_tier"] == res.router_decision.recommended_tier

    asyncio.run(_run())


def test_process_turn_holds_autonomy_even_on_casual_banter(tmp_path):
    home = init_workspace(tmp_path / "st_hold_autonomy")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"

    calls = []

    class _TrackingBridge:
        async def call_async(self, method, params=None, timeout=15.0):
            calls.append((method, params or {}))
            if method == "get_scene_context":
                return {
                    "ok": True,
                    "lot": {"name": "Park"},
                    "sims": [
                        {"sim_id": 1001, "name": "Alex Player", "mood": "Fine", "instanced": True},
                        {"sim_id": 2001, "name": "Jane Doe", "mood": "Fine", "instanced": True},
                    ],
                    "nearby_objects": [],
                    "adapters": [],
                }
            if method == "hold_autonomy":
                return {"held": list((params or {}).get("sim_ids") or [])}
            return {"ok": True}

    from sims4_mcp.roleplay.llm_client import LLMResponse

    class _NoToolLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            return LLMResponse(content="It really is lovely out.", model=tier.model, provider=tier.provider)

    harness = RoleplayHarness(cfg, _TrackingBridge(), home=home, llm=_NoToolLLM())
    res = asyncio.run(
        harness.process_turn(
            "Nice weather today, isn't it?",
            actor_sim_id=1001,
            target_sim_id=2001,
            suppress_game_reply=True,
        )
    )
    assert res.router_decision.interaction_type == "casual_banter"
    assert calls[0][0] == "get_scene_context"
    assert calls[1] == ("hold_autonomy", {"sim_ids": [1001, 2001]})
    assert not any(m == "execute_sim_actions" for m, _p in calls)


def test_walk_to_sim_stand_up_object_matching_and_live_validation(tmp_path, monkeypatch):
    from sims4_mcp.tuning import catalog

    # 1. Plain-text movement & stand-up cue extraction
    d_walk = heuristic_classify("I walk towards Jane slowly")
    assert d_walk.needs_action is True
    assert any("walk" in c.intent.lower() for c in d_walk.action_cues)

    d_stand = heuristic_classify("I stand up")
    assert d_stand.needs_action is True
    assert any("stand" in c.intent.lower() for c in d_stand.action_cues)

    home = init_workspace(tmp_path / "st_walk_and_live")
    cfg = load_config(home)

    validation_calls: list[list[int]] = []

    class _ValidatingBridge:
        async def call_async(self, method, params=None, timeout=6.0):
            if method == "filter_valid_affordances":
                ids = list((params or {}).get("affordance_ids") or [])
                validation_calls.append(ids)
                # Simulate pack-missing ID 999123 and valid 77365, 13998, 13983
                valid = [i for i in ids if i != 999123]
                return {"ok": True, "available": True, "checked": len(ids), "valid_ids": valid, "invalid_ids": [i for i in ids if i == 999123]}
            return {"ok": True}

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(
        catalog,
        "search_catalog",
        lambda *_a, **kw: {"count": 0, "results": []}
        if kw.get("kind") == "buff"
        else {
            "count": 3,
            "results": [
                {"id": 259665, "kind": "interaction", "name": "Fox_Walk_ToPoint", "display_name": "Walk", "class": "SuperInteraction", "target_type": "object", "tags": ["Actor", "FOX", "Object"]},
                {"id": 888001, "kind": "interaction", "name": "bar_MixDrink_Unique", "display_name": "Mix Drink", "class": "SuperInteraction", "target_type": "object", "tags": ["Actor", "Object", "Bar"]},
                {"id": 888002, "kind": "interaction", "name": "terrain-gohere_Custom", "display_name": "Go Here", "class": "GoHereSuperInteraction", "target_type": "object", "tags": ["Actor", "Object"]},
            ],
        },
    )

    harness = RoleplayHarness(cfg, _ValidatingBridge(), home=home)
    scene = {
        "sims": [
            {"sim_id": 1001, "name": "Nova Curious", "age": "YOUNGADULT", "instanced": True},
            {"sim_id": 2001, "name": "Jane Doe", "age": "YOUNGADULT", "instanced": True},
        ],
        "nearby_objects": [
            {"object_id": 55555, "name": "object_sitSofa_01", "tags": ["func_sofa"], "distance": 1.0, "affordances": []},
        ],
    }

    # 2. Walk towards Jane includes 77365, excludes Fox_Walk_ToPoint (259665), unmatchable bar, and raw terrain GoHere
    inters, _ = harness._gather_jev_action_candidates(
        player_text="I walk towards Jane",
        scene=scene,
        decision=d_walk,
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    inter_ids = {int(h["id"]) for h in inters}
    assert 77365 in inter_ids
    assert 259665 not in inter_ids
    assert 888001 not in inter_ids
    assert 888002 not in inter_ids

    walk_hit = next(h for h in inters if int(h["id"]) == 77365)
    walk_payload = harness._build_sim_action_payload(walk_hit, actor_sim_id=1001, other_sim_id=2001, scene=scene, intent="walk towards")
    assert walk_payload["target_sim_id"] == 2001
    assert walk_payload["action_type"] == "walk_to_sim"

    # 3. Stand up includes sim-stand (13983) with target_type=self and clean payload
    stand_inters, _ = harness._gather_jev_action_candidates(
        player_text="I stand up",
        scene=scene,
        decision=d_stand,
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    assert any(int(h["id"]) == 13983 for h in stand_inters)
    stand_hit = next(h for h in stand_inters if int(h["id"]) == 13983)
    stand_payload = harness._build_sim_action_payload(stand_hit, actor_sim_id=1001, other_sim_id=2001, scene=scene, intent="stand up")
    assert stand_payload == {"sim_id": 1001, "affordance_id": 13983, "intent": "stand up"}

    # 4. _build_sim_action_payload never emits "actor" or "object" as target_object_tag
    obj_payload = harness._build_sim_action_payload(
        {"id": 777001, "name": "fridge_GrabSnack", "display_name": "Grab Snack", "target_type": "object", "tags": ["Actor", "Object", "12345", "Fridge"]},
        actor_sim_id=1001,
        other_sim_id=2001,
        scene={"nearby_objects": []},
    )
    assert obj_payload["target_object_tag"] == "fridge"

    # 5. Live affordance validation filters invalid IDs and caches across calls
    sample_cands = [
        {"id": 77365, "source": "vanilla:curated"},
        {"id": 999123, "source": "vanilla"},
        {"id": 12345, "source": "live_scene"},
    ]
    filtered1 = asyncio.run(harness._filter_live_valid_interactions(sample_cands))
    assert [c["id"] for c in filtered1] == [77365, 12345]
    assert validation_calls == [[77365, 999123]]

    filtered2 = asyncio.run(harness._filter_live_valid_interactions(sample_cands))
    assert [c["id"] for c in filtered2] == [77365, 12345]
    assert len(validation_calls) == 1  # cached!

    # 6. No-op when bridge does not report available=True
    class _LegacyBridge:
        async def call_async(self, _method, _params=None, timeout=6.0):
            return {"ok": True}

    legacy_harness = RoleplayHarness(cfg, _LegacyBridge(), home=home)
    filtered_legacy = asyncio.run(legacy_harness._filter_live_valid_interactions([{"id": 999123, "source": "vanilla"}]))
    assert [c["id"] for c in filtered_legacy] == [999123]


def test_laugh_walk_away_and_named_target_sim_resolution(tmp_path, monkeypatch):
    from sims4_mcp.tuning import catalog

    # 1. "I laugh" cue + candidate includes 26408 and excludes beeSwarm_Self_Attack_Laugh
    d_laugh = heuristic_classify("I laugh")
    assert d_laugh.needs_action is True
    assert any("laugh" in c.intent.lower() for c in d_laugh.action_cues)

    # 2. "I walk away" cue
    d_away = heuristic_classify("I walk away")
    assert d_away.needs_action is True
    assert any("walk away" in c.intent.lower() for c in d_away.action_cues)

    home = init_workspace(tmp_path / "st_traces")
    cfg = load_config(home)
    harness = RoleplayHarness(cfg, BridgeRPCClient(), home=home)

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(
        catalog,
        "search_catalog",
        lambda *_a, **kw: {"count": 0, "results": []}
        if kw.get("kind") == "buff"
        else {
            "count": 1,
            "results": [
                {"id": 190211, "kind": "interaction", "name": "beeSwarm_Self_Attack_Laugh", "display_name": "Laugh Maniacally", "class": "SuperInteraction", "target_type": "object", "tags": ["Actor", "Object"]},
            ],
        },
    )

    scene = {
        "sims": [
            {"sim_id": 1001, "name": "Nova Curious", "age": "YOUNGADULT", "instanced": True},
            {"sim_id": 2001, "name": "Jane Doe", "age": "YOUNGADULT", "instanced": True},
            {"sim_id": 3001, "name": "Alex Solano", "age": "YOUNGADULT", "instanced": True},
        ],
        "nearby_objects": [],
    }

    laugh_inters, _ = harness._gather_jev_action_candidates(
        player_text="I laugh", scene=scene, decision=d_laugh, actor_age="YOUNGADULT", has_partner=True
    )
    laugh_ids = {int(h["id"]) for h in laugh_inters}
    assert 26408 in laugh_ids
    assert 190211 not in laugh_ids

    away_inters, _ = harness._gather_jev_action_candidates(
        player_text="I walk away", scene=scene, decision=d_away, actor_age="YOUNGADULT", has_partner=True
    )
    assert any(int(h["id"]) == 14410 for h in away_inters)
    away_hit = next(h for h in away_inters if int(h["id"]) == 14410)
    away_payload = harness._build_sim_action_payload(away_hit, actor_sim_id=1001, other_sim_id=2001, scene=scene, intent="I walk away")
    assert away_payload["action_type"] == "walk_away_from_sim"
    assert away_payload["target_sim_id"] == 2001
    assert "fallback_affordance_id" not in away_payload

    # 3. Named target Sim resolution chooses Alex Solano over default Jane Doe
    assert harness._resolve_named_target_sim_id("I walk towards Alex Solano", scene, 1001, 2001) == 3001
    assert harness._resolve_named_target_sim_id("I walk towards Alex", scene, 1001, 2001) == 3001
    assert harness._resolve_named_target_sim_id("I walk towards her", scene, 1001, 2001) == 2001


def test_offer_rose_baseline_and_walk_to_object_snapdragon(tmp_path, monkeypatch):
    from sims4_mcp.tuning import catalog

    # 1. Rose cues
    d_rose = heuristic_classify("I give you a rose")
    assert d_rose.needs_action is True
    assert any("rose" in c.intent.lower() for c in d_rose.action_cues)

    # 2. Walk over to the snapdragon cue
    d_snap = heuristic_classify("let's walk over to the snapdragon")
    assert d_snap.needs_action is True
    assert any(c.requires_object == "snapdragon" for c in d_snap.action_cues)

    home = init_workspace(tmp_path / "st_rose_snap")
    cfg = load_config(home)
    harness = RoleplayHarness(cfg, BridgeRPCClient(), home=home)

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(catalog, "search_catalog", lambda *_a, **_kw: {"count": 0, "results": []})

    scene_with_snap = {
        "sims": [
            {"sim_id": 1001, "name": "Nova Curious", "age": "YOUNGADULT", "instanced": True},
            {"sim_id": 2001, "name": "Jane Doe", "age": "YOUNGADULT", "instanced": True},
            {"sim_id": 3001, "name": "Alex Solano", "age": "YOUNGADULT", "instanced": True},
        ],
        "nearby_objects": [
            {"object_id": 88801, "name": "object_GardeningPlant_Flower_snapdragon_wild", "tags": ["func_gardening"], "distance": 5.0, "affordances": []},
        ],
    }

    # Offer Rose (25864) is in baseline candidates
    rose_inters, _ = harness._gather_jev_action_candidates(
        player_text="I offer you a rose", scene=scene_with_snap, decision=d_rose, actor_age="YOUNGADULT", has_partner=True
    )
    assert any(int(h["id"]) == 25864 for h in rose_inters)

    # walk_to_object synthesized when snapdragon is in nearby_objects
    snap_inters, _ = harness._gather_jev_action_candidates(
        player_text="let's walk over to the snapdragon", scene=scene_with_snap, decision=d_snap, actor_age="YOUNGADULT", has_partner=True
    )
    walk_snap = next(h for h in snap_inters if h.get("action_type") == "walk_to_object")
    assert walk_snap["_choice_key"] == "walk_obj_88801"
    snap_payload = harness._build_sim_action_payload(walk_snap, actor_sim_id=1001, other_sim_id=2001, scene=scene_with_snap, intent="walk over to the snapdragon")
    assert snap_payload["action_type"] == "walk_to_object"
    assert snap_payload["affordance_id"] == 14410
    assert snap_payload["target_object_id"] == 88801

    # When snapdragon is outside nearby_objects, synthesize tag-based walk_to_object
    scene_no_snap = {"sims": scene_with_snap["sims"], "nearby_objects": []}
    snap_tag_inters, _ = harness._gather_jev_action_candidates(
        player_text="let's walk over to the snapdragon", scene=scene_no_snap, decision=d_snap, actor_age="YOUNGADULT", has_partner=True
    )
    walk_tag = next(h for h in snap_tag_inters if h.get("action_type") == "walk_to_object")
    assert walk_tag["_choice_key"] == "walk_obj_tag_snapdragon"
    tag_payload = harness._build_sim_action_payload(walk_tag, actor_sim_id=1001, other_sim_id=2001, scene=scene_no_snap, intent="walk over to the snapdragon")
    assert tag_payload["action_type"] == "walk_to_object"
    assert tag_payload["target_object_tag"] == "snapdragon"

    # Walking to a named Sim does NOT synthesize a walk_to_object candidate
    d_alex = heuristic_classify("I walk over to Alex")
    alex_inters, _ = harness._gather_jev_action_candidates(
        player_text="I walk over to Alex", scene=scene_no_snap, decision=d_alex, actor_age="YOUNGADULT", has_partner=True
    )
    assert not any(h.get("action_type") == "walk_to_object" for h in alex_inters)


def test_action_chaining_and_ambient_nearby_chat(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.harness import _has_multi_action_cue
    from sims4_mcp.roleplay.llm_client import LLMResponse
    from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse
    from sims4_mcp.tuning import catalog

    # 1. Compound cue extraction (plain + starred)
    d_plain = heuristic_classify("I walk over to the bench and sit down")
    assert len(d_plain.action_cues) >= 2
    assert _has_multi_action_cue("I walk over to the bench and sit down", d_plain) is True

    d_star = heuristic_classify("*walks over to the bench and sits down*")
    assert len(d_star.action_cues) >= 2
    assert _has_multi_action_cue("*walks over to the bench and sits down*", d_star) is True

    # 2. _run_jev_action_selector emits followup questions on multi-action turns & skips on single-action turns
    home = init_workspace(tmp_path / "st_chaining")
    cfg = load_config(home)
    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(catalog, "search_catalog", lambda *_a, **_kw: {"count": 0, "results": []})

    seen_questions: list[dict] = []
    dispatched: list[list[dict]] = []

    class _FakeBridge:
        async def call_async(self, method, params=None, timeout=6.0):
            if method == "execute_sim_actions":
                acts = list((params or {}).get("actions") or [])
                dispatched.append(acts)
                return {"results": [{**a, "status": "queued"} for a in acts]}
            return {"ok": True}

    class _FakeSystemOne:
        async def decide(self, **kw):
            qs = kw["questions"]
            seen_questions.append(qs)
            walk_key = next((k for k in qs["persona_action"]["criteria"] if k.startswith("walk_obj_")), "none")
            sit_key = next((k for k in qs["persona_action"]["criteria"] if k.startswith("id_") and "sit" in qs["persona_action"]["criteria"][k].lower()), "none")
            ans = {
                "persona_action": SystemOneAnswer(type="choice", choice=walk_key),
                "character_action": SystemOneAnswer(type="choice", choice="none"),
                "friendship_delta": SystemOneAnswer(type="choice", choice="none"),
                "romance_delta": SystemOneAnswer(type="choice", choice="none"),
                "character_buff": SystemOneAnswer(type="choice", choice="none"),
            }
            if "persona_followup_action" in qs:
                ans["persona_followup_action"] = SystemOneAnswer(type="choice", choice=sit_key)
                ans["character_followup_action"] = SystemOneAnswer(type="choice", choice="none")
            return SystemOneResponse(model="typesafe/jev-latest", provider="nanogpt_decisions", answers=ans)

    harness = RoleplayHarness(cfg, _FakeBridge(), home=home, systemone=_FakeSystemOne())
    persona = harness._load_persona(None)
    from sims4_mcp.roleplay.cards import CharacterCard
    card = CharacterCard(card_id="jane_doe", name="Jane Doe")
    scene = {
        "sims": [
            {"sim_id": 1001, "name": "Nova Curious", "age": "YOUNGADULT", "instanced": True},
            {"sim_id": 2001, "name": "Jane Doe", "age": "YOUNGADULT", "instanced": True},
        ],
        "nearby_objects": [
            {"object_id": 55555, "name": "object_sitDecoBenchCE3x1_01", "tags": ["buycatss_outdoorbench"], "distance": 3.0, "affordances": [{"id": 31564, "name": "seating_Sit"}]},
        ],
    }

    asyncio.run(harness._run_jev_action_selector(
        player_text="I walk over to the bench and sit down",
        scene=scene, p_sim_id=1001, c_sim_id=2001, decision=d_plain,
        history=[], persona=persona, card=card,
        tier_cfg=cfg.current_profile().action_recognizer, provider_cfg=cfg.providers["nanogpt_decisions"],
    ))
    assert "persona_followup_action" in seen_questions[0]
    assert "character_followup_action" in seen_questions[0]
    assert len(dispatched[0]) == 2
    assert dispatched[0][0]["action_type"] == "walk_to_object"
    assert dispatched[0][1]["affordance_id"] == 31564
    assert dispatched[0][1]["insert_strategy"] == "last"
    assert dispatched[0][1]["chained"] is True

    # Single-action turn skips followup questions
    seen_questions.clear()
    d_single = heuristic_classify("I hug her")
    asyncio.run(harness._run_jev_action_selector(
        player_text="I hug her",
        scene=scene, p_sim_id=1001, c_sim_id=2001, decision=d_single,
        history=[], persona=persona, card=card,
        tier_cfg=cfg.current_profile().action_recognizer, provider_cfg=cfg.providers["nanogpt_decisions"],
    ))
    assert "persona_followup_action" not in seen_questions[0]

    # 3. Ambient nearby chat triggers ONLY when distance_to_actor <= 6.0 and not in social group
    cfg_dry = load_config(home)
    cfg_dry.active_profile = "dry_run"

    class _NoToolLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            return LLMResponse(content="Hey there!", model=tier.model, provider=tier.provider)

    for dist_val, in_grp, expect_chat in ((2.5, [], True), (2.5, [1001], False), (9.0, [], False)):
        chat_calls = []

        class _SceneBridge:
            async def call_async(self, method, params=None, timeout=15.0):
                if method == "get_scene_context":
                    return {
                        "ok": True, "lot": {"name": "Park"},
                        "sims": [
                            {"sim_id": 1001, "name": "Nova Curious", "mood": "Fine", "instanced": True, "in_social_group_with": ([2001] if in_grp else [])},
                            {"sim_id": 2001, "name": "Jane Doe", "mood": "Fine", "instanced": True, "distance_to_actor": dist_val, "in_social_group_with": list(in_grp)},
                        ],
                        "nearby_objects": [], "adapters": [],
                    }
                if method == "execute_sim_actions":
                    acts = list((params or {}).get("actions") or [])
                    chat_calls.extend(acts)
                    return {"results": [{**a, "status": "queued", "affordance": "sim_Chat"} for a in acts]}
                return {"ok": True}

        h = RoleplayHarness(cfg_dry, _SceneBridge(), home=home, llm=_NoToolLLM())
        res = asyncio.run(h.process_turn("Nice weather today, isn't it?", actor_sim_id=1001, target_sim_id=2001, suppress_game_reply=True))
        if expect_chat:
            assert len(chat_calls) == 1
            assert chat_calls[0]["action_type"] == "ensure_chat_nearby"
            assert chat_calls[0]["affordance_id"] == 13998
            assert len(res.actions_dispatched) == 1
        else:
            assert chat_calls == []


def test_detect_outfit_request_and_in_chat_outfit_flow(tmp_path, monkeypatch):
    from sims4_mcp import server
    from sims4_mcp.roleplay import cas_generator
    from sims4_mcp.roleplay.config import load_config
    from sims4_mcp.roleplay.harness import RoleplayHarness, _detect_outfit_request
    from sims4_mcp.roleplay.llm_client import LLMResponse
    from sims4_mcp.roleplay.memory import SessionStore

    # Positive cases
    r1 = _detect_outfit_request("Can you change into a more revealing outfit?")
    assert r1 == {"mode": "restyle", "style_prompt": "more revealing outfit", "actor": "character"}
    r2 = _detect_outfit_request("Put on your swimwear")
    assert r2 == {"mode": "category", "outfit_category": "SWIMWEAR", "actor": "character"}
    r3 = _detect_outfit_request("Wear something more revealing")
    assert r3 == {"mode": "restyle", "style_prompt": "more revealing outfit", "actor": "character"}
    r4 = _detect_outfit_request("I change into formal clothes")
    assert r4 == {"mode": "category", "outfit_category": "FORMAL", "actor": "persona"}

    # Negative cases (passive compliments / unrelated actions)
    assert _detect_outfit_request("I love your cream cardigan") is None
    assert _detect_outfit_request("You look nice today") is None
    assert _detect_outfit_request("I hug you") is None
    assert _detect_outfit_request("Nice dress!") is None

    # Set up harness home
    home = tmp_path / "rp_home"
    (home / "characters").mkdir(parents=True, exist_ok=True)
    (home / "personas").mkdir(parents=True, exist_ok=True)
    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Jane Doe",
                "description": "Warm barista with cream cardigan and jeans.",
                "tags": ["female", "young_adult"],
                "extensions": {"sims4_st": {"age": "young_adult", "gender": "female"}},
            },
        }),
        encoding="utf-8",
    )
    (home / "personas" / "default.toml").write_text('name = "Nova Curious"\ndescription = "Player"\n', encoding="utf-8")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.active_character = "jane_doe"
    cfg.active_persona = "default"

    class _NoToolLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            return LLMResponse(content="Sure thing!", model=tier.model, provider=tier.provider)

    calls: list[tuple[str, dict]] = []

    class _OutfitBridge:
        async def call_async(self, method, params=None, timeout=15.0):
            calls.append((method, dict(params or {})))
            if method == "get_scene_context":
                return {
                    "ok": True, "lot": {"name": "Home"},
                    "sims": [
                        {"sim_id": 1001, "name": "Nova Curious", "mood": "Fine", "instanced": True},
                        {"sim_id": 2001, "name": "Jane Doe", "mood": "Fine", "instanced": True},
                    ],
                    "nearby_objects": [], "adapters": [],
                }
            if method == "mutate_game_state":
                return {"ok": True, "applied": True, "sim_id": params["sim_id"], "outfit_category": params.get("outfit_category")}
            if method == "apply_sim_appearance":
                return {"ok": True, "applied_cas_slots": ["top", "bottom", "shoes"]}
            if method == "filter_valid_casparts":
                return {"ok": True, "available": False}
            return {"ok": True}

    h = RoleplayHarness(cfg, _OutfitBridge(), home=home, llm=_NoToolLLM())

    # 1. Category switch via chat
    res_cat = asyncio.run(h.process_turn("Put on your swimwear", actor_sim_id=1001, target_sim_id=2001, suppress_game_reply=True))
    mut_calls = [p for m, p in calls if m == "mutate_game_state"]
    assert any(p.get("outfit_category") == "SWIMWEAR" and p.get("sim_id") == 2001 for p in mut_calls)
    assert any(m.get("outfit_category") == "SWIMWEAR" for m in res_cat.mutations_applied)

    # 2. Restyle via chat triggers auto_generate_card_look + apply_sim_appearance
    gen_args: list[dict] = []

    async def _fake_gen(card, **kw):
        gen_args.append({"card_id": card.card_id, **kw})
        return {
            "ok": True,
            "card_id": card.card_id,
            "outfits_by_category": {"EVERYDAY": {"top": 46574}},
        }

    monkeypatch.setattr(cas_generator, "auto_generate_card_look", _fake_gen)
    calls.clear()
    res_restyle = asyncio.run(h.process_turn("Change into a more revealing outfit", actor_sim_id=1001, target_sim_id=2001, suppress_game_reply=True))
    assert len(gen_args) == 1
    assert gen_args[0]["style_prompt"] == "more revealing outfit"
    app_calls = [p for m, p in calls if m == "apply_sim_appearance"]
    assert len(app_calls) == 1
    assert app_calls[0]["switch_to_outfit"] == "EVERYDAY"
    assert any(m.get("outfit_restyle") == "more revealing outfit" for m in res_restyle.mutations_applied)

    # 3. server.get_roleplay_history disk fallback
    monkeypatch.setattr("sims4_mcp.roleplay.config.resolve_home", lambda _h=None: home)
    monkeypatch.setattr("sims4_mcp.roleplay.config.load_config", lambda _h=None: cfg)
    monkeypatch.setattr(
        "sims4_mcp.live_bridge.session_client.send_control_request",
        lambda *_a, **_kw: {"ok": False, "error": "unreachable"},
    )
    mem = SessionStore("default__jane_doe", home).load_memory()
    assert mem is not None
    hist = server.get_roleplay_history(limit=10)
    assert hist["ok"] is True
    assert hist["source"] == "disk"
    assert hist["character"] == "jane_doe"
    assert len(hist["turns"]) >= 2


def test_active_sim_persona_sync_and_pronouns(tmp_path):
    from sims4_mcp.roleplay.config import dump_config_toml
    from sims4_mcp.roleplay.llm_client import LLMResponse
    from sims4_mcp.roleplay.memory import SessionStore

    home = init_workspace(tmp_path / "st_active_persona")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    assert cfg.sync_persona_with_active_sim is True

    # Config TOML round-trip
    cfg_path = home / "config.toml"
    cfg.sync_persona_with_active_sim = False
    cfg_path.write_text(dump_config_toml(cfg), encoding="utf-8")
    assert load_config(home).sync_persona_with_active_sim is False
    cfg.sync_persona_with_active_sim = True
    cfg_path.write_text(dump_config_toml(cfg), encoding="utf-8")
    assert load_config(home).sync_persona_with_active_sim is True

    card_path = home / "characters" / "jane_doe.json"
    card_data = json.loads(card_path.read_text(encoding="utf-8"))
    card_data["data"]["description"] = "{{char}} smiles at {{user}}."
    card_path.write_text(json.dumps(card_data), encoding="utf-8")

    current_scene = {
        "ok": True,
        "active_sim_id": 1001,
        "lot": {"name": "Streamlet Single", "venue": "venue_residential", "time_of_day": "Evening", "sim_time_hhmm": "19:00", "weather": "Clear"},
        "sims": [
            {
                "sim_id": 1001,
                "name": "Nova Curious",
                "age": "YOUNGADULT",
                "gender": "FEMALE",
                "pronouns": {
                    "subjective": "they",
                    "objective": "them",
                    "possessive_dependent": "their",
                    "possessive_independent": "theirs",
                    "reflexive": "themselves",
                    "label": "they/them",
                    "custom": True,
                },
                "trait_names": ["Curious", "Genius", "Geek"],
                "career": "Tech Guru",
                "aspiration": "Computer Whiz",
                "mood": "Mood_Happy",
                "posture": "posture_Stand",
                "is_active": True,
                "instanced": True,
            },
            {
                "sim_id": 2002,
                "name": "Marcus Flex",
                "age": "ADULT",
                "gender": "MALE",
                "mood": "Mood_Energized",
                "posture": "posture_Stand",
                "is_active": False,
                "instanced": True,
            },
            {
                "sim_id": 3003,
                "name": "Jane Doe",
                "age": "YOUNGADULT",
                "gender": "FEMALE",
                "mood": "Mood_Flirty",
                "posture": "posture_Stand",
                "is_active": False,
                "instanced": True,
            },
        ],
        "nearby_objects": [],
        "adapters": [],
    }

    bridge = BridgeRPCClient()
    bridge.bind_local_handler(lambda m, _p: current_scene if m == "get_scene_context" else {"ok": True})

    captured_prompts: list[str] = []

    class _CaptureLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            if not tools and not response_format:
                captured_prompts.append(messages[0]["content"])
                return LLMResponse(content="Hey!", model="dlg")
            return LLMResponse(content="OK", model="act")

    harness = RoleplayHarness(cfg, bridge, home=home, llm=_CaptureLLM())

    # Turn 1: active Sim is Nova Curious with custom they/them pronouns
    asyncio.run(harness.process_turn("Hello!", target_sim_id=3003, suppress_game_reply=True))
    sys_msg_1 = captured_prompts[-1]
    assert "[Player Persona: Nova Curious]" in sys_msg_1
    assert "Pronouns: they/them (they/them/their/theirs/themselves)" in sys_msg_1
    assert "Traits: Curious, Genius, Geek" in sys_msg_1
    assert "Career: Tech Guru" in sys_msg_1
    assert "Aspiration: Computer Whiz" in sys_msg_1
    assert "Jane Doe smiles at Nova Curious." in sys_msg_1
    assert "young adult female (they/them)" in sys_msg_1
    turns = SessionStore("default__jane_doe", home).recent_turns(5)
    assert turns[0].speaker == "Nova Curious"

    # Turn 2: switch active Sim to Marcus Flex (MALE -> default he/him)
    current_scene["active_sim_id"] = 2002
    current_scene["sims"][0]["is_active"] = False
    current_scene["sims"][1]["is_active"] = True
    asyncio.run(harness.process_turn("Hey Jane!", target_sim_id=3003, suppress_game_reply=True))
    sys_msg_2 = captured_prompts[-1]
    assert "[Player Persona: Marcus Flex]" in sys_msg_2
    assert "Pronouns: he/him (he/him/his/his/himself)" in sys_msg_2
    assert "Jane Doe smiles at Marcus Flex." in sys_msg_2
    assert "adult male (he/him)" in sys_msg_2

    # Turn 3: custom non-starter persona description is preserved alongside live Sim bio
    (home / "personas" / "default.toml").write_text(
        'name = "Nova"\ndescription = "Loves late-night espresso runs."\n',
        encoding="utf-8",
    )
    asyncio.run(harness.process_turn("Still here!", target_sim_id=3003, suppress_game_reply=True))
    sys_msg_3 = captured_prompts[-1]
    assert "Loves late-night espresso runs." in sys_msg_3
    assert "Marcus Flex is a adult male (he/him)." in sys_msg_3


def test_dynamic_appearance_macros_live_look_override_and_cache(tmp_path, monkeypatch):
    import asyncio
    import json

    from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig
    from sims4_mcp.roleplay.llm_client import LLMResponse
    from sims4_mcp.roleplay.memory import SessionStore
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_dyn_look")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.providers["fake"] = ProviderConfig(base_url="http://127.0.0.1:9999/v1")
    cfg.profiles["dry_run"].summarizer = TierModelConfig(provider="fake", model="tiny-sum", max_tokens=128)
    cfg.profiles["dry_run"].cheap = TierModelConfig(provider="fake", model="writer", max_tokens=256)
    cfg.profiles["dry_run"].standard = TierModelConfig(provider="fake", model="writer", max_tokens=256)

    casp_db = {
        100: {"id": 100, "kind": "casp", "name": "yfHair_LongWavy_DarkBrown", "display_name": "Long Wavy Dark Brown Hair", "meta": {"body_type": 2, "colors": ["brown"]}},
        200: {"id": 200, "kind": "casp", "name": "yfTop_EP08CropTop_Black", "display_name": "yfTop_CropTop_Black", "meta": {"body_type": 6, "colors": ["black"]}},
        300: {"id": 300, "kind": "casp", "name": "yfBottom_MiniSkirt_Red", "display_name": "yfBottom_MiniSkirt_Red", "meta": {"body_type": 7, "colors": ["red"]}},
        400: {"id": 400, "kind": "casp", "name": "yfShoes_Heels_Black", "display_name": "yfShoes_Heels_Black", "meta": {"body_type": 8, "colors": ["black"]}},
        500: {"id": 500, "kind": "casp", "name": "yfBody_Swimsuit_Blue", "display_name": "yfBody_Swimsuit_Blue", "meta": {"body_type": 5, "colors": ["blue"]}},
    }
    monkeypatch.setattr(catalog, "lookup_items_by_ids", lambda ids, kind=None: {int(i): casp_db[int(i)] for i in ids if int(i) in casp_db})

    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "data": {
                "name": "Jane Doe",
                "description": "Static bio says cozy cream cardigan over denim jeans. Mood={{mood}}, Place={{location}}.",
                "personality": "Warm",
                "scenario": "Talking",
            },
        }),
        encoding="utf-8",
    )

    scene_state = {
        "ok": True,
        "active_sim_id": 1001,
        "lot": {"name": "Cabana", "venue": "Residential", "time_of_day": "Evening", "sim_time_hhmm": "20:00", "weather": "Clear"},
        "sims": [
            {
                "sim_id": 1001,
                "name": "Nova Curious",
                "age": "YOUNGADULT",
                "gender": "FEMALE",
                "mood": "Mood_Flirty",
                "posture": "Standing",
                "is_active": True,
                "outfit_category": "EVERYDAY",
                "current_outfit_parts": {"hair": 100},
            },
            {
                "sim_id": 2001,
                "name": "Jane Doe",
                "age": "YOUNGADULT",
                "gender": "FEMALE",
                "mood": "Mood_Happy",
                "posture": "Standing",
                "is_active": False,
                "friendship": 25.0,
                "romance": 10.0,
                "has_met": True,
                "outfit_category": "PARTY",
                "current_outfit_parts": {"hair": 100, "top": 200, "bottom": 300, "shoes": 400},
            },
        ],
        "nearby_objects": [],
        "adapters": [],
    }

    class FakeBridge:
        async def call_async(self, method, params=None, timeout=6.0):
            if method == "get_scene_context":
                return scene_state
            return {"ok": True}

    calls: list[tuple[str, str]] = []

    class FakeLLM:
        async def chat(self, *, provider, tier, messages, tools=None, response_format=None):
            calls.append((tier.model, messages[0]["content"]))
            if tier.model == "tiny-sum":
                return LLMResponse(
                    content=json.dumps({
                        "appearance": "Long wavy brown hair, wearing a black crop top, red mini skirt, and black heels.",
                        "outfit": "black crop top, red mini skirt, and black heels",
                    }),
                    model="tiny-sum",
                )
            return LLMResponse(content="*Smiles.* \"Hey there.\"", model="writer")

    harness = RoleplayHarness(cfg, FakeBridge(), home=home, llm=FakeLLM())

    # Turn 1: summarizer runs for Jane (PARTY) and Nova (hair only)
    asyncio.run(harness.process_turn("Hi!", target_sim_id=2001, suppress_game_reply=True))
    sum_calls_1 = sum(1 for m, _ in calls if m == "tiny-sum")
    assert sum_calls_1 == 2
    sys_msg_1 = [c for m, c in calls if m == "writer"][-1]
    assert "Mood=happy, Place=Cabana." in sys_msg_1
    assert "Current Live Look (party): Long wavy brown hair, wearing a black crop top, red mini skirt, and black heels." in sys_msg_1
    assert "supersedes any outdated clothing in static bio" in sys_msg_1

    # Turn 2: identical outfits -> 0 summarizer LLM calls (fingerprint cache hit!)
    calls.clear()
    asyncio.run(harness.process_turn("Still looking good!", target_sim_id=2001, suppress_game_reply=True))
    assert sum(1 for m, _ in calls if m == "tiny-sum") == 0
    mem = SessionStore("default__jane_doe", home).load_memory()
    assert len(mem.appearance_cache) == 2

    # Turn 3: outfit changes to SWIMWEAR -> summarizer runs exactly once for the new outfit
    scene_state["sims"][1]["outfit_category"] = "SWIMWEAR"
    scene_state["sims"][1]["current_outfit_parts"] = {"hair": 100, "full_body": 500}
    calls.clear()
    asyncio.run(harness.process_turn("Pool time?", target_sim_id=2001, suppress_game_reply=True))
    assert sum(1 for m, _ in calls if m == "tiny-sum") == 1

    # Explicit {{char_outfit}} macro suppresses duplicate Current Live Look line
    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "data": {
                "name": "Jane Doe",
                "description": "Currently wearing {{char_outfit}}.",
                "personality": "Warm",
                "scenario": "Talking",
            },
        }),
        encoding="utf-8",
    )
    calls.clear()
    asyncio.run(harness.process_turn("Nice!", target_sim_id=2001, suppress_game_reply=True))
    sys_msg_4 = [c for m, c in calls if m == "writer"][-1]
    assert "Currently wearing black crop top, red mini skirt, and black heels." in sys_msg_4
    assert "supersedes any outdated clothing in static bio" not in sys_msg_4


def test_daemon_save_look_persists_appearance_summary(tmp_path, monkeypatch):
    import asyncio
    import json

    from sims4_mcp.roleplay.cards import find_character_card, load_character_look
    from sims4_mcp.roleplay.daemon import RoleplayDaemon
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_save_look_sum")
    casp_db = {
        111: {"id": 111, "kind": "casp", "name": "yfHair_Bob_Auburn", "display_name": "Auburn Bob Hair", "meta": {"body_type": 2, "colors": ["auburn"]}},
        222: {"id": 222, "kind": "casp", "name": "yfTop_Jacket_Leather_Black", "display_name": "Black Leather Jacket", "meta": {"body_type": 6, "colors": ["black"]}},
    }
    monkeypatch.setattr(catalog, "lookup_items_by_ids", lambda ids, kind=None: {int(i): casp_db[int(i)] for i in ids if int(i) in casp_db})

    daemon = RoleplayDaemon(home=home)

    async def fake_rpc(method, params=None, timeout=6.0):
        if method == "capture_sim_appearance":
            return {
                "ok": True,
                "sim_id": 2001,
                "full_name": "Jane Doe",
                "outfit_count": 1,
                "appearance": {
                    "physique": "0.0,0.2,0.1,0.0,0.0,0.0",
                    "cas_parts_by_slot": {"hair": 111, "top": 222},
                },
            }
        return {"ok": True}

    daemon.hub.rpc = fake_rpc  # type: ignore[method-assign]
    res = asyncio.run(daemon.handle_control("daemon.save_look", {"sim_id": 2001, "card_id": "jane_doe"}))
    assert res and res["ok"] is True
    assert "auburn bob hair" in res["summary"]["appearance_summary"]
    assert "black leather jacket" in res["summary"]["outfit_summary"]
    saved = load_character_look(find_character_card("jane_doe", home), home)
    assert saved is not None
    assert "black leather jacket" in saved["outfit_summary"]


def test_first_time_action_recognition_and_no_social_turn_sitting(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.harness import _normalize_query_text
    from sims4_mcp.tuning import catalog

    # 1. Mixed *action* + spoken movement cue extracts BOTH giggle and bed cue
    d_bed = heuristic_classify('*I giggle* "I won\'t, come with me to the bed."')
    assert d_bed.needs_action is True
    assert len(d_bed.action_cues) >= 2
    assert any(c.requires_object == "bed" for c in d_bed.action_cues)

    # 2. Inflected woohooing cue + OOC woohoo + OOC retry never get gate-skipped
    d_woohoo = heuristic_classify("*I lead us both to the bed, we start... woohooing immediately.*")
    assert d_woohoo.needs_action is True
    assert any(c.requires_object == "bed" for c in d_woohoo.action_cues)
    assert "woohoo" in _normalize_query_text("we start woohooing immediately").lower().split()

    d_ooc_woohoo = heuristic_classify("ooc: well woohoo?")
    assert d_ooc_woohoo.needs_action is True

    d_retry = heuristic_classify("ooc: once more please")
    assert d_retry.needs_action is True

    d_retry_kiss = heuristic_classify("ooc: try the kiss again")
    assert d_retry_kiss.needs_action is True

    # 3. _gather_jev_action_candidates includes bed_woohoo AND Walk Over to Bed on first turn,
    #    and never leaks seating_Sit on pure social turns.
    home = init_workspace(tmp_path / "st_action_polish")
    cfg = load_config(home)
    harness = RoleplayHarness(cfg, BridgeRPCClient(), home=home)
    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(catalog, "search_catalog", lambda *_a, **_kw: {"count": 0, "results": []})

    scene = {
        "nearby_objects": [
            {
                "object_id": 7001,
                "name": "object_bedDouble_01",
                "tags": ["func_bed"],
                "distance": 2.0,
                "affordances": [{"id": 31564, "name": "seating_Sit"}, {"id": 13099, "name": "bed_woohoo"}],
            },
            {
                "object_id": 7002,
                "name": "object_chair_01",
                "tags": ["func_chair"],
                "distance": 1.0,
                "affordances": [{"id": 31565, "name": "seating_Sit_Chair"}],
            },
        ]
    }

    woo_inters, _ = harness._gather_jev_action_candidates(
        player_text="*I lead us both to the bed, we start... woohooing immediately.*",
        scene=scene,
        decision=d_woohoo,
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    woo_ids = {int(h["id"]) for h in woo_inters}
    assert 13099 in woo_ids  # bed_woohoo
    assert any(h.get("action_type") == "walk_to_object" and h.get("_target_object_id") == 7001 for h in woo_inters)

    # Pure social turn: NO chair/bench/bed seating_Sit affordances leaked
    social_inters, _ = harness._gather_jev_action_candidates(
        player_text="*I kiss her*",
        scene=scene,
        decision=heuristic_classify("*I kiss her*"),
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    social_ids = {int(h["id"]) for h in social_inters}
    assert 31564 not in social_ids
    assert 31565 not in social_ids
    assert 28612 in social_ids  # Kiss

    # Implicit posture turn ("*I sit down*" without naming chair) STILL pulls live seating
    sit_inters, _ = harness._gather_jev_action_candidates(
        player_text="*I sit down*",
        scene=scene,
        decision=heuristic_classify("*I sit down*"),
        actor_age="YOUNGADULT",
        has_partner=True,
    )
    sit_ids = {int(h["id"]) for h in sit_inters}
    assert 31564 in sit_ids or 31565 in sit_ids


def test_format_observed_game_action_and_process_game_action(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.harness import format_observed_game_action
    from sims4_mcp.roleplay.llm_client import LLMResponse, ToolCall
    from sims4_mcp.roleplay.memory import SessionStore
    from sims4_mcp.tuning import catalog

    # 1. Resolution priority: catalog display_name -> curated baseline -> tuning humanizer
    monkeypatch.setattr(
        catalog,
        "lookup_items_by_ids",
        lambda ids, kind=None: (
            {999001: {"id": 999001, "kind": "interaction", "display_name": "Whisper Sweet Nothing"}}
            if 999001 in ids
            else {}
        ),
    )
    lbl_cat, bub_cat, ctx_cat = format_observed_game_action(
        {
            "affordance_id": 999001,
            "affordance_name": "mixer_social_Whisper_targeted_romance_alwaysOn",
            "target_sim_id": 2001,
            "target_sim_name": "Jane Doe",
            "pie_category": "Romance",
            "interaction_kind": "social_mixer",
        },
        actor_name="Alex",
    )
    assert lbl_cat == "Whisper Sweet Nothing"
    assert bub_cat == "*[In-Game] Whisper Sweet Nothing → Jane Doe*"
    assert "[Live Player Action]" in ctx_cat
    assert "(Romance)" in ctx_cat

    lbl_base, bub_base, _ = format_observed_game_action(
        {
            "affordance_id": 25864,
            "affordance_name": "mixer_social_OfferRose_targeted_romance_emotionSpeficic",
            "target_sim_id": 2001,
            "target_sim_name": "Jane Doe",
            "interaction_kind": "social_mixer",
        },
        actor_name="Alex",
    )
    assert lbl_base == "Offer Rose"
    assert bub_base == "*[In-Game] Offer Rose → Jane Doe*"

    lbl_hum, bub_hum, ctx_hum = format_observed_game_action(
        {
            "affordance_id": 777777,
            "affordance_name": "mixer_social_DeepEmbrace_targeted_romance_middleScore",
            "target_sim_id": 0,
            "target_object_name": "object_sitSofa_01",
            "target_object_tags": ["func_sofa"],
            "interaction_kind": "object_super",
        },
        actor_name="Alex",
    )
    assert lbl_hum == "Deep Embrace"
    assert bub_hum == "*[In-Game] Deep Embrace (Sofa)*"
    assert "Sofa" in ctx_hum

    # 2. Direct social targeting character skips action recognizer (no animation interruption)
    home = init_workspace(tmp_path / "st_observe")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.ui.reply_ui_mode = "hud"

    captured_sys_prompts: list[str] = []
    executed_actions: list[list[dict]] = []

    class _FakeBridge:
        def __init__(self, distance=2.0):
            self.distance = distance

        async def call_async(self, method, params=None, timeout=6.0):
            if method == "get_scene_context":
                return {
                    "ok": True,
                    "active_sim_id": 1001,
                    "lot": {"name": "Cozy Home", "venue": "Residential"},
                    "sims": [
                        {"sim_id": 1001, "name": "Alex", "mood": "Flirty", "instanced": True, "is_active": True},
                        {
                            "sim_id": 2001,
                            "name": "Jane Doe",
                            "mood": "Happy",
                            "instanced": True,
                            "is_active": False,
                            "distance_to_actor": self.distance,
                        },
                    ],
                    "nearby_objects": [
                        {"object_id": 5003, "name": "Comfy Sofa", "tags": ["func_sofa"], "distance": 1.0},
                    ],
                    "adapters": [],
                }
            if method == "execute_sim_actions":
                acts = list((params or {}).get("actions") or [])
                executed_actions.append(acts)
                return {"results": [{**a, "status": "queued"} for a in acts]}
            return {"ok": True}

    class _SpyLLM:
        def __init__(self, emit_both_actions=False):
            self.emit_both_actions = emit_both_actions
            self.tool_calls_sent = False

        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            if tools and self.emit_both_actions and not self.tool_calls_sent:
                self.tool_calls_sent = True
                return LLMResponse(
                    content="",
                    model="act-model",
                    tool_calls=[
                        ToolCall(
                            id="tc1",
                            name="execute_sim_actions",
                            arguments={
                                "actions": [
                                    {"sim_id": 1001, "affordance_id": 13998, "target_sim_id": 2001},
                                    {"sim_id": 2001, "affordance_id": 25824, "target_sim_id": 1001},
                                ]
                            },
                        )
                    ],
                )
            if not tools and not response_format:
                captured_sys_prompts.append(messages[0]["content"])
                return LLMResponse(content="*grins back* \"Well hello to you too.\"", model="dlg-model")
            return LLMResponse(content="OK", model="act-model")

    accepted_log = []

    async def _on_acc(actor_n, bub, char_n):
        accepted_log.append((actor_n, bub, char_n))

    h_direct = RoleplayHarness(cfg, _FakeBridge(distance=1.5), home=home, llm=_SpyLLM(emit_both_actions=True))
    res_dir, skip_dir = asyncio.run(
        h_direct.process_game_action(
            {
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
            target_sim_id=2001,
            suppress_game_reply=True,
            on_accepted=_on_acc,
        )
    )
    assert skip_dir == ""
    assert res_dir is not None
    assert res_dir.trigger_source == "game_action"
    assert res_dir.action_gate_skipped is True
    assert executed_actions == []  # skipped so player's live kiss animation plays uninterrupted
    assert "[Live Player Action]" in captured_sys_prompts[-1]
    assert len(accepted_log) == 1
    assert accepted_log[0][1] == "*[In-Game] Kiss → Jane Doe*"
    turns = SessionStore("default__jane_doe", home).recent_turns(5)
    assert turns[-2].content == "*[In-Game] Kiss → Jane Doe*"

    # 3. Nearby object action runs character_only_actions=True and strips player sim_id actions
    cfg.profiles["dry_run"].action_recognizer = cfg.profiles["dry_run"].action_recognizer.model_copy(
        update={"provider": "openai_fake"}
    )
    cfg.providers["openai_fake"] = cfg.providers["ollama"].model_copy()
    executed_actions.clear()
    h_obj = RoleplayHarness(cfg, _FakeBridge(distance=3.0), home=home, llm=_SpyLLM(emit_both_actions=True))
    res_obj, skip_obj = asyncio.run(
        h_obj.process_game_action(
            {
                "actor_sim_id": 1001,
                "actor_name": "Alex",
                "affordance_id": 31564,
                "affordance_name": "seating_Sit",
                "interaction_kind": "object_super",
                "is_social": False,
                "target_object_id": 5003,
                "target_object_name": "Comfy Sofa",
                "target_object_tags": ["func_sofa"],
            },
            target_sim_id=2001,
            suppress_game_reply=True,
        )
    )
    assert skip_obj == ""
    assert res_obj is not None
    assert len(executed_actions) == 1
    assert [a["sim_id"] for a in executed_actions[0]] == [2001]  # 1001 stripped!

    # 4. Proximity & scope filtering
    accepted_log.clear()
    h_far = RoleplayHarness(cfg, _FakeBridge(distance=20.0), home=home, llm=_SpyLLM())
    res_far, skip_far = asyncio.run(
        h_far.process_game_action(
            {
                "actor_sim_id": 1001,
                "affordance_id": 31564,
                "affordance_name": "seating_Sit",
                "interaction_kind": "object_super",
                "is_social": False,
                "target_object_id": 5003,
                "target_object_name": "Comfy Sofa",
            },
            target_sim_id=2001,
            on_accepted=_on_acc,
        )
    )
    assert res_far is None
    assert skip_far == "character_too_far"
    assert accepted_log == []

    cfg.ui.game_action_scope = "character_only"
    res_scope, skip_scope = asyncio.run(
        h_obj.process_game_action(
            {
                "actor_sim_id": 1001,
                "affordance_id": 31564,
                "affordance_name": "seating_Sit",
                "interaction_kind": "object_super",
                "is_social": False,
                "target_object_id": 5003,
                "target_object_name": "Comfy Sofa",
            },
            target_sim_id=2001,
        )
    )
    assert res_scope is None
    assert skip_scope == "scope_character_only"

    # Self-only (no partner in scene)
    class _SoloBridge:
        async def call_async(self, method, params=None, timeout=6.0):
            return {
                "ok": True,
                "active_sim_id": 1001,
                "lot": {"name": "Cozy Home"},
                "sims": [{"sim_id": 1001, "name": "Alex", "mood": "Fine", "instanced": True, "is_active": True}],
                "nearby_objects": [],
                "adapters": [],
            }

    h_solo = RoleplayHarness(cfg, _SoloBridge(), home=home, llm=_SpyLLM())
    res_self, skip_self = asyncio.run(
        h_solo.process_game_action(
            {"actor_sim_id": 1001, "affordance_id": 28612, "affordance_name": "Kiss"},
            target_sim_id=1001,
        )
    )
    assert res_self is None
    assert skip_self == "no_partner"


def test_dynamic_appearance_bathing_color_order_and_part_names():
    from sims4_mcp.roleplay.appearance import format_appearance_deterministic, humanize_casp_part

    # Trailing color word moves to the front
    assert humanize_casp_part(
        "top",
        {"name": "yfTop_Cardigan_Black", "display_name": "yfTop_Cardigan_Black", "meta": {}},
        14570,
    ) == "black cardigan"

    # BATHING / nude parts produce clean undressed summary instead of "wearing nude, nude"
    full_b, outfit_b = format_appearance_deterministic(
        "BATHING",
        {"hair": 100, "top": 200, "bottom": 201},
        catalog_lookup={
            100: {"name": "yfHair_Wavy_Brown", "display_name": "yfHair_Wavy_Brown", "meta": {}},
            200: {"name": "yfTop_Nude", "display_name": "yfTop_Nude", "meta": {}},
            201: {"name": "yfBottom_Nude", "display_name": "yfBottom_Nude", "meta": {}},
        },
    )
    assert "nude" not in full_b.lower()
    assert "undressed" in outfit_b.lower()

    # Engine part_names fallback when catalog misses CASP IDs
    full_p, outfit_p = format_appearance_deterministic(
        "FORMAL",
        {"hair": 9001, "full_body": 9002},
        catalog_lookup={},
        part_names={"hair": "yfHair_Updo_Black", "full_body": "yfBody_DressGown_Red"},
    )
    assert "black updo hair" in full_p
    assert "red dress gown" in outfit_p

    # Non-EVERYDAY category fallback when parts are completely missing
    _, outfit_fb = format_appearance_deterministic("SWIMWEAR", {}, catalog_lookup={})
    assert outfit_fb == "swimwear"


def test_init_workspace_starter_jane_uses_macro_and_upgrades_legacy_only(tmp_path):
    import json

    from sims4_mcp.roleplay.config import init_workspace

    # Fresh workspace uses {{char_appearance}}
    home_new = init_workspace(tmp_path / "ws_new")
    new_data = json.loads((home_new / "characters" / "jane_doe.json").read_text(encoding="utf-8"))
    assert "{{char_appearance}}" in new_data["data"]["description"]
    assert "cream cardigan" not in new_data["data"]["description"].lower()

    # Untouched legacy starter description is upgraded automatically
    legacy_home = tmp_path / "ws_legacy"
    (legacy_home / "characters").mkdir(parents=True)
    (legacy_home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "data": {
                "name": "Jane Doe",
                "description": (
                    "Jane is a warm, perceptive coffee-shop regular with long wavy dark brown hair, "
                    "hazel-green eyes, and a cozy cream cardigan over denim jeans."
                ),
            },
        }),
        encoding="utf-8",
    )
    init_workspace(legacy_home)
    upgraded = json.loads((legacy_home / "characters" / "jane_doe.json").read_text(encoding="utf-8"))
    assert "{{char_appearance}}" in upgraded["data"]["description"]

    # Custom user-edited description is preserved untouched
    custom_home = tmp_path / "ws_custom"
    (custom_home / "characters").mkdir(parents=True)
    custom_desc = "Jane wears her custom leather jacket every day."
    (custom_home / "characters" / "jane_doe.json").write_text(
        json.dumps({"spec": "chara_card_v2", "data": {"name": "Jane Doe", "description": custom_desc}}),
        encoding="utf-8",
    )
    init_workspace(custom_home)
    kept = json.loads((custom_home / "characters" / "jane_doe.json").read_text(encoding="utf-8"))
    assert kept["data"]["description"] == custom_desc


def test_router_plain_action_cues_and_actor_inference():
    from sims4_mcp.roleplay.router import heuristic_classify

    d_kiss = heuristic_classify("kiss me right now")
    assert d_kiss.needs_action is True
    assert any(c.actor == "character" and "kiss" in c.intent.lower() for c in d_kiss.action_cues)

    d_shower = heuristic_classify("take a shower")
    assert d_shower.needs_action is True
    assert any(c.actor == "character" and "shower" in c.intent.lower() for c in d_shower.action_cues)

    d_both = heuristic_classify("let's sit on the bench")
    assert d_both.needs_action is True
    assert any(c.actor == "both" for c in d_both.action_cues)

    d_self = heuristic_classify("I sit down on the sofa")
    assert d_self.needs_action is True
    assert any(c.actor == "persona" for c in d_self.action_cues)


def test_jev_distinct_live_objects_character_only_and_scene_outfits(tmp_path, monkeypatch):
    import asyncio
    import json

    from sims4_mcp.roleplay.config import init_workspace, load_config
    from sims4_mcp.roleplay.harness import RoleplayHarness
    from sims4_mcp.roleplay.llm_client import LLMResponse
    from sims4_mcp.roleplay.router import heuristic_classify
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_debug_fixes")
    cfg = load_config(home)
    cfg.active_profile = "dry_run"
    cfg.profiles["dry_run"].cheap.provider = "openrouter"
    cfg.profiles["dry_run"].cheap.model = "writer"
    cfg.profiles["dry_run"].standard.provider = "openrouter"
    cfg.profiles["dry_run"].standard.model = "writer"
    cfg.profiles["dry_run"].summarizer.provider = "dry_run"

    casp_db = {
        100: {"id": 100, "kind": "casp", "name": "yfHair_Long_Brown", "display_name": "yfHair_Long_Brown", "meta": {"colors": ["brown"]}},
        200: {"id": 200, "kind": "casp", "name": "yfBody_Sundress_Red", "display_name": "yfBody_Sundress_Red", "meta": {"colors": ["red"]}},
    }
    monkeypatch.setattr(catalog, "lookup_items_by_ids", lambda ids, kind=None: {int(i): casp_db[int(i)] for i in ids if int(i) in casp_db})

    scene = {
        "ok": True,
        "active_sim_id": 1001,
        "lot": {"name": "Park", "venue": "Park"},
        "sims": [
            {
                "sim_id": 1001,
                "name": "Nova Curious",
                "mood": "Mood_Fine",
                "posture": "Standing",
                "is_active": True,
                "instanced": True,
                "outfit_category": "EVERYDAY",
                "current_outfit_parts": {"hair": 100},
            },
            {
                "sim_id": 2001,
                "name": "Jane Doe",
                "mood": "Mood_Happy",
                "posture": "Standing",
                "is_active": False,
                "instanced": True,
                "distance_to_actor": 2.0,
                "outfit_category": "HOTWEATHER",
                "current_outfit_parts": {"hair": 100, "full_body": 200},
            },
            {
                "sim_id": 3003,
                "name": "Bob Bystander",
                "mood": "Mood_Fine",
                "posture": "Standing",
                "is_active": False,
                "instanced": True,
                "distance_to_actor": 3.0,
            },
        ],
        "nearby_objects": [
            {
                "object_id": 501,
                "name": "object_sitSofa_01",
                "tags": ["func_sofa"],
                "distance": 1.5,
                "affordances": [{"id": 31564, "name": "seating_Sit"}],
            },
            {
                "object_id": 502,
                "name": "object_sitBench_01",
                "tags": ["func_bench"],
                "distance": 2.0,
                "affordances": [{"id": 31564, "name": "seating_Sit"}],
            },
        ],
        "adapters": [],
    }

    captured_prompts = []

    class _FakeBridge:
        async def call_async(self, method, params=None, timeout=6.0):
            if method == "get_scene_context":
                return scene
            return {"ok": True}

    class _SpyLLM:
        async def chat(self, *, provider, tier, messages, tools=None, response_format=None):
            captured_prompts.append(messages[0]["content"])
            return LLMResponse(content="*Waves.* \"Hey!\"", model="writer")

    h = RoleplayHarness(cfg, _FakeBridge(), home=home, llm=_SpyLLM())

    # 1) Distinct objects sharing seating_Sit both appear in Jev candidates
    inter_cands, _ = h._gather_jev_action_candidates(
        player_text="sit on the bench or sofa",
        scene=scene,
        decision=heuristic_classify("sit on the bench or sofa"),
        has_partner=True,
        character_only=False,
    )
    sit_objs = {int(c["_target_object_id"]) for c in inter_cands if int(c["id"]) == 31564 and c.get("_target_object_id")}
    assert sit_objs == {501, 502}

    # 2) character_only suppresses solo object candidates
    solo_cands, _ = h._gather_jev_action_candidates(
        player_text="*[In-Game] Take a Shower (Shower)*",
        scene=scene,
        decision=heuristic_classify("take a shower"),
        has_partner=True,
        character_only=True,
    )
    assert all(c.get("source") != "live_scene" for c in solo_cands)

    # 3) [Current Scene] includes Jane's live outfit
    asyncio.run(h.process_turn("what are you wearing?", target_sim_id=2001, suppress_game_reply=True))
    assert any("wearing red sundress (hotweather)" in p for p in captured_prompts)

    # 4) process_game_action keeps Jane Doe when player clicks Bob Bystander with no binding
    res_bystander, skip_b = asyncio.run(
        h.process_game_action(
            {
                "actor_sim_id": 1001,
                "affordance_id": 25670,
                "affordance_name": "mixer_socials_TellJoke",
                "interaction_kind": "social_mixer",
                "is_social": True,
                "target_sim_id": 3003,
                "target_sim_name": "Bob Bystander",
            },
            suppress_game_reply=True,
        )
    )
    assert skip_b == ""
    assert res_bystander is not None
    assert res_bystander.speaker_sim_id == 2001


def test_roleplay_engine_regression_fixes(tmp_path):
    from sims4_mcp.roleplay.appearance import describe_sim_appearance
    from sims4_mcp.roleplay.config import TierModelConfig
    from sims4_mcp.roleplay.harness import _detect_outfit_request
    from sims4_mcp.roleplay.llm_client import DryRunLLMClient
    from sims4_mcp.roleplay.memory import DirectorPreset, SessionStore, format_director_block
    from sims4_mcp.roleplay.model_selector import apply_model_to_tier
    from sims4_mcp.roleplay.router import _infer_object_hint
    from sims4_mcp.roleplay.worldbook import parse_worldbook_dict

    # 1. Word-boundary object hint ignores "bed" inside "embedded"
    assert _infer_object_hint("the script is embedded in the archive") is None
    assert _infer_object_hint("lie down on the bed") == "bed"

    # 2. Passive compliment does not trigger outfit change request
    assert _detect_outfit_request("You look gorgeous wearing that dress") is None

    # 3. SessionStore.recent_turns(0) returns empty list & format_director_block handles backslashes
    home = init_workspace(tmp_path / "rp_reg")
    store = SessionStore("test_session", home)
    assert store.recent_turns(0) == []
    preset = DirectorPreset(
        name="Test",
        system_preamble="Say hi to {{char}}.",
        pacing_rules="Keep it brisk.",
        style_rules="Natural tone.",
    )
    rendered = format_director_block(preset, char_name=r"Jane \ Doe")
    assert r"Jane \ Doe" in rendered

    # 4. Appearance cache keys include sim name and skip LLM when undressed
    cfg = load_config(home)
    cfg.active_profile = "openrouter_balanced"
    cache: dict = {}
    calls = []

    class _CountingLLM:
        async def chat(self, **_kw):
            calls.append(1)
            return type("Resp", (), {"content": '{"appearance":"x","outfit":"y"}'})()

    async def _run_app():
        fp1, _a1, _o1 = await describe_sim_appearance(
            sim_name="Alice",
            outfit_category="EVERYDAY",
            parts_by_slot={"top": 123},
            part_names={"top": "yfTop_Blouse_Red"},
            config=cfg,
            llm=DryRunLLMClient(),
            cache=cache,
        )
        fp2, _a2, _o2 = await describe_sim_appearance(
            sim_name="Bob",
            outfit_category="EVERYDAY",
            parts_by_slot={"top": 123},
            part_names={"top": "yfTop_Blouse_Red"},
            config=cfg,
            llm=DryRunLLMClient(),
            cache=cache,
        )
        assert fp1 == fp2
        assert any(k.startswith("alice:") for k in cache)
        assert any(k.startswith("bob:") for k in cache)

        await describe_sim_appearance(
            sim_name="Alice",
            outfit_category="BATHING",
            parts_by_slot={"top": 123},
            part_names={"top": "yfTop_Blouse_Red"},
            config=cfg,
            llm=_CountingLLM(),
            cache={},
        )

    asyncio.run(_run_app())
    assert calls == []

    # 5. Worldbook handles uid=None, order=None, and comma-separated key strings
    wb = parse_worldbook_dict({
        "name": "TestWB",
        "entries": [{
            "uid": None,
            "order": None,
            "key": "alpha, beta",
            "keysecondary": "gamma, delta",
            "content": "Lore text",
        }],
    })
    assert len(wb.entries) == 1
    assert wb.entries[0].uid == 0
    assert wb.entries[0].order == 100
    assert wb.entries[0].keys == ["alpha", "beta"]
    assert wb.entries[0].secondary_keys == ["gamma", "delta"]

    # 6. Leaving decision model restores sensible defaults and clears reasoning_effort
    tier = TierModelConfig(
        provider="nanogpt",
        model="gpt-4o-mini",
        max_tokens=1,
        temperature=0.0,
        timeout_s=10.0,
        reasoning_effort="low",
    )
    apply_model_to_tier(
        tier,
        provider="nanogpt",
        model="gpt-4o-mini",
        tier_key="standard",
        reasoning=False,
        protocol="openai",
    )
    assert tier.max_tokens >= 64
    assert tier.temperature > 0.0
    assert tier.reasoning_effort == ""






