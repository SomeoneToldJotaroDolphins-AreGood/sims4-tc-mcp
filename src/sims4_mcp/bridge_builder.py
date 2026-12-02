"""Packager for Sims 4-ST Phase 2 live game artifacts:
1. ``Sims4ST_Bridge.ts4script`` (validated Python 3.7 script archive)
2. ``Sims4ST_PieMenu.package`` (retail DBPF v7.3 + STBL v5 + PieMenu/Interaction XML)
3. ``sims4_st_bridge.json`` (loopback IPC & UI configuration)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Literal

from .bridge_mod.sims4_st.ui import pie_menu
from .crypto.fnv import fnv32, fnv64
from .dbpf.retail import RetailResource, build_retail_stbl_v5, write_retail_package
from .models import TYPE_INTERACTION, TYPE_STBL
from .pyengine.packager import build_ts4script

TYPE_PIE_MENU_CATEGORY = 0x03E9D964

CAT_ROLEPLAY_ID = fnv64("sims4st:category_roleplay", high_bit=True)
CAT_SETTINGS_ID = fnv64("sims4st:category_roleplay_settings", high_bit=True)


def _stbl_key(tag: str) -> int:
    return fnv32(tag, high_bit=True)


def _pie_menu_category_xml(instance_id: int, name: str, display_key: int, priority: int = 50) -> bytes:
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<I c="PieMenuCategory" i="pie_menu_category" m="interactions.pie_menu_category" '
        f'n="{name}" s="{instance_id}">\n'
        f'  <T n="_display_name">0x{display_key:08X}</T>\n'
        f'  <T n="_display_priority">{priority}</T>\n'
        '</I>\n'
    )
    return xml.encode("utf-8")


def _interaction_xml(
    instance_id: int,
    name: str,
    py_class: str,
    display_key: int,
    category_id: int,
) -> bytes:
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<I c="{py_class}" i="interaction" m="sims4_st.ui.pie_menu" '
        f'n="{name}" s="{instance_id}">\n'
        f'  <T n="display_name">0x{display_key:08X}</T>\n'
        f'  <T n="category">{category_id}</T>\n'
        '  <T n="target_type">TARGET</T>\n'
        '  <T n="pie_menu_priority">5</T>\n'
        '  <T n="allow_autonomous">False</T>\n'
        '  <T n="allow_user_directed">True</T>\n'
        '  <T n="allow_from_world">True</T>\n'
        '</I>\n'
    )
    return xml.encode("utf-8")


def build_pie_menu_package(output_path: Path | str) -> dict:
    """Build ``Sims4ST_PieMenu.package`` using the retail DBPF v7.3 & STBL v5 codecs."""
    strings = {
        _stbl_key("sims4st:cat.roleplay"): "Roleplay",
        _stbl_key("sims4st:cat.settings"): "Roleplay Settings",
        _stbl_key("sims4st:act.converse"): "Converse...",
        _stbl_key("sims4st:act.assign_card"): "Assign Character Card...",
        _stbl_key("sims4st:act.view_memory"): "View Memory Summary",
        _stbl_key("sims4st:act.end_scene"): "End Scene",
        _stbl_key("sims4st:act.settings"): "Open Settings...",
    }

    resources: list[RetailResource] = [
        RetailResource(
            type=TYPE_STBL,
            group=0x80000000,
            instance=(0x00 << 56) | fnv32("sims4st_en_us", high_bit=False),
            data=build_retail_stbl_v5(strings),
        ),
        RetailResource(
            type=TYPE_PIE_MENU_CATEGORY,
            group=0x00000000,
            instance=CAT_ROLEPLAY_ID,
            data=_pie_menu_category_xml(
                CAT_ROLEPLAY_ID, "sims4st_PieMenuCategory_Roleplay",
                _stbl_key("sims4st:cat.roleplay"), priority=80,
            ),
        ),
        RetailResource(
            type=TYPE_PIE_MENU_CATEGORY,
            group=0x00000000,
            instance=CAT_SETTINGS_ID,
            data=_pie_menu_category_xml(
                CAT_SETTINGS_ID, "sims4st_PieMenuCategory_RoleplaySettings",
                _stbl_key("sims4st:cat.settings"), priority=75,
            ),
        ),
    ]

    interactions = [
        (pie_menu.TUNING_ID_CONVERSE, "sims4st_SI_Converse", "RoleplayConverseInteraction",
         _stbl_key("sims4st:act.converse"), CAT_ROLEPLAY_ID),
        (pie_menu.TUNING_ID_ASSIGN_CARD, "sims4st_SI_AssignCard", "RoleplayAssignCardInteraction",
         _stbl_key("sims4st:act.assign_card"), CAT_ROLEPLAY_ID),
        (pie_menu.TUNING_ID_VIEW_MEMORY, "sims4st_SI_ViewMemory", "RoleplayMemoryInteraction",
         _stbl_key("sims4st:act.view_memory"), CAT_ROLEPLAY_ID),
        (pie_menu.TUNING_ID_END_SCENE, "sims4st_SI_EndScene", "RoleplayEndSceneInteraction",
         _stbl_key("sims4st:act.end_scene"), CAT_ROLEPLAY_ID),
        (pie_menu.TUNING_ID_SETTINGS, "sims4st_SI_Settings", "RoleplaySettingsInteraction",
         _stbl_key("sims4st:act.settings"), CAT_SETTINGS_ID),
    ]

    for iid, name, cls_name, dkey, cat_id in interactions:
        resources.append(
            RetailResource(
                type=TYPE_INTERACTION,
                group=0x00000000,
                instance=iid,
                data=_interaction_xml(iid, name, cls_name, dkey, cat_id),
            )
        )

    dest = write_retail_package(resources, output_path)
    return {
        "package_path": str(dest),
        "resource_count": len(resources),
        "bytes_written": dest.stat().st_size,
    }


def build_all(
    output_dir: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = 45792,
    token: str = "",
    reply_ui_mode: Literal["notification", "modal"] = "notification",
) -> dict:
    """Validate & package ``Sims4ST_Bridge.ts4script``, ``Sims4ST_PieMenu.package``, and config."""
    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    source_root = Path(__file__).resolve().parent / "bridge_mod"
    ts4script_path = out / "Sims4ST_Bridge.ts4script"
    pkg_path = out / "Sims4ST_PieMenu.package"
    cfg_path = out / "sims4_st_bridge.json"

    script_res = build_ts4script(
        str(source_root),
        str(ts4script_path),
        module_name="sims4_st",
        strict=True,
    )
    if not script_res.compatible:
        return {
            "ok": False,
            "error": "Python 3.7 gatekeeper rejected bridge_mod source",
            "script": script_res.as_dict(),
        }

    pkg_res = build_pie_menu_package(pkg_path)
    cfg_data = {
        "host": host,
        "port": port,
        "token": token,
        "reply_ui_mode": reply_ui_mode,
        "reply_delay_ms": 1500,
        "scene_lock_seconds": 90,
        "allow_temp_props": True,
    }
    cfg_path.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "output_dir": str(out),
        "ts4script": script_res.as_dict(),
        "package": pkg_res,
        "config_path": str(cfg_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sims4-st-build",
        description="Build Sims4ST_Bridge.ts4script, Sims4ST_PieMenu.package, and sims4_st_bridge.json.",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=45792)
    parser.add_argument("--token", type=str, default="")
    parser.add_argument("--ui", choices=("notification", "modal"), default="notification")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    res = build_all(
        args.output_dir,
        host=args.host,
        port=args.port,
        token=args.token,
        reply_ui_mode=args.ui,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"Built Sims 4-ST artifacts in {args.output_dir}: ok={res['ok']}")
    return 0 if res.get("ok") else 1
