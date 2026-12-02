"""Headless Sims 4-ST background daemon (``sims4-st-daemon``)."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from ..live_bridge.session_client import (
    BridgeRPCClient,
    BridgeSessionHub,
    set_active_hub,
)
from ..tuning import catalog
from .cards import build_cas_blueprint, find_character_card, list_characters, list_personas
from .config import RoleplayConfig, init_workspace, load_config, load_env_file, resolve_home
from .harness import RoleplayHarness
from .llm_client import DryRunLLMClient, LLMClient
from .memory import SessionStore
from .worldbook import list_worldbooks


class RoleplayDaemon:
    """Runs the loopback IPC hub and dispatches game events through ``RoleplayHarness``."""

    def __init__(
        self,
        *,
        home: Path | str | None = None,
        config: RoleplayConfig | None = None,
        llm: LLMClient | None = None,
        host: str | None = None,
        port: int | None = None,
        control_port: int | None = None,
        profile: str | None = None,
        dry_run: bool = False,
    ) -> None:
        self.home = init_workspace(home)
        load_env_file(self.home)
        self.config = config or load_config(self.home)
        if profile and profile in self.config.profiles:
            self.config.active_profile = profile
        if dry_run:
            self.config.active_profile = "dry_run"
        self.llm: LLMClient | None = DryRunLLMClient() if (dry_run or llm is None and self.config.active_profile == "dry_run") else llm

        bhost = host or self.config.bridge.host
        bport = port if port is not None else self.config.bridge.port
        cport = control_port if control_port is not None else self.config.bridge.control_port

        self.hub = BridgeSessionHub(
            host=bhost,
            port=bport,
            control_port=cport,
            token=self.config.bridge.token,
            on_event=self.handle_event,
            ui_mode=self.config.ui.reply_ui_mode,
        )
        self.rpc_client = BridgeRPCClient(hub=self.hub, token=self.config.bridge.token)
        self.harness = RoleplayHarness(
            config=self.config,
            bridge=self.rpc_client,
            home=self.home,
            llm=self.llm,
        )

    async def start(self) -> None:
        set_active_hub(self.hub)
        await self.hub.start()

    async def stop(self) -> None:
        set_active_hub(None)
        await self.hub.stop()

    async def handle_event(self, event: str, data: dict) -> None:
        try:
            if event == "player_input":
                text = str(data.get("text") or "").strip()
                if not text:
                    return
                await self.hub.rpc(
                    "show_thinking",
                    {"speaker_name": data.get("character_name") or self.config.active_character},
                )
                await self.harness.process_turn(
                    text,
                    actor_sim_id=data.get("actor_sim_id"),
                    target_sim_id=data.get("target_sim_id"),
                    card_id=data.get("card_id"),
                    persona_id=data.get("persona_id"),
                )
            elif event == "switch_profile":
                prof = str(data.get("profile") or "")
                if prof in self.config.profiles:
                    self.config.active_profile = prof
                    if prof == "dry_run":
                        self.harness.llm = DryRunLLMClient()
                    await self.hub.rpc("show_notification", {"title": "Sims 4-ST", "text": f"Profile: {prof}"})
            elif event == "set_ui_mode":
                mode = str(data.get("ui_mode") or "notification")
                if mode in ("notification", "modal"):
                    self.config.ui.reply_ui_mode = mode  # type: ignore[assignment]
                    self.hub.ui_mode = mode
                    await self.hub.rpc("set_ui_mode", {"ui_mode": mode})
            elif event == "assign_card":
                cid = str(data.get("card_id") or "")
                find_character_card(cid, self.home)
                self.config.active_character = cid
            elif event == "select_persona":
                self.config.active_persona = str(data.get("persona_id") or "default")
            elif event == "toggle_worldbook":
                wb = str(data.get("book_id") or "")
                if wb in self.config.active_worldbooks:
                    self.config.active_worldbooks.remove(wb)
                elif wb:
                    self.config.active_worldbooks.append(wb)
            elif event == "request_memory":
                session_key = f"{self.config.active_persona}__{self.config.active_character}"
                mem = SessionStore(session_key, self.home).load_memory()
                await self.hub.rpc("show_notification", {
                    "title": f"Memory ({self.config.active_character})",
                    "text": mem.rolling_summary or f"Beats: {mem.beat_count}, Tone: {mem.emotional_tone}",
                })
            elif event == "end_scene":
                session_key = f"{self.config.active_persona}__{self.config.active_character}"
                SessionStore(session_key, self.home).clear()
            elif event == "spawn_from_card":
                cid = str(data.get("card_id") or self.config.active_character)
                card = find_character_card(cid, self.home)
                bp = build_cas_blueprint(card, mode=str(data.get("mode") or "spawn"))
                await self.hub.rpc("generate_sim_from_card", bp)
            elif event == "reindex_mods":
                res = await asyncio.to_thread(catalog.build_catalog_index, run_extractor=True)
                await self.hub.rpc("show_notification", {
                    "title": "Sims 4-ST Catalog",
                    "text": f"Indexed {res.get('total_items', 0)} items.",
                })
            elif event == "list_assets":
                await self.hub.rpc("assets_list", {
                    "characters": [c.card_id for c in list_characters(self.home)],
                    "personas": [p.persona_id for p in list_personas(self.home)],
                    "worldbooks": [w.book_id for w in list_worldbooks(self.home)],
                    "profiles": list(self.config.profiles.keys()),
                })
        except Exception as exc:  # noqa: BLE001
            await self.hub.rpc("show_error", {"error": f"{type(exc).__name__}: {exc}"})


async def _serve(args: argparse.Namespace) -> None:
    daemon = RoleplayDaemon(
        home=args.home,
        host=args.host,
        port=args.port,
        control_port=args.control_port,
        profile=args.profile,
        dry_run=args.dry_run,
    )
    await daemon.start()
    print(
        json.dumps({
            "status": "listening",
            "home": str(daemon.home),
            "bridge": f"{daemon.hub.host}:{daemon.hub.actual_port}",
            "control": f"{daemon.hub.host}:{daemon.hub.actual_control_port}",
            "profile": daemon.config.active_profile,
        }),
        flush=True,
    )
    try:
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await daemon.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sims4-st-daemon", description="Run the headless Sims 4-ST daemon.")
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--host", type=str, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--control-port", type=int, default=None)
    parser.add_argument("--profile", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        asyncio.run(_serve(args))
    except KeyboardInterrupt:
        pass
    return 0
