"""SillyTavern V2 Character Card (JSON & PNG tEXt/chara) and Persona loaders."""

from __future__ import annotations

import base64
import json
import re
import shutil
import struct
import tomllib
import zlib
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
    outfits: dict[str, dict[str, int | None]] = Field(default_factory=dict)
    facial_sliders: dict[str, Any] = Field(default_factory=dict)
    tray_preset: str | None = None
    home_world: str = ""
    home_neighborhood: str = ""
    home_lot: str = ""
    adapted_format: str = ""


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
    alternate_greetings: list[str] = Field(default_factory=list)
    creator_notes: str = ""
    creator: str = ""
    character_version: str = ""
    extensions: dict[str, Any] = Field(default_factory=dict)
    sidecar: Sims4CardSidecar = Field(default_factory=Sims4CardSidecar)


class PersonaProfile(BaseModel):
    persona_id: str
    name: str
    description: str = ""
    traits: list[str] = Field(default_factory=list)
    sim_id: int | None = None
    gender: str = ""
    age: str = ""
    pronouns: str = ""
    career: str = ""
    aspiration: str = ""
    occult: str = ""
    sync_with_active_sim: bool = False


_STARTER_PERSONA_DESC_PREFIX = "An observant newcomer settling into Willow Creek"

_AGE_DISPLAY_MAP: dict[str, str] = {
    "BABY": "baby",
    "INFANT": "infant",
    "TODDLER": "toddler",
    "CHILD": "child",
    "TEEN": "teen",
    "YOUNGADULT": "young adult",
    "YOUNG_ADULT": "young adult",
    "ADULT": "adult",
    "ELDER": "elder",
}


def format_pronouns_spec(raw_pronouns: Any, gender: str = "") -> tuple[str, str]:
    """Normalize live/config pronouns into ``(short_label, full_spec)``."""
    subj = obj = pdep = pind = refl = ""

    if isinstance(raw_pronouns, dict):
        subj = str(raw_pronouns.get("subjective") or "").strip().lower()
        obj = str(raw_pronouns.get("objective") or "").strip().lower()
        pdep = str(raw_pronouns.get("possessive_dependent") or "").strip().lower()
        pind = str(raw_pronouns.get("possessive_independent") or "").strip().lower()
        refl = str(raw_pronouns.get("reflexive") or "").strip().lower()
        if not (subj and obj):
            label_raw = str(raw_pronouns.get("label") or "").strip()
            if label_raw:
                return format_pronouns_spec(label_raw, gender)
    elif isinstance(raw_pronouns, str):
        text = raw_pronouns.strip()
        if text:
            # Strip trailing parenthetical spec if already formatted
            core = text.split("(", 1)[0].strip()
            sep = ":" if ":" in core else ("/" if "/" in core else "")
            if sep:
                parts = [p.strip().lower() for p in core.split(sep) if p.strip()]
                if len(parts) >= 2:
                    subj, obj = parts[0], parts[1]
                    if len(parts) >= 3:
                        pdep = parts[2]
                    if len(parts) >= 4:
                        pind = parts[3]
                    if len(parts) >= 5:
                        refl = parts[4]
                elif len(parts) == 1:
                    subj = parts[0]
            else:
                return text, text

    if subj and obj:
        if not pdep:
            if subj == "he" and obj == "him":
                pdep, pind, refl = "his", "his", "himself"
            elif subj == "she" and obj == "her":
                pdep, pind, refl = "her", "hers", "herself"
            elif subj == "they" and obj == "them":
                pdep, pind, refl = "their", "theirs", "themselves"
            else:
                pdep = obj
                pind = pind or pdep
                refl = refl or f"{obj}self"
        else:
            pind = pind or pdep
            refl = refl or f"{obj}self"
        short = f"{subj}/{obj}"
        full = f"{short} ({subj}/{obj}/{pdep}/{pind}/{refl})"
        return short, full

    g_up = str(gender or "").strip().upper()
    if g_up == "MALE":
        return "he/him", "he/him (he/him/his/his/himself)"
    if g_up == "FEMALE":
        return "she/her", "she/her (she/her/her/hers/herself)"
    if g_up:
        return "they/them", "they/them (they/them/their/theirs/themselves)"
    return "", ""


def build_persona_from_scene_sim(
    base_persona: PersonaProfile,
    sim_entry: dict[str, Any],
) -> PersonaProfile:
    """Build an effective PersonaProfile synced from a live scene Sim dict."""
    name = str(sim_entry.get("name") or "").strip() or base_persona.name
    raw_sid = sim_entry.get("sim_id")
    sim_id = int(raw_sid) if raw_sid else base_persona.sim_id

    raw_gender = str(sim_entry.get("gender") or "").strip()
    gender = raw_gender.replace("_", " ").lower() if raw_gender else base_persona.gender

    raw_age = str(sim_entry.get("age") or "").strip()
    age = _AGE_DISPLAY_MAP.get(raw_age.upper(), raw_age.replace("_", " ").lower()) if raw_age else base_persona.age

    short_pronouns, full_pronouns = format_pronouns_spec(sim_entry.get("pronouns"), raw_gender)
    if not full_pronouns and base_persona.pronouns:
        short_pronouns, full_pronouns = format_pronouns_spec(base_persona.pronouns, raw_gender)

    has_trait_data = bool(sim_entry.get("trait_names") or sim_entry.get("traits"))
    traits = [str(t).strip() for t in (sim_entry.get("trait_names") or []) if str(t).strip()]
    if not traits and sim_entry.get("traits"):
        try:
            from ..tuning import catalog

            raw_tids = [tid for tid in (sim_entry.get("traits") or []) if isinstance(tid, (int, str))]
            lookup = catalog.lookup_items_by_ids(raw_tids, kind="trait")
            resolved_names: list[str] = []
            for tid in raw_tids:
                try:
                    tid_int = int(tid)
                except (TypeError, ValueError):
                    continue
                hit = lookup.get(tid_int)
                if isinstance(hit, dict):
                    dname = str(hit.get("display_name") or hit.get("name") or "").strip()
                    if dname and dname not in resolved_names:
                        resolved_names.append(dname)
            traits = resolved_names
        except Exception:  # noqa: BLE001
            traits = []
    if not traits and not has_trait_data and base_persona.name.strip().lower() == name.lower():
        traits = list(base_persona.traits)

    career = str(sim_entry.get("career") or "").strip() or base_persona.career
    aspiration = str(sim_entry.get("aspiration") or "").strip() or base_persona.aspiration
    occult = str(sim_entry.get("occult") or "").strip() or base_persona.occult

    # Compose concise 1-sentence identity bio from live Sim attributes
    desc_parts = [p for p in (age, occult.lower() if occult else "", gender) if p]
    identity_phrase = " ".join(desc_parts)
    if identity_phrase and short_pronouns:
        sentence = f"{name} is a {identity_phrase} ({short_pronouns})"
    elif identity_phrase:
        sentence = f"{name} is a {identity_phrase}"
    elif short_pronouns:
        sentence = f"{name} uses {short_pronouns} pronouns"
    else:
        sentence = ""

    extras: list[str] = []
    if traits:
        extras.append(f"with the traits {', '.join(traits)}")
    if career:
        extras.append(f"working as a {career}")
    if sentence and extras:
        auto_bio = f"{sentence} {', '.join(extras)}."
    elif sentence:
        auto_bio = f"{sentence}."
    elif extras:
        auto_bio = f"{name} is {', '.join(extras)}."
    else:
        auto_bio = ""

    base_desc = str(base_persona.description or "").strip()
    is_starter_desc = base_desc.startswith(_STARTER_PERSONA_DESC_PREFIX)
    if base_desc and not is_starter_desc:
        description = f"{auto_bio} {base_desc}".strip() if auto_bio else base_desc
    else:
        description = auto_bio or base_desc

    return PersonaProfile(
        persona_id=base_persona.persona_id,
        name=name,
        description=description,
        traits=traits,
        sim_id=sim_id,
        gender=gender,
        age=age,
        pronouns=full_pronouns,
        career=career,
        aspiration=aspiration,
        occult=occult,
        sync_with_active_sim=True,
    )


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


def read_raw_character_card(path: Path) -> dict[str, Any]:
    """Read raw JSON payload from a V1/V2 ``.json`` or PNG ``tEXt/chara`` character card."""
    suffix = path.suffix.lower()
    if suffix == ".png":
        raw = _extract_png_chara(path.read_bytes())
    else:
        raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Character card payload must be a JSON object: {path}")
    return raw


def update_png_chara_chunk(png_bytes: bytes, card_payload: dict[str, Any]) -> bytes:
    """Replace any ``chara``/``ccv3`` tEXt chunks in a PNG with a fresh V2 ``chara`` chunk."""
    if not png_bytes.startswith(_PNG_SIG):
        raise ValueError("Not a valid PNG file")

    encoded_json = json.dumps(card_payload, ensure_ascii=False).encode("utf-8")
    new_chunk_data = b"chara\x00" + base64.b64encode(encoded_json)
    new_crc = zlib.crc32(b"tEXt" + new_chunk_data) & 0xFFFFFFFF
    new_chunk = (
        struct.pack(">I", len(new_chunk_data))
        + b"tEXt"
        + new_chunk_data
        + struct.pack(">I", new_crc)
    )

    out = bytearray(_PNG_SIG)
    pos = len(_PNG_SIG)
    total = len(png_bytes)
    inserted = False

    while pos + 8 <= total:
        length = struct.unpack_from(">I", png_bytes, pos)[0]
        ctype = png_bytes[pos + 4:pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        chunk_end = data_end + 4
        if chunk_end > total:
            raise ValueError("Truncated PNG chunk while updating chara metadata")
        chunk_data = png_bytes[data_start:data_end]
        raw_chunk = png_bytes[pos:chunk_end]

        if ctype == b"tEXt":
            sep = chunk_data.find(b"\x00")
            if sep > 0:
                keyword = chunk_data[:sep].decode("latin-1").lower()
                if keyword in ("chara", "ccv3"):
                    pos = chunk_end
                    continue
        if ctype == b"IEND":
            out.extend(new_chunk)
            inserted = True
            out.extend(raw_chunk)
            break

        out.extend(raw_chunk)
        pos = chunk_end

    if not inserted:
        raise ValueError("PNG file is missing required IEND chunk")
    return bytes(out)


def character_card_to_v2_dict(
    card: CharacterCard,
    existing_raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize a ``CharacterCard`` into spec-compliant ``chara_card_v2`` JSON dict."""
    base_data: dict[str, Any] = {}
    if isinstance(existing_raw, dict):
        raw_inner = existing_raw.get("data")
        if isinstance(raw_inner, dict):
            base_data = dict(raw_inner)

    merged_ext: dict[str, Any] = {}
    if isinstance(base_data.get("extensions"), dict):
        merged_ext.update(base_data["extensions"])
    if card.extensions:
        merged_ext.update(card.extensions)

    data: dict[str, Any] = {
        **base_data,
        "name": card.name,
        "description": card.description,
        "personality": card.personality,
        "scenario": card.scenario,
        "first_mes": card.first_mes,
        "mes_example": card.mes_example,
        "creator_notes": card.creator_notes,
        "system_prompt": card.system_prompt,
        "post_history_instructions": card.post_history_instructions,
        "alternate_greetings": list(card.alternate_greetings),
        "tags": list(card.tags),
        "creator": card.creator,
        "character_version": card.character_version,
        "extensions": merged_ext,
    }
    if card.character_book is not None:
        data["character_book"] = card.character_book
    else:
        data.pop("character_book", None)

    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": data,
    }


def write_character_card(
    card: CharacterCard,
    path: Path,
    *,
    existing_raw: dict[str, Any] | None = None,
) -> Path:
    """Write a ``CharacterCard`` back to a V2 ``.json`` or PNG ``tEXt/chara`` file atomically."""
    payload = character_card_to_v2_dict(card, existing_raw=existing_raw)
    suffix = path.suffix.lower()
    tmp_path = path.with_name(f".{path.name}.tmp")
    if suffix == ".png":
        updated = update_png_chara_chunk(path.read_bytes(), payload)
        tmp_path.write_bytes(updated)
    else:
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(path)
    return path


def _toml_fmt_key(key: str) -> str:
    if key and all(ch.isalnum() or ch in ("_", "-") for ch in key):
        return key
    return json.dumps(key)


def _toml_fmt_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_fmt_value(item) for item in val) + "]"
    if isinstance(val, dict):
        pairs = [f"{_toml_fmt_key(str(k))} = {_toml_fmt_value(v)}" for k, v in val.items() if v is not None]
        return "{ " + ", ".join(pairs) + " }"
    return json.dumps("" if val is None else str(val), ensure_ascii=False)


def _dump_sidecar_toml(sidecar: Sims4CardSidecar) -> str:
    raw = sidecar.model_dump(exclude_none=True)
    scalar_lines: list[str] = []
    table_sections: list[str] = []

    for key, val in raw.items():
        if isinstance(val, dict):
            if not val:
                continue
            if all(not isinstance(v, dict) for v in val.values()):
                section = [f"[{_toml_fmt_key(key)}]"]
                for sub_k, sub_v in val.items():
                    if sub_v is not None:
                        section.append(f"{_toml_fmt_key(str(sub_k))} = {_toml_fmt_value(sub_v)}")
                table_sections.append("\n".join(section))
            else:
                nested_parts: list[str] = []
                for sub_k, sub_v in val.items():
                    if isinstance(sub_v, dict):
                        if not sub_v:
                            continue
                        sub_lines = [f"[{_toml_fmt_key(key)}.{_toml_fmt_key(str(sub_k))}]"]
                        for leaf_k, leaf_v in sub_v.items():
                            if leaf_v is not None:
                                sub_lines.append(f"{_toml_fmt_key(str(leaf_k))} = {_toml_fmt_value(leaf_v)}")
                        nested_parts.append("\n".join(sub_lines))
                    elif sub_v is not None:
                        nested_parts.append(f"{_toml_fmt_key(str(sub_k))} = {_toml_fmt_value(sub_v)}")
                if nested_parts:
                    table_sections.append("\n\n".join(nested_parts))
        else:
            scalar_lines.append(f"{_toml_fmt_key(key)} = {_toml_fmt_value(val)}")

    blocks = ["\n".join(scalar_lines)] if scalar_lines else []
    blocks.extend(table_sections)
    content = "\n\n".join(b for b in blocks if b).rstrip() + "\n"
    tomllib.loads(content)
    return content


def save_card_sidecar(
    card_id: str,
    sidecar: Sims4CardSidecar,
    home: Path | str | None = None,
) -> Path:
    """Persist ``Sims4CardSidecar`` as ``.sims4.json`` (if it exists) or ``.sims4.toml``."""
    root = resolve_home(home) / "characters"
    root.mkdir(parents=True, exist_ok=True)
    json_path = root / f"{card_id}.sims4.json"
    toml_path = root / f"{card_id}.sims4.toml"
    if json_path.is_file():
        json_path.write_text(
            json.dumps(sidecar.model_dump(exclude_none=True), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return json_path
    content = _dump_sidecar_toml(sidecar)
    toml_path.write_text(content, encoding="utf-8")
    return toml_path


def _originals_dir(home: Path | str | None = None) -> Path:
    return resolve_home(home) / "characters" / ".originals"


def backup_character_card(
    card_path: Path,
    home: Path | str | None = None,
) -> Path:
    """Preserve the untouched original card (and sidecar if present) once under ``.originals/``."""
    orig_dir = _originals_dir(home)
    orig_dir.mkdir(parents=True, exist_ok=True)
    stem = card_path.stem
    dest = orig_dir / card_path.name
    if not dest.exists():
        shutil.copy2(card_path, dest)
    for ext in (".sims4.toml", ".sims4.json"):
        sidecar_src = card_path.with_name(f"{stem}{ext}")
        sidecar_dest = orig_dir / f"{stem}{ext}"
        if sidecar_src.is_file() and not sidecar_dest.exists():
            shutil.copy2(sidecar_src, sidecar_dest)
    return dest


def has_card_backup(card_id: str, home: Path | str | None = None) -> bool:
    """Return True if an original backup exists for ``card_id``."""
    orig_dir = _originals_dir(home)
    if not orig_dir.is_dir():
        return False
    return any((orig_dir / f"{card_id}{ext}").is_file() for ext in (".json", ".png"))


def restore_character_card(
    card_id: str,
    home: Path | str | None = None,
) -> dict[str, Any]:
    """Restore a Character Card (and sidecar if backed up) from ``characters/.originals/``."""
    chars_dir = resolve_home(home) / "characters"
    orig_dir = _originals_dir(home)
    backup_card: Path | None = None
    for ext in (".json", ".png"):
        cand = orig_dir / f"{card_id}{ext}"
        if cand.is_file():
            backup_card = cand
            break
    if backup_card is None:
        return {"ok": False, "error": f"No original backup found for card {card_id!r}"}

    dest_card = chars_dir / backup_card.name
    chars_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_card, dest_card)
    restored_sidecar = ""
    for ext in (".sims4.toml", ".sims4.json"):
        b_sidecar = orig_dir / f"{card_id}{ext}"
        if b_sidecar.is_file():
            d_sidecar = chars_dir / f"{card_id}{ext}"
            shutil.copy2(b_sidecar, d_sidecar)
            restored_sidecar = str(d_sidecar)
    restored_card = load_character_card(dest_card)
    return {
        "ok": True,
        "card_id": restored_card.card_id,
        "name": restored_card.name,
        "card_path": str(dest_card),
        "sidecar_path": restored_sidecar,
        "backup_path": str(backup_card),
    }


def load_character_card(path: Path) -> CharacterCard:
    """Load a SillyTavern V1/V2 JSON or PNG Character Card (+ optional .sims4 sidecar)."""
    raw = read_raw_character_card(path)
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    sidecar = _load_sidecar(path)
    alt_raw = data.get("alternate_greetings")
    alt_greetings = [str(g) for g in alt_raw if g is not None] if isinstance(alt_raw, list) else []
    ext_raw = data.get("extensions")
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
        alternate_greetings=alt_greetings,
        creator_notes=str(data.get("creator_notes") or ""),
        creator=str(data.get("creator") or ""),
        character_version=str(data.get("character_version") or ""),
        extensions=dict(ext_raw) if isinstance(ext_raw, dict) else {},
        sidecar=sidecar,
    )


def _is_sidecar_or_look_file(name: str) -> bool:
    low = name.lower()
    return low.endswith((".sims4.json", ".sims4.toml", ".sims4.look.json"))


def find_character_card_path(card_id: str, home: Path | str | None = None) -> Path:
    if _is_sidecar_or_look_file(card_id) or _is_sidecar_or_look_file(f"{card_id}.json"):
        raise FileNotFoundError(f"Character card {card_id!r} cannot be a sidecar/look file")
    root = resolve_home(home) / "characters"
    for ext in (".json", ".png"):
        candidate = root / f"{card_id}{ext}"
        if candidate.is_file() and not _is_sidecar_or_look_file(candidate.name):
            return candidate
    for p in list_character_paths(home):
        try:
            card = load_character_card(p)
        except (ValueError, KeyError, OSError, json.JSONDecodeError, tomllib.TOMLDecodeError):
            continue
        if card.card_id.lower() == card_id.lower() or card.name.lower() == card_id.lower():
            return p
    raise FileNotFoundError(f"Character card {card_id!r} not found under {root}")


def find_character_card(card_id: str, home: Path | str | None = None) -> CharacterCard:
    return load_character_card(find_character_card_path(card_id, home))


def list_character_paths(home: Path | str | None = None) -> list[Path]:
    root = resolve_home(home) / "characters"
    if not root.is_dir():
        return []
    paths: list[Path] = []
    for p in sorted(root.iterdir()):
        if _is_sidecar_or_look_file(p.name):
            continue
        if p.suffix.lower() in (".json", ".png") and p.is_file():
            paths.append(p)
    return paths


def list_characters(home: Path | str | None = None) -> list[CharacterCard]:
    out: list[CharacterCard] = []
    for p in list_character_paths(home):
        try:
            out.append(load_character_card(p))
        except (ValueError, KeyError, OSError, json.JSONDecodeError, tomllib.TOMLDecodeError):
            continue
    return out


def _sanitize_card_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "")).strip("_") or "character"


def import_character_card_file(
    source_path: Path | str,
    home: Path | str | None = None,
    *,
    card_id: str | None = None,
    overwrite: bool = False,
) -> tuple[CharacterCard, Path]:
    """Validate and copy a SillyTavern PNG or JSON Character Card into ``<home>/characters/``."""
    src = Path(source_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Character card file not found: {src}")

    low_name = src.name.lower()
    if low_name.endswith((".sims4.json", ".sims4.toml", ".sims4.look.json")):
        raise ValueError(f"Sidecar/look file cannot be imported as a character card: {src.name}")

    suffix = src.suffix.lower()
    if suffix not in (".png", ".json"):
        raise ValueError(f"Unsupported character card format {suffix!r} (expected .png or .json)")

    if suffix == ".json":
        raw_obj = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(raw_obj, dict):
            raise ValueError("Character card JSON must contain a top-level object")

    # Validate before copying (checks JSON structure or PNG tEXt chara/ccv3 chunk)
    parsed = load_character_card(src)

    raw_stem = card_id if card_id else (src.stem or parsed.name)
    base_stem = _sanitize_card_id(raw_stem)

    dest_dir = resolve_home(home) / "characters"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{base_stem}{suffix}"

    if dest.exists() and dest.resolve() == src:
        return load_character_card(dest), dest

    if dest.exists() and not overwrite:
        idx = 2
        while True:
            candidate = dest_dir / f"{base_stem}_{idx}{suffix}"
            if not candidate.exists():
                dest = candidate
                break
            idx += 1

    shutil.copy2(src, dest)

    dest_stem = dest.stem
    for extra_ext in (".sims4.toml", ".sims4.json", ".sims4.look.json"):
        extra_src = src.with_name(f"{src.stem}{extra_ext}")
        if extra_src.is_file():
            extra_dest = dest_dir / f"{dest_stem}{extra_ext}"
            if overwrite or not extra_dest.exists():
                shutil.copy2(extra_src, extra_dest)

    return load_character_card(dest), dest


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


OUTFIT_CATEGORIES: tuple[str, ...] = (
    "EVERYDAY",
    "FORMAL",
    "ATHLETIC",
    "SLEEP",
    "PARTY",
    "SWIMWEAR",
    "HOTWEATHER",
    "COLDWEATHER",
)

BODY_TYPE_SLOTS: dict[str, int] = {
    "hat": 1,
    "hair": 2,
    "head": 3,
    "teeth": 4,
    "full_body": 5,
    "top": 6,
    "bottom": 7,
    "shoes": 8,
    "earrings": 10,
    "glasses": 11,
    "necklace": 12,
    "gloves": 13,
    "wrist_left": 14,
    "wrist_right": 15,
    "facial_hair": 28,
    "lipstick": 29,
    "eyeshadow": 30,
    "eyeliner": 31,
    "blush": 32,
    "facepaint": 33,
    "eyebrows": 34,
    "eyes": 35,
    "socks": 36,
    "tights": 42,
}

SLOT_ALIASES: dict[str, str] = {
    "upper_body": "top",
    "lower_body": "bottom",
    "eyecolor": "eyes",
    "lips_tick": "lipstick",
    "makeup": "lipstick",
    "brows": "eyebrows",
    "beard": "facial_hair",
    "fullbody": "full_body",
}

_DEFAULT_RESOLVE_SLOTS: tuple[str, ...] = (
    "hat", "hair", "full_body", "top", "bottom", "shoes", "eyes",
)
_BODY_TYPE_SLOTS: dict[str, int] = {k: BODY_TYPE_SLOTS[k] for k in _DEFAULT_RESOLVE_SLOTS}


def normalize_slot_name(raw: str) -> str:
    norm = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return SLOT_ALIASES.get(norm, norm)


def normalize_outfit_category(raw: str) -> str:
    norm = str(raw or "").strip().upper().replace("-", "").replace("_", "").replace(" ", "")
    for cat in OUTFIT_CATEGORIES:
        if cat.replace("_", "") == norm:
            return cat
    return str(raw or "").strip().upper()


def _normalize_part_spec(val: Any) -> int | None:
    """Return CASP int ID, ``None`` to clear/remove a slot, or raise ValueError."""
    if val is None:
        return None
    if isinstance(val, dict):
        if val.get("remove"):
            return None
        raw_id = val.get("id")
        if raw_id is None or raw_id == 0:
            return None
        if isinstance(raw_id, str) and raw_id.strip().lower().startswith("0x"):
            return int(raw_id.strip(), 16)
        return int(raw_id)
    if isinstance(val, str):
        text = val.strip().lower()
        if not text or text in ("none", "remove", "clear", "0"):
            return None
        return int(text, 16) if text.startswith("0x") else int(text)
    ival = int(val)
    return None if ival == 0 else ival


def _normalize_slot_map(raw_slots: dict[str, Any] | None) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for k, v in (raw_slots or {}).items():
        slot = normalize_slot_name(k)
        if not slot:
            continue
        out[slot] = _normalize_part_spec(v)
    return out


def _normalize_outfits_map(raw_outfits: dict[str, Any] | None) -> dict[str, dict[str, int | None]]:
    out: dict[str, dict[str, int | None]] = {}
    for cat_key, slot_map in (raw_outfits or {}).items():
        if not isinstance(slot_map, dict):
            continue
        cat = normalize_outfit_category(cat_key)
        if cat not in OUTFIT_CATEGORIES:
            continue
        norm_slots = _normalize_slot_map(slot_map)
        if norm_slots:
            out[cat] = norm_slots
    return out


def _has_meaningful_look_data(data: dict[str, Any] | None) -> bool:
    if not isinstance(data, dict) or not data:
        return False
    for bkey in ("outfits_b64", "facial_attributes_b64", "genetic_data_b64", "physique"):
        if data.get(bkey):
            return True
    if data.get("skin_tone") is not None:
        return True
    if isinstance(data.get("cas_parts_by_slot"), dict) and bool(data["cas_parts_by_slot"]):
        return True
    if isinstance(data.get("outfits_by_category"), dict) and bool(data["outfits_by_category"]):
        return True
    sliders = data.get("facial_sliders")
    if isinstance(sliders, dict) and (
        sliders.get("sculpts") or sliders.get("face_modifiers") or sliders.get("body_modifiers")
    ):
        return True
    return False


def summarize_character_look(
    card: CharacterCard,
    home: Path | str | None = None,
) -> dict[str, Any]:
    path = character_look_path(card.card_id, home, look_file=card.sidecar.look_file)
    data = load_character_look(card, home)
    if data is None:
        sidecar_cats = [
            normalize_outfit_category(c) for c in (card.sidecar.outfits or {}).keys()
            if normalize_outfit_category(c) in OUTFIT_CATEGORIES
        ]
        return {
            "has_saved_look": False,
            "source_name": "",
            "outfit_count": len(sidecar_cats),
            "outfit_categories": sidecar_cats,
            "slots": list(card.sidecar.cas_parts.keys()),
            "has_facial_sliders": bool(card.sidecar.facial_sliders),
            "tray_preset_id": card.sidecar.tray_preset or "",
            "path": str(path),
        }
    slots_map = data.get("cas_parts_by_slot")
    slot_keys = list(slots_map.keys()) if isinstance(slots_map, dict) else []
    for k in card.sidecar.cas_parts:
        nk = normalize_slot_name(k)
        if nk not in slot_keys:
            slot_keys.append(nk)
    outfits_map = data.get("outfits_by_category")
    cats = list(outfits_map.keys()) if isinstance(outfits_map, dict) else []
    for k in card.sidecar.outfits:
        nc = normalize_outfit_category(k)
        if nc in OUTFIT_CATEGORIES and nc not in cats:
            cats.append(nc)
    sliders = data.get("facial_sliders")
    has_sliders = bool(
        (isinstance(sliders, dict) and (sliders.get("sculpts") or sliders.get("face_modifiers") or sliders.get("body_modifiers")))
        or card.sidecar.facial_sliders
    )
    return {
        "has_saved_look": _has_meaningful_look_data(data),
        "source_name": str(data.get("source_name") or ""),
        "outfit_count": int(data.get("outfit_count") or len(cats) or 0),
        "outfit_categories": cats,
        "slots": slot_keys,
        "has_facial_sliders": has_sliders,
        "has_outfits_blob": bool(data.get("outfits_b64")),
        "has_facial_blob": bool(data.get("facial_attributes_b64")),
        "tray_preset_id": str(data.get("tray_preset_id") or card.sidecar.tray_preset or ""),
        "appearance_summary": str(data.get("appearance_summary") or ""),
        "outfit_summary": str(data.get("outfit_summary") or ""),
        "style_note": str(data.get("style_note") or ""),
        "path": str(path),
    }


def describe_card_look_for_ai(
    card: CharacterCard,
    home: Path | str | None = None,
    *,
    include_blobs: bool = False,
) -> dict[str, Any]:
    """Return a token-efficient snapshot of a Card + editable look file for AI CAS editing."""
    path = character_look_path(card.card_id, home, look_file=card.sidecar.look_file)
    data = load_character_look(card, home) or {}
    editable_fields = {}
    for field in ("physique", "skin_tone", "skin_tone_val_shift", "voice_pitch", "voice_actor", "voice_effect", "age", "gender", "source_name", "tray_preset_id"):
        if field in data and data[field] is not None:
            editable_fields[field] = data[field]
    out: dict[str, Any] = {
        "ok": True,
        "card_id": card.card_id,
        "name": card.name,
        "description": card.description,
        "personality": card.personality,
        "tags": list(card.tags),
        "age": card.sidecar.age,
        "gender": card.sidecar.gender,
        "appearance_tags": list(card.sidecar.appearance_tags),
        "trait_hints": list(card.sidecar.trait_hints),
        "sidecar_cas_parts": dict(card.sidecar.cas_parts),
        "sidecar_outfits": dict(card.sidecar.outfits),
        "look_path": str(path),
        "summary": summarize_character_look(card, home),
        "appearance": editable_fields,
        "cas_parts_by_slot": dict(data.get("cas_parts_by_slot") or {}),
        "outfits_by_category": dict(data.get("outfits_by_category") or {}),
        "facial_sliders": dict(data.get("facial_sliders") or {}),
        "appearance_summary": str(data.get("appearance_summary") or ""),
        "outfit_summary": str(data.get("outfit_summary") or ""),
        "style_note": str(data.get("style_note") or ""),
        "supported_outfit_categories": list(OUTFIT_CATEGORIES),
        "supported_body_type_slots": dict(BODY_TYPE_SLOTS),
    }
    if include_blobs:
        for bkey in ("outfits_b64", "facial_attributes_b64", "genetic_data_b64"):
            if data.get(bkey):
                out[bkey] = data[bkey]
    return out


def update_character_look(
    card: CharacterCard,
    *,
    appearance: dict[str, Any] | None = None,
    cas_parts_by_slot: dict[str, Any] | None = None,
    outfits_by_category: dict[str, Any] | None = None,
    facial_sliders: dict[str, Any] | None = None,
    appearance_summary: str | None = None,
    outfit_summary: str | None = None,
    style_note: str | None = None,
    replace: bool = False,
    preserve_identity: bool = False,
    home: Path | str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Merge (or replace) human-editable CAS look fields into ``<card_id>.sims4.look.json``."""
    from . import facial

    _identity_keys = (
        "facial_attributes_b64",
        "facial_sliders",
        "genetic_data_b64",
        "voice_pitch",
        "voice_actor",
        "voice_effect",
        "tray_preset_id",
        "source_sim_id",
        "source_name",
        "outfit_count",
    )
    loaded = load_character_look(card, home) or {}
    if replace:
        current = (
            {k: loaded[k] for k in _identity_keys if k in loaded}
            if preserve_identity
            else {}
        )
    else:
        current = dict(loaded)

    if appearance:
        for key, val in appearance.items():
            if val is None:
                current.pop(key, None)
            else:
                current[key] = val

    existing_by_cat = _normalize_outfits_map(current.get("outfits_by_category"))
    existing_everyday = _normalize_slot_map(current.get("cas_parts_by_slot"))

    if cas_parts_by_slot is not None:
        patch_slots = _normalize_slot_map(cas_parts_by_slot)
        if replace:
            existing_everyday = {k: v for k, v in patch_slots.items() if v is not None}
        else:
            for slot, pid in patch_slots.items():
                if pid is None:
                    existing_everyday.pop(slot, None)
                else:
                    existing_everyday[slot] = pid
        if "full_body" in patch_slots and patch_slots["full_body"] is not None:
            existing_everyday.pop("top", None)
            existing_everyday.pop("bottom", None)
        elif ("top" in patch_slots and patch_slots["top"] is not None) or ("bottom" in patch_slots and patch_slots["bottom"] is not None):
            existing_everyday.pop("full_body", None)
        # Keep EVERYDAY in outfits_by_category synchronized
        if existing_everyday:
            existing_by_cat["EVERYDAY"] = dict(existing_everyday)
        else:
            existing_by_cat.pop("EVERYDAY", None)

    if outfits_by_category is not None:
        patch_outfits = _normalize_outfits_map(outfits_by_category)
        if replace:
            existing_by_cat = {}
        for cat, slot_patch in patch_outfits.items():
            cat_slots = {} if replace else dict(existing_by_cat.get(cat) or {})
            for slot, pid in slot_patch.items():
                if pid is None:
                    cat_slots.pop(slot, None)
                else:
                    cat_slots[slot] = pid
            if "full_body" in slot_patch and slot_patch["full_body"] is not None:
                cat_slots.pop("top", None)
                cat_slots.pop("bottom", None)
            elif ("top" in slot_patch and slot_patch["top"] is not None) or ("bottom" in slot_patch and slot_patch["bottom"] is not None):
                cat_slots.pop("full_body", None)
            if cat_slots:
                existing_by_cat[cat] = cat_slots
            else:
                existing_by_cat.pop(cat, None)
        if "EVERYDAY" in patch_outfits:
            existing_everyday = dict(existing_by_cat.get("EVERYDAY") or {})

    if existing_everyday:
        current["cas_parts_by_slot"] = existing_everyday
    elif cas_parts_by_slot is not None or (outfits_by_category is not None and "EVERYDAY" in _normalize_outfits_map(outfits_by_category)):
        current.pop("cas_parts_by_slot", None)

    if existing_by_cat:
        current["outfits_by_category"] = existing_by_cat
        current["outfit_count"] = max(int(current.get("outfit_count") or 0), len(existing_by_cat))
    elif outfits_by_category is not None or cas_parts_by_slot is not None:
        current.pop("outfits_by_category", None)

    if facial_sliders is not None:
        base_sliders = current.get("facial_sliders")
        if base_sliders is None and current.get("facial_attributes_b64"):
            try:
                base_sliders = facial.decode_facial_attributes(current["facial_attributes_b64"])
            except ValueError:
                base_sliders = {}
        merged_sliders = facial.merge_facial_sliders(base_sliders, facial_sliders, replace=replace)
        current["facial_sliders"] = merged_sliders
        # Keep facial_attributes_b64 synced if binary blob already existed or caller passed sliders
        try:
            encoded = facial.encode_facial_attributes(merged_sliders)
            if encoded:
                current["facial_attributes_b64"] = base64.b64encode(encoded).decode("ascii")
        except (ValueError, TypeError):
            pass

    if appearance_summary is not None:
        if appearance_summary.strip():
            current["appearance_summary"] = appearance_summary.strip()
        else:
            current.pop("appearance_summary", None)
    if outfit_summary is not None:
        if outfit_summary.strip():
            current["outfit_summary"] = outfit_summary.strip()
        else:
            current.pop("outfit_summary", None)
    if style_note is not None:
        if style_note.strip():
            current["style_note"] = style_note.strip()
        else:
            current.pop("style_note", None)

    path = save_character_look(
        card.card_id,
        current,
        home,
        look_file=card.sidecar.look_file,
    )
    return path, current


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
        gender=str(data.get("gender") or ""),
        age=str(data.get("age") or ""),
        pronouns=str(data.get("pronouns") or ""),
        career=str(data.get("career") or ""),
        aspiration=str(data.get("aspiration") or ""),
        occult=str(data.get("occult") or ""),
        sync_with_active_sim=bool(data.get("sync_with_active_sim", False)),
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
    out: list[PersonaProfile] = []
    for p in sorted(root.iterdir()):
        if not (p.is_file() and p.suffix.lower() in (".toml", ".json")):
            continue
        try:
            out.append(load_persona(p))
        except (ValueError, KeyError, OSError, json.JSONDecodeError, tomllib.TOMLDecodeError):
            continue
    return out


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

    # Merge facial sliders from saved look + sidecar overrides
    merged_sliders: dict[str, Any] = {}
    if saved_look and isinstance(saved_look.get("facial_sliders"), dict):
        merged_sliders = dict(saved_look["facial_sliders"])
    if card.sidecar.facial_sliders:
        from . import facial

        merged_sliders = facial.merge_facial_sliders(merged_sliders, card.sidecar.facial_sliders)
    if merged_sliders:
        appearance["facial_sliders"] = merged_sliders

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
    cas_parts_by_slot: dict[str, Any] = {}

    # Seed from saved look editable EVERYDAY slots, then sidecar pins override
    if saved_look and isinstance(saved_look.get("cas_parts_by_slot"), dict):
        for raw_slot, raw_val in saved_look["cas_parts_by_slot"].items():
            slot = normalize_slot_name(raw_slot)
            pid = _normalize_part_spec(raw_val)
            if pid is None:
                continue
            cas_parts_by_slot[slot] = {
                "id": pid,
                "hex_id": f"0x{pid:016X}",
                "name": f"look_{slot}",
                "display_name": f"Look {slot}",
            }

    for raw_slot, part_id in (card.sidecar.cas_parts or {}).items():
        slot_name = normalize_slot_name(raw_slot)
        pid = _normalize_part_spec(part_id)
        if pid is None:
            cas_parts_by_slot.pop(slot_name, None)
            continue
        cas_parts_by_slot[slot_name] = {
            "id": pid,
            "hex_id": f"0x{pid:016X}",
            "name": f"pinned_{slot_name}",
            "display_name": f"Pinned {slot_name}",
        }

    # Multi-outfit overrides: saved_look.outfits_by_category + sidecar.outfits
    outfits_by_category: dict[str, dict[str, Any]] = {}
    if saved_look and isinstance(saved_look.get("outfits_by_category"), dict):
        for cat, smap in _normalize_outfits_map(saved_look["outfits_by_category"]).items():
            outfits_by_category[cat] = dict(smap)
    if card.sidecar.outfits:
        for cat, smap in _normalize_outfits_map(card.sidecar.outfits).items():
            merged_cat = dict(outfits_by_category.get(cat) or {})
            merged_cat.update(smap)
            outfits_by_category[cat] = merged_cat
    # Ensure sidecar.cas_parts pins always win over saved_look.outfits_by_category["EVERYDAY"]
    if card.sidecar.cas_parts and "EVERYDAY" in outfits_by_category:
        for raw_slot, part_id in card.sidecar.cas_parts.items():
            slot_name = normalize_slot_name(raw_slot)
            outfits_by_category["EVERYDAY"][slot_name] = _normalize_part_spec(part_id)

    if not has_full_outfits and not outfits_by_category:
        wants_full_body = any(
            kw in appearance_query.lower()
            for kw in ("dress", "gown", "suit", "jumpsuit", "full_body", "robe")
        )
        slots_to_resolve = dict(_BODY_TYPE_SLOTS)
        if not wants_full_body:
            slots_to_resolve.pop("full_body", None)
        # Also resolve extended slots explicitly mentioned in appearance_tags
        low_tags = appearance_query.lower()
        for ext_slot, ext_bt in BODY_TYPE_SLOTS.items():
            if ext_slot not in slots_to_resolve and ext_slot in low_tags:
                slots_to_resolve[ext_slot] = ext_bt

        has_real_casp = catalog.real_casp_count() > 0
        for slot_name, body_type in slots_to_resolve.items():
            if slot_name in cas_parts_by_slot:
                continue
            slot_terms = [t for t in card.sidecar.appearance_tags if slot_name in t.lower()]
            q = " ".join(slot_terms) if slot_terms else f"{slot_name} {appearance_query}".strip()
            res = catalog.search_catalog(
                q,
                kind="casp",
                body_type=body_type,
                age_gender=ag_mask,
                exclude_seed=has_real_casp,
                limit=1,
            )
            if not res["results"]:
                res = catalog.search_catalog(
                    slot_name,
                    kind="casp",
                    body_type=body_type,
                    exclude_seed=has_real_casp,
                    limit=1,
                )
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
        "outfits_by_category": outfits_by_category,
        "facial_sliders": merged_sliders,
        "warnings": warnings,
    }
