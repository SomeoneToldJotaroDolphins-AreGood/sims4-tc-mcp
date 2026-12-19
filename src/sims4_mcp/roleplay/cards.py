"""SillyTavern V2 Character Card (JSON & PNG tEXt/chara) and Persona loaders."""

from __future__ import annotations

import base64
import json
import struct
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .config import resolve_home

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


class Sims4CardSidecar(BaseModel):
    sim_id: int | None = None
    age: str = "young_adult"
    gender: str = "female"
    appearance_tags: list[str] = Field(default_factory=list)
    trait_hints: list[str] = Field(default_factory=list)
    voice: str = "default"
    walkstyle: str = "default"
    allowed_adapters: list[str] = Field(default_factory=list)
    look_file: str | None = None
    reuse_existing: bool = True
    skin_tone: int | None = None
    skin_tone_val_shift: float | None = None
    physique: str | None = None
    cas_parts: dict[str, int] = Field(default_factory=dict)


class CharacterCard(BaseModel):
    card_id: str
    name: str
    description: str = ""
    personality: str = ""
    scenario: str = ""
    first_mes: str = ""
    mes_example: str = ""
    system_prompt: str = ""
    post_history_instructions: str = ""
    tags: list[str] = Field(default_factory=list)
    character_book: dict[str, Any] | None = None
    sidecar: Sims4CardSidecar = Field(default_factory=Sims4CardSidecar)


class PersonaProfile(BaseModel):
    persona_id: str
    name: str
    description: str = ""
    traits: list[str] = Field(default_factory=list)
    sim_id: int | None = None


def _extract_png_chara(blob: bytes) -> dict[str, Any]:
    if not blob.startswith(_PNG_SIG):
        raise ValueError("Not a valid PNG file")
    pos = len(_PNG_SIG)
    total = len(blob)
    while pos + 8 <= total:
        length = struct.unpack_from(">I", blob, pos)[0]
        ctype = blob[pos + 4:pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > total:
            break
        chunk_data = blob[data_start:data_end]
        if ctype == b"tEXt":
            sep = chunk_data.find(b"\x00")
            if sep > 0:
                keyword = chunk_data[:sep].decode("latin-1").lower()
                if keyword in ("chara", "ccv3"):
                    raw_b64 = chunk_data[sep + 1:]
                    decoded = base64.b64decode(raw_b64).decode("utf-8")
                    return json.loads(decoded)
        elif ctype == b"IEND":
            break
        pos = data_end + 4
    raise ValueError("PNG does not contain a 'chara' tEXt chunk")


def _load_sidecar(card_path: Path) -> Sims4CardSidecar:
    stem = card_path.stem
    toml_sidecar = card_path.with_name(f"{stem}.sims4.toml")
    if toml_sidecar.is_file():
        return Sims4CardSidecar.model_validate(
            tomllib.loads(toml_sidecar.read_text(encoding="utf-8"))
        )
    json_sidecar = card_path.with_name(f"{stem}.sims4.json")
    if json_sidecar.is_file():
        return Sims4CardSidecar.model_validate(
            json.loads(json_sidecar.read_text(encoding="utf-8"))
        )
    return Sims4CardSidecar()


def load_character_card(path: Path) -> CharacterCard:
    """Load a SillyTavern V1/V2 JSON or PNG Character Card (+ optional .sims4 sidecar)."""
    suffix = path.suffix.lower()
    if suffix == ".png":
        raw = _extract_png_chara(path.read_bytes())
    else:
        raw = json.loads(path.read_text(encoding="utf-8"))

    data = raw.get("data", raw) if isinstance(raw, dict) else {}
    sidecar = _load_sidecar(path)
    return CharacterCard(
        card_id=path.stem,
        name=str(data.get("name") or path.stem),
        description=str(data.get("description") or ""),
        personality=str(data.get("personality") or ""),
        scenario=str(data.get("scenario") or ""),
        first_mes=str(data.get("first_mes") or ""),
        mes_example=str(data.get("mes_example") or ""),
        system_prompt=str(data.get("system_prompt") or ""),
        post_history_instructions=str(data.get("post_history_instructions") or ""),
        tags=[str(t) for t in (data.get("tags") or [])],
        character_book=data.get("character_book") if isinstance(data.get("character_book"), dict) else None,
        sidecar=sidecar,
    )


def find_character_card(card_id: str, home: Path | str | None = None) -> CharacterCard:
    root = resolve_home(home) / "characters"
    for ext in (".json", ".png"):
        candidate = root / f"{card_id}{ext}"
        if candidate.is_file():
            return load_character_card(candidate)
    # Match by card name case-insensitively
    for p in list_character_paths(home):
        card = load_character_card(p)
        if card.card_id.lower() == card_id.lower() or card.name.lower() == card_id.lower():
            return card
    raise FileNotFoundError(f"Character card {card_id!r} not found under {root}")


def list_character_paths(home: Path | str | None = None) -> list[Path]:
    root = resolve_home(home) / "characters"
    if not root.is_dir():
        return []
    paths: list[Path] = []
    for p in sorted(root.iterdir()):
        if p.name.endswith(".sims4.json") or p.name.endswith(".sims4.toml"):
            continue
        if p.suffix.lower() in (".json", ".png") and p.is_file():
            paths.append(p)
    return paths


def list_characters(home: Path | str | None = None) -> list[CharacterCard]:
    return [load_character_card(p) for p in list_character_paths(home)]


def character_look_path(
    card_id: str,
    home: Path | str | None = None,
    *,
    look_file: str | None = None,
) -> Path:
    root = resolve_home(home) / "characters"
    if look_file:
        lf = Path(look_file)
        return lf if lf.is_absolute() else root / lf
    return root / f"{card_id}.sims4.look.json"


def load_character_look(
    card: CharacterCard,
    home: Path | str | None = None,
) -> dict[str, Any] | None:
    path = character_look_path(card.card_id, home, look_file=card.sidecar.look_file)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_character_look(
    card_id: str,
    look_data: dict[str, Any],
    home: Path | str | None = None,
    *,
    look_file: str | None = None,
) -> Path:
    path = character_look_path(card_id, home, look_file=look_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(look_data, indent=2), encoding="utf-8")
    return path


def summarize_character_look(
    card: CharacterCard,
    home: Path | str | None = None,
) -> dict[str, Any]:
    path = character_look_path(card.card_id, home, look_file=card.sidecar.look_file)
    data = load_character_look(card, home)
    if data is None:
        return {
            "has_saved_look": False,
            "source_name": "",
            "outfit_count": 0,
            "slots": list(card.sidecar.cas_parts.keys()),
            "path": str(path),
        }
    slots_map = data.get("cas_parts_by_slot")
    slot_keys = list(slots_map.keys()) if isinstance(slots_map, dict) else []
    for k in card.sidecar.cas_parts:
        if k not in slot_keys:
            slot_keys.append(k)
    return {
        "has_saved_look": True,
        "source_name": str(data.get("source_name") or ""),
        "outfit_count": int(data.get("outfit_count") or 0),
        "slots": slot_keys,
        "path": str(path),
    }


def load_persona(path: Path) -> PersonaProfile:
    if path.suffix.lower() == ".toml":
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
    return PersonaProfile(
        persona_id=path.stem,
        name=str(data.get("name") or path.stem),
        description=str(data.get("description") or ""),
        traits=[str(t) for t in (data.get("traits") or [])],
        sim_id=data.get("sim_id"),
    )


def find_persona(persona_id: str, home: Path | str | None = None) -> PersonaProfile:
    root = resolve_home(home) / "personas"
    for ext in (".toml", ".json"):
        candidate = root / f"{persona_id}{ext}"
        if candidate.is_file():
            return load_persona(candidate)
    raise FileNotFoundError(f"Persona {persona_id!r} not found under {root}")


def list_personas(home: Path | str | None = None) -> list[PersonaProfile]:
    root = resolve_home(home) / "personas"
    if not root.is_dir():
        return []
    return [
        load_persona(p)
        for p in sorted(root.iterdir())
        if p.is_file() and p.suffix.lower() in (".toml", ".json")
    ]


_BODY_TYPE_SLOTS: dict[str, int] = {
    "hat": 1,
    "hair": 2,
    "full_body": 5,
    "top": 6,
    "bottom": 7,
    "shoes": 8,
    "eyes": 35,
}


def _age_gender_mask(age: str, gender: str) -> int:
    age_bits = {
        "toddler": 0x0002,
        "child": 0x0004,
        "teen": 0x0008,
        "young_adult": 0x0010,
        "adult": 0x0020,
        "elder": 0x0040,
    }.get(age.lower(), 0x0010)
    gender_bits = 0x1000 if gender.lower() == "male" else 0x2000
    return gender_bits | age_bits


def build_cas_blueprint(
    card: CharacterCard,
    *,
    mode: str = "spawn",
    target_sim_id: int | None = None,
    spawn_on_lot: bool = True,
    home: Path | str | None = None,
    force_new: bool = False,
) -> dict[str, Any]:
    """Resolve a Character Card into saved look, pinned CAS parts, and Trait/CASP IDs."""
    from ..tuning import catalog

    catalog.seed_builtin_fallback_catalog()
    warnings: list[str] = []

    saved_look = load_character_look(card, home)
    appearance: dict[str, Any] = dict(saved_look) if saved_look is not None else {}
    if card.sidecar.skin_tone is not None:
        appearance["skin_tone"] = int(card.sidecar.skin_tone)
    if card.sidecar.skin_tone_val_shift is not None:
        appearance["skin_tone_val_shift"] = float(card.sidecar.skin_tone_val_shift)
    if card.sidecar.physique is not None:
        appearance["physique"] = str(card.sidecar.physique)

    has_full_outfits = bool(saved_look and saved_look.get("outfits_b64"))

    traits: list[dict[str, Any]] = []
    trait_queries = list(card.sidecar.trait_hints) or list(card.tags[:3])
    for hint in trait_queries[:3]:
        res = catalog.search_catalog(hint, kind="trait", limit=1)
        if res["results"]:
            hit = res["results"][0]
            traits.append({"id": hit["id"], "name": hit["name"], "display_name": hit["display_name"]})
        else:
            warnings.append(f"No catalog trait matched {hint!r}")

    ag_mask = _age_gender_mask(card.sidecar.age, card.sidecar.gender)
    appearance_query = " ".join(card.sidecar.appearance_tags + card.tags)
    cas_parts_by_slot: dict[str, dict[str, Any]] = {}

    for slot_name, part_id in (card.sidecar.cas_parts or {}).items():
        pid = int(part_id or 0)
        if not pid:
            continue
        cas_parts_by_slot[slot_name] = {
            "id": pid,
            "hex_id": f"0x{pid:016X}",
            "name": f"pinned_{slot_name}",
            "display_name": f"Pinned {slot_name}",
        }

    if not has_full_outfits:
        wants_full_body = any(
            kw in appearance_query.lower()
            for kw in ("dress", "gown", "suit", "jumpsuit", "full_body", "robe")
        )
        slots_to_resolve = dict(_BODY_TYPE_SLOTS)
        if not wants_full_body:
            slots_to_resolve.pop("full_body", None)

        for slot_name, body_type in slots_to_resolve.items():
            if slot_name in cas_parts_by_slot:
                continue
            slot_terms = [t for t in card.sidecar.appearance_tags if slot_name in t.lower()]
            q = " ".join(slot_terms) if slot_terms else f"{slot_name} {appearance_query}".strip()
            res = catalog.search_catalog(q, kind="casp", body_type=body_type, age_gender=ag_mask, limit=1)
            if not res["results"]:
                res = catalog.search_catalog(slot_name, kind="casp", body_type=body_type, limit=1)
            if res["results"]:
                hit = res["results"][0]
                cas_parts_by_slot[slot_name] = {
                    "id": hit["id"],
                    "hex_id": hit["hex_id"],
                    "name": hit["name"],
                    "display_name": hit["display_name"],
                }
            else:
                warnings.append(f"No catalog CASP matched slot {slot_name!r}")

    if "full_body" in cas_parts_by_slot:
        cas_parts_by_slot.pop("top", None)
        cas_parts_by_slot.pop("bottom", None)

    parts = card.name.strip().split(None, 1)
    first_name = parts[0] if parts else card.card_id
    last_name = parts[1] if len(parts) > 1 else "Sim"

    return {
        "card_id": card.card_id,
        "mode": mode,
        "target_sim_id": target_sim_id or card.sidecar.sim_id,
        "spawn_on_lot": spawn_on_lot,
        "reuse_existing": bool(card.sidecar.reuse_existing and not force_new),
        "has_saved_look": bool(saved_look is not None),
        "appearance": appearance,
        "first_name": first_name,
        "last_name": last_name,
        "full_name": card.name,
        "age": card.sidecar.age,
        "gender": card.sidecar.gender,
        "voice": card.sidecar.voice,
        "walkstyle": card.sidecar.walkstyle,
        "traits": traits,
        "cas_parts_by_slot": cas_parts_by_slot,
        "warnings": warnings,
    }
