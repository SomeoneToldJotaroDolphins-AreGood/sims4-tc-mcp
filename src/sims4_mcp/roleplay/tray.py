"""Sims 4 ``Tray/`` household & Sim preset importer.

Reads household bundles from ``The Sims 4/Tray/``:
  - ``*.trayitem``: ``TrayMetadata`` header (type/id + length + protobuf)
  - ``*.householdbinary``: serialized household/Sim appearance blobs
  - ``*.hhi`` / ``*.sgi``: household & Sim Gallery portrait thumbnails
    (embedded JPEG/PNG image chunks — note ``.sgi`` is NOT Silicon Graphics raster!)

Uses the zero-dependency wire codec from ``facial.py`` so Character Cards can
start from real hand-crafted base faces/bodies offline and export directly into
human-editable ``<card_id>.sims4.look.json`` files.
"""

from __future__ import annotations

import base64
import re
import struct
from pathlib import Path
from typing import Any

from .. import config
from . import cards, facial

_JPEG_SIG = b"\xff\xd8\xff"
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_TRAY_STEM_RE = re.compile(r"^(0x[0-9a-fA-F]+!0x[0-9a-fA-F]+)")

# Reverse mappings for canonical BodyType / OutfitCategory names
_BODY_TYPE_TO_SLOT: dict[int, str] = {v: k for k, v in cards.BODY_TYPE_SLOTS.items()}
_OUTFIT_CAT_INT_TO_NAME: dict[int, str] = {
    0: "EVERYDAY",
    1: "FORMAL",
    2: "ATHLETIC",
    3: "SLEEP",
    4: "PARTY",
    5: "BATHING",
    6: "CAREER",
    7: "SITUATION",
    8: "SPECIAL",
    9: "SWIMWEAR",
    10: "HOTWEATHER",
    11: "COLDWEATHER",
}
_AGE_INT_TO_NAME: dict[int, str] = {
    1: "baby",
    2: "toddler",
    4: "child",
    8: "teen",
    16: "young_adult",
    32: "adult",
    64: "elder",
}
_GENDER_INT_TO_NAME: dict[int, str] = {
    0x1000: "male",
    0x2000: "female",
    1: "male",
    2: "female",
}


def _strip_tray_header(raw: bytes) -> tuple[bytes, dict[str, Any]]:
    """Strip common Sims 4 Tray 8-byte ``(uint32 version_or_type, uint32 length)`` header."""
    meta: dict[str, Any] = {"header_stripped": False, "header_word0": None, "header_word1": None}
    if len(raw) >= 8:
        word0, word1 = struct.unpack_from("<II", raw, 0)
        if 0 < word1 <= len(raw) - 8:
            meta["header_stripped"] = True
            meta["header_word0"] = word0
            meta["header_word1"] = word1
            return raw[8:8 + word1], meta
        if word0 in (0, 1, 2, 3, 4) and len(raw) > 8:
            # Some Tray blobs carry a 4-byte version prefix before the protobuf stream.
            try:
                facial.iter_wire_fields(raw[4:])
                meta["header_stripped"] = True
                meta["header_word0"] = word0
                return raw[4:], meta
            except ValueError:
                pass
    return raw, meta


def _safe_utf8(blob: bytes) -> str | None:
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if text and all(ch.isprintable() or ch in "\r\n\t" for ch in text):
        return text
    return None


def _read_u32_list(fields: list[tuple[int, int, bytes | int, bytes]], target_field: int) -> list[int]:
    vals: list[int] = []
    for fno, wtype, val, _raw in fields:
        if fno != target_field:
            continue
        if wtype == facial.WIRE_VARINT and isinstance(val, int):
            vals.append(int(val))
        elif wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            pos = 0
            while pos < len(val):
                item, pos = facial.read_varint(val, pos)
                vals.append(int(item))
    return vals


def _read_fixed64_list(fields: list[tuple[int, int, bytes | int, bytes]], target_field: int) -> list[int]:
    """Decode ``EA.Sims4.IdList.ids`` (packed or unpacked ``fixed64``; varint fallback)."""
    vals: list[int] = []
    for fno, wtype, val, _raw in fields:
        if fno != target_field:
            continue
        if wtype == facial.WIRE_FIXED64 and isinstance(val, int):
            vals.append(int(val))
        elif wtype == facial.WIRE_VARINT and isinstance(val, int):
            vals.append(int(val))
        elif wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            if val and len(val) % 8 == 0:
                import struct as _struct

                vals.extend(int(x) for (x,) in _struct.iter_unpack("<Q", val))
            else:
                pos = 0
                while pos < len(val):
                    item, pos = facial.read_varint(val, pos)
                    vals.append(int(item))
    return vals


def _decode_outfit_list_bytes(raw_outfits: bytes) -> tuple[int, dict[str, dict[str, int]]]:
    """Best-effort pure-Python decode of ``Outfits_pb2.OutfitList`` bytes."""
    if not raw_outfits:
        return 0, {}
    try:
        root_fields = facial.iter_wire_fields(raw_outfits)
    except ValueError:
        return 0, {}

    outfits_by_category: dict[str, dict[str, int]] = {}
    outfit_count = 0
    for fno, wtype, val, _raw in root_fields:
        if fno != 1 or wtype != facial.WIRE_BYTES or not isinstance(val, bytes):
            continue
        try:
            outfit_fields = facial.iter_wire_fields(val)
        except ValueError:
            continue
        outfit_count += 1
        cat_int = 0
        part_ids: list[int] = []
        body_types: list[int] = []
        saw_bt_field_7 = False
        for ofno, owtype, oval, _oraw in outfit_fields:
            if ofno == 2 and owtype == facial.WIRE_VARINT and isinstance(oval, int):
                cat_int = int(oval)
            elif ofno == 5 and owtype == facial.WIRE_BYTES and isinstance(oval, bytes):
                # parts (EA.Sims4.IdList: field 1 repeated fixed64)
                try:
                    pfields = facial.iter_wire_fields(oval)
                    part_ids = _read_fixed64_list(pfields, 1)
                except ValueError:
                    pass
            elif ofno == 7 and owtype == facial.WIRE_BYTES and isinstance(oval, bytes):
                # body_types_list (canonical Outfits_pb2.OutfitData field 7)
                try:
                    bfields = facial.iter_wire_fields(oval)
                    body_types = _read_u32_list(bfields, 1)
                    saw_bt_field_7 = True
                except ValueError:
                    pass
            elif ofno == 11 and not saw_bt_field_7 and owtype == facial.WIRE_BYTES and isinstance(oval, bytes):
                # Legacy fallback when field 7 was absent
                try:
                    bfields = facial.iter_wire_fields(oval)
                    body_types = _read_u32_list(bfields, 1)
                except ValueError:
                    pass
        cat_name = _OUTFIT_CAT_INT_TO_NAME.get(cat_int)
        if cat_name is None or cat_name not in cards.OUTFIT_CATEGORIES:
            continue
        # Keep the first outfit (index 0) per category; never merge Outfit #0 and #1 slots
        if cat_name in outfits_by_category:
            continue
        slots: dict[str, int] = {}
        for pid, bt in zip(part_ids, body_types):
            sname = _BODY_TYPE_TO_SLOT.get(int(bt))
            if sname and int(pid):
                slots[sname] = int(pid)
        if slots:
            outfits_by_category[cat_name] = slots
    return outfit_count, outfits_by_category


def detect_thumbnail_info(path: Path) -> dict[str, Any] | None:
    """Detect embedded JPEG/PNG image bytes inside a ``.sgi`` or ``.hhi`` Tray file."""
    if not path.is_file():
        return None
    try:
        blob = path.read_bytes()
    except OSError:
        return None
    for fmt, sig in (("jpeg", _JPEG_SIG), ("png", _PNG_SIG)):
        idx = blob.find(sig)
        if idx >= 0:
            return {
                "path": str(path),
                "format": fmt,
                "offset": idx,
                "size_bytes": len(blob) - idx,
            }
    return {
        "path": str(path),
        "format": "unknown",
        "offset": 0,
        "size_bytes": len(blob),
    }


def _parse_tray_sim_meta(blob: bytes) -> dict[str, Any]:
    """Decode ``Exchange_pb2.TraySimMetadata`` (3=first_name, 4=last_name, 5=id, 6=gender, 9=age)."""
    out: dict[str, Any] = {}
    try:
        fields = facial.iter_wire_fields(blob)
    except ValueError:
        return out
    for fno, wtype, val, _raw in fields:
        if fno == 3 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            s = _safe_utf8(val)
            if s:
                out["first_name"] = s
        elif fno == 4 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            s = _safe_utf8(val)
            if s:
                out["last_name"] = s
        elif fno == 5 and wtype in (facial.WIRE_VARINT, facial.WIRE_FIXED64) and isinstance(val, int):
            out["sim_id"] = int(val)
        elif fno == 6 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            out["gender"] = _GENDER_INT_TO_NAME.get(int(val), "female")
        elif fno == 9 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            out["age"] = _AGE_INT_TO_NAME.get(int(val), "young_adult")
    return out


def parse_trayitem(path: Path) -> dict[str, Any]:
    """Decode household name, description, creator, and Sim metadata from ``.trayitem``."""
    raw = path.read_bytes()
    payload, header_meta = _strip_tray_header(raw)
    result: dict[str, Any] = {
        "path": str(path),
        "name": "",
        "description": "",
        "creator_name": "",
        "household_id": None,
        "item_type": None,
        "sims": [],
        "header": header_meta,
    }
    try:
        fields = facial.iter_wire_fields(payload)
    except ValueError as exc:
        result["warning"] = f"trayitem parse error: {exc}"
        return result

    for fno, wtype, val, _raw in fields:
        if fno == 1 and wtype in (facial.WIRE_FIXED64, facial.WIRE_VARINT) and isinstance(val, int):
            result["household_id"] = int(val)
        elif fno == 2 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            result["item_type"] = int(val)
        elif fno == 4 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            result["name"] = _safe_utf8(val) or ""
        elif fno == 5 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            result["description"] = _safe_utf8(val) or ""
        elif fno == 7 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            result["creator_name"] = _safe_utf8(val) or ""
        elif fno == 10 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            # SpecificData -> hh_metadata (field 2) -> sim_data (field 2)
            try:
                spec_fields = facial.iter_wire_fields(val)
                for sfno, swtype, sval, _sraw in spec_fields:
                    if sfno == 2 and swtype == facial.WIRE_BYTES and isinstance(sval, bytes):
                        hh_fields = facial.iter_wire_fields(sval)
                        for hfno, hwtype, hval, _hraw in hh_fields:
                            if hfno == 2 and hwtype == facial.WIRE_BYTES and isinstance(hval, bytes):
                                sim_meta = _parse_tray_sim_meta(hval)
                                if sim_meta:
                                    result["sims"].append(sim_meta)
            except ValueError:
                pass
    return result


def _parse_sim_data_message(blob: bytes, *, debug: bool = False) -> dict[str, Any] | None:
    """Decode a ``SimData`` protobuf message into an appearance/preset dict.

    Matches canonical ``FileSerialization_pb2.SimData`` field assignments
    while staying tolerant of extra/patch-shifted fields so decoding never crashes.
    """
    try:
        fields = facial.iter_wire_fields(blob)
    except ValueError:
        return None

    sim: dict[str, Any] = {}
    raw_fields: list[int] = []
    for fno, wtype, val, _raw in fields:
        raw_fields.append(fno)
        if fno == 1 and wtype in (facial.WIRE_FIXED64, facial.WIRE_VARINT) and isinstance(val, int):
            sim["sim_id"] = int(val)
        elif fno == 5 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            s = _safe_utf8(val)
            if s is not None:
                sim["first_name"] = s
        elif fno == 6 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            s = _safe_utf8(val)
            if s is not None:
                sim["last_name"] = s
        elif fno == 7 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            sim["gender"] = _GENDER_INT_TO_NAME.get(int(val), "female")
        elif fno == 8 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            sim["age"] = _AGE_INT_TO_NAME.get(int(val), "young_adult")
        elif fno == 9 and wtype == facial.WIRE_FIXED32 and isinstance(val, int):
            sim["voice_pitch"] = round(float(struct.unpack("<f", struct.pack("<I", val))[0]), 6)
        elif fno == 10 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            sim["skin_tone"] = int(val)
        elif fno == 11 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            sim["voice_actor"] = int(val)
        elif fno == 12 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            s = _safe_utf8(val)
            if s and ("," in s or re.match(r"^-?\d+(\.\d+)?$", s)):
                sim["physique"] = s
        elif fno == 18 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            if val:
                sim["facial_attributes_b64"] = base64.b64encode(val).decode("ascii")
        elif fno == 21 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            if val:
                sim["outfits_b64"] = base64.b64encode(val).decode("ascii")
        elif fno == 28 and wtype == facial.WIRE_BYTES and isinstance(val, bytes):
            if val:
                sim["genetic_data_b64"] = base64.b64encode(val).decode("ascii")
        elif fno == 54 and wtype == facial.WIRE_VARINT and isinstance(val, int):
            sim["voice_effect"] = int(val)
        elif fno == 67 and wtype == facial.WIRE_FIXED32 and isinstance(val, int):
            sim["skin_tone_val_shift"] = round(float(struct.unpack("<f", struct.pack("<I", val))[0]), 6)

    # Require at least first_name/last_name or appearance blob to confirm it's a SimData message
    if not (
        sim.get("first_name")
        or sim.get("last_name")
        or sim.get("facial_attributes_b64")
        or sim.get("outfits_b64")
    ):
        return None

    full_name = f"{sim.get('first_name', '')} {sim.get('last_name', '')}".strip()
    if full_name:
        sim["full_name"] = full_name

    if sim.get("facial_attributes_b64"):
        try:
            sim["facial_sliders"] = facial.decode_facial_attributes(sim["facial_attributes_b64"])
        except ValueError as exc:
            sim["facial_decode_warning"] = str(exc)

    if sim.get("outfits_b64"):
        raw_outfits = base64.b64decode(sim["outfits_b64"].encode("ascii"))
        ocount, by_cat = _decode_outfit_list_bytes(raw_outfits)
        if ocount:
            sim["outfit_count"] = ocount
        if by_cat:
            sim["outfits_by_category"] = by_cat
            if "EVERYDAY" in by_cat:
                sim["cas_parts_by_slot"] = dict(by_cat["EVERYDAY"])
            else:
                first_cat = next(iter(by_cat))
                sim["cas_parts_by_slot"] = dict(by_cat[first_cat])

    if debug:
        sim["raw_field_numbers"] = sorted(set(raw_fields))
    return sim


def _collect_sim_records(payload: bytes, *, depth: int = 0, debug: bool = False) -> list[dict[str, Any]]:
    """Recursively locate ``SimData`` messages inside a ``.householdbinary`` payload."""
    if depth > 4 or not payload:
        return []
    try:
        fields = facial.iter_wire_fields(payload)
    except ValueError:
        return []

    direct = _parse_sim_data_message(payload, debug=debug)
    # Direct hit only makes sense when not at container root with multiple child SimData messages
    found: list[dict[str, Any]] = []
    for _fno, wtype, val, _raw in fields:
        if wtype == facial.WIRE_BYTES and isinstance(val, bytes) and len(val) >= 6:
            nested = _parse_sim_data_message(val, debug=debug)
            if nested is not None and (nested.get("first_name") or nested.get("outfits_b64") or nested.get("facial_attributes_b64")):
                found.append(nested)
            else:
                sub = _collect_sim_records(val, depth=depth + 1, debug=debug)
                if sub:
                    found.extend(sub)
    if found:
        # Deduplicate by (sim_id, full_name) while preserving order
        seen: set[tuple[Any, Any]] = set()
        uniq: list[dict[str, Any]] = []
        for s in found:
            key = (s.get("sim_id"), s.get("full_name"))
            if key not in seen:
                seen.add(key)
                uniq.append(s)
        return uniq
    return [direct] if direct is not None else []


def parse_householdbinary(path: Path, *, debug: bool = False) -> dict[str, Any]:
    """Decode Sims and appearance payloads from a Tray ``.householdbinary`` file."""
    raw = path.read_bytes()
    payload, header_meta = _strip_tray_header(raw)
    sims = _collect_sim_records(payload, debug=debug)
    warnings: list[str] = []
    if not sims:
        warnings.append(
            "No SimData records matched canonical fields in .householdbinary; "
            "use debug=True to inspect raw protobuf structure on this game patch."
        )
    return {
        "path": str(path),
        "header": header_meta,
        "sims": sims,
        "warnings": warnings,
    }


def _resolve_tray_root(tray_dir: Path | str | None = None) -> Path | None:
    if tray_dir is not None:
        p = Path(tray_dir).expanduser()
        return p if p.is_dir() else None
    return config.tray_dir()


def _tray_bundle_key(path: Path) -> str:
    m = _TRAY_STEM_RE.match(path.name)
    return m.group(1).lower() if m else path.stem.lower()


def _collect_bundles(root: Path) -> dict[str, dict[str, Any]]:
    bundles: dict[str, dict[str, Any]] = {}
    for p in sorted(root.iterdir()):
        if not p.is_file():
            continue
        suf = p.suffix.lower()
        if suf not in (".trayitem", ".householdbinary", ".hhi", ".sgi"):
            continue
        key = _tray_bundle_key(p)
        bundle = bundles.setdefault(key, {
            "tray_id": key,
            "trayitem": None,
            "householdbinary": None,
            "hhi": [],
            "sgi": [],
        })
        if suf == ".trayitem":
            bundle["trayitem"] = p
        elif suf == ".householdbinary":
            bundle["householdbinary"] = p
        elif suf == ".hhi":
            bundle["hhi"].append(p)
        elif suf == ".sgi":
            bundle["sgi"].append(p)
    return bundles


def list_tray_households(tray_dir: Path | str | None = None) -> dict[str, Any]:
    """List household/Sim presets discovered in ``The Sims 4/Tray/``."""
    root = _resolve_tray_root(tray_dir)
    if root is None:
        return {
            "ok": False,
            "tray_dir": str(tray_dir) if tray_dir else None,
            "households": [],
            "error": "Tray directory not configured or missing (set SIMS4_TRAY_DIR or SIMS4_USER_DIR)",
        }

    bundles = _collect_bundles(root)
    households: list[dict[str, Any]] = []
    for key, b in sorted(bundles.items()):
        if b["trayitem"] is None and b["householdbinary"] is None and not b["sgi"]:
            continue
        item_meta = parse_trayitem(b["trayitem"]) if b["trayitem"] else {}
        hh_sims = list(item_meta.get("sims") or [])
        if not hh_sims and b["householdbinary"] is not None:
            parsed_hh = parse_householdbinary(b["householdbinary"])
            hh_sims = [
                {
                    "sim_id": s.get("sim_id"),
                    "first_name": s.get("first_name", ""),
                    "last_name": s.get("last_name", ""),
                    "full_name": s.get("full_name", ""),
                    "age": s.get("age", ""),
                    "gender": s.get("gender", ""),
                }
                for s in parsed_hh["sims"]
            ]
        thumbs: list[dict[str, Any]] = []
        for tpath in list(b["sgi"]) + list(b["hhi"]):
            tinfo = detect_thumbnail_info(tpath)
            if tinfo:
                thumbs.append(tinfo)
        households.append({
            "tray_id": key,
            "name": item_meta.get("name") or key,
            "description": item_meta.get("description") or "",
            "creator_name": item_meta.get("creator_name") or "",
            "has_householdbinary": b["householdbinary"] is not None,
            "has_trayitem": b["trayitem"] is not None,
            "sgi_count": len(b["sgi"]),
            "hhi_count": len(b["hhi"]),
            "sim_count": len(hh_sims),
            "sims": hh_sims,
            "thumbnails": thumbs,
            "files": {
                "trayitem": str(b["trayitem"]) if b["trayitem"] else None,
                "householdbinary": str(b["householdbinary"]) if b["householdbinary"] else None,
                "sgi": [str(p) for p in b["sgi"]],
                "hhi": [str(p) for p in b["hhi"]],
            },
        })

    return {
        "ok": True,
        "tray_dir": str(root),
        "count": len(households),
        "households": households,
    }


def _resolve_bundle(tray_id_or_path: str | Path, tray_dir: Path | str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    raw = str(tray_id_or_path).strip()
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        bundles = _collect_bundles(candidate.parent)
        key = _tray_bundle_key(candidate)
        return bundles.get(key), None
    if candidate.is_dir():
        bundles = _collect_bundles(candidate)
        if len(bundles) == 1:
            return next(iter(bundles.values())), None
        return None, f"Multiple or zero tray bundles under {candidate}"

    root = _resolve_tray_root(tray_dir)
    if root is None:
        return None, "Tray directory not configured or missing (set SIMS4_TRAY_DIR or pass a file path)"
    bundles = _collect_bundles(root)
    low = raw.lower()
    if low in bundles:
        return bundles[low], None
    for key, b in bundles.items():
        if key.endswith(low) or low in key:
            return b, None
    return None, f"Tray preset {tray_id_or_path!r} not found under {root}"


def import_tray_preset(
    tray_id_or_path: str | Path,
    *,
    sim_index: int = 0,
    sim_name: str | None = None,
    tray_dir: Path | str | None = None,
    debug: bool = False,
) -> dict[str, Any]:
    """Import a Sim's appearance preset from a Sims 4 ``Tray/`` bundle."""
    bundle, err = _resolve_bundle(tray_id_or_path, tray_dir=tray_dir)
    if bundle is None:
        return {"ok": False, "error": err or "tray_preset_not_found"}

    warnings: list[str] = []
    item_meta = parse_trayitem(bundle["trayitem"]) if bundle["trayitem"] else {}
    if item_meta.get("warning"):
        warnings.append(item_meta["warning"])

    sims: list[dict[str, Any]] = []
    if bundle["householdbinary"] is not None:
        hh_res = parse_householdbinary(bundle["householdbinary"], debug=debug)
        sims = hh_res["sims"]
        warnings.extend(hh_res["warnings"])
    else:
        warnings.append(
            "Bundle has no .householdbinary file; only .trayitem/.sgi metadata is available."
        )
        for m in item_meta.get("sims") or []:
            entry = dict(m)
            entry["full_name"] = f"{entry.get('first_name', '')} {entry.get('last_name', '')}".strip()
            sims.append(entry)

    if not sims:
        return {
            "ok": False,
            "tray_id": bundle["tray_id"],
            "error": "no_sim_found_in_tray_bundle",
            "warnings": warnings,
        }

    selected: dict[str, Any] | None = None
    if sim_name:
        target = sim_name.strip().lower()
        for s in sims:
            fn = str(s.get("full_name") or "").strip().lower()
            if fn == target or target in fn:
                selected = s
                break
        if selected is None:
            return {
                "ok": False,
                "tray_id": bundle["tray_id"],
                "error": f"sim_name {sim_name!r} not found in tray household",
                "available_sims": [s.get("full_name") or "" for s in sims],
            }
    else:
        if not (0 <= sim_index < len(sims)):
            return {
                "ok": False,
                "tray_id": bundle["tray_id"],
                "error": f"sim_index {sim_index} out of range (0..{len(sims) - 1})",
            }
        selected = sims[sim_index]

    thumbs = [detect_thumbnail_info(p) for p in list(bundle["sgi"]) + list(bundle["hhi"])]
    thumbs = [t for t in thumbs if t is not None]

    look_data: dict[str, Any] = {
        "tray_preset_id": bundle["tray_id"],
        "source_name": str(selected.get("full_name") or item_meta.get("name") or bundle["tray_id"]),
    }
    for key in (
        "physique",
        "skin_tone",
        "skin_tone_val_shift",
        "voice_pitch",
        "voice_actor",
        "voice_effect",
        "age",
        "gender",
        "facial_attributes_b64",
        "facial_sliders",
        "outfits_b64",
        "genetic_data_b64",
        "cas_parts_by_slot",
        "outfits_by_category",
        "outfit_count",
    ):
        if key in selected and selected[key] is not None:
            look_data[key] = selected[key]

    if selected.get("sim_id") is not None:
        look_data["source_sim_id"] = int(selected["sim_id"])

    return {
        "ok": True,
        "tray_id": bundle["tray_id"],
        "household_name": item_meta.get("name") or bundle["tray_id"],
        "sim_name": look_data["source_name"],
        "sim_count": len(sims),
        "decoded_fields": sorted(look_data.keys()),
        "thumbnails": thumbs,
        "look": look_data,
        "warnings": warnings,
        **({"raw_field_numbers": selected.get("raw_field_numbers")} if debug and selected.get("raw_field_numbers") else {}),
    }


def apply_tray_preset_to_card(
    tray_id_or_path: str | Path,
    card_id: str,
    *,
    sim_index: int = 0,
    sim_name: str | None = None,
    tray_dir: Path | str | None = None,
    home: Path | str | None = None,
    debug: bool = False,
) -> dict[str, Any]:
    """Import a Tray Sim preset directly into ``<card_id>.sims4.look.json``."""
    try:
        card = cards.find_character_card(card_id, home)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}

    imported = import_tray_preset(
        tray_id_or_path,
        sim_index=sim_index,
        sim_name=sim_name,
        tray_dir=tray_dir,
        debug=debug,
    )
    if not imported.get("ok"):
        return imported

    look_path = cards.save_character_look(
        card.card_id,
        imported["look"],
        home,
        look_file=card.sidecar.look_file,
    )
    return {
        **imported,
        "card_id": card.card_id,
        "look_path": str(look_path),
        "summary": cards.summarize_character_look(card, home),
    }
