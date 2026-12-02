# -*- coding: utf-8 -*-
"""Sim action & mixer dispatcher with per-Sim autonomy lock and 3-tier fallbacks."""

import math
import time

SIM_CHAT_AFFORDANCE_ID = 13998
SMILE_AFFORDANCE_ID = 25824


class SceneAutonomyLock(object):
    """Holds ONLY participating roleplay Sims in LIMITED_ONLY autonomy temporarily."""

    def __init__(self, default_seconds=90):
        self.default_seconds = int(default_seconds)
        self._locks = {}  # sim_id -> (expire_ts, prev_autonomy_state)

    def is_locked(self, sim_id):
        entry = self._locks.get(int(sim_id))
        if entry is None:
            return False
        if time.monotonic() >= entry[0]:
            self.unlock_sim(int(sim_id))
            return False
        return True

    @staticmethod
    def _autonomy_component(sim_id):
        import services
        sinfo = services.sim_info_manager().get(int(sim_id))
        sim = sinfo.get_sim_instance() if sinfo is not None else None
        if sim is None:
            return None
        return getattr(sim, "autonomy_component", None)

    def lock_sim(self, sim_id, seconds=None):
        sid = int(sim_id)
        dur = int(seconds) if seconds is not None else self.default_seconds
        expire = time.monotonic() + max(5, dur)
        if sid in self._locks:
            _, prev = self._locks[sid]
            self._locks[sid] = (expire, prev)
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
        self._locks[sid] = (expire, prev_state)
        return True

    def unlock_sim(self, sim_id):
        sid = int(sim_id)
        entry = self._locks.pop(sid, None)
        if entry is None:
            return False
        _, prev_state = entry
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
        return True

    def unlock_all(self):
        for sid in list(self._locks.keys()):
            self.unlock_sim(sid)

    def sweep_expired(self):
        now = time.monotonic()
        for sid, (expire, _) in list(self._locks.items()):
            if now >= expire:
                self.unlock_sim(sid)


def _find_object_for_action(sim, target_object_id=None, target_object_tag=None, radius=15.0):
    import services
    obj_mgr = services.object_manager()
    if target_object_id:
        obj = obj_mgr.get(int(target_object_id))
        if obj is not None:
            return obj
    if not target_object_tag:
        return None

    tag_q = str(target_object_tag).lower()
    origin = sim.position
    best = None
    best_dist = float(radius) + 1.0
    for obj in list(obj_mgr.values()):
        if getattr(obj, "is_sim", False):
            continue
        pos = getattr(obj, "position", None)
        if pos is None:
            continue
        dist = math.sqrt((pos.x - origin.x) ** 2 + (pos.z - origin.z) ** 2)
        if dist > float(radius):
            continue
        name = str(getattr(getattr(obj, "definition", obj), "__name__", "")).lower()
        tag_hit = tag_q in name
        if not tag_hit:
            try:
                for t in list(obj.get_tags() or ()):
                    if tag_q in str(getattr(t, "name", t)).lower():
                        tag_hit = True
                        break
            except Exception:
                pass
        if tag_hit and not getattr(obj, "in_use", False) and dist < best_dist:
            best = obj
            best_dist = dist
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
    return InteractionContext(
        sim,
        InteractionContext.SOURCE_SCRIPT,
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

    res = sim.push_super_affordance(affordance, target, context)
    if res:
        return True, "queued", None
    return False, "failed", _reject_reason(res, "push_rejected")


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

        if autonomy_lock is not None:
            autonomy_lock.lock_sim(sim_id)

        aff_id = act.get("affordance_id")
        affordance = inter_mgr.get(int(aff_id)) if aff_id else None
        target_sim_id = act.get("target_sim_id")
        target_obj_id = act.get("target_object_id")
        target_obj_tag = act.get("target_object_tag")

        target = None
        if target_sim_id:
            tinfo = sim_mgr.get(int(target_sim_id))
            target = tinfo.get_sim_instance() if tinfo is not None else None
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

        # If target object is required but missing, or affordance missing, try fallback
        missing_obj = bool((target_obj_id or target_obj_tag) and target is None)
        last_reason = None
        if affordance is not None and not missing_obj:
            ok, status, reason = _dispatch_single(
                sim, affordance, target, context, kind=act.get("interaction_kind", "auto")
            )
            last_reason = reason
            if ok:
                results.append({
                    "sim_id": sim_id,
                    "affordance_id": int(aff_id),
                    "status": status,
                    "fallback_used": False,
                })
                continue

        # Fallback tier
        fb_id = act.get("fallback_affordance_id") or SMILE_AFFORDANCE_ID
        fb_aff = inter_mgr.get(int(fb_id))
        fb_target = target if target is not None else sim
        if target_sim_id:
            tinfo = sim_mgr.get(int(target_sim_id))
            if tinfo is not None and tinfo.get_sim_instance() is not None:
                fb_target = tinfo.get_sim_instance()

        if fb_aff is not None:
            ok, _fb_status, _fb_reason = _dispatch_single(sim, fb_aff, fb_target, context, kind="auto")
            if ok:
                results.append({
                    "sim_id": sim_id,
                    "requested_affordance_id": aff_id,
                    "fallback_affordance_id": int(fb_id),
                    "fallback_gesture": act.get("fallback_gesture") or "smile",
                    "status": "fallback_queued",
                    "fallback_used": True,
                })
                continue

        results.append({
            "sim_id": sim_id,
            "requested_affordance_id": aff_id,
            "status": "failed",
            "reason": "missing_object" if missing_obj else (last_reason or "affordance_unavailable"),
            "fallback_used": False,
        })
    return {"results": results}
