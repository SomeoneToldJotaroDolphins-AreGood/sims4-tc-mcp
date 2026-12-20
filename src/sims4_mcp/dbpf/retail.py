"""Retail Sims 4 DBPF 2.1 (index v7.3) & STBL v5 codec.

Handles real Sims 4 game/mod `.package` files:
- DBPF 2.1 header (96 bytes), index v3/v7.3 (u32 flags + constant fields +
  32-byte records with u64 instance, offset, size|compressed_bit,
  size_decompressed, u16 compression, u16 committed)
- Decompression: uncompressed (0x0000), zlib (0x5A42), Sims 4 internal
  RefPack (0xFFFF), and deleted entry skipping (0xFFE0)
- Retail STBL v5 (`STBL` + u16 version=5 + u8 compressed + u64 count +
  2s reserved + u32 str_len + inline [u32 key, u8 flags, u16 len, utf8])
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from ..models import TGI

MAGIC_DBPF = b"DBPF"
HEADER_SIZE = 96

COMPRESSION_UNCOMPRESSED = 0x0000
COMPRESSION_ZLIB = 0x5A42
COMPRESSION_DELETED = 0xFFE0
COMPRESSION_INTERNAL = 0xFFFF

_ZLIB_THRESHOLD = 128

_STBL_MAGIC = b"STBL"
_STBL_VERSION = 5
_STBL_HEADER = struct.Struct("<4sHBQ2sI")
_STBL_ENTRY = struct.Struct("<IBH")


class RetailPackageError(Exception):
    """Malformed retail DBPF or STBL payload."""


@dataclass(frozen=True)
class RetailIndexEntry:
    tgi: TGI
    position: int
    size: int
    size_decompressed: int
    compression: int
    committed: int


@dataclass
class RetailResource:
    type: int
    group: int
    instance: int
    data: bytes

    @property
    def tgi(self) -> TGI:
        return TGI(type=self.type, group=self.group, instance=self.instance)


def decompress_payload(data: bytes, compression: int, expected: int) -> bytes:
    """Decompress one DBPF resource payload."""
    if compression == COMPRESSION_UNCOMPRESSED:
        return data
    if compression == COMPRESSION_ZLIB:
        try:
            return zlib.decompress(data)
        except zlib.error as exc:
            raise RetailPackageError(f"zlib decompression failed: {exc}") from exc
    if compression == COMPRESSION_INTERNAL:
        return _decompress_internal(data)
    raise RetailPackageError(f"unsupported compression type 0x{compression:04X}")


def _decompress_internal(data: bytes) -> bytes:
    """Sims 4 RefPack-family internal decompression (0xFFFF)."""
    src_len = len(data)
    if src_len < 5:
        raise RetailPackageError("compressed entry is truncated")
    flags = data[0]
    if data[1] != 0xFB:
        raise RetailPackageError(f"invalid RefPack magic 0x{data[1]:02X}")
    size_bytes = 4 if (flags & 0x80) else 3
    ip = 2
    if flags & 0x01:
        ip += size_bytes
    if ip + size_bytes > src_len:
        raise RetailPackageError("compressed entry is truncated")
    size = int.from_bytes(data[ip:ip + size_bytes], "big")
    ip += size_bytes

    out = bytearray(size)
    op = 0
    while True:
        if ip >= src_len:
            raise RetailPackageError("compressed stream ended before 0xFC stop")
        control = data[ip]
        ip += 1
        if control <= 0x7F:
            if ip + 1 > src_len:
                raise RetailPackageError("compressed stream truncated")
            literal = control & 0x03
            length = ((control & 0x1C) >> 2) + 3
            offset = ((control & 0x60) << 3) + data[ip] + 1
            ip += 1
            ip, op = _copy_literals(data, ip, out, op, literal)
            op = _copy_back(out, op, length, offset)
        elif control <= 0xBF:
            if ip + 2 > src_len:
                raise RetailPackageError("compressed stream truncated")
            first = data[ip]
            literal = (first & 0xC0) >> 6
            length = (control & 0x3F) + 4
            offset = ((first & 0x3F) << 8) + data[ip + 1] + 1
            ip += 2
            ip, op = _copy_literals(data, ip, out, op, literal)
            op = _copy_back(out, op, length, offset)
        elif control <= 0xDF:
            if ip + 3 > src_len:
                raise RetailPackageError("compressed stream truncated")
            literal = control & 0x03
            length = ((control & 0x0C) << 6) + data[ip + 2] + 5
            offset = ((control & 0x10) << 12) + (data[ip] << 8) + data[ip + 1] + 1
            ip += 3
            ip, op = _copy_literals(data, ip, out, op, literal)
            op = _copy_back(out, op, length, offset)
        elif control <= 0xFB:
            length = ((control & 0x1F) << 2) + 4
            ip, op = _copy_literals(data, ip, out, op, length)
        else:
            literal = control & 0x03
            if literal:
                ip, op = _copy_literals(data, ip, out, op, literal)
            break
    if op != size:
        raise RetailPackageError(f"decompressed {op} bytes, header said {size}")
    return bytes(out)


def _copy_literals(src: bytes, ip: int, out: bytearray, op: int, count: int) -> tuple[int, int]:
    if count:
        if ip + count > len(src) or op + count > len(out):
            raise RetailPackageError("literal run overruns buffer")
        out[op:op + count] = src[ip:ip + count]
    return ip + count, op + count


def _copy_back(out: bytearray, op: int, length: int, offset: int) -> int:
    if offset <= 0 or offset > op or op + length > len(out):
        raise RetailPackageError("back-reference out of range")
    start = op - offset
    if offset >= length:
        out[op:op + length] = out[start:start + length]
    else:
        chunk = out[start:op]
        out[op:op + length] = (chunk * ((length // offset) + 1))[:length]
    return op + length


def read_retail_index(path: str | Path) -> list[RetailIndexEntry]:
    """Read the DBPF 2.1 index v7.3 table without reading all payloads."""
    p = Path(path)
    with p.open("rb") as fh:
        header = fh.read(HEADER_SIZE)
        if len(header) < HEADER_SIZE or header[:4] != MAGIC_DBPF:
            raise RetailPackageError(f"{p}: not a valid DBPF package")
        major, minor = struct.unpack_from("<II", header, 4)
        if (major, minor) != (2, 1):
            raise RetailPackageError(f"{p}: unsupported DBPF version {major}.{minor}")
        entry_count, index_low = struct.unpack_from("<II", header, 36)
        index_size = struct.unpack_from("<I", header, 44)[0]
        index_pos = struct.unpack_from("<Q", header, 64)[0] or index_low
        if entry_count == 0:
            return []
        if index_pos <= 0:
            raise RetailPackageError(f"{p}: invalid index position")
        fh.seek(index_pos)
        chunk = fh.read(max(index_size, entry_count * 36 + 64))

    if len(chunk) < 4:
        raise RetailPackageError(f"{p}: truncated index")
    flags = struct.unpack_from("<I", chunk, 0)[0]
    pos = 4
    c_type = c_group = c_inst = None
    try:
        if flags & 0b1:
            c_type = struct.unpack_from("<I", chunk, pos)[0]
            pos += 4
        if flags & 0b10:
            c_group = struct.unpack_from("<I", chunk, pos)[0]
            pos += 4
        if flags & 0b100:
            c_inst = struct.unpack_from("<I", chunk, pos)[0]
            pos += 4

        entries: list[RetailIndexEntry] = []
        for _ in range(entry_count):
            rtype = c_type
            if rtype is None:
                rtype = struct.unpack_from("<I", chunk, pos)[0]
                pos += 4
            group = c_group
            if group is None:
                group = struct.unpack_from("<I", chunk, pos)[0]
                pos += 4
            inst_hi = c_inst
            if inst_hi is None:
                inst_hi = struct.unpack_from("<I", chunk, pos)[0]
                pos += 4
            inst_lo, data_pos, size_flags = struct.unpack_from("<III", chunk, pos)
            pos += 12
            size = size_flags & 0x7FFFFFFF
            compressed = bool(size_flags >> 31)
            size_decompressed = struct.unpack_from("<I", chunk, pos)[0]
            pos += 4
            compression = COMPRESSION_UNCOMPRESSED
            committed = 1
            if compressed:
                compression, committed = struct.unpack_from("<HH", chunk, pos)
                pos += 4
            entries.append(
                RetailIndexEntry(
                    tgi=TGI(type=rtype, group=group, instance=(inst_hi << 32) | inst_lo),
                    position=data_pos,
                    size=size,
                    size_decompressed=size_decompressed or size,
                    compression=compression,
                    committed=committed,
                )
            )
    except struct.error as exc:
        raise RetailPackageError(f"{p}: index record truncated") from exc
    return entries


def read_retail_package(path: str | Path) -> list[RetailResource]:
    """Read and decompress all active resources from a retail DBPF 2.1 package."""
    p = Path(path)
    entries = read_retail_index(p)
    resources: list[RetailResource] = []
    with p.open("rb") as fh:
        for e in entries:
            if e.compression == COMPRESSION_DELETED:
                continue
            fh.seek(e.position)
            stored = fh.read(e.size)
            data = decompress_payload(stored, e.compression, e.size_decompressed)
            resources.append(
                RetailResource(type=e.tgi.type, group=e.tgi.group, instance=e.tgi.instance, data=data)
            )
    return resources


def build_retail_package(resources: list[RetailResource]) -> bytes:
    """Serialize resources into a retail Sims 4 DBPF 2.1 (index v7.3) package."""
    if not resources:
        raise RetailPackageError("Cannot build an empty package")
    ordered = sorted(resources, key=lambda r: (r.type, r.group, r.instance))

    body = bytearray()
    records: list[tuple[int, int, int, int, int, int, int]] = []
    cursor = HEADER_SIZE
    for res in ordered:
        raw = res.data
        comp = COMPRESSION_UNCOMPRESSED
        stored = raw
        if len(raw) >= _ZLIB_THRESHOLD:
            z = zlib.compress(raw, 6)
            if len(z) < len(raw):
                stored = z
                comp = COMPRESSION_ZLIB
        records.append((res.type, res.group, res.instance, cursor, len(stored), len(raw), comp))
        body += stored
        cursor += len(stored)

    index_pos = HEADER_SIZE + len(body)
    index = bytearray(4)  # flags = 0 (no constant TGI fields; matches standard TS4 v7.3 layout)
    for rtype, group, instance, pos, stored_sz, raw_sz, comp in records:
        index += struct.pack("<IIIII", rtype, group, (instance >> 32) & 0xFFFFFFFF, instance & 0xFFFFFFFF, pos)
        # DBPF 2.1 v7.3 always emits the 32-byte extended record when bit 31 is set
        index += struct.pack("<IIHH", stored_sz | 0x80000000, raw_sz, comp, 1)

    header = bytearray(HEADER_SIZE)
    header[0:4] = MAGIC_DBPF
    struct.pack_into("<II", header, 4, 2, 1)  # DBPF 2.1
    struct.pack_into("<II", header, 36, len(records), index_pos if index_pos < 0xFFFFFFFF else 0)
    struct.pack_into("<I", header, 44, len(index))
    struct.pack_into("<I", header, 60, 3)  # index version 3 (7.3)
    struct.pack_into("<Q", header, 64, index_pos)

    return bytes(header) + bytes(body) + bytes(index)


def write_retail_package(resources: list[RetailResource], path: str | Path) -> Path:
    blob = build_retail_package(resources)
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob)
    return dest


def parse_retail_stbl_v5(data: bytes) -> dict[int, str]:
    """Parse a retail Sims 4 STBL v5 payload into ``{key_u32: text}``."""
    if len(data) < _STBL_HEADER.size:
        raise RetailPackageError("STBL payload smaller than 21-byte header")
    magic, version, _compressed, num_entries, _reserved, _str_len = _STBL_HEADER.unpack_from(data, 0)
    if magic != _STBL_MAGIC or version != _STBL_VERSION:
        raise RetailPackageError(f"Unsupported STBL header magic={magic!r} version={version}")
    pos = _STBL_HEADER.size
    out: dict[int, str] = {}
    for _ in range(num_entries):
        if pos + _STBL_ENTRY.size > len(data):
            break
        key, _flags, length = _STBL_ENTRY.unpack_from(data, pos)
        pos += _STBL_ENTRY.size
        raw = data[pos:min(pos + length, len(data))]
        pos += length
        if raw.endswith(b"\x00"):
            raw = raw[:-1]
        out[key] = raw.decode("utf-8", errors="replace")
    return out


def build_retail_stbl_v5(entries: dict[int, str]) -> bytes:
    """Serialize ``{key_u32: text}`` into a retail Sims 4 STBL v5 payload."""
    body = bytearray()
    total_str_len = 0
    for key, text in sorted(entries.items()):
        encoded = text.encode("utf-8")
        body += _STBL_ENTRY.pack(key & 0xFFFFFFFF, 0, len(encoded))
        body += encoded
        total_str_len += len(encoded) + 1
    header = _STBL_HEADER.pack(_STBL_MAGIC, _STBL_VERSION, 0, len(entries), b"\x00\x00", total_str_len)
    return header + bytes(body)
