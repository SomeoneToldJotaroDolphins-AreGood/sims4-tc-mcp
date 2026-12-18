# -*- coding: utf-8 -*-
"""Sim action & mixer dispatcher with per-Sim autonomy lock and 3-tier fallbacks."""

import math
import re
import time

from .context import BIT_HAS_MET, _object_name, _resolve_tag_name, _sample_object_affordances

SIM_CHAT_AFFORDANCE_ID = 13998
SMILE_AFFORDANCE_ID = 25824

_STOP_WORDS = frozenset((
    "i", "me", "my", "myself", "you", "your", "the", "a", "an", "at", "on",
    "in", "into", "onto", "to", "of", "for", "with", "by", "from", "up", "down",
    "over", "her", "his", "their", "our", "and", "then", "just",
))
_AGE_AND_NOISE_TOKENS = frozenset((
    "ct", "yae", "ctyae", "child", "teen", "toddler", "adult", "elder",
    "single", "only", "notvisible", "autonomous", "seating",
))
_CORE_VERBS = (
    "sit", "sleep", "nap", "relax", "drink", "eat", "cook", "read",
    "watch", "wash", "shower", "bath", "use", "play", "write",
    "browse", "make",
)
_OBJECT_SYNONYMS = {
    "bed": ("bed", "func_bed", "buycat_bed", "sleepsurface"),
    "bench": ("bench", "outdoorbench", "sofa", "couch", "seat"),
    "couch": ("sofa", "couch", "loveseat", "func_sofa", "bench"),
    "sofa": ("sofa", "couch", "loveseat", "func_sofa", "bench"),
    "chair": ("chair", "armchair", "stool", "diningchair", "livingchair", "recliner", "bench"),
    "seat": ("chair", "sofa", "couch", "bench", "stool", "bed"),
    "table": ("table", "diningtable", "coffeetable", "endtable"),
    "desk": ("desk", "computerdesk"),
    "sink": ("sink", "kitchensink", "bathroomsink"),
    "fridge": ("fridge", "refrigerator"),
    "tv": ("tv", "television"),
    "computer": ("computer", "laptop", "pc"),
    "pc": ("computer", "laptop", "pc"),
    "shower": ("shower", "tub", "shower_tub"),
    "toilet": ("toilet",),
    "book": ("book", "bookshelf", "bookcase"),
    "bar": ("bar", "barcounter"),
    "coffee": ("coffee", "coffeemaker", "espresso"),
    "water": ("water", "sink", "glass", "waterglass"),
    "tea": ("tea", "teamaker", "kettle"),
}
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")


def _is_visible_motive(commodity):
    is_vis = getattr(commodity, "is_visible", None)
    if callable(is_vis):
        try:
            return bool(is_vis())
        except Exception:
            pass
    elif is_vis is not None:
        return bool(is_vis)
    vis = getattr(commodity, "visible", None)
    if vis is not None:
        return bool(vis)
    stat_type = getattr(commodity, "stat_type", commodity)
    sname = str(getattr(stat_type, "__name__", "") or "").lower()
    return "motive_" in sname


def _iter_visible_motives(tracker):
    if tracker is None:
        return []
    if hasattr(tracker, "get_all_commodities"):
        raw = list(tracker.get_all_commodities() or ())
    else:
        raw = list(tracker)
    return [c for c in raw if c is not None and _is_visible_motive(c)]


def _fill_sim_needs(sim_info):
    tracker = getattr(sim_info, "commodity_tracker", None)
    if tracker is None:
        return False
    if hasattr(tracker, "set_all_commodities_to_best_value"):
        try:
            tracker.set_all_commodities_to_best_value(visible_only=True)
        except TypeError:
            tracker.set_all_commodities_to_best_value()
        return True
    filled = False
    for comm in _iter_visible_motives(tracker):
        best = getattr(comm, "best_value", None)
        if best is None:
            best = getattr(comm, "max_value", None)
        if best is None:
            best = 100.0
        if hasattr(comm, "set_value"):
            comm.set_value(best)
            filled = True
        elif hasattr(tracker, "set_value"):
            tracker.set_value(getattr(comm, "stat_type", comm), best)
            filled = True
    return filled


def _freeze_sim_need_decay(sim_info, frozen_stat_types=None):
    frozen = list(frozen_stat_types) if frozen_stat_types is not None else []
    tracker = getattr(sim_info, "commodity_tracker", None)
    if tracker is None:
        return frozen
    for comm in _iter_visible_motives(tracker):
        if not hasattr(comm, "add_decay_rate_modifier"):
            continue
        stat_type = getattr(comm, "stat_type", comm)
        if stat_type in frozen:
            continue
        if hasattr(comm, "get_decay_rate_modifier"):
            already_zero = comm.get_decay_rate_modifier() == 0
        elif hasattr(comm, "has_decay_rate_modifier"):
            already_zero = bool(comm.has_decay_rate_modifier(0))
        else:
            already_zero = False
        if not already_zero:
            comm.add_decay_rate_modifier(0)
            frozen.append(stat_type)
            if hasattr(comm, "send_commodity_progress_msg"):
                comm.send_commodity_progress_msg()
    return frozen


def _restore_sim_need_decay(sim_info, frozen_stat_types):
    if not frozen_stat_types:
        return
    tracker = getattr(sim_info, "commodity_tracker", None)
    if tracker is None:
        return
    fallback_map = {getattr(c, "stat_type", c): c for c in _iter_visible_motives(tracker)}
    for stat_type in frozen_stat_types:
        comm = None
        if hasattr(tracker, "get_statistic"):
            try:
                comm = tracker.get_statistic(stat_type, add=False)
            except TypeError:
                comm = tracker.get_statistic(stat_type)
        if comm is None:
            comm = fallback_map.get(stat_type)
        if comm is None or not hasattr(comm, "remove_decay_rate_modifier"):
            continue
        if hasattr(comm, "has_decay_rate_modifier"):
            has_zero = bool(comm.has_decay_rate_modifier(0))
        elif hasattr(comm, "get_decay_rate_modifier"):
            has_zero = comm.get_decay_rate_modifier() == 0
        else:
            has_zero = True
        if has_zero:
            comm.remove_decay_rate_modifier(0)
            if hasattr(comm, "send_commodity_progress_msg"):
                comm.send_commodity_progress_msg()


class SceneAutonomyLock(object):
    """Holds ONLY participating roleplay Sims in LIMITED_ONLY autonomy temporarily."""

    def __init__(self, default_seconds=90, freeze_needs=True, need_fill_interval_s=5.0):
        self.default_seconds = int(default_seconds)
        self.freeze_needs = bool(freeze_needs)
        self.need_fill_interval_s = float(need_fill_interval_s)
        self._locks = {}  # sim_id -> (expire_ts, prev_autonomy_state, frozen_stat_types)
        self._last_need_fill_ts = 0.0

    def is_locked(self, sim_id):
        entry = self._locks.get(int(sim_id))
        if entry is None:
            return False
        if time.monotonic() >= entry[0]:
            self.unlock_sim(int(sim_id))
            return False
        return True

    @staticmethod
    def _sim_info(sim_id):
        import services
        return services.sim_info_manager().get(int(sim_id))

    @staticmethod
    def _autonomy_component(sim_id):
        sinfo = SceneAutonomyLock._sim_info(sim_id)
        sim = sinfo.get_sim_instance() if sinfo is not None else None
        if sim is None:
            return None
        return getattr(sim, "autonomy_component", None)

    def _apply_need_protection(self, sid, existing_frozen=None):
        frozen = list(existing_frozen) if existing_frozen is not None else []
        if not self.freeze_needs:
            return frozen
        try:
            sinfo = self._sim_info(sid)
            if sinfo is None:
                return frozen
            _fill_sim_needs(sinfo)
            frozen = _freeze_sim_need_decay(sinfo, frozen)
        except Exception:
            pass
        return frozen

    def _release_need_protection(self, sid, frozen_stat_types):
        if not frozen_stat_types:
            return
        try:
            sinfo = self._sim_info(sid)
            if sinfo is None:
                return
            _restore_sim_need_decay(sinfo, frozen_stat_types)
        except Exception:
            pass

    def lock_sim(self, sim_id, seconds=None):
        sid = int(sim_id)
        dur = int(seconds) if seconds is not None else self.default_seconds
        now_ts = time.monotonic()
        expire = now_ts + max(5, dur)
        if sid in self._locks:
            _, prev_state, frozen = self._locks[sid]
            updated_frozen = self._apply_need_protection(sid, frozen)
            self._locks[sid] = (expire, prev_state, updated_frozen)
            return True
        prev_state = None
        try:
            from autonomy.settings import AutonomyState
            comp = self._autonomy_component(sid)
            if comp is not None:
                if hasattr(comp, "get_autonomy_settings") and hasattr(comp, "get_autonomy_settings_group"):
                    settings = comp.get_autonomy_settings()
                    group = comp.get_autonomy_settings_group()
                    prev_state = settings.get_setting(AutonomyState, group)
                    settings.set_setting(AutonomyState.LIMITED_ONLY, group)
                elif hasattr(comp, "get_autonomy_state_setting") and hasattr(comp, "set_autonomy_state_setting"):
                    prev_state = comp.get_autonomy_state_setting()
                    comp.set_autonomy_state_setting(AutonomyState.LIMITED_ONLY)
        except Exception:
            pass
        if not self._locks:
            self._last_need_fill_ts = now_ts
        frozen = self._apply_need_protection(sid)
        self._locks[sid] = (expire, prev_state, frozen)
        return True

    def unlock_sim(self, sim_id):
        sid = int(sim_id)
        entry = self._locks.pop(sid, None)
        if entry is None:
            return False
        _, prev_state, frozen = entry
        if prev_state is not None:
            try:
                comp = self._autonomy_component(sid)
                if comp is not None:
                    if hasattr(comp, "get_autonomy_settings") and hasattr(comp, "get_autonomy_settings_group"):
                        comp.get_autonomy_settings().set_setting(prev_state, comp.get_autonomy_settings_group())
                    elif hasattr(comp, "set_autonomy_state_setting"):
                        comp.set_autonomy_state_setting(prev_state)
            except Exception:
                pass
        self._release_need_protection(sid, frozen)
        return True

    def unlock_all(self):
        for sid in list(self._locks.keys()):
            self.unlock_sim(sid)

    def sweep_expired(self, now=None):
        now_ts = time.monotonic() if now is None else float(now)
        for sid, entry in list(self._locks.items()):
            if now_ts >= entry[0]:
                self.unlock_sim(sid)

    def tick(self, now=None):
        if not self._locks:
            return 0
        now_ts = time.monotonic() if now is None else float(now)
        self.sweep_expired(now=now_ts)
        if not self.freeze_needs or not self._locks:
            return 0
        if now_ts - self._last_need_fill_ts < self.need_fill_interval_s:
            return 0
        self._last_need_fill_ts = now_ts
        refreshed = 0
        for sid, entry in list(self._locks.items()):
            expire, prev_state, frozen = entry
            updated_frozen = self._apply_need_protection(sid, frozen)
            self._locks[sid] = (expire, prev_state, updated_frozen)
            refreshed += 1
        return refreshed


def _has_free_slot(obj):
    parts = getattr(obj, "parts", None)
    if parts:
        for p in parts:
            is_dis = getattr(p, "is_disabled", None)
            if callable(is_dis) and is_dis():
                continue
            if not getattr(p, "in_use", False):
                return True
        return False
    return not getattr(obj, "in_use", False)


def _expand_object_tokens(target_object_tag):
    raw = str(target_object_tag or "").strip().lower()
    if not raw:
        return []
    parts = [p for p in _TOKEN_SPLIT_RE.split(raw) if p and p not in _STOP_WORDS]
    if not parts:
        parts = [raw]
    tokens = []
    seen = set()
    for p in parts:
        if p not in seen:
            seen.add(p)
            tokens.append(p)
        for syn in _OBJECT_SYNONYMS.get(p, ()):
            if syn not in seen:
                seen.add(syn)
                tokens.append(syn)
    return tokens


def _find_object_for_action(sim, target_object_id=None, target_object_tag=None, radius=15.0):
    import services
    obj_mgr = services.object_manager()
    if target_object_id:
        obj = obj_mgr.get(int(target_object_id))
        if obj is not None:
            return obj
    if not target_object_tag:
        return None

    search_tokens = _expand_object_tokens(target_object_tag)
    if not search_tokens:
        return None
    origin = sim.position
    sim_surface = getattr(sim, "routing_surface", None)
    max_radius = max(float(radius), 60.0)
    best = None
    best_rank = None
    for obj in list(obj_mgr.values()):
        if getattr(obj, "is_sim", False):
            continue
        pos = getattr(obj, "position", None)
        if pos is None:
            continue
        dist = math.sqrt((pos.x - origin.x) ** 2 + (pos.z - origin.z) ** 2)
        if dist > max_radius:
            continue
        oname = _object_name(obj).lower()
        tag_names = []
        try:
            for t in list(obj.get_tags() or ()):
                tag_names.append(_resolve_tag_name(t))
        except Exception:
            pass
        tag_hit = False
        for tok in search_tokens:
            if tok in oname or any(tok in tn for tn in tag_names):
                tag_hit = True
                break
        if not tag_hit:
            continue
        in_radius_bucket = 0 if dist <= float(radius) else 1
        same_level = getattr(obj, "routing_surface", None) == sim_surface
        has_free = _has_free_slot(obj)
        rank = (in_radius_bucket, not same_level, not has_free, dist)
        if best_rank is None or rank < best_rank:
            best = obj
            best_rank = rank
    return best


def _find_host_social_si(sim, target_sim):
    for si in list(sim.get_all_running_and_queued_interactions() or ()):
        sg = getattr(si, "social_group", None)
        if sg is not None and target_sim in sg:
            return si
    return None


def _make_context(sim, priority_name="high", insert_name="next"):
    from interactions.context import InteractionContext, QueueInsertStrategy
    from interactions.priority import Priority

    pmap = {
        "low": Priority.Low,
        "high": Priority.High,
        "critical": Priority.Critical,
    }
    imap = {
        "next": QueueInsertStrategy.NEXT,
        "first": QueueInsertStrategy.FIRST,
        "last": QueueInsertStrategy.LAST,
    }
    source = getattr(
        InteractionContext,
        "SOURCE_SCRIPT_WITH_USER_INTENT",
        InteractionContext.SOURCE_SCRIPT,
    )
    return InteractionContext(
        sim,
        source,
        pmap.get(str(priority_name).lower(), Priority.High),
        insert_strategy=imap.get(str(insert_name).lower(), QueueInsertStrategy.NEXT),
    )


def _reject_reason(res, default_reason="push_rejected"):
    if res is None:
        return default_reason
    t_res = getattr(res, "test_result", None)
    reason = getattr(t_res, "reason", None) if t_res is not None else getattr(res, "reason", None)
    return str(reason) if reason else default_reason


def _push_mixer_on_host(host_si, affordance, target, context):
    from interactions.aop import AffordanceObjectPair
    sa = getattr(host_si, "affordance", None)
    aop = AffordanceObjectPair(affordance, target, sa, host_si)
    res = aop.test_and_execute(context)
    if res:
        return True, None
    return False, _reject_reason(res, "mixer_rejected")


def _candidate_targets(target, affordance):
    parts = getattr(target, "parts", None)
    if not parts:
        return [target]
    preferred = []
    other_free = []
    fallback_busy = []
    for p in parts:
        is_dis = getattr(p, "is_disabled", None)
        if callable(is_dis) and is_dis():
            continue
        in_use = bool(getattr(p, "in_use", False))
        supports = getattr(p, "supports_affordance", None)
        is_sup = bool(supports(affordance)) if callable(supports) else True
        if not in_use and is_sup:
            preferred.append(p)
        elif not in_use:
            other_free.append(p)
        else:
            fallback_busy.append(p)
    ordered = preferred + other_free + [target] + fallback_busy
    dedup = []
    seen_ids = set()
    for item in ordered:
        oid = id(item)
        if oid not in seen_ids:
            seen_ids.add(oid)
            dedup.append(item)
    return dedup


def _push_super_with_parts(sim, affordance, target, context):
    last_reason = None
    for cand in _candidate_targets(target, affordance):
        res = sim.push_super_affordance(affordance, cand, context)
        if res:
            return True, "queued", None, cand
        last_reason = _reject_reason(res, "push_rejected")
    return False, "failed", last_reason or "push_rejected", target


def _split_tokens(text):
    if not text:
        return []
    spaced = _CAMEL_SPLIT_RE.sub(" ", str(text))
    tokens = []
    for part in _TOKEN_SPLIT_RE.split(spaced):
        low = part.lower()
        if low and low not in _STOP_WORDS:
            tokens.append(low)
    return tokens


def _tokenize_simple(text):
    tokens = []
    seen = set()
    for tok in _split_tokens(text):
        if tok not in _AGE_AND_NOISE_TOKENS and tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def _collect_object_affordances(target):
    affs = []
    seen_ids = set()
    sources = [target]
    parts = getattr(target, "parts", None)
    if parts:
        sources.extend(list(parts))
    for src in sources:
        if not hasattr(src, "super_affordances"):
            continue
        try:
            items = src.super_affordances() or ()
        except Exception:
            continue
        for aff in items:
            if aff is None:
                continue
            gid = int(getattr(aff, "guid64", 0) or 0)
            key = gid if gid else id(aff)
            if key not in seen_ids:
                seen_ids.add(key)
                affs.append(aff)
    return affs


def _find_live_object_affordances(sim, target, requested_affordance=None, intent=None, sim_info=None):
    if target is None:
        return []
    req_gid = int(getattr(requested_affordance, "guid64", 0) or 0) if requested_affordance is not None else 0
    req_name = getattr(requested_affordance, "__name__", "") if requested_affordance is not None else ""
    intent_raw = set(_split_tokens(intent or ""))
    intent_tokens = _tokenize_simple(intent or "")
    desired_raw = intent_raw | set(_split_tokens(req_name))
    desired_keywords = []
    seen_kw = set()
    for kw in intent_tokens + _tokenize_simple(req_name):
        if kw not in seen_kw:
            seen_kw.add(kw)
            desired_keywords.append(kw)
    if not desired_keywords:
        return []

    intent_verbs = [v for v in _CORE_VERBS if v in intent_tokens or v in intent_raw]
    desired_verbs = intent_verbs if intent_verbs else [
        v for v in _CORE_VERBS if v in desired_keywords or v in desired_raw
    ]

    sinfo = sim_info or getattr(sim, "sim_info", None)
    age_val = getattr(sinfo, "age", None) if sinfo is not None else None
    age_str = str(getattr(age_val, "name", age_val or "")).upper()
    is_yae = age_str in ("YOUNGADULT", "ADULT", "ELDER")
    is_ct = age_str in ("CHILD", "TEEN")
    is_toddler = age_str == "TODDLER"

    scored = []
    for aff in _collect_object_affordances(target):
        if getattr(aff, "cheat", False) or getattr(aff, "debug", False):
            continue
        gid = int(getattr(aff, "guid64", 0) or 0)
        if requested_affordance is not None and (aff is requested_affordance or (req_gid and gid == req_gid)):
            continue
        aname = getattr(aff, "__name__", "")
        if not aname:
            continue
        lname = aname.lower()
        if any(bad in lname for bad in ("debug", "cheat", "setashead", "putdown", "moveaway", "destroy", "upgrade", "repair")):
            continue
        aff_tokens = _split_tokens(aname)
        aff_token_set = set(aff_tokens)
        if desired_verbs and not any(v in aff_token_set or any(v in tok for tok in aff_tokens) for v in desired_verbs):
            continue
        score = 0
        for kw in desired_keywords:
            if kw in aff_token_set or any(kw in tok for tok in aff_tokens):
                score += 10
        if any(v in aff_token_set for v in desired_verbs):
            score += 4
        if age_str:
            if is_yae:
                if "yae" in aff_token_set or "ctyae" in aff_token_set:
                    score += 3
                if aff_token_set.intersection(("ct", "child", "childonly", "toddler", "toddleronly")):
                    score -= 8
            elif is_ct:
                if "ct" in aff_token_set or "ctyae" in aff_token_set:
                    score += 3
                if aff_token_set.intersection(("yae", "toddler", "toddleronly")):
                    score -= 8
            elif is_toddler:
                if "toddler" in aff_token_set or "toddleronly" in aff_token_set:
                    score += 3
                if aff_token_set.intersection(("yae", "ct", "ctyae")):
                    score -= 8
        for noisy in ("sleepingbag", "autonomous", "notvisible"):
            if noisy in aff_token_set and noisy not in desired_raw:
                score -= 4
        if score > 0:
            scored.append((score, aname, aff))

    scored.sort(key=lambda item: (-item[0], item[1].lower()))
    return [aff for _, _, aff in scored[:5]]


def _dispatch_single(sim, affordance, target, context, kind="auto"):
    is_super = getattr(affordance, "is_super", True)
    if kind == "mixer" or (kind == "auto" and not is_super):
        host_si = _find_host_social_si(sim, target)
        if host_si is not None:
            try:
                ok_mix, err = _push_mixer_on_host(host_si, affordance, target, context)
                if ok_mix:
                    return True, "mixer_queued", None
                return False, "mixer_failed", err
            except Exception:
                if hasattr(host_si, "push_mixer_interaction"):
                    res = host_si.push_mixer_interaction(affordance, target=target)
                    return bool(res), "mixer_queued" if res else "mixer_failed", None if res else "push_rejected"
                return False, "mixer_failed", "mixer_aop_error"

        # Ensure sim_Chat social group exists before queuing mixer
        import services
        from sims4.resources import Types
        chat_aff = services.get_instance_manager(Types.INTERACTION).get(SIM_CHAT_AFFORDANCE_ID)
        if chat_aff is not None:
            chat_res = sim.push_super_affordance(chat_aff, target, context)
            if chat_res:
                new_host = getattr(chat_res, "interaction", None) or _find_host_social_si(sim, target)
                if new_host is not None:
                    try:
                        ok_mix, _ = _push_mixer_on_host(new_host, affordance, target, context)
                        if ok_mix:
                            return True, "mixer_queued", None
                    except Exception:
                        pass
                return True, "mixer_hosted_via_chat", None
            return False, "mixer_failed", _reject_reason(chat_res, "chat_rejected")
        return False, "mixer_failed", "no_social_host"

    ok, status, reason, _used_target = _push_super_with_parts(sim, affordance, target, context)
    return ok, status, reason


def _ensure_has_met(sim_info, target_sim_info):
    if sim_info is None or target_sim_info is None:
        return
    try:
        import services
        from sims4.resources import Types
        bit_mgr = services.get_instance_manager(Types.RELATIONSHIP_BIT)
        if bit_mgr is None:
            return
        has_met_bit = bit_mgr.get(BIT_HAS_MET)
        if has_met_bit is None:
            return
        for a_info, b_info in ((sim_info, target_sim_info), (target_sim_info, sim_info)):
            tracker = getattr(a_info, "relationship_tracker", None)
            other_id = int(getattr(b_info, "sim_id", 0) or 0)
            if tracker is not None and other_id:
                if not tracker.has_bit(other_id, has_met_bit):
                    tracker.add_relationship_bit(other_id, has_met_bit)
    except Exception:
        pass


def execute_sim_actions(actions, config=None, autonomy_lock=None):
    """Dispatch resolved Tuning IDs to Persona and/or Character Sim(s) on the main thread."""
    import services
    from sims4.resources import Types

    sim_mgr = services.sim_info_manager()
    inter_mgr = services.get_instance_manager(Types.INTERACTION)
    allow_temp_props = getattr(config, "allow_temp_props", True) if config is not None else True

    results = []
    for act in actions or []:
        sim_id = int(act.get("sim_id") or 0)
        sim_info = sim_mgr.get(sim_id)
        sim = sim_info.get_sim_instance() if sim_info is not None else None
        if sim is None:
            results.append({"sim_id": sim_id, "status": "failed", "reason": "sim_not_instanced"})
            continue

        aff_id = act.get("affordance_id")
        target_sim_id = act.get("target_sim_id")
        if target_sim_id and int(target_sim_id) == sim_id:
            results.append({
                "sim_id": sim_id,
                "requested_affordance_id": aff_id,
                "status": "failed",
                "reason": "self_target_social",
                "fallback_used": False,
            })
            continue

        if autonomy_lock is not None:
            autonomy_lock.lock_sim(sim_id)

        affordance = inter_mgr.get(int(aff_id)) if aff_id else None
        target_obj_id = act.get("target_object_id")
        target_obj_tag = act.get("target_object_tag")

        target = None
        target_sim_obj = None
        tinfo = None
        if target_sim_id:
            tinfo = sim_mgr.get(int(target_sim_id))
            target_sim_obj = tinfo.get_sim_instance() if tinfo is not None else None
            target = target_sim_obj
        elif target_obj_id or target_obj_tag:
            target = _find_object_for_action(sim, target_obj_id, target_obj_tag)
            if target is None and allow_temp_props and act.get("prop_definition_id"):
                try:
                    from objects.system import create_object
                    target = create_object(int(act["prop_definition_id"]))
                    if target is not None:
                        target.move_to(translation=sim.position, routing_surface=sim.routing_surface)
                except Exception:
                    target = None
        else:
            target = sim

        context = _make_context(
            sim,
            priority_name=act.get("priority", "high"),
            insert_name=act.get("insert_strategy", "next"),
        )

        is_obj_target = bool(target is not None and not getattr(target, "is_sim", False))
        has_other_target_sim = bool(
            target_sim_obj is not None
            and int(getattr(target_sim_obj, "sim_id", 0) or 0) != sim_id
        )
        if has_other_target_sim:
            target_sinfo = getattr(target_sim_obj, "sim_info", None) or tinfo
            _ensure_has_met(sim_info, target_sinfo)

        missing_obj = bool((target_obj_id or target_obj_tag) and target is None)
        last_reason = None
        if affordance is not None and not missing_obj:
            ok, status, reason = _dispatch_single(
                sim, affordance, target, context, kind=act.get("interaction_kind", "auto")
            )
            last_reason = reason
            if ok:
                res_entry = {
                    "sim_id": sim_id,
                    "affordance_id": int(aff_id),
                    "affordance": getattr(affordance, "__name__", ""),
                    "status": status,
                    "fallback_used": False,
                }
                if is_obj_target:
                    res_entry["target_object"] = _object_name(target)
                results.append(res_entry)
                continue

        # Live object affordance adaptation if requested affordance was rejected or missing
        if is_obj_target and not missing_obj and (affordance is not None or act.get("intent")):
            adapted_ok = False
            for live_aff in _find_live_object_affordances(
                sim,
                target,
                requested_affordance=affordance,
                intent=act.get("intent"),
                sim_info=sim_info,
            ):
                ok_live, status_live, reason_live, _used_cand = _push_super_with_parts(
                    sim, live_aff, target, context
                )
                if ok_live:
                    results.append({
                        "sim_id": sim_id,
                        "affordance_id": int(getattr(live_aff, "guid64", 0) or 0),
                        "affordance": getattr(live_aff, "__name__", ""),
                        "requested_affordance_id": aff_id,
                        "target_object": _object_name(target),
                        "status": status_live,
                        "adapted": True,
                        "fallback_used": False,
                    })
                    adapted_ok = True
                    break
                last_reason = reason_live
            if adapted_ok:
                continue

        # Fallback tier: never push a social mixer onto a furniture object or self
        explicit_fb_id = act.get("fallback_affordance_id")
        if has_other_target_sim:
            fb_candidates = []
            seen_fb = set()
            for cand_id in (explicit_fb_id, SMILE_AFFORDANCE_ID, SIM_CHAT_AFFORDANCE_ID):
                if not cand_id:
                    continue
                cid = int(cand_id)
                if cid not in seen_fb:
                    seen_fb.add(cid)
                    fb_candidates.append(cid)
            fb_dispatched = False
            for cid in fb_candidates:
                cand_aff = inter_mgr.get(cid)
                if cand_aff is None:
                    continue
                ok, _fb_status, _fb_reason = _dispatch_single(sim, cand_aff, target_sim_obj, context, kind="auto")
                if ok:
                    results.append({
                        "sim_id": sim_id,
                        "requested_affordance_id": aff_id,
                        "fallback_affordance_id": cid,
                        "fallback_gesture": act.get("fallback_gesture") or ("sim_Chat" if cid == SIM_CHAT_AFFORDANCE_ID else "smile"),
                        "status": "fallback_queued",
                        "fallback_used": True,
                    })
                    fb_dispatched = True
                    break
            if fb_dispatched:
                continue
        elif explicit_fb_id:
            cand_fb = inter_mgr.get(int(explicit_fb_id))
            if cand_fb is not None and getattr(cand_fb, "is_super", True):
                fb_target = target if target is not None else sim
                ok, _fb_status, _fb_reason = _dispatch_single(sim, cand_fb, fb_target, context, kind="auto")
                if ok:
                    results.append({
                        "sim_id": sim_id,
                        "requested_affordance_id": aff_id,
                        "fallback_affordance_id": int(explicit_fb_id),
                        "fallback_gesture": act.get("fallback_gesture") or "smile",
                        "status": "fallback_queued",
                        "fallback_used": True,
                    })
                    continue

        err_entry = {
            "sim_id": sim_id,
            "requested_affordance_id": aff_id,
            "status": "failed",
            "reason": "missing_object" if missing_obj else (last_reason or "affordance_unavailable"),
            "fallback_used": False,
        }
        if is_obj_target:
            err_entry["target_object"] = _object_name(target)
            err_entry["available_affordances"] = _sample_object_affordances(target, limit=6)
        results.append(err_entry)
    return {"results": results}
