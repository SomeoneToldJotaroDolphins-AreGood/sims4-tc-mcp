"""Pure-Python protobuf wire codec for ``BlobSimFacialCustomizationData``.

Inside the live Sims 4 game, ``bridge_mod/sims4_st/state_mutator.py`` uses
the game's compiled ``protocolbuffers.PersistenceBlobs_pb2`` directly.
This host-side helper lets AI/CLI tools inspect, edit, and round-trip
``facial_attributes_b64`` inside ``<card_id>.sims4.look.json`` without
requiring EA's proprietary ``.proto`` files or extra pip dependencies.

Canonical field layout of ``BlobSimFacialCustomizationData``:
  - field 1: ``repeated uint64 sculpts`` (packed or unpacked varint)
  - field 2: ``repeated Modifier face_modifiers`` (``key=1`` uint64, ``amount=2`` float32)
  - field 3: ``repeated Modifier body_modifiers`` (``key=1`` uint64, ``amount=2`` float32)

Unknown protobuf fields are preserved verbatim in ``unknown_fields_b64`` so
editing a subset of sliders never drops patch-specific data.
"""

from __future__ import annotations

import base64
import struct
from typing import Any

WIRE_VARINT = 0
WIRE_FIXED64 = 1
WIRE_BYTES = 2
WIRE_FIXED32 = 5

_FIELD_SCULPTS = 1
_FIELD_FACE_MODIFIERS = 2
_FIELD_BODY_MODIFIERS = 3


def encode_varint(value: int) -> bytes:
    """Encode an unsigned integer as protobuf base-128 varint."""
    val = int(value) & 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while val >= 0x80:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.append(val)
    return bytes(out)


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode a protobuf varint starting at ``pos`` -> ``(value, new_pos)``."""
    result = 0
    shift = 0
    length = len(buf)
    while pos < length:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def iter_wire_fields(buf: bytes) -> list[tuple[int, int, bytes | int, bytes]]:
    """Parse raw protobuf wire bytes into ``(field_no, wire_type, value, raw_chunk)``."""
    pos = 0
    length = len(buf)
    out: list[tuple[int, int, bytes | int, bytes]] = []
    while pos < length:
        start = pos
        tag, pos = read_varint(buf, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if field_no <= 0:
            raise ValueError(f"invalid protobuf field number {field_no}")
        if wire_type == WIRE_VARINT:
            val, pos = read_varint(buf, pos)
            out.append((field_no, wire_type, val, buf[start:pos]))
        elif wire_type == WIRE_FIXED64:
            if pos + 8 > length:
                raise ValueError("truncated fixed64")
            val = struct.unpack_from("<Q", buf, pos)[0]
            pos += 8
            out.append((field_no, wire_type, val, buf[start:pos]))
        elif wire_type == WIRE_BYTES:
            size, pos = read_varint(buf, pos)
            if pos + size > length:
                raise ValueError("truncated length-delimited field")
            val = buf[pos:pos + size]
            pos += size
            out.append((field_no, wire_type, val, buf[start:pos]))
        elif wire_type == WIRE_FIXED32:
            if pos + 4 > length:
                raise ValueError("truncated fixed32")
            val = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
            out.append((field_no, wire_type, val, buf[start:pos]))
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")
    return out


def encode_tag(field_no: int, wire_type: int) -> bytes:
    return encode_varint((field_no << 3) | wire_type)


def encode_varint_field(field_no: int, value: int) -> bytes:
    return encode_tag(field_no, WIRE_VARINT) + encode_varint(value)


def encode_fixed64_field(field_no: int, value: int) -> bytes:
    return encode_tag(field_no, WIRE_FIXED64) + struct.pack("<Q", int(value) & 0xFFFFFFFFFFFFFFFF)


def encode_float_field(field_no: int, value: float) -> bytes:
    return encode_tag(field_no, WIRE_FIXED32) + struct.pack("<f", float(value))


def encode_bytes_field(field_no: int, payload: bytes) -> bytes:
    return encode_tag(field_no, WIRE_BYTES) + encode_varint(len(payload)) + payload


def encode_string_field(field_no: int, text: str) -> bytes:
    return encode_bytes_field(field_no, text.encode("utf-8"))


def _parse_int_key(raw_key: Any) -> int:
    if isinstance(raw_key, str):
        text = raw_key.strip()
        return int(text, 16) if text.lower().startswith("0x") else int(text)
    return int(raw_key)


def _coerce_bytes(raw_or_b64: bytes | bytearray | str | None) -> bytes:
    if not raw_or_b64:
        return b""
    if isinstance(raw_or_b64, (bytes, bytearray)):
        return bytes(raw_or_b64)
    return base64.b64decode(str(raw_or_b64).encode("ascii"))


def _decode_modifier(blob: bytes) -> dict[str, Any] | None:
    key = None
    amount = 0.0
    for fno, wtype, val, _raw in iter_wire_fields(blob):
        if fno == 1:
            if wtype == WIRE_VARINT and isinstance(val, int):
                key = val
            elif wtype == WIRE_FIXED64 and isinstance(val, int):
                key = val
        elif fno == 2:
            if wtype == WIRE_FIXED32 and isinstance(val, int):
                amount = float(struct.unpack("<f", struct.pack("<I", val))[0])
            elif wtype == WIRE_FIXED64 and isinstance(val, int):
                amount = float(struct.unpack("<d", struct.pack("<Q", val))[0])
    if key is None:
        return None
    return {
        "key": int(key),
        "hex_key": f"0x{int(key):016X}",
        "amount": round(float(amount), 6),
    }


def _encode_modifier(entry: dict[str, Any]) -> bytes | None:
    raw_k = entry.get("key") if entry.get("key") is not None else entry.get("hex_key")
    if raw_k is None:
        return None
    key = _parse_int_key(raw_k)
    amount = float(entry.get("amount") or 0.0)
    return encode_varint_field(1, key) + encode_float_field(2, amount)


def decode_facial_attributes(raw_or_b64: bytes | bytearray | str | None) -> dict[str, Any]:
    """Decode ``BlobSimFacialCustomizationData`` bytes/base64 into editable slider JSON."""
    blob = _coerce_bytes(raw_or_b64)
    sculpts: list[int] = []
    face_modifiers: list[dict[str, Any]] = []
    body_modifiers: list[dict[str, Any]] = []
    unknown = bytearray()

    if not blob:
        return {
            "sculpts": sculpts,
            "face_modifiers": face_modifiers,
            "body_modifiers": body_modifiers,
        }

    for fno, wtype, val, raw_chunk in iter_wire_fields(blob):
        if fno == _FIELD_SCULPTS:
            if wtype == WIRE_VARINT and isinstance(val, int):
                sculpts.append(int(val))
            elif wtype == WIRE_BYTES and isinstance(val, bytes):
                sub_pos = 0
                while sub_pos < len(val):
                    item, sub_pos = read_varint(val, sub_pos)
                    sculpts.append(int(item))
            elif wtype == WIRE_FIXED64 and isinstance(val, int):
                sculpts.append(int(val))
            else:
                unknown.extend(raw_chunk)
        elif fno == _FIELD_FACE_MODIFIERS and wtype == WIRE_BYTES and isinstance(val, bytes):
            mod = _decode_modifier(val)
            if mod is not None:
                face_modifiers.append(mod)
        elif fno == _FIELD_BODY_MODIFIERS and wtype == WIRE_BYTES and isinstance(val, bytes):
            mod = _decode_modifier(val)
            if mod is not None:
                body_modifiers.append(mod)
        else:
            unknown.extend(raw_chunk)

    result: dict[str, Any] = {
        "sculpts": sculpts,
        "face_modifiers": face_modifiers,
        "body_modifiers": body_modifiers,
    }
    if unknown:
        result["unknown_fields_b64"] = base64.b64encode(bytes(unknown)).decode("ascii")
    return result


def encode_facial_attributes(sliders: dict[str, Any]) -> bytes:
    """Encode an editable ``facial_sliders`` dict back into protobuf bytes."""
    out = bytearray()
    for sculpt in sliders.get("sculpts") or []:
        out.extend(encode_varint_field(_FIELD_SCULPTS, _parse_int_key(sculpt)))
    for mod in sliders.get("face_modifiers") or []:
        if not isinstance(mod, dict):
            continue
        if mod.get("amount") is None:
            continue
        enc = _encode_modifier(mod)
        if enc is not None:
            out.extend(encode_bytes_field(_FIELD_FACE_MODIFIERS, enc))
    for mod in sliders.get("body_modifiers") or []:
        if not isinstance(mod, dict):
            continue
        if mod.get("amount") is None:
            continue
        enc = _encode_modifier(mod)
        if enc is not None:
            out.extend(encode_bytes_field(_FIELD_BODY_MODIFIERS, enc))
    unknown_b64 = sliders.get("unknown_fields_b64")
    if unknown_b64:
        out.extend(_coerce_bytes(unknown_b64))
    return bytes(out)


def _merge_modifier_list(
    existing: list[dict[str, Any]],
    patch: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_key: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for item in existing:
        if not isinstance(item, dict):
            continue
        raw_k = item.get("key") if item.get("key") is not None else item.get("hex_key")
        if raw_k is None:
            continue
        k = _parse_int_key(raw_k)
        if k not in by_key:
            order.append(k)
        by_key[k] = {
            "key": k,
            "hex_key": f"0x{k:016X}",
            "amount": round(float(item.get("amount") or 0.0), 6),
        }
    for item in patch:
        if not isinstance(item, dict):
            continue
        raw_k = item.get("key") if item.get("key") is not None else item.get("hex_key")
        if raw_k is None:
            continue
        k = _parse_int_key(raw_k)
        if item.get("amount") is None:
            by_key.pop(k, None)
            continue
        if k not in by_key:
            order.append(k)
        by_key[k] = {
            "key": k,
            "hex_key": f"0x{k:016X}",
            "amount": round(float(item["amount"]), 6),
        }
    return [by_key[k] for k in order if k in by_key]


def merge_facial_sliders(
    base_sliders: dict[str, Any] | None,
    patch: dict[str, Any] | None,
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """Merge editable ``facial_sliders`` patches cleanly onto an existing slider dict."""
    base = dict(base_sliders or {})
    if not patch:
        return {
            "sculpts": [_parse_int_key(s) for s in (base.get("sculpts") or [])],
            "face_modifiers": _merge_modifier_list([], list(base.get("face_modifiers") or [])),
            "body_modifiers": _merge_modifier_list([], list(base.get("body_modifiers") or [])),
            **({"unknown_fields_b64": base["unknown_fields_b64"]} if base.get("unknown_fields_b64") else {}),
        }

    if replace or patch.get("replace"):
        sculpts = [_parse_int_key(s) for s in (patch.get("sculpts") or [])]
        face_mods = _merge_modifier_list([], list(patch.get("face_modifiers") or []))
        body_mods = _merge_modifier_list([], list(patch.get("body_modifiers") or []))
        unknown_b64 = patch.get("unknown_fields_b64") or base.get("unknown_fields_b64")
    else:
        if "sculpts" in patch and patch["sculpts"] is not None:
            sculpts = [_parse_int_key(s) for s in patch["sculpts"]]
        else:
            sculpts = [_parse_int_key(s) for s in (base.get("sculpts") or [])]
        face_mods = _merge_modifier_list(
            list(base.get("face_modifiers") or []),
            list(patch.get("face_modifiers") or []) if "face_modifiers" in patch else [],
        )
        body_mods = _merge_modifier_list(
            list(base.get("body_modifiers") or []),
            list(patch.get("body_modifiers") or []) if "body_modifiers" in patch else [],
        )
        unknown_b64 = patch.get("unknown_fields_b64") or base.get("unknown_fields_b64")

    merged: dict[str, Any] = {
        "sculpts": sculpts,
        "face_modifiers": face_mods,
        "body_modifiers": body_mods,
    }
    if unknown_b64:
        merged["unknown_fields_b64"] = str(unknown_b64)
    return merged


def merge_facial_attributes_bytes(
    base_raw_or_b64: bytes | bytearray | str | None,
    patch: dict[str, Any],
    *,
    replace: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Decode base bytes/b64, apply slider patch, and return ``(new_bytes, merged_sliders)``."""
    base_sliders = decode_facial_attributes(base_raw_or_b64)
    merged = merge_facial_sliders(base_sliders, patch, replace=replace)
    return encode_facial_attributes(merged), merged
