"""Fast Decision / Router Model classifier for dynamic model-tier selection."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field

from .config import RoleplayConfig
from .llm_client import LLMClient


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
    action_cues: list[ActionCue] = Field(default_factory=list)
    needs_state_mutation: bool = False
    mod_adapter_hint: str | None = None
    reasoning: str = ""


_CUE_RE = re.compile(r"\*([^*]+)\*")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def heuristic_classify(player_text: str, scene_context: dict | None = None) -> RouterDecision:
    """Fast local fallback classifier when the router LLM fails or returns malformed output."""
    cues_raw = _CUE_RE.findall(player_text)
    lower = player_text.lower()
    cues: list[ActionCue] = []
    for raw in cues_raw:
        rl = raw.lower()
        req_obj = None
        for obj in ("water", "coffee", "tea", "sofa", "chair", "bed", "bar", "book"):
            if obj in rl:
                req_obj = obj
                break
        cues.append(ActionCue(actor="persona", intent=raw.strip(), requires_object=req_obj))

    if any(w in lower for w in ("love", "kiss", "propose", "break up", "heartbreak", "confess")):
        return RouterDecision(
            interaction_type="emotional_milestone",
            recommended_tier="premium",
            needs_catalog_lookup=True,
            action_cues=cues,
            needs_state_mutation=True,
            reasoning="heuristic emotional milestone",
        )
    if any(w in lower for w in ("spawn sim", "create sim", "generate sim", "makeover")):
        return RouterDecision(
            interaction_type="cas_request",
            recommended_tier="standard",
            needs_catalog_lookup=True,
            action_cues=cues,
            reasoning="heuristic CAS request",
        )
    adapters = (scene_context or {}).get("adapters") or []
    if any(a.lower() in lower for a in adapters) or "wickedwhims" in lower:
        return RouterDecision(
            interaction_type="mod_event",
            recommended_tier="standard",
            needs_catalog_lookup=True,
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
            action_cues=cues,
            reasoning="heuristic physical cues",
        )
    return RouterDecision(
        interaction_type="casual_banter",
        recommended_tier="cheap",
        needs_catalog_lookup=False,
        action_cues=[],
        reasoning="heuristic casual banter",
    )


async def classify_turn(
    player_text: str,
    scene_context: dict,
    config: RoleplayConfig,
    llm: LLMClient,
) -> RouterDecision:
    """Invoke the fast/cheap router model to classify the turn and extract action cues."""
    profile = config.current_profile()
    router_tier = profile.router
    provider = config.providers.get(router_tier.provider)
    if provider is None:
        return heuristic_classify(player_text, scene_context)

    lot_name = (scene_context.get("lot") or {}).get("name", "Lot")
    adapters = scene_context.get("adapters") or []
    prompt = (
        "Classify the player's Sims 4 roleplay input into JSON ONLY with keys:\n"
        'interaction_type ("casual_banter"|"emotional_milestone"|"physical_scene"|"cas_request"|"mod_event"), '
        'recommended_tier ("cheap"|"standard"|"premium"), '
        "needs_catalog_lookup (bool), "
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
