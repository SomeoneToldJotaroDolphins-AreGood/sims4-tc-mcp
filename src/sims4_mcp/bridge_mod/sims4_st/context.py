# -*- coding: utf-8 -*-
"""Live Sims 4 scene context serializer (runs on the main simulation thread)."""

import math

TRACK_FRIENDSHIP = 16650
TRACK_ROMANCE = 16651
BIT_HAS_MET = 15803


def _safe_name(obj, fallback=""):
    if obj is None:
        return fallback
    full = getattr(obj, "full_name", None)
    if full:
        return str(full)
    first = getattr(obj, "first_name", None) or ""
    last = getattr(obj, "last_name", None) or ""
    combined = " ".join(p for p in (str(first).strip(), str(last).strip()) if p)
    if combined:
        return combined
    for attr in ("__name__", "tuning_name"):
        val = getattr(obj, attr, None)
        if val:
            return str(val)
    rendered = str(obj).strip()
    return rendered if rendered else fallback


def _format_sim_time():
    try:
        import services
        now = services.time_service().sim_now
        hour = int(now.hour())
        minute = int(now.minute())
        hhmm = "{:02d}:{:02d}".format(hour, minute)
        if 5 <= hour < 12:
            period = "Morning"
        elif 12 <= hour < 17:
            period = "Afternoon"
        elif 17 <= hour < 21:
            period = "Evening"
        else:
            period = "Night"
        return hhmm, period
    except Exception:
        return "12:00", "Afternoon"


def _get_lot_info():
    hhmm, period = _format_sim_time()
    info = {
        "zone_id": 0,
        "name": "Active Lot",
        "venue": "Residential",
        "sim_time_hhmm": hhmm,
        "time_of_day": period,
        "weather": "Clear",
    }
    try:
        import services
        zone = services.current_zone()
        if zone is not None:
            info["zone_id"] = int(getattr(zone, "id", 0) or 0)
            lot = getattr(zone, "lot", None)
            if lot is not None:
                lname = getattr(lot, "get_lot_name", lambda: None)()
                if lname:
                    info["name"] = str(lname)
        venue_srv = services.venue_service()
        if venue_srv is not None and getattr(venue_srv, "active_venue", None) is not None:
            info["venue"] = _safe_name(type(venue_srv.active_venue), "Residential")
    except Exception:
        pass
    try:
        import services
        weather_srv = services.weather_service()
        if weather_srv is not None:
            if hasattr(weather_srv, "get_current_weather_types"):
                wtypes = weather_srv.get_current_weather_types() or ()
                names = sorted(
                    str(getattr(wt, "name", wt))
                    for wt in wtypes
                    if wt is not None
                )
                if names:
                    info["weather"] = ", ".join(names)
            elif hasattr(weather_srv, "get_current_weather_type"):
                wtype = weather_srv.get_current_weather_type()
                if wtype is not None:
                    info["weather"] = str(getattr(wtype, "name", wtype))
    except Exception:
        pass
    return info


def _sim_motives(sim_info):
    motives = {}
    try:
        tracker = getattr(sim_info, "commodity_tracker", None)
        if tracker is None:
            return motives
        if hasattr(tracker, "get_all_commodities"):
            stats = list(tracker.get_all_commodities() or ())
        else:
            stats = list(tracker)
        for stat in stats:
            stat_type = getattr(stat, "stat_type", stat)
            sname = _safe_name(stat_type).lower()
            for key in ("hunger", "energy", "bladder", "hygiene", "social", "fun"):
                if "motive_" + key in sname:
                    val = stat.get_value() if hasattr(stat, "get_value") else tracker.get_value(stat_type)
                    if val is not None:
                        motives[key] = int(round(val))
                    break
    except Exception:
        pass
    return motives


def _sim_buffs(sim_info):
    buffs = []
    try:
        for buff in list(getattr(sim_info, "get_active_buff_types", lambda: ())()):
            mood = getattr(buff, "mood_type", None)
            buffs.append({
                "id": int(getattr(buff, "guid64", 0) or 0),
                "name": _safe_name(buff),
                "mood": _safe_name(mood, "None") if mood is not None else "None",
                "weight": int(getattr(buff, "mood_weight", 0) or 0),
            })
            if len(buffs) >= 8:
                break
    except Exception:
        pass
    return buffs


def _sim_rel_summary(actor_info, target_id):
    friendship = 0.0
    romance = 0.0
    bits = []
    has_met = False
    if actor_info is None or not target_id:
        return friendship, romance, bits, has_met
    try:
        import services
        from sims4.resources import Types
        tracker = actor_info.relationship_tracker
        stat_mgr = services.get_instance_manager(Types.STATISTIC)
        f_track = stat_mgr.get(TRACK_FRIENDSHIP)
        r_track = stat_mgr.get(TRACK_ROMANCE)
        if f_track is not None:
            friendship = float(tracker.get_relationship_score(target_id, f_track) or 0.0)
        if r_track is not None:
            romance = float(tracker.get_relationship_score(target_id, r_track) or 0.0)
        for bit in list(tracker.get_all_bits(target_id) or ()):
            bid = int(getattr(bit, "guid64", 0) or 0)
            bname = _safe_name(bit)
            bits.append(bname)
            if bid == BIT_HAS_MET or "has_met" in bname.lower():
                has_met = True
    except Exception:
        pass
    return friendship, romance, bits[:10], has_met


def _serialize_sim(sim_info, actor_info=None, autonomy_lock=None, adapters=None):
    sim_id = int(getattr(sim_info, "sim_id", 0) or 0)
    sim = sim_info.get_sim_instance() if hasattr(sim_info, "get_sim_instance") else None

    mood_name = "Fine"
    mood_intensity = 0
    try:
        mood = sim_info.get_mood()
        if mood is not None:
            mood_name = _safe_name(mood, "Fine")
        mood_intensity = int(sim_info.get_mood_intensity() or 0)
    except Exception:
        pass

    posture = "Standing"
    carry_target = None
    running = []
    social_peers = []
    if sim is not None:
        try:
            if getattr(sim, "posture", None) is not None:
                posture = _safe_name(type(sim.posture), "Standing")
            for si in list(sim.get_all_running_and_queued_interactions() or ()):
                aff = getattr(si, "affordance", si)
                running.append(_safe_name(aff))
                sg = getattr(si, "social_group", None)
                if sg is not None:
                    for member in list(sg):
                        mid = int(getattr(member, "sim_id", 0) or 0)
                        if mid and mid != sim_id and mid not in social_peers:
                            social_peers.append(mid)
            ct = getattr(sim, "posture_state", None)
            if ct is not None:
                for hand_obj in getattr(ct, "carry_targets", ()) or ():
                    if hand_obj is not None:
                        carry_target = _safe_name(getattr(hand_obj, "definition", hand_obj))
                        break
        except Exception:
            pass

    outfit_cat = "EVERYDAY"
    try:
        cat, _idx = sim_info.get_current_outfit()
        outfit_cat = str(getattr(cat, "name", cat))
    except Exception:
        pass

    traits = []
    try:
        for t in list(sim_info.trait_tracker.personality_traits or ()):
            traits.append(int(getattr(t, "guid64", 0) or 0))
    except Exception:
        pass

    target_id_for_rel = int(getattr(actor_info, "sim_id", 0) or 0) if actor_info is not None and int(getattr(actor_info, "sim_id", 0) or 0) != sim_id else 0
    friendship, romance, bits, has_met = _sim_rel_summary(sim_info, target_id_for_rel)

    age_val = getattr(sim_info, "age", "YOUNGADULT")
    gender_val = getattr(sim_info, "gender", "FEMALE")
    entry = {
        "sim_id": sim_id,
        "name": _safe_name(sim_info, "Sim {}".format(sim_id)),
        "age": str(getattr(age_val, "name", age_val)),
        "gender": str(getattr(gender_val, "name", gender_val)),
        "mood": mood_name,
        "mood_intensity": mood_intensity,
        "posture": posture,
        "carry_target": carry_target,
        "outfit_category": outfit_cat,
        "motives": _sim_motives(sim_info),
        "active_buffs": _sim_buffs(sim_info),
        "traits": traits,
        "friendship": round(friendship, 1),
        "romance": round(romance, 1),
        "has_met": has_met,
        "relbits": bits,
        "running_interactions": running[:6],
        "in_social_group_with": social_peers,
        "autonomy_held": bool(autonomy_lock.is_locked(sim_id)) if autonomy_lock is not None else False,
        "instanced": bool(sim is not None),
    }
    if actor_info is not None and sim is not None and sim_id != int(getattr(actor_info, "sim_id", 0) or 0):
        actor_sim = actor_info.get_sim_instance() if hasattr(actor_info, "get_sim_instance") else None
        apos = getattr(actor_sim, "position", None) if actor_sim is not None else None
        spos = getattr(sim, "position", None)
        if apos is not None and spos is not None:
            dx = float(spos.x) - float(apos.x)
            dz = float(spos.z) - float(apos.z)
            entry["distance_to_actor"] = round(math.sqrt(dx * dx + dz * dz), 2)
    if adapters is not None:
        astate = adapters.sim_states(sim_info)
        if astate:
            entry["adapter_state"] = astate
    return entry


_INTERACTIVE_TAG_KEYWORDS = (
    "bed", "sofa", "couch", "chair", "sit", "seating", "table", "desk",
    "sink", "fridge", "stove", "toilet", "shower", "tub", "book", "bar",
    "coffee", "water", "drink", "tv", "computer", "surface",
)
_DEPRIORITIZED_TAG_PREFIXES = (
    "fire_flammable", "color_", "style_", "pack_", "buildbuy_",
    "deco_", "spawn_", "venue_", "lot_",
)
_IGNORED_AFFORDANCE_SUBSTRINGS = (
    "debug", "cheat", "setashead", "putdown", "moveaway", "destroy",
    "upgrade", "repair", "autonomous_only", "_autonomous", "si_touching",
    "infant_", "toddler_", "ghost_", "picker_", "collect_trash", "fire_replace",
    "continuation", "purchase_", "knitting_", "generic_sitintimate",
    "generic_sittogether", "leave_lot", "leavelot", "gohome",
    "tosell", "sellall", "harvest_unit", "liveevents_",
)
_PRIMARY_AFFORDANCE_SUBSTRINGS = (
    "seating_sit", "bed_sleep", "bed_nap", "drink_", "eat_", "cook",
    "read", "watch", "shower", "toilet", "wash",
)
_CORE_INTERACTIVE_VERBS = (
    "sit", "sleep", "nap", "relax", "drink", "eat", "cook", "read",
    "watch", "wash", "shower", "bath", "use", "play", "write",
    "browse", "make", "chat",
)


def _resolve_tag_name(raw_tag):
    name = getattr(raw_tag, "name", None)
    if name:
        return str(name).lower()
    if isinstance(raw_tag, int) and not isinstance(raw_tag, bool):
        try:
            from tag import Tag
            vmap = getattr(Tag, "value_to_name", None)
            if isinstance(vmap, dict) and raw_tag in vmap:
                return str(vmap[raw_tag]).lower()
            resolved = Tag(raw_tag)
            rname = getattr(resolved, "name", None)
            if rname:
                return str(rname).lower()
        except Exception:
            pass
    return str(raw_tag).lower()


def _object_name(obj):
    defn = getattr(obj, "definition", None)
    if defn is not None:
        dname = getattr(defn, "name", None)
        if isinstance(dname, str):
            stripped = dname.strip()
            if stripped and not stripped.startswith("<") and stripped != "Definition":
                return stripped
        d_dunder = getattr(defn, "__name__", None)
        if isinstance(d_dunder, str):
            stripped = d_dunder.strip()
            if stripped and stripped not in ("Definition", "type", "object") and not stripped.startswith("<"):
                return stripped
        cls_name = getattr(getattr(defn, "cls", None), "__name__", None)
        if isinstance(cls_name, str):
            stripped = cls_name.strip()
            if stripped and stripped not in ("GameObject", "ScriptObject", "BaseObject", "object"):
                return stripped
    obj_type = type(obj).__name__
    if obj_type not in ("GameObject", "ScriptObject", "BaseObject", "SimpleNamespace", "object", "MockObject"):
        return obj_type
    return _safe_name(obj, "Object {}".format(getattr(obj, "id", 0)))


def _prioritize_tags(raw_tags, limit=10):
    seen = set()
    resolved = []
    for t in list(raw_tags or ()):
        tname = _resolve_tag_name(t)
        if tname and tname not in seen:
            seen.add(tname)
            resolved.append(tname)

    def _bucket(tag_str):
        if tag_str.startswith("func_") or tag_str.startswith("buycat"):
            return 0
        for kw in _INTERACTIVE_TAG_KEYWORDS:
            if kw in tag_str:
                return 0
        if tag_str.isdigit() or tag_str.startswith(_DEPRIORITIZED_TAG_PREFIXES):
            return 2
        return 1

    resolved.sort(key=_bucket)
    return resolved[:limit]


def _sample_object_affordances(obj, limit=6):
    if not hasattr(obj, "super_affordances"):
        return []
    candidates = []
    seen_ids = set()
    try:
        aff_iter = obj.super_affordances() or ()
    except Exception:
        return []
    for aff in aff_iter:
        if aff is None:
            continue
        if getattr(aff, "cheat", False) or getattr(aff, "debug", False):
            continue
        gid = int(getattr(aff, "guid64", 0) or 0)
        if not gid or gid in seen_ids:
            continue
        aname = _safe_name(aff, "")
        if not aname:
            continue
        lname = aname.lower()
        if any(bad in lname for bad in _IGNORED_AFFORDANCE_SUBSTRINGS):
            continue
        seen_ids.add(gid)
        if any(p in lname for p in _PRIMARY_AFFORDANCE_SUBSTRINGS):
            score = 2
        elif any(v in lname for v in _CORE_INTERACTIVE_VERBS):
            score = 1
        else:
            score = 0
        candidates.append((score, aname, gid))
    candidates.sort(key=lambda item: (-item[0], item[1].lower()))
    return [{"id": gid, "name": aname} for _, aname, gid in candidates[:limit]]


def _nearby_objects(actor_sim, radius=16.0, limit=25):
    objs = []
    if actor_sim is None:
        return objs
    try:
        import services
        origin = actor_sim.position
        surface = actor_sim.routing_surface
        _ignored_objs = ("attractorpoint", "default_jig", "func_jig", "func_spawner", "social_jig")
        for obj in list(services.object_manager().values()):
            if getattr(obj, "is_sim", False):
                continue
            pos = getattr(obj, "position", None)
            if pos is None:
                continue
            oname = _object_name(obj)
            oname_low = oname.lower()
            if any(bad in oname_low for bad in _ignored_objs):
                continue
            dx = pos.x - origin.x
            dz = pos.z - origin.z
            dist = math.sqrt(dx * dx + dz * dz)
            if dist > float(radius):
                continue
            tags = []
            try:
                tags = _prioritize_tags(obj.get_tags() or (), limit=10)
            except Exception:
                pass
            if any(bad in t for t in tags for bad in _ignored_objs):
                continue
            affs = _sample_object_affordances(obj, limit=6)
            is_interactive = (
                bool(affs)
                or any(t.startswith("func_") or t.startswith("buycat") for t in tags)
                or not hasattr(obj, "super_affordances")
            )
            same_level = getattr(obj, "routing_surface", None) == surface
            objs.append({
                "object_id": int(getattr(obj, "id", 0) or 0),
                "definition_id": int(getattr(getattr(obj, "definition", None), "id", 0) or 0),
                "name": oname,
                "tags": tags,
                "affordances": affs,
                "distance": round(dist, 2),
                "in_use": bool(getattr(obj, "in_use", False)),
                "same_level": same_level,
                "_is_interactive": is_interactive,
            })
        objs.sort(key=lambda item: (not item["same_level"], not item["_is_interactive"], item["distance"]))
        trimmed = objs[:limit]
        for item in trimmed:
            item.pop("_is_interactive", None)
        return trimmed
    except Exception:
        return objs


def get_scene_context(params=None, adapters=None, autonomy_lock=None, ui_mode="notification"):
    """Gather active lot, participating Sims, relationships, nearby objects, and adapters."""
    params = params if isinstance(params, dict) else {}
    actor_sim_id = params.get("actor_sim_id")
    target_sim_id = params.get("target_sim_id")
    radius = float(params.get("radius") or 12.0)

    sims_out = []
    actor_info = None
    actor_sim = None
    try:
        import services
        sim_mgr = services.sim_info_manager()
        if actor_sim_id:
            actor_info = sim_mgr.get(int(actor_sim_id))
        if actor_info is None:
            actor_info = services.active_sim_info()

        seen_ids = set()
        actor_sid = int(getattr(actor_info, "sim_id", 0) or 0) if actor_info is not None else 0
        for candidate_id in (actor_sim_id, target_sim_id):
            if candidate_id:
                sinfo = sim_mgr.get(int(candidate_id))
                if sinfo is not None and int(sinfo.sim_id) not in seen_ids:
                    is_other_target = (
                        target_sim_id
                        and int(candidate_id) == int(target_sim_id)
                        and int(sinfo.sim_id) != actor_sid
                    )
                    if is_other_target and hasattr(sinfo, "get_sim_instance") and sinfo.get_sim_instance() is None:
                        continue
                    seen_ids.add(int(sinfo.sim_id))
                    sims_out.append(_serialize_sim(sinfo, actor_info, autonomy_lock, adapters))

        if actor_info is not None:
            actor_sim = actor_info.get_sim_instance()
            if int(actor_info.sim_id) not in seen_ids:
                seen_ids.add(int(actor_info.sim_id))
                sims_out.insert(0, _serialize_sim(actor_info, actor_info, autonomy_lock, adapters))

        # Include other instanced Sims (preferring within radius, widening up to 50m so lot partners are visible)
        if actor_sim is not None:
            origin = actor_sim.position
            max_sim_radius = max(radius, 50.0)
            candidates = []
            for sinfo in list(sim_mgr.instanced_sims_gen() or ()):
                sid = int(getattr(sinfo, "sim_id", 0) or 0)
                if sid in seen_ids:
                    continue
                pos = getattr(sinfo, "position", None)
                if pos is None:
                    continue
                dist = math.sqrt((pos.x - origin.x) ** 2 + (pos.z - origin.z) ** 2)
                if dist <= max_sim_radius:
                    candidates.append((dist > radius, dist, sid, sinfo))
            candidates.sort(key=lambda item: (item[0], item[1]))
            for _, _, sid, sinfo in candidates:
                if len(sims_out) >= 8:
                    break
                seen_ids.add(sid)
                sims_out.append(_serialize_sim(sinfo.sim_info, actor_info, autonomy_lock, adapters))
    except Exception:
        pass

    return {
        "lot": _get_lot_info(),
        "sims": sims_out,
        "nearby_objects": _nearby_objects(actor_sim, radius=radius),
        "adapters": adapters.available_names() if adapters is not None else [],
        "adapter_capabilities": adapters.describe_all() if adapters is not None else {},
        "ui_mode": ui_mode,
    }
