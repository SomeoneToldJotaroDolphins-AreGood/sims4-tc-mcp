"""Token-efficient dynamic Sim appearance summarizer with fingerprint caching."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

from ..tuning import catalog
from .config import ProviderConfig, RoleplayConfig
from .llm_client import DryRunLLMClient, LLMClient

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_PREFIX_RE = re.compile(
    r"^(?:(?:y|t|c|e|p|a|i)(?:f|m|u)(?:_|(?=[A-Z])))"
    r"|^(?:(?:Top|Bottom|Body|Shoes|Hair|MakeupEyeColor|MakeupEyebrows|MakeupLips|Makeup|Acc|Hat|Glasses|Earrings|Necklace|FacialHair)_)",
)
_PACK_TOKEN_RE = re.compile(r"^(?:EP|GP|SP|FP|SDX|EF)\d+$", re.IGNORECASE)
_LEADING_SLOT_WORDS = frozenset({
    "hair", "top", "bottom", "body", "full", "shoes", "acc", "makeup",
    "eyecolor", "eyebrows", "lips", "hat", "glasses", "earrings", "necklace",
    "facialhair", "yf", "ym", "yu", "tf", "tm", "cf", "cm", "cu", "pu", "ef", "em",
})
_FEATURE_SLOTS: tuple[str, ...] = ("hair", "eyes", "facial_hair")
_CLOTHING_SLOTS: tuple[str, ...] = (
    "full_body", "top", "bottom", "shoes", "hat", "glasses", "necklace", "earrings", "lipstick",
)
_NUDE_SENTINEL = "__NUDE__"
_CATEGORY_FALLBACK_OUTFIT: dict[str, str] = {
    "BATHING": "undressed (bathing / in a towel)",
    "SWIMWEAR": "swimwear",
    "SLEEP": "sleepwear",
    "FORMAL": "formal attire",
    "ATHLETIC": "athletic wear",
    "PARTY": "party outfit",
    "HOTWEATHER": "warm-weather outfit",
    "COLDWEATHER": "cold-weather outfit",
    "SITUATION": "special outfit",
    "CAREER": "work uniform",
}
_COLOR_WORDS: frozenset[str] = frozenset({
    "black", "white", "cream", "ivory", "offwhite", "oatmeal", "ecru", "taupe",
    "blue", "navy", "red", "crimson", "burgundy", "wine", "green", "olive",
    "emerald", "brown", "tan", "camel", "saddle", "beige", "khaki", "gray",
    "grey", "charcoal", "silver", "gold", "yellow", "orange", "rust", "pink",
    "rose", "purple", "lilac", "violet", "indigo", "teal", "turquoise",
    "coral", "peach", "auburn", "blonde", "blond", "brunette", "chestnut",
    "ginger", "dark", "light",
})


def _is_nude_part(hit: dict[str, Any] | None) -> bool:
    if not hit:
        return False
    raw = str(hit.get("display_name") or hit.get("name") or "").strip().lower()
    if not raw:
        return False
    return bool(re.search(r"(?:^|[_\-\s])nude(?:$|[_\-\s])", raw))


def humanize_casp_part(slot: str, hit: dict[str, Any] | None, part_id: int) -> str:
    """Convert a catalog CASP hit into a concise, natural English phrase."""
    if not hit:
        return ""
    raw = str(hit.get("display_name") or hit.get("name") or "").strip()
    if not raw or raw.lower().startswith("casp "):
        return ""

    # Strip repeated leading age/gender/slot/pack prefixes
    cleaned = raw
    for _ in range(3):
        nxt = _PREFIX_RE.sub("", cleaned).strip(" _-")
        if nxt == cleaned:
            break
        cleaned = nxt

    cleaned = _CAMEL_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[_\-/]+", " ", cleaned)
    tokens: list[str] = []
    for tok in cleaned.split():
        if _PACK_TOKEN_RE.match(tok):
            continue
        low = tok.lower()
        if not tokens and low in _LEADING_SLOT_WORDS:
            continue
        if tok.isdigit() and len(tok) <= 2:
            continue
        tokens.append(low)

    slot_low = str(slot or "").lower()
    if "nude" in tokens and slot_low in _CLOTHING_SLOTS:
        return _NUDE_SENTINEL

    # Move trailing color word to the front (e.g. "cardigan black" -> "black cardigan")
    if len(tokens) >= 2 and tokens[-1] in _COLOR_WORDS and tokens[0] not in _COLOR_WORDS:
        color_tok = tokens.pop()
        tokens.insert(0, color_tok)

    phrase = " ".join(tokens).strip()
    if not phrase:
        return ""

    meta = hit.get("meta") if isinstance(hit.get("meta"), dict) else {}
    colors = [str(c).strip().lower() for c in (meta.get("colors") or []) if str(c).strip()]
    if colors:
        primary_color = colors[0]
        if primary_color not in phrase.split() and primary_color not in phrase:
            phrase = f"{primary_color} {phrase}"

    if slot_low == "hair" and "hair" not in phrase:
        phrase = f"{phrase} hair"
    elif slot_low == "eyes" and "eye" not in phrase:
        phrase = f"{phrase} eyes"
    elif slot_low == "lipstick" and "lip" not in phrase:
        phrase = f"{phrase} lipstick"
    return phrase


def appearance_fingerprint(
    outfit_category: str,
    parts_by_slot: dict[str, Any] | None,
    *,
    style_note: str = "",
    physique: str = "",
    part_names: dict[str, str] | None = None,
) -> str:
    """Return a stable short hash representing a Sim's visible appearance state."""
    norm_parts: list[list[Any]] = []
    for slot, raw_pid in sorted((parts_by_slot or {}).items()):
        try:
            pid = int(raw_pid or 0)
        except (TypeError, ValueError):
            continue
        if pid > 0:
            norm_parts.append([str(slot).strip().lower(), pid])
    payload: dict[str, Any] = {
        "cat": str(outfit_category or "EVERYDAY").strip().upper(),
        "parts": norm_parts,
        "style": str(style_note or "").strip().lower(),
        "phys": str(physique or "").strip(),
    }
    if part_names:
        norm_names = sorted(
            [str(k).strip().lower(), str(v).strip()]
            for k, v in part_names.items()
            if str(k).strip() and str(v).strip()
        )
        if norm_names:
            payload["pnames"] = norm_names
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()[:16]


def _normalize_parts_map(parts_by_slot: dict[str, Any] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for slot, raw_pid in (parts_by_slot or {}).items():
        try:
            pid = int(raw_pid or 0)
        except (TypeError, ValueError):
            continue
        if pid > 0:
            out[str(slot).strip().lower()] = pid
    return out


def _resolve_slot_phrase(
    slot: str,
    pid: int,
    lookup: dict[int, dict[str, Any]],
    norm_part_names: dict[str, str],
) -> str:
    desc = humanize_casp_part(slot, lookup.get(pid), pid)
    if desc:
        return desc
    raw_name = norm_part_names.get(slot, "")
    if raw_name:
        return humanize_casp_part(
            slot,
            {"name": raw_name, "display_name": raw_name, "meta": {}},
            pid,
        )
    return ""


def format_appearance_deterministic(
    outfit_category: str,
    parts_by_slot: dict[str, Any] | None,
    *,
    catalog_lookup: dict[int, dict[str, Any]] | None = None,
    style_note: str = "",
    physique: str = "",
    part_names: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(full_appearance, outfit_only)`` concisely with zero LLM cost."""
    norm_cat = str(outfit_category or "EVERYDAY").strip().upper()
    norm_parts = _normalize_parts_map(parts_by_slot)
    norm_part_names = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (part_names or {}).items()
        if str(k).strip() and str(v).strip()
    }
    if catalog_lookup is None and norm_parts:
        try:
            catalog_lookup = catalog.lookup_items_by_ids(norm_parts.values(), kind="casp")
        except Exception:  # noqa: BLE001
            catalog_lookup = {}
    lookup = catalog_lookup or {}

    feature_bits: list[str] = []
    for slot in _FEATURE_SLOTS:
        pid = norm_parts.get(slot)
        if not pid:
            continue
        desc = _resolve_slot_phrase(slot, pid, lookup, norm_part_names)
        if desc and desc != _NUDE_SENTINEL:
            feature_bits.append(desc)

    clothing_bits: list[str] = []
    saw_nude = False
    full_body_desc = (
        _resolve_slot_phrase("full_body", norm_parts["full_body"], lookup, norm_part_names)
        if "full_body" in norm_parts
        else ""
    )
    has_full_body = bool(full_body_desc and full_body_desc != _NUDE_SENTINEL)
    for slot in _CLOTHING_SLOTS:
        if has_full_body and slot in ("top", "bottom"):
            continue
        pid = norm_parts.get(slot)
        if not pid:
            continue
        desc = _resolve_slot_phrase(slot, pid, lookup, norm_part_names)
        if desc == _NUDE_SENTINEL:
            saw_nude = True
            continue
        if desc:
            clothing_bits.append(desc)

    style_clean = str(style_note or "").strip()
    outfit_only = ", ".join(clothing_bits)
    if norm_cat == "BATHING" or (saw_nude and not clothing_bits):
        outfit_only = _CATEGORY_FALLBACK_OUTFIT["BATHING"]
    elif not outfit_only and style_clean:
        outfit_only = style_clean
    elif not outfit_only and norm_cat in _CATEGORY_FALLBACK_OUTFIT:
        outfit_only = _CATEGORY_FALLBACK_OUTFIT[norm_cat]

    full_parts: list[str] = []
    if feature_bits:
        full_parts.append(", ".join(feature_bits))
    if outfit_only:
        if outfit_only.startswith("undressed"):
            full_parts.append(outfit_only)
        else:
            full_parts.append(f"wearing {outfit_only}")
    if style_clean and outfit_only and style_clean.lower() not in outfit_only.lower():
        full_parts.append(f"({style_clean} style)")

    full_summary = "; ".join(full_parts) if len(full_parts) > 1 else (full_parts[0] if full_parts else "")
    if not full_summary and not outfit_only:
        return "", ""
    return full_summary, outfit_only


def _parse_summary_json(raw_text: str) -> tuple[str, str]:
    text = (raw_text or "").strip()
    if not text:
        return "", ""
    fenced = _CODE_FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    data: Any = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                return "", ""
    if not isinstance(data, dict):
        return "", ""
    app = str(data.get("appearance") or "").strip()
    outfit = str(data.get("outfit") or "").strip()
    return app, outfit


async def describe_sim_appearance(
    *,
    sim_name: str,
    outfit_category: str,
    parts_by_slot: dict[str, Any] | None,
    config: RoleplayConfig,
    llm: LLMClient,
    cache: dict[str, dict[str, str]],
    style_note: str = "",
    physique: str = "",
    part_names: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Summarize a Sim's live appearance using fingerprint cache + optional cheap LLM."""
    norm_cat = str(outfit_category or "EVERYDAY").strip().upper()
    norm_parts = _normalize_parts_map(parts_by_slot)
    norm_part_names = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (part_names or {}).items()
        if str(k).strip() and str(v).strip()
    }
    fp = appearance_fingerprint(
        norm_cat,
        norm_parts,
        style_note=style_note,
        physique=physique,
        part_names=norm_part_names or None,
    )

    cache_key = f"{sim_name.strip().lower()}:{fp}" if sim_name.strip() else fp
    cached = cache.get(cache_key)
    if isinstance(cached, dict) and (cached.get("appearance") or cached.get("outfit")):
        return fp, str(cached.get("appearance") or ""), str(cached.get("outfit") or "")

    lookup: dict[int, dict[str, Any]] = {}
    if norm_parts:
        try:
            lookup = await asyncio.to_thread(
                catalog.lookup_items_by_ids,
                list(norm_parts.values()),
                kind="casp",
            )
        except Exception:  # noqa: BLE001
            lookup = {}

    det_full, det_outfit = format_appearance_deterministic(
        norm_cat,
        norm_parts,
        catalog_lookup=lookup,
        style_note=style_note,
        physique=physique,
        part_names=norm_part_names or None,
    )
    if not det_full and not det_outfit:
        return fp, "", ""

    full_summary = det_full
    outfit_summary = det_outfit

    if not isinstance(llm, DryRunLLMClient):
        profile = config.current_profile()
        tier = profile.summarizer
        if tier.provider == "dry_run" and profile.cheap.provider != "dry_run":
            tier = profile.cheap
        provider = config.providers.get(tier.provider) or ProviderConfig(base_url="")
        if tier.provider != "dry_run" and provider.base_url:
            slot_lines: list[str] = []
            for slot in _FEATURE_SLOTS + _CLOTHING_SLOTS:
                pid = norm_parts.get(slot)
                if not pid:
                    continue
                desc = _resolve_slot_phrase(slot, pid, lookup, norm_part_names)
                if desc and desc != _NUDE_SENTINEL:
                    slot_lines.append(f"- {slot}: {desc}")
            if slot_lines and not det_outfit.startswith("undressed"):
                from .llm_client import is_reasoning_model_id

                tok_cap = 320 if is_reasoning_model_id(tier.model) else 256
                cheap_tier = tier.model_copy(
                    update={"max_tokens": min(int(tier.max_tokens or tok_cap), tok_cap), "temperature": 0.2}
                )
                style_line = f"Style hint: {style_note.strip()}\n" if style_note.strip() else ""
                try:
                    resp = await llm.chat(
                        provider=provider,
                        tier=cheap_tier,
                        messages=[
                            {
                                "role": "system",
                                "content": (
                                    "Summarize a Sims 4 character's current live appearance from the CAS slots below. "
                                    "Return ONLY compact JSON: "
                                    '{"appearance": "<1 natural sentence <=25 words>", '
                                    '"outfit": "<concise outfit phrase <=15 words>"}.'
                                ),
                            },
                            {
                                "role": "user",
                                "content": (
                                    f"Sim: {sim_name}\n"
                                    f"Outfit category: {norm_cat}\n"
                                    f"{style_line}"
                                    "Slots:\n" + "\n".join(slot_lines)
                                ),
                            },
                        ],
                        response_format={"type": "json_object"},
                    )
                    llm_app, llm_outfit = _parse_summary_json(resp.content)
                    if llm_app:
                        full_summary = llm_app
                    if llm_outfit:
                        outfit_summary = llm_outfit
                except Exception:  # noqa: BLE001 - deterministic summary keeps turns reliable
                    pass

    cache[cache_key] = {
        "appearance": full_summary,
        "outfit": outfit_summary,
        "outfit_category": norm_cat,
    }
    while len(cache) > 12:
        oldest_key = next(iter(cache))
        cache.pop(oldest_key, None)

    return fp, full_summary, outfit_summary
