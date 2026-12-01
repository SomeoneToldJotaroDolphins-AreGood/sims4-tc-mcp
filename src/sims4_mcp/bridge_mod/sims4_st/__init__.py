# -*- coding: utf-8 -*-
"""Sims 4-ST embedded Python 3.7 Bridge Mod entry point.

Auto-initializes ONLY when loaded inside The Sims 4 runtime so importing this
package from host Python 3.12 test suites never leaks threads or hooks.
"""

import sys


def initialize():
    from .runtime import get_runtime
    from .ui.pie_menu import install_pie_menu_injection, register_commands

    install_pie_menu_injection()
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
