# -*- coding: utf-8 -*-
"""Sims 4-ST embedded Python 3.7 Bridge Mod entry point.

Auto-initializes ONLY when loaded inside The Sims 4 runtime so importing this
package from host Python 3.12 test suites never leaks threads or hooks.
"""

import sys


def initialize():
    from .commands import register_commands
    from .runtime import get_runtime

    register_commands()
    rt = get_runtime()
    rt.start()
    return rt


if "sims4" in sys.modules:
    initialize()
else:
    try:
        import services  # noqa: F401
        initialize()
    except ImportError:
        pass
