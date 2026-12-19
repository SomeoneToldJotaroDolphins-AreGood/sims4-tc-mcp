# -*- coding: utf-8 -*-
"""Configuration and safe logging for the Sims 4-ST Python 3.7 bridge mod."""

import json
import os
import sys
import time
import traceback

DEFAULT_CONFIG = {
    "host": "127.0.0.1",
    "port": 45792,
    "token": "",
    "reply_ui_mode": "notification",
    "reply_delay_ms": 1500,
    "scene_lock_seconds": 600,
    "freeze_needs_while_locked": True,
    "allow_temp_props": True,
    "observe_player_actions": True,
    "observe_cooldown_s": 3.0,
    "log_file": "sims4_st_bridge.log",
}

_MAX_LOG_BYTES = 262144


class BridgeConfig(object):
    """Runtime configuration loaded from sims4_st_bridge.json."""

    def __init__(self, data=None):
        merged = dict(DEFAULT_CONFIG)
        if isinstance(data, dict):
            merged.update(data)
        self.host = str(merged.get("host") or "127.0.0.1")
        self.port = int(merged.get("port") or 45792)
        self.token = str(merged.get("token") or "")
        mode = str(merged.get("reply_ui_mode") or "notification")
        self.reply_ui_mode = mode if mode in ("hud", "notification", "modal") else "notification"
        self.reply_delay_ms = int(merged.get("reply_delay_ms") or 1500)
        self.scene_lock_seconds = int(merged.get("scene_lock_seconds") or 600)
        self.freeze_needs_while_locked = bool(merged.get("freeze_needs_while_locked", True))
        self.allow_temp_props = bool(merged.get("allow_temp_props", True))
        self.observe_player_actions = bool(merged.get("observe_player_actions", True))
        self.observe_cooldown_s = max(0.0, float(merged.get("observe_cooldown_s", 3.0)))
        self.log_file = str(merged.get("log_file") or "sims4_st_bridge.log")


def _candidate_dirs():
    dirs = []
    here = os.path.dirname(os.path.abspath(__file__))
    # Walk up from Mods/Sims4ST_Bridge.ts4script/sims4_st/config.py
    cur = here
    for _ in range(5):
        parent = os.path.dirname(cur)
        if parent and parent != cur:
            dirs.append(parent)
            cur = parent
    docs = os.path.join(os.path.expanduser("~"), "Documents", "Electronic Arts", "The Sims 4")
    dirs.append(os.path.join(docs, "Mods", "Sims4ST"))
    dirs.append(os.path.join(docs, "Mods"))
    dirs.append(docs)
    return dirs


def load_bridge_config(config_path=None):
    """Locate and parse sims4_st_bridge.json, falling back to defaults."""
    if config_path and os.path.isfile(config_path):
        try:
            with open(config_path, "r") as fh:
                return BridgeConfig(json.load(fh))
        except Exception:
            pass
    for directory in _candidate_dirs():
        candidate = os.path.join(directory, "sims4_st_bridge.json")
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r") as fh:
                    return BridgeConfig(json.load(fh))
            except Exception:
                pass
    return BridgeConfig()


def _resolve_log_path():
    if "sims4" not in sys.modules:
        return None
    fallback_dir = None
    for directory in _candidate_dirs():
        if not os.path.isdir(directory):
            continue
        if fallback_dir is None:
            fallback_dir = directory
        if (
            os.path.isfile(os.path.join(directory, "sims4_st_bridge.json"))
            or os.path.isfile(os.path.join(directory, "Sims4ST_Bridge.ts4script"))
        ):
            return os.path.join(directory, "sims4_st_bridge.log")
    if fallback_dir is not None:
        return os.path.join(fallback_dir, "sims4_st_bridge.log")
    return None


def _append_log_file(level, text):
    path = _resolve_log_path()
    if not path:
        return
    try:
        if os.path.isfile(path) and os.path.getsize(path) > _MAX_LOG_BYTES:
            mode = "w"
        else:
            mode = "a"
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, mode) as fh:
            fh.write("[{}] [{}] {}\n".format(ts, level, text))
    except Exception:
        pass


def _ts4_logger():
    try:
        import sims4.log
        return sims4.log.Logger("Sims4ST")
    except Exception:
        return None


def log_info(msg):
    _append_log_file("INFO", msg)
    logger = _ts4_logger()
    if logger is not None:
        try:
            logger.info("{}", msg)
            return
        except Exception:
            pass


def log_warn(msg):
    _append_log_file("WARN", msg)
    logger = _ts4_logger()
    if logger is not None:
        try:
            logger.warn("{}", msg)
            return
        except Exception:
            pass


def log_exception(prefix, exc=None):
    tb = traceback.format_exc() if exc is None else "{}: {}".format(type(exc).__name__, exc)
    _append_log_file("ERROR", "{}: {}".format(prefix, tb))
    logger = _ts4_logger()
    if logger is not None:
        try:
            logger.error("{}: {}", prefix, tb)
            return
        except Exception:
            pass
