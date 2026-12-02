# -*- coding: utf-8 -*-
"""Lazy, exception-safe WickedWhims adapter (zero hard dependency)."""

import sys

from .base import ModAdapter


class WickedWhimsAdapter(ModAdapter):
    """Optional bridge for WickedWhims state inspection and safe control."""

    name = "wickedwhims"

    def is_available(self):
        if "wickedwhims" in sys.modules:
            return True
        try:
            import wickedwhims  # noqa: F401
            return True
        except Exception:
            return False

    def describe_capabilities(self):
        return {
            "name": self.name,
            "actions": ["get_state", "stop_animation", "trigger_interaction"],
        }

    def get_sim_state(self, sim_info):
        state = {}
        try:
            # Passive, patch-resilient check via active buffs/nudity signals
            buff_names = []
            for buff in getattr(sim_info, "get_active_buff_types", lambda: ())():
                bname = str(getattr(buff, "__name__", "")).lower()
                if "ww_" in bname or "wicked" in bname or "arous" in bname or "nude" in bname:
                    buff_names.append(getattr(buff, "__name__", str(buff)))
            if buff_names:
                state["active_ww_buffs"] = buff_names[:6]
        except Exception:
            pass
        return state

    def execute(self, action, params):
        if not self.is_available():
            return {"adapter": self.name, "status": "adapter_not_loaded"}

        sim_id = params.get("sim_id")
        if action == "get_state":
            try:
                import services
                sim_info = services.sim_info_manager().get(int(sim_id)) if sim_id else None
                return {
                    "adapter": self.name,
                    "action": action,
                    "status": "executed",
                    "state": self.get_sim_state(sim_info) if sim_info else {},
                }
            except Exception as exc:
                return {"adapter": self.name, "action": action, "status": "error", "error": str(exc)}

        if action == "stop_animation" and sim_id:
            try:
                import services
                sim_info = services.sim_info_manager().get(int(sim_id))
                sim = sim_info.get_sim_instance() if sim_info is not None else None
                stopped = 0
                if sim is not None:
                    try:
                        from interactions.interaction_finisher import FinishingType
                        cancel_type = FinishingType.USER_CANCEL
                    except Exception:
                        cancel_type = 0
                    for si in list(sim.get_all_running_and_queued_interactions()):
                        name = str(type(si).__name__).lower()
                        if "wicked" in name or "sex" in name or "turbolib" in str(type(si).__module__).lower():
                            si.cancel(cancel_type, cancel_reason_msg="Sims 4-ST adapter stop")
                            stopped += 1
                return {"adapter": self.name, "action": action, "status": "executed", "stopped": stopped}
            except Exception as exc:
                return {"adapter": self.name, "action": action, "status": "error", "error": str(exc)}

        if action == "trigger_interaction" and sim_id and params.get("affordance_id"):
            try:
                from ..executor import execute_sim_actions
                res = execute_sim_actions([{
                    "sim_id": int(sim_id),
                    "affordance_id": int(params["affordance_id"]),
                    "target_sim_id": params.get("target_sim_id"),
                }])
                return {"adapter": self.name, "action": action, "status": "executed", "result": res}
            except Exception as exc:
                return {"adapter": self.name, "action": action, "status": "error", "error": str(exc)}

        return {"adapter": self.name, "action": action, "status": "unsupported_action"}
