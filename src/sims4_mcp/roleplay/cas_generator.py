"""Catalog-grounded AI appearance generator for Character Cards.

Queries the indexed vanilla + Mods CASP catalog for candidate parts matching
the active Character Card's age, gender, description, tags, and optional style
note, asks the active LLM tier to pick matching parts across all 8 Sims 4
outfit categories (falling back deterministically in ``dry_run`` mode or on
error), validates every selected CASP ID against the catalog, and saves the
editable ``<card_id>.sims4.look.json``.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from ..tuning import catalog
from . import cards
from .config import ProviderConfig, RoleplayConfig
from .llm_client import DryRunLLMClient, LLMClient

_BASE_SLOTS: tuple[str, ...] = (
    "hair",
    "eyes",
    "eyebrows",
    "facial_hair",
    "glasses",
    "lipstick",
    "eyeshadow",
    "eyeliner",
    "blush",
    "earrings",
    "necklace",
    "hat",
    "socks",
)
_CLOTHING_SLOTS: tuple[str, ...] = ("top", "bottom", "full_body", "shoes")
_NON_EVERYDAY_CATEGORIES: tuple[str, ...] = (
    "FORMAL",
    "ATHLETIC",
    "SLEEP",
    "PARTY",
    "SWIMWEAR",
    "HOTWEATHER",
    "COLDWEATHER",
)
_SHARED_HEAD_SLOTS: tuple[str, ...] = ("hair", "eyes", "eyebrows")

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _card_query_text(card: cards.CharacterCard, style_prompt: str = "") -> str:
    parts = [
        style_prompt.strip(),
        " ".join(card.sidecar.appearance_tags),
        " ".join(card.tags),
        card.description,
    ]
    tokens = catalog.tokenize_identifier(" ".join(p for p in parts if p)).split()
    return " ".join(tokens[:8])


def _merge_hits(dest: list[dict[str, Any]], new_hits: list[dict[str, Any]], allowed_by_id: dict[int, dict[str, Any]], cap: int) -> None:
    seen = {int(h["id"]) for h in dest}
    for hit in new_hits:
        hid = int(hit["id"])
        allowed_by_id[hid] = hit
        if hid not in seen and len(dest) < cap:
            seen.add(hid)
            dest.append(hit)


def _gather_casp_candidates(
    card: cards.CharacterCard,
    style_prompt: str = "",
    per_slot_limit: int = 10,
) -> tuple[dict[str, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
    """Collect age/gender-appropriate CASP candidates per slot from the catalog."""
    if catalog.catalog_status()["items"] == 0:
        catalog.seed_builtin_fallback_catalog()
    has_real = catalog.real_casp_count() > 0
    ag_mask = cards._age_gender_mask(card.sidecar.age, card.sidecar.gender)
    age_only_mask = ag_mask & 0x0FFF
    base_query = _card_query_text(card, style_prompt)

    candidates_by_slot: dict[str, list[dict[str, Any]]] = {}
    allowed_by_id: dict[int, dict[str, Any]] = {}

    def _query_slot(
        query_text: str,
        btype: int,
        *,
        outfit_category: str | None = None,
        limit: int = per_slot_limit,
        age_gender_mask: int | None = ag_mask,
        ui_only: bool = has_real,
    ) -> list[dict[str, Any]]:
        res = catalog.search_catalog(
            query_text,
            kind="casp",
            body_type=btype,
            outfit_category=outfit_category,
            age_gender=age_gender_mask,
            exclude_seed=has_real,
            human_only=has_real,
            ui_only=ui_only,
            limit=limit,
        )
        return res.get("results") or []

    for slot in _BASE_SLOTS + _CLOTHING_SLOTS:
        btype = cards.BODY_TYPE_SLOTS[slot]
        cap = per_slot_limit * 2 if slot in _CLOTHING_SLOTS else per_slot_limit
        bucket: list[dict[str, Any]] = []

        q = f"{slot} {base_query}".strip() if base_query else slot
        _merge_hits(bucket, _query_slot(q, btype), allowed_by_id, cap)

        if not bucket:
            _merge_hits(bucket, _query_slot(slot, btype), allowed_by_id, cap)

        if not bucket:
            _merge_hits(bucket, _query_slot("", btype), allowed_by_id, cap)

        if not bucket and has_real and age_only_mask:
            _merge_hits(
                bucket,
                _query_slot("", btype, age_gender_mask=age_only_mask, ui_only=True),
                allowed_by_id,
                cap,
            )

        if not bucket and has_real:
            _merge_hits(
                bucket,
                _query_slot("", btype, age_gender_mask=ag_mask, ui_only=False),
                allowed_by_id,
                cap,
            )

        if slot in _CLOTHING_SLOTS:
            for cat in _NON_EVERYDAY_CATEGORIES:
                cat_low = cat.lower()
                cres = _query_slot(
                    f"{slot} {cat_low}".strip(),
                    btype,
                    outfit_category=cat_low,
                    limit=2,
                )
                if not cres and has_real:
                    cres = _query_slot(
                        "",
                        btype,
                        outfit_category=cat_low,
                        limit=2,
                        age_gender_mask=ag_mask,
                        ui_only=True,
                    )
                if not cres and has_real:
                    cres = _query_slot(
                        "",
                        btype,
                        outfit_category=cat_low,
                        limit=2,
                        age_gender_mask=ag_mask,
                        ui_only=False,
                    )
                _merge_hits(bucket, cres, allowed_by_id, cap + 6)

        if bucket:
            candidates_by_slot[slot] = bucket

    return candidates_by_slot, allowed_by_id


def _hit_matches_category(hit: dict[str, Any], cat_low: str) -> bool:
    meta = hit.get("meta") or {}
    cats = [str(o).lower() for o in (meta.get("outfit_categories") or [])]
    tags = [str(t).lower() for t in (hit.get("tags") or [])]
    return cat_low in cats or cat_low in tags


def _hit_matches_gender(hit: dict[str, Any], gender: str) -> bool:
    ag = int((hit.get("meta") or {}).get("age_gender") or 0)
    if not ag:
        return True
    want_bit = 0x1000 if gender.lower() == "male" else 0x2000
    return (ag & want_bit) != 0


def _heuristic_select_look(
    card: cards.CharacterCard,
    candidates_by_slot: dict[str, list[dict[str, Any]]],
    style_prompt: str = "",
) -> dict[str, Any]:
    """Deterministic catalog-backed fallback selector for offline/dry_run mode."""
    gender = card.sidecar.gender.lower()
    hint_text = " ".join(
        [style_prompt, card.description, card.personality, " ".join(card.tags), " ".join(card.sidecar.appearance_tags)]
    ).lower()

    def _pick_first(slot: str, *, cat_low: str | None = None) -> int | None:
        items = candidates_by_slot.get(slot) or []
        if not items:
            return None
        pool = [h for h in items if _hit_matches_gender(h, gender)] or items
        if cat_low:
            cat_pool = [h for h in pool if _hit_matches_category(h, cat_low)]
            if not cat_pool:
                return None
            return int(cat_pool[0]["id"])
        return int(pool[0]["id"])

    everyday: dict[str, int] = {}
    for slot in _SHARED_HEAD_SLOTS:
        pid = _pick_first(slot)
        if pid is not None:
            everyday[slot] = pid

    if gender == "male" and any(k in hint_text for k in ("beard", "stubble", "mustache", "facial hair")):
        pid = _pick_first("facial_hair")
        if pid is not None:
            everyday["facial_hair"] = pid
    if any(k in hint_text for k in ("glasses", "spectacles", "eyewear")):
        pid = _pick_first("glasses")
        if pid is not None:
            everyday["glasses"] = pid
    if any(k in hint_text for k in ("hat", "beanie", "cap", "beret")):
        pid = _pick_first("hat")
        if pid is not None:
            everyday["hat"] = pid
    if gender != "male":
        if any(k in hint_text for k in ("lipstick", "makeup", "lip", "rose", "goth", "glam")):
            pid = _pick_first("lipstick")
            if pid is not None:
                everyday["lipstick"] = pid
        if any(k in hint_text for k in ("eyeshadow", "makeup", "glam")):
            pid = _pick_first("eyeshadow")
            if pid is not None:
                everyday["eyeshadow"] = pid
        if any(k in hint_text for k in ("eyeliner", "goth", "makeup", "glam")):
            pid = _pick_first("eyeliner")
            if pid is not None:
                everyday["eyeliner"] = pid
        if any(k in hint_text for k in ("blush", "makeup", "peach")):
            pid = _pick_first("blush")
            if pid is not None:
                everyday["blush"] = pid
        if any(k in hint_text for k in ("earring", "pearl", "jewelry")):
            pid = _pick_first("earrings")
            if pid is not None:
                everyday["earrings"] = pid
        if any(k in hint_text for k in ("necklace", "chain", "gold", "jewelry")):
            pid = _pick_first("necklace")
            if pid is not None:
                everyday["necklace"] = pid

    wants_full_body = any(k in hint_text for k in ("dress", "gown", "suit", "jumpsuit", "robe", "coat"))
    top_id = _pick_first("top", cat_low="everyday") or _pick_first("top")
    bot_id = _pick_first("bottom", cat_low="everyday") or _pick_first("bottom")
    fb_id = _pick_first("full_body", cat_low="everyday") or _pick_first("full_body")
    if wants_full_body and fb_id is not None:
        everyday["full_body"] = fb_id
    elif top_id is not None or bot_id is not None:
        if top_id is not None:
            everyday["top"] = top_id
        if bot_id is not None:
            everyday["bottom"] = bot_id
    elif fb_id is not None:
        everyday["full_body"] = fb_id

    shoes_id = _pick_first("shoes", cat_low="everyday") or _pick_first("shoes")
    if shoes_id is not None:
        everyday["shoes"] = shoes_id

    outfits: dict[str, dict[str, int]] = {"EVERYDAY": dict(everyday)}

    for cat in _NON_EVERYDAY_CATEGORIES:
        cat_low = cat.lower()
        cat_outfit: dict[str, int] = {}
        fb = _pick_first("full_body", cat_low=cat_low)
        ctop = _pick_first("top", cat_low=cat_low)
        cbot = _pick_first("bottom", cat_low=cat_low)
        if fb is not None:
            cat_outfit["full_body"] = fb
        else:
            if ctop is not None:
                cat_outfit["top"] = ctop
            if cbot is not None:
                cat_outfit["bottom"] = cbot
        if not cat_outfit:
            continue
        cshoes = _pick_first("shoes", cat_low=cat_low) or shoes_id
        if cshoes is not None and cat != "SWIMWEAR":
            cat_outfit["shoes"] = cshoes
        for shared in _SHARED_HEAD_SLOTS:
            if shared in everyday:
                cat_outfit[shared] = everyday[shared]
        if cat in ("FORMAL", "PARTY") and gender != "male":
            for extra_slot in ("lipstick", "eyeshadow", "eyeliner", "earrings", "necklace"):
                epid = _pick_first(extra_slot, cat_low=cat_low) or everyday.get(extra_slot)
                if epid is not None:
                    cat_outfit[extra_slot] = epid
        outfits[cat] = cat_outfit

    note_bits = [f"Selected {len(outfits)} outfit(s) from catalog"]
    if style_prompt.strip():
        note_bits.append(f"matching {style_prompt.strip()!r}")
    return {
        "notes": " ".join(note_bits),
        "cas_parts_by_slot": dict(everyday),
        "outfits_by_category": outfits,
    }


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = _CODE_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start:end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def _parse_int_id(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, dict):
        val = val.get("id")
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            parsed = int(text, 16) if text.lower().startswith("0x") else int(text)
            return parsed if parsed > 0 else None
        except ValueError:
            return None
    return None


def _validate_physique(raw_val: Any) -> str | None:
    if not isinstance(raw_val, str):
        return None
    parts = [p.strip() for p in raw_val.split(",")]
    if len(parts) != 2:
        return None
    try:
        a, b = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not (-1.0 <= a <= 1.0 and -1.0 <= b <= 1.0):
        return None
    return f"{a:.2f},{b:.2f}"


def _validate_and_normalize_selection(
    raw: dict[str, Any],
    allowed_by_id: dict[int, dict[str, Any]],
    fallback: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []

    def _validate_slot_map(src_map: Any, label: str) -> dict[str, int]:
        out: dict[str, int] = {}
        if not isinstance(src_map, dict):
            return out
        for raw_slot, raw_pid in src_map.items():
            slot = cards.normalize_slot_name(str(raw_slot))
            if slot not in cards.BODY_TYPE_SLOTS:
                warnings.append(f"{label}: ignored unknown slot {raw_slot!r}")
                continue
            pid = _parse_int_id(raw_pid)
            if pid is None:
                continue
            hit = allowed_by_id.get(pid)
            if hit is None:
                warnings.append(f"{label}.{slot}: ignored unknown CASP ID {pid}")
                continue
            expected_bt = cards.BODY_TYPE_SLOTS[slot]
            actual_bt = int((hit.get("meta") or {}).get("body_type") or 0)
            if actual_bt != expected_bt:
                warnings.append(
                    f"{label}.{slot}: CASP ID {pid} has body_type {actual_bt}, expected {expected_bt}"
                )
                continue
            out[slot] = pid
        if "full_body" in out:
            out.pop("top", None)
            out.pop("bottom", None)
        return out

    fb_everyday = dict(fallback.get("cas_parts_by_slot") or {})
    fb_outfits = dict(fallback.get("outfits_by_category") or {})

    raw_outfits = raw.get("outfits_by_category")
    outfits: dict[str, dict[str, int]] = {}
    if isinstance(raw_outfits, dict):
        for cat_key, slot_map in raw_outfits.items():
            cat = cards.normalize_outfit_category(str(cat_key))
            if cat not in cards.OUTFIT_CATEGORIES:
                warnings.append(f"ignored unknown outfit category {cat_key!r}")
                continue
            validated = _validate_slot_map(slot_map, cat)
            if validated:
                outfits[cat] = validated

    everyday = _validate_slot_map(raw.get("cas_parts_by_slot"), "EVERYDAY")
    if "EVERYDAY" in outfits and not everyday:
        everyday = dict(outfits["EVERYDAY"])
    elif "EVERYDAY" in outfits and everyday:
        merged_ev = dict(everyday)
        merged_ev.update(outfits["EVERYDAY"])
        if "full_body" in merged_ev:
            merged_ev.pop("top", None)
            merged_ev.pop("bottom", None)
        everyday = merged_ev

    # Ensure core EVERYDAY slots fall back cleanly if LLM omitted or hallucinated them
    for req_slot in ("hair", "eyes", "shoes"):
        if req_slot not in everyday and req_slot in fb_everyday:
            everyday[req_slot] = fb_everyday[req_slot]
    if "full_body" not in everyday and not ("top" in everyday or "bottom" in everyday):
        for fallback_slot in ("full_body", "top", "bottom"):
            if fallback_slot in fb_everyday:
                everyday[fallback_slot] = fb_everyday[fallback_slot]
    if everyday:
        outfits["EVERYDAY"] = dict(everyday)

    # Propagate shared head slots across every populated outfit category
    for cat, slot_map in outfits.items():
        if cat == "EVERYDAY":
            continue
        for shared in _SHARED_HEAD_SLOTS:
            if shared not in slot_map and shared in everyday:
                slot_map[shared] = everyday[shared]

    if not outfits and fb_outfits:
        outfits = fb_outfits
        everyday = dict(fb_everyday)

    result: dict[str, Any] = {
        "notes": str(raw.get("notes") or fallback.get("notes") or "").strip(),
        "cas_parts_by_slot": everyday,
        "outfits_by_category": outfits,
    }
    phys = _validate_physique(raw.get("physique"))
    if phys is not None:
        result["physique"] = phys
    return result, warnings


def _format_candidates_prompt(candidates_by_slot: dict[str, list[dict[str, Any]]]) -> str:
    lines: list[str] = []
    for slot, items in candidates_by_slot.items():
        lines.append(f"[{slot}]")
        for hit in items:
            meta = hit.get("meta") or {}
            details: list[str] = []
            if meta.get("colors"):
                details.append("colors=" + ",".join(str(c) for c in meta["colors"][:3]))
            if meta.get("styles"):
                details.append("styles=" + ",".join(str(s) for s in meta["styles"][:3]))
            if meta.get("outfit_categories"):
                details.append("outfits=" + ",".join(str(o) for o in meta["outfit_categories"][:4]))
            meta_txt = f" ({'; '.join(details)})" if details else ""
            lines.append(f"  {int(hit['id'])}: {hit.get('display_name') or hit.get('name')}{meta_txt}")
    return "\n".join(lines)


def _resolve_stylist_tier(config: RoleplayConfig) -> tuple[ProviderConfig, Any]:
    profile = config.current_profile()
    tier = profile.standard
    if tier.provider == "dry_run" and profile.action_recognizer.provider != "dry_run":
        tier = profile.action_recognizer
    prov = config.providers.get(tier.provider) or ProviderConfig(base_url="http://localhost")
    return prov, tier


async def auto_generate_card_look(
    card: cards.CharacterCard,
    *,
    config: RoleplayConfig | None = None,
    llm: LLMClient | None = None,
    home: Path | str | None = None,
    style_prompt: str = "",
    replace: bool = False,
) -> dict[str, Any]:
    """Generate and persist a catalog-grounded multi-outfit look for ``card``."""
    candidates_by_slot, allowed_by_id = await asyncio.to_thread(
        _gather_casp_candidates,
        card,
        style_prompt,
    )
    if not candidates_by_slot:
        return {
            "ok": False,
            "error": "no_casp_catalog",
            "message": (
                "No CASP parts are indexed in catalog_index.db. "
                "Run rebuild_catalog_index(run_extractor=True, include_vanilla=True, background=True) "
                "to index vanilla and Mods CAS parts first."
            ),
            "card_id": card.card_id,
            "warnings": [],
        }

    fallback = _heuristic_select_look(card, candidates_by_slot, style_prompt)

    used_llm = False
    model_used = "heuristic"
    warnings: list[str] = []
    chosen = fallback

    can_use_llm = (
        llm is not None
        and not isinstance(llm, DryRunLLMClient)
        and config is not None
        and bool(candidates_by_slot)
    )
    if can_use_llm and config is not None and llm is not None:
        prov, tier = _resolve_stylist_tier(config)
        if tier.provider != "dry_run" and prov.base_url:
            system_prompt = (
                "You are a Sims 4 Character Stylist. Pick ONLY exact integer CASP IDs from the provided catalog list "
                "to match the character card. Never invent IDs. Return ONLY valid JSON with this schema:\n"
                '{"notes": "short summary", "physique": "fat,fit (-1..1 optional)", '
                '"cas_parts_by_slot": {"hair": 123, "eyes": 456, ...}, '
                '"outfits_by_category": {"EVERYDAY": {...}, "FORMAL": {...}, "ATHLETIC": {...}, '
                '"SLEEP": {...}, "PARTY": {...}, "SWIMWEAR": {...}, "HOTWEATHER": {...}, "COLDWEATHER": {...}}}\n'
                "Use either full_body OR top+bottom per outfit (never both). Copy hair/eyes/eyebrows across categories."
            )
            user_prompt = (
                f"Character: {card.name}\n"
                f"Age/Gender: {card.sidecar.age} / {card.sidecar.gender}\n"
                f"Description: {card.description[:800]}\n"
                f"Personality: {card.personality[:300]}\n"
                f"Tags: {', '.join(card.tags)}\n"
                f"Appearance Tags: {', '.join(card.sidecar.appearance_tags)}\n"
                f"Extra Style Note: {style_prompt.strip() or 'none'}\n\n"
                f"Catalog CASP Candidates:\n{_format_candidates_prompt(candidates_by_slot)}"
            )
            try:
                resp = await llm.chat(
                    provider=prov,
                    tier=tier,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format={"type": "json_object"},
                )
                parsed = _extract_json_object(resp.content)
                if parsed is not None:
                    chosen, val_warnings = _validate_and_normalize_selection(
                        parsed,
                        allowed_by_id,
                        fallback,
                    )
                    warnings.extend(val_warnings)
                    used_llm = True
                    model_used = resp.model or tier.model
                else:
                    warnings.append("LLM returned non-JSON output; used catalog heuristic fallback.")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"LLM stylist call failed ({type(exc).__name__}: {exc}); used catalog fallback.")

    if not (chosen.get("cas_parts_by_slot") or {}) and not (chosen.get("outfits_by_category") or {}):
        return {
            "ok": False,
            "error": "no_casp_catalog",
            "message": (
                "No CASP parts are indexed in catalog_index.db. "
                "Run rebuild_catalog_index(run_extractor=True, include_vanilla=True, background=True) "
                "to index vanilla and Mods CAS parts first."
            ),
            "card_id": card.card_id,
            "warnings": warnings,
        }

    appearance_patch: dict[str, Any] = {}
    if chosen.get("physique"):
        appearance_patch["physique"] = chosen["physique"]

    look_path, updated = cards.update_character_look(
        card,
        appearance=appearance_patch or None,
        cas_parts_by_slot=chosen.get("cas_parts_by_slot") or {},
        outfits_by_category=chosen.get("outfits_by_category") or {},
        replace=replace,
        home=home,
    )

    return {
        "ok": True,
        "card_id": card.card_id,
        "model_used": model_used,
        "used_llm": used_llm,
        "notes": str(chosen.get("notes") or ""),
        "look_path": str(look_path),
        "summary": cards.summarize_character_look(card, home),
        "cas_parts_by_slot": updated.get("cas_parts_by_slot") or {},
        "outfits_by_category": updated.get("outfits_by_category") or {},
        "warnings": warnings,
    }
