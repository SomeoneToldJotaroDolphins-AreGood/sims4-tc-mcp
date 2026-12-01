# -*- coding: utf-8 -*-
"""Base interface for optional third-party script-mod adapters."""


class ModAdapter(object):
    """Thin isolation wrapper for script-heavy TS4 mods."""

    name = "base"

    def is_available(self):
        return False

    def describe_capabilities(self):
        return {"name": self.name, "actions": []}

    def get_sim_state(self, sim_info):
        return {}

    def execute(self, action, params):
        return {"adapter": self.name, "status": "not_implemented", "action": action}
