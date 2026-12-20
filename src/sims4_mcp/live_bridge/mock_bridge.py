"""Interactive CLI Mock of the Sims 4 Bridge Mod (``sims4-st-mock``).

Speaks the exact same loopback TCP JSON-lines protocol as the Python 3.7
in-game bridge so the Router, Decision Model, static catalog lookup, MCP tools,
and turn loop can be tested end-to-end without launching The Sims 4.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel

from ..roleplay.daemon import RoleplayDaemon
from ..tuning import catalog


@dataclass
class MockSim:
    sim_id: int
    name: str
    mood: str = "Fine"
    posture: str = "Standing"
    friendship: int = 35
    romance: int = 10
    traits: list[int] = field(default_factory=list)
    buffs: list[int] = field(default_factory=list)
    cas_parts: dict[str, Any] = field(default_factory=dict)
    active_actions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sim_id": self.sim_id,
            "name": self.name,
            "mood": self.mood,
            "posture": self.posture,
            "friendship": self.friendship,
            "romance": self.romance,
            "traits": list(self.traits),
            "buffs": list(self.buffs),
            "active_actions": list(self.active_actions),
        }


class MockWorldState:
    """In-memory TS4 lot, Sims, objects, and optional mod adapters."""

    def __init__(self, with_ww_mock: bool = False, allow_temp_props: bool = False) -> None:
        self.lot: dict[str, Any] = {
            "name": "Willow Creek — Cozy Home",
            "venue": "Residential",
            "world": "Willow Creek",
            "region": "region_Residential_WillowCreek",
            "time_of_day": "Afternoon",
            "weather": "Sunny",
        }
        self.sims: dict[int, MockSim] = {
            1001: MockSim(sim_id=1001, name="Alex", mood="Fine", traits=[29571, 27915]),
            2001: MockSim(sim_id=2001, name="Jane Doe", mood="Happy", friendship=35, romance=10, traits=[9322, 27454]),
        }
        self.nearby_objects: list[dict[str, Any]] = [
            {"object_id": 5001, "name": "Water Glass", "tags": ["water", "drink", "glass"]},
            {"object_id": 5002, "name": "Kitchen Sink", "tags": ["sink", "plumbing"]},
            {"object_id": 5003, "name": "Comfy Sofa", "tags": ["sofa", "sit", "chair"]},
            {"object_id": 5004, "name": "Coffee Table", "tags": ["table", "surface"]},
            {"object_id": 5005, "name": "Bar Counter", "tags": ["bar", "counter"]},
            {"object_id": 5006, "name": "Comfy Bed", "tags": ["bed", "func_bed", "sit", "sleep"]},
        ]
        self.adapters: list[str] = ["wickedwhims"] if with_ww_mock else []
        self.allow_temp_props = allow_temp_props
        self.observe_player_actions: bool = True
        self.observe_cooldown_s: float = 3.0
        self.ui_mode: str = "notification"
        self.rendered_replies: list[dict[str, Any]] = []
        self.action_log: list[dict[str, Any]] = []
        self.mutation_log: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self._next_sim_id = 3001
        self._next_obj_id = 6001

    def remove_object(self, name: str) -> bool:
        before = len(self.nearby_objects)
        target = name.strip().lower()
        self.nearby_objects = [o for o in self.nearby_objects if o["name"].lower() != target]
        return len(self.nearby_objects) < before

    def add_object(self, name: str, tags: list[str] | None = None) -> dict[str, Any]:
        obj = {
            "object_id": self._next_obj_id,
            "name": name,
            "tags": tags or [w.lower() for w in name.split()],
        }
        self._next_obj_id += 1
        self.nearby_objects.append(obj)
        return obj

    def _find_matching_object(self, target_object_id: int | None, tag: str | None) -> dict[str, Any] | None:
        if target_object_id is not None:
            for o in self.nearby_objects:
                if o["object_id"] == target_object_id:
                    return o
        if tag:
            tl = tag.lower()
            for o in self.nearby_objects:
                if tl in o["name"].lower() or any(tl in t.lower() for t in o["tags"]):
                    return o
        return None

    def handle_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "set_action_observer":
            if "enabled" in params and params.get("enabled") is not None:
                self.observe_player_actions = bool(params.get("enabled"))
            if "cooldown_s" in params and params.get("cooldown_s") is not None:
                self.observe_cooldown_s = max(0.0, float(params.get("cooldown_s")))
            return {
                "enabled": self.observe_player_actions,
                "cooldown_s": self.observe_cooldown_s,
            }

        if method == "get_scene_context":
            return {
                "ok": True,
                "lot": self.lot,
                "sims": [s.as_dict() for s in self.sims.values()],
                "nearby_objects": list(self.nearby_objects),
                "adapters": list(self.adapters),
                "ui_mode": self.ui_mode,
            }

        if method == "get_world_map":
            return {
                "ok": True,
                "current_lot": dict(self.lot),
                "worlds": [
                    {
                        "neighborhood_id": 1,
                        "name": "Willow Creek",
                        "description": "Leafy riverside town with porch swings, cafes, and quiet oak-lined streets.",
                        "region_id": 100,
                        "region_tuning": "region_Residential_WillowCreek",
                        "lots": [
                            {"zone_id": 101, "name": "Cozy Home", "description": "Warm residential cottage."},
                            {"zone_id": 102, "name": "Magnolia Blossom Park", "description": "Central town park."},
                            {"zone_id": 103, "name": "The Blue Velvet", "description": "Neighborhood nightclub."},
                            {"zone_id": 104, "name": "Willow Creek Archive", "description": "Quiet town library."},
                            {"zone_id": 105, "name": "Crawdad Quarter Cafe", "description": "Cozy riverside cafe."},
                        ],
                    },
                    {
                        "neighborhood_id": 2,
                        "name": "Oasis Springs",
                        "description": "Sun-baked desert town with mid-century homes and neon lounges.",
                        "region_id": 101,
                        "region_tuning": "region_Residential_OasisSprings",
                        "lots": [
                            {"zone_id": 201, "name": "Desert Bloom Park", "description": "Palm-lined canyon park."},
                            {"zone_id": 202, "name": "The Solar Flare", "description": "Retro desert lounge."},
                            {"zone_id": 203, "name": "Rattlesnake Juice", "description": "Roadside bar."},
                        ],
                    },
                    {
                        "neighborhood_id": 3,
                        "name": "San Myshuno",
                        "description": "Bustling coastal metropolis of high-rise apartments, spice markets, and nightlife.",
                        "region_id": 102,
                        "region_tuning": "region_Residential_CityLife",
                        "lots": [
                            {"zone_id": 301, "name": "Waterside Warble", "description": "Spice Market karaoke bar."},
                            {"zone_id": 302, "name": "Casbah Gallery", "description": "Arts Quarter modern gallery."},
                            {"zone_id": 303, "name": "Planet Honey Pop!", "description": "Fashion District karaoke lounge."},
                            {"zone_id": 304, "name": "Stargazer Lounge", "description": "Uptown rooftop lounge."},
                        ],
                    },
                ],
            }

        if method == "execute_sim_actions":
            results: list[dict[str, Any]] = []
            for act in params.get("actions") or []:
                sim_id = int(act.get("sim_id", 0))
                sim = self.sims.get(sim_id)
                if sim is None:
                    results.append({"sim_id": sim_id, "status": "failed", "reason": "unknown_sim"})
                    continue
                aff_id = act.get("affordance_id")
                tag = act.get("target_object_tag")
                obj_id = act.get("target_object_id")

                # Detect object requirement from explicit tag/object_id or known object affordances (e.g., drink_Water=13328, drink_Coffee=13319, sit_On_Sofa=31564, seating_Sit_Bed_YAE=288609, bed_Nap=13091)
                inferred_tag = tag
                if inferred_tag is None and aff_id in (13328, 13319, 31564, 288609, 13091):
                    inferred_tag = {
                        13328: "water",
                        13319: "coffee",
                        31564: "sofa",
                        288609: "bed",
                        13091: "bed",
                    }[int(aff_id)]

                if inferred_tag is not None or obj_id is not None:
                    matched_obj = self._find_matching_object(obj_id, inferred_tag)
                    if matched_obj is not None:
                        entry = {
                            "sim_id": sim_id,
                            "sim_name": sim.name,
                            "affordance_id": aff_id,
                            "target_object": matched_obj["name"],
                            "status": "queued",
                            "fallback_used": False,
                        }
                        sim.active_actions.append(f"{aff_id}@{matched_obj['name']}")
                        results.append(entry)
                        self.action_log.append(entry)
                        continue

                    # Missing target object: fallback to gesture or temporary prop
                    fb_gesture = act.get("fallback_gesture") or act.get("fallback_affordance_id")
                    if fb_gesture:
                        entry = {
                            "sim_id": sim_id,
                            "sim_name": sim.name,
                            "requested_affordance_id": aff_id,
                            "missing_object_tag": inferred_tag,
                            "fallback_gesture": fb_gesture,
                            "status": "fallback_queued",
                            "fallback_used": True,
                        }
                        sim.active_actions.append(f"fallback:{fb_gesture}")
                        results.append(entry)
                        self.action_log.append(entry)
                        continue
                    if self.allow_temp_props and inferred_tag:
                        prop = self.add_object(f"Temp {inferred_tag.title()}", [inferred_tag])
                        entry = {
                            "sim_id": sim_id,
                            "sim_name": sim.name,
                            "affordance_id": aff_id,
                            "target_object": prop["name"],
                            "status": "temp_prop_spawned",
                            "fallback_used": True,
                        }
                        results.append(entry)
                        self.action_log.append(entry)
                        continue
                    results.append({
                        "sim_id": sim_id,
                        "status": "failed",
                        "reason": f"missing_object:{inferred_tag}",
                    })
                    continue

                entry = {
                    "sim_id": sim_id,
                    "sim_name": sim.name,
                    "affordance_id": aff_id,
                    "animation_id": act.get("animation_id"),
                    "target_sim_id": act.get("target_sim_id"),
                    "status": "queued",
                    "fallback_used": False,
                }
                sim.active_actions.append(str(aff_id or act.get("animation_id")))
                results.append(entry)
                self.action_log.append(entry)
            return {"results": results}

        if method == "mutate_game_state":
            sim_id = int(params.get("sim_id", 0))
            sim = self.sims.get(sim_id)
            if sim is None:
                return {"applied": False, "error": f"unknown sim {sim_id}"}
            deltas = params.get("relationship_deltas") or {}
            if "friendship" in deltas:
                sim.friendship = max(-100, min(100, sim.friendship + int(deltas["friendship"])))
            if "romance" in deltas:
                sim.romance = max(-100, min(100, sim.romance + int(deltas["romance"])))
            if params.get("mood"):
                sim.mood = str(params["mood"]).strip().replace("Mood_", "").title()
            for b in params.get("add_buffs") or []:
                bid = int(b)
                if bid not in sim.buffs:
                    sim.buffs.append(bid)
                if bid in (12488, 10658, 37657):
                    sim.mood = "Flirty"
                elif bid in (12490, 10655, 37684, 37658) and sim.mood == "Fine":
                    sim.mood = "Happy"
                elif bid == 10649:
                    sim.mood = "Playful"
                elif bid == 10651:
                    sim.mood = "Embarrassed"
                elif bid == 10647:
                    sim.mood = "Angry"
                elif bid == 10653:
                    sim.mood = "Bored"
            for b in params.get("remove_buffs") or []:
                if int(b) in sim.buffs:
                    sim.buffs.remove(int(b))
            for t in params.get("add_traits") or []:
                if int(t) not in sim.traits:
                    sim.traits.append(int(t))
            for t in params.get("remove_traits") or []:
                if int(t) in sim.traits:
                    sim.traits.remove(int(t))
            diff = {
                "sim_id": sim_id,
                "sim_name": sim.name,
                "friendship": sim.friendship,
                "romance": sim.romance,
                "mood": sim.mood,
                "buffs": list(sim.buffs),
                "traits": list(sim.traits),
            }
            self.mutation_log.append(diff)
            return {"applied": True, **diff}

        if method == "generate_sim_from_card":
            mode = params.get("mode", "spawn")
            target_id = params.get("target_sim_id")
            trait_ids = [
                int(t["id"]) if isinstance(t, dict) else int(t)
                for t in (params.get("traits") or [])
                if (isinstance(t, dict) and t.get("id") is not None) or (not isinstance(t, dict) and t is not None)
            ]
            if mode == "edit_existing" and target_id in self.sims:
                sim = self.sims[int(target_id)]
                sim.name = params.get("full_name") or sim.name
                sim.traits = trait_ids or sim.traits
                sim.cas_parts = params.get("cas_parts_by_slot") or {}
            else:
                new_id = self._next_sim_id
                self._next_sim_id += 1
                sim = MockSim(
                    sim_id=new_id,
                    name=params.get("full_name") or "New Sim",
                    traits=trait_ids,
                    cas_parts=params.get("cas_parts_by_slot") or {},
                )
                self.sims[new_id] = sim
            return {
                "sim_id": sim.sim_id,
                "full_name": sim.name,
                "traits": sim.traits,
                "cas_parts_by_slot": sim.cas_parts,
                "warnings": params.get("warnings") or [],
            }

        if method == "delete_sim":
            sid = int(params.get("sim_id") or 0)
            if not sid:
                return {"ok": False, "error": "missing sim_id"}
            if sid == 1001:
                return {"ok": False, "error": "cannot_delete_active_sim", "sim_id": sid}
            sim = self.sims.pop(sid, None)
            if sim is None:
                return {"ok": False, "error": f"unknown sim_id {sid}"}
            return {
                "ok": True,
                "sim_id": sid,
                "full_name": sim.name,
                "deleted": True,
                "household_cleaned": False,
            }

        if method == "invoke_mod_adapter":
            adapter = str(params.get("adapter") or "")
            if adapter not in self.adapters:
                return {"adapter": adapter, "status": "adapter_not_loaded"}
            return {
                "adapter": adapter,
                "action": params.get("action"),
                "status": "executed",
                "params": params.get("params") or {},
            }

        if method == "show_reply":
            self.rendered_replies.append(params)
            return {"displayed": True, "ui_mode": params.get("ui_mode", self.ui_mode)}

        if method == "set_ui_mode":
            self.ui_mode = str(params.get("ui_mode") or "notification")
            return {"ui_mode": self.ui_mode}

        if method == "show_thinking":
            return {"shown": True}

        if method == "show_notification":
            self.notifications.append(params)
            return {"shown": True}

        if method == "show_error":
            self.errors.append(str(params.get("error") or ""))
            return {"shown": True}

        if method == "hold_autonomy":
            held = []
            seen_ids = set()
            raw_ids = list(params.get("sim_ids") or ())
            if params.get("sim_id") is not None:
                raw_ids.append(params.get("sim_id"))
            for raw_id in raw_ids:
                if not raw_id:
                    continue
                sid = int(raw_id)
                if sid not in seen_ids:
                    seen_ids.add(sid)
                    held.append(sid)
            return {"held": held}

        if method == "release_autonomy":
            return {"released": True}

        if method == "assets_list":
            return {"received": True, **params}

        return {"unknown_method": method}


class MockBridgeClient:
    """Async TCP client speaking the Sims 4-ST duplex IPC protocol."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 45792,
        token: str = "",
        world: MockWorldState | None = None,
        console: Console | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.world = world or MockWorldState()
        self.console = console
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._rx_task: asyncio.Task | None = None
        self._reply_event = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._connected = False

    async def connect(self) -> dict[str, Any]:
        self._reader, self._writer = await asyncio.open_connection(
            self.host, self.port, limit=16 * 1024 * 1024
        )
        hello = {
            "type": "hello",
            "token": self.token,
            "game_version": "mock-1.112",
            "adapters": self.world.adapters,
        }
        await self._send(hello)
        ack_line = await asyncio.wait_for(self._reader.readline(), timeout=5.0)
        ack = json.loads(ack_line.decode("utf-8"))
        if not ack.get("ok"):
            raise ConnectionError(f"Bridge handshake rejected: {ack}")
        self.world.ui_mode = str(ack.get("ui_mode") or self.world.ui_mode)
        self._connected = True
        self._rx_task = asyncio.create_task(self._recv_loop())
        return ack

    async def close(self) -> None:
        if self._rx_task is not None:
            self._rx_task.cancel()
            try:
                await self._rx_task
            except asyncio.CancelledError:
                pass
            self._rx_task = None
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._writer = None

    async def _send(self, payload: dict[str, Any]) -> None:
        assert self._writer is not None
        async with self._write_lock:
            self._writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await self._writer.drain()

    async def send_event(self, event: str, data: dict[str, Any] | None = None) -> None:
        await self._send({"type": "event", "event": event, "data": data or {}})

    async def send_turn_and_wait(self, text: str, timeout: float = 30.0) -> dict[str, Any]:
        self._reply_event.clear()
        prev_errors = len(self.world.errors)
        prev_replies = len(self.world.rendered_replies)
        await self.send_event("player_input", {"text": text})
        await asyncio.wait_for(self._reply_event.wait(), timeout=timeout)
        if len(self.world.errors) > prev_errors:
            return {"ok": False, "error": self.world.errors[-1]}
        if len(self.world.rendered_replies) <= prev_replies:
            return {"ok": False, "error": "bridge_disconnected"}
        return {"ok": True, "reply": self.world.rendered_replies[-1]}

    async def _recv_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                msg = json.loads(line.decode("utf-8"))
                if msg.get("type") == "rpc":
                    req_id = msg.get("id")
                    method = str(msg.get("method") or "")
                    params = msg.get("params") or {}
                    try:
                        result = self.world.handle_rpc(method, params)
                        await self._send({"type": "rpc_result", "id": req_id, "ok": True, "result": result})
                    except Exception as exc:  # noqa: BLE001
                        await self._send({"type": "rpc_result", "id": req_id, "ok": False, "error": str(exc)})
                    if method in ("show_reply", "show_error"):
                        self._reply_event.set()
        finally:
            self._connected = False
            self._reply_event.set()


def _render_turn_result(console: Console, world: MockWorldState, reply_payload: dict[str, Any],
                        action_start: int, mutation_start: int) -> None:
    new_actions = world.action_log[action_start:]
    new_mutations = world.mutation_log[mutation_start:]

    if new_actions:
        lines = []
        for a in new_actions:
            if a.get("fallback_used"):
                lines.append(
                    f"[yellow]FALLBACK[/yellow] {a.get('sim_name')} "
                    f"(missing={a.get('missing_object_tag')} -> {a.get('fallback_gesture')})"
                )
            else:
                lines.append(
                    f"[green]QUEUED[/green] {a.get('sim_name')}: affordance={a.get('affordance_id')} "
                    f"target={a.get('target_object') or a.get('target_sim_id') or 'self'}"
                )
        console.print(Panel("\n".join(lines), title="TS4 Simulation Actions", border_style="cyan"))

    if new_mutations:
        m_lines = [
            f"{m['sim_name']}: friendship={m['friendship']} romance={m['romance']} "
            f"mood={m['mood']} buffs={m['buffs']}"
            for m in new_mutations
        ]
        console.print(Panel("\n".join(m_lines), title="State Mutations", border_style="magenta"))

    speaker = reply_payload.get("speaker_name", "Character")
    ui_mode = reply_payload.get("ui_mode", "notification")
    pages = reply_payload.get("pages") or [reply_payload.get("text", "")]
    for idx, page in enumerate(pages, 1):
        if ui_mode == "notification":
            footer = "[bold cyan][Reply][/bold cyan]  [dim][Continue][/dim]  [dim][Close][/dim]"
            title = f"UiDialogNotification — {speaker}" + (f" ({idx}/{len(pages)})" if len(pages) > 1 else "")
            console.print(Panel(f"{page}\n\n{footer}", title=title, border_style="green"))
        else:
            footer = "[bold green][Reply][/bold green]  [dim][Continue][/dim]  [dim][End Scene][/dim]"
            title = f"UiDialogOkCancel (Modal) — {speaker}"
            console.print(Panel(f"{page}\n\n{footer}", title=title, border_style="blue"))


async def _interactive_session(args: argparse.Namespace) -> int:
    console = Console()
    catalog.seed_builtin_fallback_catalog()

    daemon: RoleplayDaemon | None = None
    host = args.host
    port = args.port

    if args.standalone:
        daemon = RoleplayDaemon(
            home=args.home,
            host="127.0.0.1",
            port=0,
            control_port=0,
            dry_run=args.dry_run,
        )
        if args.profile:
            daemon.config.active_profile = args.profile
            if args.profile == "dry_run":
                from ..roleplay.llm_client import DryRunLLMClient
                daemon.harness.llm = DryRunLLMClient()
        if args.ui:
            daemon.config.ui.reply_ui_mode = args.ui
            daemon.hub.ui_mode = args.ui
        await daemon.start()
        host = daemon.hub.host
        port = daemon.hub.actual_port

    world = MockWorldState(with_ww_mock=args.with_ww_mock)
    client = MockBridgeClient(host=host, port=port, token=args.token, world=world, console=console)
    try:
        ack = await client.connect()
        console.print(
            Panel(
                f"Connected to {host}:{port} | ui_mode={ack.get('ui_mode')} | "
                f"adapters={world.adapters or ['none']}\n"
                "Type dialogue + *inline actions*, or /help for commands.",
                title="Sims 4-ST Mock Bridge",
                border_style="cyan",
            )
        )

        while True:
            if sys.stdin.isatty():
                line = await asyncio.to_thread(input, "Persona> ")
            else:
                raw = await asyncio.to_thread(sys.stdin.readline)
                if not raw:
                    break
                line = raw.rstrip("\r\n")

            text = line.strip()
            if not text:
                continue
            if text in ("/quit", "/exit"):
                break
            if text == "/help":
                console.print(
                    "Commands: /context, /profile <name>, /ui <notification|modal>, "
                    "/card <id>, /persona <id>, /spawn <card_id>, /remove-obj <name>, "
                    "/add-obj <name>, /seed-catalog, /quit"
                )
                continue
            if text == "/context":
                console.print_json(json.dumps(world.handle_rpc("get_scene_context", {})))
                continue
            if text == "/seed-catalog":
                n = catalog.seed_builtin_fallback_catalog()
                console.print(f"Seeded {n} catalog items (total={catalog.catalog_status()['items']}).")
                continue
            if text.startswith("/ui "):
                mode = text.split(None, 1)[1].strip()
                await client.send_event("set_ui_mode", {"ui_mode": mode})
                await asyncio.sleep(0.05)
                console.print(f"UI mode set to: {world.ui_mode}")
                continue
            if text.startswith("/profile "):
                prof = text.split(None, 1)[1].strip()
                await client.send_event("switch_profile", {"profile": prof})
                await asyncio.sleep(0.05)
                console.print(f"Requested profile switch: {prof}")
                continue
            if text.startswith("/card "):
                cid = text.split(None, 1)[1].strip()
                await client.send_event("assign_card", {"card_id": cid})
                console.print(f"Assigned card: {cid}")
                continue
            if text.startswith("/persona "):
                pid = text.split(None, 1)[1].strip()
                await client.send_event("select_persona", {"persona_id": pid})
                console.print(f"Selected persona: {pid}")
                continue
            if text.startswith("/spawn "):
                cid = text.split(None, 1)[1].strip()
                await client.send_event("spawn_from_card", {"card_id": cid})
                await asyncio.sleep(0.1)
                console.print(f"Sims on lot: {[s.name for s in world.sims.values()]}")
                continue
            if text.startswith("/remove-obj "):
                name = text.split(None, 1)[1].strip()
                ok = world.remove_object(name)
                console.print(f"Removed {name!r}: {ok}")
                continue
            if text.startswith("/add-obj "):
                name = text.split(None, 1)[1].strip()
                obj = world.add_object(name)
                console.print(f"Added object: {obj}")
                continue

            act_start = len(world.action_log)
            mut_start = len(world.mutation_log)
            res = await client.send_turn_and_wait(text)
            if not res.get("ok"):
                console.print(f"[red]Error:[/red] {res.get('error')}")
            else:
                _render_turn_result(console, world, res["reply"], act_start, mut_start)
    except EOFError:
        pass
    finally:
        await client.close()
        if daemon is not None:
            await daemon.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sims4-st-mock",
        description="Interactive CLI Mock of the Sims 4 Bridge Mod.",
    )
    parser.add_argument("--standalone", action="store_true",
                        help="Run an in-process RoleplayDaemon and connect to it over TCP")
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=45792)
    parser.add_argument("--token", type=str, default="")
    parser.add_argument("--profile", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ui", choices=("notification", "modal"), default=None)
    parser.add_argument("--with-ww-mock", action="store_true")
    parser.add_argument("--home", type=Path, default=None)
    args = parser.parse_args(argv)
    if not args.standalone and args.port == 45792 and args.dry_run:
        args.standalone = True
    try:
        return asyncio.run(_interactive_session(args))
    except KeyboardInterrupt:
        return 0
