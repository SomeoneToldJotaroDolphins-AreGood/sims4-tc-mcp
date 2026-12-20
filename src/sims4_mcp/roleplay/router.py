"""Fast Decision / Router Model classifier (OpenAI-compat or TypeSafe Jev System One)."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from .config import ProviderConfig, RoleplayConfig, TierModelConfig
from .llm_client import LLMClient
from .systemone import is_decision_protocol

if TYPE_CHECKING:
    from .systemone import SystemOneClient

_VALID_INTERACTION_TYPES = frozenset({
    "casual_banter",
    "emotional_milestone",
    "physical_scene",
    "cas_request",
    "mod_event",
})
_VALID_TIERS = frozenset({"cheap", "standard", "premium"})


class ActionCue(BaseModel):
    actor: Literal["persona", "character", "both"] = "persona"
    intent: str
    requires_object: str | None = None


class RouterDecision(BaseModel):
    interaction_type: Literal[
        "casual_banter",
        "emotional_milestone",
        "physical_scene",
        "cas_request",
        "mod_event",
    ] = "casual_banter"
    recommended_tier: Literal["cheap", "standard", "premium"] = "cheap"
    needs_catalog_lookup: bool = False
    needs_action: bool = True
    action_cues: list[ActionCue] = Field(default_factory=list)
    needs_state_mutation: bool = False
    emotional_intensity: float = 0.0
    mod_adapter_hint: str | None = None
    reasoning: str = ""


_CUE_RE = re.compile(r"\*([^*]+)\*")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_OBJECT_HINT_WORDS = (
    "water", "coffee", "tea", "bench", "sofa", "couch", "chair", "seat",
    "bed", "table", "desk", "sink", "fridge", "bar", "book", "tv",
    "computer", "shower", "toilet", "plant", "garden", "flower", "snapdragon",
    "rose", "bush", "tree", "fountain", "pond", "grill", "easel", "piano",
    "guitar", "mirror", "door", "window", "pool", "counter", "stove",
    "fireplace", "stereo", "radio", "telescope", "mushroom", "apple",
    "strawberry", "chrysanthemum", "bluebell", "potato", "soil",
)
_WALK_TO_NOUN_RE = re.compile(
    r"\b(?:walk|go|head|stroll|wander|come|lead|take|bring|pull)\s+(?:(?:with\s+me|us(?:\s+both)?|her|him|them|you|over|up)\s+)*to\s+(?:the\s+)?([a-z]{3,})\b",
    re.IGNORECASE,
)
_WALK_TO_PRONOUN_STOP = frozenset({
    "her", "him", "them", "you", "me", "us", "it", "each", "other",
    "one", "this", "that", "here", "there", "away", "back",
})
_MOOD_TRIGGER_WORDS = (
    "flirt", "wink", "blush", "gorgeous", "handsome", "sexy", "cute", "hot",
    "darling", "sweetheart", "babe", "hug", "embrace", "cuddle", "caress",
    "hold hand", "closer", "whisper", "bite my lip", "compliment", "flatter",
    "joke", "laugh", "giggle", "tease", "angry", "mad", "furious", "yell",
    "slap", "insult", "hate", "sad", "cry", "tears", "sorry", "apologize",
    "embarrass", "awkward", "nervous", "shy", "tense", "bored",
)
_MOOD_TRIGGER_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _MOOD_TRIGGER_WORDS) + r")(?:s|es|ed|ing|y|er|ly|ous|ful)?\b",
    re.IGNORECASE,
)
_PLAIN_ACTION_RE = re.compile(
    r"\b(?:(?:i|let'?s|we)\s+(?:(?:try|tries|tried|want|wants|lean|leans|go|going|gonna|start|starts|started)\s+(?:in\s+)?to\s+|give\s+(?:her|him|them|you)\s+a\s+)?)"
    r"(hug|kiss|embrace|cuddle|snuggle|flirt|wave|sit|nap|sleep|drink|eat|slap|dance|hold\s+hands?|high\s*five|comfort|apologize|compliment|tell\s+a\s+joke|caress"
    r"|woohoo(?:s|ed|ing)?|make\s+out|making\s+out|makeout|smooch(?:es|ed|ing)?|lie\s+down|lay\s+down|relax(?:es|ed|ing)?|get\s+in(?:to)?\s+(?:the\s+)?(?:bed|shower|tub)"
    r"|take\s+a\s+(?:shower|bath|nap)|go\s+(?:shower|to\s+bed|to\s+sleep)|grab\s+a\s+drink|get\s+water|make\s+coffee|cook|read\s+a\s+book|watch\s+tv|use\s+the\s+computer|play\s+(?:guitar|piano)|paint|swim"
    r"|(?:offer|give|hand)\s+(?:(?:her|him|them|you)\s+)?a?\s*(?:rose|flower)"
    r"|(?:walk|go|head|stroll|come|lead|take|bring|pull)\s+(?:(?:with\s+me|us(?:\s+both)?|her|him|them|you|over|up)\s+)*to\s+(?:the\s+)?[a-z]{3,}"
    r"|walk\s+(?:over(?:\s+to)?|up(?:\s+to)?|towards?|closer(?:\s+to)?|to|away)|approach|come\s+(?:over|closer|here)|step\s+(?:closer|back)|back\s+away|move\s+(?:closer|away)|stand\s+up|get\s+up|laugh|giggle|chuckle)\b"
    r"|\b(hug|kiss|embrace|cuddle|snuggle|slap|comfort|caress|approach|flirt\s+with|dance\s+with|wave\s+at|sit\s+next\s+to|come\s+to)\s+(?:her|him|them|you|me)\b"
    r"|\b(give\s+me\s+a\s+(?:hug|kiss|high\s*five)|hold\s+my\s+hand|blow\s+me\s+a\s+kiss|tell\s+me\s+a\s+joke|come\s+here|come\s+closer)\b"
    r"|\b(sit\s+down|stand\s+up|get\s+up|lie\s+down|lay\s+down|take\s+a\s+(?:shower|bath|nap)|go\s+(?:shower|to\s+bed|to\s+sleep)|grab\s+a\s+drink|get\s+water|make\s+coffee|read\s+a\s+book|watch\s+tv|use\s+the\s+computer|play\s+(?:guitar|piano))\b"
    r"|\b((?:come|walk|go|head|stroll)\s+(?:(?:with\s+me|us(?:\s+both)?|her|him|them|you|over|up)\s+)*to\s+(?:the\s+)?[a-z]{3,})\b"
    r"|\b(woohoo(?:ing|ed|s)?|make\s+out|making\s+out|makeout)\b",
    re.IGNORECASE,
)
_RETRY_ACTION_RE = re.compile(
    r"\b(?:try\s+(?:the\s+|that\s+)?(?:[a-z]+\s+)?again|once\s+more|do\s+(?:it|that)\s+again)\b",
    re.IGNORECASE,
)


_OBJECT_HINT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _OBJECT_HINT_WORDS) + r")s?\b",
    re.IGNORECASE,
)


def _infer_object_hint(text: str) -> str | None:
    low = text.lower()
    m_obj = _OBJECT_HINT_RE.search(low)
    if m_obj:
        matched = m_obj.group(0).lower()
        for obj in _OBJECT_HINT_WORDS:
            if matched == obj or matched == f"{obj}s":
                return obj
        return matched
    m = _WALK_TO_NOUN_RE.search(low)
    if m:
        noun = m.group(1).lower()
        if noun not in _WALK_TO_PRONOUN_STOP:
            return noun
    return None


def _has_mood_trigger(text: str) -> bool:
    return bool(_MOOD_TRIGGER_RE.search(text))


_COMPOUND_SPLIT_RE = re.compile(r"\s*(?:,\s*then\s+|\s+and\s+then\s+|\s+then\s+|\s+and\s+)\s*", re.IGNORECASE)
_CLAUSE_VERB_RE = re.compile(
    r"\b(?:walk|walks|walked|walking|go|goes|going|head|heads|stroll|strolls|approach|approaches|"
    r"come|comes|coming|lead|leads|leading|take|takes|bring|brings|pull|pulls|"
    r"sit|sits|sitting|stand|stands|standing|lie|lying|lay|relax|relaxing|"
    r"hug|hugs|kiss|kisses|offer|offers|give|gives|hand|hands|hold|holds|"
    r"woohoo|woohooing|woohooed|make\s+out|making\s+out|makeout|smooch|snuggle|"
    r"flirt|flirts|laugh|laughs|giggle|giggles|chuckle|chuckles|wave|waves|dance|dances|nap|naps|"
    r"sleep|sleeps|drink|drinks|eat|eats|cuddle|cuddles|embrace|embraces|caress|caresses|chat|talk|slap|"
    r"shower|showers|bath|bathe|cook|cooks|read|reads|watch|watches|play|plays|paint|paints|"
    r"swim|swims|wash|washes|grab|grabs|brew|brews|pour|pours|comfort|comforts|apologize|compliment|blow)\b",
    re.IGNORECASE,
)
_MUTUAL_CUE_RE = re.compile(
    r"\b(?:let'?s|we\s+(?:can|could|should|will|'?ll|'?re|go|walk|sit|head|stroll|dance|kiss|hug|cuddle|make\s+out|woohoo)|"
    r"together|each\s+other|both\s+of\s+us)\b"
    r"|\b(?:come|walk|go|head|stroll|sit|dance)\s+with\s+me\b",
    re.IGNORECASE,
)
_CHAR_TARGET_ME_RE = re.compile(
    r"\b(?:kiss|hug|embrace|cuddle|snuggle|comfort|caress|slap|flirt\s+with|dance\s+with|wave\s+at|"
    r"sit\s+next\s+to|come\s+to)\s+me\b"
    r"|\b(?:give\s+me\s+a\s+(?:hug|kiss|high\s*five)|hold\s+my\s+hand|blow\s+me\s+a\s+kiss|"
    r"tell\s+me\s+a\s+joke|come\s+(?:here|closer))\b",
    re.IGNORECASE,
)
_SECOND_PERSON_REQ_RE = re.compile(
    r"\b(?:can\s+you|could\s+you|would\s+you|will\s+you|you\s+should|please|go\s+ahead\s+and)\b",
    re.IGNORECASE,
)
_FIRST_PERSON_SUBJ_RE = re.compile(
    r"\b(?:i|i'm|i'll|i'd|i\s+am|i\s+will|i\s+want\s+to|i\s+try\s+to)\b",
    re.IGNORECASE,
)
_IMPERATIVE_ONLY_RE = re.compile(
    r"^(?:sit\s+down|stand\s+up|get\s+up|lie\s+down|lay\s+down|take\s+a\s+(?:shower|bath|nap)|"
    r"go\s+(?:shower|to\s+bed|to\s+sleep)|grab\s+a\s+drink|get\s+water|make\s+coffee|"
    r"read\s+a\s+book|watch\s+tv|use\s+the\s+computer|play\s+(?:guitar|piano)|come\s+here|come\s+closer)\b",
    re.IGNORECASE,
)


def _infer_cue_actor(
    text_span: str,
    full_text: str,
    *,
    is_asterisk: bool = False,
) -> Literal["persona", "character", "both"]:
    span = (text_span or "").strip()
    full = (full_text or "").strip()
    if is_asterisk:
        if re.match(r"^(?:we|both)\b", span, re.IGNORECASE) or re.search(r"\b(?:together|each\s+other)\b", span, re.IGNORECASE):
            return "both"
        return "persona"
    if _MUTUAL_CUE_RE.search(span) or (
        re.search(r"^(?:let'?s|we\b)", full, re.IGNORECASE)
        and not _FIRST_PERSON_SUBJ_RE.search(span)
    ):
        return "both"
    if _CHAR_TARGET_ME_RE.search(span) or _CHAR_TARGET_ME_RE.search(full):
        # Respect explicit first-person subject in span (e.g. "I hug her")
        if not re.match(r"^(?:i|i'm|i'll)\b", span, re.IGNORECASE):
            return "character"
    if _SECOND_PERSON_REQ_RE.search(full) and not _FIRST_PERSON_SUBJ_RE.search(span):
        return "character"
    if _IMPERATIVE_ONLY_RE.search(full) and not _FIRST_PERSON_SUBJ_RE.search(full):
        return "character"
    return "persona"


def _extract_plain_action_cues(player_text: str) -> list[ActionCue]:
    cues: list[ActionCue] = []
    seen: set[str] = set()
    for match in _PLAIN_ACTION_RE.finditer(player_text):
        full_match = match.group(0).strip()
        span = next((g for g in match.groups() if g), full_match).strip()
        key = span.lower()
        if not span or key in seen:
            continue
        seen.add(key)
        cues.append(
            ActionCue(
                actor=_infer_cue_actor(full_match, player_text, is_asterisk=False),
                intent=span,
                requires_object=_infer_object_hint(span),
            )
        )
        if len(cues) >= 3:
            break
    if len(cues) <= 1 and re.search(r"\band\b|\bthen\b", player_text, re.IGNORECASE):
        clauses = [c.strip() for c in _COMPOUND_SPLIT_RE.split(player_text) if c.strip()]
        verb_clauses = [c for c in clauses if _CLAUSE_VERB_RE.search(c)]
        if len(verb_clauses) >= 2:
            cues = [
                ActionCue(
                    actor=_infer_cue_actor(c, player_text, is_asterisk=False),
                    intent=c,
                    requires_object=_infer_object_hint(c),
                )
                for c in verb_clauses[:3]
            ]
    return cues


def _extract_all_action_cues(player_text: str) -> list[ActionCue]:
    """Extract cues from both ``*...*`` spans and outside-asterisk dialogue/text."""
    cues = extract_action_cues(player_text)
    seen = {c.intent.strip().lower() for c in cues if c.intent.strip()}
    outside = _CUE_RE.sub(" ", player_text).strip()
    if outside and len(cues) < 3:
        for plain in _extract_plain_action_cues(outside):
            pkey = plain.intent.strip().lower()
            if pkey and pkey not in seen:
                seen.add(pkey)
                cues.append(plain)
                if len(cues) >= 3:
                    break
    return cues


def extract_action_cues(player_text: str) -> list[ActionCue]:
    """Parse ``*action cue*`` spans (splitting compound clauses) and obvious object hints."""
    cues: list[ActionCue] = []
    for raw in _CUE_RE.findall(player_text):
        raw_clean = raw.strip()
        if not raw_clean:
            continue
        clauses = [c.strip() for c in _COMPOUND_SPLIT_RE.split(raw_clean) if c.strip()]
        if len(clauses) >= 2 and sum(1 for c in clauses if _CLAUSE_VERB_RE.search(c)) >= 2:
            for c in clauses[:3]:
                if _CLAUSE_VERB_RE.search(c):
                    cues.append(
                        ActionCue(
                            actor=_infer_cue_actor(c, raw_clean, is_asterisk=True),
                            intent=c,
                            requires_object=_infer_object_hint(c),
                        )
                    )
        else:
            cues.append(
                ActionCue(
                    actor=_infer_cue_actor(raw_clean, raw_clean, is_asterisk=True),
                    intent=raw_clean,
                    requires_object=_infer_object_hint(raw_clean),
                )
            )
    return cues


def heuristic_classify(player_text: str, scene_context: dict | None = None) -> RouterDecision:
    """Fast local fallback classifier when the router model fails or returns malformed output."""
    cues = _extract_all_action_cues(player_text)
    lower = player_text.lower()
    has_mood = _has_mood_trigger(lower)
    is_retry = bool(_RETRY_ACTION_RE.search(player_text))

    if any(w in lower for w in ("love", "kiss", "propose", "break up", "heartbreak", "confess")):
        return RouterDecision(
            interaction_type="emotional_milestone",
            recommended_tier="premium",
            needs_catalog_lookup=True,
            needs_action=True,
            action_cues=cues,
            needs_state_mutation=True,
            emotional_intensity=3.0,
            reasoning="heuristic emotional milestone",
        )
    if any(
        w in lower
        for w in (
            "spawn sim", "create sim", "generate sim", "makeover",
            "change outfit", "change into", "more revealing outfit",
            "new outfit", "put on a", "wear something", "wear a",
            "switch outfit", "swimwear", "bikini", "pajamas",
            "sleepwear", "formal outfit", "party outfit", "athletic outfit",
        )
    ):
        return RouterDecision(
            interaction_type="cas_request",
            recommended_tier="standard",
            needs_catalog_lookup=True,
            needs_action=True,
            needs_state_mutation=True,
            action_cues=cues,
            reasoning="heuristic CAS request",
        )
    adapters = (scene_context or {}).get("adapters") or []
    if any(a.lower() in lower for a in adapters) or "wickedwhims" in lower:
        return RouterDecision(
            interaction_type="mod_event",
            recommended_tier="standard",
            needs_catalog_lookup=True,
            needs_action=True,
            action_cues=cues,
            needs_state_mutation=True,
            mod_adapter_hint=adapters[0] if adapters else "wickedwhims",
            reasoning="heuristic mod event",
        )
    if cues:
        return RouterDecision(
            interaction_type="physical_scene",
            recommended_tier="standard",
            needs_catalog_lookup=True,
            needs_action=True,
            action_cues=cues,
            needs_state_mutation=has_mood,
            emotional_intensity=1.8 if has_mood else 1.0,
            reasoning="heuristic physical cues",
        )
    if has_mood:
        return RouterDecision(
            interaction_type="casual_banter",
            recommended_tier="standard",
            needs_catalog_lookup=True,
            needs_action=True,
            action_cues=[],
            needs_state_mutation=True,
            emotional_intensity=1.6,
            reasoning="heuristic emotional/mood cue",
        )
    if is_retry:
        return RouterDecision(
            interaction_type="physical_scene",
            recommended_tier="standard",
            needs_catalog_lookup=True,
            needs_action=True,
            action_cues=cues,
            needs_state_mutation=has_mood,
            emotional_intensity=1.5 if has_mood else 1.0,
            reasoning="heuristic retry action",
        )
    return RouterDecision(
        interaction_type="casual_banter",
        recommended_tier="cheap",
        needs_catalog_lookup=False,
        needs_action=False,
        action_cues=[],
        emotional_intensity=0.5,
        reasoning="heuristic casual banter",
    )


async def _classify_with_systemone(
    player_text: str,
    scene_context: dict,
    provider: ProviderConfig,
    router_tier: TierModelConfig,
    systemone: SystemOneClient,
    *,
    recent_turns: list[str] | None = None,
) -> RouterDecision:
    lot = scene_context.get("lot") or {}
    adapters = [str(a) for a in (scene_context.get("adapters") or [])]
    state = {
        "player_input": player_text,
        "lot": lot.get("name", "Lot"),
        "venue": lot.get("venue", "Residential"),
        "sims": [
            {
                "name": s.get("name"),
                "mood": s.get("mood"),
                "friendship": s.get("friendship"),
                "romance": s.get("romance"),
            }
            for s in (scene_context.get("sims") or [])[:6]
        ],
        "nearby_objects": [
            str(o.get("name") or "")
            for o in (scene_context.get("nearby_objects") or [])[:10]
        ],
        "adapters": adapters,
    }
    if recent_turns:
        state["recent_turns"] = list(recent_turns[-4:])
    questions = {
        "interaction_type": {
            "type": "choice",
            "instructions": "Classify the type of Sims 4 roleplay interaction implied by player_input.",
            "criteria": {
                "casual_banter": "Everyday conversation with no major physical action or emotional milestone.",
                "physical_scene": "Involves a physical gesture, animation, posture change, or using a nearby object.",
                "emotional_milestone": "Deep confession, romance milestone, heartbreak, argument, or high emotion.",
                "cas_request": "Request to spawn, create, or makeover a Sim.",
                "mod_event": "Explicitly references a loaded script mod adapter or adult mod event.",
            },
        },
        "recommended_tier": {
            "type": "choice",
            "instructions": "Select the best Dialogue Writer model tier for replying to player_input.",
            "criteria": {
                "cheap": "Quick banter, greetings, or short casual replies.",
                "standard": "Normal roleplay scene with physical cues or moderate detail.",
                "premium": "Complex dramatic scenes, emotional turning points, or deep character prose.",
            },
        },
        "needs_action": {
            "type": "noul",
            "instructions": (
                "Does player_input imply or warrant a physical Sim action, gesture, "
                "object interaction, or animation in the game?"
            ),
        },
        "needs_state_mutation": {
            "type": "noul",
            "instructions": (
                "Does player_input warrant changing Sim mood buffs or friendship/romance scores?"
            ),
        },
        "emotional_intensity": {
            "type": "score",
            "instructions": "Rate the emotional intensity of player_input.",
            "criteria": [
                "Neutral everyday greeting or small talk",
                "Warm, friendly, or lightly expressive moment",
                "Noticeably affectionate, flirtatious, tense, or heartfelt moment",
                "Intense emotional milestone, passion, confession, or conflict",
            ],
        },
    }

    resp = await systemone.decide(
        provider=provider,
        tier=router_tier,
        state=state,
        questions=questions,
    )
    answers = resp.answers

    raw_itype = (answers.get("interaction_type").choice if "interaction_type" in answers else None) or "casual_banter"
    itype = raw_itype if raw_itype in _VALID_INTERACTION_TYPES else "casual_banter"

    raw_tier = (answers.get("recommended_tier").choice if "recommended_tier" in answers else None) or "standard"
    rec_tier = raw_tier if raw_tier in _VALID_TIERS else "standard"

    cues = _extract_all_action_cues(player_text)
    action_ans = answers.get("needs_action")
    action_prob = float(action_ans.noul) if (action_ans and action_ans.noul is not None) else 0.0
    is_retry = bool(_RETRY_ACTION_RE.search(player_text))
    needs_action = (action_prob >= 0.5) or bool(cues) or is_retry

    score_ans = answers.get("emotional_intensity")
    intensity = float(score_ans.score) if (score_ans and score_ans.score is not None) else 0.0

    mut_ans = answers.get("needs_state_mutation")
    mut_prob = float(mut_ans.noul) if (mut_ans and mut_ans.noul is not None) else 0.0
    needs_mutation = (
        (mut_prob >= 0.5)
        or (itype == "emotional_milestone")
        or (intensity >= 1.5)
        or _has_mood_trigger(player_text.lower())
    )

    mod_hint = None
    if itype == "mod_event":
        mod_hint = adapters[0] if adapters else ("wickedwhims" if "wicked" in player_text.lower() else None)

    return RouterDecision(
        interaction_type=itype,  # type: ignore[arg-type]
        recommended_tier=rec_tier,  # type: ignore[arg-type]
        needs_catalog_lookup=bool(needs_action or needs_mutation),
        needs_action=needs_action,
        action_cues=cues,
        needs_state_mutation=needs_mutation,
        emotional_intensity=intensity,
        mod_adapter_hint=mod_hint,
        reasoning=f"jev({resp.model}): tier={rec_tier}, intensity={intensity:.2f}",
    )


async def classify_turn(
    player_text: str,
    scene_context: dict,
    config: RoleplayConfig,
    llm: LLMClient,
    *,
    systemone: SystemOneClient | None = None,
    recent_turns: list[str] | None = None,
) -> RouterDecision:
    """Classify the turn and extract action cues via Jev System One or an OpenAI-compat router LLM."""
    profile = config.current_profile()
    router_tier = profile.router
    provider = config.providers.get(router_tier.provider)
    if provider is None:
        return heuristic_classify(player_text, scene_context)

    if is_decision_protocol(provider):
        try:
            client = systemone
            if client is None:
                from .systemone import SystemOneClient

                client = SystemOneClient()
            return await _classify_with_systemone(
                player_text,
                scene_context,
                provider,
                router_tier,
                client,
                recent_turns=recent_turns,
            )
        except Exception:  # noqa: BLE001 - safe fallback keeps turn responsive
            return heuristic_classify(player_text, scene_context)

    lot_name = (scene_context.get("lot") or {}).get("name", "Lot")
    adapters = scene_context.get("adapters") or []
    prompt = (
        "Classify the player's Sims 4 roleplay input into JSON ONLY with keys:\n"
        'interaction_type ("casual_banter"|"emotional_milestone"|"physical_scene"|"cas_request"|"mod_event"), '
        'recommended_tier ("cheap"|"standard"|"premium"), '
        "needs_catalog_lookup (bool), "
        "needs_action (bool), "
        'action_cues (list of {"actor":"persona"|"character"|"both","intent":str,"requires_object":str|null}), '
        "needs_state_mutation (bool), mod_adapter_hint (str|null), reasoning (str).\n"
        f"Lot: {lot_name}. Loaded adapters: {adapters}.\n"
    )

    try:
        resp = await llm.chat(
            provider=provider,
            tier=router_tier,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": player_text},
            ],
            response_format={"type": "json_object"},
        )
        raw_text = resp.content.strip()
        fence = _JSON_FENCE_RE.search(raw_text)
        if fence:
            raw_text = fence.group(1)
        data = json.loads(raw_text)
        return RouterDecision.model_validate(data)
    except Exception:  # noqa: BLE001 - safe fallback keeps turn responsive
        return heuristic_classify(player_text, scene_context)
