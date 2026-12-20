"""File-backed configuration and workspace initialization for Sims 4-ST."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

DEFAULT_HOME = Path.home() / ".config" / "sims4-st"


class ProviderConfig(BaseModel):
    base_url: str
    api_key_env: str = ""
    protocol: Literal["openai", "decisions", "systemone"] = "openai"
    default_headers: dict[str, str] = Field(default_factory=dict)


class TierModelConfig(BaseModel):
    provider: str = "dry_run"
    model: str = "dry-run-local"
    temperature: float = 0.7
    max_tokens: int = 512
    timeout_s: float = 45.0
    top_p: float | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    reasoning_effort: str = ""


class RoutingProfileConfig(BaseModel):
    router: TierModelConfig = Field(default_factory=TierModelConfig)
    action_recognizer: TierModelConfig = Field(default_factory=TierModelConfig)
    cheap: TierModelConfig = Field(default_factory=TierModelConfig)
    standard: TierModelConfig = Field(default_factory=TierModelConfig)
    premium: TierModelConfig = Field(default_factory=TierModelConfig)
    summarizer: TierModelConfig = Field(default_factory=TierModelConfig)


class UIConfig(BaseModel):
    reply_ui_mode: Literal["hud", "notification", "modal"] = "notification"
    reply_delay_ms: int = 1500
    max_notification_chars: int = 420
    allow_temp_props: bool = True
    react_to_game_actions: bool = True
    game_action_scope: Literal["all_nearby", "character_only"] = "all_nearby"
    game_action_cooldown_s: float = 4.0


class BridgeConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 45792
    control_port: int = 45793
    token: str = ""


class MemoryConfig(BaseModel):
    history_window: int = 14
    summarize_every: int = 8
    worldbook_token_budget: int = 600


class RoleplayConfig(BaseModel):
    active_profile: str = "openrouter_balanced"
    active_persona: str = "default"
    sync_persona_with_active_sim: bool = True
    active_character: str = "jane_doe"
    active_worldbooks: list[str] = Field(default_factory=lambda: ["willow_creek"])
    director_preset: str = "marinara_director"
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    profiles: dict[str, RoutingProfileConfig] = Field(default_factory=dict)
    ui: UIConfig = Field(default_factory=UIConfig)
    bridge: BridgeConfig = Field(default_factory=BridgeConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)

    def current_profile(self) -> RoutingProfileConfig:
        if self.active_profile in self.profiles:
            return self.profiles[self.active_profile]
        return default_config().profiles["dry_run"]


def default_config() -> RoleplayConfig:
    return RoleplayConfig(
        active_profile="openrouter_balanced",
        providers={
            "openrouter": ProviderConfig(
                base_url="https://openrouter.ai/api/v1",
                api_key_env="OPENROUTER_API_KEY",
                default_headers={
                    "HTTP-Referer": "https://github.com/SomeoneToldJotaroDolphins-AreGood/sims4-tc-mcp",
                    "X-Title": "Sims 4-ST",
                },
            ),
            "nanogpt": ProviderConfig(
                base_url="https://nano-gpt.com/api/v1",
                api_key_env="NANOGPT_API_KEY",
            ),
            "nanogpt_decisions": ProviderConfig(
                base_url="https://nano-gpt.com/api/v1/decisions",
                api_key_env="NANOGPT_API_KEY",
                protocol="decisions",
            ),
            "typesafe": ProviderConfig(
                base_url="https://api.typesafe.ai/v1",
                api_key_env="TYPESAFE_API_KEY",
                protocol="systemone",
            ),
            "ollama": ProviderConfig(
                base_url="http://127.0.0.1:11434/v1",
                api_key_env="",
            ),
            "dry_run": ProviderConfig(
                base_url="http://127.0.0.1",
                api_key_env="",
            ),
        },
        profiles={
            "openrouter_balanced": RoutingProfileConfig(
                router=TierModelConfig(
                    provider="openrouter",
                    model="google/gemini-2.0-flash-lite-001",
                    temperature=0.0,
                    max_tokens=256,
                    timeout_s=20.0,
                ),
                action_recognizer=TierModelConfig(
                    provider="openrouter",
                    model="google/gemini-2.0-flash-001",
                    temperature=0.0,
                    max_tokens=512,
                    timeout_s=25.0,
                ),
                cheap=TierModelConfig(
                    provider="openrouter",
                    model="google/gemini-2.0-flash-001",
                    temperature=0.85,
                    top_p=0.95,
                    presence_penalty=0.15,
                    frequency_penalty=0.1,
                    max_tokens=1024,
                    timeout_s=60.0,
                ),
                standard=TierModelConfig(
                    provider="openrouter",
                    model="deepseek/deepseek-chat-v3-0324",
                    temperature=0.9,
                    top_p=0.95,
                    presence_penalty=0.2,
                    frequency_penalty=0.1,
                    max_tokens=1536,
                    timeout_s=60.0,
                ),
                premium=TierModelConfig(
                    provider="openrouter",
                    model="anthropic/claude-3.7-sonnet",
                    temperature=0.95,
                    top_p=0.95,
                    presence_penalty=0.2,
                    frequency_penalty=0.1,
                    max_tokens=2048,
                    timeout_s=75.0,
                ),
                summarizer=TierModelConfig(
                    provider="openrouter",
                    model="google/gemini-2.0-flash-lite-001",
                    temperature=0.2,
                    top_p=0.9,
                    max_tokens=512,
                    timeout_s=45.0,
                ),
            ),
            "nanogpt_balanced": RoutingProfileConfig(
                router=TierModelConfig(
                    provider="nanogpt",
                    model="gpt-4o-mini",
                    temperature=0.0,
                    max_tokens=256,
                    timeout_s=20.0,
                ),
                action_recognizer=TierModelConfig(
                    provider="nanogpt",
                    model="gpt-4o-mini",
                    temperature=0.0,
                    max_tokens=512,
                    timeout_s=25.0,
                ),
                cheap=TierModelConfig(
                    provider="nanogpt",
                    model="gpt-4o-mini",
                    temperature=0.85,
                    top_p=0.95,
                    presence_penalty=0.15,
                    frequency_penalty=0.1,
                    max_tokens=1024,
                    timeout_s=60.0,
                ),
                standard=TierModelConfig(
                    provider="nanogpt",
                    model="deepseek-chat",
                    temperature=0.9,
                    top_p=0.95,
                    presence_penalty=0.2,
                    frequency_penalty=0.1,
                    max_tokens=1536,
                    timeout_s=60.0,
                ),
                premium=TierModelConfig(
                    provider="nanogpt",
                    model="claude-3-7-sonnet-20250219",
                    temperature=0.95,
                    top_p=0.95,
                    presence_penalty=0.2,
                    frequency_penalty=0.1,
                    max_tokens=2048,
                    timeout_s=75.0,
                ),
                summarizer=TierModelConfig(
                    provider="nanogpt",
                    model="gpt-4o-mini",
                    temperature=0.2,
                    top_p=0.9,
                    max_tokens=512,
                    timeout_s=45.0,
                ),
            ),
            "nanogpt_jev": RoutingProfileConfig(
                router=TierModelConfig(
                    provider="nanogpt_decisions",
                    model="typesafe/jev-latest",
                    temperature=0.0,
                    max_tokens=1,
                    timeout_s=15.0,
                ),
                action_recognizer=TierModelConfig(
                    provider="nanogpt_decisions",
                    model="typesafe/jev-latest",
                    temperature=0.0,
                    max_tokens=1,
                    timeout_s=15.0,
                ),
                cheap=TierModelConfig(
                    provider="nanogpt",
                    model="gpt-4o-mini",
                    temperature=0.85,
                    top_p=0.95,
                    presence_penalty=0.15,
                    frequency_penalty=0.1,
                    max_tokens=1024,
                    timeout_s=60.0,
                ),
                standard=TierModelConfig(
                    provider="nanogpt",
                    model="deepseek-chat",
                    temperature=0.9,
                    top_p=0.95,
                    presence_penalty=0.2,
                    frequency_penalty=0.1,
                    max_tokens=1536,
                    timeout_s=60.0,
                ),
                premium=TierModelConfig(
                    provider="nanogpt",
                    model="claude-3-7-sonnet-20250219",
                    temperature=0.95,
                    top_p=0.95,
                    presence_penalty=0.2,
                    frequency_penalty=0.1,
                    max_tokens=2048,
                    timeout_s=75.0,
                ),
                summarizer=TierModelConfig(
                    provider="nanogpt",
                    model="gpt-4o-mini",
                    temperature=0.2,
                    top_p=0.9,
                    max_tokens=512,
                    timeout_s=45.0,
                ),
            ),
            "dry_run": RoutingProfileConfig(),
        },
    )


def resolve_home(home: Path | str | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser().resolve()
    env = os.environ.get("SIMS4_ST_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return DEFAULT_HOME


def load_env_file(home: Path | str | None = None, *, override: bool = False) -> dict[str, str]:
    """Load KEY=VALUE pairs from ``<home>/.env`` into ``os.environ``."""
    env_path = resolve_home(home) / ".env"
    parsed: dict[str, str] = {}
    if not env_path.is_file():
        return parsed
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        parsed[key] = val
        if override or not os.environ.get(key, "").strip():
            os.environ[key] = val
    return parsed


def save_env_var(key: str, value: str, home: Path | str | None = None) -> Path:
    """Persist ``key=value`` in ``<home>/.env`` with ``0o600`` permissions."""
    root = resolve_home(home)
    root.mkdir(parents=True, exist_ok=True)
    env_path = root / ".env"
    entries: dict[str, str] = {}
    if env_path.is_file():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                entries[k] = v
    cleaned = value.strip()
    entries[key.strip()] = cleaned
    lines = [f"{k}={v}\n" for k, v in entries.items()]
    env_path.write_text("".join(lines), encoding="utf-8")
    os.chmod(env_path, 0o600)
    os.environ[key.strip()] = cleaned
    return env_path


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge TOML overrides into defaults without dropping sibling keys."""
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _toml_key(key: str) -> str:
    if key and all(ch.isalnum() or ch in ("_", "-") for ch in key):
        return key
    return json.dumps(key)


def _toml_value(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(item) for item in val) + "]"
    if isinstance(val, dict):
        pairs = [f"{json.dumps(str(k))} = {_toml_value(v)}" for k, v in val.items()]
        return "{ " + ", ".join(pairs) + " }"
    return json.dumps("" if val is None else str(val))


def dump_config_toml(cfg: RoleplayConfig) -> str:
    """Serialize a RoleplayConfig to valid TOML verified against tomllib."""
    lines: list[str] = [
        "# Sims 4-ST Headless Configuration (no web UI)",
        f"active_profile = {_toml_value(cfg.active_profile)}",
        f"active_persona = {_toml_value(cfg.active_persona)}",
        f"sync_persona_with_active_sim = {_toml_value(cfg.sync_persona_with_active_sim)}",
        f"active_character = {_toml_value(cfg.active_character)}",
        f"active_worldbooks = {_toml_value(cfg.active_worldbooks)}",
        f"director_preset = {_toml_value(cfg.director_preset)}",
        "",
        "[ui]",
        f"reply_ui_mode = {_toml_value(cfg.ui.reply_ui_mode)}",
        f"reply_delay_ms = {_toml_value(cfg.ui.reply_delay_ms)}",
        f"max_notification_chars = {_toml_value(cfg.ui.max_notification_chars)}",
        f"allow_temp_props = {_toml_value(cfg.ui.allow_temp_props)}",
        f"react_to_game_actions = {_toml_value(cfg.ui.react_to_game_actions)}",
        f"game_action_scope = {_toml_value(cfg.ui.game_action_scope)}",
        f"game_action_cooldown_s = {_toml_value(cfg.ui.game_action_cooldown_s)}",
        "",
        "[bridge]",
        f"host = {_toml_value(cfg.bridge.host)}",
        f"port = {_toml_value(cfg.bridge.port)}",
        f"control_port = {_toml_value(cfg.bridge.control_port)}",
        f"token = {_toml_value(cfg.bridge.token)}",
        "",
        "[memory]",
        f"history_window = {_toml_value(cfg.memory.history_window)}",
        f"summarize_every = {_toml_value(cfg.memory.summarize_every)}",
        f"worldbook_token_budget = {_toml_value(cfg.memory.worldbook_token_budget)}",
    ]

    for prov_name, prov in cfg.providers.items():
        lines.extend([
            "",
            f"[providers.{_toml_key(prov_name)}]",
            f"base_url = {_toml_value(prov.base_url)}",
            f"api_key_env = {_toml_value(prov.api_key_env)}",
        ])
        if prov.protocol != "openai":
            lines.append(f"protocol = {_toml_value(prov.protocol)}")
        if prov.default_headers:
            lines.append(f"default_headers = {_toml_value(prov.default_headers)}")

    for prof_name, prof in cfg.profiles.items():
        for tier in ("router", "action_recognizer", "cheap", "standard", "premium", "summarizer"):
            tc: TierModelConfig = getattr(prof, tier)
            lines.extend([
                "",
                f"[profiles.{_toml_key(prof_name)}.{_toml_key(tier)}]",
                f"provider = {_toml_value(tc.provider)}",
                f"model = {_toml_value(tc.model)}",
                f"temperature = {_toml_value(tc.temperature)}",
                f"max_tokens = {_toml_value(tc.max_tokens)}",
                f"timeout_s = {_toml_value(tc.timeout_s)}",
            ])
            if tc.top_p is not None:
                lines.append(f"top_p = {_toml_value(tc.top_p)}")
            if tc.presence_penalty is not None:
                lines.append(f"presence_penalty = {_toml_value(tc.presence_penalty)}")
            if tc.frequency_penalty is not None:
                lines.append(f"frequency_penalty = {_toml_value(tc.frequency_penalty)}")
            if tc.reasoning_effort:
                lines.append(f"reasoning_effort = {_toml_value(tc.reasoning_effort)}")

    return "\n".join(lines) + "\n"


def load_config(home: Path | str | None = None) -> RoleplayConfig:
    root = resolve_home(home)
    cfg_path = root / "config.toml"
    if not cfg_path.is_file():
        return default_config()
    raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    base = _deep_merge(default_config().model_dump(), raw)
    return RoleplayConfig.model_validate(base)


def save_config(cfg: RoleplayConfig, home: Path | str | None = None) -> Path:
    """Persist RoleplayConfig cleanly to config.toml inside the sims4-st workspace."""
    root = init_workspace(home)
    cfg_path = root / "config.toml"
    content = dump_config_toml(cfg)
    tomllib.loads(content)
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


_STARTER_CONFIG_TOML = """# Sims 4-ST Headless Configuration (no web UI)
active_profile = "openrouter_balanced"
active_persona = "default"
sync_persona_with_active_sim = true
active_character = "jane_doe"
active_worldbooks = ["willow_creek"]
director_preset = "marinara_director"

[ui]
# "notification" keeps animations unpaused with a quick Reply button;
# "modal" opens a focused UiDialogOkCancel reading box.
reply_ui_mode = "notification"
reply_delay_ms = 1500
max_notification_chars = 420
allow_temp_props = true
react_to_game_actions = true
game_action_scope = "all_nearby"
game_action_cooldown_s = 4.0

[bridge]
host = "127.0.0.1"
port = 45792
control_port = 45793
token = ""

[memory]
history_window = 14
summarize_every = 8
worldbook_token_budget = 600

[providers.openrouter]
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OPENROUTER_API_KEY"
default_headers = { "HTTP-Referer" = "https://github.com/SomeoneToldJotaroDolphins-AreGood/sims4-tc-mcp", "X-Title" = "Sims 4-ST" }

[providers.nanogpt]
base_url = "https://nano-gpt.com/api/v1"
api_key_env = "NANOGPT_API_KEY"

[providers.ollama]
base_url = "http://127.0.0.1:11434/v1"
api_key_env = ""
"""

_STARTER_PERSONA_TOML = """name = "Alex"
description = "An observant newcomer settling into Willow Creek, curious about the neighbors and quick with a warm smile."
traits = ["Outgoing", "Good"]
sim_id = 1001
"""

_LEGACY_STARTER_JANE_DESCRIPTIONS = (
    "Jane is a warm, perceptive coffee-shop regular with long wavy dark brown hair, hazel-green eyes, and a cozy cream cardigan over denim jeans.",
)

_STARTER_CHARACTER_JSON = {
    "spec": "chara_card_v2",
    "spec_version": "2.0",
    "data": {
        "name": "Jane Doe",
        "description": "Jane is a warm, perceptive coffee-shop regular. Current appearance: {{char_appearance}}.",
        "personality": "Cheerful, witty, slightly romantic when comfortable, deeply attentive to small gestures.",
        "scenario": "A relaxed afternoon in Willow Creek.",
        "first_mes": "Hey there — I thought I saw you walk in. Grab a seat if you want some company.",
        "mes_example": "<START>\n{{user}}: *offers a warm smile*\n{{char}}: *tilts her head with a soft grin* \"Long day, or are you always this cheerful?\"",
        "system_prompt": "",
        "post_history_instructions": "Respond naturally in-character. Keep dialogue vivid and grounded in the immediate room.",
        "tags": ["female", "young_adult", "hair_long_brown", "cozy_casual", "cheerful", "romantic"],
    },
}

_STARTER_SIDECAR_TOML = """sim_id = 2001
age = "young_adult"
gender = "female"
appearance_tags = ["long wavy brown hair", "hazel green eyes", "cream cardigan", "denim jeans", "ankle boots"]
trait_hints = ["Cheerful", "Romantic", "Bookworm"]
voice = "warm_sweet"
walkstyle = "default"
allowed_adapters = []
"""

_STARTER_WORLDBOOK_JSON = {
    "name": "Willow Creek Lorebook",
    "entries": {
        "0": {
            "uid": 0,
            "key": ["willow creek", "neighborhood", "town"],
            "keysecondary": [],
            "comment": "Willow Creek Atmosphere",
            "content": "Willow Creek is a leafy riverside town of porch swings, neighborhood cafes, and quiet oak-lined streets where locals tend to know each other.",
            "constant": True,
            "selective": False,
            "order": 10,
            "enabled": True,
        },
        "1": {
            "uid": 1,
            "key": ["water", "coffee", "drink", "thirsty", "kitchen", "bar"],
            "keysecondary": [],
            "comment": "Refreshments & Prop Etiquette",
            "content": "Sharing a drink or sitting nearby deepens rapport; characters notice whether someone actually pauses to take a sip.",
            "constant": False,
            "selective": False,
            "order": 20,
            "enabled": True,
        },
    },
}

_LEGACY_STARTER_DIRECTOR_TOMLS = (
    """name = "Marinara Director"
system_preamble = \"\"\"You are directing and embodying a character inside The Sims 4 in real time.
Stay 100% in character during spoken dialogue, and use the provided Sims 4 tools to choreograph physical actions for BOTH the Player Persona Sim and the Character Sim whenever the scene calls for movement, expressions, drinking/sitting, or relationship shifts.
Only use Tuning IDs returned by `search_game_catalog` or pre-resolved in the scene brief.\"\"\"
pacing_rules = \"\"\"- Match emotional escalation to relationship scores and current mood.
- Keep spoken replies concise, evocative, and natural for in-game reading (2-4 sentences unless the scene demands more).
- If the player includes inline *actions*, translate both their action and your reaction into `execute_sim_actions` tool calls before your final reply.\"\"\"
""",
    """name = "Marinara Director"
system_preamble = \"\"\"You are embodying a character inside The Sims 4 in real time.
Stay 100% in character during spoken dialogue and brief *action* beats.
Physical Sim animations, object interactions, and mood/relationship state updates are handled automatically in parallel — never attempt tool calls or emit JSON or Tuning IDs.\"\"\"
pacing_rules = \"\"\"- Match emotional escalation to relationship scores and current mood.
- Keep spoken replies concise, evocative, and natural for in-game reading (2-4 sentences unless the scene demands more).
- When the player includes inline *actions*, weave natural physical and emotional reactions directly into your in-character prose.\"\"\"
""",
)

_STARTER_DIRECTOR_TOML = """name = "Marinara Director"
system_preamble = \"\"\"You are embodying {{char}} authentically inside a live The Sims 4 scene with {{user}}.
Write strictly from {{char}}'s perspective; NEVER write dialogue, thoughts, or actions for {{user}}.
Treat [Current Scene] (location, time, weather, moods, postures, and relationship stage) as physical reality: react to whether {{char}} and {{user}} just met or know each other, whether someone looks stressed, tired, or flirty, and what is actually in the room.
Prioritize distinct voice, subtext, wit, body language, and emotional continuity over generic small talk or therapy-speak.
Animations and game state run automatically in parallel — stay 100% in character and never output OOC notes, JSON, tool calls, or game IDs.\"\"\"
pacing_rules = \"\"\"- Blend crisp spoken dialogue in "quotes" with brief *physical beats* that feel natural and grounded.
- Avoid repetitive AI clichés ("smiles softly", "chuckles warmly", "a mix of...", "shivers down her spine"), never echo {{user}}'s last sentence back verbatim, and don't force a question at the end of every turn.
- Match emotional escalation to actual friendship/romance and current mood; let quiet moments breathe and raise the stakes only when earned.
- React naturally to {{user}}'s *actions* and interruptions without hijacking their turn.\"\"\"
"""

_LEGACY_TIER_DEFAULTS: dict[str, tuple[float, int, float]] = {
    "router": (0.1, 256, 45.0),
    "action_recognizer": (0.1, 512, 45.0),
    "cheap": (0.75, 450, 45.0),
    "standard": (0.8, 600, 45.0),
    "premium": (0.85, 700, 45.0),
    "summarizer": (0.2, 300, 45.0),
}

_SENSIBLE_TIER_PARAMS: dict[str, dict[str, float | int | None]] = {
    "router": {
        "temperature": 0.0,
        "max_tokens": 256,
        "timeout_s": 20.0,
        "top_p": None,
        "presence_penalty": None,
        "frequency_penalty": None,
    },
    "action_recognizer": {
        "temperature": 0.0,
        "max_tokens": 512,
        "timeout_s": 25.0,
        "top_p": None,
        "presence_penalty": None,
        "frequency_penalty": None,
    },
    "cheap": {
        "temperature": 0.85,
        "top_p": 0.95,
        "presence_penalty": 0.15,
        "frequency_penalty": 0.1,
        "max_tokens": 1024,
        "timeout_s": 60.0,
    },
    "standard": {
        "temperature": 0.9,
        "top_p": 0.95,
        "presence_penalty": 0.2,
        "frequency_penalty": 0.1,
        "max_tokens": 1536,
        "timeout_s": 60.0,
    },
    "premium": {
        "temperature": 0.95,
        "top_p": 0.95,
        "presence_penalty": 0.2,
        "frequency_penalty": 0.1,
        "max_tokens": 2048,
        "timeout_s": 75.0,
    },
    "summarizer": {
        "temperature": 0.2,
        "top_p": 0.9,
        "presence_penalty": None,
        "frequency_penalty": None,
        "max_tokens": 512,
        "timeout_s": 45.0,
    },
}


def apply_sensible_tier_params(cfg: RoleplayConfig) -> bool:
    """Upgrade legacy starter tier parameters and reasoning floors without changing models or providers."""
    from .llm_client import is_reasoning_model_id

    changed = False
    for prof_name, profile in cfg.profiles.items():
        if prof_name == "dry_run":
            continue
        for tier_name in ("router", "action_recognizer", "cheap", "standard", "premium", "summarizer"):
            tier: TierModelConfig = getattr(profile, tier_name)
            prov = cfg.providers.get(tier.provider)
            if prov is not None and prov.protocol in ("decisions", "systemone"):
                if tier.temperature != 0.0:
                    tier.temperature = 0.0
                    changed = True
                if tier.max_tokens != 1:
                    tier.max_tokens = 1
                    changed = True
                if tier.timeout_s > 20.0:
                    tier.timeout_s = 15.0
                    changed = True
                elif tier.timeout_s < 10.0:
                    tier.timeout_s = 10.0
                    changed = True
                continue

            legacy = _LEGACY_TIER_DEFAULTS.get(tier_name)
            if legacy is not None and (tier.temperature, tier.max_tokens, tier.timeout_s) == legacy:
                target = _SENSIBLE_TIER_PARAMS[tier_name]
                for field_name, val in target.items():
                    if getattr(tier, field_name) != val:
                        setattr(tier, field_name, val)
                        changed = True

            if is_reasoning_model_id(tier.model) and tier_name != "router":
                min_tokens = {"standard": 2400, "premium": 3072}.get(tier_name, 2048)
                min_timeout = {"standard": 75.0, "premium": 90.0}.get(tier_name, 60.0)
                if tier.max_tokens < min_tokens:
                    tier.max_tokens = min_tokens
                    changed = True
                if tier.timeout_s < min_timeout:
                    tier.timeout_s = min_timeout
                    changed = True
                if not tier.reasoning_effort:
                    tier.reasoning_effort = "medium" if tier_name == "premium" else "low"
                    changed = True
    return changed


def init_workspace(home: Path | str | None = None) -> Path:
    """Create starter config, persona, character card, worldbook, and preset files if missing."""
    root = resolve_home(home)
    for sub in ("personas", "characters", "worldbooks", "presets", "sessions"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    defaults: dict[Path, str] = {
        root / "config.toml": _STARTER_CONFIG_TOML,
        root / "personas" / "default.toml": _STARTER_PERSONA_TOML,
        root / "characters" / "jane_doe.json": json.dumps(_STARTER_CHARACTER_JSON, indent=2),
        root / "characters" / "jane_doe.sims4.toml": _STARTER_SIDECAR_TOML,
        root / "worldbooks" / "willow_creek.json": json.dumps(_STARTER_WORLDBOOK_JSON, indent=2),
        root / "presets" / "marinara_director.toml": _STARTER_DIRECTOR_TOML,
    }
    cfg_path = root / "config.toml"
    cfg_existed = cfg_path.exists()
    for path, content in defaults.items():
        if not path.exists():
            path.write_text(content, encoding="utf-8")

    director_path = root / "presets" / "marinara_director.toml"
    if director_path.is_file():
        current_dir = director_path.read_text(encoding="utf-8").strip()
        if any(current_dir == old.strip() for old in _LEGACY_STARTER_DIRECTOR_TOMLS):
            director_path.write_text(_STARTER_DIRECTOR_TOML, encoding="utf-8")

    jane_path = root / "characters" / "jane_doe.json"
    if jane_path.is_file():
        try:
            jane_data = json.loads(jane_path.read_text(encoding="utf-8"))
            if isinstance(jane_data, dict) and isinstance(jane_data.get("data"), dict):
                cur_desc = str(jane_data["data"].get("description") or "").strip()
                if cur_desc in _LEGACY_STARTER_JANE_DESCRIPTIONS:
                    jane_data["data"]["description"] = _STARTER_CHARACTER_JSON["data"]["description"]
                    jane_path.write_text(json.dumps(jane_data, indent=2), encoding="utf-8")
        except (OSError, ValueError, TypeError):
            pass

    if cfg_existed:
        cfg = load_config(root)
        if apply_sensible_tier_params(cfg):
            content = dump_config_toml(cfg)
            tomllib.loads(content)
            cfg_path.write_text(content, encoding="utf-8")
    return root
