"""Python 3.7 ``.pyc`` header writer (magic ``3394``).

The Sims 4 embedded CPython 3.7.0 accepts pyc magic ``3394``
(``b'\\x42\\x0d\\x0d\\x0a'``).  Real bytecode cannot be produced from a
newer interpreter (marshal/opcode formats differ), so this module emits
the **header framing only** — useful for inspection tooling, embedded
resource bundles and tests.  ``.ts4script`` packages ship ``.py`` source
which the game compiles at runtime; that is the supported path.

CPython 3.7 pyc header (PEP 552, 16 bytes)::

    magic 4 bytes  (b'\\x42\\x0d\\x0d\\x0a')
    flags u32      (0 = timestamp based)
    mtime u32
    source size u32
"""

from __future__ import annotations

import struct

MAGIC_3394 = 3394
MAGIC_BYTES = struct.pack("<H", MAGIC_3394) + b"\x0d\x0a"
HEADER_SIZE = 16


def pyc_header(source_size: int, mtime: int = 0) -> bytes:
    """Serialize the 16-byte CPython 3.7 timestamp-based pyc header."""
    return MAGIC_BYTES + struct.pack(
        "<III", 0, mtime & 0xFFFFFFFF, source_size & 0xFFFFFFFF)


def write_pyc(path: str, code_bytes: bytes, source_size: int,
              mtime: int = 0) -> None:
    """Write header + provided marshal payload to ``path``."""
    with open(path, "wb") as fh:
        fh.write(pyc_header(source_size, mtime))
        fh.write(code_bytes)


def parse_pyc_header(data: bytes) -> dict:
    """Parse a pyc header; raises ValueError for non-3.7 magic."""
    if len(data) < HEADER_SIZE:
        raise ValueError("pyc file too short")
    if data[:4] != MAGIC_BYTES:
        magic = struct.unpack("<H", data[:2])[0]
        raise ValueError(
            f"pyc magic {magic} is not CPython 3.7.0 (expected 3394)")
    flags, mtime, size = struct.unpack("<III", data[4:16])
    return {"magic": MAGIC_3394, "flags": flags, "mtime": mtime,
            "source_size": size}


def build_py37_import_stub_pyc(module_name: str, filename: str | None = None) -> bytes:
    """Emit a minimal CPython 3.7.0 (magic 3394) ``.pyc`` performing ``import <module_name>``.

    The Sims 4's ``sims4.importer.utils.module_names_gen`` only auto-discovers
    ``.pyc``/``.pyo`` entries at the top level of ``.ts4script`` archives, so
    shipping this tiny compiled stub triggers import of the pure-Python
    ``<module_name>`` package cleanly without requiring CPython 3.7 on the host.
    """
    if not module_name or not module_name.isascii() or not module_name.isidentifier():
        raise ValueError(f"module_name must be a valid ASCII identifier, got {module_name!r}")
    fname = filename or f"{module_name}_loader.py"
    if not fname.isascii():
        raise ValueError(f"filename must be ASCII, got {fname!r}")

    mod_b = module_name.encode("ascii")
    fname_b = fname.encode("ascii")
    if len(mod_b) > 255 or len(fname_b) > 255:
        raise ValueError("module_name and filename must fit in 255 ASCII bytes")

    # CPython 3.7.0 bytecode for:
    #   import <module_name>
    # 0: LOAD_CONST 0 (0)
    # 2: LOAD_CONST 1 (None)
    # 4: IMPORT_NAME 0 (<module_name>)
    # 6: STORE_NAME 0 (<module_name>)
    # 8: LOAD_CONST 1 (None)
    # 10: RETURN_VALUE
    code_bytes = bytes([100, 0, 100, 1, 108, 0, 90, 0, 100, 1, 83, 0])

    # Marshal v4 TYPE_CODE ('c') with CPython 3.7 header layout (magic 3394 has no posonlyargcount)
    marshal_payload = b"".join([
        b"c",
        struct.pack("<5I", 0, 0, 0, 2, 0x40),  # argcount, kwonly, nlocals, stacksize, CO_NOFREE
        b"s" + struct.pack("<I", len(code_bytes)) + code_bytes,
        b")\x02i" + struct.pack("<i", 0) + b"N",
        b")\x01Z" + bytes([len(mod_b)]) + mod_b,
        b")\x00",  # co_varnames
        b")\x00",  # co_freevars
        b")\x00",  # co_cellvars
        b"z" + bytes([len(fname_b)]) + fname_b,
        b"Z\x08<module>",
        struct.pack("<I", 1),  # co_firstlineno
        b"s\x00\x00\x00\x00",  # empty co_lnotab
    ])
    return pyc_header(source_size=0, mtime=0) + marshal_payload
