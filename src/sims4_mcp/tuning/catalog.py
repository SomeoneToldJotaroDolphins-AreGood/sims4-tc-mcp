"""Semantic Action / Buff / Trait / RelTrack / CASP catalog index (SQLite FTS5).

Builds ``catalog_index.db`` in the cache directory from:
1. Extracted vanilla XML tunings (``SIMS4_EXTRACTED_TUNING_DIR``),
2. JSONL output exported by ``ts4-extract --export-catalog`` (STBL, CASP,
   and third-party ``Mods/*.package`` tunings),
3. Or a curated starter seed catalog for offline / mock-bridge testing.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Callable, Iterable

from lxml import etree

from .. import config, setup
from ..crypto.fnv import fnv32

_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
_HEX_KEY_RE = re.compile(r"^0x([0-9a-fA-F]{1,16})$")
_FTS_ROWID_SYNC_META_KEY = "fts_rowid_sync"
_FTS_ROWID_SYNC_VERSION = "1"

VALID_KINDS = frozenset({
    "interaction", "buff", "trait", "rel_track", "animation", "posture", "casp",
})


def _to_i64(val: int) -> int:
    val &= 0xFFFFFFFFFFFFFFFF
    return val - 0x10000000000000000 if val >= 0x8000000000000000 else val


def _to_u64(val: int) -> int:
    return val & 0xFFFFFFFFFFFFFFFF


def _db_path() -> Path:
    return config.cache_dir() / "catalog_index.db"


def _connect(readonly: bool = False) -> sqlite3.Connection:
    db_file = _db_path()
    conn = sqlite3.connect(db_file, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=5000")
    if readonly and db_file.exists() and db_file.stat().st_size > 0:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_items'"
        ).fetchone()
        if has_table is not None:
            return conn
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS stbl_strings (
            key INTEGER PRIMARY KEY,
            text TEXT NOT NULL,
            source TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS catalog_items (
            kind TEXT NOT NULL,
            item_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            class_name TEXT NOT NULL,
            target_type TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            meta_json TEXT NOT NULL,
            source TEXT NOT NULL,
            PRIMARY KEY (kind, item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_catalog_kind ON catalog_items(kind);
        CREATE INDEX IF NOT EXISTS idx_catalog_source ON catalog_items(source);
        CREATE VIRTUAL TABLE IF NOT EXISTS catalog_fts USING fts5(
            kind UNINDEXED,
            item_id UNINDEXED,
            name,
            display_name,
            tokens,
            tags,
            source
        );
        CREATE TABLE IF NOT EXISTS catalog_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)
    return conn


def tokenize_identifier(text: str) -> str:
    """Split camelCase and snake_case identifiers into lowercase search tokens."""
    if not text:
        return ""
    spaced = _CAMEL_RE.sub(" ", text)
    parts = [p.lower() for p in _TOKEN_SPLIT_RE.split(spaced) if p]
    return " ".join(dict.fromkeys(parts))


def _resolve_tuning_instance(el: etree._Element) -> int | None:
    for attr in ("{http://www.nra3d.com/Sims}id", "i:id", "id"):
        v = el.get(attr)
        if v and _HEX_KEY_RE.match(v):
            return int(v, 16)
    s = el.get("s")
    if s:
        if s.isdigit():
            return int(s)
        if _HEX_KEY_RE.match(s):
            return int(s, 16)
        return fnv32(s, high_bit=True)
    n = el.get("n")
    if n:
        return fnv32(n, high_bit=True)
    return None


def _classify_kind(class_name: str, tuning_type: str, name: str) -> str | None:
    cls = class_name.lower()
    ttype = tuning_type.lower()
    lname = name.lower()
    if ttype == "club_interaction_group" or "clubinteractiongroup" in cls or "picker" in cls:
        return None
    if ttype == "interaction" or (
        not ttype
        and "interaction" in cls
        and not any(bad in cls for bad in ("situationgoal", "whim", "test", "filter", "loot", "snippet"))
    ):
        return "interaction"
    if ttype == "buff" or cls == "buff" or cls.endswith("buff"):
        return "buff"
    if ttype == "trait" or cls == "trait" or cls.endswith("trait"):
        return "trait"
    if ttype in ("relbit", "statistic") or "relationship" in cls or "ltr_" in lname or "relbit" in cls:
        if "relationship" in cls or "ltr_" in lname or "friendship" in lname or "romance" in lname or ttype == "relbit":
            return "rel_track"
    if ttype == "animation" or "animation" in cls:
        return "animation"
    if ttype == "posture" or "posture" in cls:
        return "posture"
    return None


def _parse_stbl_key(raw: str | None) -> int | None:
    if not raw:
        return None
    text = raw.strip()
    m = _HEX_KEY_RE.match(text)
    if m:
        return int(m.group(1), 16) & 0xFFFFFFFF
    if text.isdigit():
        val = int(text)
        if val > 0:
            return val & 0xFFFFFFFF
    return None


_OBJECT_INTERACTION_KEYWORDS = (
    "drink", "eat", "sit", "seating", "cook", "bed", "sleep", "nap", "relax",
    "sofa", "chair", "couch", "table", "desk", "sink", "fridge", "toilet",
    "shower", "bath", "book", "read", "watch", "tv", "computer", "bar",
    "wash", "piano", "guitar", "easel", "mirror", "bench", "plant", "garden",
    "soil", "counter", "cabinet", "door", "stereo", "grill", "fireplace",
    "pool", "fountain", "chess", "workbench", "telescope", "microphone",
)


def _infer_target_type(root: etree._Element, class_name: str, name: str) -> str:
    lname = name.lower()
    lcls = class_name.lower()
    if "social" in lcls or "sim_" in lname or "mixer_social" in lname:
        return "sim"
    has_object_enum = False
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        attr_n = (el.get("n") or "").lower()
        txt = (el.text or "").strip().lower()
        if attr_n == "target_type" and "object" in txt:
            return "object"
        if attr_n in ("participant_type", "target_participant_type", "subject"):
            if "targetsim" in txt or "listenersim" in txt:
                return "sim"
            if "object" in txt:
                return "object"
        if attr_n in ("object_tests", "required_objects", "carry_target"):
            return "object"
        if etree.QName(el).localname == "E" and txt == "object":
            has_object_enum = True
    if has_object_enum and "social" not in lcls:
        return "object"
    if any(kw in lname for kw in _OBJECT_INTERACTION_KEYWORDS):
        return "object"
    if "self" in lname:
        return "self"
    return "sim" if "interaction" in lcls else "self"


def extract_catalog_record_from_xml(path: Path, source: str = "vanilla") -> dict | None:
    """Parse one tuning XML file into a compact catalog record if relevant."""
    try:
        tree = etree.parse(str(path))
    except (etree.XMLSyntaxError, OSError):
        return None
    root = tree.getroot()
    if not isinstance(root.tag, str):
        return None

    local = etree.QName(root).localname
    class_name = (root.get("c") or local) if local == "I" else local
    tuning_type = (root.get("i") or "").lower()
    name = root.get("n") or ""
    if not name:
        return None

    kind = _classify_kind(class_name, tuning_type, name)
    if kind is None:
        return None

    instance = _resolve_tuning_instance(root)
    if instance is None:
        return None

    display_name_key = None
    tooltip_key = None
    mood = None
    tags: list[str] = []

    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        n = (el.get("n") or "").lower()
        txt = (el.text or "").strip()
        if n in ("display_name", "buff_name", "trait_name", "interaction_name") and display_name_key is None:
            display_name_key = _parse_stbl_key(txt)
        elif n in ("display_name_tooltip", "buff_description", "trait_description") and tooltip_key is None:
            tooltip_key = _parse_stbl_key(txt)
        elif n == "mood_type" and txt:
            mood = txt
        elif n in ("category", "pie_menu_category", "trait_type", "buff_type") and txt:
            tags.append(txt)
        elif etree.QName(el).localname == "E" and txt and len(tags) < 20:
            tags.append(txt)

    return {
        "record": "tuning",
        "kind": kind,
        "instance": instance,
        "name": name,
        "class_name": class_name,
        "tuning_type": tuning_type,
        "display_name_key": display_name_key,
        "tooltip_key": tooltip_key,
        "tags": list(dict.fromkeys(tags))[:20],
        "target_type": _infer_target_type(root, class_name, name) if kind == "interaction" else "self",
        "mood": mood,
        "source": source,
    }


def _build_fts_tokens(name: str, display_name: str, class_name: str,
                      tags: list[str], meta: dict) -> str:
    tags_str = " ".join(tokenize_identifier(str(t)) for t in tags)
    return " ".join(filter(None, [
        tokenize_identifier(name),
        tokenize_identifier(display_name),
        tokenize_identifier(class_name),
        tags_str,
        tokenize_identifier(meta.get("mood") or ""),
    ]))


def _rebuild_fts(conn: sqlite3.Connection) -> None:
    """Rebuild ``catalog_fts`` so every ``rowid`` matches ``catalog_items.rowid``."""
    conn.execute("DELETE FROM catalog_fts")
    cur = conn.execute(
        "SELECT rowid, kind, item_id, name, display_name, class_name, tags_json, meta_json, source "
        "FROM catalog_items"
    )
    batch: list[tuple] = []
    for rid, kind, item_id, name, display_name, class_name, tags_json, meta_json, source in cur:
        try:
            tags = json.loads(tags_json) if tags_json else []
        except ValueError:
            tags = []
        try:
            meta = json.loads(meta_json) if meta_json else {}
        except ValueError:
            meta = {}
        tokens = _build_fts_tokens(name, display_name, class_name, tags, meta)
        batch.append((rid, kind, str(item_id), name, display_name, tokens, " ".join(str(t) for t in tags), source))
        if len(batch) >= 2000:
            conn.executemany(
                "INSERT INTO catalog_fts(rowid, kind, item_id, name, display_name, tokens, tags, source)"
                " VALUES (?,?,?,?,?,?,?,?)",
                batch,
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT INTO catalog_fts(rowid, kind, item_id, name, display_name, tokens, tags, source)"
            " VALUES (?,?,?,?,?,?,?,?)",
            batch,
        )
    conn.execute(
        "INSERT OR REPLACE INTO catalog_meta(key, value) VALUES (?, ?)",
        (_FTS_ROWID_SYNC_META_KEY, _FTS_ROWID_SYNC_VERSION),
    )


def _ensure_fts_rowid_sync(conn: sqlite3.Connection) -> None:
    """Ensure legacy DBs have ``catalog_fts.rowid`` aligned with ``catalog_items.rowid``."""
    row = conn.execute(
        "SELECT value FROM catalog_meta WHERE key = ?",
        (_FTS_ROWID_SYNC_META_KEY,),
    ).fetchone()
    if row is not None and row[0] == _FTS_ROWID_SYNC_VERSION:
        return
    has_items = conn.execute("SELECT 1 FROM catalog_items LIMIT 1").fetchone()
    if has_items is None:
        conn.execute("DELETE FROM catalog_fts")
        conn.execute(
            "INSERT OR REPLACE INTO catalog_meta(key, value) VALUES (?, ?)",
            (_FTS_ROWID_SYNC_META_KEY, _FTS_ROWID_SYNC_VERSION),
        )
        return
    _rebuild_fts(conn)


def _upsert_item(conn: sqlite3.Connection, *, kind: str, item_id: int,
                 name: str, display_name: str, class_name: str,
                 target_type: str, tags: list[str], meta: dict,
                 source: str) -> None:
    i64 = _to_i64(item_id)
    tokens = _build_fts_tokens(name, display_name, class_name, tags, meta)
    tags_json = json.dumps(tags, ensure_ascii=False)
    meta_json = json.dumps(meta, ensure_ascii=False)
    existing = conn.execute(
        "SELECT rowid FROM catalog_items WHERE kind = ? AND item_id = ?",
        (kind, i64),
    ).fetchone()
    if existing is not None:
        rid = existing[0]
        conn.execute(
            "UPDATE catalog_items SET name=?, display_name=?, class_name=?, target_type=?,"
            " tags_json=?, meta_json=?, source=? WHERE rowid=?",
            (name, display_name, class_name, target_type, tags_json, meta_json, source, rid),
        )
        conn.execute("DELETE FROM catalog_fts WHERE rowid = ?", (rid,))
    else:
        cur = conn.execute(
            "INSERT INTO catalog_items"
            "(kind, item_id, name, display_name, class_name, target_type, tags_json, meta_json, source)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (kind, i64, name, display_name, class_name, target_type, tags_json, meta_json, source),
        )
        rid = cur.lastrowid
    conn.execute(
        "INSERT INTO catalog_fts(rowid, kind, item_id, name, display_name, tokens, tags, source)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (rid, kind, str(i64), name, display_name, tokens, " ".join(str(t) for t in tags), source),
    )


#: Canonical Sims 4 ``BodyType`` name -> integer mapping for catalog search.
BODY_TYPE_NAME_TO_ID: dict[str, int] = {
    "hat": 1,
    "hair": 2,
    "head": 3,
    "teeth": 4,
    "full_body": 5,
    "top": 6,
    "upper_body": 6,
    "bottom": 7,
    "lower_body": 7,
    "shoes": 8,
    "earrings": 10,
    "glasses": 11,
    "necklace": 12,
    "gloves": 13,
    "wrist_left": 14,
    "wrist_right": 15,
    "facial_hair": 28,
    "lipstick": 29,
    "lips_tick": 29,
    "eyeshadow": 30,
    "eyeliner": 31,
    "blush": 32,
    "facepaint": 33,
    "eyebrows": 34,
    "eyes": 35,
    "eyecolor": 35,
    "socks": 36,
    "tights": 42,
}


def _body_type_id_to_name(btype: int) -> str:
    for name, val in BODY_TYPE_NAME_TO_ID.items():
        if val == btype and name not in ("upper_body", "lower_body", "lips_tick", "eyecolor"):
            return name
    return ""


def _resolve_stbl_text(conn: sqlite3.Connection, key: int | None, fallback: str = "") -> str:
    if key is None:
        return fallback
    row = conn.execute(
        "SELECT text FROM stbl_strings WHERE key = ?",
        (_to_i64(key & 0xFFFFFFFF),),
    ).fetchone()
    return row[0] if row else fallback


def _upsert_record_on_conn(conn: sqlite3.Connection, rec: dict) -> int:
    """Insert or update a single catalog record on an open connection."""
    rtype = rec.get("record")
    if rtype == "stbl":
        conn.execute(
            "INSERT OR REPLACE INTO stbl_strings(key, text, source) VALUES (?,?,?)",
            (_to_i64(int(rec["key"]) & 0xFFFFFFFF), str(rec["text"]), str(rec.get("source", "unknown"))),
        )
        return 0
    if rtype == "casp":
        btype = int(rec.get("body_type", 0))
        btype_name = str(rec.get("body_type_name") or _body_type_id_to_name(btype))
        raw_tags = rec.get("tags") or []
        tag_labels = [f"cat_{t[0]}_val_{t[1]}" if isinstance(t, (list, tuple)) else str(t) for t in raw_tags]
        for extra_key in ("tag_labels", "colors", "styles", "outfit_categories"):
            vals = rec.get(extra_key)
            if vals:
                tag_labels.extend(str(v) for v in vals)
        if btype_name:
            tag_labels.append(btype_name)
        tag_labels = list(dict.fromkeys(t for t in tag_labels if t))
        disp = rec.get("display_name") or _resolve_stbl_text(conn, rec.get("part_title_key"), rec["name"])
        part_flags_val = int(rec.get("part_flags", 0))
        show_in_ui_val = rec.get("show_in_ui")
        if show_in_ui_val is None:
            show_in_ui_val = bool(part_flags_val & 0x08) if part_flags_val else True
        meta = {
            "body_type": btype,
            "body_type_name": btype_name,
            "age_gender": int(rec.get("age_gender", 0)),
            "species": int(rec.get("species", 1)),
            "part_flags": part_flags_val,
            "show_in_ui": bool(show_in_ui_val),
            "allow_for_random": bool(
                rec.get("allow_for_random")
                if rec.get("allow_for_random") is not None
                else (bool(part_flags_val & 0x04) if part_flags_val else True)
            ),
            "simoleon_price": int(rec.get("simoleon_price", 0)),
            "colors": [str(c) for c in (rec.get("colors") or [])],
            "styles": [str(s) for s in (rec.get("styles") or [])],
            "outfit_categories": [str(o) for o in (rec.get("outfit_categories") or [])],
            "swatch_colors": [str(s) for s in (rec.get("swatch_colors") or [])],
            "raw_tags": raw_tags,
        }
        _upsert_item(
            conn,
            kind="casp",
            item_id=int(rec["instance"]),
            name=str(rec["name"]),
            display_name=disp,
            class_name="CASPart",
            target_type="cas",
            tags=tag_labels,
            meta=meta,
            source=str(rec.get("source", "unknown")),
        )
        return 1

    # Tuning record
    kind = rec.get("kind") or _classify_kind(
        str(rec.get("class_name", "")),
        str(rec.get("tuning_type", "")),
        str(rec.get("name", "")),
    )
    if not kind:
        return 0
    disp = rec.get("display_name") or _resolve_stbl_text(
        conn, rec.get("display_name_key"),
        tokenize_identifier(str(rec["name"])).title(),
    )
    meta = {}
    if rec.get("mood"):
        meta["mood"] = rec["mood"]
    if rec.get("tuning_type"):
        meta["tuning_type"] = rec["tuning_type"]
    if rec.get("tooltip_key"):
        tt = _resolve_stbl_text(conn, rec.get("tooltip_key"))
        if tt:
            meta["tooltip"] = tt
    _upsert_item(
        conn,
        kind=kind,
        item_id=int(rec["instance"]),
        name=str(rec["name"]),
        display_name=disp,
        class_name=str(rec.get("class_name", kind.title())),
        target_type=str(rec.get("target_type", "self")),
        tags=[str(t) for t in (rec.get("tags") or [])],
        meta=meta,
        source=str(rec.get("source", "vanilla")),
    )
    return 1


def upsert_records(records: Iterable[dict], stbl: dict[int, str] | None = None) -> int:
    """Insert or update catalog records and optional STBL strings."""
    conn = _connect()
    added = 0
    try:
        _ensure_fts_rowid_sync(conn)
        if stbl:
            for k, txt in stbl.items():
                conn.execute(
                    "INSERT OR REPLACE INTO stbl_strings(key, text, source) VALUES (?,?,?)",
                    (_to_i64(k & 0xFFFFFFFF), txt, "manual"),
                )
        for rec in records:
            added += _upsert_record_on_conn(conn, rec)
        conn.commit()
        return added
    finally:
        conn.close()


def _ingest_jsonl(
    jsonl_path: Path,
    *,
    progress_cb: Callable[[dict], None] | None = None,
    stbl_chunk_size: int = 5000,
    item_chunk_size: int = 2000,
) -> dict[str, int]:
    """Stream a JSONL catalog into SQLite in two low-memory passes with chunked commits."""
    stbl_loaded = 0
    items_loaded = 0
    conn = _connect()
    try:
        _ensure_fts_rowid_sync(conn)

        # Pass 1: STBL strings first so display names resolve in one pass.
        stbl_chunk: list[tuple[int, str, str]] = []
        with jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("record") != "stbl":
                    continue
                stbl_chunk.append((
                    _to_i64(int(rec["key"]) & 0xFFFFFFFF),
                    str(rec["text"]),
                    str(rec.get("source", "unknown")),
                ))
                if len(stbl_chunk) >= stbl_chunk_size:
                    conn.executemany(
                        "INSERT OR REPLACE INTO stbl_strings(key, text, source) VALUES (?,?,?)",
                        stbl_chunk,
                    )
                    conn.commit()
                    stbl_loaded += len(stbl_chunk)
                    stbl_chunk.clear()
                    if progress_cb is not None:
                        progress_cb({"phase": "ingesting_stbl", "stbl_loaded": stbl_loaded})
        if stbl_chunk:
            conn.executemany(
                "INSERT OR REPLACE INTO stbl_strings(key, text, source) VALUES (?,?,?)",
                stbl_chunk,
            )
            conn.commit()
            stbl_loaded += len(stbl_chunk)
            stbl_chunk.clear()
        if progress_cb is not None:
            progress_cb({"phase": "ingesting_stbl", "stbl_loaded": stbl_loaded})

        # Pass 2: CASP and tuning records with chunked commits.
        since_commit = 0
        with jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("record") == "stbl":
                    continue
                added = _upsert_record_on_conn(conn, rec)
                items_loaded += added
                since_commit += added
                if since_commit >= item_chunk_size:
                    conn.commit()
                    since_commit = 0
                    if progress_cb is not None:
                        progress_cb({
                            "phase": "ingesting_items",
                            "stbl_loaded": stbl_loaded,
                            "jsonl_items_loaded": items_loaded,
                        })
        if since_commit > 0:
            conn.commit()
        if progress_cb is not None:
            progress_cb({
                "phase": "ingesting_items",
                "stbl_loaded": stbl_loaded,
                "jsonl_items_loaded": items_loaded,
            })
    finally:
        conn.close()
    return {"stbl_loaded": stbl_loaded, "items_loaded": items_loaded}


def build_catalog_index(
    tuning_dir: Path | str | None = None,
    mods_dir: Path | str | None = None,
    catalog_jsonl: Path | str | None = None,
    run_extractor: bool = False,
    force: bool = False,
    include_vanilla: bool = True,
    game_dir: Path | str | None = None,
    progress_cb: Callable[[dict], None] | None = None,
) -> dict:
    """Build or refresh ``catalog_index.db`` from vanilla XML, vanilla CASP/STBL, JSONL, and Mods/."""
    def _emit(payload: dict) -> None:
        if progress_cb is not None:
            progress_cb(payload)

    conn = _connect()
    try:
        if force:
            _emit({"phase": "clearing"})
            for tbl in ("stbl_strings", "catalog_items", "catalog_fts", "catalog_meta"):
                conn.execute(f"DELETE FROM {tbl}")
            conn.execute(
                "INSERT OR REPLACE INTO catalog_meta(key, value) VALUES (?, ?)",
                (_FTS_ROWID_SYNC_META_KEY, _FTS_ROWID_SYNC_VERSION),
            )
            conn.commit()
    finally:
        conn.close()

    stats = {
        "status": "ok",
        "extractor_ran": False,
        "include_vanilla": bool(include_vanilla),
        "stbl_loaded": 0,
        "jsonl_items_loaded": 0,
        "xml_items_loaded": 0,
        "total_items": 0,
    }

    resolved_mods = Path(mods_dir) if mods_dir else config.mods_dir()
    resolved_tuning = Path(tuning_dir) if tuning_dir else config.extracted_tuning_dir()
    resolved_game = Path(game_dir) if game_dir else config.game_dir()

    if run_extractor:
        cmd = setup.extractor_command()
        if cmd is None:
            return {
                "status": "extractor_not_found",
                "hint": "Install ts4-extract or set TS4_EXTRACT_DIR",
            }
        import os
        import tempfile
        final_jsonl = config.cache_dir() / "mods_catalog.jsonl"
        final_jsonl.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="mods_catalog.", suffix=".jsonl.tmp", dir=str(final_jsonl.parent))
        os.close(fd)
        out_jsonl = Path(tmp_name)
        full_cmd = list(cmd)
        if resolved_mods and resolved_mods.is_dir():
            full_cmd += ["--mods-dir", str(resolved_mods)]
        if include_vanilla:
            if resolved_game and resolved_game.is_dir():
                full_cmd += ["--game-dir", str(resolved_game)]
            else:
                full_cmd.append("--include-vanilla")
        full_cmd += ["--export-catalog", str(out_jsonl), "--json"]
        _emit({"phase": "running_extractor"})
        try:
            proc = subprocess.run(full_cmd, capture_output=True, text=True, check=False)
            if proc.returncode not in (0, 1):
                return {
                    "status": "extractor_failed",
                    "returncode": proc.returncode,
                    "stderr": proc.stderr[-500:],
                }
            if out_jsonl.exists():
                os.replace(out_jsonl, final_jsonl)
        finally:
            if out_jsonl.exists():
                try:
                    out_jsonl.unlink()
                except OSError:
                    pass
        stats["extractor_ran"] = True
        try:
            ext_out = json.loads((proc.stdout or "").strip())
            if isinstance(ext_out, dict):
                stats["extractor_summary"] = {
                    "casp_count": int(ext_out.get("casp_count") or 0),
                    "stbl_count": int(ext_out.get("stbl_count") or 0),
                    "tuning_count": int(ext_out.get("tuning_count") or 0),
                    "errors": int(ext_out.get("errors") or 0),
                    "error_details": list(ext_out.get("error_details") or [])[:5],
                }
        except ValueError:
            pass
        _emit({
            "phase": "extractor_done",
            **({"extractor_summary": stats["extractor_summary"]} if "extractor_summary" in stats else {}),
        })
        catalog_jsonl = final_jsonl

    if catalog_jsonl is not None:
        jp = Path(catalog_jsonl)
        if jp.is_file():
            res = _ingest_jsonl(jp, progress_cb=progress_cb)
            stats["stbl_loaded"] += res["stbl_loaded"]
            stats["jsonl_items_loaded"] += res["items_loaded"]

    if resolved_tuning and resolved_tuning.is_dir():
        batch: list[dict] = []
        for path in resolved_tuning.rglob("*.xml"):
            rec = extract_catalog_record_from_xml(path, source="vanilla")
            if rec is not None:
                batch.append(rec)
                if len(batch) >= 500:
                    stats["xml_items_loaded"] += upsert_records(batch)
                    batch.clear()
                    _emit({
                        "phase": "scanning_xml",
                        "stbl_loaded": stats["stbl_loaded"],
                        "jsonl_items_loaded": stats["jsonl_items_loaded"],
                        "xml_items_loaded": stats["xml_items_loaded"],
                    })
        if batch:
            stats["xml_items_loaded"] += upsert_records(batch)
            _emit({
                "phase": "scanning_xml",
                "stbl_loaded": stats["stbl_loaded"],
                "jsonl_items_loaded": stats["jsonl_items_loaded"],
                "xml_items_loaded": stats["xml_items_loaded"],
            })

    stats["total_items"] = catalog_status()["items"]
    _emit({
        "phase": "done",
        "stbl_loaded": stats["stbl_loaded"],
        "jsonl_items_loaded": stats["jsonl_items_loaded"],
        "xml_items_loaded": stats["xml_items_loaded"],
        "total_items": stats["total_items"],
    })
    return stats


def real_casp_count() -> int:
    """Count indexed non-seed CASP items in ``catalog_index.db``."""
    if not _db_path().exists():
        return 0
    conn = _connect(readonly=True)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM catalog_items WHERE kind = 'casp' AND source != 'vanilla:seed'"
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def catalog_status() -> dict:
    if not _db_path().exists():
        return {"indexed": False, "items": 0, "stbl_strings": 0, "by_kind": {}}
    conn = _connect(readonly=True)
    try:
        items = conn.execute("SELECT COUNT(*) FROM catalog_items").fetchone()[0]
        stbl_n = conn.execute("SELECT COUNT(*) FROM stbl_strings").fetchone()[0]
        rows = conn.execute("SELECT kind, COUNT(*) FROM catalog_items GROUP BY kind").fetchall()
        return {
            "indexed": items > 0,
            "items": items,
            "stbl_strings": stbl_n,
            "by_kind": {r[0]: r[1] for r in rows},
            "db": str(_db_path()),
        }
    finally:
        conn.close()


def _format_row(row: tuple) -> dict:
    kind, item_id, name, display_name, class_name, target_type, tags_json, meta_json, source = row
    u64 = _to_u64(item_id)
    return {
        "id": u64,
        "hex_id": f"0x{u64:016X}",
        "kind": kind,
        "name": name,
        "display_name": display_name,
        "class": class_name,
        "target_type": target_type,
        "tags": json.loads(tags_json),
        "meta": json.loads(meta_json),
        "source": source,
    }


_QUERY_STOP_WORDS = frozenset({
    "i", "me", "my", "myself", "you", "your", "the", "a", "an", "at", "on",
    "in", "into", "onto", "to", "of", "for", "with", "by", "from", "up", "down",
    "over", "her", "his", "their", "our", "and", "then", "just",
    "try", "tries", "tried", "trying", "want", "wants", "wanted",
    "lean", "leans", "leaning", "going", "gonna", "give", "gives",
    "maybe", "really", "softly", "gently", "slowly",
})


def _casp_sql_filters(
    alias: str,
    *,
    age_gender: int | None = None,
    outfit_category: str | None = None,
    color: str | None = None,
    human_only: bool = False,
    ui_only: bool = False,
) -> tuple[str, list]:
    """Build SQL WHERE clauses for CASP metadata filters so LIMIT never starves matches."""
    prefix = f"{alias}." if alias else ""
    clauses: list[str] = []
    params: list = []
    if human_only:
        clauses.append(
            f"CAST(COALESCE(json_extract({prefix}meta_json, '$.species'), 1) AS INTEGER) IN (0, 1)"
        )
    if ui_only:
        clauses.append(
            f"COALESCE(json_extract({prefix}meta_json, '$.show_in_ui'), 1) != 0"
        )
    if age_gender is not None:
        ag_expr = f"CAST(COALESCE(json_extract({prefix}meta_json, '$.age_gender'), 0) AS INTEGER)"
        req_gender = age_gender & 0x3000
        req_age = age_gender & 0x0FFF
        ag_parts: list[str] = []
        if req_gender != 0:
            ag_parts.append(f"({ag_expr} & ?) != 0")
            params.append(req_gender)
        if req_age != 0:
            ag_parts.append(f"({ag_expr} & ?) != 0")
            params.append(req_age)
        if ag_parts:
            clauses.append(f"({ag_expr} = 0 OR ({' AND '.join(ag_parts)}))")
    if outfit_category:
        oc_pat = f'%"{outfit_category.strip().lower()}"%'
        clauses.append(
            f"(LOWER(COALESCE(json_extract({prefix}meta_json, '$.outfit_categories'), '')) LIKE ?"
            f" OR LOWER({prefix}tags_json) LIKE ?)"
        )
        params.extend([oc_pat, oc_pat])
    if color:
        col_low = color.strip().lower().replace(" ", "_")
        col_json_pat = f'%"{col_low}"%'
        col_sub_pat = f"%{col_low}%"
        clauses.append(
            f"(LOWER(COALESCE(json_extract({prefix}meta_json, '$.colors'), '')) LIKE ?"
            f" OR LOWER({prefix}tags_json) LIKE ?"
            f" OR LOWER({prefix}name) LIKE ?"
            f" OR LOWER({prefix}display_name) LIKE ?)"
        )
        params.extend([col_json_pat, col_json_pat, col_sub_pat, col_sub_pat])
    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


def _build_fts_sql(
    fts_expr: str,
    *,
    kind: str | None = None,
    target_type: str | None = None,
    source: str | None = None,
    body_type: int | None = None,
    age_gender: int | None = None,
    outfit_category: str | None = None,
    color: str | None = None,
    human_only: bool = False,
    ui_only: bool = False,
    exclude_seed: bool = False,
    fetch_cap: int = 32,
) -> tuple[str, list]:
    """Build the FTS5 SQL query joining via ``catalog_items`` primary key ``(kind, item_id)``."""
    sql = (
        "SELECT c.kind, c.item_id, c.name, c.display_name, c.class_name, "
        "c.target_type, c.tags_json, c.meta_json, c.source "
        "FROM catalog_fts f "
        "JOIN catalog_items c ON c.kind = f.kind AND c.item_id = CAST(f.item_id AS INTEGER) "
        "WHERE catalog_fts MATCH ?"
    )
    params: list = [fts_expr]
    if kind:
        sql += " AND f.kind = ? AND c.kind = ?"
        params.extend([kind, kind])
        if kind == "interaction":
            sql += (
                " AND c.class_name NOT LIKE '%SituationGoal%'"
                " AND c.class_name NOT LIKE '%ClubInteractionGroup%'"
                " AND c.class_name NOT LIKE '%Picker%'"
            )
    if target_type:
        sql += " AND c.target_type = ?"
        params.append(target_type)
    if source:
        sql += " AND c.source LIKE ?"
        params.append(f"%{source}%")
    if body_type is not None:
        sql += " AND CAST(json_extract(c.meta_json, '$.body_type') AS INTEGER) = ?"
        params.append(int(body_type))
    if exclude_seed:
        sql += " AND c.source != 'vanilla:seed'"
    extra_sql, extra_params = _casp_sql_filters(
        "c",
        age_gender=age_gender,
        outfit_category=outfit_category,
        color=color,
        human_only=human_only,
        ui_only=ui_only,
    )
    sql += extra_sql
    params.extend(extra_params)
    sql += " ORDER BY bm25(catalog_fts) LIMIT ?"
    params.append(fetch_cap)
    return sql, params


def _matches_casp_post_filters(
    item: dict,
    *,
    body_type: int | None = None,
    age_gender: int | None = None,
    outfit_category: str | None = None,
    color: str | None = None,
    human_only: bool = False,
    ui_only: bool = False,
) -> bool:
    meta = item.get("meta") or {}
    if body_type is not None and meta.get("body_type") != body_type:
        return False
    if age_gender is not None:
        part_ag = int(meta.get("age_gender", 0))
        if part_ag != 0:
            req_gender = age_gender & 0x3000
            req_age = age_gender & 0x0FFF
            if req_gender != 0 and (part_ag & req_gender) == 0:
                return False
            if req_age != 0 and (part_ag & req_age) == 0:
                return False
    if human_only and int(meta.get("species", 1)) not in (0, 1):
        return False
    if ui_only and meta.get("show_in_ui", True) is False:
        return False
    if outfit_category:
        oc_low = outfit_category.strip().lower()
        if (
            oc_low not in [str(o).lower() for o in (meta.get("outfit_categories") or [])]
            and oc_low not in [str(t).lower() for t in (item.get("tags") or [])]
        ):
            return False
    if color:
        col_low = color.strip().lower().replace(" ", "_")
        if (
            col_low not in [str(c).lower() for c in (meta.get("colors") or [])]
            and col_low not in [str(t).lower() for t in (item.get("tags") or [])]
            and col_low not in str(item.get("name") or "").lower()
            and col_low not in str(item.get("display_name") or "").lower()
        ):
            return False
    return True


def search_catalog(
    query: str,
    kind: str | None = None,
    target_type: str | None = None,
    source: str | None = None,
    body_type: int | None = None,
    body_type_name: str | None = None,
    outfit_category: str | None = None,
    color: str | None = None,
    age_gender: int | None = None,
    exclude_seed: bool = False,
    human_only: bool = False,
    ui_only: bool = False,
    limit: int = 8,
) -> dict:
    """Search the semantic catalog with BM25 FTS5 ranking + structured filters."""
    if kind and kind not in VALID_KINDS:
        return {"count": 0, "results": [], "error": f"invalid kind {kind!r}"}
    if body_type is None and body_type_name:
        norm_bt = body_type_name.strip().lower().replace("-", "_").replace(" ", "_")
        body_type = BODY_TYPE_NAME_TO_ID.get(norm_bt)
        if body_type is None:
            return {"count": 0, "results": [], "error": f"unknown body_type_name {body_type_name!r}"}

    conn = _connect(readonly=True)
    try:
        raw_tokens = tokenize_identifier(query).split()
        filtered_tokens = [t for t in raw_tokens if t not in _QUERY_STOP_WORDS]
        tokens = filtered_tokens or raw_tokens
        rows: list[tuple] = []
        has_post_filter = any(
            x is not None for x in (body_type, age_gender, outfit_category, color)
        ) or human_only or ui_only
        fetch_cap = max(limit * 16, 64) if has_post_filter else max(limit * 4, limit)

        def _run_fts(fts_expr: str) -> list[tuple]:
            sql, params = _build_fts_sql(
                fts_expr,
                kind=kind,
                target_type=target_type,
                source=source,
                body_type=body_type,
                age_gender=age_gender,
                outfit_category=outfit_category,
                color=color,
                human_only=human_only,
                ui_only=ui_only,
                exclude_seed=exclude_seed,
                fetch_cap=fetch_cap,
            )
            return conn.execute(sql, params).fetchall()

        if tokens:
            seen_keys: set[tuple[str, int]] = set()
            fts_stages = [
                " ".join(f'"{t}"' for t in tokens),
                " ".join(f'"{t}"*' for t in tokens),
            ]
            if len(tokens) > 1:
                fts_stages.extend([
                    " OR ".join(f'"{t}"' for t in tokens),
                    " OR ".join(f'"{t}"*' for t in tokens),
                ])
            for expr in fts_stages:
                if len(rows) >= fetch_cap:
                    break
                try:
                    batch = _run_fts(expr)
                except sqlite3.OperationalError:
                    batch = []
                for r in batch:
                    key = (r[0], r[1])
                    if key not in seen_keys:
                        seen_keys.add(key)
                        rows.append(r)
                        if len(rows) >= fetch_cap:
                            break

        if not rows:
            like_sql = (
                "SELECT kind, item_id, name, display_name, class_name, "
                "target_type, tags_json, meta_json, source FROM catalog_items WHERE 1=1"
            )
            like_params: list = []
            if query.strip():
                like_sql += " AND (name LIKE ? OR display_name LIKE ? OR tags_json LIKE ?)"
                q_pat = f"%{query.strip()}%"
                like_params.extend([q_pat, q_pat, q_pat])
            if kind:
                like_sql += " AND kind = ?"
                like_params.append(kind)
                if kind == "interaction":
                    like_sql += (
                        " AND class_name NOT LIKE '%SituationGoal%'"
                        " AND class_name NOT LIKE '%ClubInteractionGroup%'"
                        " AND class_name NOT LIKE '%Picker%'"
                    )
            if target_type:
                like_sql += " AND target_type = ?"
                like_params.append(target_type)
            if source:
                like_sql += " AND source LIKE ?"
                like_params.append(f"%{source}%")
            if body_type is not None:
                like_sql += " AND CAST(json_extract(meta_json, '$.body_type') AS INTEGER) = ?"
                like_params.append(int(body_type))
            if exclude_seed:
                like_sql += " AND source != 'vanilla:seed'"
            extra_like_sql, extra_like_params = _casp_sql_filters(
                "",
                age_gender=age_gender,
                outfit_category=outfit_category,
                color=color,
                human_only=human_only,
                ui_only=ui_only,
            )
            like_sql += extra_like_sql
            like_params.extend(extra_like_params)
            like_sql += " LIMIT ?"
            like_params.append(fetch_cap)
            rows = conn.execute(like_sql, like_params).fetchall()

        formatted = [
            item
            for item in (_format_row(r) for r in rows)
            if _matches_casp_post_filters(
                item,
                body_type=body_type,
                age_gender=age_gender,
                outfit_category=outfit_category,
                color=color,
                human_only=human_only,
                ui_only=ui_only,
            )
        ]

        if kind == "casp" and body_type is not None and len(formatted) < limit:
            seen_ids = {int(item["id"]) for item in formatted}
            fb_sql = (
                "SELECT kind, item_id, name, display_name, class_name, "
                "target_type, tags_json, meta_json, source FROM catalog_items "
                "WHERE kind = 'casp' AND CAST(json_extract(meta_json, '$.body_type') AS INTEGER) = ?"
            )
            fb_params: list = [int(body_type)]
            if source:
                fb_sql += " AND source LIKE ?"
                fb_params.append(f"%{source}%")
            if exclude_seed:
                fb_sql += " AND source != 'vanilla:seed'"
            extra_fb_sql, extra_fb_params = _casp_sql_filters(
                "",
                age_gender=age_gender,
                outfit_category=outfit_category,
                color=color,
                human_only=human_only,
                ui_only=ui_only,
            )
            fb_sql += extra_fb_sql
            fb_params.extend(extra_fb_params)
            fb_sql += " ORDER BY (source = 'vanilla:seed') ASC, item_id ASC LIMIT ?"
            fb_params.append(max(limit * 32, 256))
            for r in conn.execute(fb_sql, fb_params).fetchall():
                item = _format_row(r)
                if int(item["id"]) in seen_ids:
                    continue
                if _matches_casp_post_filters(
                    item,
                    body_type=body_type,
                    age_gender=age_gender,
                    outfit_category=outfit_category,
                    color=color,
                    human_only=human_only,
                    ui_only=ui_only,
                ):
                    seen_ids.add(int(item["id"]))
                    formatted.append(item)
                    if len(formatted) >= limit:
                        break

        formatted = formatted[:limit]
        return {"count": len(formatted), "results": formatted}
    finally:
        conn.close()


def lookup_items_by_ids(
    item_ids: Iterable[int],
    *,
    kind: str | None = None,
) -> dict[int, dict]:
    """Batch-lookup catalog items by integer ID using a single readonly query."""
    ids_set: set[int] = set()
    for raw in item_ids:
        try:
            val = int(raw)
        except (TypeError, ValueError):
            continue
        if val != 0:
            ids_set.add(_to_u64(val))
    if not ids_set:
        return {}
    ids = sorted(ids_set)

    db_file = _db_path()
    if not db_file.exists() or db_file.stat().st_size == 0:
        return {}

    conn = _connect(readonly=True)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_items'"
        ).fetchone()
        if has_table is None:
            return {}
        out: dict[int, dict] = {}
        chunk_size = 200
        for start in range(0, len(ids), chunk_size):
            chunk = ids[start:start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                "SELECT kind, item_id, name, display_name, class_name, "
                f"target_type, tags_json, meta_json, source FROM catalog_items WHERE item_id IN ({placeholders})"
            )
            params: list = [_to_i64(i) for i in chunk]
            if kind:
                sql += " AND kind = ?"
                params.append(kind)
            for row in conn.execute(sql, params).fetchall():
                item = _format_row(row)
                out[int(item["id"])] = item
        return out
    finally:
        conn.close()


_NON_PLAYABLE_INTERACTION_TOKENS = (
    "burglar",
    "interrogation",
    "wedding",
    "bar_server",
    "espressobar_serve",
    "hospital",
    "clone_",
    "ghost_",
    "stuffedanimal",
    "potty",
    "ftue_",
    "tutorial",
    "npc_",
    "debug",
    "cheat",
    "carry_hug",
    "smileatpet",
    "pet_",
    "dog_",
    "cat_",
    "horse_",
    "liveevents",
    "liveevent",
    "ev00",
    "continuation",
    "autonomous",
    "purchase_",
    "saygoodbye",
    "_greetings",
    "si_touching_greeting",
    "leave_lot",
    "leavelot",
    "knitting_",
    "sellall",
    "tosell",
    "harvest_unit",
    "askmovein",
    "invite_to_household",
    "reaction_",
    "crib_",
    "bassinet_",
    "highchair_",
    "changingtable_",
    "paireddancing",
    "sitintimate",
    "sittogether",
    "immediate_",
    "vampire_",
    "werewolf_",
    "spellcaster_",
    "mermaid_",
    "alien_",
    "servo_",
    "grim_",
    "fox_",
    "_fox",
    "foal",
    "chicken_",
    "cow_",
    "llama_",
    "sheep_",
    "goat_",
    "rabbit_",
    "crow_",
    "pettopet",
    "horseriding",
    "horsebed",
    "groupwalkingtrail",
    "walkingtrail",
    "waypoint_",
    "collapsedsim",
    "attractorpoint",
    "moveaway",
    "walkaway",
    "fadeout",
    "batuu_",
    "hsgraduation",
    "temple_gate",
    "moldsystem",
    "interiordecorator",
    "naturopath_",
    "hobbyclass_",
    "noblecareer_",
    "wolftown_",
    "magicduel",
    "sandactivities",
    "roommatenpc",
    "careerproxy",
    "vacuumhere",
    "protestforcause",
    "bringthelightning",
    "sirencall",
    "terrain-",
    "terrain_",
    "beeswarm",
    "teenpranks",
    "reactions_",
    "_reaction_",
    "socialmediacareer",
    "possessed",
    "fairyoccult",
    "unempathetic",
    "evillaugh",
)
_NON_HUMAN_SPECIES_TAGS = frozenset({
    "FOX", "DOG", "CAT", "HORSE", "SMALLDOG", "LARGE_DOG", "PET",
    "CHICKEN", "COW", "LLAMA", "MINI_SHEEP", "MINI_GOAT", "RABBIT",
    "BIRD", "CROW", "RACCOON", "DOLPHIN",
})
_NON_PLAYABLE_INTERACTION_TAGS = frozenset({"INVALID"})
_YOUNG_AGE_RE = re.compile(r"(^|_)(infant|toddler|child|childonly|ct|teen)($|_)")
_YOUNG_AGE_TOKENS = frozenset({"infant", "toddler", "child", "childonly", "ct", "teen"})
_NON_PLAYABLE_BUFF_TOKENS = (
    "trait_",
    "careertone",
    "cheating",
    "wedding",
    "badparty",
    "hidden",
    "toddler",
    "child",
    "infant",
    "furious_confident",
    "cooldown",
    "lockout",
    "scenario_",
    "onforeignlot",
    "route_",
    "walkstyle",
    "autonomy",
    "_timer",
    "_suppress",
    "_delay",
    "_blocked",
    "_npc_",
)


def is_playable_interaction_hit(hit: dict, *, actor_age: str = "YOUNGADULT", query_text: str = "") -> bool:
    """Filter out non-playable, debug, picker, pet, or age-mismatched interactions."""
    cls = str(hit.get("class") or "").lower()
    if any(
        bad in cls
        for bad in (
            "clubinteractiongroup",
            "picker",
            "situationgoal",
            "waypointinteraction",
            "careerterrainproxy",
        )
    ):
        return False
    raw_name = str(hit.get("name") or "")
    lname = raw_name.lower()
    qlow = (query_text or "").lower()
    disp_low = str(hit.get("display_name") or "").lower()
    if "debug" in disp_low and "debug" not in qlow:
        return False
    for tok in _NON_PLAYABLE_INTERACTION_TOKENS:
        if tok in lname and tok.strip("_") not in qlow:
            return False
    if (lname.endswith("_auto") or "_auto_" in lname) and "auto" not in qlow:
        return False
    for tag in hit.get("tags") or ():
        t_up = str(tag).strip().upper()
        if not t_up:
            continue
        if t_up in _NON_PLAYABLE_INTERACTION_TAGS:
            return False
        if t_up in _NON_HUMAN_SPECIES_TAGS:
            t_low = t_up.lower()
            if t_low not in qlow and t_low.replace("_", " ") not in qlow:
                return False
    age_up = (actor_age or "YOUNGADULT").upper()
    if age_up in ("YOUNGADULT", "ADULT", "ELDER"):
        m = _YOUNG_AGE_RE.search(lname)
        if m and m.group(2) not in qlow:
            return False
        name_tokens = tokenize_identifier(raw_name).split()
        for tok in name_tokens:
            if tok in _YOUNG_AGE_TOKENS and tok not in qlow:
                return False
    return True


def is_playable_buff_hit(hit: dict, *, query_text: str = "") -> bool:
    """Filter out hidden/trait/career/context-specific buffs unless explicitly queried."""
    lname = str(hit.get("name") or "").lower()
    qlow = (query_text or "").lower()
    for tok in _NON_PLAYABLE_BUFF_TOKENS:
        if tok in lname and tok.strip("_") not in qlow:
            return False
    return True


# ---------------------------------------------------------------------------
# Starter seed catalog (standard Sims 4 baseline for offline/mock testing)
# ---------------------------------------------------------------------------

_STARTER_RECORDS: list[dict] = [
    # Interactions
    {"record": "tuning", "kind": "interaction", "instance": 13998, "name": "sim_Chat",
     "display_name": "Chat", "class_name": "SuperInteraction", "target_type": "sim",
     "tags": ["Interaction_Friendly", "Social", "Talk", "Converse"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 25824, "name": "mixer_social_Smile",
     "display_name": "Smile Warmly", "class_name": "SocialMixerInteraction", "target_type": "sim",
     "tags": ["Interaction_Friendly", "Smile", "Greeting", "Gesture"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 13328, "name": "drink_Water",
     "display_name": "Drink Water", "class_name": "SuperInteraction", "target_type": "object",
     "tags": ["Drink", "Water", "Glass", "Hydrate"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 13319, "name": "drink_Coffee",
     "display_name": "Drink Coffee", "class_name": "SuperInteraction", "target_type": "object",
     "tags": ["Drink", "Coffee", "Mug", "Cafe"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 25667, "name": "mixer_social_Flirt",
     "display_name": "Flirt", "class_name": "SocialMixerInteraction", "target_type": "sim",
     "tags": ["Interaction_Romantic", "Flirt", "Romance"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 25690, "name": "mixer_social_Hug",
     "display_name": "Hug", "class_name": "SocialMixerInteraction", "target_type": "sim",
     "tags": ["Interaction_Friendly", "Interaction_Affection", "Hug", "Embrace"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 25711, "name": "mixer_social_ExpressLove",
     "display_name": "Confess Love", "class_name": "SocialMixerInteraction", "target_type": "sim",
     "tags": ["Interaction_Romantic", "Love", "Confess", "Milestone"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 31564, "name": "sit_On_Sofa",
     "display_name": "Sit", "class_name": "SuperInteraction", "target_type": "object",
     "tags": ["Sit", "Sofa", "Chair", "Posture"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 288609, "name": "seating_Sit_Bed_YAE",
     "display_name": "Sit on Bed", "class_name": "SuperInteraction", "target_type": "object",
     "tags": ["Sit", "Bed", "Seating", "Posture", "YOUNGADULT", "ADULT", "ELDER"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 74779, "name": "seating_Sit_single",
     "display_name": "Sit", "class_name": "SuperInteraction", "target_type": "object",
     "tags": ["Sit", "Chair", "Sofa", "Bed", "Seating"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 13091, "name": "bed_Nap",
     "display_name": "Nap", "class_name": "SuperInteraction", "target_type": "object",
     "tags": ["Bed", "Nap", "Sleep", "Rest"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 25801, "name": "mixer_social_WaveHello",
     "display_name": "Wave Hello", "class_name": "SocialMixerInteraction", "target_type": "sim",
     "tags": ["Wave", "Greeting", "Friendly", "Gesture"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "interaction", "instance": 25835, "name": "mixer_social_NodAgree",
     "display_name": "Nod Thoughtfully", "class_name": "SocialMixerInteraction", "target_type": "sim",
     "tags": ["Nod", "Agree", "Listen", "Gesture"], "source": "vanilla:seed"},
    # Buffs
    {"record": "tuning", "kind": "buff", "instance": 12490, "name": "buff_Mood_Happy",
     "display_name": "Pleasant Conversation", "class_name": "Buff", "target_type": "self",
     "tags": ["Mood_Happy", "Social", "Positive"], "mood": "Mood_Happy", "source": "vanilla:seed"},
    {"record": "tuning", "kind": "buff", "instance": 12488, "name": "buff_Mood_Flirty",
     "display_name": "Romantic Spark", "class_name": "Buff", "target_type": "self",
     "tags": ["Mood_Flirty", "Romance", "Attraction"], "mood": "Mood_Flirty", "source": "vanilla:seed"},
    {"record": "tuning", "kind": "buff", "instance": 12486, "name": "buff_Mood_Confident",
     "display_name": "Self Assured", "class_name": "Buff", "target_type": "self",
     "tags": ["Mood_Confident", "Poised"], "mood": "Mood_Confident", "source": "vanilla:seed"},
    {"record": "tuning", "kind": "buff", "instance": 12487, "name": "buff_Mood_Embarrassed",
     "display_name": "Awkward Moment", "class_name": "Buff", "target_type": "self",
     "tags": ["Mood_Embarrassed", "Awkward"], "mood": "Mood_Embarrassed", "source": "vanilla:seed"},
    {"record": "tuning", "kind": "buff", "instance": 12494, "name": "buff_Mood_Sad",
     "display_name": "Heavy Heart", "class_name": "Buff", "target_type": "self",
     "tags": ["Mood_Sad", "Melancholy"], "mood": "Mood_Sad", "source": "vanilla:seed"},
    # Relationship tracks
    {"record": "tuning", "kind": "rel_track", "instance": 16650, "name": "LTR_Friendship_Main",
     "display_name": "Friendship", "class_name": "RelationshipTrack", "target_type": "sim",
     "tags": ["Friendship", "Relationship"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "rel_track", "instance": 16651, "name": "LTR_Romance_Main",
     "display_name": "Romance", "class_name": "RelationshipTrack", "target_type": "sim",
     "tags": ["Romance", "Love", "Relationship"], "source": "vanilla:seed"},
    # Traits
    {"record": "tuning", "kind": "trait", "instance": 9322, "name": "trait_Cheerful",
     "display_name": "Cheerful", "class_name": "Trait", "target_type": "self",
     "tags": ["Personality", "Warm", "Happy", "Friendly"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "trait", "instance": 27454, "name": "trait_Romantic",
     "display_name": "Romantic", "class_name": "Trait", "target_type": "self",
     "tags": ["Personality", "Flirty", "Passionate", "Affectionate"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "trait", "instance": 29571, "name": "trait_Outgoing",
     "display_name": "Outgoing", "class_name": "Trait", "target_type": "self",
     "tags": ["Personality", "Social", "Charismatic"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "trait", "instance": 27913, "name": "trait_Bookworm",
     "display_name": "Bookworm", "class_name": "Trait", "target_type": "self",
     "tags": ["Personality", "Smart", "Quiet", "Scholarly"], "source": "vanilla:seed"},
    {"record": "tuning", "kind": "trait", "instance": 27915, "name": "trait_Good",
     "display_name": "Good", "class_name": "Trait", "target_type": "self",
     "tags": ["Personality", "Kind", "Gentle", "Compassionate"], "source": "vanilla:seed"},
    # CASP parts (canonical Sims 4 BodyType: 1=Hat, 2=Hair, 5=FullBody, 6=Top,
    # 7=Bottom, 8=Shoes, 10=Earrings, 11=Glasses, 12=Necklace, 28=FacialHair,
    # 29=Lipstick, 30=Eyeshadow, 31=Eyeliner, 32=Blush, 34=Eyebrows, 35=Eyes, 36=Socks)
    {"record": "casp", "instance": 0x0000000000010001, "name": "yfHair_LongWavy_DarkBrown",
     "display_name": "Long Wavy Dark Brown Hair", "body_type": 2, "body_type_name": "hair", "age_gender": 0x2078,
     "colors": ["dark_brown", "brown"], "styles": ["long", "wavy", "natural"], "swatch_colors": ["#3B2314"],
     "tag_labels": ["hair", "long", "wavy", "brown", "brunette", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010002, "name": "ymHair_ShortTextured_Black",
     "display_name": "Short Textured Black Hair", "body_type": 2, "body_type_name": "hair", "age_gender": 0x1078,
     "colors": ["black"], "styles": ["short", "classic"], "swatch_colors": ["#141414"],
     "tag_labels": ["hair", "short", "black", "male"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010003, "name": "yfTop_CozyCardigan_Cream",
     "display_name": "Cozy Cream Cardigan", "body_type": 6, "body_type_name": "top", "age_gender": 0x2078,
     "colors": ["cream", "white"], "styles": ["cozy", "casual", "cardigan"], "outfit_categories": ["everyday", "coldweather"],
     "swatch_colors": ["#F5ECD7"],
     "tag_labels": ["top", "cardigan", "sweater", "cream", "casual", "everyday", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010004, "name": "yfBottom_DenimJeans_Blue",
     "display_name": "Blue Denim Jeans", "body_type": 7, "body_type_name": "bottom", "age_gender": 0x2078,
     "colors": ["blue"], "styles": ["denim", "casual", "jeans"], "outfit_categories": ["everyday"],
     "swatch_colors": ["#325B84"],
     "tag_labels": ["bottom", "jeans", "denim", "blue", "casual", "everyday", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010005, "name": "yfShoes_AnkleBoots_Leather",
     "display_name": "Leather Ankle Boots", "body_type": 8, "body_type_name": "shoes", "age_gender": 0x2078,
     "colors": ["brown", "black"], "styles": ["boots", "leather", "casual"], "outfit_categories": ["everyday", "formal", "coldweather"],
     "swatch_colors": ["#4E3122"],
     "tag_labels": ["shoes", "boots", "leather", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010006, "name": "yuEyes_HazelGreen",
     "display_name": "Hazel Green Eyes", "body_type": 35, "body_type_name": "eyes", "age_gender": 0x3078,
     "colors": ["hazel", "green"], "swatch_colors": ["#6B7A40"],
     "tag_labels": ["eyes", "hazel", "green"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010007, "name": "yfBody_EveningGown_Black",
     "display_name": "Black Satin Evening Gown", "body_type": 5, "body_type_name": "full_body", "age_gender": 0x2078,
     "colors": ["black"], "styles": ["formal", "elegant", "gown", "dress"], "outfit_categories": ["formal", "party"],
     "swatch_colors": ["#111111"],
     "tag_labels": ["full_body", "dress", "gown", "formal", "party", "black", "elegant", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010008, "name": "yuHat_WoolBeanie_Gray",
     "display_name": "Gray Wool Beanie", "body_type": 1, "body_type_name": "hat", "age_gender": 0x3078,
     "colors": ["gray"], "styles": ["casual", "cozy"], "outfit_categories": ["everyday", "coldweather"],
     "swatch_colors": ["#7A7D82"],
     "tag_labels": ["hat", "beanie", "gray", "coldweather", "casual"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010009, "name": "yuGlasses_RoundGold",
     "display_name": "Round Gold Glasses", "body_type": 11, "body_type_name": "glasses", "age_gender": 0x3078,
     "colors": ["gold"], "styles": ["classic", "hipster"], "outfit_categories": ["everyday", "formal"],
     "swatch_colors": ["#C7A24B"],
     "tag_labels": ["glasses", "round", "gold", "eyewear"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x000000000001000A, "name": "yuEyebrows_SoftArch_DarkBrown",
     "display_name": "Soft Arch Dark Brown Eyebrows", "body_type": 34, "body_type_name": "eyebrows", "age_gender": 0x3078,
     "colors": ["dark_brown", "brown"], "styles": ["natural"], "swatch_colors": ["#3A2418"],
     "tag_labels": ["eyebrows", "brows", "dark_brown", "natural"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x000000000001000B, "name": "yfMakeupLipstick_RoseMatte",
     "display_name": "Rose Matte Lipstick", "body_type": 29, "body_type_name": "lipstick", "age_gender": 0x2078,
     "colors": ["rose", "pink"], "styles": ["matte", "natural"], "outfit_categories": ["everyday", "formal", "party"],
     "swatch_colors": ["#A64B5F"],
     "tag_labels": ["lipstick", "makeup", "rose", "pink", "matte"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x000000000001000C, "name": "yfMakeupEyeshadow_WarmBronze",
     "display_name": "Warm Bronze Eyeshadow", "body_type": 30, "body_type_name": "eyeshadow", "age_gender": 0x2078,
     "colors": ["brown", "gold"], "styles": ["natural", "elegant"], "outfit_categories": ["everyday", "formal", "party"],
     "swatch_colors": ["#8C6239"],
     "tag_labels": ["eyeshadow", "makeup", "bronze", "brown"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x000000000001000D, "name": "yfMakeupEyeliner_ClassicBlack",
     "display_name": "Classic Black Eyeliner", "body_type": 31, "body_type_name": "eyeliner", "age_gender": 0x2078,
     "colors": ["black"], "styles": ["classic"], "outfit_categories": ["everyday", "formal", "party"],
     "swatch_colors": ["#101010"],
     "tag_labels": ["eyeliner", "makeup", "black", "classic"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x000000000001000E, "name": "yfMakeupBlush_SoftPeach",
     "display_name": "Soft Peach Blush", "body_type": 32, "body_type_name": "blush", "age_gender": 0x2078,
     "colors": ["pink", "coral"], "styles": ["natural"], "outfit_categories": ["everyday", "formal", "party"],
     "swatch_colors": ["#E59882"],
     "tag_labels": ["blush", "makeup", "peach", "pink"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x000000000001000F, "name": "yuSocks_CottonCrew_White",
     "display_name": "White Cotton Crew Socks", "body_type": 36, "body_type_name": "socks", "age_gender": 0x3078,
     "colors": ["white"], "styles": ["basic", "casual", "sporty"], "outfit_categories": ["everyday", "athletic", "sleep"],
     "swatch_colors": ["#F2F2F2"],
     "tag_labels": ["socks", "white", "cotton", "casual", "athletic"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010010, "name": "yfEarrings_PearlStuds",
     "display_name": "Pearl Stud Earrings", "body_type": 10, "body_type_name": "earrings", "age_gender": 0x2078,
     "colors": ["white"], "styles": ["classic", "elegant"], "outfit_categories": ["everyday", "formal", "party"],
     "swatch_colors": ["#EFECE6"],
     "tag_labels": ["earrings", "pearl", "accessories", "formal"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010011, "name": "yfNecklace_FineGoldChain",
     "display_name": "Fine Gold Chain Necklace", "body_type": 12, "body_type_name": "necklace", "age_gender": 0x2078,
     "colors": ["gold"], "styles": ["classic", "chic"], "outfit_categories": ["everyday", "formal", "party"],
     "swatch_colors": ["#D4AF37"],
     "tag_labels": ["necklace", "gold", "accessories", "formal"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010012, "name": "ymFacialHair_ShortStubble_Black",
     "display_name": "Short Black Stubble", "body_type": 28, "body_type_name": "facial_hair", "age_gender": 0x1078,
     "colors": ["black"], "styles": ["short", "natural"], "swatch_colors": ["#181818"],
     "tag_labels": ["facial_hair", "beard", "stubble", "black", "male"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010013, "name": "yfTop_AthleticTank_Teal",
     "display_name": "Teal Athletic Tank Top", "body_type": 6, "body_type_name": "top", "age_gender": 0x2078,
     "colors": ["teal"], "styles": ["sporty"], "outfit_categories": ["athletic", "hotweather"],
     "swatch_colors": ["#2A8C82"],
     "tag_labels": ["top", "tank", "athletic", "hotweather", "teal", "sporty", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010014, "name": "yfBody_SilkPajamaSet_Navy",
     "display_name": "Navy Silk Pajama Set", "body_type": 5, "body_type_name": "full_body", "age_gender": 0x2078,
     "colors": ["navy", "blue"], "styles": ["cozy", "classic"], "outfit_categories": ["sleep"],
     "swatch_colors": ["#1E2D4F"],
     "tag_labels": ["full_body", "sleep", "pajama", "navy", "blue", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010015, "name": "yfBody_SwimsuitOnePiece_Coral",
     "display_name": "Coral One-Piece Swimsuit", "body_type": 5, "body_type_name": "full_body", "age_gender": 0x2078,
     "colors": ["coral", "pink"], "styles": ["sporty"], "outfit_categories": ["swimwear", "hotweather"],
     "swatch_colors": ["#E06D5E"],
     "tag_labels": ["full_body", "swimwear", "swimsuit", "coral", "female"], "source": "vanilla:seed"},
    {"record": "casp", "instance": 0x0000000000010016, "name": "yfBody_WoolWinterCoat_Burgundy",
     "display_name": "Burgundy Wool Winter Coat", "body_type": 5, "body_type_name": "full_body", "age_gender": 0x2078,
     "colors": ["burgundy", "red"], "styles": ["classic", "coat", "cozy"], "outfit_categories": ["coldweather"],
     "swatch_colors": ["#6B1F2A"],
     "tag_labels": ["full_body", "coldweather", "winter", "coat", "burgundy", "female"], "source": "vanilla:seed"},
]


def seed_builtin_fallback_catalog() -> int:
    """Populate starter catalog records if the catalog is currently empty."""
    if catalog_status()["items"] > 0:
        return 0
    return upsert_records(_STARTER_RECORDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sims4-st-index",
        description="Build or query the Sims 4-ST semantic tuning & CAS catalog.",
    )
    parser.add_argument("--tuning-dir", type=Path, default=None)
    parser.add_argument("--mods-dir", type=Path, default=None)
    parser.add_argument("--game-dir", type=Path, default=None)
    parser.add_argument("--catalog-jsonl", type=Path, default=None)
    parser.add_argument("--run-extractor", action="store_true")
    parser.add_argument("--no-vanilla", action="store_true")
    parser.add_argument("--seed-fallback", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--search", type=str, default=None)
    parser.add_argument("--kind", type=str, default=None)
    args = parser.parse_args(argv)

    if args.search is not None:
        print(json.dumps(search_catalog(args.search, kind=args.kind), indent=2))
        return 0

    res = build_catalog_index(
        tuning_dir=args.tuning_dir,
        mods_dir=args.mods_dir,
        game_dir=args.game_dir,
        catalog_jsonl=args.catalog_jsonl,
        run_extractor=args.run_extractor,
        include_vanilla=not args.no_vanilla,
        force=args.force,
    )
    if args.seed_fallback:
        res["seed_added"] = seed_builtin_fallback_catalog()
        res["total_items"] = catalog_status()["items"]
    print(json.dumps(res, indent=2))
    return 0 if res.get("status") == "ok" else 1
