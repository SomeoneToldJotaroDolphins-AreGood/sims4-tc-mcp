# -*- coding: utf-8 -*-
"""Cheat-console commands for Sims 4-ST (st.talk, st.ui, st.profile, etc.)."""


def _get_runtime():
    from .runtime import get_runtime
    return get_runtime()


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

    @sims4.commands.Command("st.cas", command_type=sims4.commands.CommandType.Live)
    def _cmd_cas(sim_id=None, _connection=None):
        from .state_mutator import open_sim_in_cas
        rt = _get_runtime()
        target_id = int(sim_id) if sim_id else int(rt.last_target_sim_id or 0)
        if not target_id:
            active = services.active_sim_info()
            target_id = int(active.sim_id) if active is not None else 0
        res = open_sim_in_cas({"sim_id": target_id, "full_edit": True})
        output = sims4.commands.CheatOutput(_connection)
        output("Sims 4-ST open_cas: {}".format(res))

    @sims4.commands.Command("st.savelook", command_type=sims4.commands.CommandType.Live)
    def _cmd_savelook(card_id="", _connection=None):
        rt = _get_runtime()
        target_id = int(rt.last_target_sim_id or 0)
        if not target_id:
            active = services.active_sim_info()
            target_id = int(active.sim_id) if active is not None else 0
        rt.ipc.send_event("save_look", {
            "card_id": str(card_id or ""),
            "sim_id": target_id,
        })

    @sims4.commands.Command("st.end", command_type=sims4.commands.CommandType.Live)
    def _cmd_end(_connection=None):
        _get_runtime().end_scene()

    @sims4.commands.Command("st.reconnect", command_type=sims4.commands.CommandType.Live)
    def _cmd_reconnect(_connection=None):
        _get_runtime().ipc.reconnect()

    @sims4.commands.Command("st.react", command_type=sims4.commands.CommandType.Live)
    def _cmd_react(state="toggle", _connection=None):
        rt = _get_runtime()
        val = str(state or "toggle").strip().lower()
        if val in ("on", "true", "1", "enable", "enabled"):
            enabled = True
        elif val in ("off", "false", "0", "disable", "disabled"):
            enabled = False
        else:
            enabled = not rt.action_observer.enabled
        rt.action_observer.set_enabled(enabled)
        rt.ipc.send_event("set_react_mode", {"enabled": enabled})
        output = sims4.commands.CheatOutput(_connection)
        output("Sims 4-ST auto-react={}".format("ON" if enabled else "OFF"))

    @sims4.commands.Command("st.status", command_type=sims4.commands.CommandType.Live)
    def _cmd_status(_connection=None):
        rt = _get_runtime()
        output = sims4.commands.CheatOutput(_connection)
        output("Sims 4-ST connected={} ui_mode={} react={} adapters={}".format(
            rt.ipc.is_connected, rt.ui.ui_mode, rt.action_observer.enabled, rt.adapters.available_names()
        ))

    return True
