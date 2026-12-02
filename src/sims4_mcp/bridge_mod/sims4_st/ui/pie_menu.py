# -*- coding: utf-8 -*-
"""Pie-menu ImmediateSuperInteractions, safe object_sim injection, and cheat commands."""

from ..config import log_exception, log_info

OBJECT_SIM_TUNING_ID = 14965

# Deterministic high-bit FNV-64 IDs matching sims4_mcp.bridge_builder
TUNING_ID_CONVERSE = 0xB8D9D5A1C4E21001
TUNING_ID_ASSIGN_CARD = 0xB8D9D5A1C4E21002
TUNING_ID_VIEW_MEMORY = 0xB8D9D5A1C4E21003
TUNING_ID_END_SCENE = 0xB8D9D5A1C4E21004
TUNING_ID_SETTINGS = 0xB8D9D5A1C4E21005

ALL_SIM_AFFORDANCE_IDS = (
    TUNING_ID_CONVERSE,
    TUNING_ID_ASSIGN_CARD,
    TUNING_ID_VIEW_MEMORY,
    TUNING_ID_END_SCENE,
    TUNING_ID_SETTINGS,
)

_INJECTED = False


def _get_runtime():
    from ..runtime import get_runtime
    return get_runtime()


try:
    from interactions.base.immediate_interaction import ImmediateSuperInteraction
except ImportError:
    ImmediateSuperInteraction = object


class RoleplayConverseInteraction(ImmediateSuperInteraction):
    """Opens the native text input dialog targeting the clicked Sim."""

    def _run_interaction_gen(self, timeline):
        rt = _get_runtime()
        actor_id = int(getattr(getattr(self, "sim", None), "sim_id", 0) or 0)
        target = getattr(self, "target", None)
        target_id = int(getattr(target, "sim_id", 0) or 0)
        target_name = str(getattr(getattr(target, "sim_info", None), "full_name", "") or "Sim")
        rt.open_conversation(actor_id, target_id, target_name)
        if False:
            yield None
        return True


class RoleplayAssignCardInteraction(ImmediateSuperInteraction):
    """Requests available Character Cards from the daemon and opens a picker."""

    def _run_interaction_gen(self, timeline):
        rt = _get_runtime()
        target = getattr(self, "target", None)
        target_id = int(getattr(target, "sim_id", 0) or 0)
        rt.open_assign_card_picker(target_id)
        if False:
            yield None
        return True


class RoleplayMemoryInteraction(ImmediateSuperInteraction):
    """Displays Marinara rolling memory summary for the active scene."""

    def _run_interaction_gen(self, timeline):
        _get_runtime().request_memory()
        if False:
            yield None
        return True


class RoleplayEndSceneInteraction(ImmediateSuperInteraction):
    """Clears active scene lock and resets session memory."""

    def _run_interaction_gen(self, timeline):
        _get_runtime().end_scene()
        if False:
            yield None
        return True


class RoleplaySettingsInteraction(ImmediateSuperInteraction):
    """Opens a native settings picker (UI mode, Persona, Routing Profile, Spawn, Reindex)."""

    def _run_interaction_gen(self, timeline):
        _get_runtime().open_settings_picker()
        if False:
            yield None
        return True


def install_pie_menu_injection():
    """Safely append Sims 4-ST affordances onto object_sim (14965) at tuning load."""
    global _INJECTED
    if _INJECTED:
        return True
    try:
        import services
        import sims4.resources
        from sims4.tuning.instance_manager import InstanceManager
    except ImportError:
        return False

    original_load = getattr(InstanceManager, "load_data_into_class_instances", None)
    if original_load is None:
        return False

    def _wrapped_load(im_self, *args, **kwargs):
        result = original_load(im_self, *args, **kwargs)
        try:
            if getattr(im_self, "TYPE", None) == sims4.resources.Types.OBJECT:
                sim_key = sims4.resources.get_resource_key(OBJECT_SIM_TUNING_ID, sims4.resources.Types.OBJECT)
                sim_tuning = im_self._tuned_classes.get(sim_key)
                if sim_tuning is not None:
                    inter_mgr = services.get_instance_manager(sims4.resources.Types.INTERACTION)
                    added = []
                    current = tuple(getattr(sim_tuning, "_super_affordances", ()) or ())
                    for tid in ALL_SIM_AFFORDANCE_IDS:
                        aff = inter_mgr.get(tid)
                        if aff is not None and aff not in current:
                            added.append(aff)
                    if added:
                        sim_tuning._super_affordances = current + tuple(added)
                        log_info("Injected {} Sims 4-ST pie-menu affordances onto object_sim".format(len(added)))
        except Exception as exc:
            log_exception("Pie-menu injection failed", exc)
        return result

    InstanceManager._sims4st_orig_load = original_load
    InstanceManager.load_data_into_class_instances = _wrapped_load
    _INJECTED = True
    return True


def register_commands():
    """Register cheat-console commands (st.talk, st.ui, st.profile, etc.)."""
    try:
        import services
        import sims4.commands
    except ImportError:
        return False

    @sims4.commands.Command("st.talk", command_type=sims4.commands.CommandType.Live)
    def _cmd_talk(_connection=None):
        rt = _get_runtime()
        active = services.active_sim_info()
        actor_id = int(active.sim_id) if active is not None else 0
        target_id = rt.last_target_sim_id or actor_id
        rt.open_conversation(actor_id, target_id, rt.last_target_name or "Character")

    @sims4.commands.Command("st.ui", command_type=sims4.commands.CommandType.Live)
    def _cmd_ui(mode="notification", _connection=None):
        rt = _get_runtime()
        rt.ipc.send_event("set_ui_mode", {"ui_mode": str(mode)})
        rt.ui.set_ui_mode(str(mode))

    @sims4.commands.Command("st.profile", command_type=sims4.commands.CommandType.Live)
    def _cmd_profile(profile="openrouter_balanced", _connection=None):
        _get_runtime().ipc.send_event("switch_profile", {"profile": str(profile)})

    @sims4.commands.Command("st.card", command_type=sims4.commands.CommandType.Live)
    def _cmd_card(card_id="jane_doe", _connection=None):
        _get_runtime().ipc.send_event("assign_card", {"card_id": str(card_id)})

    @sims4.commands.Command("st.persona", command_type=sims4.commands.CommandType.Live)
    def _cmd_persona(persona_id="default", _connection=None):
        _get_runtime().ipc.send_event("select_persona", {"persona_id": str(persona_id)})

    @sims4.commands.Command("st.spawn", command_type=sims4.commands.CommandType.Live)
    def _cmd_spawn(card_id="jane_doe", _connection=None):
        _get_runtime().ipc.send_event("spawn_from_card", {"card_id": str(card_id)})

    @sims4.commands.Command("st.end", command_type=sims4.commands.CommandType.Live)
    def _cmd_end(_connection=None):
        _get_runtime().end_scene()

    @sims4.commands.Command("st.reconnect", command_type=sims4.commands.CommandType.Live)
    def _cmd_reconnect(_connection=None):
        _get_runtime().ipc.reconnect()

    @sims4.commands.Command("st.status", command_type=sims4.commands.CommandType.Live)
    def _cmd_status(_connection=None):
        rt = _get_runtime()
        output = sims4.commands.CheatOutput(_connection)
        output("Sims 4-ST connected={} ui_mode={} adapters={}".format(
            rt.ipc.is_connected, rt.ui.ui_mode, rt.adapters.available_names()
        ))

    return True
