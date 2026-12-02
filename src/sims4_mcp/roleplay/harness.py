"""Headless SillyTavern + Marinara turn execution pipeline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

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
    find_character_card,
    find_persona,
)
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
    actions_dispatched: list[dict[str, Any]] = Field(default_factory=list)
    mutations_applied: list[dict[str, Any]] = Field(default_factory=list)
    worldbook_hits: list[str] = Field(default_factory=list)
    usage: dict[str, int] = Field(default_factory=dict)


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
        catalog.seed_builtin_fallback_catalog()

    def _load_persona(self, persona_id: str | None) -> PersonaProfile:
        pid = persona_id or self.config.active_persona
        try:
            return find_persona(pid, self.home)
        except FileNotFoundError:
            return PersonaProfile(persona_id=pid, name="Alex", sim_id=1001)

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
            res = catalog.search_catalog(combined_q, kind="interaction", limit=5)
            hits = res.get("results") or []
            _append_hits(hits)
            if len(hits) < 2 and cue.requires_object:
                extra = catalog.search_catalog(cue.requires_object, kind="interaction", limit=3)
                _append_hits(extra.get("results") or [])
        if decision.needs_state_mutation:
            for hit in catalog.search_catalog("happy flirty", kind="buff", limit=3).get("results") or []:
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
    ) -> tuple[str, str, str, dict[str, int]]:
        resp = await self.llm.chat(
            provider=provider_cfg,
            tier=tier_cfg,
            messages=messages,
        )
        text = resp.content.strip() or "*smiles softly and pauses*"
        return (
            text,
            resp.model or tier_cfg.model,
            tier_cfg.provider,
            dict(resp.usage or {}),
        )

    async def _run_action_recognizer(
        self,
        *,
        messages: list[dict[str, Any]],
        tier_cfg: TierModelConfig,
        provider_cfg: ProviderConfig,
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
                    tool_out = await self._run_tool(tc.name, tc.arguments)
                    if tc.name == "execute_sim_actions":
                        actions_dispatched.extend(tool_out.get("results") or tc.arguments.get("actions") or [])
                    elif tc.name == "mutate_game_state":
                        mutations_applied.append(tool_out)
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
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        interactions: list[dict[str, Any]] = []
        seen_inter: set[int] = set()

        def _add_interactions(query: str, limit: int) -> None:
            if not query.strip() or len(interactions) >= 25:
                return
            hits = catalog.search_catalog(query, kind="interaction", limit=limit).get("results") or []
            for hit in hits:
                hid = int(hit["id"])
                if hid not in seen_inter:
                    seen_inter.add(hid)
                    interactions.append(hit)
                    if len(interactions) >= 25:
                        break

        for cue in decision.action_cues:
            _add_interactions(cue.requires_object or cue.intent, 6)
        _add_interactions(player_text, 8)
        for obj in (scene.get("nearby_objects") or [])[:4]:
            _add_interactions(str(obj.get("name") or ""), 2)
        _add_interactions("smile chat hug flirt wave nod sit drink", 10)

        buffs: list[dict[str, Any]] = []
        seen_buffs: set[int] = set()

        def _add_buffs(query: str, limit: int) -> None:
            if not query.strip() or len(buffs) >= 12:
                return
            hits = catalog.search_catalog(query, kind="buff", limit=limit).get("results") or []
            for hit in hits:
                hid = int(hit["id"])
                if hid not in seen_buffs:
                    seen_buffs.add(hid)
                    buffs.append(hit)
                    if len(buffs) >= 12:
                        break

        _add_buffs(player_text, 4)
        _add_buffs("happy flirty confident sad embarrassed", 10)
        return interactions, buffs

    @staticmethod
    def _build_sim_action_payload(
        hit: dict[str, Any],
        *,
        actor_sim_id: int,
        other_sim_id: int,
        scene: dict[str, Any],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sim_id": actor_sim_id,
            "affordance_id": int(hit["id"]),
            "fallback_gesture": "mixer_social_Smile",
            "fallback_affordance_id": 25824,
        }
        target_type = str(hit.get("target_type") or "")
        if target_type == "object":
            hit_words = {
                w.lower()
                for w in (
                    str(hit.get("display_name") or "").split()
                    + str(hit.get("name") or "").replace("_", " ").split()
                    + [str(t) for t in (hit.get("tags") or [])]
                )
                if len(w) >= 3
            }
            matched_obj_id = None
            for obj in scene.get("nearby_objects") or []:
                obj_blob = " ".join(
                    [str(obj.get("name") or "")] + [str(t) for t in (obj.get("tags") or [])]
                ).lower()
                if any(tok in obj_blob for tok in hit_words):
                    matched_obj_id = obj.get("object_id")
                    break
            if matched_obj_id is not None:
                payload["target_object_id"] = int(matched_obj_id)
            else:
                tags = [str(t).lower() for t in (hit.get("tags") or []) if str(t).strip()]
                payload["target_object_tag"] = tags[0] if tags else str(hit.get("display_name") or "").lower()
        elif target_type == "sim":
            payload["target_sim_id"] = other_sim_id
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
            interactions, buffs = await asyncio.to_thread(
                self._gather_jev_action_candidates,
                player_text=player_text,
                scene=scene,
                decision=decision,
            )
            inter_by_key = {f"id_{int(h['id'])}": h for h in interactions}
            buff_by_key = {f"id_{int(b['id'])}": int(b["id"]) for b in buffs}

            state = {
                "persona": {"name": persona.name, "sim_id": p_sim_id},
                "character": {"name": card.name, "sim_id": c_sim_id},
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

            inter_options = {
                f"id_{int(h['id'])}": f"{h['display_name']} ({h['name']}, target={h['target_type']})"
                for h in interactions
            }
            buff_options = {
                f"id_{int(b['id'])}": f"{b['display_name']} ({b['name']})"
                for b in buffs
            }
            questions: dict[str, dict[str, Any]] = {
                "persona_action": {
                    "type": "choice",
                    "instructions": f"Pick the physical Sims 4 interaction for {persona.name}, or none.",
                    "criteria": {
                        "none": "No physical action for the player Sim",
                        **inter_options,
                    },
                },
                "character_action": {
                    "type": "choice",
                    "instructions": f"Pick the physical Sims 4 interaction for {card.name}, or none.",
                    "criteria": {
                        "none": "No physical action for the character Sim",
                        **inter_options,
                    },
                },
                "character_buff": {
                    "type": "choice",
                    "instructions": f"Pick a mood buff for {card.name} matching this turn, or none.",
                    "criteria": {
                        "none": "No mood buff change",
                        **buff_options,
                    },
                },
                "friendship_delta": {
                    "type": "choice",
                    "instructions": "Select how friendship changes on this turn.",
                    "criteria": {
                        "down": "Unfriendly, rude, or tense (-4)",
                        "none": "Neutral friendship (0)",
                        "up_small": "Warm or friendly (+3)",
                        "up_large": "Deeply bonding (+7)",
                    },
                },
                "romance_delta": {
                    "type": "choice",
                    "instructions": "Select how romance changes on this turn.",
                    "criteria": {
                        "down": "Rejection or awkward romance (-4)",
                        "none": "Non-romantic (0)",
                        "up_small": "Flirty or affectionate (+4)",
                        "up_large": "Passionate or romantic milestone (+9)",
                    },
                },
            }

            resp = await self.systemone.decide(
                provider=provider_cfg,
                tier=tier_cfg,
                state=state,
                questions=questions,
            )
            answers = resp.answers

            chosen_actions: list[dict[str, Any]] = []
            p_choice = answers.get("persona_action").choice if "persona_action" in answers else None
            if p_choice and p_choice in inter_by_key:
                chosen_actions.append(
                    self._build_sim_action_payload(
                        inter_by_key[p_choice],
                        actor_sim_id=p_sim_id,
                        other_sim_id=c_sim_id,
                        scene=scene,
                    )
                )
            c_choice = answers.get("character_action").choice if "character_action" in answers else None
            if c_choice and c_choice in inter_by_key:
                chosen_actions.append(
                    self._build_sim_action_payload(
                        inter_by_key[c_choice],
                        actor_sim_id=c_sim_id,
                        other_sim_id=p_sim_id,
                        scene=scene,
                    )
                )

            if chosen_actions:
                act_out = await self._run_tool("execute_sim_actions", {"actions": chosen_actions})
                actions_dispatched.extend(act_out.get("results") or chosen_actions)

            f_map = {"down": -4, "none": 0, "up_small": 3, "up_large": 7}
            r_map = {"down": -4, "none": 0, "up_small": 4, "up_large": 9}
            f_choice = (answers.get("friendship_delta").choice if "friendship_delta" in answers else None) or "none"
            r_choice = (answers.get("romance_delta").choice if "romance_delta" in answers else None) or "none"
            f_val = f_map.get(f_choice, 0)
            r_val = r_map.get(r_choice, 0)

            rel_deltas: dict[str, int] = {}
            if f_val:
                rel_deltas["friendship"] = f_val
            if r_val:
                rel_deltas["romance"] = r_val

            b_choice = answers.get("character_buff").choice if "character_buff" in answers else None
            add_buffs = [buff_by_key[b_choice]] if b_choice and b_choice in buff_by_key else []

            if rel_deltas or add_buffs:
                mut_args: dict[str, Any] = {
                    "sim_id": c_sim_id,
                    "target_sim_id": p_sim_id,
                }
                if rel_deltas:
                    mut_args["relationship_deltas"] = rel_deltas
                if add_buffs:
                    mut_args["add_buffs"] = add_buffs
                mut_out = await self._run_tool("mutate_game_state", mut_args)
                mutations_applied.append(mut_out)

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
    ) -> TurnResult:
        persona = self._load_persona(persona_id)
        card = self._load_card(card_id)
        p_sim_id = actor_sim_id or persona.sim_id or 1001
        c_sim_id = target_sim_id or card.sidecar.sim_id or 2001

        scene = await self.bridge.call_async(
            "get_scene_context",
            {"actor_sim_id": p_sim_id, "target_sim_id": c_sim_id, "radius": 16.0},
            timeout=6.0,
        )
        if scene.get("ok") is False or (not scene.get("ok") and "sims" not in scene):
            scene = {"ok": True, "lot": {"name": "Offline Lot"}, "sims": [], "nearby_objects": [], "adapters": []}

        scene_sims = scene.get("sims") or []
        live_ids = [int(s["sim_id"]) for s in scene_sims if s.get("sim_id")]
        if live_ids:
            if p_sim_id not in live_ids:
                p_sim_id = live_ids[0]
            if c_sim_id not in live_ids:
                c_sim_id = next((sid for sid in live_ids if sid != p_sim_id), live_ids[0])

        decision = await classify_turn(
            player_text,
            scene,
            self.config,
            self.llm,
            systemone=self.systemone,
        )

        session_key = f"{persona.persona_id}__{card.card_id}"
        store = SessionStore(session_key, self.home)
        mem = store.load_memory()
        history = store.recent_turns(self.config.memory.history_window)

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
        pre_resolved = await asyncio.to_thread(self._pre_resolve_catalog, decision)
        preset = load_director_preset(self.config.director_preset, self.home)
        director_block = format_director_block(preset, self.config.ui.reply_ui_mode)

        system_parts = [
            director_block,
            f"[Player Persona: {persona.name}]\n{persona.description}\nTraits: {', '.join(persona.traits)}",
            f"[Character Card: {card.name}]\nDescription: {card.description}\nPersonality: {card.personality}\nScenario: {card.scenario}",
        ]
        if card.system_prompt:
            system_parts.append(card.system_prompt)
        if wb_entries:
            wb_text = "\n".join(f"- {e.comment or 'Lore'}: {e.content}" for e in wb_entries)
            system_parts.append(f"[Active Worldbook Lore]\n{wb_text}")
        if mem.rolling_summary:
            system_parts.append(f"[Memory Summary]\n{mem.rolling_summary}")
        system_parts.append(f"[Live Sims 4 Scene]\n{self._compact_scene_brief(scene, p_sim_id, c_sim_id)}")

        dialogue_messages: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(system_parts)}]
        for t in history:
            dialogue_messages.append({"role": "user" if t.role == "user" else "assistant", "content": t.content})
        if card.post_history_instructions:
            dialogue_messages.append({"role": "system", "content": card.post_history_instructions})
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

        if is_decision_protocol(action_provider):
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
            )
        else:
            action_coro = self._run_action_recognizer(
                messages=action_messages,
                tier_cfg=action_tier,
                provider_cfg=action_provider,
            )

        (final_text, model_used, provider_used, dlg_usage), (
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

        # Persist turn + Marinara memory
        user_turn = TurnRecord(role="user", speaker=persona.name, content=player_text)
        char_turn = TurnRecord(
            role="assistant",
            speaker=card.name,
            content=final_text,
            actions=actions_dispatched,
            mutations=mutations_applied,
            router_tier=decision.recommended_tier,
        )
        store.append_turn(user_turn)
        store.append_turn(char_turn)

        mem.beat_count += 1
        mem.turns_since_summary += 1
        mem.total_prompt_tokens += total_prompt
        mem.total_completion_tokens += total_completion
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
            actions_dispatched=actions_dispatched,
            mutations_applied=mutations_applied,
            worldbook_hits=[e.comment or str(e.uid) for e in wb_entries],
            usage={"prompt_tokens": total_prompt, "completion_tokens": total_completion},
        )
