# -*- coding: utf-8 -*-
"""Sims 4-ST embedded Python 3.7 Bridge Mod entry point.

Auto-initializes ONLY when loaded inside The Sims 4 runtime so importing this
package from host Python 3.12 test suites never leaks threads or hooks.
"""

import sys

_INITIALIZED = False


def initialize():
    global _INITIALIZED
    from .config import log_exception, log_info
    from .runtime import get_runtime

    if _INITIALIZED:
        return get_runtime()

    try:
        from .commands import register_commands

        register_commands()
        rt = get_runtime()
        rt.start()
        _INITIALIZED = True
        log_info("Sims 4-ST initialize() complete")
        return rt
    except Exception as exc:
        log_exception("Sims 4-ST initialize failed", exc)
        if "sims4" in sys.modules:
            return None
        raise


if "sims4" in sys.modules:
    initialize()
else:
    try:
        import services  # noqa: F401
        initialize()
    except ImportError:
        pass
