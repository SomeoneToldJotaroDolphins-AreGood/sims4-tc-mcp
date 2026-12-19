"""Packager for Sims 4-ST Phase 2 live game artifacts:
1. ``Sims4ST_Bridge.ts4script`` (validated Python 3.7 script archive)
2. ``sims4_st_bridge.json`` (loopback IPC & UI configuration)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Literal

from .pyengine.packager import build_ts4script


def build_all(
    output_dir: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = 45792,
    token: str = "",
    reply_ui_mode: Literal["hud", "notification", "modal"] = "hud",
) -> dict:
    """Validate & package ``Sims4ST_Bridge.ts4script`` and ``sims4_st_bridge.json``."""
    out = Path(output_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    source_root = Path(__file__).resolve().parent / "bridge_mod"
    ts4script_path = out / "Sims4ST_Bridge.ts4script"
    stale_pie = out / "Sims4ST_PieMenu.package"
    cfg_path = out / "sims4_st_bridge.json"

    script_res = build_ts4script(
        str(source_root),
        str(ts4script_path),
        module_name="sims4_st",
        strict=True,
        emit_py37_loader=True,
    )
    if not script_res.compatible:
        return {
            "ok": False,
            "error": "Python 3.7 gatekeeper rejected bridge_mod source",
            "script": script_res.as_dict(),
        }

    removed_stale_pie = False
    if stale_pie.exists():
        stale_pie.unlink()
        removed_stale_pie = True

    cfg_data = {
        "host": host,
        "port": port,
        "token": token,
        "reply_ui_mode": reply_ui_mode,
        "reply_delay_ms": 1500,
        "scene_lock_seconds": 600,
        "freeze_needs_while_locked": True,
        "allow_temp_props": True,
        "observe_player_actions": True,
        "observe_cooldown_s": 3.0,
    }
    cfg_path.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "output_dir": str(out),
        "ts4script": script_res.as_dict(),
        "removed_stale_pie_menu": removed_stale_pie,
        "config_path": str(cfg_path),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sims4-st-build",
        description="Build Sims4ST_Bridge.ts4script and sims4_st_bridge.json.",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=45792)
    parser.add_argument("--token", type=str, default="")
    parser.add_argument("--ui", choices=("hud", "notification", "modal"), default="hud")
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
