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
            "age_gender": 0x2078,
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


def test_catalog_excludes_situation_goals_and_ranks_exact_bed_sit(tmp_path):
    tdir = tmp_path / "tuning"
    tdir.mkdir()
    (tdir / "13328.xml").write_text(MAXIS_INTERACTION_XML, encoding="utf-8")
    (tdir / "112922.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<I c="SituationGoalObjectInteraction" i="situation_goal" m="situations.situation_goal_object_interaction" n="situationGoalObjectInteraction_SitBed" s="112922">
  <T n="display_name">0x81234569</T>
</I>
""",
        encoding="utf-8",
    )
    assert catalog.extract_catalog_record_from_xml(tdir / "112922.xml") is None

    (tdir / "288609.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<I c="SuperInteraction" i="interaction" m="interactions.base.super_interaction" n="seating_Sit_Bed_YAE" s="288609">
  <L n="interaction_category_tags">
    <E>Interaction_Sit</E>
    <E>BED</E>
    <E>YOUNGADULT</E>
  </L>
</I>
""",
        encoding="utf-8",
    )
    (tdir / "74779.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<I c="SuperInteraction" i="interaction" m="interactions.base.super_interaction" n="seating_Sit_single" s="74779">
  <L n="interaction_category_tags">
    <E>Interaction_Sit</E>
  </L>
</I>
""",
        encoding="utf-8",
    )
    (tdir / "99001.xml").write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<I c="SuperInteraction" i="interaction" m="interactions.base.super_interaction" n="situation_Watcher_Talk" s="99001">
  <L n="interaction_category_tags">
    <E>Interaction_Social</E>
  </L>
</I>
""",
        encoding="utf-8",
    )

    res = catalog.build_catalog_index(tuning_dir=tdir, force=True)
    assert res["status"] == "ok"

    # Even if a legacy DB had a SituationGoal row, search_catalog filters it out
    catalog.upsert_records([{
        "record": "tuning",
        "kind": "interaction",
        "instance": 112922,
        "name": "situationGoalObjectInteraction_Sit",
        "class_name": "SituationGoalObjectInteraction",
        "target_type": "object",
        "tags": ["Sit"],
        "source": "vanilla",
    }])
    sit_hits = catalog.search_catalog("sit", kind="interaction", limit=5)
    names = [h["name"] for h in sit_hits["results"]]
    assert "situationGoalObjectInteraction_Sit" not in names
    assert any(n.startswith("seating_Sit") for n in names[:2])

    bed_hits = catalog.search_catalog("I sit at my bed", kind="interaction", limit=5)
    assert bed_hits["count"] >= 1
    assert bed_hits["results"][0]["id"] == 288609


def test_catalog_fts_uses_primary_key_index_and_multiword_or(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    assert catalog.seed_builtin_fallback_catalog() > 0

    conn = catalog._connect(readonly=True)
    try:
        sql, params = catalog._build_fts_sql('"smile" OR "chat" OR "hug" OR "sit"', kind="interaction", fetch_cap=20)
        plan = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    finally:
        conn.close()

    plan_text = " | ".join(str(row) for row in plan)
    assert "sqlite_autoindex_catalog_items_1" in plan_text
    assert "idx_catalog_kind" not in plan_text

    hits = catalog.search_catalog("smile chat hug flirt wave nod sit drink", kind="interaction", limit=10)
    assert hits["count"] >= 5
    assert catalog.catalog_status()["indexed"] is True


def test_is_playable_interaction_hit_filters_context_locked_kisses():
    assert "try" in catalog._QUERY_STOP_WORDS
    blocked = [
        {"name": "reaction_Jealousy_Kiss_LovedOne", "class": "SuperInteraction"},
        {"name": "crib_Socials_KissGoodnight", "class": "SuperInteraction"},
        {"name": "Wedding_BrideGroom_Kiss_Auto", "class": "SocialMixerInteraction"},
        {"name": "mixer_social_SitIntimate_Kiss_targeted_looping", "class": "SocialMixerInteraction"},
        {"name": "socialMixerInteraction_PairedDancing_UserDirected_Kiss", "class": "SocialMixerInteraction"},
    ]
    for hit in blocked:
        assert catalog.is_playable_interaction_hit(hit, query_text="I try to kiss her") is False

    allowed = [
        {"name": "mixer_social_Kiss_targeted_romance_middleScore", "class": "SocialMixerInteraction"},
        {"name": "mixer_social_KissCheek_targeted_romance_alwaysOn", "class": "SocialMixerInteraction"},
        {"name": "mixer_social_PassionateKiss_targeted_romance_emotionSpecific", "class": "SocialMixerInteraction"},
    ]
    for hit in allowed:
        assert catalog.is_playable_interaction_hit(hit, query_text="I try to kiss her") is True


def test_legacy_fts_rowid_migration_and_update_dedup(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    conn = catalog._connect()
    try:
        # Simulate a legacy DB without fts_rowid_sync metadata and misaligned FTS rowid (999)
        conn.execute(
            "INSERT INTO catalog_items"
            "(kind, item_id, name, display_name, class_name, target_type, tags_json, meta_json, source)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("casp", 42, "yfHair_Old", "Old Hair", "CASPart", "cas", '["hair"]', '{"body_type": 2}', "mod:a.package"),
        )
        conn.execute(
            "INSERT INTO catalog_fts(rowid, kind, item_id, name, display_name, tokens, tags, source)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (999, "casp", "42", "yfHair_Old", "Old Hair", "yf hair old", "hair", "mod:a.package"),
        )
        conn.execute("DELETE FROM catalog_meta WHERE key = 'fts_rowid_sync'")
        conn.commit()
    finally:
        conn.close()

    # Upsert updated record with same (kind, item_id) -> must migrate & replace without duplicate FTS row
    catalog.upsert_records([{
        "record": "casp",
        "instance": 42,
        "name": "yfHair_New",
        "body_type": 2,
        "source": "mod:a.package",
    }])

    conn = catalog._connect(readonly=True)
    try:
        fts_count = conn.execute("SELECT COUNT(*) FROM catalog_fts").fetchone()[0]
        assert fts_count == 1
        meta_val = conn.execute(
            "SELECT value FROM catalog_meta WHERE key = ?",
            (catalog._FTS_ROWID_SYNC_META_KEY,),
        ).fetchone()
        assert meta_val is not None and meta_val[0] == catalog._FTS_ROWID_SYNC_VERSION
    finally:
        conn.close()

    assert catalog.search_catalog("old", kind="casp")["count"] == 0
    hits = catalog.search_catalog("new", kind="casp")
    assert hits["count"] == 1
    assert hits["results"][0]["name"] == "yfHair_New"


def test_bulk_jsonl_streaming_fast_and_reports_progress(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    jsonl = tmp_path / "bulk.jsonl"
    with jsonl.open("w", encoding="utf-8") as fh:
        for i in range(500):
            fh.write(json.dumps({
                "record": "stbl",
                "key": 0x90000000 + i,
                "text": f"String {i}",
                "source": "vanilla:base",
            }) + "\n")
        for i in range(2500):
            fh.write(json.dumps({
                "record": "casp",
                "instance": 0x8000000000000000 + i,
                "name": f"yfHair_Bulk_{i}",
                "body_type": 2,
                "age_gender": 0x2078,
                "part_title_key": 0x90000000 + (i % 500),
                "source": "vanilla:base",
            }) + "\n")

    phases: list[str] = []
    t0 = time.monotonic()
    res = catalog.build_catalog_index(
        catalog_jsonl=jsonl,
        force=True,
        progress_cb=lambda p: phases.append(str(p.get("phase"))),
    )
    elapsed = time.monotonic() - t0
    assert res["status"] == "ok"
    assert res["stbl_loaded"] == 500
    assert res["jsonl_items_loaded"] == 2500
    assert res["total_items"] == 2500
    assert elapsed < 5.0
    assert "clearing" in phases
    assert "ingesting_stbl" in phases
    assert "ingesting_items" in phases
    assert phases[-1] == "done"

    # Re-ingest same JSONL -> no duplicates in catalog_fts
    res2 = catalog.build_catalog_index(catalog_jsonl=jsonl, force=False)
    assert res2["total_items"] == 2500
    conn = catalog._connect(readonly=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM catalog_fts").fetchone()[0] == 2500
    finally:
        conn.close()


def test_search_catalog_sql_filters_prevent_age_gender_starvation(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    records = []
    # Flood with 150 child/male/hidden hair parts that would starve a post-LIMIT filter
    for i in range(150):
        records.append({
            "record": "casp",
            "instance": 0x5000 + i,
            "name": f"cmHair_Child_{i}",
            "body_type": 2,
            "age_gender": 0x1004,  # male child
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        })
    # Add 2 YA female UI hair parts at the end
    for i in range(2):
        records.append({
            "record": "casp",
            "instance": 0x9000 + i,
            "name": f"yfHair_LongWavy_{i}",
            "body_type": 2,
            "age_gender": 0x2010,  # female young adult
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        })
    # Add a non-human (pet) part and hidden part with YA female flags
    records.append({
        "record": "casp",
        "instance": 0x9100,
        "name": "yfHair_PetFur",
        "body_type": 2,
        "age_gender": 0x2010,
        "species": 2,
        "show_in_ui": True,
        "source": "vanilla:base",
    })
    records.append({
        "record": "casp",
        "instance": 0x9101,
        "name": "yfHair_HiddenDev",
        "body_type": 2,
        "age_gender": 0x2010,
        "species": 1,
        "show_in_ui": False,
        "source": "vanilla:base",
    })
    catalog.upsert_records(records)

    hits = catalog.search_catalog(
        "hair",
        kind="casp",
        body_type=2,
        age_gender=0x2010,
        human_only=True,
        ui_only=True,
        limit=5,
    )
    assert hits["count"] == 2
    assert {h["id"] for h in hits["results"]} == {0x9000, 0x9001}

    # Empty-query structured lookup works cleanly too
    empty_hits = catalog.search_catalog(
        "",
        kind="casp",
        body_type=2,
        age_gender=0x2010,
        human_only=True,
        ui_only=True,
        limit=5,
    )
    assert empty_hits["count"] == 2
    assert {h["id"] for h in empty_hits["results"]} == {0x9000, 0x9001}


def test_is_playable_interaction_hit_filters_animal_debug_and_terrain_noise():
    bad_hits = [
        {"id": 259665, "name": "Fox_Walk_ToPoint", "display_name": "Walk", "class": "SuperInteraction", "tags": ["Actor", "FOX", "Object"]},
        {"id": 331413, "name": "foalInteractions_FoalToHorse_CanterTowards", "display_name": "Canter Towards", "class": "SuperInteraction", "tags": ["TargetSim", "HORSE"]},
        {"id": 311436, "name": "groupWalkingTrail_walkSolo_walk_arboretum", "display_name": "Walk Around the Arboretum", "class": "SuperInteraction", "tags": ["Actor", "Object"]},
        {"id": 312457, "name": "waypoint_GroupWalkingTrail_solo_powerWalk", "display_name": "Power Walk", "class": "WaypointInteraction", "tags": ["Actor"]},
        {"id": 113324, "name": "collapsedSim_WalkInside", "display_name": "Collapsed Sim Walk Inside", "class": "SuperInteraction", "tags": ["Actor"]},
        {"id": 287851, "name": "terrain-gohere_Werewolf_Scavenge", "display_name": "Scavenge Ground", "class": "GoHereSuperInteraction", "tags": ["PICK_TERRAIN"]},
        {"id": 396427, "name": "sI_HobbyClass_ListenToLecture_PipeOrgan", "display_name": "**DEBUG**", "class": "SuperInteraction", "tags": ["TargetSim"]},
        {"id": 165486, "name": "some_interaction", "display_name": "Something", "class": "SuperInteraction", "tags": ["INVALID", "Actor"]},
    ]
    for hit in bad_hits:
        assert catalog.is_playable_interaction_hit(hit, actor_age="YOUNGADULT", query_text="walk towards") is False, hit["name"]

    # Valid human interactions stay allowed
    good_hits = [
        {"id": 13998, "name": "sim_Chat", "display_name": "Chat", "class": "SocialSuperInteraction", "tags": ["Friendly"]},
        {"id": 13983, "name": "sim-stand", "display_name": "Stand Up", "class": "StandSuperInteraction", "tags": ["Actor"]},
        {"id": 31564, "name": "sit_On_Sofa", "display_name": "Sit", "class": "SuperInteraction", "tags": ["Sit", "Sofa"]},
    ]
    for hit in good_hits:
        assert catalog.is_playable_interaction_hit(hit, actor_age="YOUNGADULT", query_text="sit stand chat") is True, hit["name"]


def test_is_playable_filters_beeswarm_terrain_and_cooldown_buffs():
    for bad in (
        {"id": 190211, "name": "beeSwarm_Self_Attack_Laugh", "display_name": "Laugh Maniacally", "class": "SuperInteraction", "tags": ["Actor", "Object"]},
        {"id": 129589, "name": "terrain-sitHere_andChat", "display_name": "Sit and Chat Here", "class": "GoHereSuperInteraction", "tags": ["Actor", "Object"]},
    ):
        assert catalog.is_playable_interaction_hit(bad, actor_age="YOUNGADULT", query_text="I laugh sit") is False, bad["name"]

    assert catalog.is_playable_buff_hit({"id": 215939, "name": "buff_Sim_Social_Hug_Cooldown"}, query_text="I hug you") is False
    assert catalog.is_playable_buff_hit({"id": 10655, "name": "Buff_CoreSocial_Happy"}, query_text="I hug you") is True

