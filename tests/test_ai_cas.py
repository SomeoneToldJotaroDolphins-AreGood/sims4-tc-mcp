"""Tests for AI-driven CAS editing across catalog, facial sliders, Tray importer, bridge mod, MCP, and daemon."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import types
from pathlib import Path

from sims4_mcp import server
from sims4_mcp.roleplay import cards, facial, tray
from sims4_mcp.roleplay.daemon import RoleplayDaemon
from sims4_mcp.roleplay.hud import HUDClient
from sims4_mcp.tuning import catalog


def _write_test_card(home: Path, card_id: str = "elena", name: str = "Elena Vance") -> Path:
    chars = home / "characters"
    chars.mkdir(parents=True, exist_ok=True)
    card_path = chars / f"{card_id}.json"
    card_path.write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "data": {
                "name": name,
                "description": "Sharp-eyed archivist who prefers dark formal gowns, gold jewelry, and subtle rose lipstick.",
                "personality": "Analytical, warm, composed",
                "tags": ["bookworm", "romantic"],
            },
        }),
        encoding="utf-8",
    )
    sidecar_path = chars / f"{card_id}.sims4.json"
    sidecar_path.write_text(
        json.dumps({
            "age": "young_adult",
            "gender": "female",
            "appearance_tags": ["long", "wavy", "brown", "hair", "glasses", "eyebrows"],
            "trait_hints": ["Bookworm", "Romantic"],
            "reuse_existing": True,
        }),
        encoding="utf-8",
    )
    return card_path


def _build_fake_outfit_list_bytes(outfits: list[tuple[int, list[int], list[int]]]) -> bytes:
    """Build valid Outfits_pb2.OutfitList wire bytes: [(category, part_ids, body_types), ...]."""
    root = bytearray()
    for idx, (cat_int, part_ids, body_types) in enumerate(outfits):
        msg = bytearray()
        msg.extend(facial.encode_varint_field(1, 1000 + idx))
        msg.extend(facial.encode_varint_field(2, cat_int))
        parts_msg = bytearray()
        for pid in part_ids:
            parts_msg.extend(facial.encode_varint_field(1, pid))
        msg.extend(facial.encode_bytes_field(5, bytes(parts_msg)))
        bt_msg = bytearray()
        for bt in body_types:
            bt_msg.extend(facial.encode_varint_field(1, bt))
        msg.extend(facial.encode_bytes_field(7, bytes(bt_msg)))
        root.extend(facial.encode_bytes_field(1, bytes(msg)))
    return bytes(root)


def _build_fake_tray_bundle(tray_dir: Path, tray_id: str = "0x00000000!0x000000000000beef") -> dict[str, Path]:
    tray_dir.mkdir(parents=True, exist_ok=True)
    # 1. Facial customization blob
    raw_face = facial.encode_facial_attributes({
        "sculpts": [0x1122334455667788],
        "face_modifiers": [{"key": 0xAABBCCDD, "amount": 0.42}],
        "body_modifiers": [{"key": 0x12345678, "amount": 0.15}],
    })
    # 2. Outfits blob (EVERYDAY + FORMAL)
    raw_outfits = _build_fake_outfit_list_bytes([
        (0, [0x10001, 0x10003, 0x10004, 0x10005, 0x10006], [2, 6, 7, 8, 35]),
        (1, [0x10001, 0x10007, 0x10005, 0x1000B], [2, 5, 8, 29]),
    ])
    # 3. FileSerialization_pb2.SimData protobuf message (real EA field numbers)
    sim_msg = bytearray()
    sim_msg.extend(facial.encode_fixed64_field(1, 777001))
    sim_msg.extend(facial.encode_string_field(5, "Clara"))
    sim_msg.extend(facial.encode_string_field(6, "Beaumont"))
    sim_msg.extend(facial.encode_varint_field(7, 0x2000))  # female
    sim_msg.extend(facial.encode_varint_field(8, 0x0010))  # young_adult
    sim_msg.extend(facial.encode_float_field(9, 0.72))  # voice_pitch
    sim_msg.extend(facial.encode_varint_field(10, 54321))  # skin_tone
    sim_msg.extend(facial.encode_varint_field(11, 3))  # voice_actor
    sim_msg.extend(facial.encode_string_field(12, "0.25,0.6"))  # physique
    sim_msg.extend(facial.encode_bytes_field(18, raw_face))  # facial_attr
    sim_msg.extend(facial.encode_bytes_field(21, raw_outfits))  # outfits
    sim_msg.extend(facial.encode_bytes_field(28, b"fake_genetics"))  # genetic_data
    sim_msg.extend(facial.encode_varint_field(54, 0))  # voice_effect
    sim_msg.extend(facial.encode_float_field(67, -0.15))  # skin_tone_val_shift

    hh_payload = facial.encode_bytes_field(1, bytes(sim_msg))
    hh_bytes = struct.pack("<II", 1, len(hh_payload)) + hh_payload
    hh_path = tray_dir / f"{tray_id}.householdbinary"
    hh_path.write_bytes(hh_bytes)

    # 4. Exchange_pb2.TrayItem metadata (hh_metadata.sim_data=2; TraySimMetadata: 3=first, 4=last, 5=id, 6=gender, 9=age)
    sim_meta = (
        facial.encode_string_field(3, "Clara")
        + facial.encode_string_field(4, "Beaumont")
        + facial.encode_varint_field(5, 777001)
        + facial.encode_varint_field(6, 0x2000)
        + facial.encode_varint_field(9, 0x0010)
    )
    hh_meta = facial.encode_bytes_field(2, sim_meta)
    spec_data = facial.encode_bytes_field(2, hh_meta)
    item_payload = (
        facial.encode_fixed64_field(1, 0xBEEF)
        + facial.encode_varint_field(2, 1)
        + facial.encode_string_field(4, "Beaumont Household")
        + facial.encode_string_field(5, "Hand-crafted base Sim")
        + facial.encode_string_field(7, "Creator")
        + facial.encode_bytes_field(10, spec_data)
    )
    item_path = tray_dir / f"{tray_id}.trayitem"
    item_path.write_bytes(struct.pack("<II", 1, len(item_payload)) + item_payload)

    # 5. .sgi thumbnail container (embedded JPEG signature after small header)
    sgi_path = tray_dir / f"{tray_id}.sgi"
    sgi_path.write_bytes(b"TS4T" + b"\x00\x00\x00\x00" + b"\xff\xd8\xff\xe0FAKEJPEG")
    return {"trayitem": item_path, "householdbinary": hh_path, "sgi": sgi_path}


def test_facial_codec_roundtrip_merge_and_unknown_fields():
    unknown_chunk = facial.encode_varint_field(9, 123456)
    base_bytes = (
        facial.encode_varint_field(1, 0x1010)
        + facial.encode_bytes_field(2, facial.encode_varint_field(1, 0xAAAA) + facial.encode_float_field(2, 0.25))
        + facial.encode_bytes_field(3, facial.encode_varint_field(1, 0xBBBB) + facial.encode_float_field(2, 0.5))
        + unknown_chunk
    )
    decoded = facial.decode_facial_attributes(base_bytes)
    assert decoded["sculpts"] == [0x1010]
    assert decoded["face_modifiers"][0]["key"] == 0xAAAA
    assert abs(decoded["face_modifiers"][0]["amount"] - 0.25) < 1e-5
    assert decoded["body_modifiers"][0]["key"] == 0xBBBB
    assert "unknown_fields_b64" in decoded

    merged_bytes, merged = facial.merge_facial_attributes_bytes(
        base_bytes,
        {
            "face_modifiers": [
                {"hex_key": "0xAAAA", "amount": 0.75},
                {"key": 0xCCCC, "amount": -0.3},
            ],
            "body_modifiers": [{"key": 0xBBBB, "amount": None}],
        },
    )
    assert merged["sculpts"] == [0x1010]
    assert len(merged["face_modifiers"]) == 2
    assert merged["body_modifiers"] == []
    re_decoded = facial.decode_facial_attributes(merged_bytes)
    assert re_decoded["unknown_fields_b64"] == decoded["unknown_fields_b64"]
    face_map = {m["key"]: m["amount"] for m in re_decoded["face_modifiers"]}
    assert abs(face_map[0xAAAA] - 0.75) < 1e-5
    assert abs(face_map[0xCCCC] - (-0.3)) < 1e-5


def test_catalog_casp_extended_metadata_and_filters(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMS4_MCP_CACHE_DIR", str(tmp_path / "cache"))
    added = catalog.seed_builtin_fallback_catalog()
    assert added > 0

    # Verify canonical BodyType numbers in seed catalog (shoes=8, eyes=35)
    shoes = catalog.search_catalog("boots", kind="casp", body_type_name="shoes")
    assert shoes["count"] >= 1
    assert shoes["results"][0]["meta"]["body_type"] == 8
    assert shoes["results"][0]["meta"]["body_type_name"] == "shoes"

    eyes = catalog.search_catalog("hazel", kind="casp", body_type_name="eyes")
    assert eyes["count"] >= 1
    assert eyes["results"][0]["meta"]["body_type"] == 35

    formal_black = catalog.search_catalog("gown", kind="casp", outfit_category="formal", color="black")
    assert formal_black["count"] == 1
    assert formal_black["results"][0]["meta"]["swatch_colors"] == ["#111111"]

    makeup = catalog.search_catalog("lipstick", kind="casp", body_type_name="lipstick")
    assert makeup["count"] == 1
    assert makeup["results"][0]["meta"]["body_type"] == 29

    # Test JSONL ingestion with vanilla:EP01 source & swatch_colors
    jsonl = tmp_path / "casp.jsonl"
    jsonl.write_text(
        json.dumps({
            "record": "casp",
            "instance": 0x0000000000099999,
            "name": "yfTop_VelvetBlazer_Emerald",
            "body_type": 6,
            "body_type_name": "top",
            "age_gender": 0x2010,
            "colors": ["green"],
            "styles": ["formal", "elegant"],
            "outfit_categories": ["formal", "party"],
            "swatch_colors": ["#0A5C36"],
            "simoleon_price": 180,
            "source": "vanilla:EP01",
        }) + "\n",
        encoding="utf-8",
    )
    catalog.build_catalog_index(catalog_jsonl=jsonl, force=False)
    hit = catalog.search_catalog("emerald blazer", kind="casp", source="vanilla:EP01", outfit_category="formal", color="green")
    assert hit["count"] == 1
    assert hit["results"][0]["meta"]["swatch_colors"] == ["#0A5C36"]
    assert hit["results"][0]["meta"]["simoleon_price"] == 180

    # Verify build_catalog_index passes --include-vanilla and --game-dir to extractor
    captured_cmds: list[list[str]] = []
    mods_dir = tmp_path / "Mods"
    mods_dir.mkdir()
    game_dir = tmp_path / "The Sims 4"
    game_dir.mkdir()
    monkeypatch.setattr(catalog.setup, "extractor_command", lambda: ["fake-ts4-extract"])

    class _FakeProc:
        returncode = 0
        stdout = "{}"
        stderr = ""

    def _fake_run(cmd, **_kw):
        captured_cmds.append(cmd)
        out_idx = cmd.index("--export-catalog") + 1
        Path(cmd[out_idx]).write_text("", encoding="utf-8")
        return _FakeProc()

    monkeypatch.setattr(catalog.subprocess, "run", _fake_run)
    res = catalog.build_catalog_index(mods_dir=mods_dir, game_dir=game_dir, run_extractor=True, include_vanilla=True)
    assert res["status"] == "ok"
    assert res["extractor_ran"] is True
    assert "--mods-dir" in captured_cmds[0]
    assert "--game-dir" in captured_cmds[0]
    assert str(game_dir) in captured_cmds[0]


def test_tray_listing_and_import_into_card_look(tmp_path, monkeypatch):
    tray_dir = tmp_path / "Tray"
    home = tmp_path / "rp_home"
    _write_test_card(home, "elena", "Elena Vance")
    _build_fake_tray_bundle(tray_dir)
    monkeypatch.setenv("SIMS4_TRAY_DIR", str(tray_dir))

    listing = tray.list_tray_households()
    assert listing["ok"] is True
    assert listing["count"] == 1
    hh = listing["households"][0]
    assert hh["name"] == "Beaumont Household"
    assert hh["sgi_count"] == 1
    assert hh["thumbnails"][0]["format"] == "jpeg"
    assert hh["sims"][0]["first_name"] == "Clara"

    imported = tray.apply_tray_preset_to_card("0x000000000000beef", "elena", home=home)
    assert imported["ok"] is True
    assert imported["sim_name"] == "Clara Beaumont"
    assert imported["summary"]["has_saved_look"] is True
    assert imported["summary"]["has_facial_sliders"] is True
    assert set(imported["summary"]["outfit_categories"]) == {"EVERYDAY", "FORMAL"}

    look = json.loads(Path(imported["look_path"]).read_text(encoding="utf-8"))
    assert look["tray_preset_id"] == "0x00000000!0x000000000000beef"
    assert look["physique"] == "0.25,0.6"
    assert look["skin_tone"] == 54321
    assert abs(look["skin_tone_val_shift"] - (-0.15)) < 1e-5
    assert look["cas_parts_by_slot"]["eyes"] == 0x10006
    assert look["outfits_by_category"]["FORMAL"]["full_body"] == 0x10007
    assert look["outfits_by_category"]["FORMAL"]["lipstick"] == 0x1000B
    assert look["facial_sliders"]["sculpts"] == [0x1122334455667788]


def test_cards_multi_outfit_update_and_blueprint(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMS4_MCP_CACHE_DIR", str(tmp_path / "cache"))
    catalog.seed_builtin_fallback_catalog()
    home = tmp_path / "rp_home"
    _write_test_card(home, "elena", "Elena Vance")
    card = cards.find_character_card("elena", home)

    # First edit writes multi-outfit look + sliders
    look_path, updated = cards.update_character_look(
        card,
        appearance={"physique": "0.1,0.4", "skin_tone": 111},
        cas_parts_by_slot={"hair": 0x10001, "top": 0x10003, "bottom": 0x10004, "glasses": 0x10009, "hat": 0x10008},
        outfits_by_category={
            "formal": {"full_body": 0x10007, "shoes": 0x10005, "lipstick": 0x1000B},
            "sleep": {"full_body": 0x10014},
            "hot_weather": {"top": 0x10013},
        },
        facial_sliders={
            "sculpts": [0x5555],
            "face_modifiers": [{"key": 0x2222, "amount": 0.33}],
        },
        home=home,
    )
    assert look_path.is_file()
    assert updated["outfits_by_category"]["HOTWEATHER"]["top"] == 0x10013
    assert updated["outfits_by_category"]["EVERYDAY"]["glasses"] == 0x10009

    # Second edit removes hat and switches EVERYDAY to full_body (drops top/bottom)
    _p2, updated2 = cards.update_character_look(
        card,
        cas_parts_by_slot={"hat": None, "full_body": 0x10007},
        home=home,
    )
    assert "hat" not in updated2["cas_parts_by_slot"]
    assert "top" not in updated2["cas_parts_by_slot"]
    assert "bottom" not in updated2["cas_parts_by_slot"]
    assert updated2["cas_parts_by_slot"]["full_body"] == 0x10007

    bp = cards.build_cas_blueprint(card, home=home)
    assert bp["has_saved_look"] is True
    assert bp["outfits_by_category"]["FORMAL"]["lipstick"] == 0x1000B
    assert bp["outfits_by_category"]["SLEEP"]["full_body"] == 0x10014
    assert bp["facial_sliders"]["sculpts"] == [0x5555]


def test_bridge_multi_outfit_extended_slots_and_facial_sliders(monkeypatch):
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    class FakeBodyType:
        HAT = 1
        HAIR = 2
        FULL_BODY = 5
        UPPER_BODY = 6
        LOWER_BODY = 7
        SHOES = 8
        EARRINGS = 10
        GLASSES = 11
        NECKLACE = 12
        LIPS_TICK = 29  # Sims 4 internal typo!
        EYESHADOW = 30
        EYELINER = 31
        BLUSH = 32
        EYEBROWS = 34
        EYECOLOR = 35
        SOCKS = 36

    class FakeOutfitCategory:
        EVERYDAY = 0
        FORMAL = 1
        ATHLETIC = 2
        SLEEP = 3
        PARTY = 4
        SWIMWEAR = 9
        HOTWEATHER = 10
        COLDWEATHER = 11

    class FakeOutfitMsg:
        def __init__(self, category=0, ids=(), btypes=()):
            self.category = int(category)
            self.parts = types.SimpleNamespace(ids=list(ids))
            self.body_types_list = types.SimpleNamespace(body_types=list(btypes))

    class FakeOutfitListContainer(list):
        def add(self):
            item = FakeOutfitMsg()
            self.append(item)
            return item

    stored_outfits: dict[bytes, list[tuple[int, list[int], list[int]]]] = {
        b"init": [(0, [101, 102, 103, 104], [1, 2, 6, 7])]
    }

    class FakeOutfitList:
        def __init__(self):
            self.outfits = FakeOutfitListContainer()

        def ParseFromString(self, raw):
            self.outfits.clear()
            for cat, ids, bts in stored_outfits.get(raw, []):
                self.outfits.append(FakeOutfitMsg(cat, ids, bts))

        def SerializeToString(self):
            blob = f"ser_{len(stored_outfits)}".encode("ascii")
            stored_outfits[blob] = [
                (o.category, list(o.parts.ids), list(o.body_types_list.body_types))
                for o in self.outfits
            ]
            return blob

    class FakeModifier:
        def __init__(self, key=0, amount=0.0):
            self.key = key
            self.amount = amount

    class FakeModList(list):
        def add(self):
            m = FakeModifier()
            self.append(m)
            return m

    stored_faces: dict[bytes, dict] = {
        b"face0": {"sculpts": [7], "face": [(100, 0.2)], "body": [(200, 0.5)]}
    }

    class FakeFacialBlob:
        def __init__(self):
            self.sculpts = []
            self.face_modifiers = FakeModList()
            self.body_modifiers = FakeModList()

        def ParseFromString(self, raw):
            data = stored_faces.get(raw, {"sculpts": [], "face": [], "body": []})
            self.sculpts[:] = list(data["sculpts"])
            self.face_modifiers[:] = [FakeModifier(k, a) for k, a in data["face"]]
            self.body_modifiers[:] = [FakeModifier(k, a) for k, a in data["body"]]

        def SerializeToString(self):
            blob = f"face_{len(stored_faces)}".encode("ascii")
            stored_faces[blob] = {
                "sculpts": list(self.sculpts),
                "face": [(m.key, m.amount) for m in self.face_modifiers],
                "body": [(m.key, m.amount) for m in self.body_modifiers],
            }
            return blob

    class FakeSimInfo:
        sim_id = 2001
        first_name = "Elena"
        last_name = "Vance"
        age = types.SimpleNamespace(name="YOUNGADULT")
        gender = types.SimpleNamespace(name="FEMALE")
        physique = "0.0,0.0"
        skin_tone = 10
        skin_tone_val_shift = 0.0
        voice_pitch = 0.5
        voice_actor = 1
        voice_effect = 0
        facial_attributes = b"face0"
        genetic_data = None
        _base = types.SimpleNamespace(outfits=b"init")
        resent: list[str] = []
        current_outfit = None

        def resend_physical_attributes(self):
            self.resent.append("physical")

        def resend_outfits(self):
            self.resent.append("outfits")

        def resend_current_outfit(self):
            self.resent.append("current_outfit")

        def set_current_outfit(self, val):
            self.current_outfit = val

    sinfo = FakeSimInfo()
    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda k: sinfo if k == 2001 else None)

    for k, v in {
        "services": services_mod,
        "protocolbuffers": types.SimpleNamespace(
            Outfits_pb2=types.SimpleNamespace(OutfitList=FakeOutfitList),
            PersistenceBlobs_pb2=types.SimpleNamespace(BlobSimFacialCustomizationData=FakeFacialBlob),
        ),
        "sims": types.ModuleType("sims"),
        "sims.outfits": types.ModuleType("sims.outfits"),
        "sims.outfits.outfit_enums": types.SimpleNamespace(BodyType=FakeBodyType, OutfitCategory=FakeOutfitCategory),
    }.items():
        monkeypatch.setitem(sys.modules, k, v)

    # Apply multi-outfit edits across ALL 8 categories + extended slots (including LIPS_TICK) + remove hat + sliders
    rpc_res = mut_mod.apply_sim_appearance_rpc({
        "sim_id": 2001,
        "facial_sliders": {
            "sculpts": [7, 9],
            "face_modifiers": [{"key": 100, "amount": 0.8}, {"key": 300, "amount": -0.25}],
            "body_modifiers": [{"key": 200, "amount": None}],
        },
        "outfits_by_category": {
            "EVERYDAY": {"hat": None, "glasses": 1101, "eyebrows": 3401, "socks": 3601},
            "FORMAL": {"full_body": 5001, "shoes": 8001, "lipstick": 2901, "eyeshadow": 3001, "earrings": 1001, "necklace": 1201},
            "ATHLETIC": {"top": 6101, "bottom": 7101, "shoes": 8101},
            "SLEEP": {"full_body": 5201},
            "PARTY": {"full_body": 5301, "eyeliner": 3101, "blush": 3201},
            "SWIMWEAR": {"full_body": 5401},
            "HOTWEATHER": {"top": 6501, "bottom": 7501},
            "COLDWEATHER": {"full_body": 5601, "hat": 1601},
        },
        "switch_to_outfit": "FORMAL",
    })
    assert rpc_res["ok"] is True
    assert "facial_sliders" in rpc_res["applied_appearance"]
    assert set(rpc_res["applied_outfits"].keys()) == {
        "EVERYDAY", "FORMAL", "ATHLETIC", "SLEEP", "PARTY", "SWIMWEAR", "HOTWEATHER", "COLDWEATHER",
    }
    assert "-hat" in rpc_res["applied_outfits"]["EVERYDAY"]
    assert sinfo.current_outfit == (FakeOutfitCategory.FORMAL, 0)

    # Now capture back and verify every category, extended slot, and slider round-tripped!
    cap = mut_mod.capture_sim_appearance({"sim_id": 2001})
    assert cap["ok"] is True
    assert cap["outfit_count"] == 8
    by_cat = cap["appearance"]["outfits_by_category"]
    assert set(by_cat.keys()) == {
        "EVERYDAY", "FORMAL", "ATHLETIC", "SLEEP", "PARTY", "SWIMWEAR", "HOTWEATHER", "COLDWEATHER",
    }
    assert "hat" not in by_cat["EVERYDAY"]
    assert by_cat["EVERYDAY"]["glasses"] == 1101
    assert by_cat["EVERYDAY"]["eyebrows"] == 3401
    assert by_cat["EVERYDAY"]["socks"] == 3601
    assert by_cat["FORMAL"]["lipstick"] == 2901
    assert by_cat["FORMAL"]["full_body"] == 5001
    assert "top" not in by_cat["FORMAL"] and "bottom" not in by_cat["FORMAL"]
    assert by_cat["PARTY"]["eyeliner"] == 3101
    assert by_cat["PARTY"]["blush"] == 3201
    assert by_cat["COLDWEATHER"]["hat"] == 1601

    sliders = cap["appearance"]["facial_sliders"]
    assert sliders["sculpts"] == [7, 9]
    fmap = {m["key"]: m["amount"] for m in sliders["face_modifiers"]}
    assert abs(fmap[100] - 0.8) < 1e-5
    assert abs(fmap[300] - (-0.25)) < 1e-5
    assert sliders["body_modifiers"] == []


def test_mcp_and_daemon_ai_cas_tools(tmp_path, monkeypatch):
    home = tmp_path / "rp_home"
    tray_dir = tmp_path / "Tray"
    _write_test_card(home, "elena", "Elena Vance")
    _build_fake_tray_bundle(tray_dir)
    monkeypatch.setenv("SIMS4_ST_HOME", str(home))
    monkeypatch.setenv("SIMS4_TRAY_DIR", str(tray_dir))
    monkeypatch.setenv("SIMS4_MCP_CACHE_DIR", str(tmp_path / "cache"))
    catalog.seed_builtin_fallback_catalog()

    rpc_calls: list[tuple[str, dict]] = []

    class _FakeBridgeClient:
        def call_sync(self, method, params):
            rpc_calls.append((method, params))
            return {"ok": True, "sim_id": params.get("sim_id", 2001)}

    monkeypatch.setattr(server, "get_bridge_client", lambda: _FakeBridgeClient())

    # 1. MCP search + read + edit + apply + tray tools
    search_res = server.search_game_catalog("gown", kind="casp", outfit_category="formal", color="black")
    assert search_res["count"] == 1
    read_res = server.read_card_look("elena")
    assert read_res["ok"] is True
    assert "dark formal gowns" in read_res["description"]

    edit_res = server.edit_card_look(
        "elena",
        outfits_by_category={"FORMAL": {"full_body": 0x10007, "lipstick": 0x1000B}},
        facial_sliders={"face_modifiers": [{"key": 0x9999, "amount": 0.2}]},
        apply_to_sim_id=2001,
        switch_to_outfit="FORMAL",
    )
    assert edit_res["ok"] is True
    assert edit_res["applied"]["ok"] is True
    assert rpc_calls[-1][0] == "apply_sim_appearance"
    assert rpc_calls[-1][1]["outfits_by_category"]["FORMAL"]["lipstick"] == 0x1000B
    assert rpc_calls[-1][1]["switch_to_outfit"] == "FORMAL"

    tray_list = server.list_tray_presets()
    assert tray_list["ok"] is True and tray_list["count"] == 1
    imp_res = server.import_tray_preset("0x000000000000beef", "elena", apply_to_sim_id=2001)
    assert imp_res["ok"] is True
    assert imp_res["has_facial_sliders"] is True
    assert "outfits_b64" not in imp_res  # token-efficient MCP response

    # 2. Daemon control plane handlers + HUDClient wrappers
    async def _exercise_daemon() -> None:
        daemon = RoleplayDaemon(home=home, dry_run=True)
        daemon.hub._writer = types.SimpleNamespace(is_closing=lambda: False)  # type: ignore[assignment]

        async def _fake_rpc(method, params, timeout=10.0):
            rpc_calls.append((f"daemon:{method}", params))
            return {"ok": True, "sim_id": params.get("sim_id", 2001)}

        monkeypatch.setattr(daemon.hub, "rpc", _fake_rpc)
        assert daemon.hub.is_connected is True
        rpc_calls.clear()
        get_res = await daemon.handle_control("daemon.get_look", {"card_id": "elena"})
        assert get_res["ok"] is True
        edit_d = await daemon.handle_control("daemon.edit_look", {
            "card_id": "elena",
            "outfits_by_category": {"SLEEP": {"full_body": 0x10014}},
            "apply_to_sim_id": 2001,
        })
        assert edit_d["ok"] is True
        assert edit_d["outfits_by_category"]["SLEEP"]["full_body"] == 0x10014
        assert edit_d["applied"]["ok"] is True
        assert rpc_calls[-1][0] == "daemon:apply_sim_appearance"
        assert rpc_calls[-1][1]["outfits_by_category"]["SLEEP"]["full_body"] == 0x10014
        list_d = await daemon.handle_control("daemon.list_tray", {})
        assert list_d["ok"] is True and list_d["count"] == 1
        imp_d = await daemon.handle_control("daemon.import_tray", {
            "card_id": "elena",
            "tray_id_or_path": "0x000000000000beef",
            "apply_to_sim_id": 2001,
        })
        assert imp_d["ok"] is True
        assert imp_d["sim_name"] == "Clara Beaumont"
        assert imp_d["applied"]["ok"] is True
        assert rpc_calls[-1][0] == "daemon:apply_sim_appearance"

        # HUDClient method dispatch smoke test
        seen_hud: list[tuple[str, dict]] = []
        hud_client = HUDClient()
        monkeypatch.setattr(hud_client, "_call", lambda m, p, timeout=10.0: (seen_hud.append((m, p)) or {"ok": True}))
        hud_client.get_look("elena")
        hud_client.edit_look("elena", outfits_by_category={"PARTY": {"full_body": 0x10007}})
        hud_client.list_tray()
        hud_client.import_tray("0x000000000000beef", "elena")
        assert [m for m, _p in seen_hud] == [
            "daemon.get_look",
            "daemon.edit_look",
            "daemon.list_tray",
            "daemon.import_tray",
        ]

    asyncio.run(_exercise_daemon())


def test_auto_generate_card_look_heuristic_llm_daemon_and_mcp(tmp_path, monkeypatch):
    from sims4_mcp.roleplay import cas_generator
    from sims4_mcp.roleplay.config import RoleplayConfig, default_config
    from sims4_mcp.roleplay.llm_client import DryRunLLMClient, LLMResponse

    home = tmp_path / "rp_home"
    _write_test_card(home, "elena", "Elena Vance")
    monkeypatch.setenv("SIMS4_ST_HOME", str(home))
    monkeypatch.setenv("SIMS4_MCP_CACHE_DIR", str(tmp_path / "cache"))
    catalog.seed_builtin_fallback_catalog()

    card = cards.find_character_card("elena", home)
    # Seed existing facial sliders + tray_preset_id to confirm auto-generate preserves them
    cards.save_character_look(
        "elena",
        {
            "tray_preset_id": "0x00000000!0xdeadbeef",
            "facial_sliders": {
                "sculpts": [0x1234],
                "face_modifiers": [{"key": 0xAAAA, "amount": 0.25}],
                "body_modifiers": [],
            },
        },
        home,
    )

    # 1. DryRun / heuristic fallback produces multi-outfit look and preserves sliders + tray_preset_id
    cfg = RoleplayConfig()
    res_h = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            config=cfg,
            llm=DryRunLLMClient(),
            home=home,
            style_prompt="glasses rose lipstick",
        )
    )
    assert res_h["ok"] is True
    assert res_h["used_llm"] is False
    assert res_h["model_used"] == "heuristic"
    assert "EVERYDAY" in res_h["outfits_by_category"]
    assert "FORMAL" in res_h["outfits_by_category"]
    assert res_h["cas_parts_by_slot"]["glasses"] == 0x10009
    assert res_h["cas_parts_by_slot"]["lipstick"] == 0x1000B
    saved_after = cards.load_character_look(card, home)
    assert saved_after is not None
    assert saved_after["tray_preset_id"] == "0x00000000!0xdeadbeef"
    assert saved_after["facial_sliders"]["sculpts"] == [0x1234]

    # 2. Fake live LLM returns fenced JSON with one hallucinated CASP ID -> hallucinated ID dropped w/ warning
    class _FakeLLM:
        async def chat(self, **_kw):
            return LLMResponse(
                model="fake-stylist-v1",
                content=(
                    "```json\n"
                    + json.dumps({
                        "notes": "Refined dark formal styling",
                        "physique": "0.1,0.35",
                        "cas_parts_by_slot": {
                            "hair": 0x10001,
                            "eyes": 0x10006,
                            "top": 0x10003,
                            "bottom": 0x10004,
                            "shoes": 0x10005,
                            "hat": 999999999,  # hallucinated!
                        },
                        "outfits_by_category": {
                            "FORMAL": {"full_body": 0x10007, "lipstick": 0x1000B, "shoes": 0x10005},
                        },
                    })
                    + "\n```"
                ),
            )

    cfg_live = default_config()
    cfg_live.active_profile = "openrouter_balanced"
    res_llm = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            config=cfg_live,
            llm=_FakeLLM(),
            home=home,
            style_prompt="dark formal",
        )
    )
    assert res_llm["ok"] is True
    assert res_llm["used_llm"] is True
    assert res_llm["model_used"] == "fake-stylist-v1"
    assert any("999999999" in w for w in res_llm["warnings"])
    assert res_llm["outfits_by_category"]["FORMAL"]["full_body"] == 0x10007
    assert res_llm["outfits_by_category"]["FORMAL"]["hair"] == 0x10001
    saved_after_llm = cards.load_character_look(card, home)
    assert saved_after_llm is not None
    assert saved_after_llm["physique"] == "0.100,0.350,0.000,0.000,0.0,0.0"

    # 3. Daemon control handler + live RPC forwarding
    rpc_calls: list[tuple[str, dict]] = []

    async def _exercise_daemon() -> None:
        daemon = RoleplayDaemon(home=home, dry_run=True)
        daemon.hub._writer = types.SimpleNamespace(is_closing=lambda: False)  # type: ignore[assignment]

        async def _fake_rpc(method, params, timeout=10.0):
            rpc_calls.append((method, params))
            return {"ok": True, "sim_id": params.get("sim_id", 2001)}

        monkeypatch.setattr(daemon.hub, "rpc", _fake_rpc)
        dres = await daemon.handle_control("daemon.auto_generate_look", {
            "card_id": "elena",
            "style_prompt": "cozy casual",
            "apply_to_sim_id": 2001,
            "switch_to_outfit": "FORMAL",
        })
        assert dres["ok"] is True
        assert dres["applied"]["ok"] is True
        assert rpc_calls[-1][0] == "apply_sim_appearance"
        assert rpc_calls[-1][1]["switch_to_outfit"] == "FORMAL"

    asyncio.run(_exercise_daemon())

    # 4. MCP tool smoke test (with dry_run profile)
    class _FakeBridge:
        def call_sync(self, method, params):
            rpc_calls.append((f"mcp:{method}", params))
            return {"ok": True, "sim_id": params.get("sim_id", 2001)}

    monkeypatch.setattr(server, "get_bridge_client", lambda: _FakeBridge())
    monkeypatch.setattr(
        "sims4_mcp.roleplay.config.load_config",
        lambda *_a, **_kw: RoleplayConfig(active_profile="dry_run"),
    )
    mres = server.auto_generate_card_look("elena", style_prompt="classic", apply_to_sim_id=2001)
    assert mres["ok"] is True
    assert mres["applied"]["ok"] is True
    assert rpc_calls[-1][0] == "mcp:apply_sim_appearance"


def test_card_discovery_skips_look_json_and_empty_look_summary(tmp_path):
    home = tmp_path / "rp_home"
    _write_test_card(home, "jane_doe", "Jane Doe")
    # Write empty look file alongside card
    look_path = home / "characters" / "jane_doe.sims4.look.json"
    look_path.write_text("{}", encoding="utf-8")

    ids = [c.card_id for c in cards.list_characters(home)]
    assert ids == ["jane_doe"]

    try:
        cards.find_character_card("jane_doe.sims4.look", home)
        raise AssertionError("Expected FileNotFoundError for .sims4.look file")
    except FileNotFoundError:
        pass

    card = cards.find_character_card("jane_doe", home)
    summary = cards.summarize_character_look(card, home)
    assert summary["has_saved_look"] is False


def test_catalog_age_gender_split_and_body_type_sql_no_starvation(tmp_path, monkeypatch):
    monkeypatch.setenv("SIMS4_MCP_CACHE_DIR", str(tmp_path / "cache"))
    records = [
        # Female YA hair
        {
            "record": "casp", "instance": 0xA001, "name": "yfHair_Bob_Black",
            "body_type": 2, "body_type_name": "hair", "age_gender": 0x2010,
            "species": 1, "part_flags": 0x0C, "show_in_ui": True, "source": "vanilla:base",
        },
        # Male YA hair (must NOT match female YA)
        {
            "record": "casp", "instance": 0xA002, "name": "ymHair_Buzz_Black",
            "body_type": 2, "body_type_name": "hair", "age_gender": 0x1010,
            "species": 1, "part_flags": 0x0C, "show_in_ui": True, "source": "vanilla:base",
        },
        # Female toddler hair (must NOT match female YA)
        {
            "record": "casp", "instance": 0xA003, "name": "pfHair_Pigtails_Black",
            "body_type": 2, "body_type_name": "hair", "age_gender": 0x2002,
            "species": 1, "part_flags": 0x0C, "show_in_ui": True, "source": "vanilla:base",
        },
    ]
    # Flood with 80 unrelated tops matching "black" to verify body_type SQL pushdown prevents starvation
    for i in range(80):
        records.append({
            "record": "casp", "instance": 0xB000 + i, "name": f"yfTop_BlackShirt_{i}",
            "body_type": 6, "body_type_name": "top", "age_gender": 0x2010,
            "species": 1, "part_flags": 0x0C, "show_in_ui": True, "source": "vanilla:base",
        })
    catalog.upsert_records(records)

    res = catalog.search_catalog(
        "black",
        kind="casp",
        body_type=2,
        age_gender=0x2010,
        exclude_seed=True,
        human_only=True,
        ui_only=True,
        limit=5,
    )
    assert [r["id"] for r in res["results"]] == [0xA001]


def test_auto_generate_fails_without_writing_empty_look_when_no_casps(tmp_path, monkeypatch):
    from sims4_mcp.roleplay import cas_generator
    from sims4_mcp.roleplay.config import RoleplayConfig
    from sims4_mcp.roleplay.llm_client import DryRunLLMClient

    home = tmp_path / "rp_home"
    _write_test_card(home, "elena", "Elena Vance")
    monkeypatch.setenv("SIMS4_MCP_CACHE_DIR", str(tmp_path / "cache"))
    # Seed ONLY tunings (0 CASP entries)
    catalog.upsert_records([
        {
            "record": "tuning", "kind": "interaction", "instance": 13998, "name": "sim_Chat",
            "display_name": "Chat", "class_name": "SuperInteraction", "target_type": "sim",
            "tags": ["Social"], "source": "vanilla",
        }
    ])

    card = cards.find_character_card("elena", home)
    res = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            config=RoleplayConfig(),
            llm=DryRunLLMClient(),
            home=home,
        )
    )
    assert res["ok"] is False
    assert res["error"] == "no_casp_catalog"
    assert not cards.character_look_path("elena", home).exists()


def test_bridge_parallel_arrays_outfit_id_real_bodytypes_and_cas_guard(monkeypatch):
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    class RealBodyType:
        HAIR = 2
        FULL_BODY = 5
        UPPER_BODY = 6
        LOWER_BODY = 7
        SHOES = 8
        EYE_SHADOW = 30
        EYE_LINER = 31

    class FakeOutfitCategory:
        EVERYDAY = 0
        FORMAL = 1

    class FakeOutfitMsg:
        def __init__(self, outfit_id=0, category=0, ids=(), btypes=(), shifts=(), objs=(), layers=()):
            self.outfit_id = int(outfit_id)
            self.category = int(category)
            self.parts = types.SimpleNamespace(ids=list(ids))
            self.body_types_list = types.SimpleNamespace(body_types=list(btypes))
            self.part_shifts = types.SimpleNamespace(color_shift=list(shifts))
            self.object_ids = types.SimpleNamespace(object_id=list(objs))
            self.layer_ids = types.SimpleNamespace(layer_id=list(layers))

    class FakeOutfitListContainer(list):
        def add(self):
            item = FakeOutfitMsg()
            self.append(item)
            return item

    default_shift = mut_mod._DEFAULT_COLOR_SHIFT
    stored_outfits: dict[bytes, list[dict]] = {
        b"init": [{
            "outfit_id": 500,
            "category": 0,
            "ids": [101, 102, 103],
            "btypes": [2, 6, 7],
            "shifts": [default_shift + 1, default_shift + 2, default_shift + 3],
            "objs": [11, 12, 13],
            "layers": [1, 2, 3],
        }]
    }

    class FakeOutfitList:
        def __init__(self):
            self.outfits = FakeOutfitListContainer()

        def ParseFromString(self, raw):
            self.outfits.clear()
            for o in stored_outfits.get(raw, []):
                self.outfits.append(
                    FakeOutfitMsg(o["outfit_id"], o["category"], o["ids"], o["btypes"], o["shifts"], o["objs"], o["layers"])
                )

        def SerializeToString(self):
            blob = f"ser_{len(stored_outfits)}".encode("ascii")
            stored_outfits[blob] = [
                {
                    "outfit_id": o.outfit_id,
                    "category": o.category,
                    "ids": list(o.parts.ids),
                    "btypes": list(o.body_types_list.body_types),
                    "shifts": list(o.part_shifts.color_shift),
                    "objs": list(o.object_ids.object_id),
                    "layers": list(o.layer_ids.layer_id),
                }
                for o in self.outfits
            ]
            return blob

    class FakeSimInfo:
        sim_id = 3001
        household_id = 9001
        _base = types.SimpleNamespace(outfits=b"init")
        dirty_cats: list[int] = []
        resent: list[str] = []
        cur_outfit = (0, 0)
        set_cur_calls: list[tuple[int, int]] = []
        eval_calls: int = 0
        instanced: bool = True

        def __init__(self):
            self.appearance_tracker = types.SimpleNamespace(
                evaluate_appearance_modifiers=self._eval_mods
            )

        def _eval_mods(self):
            self.eval_calls += 1

        def get_sim_instance(self):
            return object() if self.instanced else None

        def get_current_outfit(self):
            return self.cur_outfit

        def set_current_outfit(self, outfit_tuple):
            self.cur_outfit = outfit_tuple
            self.set_cur_calls.append(outfit_tuple)

        def set_outfit_dirty(self, cat):
            self.dirty_cats.append(int(cat))

        def resend_outfits(self):
            self.resent.append("outfits")

        def resend_current_outfit(self):
            self.resent.append("current_outfit")

        def resend_physical_attributes(self):
            self.resent.append("physical")

    sinfo = FakeSimInfo()
    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda k: sinfo if k == 3001 else None)
    services_mod.client_manager = lambda: types.SimpleNamespace(get_first_client=lambda: types.SimpleNamespace(id=7))

    server_cmds: list[str] = []
    client_cmds: list[str] = []
    sims4_mod = types.ModuleType("sims4")
    sims4_cmds_mod = types.SimpleNamespace(
        execute=lambda cmd, cid: server_cmds.append(f"{cid}:{cmd}"),
        client_cheat=lambda cmd, cid: client_cmds.append(f"{cid}:{cmd}"),
    )
    sims4_mod.commands = sims4_cmds_mod

    cas_pkg = types.ModuleType("cas")
    # 999999 is invalid (bodytype 0); all other IDs are valid
    cas_mod = types.SimpleNamespace(
        get_caspart_bodytype=lambda pid: 0 if int(pid) == 999999 else 2
    )

    for k, v in {
        "services": services_mod,
        "protocolbuffers": types.SimpleNamespace(Outfits_pb2=types.SimpleNamespace(OutfitList=FakeOutfitList)),
        "sims": types.ModuleType("sims"),
        "sims.outfits": types.ModuleType("sims.outfits"),
        "sims.outfits.outfit_enums": types.SimpleNamespace(BodyType=RealBodyType, OutfitCategory=FakeOutfitCategory),
        "sims4": sims4_mod,
        "sims4.commands": sims4_cmds_mod,
        "cas": cas_pkg,
        "cas.cas": cas_mod,
    }.items():
        monkeypatch.setitem(sys.modules, k, v)

    res = mut_mod.apply_sim_appearance_rpc({
        "sim_id": 3001,
        "cas_parts_by_slot": {"hair": 202},
        "outfits_by_category": {
            "FORMAL": {
                "full_body": 5001,
                "eyeshadow": 3001,
                "eyeliner": 3101,
                "hair": 999999,  # invalid CASP -> must be rejected, preserving cloned hair 202!
            }
        },
    })
    assert res["ok"] is True
    assert any("invalid_casp hair: 999999" in w for w in res["warnings"])
    everyday = [o for o in stored_outfits[sinfo._base.outfits] if o["category"] == 0][0]
    assert everyday["outfit_id"] != 500, "Modifying EVERYDAY must bump outfit_id to bust C++ render cache"
    assert sinfo.eval_calls >= 1
    assert (0, 0) in sinfo.set_cur_calls
    formal = [o for o in stored_outfits[sinfo._base.outfits] if o["category"] == 1][0]
    assert formal["outfit_id"] > 0
    assert 202 in formal["ids"] and 999999 not in formal["ids"]
    assert 30 in formal["btypes"] and 31 in formal["btypes"]
    assert len(formal["ids"]) == len(formal["btypes"]) == len(formal["shifts"]) == len(formal["objs"]) == len(formal["layers"])
    assert int(FakeOutfitCategory.FORMAL) in sinfo.dirty_cats
    assert "physical" in sinfo.resent

    # Instanced Sim -> testingcheats & sims.modify_in_cas_with_householdId via execute(), cas.fulleditmode via client_cheat()
    cas_res = mut_mod.open_sim_in_cas({"sim_id": 3001, "full_edit": True})
    assert cas_res["ok"] is True
    assert cas_res["command"] == "sims.modify_in_cas_with_householdId 3001"
    assert server_cmds == [
        "7:testingcheats on",
        "7:sims.modify_in_cas_with_householdId 3001",
    ]
    assert client_cmds == [
        "7:cas.fulleditmode",
    ]

    # Uninstanced Sim with household_id -> falls back to client_cheat("sims.exit2caswithhouseholdid ...")
    server_cmds.clear()
    client_cmds.clear()
    sinfo.instanced = False
    cas_uninst = mut_mod.open_sim_in_cas({"sim_id": 3001, "full_edit": True})
    assert cas_uninst["ok"] is True
    assert cas_uninst["command"] == "sims.exit2caswithhouseholdid 3001 9001"
    assert server_cmds == ["7:testingcheats on"]
    assert client_cmds == [
        "7:cas.fulleditmode",
        "7:sims.exit2caswithhouseholdid 3001 9001",
    ]


def test_gather_casp_candidates_never_drops_age_and_finds_unnamed_slots(tmp_path, monkeypatch):
    from sims4_mcp.roleplay import cas_generator

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    catalog.upsert_records([
        # Child shoes only -> must NOT be selected for a young_adult card!
        {
            "record": "casp",
            "instance": 0x7001,
            "name": "cmShoes_SneakersSlipon",
            "body_type": 8,
            "age_gender": 0x1004,
            "species": 1,
            "show_in_ui": False,
            "source": "vanilla:base",
        },
        # EyeColor doesn't contain the literal word "eyes", found via structured fallback
        {
            "record": "casp",
            "instance": 0x7002,
            "name": "yfEyeColor_Hazel",
            "body_type": 35,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        # Full-body name uses "Body", not "full_body"
        {
            "record": "casp",
            "instance": 0x7003,
            "name": "yfBody_Sundress",
            "body_type": 5,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        # Unisex YA hair (male+female) should still be allowed via age-only fallback
        {
            "record": "casp",
            "instance": 0x7004,
            "name": "ymHair_ShortCrop",
            "body_type": 2,
            "age_gender": 0x3010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
    ])

    home = tmp_path / "rp_home"
    _write_test_card(home, "jane", "Jane Doe")
    card = cards.find_character_card("jane", home)
    cands, _allowed = cas_generator._gather_casp_candidates(card, style_prompt="cozy cardigan")

    assert "shoes" not in cands, "Child shoes must never leak onto a young_adult card"
    assert [h["id"] for h in cands["eyes"]] == [0x7002]
    assert [h["id"] for h in cands["full_body"]] == [0x7003]
    assert [h["id"] for h in cands["hair"]] == [0x7004]


def test_filter_valid_casparts_physique_norm_and_clear_accessories(monkeypatch):
    import sys
    import types
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    # 1. Physique normalization: 2-float -> 6-float Sims 4 format
    assert mut_mod._normalize_physique_string("-0.4,0.25") == "0.000,0.250,0.400,0.000,0.0,0.0"
    assert mut_mod._normalize_physique_string("0.3,0.1,0.0,0.0") == "0.300,0.100,0.000,0.000,0.0,0.0"
    assert mut_mod._normalize_physique_string("1.5,-0.5") == "1.000,0.000,0.000,0.500,0.0,0.0"

    # 2. filter_valid_casparts RPC
    cas_pkg = types.ModuleType("cas")
    cas_mod = types.SimpleNamespace(
        get_caspart_bodytype=lambda pid: {101: 2, 202: 6}.get(int(pid), 0)
    )
    monkeypatch.setitem(sys.modules, "cas", cas_pkg)
    monkeypatch.setitem(sys.modules, "cas.cas", cas_mod)

    fres = mut_mod.filter_valid_casparts({"part_ids": [101, 202, 999999, 101]})
    assert fres["ok"] is True
    assert fres["available"] is True
    assert fres["checked"] == 3
    assert fres["valid_count"] == 2
    assert fres["valid_body_types"] == {"101": 2, "202": 6}

    # 3. clear_unlisted_accessories removes hat (1) & glasses (11) when not in slots
    class FakeBodyType:
        HAT = 1
        HAIR = 2
        FULL_BODY = 5
        UPPER_BODY = 6
        LOWER_BODY = 7
        GLASSES = 11

    outfit = types.SimpleNamespace(
        parts=types.SimpleNamespace(ids=[555, 666, 101]),
        body_types_list=types.SimpleNamespace(body_types=[1, 11, 2]),
        part_shifts=None,
        object_ids=None,
        layer_ids=None,
    )
    monkeypatch.setitem(sys.modules, "sims", types.ModuleType("sims"))
    monkeypatch.setitem(sys.modules, "sims.outfits", types.ModuleType("sims.outfits"))
    monkeypatch.setitem(
        sys.modules,
        "sims.outfits.outfit_enums",
        types.SimpleNamespace(BodyType=FakeBodyType),
    )
    applied = mut_mod._apply_slots_to_outfit_msg(
        outfit,
        {"hair": 101},
        {"hat": 1, "hair": 2, "glasses": 11},
        clear_unlisted_accessories=True,
    )
    assert "hair" in applied
    assert "-hat" in applied
    assert "-glasses" in applied
    assert 1 not in outfit.body_types_list.body_types
    assert 11 not in outfit.body_types_list.body_types
    assert 101 in outfit.parts.ids


def test_auto_generate_look_live_validator_skin_tone_physique_and_hud_report(tmp_path, monkeypatch):
    import asyncio
    from sims4_mcp.roleplay import cas_generator, hud
    from sims4_mcp.roleplay.config import ProviderConfig, RoleplayConfig
    from sims4_mcp.roleplay.llm_client import LLMResponse

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    catalog.upsert_records([
        # Unowned DLC hair (must be stripped by live_validator!)
        {
            "record": "casp",
            "instance": 215869,
            "name": "yfHair_EP07LongWavy_Brown",
            "body_type": 2,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        # True base-game hair (valid in live game!)
        {
            "record": "casp",
            "instance": 17022,
            "name": "yfHair_LongWavy_Brown",
            "body_type": 2,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 327139,
            "name": "yfTop_EP13SweaterCardigan_Cream",
            "body_type": 6,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 18001,
            "name": "yfTop_Cardigan_Cream",
            "body_type": 6,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 18002,
            "name": "yfBottom_Jeans_Blue",
            "body_type": 7,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 18003,
            "name": "yfShoes_AnkleBoots_Brown",
            "body_type": 8,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 18004,
            "name": "yfEyeColor_Hazel",
            "body_type": 35,
            "age_gender": 0x2010,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
    ])

    home = tmp_path / "rp_home"
    _write_test_card(home, "jane", "Jane Doe")
    card = cards.find_character_card("jane", home)

    seen_prompts: list[str] = []

    class FakeLLM:
        async def chat(self, *, provider, tier, messages, response_format=None):
            seen_prompts.append(messages[-1]["content"])
            return LLMResponse(
                content=json.dumps({
                    "notes": "Warm cozy look",
                    "skin_tone": 12122,
                    "skin_tone_val_shift": 0.05,
                    "physique": "-0.3,0.2",
                    "cas_parts_by_slot": {
                        "hair": 17022,
                        "top": 18001,
                        "bottom": 18002,
                        "shoes": 18003,
                        "eyes": 18004,
                    },
                    "outfits_by_category": {
                        "EVERYDAY": {
                            "hair": 17022,
                            "top": 18001,
                            "bottom": 18002,
                            "shoes": 18003,
                            "eyes": 18004,
                        }
                    },
                }),
                model="fake-stylist",
                prompt_tokens=10,
                completion_tokens=10,
            )

    live_map = {17022: 2, 18001: 6, 18002: 7, 18003: 8, 18004: 35}

    async def fake_live_validator(ids):
        return {pid: live_map[pid] for pid in ids if pid in live_map}

    from sims4_mcp.roleplay.config import default_config
    cfg = default_config()
    cfg.active_profile = "nanogpt_balanced"

    res = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            config=cfg,
            llm=FakeLLM(),
            home=home,
            live_validator=fake_live_validator,
        )
    )
    assert res["ok"] is True
    assert "215869" not in seen_prompts[0], "Unowned DLC hair must be removed before calling LLM"
    assert "327139" not in seen_prompts[0], "Unowned DLC top must be removed before calling LLM"
    assert "17022" in seen_prompts[0]
    assert "12122" in seen_prompts[0]

    picked = res["picked_details"]
    assert picked["live_validated"] is True
    assert picked["skin_tone"]["id"] == 12122
    assert picked["skin_tone"]["val_shift"] == 0.05
    assert picked["physique"] == "0.000,0.200,0.300,0.000,0.0,0.0"

    saved_look = json.loads(Path(res["look_path"]).read_text(encoding="utf-8"))
    assert saved_look["skin_tone"] == 12122
    assert saved_look["skin_tone_val_shift"] == 0.05
    assert saved_look["physique"] == "0.000,0.200,0.300,0.000,0.0,0.0"

    res["applied"] = {"ok": True, "warnings": ["invalid_casp shoes: 18003"]}
    report_lines = hud.format_auto_look_report(res)
    joined = "\n".join(report_lines)
    assert "Skin: Light Warm Peach (#F3BCA1, shift +0.05)" in joined
    assert "Build: heavy=0.00, fit=0.20, lean=0.30, bony=0.00" in joined
    assert "hair: yfHair_LongWavy_Brown (17022)" in joined
    assert "shoes: yfShoes_AnkleBoots_Brown (18003)  [rejected in-game]" in joined


def test_stylist_extracts_full_description_jeans_and_boots_excluding_skirt_and_heels(tmp_path, monkeypatch):
    from sims4_mcp.roleplay import cas_generator

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    catalog.upsert_records([
        {
            "record": "casp",
            "instance": 21001,
            "name": "yfHair_LongWavy_Chestnut",
            "body_type": 2,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 21002,
            "name": "yfEyeColor_Hazel",
            "body_type": 35,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 21003,
            "name": "yfTop_JacketLeather_Black",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 25353,
            "name": "yfBottom_SkirtMiniDenim_JeansRust",
            "body_type": 7,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 440473,
            "name": "yfBottom_SDX037Jeans_DenimBlack",
            "body_type": 7,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 16814,
            "name": "yfBottom_PantsSkinny_JeansBlue",
            "body_type": 7,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 15393,
            "name": "yfBottom_PantsBootcut_JeansBlack",
            "body_type": 7,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 22001,
            "name": "yfShoes_HighHeels_Black",
            "body_type": 8,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 17425,
            "name": "yfShoes_AnkleBoots_Black",
            "body_type": 8,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 17422,
            "name": "yfShoes_AnkleBoots_Brown",
            "body_type": 8,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
    ])

    long_desc = (
        "She works at a quiet corner bookshop near the rainy harbor district and loves "
        "collecting vintage postcards and brewing spiced tea every morning. She usually "
        "wears dark denim jeans and worn black ankle boots with a fitted jacket."
    )
    home = tmp_path / "rp_home"
    (home / "characters").mkdir(parents=True, exist_ok=True)
    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Jane Doe",
                "description": long_desc,
                "personality": "Warm, observant, grounded",
                "tags": ["bookshop", "casual"],
                "extensions": {"sims4_st": {"age": "young_adult", "gender": "female"}},
            },
        }),
        encoding="utf-8",
    )
    card = cards.find_character_card("jane_doe", home)

    cands, allowed = cas_generator._gather_casp_candidates(card)
    bottom_ids = [int(h["id"]) for h in cands["bottom"]]
    shoe_ids = [int(h["id"]) for h in cands["shoes"]]

    assert bottom_ids[0] in (15393, 16814)
    assert 25353 not in bottom_ids, "SkirtMiniDenim must be excluded when jeans are requested"
    assert 25353 not in allowed
    assert bottom_ids.index(15393) < bottom_ids.index(440473), "Pure base pants outrank SDX037"

    assert shoe_ids[0] in (17425, 17422)
    assert 22001 not in shoe_ids, "HighHeels must be excluded when ankle boots are requested"
    assert 22001 not in allowed

    picked = cas_generator._heuristic_select_look(card, cands)
    assert picked["cas_parts_by_slot"]["bottom"] in (15393, 16814)
    assert picked["cas_parts_by_slot"]["shoes"] in (17425, 17422)


def test_stylist_isolates_eye_color_from_hair_and_matches_cream_cardigan_and_exact_rejected_ids(tmp_path, monkeypatch):
    from sims4_mcp.roleplay import cas_generator, hud

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    catalog.upsert_records([
        {
            "record": "casp",
            "instance": 50053,
            "name": "yfHair_LongWavySubtlePart_Green",
            "body_type": 2,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 17017,
            "name": "yfHair_LongWavy_DarkBrown",
            "body_type": 2,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 10968,
            "name": "yfMakeupEyeColor_HazelGreen",
            "body_type": 35,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 49596,
            "name": "yfTop_CardiganRolled_StripeGreenWhite",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 49592,
            "name": "yfTop_CardiganRolled_StripeBeigeBrown",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 40941,
            "name": "yfTop_Cardigan_HoundstoothWhite",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 16814,
            "name": "yfBottom_PantsSkinny_JeansBlue",
            "body_type": 7,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 17422,
            "name": "yfShoes_AnkleBoots_Brown",
            "body_type": 8,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
    ])

    home = tmp_path / "rp_home"
    (home / "characters").mkdir(parents=True, exist_ok=True)
    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Jane Doe",
                "description": (
                    "Jane is a warm, perceptive coffee-shop regular with long wavy dark brown hair, "
                    "hazel-green eyes, and a cozy cream cardigan over denim jeans."
                ),
                "personality": "Cheerful, witty",
                "tags": ["female", "young_adult", "hair_long_brown", "cozy_casual"],
                "extensions": {"sims4_st": {"age": "young_adult", "gender": "female"}},
            },
        }),
        encoding="utf-8",
    )
    card = cards.find_character_card("jane_doe", home)
    full_text = cas_generator._full_card_text(card)

    hair_terms = cas_generator._extract_slot_query_terms(full_text, "hair")
    assert {"long", "wavy", "dark", "brown"}.issubset(set(hair_terms))
    assert "green" not in hair_terms

    top_terms = cas_generator._extract_slot_query_terms(full_text, "top")
    assert "cardigan" in top_terms
    assert {"cream", "beige", "white"}.intersection(set(top_terms))
    assert "green" not in top_terms

    cands, allowed = cas_generator._gather_casp_candidates(card)
    hair_ids = [int(h["id"]) for h in cands["hair"]]
    assert 50053 not in hair_ids
    assert 50053 not in allowed
    assert hair_ids[0] == 17017

    top_ids = [int(h["id"]) for h in cands["top"]]
    assert top_ids[0] in (49592, 40941)
    assert top_ids.index(49592) < top_ids.index(49596)

    picked = cas_generator._heuristic_select_look(card, cands)
    assert picked["cas_parts_by_slot"]["hair"] == 17017
    assert picked["cas_parts_by_slot"]["top"] in (49592, 40941)

    # HUD report matches rejected warnings by exact (slot, id)
    report = hud.format_auto_look_report({
        "picked_details": {
            "everyday_slots": [
                {"slot": "hair", "id": 17017, "name": "yfHair_LongWavy_DarkBrown"},
                {"slot": "shoes", "id": 17422, "name": "yfShoes_AnkleBoots_Brown"},
            ],
        },
        "applied": {
            "ok": True,
            "warnings": [
                "invalid_casp hair: 215869",
                "invalid_casp lipstick: 421022",
                "invalid_casp shoes: 17422",
            ],
        },
    })
    joined = "\n".join(report)
    assert "hair: yfHair_LongWavy_DarkBrown (17017)" in joined
    assert "hair: yfHair_LongWavy_DarkBrown (17017)  [rejected in-game]" not in joined
    assert "shoes: yfShoes_AnkleBoots_Brown (17422)  [rejected in-game]" in joined
    assert "2 unavailable pack part(s) skipped in other outfit categories." in joined


def test_live_validated_installed_dlc_beats_worse_base_game_part(tmp_path, monkeypatch):
    import asyncio
    from sims4_mcp.roleplay import cas_generator

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    catalog.upsert_records([
        {
            "record": "casp",
            "instance": 229732,
            "name": "yfTop_EP08CardiganOversize_SolidCream",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:EP08",
        },
        {
            "record": "casp",
            "instance": 435084,
            "name": "yfTop_EP18Cardigan_DiamondBeige",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:EP18",
        },
        {
            "record": "casp",
            "instance": 14570,
            "name": "yfTop_Cardigan_Black",
            "body_type": 6,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 17017,
            "name": "yfHair_LongWavy_DarkBrown",
            "body_type": 2,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 10968,
            "name": "yfMakeupEyeColor_HazelGreen",
            "body_type": 35,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 16814,
            "name": "yfBottom_PantsSkinny_JeansBlue",
            "body_type": 7,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
        {
            "record": "casp",
            "instance": 17422,
            "name": "yfShoes_AnkleBoots_Brown",
            "body_type": 8,
            "age_gender": 0x2078,
            "species": 1,
            "show_in_ui": True,
            "source": "vanilla:base",
        },
    ])

    home = tmp_path / "rp_home"
    (home / "characters").mkdir(parents=True, exist_ok=True)
    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Jane Doe",
                "description": "Long wavy dark brown hair, hazel-green eyes, cozy cream cardigan over denim jeans.",
                "tags": ["female", "young_adult"],
                "extensions": {"sims4_st": {"age": "young_adult", "gender": "female"}},
            },
        }),
        encoding="utf-8",
    )
    card = cards.find_character_card("jane_doe", home)

    installed_bt = {
        229732: 6,  # Owned EP08 cream cardigan
        14570: 6,   # Base-game black cardigan (worse color match)
        17017: 2,
        10968: 35,
        16814: 7,
        17422: 8,
    }

    async def _validator(ids):
        return {pid: installed_bt[pid] for pid in ids if pid in installed_bt}

    res = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            home=home,
            live_validator=_validator,
            replace=True,
        )
    )
    assert res["ok"] is True
    assert res["picked_details"]["live_validated"] is True
    assert res["cas_parts_by_slot"]["top"] == 229732
    assert res["outfits_by_category"]["EVERYDAY"]["top"] == 229732
    all_out_ids = {
        int(pid)
        for smap in res["outfits_by_category"].values()
        for pid in smap.values()
    }
    assert 435084 not in all_out_ids


def test_style_prompt_more_revealing_overrides_card_default_clothing(tmp_path, monkeypatch):
    from sims4_mcp.roleplay import cas_generator
    from sims4_mcp.roleplay.config import load_config
    from sims4_mcp.roleplay.llm_client import LLMResponse

    monkeypatch.setenv("SIMS4_CACHE_DIR", str(tmp_path / "cache"))
    catalog.upsert_records([
        # Shared head slots matching Jane Doe
        {"record": "casp", "instance": 17017, "name": "yfHair_LongWavy_DarkBrown", "body_type": 2, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 10968, "name": "yfMakeupEyeColor_HazelGreen", "body_type": 35, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 11541, "name": "yfEyebrows_Natural_DarkBrown", "body_type": 34, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        # Conservative defaults matching Jane Doe card
        {"record": "casp", "instance": 49592, "name": "yfTop_CardiganRolled_Cream", "body_type": 6, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 16814, "name": "yfBottom_PantsSkinny_JeansBlue", "body_type": 7, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 17422, "name": "yfShoes_AnkleBoots_Brown", "body_type": 8, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        # Revealing parts (with empty outfit_categories like retail CASPs)
        {"record": "casp", "instance": 46574, "name": "yfTop_TankHalterV_SolidBlack", "body_type": 6, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 177814, "name": "yfTop_SP13CamisoleCrop_SolidBlack", "body_type": 6, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:SP13"},
        {"record": "casp", "instance": 31829, "name": "yfBottom_SkirtPleatedMini_Black", "body_type": 7, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 22001, "name": "yfShoes_HighHeels_Black", "body_type": 8, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 421634, "name": "yfBody_EP16Lingerie_SolidPlum", "body_type": 5, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:EP16"},
        # Category fallback items (all with empty outfit_categories)
        {"record": "casp", "instance": 46412, "name": "yfBody_DressGown_FormalBlack", "body_type": 5, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 502157, "name": "yfTop_EP20SportBraHalter_SolidBlack", "body_type": 6, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:EP20"},
        {"record": "casp", "instance": 33001, "name": "yfBottom_Leggings_Black", "body_type": 7, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 33002, "name": "yfShoes_Sneakers_White", "body_type": 8, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 420298, "name": "yfTop_SwimBikiniBandeau_SolidBrown", "body_type": 6, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 420119, "name": "yfBottom_SwimBikiniBandeau_SolidBrown", "body_type": 7, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
        {"record": "casp", "instance": 34001, "name": "yfShoes_Sandals_Black", "body_type": 8, "age_gender": 0x2078, "species": 1, "show_in_ui": True, "source": "vanilla:base"},
    ])

    home = tmp_path / "rp_home"
    (home / "characters").mkdir(parents=True, exist_ok=True)
    (home / "characters" / "jane_doe.json").write_text(
        json.dumps({
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Jane Doe",
                "description": (
                    "Jane is a warm, perceptive coffee-shop regular with long wavy dark brown hair, "
                    "hazel-green eyes, and a cozy cream cardigan over denim jeans."
                ),
                "personality": "Cheerful, witty, slightly romantic",
                "tags": ["female", "young_adult", "cozy_casual"],
            },
        }),
        encoding="utf-8",
    )
    (home / "characters" / "jane_doe.sims4.json").write_text(
        json.dumps({
            "age": "young_adult",
            "gender": "female",
            "appearance_tags": [
                "long wavy brown hair",
                "hazel green eyes",
                "cream cardigan",
                "denim jeans",
                "ankle boots",
            ],
        }),
        encoding="utf-8",
    )
    card = cards.find_character_card("jane_doe", home)

    # 1. Empty style_prompt keeps Jane Doe's default cardigan + jeans + ankle boots
    res_default = asyncio.run(cas_generator.auto_generate_card_look(card, home=home, replace=True))
    assert res_default["ok"] is True
    assert res_default["cas_parts_by_slot"]["top"] == 49592
    assert res_default["cas_parts_by_slot"]["bottom"] == 16814
    assert res_default["cas_parts_by_slot"]["shoes"] == 17422

    # 2. "more revealing outfit" overrides clothing while keeping hair & eyes, and populates all 8 outfits
    seen_system_prompts: list[str] = []

    class _PartialStylistLLM:
        async def chat(self, provider, tier, messages, tools=None, response_format=None):
            seen_system_prompts.append(messages[0]["content"])
            # Deliberately return only 4 outfits to verify backfill to all 8 categories
            payload = {
                "notes": "More revealing look",
                "skin_tone": 12122,
                "skin_tone_val_shift": 0.0,
                "physique": "0.0,0.2",
                "cas_parts_by_slot": {
                    "hair": 17017,
                    "eyes": 10968,
                    "eyebrows": 11541,
                    "top": 46574,
                    "bottom": 31829,
                    "shoes": 22001,
                },
                "outfits_by_category": {
                    "EVERYDAY": {"hair": 17017, "eyes": 10968, "eyebrows": 11541, "top": 46574, "bottom": 31829, "shoes": 22001},
                    "FORMAL": {"hair": 17017, "eyes": 10968, "eyebrows": 11541, "full_body": 46412, "shoes": 22001},
                    "PARTY": {"hair": 17017, "eyes": 10968, "eyebrows": 11541, "top": 177814, "bottom": 31829, "shoes": 22001},
                    "HOTWEATHER": {"hair": 17017, "eyes": 10968, "eyebrows": 11541, "top": 46574, "bottom": 31829, "shoes": 34001},
                },
            }
            return LLMResponse(content=json.dumps(payload), model="mock-stylist", provider="mock")

    cfg = load_config(home)
    cfg.active_profile = "openrouter_balanced"
    live_valid_ids = {
        17017: 2, 10968: 35, 11541: 34,
        49592: 6, 16814: 7, 17422: 8,
        46574: 6, 177814: 6, 31829: 7, 22001: 8, 421634: 5,
        46412: 5, 502157: 6, 33001: 7, 33002: 8, 420298: 6, 420119: 7, 34001: 8,
    }

    async def _validator(ids):
        return {pid: live_valid_ids[pid] for pid in ids if pid in live_valid_ids}

    res_rev = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            config=cfg,
            llm=_PartialStylistLLM(),
            home=home,
            style_prompt="more revealing outfit",
            replace=True,
            live_validator=_validator,
        )
    )
    assert res_rev["ok"] is True
    assert res_rev["cas_parts_by_slot"]["hair"] == 17017
    assert res_rev["cas_parts_by_slot"]["eyes"] == 10968
    assert res_rev["cas_parts_by_slot"]["top"] in (46574, 177814, 502157)
    assert res_rev["cas_parts_by_slot"]["bottom"] == 31829
    assert res_rev["cas_parts_by_slot"]["shoes"] in (22001, 34001)
    assert seen_system_prompts
    assert "PRIORITY OVERRIDE" in seen_system_prompts[0]
    assert "NEVER a Skirt or SkirtMiniDenim" not in seen_system_prompts[0]
    expected_cats = {"EVERYDAY", "FORMAL", "ATHLETIC", "SLEEP", "PARTY", "SWIMWEAR", "HOTWEATHER", "COLDWEATHER"}
    assert set(res_rev["outfits_by_category"].keys()) == expected_cats

    # 3. Heuristic (dry_run) revealing selection also picks revealing parts and all 8 categories
    res_heur = asyncio.run(
        cas_generator.auto_generate_card_look(
            card,
            home=home,
            style_prompt="more revealing outfit",
            replace=True,
            live_validator=_validator,
        )
    )
    assert res_heur["ok"] is True
    assert res_heur["cas_parts_by_slot"]["hair"] == 17017
    assert res_heur["cas_parts_by_slot"]["eyes"] == 10968
    assert res_heur["cas_parts_by_slot"]["top"] != 49592
    assert res_heur["cas_parts_by_slot"]["bottom"] != 16814
    assert res_heur["cas_parts_by_slot"]["shoes"] != 17422
    assert set(res_heur["outfits_by_category"].keys()) == expected_cats




