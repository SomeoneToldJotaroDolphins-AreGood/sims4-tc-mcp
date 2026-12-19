"""Tests for NanoGPT native Decisions API & TypeSafe System One router + parallel actions."""

from __future__ import annotations

import asyncio

from sims4_mcp.live_bridge.mock_bridge import MockWorldState
from sims4_mcp.live_bridge.session_client import BridgeRPCClient
from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig, init_workspace, load_config
from sims4_mcp.roleplay.harness import RoleplayHarness
from sims4_mcp.roleplay.llm_client import LLMResponse
from sims4_mcp.roleplay.systemone import SystemOneClient


def test_nanogpt_decisions_and_systemone_request_parsing(monkeypatch):
    monkeypatch.setenv("NANOGPT_API_KEY", "ng-live-test")
    monkeypatch.setenv("TYPESAFE_API_KEY", "jv-live-test")
    seen: list[dict] = []

    def fake_transport(url, headers, body, timeout_s):
        seen.append({"url": url, "headers": headers, "body": body, "timeout_s": timeout_s})
        return {
            "model": body["model"],
            "answers": {
                "recommended_tier": {
                    "type": "choice",
                    "choice": "premium",
                    "probabilities": {"cheap": 0.05, "standard": 0.15, "premium": 0.80},
                    "confidence": 0.80,
                },
                "needs_action": {"type": "noul", "noul": 0.94},
                "emotional_intensity": {"type": "score", "score": 2.75},
                "declined_check": {"type": "refusal"},
            },
            "usage": {"input_tokens": 180, "output_tokens": 0},
        }

    client = SystemOneClient(transport=fake_transport)
    resp = asyncio.run(
        client.decide(
            provider=ProviderConfig(
                base_url="https://nano-gpt.com/api/v1",
                api_key_env="NANOGPT_API_KEY",
                protocol="decisions",
            ),
            tier=TierModelConfig(provider="nanogpt_decisions", model="typesafe/jev-latest", timeout_s=12.0),
            state={"player_input": "*kisses her cheek*"},
            questions={"needs_action": {"type": "noul", "instructions": "Action?"}},
        )
    )

    assert seen[0]["url"] == "https://nano-gpt.com/api/v1/decisions"
    assert seen[0]["headers"]["Authorization"] == "Bearer ng-live-test"
    assert seen[0]["body"]["model"] == "typesafe/jev-latest"
    assert resp.answers["recommended_tier"].choice == "premium"
    assert resp.answers["needs_action"].noul == 0.94
    assert resp.answers["emotional_intensity"].score == 2.75
    assert resp.answers["declined_check"].type == "refusal"
    assert resp.answers["declined_check"].choice is None
    assert resp.usage == {"prompt_tokens": 180, "completion_tokens": 0}

    # vllm-sr/* string-state compatibility + direct TypeSafe System One compatibility
    asyncio.run(
        client.decide(
            provider=ProviderConfig(
                base_url="https://api.typesafe.ai/v1/",
                api_key_env="TYPESAFE_API_KEY",
                protocol="systemone",
            ),
            tier=TierModelConfig(provider="typesafe", model="vllm-sr/decision-medium", timeout_s=12.0),
            state={"player_input": "hello"},
            questions={"needs_action": {"type": "noul"}},
        )
    )
    assert seen[1]["url"] == "https://api.typesafe.ai/v1/systemone"
    assert seen[1]["headers"]["Authorization"] == "Bearer jv-live-test"
    assert isinstance(seen[1]["body"]["state"], str)


def test_jev_router_and_parallel_choice_action_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("NANOGPT_API_KEY", "ng-test-key")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    home = init_workspace(tmp_path / "st_jev_parallel")
    cfg = load_config(home)
    cfg.active_profile = "nanogpt_jev"
    cfg.profiles["nanogpt_jev"].standard.model = "dialogue-prose-model"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    class BarrierCoordination:
        def __init__(self) -> None:
            self.in_flight = 0
            self.max_in_flight = 0
            self.barrier = asyncio.Barrier(2)
            self.sys_calls: list[dict] = []
            self.llm_calls: list[dict] = []

    coord = BarrierCoordination()

    async def sys_decide(*, provider, tier, state, questions):
        coord.sys_calls.append({
            "url": provider.base_url,
            "api_key_env": provider.api_key_env,
            "protocol": provider.protocol,
            "model": tier.model,
            "questions": questions,
        })
        assert provider.api_key_env == "NANOGPT_API_KEY"
        assert provider.protocol == "decisions"
        assert provider.base_url == "https://nano-gpt.com/api/v1/decisions"

        # Distinguish Router call vs parallel Action Selection call
        if "recommended_tier" in questions:
            from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse

            return SystemOneResponse(
                model="typesafe/jev-latest",
                provider="nanogpt_decisions",
                answers={
                    "interaction_type": SystemOneAnswer(type="choice", choice="physical_scene"),
                    "recommended_tier": SystemOneAnswer(type="choice", choice="standard"),
                    "needs_action": SystemOneAnswer(type="noul", noul=0.96),
                    "needs_state_mutation": SystemOneAnswer(type="noul", noul=0.89),
                    "emotional_intensity": SystemOneAnswer(type="score", score=2.4),
                },
                usage={"prompt_tokens": 100, "completion_tokens": 0},
            )

        # Choice count must never exceed 26 (25 candidates + "none") so vllm-sr & all decision models work.
        assert len(questions["persona_action"]["criteria"]) <= 26
        assert len(questions["character_action"]["criteria"]) <= 26

        # Action Selector call runs in parallel with Dialogue Writer
        coord.in_flight += 1
        coord.max_in_flight = max(coord.max_in_flight, coord.in_flight)
        try:
            await asyncio.wait_for(coord.barrier.wait(), timeout=2.0)
        finally:
            coord.in_flight -= 1

        assert "id_13328" in questions["persona_action"]["criteria"]
        assert "id_25824" in questions["character_action"]["criteria"]
        assert "id_12488" in questions["character_buff"]["criteria"]
        from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse

        return SystemOneResponse(
            model="typesafe/jev-latest",
            provider="nanogpt_decisions",
            answers={
                "persona_action": SystemOneAnswer(type="choice", choice="id_13328"),
                "character_action": SystemOneAnswer(type="choice", choice="id_25824"),
                "character_buff": SystemOneAnswer(type="choice", choice="id_12488"),
                "friendship_delta": SystemOneAnswer(type="choice", choice="up_small"),
                "romance_delta": SystemOneAnswer(type="choice", choice="up_small"),
            },
            usage={"prompt_tokens": 220, "completion_tokens": 0},
        )

    class ParallelDialogueLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            coord.llm_calls.append({"model": tier.model, "tools": tools})
            coord.in_flight += 1
            coord.max_in_flight = max(coord.max_in_flight, coord.in_flight)
            try:
                await asyncio.wait_for(coord.barrier.wait(), timeout=2.0)
            finally:
                coord.in_flight -= 1
            return LLMResponse(
                content='*smiles across the counter* "That water looks refreshing."',
                model=tier.model,
                provider=tier.provider,
                usage={"prompt_tokens": 80, "completion_tokens": 18},
            )

    sys_client = SystemOneClient()
    sys_client.decide = sys_decide  # type: ignore[method-assign]

    harness = RoleplayHarness(
        cfg,
        bridge,
        home=home,
        llm=ParallelDialogueLLM(),
        systemone=sys_client,
    )
    res = asyncio.run(harness.process_turn('*drinks water and grins* "Hey Jane!"', suppress_game_reply=True))

    assert coord.max_in_flight == 2
    assert len(coord.sys_calls) == 2
    assert len(coord.llm_calls) == 1
    assert coord.llm_calls[0]["tools"] is None
    assert res.router_decision.interaction_type == "physical_scene"
    assert res.router_decision.needs_action is True
    assert res.router_decision.emotional_intensity == 2.4
    assert res.model_used == "dialogue-prose-model"
    assert res.action_model_used == "typesafe/jev-latest"
    assert res.action_provider_used == "nanogpt_decisions"
    assert res.action_error == ""
    assert any(a.get("target_object") == "Water Glass" for a in res.actions_dispatched)
    assert world.sims[2001].friendship == 38  # 35 + 3 (up_small)
    assert world.sims[2001].romance == 14     # 10 + 4 (up_small)
    assert 12488 in world.sims[2001].buffs
    assert res.usage == {"prompt_tokens": 300, "completion_tokens": 18}


def test_jev_action_gate_skips_action_call_on_pure_banter(tmp_path):
    from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse

    home = init_workspace(tmp_path / "st_jev_gate")
    cfg = load_config(home)
    cfg.active_profile = "nanogpt_jev"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    sys_calls: list[dict] = []

    async def sys_decide(*, provider, tier, state, questions):
        sys_calls.append({"questions": questions})
        return SystemOneResponse(
            model="typesafe/jev-latest",
            provider="nanogpt_decisions",
            answers={
                "interaction_type": SystemOneAnswer(type="choice", choice="casual_banter"),
                "recommended_tier": SystemOneAnswer(type="choice", choice="cheap"),
                "needs_action": SystemOneAnswer(type="noul", noul=0.05),
                "needs_state_mutation": SystemOneAnswer(type="noul", noul=0.04),
                "emotional_intensity": SystemOneAnswer(type="score", score=0.2),
            },
        )

    class CheapDialogueLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            return LLMResponse(
                content='"Not bad! Just enjoying the afternoon."',
                model=tier.model,
                provider=tier.provider,
                usage={"prompt_tokens": 25, "completion_tokens": 10},
            )

    sys_client = SystemOneClient()
    sys_client.decide = sys_decide  # type: ignore[method-assign]

    harness = RoleplayHarness(cfg, bridge, home=home, llm=CheapDialogueLLM(), systemone=sys_client)
    res = asyncio.run(harness.process_turn("How is your afternoon going?", suppress_game_reply=True))

    # Only the router Decisions call runs; action selection is cleanly gated out.
    assert len(sys_calls) == 1
    assert res.router_decision.interaction_type == "casual_banter"
    assert res.router_decision.needs_action is False
    assert res.actions_dispatched == []
    assert res.mutations_applied == []
    assert res.action_error == ""
    assert res.reply_text == '"Not bad! Just enjoying the afternoon."'


def test_jev_action_selector_error_isolated_from_dialogue(tmp_path):
    from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse

    home = init_workspace(tmp_path / "st_jev_err")
    cfg = load_config(home)
    cfg.active_profile = "nanogpt_jev"
    cfg.profiles["nanogpt_jev"].standard.model = "dialogue-prose-model"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    async def sys_decide(*, provider, tier, state, questions):
        if "recommended_tier" in questions:
            return SystemOneResponse(
                model="typesafe/jev-latest",
                provider="nanogpt_decisions",
                answers={
                    "interaction_type": SystemOneAnswer(type="choice", choice="physical_scene"),
                    "recommended_tier": SystemOneAnswer(type="choice", choice="standard"),
                    "needs_action": SystemOneAnswer(type="noul", noul=0.90),
                    "needs_state_mutation": SystemOneAnswer(type="noul", noul=0.10),
                },
            )
        raise RuntimeError("Decisions HTTP 503: upstream busy")

    class DialogueLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            return LLMResponse(content="Dialogue stays rock-solid.", model=tier.model, provider=tier.provider)

    sys_client = SystemOneClient()
    sys_client.decide = sys_decide  # type: ignore[method-assign]

    harness = RoleplayHarness(cfg, bridge, home=home, llm=DialogueLLM(), systemone=sys_client)
    res = asyncio.run(harness.process_turn("*waves*", suppress_game_reply=True))

    assert res.reply_text == "Dialogue stays rock-solid."
    assert res.model_used == "dialogue-prose-model"
    assert res.action_model_used == "typesafe/jev-latest"
    assert "RuntimeError: Decisions HTTP 503" in res.action_error
    assert res.actions_dispatched == []


def test_jev_dispatches_mood_for_both_persona_and_character(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse
    from sims4_mcp.tuning import catalog

    home = init_workspace(tmp_path / "st_jev_both_moods")
    cfg = load_config(home)
    cfg.active_profile = "nanogpt_jev"

    world = MockWorldState()
    bridge = BridgeRPCClient()
    bridge.bind_local_handler(world.handle_rpc)

    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 5000})
    monkeypatch.setattr(catalog, "search_catalog", lambda *_a, **_kw: {"count": 0, "results": []})

    seen_questions: list[dict] = []

    async def sys_decide(*, provider, tier, state, questions):
        seen_questions.append(questions)
        if "recommended_tier" in questions:
            return SystemOneResponse(
                model="typesafe/jev-latest",
                provider="nanogpt_decisions",
                answers={
                    "interaction_type": SystemOneAnswer(type="choice", choice="physical_scene"),
                    "recommended_tier": SystemOneAnswer(type="choice", choice="standard"),
                    "needs_action": SystemOneAnswer(type="noul", noul=0.92),
                    "needs_state_mutation": SystemOneAnswer(type="noul", noul=0.95),
                    "emotional_intensity": SystemOneAnswer(type="score", score=2.2),
                },
            )
        assert "persona_buff" in questions
        assert "character_buff" in questions
        return SystemOneResponse(
            model="typesafe/jev-latest",
            provider="nanogpt_decisions",
            answers={
                "persona_action": SystemOneAnswer(type="choice", choice="id_26162"),
                "character_action": SystemOneAnswer(type="choice", choice="none"),
                "persona_buff": SystemOneAnswer(type="choice", choice="id_10658"),
                "character_buff": SystemOneAnswer(type="choice", choice="id_10658"),
                "friendship_delta": SystemOneAnswer(type="choice", choice="up_small"),
                "romance_delta": SystemOneAnswer(type="choice", choice="up_small"),
            },
        )

    class DialogueLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            return LLMResponse(content="*blushes softly*", model=tier.model, provider=tier.provider)

    sys_client = SystemOneClient()
    sys_client.decide = sys_decide  # type: ignore[method-assign]

    harness = RoleplayHarness(cfg, bridge, home=home, llm=DialogueLLM(), systemone=sys_client)
    res = asyncio.run(harness.process_turn("*winks and leans close* You look gorgeous", suppress_game_reply=True))

    assert world.sims[1001].mood == "Flirty"
    assert world.sims[2001].mood == "Flirty"
    assert 10658 in world.sims[1001].buffs
    assert 10658 in world.sims[2001].buffs
    assert len(res.mutations_applied) == 2

    # When Jev leaves persona_buff='none' on a romantic turn (r_val >= 4), Persona still turns Flirty
    world.sims[1001].mood = "Fine"
    world.sims[2001].mood = "Fine"

    async def sys_decide_mirror(*, provider, tier, state, questions):
        if "recommended_tier" in questions:
            return SystemOneResponse(
                model="typesafe/jev-latest",
                provider="nanogpt_decisions",
                answers={
                    "interaction_type": SystemOneAnswer(type="choice", choice="physical_scene"),
                    "recommended_tier": SystemOneAnswer(type="choice", choice="standard"),
                    "needs_action": SystemOneAnswer(type="noul", noul=0.80),
                    "needs_state_mutation": SystemOneAnswer(type="noul", noul=0.90),
                    "emotional_intensity": SystemOneAnswer(type="score", score=2.0),
                },
            )
        return SystemOneResponse(
            model="typesafe/jev-latest",
            provider="nanogpt_decisions",
            answers={
                "persona_action": SystemOneAnswer(type="choice", choice="none"),
                "character_action": SystemOneAnswer(type="choice", choice="none"),
                "persona_buff": SystemOneAnswer(type="choice", choice="none"),
                "character_buff": SystemOneAnswer(type="choice", choice="id_10658"),
                "friendship_delta": SystemOneAnswer(type="choice", choice="none"),
                "romance_delta": SystemOneAnswer(type="choice", choice="up_small"),
            },
        )

    sys_client.decide = sys_decide_mirror  # type: ignore[method-assign]
    asyncio.run(harness.process_turn("*smiles playfully* Kiss me?", suppress_game_reply=True))
    assert world.sims[1001].mood == "Flirty"
    assert world.sims[2001].mood == "Flirty"


def test_jev_router_extracts_plain_text_kiss_cue():
    from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig
    from sims4_mcp.roleplay.router import _classify_with_systemone
    from sims4_mcp.roleplay.systemone import SystemOneAnswer, SystemOneResponse

    class _FakeSysOne:
        async def decide(self, *, provider, tier, state, questions):
            return SystemOneResponse(
                model="typesafe/jev-latest",
                provider="nanogpt_decisions",
                answers={
                    "interaction_type": SystemOneAnswer(type="choice", choice="physical_scene"),
                    "recommended_tier": SystemOneAnswer(type="choice", choice="standard"),
                    "needs_action": SystemOneAnswer(type="noul", noul=0.4),
                    "needs_state_mutation": SystemOneAnswer(type="noul", noul=0.7),
                    "emotional_intensity": SystemOneAnswer(type="score", score=2.2),
                },
            )

    decision = asyncio.run(
        _classify_with_systemone(
            "I try to kiss her softly",
            {"lot": {"name": "Park"}, "sims": [], "nearby_objects": [], "adapters": []},
            ProviderConfig(base_url="https://nano-gpt.com/api/v1", protocol="decisions"),
            TierModelConfig(provider="nanogpt_decisions", model="typesafe/jev-latest"),
            _FakeSysOne(),  # type: ignore[arg-type]
        )
    )
    assert decision.needs_action is True
    assert len(decision.action_cues) == 1
    assert decision.action_cues[0].intent.lower() == "kiss"
