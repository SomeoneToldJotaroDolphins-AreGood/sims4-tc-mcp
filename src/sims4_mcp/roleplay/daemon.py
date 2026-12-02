"""Headless Sims 4-ST background daemon (``sims4-st-daemon``)."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import traceback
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
from .llm_client import DryRunLLMClient, LLMClient, OpenAICompatClient
from .memory import SessionStore
from .worldbook import list_worldbooks


def append_daemon_log(home: Path | str | None, message: str) -> None:
    """Append a timestamped diagnostic line to ``<home>/daemon.log`` safely."""
    try:
        rp_home = resolve_home(home)
        rp_home.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with (rp_home / "daemon.log").open("a", encoding="utf-8") as fh:
            for line in message.rstrip().splitlines() or [""]:
                fh.write(f"[{stamp}] {line}\n")
    except OSError:
        pass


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
        ui_mode: str | None = None,
        dry_run: bool = False,
    ) -> None:
        self.home = init_workspace(home)
        load_env_file(self.home)
        self.config = config or load_config(self.home)
        if profile and profile in self.config.profiles:
            self.config.active_profile = profile
        if ui_mode in ("hud", "notification", "modal"):
            self.config.ui.reply_ui_mode = ui_mode  # type: ignore[assignment]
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
            on_control=self.handle_control,
            ui_mode=self.config.ui.reply_ui_mode,
        )
        self.rpc_client = BridgeRPCClient(hub=self.hub, token=self.config.bridge.token)
        self.harness = RoleplayHarness(
            config=self.config,
            bridge=self.rpc_client,
            home=self.home,
            llm=self.llm,
        )

    def _log(self, message: str) -> None:
        append_daemon_log(self.home, message)

    async def start(self) -> None:
        set_active_hub(self.hub)
        await self.hub.start()
        self._log(
            f"daemon started host={self.hub.host} port={self.hub.actual_port} "
            f"control_port={self.hub.actual_control_port} "
            f"profile={self.config.active_profile} ui_mode={self.config.ui.reply_ui_mode}"
        )

    async def stop(self) -> None:
        self._log("daemon stopping")
        set_active_hub(None)
        await self.hub.stop()

    def _status_payload(self) -> dict:
        return {
            "ok": True,
            "connected": self.hub.is_connected,
            "profile": self.config.active_profile,
            "ui_mode": self.config.ui.reply_ui_mode,
            "active_character": self.config.active_character,
            "active_persona": self.config.active_persona,
            "characters": [c.card_id for c in list_characters(self.home)],
            "personas": [p.persona_id for p in list_personas(self.home)],
            "profiles": list(self.config.profiles.keys()),
            "adapters": self.hub.adapters,
        }

    async def handle_control(self, method: str, params: dict) -> dict | None:
        """Handle local HUD/CLI control-plane requests (`daemon.*`)."""
        if not method.startswith("daemon."):
            return None

        if method == "daemon.status":
            return self._status_payload()

        if method == "daemon.scene":
            if self.hub.is_connected:
                scene = await self.hub.rpc(
                    "get_scene_context",
                    {"radius": float(params.get("radius") or 16.0)},
                    timeout=4.0,
                )
            else:
                scene = {"ok": False, "sims": [], "lot": {}}
            return {**self._status_payload(), "scene": scene}

        if method == "daemon.chat":
            text = str(params.get("text") or "").strip()
            if not text:
                return {"ok": False, "error": "empty_text"}
            t0 = time.monotonic()
            self._log(
                f"daemon.chat start len={len(text)} profile={self.config.active_profile} "
                f"card={params.get('card_id') or self.config.active_character}"
            )
            try:
                result = await self.harness.process_turn(
                    text,
                    actor_sim_id=params.get("actor_sim_id"),
                    target_sim_id=params.get("target_sim_id"),
                    card_id=params.get("card_id"),
                    persona_id=params.get("persona_id"),
                    suppress_game_reply=(self.config.ui.reply_ui_mode == "hud"),
                )
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self._log(
                    f"daemon.chat ok elapsed_ms={elapsed_ms:.0f} "
                    f"model={result.model_used} action_model={result.action_model_used} "
                    f"action_error={result.action_error or 'none'}"
                )
                return {"ok": True, **result.model_dump()}
            except Exception as exc:  # noqa: BLE001
                self._log(f"daemon.chat error: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        if method == "daemon.spawn_card":
            cid = str(params.get("card_id") or self.config.active_character)
            try:
                card = find_character_card(cid, self.home)
                bp = build_cas_blueprint(card, mode=str(params.get("mode") or "spawn"))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            return await self.hub.rpc("generate_sim_from_card", bp)

        if method == "daemon.assign_card":
            cid = str(params.get("card_id") or "")
            try:
                find_character_card(cid, self.home)
            except FileNotFoundError as exc:
                return {"ok": False, "error": str(exc)}
            self.config.active_character = cid
            return {"ok": True, "active_character": cid}

        if method == "daemon.switch_profile":
            prof = str(params.get("profile") or "")
            if prof not in self.config.profiles:
                return {"ok": False, "error": f"unknown profile {prof!r}"}
            self.config.active_profile = prof
            self.harness.llm = DryRunLLMClient() if prof == "dry_run" else OpenAICompatClient()
            return {"ok": True, "profile": prof}

        if method == "daemon.history":
            cid = str(params.get("card_id") or self.config.active_character)
            pid = str(params.get("persona_id") or self.config.active_persona)
            limit = int(params.get("limit") or self.config.memory.history_window)
            turns = SessionStore(f"{pid}__{cid}", self.home).recent_turns(limit)
            return {
                "ok": True,
                "turns": [t.model_dump() for t in turns],
                "character": cid,
                "persona": pid,
            }

        if method == "daemon.end_scene":
            cid = str(params.get("card_id") or self.config.active_character)
            pid = str(params.get("persona_id") or self.config.active_persona)
            SessionStore(f"{pid}__{cid}", self.home).clear()
            if params.get("sim_id") and self.hub.is_connected:
                await self.hub.rpc(
                    "mutate_game_state",
                    {"sim_id": int(params["sim_id"]), "hold_autonomy": False},
                )
            return {"ok": True}

        return {"ok": False, "error": f"unknown control method {method!r}"}

    async def handle_event(self, event: str, data: dict) -> None:
        try:
            if event == "player_input":
                text = str(data.get("text") or "").strip()
                if not text:
                    return
                if self.config.ui.reply_ui_mode != "hud":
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
                    self.harness.llm = DryRunLLMClient() if prof == "dry_run" else OpenAICompatClient()
                    await self.hub.rpc("show_notification", {"title": "Sims 4-ST", "text": f"Profile: {prof}"})
            elif event == "set_ui_mode":
                mode = str(data.get("ui_mode") or "notification")
                if mode in ("hud", "notification", "modal"):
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
            self._log(f"handle_event({event}) error: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
            await self.hub.rpc("show_error", {"error": f"{type(exc).__name__}: {exc}"})


async def _serve(args: argparse.Namespace) -> None:
    daemon = RoleplayDaemon(
        home=args.home,
        host=args.host,
        port=args.port,
        control_port=args.control_port,
        profile=args.profile,
        ui_mode=args.ui,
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
            "ui_mode": daemon.config.ui.reply_ui_mode,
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
    parser.add_argument("--ui", choices=("hud", "notification", "modal"), default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        asyncio.run(_serve(args))
    except KeyboardInterrupt:
        pass
    return 0
