"""GNOME Wayland-compatible floating HUD chat bar (``sims4-st-hud``).

Runs as a native GTK4 + Libadwaita desktop app following GNOME HIG and system
light/dark/accent preferences, talking to ``sims4-st-daemon`` over its loopback
JSON control port. ``gi`` / GTK4 / Libadwaita are imported strictly lazily
inside GUI launcher functions so importing this module in headless tests or
MCP servers never requires GTK or a display server.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..live_bridge.session_client import (
    DEFAULT_BRIDGE_HOST,
    DEFAULT_CONTROL_PORT,
    send_control_request,
)
from .formatting import format_context, format_price

_TIER_ORDER: tuple[str, ...] = (
    "router",
    "action_recognizer",
    "cheap",
    "standard",
    "premium",
    "summarizer",
)

_DIALOGUE_TIERS: tuple[str, ...] = ("cheap", "standard", "premium")

_TIER_LABELS: dict[str, str] = {
    "router": "Router",
    "action_recognizer": "Actions",
    "cheap": "Cheap",
    "standard": "Standard",
    "premium": "Premium",
    "summarizer": "Summary",
}

_SCOPE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("dialogue", "Dialogue (cheap / standard / premium)"),
    ("standard", "Standard (dialogue)"),
    ("premium", "Premium (dialogue)"),
    ("cheap", "Cheap (dialogue)"),
    ("router", "Router (intent)"),
    ("action_recognizer", "Action Recognizer"),
    ("summarizer", "Summarizer"),
    ("all", "All 6 tiers"),
)

_ACTION_SPAN_RE = re.compile(r"\*([^*\n]+)\*")


class HUDClient:
    """Thread-safe control-plane client for ``sims4-st-daemon``."""

    def __init__(
        self,
        host: str = DEFAULT_BRIDGE_HOST,
        control_port: int = DEFAULT_CONTROL_PORT,
        token: str = "",
    ) -> None:
        self.host = host
        self.control_port = control_port
        self.token = token

    def _call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return send_control_request(
            method,
            params or {},
            host=self.host,
            port=self.control_port,
            token=self.token,
            timeout=timeout,
        )

    def status(self) -> dict[str, Any]:
        return self._call("daemon.status", timeout=5.0)

    def scene(self, radius: float = 16.0) -> dict[str, Any]:
        return self._call("daemon.scene", {"radius": radius}, timeout=8.0)

    def chat(
        self,
        text: str,
        *,
        actor_sim_id: int | None = None,
        target_sim_id: int | None = None,
        card_id: str | None = None,
        persona_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"text": text}
        if actor_sim_id is not None:
            payload["actor_sim_id"] = actor_sim_id
        if target_sim_id is not None:
            payload["target_sim_id"] = target_sim_id
        if card_id is not None:
            payload["card_id"] = card_id
        if persona_id is not None:
            payload["persona_id"] = persona_id
        return self._call("daemon.chat", payload, timeout=90.0)

    def spawn_card(self, card_id: str | None = None, *, force_new: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if card_id:
            params["card_id"] = card_id
        if force_new:
            params["force_new"] = True
        return self._call("daemon.spawn_card", params, timeout=15.0)

    def save_look(self, sim_id: int, card_id: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"sim_id": int(sim_id)}
        if card_id:
            params["card_id"] = card_id
        return self._call("daemon.save_look", params, timeout=15.0)

    def apply_look(
        self,
        sim_id: int,
        card_id: str | None = None,
        *,
        outfit_category: str | None = None,
        switch_to_outfit: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"sim_id": int(sim_id)}
        if card_id:
            params["card_id"] = card_id
        if outfit_category:
            params["outfit_category"] = outfit_category
        if switch_to_outfit:
            params["switch_to_outfit"] = switch_to_outfit
        return self._call("daemon.apply_look", params, timeout=15.0)

    def get_look(self, card_id: str | None = None) -> dict[str, Any]:
        return self._call("daemon.get_look", {"card_id": card_id} if card_id else {}, timeout=10.0)

    def edit_look(
        self,
        card_id: str | None = None,
        *,
        appearance: dict[str, Any] | None = None,
        cas_parts_by_slot: dict[str, Any] | None = None,
        outfits_by_category: dict[str, Any] | None = None,
        facial_sliders: dict[str, Any] | None = None,
        replace: bool = False,
        apply_to_sim_id: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"replace": bool(replace)}
        if card_id:
            params["card_id"] = card_id
        if appearance is not None:
            params["appearance"] = appearance
        if cas_parts_by_slot is not None:
            params["cas_parts_by_slot"] = cas_parts_by_slot
        if outfits_by_category is not None:
            params["outfits_by_category"] = outfits_by_category
        if facial_sliders is not None:
            params["facial_sliders"] = facial_sliders
        if apply_to_sim_id is not None:
            params["apply_to_sim_id"] = int(apply_to_sim_id)
        return self._call("daemon.edit_look", params, timeout=15.0)

    def list_tray(self, tray_dir: str | None = None) -> dict[str, Any]:
        return self._call("daemon.list_tray", {"tray_dir": tray_dir} if tray_dir else {}, timeout=10.0)

    def import_tray(
        self,
        tray_id_or_path: str,
        card_id: str | None = None,
        *,
        sim_index: int = 0,
        sim_name: str | None = None,
        apply_to_sim_id: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "tray_id_or_path": tray_id_or_path,
            "sim_index": int(sim_index),
        }
        if card_id:
            params["card_id"] = card_id
        if sim_name:
            params["sim_name"] = sim_name
        if apply_to_sim_id is not None:
            params["apply_to_sim_id"] = int(apply_to_sim_id)
        return self._call("daemon.import_tray", params, timeout=15.0)

    def auto_generate_look(
        self,
        card_id: str | None = None,
        *,
        style_prompt: str = "",
        apply_to_sim_id: int | None = None,
        replace: bool = False,
        switch_to_outfit: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "style_prompt": style_prompt,
            "replace": bool(replace),
        }
        if card_id:
            params["card_id"] = card_id
        if apply_to_sim_id is not None:
            params["apply_to_sim_id"] = int(apply_to_sim_id)
        if switch_to_outfit:
            params["switch_to_outfit"] = switch_to_outfit
        return self._call("daemon.auto_generate_look", params, timeout=90.0)

    def open_cas(self, sim_id: int, *, full_edit: bool = True) -> dict[str, Any]:
        return self._call(
            "daemon.open_cas",
            {"sim_id": int(sim_id), "full_edit": bool(full_edit)},
            timeout=10.0,
        )

    def delete_sim(self, sim_id: int) -> dict[str, Any]:
        return self._call(
            "daemon.delete_sim",
            {"sim_id": int(sim_id)},
            timeout=15.0,
        )

    def assign_card(self, card_id: str) -> dict[str, Any]:
        return self._call("daemon.assign_card", {"card_id": card_id}, timeout=5.0)

    def import_card(
        self,
        path: str,
        *,
        card_id: str | None = None,
        activate: bool = True,
        overwrite: bool = False,
        auto_adapt: bool = False,
        format_style: str = "plist_alichat",
        target_world: str = "auto",
        story_mode: str = "preserve_reground",
        generate_look: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "path": path,
            "activate": bool(activate),
            "overwrite": bool(overwrite),
            "auto_adapt": bool(auto_adapt),
            "format_style": format_style,
            "target_world": target_world,
            "story_mode": story_mode,
            "generate_look": bool(generate_look),
        }
        if card_id:
            params["card_id"] = card_id
        return self._call("daemon.import_card", params, timeout=90.0 if auto_adapt else 15.0)

    def world_map(self) -> dict[str, Any]:
        return self._call("daemon.world_map", {}, timeout=10.0)

    def adapt_card(
        self,
        card_id: str | None = None,
        *,
        format_style: str = "plist_alichat",
        target_world: str = "auto",
        story_mode: str = "preserve_reground",
        custom_instructions: str = "",
        generate_look: bool = False,
        save: bool = True,
        backup: bool = True,
        dry_run: bool = False,
        apply_to_sim_id: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "format_style": format_style,
            "target_world": target_world,
            "story_mode": story_mode,
            "custom_instructions": custom_instructions,
            "generate_look": bool(generate_look),
            "save": bool(save),
            "backup": bool(backup),
            "dry_run": bool(dry_run),
        }
        if card_id:
            params["card_id"] = card_id
        if apply_to_sim_id is not None:
            params["apply_to_sim_id"] = int(apply_to_sim_id)
        return self._call("daemon.adapt_card", params, timeout=90.0)

    def restore_card(self, card_id: str | None = None) -> dict[str, Any]:
        return self._call(
            "daemon.restore_card",
            {"card_id": card_id} if card_id else {},
            timeout=10.0,
        )

    def switch_profile(self, profile: str, *, persist: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {"profile": profile}
        if persist:
            params["persist"] = True
        return self._call("daemon.switch_profile", params, timeout=5.0)

    def list_models(self, *, provider: str | None = None, refresh: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if provider:
            params["provider"] = provider
        if refresh:
            params["refresh"] = True
        return self._call("daemon.list_models", params, timeout=25.0)

    def set_model(
        self,
        model: str,
        *,
        provider: str | None = None,
        tiers: list[str] | str = "dialogue",
        reasoning: bool = False,
        persist: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": model,
            "tiers": tiers,
        }
        if provider:
            params["provider"] = provider
        if reasoning:
            params["reasoning"] = True
        if persist:
            params["persist"] = True
        return self._call("daemon.set_model", params, timeout=8.0)

    def history(
        self,
        *,
        card_id: str | None = None,
        persona_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if card_id:
            params["card_id"] = card_id
        if persona_id:
            params["persona_id"] = persona_id
        return self._call("daemon.history", params, timeout=5.0)

    def end_scene(self, *, sim_id: int | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if sim_id is not None:
            params["sim_id"] = sim_id
        return self._call("daemon.end_scene", params, timeout=5.0)

    def poll_updates(self, after_seq: int = 0) -> dict[str, Any]:
        return self._call("daemon.poll_updates", {"after_seq": int(after_seq)}, timeout=5.0)

    def set_react_mode(
        self,
        *,
        enabled: bool | None = None,
        scope: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"persist": bool(persist)}
        if enabled is not None:
            params["enabled"] = bool(enabled)
        if scope is not None:
            params["scope"] = str(scope)
        return self._call("daemon.set_react_mode", params, timeout=6.0)

    def select_target(self, target_sim_id: int | None) -> dict[str, Any]:
        return self._call(
            "daemon.select_target",
            {"target_sim_id": int(target_sim_id) if target_sim_id else None},
            timeout=5.0,
        )


def format_auto_look_report(res: dict[str, Any]) -> list[str]:
    """Format a concise per-slot breakdown of an AI-generated look for the HUD."""
    lines: list[str] = []
    picked = res.get("picked_details")
    if not isinstance(picked, dict):
        return lines

    body_parts: list[str] = []
    skin = picked.get("skin_tone")
    if isinstance(skin, dict) and skin.get("id"):
        shift = float(skin.get("val_shift") or 0.0)
        hex_str = str(skin.get("hex") or "")
        lbl = str(skin.get("label") or f"TONE {skin['id']}")
        hex_part = f" ({hex_str}, shift {shift:+.2f})" if hex_str else f" (id {skin['id']}, shift {shift:+.2f})"
        body_parts.append(f"Skin: {lbl}{hex_part}")
    phys_summary = str(picked.get("physique_summary") or picked.get("physique") or "").strip()
    if phys_summary:
        body_parts.append(f"Build: {phys_summary}")
    if body_parts:
        lines.append(" · ".join(body_parts))

    rejected_pairs: set[tuple[str, str]] = set()
    applied = res.get("applied")
    if isinstance(applied, dict):
        for w in (applied.get("warnings") or []):
            w_str = str(w)
            if w_str.startswith("invalid_casp "):
                # Format: "invalid_casp hair: 215869"
                rest = w_str[len("invalid_casp "):]
                slot_part, _sep, id_part = rest.partition(":")
                rejected_pairs.add((slot_part.strip().lower(), id_part.strip()))

    matched_pairs: set[tuple[str, str]] = set()
    slots = list(picked.get("everyday_slots") or [])
    if slots:
        slot_lines = ["Picked slots:"]
        for entry in slots:
            slot_name = str(entry.get("slot") or "")
            pid = entry.get("id")
            pname = str(entry.get("name") or f"CASP {pid}")
            pair = (slot_name.lower(), str(pid))
            if pair in rejected_pairs:
                matched_pairs.add(pair)
                suffix = "  [rejected in-game]"
            else:
                suffix = ""
            slot_lines.append(f"  {slot_name}: {pname} ({pid}){suffix}")
        lines.append("\n".join(slot_lines))

    other_rejected = rejected_pairs - matched_pairs
    if other_rejected:
        lines.append(
            f"Note: {len(other_rejected)} unavailable pack part(s) skipped in other outfit categories."
        )

    return lines


def format_adapt_card_report(res: dict[str, Any]) -> list[str]:
    """Format a concise summary of a V2 Character Card adaptation for the HUD."""
    lines: list[str] = []
    if not isinstance(res, dict) or not res.get("ok"):
        return lines

    style = str(res.get("format_style") or "plist_alichat")
    world = str(res.get("target_world") or "")
    nh = str(res.get("home_neighborhood") or "")
    lot = str(res.get("home_lot") or "")
    loc_bits = [b for b in (lot, nh, world) if b]
    loc_str = " / ".join(loc_bits) if loc_bits else "Unassigned"
    lines.append(f"Format: {style} · World: {loc_str}")

    tb = int(res.get("tokens_before") or 0)
    ta = int(res.get("tokens_after") or 0)
    dyn = "ON" if res.get("dynamic_appearance_enabled") else "OFF"
    model = str(res.get("model_used") or "deterministic")
    lines.append(f"Tokens: {tb} → {ta} · Dynamic Look: {dyn} · Engine: {model}")

    fixes = [str(f).strip() for f in (res.get("fixes_applied") or []) if str(f).strip()]
    if fixes:
        shown = ", ".join(fixes[:4])
        if len(fixes) > 4:
            shown += f" (+{len(fixes) - 4} more)"
        lines.append(f"Fixes: {shown}")

    tags = [str(t).strip() for t in (res.get("extracted_appearance_tags") or []) if str(t).strip()]
    traits = [str(t).strip() for t in (res.get("extracted_trait_hints") or []) if str(t).strip()]
    if tags or traits:
        bits = []
        if tags:
            bits.append(f"Look tags: {', '.join(tags[:5])}")
        if traits:
            bits.append(f"Traits: {', '.join(traits[:4])}")
        lines.append(" · ".join(bits))

    if res.get("backup_path"):
        lines.append("Backup saved (use Revert Card to Original to undo).")
    return lines


def format_sim_label(
    sim: dict[str, Any],
    is_active: bool = False,
    *,
    show_id_suffix: bool = False,
) -> str:
    """Format a concise label for the HUD target Sim dropdown."""
    sid = sim.get("sim_id")
    raw_name = str(sim.get("name") or "").strip()
    name = raw_name if raw_name else (f"Sim {sid}" if sid else "Unknown Sim")
    if show_id_suffix and sid:
        name = f"{name} #{str(int(sid))[-4:]}"
    mood = str(sim.get("mood") or "").replace("Mood_", "").strip()
    parts = [name]
    if mood:
        parts.append(f"({mood})")
    if is_active:
        parts.append("[You]")
    return " ".join(parts)


def select_default_target_sim(
    sims: list[dict[str, Any]],
    active_sim_id: int | None,
    *,
    preferred_sim_id: int | None = None,
    preferred_name: str | None = None,
) -> int | None:
    """Pick the best default conversation target (preferring bound/named/other Sim over self)."""
    first_id: int | None = None
    first_other_id: int | None = None
    pref_id_int = int(preferred_sim_id) if preferred_sim_id is not None else None
    pref_name_low = str(preferred_name or "").strip().lower()
    pref_first = pref_name_low.split()[0] if pref_name_low else ""
    exact_name_id: int | None = None
    first_name_id: int | None = None

    for sim in sims:
        sid = sim.get("sim_id")
        if sid is None:
            continue
        sid_int = int(sid)
        if first_id is None:
            first_id = sid_int
        is_active = active_sim_id is not None and sid_int == int(active_sim_id)
        if is_active:
            continue
        if first_other_id is None:
            first_other_id = sid_int
        if pref_id_int is not None and sid_int == pref_id_int:
            return sid_int
        if pref_name_low:
            sname = str(sim.get("name") or "").strip().lower()
            if sname == pref_name_low and exact_name_id is None:
                exact_name_id = sid_int
            elif pref_first and sname.split() and sname.split()[0] == pref_first and first_name_id is None:
                first_name_id = sid_int

    if exact_name_id is not None:
        return exact_name_id
    if first_name_id is not None:
        return first_name_id
    if first_other_id is not None:
        return first_other_id
    return first_id


def _format_rel_value(value: Any) -> str:
    """Format a relationship score rounded cleanly to 1 decimal place."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{round(float(value), 1):.1f}"
    return str(value)


def _format_rel_delta(delta: Any) -> str:
    """Format a signed relationship delta (e.g. ``+3``, ``-4``, ``+2.5``)."""
    if not isinstance(delta, (int, float)) or isinstance(delta, bool):
        return str(delta)
    rounded = round(float(delta), 1)
    if rounded == int(rounded):
        return f"{int(rounded):+d}"
    return f"{rounded:+.1f}"


def _classify_trace_status(
    actions: list[dict[str, Any]],
    mutations: list[dict[str, Any]],
    *,
    action_error: str = "",
    gate_skipped: bool = False,
) -> str:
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


_TRACE_STATUS_META: dict[str, tuple[str, str]] = {
    "queued": ("Queued", "success"),
    "adapted": ("Adapted", "accent"),
    "fallback": ("Fallback", "warning"),
    "partial": ("Partial", "warning"),
    "failed": ("Failed", "error"),
    "error": ("Error", "error"),
    "state_only": ("State Only", "accent"),
    "skipped_by_router": ("Gated", "dim-label"),
    "none_chosen": ("No Action", "dim-label"),
}


def format_action_summary(actions: list[dict[str, Any]], mutations: list[dict[str, Any]]) -> str:
    """Render a compact badge summarizing dispatched in-game actions and state changes."""
    chunks: list[str] = []
    for act in actions[:4]:
        status = str(act.get("status") or "")
        if status == "failed":
            chunks.append(f"failed:{act.get('reason') or 'error'}")
            continue
        if status == "skipped_duplicate_social":
            chunks.append("skipped:dup_social")
            continue
        aff = act.get("affordance")
        obj = act.get("target_object")
        is_fallback = status == "fallback_queued" or bool(act.get("fallback_used"))
        if is_fallback:
            fb_label = act.get("fallback_gesture") or act.get("fallback_affordance") or aff or act.get("fallback_affordance_id") or "fallback"
            chunks.append(f"fallback:{fb_label}")
            continue
        label = (
            act.get("fallback_gesture")
            or (f"{aff}@{obj}" if aff and obj else None)
            or aff
            or status
            or act.get("affordance_id")
        )
        if label:
            rendered = str(label)
            if act.get("adapted"):
                rendered = f"~{rendered}"
            if status == "already_active":
                rendered = f"{rendered} (active)"
            chunks.append(rendered)
    for mut in mutations[:3]:
        rels = mut.get("relationships") or {}
        deltas = mut.get("relationship_deltas") if isinstance(mut.get("relationship_deltas"), dict) else {}
        for k, v in rels.items():
            val_str = _format_rel_value(v)
            delta = deltas.get(k)
            if isinstance(delta, (int, float)) and not isinstance(delta, bool) and delta != 0:
                chunks.append(f"{k}: {val_str} ({_format_rel_delta(delta)})")
            else:
                chunks.append(f"{k}: {val_str}")
        mood_label = str(mut.get("mood_requested") or mut.get("current_mood") or "").replace("Mood_", "").strip()
        if mood_label:
            chunks.append(f"mood:{mood_label}")
        buffs_added = mut.get("buffs_added") or []
        buff_names = mut.get("buff_names_added") or []
        for idx, b in enumerate(buffs_added):
            if idx < len(buff_names) and str(buff_names[idx]).strip():
                chunks.append(f"+buff {buff_names[idx]}")
            else:
                chunks.append(f"+buff {b}")
        if mut.get("outfit_category"):
            chunks.append(f"outfit:{mut['outfit_category']}")
    return " | ".join(chunks)


def format_live_sim_queue_line(sim: dict[str, Any], *, is_active: bool = False) -> str:
    """Format a compact live simulation status line for the debug tracker drawer."""
    sid = sim.get("sim_id")
    name = str(sim.get("name") or (f"Sim {sid}" if sid is not None else "Sim")).strip()
    raw_pronouns = sim.get("pronouns")
    pronoun_label = ""
    if isinstance(raw_pronouns, dict):
        pronoun_label = str(raw_pronouns.get("label") or "").strip()
    elif isinstance(raw_pronouns, str):
        pronoun_label = raw_pronouns.split("(", 1)[0].strip()
    if pronoun_label:
        name = f"{name} ({pronoun_label})"
    if is_active:
        name = f"{name} [You]"
    parts: list[str] = [name]

    mood = str(sim.get("mood") or "Fine").replace("Mood_", "").strip()
    if mood:
        parts.append(mood)

    posture = str(sim.get("posture") or "").strip()
    if posture:
        parts.append(posture)

    if not is_active:
        fr = sim.get("friendship")
        if fr is not None:
            parts.append(f"Friend {_format_rel_value(fr)}")
        rm = sim.get("romance")
        if rm is not None:
            parts.append(f"Rom {_format_rel_value(rm)}")

    if sim.get("autonomy_held"):
        parts.append("Lock: ON")

    running = [str(r) for r in (sim.get("running_interactions") or []) if str(r).strip()]
    if running:
        parts.append(f"Queue: {', '.join(running[:3])}")
    else:
        parts.append("Queue: idle")
    return " · ".join(parts)


def build_action_trace_entry(
    *,
    turn_index: int,
    speaker: str,
    player_text: str = "",
    actions: list[dict[str, Any]] | None = None,
    mutations: list[dict[str, Any]] | None = None,
    router_decision: dict[str, Any] | None = None,
    model_used: str = "",
    action_model: str = "",
    action_error: str = "",
    action_status: str = "",
    action_gate_skipped: bool = False,
    elapsed_ms: int = 0,
    timestamp: str = "",
) -> dict[str, Any]:
    """Build a structured, plain-English debug trace entry for one roleplay turn."""
    act_list = list(actions or [])
    mut_list = list(mutations or [])
    rdec = dict(router_decision or {})
    gate_skipped = bool(action_gate_skipped or rdec.get("gate_skipped"))
    status = str(action_status or "").strip() or _classify_trace_status(
        act_list,
        mut_list,
        action_error=action_error,
        gate_skipped=gate_skipped,
    )
    status_label, status_level = _TRACE_STATUS_META.get(status, (status.replace("_", " ").title(), "dim-label"))

    r_parts: list[str] = []
    if rdec.get("interaction_type"):
        r_parts.append(str(rdec["interaction_type"]))
    if rdec.get("recommended_tier"):
        r_parts.append(str(rdec["recommended_tier"]))
    cues = rdec.get("action_cues") or []
    cue_strs: list[str] = []
    for cue in cues[:3]:
        if isinstance(cue, dict) and cue.get("intent"):
            cue_strs.append(str(cue["intent"]))
        elif isinstance(cue, str) and cue.strip():
            cue_strs.append(cue.strip())
    if cue_strs:
        r_parts.append(f"cues: {', '.join(cue_strs)}")
    if gate_skipped:
        r_parts.append("gated")
    router_summary = " · ".join(r_parts)

    action_lines: list[dict[str, str]] = []
    for act in act_list:
        st = str(act.get("status") or "unknown")
        who = str(act.get("sim_name") or (f"Sim {act['sim_id']}" if act.get("sim_id") is not None else "Sim"))
        target_name = str(act.get("target_sim_name") or "")
        target_obj = str(act.get("target_object") or "")
        target_str = f" → {target_name}" if target_name else (f" @ {target_obj}" if target_obj else "")
        req_name = str(act.get("requested_display_name") or act.get("requested_affordance") or "")
        req_id = act.get("requested_affordance_id")
        eff_name = str(act.get("affordance_display_name") or act.get("affordance") or "")
        eff_id = act.get("affordance_id")
        is_fb = st == "fallback_queued" or bool(act.get("fallback_used"))

        details: list[str] = []
        if st == "failed":
            reason = str(act.get("reason") or "error")
            label = req_name or eff_name or (f"#{req_id}" if req_id is not None else "action")
            summary = f"{who}: failed {label}{target_str} ({reason})"
            if act.get("affordance") and req_name and act["affordance"] != req_name:
                details.append(f"Affordance: {act['affordance']}")
            if req_id is not None:
                details.append(f"Requested ID: {req_id}")
            if act.get("intent"):
                details.append(f"Intent: {act['intent']}")
            avail = act.get("available_affordances") or []
            if avail:
                details.append(f"Available: {', '.join(str(x) for x in avail[:4])}")
            action_lines.append({"badge": "Failed", "level": "error", "summary": summary, "detail": " · ".join(details)})
        elif st == "skipped_duplicate_social":
            label = req_name or eff_name or (f"#{req_id}" if req_id is not None else "social")
            summary = f"{who}: skipped duplicate {label}{target_str}"
            if req_id is not None:
                details.append(f"Requested ID: {req_id}")
            details.append("Already dispatched a social interaction between this pair on the same turn.")
            action_lines.append({"badge": "Skipped", "level": "dim-label", "summary": summary, "detail": " · ".join(details)})
        elif is_fb:
            fb_label = str(act.get("fallback_gesture") or act.get("fallback_affordance") or eff_name or "fallback")
            fb_reason = str(act.get("fallback_reason") or "affordance_unavailable")
            summary = f"{who}: fallback → {fb_label}{target_str} ({fb_reason})"
            if req_name or req_id is not None:
                req_part = req_name or str(req_id)
                if req_id is not None and req_name:
                    req_part = f"{req_name} (#{req_id})"
                details.append(f"Requested: {req_part}")
            fb_aff = act.get("fallback_affordance")
            fb_id = act.get("fallback_affordance_id")
            if fb_aff or fb_id is not None:
                fb_part = f"{fb_aff} (#{fb_id})" if fb_aff and fb_id is not None else str(fb_aff or f"#{fb_id}")
                details.append(f"Ran: {fb_part}")
            if act.get("intent"):
                details.append(f"Intent: {act['intent']}")
            action_lines.append({"badge": "Fallback", "level": "warning", "summary": summary, "detail": " · ".join(details)})
        elif act.get("adapted"):
            eff_label = eff_name or (f"#{eff_id}" if eff_id is not None else "action")
            summary = f"{who}: adapted → {eff_label}{target_str}"
            if req_name or req_id is not None:
                req_part = f"{req_name} (#{req_id})" if req_name and req_id is not None else str(req_name or f"#{req_id}")
                details.append(f"Requested: {req_part}")
            if act.get("adapt_reason"):
                details.append(f"Reason: {act['adapt_reason']}")
            if eff_id is not None:
                details.append(f"Ran ID: {eff_id}")
            if act.get("intent"):
                details.append(f"Intent: {act['intent']}")
            action_lines.append({"badge": "Adapted", "level": "accent", "summary": summary, "detail": " · ".join(details)})
        else:
            eff_label = eff_name or act.get("fallback_gesture") or (f"#{eff_id}" if eff_id is not None else st)
            active_suffix = " (already active)" if st == "already_active" else ""
            summary = f"{who}: {eff_label}{target_str}{active_suffix}"
            if act.get("affordance") and act["affordance"] != eff_label:
                details.append(f"Tuning: {act['affordance']}")
            if eff_id is not None:
                details.append(f"ID: {eff_id}")
            details.append(f"Status: {st}")
            if act.get("intent"):
                details.append(f"Intent: {act['intent']}")
            action_lines.append({"badge": "Active" if st == "already_active" else "Queued", "level": "success", "summary": summary, "detail": " · ".join(details)})

    mutation_lines: list[dict[str, str]] = []
    for mut in mut_list:
        who = str(mut.get("sim_name") or (f"Sim {mut['sim_id']}" if mut.get("sim_id") is not None else "Sim"))
        rels = mut.get("relationships") or {}
        deltas = mut.get("relationship_deltas") if isinstance(mut.get("relationship_deltas"), dict) else {}
        for rk, rv in rels.items():
            val_str = _format_rel_value(rv)
            delta = deltas.get(rk)
            title = str(rk).replace("_", " ").title()
            if isinstance(delta, (int, float)) and not isinstance(delta, bool) and delta != 0:
                d_str = _format_rel_delta(delta)
                summary = f"{title}: {val_str} ({d_str})"
                detail = f"New total {rk} score (-100 to +100 scale); changed by {d_str}."
            else:
                summary = f"{title}: {val_str}"
                detail = f"New total {rk} score (-100 to +100 scale)."
            mutation_lines.append({"badge": "Rel", "level": "accent", "summary": summary, "detail": detail})

        mood_req = str(mut.get("mood_requested") or "").replace("Mood_", "").strip()
        cur_mood = str(mut.get("current_mood") or "").replace("Mood_", "").strip()
        if mood_req and cur_mood:
            mutation_lines.append({
                "badge": "Mood",
                "level": "success",
                "summary": f"{who}: mood {mood_req} → {cur_mood}",
                "detail": "Requested emotion mapped to a live in-game moodlet.",
            })
        elif mood_req or cur_mood:
            lbl = mood_req or cur_mood
            mutation_lines.append({
                "badge": "Mood",
                "level": "success",
                "summary": f"{who}: mood {lbl}",
                "detail": "Current or requested Sim mood state.",
            })

        buffs_added = mut.get("buffs_added") or []
        buff_names = mut.get("buff_names_added") or []
        for idx, bid in enumerate(buffs_added):
            bname = str(buff_names[idx]).strip() if idx < len(buff_names) else ""
            if bname and bname != str(bid):
                summary = f"{who}: +Buff {bname} (#{bid})"
            else:
                summary = f"{who}: +Buff #{bid}"
            mutation_lines.append({"badge": "Buff+", "level": "success", "summary": summary, "detail": "Added buff/moodlet to Sim."})

        for bid in mut.get("buffs_removed") or []:
            mutation_lines.append({"badge": "Buff-", "level": "dim-label", "summary": f"{who}: -Buff #{bid}", "detail": "Removed buff/moodlet from Sim."})

        missing_buffs = mut.get("buffs_missing") or []
        if missing_buffs:
            mutation_lines.append({
                "badge": "Missing",
                "level": "warning",
                "summary": f"{who}: missing buff IDs {', '.join(str(b) for b in missing_buffs[:4])}",
                "detail": "Buff tuning ID was not found in the running game's instance manager.",
            })

        if mut.get("outfit_category"):
            mutation_lines.append({
                "badge": "Outfit",
                "level": "accent",
                "summary": f"{who}: outfit → {mut['outfit_category']}",
                "detail": "Switched Sim's active outfit category.",
            })

        for tid in mut.get("traits_added") or []:
            mutation_lines.append({"badge": "Trait+", "level": "success", "summary": f"{who}: +Trait #{tid}", "detail": "Added trait to Sim."})
        for tid in mut.get("traits_removed") or []:
            mutation_lines.append({"badge": "Trait-", "level": "dim-label", "summary": f"{who}: -Trait #{tid}", "detail": "Removed trait from Sim."})
        for tid in mut.get("skipped_traits") or []:
            mutation_lines.append({"badge": "Skipped", "level": "warning", "summary": f"{who}: refused unsafe trait #{tid}", "detail": "Guardrail blocked non-gameplay lifecycle/occult trait."})

        if mut.get("autonomy_held") is not None:
            held_txt = "ON" if mut["autonomy_held"] else "OFF"
            mutation_lines.append({"badge": "Lock", "level": "dim-label", "summary": f"{who}: autonomy lock {held_txt}", "detail": "Controls whether free-will AI can interrupt roleplay actions."})

    tooltip_lines: list[str] = [f"Turn #{turn_index} · {status_label}"]
    for line in action_lines:
        tooltip_lines.append(f"• {line['summary']}")
        if line["detail"]:
            tooltip_lines.append(f"  {line['detail']}")
    for line in mutation_lines:
        tooltip_lines.append(f"• {line['summary']}")
        if line["detail"]:
            tooltip_lines.append(f"  {line['detail']}")
    if action_error:
        tooltip_lines.append(f"• Action error: {action_error}")
    elif not action_lines and not mutation_lines:
        if gate_skipped:
            tooltip_lines.append("• Router gated this turn as casual banter (no action call).")
        else:
            tooltip_lines.append("• No in-game actions or state changes chosen.")
    if router_summary:
        tooltip_lines.append(f"Router: {router_summary}")
    if action_model:
        tooltip_lines.append(f"Action model: {action_model}")
    if elapsed_ms:
        tooltip_lines.append(f"Elapsed: {elapsed_ms} ms")

    return {
        "turn_index": int(turn_index),
        "timestamp": timestamp or time.strftime("%H:%M:%S"),
        "speaker": str(speaker or "Character"),
        "player_text": str(player_text or ""),
        "status": status,
        "status_label": status_label,
        "status_level": status_level,
        "router_summary": router_summary,
        "model_used": str(model_used or ""),
        "action_model": str(action_model or ""),
        "action_error": str(action_error or ""),
        "elapsed_ms": int(elapsed_ms or 0),
        "action_lines": action_lines,
        "mutation_lines": mutation_lines,
        "plain_tooltip": "\n".join(tooltip_lines),
        "raw": {
            "turn_index": int(turn_index),
            "speaker": str(speaker or "Character"),
            "status": status,
            "router_decision": rdec,
            "model_used": str(model_used or ""),
            "action_model": str(action_model or ""),
            "action_error": str(action_error or ""),
            "elapsed_ms": int(elapsed_ms or 0),
            "actions": act_list,
            "mutations": mut_list,
        },
    }


def short_model_name(model_id: str, max_len: int = 28) -> str:
    """Shorten a provider/model identifier cleanly for pill badges."""
    raw = str(model_id or "").strip()
    if not raw:
        return "Model"
    short = raw.split("/", 1)[-1] if ("/" in raw and len(raw) > max_len) else raw
    if len(short) > max_len:
        return short[: max(1, max_len - 1)].rstrip("-_.") + "…"
    return short


def format_message_model_label(
    model_used: str,
    *,
    router_tier: str = "",
    max_len: int = 44,
) -> str:
    """Format the per-message model caption displayed directly under a reply."""
    raw = str(model_used or "").strip()
    if not raw:
        return ""
    label = f"Model: {short_model_name(raw, max_len=max_len)}"
    tier = str(router_tier or "").strip()
    if tier:
        label = f"{label} · {tier}"
    return label


def format_model_pill_label(profile: str, active_tiers: dict[str, Any] | None) -> str:
    """Format the header model switcher pill label from active tier configs."""
    tiers = active_tiers or {}
    std = tiers.get("standard") or {}
    std_model = str(std.get("model") or "").strip()
    if not std_model:
        return short_model_name(profile or "Model")
    dlg_models = {
        str((tiers.get(t) or {}).get("model") or "").strip()
        for t in _DIALOGUE_TIERS
        if (tiers.get(t) or {}).get("model")
    }
    base = short_model_name(std_model, max_len=24 if len(dlg_models) > 1 else 28)
    if len(dlg_models) > 1:
        return f"{base} · mixed"
    return base


def format_roleplay_pango(text: str) -> str:
    """Safely convert roleplay text into theme-agnostic Pango markup."""
    src = str(text or "")
    out: list[str] = []
    pos = 0
    for match in _ACTION_SPAN_RE.finditer(src):
        start, end = match.span()
        inner = match.group(1)
        if not inner.strip():
            continue
        if start > pos:
            out.append(html.escape(src[pos:start], quote=False))
        escaped_inner = html.escape(match.group(0), quote=False)
        out.append(f'<span style="italic" alpha="78%">{escaped_inner}</span>')
        pos = end
    if pos < len(src):
        out.append(html.escape(src[pos:], quote=False))
    return "".join(out)


def filter_model_dicts(
    models: list[dict[str, Any]],
    query: str = "",
    *,
    tool_calling_only: bool = False,
) -> list[dict[str, Any]]:
    """Filter serialized model catalog entries by token search and tool-calling capability."""
    tokens = [tok.lower() for tok in query.strip().split() if tok.strip()]
    out: list[dict[str, Any]] = []
    for entry in models:
        if tool_calling_only and not entry.get("tool_calling"):
            continue
        if tokens:
            haystack = (
                f"{entry.get('id') or ''} {entry.get('name') or ''} "
                f"{entry.get('owned_by') or ''} {entry.get('provider') or ''}"
            ).lower()
            if not all(tok in haystack for tok in tokens):
                continue
        out.append(entry)
    return out


# Minimal semantic CSS — leaves all Libadwaita chrome, colors, and controls native.
_HUD_CSS = """
.bubble-user {
    background-color: var(--accent-bg-color);
    color: var(--accent-fg-color);
    border-radius: 16px 16px 4px 16px;
    padding: 10px 14px;
}

.bubble-char {
    border-radius: 16px 16px 16px 4px;
    padding: 10px 14px;
}

.chip-meta {
    background-color: color-mix(in srgb, currentColor 10%, transparent);
    border-radius: 999px;
    padding: 2px 8px;
}

.msg-model-footer {
    margin-left: 4px;
    opacity: 0.78;
}

.system-pill {
    background-color: color-mix(in srgb, currentColor 7%, transparent);
    border-radius: 999px;
    padding: 4px 12px;
}

.status-dot {
    font-size: 10px;
}

.tracker-panel {
    border-top: 1px solid color-mix(in srgb, currentColor 14%, transparent);
    background-color: color-mix(in srgb, currentColor 3%, transparent);
    padding: 8px 12px;
}

.tracker-card {
    border-radius: 10px;
    padding: 8px 10px;
}

.tracker-badge {
    border-radius: 999px;
    padding: 1px 7px;
    background-color: color-mix(in srgb, currentColor 12%, transparent);
}

.chip-action-btn {
    padding: 1px 8px;
    min-height: 20px;
}
"""


def _build_hud_app_and_window(client: HUDClient, *, on_close: Callable[[], None] | None = None):
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gio, GLib, Gtk, Pango

    adw_mod = None
    try:
        gi.require_version("Adw", "1")
        from gi.repository import Adw as _Adw

        adw_mod = _Adw
    except (ImportError, ValueError):
        adw_mod = None

    if adw_mod is not None:
        adw_mod.init()
        style_mgr = adw_mod.StyleManager.get_default()
        if hasattr(style_mgr, "set_color_scheme"):
            style_mgr.set_color_scheme(adw_mod.ColorScheme.DEFAULT)
        app = adw_mod.Application(
            application_id="io.sims4st.hud",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        window_cls = adw_mod.ApplicationWindow
    else:
        app = Gtk.Application(
            application_id="io.sims4st.hud",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        window_cls = Gtk.ApplicationWindow

    display = Gdk.Display.get_default()
    if display is not None:
        provider = Gtk.CssProvider()
        if hasattr(provider, "load_from_string"):
            provider.load_from_string(_HUD_CSS)
        else:
            provider.load_from_data(_HUD_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _make_spinner() -> Gtk.Widget:
        if adw_mod is not None and hasattr(adw_mod, "Spinner"):
            return adw_mod.Spinner()
        sp = Gtk.Spinner()
        sp.start()
        return sp

    class _HudWindow(window_cls):  # type: ignore[misc,valid-type]
        def __init__(self) -> None:
            super().__init__()
            self.client = client
            self._on_close = on_close
            self._polling = False
            self._chat_in_flight = False
            self._collapsed = False
            self._compact = False
            self._closed = False
            self._syncing_ui = False
            self._suppress_search = False
            self._suppress_search_text: str | None = None
            self._active_sim_id: int | None = None
            self._preferred_target_sim_id: int | None = None
            self._user_picked_target: bool = False
            self._expanded_height = 520
            self._poll_source_id: int | None = None
            self._events_poll_source_id: int | None = None
            self._events_polling: bool = False
            self._last_event_seq: int = 0
            self._event_seq_initialized: bool = False
            self._thinking_row: Gtk.Widget | None = None
            self._active_file_chooser: Any = None
            self._active_tray_dialog: Any = None

            self._target_items: list[tuple[int, str]] = []
            self._card_items: list[str] = []
            self._profile_items: list[str] = []
            self._provider_items: list[str] = []
            self._providers_meta: dict[str, dict[str, Any]] = {}
            self._active_profile: str = ""
            self._active_tiers: dict[str, dict[str, Any]] = {}
            self._models_by_provider: dict[str, list[dict[str, Any]]] = {}
            self._loading_providers: set[str] = set()
            self._filtered_models: list[dict[str, Any]] = []
            self._tier_rows: dict[str, Any] = {}
            self._scope_keys: list[str] = [k for k, _lbl in _SCOPE_OPTIONS]
            self._action_traces: list[dict[str, Any]] = []
            self._turn_counter: int = 0
            self._last_scene_sims: list[dict[str, Any]] = []

            self.set_title("Sims 4-ST HUD")
            self.set_default_size(660, self._expanded_height)

            if adw_mod is not None:
                self.toast_overlay = adw_mod.ToastOverlay()
                self.toolbar_view = adw_mod.ToolbarView()
                if hasattr(adw_mod, "ToolbarStyle"):
                    self.toolbar_view.set_top_bar_style(adw_mod.ToolbarStyle.RAISED_BORDER)
                    self.toolbar_view.set_bottom_bar_style(adw_mod.ToolbarStyle.RAISED)
                self.toast_overlay.set_child(self.toolbar_view)
                self.set_content(self.toast_overlay)

                # ── Top Bar 1: Native Adw.HeaderBar ──
                self.header_bar = adw_mod.HeaderBar()
                self.window_title = adw_mod.WindowTitle(
                    title="Sims 4-ST",
                    subtitle="Waiting for Sims 4",
                )
                self.header_bar.set_title_widget(self.window_title)
            else:
                self.toast_overlay = None
                self.toolbar_view = None
                root_fallback = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
                self.set_child(root_fallback)
                self.header_bar = Gtk.HeaderBar()
                self.window_title = Gtk.Label(label="Sims 4-ST — Waiting for Sims 4")
                self.header_bar.set_title_widget(self.window_title)
                root_fallback.append(self.header_bar)

            # Status dot
            self.status_dot = Gtk.Label(label="●")
            self.status_dot.add_css_class("status-dot")
            self.status_dot.add_css_class("warning")
            self.status_dot.set_margin_start(6)
            self.status_dot.set_tooltip_text("Waiting for Sims 4")
            self.header_bar.pack_start(self.status_dot)

            # Model Hot-Swap MenuButton + Popover
            self.model_pill = Gtk.MenuButton()
            self.model_pill.add_css_class("flat")
            self.model_pill.set_tooltip_text("Hot-swap profile or LLM model")
            if adw_mod is not None:
                self.model_pill_content = adw_mod.ButtonContent(
                    icon_name="applications-science-symbolic",
                    label="Model",
                )
                self.model_pill.set_child(self.model_pill_content)
            else:
                self.model_pill_content = Gtk.Label(label="Model")
                self.model_pill.set_child(self.model_pill_content)
            self.model_popover = self._build_model_popover()
            self.model_pill.set_popover(self.model_popover)
            self.header_bar.pack_start(self.model_pill)

            # Header end controls
            self.react_btn = Gtk.ToggleButton(icon_name="view-reveal-symbolic")
            self.react_btn.add_css_class("flat")
            self.react_btn.set_tooltip_text("Auto-react to in-game Sim actions (ON/OFF)")
            self.react_btn.set_active(True)

            self.tracker_btn = Gtk.ToggleButton(icon_name="utilities-terminal-symbolic")
            self.tracker_btn.add_css_class("flat")
            self.tracker_btn.set_tooltip_text("Toggle Action Status Tracker (Debug)")

            self.pin_btn = Gtk.ToggleButton(icon_name="view-pin-symbolic")
            self.pin_btn.add_css_class("flat")
            self.pin_btn.set_tooltip_text("Toggle compact toolbar mode")

            self.collapse_btn = Gtk.Button(icon_name="pan-down-symbolic")
            self.collapse_btn.add_css_class("flat")
            self.collapse_btn.set_tooltip_text("Collapse/expand chat feed")

            self.header_bar.pack_end(self.collapse_btn)
            self.header_bar.pack_end(self.pin_btn)
            self.header_bar.pack_end(self.tracker_btn)
            self.header_bar.pack_end(self.react_btn)

            # ── Top Bar 2: Native Scene Toolbar ──
            self.toolbar_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.toolbar_box.set_margin_start(12)
            self.toolbar_box.set_margin_end(12)
            self.toolbar_box.set_margin_top(6)
            self.toolbar_box.set_margin_bottom(6)

            self.target_combo = Gtk.DropDown.new_from_strings([])
            self.target_combo.set_hexpand(True)
            self.target_combo.set_tooltip_text("Character Sim to converse with")

            self.card_combo = Gtk.DropDown.new_from_strings([])
            self.card_combo.set_tooltip_text("Active Character Card")

            self.add_card_btn = Gtk.Button(icon_name="list-add-symbolic")
            self.add_card_btn.add_css_class("flat")
            self.add_card_btn.set_tooltip_text("Add Character Card (.png / .json)")

            self.spawn_btn = Gtk.Button()
            self.spawn_btn.set_tooltip_text("Spawn or reuse selected Character Card on lot")
            if adw_mod is not None:
                self.spawn_btn.set_child(
                    adw_mod.ButtonContent(icon_name="contact-new-symbolic", label="Spawn")
                )
            else:
                self.spawn_btn.set_label("Spawn")

            self.look_btn = Gtk.MenuButton()
            self.look_btn.add_css_class("flat")
            self.look_btn.set_tooltip_text("Customize, save, or apply character appearance")
            if adw_mod is not None:
                self.look_btn.set_child(
                    adw_mod.ButtonContent(icon_name="avatar-default-symbolic", label="Look")
                )
            else:
                self.look_btn.set_label("Look")
            self.look_popover = self._build_look_popover()
            self.look_btn.set_popover(self.look_popover)

            self.end_btn = Gtk.Button(icon_name="edit-clear-all-symbolic")
            self.end_btn.add_css_class("flat")
            self.end_btn.set_tooltip_text("Clear scene memory & release Sim autonomy")

            self.toolbar_box.append(self.target_combo)
            self.toolbar_box.append(self.card_combo)
            self.toolbar_box.append(self.add_card_btn)
            self.toolbar_box.append(self.spawn_btn)
            self.toolbar_box.append(self.look_btn)
            self.toolbar_box.append(self.end_btn)

            if self.toolbar_view is not None:
                self.toolbar_view.add_top_bar(self.header_bar)
                self.toolbar_view.add_top_bar(self.toolbar_box)
            else:
                root_fallback.append(self.toolbar_box)

            # ── Chat Transcript ──
            self.transcript_scroll = Gtk.ScrolledWindow()
            self.transcript_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.transcript_scroll.set_vexpand(True)
            self.transcript_scroll.set_hexpand(True)

            self.messages_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            self.messages_box.set_margin_start(16)
            self.messages_box.set_margin_end(16)
            self.messages_box.set_margin_top(14)
            self.messages_box.set_margin_bottom(14)

            if adw_mod is not None:
                feed_clamp = adw_mod.Clamp(maximum_size=760, tightening_threshold=560)
                feed_clamp.set_child(self.messages_box)
                self.transcript_scroll.set_child(feed_clamp)
            else:
                self.transcript_scroll.set_child(self.messages_box)

            self.tracker_revealer = self._build_action_tracker_panel()

            self.content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            self.content_box.set_vexpand(True)
            self.content_box.set_hexpand(True)
            self.content_box.append(self.transcript_scroll)
            self.content_box.append(self.tracker_revealer)

            if self.toolbar_view is not None:
                self.toolbar_view.set_content(self.content_box)
            else:
                root_fallback.append(self.content_box)

            # ── Bottom Composer Bar ──
            composer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            composer.set_margin_start(12)
            composer.set_margin_end(12)
            composer.set_margin_top(8)
            composer.set_margin_bottom(10)

            self.input_box = Gtk.Entry()
            self.input_box.set_hexpand(True)
            self.input_box.set_placeholder_text("Message or *action* — press Enter to send")

            self.send_btn = Gtk.Button(icon_name="go-up-symbolic")
            self.send_btn.add_css_class("suggested-action")
            self.send_btn.add_css_class("circular")
            self.send_btn.set_tooltip_text("Send message")

            composer.append(self.input_box)
            composer.append(self.send_btn)

            if adw_mod is not None:
                composer_clamp = adw_mod.Clamp(maximum_size=760, tightening_threshold=560)
                composer_clamp.set_child(composer)
                self.toolbar_view.add_bottom_bar(composer_clamp)
            else:
                root_fallback.append(composer)

            self._append_system(
                "Tip (GNOME Wayland): set Sims 4 to Windowed Fullscreen, then press "
                "Alt+Space -> Always on Top. Use the header model button to hot-swap models."
            )

            # Signals
            self.model_popover.connect("show", self._on_model_popover_shown)
            self.react_btn.connect("toggled", self._on_react_btn_toggled)
            self.tracker_btn.connect("toggled", self._on_tracker_btn_toggled)
            self.pin_btn.connect("toggled", self._on_pin_toggled)
            self.collapse_btn.connect("clicked", lambda _btn: self.toggle_collapsed())
            self.target_combo.connect("notify::selected", self._on_target_changed)
            self.card_combo.connect("notify::selected", self._on_card_changed)
            self.add_card_btn.connect("clicked", lambda _btn: self._on_add_card())
            self.spawn_btn.connect("clicked", lambda _btn: self._on_spawn())
            self.end_btn.connect("clicked", lambda _btn: self._on_end_scene())
            self.input_box.connect("activate", lambda _entry: self._send_chat())
            self.send_btn.connect("clicked", lambda _btn: self._send_chat())
            self.connect("close-request", self._on_close_request)

            self._poll_source_id = GLib.timeout_add(4000, self._on_poll_tick)
            self._events_poll_source_id = GLib.timeout_add(1000, self._on_events_poll_tick)

            self._load_history()
            self.refresh_scene()

        @property
        def status_text(self) -> str:
            if adw_mod is not None:
                return str(self.window_title.get_subtitle() or "")
            return str(self.window_title.get_text() or "")

        @property
        def model_pill_label(self) -> str:
            return str(self.model_pill_content.get_label() or "")

        @property
        def is_collapsed(self) -> bool:
            return self._collapsed

        @property
        def is_tracker_visible(self) -> bool:
            return bool(self.tracker_revealer.get_reveal_child())

        def toggle_action_tracker(self, visible: bool | None = None) -> None:
            want = (not self.is_tracker_visible) if visible is None else bool(visible)
            if self._collapsed and want:
                self.toggle_collapsed()
            self.tracker_revealer.set_reveal_child(want)
            if bool(self.tracker_btn.get_active()) != want:
                prev_sync = self._syncing_ui
                self._syncing_ui = True
                try:
                    self.tracker_btn.set_active(want)
                finally:
                    self._syncing_ui = prev_sync

        def _on_tracker_btn_toggled(self, btn: Gtk.ToggleButton) -> None:
            if self._syncing_ui:
                return
            self.toggle_action_tracker(bool(btn.get_active()))

        def _build_action_tracker_panel(self) -> Gtk.Revealer:
            revealer = Gtk.Revealer()
            revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
            revealer.set_reveal_child(False)

            panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            panel.add_css_class("tracker-panel")

            hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            title = Gtk.Label(label="Action Status Tracker")
            title.add_css_class("caption-heading")
            title.set_xalign(0.0)
            hdr.append(title)

            self.tracker_status_pill = Gtk.Label(label="Idle")
            self.tracker_status_pill.add_css_class("caption")
            self.tracker_status_pill.add_css_class("tracker-badge")
            self.tracker_status_pill.add_css_class("dim-label")
            hdr.append(self.tracker_status_pill)

            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            hdr.append(spacer)

            self.tracker_copy_btn = Gtk.Button(label="Copy JSON")
            self.tracker_copy_btn.add_css_class("flat")
            self.tracker_copy_btn.add_css_class("caption")
            self.tracker_copy_btn.set_tooltip_text("Copy action tracker debug traces as JSON")
            self.tracker_copy_btn.connect("clicked", lambda _b: self._copy_action_traces())
            hdr.append(self.tracker_copy_btn)

            self.tracker_clear_btn = Gtk.Button(label="Clear")
            self.tracker_clear_btn.add_css_class("flat")
            self.tracker_clear_btn.add_css_class("caption")
            self.tracker_clear_btn.set_tooltip_text("Clear recorded turn traces")
            self.tracker_clear_btn.connect("clicked", lambda _b: self._clear_action_traces())
            hdr.append(self.tracker_clear_btn)
            panel.append(hdr)

            self.tracker_live_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            live_empty = Gtk.Label(label="Live Sim Queue: waiting for scene data…")
            live_empty.add_css_class("caption")
            live_empty.add_css_class("dim-label")
            live_empty.set_xalign(0.0)
            self.tracker_live_box.append(live_empty)
            panel.append(self.tracker_live_box)

            self.tracker_scroll = Gtk.ScrolledWindow()
            self.tracker_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.tracker_scroll.set_min_content_height(150)
            self.tracker_scroll.set_max_content_height(210)
            self.tracker_scroll.set_propagate_natural_height(True)

            self.tracker_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.tracker_scroll.set_child(self.tracker_list_box)
            panel.append(self.tracker_scroll)

            revealer.set_child(panel)
            return revealer

        def _set_tracker_status_pill(self, label: str, level: str = "dim-label") -> None:
            if not hasattr(self, "tracker_status_pill"):
                return
            self.tracker_status_pill.set_text(label)
            for cls in ("success", "accent", "warning", "error", "dim-label"):
                self.tracker_status_pill.remove_css_class(cls)
            if level in ("success", "accent", "warning", "error", "dim-label"):
                self.tracker_status_pill.add_css_class(level)

        def _clear_box_children(self, box: Gtk.Box) -> None:
            child = box.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                box.remove(child)
                child = nxt

        def _refresh_tracker_live(self) -> None:
            if not hasattr(self, "tracker_live_box"):
                return
            self._clear_box_children(self.tracker_live_box)
            sims = self._last_scene_sims
            if not sims:
                lbl = Gtk.Label(label="Live Sim Queue: waiting for scene data…")
                lbl.add_css_class("caption")
                lbl.add_css_class("dim-label")
                lbl.set_xalign(0.0)
                self.tracker_live_box.append(lbl)
                return
            selected_tid = self._selected_target_sim_id()
            picked: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for s in sims:
                sid = int(s.get("sim_id") or 0)
                if sid == self._active_sim_id or (selected_tid is not None and sid == selected_tid):
                    picked.append(s)
                    seen_ids.add(sid)
            for s in sims:
                if len(picked) >= 3:
                    break
                sid = int(s.get("sim_id") or 0)
                if sid not in seen_ids:
                    picked.append(s)
                    seen_ids.add(sid)
            for s in picked:
                sid = int(s.get("sim_id") or 0)
                line = format_live_sim_queue_line(s, is_active=(self._active_sim_id == sid))
                lbl = Gtk.Label(label=line)
                lbl.add_css_class("caption")
                lbl.add_css_class("dim-label")
                lbl.set_xalign(0.0)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.set_selectable(True)
                self.tracker_live_box.append(lbl)

        def _record_action_trace(self, trace: dict[str, Any]) -> None:
            self._action_traces.insert(0, trace)
            if len(self._action_traces) > 25:
                del self._action_traces[25:]
            self._set_tracker_status_pill(
                str(trace.get("status_label") or "Updated"),
                str(trace.get("status_level") or "dim-label"),
            )
            self._render_action_traces()

        def _render_action_traces(self) -> None:
            if not hasattr(self, "tracker_list_box"):
                return
            self._clear_box_children(self.tracker_list_box)
            if not self._action_traces:
                empty = Gtk.Label(label="No turn traces yet. Send a message to inspect actions and state updates.")
                empty.add_css_class("caption")
                empty.add_css_class("dim-label")
                empty.set_xalign(0.0)
                empty.set_wrap(True)
                self.tracker_list_box.append(empty)
                return

            for trace in self._action_traces:
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                card.add_css_class("card")
                card.add_css_class("tracker-card")

                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                t_hdr = Gtk.Label(
                    label=f"#{trace['turn_index']} · {trace['speaker']} · {trace['timestamp']}"
                )
                t_hdr.add_css_class("caption-heading")
                t_hdr.set_xalign(0.0)
                t_hdr.set_hexpand(True)
                top.append(t_hdr)

                if trace.get("elapsed_ms"):
                    ms_lbl = Gtk.Label(label=f"{trace['elapsed_ms']}ms")
                    ms_lbl.add_css_class("caption")
                    ms_lbl.add_css_class("dim-label")
                    top.append(ms_lbl)

                st_pill = Gtk.Label(label=str(trace.get("status_label") or ""))
                st_pill.add_css_class("caption")
                st_pill.add_css_class("tracker-badge")
                lvl = str(trace.get("status_level") or "dim-label")
                if lvl in ("success", "accent", "warning", "error", "dim-label"):
                    st_pill.add_css_class(lvl)
                top.append(st_pill)
                card.append(top)

                meta_parts: list[str] = []
                if trace.get("model_used"):
                    meta_parts.append(f"Dialogue: {short_model_name(trace['model_used'], max_len=28)}")
                if trace.get("router_summary"):
                    meta_parts.append(f"Router: {trace['router_summary']}")
                if trace.get("action_model"):
                    meta_parts.append(f"Action AI: {short_model_name(trace['action_model'], max_len=24)}")
                if meta_parts:
                    meta_lbl = Gtk.Label(label=" · ".join(meta_parts))
                    meta_lbl.add_css_class("caption")
                    meta_lbl.add_css_class("dim-label")
                    meta_lbl.set_xalign(0.0)
                    meta_lbl.set_wrap(True)
                    meta_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                    card.append(meta_lbl)

                if trace.get("action_error"):
                    err_lbl = Gtk.Label(label=f"Error: {trace['action_error']}")
                    err_lbl.add_css_class("caption")
                    err_lbl.add_css_class("error")
                    err_lbl.set_xalign(0.0)
                    err_lbl.set_wrap(True)
                    err_lbl.set_selectable(True)
                    card.append(err_lbl)

                all_lines = list(trace.get("action_lines") or []) + list(trace.get("mutation_lines") or [])
                if all_lines:
                    for item in all_lines:
                        lrow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                        badge = Gtk.Label(label=str(item.get("badge") or "•"))
                        badge.add_css_class("caption")
                        badge.add_css_class("tracker-badge")
                        blvl = str(item.get("level") or "dim-label")
                        if blvl in ("success", "accent", "warning", "error", "dim-label"):
                            badge.add_css_class(blvl)
                        badge.set_valign(Gtk.Align.START)
                        lrow.append(badge)

                        tcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
                        sum_lbl = Gtk.Label(label=str(item.get("summary") or ""))
                        sum_lbl.add_css_class("caption")
                        sum_lbl.set_xalign(0.0)
                        sum_lbl.set_wrap(True)
                        sum_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                        sum_lbl.set_selectable(True)
                        tcol.append(sum_lbl)
                        if item.get("detail"):
                            det_lbl = Gtk.Label(label=str(item["detail"]))
                            det_lbl.add_css_class("caption")
                            det_lbl.add_css_class("dim-label")
                            det_lbl.set_xalign(0.0)
                            det_lbl.set_wrap(True)
                            det_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                            det_lbl.set_selectable(True)
                            tcol.append(det_lbl)
                        lrow.append(tcol)
                        card.append(lrow)
                elif not trace.get("action_error"):
                    note = (
                        "Router gated this turn (casual banter) — no action model call."
                        if trace.get("status") == "skipped_by_router"
                        else "No actions or state mutations were chosen on this turn."
                    )
                    note_lbl = Gtk.Label(label=note)
                    note_lbl.add_css_class("caption")
                    note_lbl.add_css_class("dim-label")
                    note_lbl.set_xalign(0.0)
                    note_lbl.set_wrap(True)
                    card.append(note_lbl)

                self.tracker_list_box.append(card)

        def _copy_action_traces(self) -> None:
            payload = json.dumps([t.get("raw") or t for t in self._action_traces], indent=2, ensure_ascii=False)
            display_obj = Gdk.Display.get_default()
            if display_obj is not None:
                clipboard = display_obj.get_clipboard()
                if clipboard is not None:
                    clipboard.set(payload)
                    self._show_toast("Copied action traces JSON")
                    return
            self._show_toast("Clipboard unavailable")

        def _clear_action_traces(self) -> None:
            self._action_traces.clear()
            self._set_tracker_status_pill("Idle", "dim-label")
            self._render_action_traces()

        def _show_toast(self, message: str, *, timeout: int = 3) -> None:
            if adw_mod is not None and self.toast_overlay is not None:
                self.toast_overlay.add_toast(adw_mod.Toast(title=message, timeout=timeout))

        def _build_look_popover(self) -> Gtk.Popover:
            pop = Gtk.Popover()
            pop.set_has_arrow(True)
            pop.set_autohide(True)

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            box.set_size_request(290, -1)
            box.set_margin_start(8)
            box.set_margin_end(8)
            box.set_margin_top(8)
            box.set_margin_bottom(8)
            pop.set_child(box)

            self.look_status_label = Gtk.Label(label="No saved look yet")
            self.look_status_label.add_css_class("caption")
            self.look_status_label.add_css_class("dim-label")
            self.look_status_label.set_xalign(0.0)
            self.look_status_label.set_wrap(True)
            box.append(self.look_status_label)

            self.look_prompt_entry = Gtk.Entry()
            self.look_prompt_entry.set_placeholder_text("Optional style note (e.g. gothic, glasses)…")
            self.look_prompt_entry.connect("activate", lambda _e: self._on_auto_generate_look())
            box.append(self.look_prompt_entry)

            self.auto_look_btn = Gtk.Button(label="Auto-Generate Look (AI)")
            self.auto_look_btn.add_css_class("suggested-action")
            self.auto_look_btn.set_tooltip_text(
                "Use active LLM + CAS catalog to generate outfits & apply to target Sim"
            )
            self.auto_look_btn.connect("clicked", lambda _b: self._on_auto_generate_look())
            box.append(self.auto_look_btn)

            self.import_tray_btn = Gtk.Button(label="Import Base Sim from Tray…")
            self.import_tray_btn.set_tooltip_text(
                "Load a hand-crafted Sim face/body from The Sims 4/Tray/"
            )
            self.import_tray_btn.connect("clicked", lambda _b: self._on_import_tray_clicked())
            box.append(self.import_tray_btn)

            self.adapt_card_btn = Gtk.Button(label="Adapt Card to Sims 4 (AI)")
            self.adapt_card_btn.set_tooltip_text(
                "Repair description, switch to dynamic {{char_appearance}}, format as PList+Ali:Chat, and fit into your Sims 4 world map"
            )
            self.adapt_card_btn.connect("clicked", lambda _b: self._on_adapt_card())
            box.append(self.adapt_card_btn)

            self.restore_card_btn = Gtk.Button(label="Revert Card to Original")
            self.restore_card_btn.add_css_class("flat")
            self.restore_card_btn.set_tooltip_text(
                "Restore the untouched original character card backup from .originals/"
            )
            self.restore_card_btn.connect("clicked", lambda _b: self._on_restore_card())
            box.append(self.restore_card_btn)

            box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

            self.edit_cas_btn = Gtk.Button(label="Edit Target in CAS")
            self.edit_cas_btn.set_tooltip_text("Open target Sim in Create-a-Sim (full edit mode)")
            self.edit_cas_btn.connect("clicked", lambda _b: self._on_open_cas())
            box.append(self.edit_cas_btn)

            self.save_look_btn = Gtk.Button(label="Save Target's Look to Card")
            self.save_look_btn.set_tooltip_text("Capture target Sim's face, body, skin, voice, and outfits")
            self.save_look_btn.connect("clicked", lambda _b: self._on_save_look())
            box.append(self.save_look_btn)

            self.apply_look_btn = Gtk.Button(label="Apply Saved Look to Target")
            self.apply_look_btn.set_tooltip_text("Overwrite target Sim's look with this card's saved look")
            self.apply_look_btn.connect("clicked", lambda _b: self._on_apply_look())
            box.append(self.apply_look_btn)

            self.spawn_new_btn = Gtk.Button(label="Spawn Fresh Copy")
            self.spawn_new_btn.add_css_class("flat")
            self.spawn_new_btn.set_tooltip_text("Create a new Sim even if one with the same name exists")
            self.spawn_new_btn.connect("clicked", lambda _b: (self.look_popover.popdown(), self._on_spawn(force_new=True)))
            box.append(self.spawn_new_btn)

            box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

            self.delete_sim_btn = Gtk.Button(label="Delete Target Sim…")
            self.delete_sim_btn.add_css_class("destructive-action")
            self.delete_sim_btn.set_tooltip_text(
                "Permanently delete the currently selected target Sim from this save"
            )
            self.delete_sim_btn.connect("clicked", lambda _b: self._on_delete_sim_clicked())
            box.append(self.delete_sim_btn)

            return pop

        def _build_model_popover(self) -> Gtk.Popover:
            pop = Gtk.Popover()
            pop.set_has_arrow(True)
            pop.set_autohide(True)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            root.set_size_request(410, -1)
            root.set_margin_start(6)
            root.set_margin_end(6)
            root.set_margin_top(6)
            root.set_margin_bottom(6)
            pop.set_child(root)

            if adw_mod is not None:
                self.popover_stack = adw_mod.ViewStack()
                switcher = adw_mod.ViewSwitcher()
                switcher.set_stack(self.popover_stack)
                switcher.set_policy(adw_mod.ViewSwitcherPolicy.WIDE)
                root.append(switcher)
                root.append(self.popover_stack)
            else:
                self.popover_stack = Gtk.Stack()
                switcher = Gtk.StackSwitcher()
                switcher.set_stack(self.popover_stack)
                root.append(switcher)
                root.append(self.popover_stack)

            # ── Page 1: Swap Model ──
            swap_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            swap_page.set_margin_top(4)

            controls_list = Gtk.ListBox()
            controls_list.set_selection_mode(Gtk.SelectionMode.NONE)
            controls_list.add_css_class("boxed-list")

            if adw_mod is not None:
                self.profile_dropdown = adw_mod.ComboRow(title="Profile")
                self.profile_dropdown.set_model(Gtk.StringList.new([]))
                self.scope_dropdown = adw_mod.ComboRow(title="Apply to")
                self.scope_dropdown.set_model(
                    Gtk.StringList.new([lbl for _k, lbl in _SCOPE_OPTIONS])
                )
                self.provider_dropdown = adw_mod.ComboRow(title="Provider")
                self.provider_dropdown.set_model(Gtk.StringList.new([]))
                self.refresh_models_btn = Gtk.Button(icon_name="view-refresh-symbolic")
                self.refresh_models_btn.add_css_class("flat")
                self.refresh_models_btn.set_valign(Gtk.Align.CENTER)
                self.refresh_models_btn.set_tooltip_text("Refresh model catalog from provider")
                self.provider_dropdown.add_suffix(self.refresh_models_btn)

                controls_list.append(self.profile_dropdown)
                controls_list.append(self.scope_dropdown)
                controls_list.append(self.provider_dropdown)
            else:
                self.profile_dropdown = Gtk.DropDown.new_from_strings([])
                self.scope_dropdown = Gtk.DropDown.new_from_strings(
                    [lbl for _k, lbl in _SCOPE_OPTIONS]
                )
                self.provider_dropdown = Gtk.DropDown.new_from_strings([])
                self.refresh_models_btn = Gtk.Button(icon_name="view-refresh-symbolic")
                self.refresh_models_btn.add_css_class("flat")
                controls_list.append(self.profile_dropdown)
                controls_list.append(self.scope_dropdown)
                prov_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                self.provider_dropdown.set_hexpand(True)
                prov_row.append(self.provider_dropdown)
                prov_row.append(self.refresh_models_btn)
                controls_list.append(prov_row)
            swap_page.append(controls_list)

            # Search / custom model ID + Tools filter
            search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.model_search_entry = Gtk.SearchEntry()
            self.model_search_entry.set_hexpand(True)
            self.model_search_entry.set_placeholder_text("Search catalog or custom model ID…")
            self.tools_filter_btn = Gtk.ToggleButton(label="Tools")
            self.tools_filter_btn.add_css_class("flat")
            self.tools_filter_btn.set_tooltip_text("Show tool-calling models only")
            search_row.append(self.model_search_entry)
            search_row.append(self.tools_filter_btn)
            swap_page.append(search_row)

            # Scrollable catalog list
            cat_scroll = Gtk.ScrolledWindow()
            cat_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            cat_scroll.set_min_content_height(180)
            cat_scroll.set_max_content_height(210)
            cat_scroll.set_propagate_natural_height(True)

            self.model_listbox = Gtk.ListBox()
            self.model_listbox.add_css_class("boxed-list")
            self.model_listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
            cat_scroll.set_child(self.model_listbox)
            swap_page.append(cat_scroll)

            self.popover_status_label = Gtk.Label(label="")
            self.popover_status_label.add_css_class("caption")
            self.popover_status_label.add_css_class("dim-label")
            self.popover_status_label.set_xalign(0.0)
            self.popover_status_label.set_ellipsize(Pango.EllipsizeMode.END)
            swap_page.append(self.popover_status_label)

            # Persist SwitchRow
            persist_list = Gtk.ListBox()
            persist_list.set_selection_mode(Gtk.SelectionMode.NONE)
            persist_list.add_css_class("boxed-list")
            if adw_mod is not None:
                self.persist_check = adw_mod.SwitchRow(title="Save to config.toml")
            else:
                self.persist_check = Gtk.CheckButton(label="Save to config.toml")
            persist_list.append(self.persist_check)
            swap_page.append(persist_list)

            # Primary pill CTA
            self.swap_btn = Gtk.Button(label="Swap Model")
            self.swap_btn.add_css_class("suggested-action")
            self.swap_btn.add_css_class("pill")
            self.swap_btn.set_halign(Gtk.Align.FILL)
            swap_page.append(self.swap_btn)

            if adw_mod is not None:
                page_swap = self.popover_stack.add_titled(swap_page, "swap", "Swap Model")
                page_swap.set_icon_name("applications-science-symbolic")
            else:
                self.popover_stack.add_titled(swap_page, "swap", "Swap Model")

            # ── Page 2: Active Tiers Overview ──
            tiers_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            tiers_page.set_margin_top(4)

            tiers_list = Gtk.ListBox()
            tiers_list.set_selection_mode(Gtk.SelectionMode.NONE)
            tiers_list.add_css_class("boxed-list")
            for tier_key in _TIER_ORDER:
                tier_label = _TIER_LABELS.get(tier_key, tier_key)
                if adw_mod is not None:
                    row = adw_mod.ActionRow(title=tier_label, subtitle="—")
                    row.set_use_markup(False)
                    row.set_activatable(True)
                    arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
                    arrow.add_css_class("dim-label")
                    row.add_suffix(arrow)
                    row.connect("activated", lambda _r, tk=tier_key: self._jump_to_tier(tk))
                else:
                    row = Gtk.Button(label=f"{tier_label}: —")
                    row.connect("clicked", lambda _b, tk=tier_key: self._jump_to_tier(tk))
                tiers_list.append(row)
                self._tier_rows[tier_key] = row
            tiers_page.append(tiers_list)

            tiers_hint = Gtk.Label(label="Select a tier to edit its model and provider.")
            tiers_hint.add_css_class("caption")
            tiers_hint.add_css_class("dim-label")
            tiers_hint.set_xalign(0.0)
            tiers_page.append(tiers_hint)

            if adw_mod is not None:
                page_tiers = self.popover_stack.add_titled(tiers_page, "tiers", "Tiers")
                page_tiers.set_icon_name("preferences-system-symbolic")
            else:
                self.popover_stack.add_titled(tiers_page, "tiers", "Tiers")

            # Popover signals
            self.profile_dropdown.connect("notify::selected", self._on_profile_dropdown_changed)
            self.provider_dropdown.connect("notify::selected", self._on_provider_dropdown_changed)
            self.refresh_models_btn.connect(
                "clicked",
                lambda _b: self._fetch_models_for_selected_provider(refresh=True),
            )
            self.model_search_entry.connect("search-changed", self._on_search_changed)
            self.model_search_entry.connect("activate", lambda _e: self._on_swap_model())
            self.tools_filter_btn.connect("toggled", lambda _b: self._render_model_list())
            self.model_listbox.connect("row-selected", self._on_model_row_selected)
            self.model_listbox.connect("row-activated", self._on_model_row_activated)
            self.swap_btn.connect("clicked", lambda _b: self._on_swap_model())

            return pop

        def _jump_to_tier(self, tier_key: str) -> None:
            if tier_key in self._scope_keys:
                idx = self._scope_keys.index(tier_key)
                prev_sync = self._syncing_ui
                self._syncing_ui = True
                try:
                    self.scope_dropdown.set_selected(idx)
                finally:
                    self._syncing_ui = prev_sync
            tier_prov = str((self._active_tiers.get(tier_key) or {}).get("provider") or "")
            if tier_prov and tier_prov in self._provider_items:
                pidx = self._provider_items.index(tier_prov)
                prev_sync = self._syncing_ui
                self._syncing_ui = True
                try:
                    self.provider_dropdown.set_selected(pidx)
                finally:
                    self._syncing_ui = prev_sync
                if tier_prov in self._models_by_provider:
                    self._render_model_list()
                else:
                    self._fetch_models_for_selected_provider(refresh=False)
            self.popover_stack.set_visible_child_name("swap")

        def _post_ui(self, fn: Callable[[], None]) -> None:
            def _wrapper() -> bool:
                if not self._closed:
                    fn()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_wrapper)

        def _spawn_worker(self, fn: Callable[[], None]) -> None:
            def _guarded() -> None:
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    err_msg = f"Background task failed: {type(exc).__name__}: {exc}"
                    self._post_ui(lambda: self._append_system(err_msg))

            threading.Thread(target=_guarded, daemon=True).start()

        def _on_react_btn_toggled(self, btn: Gtk.ToggleButton) -> None:
            if self._syncing_ui:
                return
            enabled = bool(btn.get_active())

            def _work() -> None:
                res = self.client.set_react_mode(enabled=enabled, persist=True)

                def _done() -> None:
                    if not res.get("ok"):
                        prev_sync = self._syncing_ui
                        self._syncing_ui = True
                        try:
                            self.react_btn.set_active(not enabled)
                        finally:
                            self._syncing_ui = prev_sync
                        self._show_toast(f"Auto-react update failed: {res.get('error', 'unknown')}")
                        return
                    self._show_toast(f"Auto-react to in-game actions: {'ON' if enabled else 'OFF'}")

                self._post_ui(_done)

            self._spawn_worker(_work)

        def _on_events_poll_tick(self) -> bool:
            if self._closed:
                return GLib.SOURCE_REMOVE
            self._poll_events()
            return GLib.SOURCE_CONTINUE

        def _poll_events(self) -> None:
            if self._events_polling or self._closed:
                return
            self._events_polling = True
            after_seq = self._last_event_seq

            def _work() -> None:
                try:
                    res = self.client.poll_updates(after_seq=after_seq)
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

                def _done() -> None:
                    self._events_polling = False
                    self._on_events_polled(res)

                self._post_ui(_done)

            self._spawn_worker(_work)

        def _on_events_polled(self, data: dict[str, Any]) -> None:
            if not isinstance(data, dict) or not data.get("ok"):
                return
            latest_seq = int(data.get("latest_seq") or 0)
            if not self._event_seq_initialized:
                self._event_seq_initialized = True
                if latest_seq > self._last_event_seq:
                    self._last_event_seq = latest_seq
                return
            if latest_seq < self._last_event_seq:
                self._last_event_seq = 0
            events = list(data.get("events") or [])
            for ev in events:
                seq = int(ev.get("seq") or 0)
                if seq <= self._last_event_seq:
                    continue
                self._last_event_seq = seq
                etype = str(ev.get("type") or "")
                edata = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                if etype == "reaction_started":
                    actor_name = str(edata.get("actor_name") or "You")
                    action_text = str(edata.get("action_text") or "").strip()
                    if action_text:
                        self._append_turn(actor_name, action_text, is_user=True)
                    self._show_thinking()
                    self._set_tracker_status_pill("Reacting…", "accent")
                elif etype == "reaction_turn":
                    if not self._chat_in_flight:
                        self._clear_thinking()
                    turn_payload = edata.get("turn") if isinstance(edata.get("turn"), dict) else None
                    if turn_payload is not None:
                        self._render_assistant_turn(turn_payload, str(edata.get("action_text") or ""))
                    self.refresh_scene()
                elif etype == "reaction_error":
                    if not self._chat_in_flight:
                        self._clear_thinking()
                    self._set_tracker_status_pill("Error", "error")
                    self._append_system(f"In-game reaction error: {edata.get('error', 'unknown')}")
            if latest_seq > self._last_event_seq:
                self._last_event_seq = latest_seq

        def _on_poll_tick(self) -> bool:
            if self._closed:
                return GLib.SOURCE_REMOVE
            self.refresh_scene()
            return GLib.SOURCE_CONTINUE

        def _on_close_request(self, _win) -> bool:
            self._closed = True
            if self._poll_source_id is not None:
                GLib.source_remove(self._poll_source_id)
                self._poll_source_id = None
            if self._events_poll_source_id is not None:
                GLib.source_remove(self._events_poll_source_id)
                self._events_poll_source_id = None
            if self._on_close is not None:
                self._on_close()
            return False

        def toggle_collapsed(self) -> None:
            self._collapsed = not self._collapsed
            if self._collapsed:
                h = self.get_height()
                if h >= 180:
                    self._expanded_height = h
                self.toolbar_box.set_visible(False)
                self.transcript_scroll.set_visible(False)
                self.tracker_revealer.set_visible(False)
                self.collapse_btn.set_icon_name("pan-up-symbolic")
                self.set_default_size(self.get_width() or 660, 112)
            else:
                self.toolbar_box.set_visible(not self._compact)
                self.transcript_scroll.set_visible(True)
                self.tracker_revealer.set_visible(True)
                self.collapse_btn.set_icon_name("pan-down-symbolic")
                self.set_default_size(self.get_width() or 660, self._expanded_height)

        def _on_pin_toggled(self, btn: Gtk.ToggleButton) -> None:
            self._compact = bool(btn.get_active())
            if not self._collapsed:
                self.toolbar_box.set_visible(not self._compact)

        def _set_status(self, text: str, state: str = "warning") -> None:
            css_state = {"live": "success", "warn": "warning", "offline": "error"}.get(state, state)
            if adw_mod is not None:
                self.window_title.set_subtitle(text)
            else:
                self.window_title.set_text(f"Sims 4-ST — {text}")
            self.status_dot.set_tooltip_text(text)
            for cls in ("success", "warning", "error"):
                self.status_dot.remove_css_class(cls)
            if css_state in ("success", "warning", "error"):
                self.status_dot.add_css_class(css_state)

        def _scroll_to_bottom(self) -> None:
            def _do_scroll() -> bool:
                if self._closed:
                    return GLib.SOURCE_REMOVE
                adj = self.transcript_scroll.get_vadjustment()
                if adj is not None:
                    adj.set_value(max(0.0, adj.get_upper() - adj.get_page_size()))
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_do_scroll)

        def _append_system(self, msg: str) -> None:
            pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
            pill.set_halign(Gtk.Align.CENTER)
            pill.add_css_class("system-pill")
            lbl = Gtk.Label(label=msg)
            lbl.add_css_class("caption")
            lbl.add_css_class("dim-label")
            lbl.set_wrap(True)
            lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lbl.set_max_width_chars(64)
            lbl.set_justify(Gtk.Justification.CENTER)
            pill.append(lbl)
            self.messages_box.append(pill)
            self._scroll_to_bottom()

        def _append_turn(
            self,
            speaker: str,
            text: str,
            *,
            is_user: bool,
            badge: str = "",
            model_used: str = "",
            router_tier: str = "",
            trace: dict[str, Any] | None = None,
        ) -> None:
            bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

            speaker_lbl = Gtk.Label(label=speaker)
            speaker_lbl.add_css_class("caption-heading")
            speaker_lbl.set_xalign(0.0)
            if not is_user:
                speaker_lbl.add_css_class("accent")
            bubble.append(speaker_lbl)

            body_lbl = Gtk.Label()
            body_lbl.set_markup(format_roleplay_pango(text))
            body_lbl.set_wrap(True)
            body_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            body_lbl.set_max_width_chars(56)
            body_lbl.set_xalign(0.0)
            body_lbl.set_selectable(True)
            bubble.append(body_lbl)

            if is_user:
                bubble.add_css_class("bubble-user")
                bubble.set_halign(Gtk.Align.END)
                self.messages_box.append(bubble)
            else:
                bubble.add_css_class("card")
                bubble.add_css_class("bubble-char")
                if badge:
                    chips = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    chips.set_margin_top(2)
                    achip = Gtk.Button()
                    achip.add_css_class("flat")
                    achip.add_css_class("chip-meta")
                    achip.add_css_class("chip-action-btn")
                    if trace is not None:
                        tlvl = str(trace.get("status_level") or "")
                        if tlvl in ("warning", "error"):
                            achip.add_css_class(tlvl)
                        if trace.get("plain_tooltip"):
                            achip.set_tooltip_text(str(trace["plain_tooltip"]))
                    albl = Gtk.Label(label=badge)
                    albl.add_css_class("caption")
                    if trace is None or str(trace.get("status_level") or "") not in ("warning", "error"):
                        albl.add_css_class("dim-label")
                    albl.set_ellipsize(Pango.EllipsizeMode.END)
                    albl.set_max_width_chars(44)
                    achip.set_child(albl)
                    achip.connect("clicked", lambda _b: self.toggle_action_tracker(True))
                    chips.append(achip)
                    bubble.append(chips)

                msg_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                msg_col.append(bubble)

                footer_text = format_message_model_label(model_used, router_tier=router_tier)
                if footer_text:
                    model_lbl = Gtk.Label(label=footer_text)
                    model_lbl.add_css_class("msg-model-footer")
                    model_lbl.add_css_class("caption")
                    model_lbl.add_css_class("dim-label")
                    model_lbl.set_xalign(0.0)
                    model_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                    model_lbl.set_max_width_chars(56)
                    model_lbl.set_margin_start(4)
                    tooltip_parts = [f"Dialogue model: {model_used}"]
                    if trace is not None and trace.get("action_model"):
                        tooltip_parts.append(f"Action AI: {trace['action_model']}")
                    model_lbl.set_tooltip_text("\n".join(tooltip_parts))
                    msg_col.append(model_lbl)

                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                row.set_halign(Gtk.Align.START)
                if adw_mod is not None:
                    avatar = adw_mod.Avatar(size=30, text=speaker, show_initials=True)
                    avatar.set_valign(Gtk.Align.END)
                    row.append(avatar)
                row.append(msg_col)
                self.messages_box.append(row)

            self._scroll_to_bottom()

        def _show_thinking(self) -> None:
            self._clear_thinking()
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.set_halign(Gtk.Align.START)
            if adw_mod is not None:
                avatar = adw_mod.Avatar(size=30, text="…", show_initials=False)
                avatar.set_valign(Gtk.Align.END)
                row.append(avatar)
            bubble = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            bubble.add_css_class("card")
            bubble.add_css_class("bubble-char")
            bubble.append(_make_spinner())
            lbl = Gtk.Label(label="Thinking…")
            lbl.add_css_class("dim-label")
            bubble.append(lbl)
            row.append(bubble)
            self._thinking_row = row
            self.messages_box.append(row)
            self._scroll_to_bottom()

        def _clear_thinking(self) -> None:
            if self._thinking_row is not None:
                self.messages_box.remove(self._thinking_row)
                self._thinking_row = None

        def _set_dropdown_items(
            self,
            dropdown: Any,
            labels: list[str],
            selected_index: int = -1,
        ) -> None:
            prev_sync = self._syncing_ui
            self._syncing_ui = True
            try:
                dropdown.set_model(Gtk.StringList.new(labels))
                if 0 <= selected_index < len(labels):
                    dropdown.set_selected(selected_index)
            finally:
                self._syncing_ui = prev_sync

        def _selected_target_sim_id(self) -> int | None:
            idx = int(self.target_combo.get_selected())
            if 0 <= idx < len(self._target_items):
                return self._target_items[idx][0]
            return None

        def _selected_card_id(self) -> str | None:
            idx = int(self.card_combo.get_selected())
            if 0 <= idx < len(self._card_items):
                return self._card_items[idx]
            return None

        def _selected_scope_key(self) -> str:
            idx = int(self.scope_dropdown.get_selected())
            if 0 <= idx < len(self._scope_keys):
                return self._scope_keys[idx]
            return "dialogue"

        def _selected_provider(self) -> str:
            idx = int(self.provider_dropdown.get_selected())
            if 0 <= idx < len(self._provider_items):
                return self._provider_items[idx]
            return ""

        def _sync_model_state(self, data: dict[str, Any]) -> None:
            if data.get("profile"):
                self._active_profile = str(data["profile"])
            if isinstance(data.get("active_tiers"), dict):
                self._active_tiers = dict(data["active_tiers"])
            if isinstance(data.get("providers"), dict):
                self._providers_meta = dict(data["providers"])

            pill_text = format_model_pill_label(self._active_profile, self._active_tiers)
            self.model_pill_content.set_label(pill_text)

            profiles = list(data.get("profiles") or [])
            if profiles and profiles != self._profile_items:
                self._profile_items = profiles
                idx = profiles.index(self._active_profile) if self._active_profile in profiles else 0
                self._set_dropdown_items(self.profile_dropdown, profiles, idx)
            elif self._active_profile in self._profile_items:
                idx = self._profile_items.index(self._active_profile)
                prev_sync = self._syncing_ui
                self._syncing_ui = True
                try:
                    self.profile_dropdown.set_selected(idx)
                finally:
                    self._syncing_ui = prev_sync

            prov_names = list(self._providers_meta.keys())
            if prov_names and prov_names != self._provider_items:
                self._provider_items = prov_names
                std_prov = str((self._active_tiers.get("standard") or {}).get("provider") or "")
                idx = prov_names.index(std_prov) if std_prov in prov_names else 0
                self._set_dropdown_items(self.provider_dropdown, prov_names, idx)

            for tk in _TIER_ORDER:
                tc = self._active_tiers.get(tk) or {}
                prov = str(tc.get("provider") or "")
                mod = str(tc.get("model") or "")
                sub = f"{prov} / {mod}" if prov and mod else (mod or prov or "—")
                row = self._tier_rows.get(tk)
                if row is not None:
                    if adw_mod is not None and hasattr(row, "set_subtitle"):
                        row.set_subtitle(sub)
                    else:
                        row.set_label(f"{_TIER_LABELS.get(tk, tk)}: {sub}")

        def _clear_messages(self) -> None:
            while True:
                child = self.messages_box.get_first_child()
                if child is None:
                    break
                self.messages_box.remove(child)
            self._thinking_row = None

        def _load_history(self, *, replace: bool = False) -> None:
            def _work() -> None:
                res = self.client.history(limit=12)
                self._post_ui(lambda: self._on_history(res, replace=replace))

            self._spawn_worker(_work)

        def _on_history(self, data: dict[str, Any], *, replace: bool = False) -> None:
            if not data.get("ok"):
                return
            if replace:
                self._clear_messages()
                self._action_traces.clear()
                self._turn_counter = 0
                self._render_action_traces()
            hist_seq = data.get("latest_event_seq")
            if hist_seq is not None:
                self._last_event_seq = max(self._last_event_seq, int(hist_seq))
                self._event_seq_initialized = True
            for turn in data.get("turns") or []:
                is_user = turn.get("role") == "user"
                actions = turn.get("actions") or []
                mutations = turn.get("mutations") or []
                badge = format_action_summary(actions, mutations)
                trace: dict[str, Any] | None = None
                if not is_user and (
                    actions
                    or mutations
                    or turn.get("action_status")
                    or turn.get("action_error")
                    or turn.get("router_summary")
                ):
                    self._turn_counter += 1
                    r_sum = turn.get("router_summary") if isinstance(turn.get("router_summary"), dict) else {}
                    if not r_sum and turn.get("router_tier"):
                        r_sum = {"recommended_tier": turn["router_tier"]}
                    trace = build_action_trace_entry(
                        turn_index=self._turn_counter,
                        speaker=str(turn.get("speaker") or "Sim"),
                        actions=actions,
                        mutations=mutations,
                        router_decision=r_sum,
                        model_used=str(turn.get("model_used") or ""),
                        action_model=str(turn.get("action_model") or ""),
                        action_error=str(turn.get("action_error") or ""),
                        action_status=str(turn.get("action_status") or ""),
                        action_gate_skipped=bool(r_sum.get("gate_skipped")),
                    )
                    self._record_action_trace(trace)
                r_sum_obj = turn.get("router_summary") if isinstance(turn.get("router_summary"), dict) else {}
                hist_tier = str(turn.get("router_tier") or r_sum_obj.get("recommended_tier") or "")
                self._append_turn(
                    str(turn.get("speaker") or turn.get("role") or "Sim"),
                    str(turn.get("content") or ""),
                    is_user=is_user,
                    badge=badge,
                    model_used=str(turn.get("model_used") or ""),
                    router_tier=hist_tier,
                    trace=trace,
                )

        def refresh_scene(self) -> None:
            if self._polling or self._chat_in_flight:
                return
            self._polling = True

            def _work() -> None:
                try:
                    res = self.client.scene(radius=16.0)
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

                def _done() -> None:
                    self._polling = False
                    self._on_scene(res)

                self._post_ui(_done)

            self._spawn_worker(_work)

        def _on_scene(self, data: dict[str, Any]) -> None:
            if not data.get("ok"):
                if data.get("error") == "control_timeout":
                    self._set_status("Daemon busy…", "warning")
                else:
                    self._set_status("Daemon offline", "error")
                return

            connected = bool(data.get("connected"))
            scene = data.get("scene") or {}
            lot = scene.get("lot") or {}
            lot_name = lot.get("name") or "Active Lot"
            hhmm = lot.get("sim_time_hhmm") or ""
            if connected and scene.get("error") == "bridge_timeout":
                self._set_status("Live · Paused / Loading", "warning")
            elif connected:
                self._set_status(f"Live · {lot_name} {hhmm}".strip(), "success")
            else:
                self._set_status("Waiting for Sims 4", "warning")

            self._sync_model_state(data)

            if "react_to_game_actions" in data and hasattr(self, "react_btn"):
                want_react = bool(data["react_to_game_actions"])
                if bool(self.react_btn.get_active()) != want_react:
                    prev_sync = self._syncing_ui
                    self._syncing_ui = True
                    try:
                        self.react_btn.set_active(want_react)
                    finally:
                        self._syncing_ui = prev_sync

            if not self._event_seq_initialized and data.get("latest_event_seq") is not None:
                self._last_event_seq = max(self._last_event_seq, int(data["latest_event_seq"]))
                self._event_seq_initialized = True

            cards = list(data.get("characters") or [])
            active_card = str(data.get("active_character") or "")
            if cards and cards != self._card_items:
                self._card_items = cards
                idx = cards.index(active_card) if active_card in cards else 0
                self._set_dropdown_items(self.card_combo, cards, idx)
            elif active_card and active_card in self._card_items and self._selected_card_id() != active_card:
                self._syncing_ui = True
                try:
                    self.card_combo.set_selected(self._card_items.index(active_card))
                finally:
                    self._syncing_ui = False

            look_info = data.get("active_character_look")
            if isinstance(look_info, dict) and hasattr(self, "look_status_label"):
                if look_info.get("has_saved_look"):
                    src_name = str(look_info.get("source_name") or "").strip()
                    cats = list(look_info.get("outfit_categories") or [])
                    ocount = int(look_info.get("outfit_count") or len(cats) or 0)
                    extras: list[str] = []
                    if ocount:
                        extras.append(f"{ocount} outfits")
                    if look_info.get("has_facial_sliders"):
                        extras.append("sliders")
                    if look_info.get("tray_preset_id"):
                        extras.append("tray")
                    suffix = f" ({', '.join(extras)})" if extras else ""
                    if src_name:
                        self.look_status_label.set_text(f"Saved look: {src_name}{suffix}")
                    else:
                        self.look_status_label.set_text(f"Saved look ready{suffix}")
                else:
                    self.look_status_label.set_text("No saved look — edit in CAS, Tray, or JSON")

            sims = list(scene.get("sims") or [])
            if sims:
                scene_active_sid = int(scene.get("active_sim_id") or 0) or None
                flagged_active_sid = None
                for s in sims:
                    if s.get("is_active") and s.get("sim_id"):
                        flagged_active_sid = int(s["sim_id"])
                        break
                first_sid = int(sims[0].get("sim_id") or 0) or None
                resolved_active_sid = scene_active_sid or flagged_active_sid or first_sid
                if resolved_active_sid is not None:
                    self._active_sim_id = resolved_active_sid
                prev_target = self._selected_target_sim_id()
                name_counts: dict[str, int] = {}
                for s in sims:
                    nkey = str(s.get("name") or "").strip().lower()
                    if nkey:
                        name_counts[nkey] = name_counts.get(nkey, 0) + 1
                new_items: list[tuple[int, str]] = []
                for s in sims:
                    sid = int(s.get("sim_id") or 0)
                    nkey = str(s.get("name") or "").strip().lower()
                    label = format_sim_label(
                        s,
                        is_active=(self._active_sim_id == sid),
                        show_id_suffix=(bool(nkey) and name_counts.get(nkey, 0) > 1),
                    )
                    new_items.append((sid, label))
                present_ids = {sid for sid, _lbl in new_items}
                bound_raw = data.get("bound_target_sim_id")
                bound_sid = int(bound_raw) if bound_raw is not None else None
                char_name = str(data.get("active_character_name") or "").strip() or None

                if self._preferred_target_sim_id in present_ids and (
                    self._preferred_target_sim_id != self._active_sim_id or len(new_items) == 1
                ):
                    desired = self._preferred_target_sim_id
                elif (
                    bound_sid is not None
                    and bound_sid in present_ids
                    and bound_sid != self._active_sim_id
                    and not self._user_picked_target
                ):
                    desired = bound_sid
                elif (
                    prev_target is not None
                    and prev_target in present_ids
                    and prev_target != self._active_sim_id
                ):
                    desired = prev_target
                else:
                    desired = select_default_target_sim(
                        sims,
                        self._active_sim_id,
                        preferred_sim_id=bound_sid,
                        preferred_name=char_name,
                    )
                sel_idx = 0
                if desired is not None:
                    for i, (sid, _lbl) in enumerate(new_items):
                        if sid == desired:
                            sel_idx = i
                            break
                if new_items != self._target_items:
                    self._target_items = new_items
                    self._set_dropdown_items(self.target_combo, [lbl for _sid, lbl in new_items], sel_idx)
                elif int(self.target_combo.get_selected()) != sel_idx:
                    prev_sync = self._syncing_ui
                    self._syncing_ui = True
                    try:
                        self.target_combo.set_selected(sel_idx)
                    finally:
                        self._syncing_ui = prev_sync
            elif self._target_items:
                self._target_items = []
                self._set_dropdown_items(self.target_combo, [], -1)
            self._last_scene_sims = sims
            self._refresh_tracker_live()

        def _send_chat(self) -> None:
            text = self.input_box.get_text().strip()
            if not text or self._chat_in_flight:
                return
            self._chat_in_flight = True
            self.input_box.set_text("")
            self.input_box.set_sensitive(False)
            self.send_btn.set_sensitive(False)
            self.send_btn.set_child(_make_spinner())
            self._append_turn("You", text, is_user=True)
            self._show_thinking()
            self._set_tracker_status_pill("Dispatching…", "accent")

            target_sim_id = self._selected_target_sim_id()
            card_id = self._selected_card_id()
            actor_sim_id = self._active_sim_id

            def _work() -> None:
                try:
                    res = self.client.chat(
                        text,
                        actor_sim_id=actor_sim_id,
                        target_sim_id=target_sim_id,
                        card_id=card_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                self._post_ui(lambda: self._on_chat(res, text))

            self._spawn_worker(_work)

        def send_chat(self) -> None:
            self._send_chat()

        def _render_assistant_turn(self, res: dict[str, Any], raw_text: str) -> None:
            if res.get("action_error"):
                self._append_system(f"Action recognizer note: {res['action_error']}")
            if res.get("dialogue_warning"):
                self._append_system(f"Dialogue note: {res['dialogue_warning']}")
            actions = res.get("actions_dispatched") or []
            mutations = res.get("mutations_applied") or []
            self._turn_counter += 1
            trace = build_action_trace_entry(
                turn_index=self._turn_counter,
                speaker=str(res.get("speaker_name") or "Character"),
                player_text=raw_text,
                actions=actions,
                mutations=mutations,
                router_decision=res.get("router_decision") if isinstance(res.get("router_decision"), dict) else None,
                model_used=str(res.get("model_used") or ""),
                action_model=str(res.get("action_model_used") or ""),
                action_error=str(res.get("action_error") or ""),
                action_status=str(res.get("action_status") or ""),
                action_gate_skipped=bool(res.get("action_gate_skipped")),
                elapsed_ms=int(res.get("elapsed_ms") or 0),
            )
            self._record_action_trace(trace)
            badge = format_action_summary(actions, mutations)
            rdec = res.get("router_decision") if isinstance(res.get("router_decision"), dict) else {}
            self._append_turn(
                str(res.get("speaker_name") or "Character"),
                str(res.get("reply_text") or ""),
                is_user=False,
                badge=badge,
                model_used=str(res.get("model_used") or ""),
                router_tier=str(rdec.get("recommended_tier") or ""),
                trace=trace,
            )

        def _on_chat(self, res: dict[str, Any], _raw_text: str) -> None:
            self._chat_in_flight = False
            self._clear_thinking()
            self.input_box.set_sensitive(True)
            self.send_btn.set_sensitive(True)
            self.send_btn.set_icon_name("go-up-symbolic")
            self.input_box.grab_focus()
            if not res.get("ok"):
                self._set_tracker_status_pill("Error", "error")
                self._append_system(f"Error: {res.get('error', 'unknown')}")
                self.refresh_scene()
                return
            self._render_assistant_turn(res, _raw_text)
            self.refresh_scene()

        def _on_target_changed(self, _dd: Any, _pspec: Any) -> None:
            if self._syncing_ui:
                return
            sid = self._selected_target_sim_id()
            if sid is not None:
                self._preferred_target_sim_id = sid
                self._user_picked_target = True
                self._refresh_tracker_live()
                self._spawn_worker(lambda: self.client.select_target(sid))

        def _on_card_changed(self, _dd: Any, _pspec: Any) -> None:
            if self._syncing_ui:
                return
            cid = self._selected_card_id()
            if cid:
                def _work() -> None:
                    res = self.client.assign_card(str(cid))

                    def _done() -> None:
                        if res.get("ok"):
                            self._preferred_target_sim_id = None
                            self._user_picked_target = False
                            self._on_action(res, f"Card -> {cid}")
                            self._load_history(replace=True)
                        else:
                            self._on_action(res, f"Card -> {cid}")

                    self._post_ui(_done)

                self._spawn_worker(_work)

        def _on_add_card(self) -> None:
            card_filter = Gtk.FileFilter()
            card_filter.set_name("Character Cards (*.png, *.json)")
            for pat in ("*.png", "*.PNG", "*.json", "*.JSON"):
                card_filter.add_pattern(pat)

            all_filter = Gtk.FileFilter()
            all_filter.set_name("All Files")
            all_filter.add_pattern("*")

            if hasattr(Gtk, "FileDialog"):
                dialog = Gtk.FileDialog(title="Add Character Card (PNG or JSON)")
                filters = Gio.ListStore.new(Gtk.FileFilter)
                filters.append(card_filter)
                filters.append(all_filter)
                dialog.set_filters(filters)
                dialog.set_default_filter(card_filter)

                def _on_done(dlg: Any, result: Any) -> None:
                    try:
                        gfile = dlg.open_finish(result)
                    except GLib.Error:
                        return
                    if gfile is None:
                        return
                    path = gfile.get_path()
                    if path:
                        self._import_card_path(path)

                dialog.open(self, None, _on_done)
                return

            chooser = Gtk.FileChooserNative.new(
                "Add Character Card (PNG or JSON)",
                self,
                Gtk.FileChooserAction.OPEN,
                "Add",
                "Cancel",
            )
            chooser.add_filter(card_filter)
            chooser.add_filter(all_filter)
            self._active_file_chooser = chooser

            def _on_response(dlg: Any, response: int) -> None:
                try:
                    if response == Gtk.ResponseType.ACCEPT:
                        gfile = dlg.get_file()
                        path = gfile.get_path() if gfile is not None else None
                        if path:
                            self._import_card_path(path)
                finally:
                    dlg.destroy()
                    self._active_file_chooser = None

            chooser.connect("response", _on_response)
            chooser.show()

        def _import_card_path(self, path: str) -> None:
            def _work() -> None:
                res = self.client.import_card(path, activate=True)
                self._post_ui(lambda: self._on_card_imported(res))

            self._spawn_worker(_work)

        def _on_card_imported(self, res: dict[str, Any]) -> None:
            if not res.get("ok"):
                err_msg = f"Import failed: {res.get('error', 'unknown')}"
                self._show_toast(err_msg)
                self._append_system(err_msg)
                return
            cid = str(res.get("card_id") or "")
            name = str(res.get("name") or cid)
            cards = list(res.get("characters") or [])
            if cards:
                self._card_items = cards
                idx = cards.index(cid) if cid in cards else 0
                self._set_dropdown_items(self.card_combo, cards, idx)
            elif cid and cid not in self._card_items:
                self._card_items = list(self._card_items) + [cid]
                self._set_dropdown_items(self.card_combo, self._card_items, len(self._card_items) - 1)
            self._preferred_target_sim_id = None
            self._user_picked_target = False
            msg = f"Added character: {name} ({cid})"
            self._show_toast(msg)
            self._append_system(msg)
            self.refresh_scene()
            self._load_history(replace=True)

        def _on_spawn_done(self, res: dict[str, Any], ok_msg: str) -> None:
            if res.get("sim_id") and res.get("ok") is not False:
                self._preferred_target_sim_id = int(res["sim_id"])
                self._user_picked_target = True
                label = ok_msg
                if res.get("reused_existing"):
                    label = f"Reused {res.get('full_name') or 'character'}"
                self._on_action(res, label)

                def _delayed_refresh() -> bool:
                    if not self._closed:
                        self.refresh_scene()
                    return GLib.SOURCE_REMOVE

                GLib.timeout_add(1500, _delayed_refresh)
                return
            self._on_action(res, ok_msg)

        def _on_spawn(self, *, force_new: bool = False) -> None:
            cid = self._selected_card_id()

            def _work() -> None:
                res = self.client.spawn_card(str(cid) if cid else None, force_new=force_new)
                self._post_ui(lambda: self._on_spawn_done(res, f"Spawned {cid or 'character'}"))

            self._spawn_worker(_work)

        def _on_open_cas(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            sid = self._selected_target_sim_id()
            if not sid:
                self._show_toast("No target Sim selected")
                return

            def _work() -> None:
                res = self.client.open_cas(int(sid), full_edit=True)
                self._post_ui(lambda: self._on_action(res, "Opened target Sim in CAS"))

            self._spawn_worker(_work)

        def _on_delete_sim_clicked(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            sid = self._selected_target_sim_id()
            if not sid:
                self._show_toast("No target Sim selected")
                return
            if self._active_sim_id is not None and int(sid) == int(self._active_sim_id):
                self._show_toast("Cannot delete your active Sim")
                return
            label = f"Sim {sid}"
            for item_id, item_lbl in self._target_items:
                if int(item_id) == int(sid):
                    label = item_lbl
                    break

            if hasattr(Gtk, "AlertDialog"):
                dlg = Gtk.AlertDialog()
                dlg.set_message(f"Permanently delete {label} from this save?")
                dlg.set_detail("This removes the Sim from the lot and save file. Active household Sims are protected.")
                dlg.set_buttons(["Cancel", "Delete"])
                dlg.set_cancel_button(0)
                dlg.set_default_button(0)

                def _on_choose(dialog: Any, result: Any) -> None:
                    try:
                        choice = dialog.choose_finish(result)
                    except Exception:
                        return
                    if choice == 1:
                        self._delete_sim_confirmed(int(sid), label)

                dlg.choose(self, None, _on_choose)
                return

            if hasattr(Gtk, "MessageDialog"):
                mdlg = Gtk.MessageDialog(
                    transient_for=self,
                    modal=True,
                    message_type=Gtk.MessageType.WARNING,
                    buttons=Gtk.ButtonsType.CANCEL,
                    text=f"Permanently delete {label} from this save?",
                )
                mdlg.add_button("Delete", Gtk.ResponseType.OK)

                def _on_resp(dialog: Any, response: int) -> None:
                    dialog.destroy()
                    if response == Gtk.ResponseType.OK:
                        self._delete_sim_confirmed(int(sid), label)

                mdlg.connect("response", _on_resp)
                mdlg.present()
                return

            self._delete_sim_confirmed(int(sid), label)

        def _delete_sim_confirmed(self, sim_id: int, label: str) -> None:
            def _work() -> None:
                res = self.client.delete_sim(int(sim_id))

                def _done() -> None:
                    if res.get("ok"):
                        if self._preferred_target_sim_id == int(sim_id):
                            self._preferred_target_sim_id = None
                        self._user_picked_target = False
                        name = str(res.get("full_name") or label)
                        self._on_action(res, f"Deleted {name}")
                        self.refresh_scene()

                        def _delayed_refresh() -> bool:
                            if not self._closed:
                                self.refresh_scene()
                            return GLib.SOURCE_REMOVE

                        GLib.timeout_add(1000, _delayed_refresh)
                    else:
                        self._on_action(res, f"Deleted {label}")

                self._post_ui(_done)

            self._spawn_worker(_work)

        def _on_save_look(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            sid = self._selected_target_sim_id()
            cid = self._selected_card_id()
            if not sid:
                self._show_toast("No target Sim selected")
                return

            def _work() -> None:
                res = self.client.save_look(int(sid), str(cid) if cid else None)
                self._post_ui(lambda: self._on_action(res, f"Saved look to {cid or 'card'}"))

            self._spawn_worker(_work)

        def _on_apply_look(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            sid = self._selected_target_sim_id()
            cid = self._selected_card_id()
            if not sid:
                self._show_toast("No target Sim selected")
                return

            def _work() -> None:
                res = self.client.apply_look(int(sid), str(cid) if cid else None)
                warnings = list(res.get("warnings") or [])
                slots = list(res.get("applied_cas_slots") or [])
                outfits = dict(res.get("applied_outfits") or {})
                app_fields = list(res.get("applied_appearance") or [])
                if not slots and not outfits and not app_fields:
                    msg = "No saved look parts were applied to target"
                else:
                    parts: list[str] = []
                    if slots:
                        parts.append(f"{len(slots)} slots")
                    if outfits:
                        parts.append(f"{len(outfits)} outfits")
                    if app_fields:
                        parts.append(f"{len(app_fields)} traits")
                    msg = f"Applied saved look to target ({', '.join(parts)})"
                if warnings:
                    msg += f" — warnings: {'; '.join(str(w) for w in warnings[:3])}"
                self._post_ui(lambda: self._on_action(res, msg))

            self._spawn_worker(_work)

        def _on_auto_generate_look(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            cid = self._selected_card_id()
            sid = self._selected_target_sim_id()
            style_prompt = self.look_prompt_entry.get_text().strip() if hasattr(self, "look_prompt_entry") else ""
            if hasattr(self, "auto_look_btn"):
                self.auto_look_btn.set_sensitive(False)
            start_msg = f"Generating AI look for {cid or 'card'}…"
            self._show_toast(start_msg)
            self._append_system(start_msg)

            def _work() -> None:
                res = self.client.auto_generate_look(
                    str(cid) if cid else None,
                    style_prompt=style_prompt,
                    apply_to_sim_id=int(sid) if sid else None,
                    replace=True,
                )
                self._post_ui(lambda: self._on_auto_look_done(res, cid))

            self._spawn_worker(_work)

        def _on_auto_look_done(self, res: dict[str, Any], cid: str | None) -> None:
            if hasattr(self, "auto_look_btn"):
                self.auto_look_btn.set_sensitive(True)
            if not res.get("ok"):
                err_detail = str(res.get("message") or res.get("error") or "unknown")
                err_msg = f"AI look failed: {err_detail}"
                self._show_toast(err_msg)
                self._append_system(err_msg)
                return
            if hasattr(self, "look_prompt_entry"):
                self.look_prompt_entry.set_text("")
            outfits_n = len(res.get("outfits_by_category") or {})
            model_used = str(res.get("model_used") or "heuristic")
            applied_note = ""
            applied = res.get("applied")
            if isinstance(applied, dict):
                applied_note = " · applied live" if applied.get("ok") else f" · apply failed: {applied.get('error', 'unknown')}"
            msg = f"AI look generated for {cid or res.get('card_id') or 'card'} ({outfits_n} outfits, {model_used}){applied_note}"
            self._show_toast(msg)
            self._append_system(msg)
            notes = str(res.get("notes") or "").strip()
            if notes:
                self._append_system(f"Stylist note: {notes}")
            for line in format_auto_look_report(res):
                self._append_system(line)
            warnings = [str(w).strip() for w in (res.get("warnings") or []) if str(w).strip()]
            if warnings:
                summary_warn = "; ".join(warnings[:3])
                if len(warnings) > 3:
                    summary_warn += f" (+{len(warnings) - 3} more)"
                self._append_system(f"Look warnings: {summary_warn}")
            self.refresh_scene()

        def _on_adapt_card(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            cid = self._selected_card_id()
            note = self.look_prompt_entry.get_text().strip() if hasattr(self, "look_prompt_entry") else ""
            if hasattr(self, "adapt_card_btn"):
                self.adapt_card_btn.set_sensitive(False)
            start_msg = f"Adapting {cid or 'card'} to Sims 4 (PList+Ali:Chat)…"
            self._show_toast(start_msg)
            self._append_system(start_msg)

            def _work() -> None:
                res = self.client.adapt_card(
                    str(cid) if cid else None,
                    format_style="plist_alichat",
                    custom_instructions=note,
                )
                self._post_ui(lambda: self._on_adapt_card_done(res, cid))

            self._spawn_worker(_work)

        def _on_adapt_card_done(self, res: dict[str, Any], cid: str | None) -> None:
            if hasattr(self, "adapt_card_btn"):
                self.adapt_card_btn.set_sensitive(True)
            if not res.get("ok"):
                err_msg = f"Card adaptation failed: {res.get('error', 'unknown')}"
                self._show_toast(err_msg)
                self._append_system(err_msg)
                return
            if hasattr(self, "look_prompt_entry"):
                self.look_prompt_entry.set_text("")
            msg = f"Adapted {res.get('name') or cid or 'card'} → {res.get('target_world') or 'Sims 4'}"
            self._show_toast(msg)
            self._append_system(msg)
            for line in format_adapt_card_report(res):
                self._append_system(line)
            fit_summary = str(res.get("world_fit_summary") or "").strip()
            if fit_summary:
                self._append_system(fit_summary)
            self.refresh_scene()

        def _on_restore_card(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()
            cid = self._selected_card_id()

            def _work() -> None:
                res = self.client.restore_card(str(cid) if cid else None)
                self._post_ui(lambda: self._on_restore_card_done(res, cid))

            self._spawn_worker(_work)

        def _on_restore_card_done(self, res: dict[str, Any], cid: str | None) -> None:
            if not res.get("ok"):
                err_msg = f"Revert failed: {res.get('error', 'unknown')}"
                self._show_toast(err_msg)
                self._append_system(err_msg)
                return
            msg = f"Reverted {res.get('name') or cid or 'card'} to original backup"
            self._show_toast(msg)
            self._append_system(msg)
            self.refresh_scene()

        def _on_import_tray_clicked(self) -> None:
            if hasattr(self, "look_popover"):
                self.look_popover.popdown()

            def _work() -> None:
                res = self.client.list_tray()
                self._post_ui(lambda: self._on_tray_list_loaded(res))

            self._spawn_worker(_work)

        def _on_tray_list_loaded(self, res: dict[str, Any]) -> None:
            if not res.get("ok"):
                err_msg = f"Tray list failed: {res.get('error', 'unknown')}"
                self._show_toast(err_msg)
                self._append_system(err_msg)
                return
            households = list(res.get("households") or [])
            rows_data: list[tuple[str, int, str, str]] = []
            for hh in households:
                tid = str(hh.get("tray_id") or "")
                hh_name = str(hh.get("name") or tid)
                sims = list(hh.get("sims") or [])
                if not sims:
                    rows_data.append((tid, 0, hh_name, hh_name))
                else:
                    for idx, sim in enumerate(sims):
                        sname = str(sim.get("full_name") or f"{sim.get('first_name', '')} {sim.get('last_name', '')}").strip() or hh_name
                        rows_data.append((tid, idx, sname, hh_name))

            if not rows_data:
                msg = "No Sim presets found in The Sims 4/Tray/"
                self._show_toast(msg)
                self._append_system(msg)
                return

            dlg = Gtk.Window(title="Import Base Sim from Tray")
            dlg.set_transient_for(self)
            dlg.set_modal(True)
            dlg.set_default_size(380, 320)
            self._active_tray_dialog = dlg

            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            outer.set_margin_start(12)
            outer.set_margin_end(12)
            outer.set_margin_top(12)
            outer.set_margin_bottom(12)
            dlg.set_child(outer)

            hint = Gtk.Label(label="Select a Sim preset to import into the active card's look:")
            hint.add_css_class("caption")
            hint.add_css_class("dim-label")
            hint.set_xalign(0.0)
            outer.append(hint)

            scroll = Gtk.ScrolledWindow()
            scroll.set_vexpand(True)
            outer.append(scroll)

            listbox = Gtk.ListBox()
            listbox.set_selection_mode(Gtk.SelectionMode.NONE)
            scroll.set_child(listbox)

            for tid, sidx, sname, hh_name in rows_data:
                row = Gtk.ListBoxRow()
                rbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                rbox.set_margin_start(8)
                rbox.set_margin_end(8)
                rbox.set_margin_top(6)
                rbox.set_margin_bottom(6)
                title_lbl = Gtk.Label(label=sname)
                title_lbl.set_xalign(0.0)
                sub_lbl = Gtk.Label(label=f"{hh_name} · {tid}")
                sub_lbl.add_css_class("caption")
                sub_lbl.add_css_class("dim-label")
                sub_lbl.set_xalign(0.0)
                rbox.append(title_lbl)
                rbox.append(sub_lbl)
                row.set_child(rbox)
                row._tray_meta = (tid, sidx, sname)  # type: ignore[attr-defined]
                listbox.append(row)

            def _on_row_activated(_lb: Any, row: Any) -> None:
                tid, sidx, sname = row._tray_meta
                dlg.close()
                self._active_tray_dialog = None
                self._import_tray_preset(tid, sidx, sname)

            def _on_close(_win: Any) -> bool:
                self._active_tray_dialog = None
                return False

            listbox.connect("row-activated", _on_row_activated)
            dlg.connect("close-request", _on_close)
            dlg.present()

        def _import_tray_preset(self, tray_id: str, sim_index: int = 0, label: str = "") -> None:
            cid = self._selected_card_id()
            sid = self._selected_target_sim_id()

            def _work() -> None:
                res = self.client.import_tray(
                    tray_id,
                    card_id=str(cid) if cid else None,
                    sim_index=sim_index,
                    apply_to_sim_id=int(sid) if sid else None,
                )
                self._post_ui(lambda: self._on_action(res, f"Imported Tray base Sim: {label or tray_id}"))

            self._spawn_worker(_work)

        def _on_end_scene(self) -> None:
            sid = self._selected_target_sim_id() or self._active_sim_id

            def _work() -> None:
                res = self.client.end_scene(sim_id=int(sid) if sid else None)
                self._post_ui(lambda: self._on_action(res, "Scene cleared & autonomy restored"))

            self._spawn_worker(_work)

        def _on_action(self, res: dict[str, Any], ok_msg: str) -> None:
            if res.get("ok") or (res.get("spawned") and res.get("ok") is not False):
                self._show_toast(ok_msg)
                self._append_system(ok_msg)
                self.refresh_scene()
            else:
                err_msg = f"Action failed: {res.get('error', 'unknown')}"
                self._show_toast(err_msg)
                self._append_system(err_msg)

        # ── Model Hot-Swap Popover logic ──
        def _on_model_popover_shown(self, _pop: Gtk.Popover) -> None:
            prov = self._selected_provider()
            if prov and prov not in self._models_by_provider:
                self._fetch_models_for_selected_provider(refresh=False)
            elif prov:
                self._render_model_list()

        def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
            if self._suppress_search:
                return
            if self._suppress_search_text is not None:
                if _entry.get_text() == self._suppress_search_text:
                    self._suppress_search_text = None
                    return
                self._suppress_search_text = None
            self._render_model_list()

        def _on_profile_dropdown_changed(self, _dd: Any, _pspec: Any) -> None:
            if self._syncing_ui:
                return
            idx = int(self.profile_dropdown.get_selected())
            if not (0 <= idx < len(self._profile_items)):
                return
            prof = self._profile_items[idx]
            persist = bool(self.persist_check.get_active())

            def _work() -> None:
                res = self.client.switch_profile(prof, persist=persist)
                self._post_ui(lambda: self._on_profile_switched(res, prof))

            self._spawn_worker(_work)

        def _on_profile_switched(self, res: dict[str, Any], prof: str) -> None:
            if not res.get("ok"):
                self.popover_status_label.set_text(f"Switch failed: {res.get('error', 'unknown')}")
                return
            self._sync_model_state(res)
            saved_note = " (saved)" if res.get("persisted") else ""
            msg = f"Profile -> {prof}{saved_note}"
            self.popover_status_label.set_text(msg)
            self._show_toast(msg)

        def _on_provider_dropdown_changed(self, _dd: Any, _pspec: Any) -> None:
            if self._syncing_ui:
                return
            prov = self._selected_provider()
            if not prov:
                return
            if prov in self._models_by_provider:
                self._render_model_list()
            else:
                self._fetch_models_for_selected_provider(refresh=False)

        def _fetch_models_for_selected_provider(self, *, refresh: bool = False) -> None:
            prov = self._selected_provider()
            if not prov or prov in self._loading_providers:
                return
            self._loading_providers.add(prov)
            self.popover_status_label.set_text(f"Loading models from {prov}…")

            def _work() -> None:
                try:
                    res = self.client.list_models(provider=prov, refresh=refresh)
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "models": []}

                def _done() -> None:
                    self._loading_providers.discard(prov)
                    self._on_models_loaded(prov, res)

                self._post_ui(_done)

            self._spawn_worker(_work)

        def _on_models_loaded(self, prov: str, res: dict[str, Any]) -> None:
            models = list(res.get("models") or [])
            self._models_by_provider[prov] = models
            if res.get("ok"):
                cached_note = " (cached)" if res.get("cached") else ""
                self.popover_status_label.set_text(f"{len(models)} models from {prov}{cached_note}")
            else:
                err = str(res.get("error") or "fetch failed")
                self.popover_status_label.set_text(f"Fallback ({len(models)}): {err}")
            if self._selected_provider() == prov:
                self._render_model_list()

        def _render_model_list(self) -> None:
            while True:
                child = self.model_listbox.get_first_child()
                if child is None:
                    break
                self.model_listbox.remove(child)

            prov = self._selected_provider()
            pool = self._models_by_provider.get(prov) or []
            query = self.model_search_entry.get_text().strip()
            tools_only = bool(self.tools_filter_btn.get_active())
            filtered = filter_model_dicts(pool, query, tool_calling_only=tools_only)[:120]
            self._filtered_models = filtered

            if not filtered:
                if adw_mod is not None:
                    empty_row = adw_mod.ActionRow(
                        title="No matching models",
                        subtitle="Type a custom model ID above and click Swap Model",
                    )
                    empty_row.set_use_markup(False)
                    empty_row.set_selectable(False)
                    empty_row.set_activatable(False)
                else:
                    empty_row = Gtk.ListBoxRow()
                    empty_row.set_selectable(False)
                    empty_lbl = Gtk.Label(
                        label="No matching models — type a custom ID above to apply"
                    )
                    empty_lbl.add_css_class("dim-label")
                    empty_lbl.set_xalign(0.0)
                    empty_row.set_child(empty_lbl)
                self.model_listbox.append(empty_row)
                return

            for entry in filtered:
                mid = str(entry.get("id") or "")
                meta_parts: list[str] = []
                ctx_str = format_context(entry.get("context_length"))
                if ctx_str != "-":
                    meta_parts.append(f"ctx {ctx_str}")
                unit = str(entry.get("unit") or "1M")
                price_str = format_price(
                    entry.get("prompt_price"),
                    entry.get("completion_price"),
                    unit,
                )
                if price_str != "-":
                    if unit in ("", "1M", "per_million_tokens"):
                        meta_parts.append(f"{price_str}/1M")
                    else:
                        meta_parts.append(price_str)
                subtitle = " · ".join(meta_parts)

                if adw_mod is not None:
                    row = adw_mod.ActionRow(title=mid, subtitle=subtitle)
                    row.set_use_markup(False)
                    row.set_activatable(True)
                    if entry.get("tool_calling"):
                        tbadge = Gtk.Label(label="Tools")
                        tbadge.add_css_class("chip-meta")
                        tbadge.add_css_class("caption")
                        tbadge.set_valign(Gtk.Align.CENTER)
                        row.add_suffix(tbadge)
                    if entry.get("reasoning"):
                        rb = Gtk.Label(label="Think")
                        rb.add_css_class("chip-meta")
                        rb.add_css_class("caption")
                        rb.set_valign(Gtk.Align.CENTER)
                        row.add_suffix(rb)
                else:
                    row = Gtk.ListBoxRow()
                    lbl = Gtk.Label(label=f"{mid}  {subtitle}".strip())
                    lbl.set_xalign(0.0)
                    row.set_child(lbl)

                self.model_listbox.append(row)

        def _on_model_row_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
            if row is None:
                return
            idx = row.get_index()
            if 0 <= idx < len(self._filtered_models):
                mid = str(self._filtered_models[idx].get("id") or "")
                if mid:
                    self._suppress_search = True
                    self._suppress_search_text = mid
                    try:
                        self.model_search_entry.set_text(mid)
                    finally:
                        self._suppress_search = False

        def _on_model_row_activated(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
            idx = row.get_index()
            if 0 <= idx < len(self._filtered_models):
                entry = self._filtered_models[idx]
                mid = str(entry.get("id") or "").strip()
                if mid:
                    self._apply_model_swap(mid, reasoning=bool(entry.get("reasoning")))

        def _on_swap_model(self) -> None:
            mid = self.model_search_entry.get_text().strip()
            if not mid:
                sel = self.model_listbox.get_selected_row()
                if sel is not None and 0 <= sel.get_index() < len(self._filtered_models):
                    mid = str(self._filtered_models[sel.get_index()].get("id") or "").strip()
            if not mid:
                self.popover_status_label.set_text("Select a model or enter a custom model ID.")
                return
            reasoning = False
            prov = self._selected_provider()
            for item in self._models_by_provider.get(prov) or []:
                if item.get("id") == mid:
                    reasoning = bool(item.get("reasoning"))
                    break
            self._apply_model_swap(mid, reasoning=reasoning)

        def _apply_model_swap(self, model_id: str, *, reasoning: bool = False) -> None:
            prov = self._selected_provider() or None
            scope = self._selected_scope_key()
            persist = bool(self.persist_check.get_active())
            self.swap_btn.set_sensitive(False)
            self.popover_status_label.set_text(f"Swapping -> {model_id}…")

            def _work() -> None:
                res = self.client.set_model(
                    model_id,
                    provider=prov,
                    tiers=scope,
                    reasoning=reasoning,
                    persist=persist,
                )
                self._post_ui(lambda: self._on_model_swapped(res, model_id, scope))

            self._spawn_worker(_work)

        def _on_model_swapped(self, res: dict[str, Any], model_id: str, scope: str) -> None:
            self.swap_btn.set_sensitive(True)
            if not res.get("ok"):
                self.popover_status_label.set_text(f"Swap failed: {res.get('error', 'unknown')}")
                return
            self._sync_model_state(res)
            saved_note = " (saved)" if res.get("persisted") else ""
            tiers_str = ", ".join(res.get("updated_tiers") or [scope])
            msg = f"Swapped [{tiers_str}] -> {model_id}{saved_note}"
            self.popover_status_label.set_text(msg)
            self._show_toast(msg)
            self._append_system(f"Model [{tiers_str}] -> {res.get('provider', '')}/{model_id}{saved_note}")

    win = _HudWindow()
    return app, win


def _has_inprocess_gtk4() -> bool:
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # noqa: F401
    except (ImportError, ValueError):
        return False
    return True


def _find_system_gtk4_python() -> str | None:
    candidates: list[str] = []
    for raw in ("/usr/bin/python3", "/usr/local/bin/python3", shutil.which("python3")):
        if raw:
            candidates.append(raw)
    self_real = os.path.realpath(sys.executable)
    seen: set[str] = set()
    probe = "import gi; gi.require_version('Gtk', '4.0'); from gi.repository import Gtk"
    for cand in candidates:
        if not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        real = os.path.realpath(cand)
        if real == self_real or real in seen:
            continue
        seen.add(real)
        try:
            proc = subprocess.run(
                [cand, "-c", probe],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            return cand
    return None


def _launch_hud_via_system_python(
    sys_python: str,
    client: HUDClient,
    *,
    on_close: Callable[[], None] | None = None,
) -> int:
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    pkg_root = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
    if pkg_root not in parts:
        parts.insert(0, pkg_root)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["SIMS4_ST_HUD_TOKEN"] = client.token
    env["SIMS4_ST_HUD_NO_REEXEC"] = "1"

    cmd = [
        sys_python,
        "-m",
        "sims4_mcp.roleplay.hud",
        "--attach-direct",
        "--host",
        client.host,
        "--control-port",
        str(client.control_port),
    ]
    proc = subprocess.Popen(cmd, env=env)
    try:
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
    finally:
        if on_close is not None:
            on_close()
    return int(proc.returncode or 0)


def launch_hud(client: HUDClient, *, on_close: Callable[[], None] | None = None) -> int:
    """Create and run the GTK4 + Libadwaita floating HUD event loop."""
    if not _has_inprocess_gtk4():
        if os.environ.get("SIMS4_ST_HUD_NO_REEXEC") != "1":
            sys_py = _find_system_gtk4_python()
            if sys_py is not None:
                return _launch_hud_via_system_python(sys_py, client, on_close=on_close)
        raise RuntimeError(
            "GTK4 / PyGObject (gi) is not available in this Python environment or in a system python3.\n"
            "To run sims4-st-hud:\n"
            "  - Install system GTK4 + PyGObject packages (recommended):\n"
            "      Fedora: sudo dnf install python3-gobject gtk4 libadwaita\n"
            "      Ubuntu/Debian: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1\n"
            "      Arch: sudo pacman -S python-gobject gtk4 libadwaita\n"
            "  - Or install the optional venv extra (requires cairo/gobject C dev headers):\n"
            "      uv sync --extra hud\n"
            "  - Or run headless without the HUD:\n"
            "      uv run sims4-st-daemon"
        )

    app, win = _build_hud_app_and_window(client, on_close=on_close)

    def _on_activate(_app) -> None:
        win.set_application(app)
        win.present()

    app.connect("activate", _on_activate)
    return int(app.run([]))


def run_daemon_and_hud(
    *,
    home: Path | str | None = None,
    host: str | None = None,
    port: int | None = None,
    control_port: int | None = None,
    profile: str | None = None,
    dry_run: bool = False,
) -> int:
    """Start ``RoleplayDaemon`` in ``hud`` mode on a background thread and show the HUD."""
    from .config import load_env_file, resolve_home
    from .daemon import RoleplayDaemon, append_daemon_log

    rp_home = resolve_home(home)
    load_env_file(rp_home)
    daemon_holder: dict[str, Any] = {}
    ready_evt = threading.Event()
    err_holder: list[BaseException] = []

    async def _runner() -> None:
        daemon = RoleplayDaemon(
            home=rp_home,
            host=host,
            port=port,
            control_port=control_port,
            profile=profile,
            ui_mode="hud",
            dry_run=dry_run,
        )
        daemon_holder["daemon"] = daemon
        await daemon.start()
        daemon_holder["loop"] = asyncio.get_running_loop()
        daemon_holder["stop_evt"] = asyncio.Event()
        ready_evt.set()
        try:
            await daemon_holder["stop_evt"].wait()
        finally:
            await daemon.stop()

    def _thread_main() -> None:
        import traceback

        try:
            asyncio.run(_runner())
        except BaseException as exc:  # noqa: BLE001
            tb = traceback.format_exc()
            append_daemon_log(rp_home, f"daemon thread crashed: {type(exc).__name__}: {exc}\n{tb}")
            print(f"[sims4-st-daemon] {type(exc).__name__}: {exc}\n{tb}", file=sys.stderr, flush=True)
            err_holder.append(exc)
            ready_evt.set()

    t = threading.Thread(target=_thread_main, daemon=True)
    t.start()
    started = ready_evt.wait(timeout=10.0)
    if err_holder:
        raise RuntimeError(f"Failed to start RoleplayDaemon: {err_holder[0]}") from err_holder[0]
    if not started or "daemon" not in daemon_holder:
        raise RuntimeError("Timed out waiting for RoleplayDaemon to start")

    daemon = daemon_holder["daemon"]
    client = HUDClient(
        host=daemon.hub.host,
        control_port=int(daemon.hub.actual_control_port or daemon.config.bridge.control_port),
        token=daemon.config.bridge.token,
    )

    def _stop_daemon() -> None:
        loop = daemon_holder.get("loop")
        stop_evt = daemon_holder.get("stop_evt")
        if loop is not None and stop_evt is not None and not loop.is_closed():
            loop.call_soon_threadsafe(stop_evt.set)

    try:
        return launch_hud(client, on_close=_stop_daemon)
    finally:
        _stop_daemon()
        t.join(timeout=3.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sims4-st-hud",
        description="Launch the Sims 4-ST Wayland floating HUD chat bar.",
    )
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--control-port", type=int, default=None)
    parser.add_argument("--profile", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--attach",
        action="store_true",
        help="Attach only to an already-running sims4-st-daemon without starting one.",
    )
    parser.add_argument(
        "--attach-direct",
        action="store_true",
        help="Attach directly to --host/--control-port using SIMS4_ST_HUD_TOKEN without loading config.toml.",
    )
    args = parser.parse_args(argv)

    if args.attach_direct:
        client = HUDClient(
            host=args.host or DEFAULT_BRIDGE_HOST,
            control_port=args.control_port or DEFAULT_CONTROL_PORT,
            token=os.environ.get("SIMS4_ST_HUD_TOKEN", ""),
        )
        return launch_hud(client)

    from .config import load_config, load_env_file, resolve_home

    rp_home = resolve_home(args.home)
    load_env_file(rp_home)
    cfg = load_config(rp_home)
    if args.attach:
        client = HUDClient(
            host=args.host or cfg.bridge.host,
            control_port=args.control_port or cfg.bridge.control_port,
            token=cfg.bridge.token,
        )
        return launch_hud(client)

    return run_daemon_and_hud(
        home=rp_home,
        host=args.host,
        port=args.port,
        control_port=args.control_port,
        profile=args.profile,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
