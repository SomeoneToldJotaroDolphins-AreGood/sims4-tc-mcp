# -*- coding: utf-8 -*-
"""Abstracted UI layer for Sims 4-ST (Phase 1: native TS4 Python dialogs)."""

from .base import RoleplayUI
from .native_dialogs import NativeRoleplayUI, escape_scaleform_text, paginate_text

__all__ = [
    "RoleplayUI",
    "NativeRoleplayUI",
    "escape_scaleform_text",
    "paginate_text",
]
