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
from typing import Any, Awaitable, Callable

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
_DLC_PACK_PREFIX_RE = re.compile(r"_(?:EP|GP|SP|FP|SDX|EF)\d+", re.IGNORECASE)
_CORE_SLOTS: tuple[str, ...] = ("hair", "eyes", "eyebrows", "top", "bottom", "full_body", "shoes")

_SLOT_GARMENT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "bottom": (
        "jeans", "denim", "pants", "trousers", "leggings", "shorts", "skirt",
        "miniskirt", "mini", "midi", "maxi", "slacks", "sweatpants", "joggers",
        "cargo", "skinny", "bootcut", "capri", "pleated",
        "underwear", "lingerie", "bikini", "hotpants", "panties",
    ),
    "shoes": (
        "boots", "boot", "ankleboots", "ankle", "combat", "hiking", "chelsea",
        "sneakers", "trainers", "heels", "heel", "pumps", "pump", "stiletto", "stilettos",
        "flats", "loafers", "sandals", "sandal", "flipflops", "oxfords", "wedges", "slippers",
    ),
    "top": (
        "jacket", "leather", "denim", "hoodie", "sweater", "cardigan", "tshirt",
        "tee", "shirt", "blouse", "tank", "crop", "blazer", "vest", "flannel",
        "turtleneck", "polo", "camisole", "corset", "tunic", "sweatshirt",
        "bra", "bralette", "halter", "strapless", "tube", "bustier", "lingerie",
        "underwear", "bikini", "mesh", "sheer", "cutout", "backless", "sport",
    ),
    "full_body": (
        "dress", "gown", "sundress", "jumpsuit", "romper", "suit", "overalls",
        "coat", "robe", "pajama", "swimsuit", "bikini",
        "lingerie", "bodysuit", "minidress", "bodycon", "strapless", "strap",
        "spaghetti", "slip", "mini",
    ),
    "hair": (
        "hair", "long", "short", "medium", "wavy", "curly", "straight", "bob", "ponytail",
        "braid", "braids", "bun", "bangs", "pixie", "afro", "locs", "updo",
        "messy", "layered", "chestnut", "auburn", "blonde", "brunette", "ginger",
    ),
    "eyes": ("eyes", "eye", "hazel", "amber", "green", "blue", "brown", "gray", "grey", "dark", "light", "violet", "gold"),
    "lipstick": ("matte", "gloss", "natural", "nude", "rose", "red", "pink", "berry", "plum", "peach", "coral", "black", "brown", "goth", "glam"),
    "eyeshadow": ("matte", "gloss", "natural", "nude", "smokey", "rose", "red", "pink", "berry", "plum", "peach", "coral", "black", "brown", "goth", "glam"),
    "eyeliner": ("matte", "natural", "winged", "cat", "rose", "red", "pink", "black", "brown", "goth", "glam"),
    "blush": ("matte", "natural", "nude", "rose", "red", "pink", "peach", "coral", "glam"),
    "glasses": ("glasses", "spectacles", "round", "square", "sunglasses", "frames", "aviator"),
    "hat": ("hat", "beanie", "cap", "beret", "fedora", "sunhat", "baseball"),
    "earrings": ("gold", "silver", "pearl", "hoop", "stud", "chain", "pendant", "drop", "ring"),
    "necklace": ("gold", "silver", "pearl", "chain", "pendant", "choker", "drop"),
    "facial_hair": ("beard", "stubble", "mustache", "goatee"),
    "eyebrows": ("thick", "thin", "arched", "natural", "bushy", "dark", "light"),
}

_REVEALING_STYLE_KEYWORDS: frozenset[str] = frozenset((
    "revealing", "sexy", "skimpy", "sultry", "seductive", "daring",
    "provocative", "risque", "lingerie", "clubwear", "bikini",
))
_OUTFIT_INTENT_WORDS: frozenset[str] = frozenset((
    "outfit", "clothes", "clothing", "wardrobe", "style", "look",
    "wear", "wearing", "dressed", "dress",
))

_STYLE_PROMPT_SLOT_EXPANSIONS: list[tuple[frozenset[str], dict[str, tuple[str, ...]]]] = [
    (
        _REVEALING_STYLE_KEYWORDS | frozenset(("club", "flirty")),
        {
            "top": ("crop", "camisole", "halter", "tank", "bra", "corset", "strapless", "tube", "bustier", "underwear", "lingerie", "bikini"),
            "bottom": ("mini", "miniskirt", "skirt", "shorts", "underwear", "bikini", "lingerie"),
            "full_body": ("lingerie", "mini", "strap", "strapless", "bikini", "bodysuit", "slip", "dress"),
            "shoes": ("heels", "heel", "stiletto", "pumps", "sandal", "sandals", "wedges"),
        },
    ),
    (
        frozenset(("formal", "evening", "gala", "elegant", "glam")),
        {
            "full_body": ("dress", "gown"),
            "shoes": ("heels", "pumps", "sandals"),
        },
    ),
    (
        frozenset(("goth", "punk", "grunge", "edgy")),
        {
            "top": ("leather", "corset", "mesh", "black"),
            "bottom": ("mini", "skirt", "pants", "black"),
            "shoes": ("boots", "combat", "heels", "black"),
        },
    ),
    (
        frozenset(("sporty", "athletic", "gym", "workout")),
        {
            "top": ("sport", "bra", "tank", "crop"),
            "bottom": ("leggings", "shorts", "joggers"),
            "shoes": ("sneakers", "trainers"),
        },
    ),
    (
        frozenset(("beach", "summer", "swim", "swimwear", "bikini")),
        {
            "top": ("bikini", "halter", "crop", "tank"),
            "bottom": ("bikini", "shorts", "mini"),
            "full_body": ("swimsuit", "bikini", "sundress"),
            "shoes": ("sandals", "flipflops"),
        },
    ),
    (
        frozenset(("sleep", "sleepwear", "pajama", "lounge")),
        {
            "top": ("camisole", "tank", "underwear"),
            "bottom": ("shorts", "underwear", "leggings"),
            "full_body": ("lingerie", "pajama", "robe"),
            "shoes": ("slippers",),
        },
    ),
]
_STYLE_TRIGGER_WORDS: frozenset[str] = frozenset().union(*(trigs for trigs, _ in _STYLE_PROMPT_SLOT_EXPANSIONS))

_REVEALING_GARMENT_TOKENS: dict[str, frozenset[str]] = {
    "top": frozenset((
        "crop", "camisole", "halter", "tank", "bra", "bralette", "corset",
        "strapless", "tube", "bustier", "lingerie", "underwear", "bikini",
        "mesh", "sheer", "cutout", "backless",
    )),
    "bottom": frozenset((
        "mini", "miniskirt", "skirt", "shorts", "underwear", "lingerie", "bikini",
    )),
    "full_body": frozenset((
        "lingerie", "mini", "minidress", "strap", "spaghetti", "strapless",
        "bikini", "swimsuit", "bodysuit", "slip", "bodycon",
    )),
    "shoes": frozenset((
        "heel", "heels", "stiletto", "stilettos", "pump", "pumps",
        "sandal", "sandals", "wedge", "wedges",
    )),
}
_REVEALING_SUBSTRING_HINTS: tuple[str, ...] = (
    "miniskirt", "bikini", "lingerie", "underwear", "crop", "halter",
    "camisole", "tankbra", "spaghettistrap", "strapless", "corset",
    "heels", "stiletto", "sandal",
)
_CONSERVATIVE_GARMENT_TOKENS: dict[str, frozenset[str]] = {
    "top": frozenset((
        "cardigan", "sweater", "hoodie", "turtleneck", "coat", "jacket",
        "parka", "sweatshirt", "blazer", "flannel", "tunic", "blouse",
    )),
    "bottom": frozenset((
        "pants", "jeans", "trousers", "slacks", "sweatpants", "joggers",
        "cargo", "leggings", "maxi", "capri",
    )),
    "full_body": frozenset((
        "coat", "overalls", "suit", "robe", "pajama", "sweater", "maxi",
    )),
    "shoes": frozenset((
        "boot", "boots", "ankleboots", "combat", "hiking", "sneaker",
        "sneakers", "loafer", "oxford", "slipper",
    )),
}
_CATEGORY_FALLBACK_KEYWORDS: dict[str, dict[str, tuple[str, ...]]] = {
    "FORMAL": {
        "full_body": ("gown", "dress", "suit"),
        "top": ("blazer", "blouse", "shirt"),
        "bottom": ("skirt", "slacks", "pants"),
        "shoes": ("heels", "pumps", "oxfords"),
    },
    "ATHLETIC": {
        "top": ("sport", "tank", "bra", "crop", "tee"),
        "bottom": ("leggings", "shorts", "joggers"),
        "shoes": ("sneakers", "trainers"),
    },
    "SLEEP": {
        "full_body": ("pajama", "lingerie", "robe", "slip"),
        "top": ("camisole", "underwear", "tank"),
        "bottom": ("underwear", "shorts", "sweatpants"),
        "shoes": ("slippers",),
    },
    "PARTY": {
        "full_body": ("mini", "dress", "strap"),
        "top": ("crop", "halter", "camisole", "corset"),
        "bottom": ("mini", "skirt", "shorts"),
        "shoes": ("heels", "sandals", "pumps"),
    },
    "SWIMWEAR": {
        "full_body": ("swimsuit", "swim", "bikini"),
        "top": ("bikini", "swim"),
        "bottom": ("bikini", "swim"),
    },
    "HOTWEATHER": {
        "full_body": ("sundress", "romper", "dress"),
        "top": ("tank", "crop", "camisole", "halter"),
        "bottom": ("shorts", "skirt", "mini"),
        "shoes": ("sandals", "flipflops"),
    },
    "COLDWEATHER": {
        "full_body": ("coat", "sweater"),
        "top": ("cardigan", "sweater", "jacket", "coat", "hoodie"),
        "bottom": ("jeans", "pants", "leggings"),
        "shoes": ("boots", "ankle"),
    },
}
_COLOR_KEYWORDS: tuple[str, ...] = (
    "black", "white", "cream", "ivory", "offwhite", "oatmeal", "ecru", "taupe",
    "blue", "navy", "red", "crimson", "burgundy", "wine",
    "green", "olive", "emerald", "brown", "tan", "camel", "saddle", "beige",
    "khaki", "gray", "grey", "charcoal", "silver", "gold", "yellow", "orange",
    "rust", "pink", "rose", "purple", "lilac", "violet", "indigo", "denim",
    "chestnut", "auburn", "blonde", "dark", "light",
)
_COLOR_KEYWORD_SET: frozenset[str] = frozenset(_COLOR_KEYWORDS)
_COLOR_QUERY_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "cream": ("cream", "beige", "white"),
    "ivory": ("ivory", "cream", "white"),
    "offwhite": ("white", "cream", "beige"),
    "oatmeal": ("beige", "cream", "tan"),
    "brunette": ("brown", "dark"),
    "chestnut": ("brown",),
    "auburn": ("red", "brown"),
    "ginger": ("red", "orange"),
}
_NATURAL_HAIR_COLORS: frozenset[str] = frozenset((
    "brown", "dark", "black", "blonde", "blond", "brunette", "chestnut",
    "auburn", "ginger", "red", "gray", "grey", "silver", "white", "salt",
))
_UNNATURAL_HAIR_COLORS: frozenset[str] = frozenset((
    "green", "blue", "pink", "purple", "turquoise", "teal", "violet",
    "magenta", "cyan", "aqua", "neon", "rainbow", "pastel", "lime", "mint", "emerald",
))
_BOLD_CLOTHING_COLORS: frozenset[str] = frozenset((
    "green", "red", "crimson", "purple", "violet", "lilac", "pink", "rose",
    "orange", "yellow", "turquoise", "teal", "neon", "lime", "magenta", "cyan",
))
_HAIR_TEXTURE_WORDS: frozenset[str] = frozenset((
    "long", "short", "medium", "wavy", "curly", "straight", "bob", "ponytail",
    "braid", "braids", "bun", "bangs", "pixie", "afro", "locs", "updo", "messy", "layered",
))
_CLAUSE_SPLIT_RE = re.compile(
    r"[,.;:\n]+|\b(?:and|with|over|under|wearing|paired\s+with)\b",
    re.IGNORECASE,
)
_SLOT_ANCHOR_ONLY_TOKENS: frozenset[str] = frozenset(("hair", "eye", "eyes"))

#: Verified base-game Sims 4 ``TONE`` (0x0354796A) IDs extracted from ``ClientFullBuild0.package``.
BASE_SKIN_TONES: tuple[dict[str, Any], ...] = (
    {"id": 21829, "hex": "#F9E7CF", "label": "Very Fair Neutral"},
    {"id": 30679, "hex": "#F6DFB6", "label": "Fair Warm / Ivory"},
    {"id": 44997, "hex": "#F2CCAD", "label": "Fair-Light Peach"},
    {"id": 12122, "hex": "#F3BCA1", "label": "Light Warm Peach"},
    {"id": 12137, "hex": "#F4C39B", "label": "Light Golden"},
    {"id": 44999, "hex": "#E4B291", "label": "Light-Medium Warm"},
    {"id": 14400, "hex": "#E4BC91", "label": "Medium Golden / Olive"},
    {"id": 45003, "hex": "#D4A383", "label": "Medium Warm Tan"},
    {"id": 45000, "hex": "#B38858", "label": "Tan / Caramel Olive"},
    {"id": 12139, "hex": "#BB7456", "label": "Medium-Deep Warm Bronze"},
    {"id": 30678, "hex": "#A46647", "label": "Warm Brown"},
    {"id": 12136, "hex": "#865E4C", "label": "Medium-Deep Brown"},
    {"id": 30714, "hex": "#664639", "label": "Deep Brown"},
    {"id": 12138, "hex": "#513C38", "label": "Deep Cool Espresso"},
    {"id": 31444, "hex": "#41251D", "label": "Very Deep Rich Dark"},
)
_ALLOWED_SKIN_TONES_BY_ID: dict[int, dict[str, Any]] = {int(t["id"]): t for t in BASE_SKIN_TONES}


def _is_base_or_mod_hit(hit: dict[str, Any]) -> bool:
    src = str(hit.get("source") or "").lower()
    if src.startswith("mod:"):
        return True
    if src != "vanilla:base":
        return False
    name = str(hit.get("name") or "")
    return _DLC_PACK_PREFIX_RE.search(name) is None


def _prioritize_available_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    base_or_mod = [h for h in hits if _is_base_or_mod_hit(h)]
    other = [h for h in hits if not _is_base_or_mod_hit(h)]
    return base_or_mod + other


def _full_card_text(card: cards.CharacterCard, style_prompt: str = "") -> str:
    parts = [
        style_prompt.strip(),
        *[str(t).strip() for t in card.sidecar.appearance_tags],
        *[str(t).strip() for t in card.tags],
        card.description,
        card.personality,
    ]
    return ", ".join(p for p in parts if p)


def _card_query_text(card: cards.CharacterCard, style_prompt: str = "") -> str:
    tokens = catalog.tokenize_identifier(_full_card_text(card, style_prompt)).split()
    return " ".join(tokens[:8])


def _slot_clauses(full_text: str, slot: str) -> list[list[str]]:
    """Split ``full_text`` into isolated clauses relevant only to ``slot``."""
    slot_kws = set(_SLOT_GARMENT_KEYWORDS.get(slot, ()))
    if not slot_kws:
        return []
    matched: list[list[str]] = []
    for raw_clause in _CLAUSE_SPLIT_RE.split(full_text or ""):
        clause = raw_clause.strip()
        if not clause:
            continue
        tokens = catalog.tokenize_identifier(clause).split()
        if not tokens:
            continue
        tok_set = set(tokens)
        if not (tok_set & slot_kws):
            continue
        if slot == "hair" and (tok_set & {"eye", "eyes"}) and "hair" not in tok_set and not (tok_set & _HAIR_TEXTURE_WORDS):
            continue
        if slot == "eyes" and "hair" in tok_set and not (tok_set & {"eye", "eyes"}):
            continue
        matched.append(tokens)
    return matched


def _style_prompt_overrides_clothing(style_prompt: str) -> bool:
    """Return True when ``style_prompt`` requests clothing/style changes overriding the card default."""
    text = (style_prompt or "").strip()
    if not text:
        return False
    tokens = set(catalog.tokenize_identifier(text).split())
    if not tokens:
        return False
    if tokens & _STYLE_TRIGGER_WORDS:
        return True
    if tokens & _OUTFIT_INTENT_WORDS:
        return True
    for cslot in _CLOTHING_SLOTS:
        if tokens & set(_SLOT_GARMENT_KEYWORDS.get(cslot, ())):
            return True
    return False


def _slot_text_for(card: cards.CharacterCard, slot: str, style_prompt: str = "") -> str:
    """Return the descriptive text to use when querying/ranking candidates for ``slot``."""
    sp = (style_prompt or "").strip()
    if sp:
        if slot in _CLOTHING_SLOTS and _style_prompt_overrides_clothing(sp):
            return sp
        if slot in _BASE_SLOTS:
            sp_tokens = set(catalog.tokenize_identifier(sp).split())
            if sp_tokens & set(_SLOT_GARMENT_KEYWORDS.get(slot, ())):
                return sp
    return _full_card_text(card, sp)


def _extract_style_expansion_terms(text: str, slot: str) -> list[str]:
    """Expand high-level style keywords (e.g. ``revealing``, ``goth``) into CASP search terms."""
    tokens = set(catalog.tokenize_identifier(text or "").split())
    if not tokens:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for triggers, slot_map in _STYLE_PROMPT_SLOT_EXPANSIONS:
        if not (tokens & triggers):
            continue
        for term in slot_map.get(slot, ()):
            if term not in seen:
                seen.add(term)
                out.append(term)
    return out


def _extract_slot_query_terms(full_text: str, slot: str, *, max_terms: int = 6) -> list[str]:
    """Extract garment/style keywords + same-clause color tokens + style expansions for ``slot``."""
    clauses = _slot_clauses(full_text, slot)
    slot_kws = set(_SLOT_GARMENT_KEYWORDS.get(slot, ()))
    terms: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            terms.append(tok)

    literal_garment_count = 0
    for tokens in clauses:
        for tok in tokens:
            if tok in slot_kws and tok not in _SLOT_ANCHOR_ONLY_TOKENS:
                literal_garment_count += 1
                if tok == "boot":
                    _add("boots")
                else:
                    _add(tok)
                if tok == "jeans" and slot == "bottom":
                    _add("pants")

    expansion_terms = _extract_style_expansion_terms(full_text, slot)
    if expansion_terms and literal_garment_count == 0:
        # Prioritize style expansions when the prompt gave a high-level vibe (e.g. "more revealing outfit")
        for exp in expansion_terms:
            _add(exp)

    for tokens in clauses:
        clause_colors = [t for t in tokens if t in _COLOR_KEYWORD_SET]
        has_hue = any(t not in ("dark", "light") for t in clause_colors)
        for tok in clause_colors:
            if tok in ("dark", "light") and not has_hue:
                continue
            for exp in _COLOR_QUERY_EXPANSIONS.get(tok, (tok,)):
                _add(exp)

    for exp in expansion_terms:
        _add(exp)

    return terms[:max_terms]


def _hit_text_blob(hit: dict[str, Any]) -> str:
    meta = hit.get("meta") or {}
    parts = [
        str(hit.get("name") or ""),
        str(hit.get("display_name") or ""),
        " ".join(str(t) for t in (hit.get("tags") or [])),
        " ".join(str(s) for s in (meta.get("styles") or [])),
        " ".join(str(c) for c in (meta.get("colors") or [])),
    ]
    return catalog.tokenize_identifier(" ".join(parts)).lower()


def _prioritize_slot_matches(
    hits: list[dict[str, Any]],
    slot: str,
    full_text: str,
    *,
    prefer_base_game: bool = True,
    drop_conflicts: bool = True,
) -> list[dict[str, Any]]:
    """Rank slot candidates by garment subtype, base-game preference, and keyword overlap.

    Filters out hard subtype conflicts (e.g., skirts when jeans/pants are requested,
    heels/pumps/sandals when boots are requested, or conservative sweaters/jeans/boots
    when revealing outfits are requested) whenever non-conflicting hits exist.
    """
    if not hits:
        return []
    text_tokens = set(catalog.tokenize_identifier(full_text).split())
    slot_terms = set(_extract_slot_query_terms(full_text, slot, max_terms=12))
    slot_clause_tokens: set[str] = set()
    for c_toks in _slot_clauses(full_text, slot):
        slot_clause_tokens.update(c_toks)
    slot_requested_colors: set[str] = set()
    for tok in slot_clause_tokens:
        if tok in _COLOR_KEYWORD_SET:
            slot_requested_colors.update(_COLOR_QUERY_EXPANSIONS.get(tok, (tok,)))
    slot_hues = {c for c in slot_requested_colors if c not in ("dark", "light")}

    wants_pants = bool(text_tokens.intersection(("jeans", "pants", "trousers", "slacks", "leggings", "joggers", "sweatpants", "cargo")))
    wants_skirt = bool(text_tokens.intersection(("skirt", "miniskirt", "kilt")))
    wants_boots = bool(text_tokens.intersection(("boot", "boots", "ankleboots", "combat", "hiking", "chelsea")))
    wants_heels = bool(text_tokens.intersection(("heel", "heels", "stiletto", "stilettos", "pump", "pumps", "wedge", "wedges")))
    wants_flat_shoes = bool(text_tokens.intersection(("sneaker", "sneakers", "trainer", "trainers", "flat", "flats", "loafer", "loafers", "oxford", "oxfords", "sandal", "sandals")))
    wants_unnatural_hair = bool(slot_clause_tokens & _UNNATURAL_HAIR_COLORS)
    wants_revealing = bool(text_tokens & _REVEALING_STYLE_KEYWORDS)

    heel_tokens = ("heel", "heels", "stiletto", "stilettos", "pump", "pumps", "wedge", "wedges", "sandal", "sandals", "flipflop", "flipflops", "slipper", "slippers")
    flat_heel_conflicts = ("heel", "heels", "stiletto", "stilettos", "pump", "pumps", "wedge", "wedges")
    pants_tokens = ("pants", "jeans", "trouser", "trousers", "legging", "leggings", "jogger", "joggers", "sweatpants", "slacks", "cargo")

    scored: list[tuple[tuple[int, int, int, int, int, int], dict[str, Any]]] = []
    for idx, hit in enumerate(hits):
        blob = _hit_text_blob(hit)
        blob_compact = blob.replace(" ", "")
        blob_tokens = set(blob.split())
        conflict = 0
        preferred = 1
        color_rank = 2

        if wants_revealing and slot in _CLOTHING_SLOTS and not (
            (slot == "bottom" and wants_pants) or (slot == "shoes" and wants_boots)
        ):
            rev_tokens = _REVEALING_GARMENT_TOKENS.get(slot, frozenset())
            cons_tokens = _CONSERVATIVE_GARMENT_TOKENS.get(slot, frozenset())
            is_rev = bool(blob_tokens & rev_tokens) or any(h in blob_compact for h in _REVEALING_SUBSTRING_HINTS if (
                (slot == "top" and h in ("crop", "halter", "camisole", "tankbra", "strapless", "corset", "lingerie", "underwear", "bikini"))
                or (slot == "bottom" and h in ("miniskirt", "bikini", "lingerie", "underwear"))
                or (slot == "full_body" and h in ("lingerie", "bikini", "spaghettistrap", "strapless"))
                or (slot == "shoes" and h in ("heels", "stiletto", "sandal"))
            ))
            is_cons = bool(blob_tokens & cons_tokens)
            if is_rev:
                preferred = 0
                conflict = 0
            elif is_cons:
                conflict = 1

        if slot == "bottom":
            is_skirt = "skirt" in blob or "miniskirt" in blob
            is_pants = any(t in blob for t in pants_tokens)
            is_shorts = "shorts" in blob
            if wants_pants and not wants_skirt:
                if is_skirt:
                    conflict = 1
                elif is_pants:
                    preferred = 0
            elif wants_skirt and not wants_pants:
                if (is_pants or is_shorts) and not is_skirt:
                    conflict = 1
                elif is_skirt:
                    preferred = 0
        elif slot == "shoes":
            is_boot = "boot" in blob
            is_heel_or_open = any(t in blob for t in heel_tokens)
            is_strict_heel = any(t in blob for t in flat_heel_conflicts)
            if wants_boots and not wants_heels:
                if is_heel_or_open and not is_boot:
                    conflict = 1
                elif is_boot and not is_strict_heel:
                    preferred = 0
                elif is_boot:
                    preferred = 1
                else:
                    conflict = 1
            elif wants_flat_shoes and not wants_heels:
                if is_strict_heel:
                    conflict = 1
                elif any(t in blob for t in ("sneaker", "trainer", "flat", "loafer", "oxford", "sandal")):
                    preferred = 0
        elif slot == "hair":
            if not wants_unnatural_hair and (blob_tokens & _UNNATURAL_HAIR_COLORS):
                conflict = 1
            if slot_hues:
                matches_hue = bool(blob_tokens & slot_hues)
                matches_all_requested = slot_requested_colors.issubset(blob_tokens)
                if matches_all_requested:
                    preferred = 0
                    color_rank = 0
                elif matches_hue:
                    preferred = 0
                    color_rank = 1
                else:
                    color_rank = 2

        if slot in ("top", "bottom", "full_body", "shoes") and slot_hues:
            matches_req = bool(blob_tokens & slot_hues)
            unrequested_bold = (blob_tokens & _BOLD_CLOTHING_COLORS) - slot_hues
            if matches_req and not unrequested_bold:
                color_rank = 0
            elif matches_req and unrequested_bold:
                color_rank = 1
            elif not matches_req and not unrequested_bold:
                color_rank = 2
            else:
                color_rank = 3
        elif slot not in ("hair",):
            color_rank = 0

        overlap = len(slot_terms & blob_tokens)
        is_non_base = (0 if _is_base_or_mod_hit(hit) else 1) if prefer_base_game else 0
        rank = (conflict, preferred, is_non_base, color_rank, -overlap, idx)
        scored.append((rank, hit))

    if drop_conflicts and any(rank[0] == 0 for rank, _h in scored):
        scored = [item for item in scored if item[0][0] == 0]
    scored.sort(key=lambda item: item[0])
    return [hit for _rank, hit in scored]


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
    per_slot_limit: int = 14,
) -> tuple[dict[str, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
    """Collect age/gender-appropriate CASP candidates per slot from the catalog."""
    if catalog.catalog_status()["items"] == 0:
        catalog.seed_builtin_fallback_catalog()
    has_real = catalog.real_casp_count() > 0
    ag_mask = cards._age_gender_mask(card.sidecar.age, card.sidecar.gender)
    age_only_mask = ag_mask & 0x0FFF
    full_text = _full_card_text(card, style_prompt)
    base_query = _card_query_text(card, style_prompt)

    candidates_by_slot: dict[str, list[dict[str, Any]]] = {}
    allowed_by_id: dict[int, dict[str, Any]] = {}

    def _query_slot(
        query_text: str,
        btype: int,
        *,
        outfit_category: str | None = None,
        source: str | None = None,
        limit: int = per_slot_limit,
        age_gender_mask: int | None = ag_mask,
        ui_only: bool = has_real,
    ) -> list[dict[str, Any]]:
        res = catalog.search_catalog(
            query_text,
            kind="casp",
            source=source,
            body_type=btype,
            outfit_category=outfit_category,
            age_gender=age_gender_mask,
            exclude_seed=has_real,
            human_only=has_real,
            ui_only=ui_only,
            limit=limit,
        )
        return _prioritize_available_hits(res.get("results") or [])

    overrides_clothing = _style_prompt_overrides_clothing(style_prompt)
    for slot in _BASE_SLOTS + _CLOTHING_SLOTS:
        btype = cards.BODY_TYPE_SLOTS[slot]
        cap = max(per_slot_limit * 2, 32) if slot in _CLOTHING_SLOTS else (max(per_slot_limit, 24) if slot == "hair" else per_slot_limit)
        bucket: list[dict[str, Any]] = []
        slot_text = _slot_text_for(card, slot, style_prompt)
        max_slot_terms = 12 if (slot in _CLOTHING_SLOTS and overrides_clothing) else 6
        slot_terms = _extract_slot_query_terms(slot_text, slot, max_terms=max_slot_terms)
        slot_query = " ".join(slot_terms[:6])

        if slot_terms:
            if slot in _CLOTHING_SLOTS and overrides_clothing and len(slot_terms) > 4:
                chunks = [slot_terms[i:i + 4] for i in range(0, min(len(slot_terms), 12), 4)]
                for chunk in chunks:
                    cq = " ".join(chunk)
                    _merge_hits(bucket, _query_slot(cq, btype, limit=max(per_slot_limit, 16)), allowed_by_id, cap + 8)
                    if has_real:
                        _merge_hits(
                            bucket,
                            _query_slot(cq, btype, source="vanilla:base", limit=12),
                            allowed_by_id,
                            cap + 12,
                        )
            else:
                _merge_hits(bucket, _query_slot(slot_query, btype, limit=max(per_slot_limit, 24)), allowed_by_id, cap)
                if slot in ("bottom", "shoes", "top", "full_body", "hair") and has_real:
                    # Always pull matching base-game items (e.g. jeans/pants, ankle boots) before generic fallbacks
                    _merge_hits(
                        bucket,
                        _query_slot(slot_query, btype, source="vanilla:base", limit=16),
                        allowed_by_id,
                        cap + 6,
                    )

        if len([h for h in bucket if _is_base_or_mod_hit(h)]) < 6:
            if slot in _CLOTHING_SLOTS and overrides_clothing:
                q = slot_query or slot
            else:
                q = f"{slot} {base_query}".strip() if base_query else slot
            _merge_hits(bucket, _query_slot(q, btype), allowed_by_id, cap)

        if has_real and len([h for h in bucket if _is_base_or_mod_hit(h)]) < 4:
            # Ensure true base-game parts are always in the candidate pool
            fallback_q = slot_query or (slot if (slot in _CLOTHING_SLOTS and overrides_clothing) else (f"{slot} {base_query}".strip() if base_query else slot))
            _merge_hits(bucket, _query_slot(fallback_q, btype, source="vanilla:base", limit=16), allowed_by_id, cap + 4)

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

        dropped_ids: set[int] = set()
        if bucket:
            everyday_sorted = _prioritize_slot_matches(bucket, slot, slot_text)
            for dropped in bucket:
                if dropped not in everyday_sorted:
                    did = int(dropped["id"])
                    dropped_ids.add(did)
                    allowed_by_id.pop(did, None)
            bucket = list(everyday_sorted)

        if slot in _CLOTHING_SLOTS:
            for cat in _NON_EVERYDAY_CATEGORIES:
                cat_low = cat.lower()
                cres = _query_slot(
                    f"{slot} {cat_low}".strip(),
                    btype,
                    outfit_category=cat_low,
                    limit=2,
                )
                if len(cres) < 2:
                    fb_kws = _CATEGORY_FALLBACK_KEYWORDS.get(cat, {}).get(slot, ())
                    if fb_kws:
                        fb_q = " ".join(fb_kws[:4])
                        fb_hits = _query_slot(fb_q, btype, outfit_category=None, limit=4)
                        if has_real:
                            fb_hits.extend(_query_slot(fb_q, btype, source="vanilla:base", outfit_category=None, limit=3))
                        if not overrides_clothing and dropped_ids:
                            fb_hits = [h for h in fb_hits if int(h["id"]) not in dropped_ids]
                        cres = list(cres) + fb_hits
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
                _merge_hits(bucket, cres, allowed_by_id, cap + 16)

        if bucket:
            candidates_by_slot[slot] = bucket

    return candidates_by_slot, allowed_by_id


def _filter_candidates_live(
    candidates_by_slot: dict[str, list[dict[str, Any]]],
    allowed_by_id: dict[int, dict[str, Any]],
    valid_body_types: dict[int, int],
) -> tuple[dict[str, list[dict[str, Any]]], dict[int, dict[str, Any]]]:
    """Keep only candidates verified present with matching BodyType in the running game."""
    filtered_slots: dict[str, list[dict[str, Any]]] = {}
    filtered_allowed: dict[int, dict[str, Any]] = {}
    for slot, items in candidates_by_slot.items():
        expected_bt = cards.BODY_TYPE_SLOTS[slot]
        kept: list[dict[str, Any]] = []
        for hit in items:
            pid = int(hit["id"])
            live_bt = valid_body_types.get(pid)
            if live_bt is None or int(live_bt) != expected_bt:
                continue
            kept.append(hit)
            filtered_allowed[pid] = hit
        if kept:
            filtered_slots[slot] = kept
    return filtered_slots, filtered_allowed


def _fetch_base_game_slot_fallback(
    card: cards.CharacterCard,
    slot: str,
    style_prompt: str = "",
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Fetch a wider pool of base-game parts for a core slot that emptied after live filtering."""
    ag_mask = cards._age_gender_mask(card.sidecar.age, card.sidecar.gender)
    btype = cards.BODY_TYPE_SLOTS[slot]
    full_text = _full_card_text(card, style_prompt)
    slot_query = " ".join(_extract_slot_query_terms(full_text, slot))
    base_query = _card_query_text(card, style_prompt)
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    queries = [q for q in (slot_query, f"{slot} {base_query}".strip(), slot, "") if q is not None]
    seen_q: set[str] = set()
    for q in queries:
        if q in seen_q:
            continue
        seen_q.add(q)
        res = catalog.search_catalog(
            q,
            kind="casp",
            source="vanilla:base",
            body_type=btype,
            age_gender=ag_mask,
            exclude_seed=True,
            human_only=True,
            ui_only=True,
            limit=limit,
        )
        for hit in _prioritize_available_hits(res.get("results") or []):
            hid = int(hit["id"])
            if hid not in seen:
                seen.add(hid)
                out.append(hit)
        if len([h for h in out if _is_base_or_mod_hit(h)]) >= 12:
            break
    return _prioritize_slot_matches(out, slot, full_text)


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
            if cat_pool:
                return int(cat_pool[0]["id"])
            fb_kws = _CATEGORY_FALLBACK_KEYWORDS.get(cat_low.upper(), {}).get(slot, ())
            if fb_kws:
                best_hit: dict[str, Any] | None = None
                best_score = 0
                for h in pool:
                    blob = _hit_text_blob(h)
                    blob_tokens = set(blob.split())
                    blob_compact = blob.replace(" ", "")
                    score = sum(
                        1 for kw in fb_kws if kw in blob_tokens or kw in blob_compact
                    )
                    if score > best_score:
                        best_score = score
                        best_hit = h
                if best_hit is not None:
                    return int(best_hit["id"])
            return None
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

    fb_text = _slot_text_for(card, "full_body", style_prompt).lower()
    wants_full_body = any(k in fb_text for k in ("dress", "gown", "suit", "jumpsuit", "robe", "coat", "bodysuit", "minidress", "bodycon"))
    top_id = _pick_first("top", cat_low="everyday") or _pick_first("top")
    bot_id = _pick_first("bottom", cat_low="everyday") or _pick_first("bottom")
    fb_id = _pick_first("full_body", cat_low="everyday") or _pick_first("full_body")
    if wants_full_body and fb_id is not None and not (
        any(k in fb_text for k in _REVEALING_STYLE_KEYWORDS) and top_id is not None and bot_id is not None
    ):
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

    skin_tone, skin_shift = _infer_heuristic_skin_tone(hint_text)
    physique = _infer_heuristic_physique(hint_text)
    note_bits = [f"Selected {len(outfits)} outfit(s) from catalog"]
    if style_prompt.strip():
        note_bits.append(f"matching {style_prompt.strip()!r}")
    return {
        "notes": " ".join(note_bits),
        "skin_tone": skin_tone,
        "skin_tone_val_shift": skin_shift,
        "physique": physique,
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


def _validate_skin_tone(raw_val: Any) -> int | None:
    pid = _parse_int_id(raw_val)
    if pid is None:
        return None
    return pid if pid in _ALLOWED_SKIN_TONES_BY_ID else None


def _validate_skin_tone_val_shift(raw_val: Any) -> float | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return None
    if val > 0.5:
        val = 0.5
    elif val < -0.5:
        val = -0.5
    return round(val, 3)


def _infer_heuristic_skin_tone(hint_text: str) -> tuple[int, float]:
    low = (hint_text or "").lower()
    if any(k in low for k in ("very fair", "porcelain", "alabaster", "pale ivory")):
        return 21829, 0.0
    if any(k in low for k in ("fair", "pale", "ivory")):
        return 30679, 0.0
    if any(k in low for k in ("very dark", "ebony", "obsidian", "rich dark")):
        return 31444, 0.0
    if any(k in low for k in ("espresso", "deep brown", "dark brown", "dark skin")):
        return 12138, 0.0
    if any(k in low for k in ("warm brown", "brown skin", "bronze", "mahogany")):
        return 30678, 0.0
    if any(k in low for k in ("olive", "golden tan", "sunkissed", "sun-kissed", "medium olive")):
        return 14400, 0.0
    if any(k in low for k in ("tan", "caramel", "honey", "amber", "medium tan")):
        return 45000, 0.0
    if any(k in low for k in ("freckle", "peach", "warm light", "light skin")):
        return 12122, 0.0
    if any(k in low for k in ("medium", "warm")):
        return 44999, 0.0
    return 12122, 0.0


def _validate_physique(raw_val: Any) -> str | None:
    """Validate and normalize physique to Sims 4's 6-float ``heavy,fit,lean,bony,0.0,0.0`` string."""
    if not isinstance(raw_val, str):
        return None
    parts = [p.strip() for p in raw_val.split(",")]
    if len(parts) == 2:
        try:
            fat, muscle = float(parts[0]), float(parts[1])
        except ValueError:
            return None
        if not (-1.0 <= fat <= 1.0 and -1.0 <= muscle <= 1.0):
            return None
        heavy = max(0.0, fat)
        lean = max(0.0, -fat)
        fit = max(0.0, muscle)
        bony = max(0.0, -muscle)
        return f"{heavy:.3f},{fit:.3f},{lean:.3f},{bony:.3f},0.0,0.0"
    if len(parts) in (4, 6):
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if any(not (0.0 <= v <= 1.0) for v in nums):
            return None
        while len(nums) < 6:
            nums.append(0.0)
        return f"{nums[0]:.3f},{nums[1]:.3f},{nums[2]:.3f},{nums[3]:.3f},{nums[4]:.1f},{nums[5]:.1f}"
    return None


def _infer_heuristic_physique(hint_text: str) -> str:
    low = (hint_text or "").lower()
    if any(k in low for k in ("plus-size", "plus size", "chubby", "heavy", "thick")):
        return "0.600,0.100,0.000,0.000,0.0,0.0"
    if any(k in low for k in ("curvy", "voluptuous", "soft build", "soft")):
        return "0.350,0.150,0.000,0.000,0.0,0.0"
    if any(k in low for k in ("muscular", "buff", "ripped", "broad-shouldered")):
        return "0.000,0.750,0.100,0.000,0.0,0.0"
    if any(k in low for k in ("athletic", "toned", "fit", "runner", "swimmer")):
        return "0.000,0.500,0.200,0.000,0.0,0.0"
    if any(k in low for k in ("slender", "slim", "petite", "thin", "willowy", "lean")):
        return "0.000,0.150,0.550,0.100,0.0,0.0"
    return "0.000,0.150,0.200,0.000,0.0,0.0"


def _describe_physique(phys_str: str) -> str:
    parts = [p.strip() for p in (phys_str or "").split(",")]
    if len(parts) >= 4:
        try:
            heavy, fit, lean, bony = float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3])
            return f"heavy={heavy:.2f}, fit={fit:.2f}, lean={lean:.2f}, bony={bony:.2f}"
        except ValueError:
            pass
    return str(phys_str or "")


def _format_skin_tones_prompt() -> str:
    return "\n".join(
        f"  {t['id']}: {t['label']} ({t['hex']})"
        for t in BASE_SKIN_TONES
    )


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
    if "full_body" not in everyday and not ("top" in everyday and "bottom" in everyday):
        if "top" not in everyday and "bottom" not in everyday:
            for fallback_slot in ("full_body", "top", "bottom"):
                if fallback_slot in fb_everyday:
                    everyday[fallback_slot] = fb_everyday[fallback_slot]
        else:
            for fallback_slot in ("top", "bottom"):
                if fallback_slot not in everyday and fallback_slot in fb_everyday:
                    everyday[fallback_slot] = fb_everyday[fallback_slot]
    if everyday:
        outfits["EVERYDAY"] = dict(everyday)

    # Backfill any missing outfit categories or half-dressed outfits from heuristic fallback
    for cat, smap in fb_outfits.items():
        if cat not in outfits and smap:
            outfits[cat] = dict(smap)
        elif cat in outfits and cat != "EVERYDAY":
            cur_smap = outfits[cat]
            if "full_body" not in cur_smap and not ("top" in cur_smap and "bottom" in cur_smap):
                if "full_body" in smap and "top" not in cur_smap and "bottom" not in cur_smap:
                    cur_smap["full_body"] = smap["full_body"]
                else:
                    for req_cl in ("top", "bottom"):
                        if req_cl not in cur_smap and req_cl in smap:
                            cur_smap[req_cl] = smap[req_cl]
                if "full_body" not in cur_smap and not ("top" in cur_smap and "bottom" in cur_smap) and "full_body" in smap:
                    cur_smap.pop("top", None)
                    cur_smap.pop("bottom", None)
                    cur_smap["full_body"] = smap["full_body"]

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
    skin_tone = _validate_skin_tone(raw.get("skin_tone"))
    if skin_tone is None:
        if raw.get("skin_tone") is not None:
            warnings.append(f"ignored unknown skin_tone ID {raw.get('skin_tone')!r}; used closest palette tone")
        skin_tone = _validate_skin_tone(fallback.get("skin_tone")) or BASE_SKIN_TONES[3]["id"]
    result["skin_tone"] = int(skin_tone)

    skin_shift = _validate_skin_tone_val_shift(raw.get("skin_tone_val_shift"))
    if skin_shift is None:
        skin_shift = float(fallback.get("skin_tone_val_shift") or 0.0)
    result["skin_tone_val_shift"] = skin_shift

    phys = _validate_physique(raw.get("physique"))
    if phys is None:
        phys = _validate_physique(fallback.get("physique")) or "0.000,0.150,0.200,0.000,0.0,0.0"
    result["physique"] = phys
    return result, warnings


def _format_candidates_prompt(candidates_by_slot: dict[str, list[dict[str, Any]]]) -> str:
    lines: list[str] = []
    for slot, items in candidates_by_slot.items():
        lines.append(f"[{slot}]")
        if slot in _CLOTHING_SLOTS and len(items) > 20:
            selected: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            # Reserve slots for distinct non-everyday category items so all 8 categories remain visible
            cat_picks: list[dict[str, Any]] = []
            for cat in _NON_EVERYDAY_CATEGORIES:
                cat_low = cat.lower()
                cat_kws = _CATEGORY_FALLBACK_KEYWORDS.get(cat, {}).get(slot, ())
                picked_for_cat = 0
                for hit in items:
                    hid = int(hit["id"])
                    if hid in seen_ids:
                        continue
                    meta = hit.get("meta") or {}
                    cats = {str(o).lower() for o in (meta.get("outfit_categories") or [])}
                    blob = f"{hit.get('name') or ''} {hit.get('display_name') or ''}".lower()
                    if cat_low in cats or any(kw in blob for kw in cat_kws):
                        cat_picks.append(hit)
                        seen_ids.add(hid)
                        picked_for_cat += 1
                        if picked_for_cat >= 1:
                            break
            everyday_budget = max(8, 20 - len(cat_picks))
            for hit in items:
                if len(selected) >= everyday_budget:
                    break
                hid = int(hit["id"])
                if hid in seen_ids:
                    continue
                selected.append(hit)
                seen_ids.add(hid)
            selected.extend(cat_picks[: max(0, 20 - len(selected))])
            prompt_items = selected[:20]
        else:
            prompt_items = items[:20]
        for hit in prompt_items:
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
    from .systemone import is_decision_protocol

    profile = config.current_profile()
    tier = profile.standard
    prov = config.providers.get(tier.provider)
    if tier.provider == "dry_run" or is_decision_protocol(prov):
        for cand in (profile.cheap, profile.premium, profile.action_recognizer):
            cand_prov = config.providers.get(cand.provider)
            if cand.provider != "dry_run" and not is_decision_protocol(cand_prov):
                tier = cand
                prov = cand_prov
                break
    return prov or ProviderConfig(base_url="http://localhost"), tier


def _build_picked_details(
    chosen: dict[str, Any],
    allowed_by_id: dict[int, dict[str, Any]],
    *,
    live_validated: bool,
) -> dict[str, Any]:
    tone_id = int(chosen.get("skin_tone") or 0)
    tone_info = _ALLOWED_SKIN_TONES_BY_ID.get(tone_id)
    skin_obj: dict[str, Any] | None = None
    if tone_info is not None:
        skin_obj = {
            "id": tone_id,
            "label": tone_info["label"],
            "hex": tone_info["hex"],
            "val_shift": float(chosen.get("skin_tone_val_shift") or 0.0),
        }

    phys_raw = str(chosen.get("physique") or "")
    everyday_slots: list[dict[str, Any]] = []
    for slot, pid in (chosen.get("cas_parts_by_slot") or {}).items():
        pid_int = int(pid)
        hit = allowed_by_id.get(pid_int) or {}
        everyday_slots.append({
            "slot": slot,
            "id": pid_int,
            "name": str(hit.get("display_name") or hit.get("name") or f"CASP {pid_int}"),
            "source": str(hit.get("source") or ""),
        })

    outfits_summary: dict[str, list[dict[str, Any]]] = {}
    for cat, smap in (chosen.get("outfits_by_category") or {}).items():
        outfits_summary[cat] = [
            {
                "slot": slot,
                "id": int(pid),
                "name": str((allowed_by_id.get(int(pid)) or {}).get("display_name")
                            or (allowed_by_id.get(int(pid)) or {}).get("name")
                            or f"CASP {pid}"),
            }
            for slot, pid in smap.items()
        ]

    return {
        "skin_tone": skin_obj,
        "physique": phys_raw,
        "physique_summary": _describe_physique(phys_raw),
        "everyday_slots": everyday_slots,
        "outfits_summary": outfits_summary,
        "live_validated": live_validated,
    }


async def auto_generate_card_look(
    card: cards.CharacterCard,
    *,
    config: RoleplayConfig | None = None,
    llm: LLMClient | None = None,
    home: Path | str | None = None,
    style_prompt: str = "",
    replace: bool = False,
    live_validator: Callable[[list[int]], Awaitable[dict[int, int] | None]] | None = None,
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

    live_validated = False
    warnings: list[str] = []
    if live_validator is not None:
        all_ids = sorted(allowed_by_id.keys())
        try:
            valid_bt_map = await live_validator(all_ids)
        except Exception as exc:  # noqa: BLE001
            valid_bt_map = None
            warnings.append(f"live CAS validation unavailable ({type(exc).__name__}: {exc})")
        if valid_bt_map is not None:
            live_validated = True
            candidates_by_slot, allowed_by_id = _filter_candidates_live(
                candidates_by_slot,
                allowed_by_id,
                valid_bt_map,
            )
            missing_core = [s for s in _CORE_SLOTS if s not in candidates_by_slot]
            if missing_core:
                extra_by_slot: dict[str, list[dict[str, Any]]] = {}
                extra_ids: list[int] = []
                for slot in missing_core:
                    hits = await asyncio.to_thread(
                        _fetch_base_game_slot_fallback,
                        card,
                        slot,
                        style_prompt,
                    )
                    if hits:
                        extra_by_slot[slot] = hits
                        extra_ids.extend(int(h["id"]) for h in hits)
                if extra_ids:
                    try:
                        extra_valid = await live_validator(sorted(set(extra_ids)))
                    except Exception:  # noqa: BLE001
                        extra_valid = None
                    if extra_valid is not None:
                        for slot, hits in extra_by_slot.items():
                            expected_bt = cards.BODY_TYPE_SLOTS[slot]
                            kept = [
                                h for h in hits
                                if int(extra_valid.get(int(h["id"]), 0)) == expected_bt
                            ]
                            if kept:
                                candidates_by_slot[slot] = kept[:14]
                                for h in kept[:14]:
                                    allowed_by_id[int(h["id"])] = h
            for slot, items in list(candidates_by_slot.items()):
                slot_text = _slot_text_for(card, slot, style_prompt)
                candidates_by_slot[slot] = _prioritize_slot_matches(
                    items,
                    slot,
                    slot_text,
                    prefer_base_game=False,
                    drop_conflicts=False,
                )

    if not candidates_by_slot:
        return {
            "ok": False,
            "error": "no_casp_catalog",
            "message": (
                "No valid installed CASP parts matched this character in the running game. "
                "Reindex catalog_index.db and ensure base-game CASPs are available."
            ),
            "card_id": card.card_id,
            "warnings": warnings,
        }

    fallback = _heuristic_select_look(card, candidates_by_slot, style_prompt)

    used_llm = False
    model_used = "heuristic"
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
            overrides_clothing = _style_prompt_overrides_clothing(style_prompt)
            if overrides_clothing:
                style_guidance = (
                    "PRIORITY OVERRIDE: The user supplied an Extra Style Note for clothing/outfit styling. "
                    "Follow the Extra Style Note FIRST for EVERYDAY (and PARTY/HOTWEATHER) clothing and shoes — "
                    "it OVERRIDES the character card's default outfit description. Do NOT pick conservative "
                    "cardigans, jeans, or ankle boots from the card description when the Extra Style Note asks "
                    "for a different or more revealing style. Pick the most fitting revealing/requested "
                    "top+bottom or full_body dress and matching shoes from the candidates, while keeping the "
                    "character's hair, eyes, eyebrows, skin tone, and physique from the card unless the Extra "
                    "Style Note asks to change them. "
                )
            else:
                style_guidance = (
                    "Match exact garment subtypes for EVERYDAY: pick Pants/Jeans CASPs (NEVER a Skirt or SkirtMiniDenim) when jeans or pants are described, "
                    "and pick flat/ankle Boots CASPs (NEVER Heels, Pumps, or Stilettos) when boots are described. "
                    "Strictly match hair and garment colors to each feature (never pick dyed green/blue/pink hair for natural hair colors, "
                    "and never pick green-striped tops for a cream/white/beige cardigan). "
                )
            system_prompt = (
                "You are a Sims 4 Character Stylist. Pick ONLY exact integer CASP IDs and skin_tone IDs "
                "from the provided lists to match the character card. Never invent IDs. "
                "Return ONLY valid JSON with this schema:\n"
                '{"notes": "short summary", '
                '"skin_tone": 12122, '
                '"skin_tone_val_shift": 0.0, '
                '"physique": "weight,muscle (each -1.0 to 1.0; negative weight=slender, positive=curvy/heavy; positive muscle=fit/athletic)", '
                '"cas_parts_by_slot": {"hair": 123, "eyes": 456, "eyebrows": 789, "top": 111, "bottom": 222, "shoes": 333, ...}, '
                '"outfits_by_category": {"EVERYDAY": {...}, "FORMAL": {...}, "ATHLETIC": {...}, '
                '"SLEEP": {...}, "PARTY": {...}, "SWIMWEAR": {...}, "HOTWEATHER": {...}, "COLDWEATHER": {...}}}\n'
                "ALWAYS pick hair, skin_tone, physique, eyes, eyebrows, shoes, and either top+bottom or full_body (never both). "
                "Populate ALL 8 outfit categories (EVERYDAY, FORMAL, ATHLETIC, SLEEP, PARTY, SWIMWEAR, HOTWEATHER, COLDWEATHER). "
                + style_guidance
                + "Omit glasses and hat unless the character wears them. Copy hair/eyes/eyebrows across categories."
            )
            user_prompt = (
                f"Character: {card.name}\n"
                f"Age/Gender: {card.sidecar.age} / {card.sidecar.gender}\n"
                f"Description: {card.description[:800]}\n"
                f"Personality: {card.personality[:300]}\n"
                f"Tags: {', '.join(card.tags)}\n"
                f"Appearance Tags: {', '.join(card.sidecar.appearance_tags)}\n"
                f"Extra Style Note: {style_prompt.strip() or 'none'}\n\n"
                f"Base-Game Skin Tones (pick one exact ID; skin_tone_val_shift in -0.5..0.5):\n"
                f"{_format_skin_tones_prompt()}\n\n"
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
    if chosen.get("skin_tone") is not None:
        appearance_patch["skin_tone"] = int(chosen["skin_tone"])
    if chosen.get("skin_tone_val_shift") is not None:
        appearance_patch["skin_tone_val_shift"] = float(chosen["skin_tone_val_shift"])

    from .appearance import format_appearance_deterministic

    det_full, det_outfit = format_appearance_deterministic(
        "EVERYDAY",
        chosen.get("cas_parts_by_slot") or {},
        catalog_lookup=allowed_by_id,
        style_note=style_prompt.strip(),
        physique=str(chosen.get("physique") or ""),
    )

    look_path, updated = cards.update_character_look(
        card,
        appearance=appearance_patch or None,
        cas_parts_by_slot=chosen.get("cas_parts_by_slot") or {},
        outfits_by_category=chosen.get("outfits_by_category") or {},
        appearance_summary=det_full,
        outfit_summary=det_outfit,
        style_note=style_prompt.strip(),
        replace=replace,
        preserve_identity=True,
        home=home,
    )

    picked_details = _build_picked_details(
        chosen,
        allowed_by_id,
        live_validated=live_validated,
    )

    return {
        "ok": True,
        "card_id": card.card_id,
        "model_used": model_used,
        "used_llm": used_llm,
        "notes": str(chosen.get("notes") or ""),
        "appearance_summary": det_full,
        "outfit_summary": det_outfit,
        "look_path": str(look_path),
        "summary": cards.summarize_character_look(card, home),
        "picked_details": picked_details,
        "cas_parts_by_slot": updated.get("cas_parts_by_slot") or {},
        "outfits_by_category": updated.get("outfits_by_category") or {},
        "warnings": warnings,
    }
