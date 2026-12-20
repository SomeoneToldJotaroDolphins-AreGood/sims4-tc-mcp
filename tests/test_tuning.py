"""Tuning FTS5 index and dependency graph tests."""

import pytest

from sims4_mcp.tuning import indexer

BUFF_XML = """<Buff xmlns="http://www.maxis.com/schema/xmlTuning"
 xmlns:i="http://www.nra3d.com/Sims" n="buff_test" s="buff_test"
 i:id="0x111"><T n="duration" value="0x222"/></Buff>"""

INTER_XML = """<I xmlns="http://www.maxis.com/schema/xmlTuning"
 n="interaction_test" s="interaction_test"><T n="buff" value="0x111"/>
 <T n="loot" value="0x333"/></I>"""


@pytest.fixture()
def corpus(tmp_path, monkeypatch):
    root = tmp_path / "tuning"
    root.mkdir()
    (root / "buff.xml").write_text(BUFF_XML)
    (root / "inter.xml").write_text(INTER_XML)
    monkeypatch.setenv("SIMS4_EXTRACTED_TUNING_DIR", str(root))
    return root


def test_build_index_counts_tunings(corpus):
    result = indexer.build_index()
    assert result["status"] == "ok"
    assert result["tunings_indexed"] == 2


def test_incremental_skips_unchanged(corpus):
    indexer.build_index()
    again = indexer.build_index()
    assert again["files_processed"] == 0
    forced = indexer.build_index(force=True)
    assert forced["files_processed"] == 2


def test_search_and_read(corpus):
    indexer.build_index()
    hits = indexer.search("buff_test")
    assert hits and hits[0]["instance"].endswith("0111")
    row = indexer.read_tuning(0x111)
    assert row["class"] == "Buff"
    assert "buff_test" in row["xml"]


def test_class_filter(corpus):
    indexer.build_index()
    assert indexer.search("test", class_filter="Buff")
    assert indexer.search("test", class_filter="LootActions") == []


def test_dependency_graph_both_directions(corpus):
    indexer.build_index()
    graph = indexer.dependency_graph(0x111, "both")
    outgoing = {e["to"] for e in graph["depends_on"]}
    incoming = {e["from"] for e in graph["depended_by"]}
    assert "0x0000000000000222" in outgoing
    assert incoming  # the interaction references the buff


def test_direction_filtering(corpus):
    indexer.build_index()
    only_out = indexer.dependency_graph(0x111, "outgoing")
    assert "depends_on" in only_out and "depended_by" not in only_out


def test_unconfigured_reports_hint(monkeypatch):
    monkeypatch.delenv("SIMS4_EXTRACTED_TUNING_DIR", raising=False)
    result = indexer.build_index()
    assert result["status"] == "unconfigured"
    assert "hint" in result


def test_unsigned_64bit_instance_roundtrip(tmp_path, monkeypatch):
    """High-bit 64-bit tuning IDs (>= 2^63) must not raise SQLite OverflowError."""
    root = tmp_path / "tuning_u64"
    root.mkdir()
    high_id = 0x8000000000000001
    high_dec_target = 0x9000000000000002
    high_ref_target = 0xFFFFFFFFFFFFFFFE
    (root / "high_parent.xml").write_text(
        f'<I c="Interaction" i="interaction" n="u64_parent" s="{high_id}">'
        f'<T n="loot">{high_dec_target}</T>'
        f'<T n="buff" value="0x{high_ref_target:016X}"/>'
        f"</I>"
    )
    (root / "high_child.xml").write_text(
        f'<I c="LootActions" i="action" n="u64_child" s="{high_dec_target}">'
        f'<T n="flag">true</T></I>'
    )
    monkeypatch.setenv("SIMS4_EXTRACTED_TUNING_DIR", str(root))

    res = indexer.build_index(force=True)
    assert res["status"] == "ok"
    assert res["tunings_indexed"] == 2

    hits = indexer.search("u64_parent")
    assert len(hits) == 1
    assert hits[0]["instance"] == "0x8000000000000001"

    doc = indexer.read_tuning(high_id)
    assert doc is not None
    assert doc["instance"] == "0x8000000000000001"
    assert doc["class"] == "Interaction"

    graph = indexer.dependency_graph(high_dec_target, "both")
    assert graph["root"]["instance"] == "0x9000000000000002"
    assert graph["root"]["name"] == "u64_child"
    assert {e["from"] for e in graph["depended_by"]} == {"0x8000000000000001"}

    out_graph = indexer.dependency_graph(high_id, "outgoing")
    assert {e["to"] for e in out_graph["depends_on"]} == {
        "0x9000000000000002",
        "0xFFFFFFFFFFFFFFFE",
    }


def test_indexer_skips_enum_tags_and_quotes_fts_keywords(tmp_path, monkeypatch):
    root = tmp_path / "tuning_enum"
    root.mkdir()
    (root / "doc.xml").write_text(
        '<I c="Buff" i="buff" n="buff_enum_check" s="12345">'
        '<E n="enum_val">SOME_VALUE</E>'
        '<T n="flag">true</T></I>'
    )
    monkeypatch.setenv("SIMS4_EXTRACTED_TUNING_DIR", str(root))

    res = indexer.build_index(force=True)
    assert res["tunings_indexed"] == 1
    assert indexer.search("OR") == []
    assert indexer.search("NOT") == []
    assert len(indexer.search("buff_enum_check")) == 1


def test_catalog_signed_i64_lookup_and_sql_color_pushdown(tmp_path, monkeypatch):
    from sims4_mcp.tuning import catalog

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    high_u64 = 0x9000000000000010
    high_i64 = high_u64 - 0x10000000000000000

    records = [
        {
            "record": "casp",
            "instance": 1000 + i,
            "name": f"yfTop_Basic_{i}",
            "display_name": f"Basic Blue Top {i}",
            "body_type": 6,
            "body_type_name": "top",
            "age_gender": 0x2078,
            "colors": ["blue"],
            "outfit_categories": ["everyday"],
            "tag_labels": ["top", "blue", "everyday"],
            "source": "test",
        }
        for i in range(150)
    ]
    records.append({
        "record": "casp",
        "instance": high_u64,
        "name": "yfTop_Gala_Crimson",
        "display_name": "Crimson Gala Top",
        "body_type": 6,
        "body_type_name": "top",
        "age_gender": 0x2078,
        "colors": ["crimson"],
        "outfit_categories": ["formal"],
        "tag_labels": ["top", "crimson", "formal"],
        "source": "test",
    })
    catalog.upsert_records(records)

    looked = catalog.lookup_items_by_ids([high_i64], kind="casp")
    assert high_u64 in looked
    assert looked[high_u64]["name"] == "yfTop_Gala_Crimson"

    hits = catalog.search_catalog(
        "top",
        kind="casp",
        body_type=6,
        color="crimson",
        outfit_category="formal",
        limit=4,
    )
    assert any(int(item["id"]) == high_u64 for item in hits["results"])
