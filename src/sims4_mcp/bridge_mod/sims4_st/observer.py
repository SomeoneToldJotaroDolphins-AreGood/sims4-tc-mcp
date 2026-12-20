# -*- coding: utf-8 -*-
"""Observer for player-initiated Pie Menu interactions (Python 3.7 stdlib only).

Hooks ``Interaction._trigger_interaction_start_event`` rather than
``EventManagerService`` so the listener survives zone transitions and CAS loads.
Only interactions whose ``context.source`` is strictly ``PIE_MENU`` (``0``) are
observed, which natively excludes autonomous actions (``AUTONOMY``) and
AI-dispatched script actions (``SOURCE_SCRIPT_WITH_USER_INTENT`` /
``SOURCE_SCRIPT``) from creating feedback loops.
"""

import collections
import re
import time
import weakref

from .config import log_exception, log_info, log_warn
from .context import _object_name, _prioritize_tags, _resolve_tag_name, _safe_name

_IGNORED_AFFORDANCE_IDS = frozenset((
    13998,  # sim_Chat
    14410,  # terrain-gohere
    77365,  # terrain-gonear
    13983,  # sim-stand
))

_IGNORED_NAME_SUBSTRINGS = (
    "sim_chat",
    "social_superinteraction",
    "sim_beaffectionate",
    "mixer_social_listen",
    "social_listen",
    "terrain-",
    "terrain_",
    "gohere",
    "gonear",
    "runhere",
    "joghere",
    "walkhere",
    "route_",
    "picker",
    "debug",
    "cheat",
    "putdown",
    "put_down",
    "carry_",
    "si_touching",
    "social_adjustment",
    "autonomy_",
    "leave_lot",
    "leavelot",
    "gohome",
    "purchase_",
    "tosell",
    "sellall",
    "sims4st",
    "camera_",
    "idle_",
    "generic_sitintimate",
    "generic_sittogether",
    "generic_stand",
    "sim-stand",
    "sim_stand",
    "cancel_",
    "continuation_",
    "setashead",
    "destroy",
    "moveaway",
)

_PIE_CAT_PREFIX_RE = re.compile(
    r"^(?:pieMenuCategory|pie_menu_category|PieMenuCategory|category|cat)[_\-\s]*",
    re.IGNORECASE,
)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")

_ORIG_OBSERVER_METHODS = {}
_ORIG_CHOICE_SELECT = {}
_ACTIVE_OBSERVERS = weakref.WeakSet()
_RECENT_PIE_TTL_S = 20.0
_RECENT_PICKER_TTL_S = 25.0


def _is_script_user_intent_source(ctx):
    """Return True strictly for InteractionSource.SCRIPT_WITH_USER_INTENT (10), rejecting bool."""
    if ctx is None:
        return False
    src = getattr(ctx, "source", None)
    if src is None or isinstance(src, bool):
        return False

    vals = []
    try:
        from interactions.context import InteractionContext
        val = getattr(InteractionContext, "SOURCE_SCRIPT_WITH_USER_INTENT", None)
        if val is not None:
            vals.append(val)
    except Exception:
        pass
    try:
        from interactions.context import InteractionSource
        val = getattr(InteractionSource, "SCRIPT_WITH_USER_INTENT", None)
        if val is not None:
            vals.append(val)
    except Exception:
        pass

    for v in vals:
        if src == v:
            return True
    try:
        return int(src) == 10
    except (TypeError, ValueError):
        return False


def _is_pie_menu_source(ctx):
    """Return True strictly for InteractionSource.PIE_MENU (0), rejecting bool."""
    if ctx is None:
        return False
    src = getattr(ctx, "source", None)
    if src is None or isinstance(src, bool):
        return False

    pie_vals = []
    try:
        from interactions.context import InteractionContext
        val = getattr(InteractionContext, "SOURCE_PIE_MENU", None)
        if val is not None:
            pie_vals.append(val)
    except Exception:
        pass
    try:
        from interactions.context import InteractionSource
        val = getattr(InteractionSource, "PIE_MENU", None)
        if val is not None:
            pie_vals.append(val)
    except Exception:
        pass

    for pv in pie_vals:
        if src == pv:
            return True

    if not pie_vals:
        try:
            return int(src) == 0
        except (TypeError, ValueError):
            return False
    # Also accept raw integer 0 if enum values are IntEnum-compatible with 0
    try:
        return int(src) == 0
    except (TypeError, ValueError):
        return False


def _extract_pie_category(affordance):
    """Extract a clean human-readable Pie Menu category name if present."""
    cat = getattr(affordance, "category", None)
    if cat is None:
        return ""
    raw = _safe_name(cat, "")
    if not raw:
        return ""
    cleaned = _PIE_CAT_PREFIX_RE.sub("", raw)
    cleaned = _CAMEL_BOUNDARY_RE.sub(" ", cleaned).replace("_", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or cleaned.isdigit():
        return ""
    return cleaned.title()


def _extract_category_tags(affordance, limit=6):
    """Extract up to ``limit`` lowercase tag names from ``interaction_category_tags``."""
    raw_tags = getattr(affordance, "interaction_category_tags", None)
    if not raw_tags:
        return []
    out = []
    seen = set()
    try:
        iterable = list(raw_tags)
    except Exception:
        return []
    for tag in iterable:
        tname = _resolve_tag_name(tag)
        if tname and tname not in seen:
            seen.add(tname)
            out.append(tname)
            if len(out) >= limit:
                break
    return out


def _is_terrain_target(target):
    if target is None:
        return False
    if getattr(target, "is_terrain", False):
        return True
    tname = type(target).__name__.lower()
    return "terrain" in tname


def _should_ignore_interaction(interaction, affordance, aff_id, aff_name, target):
    if aff_id and aff_id in _IGNORED_AFFORDANCE_IDS:
        return True
    if getattr(affordance, "cheat", False) or getattr(affordance, "debug", False):
        return True
    if getattr(affordance, "visible", True) is False:
        return True
    if getattr(interaction, "visible", True) is False:
        return True

    low_name = str(aff_name or "").lower()
    is_immediate = bool(getattr(affordance, "immediate", False) or getattr(interaction, "immediate", False))
    if is_immediate and "outfit" not in low_name:
        return True

    if low_name:
        for sub in _IGNORED_NAME_SUBSTRINGS:
            if sub in low_name:
                return True

    if _is_terrain_target(target):
        return True
    return False


class PlayerActionObserver(object):
    """Captures active-Sim Pie Menu interactions and forwards compact event dicts."""

    def __init__(self, on_action, enabled=True, cooldown_s=3.0):
        self._on_action = on_action
        self.enabled = bool(enabled)
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._seen_inst_ids = collections.deque(maxlen=64)
        self._recent_script_actions = {}  # (sim_id, aff_id) -> expiry_ts
        self._recent_pie_clicks = {}  # (sim_id, aff_id) -> expiry_ts
        self._recent_pie_pickers = {}  # sim_id -> expiry_ts
        self._recent_emitted = {}  # (sim_id, aff_id, target_key) -> emit_ts
        self._last_emit_ts = 0.0
        self._hooked_classes = set()
        self._installed = False
        self._choice_hooked = False
        self._last_install_try_ts = 0.0
        self._last_install_err = ""

    @property
    def is_installed(self):
        return bool(self._installed or self._hooked_classes)

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)

    def set_cooldown(self, cooldown_s):
        self.cooldown_s = max(0.0, float(cooldown_s))

    def _prune_script_actions(self, now):
        expired = [k for k, exp in self._recent_script_actions.items() if now >= exp]
        for k in expired:
            self._recent_script_actions.pop(k, None)

    def _prune_pie_clicks(self, now):
        expired_clicks = [k for k, exp in self._recent_pie_clicks.items() if now >= exp]
        for k in expired_clicks:
            self._recent_pie_clicks.pop(k, None)
        expired_pickers = [k for k, exp in self._recent_pie_pickers.items() if now >= exp]
        for k in expired_pickers:
            self._recent_pie_pickers.pop(k, None)

    def record_pie_click(self, sim_id, affordance_id, aff_name=""):
        """Track a recent Pie Menu choice so picker continuations can be observed safely."""
        try:
            sid = int(sim_id or 0)
            aid = int(affordance_id or 0)
        except (TypeError, ValueError):
            return
        if not sid:
            return
        now = time.monotonic()
        self._prune_pie_clicks(now)
        if aid:
            self._recent_pie_clicks[(sid, aid)] = now + _RECENT_PIE_TTL_S
        if "picker" in str(aff_name or "").lower():
            self._recent_pie_pickers[sid] = now + _RECENT_PICKER_TTL_S

    def record_script_action(self, sim_id, affordance_id, ttl_s=6.0):
        """Record an AI/script-dispatched action as defense-in-depth against loops."""
        try:
            sid = int(sim_id or 0)
            aid = int(affordance_id or 0)
        except (TypeError, ValueError):
            return
        if not sid or not aid:
            return
        now = time.monotonic()
        self._prune_script_actions(now)
        self._recent_script_actions[(sid, aid)] = now + max(0.5, float(ttl_s))

    def _is_active_player_sim(self, sim, actor_sim_id):
        try:
            import services
            active_info = services.active_sim_info()
            if active_info is not None:
                active_sid = int(getattr(active_info, "sim_id", 0) or 0)
                if active_sid:
                    return active_sid == actor_sim_id
        except Exception:
            pass
        sim_info = getattr(sim, "sim_info", None)
        if sim_info is not None:
            return bool(getattr(sim_info, "is_selectable", True))
        return True

    def observe_interaction(self, interaction):
        """Inspect one starting interaction and emit a normalized dict if eligible."""
        if not self.enabled or interaction is None:
            return None
        ctx = getattr(interaction, "context", None)
        is_pie = _is_pie_menu_source(ctx)
        is_script_user = False if is_pie else _is_script_user_intent_source(ctx)
        if not is_pie and not is_script_user:
            return None

        sim = getattr(interaction, "sim", None)
        if sim is None:
            return None
        try:
            actor_sim_id = int(getattr(sim, "sim_id", 0) or 0)
        except (TypeError, ValueError):
            return None
        if not actor_sim_id:
            return None
        if not self._is_active_player_sim(sim, actor_sim_id):
            return None

        raw_inst_id = getattr(interaction, "id", 0)
        try:
            inst_id = int(raw_inst_id or 0) or id(interaction)
        except (TypeError, ValueError):
            inst_id = id(interaction)
        if inst_id in self._seen_inst_ids:
            return None

        affordance = getattr(interaction, "affordance", None) or type(interaction)
        try:
            aff_id = int(getattr(affordance, "guid64", 0) or 0)
        except (TypeError, ValueError):
            aff_id = 0
        aff_name = _safe_name(affordance, "")

        now = time.monotonic()
        self._prune_script_actions(now)
        if aff_id and (actor_sim_id, aff_id) in self._recent_script_actions:
            return None

        if is_script_user:
            self._prune_pie_clicks(now)
            click_hit = bool(aff_id and (actor_sim_id, aff_id) in self._recent_pie_clicks)
            picker_hit = actor_sim_id in self._recent_pie_pickers
            if not click_hit and not picker_hit:
                return None

        target = getattr(interaction, "target", None)
        if _should_ignore_interaction(interaction, affordance, aff_id, aff_name, target):
            return None

        is_social = bool(
            getattr(affordance, "is_social", False)
            or getattr(interaction, "is_social", False)
        )
        is_super = bool(getattr(affordance, "is_super", getattr(interaction, "is_super", True)))

        target_sim_id = 0
        target_sim_name = ""
        target_object_id = 0
        target_object_name = ""
        target_object_tags = []
        social_group_sim_ids = []

        if target is not None and getattr(target, "is_sim", False):
            try:
                cand_tid = int(getattr(target, "sim_id", 0) or 0)
            except (TypeError, ValueError):
                cand_tid = 0
            if cand_tid and cand_tid != actor_sim_id:
                target_sim_id = cand_tid
                t_info = getattr(target, "sim_info", None)
                target_sim_name = _safe_name(t_info if t_info is not None else target, "")
                is_social = True

        if not target_sim_id and hasattr(interaction, "get_participant"):
            try:
                from interactions import ParticipantType
                part_target = interaction.get_participant(ParticipantType.TargetSim)
            except Exception:
                part_target = None
            if part_target is not None:
                try:
                    cand_tid = int(getattr(part_target, "sim_id", 0) or 0)
                except (TypeError, ValueError):
                    cand_tid = 0
                if cand_tid and cand_tid != actor_sim_id:
                    target_sim_id = cand_tid
                    p_info = getattr(part_target, "sim_info", None)
                    target_sim_name = _safe_name(p_info if p_info is not None else part_target, "")
                    is_social = True

        sg = getattr(interaction, "social_group", None)
        if is_social and sg is not None:
            try:
                members = list(sg)
            except Exception:
                members = []
            for member in members:
                if member is None:
                    continue
                try:
                    mid = int(getattr(member, "sim_id", 0) or 0)
                except (TypeError, ValueError):
                    mid = 0
                if mid and mid != actor_sim_id and mid not in social_group_sim_ids:
                    social_group_sim_ids.append(mid)
                    if not target_sim_id:
                        target_sim_id = mid
                        m_info = getattr(member, "sim_info", None)
                        target_sim_name = _safe_name(m_info if m_info is not None else member, "")

        if not target_sim_id and target is not None and target is not sim and not getattr(target, "is_sim", False):
            try:
                target_object_id = int(getattr(target, "id", 0) or 0)
            except (TypeError, ValueError):
                target_object_id = 0
            target_object_name = _object_name(target)
            try:
                target_object_tags = _prioritize_tags(target.get_tags() or (), limit=8)
            except Exception:
                target_object_tags = []

        if is_social:
            interaction_kind = "social_super" if is_super else "social_mixer"
        elif target_object_id or target_object_name:
            interaction_kind = "object_super"
        else:
            interaction_kind = "self_super"

        target_key = target_sim_id if target_sim_id else target_object_id
        dedupe_key = (actor_sim_id, aff_id, target_key)
        same_cooldown = max(4.0, self.cooldown_s)
        prev_same = self._recent_emitted.get(dedupe_key)
        if prev_same is not None and (now - prev_same) < same_cooldown:
            return None
        if self._last_emit_ts > 0.0 and (now - self._last_emit_ts) < self.cooldown_s:
            return None

        # Trim stale emitted keys occasionally
        if len(self._recent_emitted) > 128:
            cutoff = now - max(30.0, same_cooldown * 2.0)
            stale = [k for k, ts in self._recent_emitted.items() if ts < cutoff]
            for k in stale:
                self._recent_emitted.pop(k, None)

        self._seen_inst_ids.append(inst_id)
        self._recent_emitted[dedupe_key] = now
        self._last_emit_ts = now

        sim_info = getattr(sim, "sim_info", None)
        actor_name = _safe_name(sim_info if sim_info is not None else sim, "")

        payload = {
            "interaction_id": inst_id,
            "actor_sim_id": actor_sim_id,
            "actor_name": actor_name,
            "affordance_id": aff_id,
            "affordance_name": aff_name,
            "interaction_kind": interaction_kind,
            "is_social": is_social,
            "target_sim_id": target_sim_id or None,
            "target_sim_name": target_sim_name,
            "target_object_id": target_object_id or None,
            "target_object_name": target_object_name,
            "target_object_tags": target_object_tags,
            "social_group_sim_ids": social_group_sim_ids,
            "pie_category": _extract_pie_category(affordance),
            "category_tags": _extract_category_tags(affordance, limit=6),
            "timestamp": time.time(),
        }
        log_info(
            "player_action_emitted sim={} aff={}({}) kind={} target_sim={} target_obj={}".format(
                actor_sim_id,
                aff_name,
                aff_id,
                interaction_kind,
                target_sim_id or 0,
                target_object_id or 0,
            )
        )
        if self._on_action is not None:
            self._on_action(payload)
        return payload

    def _install_choice_menu_hook(self):
        try:
            from interactions.choices import ChoiceMenu
        except Exception:
            return False
        if ChoiceMenu in _ORIG_CHOICE_SELECT:
            self._choice_hooked = True
            return True
        original_select = getattr(ChoiceMenu, "select", None)
        if original_select is None:
            return False

        def _wrapped_select(choice_self, choice_id, *args, **kwargs):
            sim_id = 0
            aff_id = 0
            aff_name = ""
            try:
                menu_items = getattr(choice_self, "menu_items", None)
                menu_item = menu_items.get(choice_id) if hasattr(menu_items, "get") else None
                if menu_item is not None:
                    aop = getattr(menu_item, "aop", None)
                    aff = getattr(aop, "affordance", None) if aop is not None else None
                    ctx = getattr(menu_item, "context", None)
                    sim = getattr(ctx, "sim", None) if ctx is not None else None
                    if sim is not None:
                        sim_id = int(getattr(sim, "sim_id", 0) or 0)
                    if aff is not None:
                        aff_id = int(getattr(aff, "guid64", 0) or 0)
                        aff_name = _safe_name(aff, "")
            except Exception:
                pass
            if sim_id:
                for obs in list(_ACTIVE_OBSERVERS):
                    try:
                        obs.record_pie_click(sim_id, aff_id, aff_name)
                    except Exception:
                        pass
            result = original_select(choice_self, choice_id, *args, **kwargs)
            if sim_id and not result:
                for obs in list(_ACTIVE_OBSERVERS):
                    try:
                        if aff_id:
                            obs._recent_pie_clicks.pop((sim_id, aff_id), None)
                        if "picker" in str(aff_name or "").lower():
                            obs._recent_pie_pickers.pop(sim_id, None)
                    except Exception:
                        pass
            return result

        _ORIG_CHOICE_SELECT[ChoiceMenu] = original_select
        setattr(ChoiceMenu, "select", _wrapped_select)
        self._choice_hooked = True
        log_info("Installed ChoiceMenu.select Pie Menu tracker hook")
        return True

    def ensure_installed(self, retry_interval_s=2.0):
        """Retry hook installation after early mod-import deferrals."""
        if self._installed:
            return True
        now = time.monotonic()
        if self._last_install_try_ts > 0.0 and (now - self._last_install_try_ts) < float(retry_interval_s):
            return False
        self._last_install_try_ts = now
        return self.install()

    def install(self, interaction_cls=None):
        """Idempotently wrap Interaction._trigger_interaction_start_event."""
        use_live_choice_hook = interaction_cls is None
        if interaction_cls is None:
            try:
                from interactions.base.interaction import Interaction
                interaction_cls = Interaction
            except Exception as exc:
                err_txt = "{}: {}".format(type(exc).__name__, exc)
                if err_txt != self._last_install_err:
                    self._last_install_err = err_txt
                    log_warn("PlayerActionObserver install deferred: {}".format(err_txt))
                return False

        if interaction_cls in _ORIG_OBSERVER_METHODS:
            _ACTIVE_OBSERVERS.add(self)
            self._hooked_classes.add(interaction_cls)
            self._installed = True
            self._last_install_err = ""
            if use_live_choice_hook:
                self._install_choice_menu_hook()
            return True

        original = getattr(interaction_cls, "_trigger_interaction_start_event", None)
        if original is None:
            return False

        _ACTIVE_OBSERVERS.add(self)
        self._hooked_classes.add(interaction_cls)

        def _wrapped_trigger_start(interaction_self, *args, **kwargs):
            result = original(interaction_self, *args, **kwargs)
            for obs in list(_ACTIVE_OBSERVERS):
                try:
                    obs.observe_interaction(interaction_self)
                except Exception as exc:
                    log_exception("PlayerActionObserver error", exc)
            return result

        _ORIG_OBSERVER_METHODS[interaction_cls] = original
        setattr(interaction_cls, "_trigger_interaction_start_event", _wrapped_trigger_start)
        self._installed = True
        self._last_install_err = ""
        log_info("Installed Interaction._trigger_interaction_start_event observer hook")
        if use_live_choice_hook:
            self._install_choice_menu_hook()
        return True

    def uninstall(self, interaction_cls=None):
        """Detach this observer and restore original method if no observers remain."""
        _ACTIVE_OBSERVERS.discard(self)
        self._installed = False
        targets = [interaction_cls] if interaction_cls is not None else list(self._hooked_classes)
        for cls in targets:
            self._hooked_classes.discard(cls)
            if cls is None:
                continue
            still_used = any(cls in obs._hooked_classes for obs in list(_ACTIVE_OBSERVERS))
            if not still_used and cls in _ORIG_OBSERVER_METHODS:
                orig = _ORIG_OBSERVER_METHODS.pop(cls)
                try:
                    setattr(cls, "_trigger_interaction_start_event", orig)
                except Exception:
                    pass
        if not _ACTIVE_OBSERVERS:
            for choice_cls in list(_ORIG_CHOICE_SELECT.keys()):
                orig_sel = _ORIG_CHOICE_SELECT.pop(choice_cls, None)
                if orig_sel is not None:
                    try:
                        setattr(choice_cls, "select", orig_sel)
                    except Exception:
                        pass
            self._choice_hooked = False
