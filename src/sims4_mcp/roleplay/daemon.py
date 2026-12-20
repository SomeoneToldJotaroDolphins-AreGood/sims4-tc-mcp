"""Headless Sims 4-ST background daemon (``sims4-st-daemon``)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import traceback
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..live_bridge.session_client import (
    BridgeRPCClient,
    BridgeSessionHub,
    set_active_hub,
)
from ..tuning import catalog
from .cards import (
    build_cas_blueprint,
    build_persona_from_scene_sim,
    describe_card_look_for_ai,
    find_character_card,
    find_persona,
    import_character_card_file,
    list_characters,
    list_personas,
    restore_character_card,
    save_character_look,
    summarize_character_look,
    update_character_look,
)
from . import card_adapter, cas_generator, facial, tray
from .config import RoleplayConfig, init_workspace, load_config, load_env_file, resolve_home, save_config
from .harness import RoleplayHarness
from .llm_client import DryRunLLMClient, LLMClient, OpenAICompatClient
from .memory import SessionStore
from .model_selector import apply_model_to_tier, fetch_provider_models
from .worldbook import list_worldbooks

_ALL_TIERS: tuple[str, ...] = ("router", "action_recognizer", "cheap", "standard", "premium", "summarizer")
_DIALOGUE_TIERS: tuple[str, ...] = ("cheap", "standard", "premium")
_MODEL_CACHE_TTL_S = 300.0


def append_daemon_log(home: Path | str | None, message: str) -> None:
    """Append a timestamped diagnostic line to ``<home>/daemon.log`` safely."""
    try:
        rp_home = resolve_home(home)
        rp_home.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with (rp_home / "daemon.log").open("a", encoding="utf-8") as fh:
            for line in message.rstrip().splitlines() or [""]:
                fh.write(f"[{stamp}] {line}\n")
    except OSError:
        pass


class RoleplayDaemon:
    """Runs the loopback IPC hub and dispatches game events through ``RoleplayHarness``."""

    def __init__(
        self,
        *,
        home: Path | str | None = None,
        config: RoleplayConfig | None = None,
        llm: LLMClient | None = None,
        host: str | None = None,
        port: int | None = None,
        control_port: int | None = None,
        profile: str | None = None,
        ui_mode: str | None = None,
        dry_run: bool = False,
    ) -> None:
        self.home = init_workspace(home)
        load_env_file(self.home)
        self.config = config or load_config(self.home)
        if profile and profile in self.config.profiles:
            self.config.active_profile = profile
        if ui_mode in ("hud", "notification", "modal"):
            self.config.ui.reply_ui_mode = ui_mode  # type: ignore[assignment]
        if dry_run:
            self.config.active_profile = "dry_run"
        self.llm: LLMClient | None = DryRunLLMClient() if (dry_run or llm is None and self.config.active_profile == "dry_run") else llm

        bhost = host or self.config.bridge.host
        bport = port if port is not None else self.config.bridge.port
        cport = control_port if control_port is not None else self.config.bridge.control_port

        self.hub = BridgeSessionHub(
            host=bhost,
            port=bport,
            control_port=cport,
            token=self.config.bridge.token,
            on_event=self.handle_event,
            on_control=self.handle_control,
            ui_mode=self.config.ui.reply_ui_mode,
            observe_player_actions=self.config.ui.react_to_game_actions,
            observe_cooldown_s=min(3.0, self.config.ui.game_action_cooldown_s),
        )
        self.rpc_client = BridgeRPCClient(hub=self.hub, token=self.config.bridge.token)
        self.harness = RoleplayHarness(
            config=self.config,
            bridge=self.rpc_client,
            home=self.home,
            llm=self.llm,
        )
        self._model_catalog_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._turn_lock = asyncio.Lock()
        self._chat_in_flight_count: int = 0
        self._pending_game_action: dict[str, Any] | None = None
        self._last_game_action_ts: float = 0.0
        self._selected_target_sim_id: int | None = None
        self._hud_event_seq: int = 0
        self._hud_events: deque[dict[str, Any]] = deque(maxlen=64)

    @property
    def _chat_in_flight(self) -> bool:
        return self._chat_in_flight_count > 0

    @_chat_in_flight.setter
    def _chat_in_flight(self, value: bool) -> None:
        if value:
            self._chat_in_flight_count += 1
        elif self._chat_in_flight_count > 0:
            self._chat_in_flight_count -= 1

    def _emit_hud_event(self, event_type: str, data: dict[str, Any]) -> int:
        self._hud_event_seq += 1
        self._hud_events.append({
            "seq": self._hud_event_seq,
            "type": event_type,
            "data": data,
            "ts": time.time(),
        })
        return self._hud_event_seq

    def _log(self, message: str) -> None:
        append_daemon_log(self.home, message)

    async def start(self) -> None:
        set_active_hub(self.hub)
        await self.hub.start()
        self._log(
            f"daemon started host={self.hub.host} port={self.hub.actual_port} "
            f"control_port={self.hub.actual_control_port} "
            f"profile={self.config.active_profile} ui_mode={self.config.ui.reply_ui_mode}"
        )

    async def stop(self) -> None:
        self._log("daemon stopping")
        set_active_hub(None)
        await self.hub.stop()

    def _status_payload(self) -> dict:
        profile = self.config.current_profile()
        providers_info = {
            name: {
                "protocol": prov.protocol,
                "base_url": prov.base_url,
                "has_key": bool((not prov.api_key_env) or os.environ.get(prov.api_key_env, "").strip()),
            }
            for name, prov in self.config.providers.items()
        }
        active_tiers = {
            tier_name: {
                "provider": tc.provider,
                "model": tc.model,
                "temperature": tc.temperature,
                "max_tokens": tc.max_tokens,
                "reasoning_effort": tc.reasoning_effort,
            }
            for tier_name in _ALL_TIERS
            for tc in (getattr(profile, tier_name),)
        }
        return {
            "ok": True,
            "connected": self.hub.is_connected,
            "profile": self.config.active_profile,
            "ui_mode": self.config.ui.reply_ui_mode,
            "react_to_game_actions": self.config.ui.react_to_game_actions,
            "game_action_scope": self.config.ui.game_action_scope,
            "game_action_cooldown_s": self.config.ui.game_action_cooldown_s,
            "selected_target_sim_id": self._selected_target_sim_id,
            "latest_event_seq": self._hud_event_seq,
            "active_character": self.config.active_character,
            "active_persona": self.config.active_persona,
            "characters": [c.card_id for c in list_characters(self.home)],
            "personas": [p.persona_id for p in list_personas(self.home)],
            "profiles": list(self.config.profiles.keys()),
            "providers": providers_info,
            "active_tiers": active_tiers,
            "adapters": self.hub.adapters,
        }

    def _fallback_models_for_provider(self, provider_name: str) -> list[dict[str, Any]]:
        seen: set[str] = set()
        fallback: list[dict[str, Any]] = []
        for prof in self.config.profiles.values():
            for tier_name in _ALL_TIERS:
                tc = getattr(prof, tier_name)
                if tc.provider == provider_name and tc.model and tc.model not in seen:
                    seen.add(tc.model)
                    fallback.append(
                        {
                            "id": tc.model,
                            "name": tc.model,
                            "owned_by": provider_name,
                            "context_length": None,
                            "prompt_price": None,
                            "completion_price": None,
                            "currency": "USD",
                            "unit": "1M",
                            "tool_calling": tier_name == "action_recognizer",
                            "reasoning": False,
                            "vision": False,
                            "available": True,
                            "provider": provider_name,
                        }
                    )
        return fallback

    async def handle_control(self, method: str, params: dict) -> dict | None:
        """Handle local HUD/CLI control-plane requests (`daemon.*`)."""
        if not method.startswith("daemon."):
            return None

        if method == "daemon.status":
            return self._status_payload()

        if method == "daemon.scene":
            bound_sid = self.harness.get_bound_sim_id(self.config.active_character)
            if self.hub.is_connected:
                ctx_params: dict[str, Any] = {"radius": float(params.get("radius") or 32.0)}
                if bound_sid is not None:
                    ctx_params["target_sim_id"] = int(bound_sid)
                scene = await self.hub.rpc(
                    "get_scene_context",
                    ctx_params,
                    timeout=4.0,
                )
            else:
                scene = {"ok": False, "sims": [], "lot": {}}
            try:
                active_card = find_character_card(self.config.active_character, self.home)
                active_char_name = active_card.name
                active_char_look = summarize_character_look(active_card, self.home)
            except FileNotFoundError:
                active_char_name = self.config.active_character
                active_char_look = {"has_saved_look": False, "source_name": "", "outfit_count": 0, "slots": [], "path": ""}
            active_persona_profile: dict[str, Any] | None = None
            sims_list = scene.get("sims") or [] if isinstance(scene, dict) else []
            if self.config.sync_persona_with_active_sim and sims_list:
                active_sid = int(scene.get("active_sim_id") or 0)
                active_entry = None
                for s in sims_list:
                    if s.get("is_active") or (active_sid and int(s.get("sim_id") or 0) == active_sid):
                        active_entry = s
                        break
                if active_entry is None:
                    active_entry = sims_list[0]
                try:
                    base_persona = find_persona(self.config.active_persona, self.home)
                except FileNotFoundError:
                    from .cards import PersonaProfile

                    base_persona = PersonaProfile(persona_id=self.config.active_persona, name="Alex", sim_id=1001)
                active_persona_profile = build_persona_from_scene_sim(base_persona, active_entry).model_dump()
            return {
                **self._status_payload(),
                "scene": scene,
                "bound_target_sim_id": bound_sid,
                "active_character_name": active_char_name,
                "active_character_look": active_char_look,
                "active_persona_profile": active_persona_profile,
                "sync_persona_with_active_sim": self.config.sync_persona_with_active_sim,
            }

        if method == "daemon.chat":
            text = str(params.get("text") or "").strip()
            if not text:
                return {"ok": False, "error": "empty_text"}
            if params.get("target_sim_id"):
                self._selected_target_sim_id = int(params["target_sim_id"])
            t0 = time.monotonic()
            self._log(
                f"daemon.chat start len={len(text)} profile={self.config.active_profile} "
                f"card={params.get('card_id') or self.config.active_character}"
            )
            self._pending_game_action = None
            self._chat_in_flight = True
            try:
                async with self._turn_lock:
                    result = await self.harness.process_turn(
                        text,
                        actor_sim_id=params.get("actor_sim_id"),
                        target_sim_id=params.get("target_sim_id"),
                        card_id=params.get("card_id"),
                        persona_id=params.get("persona_id"),
                        suppress_game_reply=(self.config.ui.reply_ui_mode == "hud"),
                    )
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                acts = result.actions_dispatched
                if acts:
                    fail_reasons = [
                        str(a.get("reason") or "failed")
                        for a in acts
                        if a.get("status") == "failed"
                    ]
                    ok_count = len(acts) - len(fail_reasons)
                    if fail_reasons:
                        acts_summary = f"{len(acts)}(ok:{ok_count},fail:{len(fail_reasons)}:{fail_reasons[0]})"
                    else:
                        first_act_lbl = str(acts[0].get("affordance") or acts[0].get("affordance_display_name") or acts[0].get("intent") or "").strip()
                        acts_summary = f"{len(acts)}(ok:{ok_count}:{first_act_lbl})" if first_act_lbl else f"{len(acts)}(ok:{ok_count})"
                else:
                    acts_summary = "0"
                muts = result.mutations_applied
                if muts:
                    m_parts: list[str] = []
                    for m in muts:
                        mood_lbl = str(m.get("mood_requested") or m.get("current_mood") or "").strip()
                        buffs_added = m.get("buffs_added") or []
                        buffs_missing = m.get("buffs_missing") or []
                        bits = []
                        if mood_lbl:
                            bits.append(f"mood={mood_lbl}")
                        if buffs_added:
                            bits.append(f"+{len(buffs_added)}b")
                        if buffs_missing:
                            bits.append(f"miss={len(buffs_missing)}")
                        if bits:
                            m_parts.append(",".join(bits))
                    muts_summary = f"{len(muts)}(" + ";".join(m_parts) + ")" if m_parts else str(len(muts))
                else:
                    muts_summary = "0"
                rdec = result.router_decision
                look_cat = (result.char_outfit_category or "everyday").lower()
                look_txt = (result.char_look_summary or "none")[:48].replace("\n", " ")
                self._log(
                    f"daemon.chat ok elapsed_ms={elapsed_ms:.0f} "
                    f"target={result.speaker_sim_id} "
                    f"router={rdec.interaction_type}/{rdec.recommended_tier}/act={rdec.needs_action}/cues={len(rdec.action_cues)} "
                    f"model={result.model_used} action_model={result.action_model_used} "
                    f"reply_len={len(result.reply_text)} "
                    f"tokens={result.usage.get('prompt_tokens', 0)}/{result.usage.get('completion_tokens', 0)} "
                    f"actions={acts_summary} "
                    f"mutations={muts_summary} "
                    f"look={look_cat}:{result.char_live_parts_count}p:{look_txt} "
                    f"dialogue_warning={result.dialogue_warning or 'none'} "
                    f"action_error={result.action_error or 'none'}"
                )
                return {"ok": True, **result.model_dump()}
            except Exception as exc:  # noqa: BLE001
                self._log(f"daemon.chat error: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            finally:
                self._chat_in_flight = False

        if method == "daemon.poll_updates":
            after_seq = int(params.get("after_seq") or 0)
            events = [ev for ev in self._hud_events if ev["seq"] > after_seq]
            return {
                "ok": True,
                "latest_seq": self._hud_event_seq,
                "events": events,
            }

        if method == "daemon.select_target":
            raw_tid = params.get("target_sim_id")
            self._selected_target_sim_id = int(raw_tid) if raw_tid else None
            return {
                "ok": True,
                "selected_target_sim_id": self._selected_target_sim_id,
            }

        if method == "daemon.set_react_mode":
            if "enabled" in params and params.get("enabled") is not None:
                self.config.ui.react_to_game_actions = bool(params["enabled"])
            elif params.get("toggle"):
                self.config.ui.react_to_game_actions = not self.config.ui.react_to_game_actions
            raw_scope = params.get("scope")
            if raw_scope in ("all_nearby", "character_only"):
                self.config.ui.game_action_scope = raw_scope  # type: ignore[assignment]
            if params.get("cooldown_s") is not None:
                self.config.ui.game_action_cooldown_s = max(0.0, float(params["cooldown_s"]))
            self.hub.observe_player_actions = self.config.ui.react_to_game_actions
            self.hub.observe_cooldown_s = min(3.0, self.config.ui.game_action_cooldown_s)
            if bool(params.get("persist", False)):
                save_config(self.config, self.home)
            if self.hub.is_connected:
                await self.hub.rpc(
                    "set_action_observer",
                    {
                        "enabled": self.hub.observe_player_actions,
                        "cooldown_s": self.hub.observe_cooldown_s,
                    },
                    timeout=3.0,
                )
            self._log(
                f"daemon.set_react_mode enabled={self.config.ui.react_to_game_actions} "
                f"scope={self.config.ui.game_action_scope} "
                f"cooldown_s={self.config.ui.game_action_cooldown_s}"
            )
            return self._status_payload()

        if method == "daemon.spawn_card":
            cid = str(params.get("card_id") or self.config.active_character)
            try:
                card = find_character_card(cid, self.home)
                bp = build_cas_blueprint(
                    card,
                    mode=str(params.get("mode") or "spawn"),
                    home=self.home,
                    force_new=bool(params.get("force_new", False)),
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            res = await self.hub.rpc("generate_sim_from_card", bp)
            if isinstance(res, dict) and res.get("sim_id"):
                self.harness.bind_card_sim(card.card_id, int(res["sim_id"]))
            return res

        if method == "daemon.save_look":
            cid = str(params.get("card_id") or self.config.active_character)
            sim_id = int(params.get("sim_id") or 0)
            if not sim_id:
                return {"ok": False, "error": "missing sim_id"}
            try:
                card = find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}
            res = await self.hub.rpc("capture_sim_appearance", {"sim_id": sim_id})
            if not isinstance(res, dict) or not res.get("ok"):
                return res if isinstance(res, dict) else {"ok": False, "error": "capture_failed"}
            appearance = dict(res.get("appearance") or {})
            if appearance.get("facial_attributes_b64") and not appearance.get("facial_sliders"):
                try:
                    appearance["facial_sliders"] = facial.decode_facial_attributes(appearance["facial_attributes_b64"])
                except ValueError:
                    pass
            from .appearance import format_appearance_deterministic

            det_full, det_outfit = format_appearance_deterministic(
                "EVERYDAY",
                appearance.get("cas_parts_by_slot") or {},
                physique=str(appearance.get("physique") or ""),
            )
            look_payload = {
                **appearance,
                "source_sim_id": int(res.get("sim_id") or sim_id),
                "source_name": str(res.get("full_name") or ""),
                "outfit_count": int(res.get("outfit_count") or 0),
            }
            if det_full:
                look_payload["appearance_summary"] = det_full
            if det_outfit:
                look_payload["outfit_summary"] = det_outfit
            look_path = save_character_look(
                card.card_id,
                look_payload,
                self.home,
                look_file=card.sidecar.look_file,
            )
            self.harness.bind_card_sim(card.card_id, int(res.get("sim_id") or sim_id))
            return {
                "ok": True,
                "card_id": card.card_id,
                "sim_id": int(res.get("sim_id") or sim_id),
                "look_path": str(look_path),
                "summary": summarize_character_look(card, self.home),
            }

        if method == "daemon.get_look":
            cid = str(params.get("card_id") or self.config.active_character)
            try:
                card = find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}
            return describe_card_look_for_ai(
                card,
                self.home,
                include_blobs=bool(params.get("include_blobs", False)),
            )

        if method == "daemon.edit_look":
            cid = str(params.get("card_id") or self.config.active_character)
            try:
                card = find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}
            look_path, updated = update_character_look(
                card,
                appearance=params.get("appearance"),
                cas_parts_by_slot=params.get("cas_parts_by_slot"),
                outfits_by_category=params.get("outfits_by_category"),
                facial_sliders=params.get("facial_sliders"),
                replace=bool(params.get("replace", False)),
                home=self.home,
            )
            if params.get("cas_parts_by_slot") is not None or params.get("outfits_by_category") is not None:
                from .appearance import format_appearance_deterministic

                det_full, det_outfit = format_appearance_deterministic(
                    "EVERYDAY",
                    updated.get("cas_parts_by_slot") or {},
                    style_note=str(updated.get("style_note") or ""),
                    physique=str(updated.get("physique") or ""),
                )
                look_path, updated = update_character_look(
                    card,
                    appearance_summary=det_full,
                    outfit_summary=det_outfit,
                    home=self.home,
                )
            result: dict[str, Any] = {
                "ok": True,
                "card_id": card.card_id,
                "look_path": str(look_path),
                "summary": summarize_character_look(card, self.home),
                "cas_parts_by_slot": updated.get("cas_parts_by_slot") or {},
                "outfits_by_category": updated.get("outfits_by_category") or {},
                "facial_sliders": updated.get("facial_sliders") or {},
            }
            apply_sid = int(params.get("apply_to_sim_id") or 0)
            if apply_sid and self.hub.is_connected:
                bp = build_cas_blueprint(card, mode="edit_existing", target_sim_id=apply_sid, home=self.home)
                rpc_payload: dict[str, Any] = {
                    "sim_id": apply_sid,
                    "appearance": bp.get("appearance") or {},
                    "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
                    "outfits_by_category": bp.get("outfits_by_category") or {},
                    "facial_sliders": bp.get("facial_sliders") or {},
                }
                if params.get("switch_to_outfit"):
                    rpc_payload["switch_to_outfit"] = str(params["switch_to_outfit"])
                result["applied"] = await self.hub.rpc("apply_sim_appearance", rpc_payload)
            return result

        if method == "daemon.list_tray":
            return tray.list_tray_households(tray_dir=params.get("tray_dir"))

        if method == "daemon.import_tray":
            cid = str(params.get("card_id") or self.config.active_character)
            tid = str(params.get("tray_id_or_path") or "").strip()
            if not tid:
                return {"ok": False, "error": "missing tray_id_or_path"}
            res = tray.apply_tray_preset_to_card(
                tid,
                cid,
                sim_index=int(params.get("sim_index") or 0),
                sim_name=params.get("sim_name"),
                tray_dir=params.get("tray_dir"),
                home=self.home,
            )
            if not res.get("ok"):
                return res
            apply_sid = int(params.get("apply_to_sim_id") or 0)
            if apply_sid and self.hub.is_connected:
                card = find_character_card(cid, self.home)
                bp = build_cas_blueprint(card, mode="edit_existing", target_sim_id=apply_sid, home=self.home)
                res["applied"] = await self.hub.rpc(
                    "apply_sim_appearance",
                    {
                        "sim_id": apply_sid,
                        "appearance": bp.get("appearance") or {},
                        "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
                        "outfits_by_category": bp.get("outfits_by_category") or {},
                        "facial_sliders": bp.get("facial_sliders") or {},
                    },
                )
            res.pop("look", None)
            return res

        if method == "daemon.auto_generate_look":
            cid = str(params.get("card_id") or self.config.active_character)
            try:
                card = find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}

            async def _live_validate(part_ids: list[int]) -> dict[int, int] | None:
                if not self.hub.is_connected or not part_ids:
                    return None
                v_res = await self.hub.rpc("filter_valid_casparts", {"part_ids": part_ids})
                if not isinstance(v_res, dict) or not v_res.get("ok") or not v_res.get("available"):
                    return None
                return {
                    int(k): int(v)
                    for k, v in (v_res.get("valid_body_types") or {}).items()
                }

            style_prompt = str(params.get("style_prompt") or "")
            res = await cas_generator.auto_generate_card_look(
                card,
                config=self.config,
                llm=self.harness.llm,
                home=self.home,
                style_prompt=style_prompt,
                replace=bool(params.get("replace", False)),
                live_validator=_live_validate if self.hub.is_connected else None,
            )
            if not res.get("ok"):
                self._log(
                    f"daemon.auto_generate_look failed card_id={card.card_id} "
                    f"style_prompt={style_prompt[:80]!r} "
                    f"error={res.get('error')} msg={res.get('message', '')}"
                )
                return res
            raw_apply_sid = params.get("apply_to_sim_id")
            if raw_apply_sid is None and self.hub.is_connected:
                apply_sid = int(self.harness.get_bound_sim_id(card.card_id) or 0)
            else:
                apply_sid = int(raw_apply_sid or 0)
            if apply_sid and self.hub.is_connected:
                bp = build_cas_blueprint(card, mode="edit_existing", target_sim_id=apply_sid, home=self.home)
                rpc_payload: dict[str, Any] = {
                    "sim_id": apply_sid,
                    "appearance": bp.get("appearance") or {},
                    "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
                    "outfits_by_category": bp.get("outfits_by_category") or {},
                    "facial_sliders": bp.get("facial_sliders") or {},
                    "clear_unlisted_accessories": True,
                }
                if params.get("switch_to_outfit"):
                    rpc_payload["switch_to_outfit"] = str(params["switch_to_outfit"])
                res["applied"] = await self.hub.rpc("apply_sim_appearance", rpc_payload)
            picked = res.get("picked_details") or {}
            self._log(
                f"daemon.auto_generate_look ok card_id={card.card_id} "
                f"style_prompt={style_prompt[:80]!r} apply_sid={apply_sid} "
                f"llm={res.get('used_llm')} model={res.get('model_used')} "
                f"live_val={picked.get('live_validated')} "
                f"skin={(picked.get('skin_tone') or {}).get('id')} "
                f"phys={picked.get('physique')} "
                f"outfits={len(res.get('outfits_by_category') or {})}"
            )
            return res

        if method == "daemon.apply_look":
            cid = str(params.get("card_id") or self.config.active_character)
            sim_id = int(params.get("sim_id") or 0)
            if not sim_id:
                return {"ok": False, "error": "missing sim_id"}
            try:
                card = find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}
            bp = build_cas_blueprint(card, mode="edit_existing", target_sim_id=sim_id, home=self.home)
            if (
                not bp.get("appearance")
                and not bp.get("cas_parts_by_slot")
                and not bp.get("outfits_by_category")
                and not bp.get("facial_sliders")
            ):
                return {"ok": False, "error": "no_saved_look"}
            rpc_payload = {
                "sim_id": sim_id,
                "appearance": bp.get("appearance") or {},
                "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
                "outfits_by_category": bp.get("outfits_by_category") or {},
                "facial_sliders": bp.get("facial_sliders") or {},
            }
            if params.get("outfit_category"):
                rpc_payload["outfit_category"] = str(params["outfit_category"])
            if params.get("switch_to_outfit"):
                rpc_payload["switch_to_outfit"] = str(params["switch_to_outfit"])
            res = await self.hub.rpc("apply_sim_appearance", rpc_payload)
            if isinstance(res, dict):
                self._log(
                    f"daemon.apply_look sim_id={sim_id} card_id={card.card_id} ok={res.get('ok')} "
                    f"slots={res.get('applied_cas_slots') or []} "
                    f"outfits={list((res.get('applied_outfits') or {}).keys())} "
                    f"warnings={(res.get('warnings') or [])[:5]}"
                )
            return res

        if method == "daemon.open_cas":
            sim_id = int(params.get("sim_id") or 0)
            if not sim_id:
                return {"ok": False, "error": "missing sim_id"}
            res = await self.hub.rpc(
                "open_sim_in_cas",
                {"sim_id": sim_id, "full_edit": bool(params.get("full_edit", True))},
            )
            if isinstance(res, dict):
                self._log(
                    f"daemon.open_cas sim_id={sim_id} ok={res.get('ok')} "
                    f"cmd={res.get('command', '')} error={res.get('error', '')}"
                )
            return res

        if method == "daemon.delete_sim":
            sim_id = int(params.get("sim_id") or 0)
            if not sim_id:
                return {"ok": False, "error": "missing sim_id"}
            res = await self.hub.rpc(
                "delete_sim",
                {
                    "sim_id": sim_id,
                    "allow_active_household": bool(params.get("allow_active_household", False)),
                },
            )
            if isinstance(res, dict) and res.get("ok"):
                self.harness.unbind_sim_id(sim_id)
            if isinstance(res, dict):
                self._log(
                    f"daemon.delete_sim sim_id={sim_id} ok={res.get('ok')} "
                    f"name={res.get('full_name', '')} error={res.get('error', '')}"
                )
            return res

        if method == "daemon.assign_card":
            cid = str(params.get("card_id") or "")
            try:
                card = find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}
            self.config.active_character = card.card_id
            return {"ok": True, "active_character": card.card_id}

        if method == "daemon.import_card":
            raw_path = str(params.get("path") or "").strip()
            if not raw_path:
                return {"ok": False, "error": "missing path"}
            try:
                card, dest_path = import_character_card_file(
                    raw_path,
                    self.home,
                    card_id=params.get("card_id"),
                    overwrite=bool(params.get("overwrite", False)),
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc)}
            if bool(params.get("activate", True)):
                self.config.active_character = card.card_id
            adaptation: dict[str, Any] | None = None
            if bool(params.get("auto_adapt", False)):
                live_wm: dict[str, Any] | None = None
                live_sc: dict[str, Any] | None = None
                if self.hub.is_connected:
                    try:
                        live_wm = await self.hub.rpc("get_world_map", {}, timeout=4.0)
                    except Exception:  # noqa: BLE001
                        live_wm = None
                    try:
                        live_sc = await self.hub.rpc("get_scene_context", {"radius": 16.0}, timeout=4.0)
                    except Exception:  # noqa: BLE001
                        live_sc = None
                adaptation = await card_adapter.adapt_character_card(
                    card.card_id,
                    config=self.config,
                    llm=self.harness.llm,
                    home=self.home,
                    format_style=str(params.get("format_style") or "plist_alichat"),
                    target_world=str(params.get("target_world") or "auto"),
                    story_mode=str(params.get("story_mode") or "preserve_reground"),
                    live_world_map=live_wm if isinstance(live_wm, dict) else None,
                    live_scene=live_sc if isinstance(live_sc, dict) else None,
                    generate_look=bool(params.get("generate_look", False)),
                )
            self._log(f"daemon.import_card ok card_id={card.card_id} name={card.name} path={dest_path}")
            payload: dict[str, Any] = {
                **self._status_payload(),
                "ok": True,
                "card_id": card.card_id,
                "name": card.name,
                "path": str(dest_path),
            }
            if adaptation is not None:
                payload["adaptation"] = adaptation
            return payload

        if method == "daemon.world_map":
            live_wm = None
            if self.hub.is_connected:
                try:
                    raw_wm = await self.hub.rpc("get_world_map", {}, timeout=5.0)
                    if isinstance(raw_wm, dict):
                        live_wm = raw_wm
                except Exception:  # noqa: BLE001
                    live_wm = None
            return await asyncio.to_thread(
                card_adapter.resolve_available_world_map,
                self.home,
                live_world_map=live_wm,
            )

        if method == "daemon.adapt_card":
            cid = str(params.get("card_id") or self.config.active_character)
            live_wm = None
            live_sc = None
            if self.hub.is_connected:
                try:
                    raw_wm = await self.hub.rpc("get_world_map", {}, timeout=4.0)
                    if isinstance(raw_wm, dict):
                        live_wm = raw_wm
                except Exception:  # noqa: BLE001
                    live_wm = None
                try:
                    raw_sc = await self.hub.rpc("get_scene_context", {"radius": 16.0}, timeout=4.0)
                    if isinstance(raw_sc, dict):
                        live_sc = raw_sc
                except Exception:  # noqa: BLE001
                    live_sc = None

            async def _live_validate_casp(part_ids: list[int]) -> dict[int, int] | None:
                if not self.hub.is_connected or not part_ids:
                    return None
                v_res = await self.hub.rpc("filter_valid_casparts", {"part_ids": part_ids})
                if not isinstance(v_res, dict) or not v_res.get("ok") or not v_res.get("available"):
                    return None
                return {
                    int(k): int(v)
                    for k, v in (v_res.get("valid_body_types") or {}).items()
                }

            try:
                res = await card_adapter.adapt_character_card(
                    cid,
                    config=self.config,
                    llm=self.harness.llm,
                    home=self.home,
                    format_style=str(params.get("format_style") or "plist_alichat"),
                    target_world=str(params.get("target_world") or "auto"),
                    story_mode=str(params.get("story_mode") or "preserve_reground"),
                    live_world_map=live_wm,
                    live_scene=live_sc,
                    custom_instructions=str(params.get("custom_instructions") or ""),
                    save=bool(params.get("save", True)),
                    backup=bool(params.get("backup", True)),
                    generate_look=bool(params.get("generate_look", False)),
                    dry_run=bool(params.get("dry_run", False)),
                    live_casp_validator=_live_validate_casp if self.hub.is_connected else None,
                )
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

            if res.get("ok") and params.get("generate_look") and self.hub.is_connected:
                raw_apply_sid = params.get("apply_to_sim_id")
                apply_sid = (
                    int(self.harness.get_bound_sim_id(res["card_id"]) or 0)
                    if raw_apply_sid is None
                    else int(raw_apply_sid or 0)
                )
                if apply_sid:
                    card = find_character_card(res["card_id"], self.home)
                    bp = build_cas_blueprint(card, mode="edit_existing", target_sim_id=apply_sid, home=self.home)
                    res["applied_look"] = await self.hub.rpc(
                        "apply_sim_appearance",
                        {
                            "sim_id": apply_sid,
                            "appearance": bp.get("appearance") or {},
                            "cas_parts_by_slot": bp.get("cas_parts_by_slot") or {},
                            "outfits_by_category": bp.get("outfits_by_category") or {},
                            "facial_sliders": bp.get("facial_sliders") or {},
                            "clear_unlisted_accessories": True,
                        },
                    )
            self._log(
                f"daemon.adapt_card ok={res.get('ok')} card_id={res.get('card_id')} "
                f"style={res.get('format_style')} world={res.get('target_world')} "
                f"llm={res.get('used_llm')} model={res.get('model_used')} "
                f"tokens={res.get('tokens_before')}->{res.get('tokens_after')}"
            )
            return res

        if method == "daemon.restore_card":
            cid = str(params.get("card_id") or self.config.active_character)
            res = restore_character_card(cid, self.home)
            self._log(f"daemon.restore_card ok={res.get('ok')} card_id={cid} error={res.get('error', '')}")
            return res

        if method == "daemon.switch_profile":
            prof = str(params.get("profile") or "")
            if prof not in self.config.profiles:
                return {"ok": False, "error": f"unknown profile {prof!r}"}
            persist = bool(params.get("persist", False))
            self.config.active_profile = prof
            self.harness.llm = DryRunLLMClient() if prof == "dry_run" else OpenAICompatClient()
            if persist:
                save_config(self.config, self.home)
            self._log(f"daemon.switch_profile profile={prof} persist={persist}")
            return {**self._status_payload(), "profile": prof, "persisted": persist}

        if method == "daemon.list_models":
            provider_name = str(params.get("provider") or self.config.current_profile().standard.provider)
            prov_cfg = self.config.providers.get(provider_name)
            if prov_cfg is None:
                return {"ok": False, "error": f"unknown provider {provider_name!r}", "models": [], "cached": False}
            refresh = bool(params.get("refresh", False))
            fallback_models = self._fallback_models_for_provider(provider_name)
            cached = self._model_catalog_cache.get(provider_name)
            if cached is not None and not refresh and (time.monotonic() - cached[0]) < _MODEL_CACHE_TTL_S:
                return {
                    "ok": True,
                    "provider": provider_name,
                    "models": cached[1],
                    "cached": True,
                }
            api_key = os.environ.get(prov_cfg.api_key_env, "").strip() if prov_cfg.api_key_env else ""
            try:
                options = await asyncio.to_thread(
                    fetch_provider_models,
                    provider_name,
                    prov_cfg,
                    api_key=api_key,
                )
                model_dicts = [asdict(opt) for opt in options]
                self._model_catalog_cache[provider_name] = (time.monotonic(), model_dicts)
                return {
                    "ok": True,
                    "provider": provider_name,
                    "models": model_dicts,
                    "cached": False,
                }
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "provider": provider_name,
                    "error": f"{type(exc).__name__}: {exc}",
                    "models": fallback_models,
                    "cached": False,
                }

        if method == "daemon.set_model":
            model_id = str(params.get("model") or "").strip()
            if not model_id:
                return {"ok": False, "error": "empty_model"}
            target_profile = str(params.get("profile") or self.config.active_profile)
            if target_profile not in self.config.profiles:
                return {"ok": False, "error": f"unknown profile {target_profile!r}"}
            raw_tiers = params.get("tiers", "dialogue")
            if isinstance(raw_tiers, str):
                if raw_tiers == "dialogue":
                    target_tiers = list(_DIALOGUE_TIERS)
                elif raw_tiers == "all":
                    target_tiers = list(_ALL_TIERS)
                elif raw_tiers in _ALL_TIERS:
                    target_tiers = [raw_tiers]
                else:
                    return {"ok": False, "error": f"unknown tier scope {raw_tiers!r}"}
            elif isinstance(raw_tiers, list):
                invalid = [t for t in raw_tiers if t not in _ALL_TIERS]
                if invalid or not raw_tiers:
                    return {"ok": False, "error": f"invalid tiers {raw_tiers!r}"}
                target_tiers = [str(t) for t in raw_tiers]
            else:
                return {"ok": False, "error": f"invalid tiers {raw_tiers!r}"}

            profile_obj = self.config.profiles[target_profile]
            raw_provider = params.get("provider")
            if raw_provider is not None and str(raw_provider).strip():
                chosen_provider = str(raw_provider).strip()
                if chosen_provider not in self.config.providers:
                    return {"ok": False, "error": f"unknown provider {chosen_provider!r}"}
            else:
                first_tier_cfg = getattr(profile_obj, target_tiers[0])
                chosen_provider = first_tier_cfg.provider or profile_obj.standard.provider

            prov_cfg = self.config.providers.get(chosen_provider)
            protocol = prov_cfg.protocol if prov_cfg is not None else "openai"
            reasoning = bool(params.get("reasoning", False))
            persist = bool(params.get("persist", False))

            for tier_name in target_tiers:
                apply_model_to_tier(
                    getattr(profile_obj, tier_name),
                    provider=chosen_provider,
                    model=model_id,
                    tier_key=tier_name,
                    reasoning=reasoning,
                    protocol=protocol,
                )

            if target_profile == self.config.active_profile:
                any_real_updated = any(
                    getattr(profile_obj, t).provider != "dry_run" for t in target_tiers
                )
                all_dialogue_dry = all(
                    getattr(profile_obj, t).provider == "dry_run" for t in _DIALOGUE_TIERS
                )
                if any_real_updated and isinstance(self.harness.llm, DryRunLLMClient):
                    self.harness.llm = OpenAICompatClient()
                elif all_dialogue_dry:
                    self.harness.llm = DryRunLLMClient()

            if persist:
                save_config(self.config, self.home)
            self._log(
                f"daemon.set_model profile={target_profile} tiers={','.join(target_tiers)} "
                f"provider={chosen_provider} model={model_id} persist={persist}"
            )
            return {
                **self._status_payload(),
                "profile": target_profile,
                "updated_tiers": target_tiers,
                "provider": chosen_provider,
                "model": model_id,
                "persisted": persist,
            }

        if method == "daemon.history":
            cid = str(params.get("card_id") or self.config.active_character)
            pid = str(params.get("persona_id") or self.config.active_persona)
            limit = int(params.get("limit") or self.config.memory.history_window)
            turns = SessionStore(f"{pid}__{cid}", self.home).recent_turns(limit)
            return {
                "ok": True,
                "turns": [t.model_dump() for t in turns],
                "character": cid,
                "persona": pid,
                "latest_event_seq": self._hud_event_seq,
            }

        if method == "daemon.end_scene":
            cid = str(params.get("card_id") or self.config.active_character)
            pid = str(params.get("persona_id") or self.config.active_persona)
            SessionStore(f"{pid}__{cid}", self.home).clear()
            if self.hub.is_connected:
                if params.get("sim_id"):
                    await self.hub.rpc(
                        "mutate_game_state",
                        {"sim_id": int(params["sim_id"]), "hold_autonomy": False},
                    )
                await self.hub.rpc("release_autonomy", {})
            return {"ok": True}

        return {"ok": False, "error": f"unknown control method {method!r}"}

    async def _handle_player_action_event(self, data: dict) -> None:
        if not self.config.ui.react_to_game_actions:
            self._log(
                f"player_action dropped reason=disabled "
                f"aff={data.get('affordance_name')}({data.get('affordance_id')})"
            )
            return
        if self._chat_in_flight:
            self._log(
                f"player_action dropped reason=chat_in_flight "
                f"aff={data.get('affordance_name')}({data.get('affordance_id')})"
            )
            return
        now = time.monotonic()
        if (
            self._last_game_action_ts > 0.0
            and (now - self._last_game_action_ts) < self.config.ui.game_action_cooldown_s
        ):
            self._log(
                f"player_action dropped reason=cooldown "
                f"aff={data.get('affordance_name')}({data.get('affordance_id')})"
            )
            return
        if self._turn_lock.locked():
            self._pending_game_action = dict(data)
            return

        current: dict | None = dict(data)
        coalesced_once = False
        async with self._turn_lock:
            while current is not None:
                if not self.config.ui.react_to_game_actions or self._chat_in_flight:
                    break
                cur_data = current
                current = None
                accepted_info: dict[str, str] = {"actor_name": "", "action_text": "", "char_name": ""}

                async def _on_accepted(actor_name: str, bubble_text: str, char_name: str) -> None:
                    accepted_info["actor_name"] = actor_name
                    accepted_info["action_text"] = bubble_text
                    accepted_info["char_name"] = char_name
                    self._emit_hud_event(
                        "reaction_started",
                        {
                            "actor_name": actor_name,
                            "action_text": bubble_text,
                            "speaker_name": char_name,
                        },
                    )
                    if self.config.ui.reply_ui_mode != "hud":
                        await self.hub.rpc("show_thinking", {"speaker_name": char_name})

                t0 = time.monotonic()
                try:
                    result, skip_reason = await self.harness.process_game_action(
                        cur_data,
                        target_sim_id=self._selected_target_sim_id,
                        suppress_game_reply=(self.config.ui.reply_ui_mode == "hud"),
                        on_accepted=_on_accepted,
                    )
                    if result is None:
                        self._log(
                            f"player_action skipped reason={skip_reason} "
                            f"aff={cur_data.get('affordance_name')}({cur_data.get('affordance_id')})"
                        )
                    else:
                        self._last_game_action_ts = time.monotonic()
                        elapsed_ms = (self._last_game_action_ts - t0) * 1000.0
                        self._log(
                            f"player_action ok elapsed_ms={elapsed_ms:.0f} "
                            f"label={result.action_label!r} target={result.speaker_sim_id} "
                            f"model={result.model_used} reply_len={len(result.reply_text)} "
                            f"actions={len(result.actions_dispatched)}"
                        )
                        self._emit_hud_event(
                            "reaction_turn",
                            {
                                "actor_name": accepted_info["actor_name"],
                                "action_text": accepted_info["action_text"],
                                "turn": result.model_dump(),
                            },
                        )
                except Exception as exc:  # noqa: BLE001
                    err_msg = f"{type(exc).__name__}: {exc}"
                    self._log(f"player_action error: {err_msg}\n{traceback.format_exc()}")
                    self._emit_hud_event("reaction_error", {"error": err_msg})
                    if self.config.ui.reply_ui_mode != "hud":
                        await self.hub.rpc("show_error", {"error": err_msg})

                if not coalesced_once and self._pending_game_action is not None:
                    coalesced_once = True
                    current = self._pending_game_action
                    self._pending_game_action = None
                else:
                    self._pending_game_action = None

    async def handle_event(self, event: str, data: dict) -> None:
        try:
            if event == "player_input":
                text = str(data.get("text") or "").strip()
                if not text:
                    return
                if data.get("target_sim_id"):
                    self._selected_target_sim_id = int(data["target_sim_id"])
                char_name = str(data.get("character_name") or self.config.active_character)
                if self.config.ui.reply_ui_mode != "hud":
                    await self.hub.rpc(
                        "show_thinking",
                        {"speaker_name": char_name},
                    )
                self._pending_game_action = None
                self._chat_in_flight = True
                try:
                    async with self._turn_lock:
                        self._emit_hud_event(
                            "reaction_started",
                            {
                                "actor_name": "You",
                                "action_text": text,
                                "speaker_name": char_name,
                            },
                        )
                        try:
                            result = await self.harness.process_turn(
                                text,
                                actor_sim_id=data.get("actor_sim_id"),
                                target_sim_id=data.get("target_sim_id"),
                                card_id=data.get("card_id"),
                                persona_id=data.get("persona_id"),
                                suppress_game_reply=(self.config.ui.reply_ui_mode == "hud"),
                            )
                        except Exception as exc:
                            self._emit_hud_event("reaction_error", {"error": f"{type(exc).__name__}: {exc}"})
                            raise
                        self._emit_hud_event(
                            "reaction_turn",
                            {
                                "actor_name": "You",
                                "action_text": text,
                                "turn": result.model_dump(),
                            },
                        )
                finally:
                    self._chat_in_flight = False
            elif event == "player_action":
                await self._handle_player_action_event(data)
            elif event == "set_react_mode":
                if "enabled" in data and data.get("enabled") is not None:
                    self.config.ui.react_to_game_actions = bool(data["enabled"])
                elif data.get("toggle", True):
                    self.config.ui.react_to_game_actions = not self.config.ui.react_to_game_actions
                self.hub.observe_player_actions = self.config.ui.react_to_game_actions
                self.hub.observe_cooldown_s = min(3.0, self.config.ui.game_action_cooldown_s)
                if self.hub.is_connected:
                    await self.hub.rpc(
                        "set_action_observer",
                        {
                            "enabled": self.hub.observe_player_actions,
                            "cooldown_s": self.hub.observe_cooldown_s,
                        },
                        timeout=3.0,
                    )
                state_txt = "ON" if self.config.ui.react_to_game_actions else "OFF"
                await self.hub.rpc(
                    "show_notification",
                    {"title": "Sims 4-ST", "text": f"Auto-react to in-game actions: {state_txt}"},
                )
            elif event == "switch_profile":
                prof = str(data.get("profile") or "")
                if prof in self.config.profiles:
                    self.config.active_profile = prof
                    self.harness.llm = DryRunLLMClient() if prof == "dry_run" else OpenAICompatClient()
                    await self.hub.rpc("show_notification", {"title": "Sims 4-ST", "text": f"Profile: {prof}"})
            elif event == "set_ui_mode":
                mode = str(data.get("ui_mode") or "notification")
                if mode in ("hud", "notification", "modal"):
                    self.config.ui.reply_ui_mode = mode  # type: ignore[assignment]
                    self.hub.ui_mode = mode
                    await self.hub.rpc("set_ui_mode", {"ui_mode": mode})
            elif event == "assign_card":
                cid = str(data.get("card_id") or "")
                card = find_character_card(cid, self.home)
                self.config.active_character = card.card_id
            elif event == "select_persona":
                self.config.active_persona = str(data.get("persona_id") or "default")
            elif event == "toggle_worldbook":
                wb = str(data.get("book_id") or "")
                if wb in self.config.active_worldbooks:
                    self.config.active_worldbooks.remove(wb)
                elif wb:
                    self.config.active_worldbooks.append(wb)
            elif event == "request_memory":
                session_key = f"{self.config.active_persona}__{self.config.active_character}"
                mem = SessionStore(session_key, self.home).load_memory()
                await self.hub.rpc("show_notification", {
                    "title": f"Memory ({self.config.active_character})",
                    "text": mem.rolling_summary or f"Beats: {mem.beat_count}, Tone: {mem.emotional_tone}",
                })
            elif event == "end_scene":
                session_key = f"{self.config.active_persona}__{self.config.active_character}"
                SessionStore(session_key, self.home).clear()
            elif event == "spawn_from_card":
                cid = str(data.get("card_id") or self.config.active_character)
                card = find_character_card(cid, self.home)
                bp = build_cas_blueprint(card, mode=str(data.get("mode") or "spawn"), home=self.home)
                res = await self.hub.rpc("generate_sim_from_card", bp)
                if isinstance(res, dict) and res.get("sim_id"):
                    self.harness.bind_card_sim(card.card_id, int(res["sim_id"]))
            elif event == "save_look":
                cid = str(data.get("card_id") or self.config.active_character)
                sim_id = int(data.get("sim_id") or 0)
                if sim_id:
                    card = find_character_card(cid, self.home)
                    res = await self.hub.rpc("capture_sim_appearance", {"sim_id": sim_id})
                    if isinstance(res, dict) and res.get("ok"):
                        appearance = dict(res.get("appearance") or {})
                        if appearance.get("facial_attributes_b64") and not appearance.get("facial_sliders"):
                            try:
                                appearance["facial_sliders"] = facial.decode_facial_attributes(
                                    appearance["facial_attributes_b64"]
                                )
                            except ValueError:
                                pass
                        look_payload = {
                            **appearance,
                            "source_sim_id": int(res.get("sim_id") or sim_id),
                            "source_name": str(res.get("full_name") or ""),
                            "outfit_count": int(res.get("outfit_count") or 0),
                        }
                        save_character_look(
                            card.card_id,
                            look_payload,
                            self.home,
                            look_file=card.sidecar.look_file,
                        )
                        self.harness.bind_card_sim(card.card_id, int(res.get("sim_id") or sim_id))
                        await self.hub.rpc("show_notification", {
                            "title": "Sims 4-ST Look Saved",
                            "text": f"Saved look from {look_payload['source_name']} to {card.name}.",
                        })
            elif event == "reindex_mods":
                res = await asyncio.to_thread(catalog.build_catalog_index, run_extractor=True)
                await self.hub.rpc("show_notification", {
                    "title": "Sims 4-ST Catalog",
                    "text": f"Indexed {res.get('total_items', 0)} items.",
                })
            elif event == "list_assets":
                await self.hub.rpc("assets_list", {
                    "characters": [c.card_id for c in list_characters(self.home)],
                    "personas": [p.persona_id for p in list_personas(self.home)],
                    "worldbooks": [w.book_id for w in list_worldbooks(self.home)],
                    "profiles": list(self.config.profiles.keys()),
                })
        except Exception as exc:  # noqa: BLE001
            self._log(f"handle_event({event}) error: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            await self.hub.rpc("show_error", {"error": f"{type(exc).__name__}: {exc}"})


async def _serve(args: argparse.Namespace) -> None:
    daemon = RoleplayDaemon(
        home=args.home,
        host=args.host,
        port=args.port,
        control_port=args.control_port,
        profile=args.profile,
        ui_mode=args.ui,
        dry_run=args.dry_run,
    )
    await daemon.start()
    print(
        json.dumps({
            "status": "listening",
            "home": str(daemon.home),
            "bridge": f"{daemon.hub.host}:{daemon.hub.actual_port}",
            "control": f"{daemon.hub.host}:{daemon.hub.actual_control_port}",
            "profile": daemon.config.active_profile,
            "ui_mode": daemon.config.ui.reply_ui_mode,
        }),
        flush=True,
    )
    try:
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await daemon.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sims4-st-daemon", description="Run the headless Sims 4-ST daemon.")
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--control-port", type=int, default=None)
    parser.add_argument("--profile", type=str, default=None)
    parser.add_argument("--ui", choices=("hud", "notification", "modal"), default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        asyncio.run(_serve(args))
    except KeyboardInterrupt:
        pass
    return 0
