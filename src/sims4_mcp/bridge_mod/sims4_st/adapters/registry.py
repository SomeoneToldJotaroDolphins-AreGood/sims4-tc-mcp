# -*- coding: utf-8 -*-
"""Adapter discovery and exception-safe dispatch."""

from .wickedwhims import WickedWhimsAdapter


class AdapterRegistry(object):
    """Discovers installed script-mod adapters lazily without hard dependencies."""

    def __init__(self, adapters=None):
        self._candidates = list(adapters) if adapters is not None else [WickedWhimsAdapter()]
        self._active = {}
        self.refresh()

    def refresh(self):
        new_active = {}
        for adapter in self._candidates:
            try:
                if adapter.is_available():
                    new_active[adapter.name] = adapter
            except Exception:
                continue
        self._active = new_active

    def available_names(self):
        return sorted(self._active.keys())

    def describe_all(self):
        out = {}
        for name, adapter in self._active.items():
            try:
                out[name] = adapter.describe_capabilities()
            except Exception:
                out[name] = {"name": name, "actions": []}
        return out

    def sim_states(self, sim_info):
        out = {}
        for name, adapter in self._active.items():
            try:
                state = adapter.get_sim_state(sim_info)
                if state:
                    out[name] = state
            except Exception:
                continue
        return out

    def invoke(self, adapter_name, action, params=None):
        adapter = self._active.get(str(adapter_name))
        if adapter is None:
            return {"adapter": adapter_name, "status": "adapter_not_loaded"}
        try:
            return adapter.execute(action, params if isinstance(params, dict) else {})
        except Exception as exc:
            return {
                "adapter": adapter_name,
                "action": action,
                "status": "error",
                "error": "{}: {}".format(type(exc).__name__, exc),
            }
