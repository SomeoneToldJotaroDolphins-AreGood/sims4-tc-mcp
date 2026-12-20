# -*- coding: utf-8 -*-
"""Singleton BridgeRuntime wiring IPC, UI, AutonomyLock, and Mod Adapters."""

from .adapters import AdapterRegistry
from .config import load_bridge_config, log_info
from .context import get_scene_context, get_world_map
from .executor import (
    PendingMixerQueue,
    SceneAutonomyLock,
    execute_sim_actions,
    filter_valid_affordances,
)
from .ipc import BridgeIPCClient
from .observer import PlayerActionObserver
from .state_mutator import (
    apply_sim_appearance_rpc,
    capture_sim_appearance,
    delete_sim,
    filter_valid_casparts,
    generate_sim_from_card,
    mutate_game_state,
    open_sim_in_cas,
)
from .ui.native_dialogs import NativeRoleplayUI

_RUNTIME = None


class BridgeRuntime(object):
    """Main-thread coordinator for Sims 4-ST inside the game."""

    def __init__(self, config=None, ui=None, adapters=None):
        self.config = config or load_bridge_config()
        self.adapters = adapters or AdapterRegistry()
        self.autonomy_lock = SceneAutonomyLock(
            default_seconds=self.config.scene_lock_seconds,
            freeze_needs=self.config.freeze_needs_while_locked,
        )
        self.pending_mixers = PendingMixerQueue(on_dispatched=self._on_pending_mixer_dispatched)
        self.action_observer = PlayerActionObserver(
            on_action=self._on_observed_player_action,
            enabled=self.config.observe_player_actions,
            cooldown_s=self.config.observe_cooldown_s,
        )
        self.ui = ui or NativeRoleplayUI(ui_mode=self.config.reply_ui_mode)
        self.ipc = BridgeIPCClient(
            host=self.config.host,
            port=self.config.port,
            token=self.config.token,
            adapters_provider=self.adapters.available_names,
            rpc_dispatcher=self.handle_rpc,
            on_connected=self._on_connected,
            on_tick=self._on_tick,
        )
        self.last_actor_sim_id = 0
        self.last_target_sim_id = 0
        self.last_target_name = ""
        self._pending_picker = None

    def _on_pending_mixer_dispatched(self, sim_id, aff_id, requested_aff_id=None):
        if aff_id:
            self.action_observer.record_script_action(sim_id, aff_id, ttl_s=8.0)
        if requested_aff_id:
            self.action_observer.record_script_action(sim_id, requested_aff_id, ttl_s=8.0)

    def _on_tick(self):
        self.action_observer.ensure_installed()
        self.autonomy_lock.tick()
        self.pending_mixers.tick()

    def start(self):
        self.ipc.install_zone_pump()
        self.action_observer.install()
        self.ipc.start()
        log_info("Sims 4-ST BridgeRuntime started")

    def stop(self):
        self.action_observer.uninstall()
        self.pending_mixers.clear()
        self.autonomy_lock.unlock_all()
        self.ipc.stop()

    def _on_connected(self, ack):
        ui_mode = ack.get("ui_mode")
        if ui_mode:
            self.ui.set_ui_mode(str(ui_mode))
        if "observe_player_actions" in ack:
            self.action_observer.set_enabled(bool(ack.get("observe_player_actions")))
        if "observe_cooldown_s" in ack and ack.get("observe_cooldown_s") is not None:
            try:
                self.action_observer.set_cooldown(float(ack.get("observe_cooldown_s")))
            except (TypeError, ValueError):
                pass
        self.action_observer.ensure_installed()
        self.adapters.refresh()

    def _on_observed_player_action(self, payload):
        if self.ipc.is_connected:
            self.ipc.send_event("player_action", payload)

    def open_conversation(self, actor_sim_id, target_sim_id, target_name=""):
        self.last_actor_sim_id = int(actor_sim_id or 0)
        self.last_target_sim_id = int(target_sim_id or 0)
        self.last_target_name = str(target_name or "")
        if self.last_actor_sim_id:
            self.autonomy_lock.lock_sim(self.last_actor_sim_id)
        if self.last_target_sim_id:
            self.autonomy_lock.lock_sim(self.last_target_sim_id)

        def _on_submit(text):
            self.ipc.send_event("player_input", {
                "text": text,
                "actor_sim_id": self.last_actor_sim_id or None,
                "target_sim_id": self.last_target_sim_id or None,
                "character_name": self.last_target_name or None,
            })

        self.ui.open_input_dialog(
            self.last_actor_sim_id,
            self.last_target_sim_id,
            self.last_target_name,
            _on_submit,
        )

    def open_assign_card_picker(self, target_sim_id):
        self.last_target_sim_id = int(target_sim_id or 0)
        self._pending_picker = "assign_card"
        self.ipc.send_event("list_assets", {})

    def open_settings_picker(self):
        rows = [
            {"id": "ui_notification", "name": "Reply UI: Non-Blocking Notification", "description": "Keeps animations unpaused with quick Reply button"},
            {"id": "ui_modal", "name": "Reply UI: Focused Modal Dialog", "description": "Pauses gameplay while reading longer replies"},
            {"id": "pick_persona", "name": "Select Persona...", "description": "Choose active player Persona"},
            {"id": "pick_profile", "name": "Switch Model Routing Profile...", "description": "Switch OpenRouter / NanoGPT / DryRun profile"},
            {"id": "spawn_card", "name": "Spawn Sim from Character Card...", "description": "Create Sim from local Character Card"},
            {"id": "toggle_react", "name": "Toggle Auto-React to In-Game Actions", "description": "Currently {}".format("ON" if self.action_observer.enabled else "OFF")},
            {"id": "reindex_mods", "name": "Re-index Mods Catalog", "description": "Rescan Mods/ packages via ts4-extract"},
        ]

        def _on_choice(choice):
            if choice == "ui_notification":
                self.ipc.send_event("set_ui_mode", {"ui_mode": "notification"})
            elif choice == "ui_modal":
                self.ipc.send_event("set_ui_mode", {"ui_mode": "modal"})
            elif choice == "pick_persona":
                self._pending_picker = "select_persona"
                self.ipc.send_event("list_assets", {})
            elif choice == "pick_profile":
                self._pending_picker = "switch_profile"
                self.ipc.send_event("list_assets", {})
            elif choice == "spawn_card":
                self._pending_picker = "spawn_from_card"
                self.ipc.send_event("list_assets", {})
            elif choice == "toggle_react":
                self.ipc.send_event("set_react_mode", {"toggle": True})
            elif choice == "reindex_mods":
                self.ipc.send_event("reindex_mods", {})

        self.ui.show_picker("Sims 4-ST Settings", rows, _on_choice)

    def request_memory(self):
        self.ipc.send_event("request_memory", {})

    def end_scene(self):
        self.pending_mixers.clear()
        self.autonomy_lock.unlock_all()
        self.ipc.send_event("end_scene", {})
        self.ui.show_notification("Sims 4-ST", "Scene ended and autonomy restored.")

    def handle_rpc(self, method, params):
        self.autonomy_lock.sweep_expired()
        params = params if isinstance(params, dict) else {}

        if method == "get_scene_context":
            if params.get("hold_autonomy"):
                for cid in (params.get("actor_sim_id"), params.get("target_sim_id")):
                    if cid:
                        self.autonomy_lock.lock_sim(int(cid))
            return get_scene_context(
                params,
                adapters=self.adapters,
                autonomy_lock=self.autonomy_lock,
                ui_mode=self.ui.ui_mode,
            )

        if method == "get_world_map":
            return get_world_map(params)

        if method == "execute_sim_actions":
            raw_actions = params.get("actions") or []
            for act in raw_actions:
                if isinstance(act, dict) and act.get("sim_id") and act.get("affordance_id"):
                    try:
                        self.action_observer.record_script_action(act.get("sim_id"), act.get("affordance_id"))
                    except Exception:
                        pass
            res = execute_sim_actions(
                raw_actions,
                config=self.config,
                autonomy_lock=self.autonomy_lock,
                pending_mixers=self.pending_mixers,
            )
            if isinstance(res, dict):
                for item in res.get("results") or []:
                    if not isinstance(item, dict) or item.get("status") == "failed":
                        continue
                    sid = item.get("sim_id")
                    if item.get("affordance_id"):
                        self.action_observer.record_script_action(sid, item.get("affordance_id"))
                    if item.get("requested_affordance_id"):
                        self.action_observer.record_script_action(sid, item.get("requested_affordance_id"))
                    if item.get("fallback_affordance_id"):
                        self.action_observer.record_script_action(sid, item.get("fallback_affordance_id"))
            return res

        if method == "set_action_observer":
            if "enabled" in params and params.get("enabled") is not None:
                self.action_observer.set_enabled(bool(params.get("enabled")))
            if "cooldown_s" in params and params.get("cooldown_s") is not None:
                self.action_observer.set_cooldown(float(params.get("cooldown_s")))
            return {
                "enabled": self.action_observer.enabled,
                "cooldown_s": self.action_observer.cooldown_s,
                "hooked": self.action_observer.is_installed,
            }

        if method == "mutate_game_state":
            return mutate_game_state(params, autonomy_lock=self.autonomy_lock)

        if method == "hold_autonomy":
            held = []
            seen_ids = set()
            raw_ids = list(params.get("sim_ids") or ())
            if params.get("sim_id") is not None:
                raw_ids.append(params.get("sim_id"))
            dur = params.get("seconds")
            for raw_id in raw_ids:
                if not raw_id:
                    continue
                sid = int(raw_id)
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                self.autonomy_lock.lock_sim(sid, seconds=dur)
                held.append(sid)
            return {"held": held}

        if method == "release_autonomy":
            self.autonomy_lock.unlock_all()
            return {"released": True}

        if method == "generate_sim_from_card":
            return generate_sim_from_card(params, autonomy_lock=self.autonomy_lock)

        if method == "capture_sim_appearance":
            return capture_sim_appearance(params)

        if method == "apply_sim_appearance":
            return apply_sim_appearance_rpc(params)

        if method == "filter_valid_casparts":
            return filter_valid_casparts(params)

        if method == "filter_valid_affordances":
            return filter_valid_affordances(params)

        if method == "open_sim_in_cas":
            return open_sim_in_cas(params)

        if method == "delete_sim":
            return delete_sim(params, autonomy_lock=self.autonomy_lock)

        if method == "invoke_mod_adapter":
            return self.adapters.invoke(
                params.get("adapter", ""),
                params.get("action", ""),
                params.get("params") or {},
            )

        if method == "show_reply":
            speaker_id = int(params.get("speaker_sim_id") or self.last_target_sim_id or 0)
            speaker_name = str(params.get("speaker_name") or self.last_target_name or "Character")
            self.last_target_sim_id = speaker_id
            self.last_target_name = speaker_name

            def _on_reply():
                self.open_conversation(self.last_actor_sim_id, speaker_id, speaker_name)

            def _on_continue():
                self.ipc.send_event("player_input", {
                    "text": "*waits quietly, letting the moment breathe*",
                    "actor_sim_id": self.last_actor_sim_id or None,
                    "target_sim_id": speaker_id or None,
                })

            self.ui.show_reply(params, on_reply=_on_reply, on_continue=_on_continue, on_end=self.end_scene)
            return {"displayed": True, "ui_mode": params.get("ui_mode") or self.ui.ui_mode}

        if method == "show_thinking":
            self.ui.show_thinking(params.get("speaker_name") or "Character")
            return {"shown": True}

        if method == "show_notification":
            self.ui.show_notification(params.get("title") or "Sims 4-ST", params.get("text") or "")
            return {"shown": True}

        if method == "show_error":
            self.ui.show_error(params.get("error") or "Unknown error")
            return {"shown": True}

        if method == "set_ui_mode":
            mode = self.ui.set_ui_mode(str(params.get("ui_mode") or "notification"))
            return {"ui_mode": mode}

        if method == "assets_list":
            self._handle_assets_list(params)
            return {"received": True}

        return {"unknown_method": method}

    def _handle_assets_list(self, assets):
        action = self._pending_picker
        self._pending_picker = None
        if action == "assign_card":
            rows = [{"id": c, "name": c} for c in (assets.get("characters") or [])]
            self.ui.show_picker(
                "Assign Character Card",
                rows,
                lambda cid: self.ipc.send_event("assign_card", {"card_id": cid}),
            )
        elif action == "select_persona":
            rows = [{"id": p, "name": p} for p in (assets.get("personas") or [])]
            self.ui.show_picker(
                "Select Persona",
                rows,
                lambda pid: self.ipc.send_event("select_persona", {"persona_id": pid}),
            )
        elif action == "switch_profile":
            rows = [{"id": p, "name": p} for p in (assets.get("profiles") or [])]
            self.ui.show_picker(
                "Switch Model Routing Profile",
                rows,
                lambda prof: self.ipc.send_event("switch_profile", {"profile": prof}),
            )
        elif action == "spawn_from_card":
            rows = [{"id": c, "name": c} for c in (assets.get("characters") or [])]
            self.ui.show_picker(
                "Spawn Sim from Character Card",
                rows,
                lambda cid: self.ipc.send_event("spawn_from_card", {"card_id": cid}),
            )


def get_runtime():
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = BridgeRuntime()
    return _RUNTIME
