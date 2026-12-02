# -*- coding: utf-8 -*-
"""Top-level .ts4script entry point so The Sims 4 always loads sims4_st without any .package."""

import sys


def _bootstrap():
    try:
        import sims4_st
        sims4_st.initialize()
    except Exception:
        try:
            from sims4_st.config import log_exception
            log_exception("sims4_st_loader bootstrap failed")
        except Exception:
            pass


if "sims4" in sys.modules:
    _bootstrap()
else:
    try:
        import services  # noqa: F401
        _bootstrap()
    except ImportError:
        pass
