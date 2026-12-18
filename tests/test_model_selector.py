from __future__ import annotations

import stat

from rich.console import Console

from sims4_mcp import setup
from sims4_mcp.roleplay.config import ProviderConfig, TierModelConfig, default_config, load_config, save_config
from sims4_mcp.roleplay.model_selector import (
    ModelOption,
    apply_model_to_tier,
    fetch_nanogpt_decision_models,
    fetch_nanogpt_models,
    fetch_provider_models,
    filter_models,
    run_nanogpt_model_selector_tui,
)


def test_fetch_nanogpt_models_detailed_fallback_and_safe_parsing():
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_transport(url: str, headers: dict[str, str], _timeout: float):
        calls.append((url, headers))
        if "?detailed=true" in url:
            raise RuntimeError("400 detailed unsupported")
        return {
            "object": "list",
            "data": [
                {
                    "id": "zeta/unavailable-model",
                    "name": "Unavailable",
                    "available": False,
                },
                {
                    "id": "openai/gpt-4o-mini",
                    "name": "GPT-4o mini",
                    "owned_by": "openai",
                    "context_length": 128000,
                    "pricing": {"prompt": "0.15", "completion": "0.60", "unit": "1M"},
                    "capabilities": {"tool_calling": True, "vision": True},
                    "available": True,
                },
                {
                    "id": "anthropic/claude-3.7-sonnet",
                    "name": "Claude 3.7 Sonnet",
                    "owned_by": "anthropic",
                    "context_length": 200000,
                    "pricing": {"prompt": 3, "completion": None, "unit": "1M"},
                    "capabilities": {"tool_calling": True, "reasoning": True},
                },
                {
                    "id": "local/weird-price",
                    "name": "Weird Price",
                    "pricing": {"prompt": "free", "completion": float("nan")},
                    "capabilities": {},
                },
            ],
        }

    models = fetch_nanogpt_models(
        api_key="ng-secret-123",
        base_url="https://nano-gpt.com/api/v1/",
        transport=fake_transport,
    )

    assert len(calls) == 2
    assert calls[0][0] == "https://nano-gpt.com/api/v1/models?detailed=true"
    assert calls[1][0] == "https://nano-gpt.com/api/v1/models"
    assert calls[1][1]["Authorization"] == "Bearer ng-secret-123"
    assert calls[1][1]["x-api-key"] == "ng-secret-123"

    ids = [m.id for m in models]
    assert ids == [
        "anthropic/claude-3.7-sonnet",
        "local/weird-price",
        "openai/gpt-4o-mini",
    ]
    assert models[0].prompt_price == 3.0
    assert models[0].completion_price is None
    assert models[0].tool_calling is True
    assert models[1].prompt_price is None
    assert models[1].completion_price is None
    assert models[2].prompt_price == 0.15
    assert models[2].completion_price == 0.6


def test_filter_models_query_and_tools():
    sample = [
        ModelOption(id="deepseek/deepseek-chat-v3", name="DeepSeek V3", owned_by="deepseek", tool_calling=True),
        ModelOption(id="deepseek/deepseek-r1", name="DeepSeek R1", owned_by="deepseek", tool_calling=False),
        ModelOption(id="anthropic/claude-sonnet-4", name="Claude Sonnet 4", owned_by="anthropic", tool_calling=True),
    ]

    assert [m.id for m in filter_models(sample, "deepseek v3")] == ["deepseek/deepseek-chat-v3"]
    assert [m.id for m in filter_models(sample, "deepseek", tool_calling_only=True)] == [
        "deepseek/deepseek-chat-v3"
    ]
    assert [m.id for m in filter_models(sample, tool_calling_only=True)] == [
        "deepseek/deepseek-chat-v3",
        "anthropic/claude-sonnet-4",
    ]


def test_save_config_deep_merge_preserves_siblings(tmp_path):
    rp_home = tmp_path / "st_cfg"
    cfg = default_config()
    cfg.active_profile = "nanogpt_balanced"
    cfg.profiles["nanogpt_balanced"].router.provider = "nanogpt"
    cfg.profiles["nanogpt_balanced"].router.model = "openai/gpt-4o-mini"
    cfg.profiles["nanogpt_balanced"].action_recognizer.provider = "nanogpt"
    cfg.profiles["nanogpt_balanced"].action_recognizer.model = "deepseek/deepseek-chat-v3"
    cfg.profiles["nanogpt_balanced"].premium.provider = "nanogpt"
    cfg.profiles["nanogpt_balanced"].premium.model = "anthropic/claude-sonnet-4"

    saved_path = save_config(cfg, rp_home)
    assert saved_path == rp_home / "config.toml"

    reloaded = load_config(rp_home)
    assert reloaded.active_profile == "nanogpt_balanced"
    assert reloaded.profiles["nanogpt_balanced"].router.model == "openai/gpt-4o-mini"
    assert reloaded.profiles["nanogpt_balanced"].action_recognizer.model == "deepseek/deepseek-chat-v3"
    assert reloaded.profiles["nanogpt_balanced"].premium.model == "anthropic/claude-sonnet-4"
    # Sibling profiles & tiers remain intact via _deep_merge
    assert "openrouter_balanced" in reloaded.profiles
    assert "dry_run" in reloaded.profiles
    assert reloaded.profiles["openrouter_balanced"].standard.provider == "openrouter"
    assert reloaded.profiles["nanogpt_balanced"].cheap.provider == "nanogpt"


def test_run_nanogpt_model_selector_tui_end_to_end(tmp_path, monkeypatch):
    rp_home = tmp_path / "st_selector"
    monkeypatch.delenv("NANOGPT_API_KEY", raising=False)

    catalog = [
        ModelOption(
            id="anthropic/claude-sonnet-4",
            name="Claude Sonnet 4",
            context_length=200000,
            prompt_price=3.0,
            completion_price=15.0,
            tool_calling=True,
        ),
        ModelOption(
            id="deepseek/deepseek-chat-v3",
            name="DeepSeek V3",
            context_length=128000,
            prompt_price=0.27,
            completion_price=1.10,
            tool_calling=True,
        ),
        ModelOption(
            id="meta-llama/llama-3.3-70b-instruct",
            name="Llama 3.3 70B",
            context_length=131072,
            prompt_price=0.12,
            completion_price=0.30,
            tool_calling=False,
        ),
    ]

    # Prompt flow (6-tier menu):
    # 1. NANOGPT_API_KEY -> "ng-live-key"
    # 2. Action -> "2" (action_recognizer)
    # 3. Filter -> "!tools", then select index "2" (deepseek/deepseek-chat-v3)
    # 4. Action -> "5" (premium)
    # 5. Search -> "claude", then select index "1" (anthropic/claude-sonnet-4)
    # 6. Action -> "s" (save)
    # 7. Make active? -> "yes"
    answers = iter(["ng-live-key", "2", "!tools", "2", "5", "claude", "1", "s", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers))

    rc = run_nanogpt_model_selector_tui(
        Console(record=True),
        home=rp_home,
        fetcher=lambda **_kw: catalog,
    )
    assert rc == 0

    env_file = rp_home / ".env"
    assert env_file.is_file()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "NANOGPT_API_KEY=ng-live-key" in env_file.read_text(encoding="utf-8")

    reloaded = load_config(rp_home)
    assert reloaded.active_profile == "nanogpt_balanced"
    assert reloaded.profiles["nanogpt_balanced"].action_recognizer.provider == "nanogpt"
    assert reloaded.profiles["nanogpt_balanced"].action_recognizer.model == "deepseek/deepseek-chat-v3"
    assert reloaded.profiles["nanogpt_balanced"].premium.provider == "nanogpt"
    assert reloaded.profiles["nanogpt_balanced"].premium.model == "anthropic/claude-sonnet-4"


def test_setup_cli_models_flag(monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(
        "sims4_mcp.roleplay.model_selector.run_nanogpt_model_selector_tui",
        lambda _console: called.append("ran") or 0,
    )
    rc = setup.main(["--models"])
    assert rc == 0
    assert called == ["ran"]


def test_fetch_nanogpt_decision_models():
    calls: list[str] = []

    def fake_transport(url: str, _headers: dict[str, str], _timeout: float):
        calls.append(url)
        return {
            "object": "list",
            "data": [
                {
                    "id": "typesafe/jev-latest",
                    "name": "Jev Latest",
                    "context_length": 32768,
                    "pricing": {"prompt": 0.042, "completion": 0, "unit": "per_million_tokens"},
                    "capabilities": {"tool_calling": False},
                    "decision_input": {"available": True},
                },
                {
                    "id": "perplexity/pplx-decider-v1.2",
                    "name": "PPLX Decider v1.2",
                    "context_length": 262144,
                    "pricing": {"prompt": 0.02, "completion": 0, "unit": "per_million_tokens"},
                    "capabilities": {"tool_calling": False, "vision": True},
                    "decision_input": {"available": True},
                },
            ],
        }

    models = fetch_nanogpt_decision_models(
        api_key="ng-key",
        base_url="https://nano-gpt.com/api/v1/decisions",
        transport=fake_transport,
    )
    assert calls == ["https://nano-gpt.com/api/v1/decision-models"]
    assert [m.id for m in models] == ["perplexity/pplx-decider-v1.2", "typesafe/jev-latest"]
    assert all(m.provider == "nanogpt_decisions" for m in models)
    assert all(m.tool_calling is True for m in models)


def test_run_model_selector_nanogpt_decisions_shortcut(tmp_path, monkeypatch):
    rp_home = tmp_path / "st_jev_selector"
    monkeypatch.setenv("NANOGPT_API_KEY", "ng-existing")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    catalog = [
        ModelOption(
            id="deepseek/deepseek-chat-v3",
            name="DeepSeek V3",
            context_length=128000,
            prompt_price=0.27,
            completion_price=1.10,
            tool_calling=True,
        ),
    ]
    dec_catalog = [
        ModelOption(
            id="perplexity/pplx-decider-v1.2",
            name="PPLX Decider v1.2",
            context_length=262144,
            prompt_price=0.02,
            completion_price=0.0,
            tool_calling=True,
            provider="nanogpt_decisions",
        ),
        ModelOption(
            id="typesafe/jev-latest",
            name="Jev Latest",
            context_length=32768,
            prompt_price=0.042,
            completion_price=0.0,
            tool_calling=True,
            provider="nanogpt_decisions",
        ),
    ]

    # Prompt flow:
    # 1. Action -> "j" (Pick NanoGPT Decision model for Router + Actions)
    # 2. Filter/Select -> "2" (typesafe/jev-latest)
    # 3. Action -> "s" (save; NO TYPESAFE_API_KEY prompt needed!)
    # 4. Make active? -> "yes"
    answers = iter(["j", "2", "s", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers))

    rc = run_nanogpt_model_selector_tui(
        Console(record=True),
        home=rp_home,
        fetcher=lambda **_kw: catalog,
        decision_fetcher=lambda **_kw: dec_catalog,
    )
    assert rc == 0

    reloaded = load_config(rp_home)
    assert reloaded.providers["nanogpt_decisions"].protocol == "decisions"
    assert reloaded.providers["nanogpt_decisions"].api_key_env == "NANOGPT_API_KEY"
    assert reloaded.profiles["nanogpt_balanced"].router.provider == "nanogpt_decisions"
    assert reloaded.profiles["nanogpt_balanced"].router.model == "typesafe/jev-latest"
    assert reloaded.profiles["nanogpt_balanced"].action_recognizer.provider == "nanogpt_decisions"
    assert reloaded.profiles["nanogpt_balanced"].action_recognizer.model == "typesafe/jev-latest"


def test_run_model_selector_reasoning_model_raises_token_and_timeout_floors(tmp_path, monkeypatch):
    rp_home = tmp_path / "st_reasoning_selector"
    monkeypatch.setenv("NANOGPT_API_KEY", "ng-existing")

    catalog = [
        ModelOption(
            id="vendor/deep-thinker",
            name="Deep Thinker",
            context_length=128000,
            prompt_price=0.20,
            completion_price=0.80,
            tool_calling=False,
            reasoning=True,
        ),
    ]

    # Action "3" (cheap) -> pick "1" -> "s" (save) -> "yes" (make active)
    answers = iter(["3", "1", "s", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers))

    rc = run_nanogpt_model_selector_tui(
        Console(record=True),
        home=rp_home,
        fetcher=lambda **_kw: catalog,
        decision_fetcher=lambda **_kw: [],
    )
    assert rc == 0

    reloaded = load_config(rp_home)
    cheap_cfg = reloaded.profiles["nanogpt_balanced"].cheap
    assert cheap_cfg.model == "vendor/deep-thinker"
    assert cheap_cfg.max_tokens >= 2048
    assert cheap_cfg.timeout_s >= 60.0


def test_fetch_provider_models_openrouter_ollama_dry_run_and_decisions():
    # dry_run
    dry_opts = fetch_provider_models("dry_run", ProviderConfig(base_url="http://127.0.0.1"))
    assert len(dry_opts) == 1
    assert dry_opts[0].id == "dry-run-local"
    assert dry_opts[0].provider == "dry_run"

    # openrouter: per-token pricing (< 0.01) scaled to per-1M + supported_parameters
    seen_urls: list[str] = []

    def or_transport(url: str, headers: dict[str, str], _timeout: float):
        seen_urls.append(url)
        assert headers["Authorization"] == "Bearer or-key"
        return {
            "data": [
                {
                    "id": "anthropic/claude-3.7-sonnet",
                    "name": "Claude 3.7 Sonnet",
                    "context_length": 200000,
                    "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                    "supported_parameters": ["tools", "reasoning", "temperature"],
                },
                {
                    "id": "meta-llama/llama-3.3-70b-instruct",
                    "name": "Llama 3.3 70B",
                    "context_length": 131072,
                    "pricing": {"prompt": "0.0000002", "completion": "0.0000004"},
                    "supported_parameters": ["temperature"],
                },
            ]
        }

    or_opts = fetch_provider_models(
        "openrouter",
        ProviderConfig(base_url="https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY"),
        api_key="or-key",
        transport=or_transport,
    )
    assert seen_urls == ["https://openrouter.ai/api/v1/models"]
    assert len(or_opts) == 2
    assert or_opts[0].id == "anthropic/claude-3.7-sonnet"
    assert or_opts[0].tool_calling is True
    assert or_opts[0].reasoning is True
    assert abs((or_opts[0].prompt_price or 0) - 3.0) < 1e-6
    assert abs((or_opts[0].completion_price or 0) - 15.0) < 1e-6
    assert or_opts[0].unit == "1M"
    assert or_opts[1].tool_calling is False
    assert or_opts[1].reasoning is False
    assert abs((or_opts[1].prompt_price or 0) - 0.2) < 1e-6

    # ollama: generic OpenAI-compatible endpoint
    ollama_opts = fetch_provider_models(
        "ollama",
        ProviderConfig(base_url="http://127.0.0.1:11434/v1"),
        transport=lambda url, _h, _t: {
            "data": [{"id": "llama3.2:latest", "owned_by": "library"}]
        },
    )
    assert [m.id for m in ollama_opts] == ["llama3.2:latest"]
    assert ollama_opts[0].provider == "ollama"

    # decisions fallback on error
    dec_opts = fetch_provider_models(
        "nanogpt_decisions",
        ProviderConfig(base_url="https://nano-gpt.com/api/v1/decisions", protocol="decisions"),
        transport=lambda _u, _h, _t: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    assert dec_opts
    assert all(m.provider == "nanogpt_decisions" for m in dec_opts)


def test_apply_model_to_tier_protocols_and_reasoning_floors():
    dec_tier = TierModelConfig(provider="openrouter", model="foo", temperature=0.8, max_tokens=512, timeout_s=45.0)
    apply_model_to_tier(
        dec_tier,
        provider="nanogpt_decisions",
        model="typesafe/jev-latest",
        tier_key="action_recognizer",
        protocol="decisions",
    )
    assert dec_tier.provider == "nanogpt_decisions"
    assert dec_tier.model == "typesafe/jev-latest"
    assert dec_tier.temperature == 0.0
    assert dec_tier.max_tokens == 1
    assert 10.0 <= dec_tier.timeout_s <= 20.0

    prem_tier = TierModelConfig(provider="openrouter", model="old", temperature=0.9, max_tokens=512, timeout_s=30.0)
    apply_model_to_tier(
        prem_tier,
        provider="openrouter",
        model="deepseek/deepseek-r1",
        tier_key="premium",
        reasoning=True,
        protocol="openai",
    )
    assert prem_tier.provider == "openrouter"
    assert prem_tier.model == "deepseek/deepseek-r1"
    assert prem_tier.max_tokens >= 3072
    assert prem_tier.timeout_s >= 90.0
    assert prem_tier.reasoning_effort == "medium"

    std_tier = TierModelConfig(provider="openrouter", model="old", temperature=0.8, max_tokens=512, timeout_s=30.0)
    apply_model_to_tier(
        std_tier,
        provider="openrouter",
        model="vendor/custom-think",
        tier_key="standard",
        reasoning=True,
        protocol="openai",
    )
    assert std_tier.max_tokens >= 2400
    assert std_tier.timeout_s >= 75.0
    assert std_tier.reasoning_effort == "low"
