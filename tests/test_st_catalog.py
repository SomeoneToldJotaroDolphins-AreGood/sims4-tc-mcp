"""Tests for Maxis XML tuning indexing fix, CASP tags, and semantic catalog FTS5."""

from __future__ import annotations

import json
import struct

from sims4_mcp.catalog import casp
from sims4_mcp.tuning import catalog, indexer


MAXIS_INTERACTION_XML = """<?xml version="1.0" encoding="utf-8"?>
<I c="SuperInteraction" i="interaction" m="interactions.base.super_interaction" n="si_DrinkWater_Glass" s="13328">
  <T n="display_name">0x81234567</T>
  <L n="interaction_category_tags">
    <E>Interaction_Drink</E>
    <E>Interaction_Water</E>
  </L>
  <T n="target_buff">12490</T>
</I>
"""

MAXIS_BUFF_XML = """<?xml version="1.0" encoding="utf-8"?>
<I c="Buff" i="buff" m="buffs.buff" n="buff_Hydrated" s="12490">
  <T n="buff_name">0x81234568</T>
  <T n="mood_type">Mood_Happy</T>
</I>
"""


def test_indexer_parses_real_maxis_xml(tmp_path, monkeypatch):
    tdir = tmp_path / "tuning"
    tdir.mkdir()
    (tdir / "13328.xml").write_text(MAXIS_INTERACTION_XML, encoding="utf-8")
    (tdir / "12490.xml").write_text(MAXIS_BUFF_XML, encoding="utf-8")
    monkeypatch.setenv("SIMS4_EXTRACTED_TUNING_DIR", str(tdir))

    res = indexer.build_index(force=True)
    assert res["status"] == "ok"
    assert res["tunings_indexed"] == 2

    hits = indexer.search("DrinkWater", class_filter="SuperInteraction")
    assert hits and int(hits[0]["instance"], 16) == 13328
    assert hits[0]["class"] == "SuperInteraction"

    graph = indexer.dependency_graph(12490, direction="incoming")
    assert any(int(e["from"], 16) == 13328 for e in graph["depended_by"])


def test_casp_retains_tags():
    name = "yfHair_Long"
    body = bytearray()
    body += struct.pack("<I", 1)
    body += struct.pack("<I", len(name)) + name.encode("utf-16-be")
    body += struct.pack("<fHII", 1.0, 0, 0, 0)
    body += struct.pack("<B", 0x04)
    body += struct.pack("<QI", 0, 0)
    body += struct.pack("<I", 2)
    body += struct.pack("<HHHH", 0x0041, 0x0002, 0x0050, 0x0009)
    body += struct.pack("<III", 50, 0, 0)
    body += struct.pack("<BiIi", 0, 2, 0, 0x2088)
    body += b"\x00"
    blob = struct.pack("<II", 0x20, len(body)) + bytes(body)

    part = casp.parse_casp(blob)
    assert part.tags == [(0x0041, 0x0002), (0x0050, 0x0009)]
    assert part.as_dict()["tags"] == [
        {"category": 0x0041, "value": 0x0002},
        {"category": 0x0050, "value": 0x0009},
    ]


def test_catalog_ingestion_and_search(tmp_path):
    tdir = tmp_path / "tuning"
    tdir.mkdir()
    (tdir / "13328.xml").write_text(MAXIS_INTERACTION_XML, encoding="utf-8")
    (tdir / "12490.xml").write_text(MAXIS_BUFF_XML, encoding="utf-8")

    jsonl = tmp_path / "mods_catalog.jsonl"
    records = [
        {"record": "stbl", "key": 0x81234567, "text": "Drink Refreshing Water", "source": "vanilla"},
        {"record": "stbl", "key": 0x81234568, "text": "Freshly Hydrated", "source": "vanilla"},
        {
            "record": "tuning",
            "instance": 0x80000000000000AA,
            "name": "mod_ww_kiss_neck",
            "class_name": "SocialMixerInteraction",
            "tuning_type": "interaction",
            "tags": ["Romantic", "Modded"],
            "target_type": "sim",
            "source": "mod:romance_pack.package",
        },
        {
            "record": "casp",
            "instance": 0x80000000000000BB,
            "name": "yfHair_AuburnWaves",
            "body_type": 2,
            "age_gender": 0x2088,
            "part_flags": 0x04,
            "tags": [[65, 3]],
            "tag_labels": ["hair", "auburn", "wavy"],
            "source": "mod:hair_cc.package",
        },
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    res = catalog.build_catalog_index(tuning_dir=tdir, catalog_jsonl=jsonl, force=True)
    assert res["status"] == "ok"
    assert res["total_items"] == 4

    water_hits = catalog.search_catalog("refreshing water", kind="interaction")
    assert water_hits["count"] >= 1
    assert water_hits["results"][0]["id"] == 13328
    assert water_hits["results"][0]["display_name"] == "Drink Refreshing Water"

    # High-bit 64-bit unsigned mod tuning ID must round-trip without SQLite OverflowError
    mod_hits = catalog.search_catalog("kiss neck", kind="interaction", source="romance_pack")
    assert mod_hits["count"] == 1
    assert mod_hits["results"][0]["id"] == 0x80000000000000AA

    casp_hits = catalog.search_catalog("auburn", kind="casp", body_type=2, age_gender=0x2010)
    assert casp_hits["count"] == 1
    assert casp_hits["results"][0]["id"] == 0x80000000000000BB

    # Mismatched age_gender filter excludes the female part
    male_hits = catalog.search_catalog("auburn", kind="casp", body_type=2, age_gender=0x1000)
    assert male_hits["count"] == 0
