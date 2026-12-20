"""Headless SillyTavern + Marinara turn execution pipeline."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field

from ..live_bridge.session_client import (
    BridgeRPCClient,
    escape_scaleform_text,
    paginate_reply,
)
from ..tuning import catalog
from .cards import (
    CharacterCard,
    PersonaProfile,
    build_cas_blueprint,
    build_persona_from_scene_sim,
    find_character_card,
    find_persona,
    format_pronouns_spec,
    load_character_look,
)
from .appearance import appearance_fingerprint, describe_sim_appearance
from .config import ProviderConfig, RoleplayConfig, TierModelConfig, resolve_home
from .llm_client import LLMClient, OpenAICompatClient
from .systemone import SystemOneClient, is_decision_protocol
from .memory import (
    SessionStore,
    TurnRecord,
    format_director_block,
    load_director_preset,
)
from .router import RouterDecision, classify_turn
from .worldbook import load_worldbooks, parse_worldbook_dict, scan_worldbooks

RP_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_game_catalog",
            "description": "Search indexed Sims 4 + Mods interactions, buffs, traits, relationship tracks, or CAS parts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": ["interaction", "buff", "trait", "rel_track", "animation", "posture", "casp"],
                    },
                    "target_type": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sim_actions",
            "description": (
                "Dispatch resolved Tuning IDs / animations to Persona Sim and/or Character Sim(s). "
                "For object interactions, pass target_object_id (from [Live Sims 4 Scene]) or "
                "target_object_tag (e.g. 'bed', 'sofa', 'chair') plus intent (e.g. 'sit', 'nap'), "
                "and prefer affordances listed directly on the nearby object or matching the Sim's age."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "actions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "sim_id": {"type": "integer"},
                                "affordance_id": {"type": "integer"},
                                "animation_id": {"type": "integer"},
                                "target_sim_id": {"type": "integer"},
                                "target_object_id": {"type": "integer"},
                                "target_object_tag": {"type": "string"},
                                "intent": {
                                    "type": "string",
                                    "description": "Short action verb/intent (e.g. 'sit', 'nap', 'drink') for live affordance adaptation.",
                                },
                                "fallback_gesture": {"type": "string"},
                                "fallback_affordance_id": {"type": "integer"},
                            },
                            "required": ["sim_id"],
                        },
                    }
                },
                "required": ["actions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mutate_game_state",
            "description": "Update relationship tracks (friendship/romance), buffs, or traits.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sim_id": {"type": "integer"},
                    "target_sim_id": {"type": "integer"},
                    "relationship_deltas": {"type": "object"},
                    "add_buffs": {"type": "array", "items": {"type": "integer"}},
                    "remove_buffs": {"type": "array", "items": {"type": "integer"}},
                    "add_traits": {"type": "array", "items": {"type": "integer"}},
                    "remove_traits": {"type": "array", "items": {"type": "integer"}},
                    "outfit_category": {
                        "type": "string",
                        "enum": [
                            "EVERYDAY",
                            "FORMAL",
                            "ATHLETIC",
                            "SLEEP",
                            "PARTY",
                            "SWIMWEAR",
                            "HOTWEATHER",
                            "COLDWEATHER",
                        ],
                        "description": "Optional Sims 4 outfit category to switch the Sim into.",
                    },
                    "mood": {
                        "type": "string",
                        "description": (
                            "Target emotion/mood name (e.g. 'flirty', 'happy', 'playful', 'confident', "
                            "'embarrassed', 'sad', 'angry', 'tense', 'bored'). The bridge automatically "
                            "resolves a visible high-weight moodlet."
                        ),
                    },
                },
                "required": ["sim_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "invoke_mod_adapter",
            "description": "Invoke an optional loaded script-mod adapter (e.g., wickedwhims).",
            "parameters": {
                "type": "object",
                "properties": {
                    "adapter": {"type": "string"},
                    "action": {"type": "string"},
                    "params": {"type": "object"},
                },
                "required": ["adapter", "action"],
            },
        },
    },
]


_OBJECT_TAG_LABELS: dict[str, str] = {
    "buycatss_outdoorbench": "Outdoor Bench",
    "func_bed": "Bed",
    "func_sofa": "Sofa",
    "func_bench": "Bench",
    "func_chair": "Chair",
    "func_sink": "Sink",
    "func_fridge": "Fridge",
    "func_stove": "Stove",
    "func_toilet": "Toilet",
    "func_shower": "Shower",
    "func_tv": "TV",
    "func_computer": "Computer",
    "func_bookcase": "Bookshelf",
    "func_bar": "Bar",
    "func_planterbox": "Planter Box",
}
_IGNORED_SCENE_OBJECTS = ("default_jig", "attractorpoint", "func_jig", "func_spawner")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_MESH_SUFFIX_RE = re.compile(r"(?:[A-Z]{2}\dx\d|\d+x\d+)(?:_\d+)?$|_\d+$")
_LIVE_AFF_SKIP_TOKENS = (
    "infant",
    "toddler",
    "ghost",
    "picker",
    "collect_trash",
    "fire_replace",
    "debug",
    "cheat",
    "destroy",
    "upgrade",
    "repair",
    "knitting",
    "continuation",
    "autonomous",
    "purchase",
    "generic_sitintimate",
    "generic_sittogether",
    "leave_lot",
    "leavelot",
    "saygoodbye",
    "tosell",
    "sellall",
)
_GENERIC_OBJ_MATCH_STOP_WORDS = frozenset({
    "object", "all", "the", "sim", "func", "interaction", "super",
    "mixer", "generic", "with", "from",
})
_WALK_TO_OBJ_CUES = frozenset({
    "walk", "go", "head", "stroll", "move", "approach", "wander", "step",
    "come", "lead", "take", "bring",
})
_OBJECT_POSTURE_VERBS = frozenset({
    "sit", "sleep", "nap", "relax", "lie", "lay", "shower", "cook", "eat", "drink",
    "bath", "bathe", "wash", "toilet", "read", "watch", "play", "paint", "swim",
    "workout", "exercise", "dance", "browse", "write", "brew", "pour", "grab",
    "clean", "listen", "garden", "harvest",
})


def _stem_action_word(word: str) -> set[str]:
    """Return lowercase word + simple English verb stems (e.g. woohooing -> woohoo)."""
    w = str(word or "").strip().lower()
    if not w:
        return set()
    stems = {w}
    if len(w) > 4 and w.endswith("ing"):
        base = w[:-3]
        stems.add(base)
        if len(base) >= 2 and base[-1] == base[-2]:
            stems.add(base[:-1])
        stems.add(base + "e")
    elif len(w) > 3 and w.endswith("ed"):
        base = w[:-2]
        stems.add(base)
        if len(base) >= 2 and base[-1] == base[-2]:
            stems.add(base[:-1])
        stems.add(w[:-1])
    elif len(w) > 4 and w.endswith("es"):
        stems.add(w[:-2])
        stems.add(w[:-1])
    elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        stems.add(w[:-1])
    return {s for s in stems if len(s) >= 2}


def _normalize_query_text(text: str) -> str:
    """Append stemmed verb roots to query text so FTS5 matches inflected verbs."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", raw) if t]
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            out.append(tok)
        for st in sorted(_stem_action_word(low)):
            if st != low and len(st) >= 3 and st not in seen:
                seen.add(st)
                out.append(st)
    return " ".join(out)
_MULTI_ACTION_RE = re.compile(
    r"\b(?:and\s+then|then|before|after)\b"
    r"|\band\s+(?:sit|sits|stand|stands|hug|hugs|kiss|kisses|offer|offers|give|gives|hand|hands|"
    r"flirt|flirts|laugh|laughs|chat|talk|walk|walks|go|head|approach|wave|nap|sleep|drink|eat|"
    r"dance|cuddle|embrace|caress)\b",
    re.IGNORECASE,
)


def _has_multi_action_cue(player_text: str, decision: RouterDecision) -> bool:
    if len(decision.action_cues) >= 2:
        return True
    return bool(_MULTI_ACTION_RE.search(player_text or ""))


_OUTFIT_CHANGE_VERB_RE = re.compile(
    r"\b(?:"
    r"change(?:d|s|ing)?\s+(?:into|to|(?:her|him|their|your|my)\s+(?:outfit|clothes)|out\s+of)"
    r"|put(?:s|ting)?\s+on"
    r"|(?<!are\s)(?<!are\syou\s)(?<!you're\s)(?<!you\sare\s)(?<!is\s)(?<!is\sshe\s)(?<!is\she\s)(?<!was\s)(?<!while\s)(?<!look\s)(?<!looks\s)(?<!gorgeous\s)wear\b"
    r"|switch(?:es|ed|ing)?\s+(?:into|to)"
    r"|dress(?:ed|es|ing)?\s+up"
    r"|try(?:s|ied|ing)?\s+on"
    r"|restyle(?:d|s|ing)?"
    r"|makeover"
    r"|give\s+(?:her|him|them|me|you)\s+(?:a|an|some)"
    r")\b",
    re.IGNORECASE,
)
_OUTFIT_PERSONA_ACTOR_RE = re.compile(
    r"\b(?:i|i'm|i\s+am|i\s+will|i'll)\s+(?:change|changing|put|putting|wear|wearing|switch|switching|dress|dressing|try|trying)\b|\bmy\s+outfit\b|\bfor\s+me\b",
    re.IGNORECASE,
)
_OUTFIT_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SWIMWEAR", re.compile(r"\b(?:swimwear|swimsuit|bikini|bathing\s+suit)\b", re.IGNORECASE)),
    ("SLEEP", re.compile(r"\b(?:sleepwear|sleep\s+outfit|pajamas?|pjs|nightwear|nightgown)\b", re.IGNORECASE)),
    ("FORMAL", re.compile(r"\b(?:formal(?:\s+wear|\s+outfit|\s+clothes)?|evening\s+(?:wear|gown)|tux(?:edo)?|gown)\b", re.IGNORECASE)),
    ("PARTY", re.compile(r"\b(?:party\s+(?:outfit|wear|clothes|dress)|club\s+(?:outfit|wear))\b", re.IGNORECASE)),
    ("ATHLETIC", re.compile(r"\b(?:athletic(?:\s+wear|\s+outfit|\s+clothes)?|workout(?:\s+clothes|\s+outfit)?|gym(?:\s+clothes|\s+outfit)?|sporty(?:\s+outfit)?)\b", re.IGNORECASE)),
    ("HOTWEATHER", re.compile(r"\b(?:hot\s*weather|summer\s+(?:outfit|clothes|wear))\b", re.IGNORECASE)),
    ("COLDWEATHER", re.compile(r"\b(?:cold\s*weather|winter\s+(?:outfit|clothes|wear))\b", re.IGNORECASE)),
    ("EVERYDAY", re.compile(r"\b(?:everyday(?:\s+outfit|\s+clothes)?|casual(?:\s+outfit|\s+clothes)?)\b", re.IGNORECASE)),
)
_OUTFIT_RESTYLE_RE = re.compile(
    r"\b(?:"
    r"(?:more\s+)?revealing(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|sexy(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|skimpy(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|sultry(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|seductive(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|daring(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|provocative(?:\s+(?:outfit|clothes|dress|top|skirt|look))?"
    r"|lingerie"
    r"|clubwear"
    r"|(?:goth|punk|grunge|edgy|glam)(?:\s+(?:outfit|clothes|dress|look|style))?"
    r"|(?:black|white|red|blue|green|pink|purple|gold|silver|cream|denim|leather)\s+(?:dress|gown|skirt|top|jacket|cardigan|shorts|jeans|pants)"
    r"|mini\s*skirt|minidress|bodycon|crop\s*top|halter\s*top|corset|camisole"
    r")\b",
    re.IGNORECASE,
)


def _safe_int(val: Any, default: int | None = None) -> int | None:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _detect_outfit_request(player_text: str) -> dict[str, Any] | None:
    """Detect explicit in-chat outfit switch or restyle requests.

    Requires an explicit change/wear/restyle verb so passive compliments
    (e.g. 'I love your cardigan', 'nice dress') never trigger outfit edits.
    """
    text = (player_text or "").strip()
    if not text:
        return None
    if re.search(r"\b(?:are\s+you|why\s+are\s+you|what\s+are\s+you|you\s+look\s+\w+)\s+(?:wearing|dressed\s+in)\b", text, re.IGNORECASE):
        return None
    if not _OUTFIT_CHANGE_VERB_RE.search(text):
        return None
    # Distinguish persona vs character target; default to character card Sim
    actor = "character"
    if _OUTFIT_PERSONA_ACTOR_RE.search(text) and not re.search(
        r"\b(?:you|your|her|him|them|she|he)\b",
        text,
        re.IGNORECASE,
    ):
        actor = "persona"

    restyle_match = _OUTFIT_RESTYLE_RE.search(text)
    if restyle_match:
        snippet = restyle_match.group(0).strip()
        if not re.search(r"\b(?:outfit|dress|gown|skirt|top|jacket|cardigan|shorts|jeans|pants|lingerie|clubwear|look)\b", snippet, re.IGNORECASE):
            snippet = f"{snippet} outfit"
        return {"mode": "restyle", "style_prompt": snippet, "actor": actor}

    for cat_name, pat in _OUTFIT_CATEGORY_PATTERNS:
        if pat.search(text):
            return {"mode": "category", "outfit_category": cat_name, "actor": actor}

    return None
_NON_OBJECT_TAG_STOP_WORDS = _GENERIC_OBJ_MATCH_STOP_WORDS | frozenset({
    "actor", "target", "targetsim", "pickedsim", "normal", "invalid",
    "exit_naturally", "social_group", "ensemble", "teen", "youngadult",
    "adult", "elder", "child", "toddler", "infant", "fox", "dog", "cat",
    "horse", "pet", "pick_terrain", "pick_floor", "pick_object", "pick_sim",
    "on_lot", "is_outside", "greater", "less", "equal", "greater_or_equal",
    "less_or_equal", "when_visible", "go_inertial", "on_remove", "has_buff",
    "interaction_super", "interaction_all", "interaction_mixer",
    "interaction_socialsuper", "speech", "body", "lot", "savedactor1",
    "savedactor2", "carriedobject", "targetsimposturetarget",
    "contains_any_tag_in_set", "contains_all_tags_in_set",
})

_REAL_SOCIAL_BASELINE: list[dict[str, Any]] = [
    {"id": 13998, "kind": "interaction", "name": "sim_Chat", "display_name": "Chat / Talk", "target_type": "sim", "class": "SocialSuperInteraction", "tags": ["Friendly", "Chat"], "source": "vanilla:curated"},
    {"id": 77365, "kind": "interaction", "name": "terrain-gonear", "display_name": "Walk Towards / Approach", "target_type": "sim", "class": "GoHereSuperInteraction", "tags": ["Walk", "Approach", "Closer", "Move", "Come", "Step", "Over"], "source": "vanilla:curated", "action_type": "walk_to_sim"},
    {"id": 14410, "kind": "interaction", "name": "terrain-gohere", "display_name": "Walk Away / Step Back", "target_type": "sim", "class": "GoHereSuperInteraction", "tags": ["WalkAway", "StepBack", "BackAway", "MoveAway", "Walk", "Away", "Back", "Distance"], "source": "vanilla:curated", "action_type": "walk_away_from_sim"},
    {"id": 26408, "kind": "interaction", "name": "mixer_socials_GoofAround_targeted_Funny_alwaysOn", "display_name": "Laugh / Goof Around", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Funny", "Laugh", "Giggle", "Chuckle", "Playful", "Tease"], "source": "vanilla:curated"},
    {"id": 130523, "kind": "interaction", "name": "socialMixer_Greetings_Wave", "display_name": "Wave Hello", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Greeting", "Wave"], "source": "vanilla:curated"},
    {"id": 26909, "kind": "interaction", "name": "mixer_social_AskAboutDay_targeted_Friendly_alwaysOn", "display_name": "Ask About Day / Warm Chat", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Friendly", "Chat"], "source": "vanilla:curated"},
    {"id": 26913, "kind": "interaction", "name": "mixer_social_Flatter_targeted_Friendly_alwaysOn", "display_name": "Compliment / Flatter", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Friendly", "Compliment"], "source": "vanilla:curated"},
    {"id": 24556, "kind": "interaction", "name": "mixer_Social_GetToKnow_Friendly_STC", "display_name": "Get To Know", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Friendly", "SmallTalk"], "source": "vanilla:curated"},
    {"id": 25911, "kind": "interaction", "name": "mixer_social_BrightenDay_targeted_friendly_emotionSpecific", "display_name": "Brighten Day / Cheer Up", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Friendly", "Comfort"], "source": "vanilla:curated"},
    {"id": 25670, "kind": "interaction", "name": "mixer_socials_TellJoke_group_Funny_alwaysOn", "display_name": "Tell a Joke / Share a Laugh", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Funny", "Joke", "Laugh"], "source": "vanilla:curated"},
    {"id": 26911, "kind": "interaction", "name": "mixer_social_ExpressAdmiration_targeted_Friendly_MiddleScore", "display_name": "Express Admiration", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Friendly", "Admire"], "source": "vanilla:curated"},
    {"id": 316225, "kind": "interaction", "name": "mixer_social_Hug_Friendly_Middlescore_NoMoodTest", "display_name": "Warm Hug", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Friendly", "Hug"], "source": "vanilla:curated"},
    {"id": 26162, "kind": "interaction", "name": "mixer_social_Flirt_targeted_romance_alwaysOn", "display_name": "Flirt", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Flirt"], "source": "vanilla:curated"},
    {"id": 26164, "kind": "interaction", "name": "mixer_social_PickupLine_targeted_romance_alwaysOn", "display_name": "Flirty Pickup Line", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Flirt"], "source": "vanilla:curated"},
    {"id": 26163, "kind": "interaction", "name": "mixer_social_ComplimentAppearance_targeted_romance_alwaysOn", "display_name": "Compliment Appearance", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Compliment"], "source": "vanilla:curated"},
    {"id": 26918, "kind": "interaction", "name": "mixer_social_ExpressFondness_targeted_Romance_alwaysOn", "display_name": "Express Fondness", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Affection"], "source": "vanilla:curated"},
    {"id": 25864, "kind": "interaction", "name": "mixer_social_OfferRose_targeted_romance_emotionSpeficic", "display_name": "Offer Rose", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Rose", "Flower", "Gift", "Offer"], "source": "vanilla:curated"},
    {"id": 97070, "kind": "interaction", "name": "mixer_social_KissCheek_targeted_romance_alwaysOn", "display_name": "Kiss Cheek", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 28612, "kind": "interaction", "name": "mixer_social_Kiss_targeted_romance_middleScore", "display_name": "Kiss", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 26131, "kind": "interaction", "name": "mixer_social_FirstKiss_targeted_romance_STC", "display_name": "First Kiss", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 25865, "kind": "interaction", "name": "mixer_social_PassionateKiss_targeted_romance_emotionSpecific", "display_name": "Passionate Kiss", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 25872, "kind": "interaction", "name": "mixer_social_SuaveKiss_targeted_romance_emotionSpecific", "display_name": "Suave Kiss", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 98293, "kind": "interaction", "name": "mixer_social_KissHands_targeted_romance_emotionSpecific", "display_name": "Kiss Hands", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 26167, "kind": "interaction", "name": "mixer_social_CaressCheek_targeted_romance_highScore", "display_name": "Caress Cheek", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Caress"], "source": "vanilla:curated"},
    {"id": 26168, "kind": "interaction", "name": "mixer_social_BlowAKiss_targeted_romance_highScore", "display_name": "Blow a Kiss", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Kiss"], "source": "vanilla:curated"},
    {"id": 26161, "kind": "interaction", "name": "mixer_social_Embrace_targeted_romance_middleScore_STC", "display_name": "Embrace / Romantic Hug", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "Embrace", "Hug", "Cuddle"], "source": "vanilla:curated"},
    {"id": 26160, "kind": "interaction", "name": "mixer_social_HoldHands_targeted_romance_middleScore", "display_name": "Hold Hands", "target_type": "sim", "class": "SocialMixerInteraction", "tags": ["Romance", "HoldHands", "Hold", "Hands"], "source": "vanilla:curated"},
    {"id": 13099, "kind": "interaction", "name": "bed_woohoo", "display_name": "WooHoo", "target_type": "sim", "class": "SocialSuperInteraction", "tags": ["Romance", "Woohoo", "WooHoo", "Bed", "Intimate"], "source": "vanilla:curated"},
]

_REAL_SELF_BASELINE: list[dict[str, Any]] = [
    {"id": 13983, "kind": "interaction", "name": "sim-stand", "display_name": "Stand Up", "target_type": "self", "class": "StandSuperInteraction", "tags": ["Stand", "StandUp", "GetUp", "Posture"], "source": "vanilla:curated"},
]

_REAL_BUFF_BASELINE: list[dict[str, Any]] = [
    {"id": 10655, "kind": "buff", "name": "Buff_CoreSocial_Happy", "display_name": "Happy Conversation", "target_type": "self", "tags": ["Mood_Happy"], "source": "vanilla:curated"},
    {"id": 10658, "kind": "buff", "name": "Buff_CoreSocial_Flirty", "display_name": "Flirty Spark", "target_type": "self", "tags": ["Mood_Flirty"], "source": "vanilla:curated"},
    {"id": 10649, "kind": "buff", "name": "Buff_CoreSocial_Playful", "display_name": "Playful Mood", "target_type": "self", "tags": ["Mood_Playful"], "source": "vanilla:curated"},
    {"id": 37684, "kind": "buff", "name": "Buffs_CoreSocialBuffs_Flattered", "display_name": "Flattered", "target_type": "self", "tags": ["Mood_Happy"], "source": "vanilla:curated"},
    {"id": 37658, "kind": "buff", "name": "Buffs_CoreSocialBuffs_MadeADeepConnection", "display_name": "Deep Connection", "target_type": "self", "tags": ["Mood_Happy"], "source": "vanilla:curated"},
    {"id": 37657, "kind": "buff", "name": "Buffs_CoreSocialBuffs_HotNHeavy", "display_name": "Hot & Heavy / Romantic", "target_type": "self", "tags": ["Mood_Flirty"], "source": "vanilla:curated"},
    {"id": 10651, "kind": "buff", "name": "Buff_CoreSocial_Embarrassing", "display_name": "Embarrassed", "target_type": "self", "tags": ["Mood_Embarrassed"], "source": "vanilla:curated"},
    {"id": 10647, "kind": "buff", "name": "Buff_CoreSocial_Angry", "display_name": "Annoyed / Angry", "target_type": "self", "tags": ["Mood_Angry"], "source": "vanilla:curated"},
    {"id": 10653, "kind": "buff", "name": "Buff_CoreSocial_Bored", "display_name": "Bored", "target_type": "self", "tags": ["Mood_Bored"], "source": "vanilla:curated"},
]


_KNOWN_MOODS: tuple[str, ...] = (
    "flirty",
    "happy",
    "playful",
    "confident",
    "embarrassed",
    "angry",
    "sad",
    "bored",
    "tense",
    "inspired",
    "focused",
    "energized",
    "dazed",
)
_MOOD_WORD_ALIASES: dict[str, str] = {
    "romantic": "flirty",
    "flattered": "happy",
    "embarrassing": "embarrassed",
    "hotnheavy": "flirty",
}


def _infer_mood_from_buff_hit(hit: dict[str, Any]) -> str:
    meta = hit.get("meta") if isinstance(hit.get("meta"), dict) else {}
    blobs = [
        str(meta.get("mood") or ""),
        " ".join(str(t) for t in (hit.get("tags") or [])),
        str(hit.get("name") or ""),
        str(hit.get("display_name") or ""),
    ]
    for blob in blobs:
        low = blob.lower()
        if not low:
            continue
        for mood in _KNOWN_MOODS:
            if mood in low:
                return mood
        for alias, canonical in _MOOD_WORD_ALIASES.items():
            if alias in low:
                return canonical
    return ""


def _expand_macros(
    text: str,
    char_name: str,
    user_name: str,
    *,
    extra_macros: dict[str, str] | None = None,
) -> str:
    if not text:
        return ""
    out = re.sub(r"\{\{char\}\}", lambda _m: char_name, text, flags=re.IGNORECASE)
    out = re.sub(r"\{\{user\}\}", lambda _m: user_name, out, flags=re.IGNORECASE)
    if extra_macros:
        for key, val in extra_macros.items():
            if not key:
                continue
            out = re.sub(
                r"\{\{" + re.escape(key) + r"\}\}",
                lambda _m, v=str(val): v,
                out,
                flags=re.IGNORECASE,
            )
    return out


def _humanize_object_name(raw_name: str, tags: list[str] | None = None) -> str:
    name = str(raw_name or "").strip()
    low_name = name.lower()
    tag_list = [str(t).lower() for t in (tags or [])]
    if any(skip in low_name for skip in _IGNORED_SCENE_OBJECTS):
        return ""
    if any(skip in tag_list for skip in _IGNORED_SCENE_OBJECTS):
        return ""
    for t in tag_list:
        if t in _OBJECT_TAG_LABELS:
            return _OBJECT_TAG_LABELS[t]
    cleaned = re.sub(r"^object_", "", name, flags=re.IGNORECASE)
    cleaned = _MESH_SUFFIX_RE.sub("", cleaned)
    cleaned = _CAMEL_SPLIT_RE.sub(" ", cleaned).replace("_", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.title() if cleaned else ""


def _humanize_affordance_name(raw_name: str) -> str:
    cleaned = re.sub(r"^(generic|seating|object|si|mixer|socialmixer)_", "", str(raw_name or ""), flags=re.IGNORECASE)
    cleaned = _CAMEL_SPLIT_RE.sub(" ", cleaned).replace("_", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.title() if cleaned else str(raw_name or "")


_OBSERVED_PREFIX_RE = re.compile(
    r"^(?:mixer_socials?|socialmixer|social|si|generic|seating|object|sim|bed|chair|sofa)[_\-]+",
    re.IGNORECASE,
)
_OBSERVED_METADATA_TOKENS = frozenset({
    "targeted", "group", "friendly", "romance", "romantic", "funny", "mischief",
    "mean", "alwayson", "middlescore", "highscore", "lowscore",
    "emotionspecific", "emotionspeficic", "stc", "nomoodtest", "looping",
    "userdirected", "basic", "ctyae", "yae", "interaction", "super", "mixer",
})


def _humanize_observed_affordance_name(raw_name: str) -> str:
    text = str(raw_name or "").strip()
    if not text:
        return "Interact"
    prev = None
    while prev != text:
        prev = text
        text = _OBSERVED_PREFIX_RE.sub("", text)
    raw_parts = [p for p in re.split(r"[_\-\s]+", text) if p]
    kept_parts = [p for p in raw_parts if p.lower() not in _OBSERVED_METADATA_TOKENS]
    base = " ".join(kept_parts if kept_parts else raw_parts)
    base = _CAMEL_SPLIT_RE.sub(" ", base)
    tokens = [tok for tok in base.split() if tok]
    filtered = [tok for tok in tokens if tok.lower() not in _OBSERVED_METADATA_TOKENS]
    final_tokens = filtered if filtered else tokens
    result = " ".join(final_tokens).strip()
    return result.title() if result else "Interact"


def format_observed_game_action(
    action: dict[str, Any],
    *,
    actor_name: str = "",
    target_char_name: str = "",
) -> tuple[str, str, str]:
    """Translate a bridge ``player_action`` event into ``(label, bubble_text, prompt_context)``."""
    raw_aff_id = action.get("affordance_id")
    try:
        aff_id = int(raw_aff_id or 0)
    except (TypeError, ValueError):
        aff_id = 0
    aff_name = str(action.get("affordance_name") or "").strip()
    actor = str(actor_name or action.get("actor_name") or "The player").strip() or "The player"
    pie_cat = str(action.get("pie_category") or "").strip()

    action_label = ""
    # 1) Indexed catalog STBL display name
    if aff_id > 0:
        try:
            hits = catalog.lookup_items_by_ids([aff_id], kind="interaction")
            hit = hits.get(aff_id)
            if isinstance(hit, dict):
                disp = str(hit.get("display_name") or "").strip()
                if disp and disp.count("_") < 2:
                    action_label = disp
        except Exception:  # noqa: BLE001
            pass
    # 2) Curated vanilla social / self baseline
    if not action_label and aff_id > 0:
        for pool in (_REAL_SOCIAL_BASELINE, _REAL_SELF_BASELINE):
            for item in pool:
                if int(item.get("id") or 0) == aff_id:
                    disp = str(item.get("display_name") or "").strip()
                    if disp:
                        action_label = disp
                        break
            if action_label:
                break
    # 3) Clean tuning name humanizer fallback
    if not action_label:
        action_label = _humanize_observed_affordance_name(aff_name)

    target_sim_id = int(action.get("target_sim_id") or 0)
    target_sim_name = str(action.get("target_sim_name") or target_char_name or "").strip()
    raw_obj_name = str(action.get("target_object_name") or "").strip()
    raw_obj_tags = [str(t) for t in (action.get("target_object_tags") or [])]
    obj_label = _humanize_object_name(raw_obj_name, raw_obj_tags) if raw_obj_name else ""
    kind = str(action.get("interaction_kind") or "").lower()

    cat_note = f" ({pie_cat})" if pie_cat else ""
    if target_sim_id and target_sim_name:
        bubble_text = f"*[In-Game] {action_label} → {target_sim_name}*"
        prompt_context = (
            f"[Live Player Action]\n"
            f"{actor} just initiated the in-game interaction \"{action_label}\"{cat_note} "
            f"directly with {target_sim_name}.\n"
            f"React naturally in-character to what {actor} just did right now. "
            f"Do NOT narrate {actor}'s actions or dialogue for them, and stay 100% in character."
        )
    elif obj_label or kind == "object_super":
        display_obj = obj_label or "a nearby object"
        if obj_label and obj_label.lower() in action_label.lower():
            bubble_text = f"*[In-Game] {action_label}*"
        else:
            bubble_text = f"*[In-Game] {action_label} ({display_obj})*"
        prompt_context = (
            f"[Live Player Action]\n"
            f"{actor} just performed \"{action_label}\"{cat_note} on {display_obj} nearby.\n"
            f"React naturally in-character if you notice what {actor} is doing. "
            f"Do NOT narrate {actor}'s actions or dialogue for them, and stay 100% in character."
        )
    else:
        bubble_text = f"*[In-Game] {action_label}*"
        prompt_context = (
            f"[Live Player Action]\n"
            f"{actor} just started \"{action_label}\"{cat_note} nearby.\n"
            f"React naturally in-character to what {actor} is doing right now. "
            f"Do NOT narrate {actor}'s actions or dialogue for them, and stay 100% in character."
        )
    return action_label, bubble_text, prompt_context


def _humanize_label(raw: str, prefix: str = "") -> str:
    text = str(raw or "").strip()
    if prefix and text.lower().startswith(prefix.lower()):
        text = text[len(prefix):]
    return text.replace("_", " ").strip().title()


def classify_turn_action_status(
    actions: list[dict[str, Any]],
    mutations: list[dict[str, Any]],
    *,
    action_error: str = "",
    gate_skipped: bool = False,
) -> str:
    """Classify overall action/state execution status for a single roleplay turn."""
    if action_error:
        return "error"
    if not actions and not mutations:
        return "skipped_by_router" if gate_skipped else "none_chosen"
    if not actions:
        return "state_only"
    failed_count = sum(1 for a in actions if str(a.get("status") or "") == "failed")
    if failed_count == len(actions):
        return "failed"
    if failed_count > 0:
        return "partial"
    if any(str(a.get("status") or "") == "fallback_queued" or bool(a.get("fallback_used")) for a in actions):
        return "fallback"
    if any(bool(a.get("adapted")) for a in actions):
        return "adapted"
    return "queued"


class TurnResult(BaseModel):
    reply_text: str
    pages: list[str] = Field(default_factory=list)
    ui_mode: str = "notification"
    speaker_name: str
    speaker_sim_id: int
    router_decision: RouterDecision
    model_used: str
    provider_used: str
    action_model_used: str = ""
    action_provider_used: str = ""
    action_error: str = ""
    action_gate_skipped: bool = False
    action_status: str = ""
    elapsed_ms: int = 0
    dialogue_warning: str = ""
    trigger_source: str = "chat"
    action_label: str = ""
    actions_dispatched: list[dict[str, Any]] = Field(default_factory=list)
    mutations_applied: list[dict[str, Any]] = Field(default_factory=list)
    worldbook_hits: list[str] = Field(default_factory=list)
    usage: dict[str, int] = Field(default_factory=dict)
    char_look_summary: str = ""
    char_outfit_category: str = ""
    char_live_parts_count: int = 0


class RoleplayHarness:
    """Coordinates Router, ST/Marinara prompt assembly, MCP tools, and Bridge IPC."""

    def __init__(
        self,
        config: RoleplayConfig,
        bridge: BridgeRPCClient,
        home: Path | str | None = None,
        llm: LLMClient | None = None,
        systemone: SystemOneClient | None = None,
    ) -> None:
        self.config = config
        self.bridge = bridge
        self.home = resolve_home(home)
        self.llm: LLMClient = llm or OpenAICompatClient()
        self.systemone: SystemOneClient = systemone or SystemOneClient()
        self._card_sim_bindings: dict[str, int] = {}
        self._live_affordance_cache: dict[int, bool] = {}
        catalog.seed_builtin_fallback_catalog()

    def bind_card_sim(self, card_id: str, sim_id: int) -> None:
        cid = str(card_id or "").strip()
        if cid and sim_id:
            self._card_sim_bindings[cid] = int(sim_id)

    def unbind_sim_id(self, sim_id: int) -> None:
        target = int(sim_id or 0)
        if not target:
            return
        for cid in [k for k, v in self._card_sim_bindings.items() if int(v) == target]:
            self._card_sim_bindings.pop(cid, None)

    def get_bound_sim_id(self, card_id: str) -> int | None:
        return self._card_sim_bindings.get(str(card_id or "").strip())

    def _resolve_scene_sim_ids(
        self,
        scene_sims: list[dict[str, Any]],
        p_sim_id: int,
        c_sim_id: int,
        card: CharacterCard,
        *,
        explicit_target_sim_id: int | None = None,
    ) -> tuple[int, int]:
        live_sims = [s for s in scene_sims if s.get("sim_id") and s.get("instanced", True)]
        if not live_sims:
            live_sims = [s for s in scene_sims if s.get("sim_id")]
        if not live_sims:
            return p_sim_id, c_sim_id

        live_ids = [int(s["sim_id"]) for s in live_sims]
        resolved_p = p_sim_id if p_sim_id in live_ids else live_ids[0]

        if explicit_target_sim_id is not None:
            exp_id = int(explicit_target_sim_id)
            if exp_id in live_ids and exp_id != resolved_p:
                return resolved_p, exp_id

        bound_id = self._card_sim_bindings.get(card.card_id)
        if bound_id is not None and bound_id in live_ids and bound_id != resolved_p:
            return resolved_p, bound_id

        if c_sim_id in live_ids and c_sim_id != resolved_p:
            return resolved_p, c_sim_id

        card_name_low = str(card.name or "").strip().lower()
        card_first = card_name_low.split()[0] if card_name_low else ""
        if card_name_low:
            for s in live_sims:
                sid = int(s["sim_id"])
                if sid == resolved_p:
                    continue
                sname = str(s.get("name") or "").strip().lower()
                if sname == card_name_low:
                    return resolved_p, sid
            if card_first:
                for s in live_sims:
                    sid = int(s["sim_id"])
                    if sid == resolved_p:
                        continue
                    sname = str(s.get("name") or "").strip().lower()
                    if sname.split() and sname.split()[0] == card_first:
                        return resolved_p, sid

        other_id = next((sid for sid in live_ids if sid != resolved_p), resolved_p)
        return resolved_p, other_id

    def _load_persona(self, persona_id: str | None) -> PersonaProfile:
        pid = persona_id or self.config.active_persona
        try:
            return find_persona(pid, self.home)
        except FileNotFoundError:
            return PersonaProfile(persona_id=pid, name="Alex", sim_id=1001)

    def _resolve_active_persona(
        self,
        base_persona: PersonaProfile,
        scene: dict[str, Any],
        p_sim_id: int,
    ) -> PersonaProfile:
        should_sync = (
            self.config.sync_persona_with_active_sim
            or base_persona.sync_with_active_sim
            or base_persona.persona_id == "active_sim"
        )
        if not should_sync:
            return base_persona
        sims = scene.get("sims") or []
        if not sims:
            return base_persona
        matched: dict[str, Any] | None = None
        for s in sims:
            if int(s.get("sim_id") or 0) == int(p_sim_id):
                matched = s
                break
        if matched is None:
            active_sid = int(scene.get("active_sim_id") or 0)
            for s in sims:
                if s.get("is_active") or (active_sid and int(s.get("sim_id") or 0) == active_sid):
                    matched = s
                    break
        if matched is None:
            return base_persona
        return build_persona_from_scene_sim(base_persona, matched)

    @staticmethod
    def _format_player_persona_block(
        persona: PersonaProfile,
        expanded_desc: str,
        *,
        live_look: str = "",
        outfit_category: str = "",
    ) -> str:
        lines = [f"[Player Persona: {persona.name}]"]
        if persona.pronouns:
            lines.append(
                f"Pronouns: {persona.pronouns} — ALWAYS refer to {persona.name} using these pronouns."
            )
        id_parts = [p for p in (persona.age, persona.occult, persona.gender) if p]
        if id_parts:
            lines.append(f"Identity: {', '.join(id_parts)}")
        if persona.traits:
            lines.append(f"Traits: {', '.join(persona.traits)}")
        if persona.career:
            lines.append(f"Career: {persona.career}")
        if persona.aspiration:
            lines.append(f"Aspiration: {persona.aspiration}")
        if expanded_desc:
            lines.append(expanded_desc)
        if live_look:
            cat_label = (outfit_category or "everyday").lower()
            lines.append(f"Current Live Look ({cat_label}): {live_look}")
        return "\n".join(lines)

    def _load_card(self, card_id: str | None) -> CharacterCard:
        cid = card_id or self.config.active_character
        try:
            return find_character_card(cid, self.home)
        except FileNotFoundError:
            return CharacterCard(card_id=cid, name="Jane Doe")

    def _compact_scene_brief(self, scene: dict[str, Any], persona_sim_id: int, target_sim_id: int) -> str:
        lot = scene.get("lot") or {}
        sims = scene.get("sims") or []
        objs = scene.get("nearby_objects") or []
        adapters = scene.get("adapters") or []
        sim_lines = []
        for s in sims:
            sim_lines.append(
                f"- {s.get('name')} (sim_id={s.get('sim_id')}, age={s.get('age')}): mood={s.get('mood')}, "
                f"posture={s.get('posture')}, friendship={s.get('friendship')}, romance={s.get('romance')}"
            )
        obj_parts = []
        for o in objs[:20]:
            tags_str = ",".join(str(t) for t in (o.get("tags") or [])[:6])
            affs = o.get("affordances") or []
            acts_part = ""
            if affs:
                acts_str = ",".join(f"{a.get('name')}:{a.get('id')}" for a in affs[:4])
                acts_part = f",acts={acts_str}"
            obj_parts.append(f"{o.get('name')}[id={o.get('object_id')},tags={tags_str}{acts_part}]")
        obj_tags = ", ".join(obj_parts)
        return (
            f"Persona Sim ID: {persona_sim_id}\n"
            f"Character Sim ID: {target_sim_id}\n"
            f"Lot: {lot.get('name', 'Unknown')} ({lot.get('venue', 'Residential')}), "
            f"Time: {lot.get('time_of_day', 'Afternoon')}, Weather: {lot.get('weather', 'Clear')}\n"
            f"Sims Present:\n" + ("\n".join(sim_lines) if sim_lines else "(none)") + "\n"
            f"Nearby Objects: {obj_tags or 'none'}\n"
            f"Script-Mod Adapters: {', '.join(adapters) if adapters else 'none'}"
        )

    def _narrative_scene_brief(
        self,
        scene: dict[str, Any],
        p_sim_id: int,
        c_sim_id: int,
        persona: PersonaProfile,
        card: CharacterCard,
        *,
        sim_outfits: dict[int, tuple[str, str]] | None = None,
    ) -> str:
        lot = scene.get("lot") or {}
        venue_raw = str(lot.get("venue") or "Residential")
        venue = _humanize_label(venue_raw, "venue_") or "Residential"
        location = str(lot.get("name") or "Nearby")
        time_str = str(lot.get("time_of_day") or "Afternoon")
        if lot.get("sim_time_hhmm"):
            time_str = f"{time_str} ({lot['sim_time_hhmm']})"
        weather = _humanize_label(str(lot.get("weather") or "Clear"))

        sim_lines: list[str] = []
        for s in scene.get("sims") or []:
            sid = int(s.get("sim_id") or 0)
            name = str(s.get("name") or "Someone")
            if sid == p_sim_id and name.lower() != persona.name.lower():
                role_note = f" (played as {persona.name})"
            elif sid == c_sim_id and name.lower() != card.name.lower():
                role_note = f" (portraying {card.name})"
            else:
                role_note = ""
            age = str(s.get("age") or "").replace("YOUNGADULT", "young adult").replace("_", " ").lower()
            gender = str(s.get("gender") or "").replace("_", " ").lower()
            short_pronouns, _ = format_pronouns_spec(s.get("pronouns"), str(s.get("gender") or ""))
            bio_bits = " ".join(p for p in (age, gender) if p)
            if short_pronouns:
                bio_bits = f"{bio_bits} ({short_pronouns})".strip()
            mood = _humanize_label(str(s.get("mood") or "Fine"), "Mood_").lower()
            posture_raw = _humanize_label(str(s.get("posture") or "standing"), "posture_").lower()
            posture = {"sit": "sitting", "stand": "standing", "sleep": "sleeping", "nap": "napping"}.get(
                posture_raw, posture_raw
            )
            details = [d for d in (bio_bits, f"feeling {mood}", posture) if d]
            motives = s.get("motives") or {}
            low_motives: list[str] = []
            for key, adj in (
                ("energy", "tired"),
                ("hunger", "hungry"),
                ("fun", "bored"),
                ("hygiene", "grimy"),
                ("bladder", "needs a restroom"),
                ("social", "lonely"),
            ):
                val = motives.get(key)
                if isinstance(val, (int, float)) and val <= -35:
                    low_motives.append(adj)
            if low_motives:
                details.append("looks " + "/".join(low_motives[:2]))
            if sim_outfits and sid in sim_outfits:
                o_cat, o_phrase = sim_outfits[sid]
                o_phrase_clean = str(o_phrase or "").strip()
                if o_phrase_clean:
                    if o_phrase_clean.lower().startswith(("undressed", "wearing ")):
                        details.append(o_phrase_clean)
                    else:
                        cat_low = str(o_cat or "everyday").lower()
                        details.append(f"wearing {o_phrase_clean} ({cat_low})")
            friendship = float(s.get("friendship") or 0.0)
            romance = float(s.get("romance") or 0.0)
            has_met = bool(s.get("has_met"))
            if sid == c_sim_id or (p_sim_id != c_sim_id and sid in (p_sim_id, c_sim_id)):
                if not has_met and friendship == 0.0 and romance == 0.0:
                    rel_note = "just met (strangers)"
                else:
                    rel_note = f"friendship {friendship:.0f}, romance {romance:.0f}"
                details.append(rel_note)
            sim_lines.append(f"- {name}{role_note}: " + ", ".join(details))

        surroundings: list[str] = []
        seen_surr: set[str] = set()
        for obj in scene.get("nearby_objects") or []:
            hname = _humanize_object_name(str(obj.get("name") or ""), obj.get("tags") or [])
            if not hname:
                continue
            key = hname.lower()
            if key not in seen_surr:
                seen_surr.add(key)
                surroundings.append(hname)
            if len(surroundings) >= 10:
                break

        lines = [
            (
                f"Location: {location}, {lot['world']} ({venue}), {time_str}, {weather}"
                if lot.get("world") and str(lot["world"]).lower() not in location.lower()
                else f"Location: {location} ({venue}), {time_str}, {weather}"
            ),
            "People Present:",
            *(sim_lines if sim_lines else ["- Just you and the other person"]),
        ]
        if surroundings:
            lines.append("Nearby Surroundings: " + ", ".join(surroundings))
        return "\n".join(lines)

    async def _filter_live_valid_interactions(
        self, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not candidates:
            return []
        unchecked: list[int] = []
        seen_unchecked: set[int] = set()
        for item in candidates:
            if str(item.get("source") or "") == "live_scene":
                continue
            try:
                aid = int(item.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if aid <= 0 or aid in self._live_affordance_cache or aid in seen_unchecked:
                continue
            seen_unchecked.add(aid)
            unchecked.append(aid)

        if unchecked:
            try:
                res = await self.bridge.call_async(
                    "filter_valid_affordances",
                    {"affordance_ids": unchecked},
                    timeout=3.0,
                )
            except Exception:  # noqa: BLE001 - older bridges/mocks may not implement filter_valid_affordances
                res = None
            if isinstance(res, dict) and res.get("available") and isinstance(res.get("valid_ids"), list):
                valid_set = {int(v) for v in res["valid_ids"]}
                for aid in unchecked:
                    self._live_affordance_cache[aid] = aid in valid_set

        return [
            item
            for item in candidates
            if str(item.get("source") or "") == "live_scene"
            or self._live_affordance_cache.get(int(item.get("id") or 0), True)
        ]

    @staticmethod
    def _match_scene_object_id(hit: dict[str, Any], nearby_objects: list[dict[str, Any]]) -> int | None:
        raw_parts = (
            re.split(r"[^A-Za-z0-9]+", str(hit.get("display_name") or ""))
            + re.split(r"[^A-Za-z0-9]+", str(hit.get("name") or ""))
            + [str(t) for t in (hit.get("tags") or [])]
        )
        hit_words = {
            w.lower()
            for w in raw_parts
            if len(w) >= 3 and not w.isdigit() and w.lower() not in _NON_OBJECT_TAG_STOP_WORDS
        }
        if not hit_words:
            return None
        for obj in nearby_objects:
            obj_id = obj.get("object_id")
            if obj_id is None:
                continue
            raw_obj_name = str(obj.get("name") or "").lower()
            obj_tags_low = [str(t).lower() for t in (obj.get("tags") or [])]
            if any(skip in raw_obj_name for skip in _IGNORED_SCENE_OBJECTS):
                continue
            if any(skip in obj_tags_low for skip in _IGNORED_SCENE_OBJECTS):
                continue
            obj_blob = " ".join([raw_obj_name] + obj_tags_low)
            if any(tok in obj_blob for tok in hit_words):
                return int(obj_id)
        return None

    async def _pre_resolve_catalog_live(self, decision: RouterDecision) -> str:
        raw = await asyncio.to_thread(self._pre_resolve_catalog, decision)
        if not raw:
            return raw
        id_re = re.compile(r"^- interaction id=(\d+)\b")
        inter_ids: list[dict[str, Any]] = []
        for line in raw.splitlines():
            m = id_re.match(line)
            if m:
                inter_ids.append({"id": int(m.group(1)), "source": "catalog"})
        if not inter_ids:
            return raw
        valid = await self._filter_live_valid_interactions(inter_ids)
        valid_set = {int(v["id"]) for v in valid}
        kept_lines = []
        for line in raw.splitlines():
            m = id_re.match(line)
            if m and int(m.group(1)) not in valid_set:
                continue
            kept_lines.append(line)
        return "\n".join(kept_lines)

    def _pre_resolve_catalog(self, decision: RouterDecision) -> str:
        lines: list[str] = []
        seen: set[tuple[str, int]] = set()
        age_tags_set = {"TODDLER", "CHILD", "TEEN", "YOUNGADULT", "ADULT", "ELDER"}

        def _append_hits(hits: list[dict[str, Any]]) -> None:
            for hit in hits:
                key = (hit["kind"], hit["id"])
                if key in seen:
                    continue
                seen.add(key)
                ages = [str(t) for t in (hit.get("tags") or []) if str(t).upper() in age_tags_set]
                age_note = f" ages={','.join(ages)}" if ages else ""
                lines.append(
                    f"- {hit['kind']} id={hit['id']} name={hit['name']} "
                    f"display={hit['display_name']!r} target={hit['target_type']}{age_note}"
                )

        for cue in decision.action_cues:
            if cue.requires_object and cue.requires_object.lower() not in cue.intent.lower():
                combined_q = f"{cue.intent} {cue.requires_object}"
            else:
                combined_q = cue.intent or (cue.requires_object or "")
            norm_q = _normalize_query_text(combined_q)
            res = catalog.search_catalog(norm_q, kind="interaction", limit=5)
            hits = res.get("results") or []
            _append_hits(hits)
            if len(hits) < 2 and cue.requires_object:
                extra = catalog.search_catalog(cue.requires_object, kind="interaction", limit=3)
                _append_hits(extra.get("results") or [])
            if not cue.requires_object:
                cue_tokens: set[str] = set()
                for w in re.split(r"[^A-Za-z0-9]+", combined_q):
                    if len(w) >= 3:
                        cue_tokens.update(_stem_action_word(w))
                for base_hit in _REAL_SOCIAL_BASELINE:
                    blob = " ".join(
                        [str(base_hit.get("name") or ""), str(base_hit.get("display_name") or "")]
                        + [str(t) for t in (base_hit.get("tags") or [])]
                    ).lower()
                    if any(tok in blob for tok in cue_tokens):
                        _append_hits([base_hit])
                for self_hit in _REAL_SELF_BASELINE:
                    blob = " ".join(
                        [str(self_hit.get("name") or ""), str(self_hit.get("display_name") or "")]
                        + [str(t) for t in (self_hit.get("tags") or [])]
                    ).lower()
                    if any(tok in blob for tok in cue_tokens):
                        _append_hits([self_hit])
        if decision.needs_state_mutation:
            _append_hits(list(_REAL_BUFF_BASELINE))
            for hit in catalog.search_catalog("happy flirty", kind="buff", limit=3).get("results") or []:
                key = (hit["kind"], hit["id"])
                if key not in seen:
                    seen.add(key)
                    lines.append(f"- buff id={hit['id']} name={hit['name']} display={hit['display_name']!r}")
        return "\n".join(lines)

    async def _run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "search_game_catalog":
            return await asyncio.to_thread(
                catalog.search_catalog,
                query=str(args.get("query", "")),
                kind=args.get("kind"),
                target_type=args.get("target_type"),
                limit=int(args.get("limit") or 6),
            )
        if name == "execute_sim_actions":
            return await self.bridge.call_async("execute_sim_actions", {"actions": args.get("actions") or []})
        if name == "mutate_game_state":
            return await self.bridge.call_async("mutate_game_state", args)
        if name == "invoke_mod_adapter":
            return await self.bridge.call_async(
                "invoke_mod_adapter",
                {
                    "adapter": args.get("adapter", ""),
                    "action": args.get("action", ""),
                    "params": args.get("params") or {},
                },
            )
        if name == "generate_sim_from_card":
            card = find_character_card(str(args.get("card_id", self.config.active_character)), self.home)
            blueprint = build_cas_blueprint(
                card,
                mode=str(args.get("mode") or "spawn"),
                target_sim_id=args.get("target_sim_id"),
                spawn_on_lot=bool(args.get("spawn_on_lot", True)),
                home=self.home,
            )
            return await self.bridge.call_async("generate_sim_from_card", blueprint)
        return {"ok": False, "error": f"unknown tool {name!r}"}

    async def _maybe_summarize(self, store: SessionStore, mem, history: list[TurnRecord]) -> None:
        if mem.turns_since_summary < self.config.memory.summarize_every:
            return
        profile = self.config.current_profile()
        tier = profile.summarizer
        from .config import ProviderConfig
        provider = self.config.providers.get(tier.provider) or ProviderConfig(base_url="http://127.0.0.1")
        snippet = "\n".join(f"{t.speaker}: {t.content}" for t in history[-self.config.memory.summarize_every:])
        try:
            resp = await self.llm.chat(
                provider=provider,
                tier=tier,
                messages=[
                    {
                        "role": "system",
                        "content": "Summarize the recent roleplay turns into 2-3 concise factual sentences preserving relationship developments and key facts.",
                    },
                    {
                        "role": "user",
                        "content": f"Prior summary: {mem.rolling_summary}\n\nRecent turns:\n{snippet}",
                    },
                ],
            )
            if resp.content.strip():
                mem.rolling_summary = resp.content.strip()
                mem.turns_since_summary = 0
        except Exception:  # noqa: BLE001 - non-critical background step
            pass

    def _resolve_provider(self, provider_name: str) -> ProviderConfig:
        provider_cfg = self.config.providers.get(provider_name)
        if provider_cfg is not None:
            return provider_cfg
        fallback = next(iter(self.config.providers.values()), None)
        return fallback if fallback is not None else ProviderConfig(base_url="http://localhost")

    def _build_action_messages(
        self,
        *,
        player_text: str,
        scene: dict[str, Any],
        p_sim_id: int,
        c_sim_id: int,
        decision: RouterDecision,
        pre_resolved: str,
        history: list[TurnRecord],
        persona: PersonaProfile,
        card: CharacterCard,
    ) -> list[dict[str, Any]]:
        cues_summary = ", ".join(
            f"{c.actor}:{c.intent}" + (f"[{c.requires_object}]" if c.requires_object else "")
            for c in decision.action_cues
        ) or "none"
        action_system = [
            (
                f"You are the Sims 4 Action Recognizer for {persona.name} (sim_id={p_sim_id}) "
                f"and {card.name} (sim_id={c_sim_id}).\n"
                "Your ONLY job is to recognize physical actions, animations, mood/relationship/buff updates, "
                "or script-mod triggers implied by the player's message and call the game tools "
                "(search_game_catalog, execute_sim_actions, mutate_game_state, invoke_mod_adapter).\n"
                "NEVER write roleplay dialogue (a separate model writes dialogue in parallel). "
                "Always include a short `intent` verb (e.g. 'hug', 'kiss', 'flirt', 'sit') in "
                "`execute_sim_actions` so the live bridge can adapt animations if an ID is missing or gated. "
                "When the scene has emotional, romantic, playful, embarrassing, sad, or tense tone, call "
                "`mutate_game_state` with `mood` (e.g. 'flirty', 'happy', 'playful', 'embarrassed', 'angry', "
                "'sad') for BOTH the Persona Sim and/or Character Sim as appropriate. "
                "After executing any needed tool calls, or if no game action is needed, reply with OK."
            ),
            f"[Live Sims 4 Scene]\n{self._compact_scene_brief(scene, p_sim_id, c_sim_id)}",
            (
                "[Router Hints]\n"
                f"interaction_type={decision.interaction_type}\n"
                f"action_cues={cues_summary}\n"
                f"needs_state_mutation={decision.needs_state_mutation}\n"
                f"mod_adapter_hint={decision.mod_adapter_hint or 'none'}"
            ),
        ]
        if pre_resolved:
            action_system.append(f"[Pre-resolved Catalog IDs]\n{pre_resolved}")

        action_messages: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(action_system)}]
        for t in history[-4:]:
            action_messages.append({"role": "user" if t.role == "user" else "assistant", "content": t.content})
        action_messages.append({"role": "user", "content": player_text})
        return action_messages

    async def _run_dialogue_writer(
        self,
        *,
        messages: list[dict[str, Any]],
        tier_cfg: TierModelConfig,
        provider_cfg: ProviderConfig,
    ) -> tuple[str, str, str, dict[str, int], str]:
        resp = await self.llm.chat(
            provider=provider_cfg,
            tier=tier_cfg,
            messages=messages,
        )
        raw_text = resp.content.strip()
        model_used = resp.model or tier_cfg.model
        usage = dict(resp.usage or {})
        if raw_text:
            text = raw_text
            dialogue_warning = ""
        else:
            text = "*smiles softly and pauses*"
            dialogue_warning = (
                f"Empty dialogue from {model_used} "
                f"(finish_reason={resp.finish_reason or 'unknown'}, "
                f"reasoning_chars={len(resp.reasoning)}, "
                f"completion_tokens={usage.get('completion_tokens', 0)}). "
                "Try increasing max_tokens or picking a non-thinking model."
            )
        return (
            text,
            model_used,
            tier_cfg.provider,
            usage,
            dialogue_warning,
        )

    @staticmethod
    def _build_scene_sim_names(
        scene: dict[str, Any],
        p_sim_id: int,
        c_sim_id: int,
        persona: PersonaProfile,
        card: CharacterCard,
    ) -> dict[int, str]:
        names: dict[int, str] = {}
        for s in scene.get("sims") or []:
            sid = s.get("sim_id")
            if sid is not None and s.get("name"):
                names[int(sid)] = str(s["name"])
        if p_sim_id and p_sim_id not in names and persona.name:
            names[int(p_sim_id)] = persona.name
        if c_sim_id and c_sim_id not in names and card.name:
            names[int(c_sim_id)] = card.name
        return names

    @staticmethod
    def _enrich_action_results(
        results: list[dict[str, Any]],
        requested_actions: list[dict[str, Any]],
        *,
        sim_names: dict[int, str] | None = None,
        aff_lookup: dict[int, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        names = sim_names or {}
        lookup: dict[int, dict[str, Any]] = {
            int(item["id"]): item
            for item in (_REAL_SOCIAL_BASELINE + _REAL_SELF_BASELINE)
            if item.get("id") is not None
        }
        if aff_lookup:
            lookup.update({int(k): v for k, v in aff_lookup.items()})

        enriched: list[dict[str, Any]] = []
        for idx, raw_res in enumerate(results):
            entry = dict(raw_res) if isinstance(raw_res, dict) else {"status": str(raw_res)}
            req = requested_actions[idx] if idx < len(requested_actions) and isinstance(requested_actions[idx], dict) else {}

            sid = _safe_int(entry.get("sim_id"))
            if sid is None and req.get("sim_id") is not None:
                sid = _safe_int(req.get("sim_id"))
                if sid is not None:
                    entry["sim_id"] = sid
            if sid is not None and not entry.get("sim_name"):
                sname = names.get(sid)
                if sname:
                    entry["sim_name"] = sname

            tsid = _safe_int(entry.get("target_sim_id"))
            if tsid is None and req.get("target_sim_id") is not None:
                tsid = _safe_int(req.get("target_sim_id"))
                if tsid is not None:
                    entry["target_sim_id"] = tsid
            if tsid is not None and not entry.get("target_sim_name"):
                tname = names.get(tsid)
                if tname:
                    entry["target_sim_name"] = tname

            if not entry.get("intent") and req.get("intent"):
                entry["intent"] = str(req["intent"])

            req_aid = _safe_int(entry.get("requested_affordance_id"))
            if req_aid is None and req.get("affordance_id") is not None:
                req_aid = _safe_int(req.get("affordance_id"))
                eff_tmp = _safe_int(entry.get("affordance_id"))
                if req_aid is not None and (eff_tmp is None or eff_tmp != req_aid):
                    entry["requested_affordance_id"] = req_aid
            if req_aid is not None:
                req_hit = lookup.get(req_aid)
                if req_hit:
                    if not entry.get("requested_affordance") and req_hit.get("name"):
                        entry["requested_affordance"] = str(req_hit["name"])
                    if not entry.get("requested_display_name") and req_hit.get("display_name"):
                        entry["requested_display_name"] = str(req_hit["display_name"])

            eff_aid = _safe_int(entry.get("affordance_id"))
            if eff_aid is not None and not entry.get("affordance_display_name"):
                eff_hit = lookup.get(eff_aid)
                if eff_hit and eff_hit.get("display_name"):
                    entry["affordance_display_name"] = str(eff_hit["display_name"])
                elif entry.get("affordance"):
                    entry["affordance_display_name"] = _humanize_affordance_name(str(entry["affordance"]))
            elif entry.get("affordance") and not entry.get("affordance_display_name"):
                entry["affordance_display_name"] = _humanize_affordance_name(str(entry["affordance"]))

            if not entry.get("requested_display_name") and entry.get("requested_affordance"):
                entry["requested_display_name"] = _humanize_affordance_name(str(entry["requested_affordance"]))

            enriched.append(entry)
        return enriched

    @staticmethod
    def _enrich_mutation_result(
        mut_out: dict[str, Any],
        requested_args: dict[str, Any] | None,
        *,
        sim_names: dict[int, str] | None = None,
        buff_lookup: dict[int, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        names = sim_names or {}
        req = requested_args or {}
        entry = dict(mut_out) if isinstance(mut_out, dict) else {"applied": False}
        blookup: dict[int, dict[str, Any]] = {
            int(item["id"]): item for item in _REAL_BUFF_BASELINE if item.get("id") is not None
        }
        if buff_lookup:
            blookup.update({int(k): v for k, v in buff_lookup.items()})

        sid = _safe_int(entry.get("sim_id"))
        if sid is None and req.get("sim_id") is not None:
            sid = _safe_int(req.get("sim_id"))
            if sid is not None:
                entry["sim_id"] = sid
        if sid is not None and not entry.get("sim_name"):
            sname = names.get(sid)
            if sname:
                entry["sim_name"] = sname

        tsid = _safe_int(entry.get("target_sim_id"))
        if tsid is None and req.get("target_sim_id") is not None:
            tsid = _safe_int(req.get("target_sim_id"))
            if tsid is not None:
                entry["target_sim_id"] = tsid
        if tsid is not None and not entry.get("target_sim_name"):
            tname = names.get(tsid)
            if tname:
                entry["target_sim_name"] = tname

        if not entry.get("mood_requested") and req.get("mood"):
            entry["mood_requested"] = str(req["mood"])

        if isinstance(entry.get("relationships"), dict):
            rounded_rels: dict[str, Any] = {}
            for rk, rv in entry["relationships"].items():
                if isinstance(rv, (int, float)) and not isinstance(rv, bool):
                    rounded_rels[str(rk)] = round(float(rv), 1)
                else:
                    rounded_rels[str(rk)] = rv
            entry["relationships"] = rounded_rels

        if not entry.get("relationship_deltas") and isinstance(req.get("relationship_deltas"), dict):
            rounded_deltas: dict[str, Any] = {}
            for dk, dv in req["relationship_deltas"].items():
                if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                    rounded_deltas[str(dk)] = round(float(dv), 1)
                else:
                    rounded_deltas[str(dk)] = dv
            entry["relationship_deltas"] = rounded_deltas

        buffs_added = entry.get("buffs_added") or []
        if buffs_added and not entry.get("buff_names_added"):
            bnames: list[str] = []
            for raw_bid in buffs_added:
                try:
                    bid_int = int(raw_bid)
                except (TypeError, ValueError):
                    bnames.append(str(raw_bid))
                    continue
                hit = blookup.get(bid_int)
                if hit:
                    bnames.append(str(hit.get("display_name") or hit.get("name") or bid_int))
                else:
                    bnames.append(str(bid_int))
            entry["buff_names_added"] = bnames

        return entry

    async def _run_action_recognizer(
        self,
        *,
        messages: list[dict[str, Any]],
        tier_cfg: TierModelConfig,
        provider_cfg: ProviderConfig,
        sim_names: dict[int, str] | None = None,
        exclude_actor_sim_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, str, dict[str, int], str]:
        actions_dispatched: list[dict[str, Any]] = []
        mutations_applied: list[dict[str, Any]] = []
        prompt_tokens = 0
        completion_tokens = 0
        model_used = tier_cfg.model
        action_error = ""
        working_messages = list(messages)

        try:
            for _ in range(4):
                resp = await self.llm.chat(
                    provider=provider_cfg,
                    tier=tier_cfg,
                    messages=working_messages,
                    tools=RP_TOOL_SCHEMAS,
                )
                model_used = resp.model or model_used
                prompt_tokens += int((resp.usage or {}).get("prompt_tokens", 0))
                completion_tokens += int((resp.usage or {}).get("completion_tokens", 0))

                if not resp.tool_calls:
                    break

                assistant_tool_calls = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    }
                    for tc in resp.tool_calls
                ]
                working_messages.append(
                    {"role": "assistant", "content": resp.content or "", "tool_calls": assistant_tool_calls}
                )

                for tc in resp.tool_calls:
                    call_args = tc.arguments
                    if tc.name == "execute_sim_actions" and exclude_actor_sim_id is not None:
                        filtered_acts = [
                            a
                            for a in (call_args.get("actions") or [])
                            if isinstance(a, dict) and (_safe_int(a.get("sim_id"), 0) or 0) != int(exclude_actor_sim_id)
                        ]
                        if not filtered_acts:
                            tool_out = {"ok": True, "results": [], "skipped": "excluded_actor"}
                            working_messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "name": tc.name,
                                    "content": json.dumps(tool_out, ensure_ascii=False),
                                }
                            )
                            continue
                        call_args = {**call_args, "actions": filtered_acts}
                    tool_out = await self._run_tool(tc.name, call_args)
                    if tc.name == "execute_sim_actions":
                        raw_acts = tool_out.get("results") or call_args.get("actions") or []
                        req_acts = call_args.get("actions") or []
                        actions_dispatched.extend(
                            self._enrich_action_results(raw_acts, req_acts, sim_names=sim_names)
                        )
                    elif tc.name == "mutate_game_state":
                        mutations_applied.append(
                            self._enrich_mutation_result(tool_out, call_args, sim_names=sim_names)
                        )
                    working_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": json.dumps(tool_out, ensure_ascii=False),
                        }
                    )
        except Exception as exc:  # noqa: BLE001 - isolate action errors from dialogue stream
            action_error = f"{type(exc).__name__}: {exc}"

        return (
            actions_dispatched,
            mutations_applied,
            model_used,
            tier_cfg.provider,
            {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
            action_error,
        )

    def _gather_jev_action_candidates(
        self,
        *,
        player_text: str,
        scene: dict[str, Any],
        decision: RouterDecision,
        actor_age: str = "YOUNGADULT",
        has_partner: bool = True,
        character_only: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        interactions: list[dict[str, Any]] = []
        seen_inter: set[tuple[int, int | None]] = set()
        seen_inter_ids: set[int] = set()

        q_words: set[str] = set()
        for w in re.split(
            r"[^A-Za-z0-9]+",
            player_text + " " + " ".join(c.intent + " " + (c.requires_object or "") for c in decision.action_cues),
        ):
            if len(w) >= 3:
                q_words.update(_stem_action_word(w))

        def _obj_sort_key(obj: dict[str, Any]) -> tuple[int, float]:
            blob = " ".join([str(obj.get("name") or "")] + [str(t) for t in (obj.get("tags") or [])]).lower()
            matched = 0 if any(tok in blob for tok in q_words) else 1
            return (matched, float(obj.get("distance") or 99.0))

        nearby_sorted = sorted(list(scene.get("nearby_objects") or []), key=_obj_sort_key)
        has_obj_cue = False if character_only else any(bool(c.requires_object) for c in decision.action_cues)
        if not character_only and not has_obj_cue and (q_words & _OBJECT_POSTURE_VERBS):
            has_obj_cue = True
        if not character_only and not has_obj_cue:
            for obj in nearby_sorted:
                obj_blob = " ".join([str(obj.get("name") or "")] + [str(t) for t in (obj.get("tags") or [])]).lower()
                if any(tok in obj_blob for tok in q_words if tok not in _GENERIC_OBJ_MATCH_STOP_WORDS):
                    has_obj_cue = True
                    break

        is_full_catalog = catalog.catalog_status().get("items", 0) > 100
        objs_with_live_affs: set[int] = set()

        # Synthesize walk_to_object candidates when the turn mentions walking/going to a scene object/plant
        if not character_only and (q_words & _WALK_TO_OBJ_CUES):
            sim_name_tokens: set[str] = set()
            for s in scene.get("sims") or []:
                sname = str(s.get("name") or "").strip().lower()
                if sname:
                    sim_name_tokens.add(sname)
                    for part in sname.split():
                        if len(part) >= 3:
                            sim_name_tokens.add(part)
            obj_q_words = {
                tok
                for tok in q_words
                if tok not in _NON_OBJECT_TAG_STOP_WORDS
                and tok not in _WALK_TO_OBJ_CUES
                and tok not in sim_name_tokens
                and tok not in ("over", "towards", "toward", "closer", "away", "back", "here", "there")
            }
            walk_obj_added = 0
            for obj in nearby_sorted:
                if walk_obj_added >= 2:
                    break
                obj_id = obj.get("object_id")
                if obj_id is None:
                    continue
                raw_oname = str(obj.get("name") or "").lower()
                otags = [str(t).lower() for t in (obj.get("tags") or [])]
                if any(skip in raw_oname for skip in _IGNORED_SCENE_OBJECTS):
                    continue
                if any(skip in otags for skip in _IGNORED_SCENE_OBJECTS):
                    continue
                obj_blob = " ".join([raw_oname] + otags)
                if not any(tok in obj_blob for tok in obj_q_words):
                    continue
                human_obj = _humanize_object_name(str(obj.get("name") or ""), obj.get("tags") or [])
                if not human_obj:
                    continue
                ckey = f"walk_obj_{int(obj_id)}"
                if any(h.get("_choice_key") == ckey for h in interactions):
                    continue
                interactions.append({
                    "id": 14410,
                    "_choice_key": ckey,
                    "kind": "interaction",
                    "name": "terrain-gohere",
                    "display_name": f"Walk Over to {human_obj}",
                    "target_type": "object",
                    "class": "GoHereSuperInteraction",
                    "tags": list(obj.get("tags") or []),
                    "_target_object_id": int(obj_id),
                    "action_type": "walk_to_object",
                    "source": "live_scene",
                })
                walk_obj_added += 1
            if walk_obj_added == 0:
                for cue in decision.action_cues:
                    req_obj = str(cue.requires_object or "").strip().lower()
                    if not req_obj or req_obj in sim_name_tokens or req_obj in _NON_OBJECT_TAG_STOP_WORDS:
                        continue
                    ckey = f"walk_obj_tag_{req_obj}"
                    if any(h.get("_choice_key") == ckey for h in interactions):
                        continue
                    interactions.append({
                        "id": 14410,
                        "_choice_key": ckey,
                        "kind": "interaction",
                        "name": "terrain-gohere",
                        "display_name": f"Walk Over to {req_obj.title()}",
                        "target_type": "object",
                        "class": "GoHereSuperInteraction",
                        "tags": [req_obj],
                        "_target_object_tag": req_obj,
                        "action_type": "walk_to_object",
                        "source": "vanilla:curated",
                    })
                    walk_obj_added += 1
                    if walk_obj_added >= 2:
                        break

        def _append_live_objects(max_live: int) -> None:
            live_added = 0
            for obj in nearby_sorted:
                if live_added >= max_live or len(interactions) >= 25:
                    break
                obj_id = obj.get("object_id")
                if obj_id is None:
                    continue
                human_obj = _humanize_object_name(str(obj.get("name") or ""), obj.get("tags") or [])
                if not human_obj:
                    continue
                for aff in obj.get("affordances") or []:
                    aid = int(aff.get("id") or 0)
                    aname = str(aff.get("name") or "")
                    if not aid or not aname:
                        continue
                    low_a = aname.lower()
                    if any(tok in low_a and tok not in player_text.lower() for tok in _LIVE_AFF_SKIP_TOKENS):
                        continue
                    key = (aid, int(obj_id))
                    if key in seen_inter:
                        continue
                    choice_key = f"id_{aid}" if aid not in seen_inter_ids else f"obj_{int(obj_id)}_aff_{aid}"
                    seen_inter.add(key)
                    seen_inter_ids.add(aid)
                    objs_with_live_affs.add(int(obj_id))
                    human_aff = _humanize_affordance_name(aname)
                    interactions.append({
                        "id": aid,
                        "_choice_key": choice_key,
                        "kind": "interaction",
                        "name": aname,
                        "display_name": f"{human_aff} on {human_obj}",
                        "target_type": "object",
                        "tags": list(obj.get("tags") or []),
                        "_target_object_id": int(obj_id),
                        "_target_object_name": human_obj,
                        "source": "live_scene",
                    })
                    live_added += 1
                    if live_added >= max_live or len(interactions) >= 25:
                        break

        def _append_hit(hit: dict[str, Any], *, max_cap: int = 25) -> None:
            if len(interactions) >= max_cap:
                return
            hid = int(hit["id"])
            if hid in seen_inter_ids:
                return
            ttype = str(hit.get("target_type") or "")
            if not has_partner and ttype == "sim":
                return
            src = str(hit.get("source") or "")
            if is_full_catalog and ttype == "object" and src not in ("live_scene", "vanilla:curated", "vanilla:seed"):
                cls_low = str(hit.get("class") or "").lower()
                if "goheresuperinteraction" in cls_low:
                    return
                if nearby_sorted:
                    matched_oid = self._match_scene_object_id(hit, nearby_sorted)
                    if matched_oid is None:
                        return
                    hit = {**hit, "_target_object_id": matched_oid}
            if ttype == "sim" and src not in ("vanilla:curated", "vanilla:seed"):
                upper_tags = {str(t).upper() for t in (hit.get("tags") or [])}
                cls_low = str(hit.get("class") or "").lower()
                name_low = str(hit.get("name") or "").lower()
                if "OBJECT" in upper_tags and "social" not in cls_low and "sim_chat" not in name_low:
                    return
            seen_inter_ids.add(hid)
            seen_inter.add((hid, hit.get("_target_object_id")))
            interactions.append(hit)

        def _score_baseline_social(item: dict[str, Any]) -> tuple[int, int]:
            blob = " ".join(
                [str(item.get("name") or ""), str(item.get("display_name") or "")]
                + [str(t) for t in (item.get("tags") or [])]
            ).lower()
            matches = sum(1 for tok in q_words if tok in blob)
            is_chat = 1 if int(item.get("id") or 0) == 13998 else 0
            return (-matches, -is_chat)

        def _add_interactions(query: str, limit: int, *, filter_playable: bool = True, max_cap: int = 25) -> None:
            if not query.strip() or len(interactions) >= max_cap:
                return
            hits = catalog.search_catalog(query, kind="interaction", limit=limit).get("results") or []
            for hit in hits:
                if filter_playable and not catalog.is_playable_interaction_hit(
                    hit, actor_age=actor_age, query_text=player_text
                ):
                    continue
                _append_hit(hit, max_cap=max_cap)
                if len(interactions) >= max_cap:
                    break

        baseline_sorted = sorted(_REAL_SOCIAL_BASELINE, key=_score_baseline_social)

        if is_full_catalog:
            for self_hit in _REAL_SELF_BASELINE:
                blob = " ".join(
                    [str(self_hit.get("name") or ""), str(self_hit.get("display_name") or "")]
                    + [str(t) for t in (self_hit.get("tags") or [])]
                ).lower()
                if any(tok in blob for tok in q_words):
                    _append_hit(dict(self_hit))

        if has_obj_cue:
            # Put query-matching curated social hits first (e.g. bed_woohoo, Kiss) so furniture doesn't crowd them out
            if has_partner and is_full_catalog:
                matched_socials = 0
                for base_hit in baseline_sorted:
                    if matched_socials >= 4:
                        break
                    if _score_baseline_social(base_hit)[0] < 0:
                        before = len(interactions)
                        _append_hit(dict(base_hit))
                        if len(interactions) > before:
                            matched_socials += 1
            # Live scene object affordances (up to 8 slots)
            _append_live_objects(8)
            search_cap = 18 if has_partner else 25
            for cue in decision.action_cues:
                if cue.intent:
                    _add_interactions(_normalize_query_text(cue.intent), 6, max_cap=search_cap)
                if cue.requires_object:
                    _add_interactions(cue.requires_object, 6, max_cap=search_cap)
            _add_interactions(_normalize_query_text(player_text), 8, max_cap=search_cap)
            for obj in nearby_sorted[:4]:
                obj_id = obj.get("object_id")
                if obj_id is not None and int(obj_id) in objs_with_live_affs:
                    continue
                human_obj = _humanize_object_name(str(obj.get("name") or ""), obj.get("tags") or [])
                if human_obj:
                    _add_interactions(human_obj, 2, max_cap=search_cap)
            if has_partner:
                if is_full_catalog:
                    for base_hit in baseline_sorted:
                        _append_hit(dict(base_hit))
                else:
                    _add_interactions("smile chat hug flirt wave nod sit drink", 10, filter_playable=False)
        else:
            # Pure social turn: never leak furniture/seating affordances into choices
            if has_partner and is_full_catalog:
                for base_hit in baseline_sorted:
                    if _score_baseline_social(base_hit)[0] < 0 or int(base_hit["id"]) == 13998:
                        _append_hit(dict(base_hit))
            for cue in decision.action_cues:
                _add_interactions(_normalize_query_text(cue.intent), 6, max_cap=16)
            _add_interactions(_normalize_query_text(player_text), 8, max_cap=16)
            if has_partner:
                if is_full_catalog:
                    for base_hit in baseline_sorted:
                        _append_hit(dict(base_hit), max_cap=25)
                else:
                    _add_interactions("smile chat hug flirt wave nod sit drink", 10, filter_playable=False, max_cap=25)

        buffs: list[dict[str, Any]] = []
        seen_buffs: set[int] = set()

        def _append_buff(hit: dict[str, Any]) -> None:
            if len(buffs) >= 12:
                return
            hid = int(hit["id"])
            if hid not in seen_buffs:
                seen_buffs.add(hid)
                buffs.append(hit)

        def _add_buffs(query: str, limit: int, *, filter_playable: bool = True) -> None:
            if not query.strip() or len(buffs) >= 12:
                return
            hits = catalog.search_catalog(query, kind="buff", limit=limit).get("results") or []
            for hit in hits:
                if filter_playable and not catalog.is_playable_buff_hit(hit, query_text=player_text):
                    continue
                _append_buff(hit)
                if len(buffs) >= 12:
                    break

        if is_full_catalog:
            for base_buff in _REAL_BUFF_BASELINE:
                _append_buff(dict(base_buff))
            _add_buffs(player_text, 4, filter_playable=True)
        else:
            _add_buffs(player_text, 4, filter_playable=False)
            _add_buffs("happy flirty confident sad embarrassed", 10, filter_playable=False)
        return interactions, buffs

    @staticmethod
    def _resolve_named_target_sim_id(
        text: str,
        scene: dict[str, Any],
        actor_sim_id: int,
        default_target_sim_id: int,
    ) -> int:
        if not text:
            return default_target_sim_id
        others = [
            s for s in (scene.get("sims") or [])
            if s.get("sim_id")
            and s.get("instanced", True)
            and int(s["sim_id"]) != int(actor_sim_id)
            and str(s.get("name") or "").strip()
        ]
        if not others:
            return default_target_sim_id
        for s in others:
            full_name = str(s["name"]).strip()
            if re.search(r"\b" + re.escape(full_name) + r"\b", text, re.IGNORECASE):
                return int(s["sim_id"])
        first_matches: list[int] = []
        for s in others:
            first_name = str(s["name"]).strip().split()[0]
            if len(first_name) >= 3 and re.search(r"\b" + re.escape(first_name) + r"\b", text, re.IGNORECASE):
                first_matches.append(int(s["sim_id"]))
        if len(first_matches) == 1:
            return first_matches[0]
        return default_target_sim_id

    @staticmethod
    def _build_sim_action_payload(
        hit: dict[str, Any],
        *,
        actor_sim_id: int,
        other_sim_id: int,
        scene: dict[str, Any],
        intent: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sim_id": actor_sim_id,
            "affordance_id": int(hit["id"]),
        }
        resolved_intent = intent.strip() or str(hit.get("display_name") or hit.get("name") or "").strip()
        if resolved_intent:
            payload["intent"] = resolved_intent
        target_type = str(hit.get("target_type") or "")
        if target_type == "self":
            return payload
        if hit.get("action_type") == "walk_to_object":
            payload["affordance_id"] = 14410
            payload["action_type"] = "walk_to_object"
            if hit.get("_target_object_id") is not None:
                payload["target_object_id"] = int(hit["_target_object_id"])
            elif hit.get("_target_object_tag"):
                payload["target_object_tag"] = str(hit["_target_object_tag"]).lower()
            else:
                matched_obj_id = RoleplayHarness._match_scene_object_id(
                    hit, list(scene.get("nearby_objects") or [])
                )
                if matched_obj_id is not None:
                    payload["target_object_id"] = int(matched_obj_id)
                else:
                    clean_tags = [
                        str(t).lower()
                        for t in (hit.get("tags") or [])
                        if str(t).strip()
                        and not str(t).strip().isdigit()
                        and str(t).strip().lower() not in _NON_OBJECT_TAG_STOP_WORDS
                    ]
                    payload["target_object_tag"] = (
                        clean_tags[0] if clean_tags else str(hit.get("display_name") or "").lower()
                    )
            return payload
        if target_type == "object":
            if hit.get("_target_object_id") is not None:
                payload["target_object_id"] = int(hit["_target_object_id"])
            else:
                matched_obj_id = RoleplayHarness._match_scene_object_id(
                    hit, list(scene.get("nearby_objects") or [])
                )
                if matched_obj_id is not None:
                    payload["target_object_id"] = int(matched_obj_id)
                else:
                    clean_tags = [
                        str(t).lower()
                        for t in (hit.get("tags") or [])
                        if str(t).strip()
                        and not str(t).strip().isdigit()
                        and str(t).strip().lower() not in _NON_OBJECT_TAG_STOP_WORDS
                    ]
                    payload["target_object_tag"] = (
                        clean_tags[0] if clean_tags else str(hit.get("display_name") or "").lower()
                    )
        elif target_type == "sim" and other_sim_id != actor_sim_id:
            payload["target_sim_id"] = other_sim_id
            if hit.get("action_type") == "walk_away_from_sim" or int(hit["id"]) == 14410:
                payload["action_type"] = "walk_away_from_sim"
            elif hit.get("action_type") == "walk_to_sim" or int(hit["id"]) == 77365:
                payload["action_type"] = "walk_to_sim"
                payload["fallback_gesture"] = "sim_Chat"
                payload["fallback_affordance_id"] = 13998
            else:
                payload["fallback_gesture"] = "sim_Chat"
                payload["fallback_affordance_id"] = 13998
        return payload

    async def _run_jev_action_selector(
        self,
        *,
        player_text: str,
        scene: dict[str, Any],
        p_sim_id: int,
        c_sim_id: int,
        decision: RouterDecision,
        history: list[TurnRecord],
        persona: PersonaProfile,
        card: CharacterCard,
        tier_cfg: TierModelConfig,
        provider_cfg: ProviderConfig,
        character_only: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, str, dict[str, int], str]:
        # Action gate: skip System One call on pure casual banter with no cues or mood shifts.
        if not decision.needs_action and not decision.needs_state_mutation and not decision.action_cues:
            return (
                [],
                [],
                tier_cfg.model,
                tier_cfg.provider,
                {"prompt_tokens": 0, "completion_tokens": 0},
                "",
            )

        actions_dispatched: list[dict[str, Any]] = []
        mutations_applied: list[dict[str, Any]] = []
        try:
            has_partner = p_sim_id != c_sim_id
            actor_age = "YOUNGADULT"
            for s in scene.get("sims") or []:
                if int(s.get("sim_id") or 0) == p_sim_id and s.get("age"):
                    actor_age = str(s["age"]).upper()
                    break

            interactions, buffs = await asyncio.to_thread(
                self._gather_jev_action_candidates,
                player_text=player_text,
                scene=scene,
                decision=decision,
                actor_age=actor_age,
                has_partner=has_partner,
                character_only=character_only,
            )
            interactions = (await self._filter_live_valid_interactions(interactions))[:25]
            inter_by_key: dict[str, dict[str, Any]] = {}
            inter_options: dict[str, str] = {}
            for h in interactions:
                ckey = str(h.get("_choice_key") or f"id_{int(h['id'])}")
                if ckey in inter_by_key:
                    continue
                inter_by_key[ckey] = h
                inter_options[ckey] = f"{h['display_name']} ({h['name']}, target={h['target_type']})"
            buff_by_key = {f"id_{int(b['id'])}": b for b in buffs}

            sims_by_id = {int(s["sim_id"]): s for s in (scene.get("sims") or []) if s.get("sim_id")}
            p_entry = sims_by_id.get(int(p_sim_id)) or {}
            c_entry = sims_by_id.get(int(c_sim_id)) or {}
            persona_state: dict[str, Any] = {
                "name": persona.name,
                "sim_id": p_sim_id,
                "mood": p_entry.get("mood"),
                "posture": p_entry.get("posture"),
                "in_social_group": bool(p_entry.get("in_social_group_with")),
            }
            if persona.pronouns:
                persona_state["pronouns"] = persona.pronouns
            if persona.gender:
                persona_state["gender"] = persona.gender
            character_state: dict[str, Any] = {
                "name": card.name,
                "sim_id": c_sim_id,
                "mood": c_entry.get("mood"),
                "posture": c_entry.get("posture"),
                "in_social_group": bool(c_entry.get("in_social_group_with")),
            }
            if c_entry.get("distance_to_actor") is not None:
                character_state["distance_to_actor"] = c_entry.get("distance_to_actor")
            state = {
                "persona": persona_state,
                "character": character_state,
                "player_input": player_text,
                "recent_turns": [f"{t.speaker}: {t.content}" for t in history[-4:]],
                "lot": (scene.get("lot") or {}).get("name", "Lot"),
                "nearby_objects": [
                    {
                        "object_id": o.get("object_id"),
                        "name": o.get("name"),
                        "tags": o.get("tags") or [],
                    }
                    for o in (scene.get("nearby_objects") or [])[:12]
                ],
                "adapters": scene.get("adapters") or [],
                "router_hints": {
                    "interaction_type": decision.interaction_type,
                    "needs_action": decision.needs_action,
                    "needs_state_mutation": decision.needs_state_mutation,
                    "emotional_intensity": decision.emotional_intensity,
                    "action_cues": [c.model_dump() for c in decision.action_cues],
                },
            }

            buff_options = {
                f"id_{int(b['id'])}": f"{b['display_name']} ({b['name']})"
                for b in buffs
            }
            is_multi_action = _has_multi_action_cue(player_text, decision)
            p_primary_instr = (
                (
                    f"Pick the FIRST physical Sims 4 interaction for {persona.name} in the sequence requested "
                    "(do NOT substitute an unrelated gesture such as Offer Rose for Kiss). "
                    "Only pick an action if the player/persona is initiating or sharing the action; "
                    f"pick none if the player is only asking {card.name} to act."
                )
                if is_multi_action
                else (
                    f"Pick the exact physical Sims 4 interaction for {persona.name} matching the requested "
                    "action (do NOT substitute an unrelated gesture such as Offer Rose for Kiss). "
                    "Only pick an action if the player/persona is initiating or sharing the action; "
                    f"pick none if the player is only asking {card.name} to act."
                )
            )
            questions: dict[str, dict[str, Any]] = {
                "persona_buff": {
                    "type": "choice",
                    "instructions": (
                        f"Pick a mood buff for {persona.name} matching how they feel from their action "
                        "or this moment (e.g. Flirty when flirting or romantic, Happy when warm/friendly, "
                        "Playful when joking), or none."
                    ),
                    "criteria": {
                        "none": "No mood buff change",
                        **buff_options,
                    },
                },
            }
            if has_partner:
                questions["character_buff"] = {
                    "type": "choice",
                    "instructions": (
                        f"Pick a mood buff for {card.name} matching how they feel from this turn "
                        "(e.g. Flirty, Happy, Playful, Embarrassed, Angry, Bored), or none."
                    ),
                    "criteria": {
                        "none": "No mood buff change",
                        **buff_options,
                    },
                }
            if not character_only:
                questions["persona_action"] = {
                    "type": "choice",
                    "instructions": p_primary_instr,
                    "criteria": {
                        "none": "No physical action for the player Sim",
                        **inter_options,
                    },
                }
            if is_multi_action and not character_only:
                questions["persona_followup_action"] = {
                    "type": "choice",
                    "instructions": (
                        f"Pick the SECOND chained Sims 4 interaction for {persona.name} to run right after "
                        "the first action (e.g. sitting down after walking over, or kissing after standing up), "
                        "or none if there is no second action."
                    ),
                    "criteria": {
                        "none": "No second chained action",
                        **inter_options,
                    },
                }
            if has_partner:
                if character_only:
                    c_primary_instr = (
                        f"{persona.name} is already performing an in-game action. ONLY pick a visible "
                        f"social/reaction gesture for {card.name} if they should physically react "
                        "(e.g. wave, laugh, walk closer, hug, comfort); do NOT copy "
                        f"{persona.name}'s solo action. Pick none if a verbal reaction is enough."
                    )
                elif is_multi_action:
                    c_primary_instr = (
                        f"Pick the FIRST physical Sims 4 interaction for {card.name} in the sequence requested "
                        "(do NOT substitute an unrelated gesture such as Offer Rose for Kiss). "
                        f"Only pick an action for {card.name} if the player asked {card.name} to act, "
                        "proposed a shared action, or warrants a distinct physical reaction; pick none if "
                        f"{persona.name} is already initiating a paired social interaction with {card.name}."
                    )
                else:
                    c_primary_instr = (
                        f"Pick the exact physical Sims 4 interaction for {card.name} matching the requested "
                        "action (do NOT substitute an unrelated gesture such as Offer Rose for Kiss). "
                        f"Only pick an action for {card.name} if the player asked {card.name} to act, "
                        "proposed a shared action, or warrants a distinct physical reaction; pick none if "
                        f"{persona.name} is already initiating a paired social interaction with {card.name}."
                    )
                questions["character_action"] = {
                    "type": "choice",
                    "instructions": c_primary_instr,
                    "criteria": {
                        "none": "No physical action for the character Sim",
                        **inter_options,
                    },
                }
                if is_multi_action and not character_only:
                    questions["character_followup_action"] = {
                        "type": "choice",
                        "instructions": (
                            f"Pick the SECOND chained Sims 4 interaction for {card.name} to run right after "
                            "the first action (e.g. sitting down after walking over, or kissing after standing up), "
                            "or none if there is no second action."
                        ),
                        "criteria": {
                            "none": "No second chained action",
                            **inter_options,
                        },
                    }
                questions["friendship_delta"] = {
                    "type": "choice",
                    "instructions": "Select how friendship changes on this turn.",
                    "criteria": {
                        "down": "Unfriendly, rude, or tense (-4)",
                        "none": "Neutral friendship (0)",
                        "up_small": "Warm or friendly (+3)",
                        "up_large": "Deeply bonding (+7)",
                    },
                }
                questions["romance_delta"] = {
                    "type": "choice",
                    "instructions": "Select how romance changes on this turn.",
                    "criteria": {
                        "down": "Rejection or awkward romance (-4)",
                        "none": "Non-romantic (0)",
                        "up_small": "Flirty or affectionate (+4)",
                        "up_large": "Passionate or romantic milestone (+9)",
                    },
                }

            resp = await self.systemone.decide(
                provider=provider_cfg,
                tier=tier_cfg,
                state=state,
                questions=questions,
            )
            answers = resp.answers

            p_cue_intent = next(
                (c.intent for c in decision.action_cues if c.actor in ("persona", "both") and c.intent.strip()),
                "",
            )
            p_cue_intents = [
                c.intent.strip() for c in decision.action_cues if c.actor in ("persona", "both") and c.intent.strip()
            ]
            p_followup_intent = p_cue_intents[1] if len(p_cue_intents) >= 2 else ""
            c_cue_intent = next(
                (c.intent for c in decision.action_cues if c.actor in ("character", "both") and c.intent.strip()),
                "",
            )
            c_cue_intents = [
                c.intent.strip() for c in decision.action_cues if c.actor in ("character", "both") and c.intent.strip()
            ]
            c_followup_intent = c_cue_intents[1] if len(c_cue_intents) >= 2 else ""

            chosen_actions: list[dict[str, Any]] = []
            chosen_hits: list[dict[str, Any]] = []
            p_choice = answers.get("persona_action").choice if "persona_action" in answers else None
            if p_choice and p_choice in inter_by_key:
                p_hit = inter_by_key[p_choice]
                if has_partner or str(p_hit.get("target_type") or "") != "sim":
                    p_target_sim_id = self._resolve_named_target_sim_id(
                        p_cue_intent or player_text, scene, p_sim_id, c_sim_id
                    )
                    chosen_actions.append(
                        self._build_sim_action_payload(
                            p_hit,
                            actor_sim_id=p_sim_id,
                            other_sim_id=p_target_sim_id,
                            scene=scene,
                            intent=p_cue_intent or str(p_hit.get("display_name") or p_hit.get("name") or ""),
                        )
                    )
                    chosen_hits.append(p_hit)
            c_choice = answers.get("character_action").choice if (has_partner and "character_action" in answers) else None
            if c_choice and c_choice in inter_by_key:
                c_hit = inter_by_key[c_choice]
                chosen_actions.append(
                    self._build_sim_action_payload(
                        c_hit,
                        actor_sim_id=c_sim_id,
                        other_sim_id=p_sim_id,
                        scene=scene,
                        intent=c_cue_intent or str(c_hit.get("display_name") or c_hit.get("name") or ""),
                    )
                )
                chosen_hits.append(c_hit)

            # De-conflict mutual simultaneous primary socials targeting each other in the same tick
            # (allow both Sims to walk toward/away from each other, and keep chained followups intact)
            if (
                len(chosen_actions) == 2
                and chosen_actions[0].get("target_sim_id") is not None
                and chosen_actions[1].get("target_sim_id") is not None
                and int(chosen_actions[0]["target_sim_id"]) == int(chosen_actions[1]["sim_id"])
                and int(chosen_actions[1]["target_sim_id"]) == int(chosen_actions[0]["sim_id"])
                and chosen_actions[0].get("action_type") not in ("walk_to_sim", "walk_away_from_sim")
                and chosen_actions[1].get("action_type") not in ("walk_to_sim", "walk_away_from_sim")
                and not chosen_actions[0].get("chained")
                and not chosen_actions[1].get("chained")
            ):
                if (
                    int(chosen_actions[0].get("affordance_id") or 0) == 13998
                    and int(chosen_actions[1].get("affordance_id") or 0) != 13998
                ):
                    chosen_actions = [chosen_actions[1]]
                    chosen_hits = [chosen_hits[1]]
                else:
                    chosen_actions = [chosen_actions[0]]
                    chosen_hits = [chosen_hits[0]]

            # Append chained followup actions (insert_strategy="last", chained=True)
            pf_choice = answers.get("persona_followup_action").choice if "persona_followup_action" in answers else None
            if pf_choice and pf_choice in inter_by_key and pf_choice != p_choice:
                pf_hit = inter_by_key[pf_choice]
                if has_partner or str(pf_hit.get("target_type") or "") != "sim":
                    pf_target_sim_id = self._resolve_named_target_sim_id(
                        p_followup_intent or player_text, scene, p_sim_id, c_sim_id
                    )
                    pf_payload = self._build_sim_action_payload(
                        pf_hit,
                        actor_sim_id=p_sim_id,
                        other_sim_id=pf_target_sim_id,
                        scene=scene,
                        intent=p_followup_intent or str(pf_hit.get("display_name") or pf_hit.get("name") or ""),
                    )
                    pf_payload["insert_strategy"] = "last"
                    pf_payload["chained"] = True
                    chosen_actions.append(pf_payload)
                    chosen_hits.append(pf_hit)

            cf_choice = answers.get("character_followup_action").choice if (has_partner and "character_followup_action" in answers) else None
            if cf_choice and cf_choice in inter_by_key and cf_choice != c_choice:
                cf_hit = inter_by_key[cf_choice]
                cf_payload = self._build_sim_action_payload(
                    cf_hit,
                    actor_sim_id=c_sim_id,
                    other_sim_id=p_sim_id,
                    scene=scene,
                    intent=c_followup_intent or str(cf_hit.get("display_name") or cf_hit.get("name") or ""),
                )
                cf_payload["insert_strategy"] = "last"
                cf_payload["chained"] = True
                chosen_actions.append(cf_payload)
                chosen_hits.append(cf_hit)

            filtered_pairs = [
                (a, h) for a, h in zip(chosen_actions, chosen_hits)
                if not (a.get("target_sim_id") is not None and int(a["target_sim_id"]) == int(a["sim_id"]))
                and not (character_only and int(a.get("sim_id") or 0) == int(p_sim_id))
            ]
            chosen_actions = [a for a, _ in filtered_pairs]
            chosen_hits = [h for _, h in filtered_pairs]

            sim_names = self._build_scene_sim_names(scene, p_sim_id, c_sim_id, persona, card)
            aff_lookup = {int(h["id"]): h for h in chosen_hits if h.get("id") is not None}
            buff_lookup = {int(b["id"]): b for b in buffs if b.get("id") is not None}

            if chosen_actions:
                act_out = await self._run_tool("execute_sim_actions", {"actions": chosen_actions})
                raw_acts = act_out.get("results") or chosen_actions
                enriched_acts = self._enrich_action_results(
                    raw_acts,
                    chosen_actions,
                    sim_names=sim_names,
                    aff_lookup=aff_lookup,
                )
                # Preserve exact chosen hit display name when multiple choices share an affordance ID (e.g. 14410)
                for idx_a, (ea, hit_a) in enumerate(zip(enriched_acts, chosen_hits)):
                    if hit_a.get("display_name") and int(ea.get("affordance_id") or 0) == int(hit_a.get("id") or -1):
                        ea["affordance_display_name"] = str(hit_a["display_name"])
                    if hit_a.get("name") and int(ea.get("affordance_id") or 0) == int(hit_a.get("id") or -1):
                        ea.setdefault("requested_affordance", str(hit_a["name"]))
                actions_dispatched.extend(enriched_acts)

            f_map = {"down": -4, "none": 0, "up_small": 3, "up_large": 7}
            r_map = {"down": -4, "none": 0, "up_small": 4, "up_large": 9}
            f_choice = (answers.get("friendship_delta").choice if (has_partner and "friendship_delta" in answers) else None) or "none"
            r_choice = (answers.get("romance_delta").choice if (has_partner and "romance_delta" in answers) else None) or "none"
            f_val = f_map.get(f_choice, 0)
            r_val = r_map.get(r_choice, 0)

            rel_deltas: dict[str, int] = {}
            if has_partner and f_val:
                rel_deltas["friendship"] = f_val
            if has_partner and r_val:
                rel_deltas["romance"] = r_val

            b_choice = answers.get("character_buff").choice if (has_partner and "character_buff" in answers) else None
            c_buff_hit = buff_by_key.get(b_choice) if b_choice else None
            add_buffs = [int(c_buff_hit["id"])] if c_buff_hit is not None else []
            c_mood = _infer_mood_from_buff_hit(c_buff_hit) if c_buff_hit is not None else ""

            if has_partner and (rel_deltas or add_buffs or c_mood):
                mut_args: dict[str, Any] = {
                    "sim_id": c_sim_id,
                    "target_sim_id": p_sim_id,
                }
                if rel_deltas:
                    mut_args["relationship_deltas"] = rel_deltas
                if add_buffs:
                    mut_args["add_buffs"] = add_buffs
                if c_mood:
                    mut_args["mood"] = c_mood
                mut_out = await self._run_tool("mutate_game_state", mut_args)
                mutations_applied.append(
                    self._enrich_mutation_result(
                        mut_out,
                        mut_args,
                        sim_names=sim_names,
                        buff_lookup=buff_lookup,
                    )
                )

            pb_choice = answers.get("persona_buff").choice if "persona_buff" in answers else None
            p_buff_hit = buff_by_key.get(pb_choice) if pb_choice else None
            if p_buff_hit is not None:
                p_mood = _infer_mood_from_buff_hit(p_buff_hit)
                p_mut_args: dict[str, Any] = {
                    "sim_id": p_sim_id,
                    "add_buffs": [int(p_buff_hit["id"])],
                }
                if p_mood:
                    p_mut_args["mood"] = p_mood
                p_mut_out = await self._run_tool("mutate_game_state", p_mut_args)
                mutations_applied.append(
                    self._enrich_mutation_result(
                        p_mut_out,
                        p_mut_args,
                        sim_names=sim_names,
                        buff_lookup=buff_lookup,
                    )
                )
            elif "persona_buff" in answers and r_val >= 4:
                p_mut_args = {"sim_id": p_sim_id, "mood": "flirty"}
                flirty_buff = next(
                    (b for b in buffs if _infer_mood_from_buff_hit(b) == "flirty"),
                    None,
                )
                if flirty_buff is not None:
                    p_mut_args["add_buffs"] = [int(flirty_buff["id"])]
                p_mut_out = await self._run_tool("mutate_game_state", p_mut_args)
                mutations_applied.append(
                    self._enrich_mutation_result(
                        p_mut_out,
                        p_mut_args,
                        sim_names=sim_names,
                        buff_lookup=buff_lookup,
                    )
                )

            return (
                actions_dispatched,
                mutations_applied,
                resp.model or tier_cfg.model,
                tier_cfg.provider,
                dict(resp.usage or {}),
                "",
            )
        except Exception as exc:  # noqa: BLE001 - isolate action errors from dialogue stream
            return (
                actions_dispatched,
                mutations_applied,
                tier_cfg.model,
                tier_cfg.provider,
                {"prompt_tokens": 0, "completion_tokens": 0},
                f"{type(exc).__name__}: {exc}",
            )

    async def process_turn(
        self,
        player_text: str,
        *,
        actor_sim_id: int | None = None,
        target_sim_id: int | None = None,
        card_id: str | None = None,
        persona_id: str | None = None,
        suppress_game_reply: bool = False,
        source: str = "chat",
        game_action_context: str = "",
        action_label: str = "",
        skip_actions: bool = False,
        character_only_actions: bool = False,
        prefetched_scene: dict[str, Any] | None = None,
    ) -> TurnResult:
        t0 = time.monotonic()
        base_persona = self._load_persona(persona_id)
        card = self._load_card(card_id)
        sync_active = (
            self.config.sync_persona_with_active_sim
            or base_persona.sync_with_active_sim
            or base_persona.persona_id == "active_sim"
        )
        p_sim_id = actor_sim_id or base_persona.sim_id or 1001
        c_sim_id = target_sim_id or self._card_sim_bindings.get(card.card_id) or card.sidecar.sim_id or 2001

        if prefetched_scene is not None:
            scene = prefetched_scene
        else:
            scene_params: dict[str, Any] = {"target_sim_id": c_sim_id, "radius": 32.0}
            if actor_sim_id is not None or not sync_active:
                scene_params["actor_sim_id"] = p_sim_id
            scene = await self.bridge.call_async(
                "get_scene_context",
                scene_params,
                timeout=6.0,
            )
        if scene.get("ok") is False or (not scene.get("ok") and "sims" not in scene):
            scene = {"ok": True, "lot": {"name": "Offline Lot"}, "sims": [], "nearby_objects": [], "adapters": []}

        scene_sims = scene.get("sims") or []
        if actor_sim_id is None and sync_active and scene_sims:
            active_sid = int(scene.get("active_sim_id") or 0)
            if not active_sid:
                for s in scene_sims:
                    if s.get("is_active") and s.get("sim_id"):
                        active_sid = int(s["sim_id"])
                        break
            if active_sid and any(int(s.get("sim_id") or 0) == active_sid for s in scene_sims):
                p_sim_id = active_sid

        p_sim_id, c_sim_id = self._resolve_scene_sim_ids(
            scene_sims,
            p_sim_id,
            c_sim_id,
            card,
            explicit_target_sim_id=target_sim_id,
        )
        persona = self._resolve_active_persona(base_persona, scene, p_sim_id)
        if scene_sims:
            lock_ids = [int(p_sim_id)]
            if int(c_sim_id) != int(p_sim_id):
                lock_ids.append(int(c_sim_id))
            try:
                await self.bridge.call_async("hold_autonomy", {"sim_ids": lock_ids}, timeout=3.0)
            except Exception:  # noqa: BLE001 - older bridges may not implement hold_autonomy
                pass

        session_key = f"{persona.persona_id}__{card.card_id}"
        store = SessionStore(session_key, self.home)
        mem = store.load_memory()
        history = store.recent_turns(self.config.memory.history_window)

        decision = await classify_turn(
            player_text,
            scene,
            self.config,
            self.llm,
            systemone=self.systemone,
            recent_turns=[f"{t.speaker}: {t.content}" for t in history[-4:]],
        )

        # Worldbook scan
        books = load_worldbooks(self.config.active_worldbooks, self.home)
        if card.character_book:
            books.append(parse_worldbook_dict(card.character_book, book_id=f"{card.card_id}_embedded"))
        recent_blob = "\n".join([t.content for t in history[-4:]] + [player_text])
        scene_tags = [
            (scene.get("lot") or {}).get("name", ""),
            (scene.get("lot") or {}).get("venue", ""),
            card.name,
            persona.name,
        ] + [str(o.get("name", "")) for o in (scene.get("nearby_objects") or [])]
        wb_entries = scan_worldbooks(
            books, recent_blob, scene_tags=scene_tags, token_budget=self.config.memory.worldbook_token_budget
        )

        # Pre-resolve candidate tuning IDs
        pre_resolved = await self._pre_resolve_catalog_live(decision)

        # Resolve dynamic live appearance macros (fingerprint-cached -> 0 LLM overhead on repeat turns)
        sims_by_id = {int(s["sim_id"]): s for s in scene_sims if s.get("sim_id")}
        p_sim_entry = sims_by_id.get(int(p_sim_id)) or {}
        c_sim_entry = sims_by_id.get(int(c_sim_id)) or {}
        saved_look = load_character_look(card, self.home) or {}

        c_outfit_cat = str(c_sim_entry.get("outfit_category") or "EVERYDAY").upper()
        c_live_parts = dict(c_sim_entry.get("current_outfit_parts") or {})
        c_parts = c_live_parts or dict(
            (saved_look.get("outfits_by_category") or {}).get(c_outfit_cat)
            or saved_look.get("cas_parts_by_slot")
            or {}
        )
        saved_everyday_parts = {
            str(k).lower(): int(v)
            for k, v in (saved_look.get("cas_parts_by_slot") or {}).items()
            if isinstance(v, (int, str)) and str(v).isdigit() and int(v) > 0
        }
        c_style_note = ""
        if c_outfit_cat == "EVERYDAY" and saved_look.get("style_note"):
            if not c_live_parts or {
                str(k).lower(): int(v)
                for k, v in c_live_parts.items()
                if isinstance(v, (int, str)) and str(v).isdigit() and int(v) > 0
            } == saved_everyday_parts:
                c_style_note = str(saved_look.get("style_note") or "")
        _, c_appearance, c_outfit = await describe_sim_appearance(
            sim_name=card.name,
            outfit_category=c_outfit_cat,
            parts_by_slot=c_parts,
            config=self.config,
            llm=self.llm,
            cache=mem.appearance_cache,
            style_note=c_style_note,
            physique=str(saved_look.get("physique") or ""),
            part_names=c_sim_entry.get("current_outfit_part_names"),
        )
        if not c_appearance and not c_outfit and c_outfit_cat == "EVERYDAY" and not c_live_parts:
            c_appearance = str(saved_look.get("appearance_summary") or "")
            c_outfit = str(saved_look.get("outfit_summary") or "")

        p_outfit_cat = str(p_sim_entry.get("outfit_category") or "EVERYDAY").upper()
        p_parts = dict(p_sim_entry.get("current_outfit_parts") or {})
        _, p_appearance, p_outfit = await describe_sim_appearance(
            sim_name=persona.name,
            outfit_category=p_outfit_cat,
            parts_by_slot=p_parts,
            config=self.config,
            llm=self.llm,
            cache=mem.appearance_cache,
            part_names=p_sim_entry.get("current_outfit_part_names"),
        )

        lot_info = scene.get("lot") or {}
        location_str = str(lot_info.get("name") or "Nearby")
        time_str = str(lot_info.get("time_of_day") or "Afternoon")
        if lot_info.get("sim_time_hhmm"):
            time_str = f"{time_str} ({lot_info['sim_time_hhmm']})"
        weather_str = _humanize_label(str(lot_info.get("weather") or "Clear"))
        c_mood_str = _humanize_label(str(c_sim_entry.get("mood") or "Fine"), "Mood_").lower()
        p_mood_str = _humanize_label(str(p_sim_entry.get("mood") or "Fine"), "Mood_").lower()
        c_friend = float(c_sim_entry.get("friendship") or 0.0)
        c_rom = float(c_sim_entry.get("romance") or 0.0)
        if not bool(c_sim_entry.get("has_met")) and c_friend == 0.0 and c_rom == 0.0:
            rel_label = "just met (strangers)"
        else:
            rel_label = f"friendship {c_friend:.0f}, romance {c_rom:.0f}"

        fallback_tags = ", ".join(t for t in card.sidecar.appearance_tags if str(t).strip())
        resolved_outfit_macro = c_outfit or c_appearance or fallback_tags
        world_str = str(lot_info.get("world") or card.sidecar.home_world or "")
        extra_macros: dict[str, str] = {
            "char_appearance": c_appearance or fallback_tags,
            "appearance": c_appearance or fallback_tags,
            "char_outfit": resolved_outfit_macro,
            "outfit": resolved_outfit_macro,
            "user_appearance": p_appearance,
            "user_outfit": p_outfit,
            "location": location_str,
            "world": world_str,
            "time": time_str,
            "weather": weather_str,
            "mood": c_mood_str,
            "user_mood": p_mood_str,
            "relationship": rel_label,
        }
        char_has_look_macro = bool(
            re.search(r"\{\{(?:char_appearance|appearance|char_outfit|outfit)\}\}", card.description or "", re.IGNORECASE)
        )
        user_has_look_macro = bool(
            re.search(r"\{\{(?:user_appearance|user_outfit)\}\}", persona.description or "", re.IGNORECASE)
        )
        if not c_appearance and not c_outfit and char_has_look_macro and card.sidecar.appearance_tags:
            c_appearance = ", ".join(t for t in card.sidecar.appearance_tags if str(t).strip())
            extra_macros["char_appearance"] = c_appearance
            extra_macros["appearance"] = c_appearance

        preset = load_director_preset(self.config.director_preset, self.home)
        director_block = format_director_block(
            preset,
            self.config.ui.reply_ui_mode,
            char_name=card.name,
            user_name=persona.name,
            extra_macros=extra_macros,
        )

        p_desc = _expand_macros(persona.description, card.name, persona.name, extra_macros=extra_macros)
        c_desc = _expand_macros(card.description, card.name, persona.name, extra_macros=extra_macros)
        c_pers = _expand_macros(card.personality, card.name, persona.name, extra_macros=extra_macros)
        c_scen = _expand_macros(card.scenario, card.name, persona.name, extra_macros=extra_macros)
        c_sys = _expand_macros(card.system_prompt, card.name, persona.name, extra_macros=extra_macros)
        c_examples = _expand_macros(card.mes_example, card.name, persona.name, extra_macros=extra_macros)
        c_first = _expand_macros(card.first_mes, card.name, persona.name, extra_macros=extra_macros)
        c_post = _expand_macros(card.post_history_instructions, card.name, persona.name, extra_macros=extra_macros)

        char_block_lines = [
            f"[Character Card: {card.name}]",
            f"Description: {c_desc}",
        ]
        if (c_appearance or c_outfit) and not char_has_look_macro:
            char_block_lines.append(
                f"Current Live Look ({c_outfit_cat.lower()}): {c_appearance or c_outfit} "
                "(supersedes any outdated clothing in static bio — ALWAYS describe yourself "
                "wearing this live outfit, never outdated clothing from Description)"
            )
        char_block_lines.append(f"Personality: {c_pers}")
        char_block_lines.append(f"Scenario: {c_scen}")

        system_parts = [
            director_block,
            self._format_player_persona_block(
                persona,
                p_desc,
                live_look="" if user_has_look_macro else (p_appearance or p_outfit),
                outfit_category=p_outfit_cat,
            ),
            "\n".join(char_block_lines),
        ]
        if c_sys:
            system_parts.append(c_sys)
        if c_examples.strip():
            system_parts.append(f"[Dialogue Voice Examples]\n{c_examples.strip()}")
        if not history and c_first.strip():
            system_parts.append(f"[Opening Beat]\n{c_first.strip()}")
        if wb_entries:
            wb_text = "\n".join(
                f"- {_expand_macros(e.comment or 'Lore', card.name, persona.name, extra_macros=extra_macros)}: "
                f"{_expand_macros(e.content, card.name, persona.name, extra_macros=extra_macros)}"
                for e in wb_entries
            )
            system_parts.append(f"[Active Worldbook Lore]\n{wb_text}")
        if mem.rolling_summary:
            system_parts.append(f"[Memory Summary]\n{mem.rolling_summary}")
        system_parts.append(
            f"[Current Scene]\n{self._narrative_scene_brief(scene, p_sim_id, c_sim_id, persona, card, sim_outfits={int(c_sim_id): (c_outfit_cat, c_outfit or c_appearance), int(p_sim_id): (p_outfit_cat, p_outfit or p_appearance)})}"
        )
        if game_action_context:
            system_parts.append(game_action_context)

        dialogue_messages: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system_parts)}]
        for t in history:
            dialogue_messages.append({"role": "user" if t.role == "user" else "assistant", "content": t.content})
        if c_post:
            dialogue_messages.append({"role": "system", "content": c_post})
        dialogue_messages.append({"role": "user", "content": player_text})

        action_messages = self._build_action_messages(
            player_text=player_text,
            scene=scene,
            p_sim_id=p_sim_id,
            c_sim_id=c_sim_id,
            decision=decision,
            pre_resolved=pre_resolved,
            history=history,
            persona=persona,
            card=card,
        )

        # Select Dialogue Writer and Action Recognizer tiers and run them in parallel
        profile = self.config.current_profile()
        dialogue_tier = getattr(profile, decision.recommended_tier, profile.standard)
        dialogue_provider = self._resolve_provider(dialogue_tier.provider)
        action_tier = profile.action_recognizer
        action_provider = self._resolve_provider(action_tier.provider)

        sim_names = self._build_scene_sim_names(scene, p_sim_id, c_sim_id, persona, card)
        if skip_actions:
            action_gate_skipped = True

            async def _noop_actions() -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, str, dict[str, int], str]:
                return ([], [], "", "", {"prompt_tokens": 0, "completion_tokens": 0}, "")

            action_coro = _noop_actions()
        elif is_decision_protocol(action_provider):
            action_gate_skipped = (
                not decision.needs_action and not decision.needs_state_mutation and not decision.action_cues
            )
            action_coro = self._run_jev_action_selector(
                player_text=player_text,
                scene=scene,
                p_sim_id=p_sim_id,
                c_sim_id=c_sim_id,
                decision=decision,
                history=history,
                persona=persona,
                card=card,
                tier_cfg=action_tier,
                provider_cfg=action_provider,
                character_only=character_only_actions,
            )
        else:
            action_gate_skipped = False
            if character_only_actions:
                action_messages = list(action_messages) + [
                    {
                        "role": "system",
                        "content": (
                            f"Constraint: {persona.name} (sim_id={p_sim_id}) is already executing a live "
                            f"player-initiated in-game action. Do NOT dispatch any execute_sim_actions for "
                            f"sim_id={p_sim_id}; only optionally react with {card.name} (sim_id={c_sim_id})."
                        ),
                    }
                ]
            action_coro = self._run_action_recognizer(
                messages=action_messages,
                tier_cfg=action_tier,
                provider_cfg=action_provider,
                sim_names=sim_names,
                exclude_actor_sim_id=p_sim_id if character_only_actions else None,
            )

        (final_text, model_used, provider_used, dlg_usage, dialogue_warning), (
            actions_dispatched,
            mutations_applied,
            action_model_used,
            action_provider_used,
            act_usage,
            action_error,
        ) = await asyncio.gather(
            self._run_dialogue_writer(
                messages=dialogue_messages,
                tier_cfg=dialogue_tier,
                provider_cfg=dialogue_provider,
            ),
            action_coro,
        )

        # Explicit in-chat outfit switch or AI look restyle (skip for live in-game actions)
        outfit_req = None if source == "game_action" else _detect_outfit_request(player_text)
        if outfit_req is not None:
            outfit_target_sid = p_sim_id if outfit_req.get("actor") == "persona" else c_sim_id
            outfit_target_name = persona.name if outfit_target_sid == p_sim_id else card.name
            if outfit_req["mode"] == "category":
                mut_args = {
                    "sim_id": outfit_target_sid,
                    "outfit_category": outfit_req["outfit_category"],
                }
                try:
                    mut_out = await self._run_tool("mutate_game_state", mut_args)
                    mutations_applied.append(
                        self._enrich_mutation_result(mut_out, mut_args, sim_names=sim_names)
                    )
                except Exception:  # noqa: BLE001 - outfit switch must not abort reply
                    pass
            elif outfit_req["mode"] == "restyle" and outfit_target_sid == c_sim_id:
                from . import cas_generator

                async def _live_validate_casp(part_ids: list[int]) -> dict[int, int] | None:
                    if not part_ids:
                        return None
                    try:
                        v_res = await self.bridge.call_async("filter_valid_casparts", {"part_ids": part_ids})
                    except Exception:  # noqa: BLE001
                        return None
                    if not isinstance(v_res, dict) or not v_res.get("ok") or not v_res.get("available"):
                        return None
                    return {
                        int(k): int(v)
                        for k, v in (v_res.get("valid_body_types") or {}).items()
                    }

                try:
                    gen_res = await cas_generator.auto_generate_card_look(
                        card,
                        config=self.config,
                        llm=self.llm,
                        home=self.home,
                        style_prompt=str(outfit_req["style_prompt"]),
                        replace=True,
                        live_validator=_live_validate_casp,
                    )
                    if gen_res.get("ok"):
                        new_parts = gen_res.get("cas_parts_by_slot") or {}
                        new_app = str(gen_res.get("appearance_summary") or "")
                        new_outfit = str(gen_res.get("outfit_summary") or "")
                        if new_parts and (new_app or new_outfit):
                            new_fp = appearance_fingerprint(
                                "EVERYDAY",
                                new_parts,
                                style_note=str(outfit_req["style_prompt"]),
                                physique=str((gen_res.get("summary") or {}).get("physique") or saved_look.get("physique") or ""),
                            )
                            cache_key = f"{card.name.strip().lower()}:{new_fp}" if card.name.strip() else new_fp
                            mem.appearance_cache[cache_key] = {
                                "appearance": new_app,
                                "outfit": new_outfit,
                                "outfit_category": "EVERYDAY",
                            }
                        bp = build_cas_blueprint(
                            card,
                            mode="edit_existing",
                            target_sim_id=c_sim_id,
                            home=self.home,
                        )
                        app_res = await self.bridge.call_async(
                            "apply_sim_appearance",
                            {
                                "sim_id": c_sim_id,
                                "appearance": bp.get("appearance") or {},
                                "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
                                "outfits_by_category": bp.get("outfits_by_category") or {},
                                "facial_sliders": bp.get("facial_sliders") or {},
                                "clear_unlisted_accessories": True,
                                "switch_to_outfit": "EVERYDAY",
                            },
                        )
                        app_ok = bool(isinstance(app_res, dict) and app_res.get("ok"))
                        mutations_applied.append({
                            "ok": app_ok,
                            "sim_id": c_sim_id,
                            "sim_name": outfit_target_name,
                            "applied": app_ok,
                            "outfit_restyle": str(outfit_req["style_prompt"]),
                            "outfit_category": "EVERYDAY",
                            "applied_slots": list((app_res or {}).get("applied_cas_slots") or []) if isinstance(app_res, dict) else [],
                            "outfits_count": len(gen_res.get("outfits_by_category") or {}),
                        })
                    else:
                        mutations_applied.append({
                            "ok": False,
                            "sim_id": c_sim_id,
                            "sim_name": outfit_target_name,
                            "applied": False,
                            "outfit_restyle": str(outfit_req["style_prompt"]),
                            "error": str(gen_res.get("error") or "restyle_failed"),
                        })
                except Exception as exc:  # noqa: BLE001 - restyle must not abort reply
                    mutations_applied.append({
                        "ok": False,
                        "sim_id": c_sim_id,
                        "sim_name": outfit_target_name,
                        "applied": False,
                        "outfit_restyle": str(outfit_req["style_prompt"]),
                        "error": f"{type(exc).__name__}: {exc}",
                    })

        # Ambient nearby chat: when chatting without actions and Sims are within 6m
        # (only triggers when live bridge provided distance_to_actor)
        if (
            source != "game_action"
            and p_sim_id != c_sim_id
            and not actions_dispatched
            and not re.search(r"\b(?:walk\s+away|step\s+back|back\s+away|move\s+away)\b", player_text, re.IGNORECASE)
        ):
            scene_sims_map = {int(s["sim_id"]): s for s in (scene.get("sims") or []) if s.get("sim_id")}
            p_s = scene_sims_map.get(int(p_sim_id)) or {}
            c_s = scene_sims_map.get(int(c_sim_id)) or {}
            raw_dist = c_s.get("distance_to_actor")
            p_sg = {int(x) for x in (p_s.get("in_social_group_with") or ())}
            c_sg = {int(x) for x in (c_s.get("in_social_group_with") or ())}
            if (
                raw_dist is not None
                and float(raw_dist) <= 6.0
                and int(c_sim_id) not in p_sg
                and int(p_sim_id) not in c_sg
            ):
                chat_req = [{
                    "sim_id": p_sim_id,
                    "target_sim_id": c_sim_id,
                    "affordance_id": 13998,
                    "action_type": "ensure_chat_nearby",
                    "max_distance": 6.0,
                    "intent": "chat",
                }]
                try:
                    chat_out = await self._run_tool("execute_sim_actions", {"actions": chat_req})
                    raw_chat = chat_out.get("results") or []
                    if raw_chat and isinstance(raw_chat[0], dict) and raw_chat[0].get("status") == "queued":
                        actions_dispatched.extend(
                            self._enrich_action_results(raw_chat, chat_req, sim_names=sim_names)
                        )
                except Exception:  # noqa: BLE001 - ambient chat must never break turn
                    pass

        total_prompt = int(dlg_usage.get("prompt_tokens", 0)) + int(act_usage.get("prompt_tokens", 0))
        total_completion = int(dlg_usage.get("completion_tokens", 0)) + int(act_usage.get("completion_tokens", 0))

        safe_text = escape_scaleform_text(final_text)
        pages = (
            paginate_reply(safe_text, self.config.ui.max_notification_chars)
            if self.config.ui.reply_ui_mode == "notification"
            else [safe_text]
        )

        if not suppress_game_reply and self.config.ui.reply_ui_mode != "hud":
            await self.bridge.call_async(
                "show_reply",
                {
                    "speaker_name": card.name,
                    "speaker_sim_id": c_sim_id,
                    "text": safe_text,
                    "pages": pages,
                    "ui_mode": self.config.ui.reply_ui_mode,
                    "delay_ms": self.config.ui.reply_delay_ms,
                },
            )

        action_status = classify_turn_action_status(
            actions_dispatched,
            mutations_applied,
            action_error=action_error,
            gate_skipped=action_gate_skipped,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        router_summary = {
            "interaction_type": decision.interaction_type,
            "recommended_tier": decision.recommended_tier,
            "needs_action": decision.needs_action,
            "needs_state_mutation": decision.needs_state_mutation,
            "action_cues": [c.intent for c in decision.action_cues if c.intent],
            "reasoning": decision.reasoning,
            "gate_skipped": action_gate_skipped,
        }

        # Persist turn + Marinara memory (avoid poisoning history with fallback replies)
        mem.total_prompt_tokens += total_prompt
        mem.total_completion_tokens += total_completion
        if not dialogue_warning:
            user_turn = TurnRecord(role="user", speaker=persona.name, content=player_text)
            char_turn = TurnRecord(
                role="assistant",
                speaker=card.name,
                content=final_text,
                actions=actions_dispatched,
                mutations=mutations_applied,
                router_tier=decision.recommended_tier,
                model_used=model_used,
                action_model=action_model_used,
                action_error=action_error,
                action_status=action_status,
                router_summary=router_summary,
            )
            store.append_turn(user_turn)
            store.append_turn(char_turn)

            mem.beat_count += 1
            mem.turns_since_summary += 1
            mem.last_actions = [str(a.get("affordance") or a.get("affordance_id") or "") for a in actions_dispatched[-4:]]
            await self._maybe_summarize(store, mem, history + [user_turn, char_turn])
        store.save_memory(mem)

        return TurnResult(
            reply_text=final_text,
            pages=pages,
            ui_mode=self.config.ui.reply_ui_mode,
            speaker_name=card.name,
            speaker_sim_id=c_sim_id,
            router_decision=decision,
            model_used=model_used,
            provider_used=provider_used,
            action_model_used=action_model_used,
            action_provider_used=action_provider_used,
            action_error=action_error,
            action_gate_skipped=action_gate_skipped,
            action_status=action_status,
            elapsed_ms=elapsed_ms,
            dialogue_warning=dialogue_warning,
            trigger_source=source,
            action_label=action_label,
            actions_dispatched=actions_dispatched,
            mutations_applied=mutations_applied,
            worldbook_hits=[e.comment or str(e.uid) for e in wb_entries],
            usage={"prompt_tokens": total_prompt, "completion_tokens": total_completion},
            char_look_summary=c_outfit or c_appearance,
            char_outfit_category=c_outfit_cat,
            char_live_parts_count=len(c_live_parts),
        )

    async def process_game_action(
        self,
        action_data: dict[str, Any],
        *,
        target_sim_id: int | None = None,
        card_id: str | None = None,
        persona_id: str | None = None,
        suppress_game_reply: bool = False,
        on_accepted: Callable[[str, str, str], Awaitable[None]] | None = None,
    ) -> tuple[TurnResult | None, str]:
        """Process a live Pie Menu ``player_action`` event from the bridge mod.

        Returns ``(TurnResult, "")`` when the Character Sim responds, or
        ``(None, reason)`` when skipped due to scope, proximity, or missing partner.
        """
        base_persona = self._load_persona(persona_id)
        card = self._load_card(card_id)
        raw_actor = int(action_data.get("actor_sim_id") or base_persona.sim_id or 0)
        preferred_target = (
            int(target_sim_id)
            if target_sim_id
            else (
                self._card_sim_bindings.get(card.card_id)
                or card.sidecar.sim_id
                or int(action_data.get("target_sim_id") or 0)
                or 2001
            )
        )

        scene_params: dict[str, Any] = {"target_sim_id": preferred_target, "radius": 32.0}
        if raw_actor:
            scene_params["actor_sim_id"] = raw_actor
        scene = await self.bridge.call_async("get_scene_context", scene_params, timeout=6.0)
        if scene.get("ok") is False or (not scene.get("ok") and "sims" not in scene):
            return None, "scene_unavailable"

        scene_sims = scene.get("sims") or []
        p_sim_id = raw_actor or (int(scene.get("active_sim_id") or 0) or base_persona.sim_id or 1001)
        explicit_target = int(target_sim_id) if target_sim_id else None
        if explicit_target is None and not self._card_sim_bindings.get(card.card_id):
            raw_t = int(action_data.get("target_sim_id") or 0)
            if raw_t and raw_t != p_sim_id:
                card_name_low = str(card.name or "").strip().lower()
                has_matching_card_sim = bool(card_name_low) and any(
                    int(s.get("sim_id") or 0) != p_sim_id
                    and s.get("instanced", True)
                    and str(s.get("name") or "").strip().lower() == card_name_low
                    for s in scene_sims
                )
                if not has_matching_card_sim:
                    explicit_target = raw_t

        p_sim_id, c_sim_id = self._resolve_scene_sim_ids(
            scene_sims,
            p_sim_id,
            preferred_target,
            card,
            explicit_target_sim_id=explicit_target,
        )
        if p_sim_id == c_sim_id:
            return None, "no_partner"

        sims_by_id = {int(s["sim_id"]): s for s in scene_sims if s.get("sim_id")}
        c_sim_entry = sims_by_id.get(int(c_sim_id))
        if c_sim_entry is None or not c_sim_entry.get("instanced", True):
            return None, "character_not_instanced"

        raw_target_sim_id = int(action_data.get("target_sim_id") or 0)
        group_ids = [int(x) for x in (action_data.get("social_group_sim_ids") or []) if x]
        is_direct_to_char = (
            raw_target_sim_id == int(c_sim_id)
            or (bool(action_data.get("is_social")) and int(c_sim_id) in group_ids)
        )

        if not is_direct_to_char:
            if self.config.ui.game_action_scope == "character_only":
                return None, "scope_character_only"
            raw_dist = c_sim_entry.get("distance_to_actor")
            if raw_dist is not None and float(raw_dist) > 14.0:
                return None, "character_too_far"

        persona = self._resolve_active_persona(base_persona, scene, p_sim_id)
        target_char_name = card.name if is_direct_to_char else ""
        label, bubble_text, prompt_ctx = format_observed_game_action(
            action_data,
            actor_name=persona.name,
            target_char_name=target_char_name,
        )

        if on_accepted is not None:
            await on_accepted(persona.name, bubble_text, card.name)

        result = await self.process_turn(
            bubble_text,
            actor_sim_id=p_sim_id,
            target_sim_id=c_sim_id,
            card_id=card.card_id,
            persona_id=persona.persona_id,
            suppress_game_reply=suppress_game_reply,
            source="game_action",
            game_action_context=prompt_ctx,
            action_label=label,
            skip_actions=is_direct_to_char,
            character_only_actions=(not is_direct_to_char),
            prefetched_scene=scene,
        )
        return result, ""
