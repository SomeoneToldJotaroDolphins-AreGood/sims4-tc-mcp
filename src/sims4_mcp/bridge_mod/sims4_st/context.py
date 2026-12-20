# -*- coding: utf-8 -*-
"""Live Sims 4 scene context serializer (runs on the main simulation thread)."""

import math
import re

TRACK_FRIENDSHIP = 16650
TRACK_ROMANCE = 16651
BIT_HAS_MET = 15803

_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_PRONOUN_CASE_MAP = {
    1: "subjective",
    2: "objective",
    3: "possessive_dependent",
    4: "possessive_independent",
    5: "reflexive",
}


def _humanize_tuning_name(raw_name, strip_prefixes=()):
    text = str(raw_name or "").strip()
    if not text:
        return ""
    low = text.lower()
    for pref in strip_prefixes:
        if low.startswith(pref.lower()):
            text = text[len(pref):]
            break
    text = _CAMEL_BOUNDARY_RE.sub(" ", text).replace("_", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if not text or text.isdigit():
        return ""
    return text.title()


def _extract_sim_pronouns(sim_info, gender_str):
    raw_candidates = [getattr(sim_info, "packed_pronouns", None)]
    base = getattr(sim_info, "_base", None)
    if base is not None:
        raw_candidates.append(getattr(base, "packed_pronouns", None))

    for raw in raw_candidates:
        if not raw:
            continue
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            sep = ":" if ":" in text else ("/" if "/" in text else "")
            if not sep:
                continue
            parts = [p.strip().lower() for p in text.split(sep)]
            if len(parts) >= 2 and parts[0] and parts[1]:
                subj = parts[0]
                obj = parts[1]
                pdep = parts[2] if len(parts) >= 3 and parts[2] else obj
                pind = parts[3] if len(parts) >= 4 and parts[3] else pdep
                refl = parts[4] if len(parts) >= 5 and parts[4] else (obj + "self")
                return {
                    "subjective": subj,
                    "objective": obj,
                    "possessive_dependent": pdep,
                    "possessive_independent": pind,
                    "reflexive": refl,
                    "label": "{}/{}".format(subj, obj),
                    "custom": True,
                }
        else:
            p_list = getattr(raw, "pronouns", None)
            if p_list is not None:
                parsed = {}
                try:
                    for item in list(p_list):
                        case_val = getattr(item, "case", 0)
                        try:
                            case_int = int(case_val)
                        except (TypeError, ValueError):
                            case_int = 0
                        key = _PRONOUN_CASE_MAP.get(case_int)
                        pval = str(getattr(item, "pronoun", "") or "").strip().lower()
                        if key and pval:
                            parsed[key] = pval
                except Exception:
                    parsed = {}
                if parsed.get("subjective") and parsed.get("objective"):
                    subj = parsed["subjective"]
                    obj = parsed["objective"]
                    pdep = parsed.get("possessive_dependent") or obj
                    pind = parsed.get("possessive_independent") or pdep
                    refl = parsed.get("reflexive") or (obj + "self")
                    return {
                        "subjective": subj,
                        "objective": obj,
                        "possessive_dependent": pdep,
                        "possessive_independent": pind,
                        "reflexive": refl,
                        "label": "{}/{}".format(subj, obj),
                        "custom": True,
                    }

    g_up = str(gender_str or "").strip().upper()
    if g_up == "MALE":
        return {
            "subjective": "he",
            "objective": "him",
            "possessive_dependent": "his",
            "possessive_independent": "his",
            "reflexive": "himself",
            "label": "he/him",
            "custom": False,
        }
    if g_up == "FEMALE":
        return {
            "subjective": "she",
            "objective": "her",
            "possessive_dependent": "her",
            "possessive_independent": "hers",
            "reflexive": "herself",
            "label": "she/her",
            "custom": False,
        }
    return {
        "subjective": "they",
        "objective": "them",
        "possessive_dependent": "their",
        "possessive_independent": "theirs",
        "reflexive": "themselves",
        "label": "they/them",
        "custom": False,
    }


def _sim_traits_and_names(sim_info):
    trait_ids = []
    trait_names = []
    try:
        tracker = getattr(sim_info, "trait_tracker", None)
        raw_traits = list(getattr(tracker, "personality_traits", ()) or ()) if tracker is not None else []
        for t in raw_traits[:8]:
            tid = int(getattr(t, "guid64", 0) or 0)
            if tid:
                trait_ids.append(tid)
            tname = _humanize_tuning_name(
                _safe_name(t),
                strip_prefixes=("trait_cas_", "trait_"),
            )
            if tname and tname not in trait_names:
                trait_names.append(tname)
    except Exception:
        pass
    return trait_ids, trait_names


def _sim_career_name(sim_info):
    try:
        tracker = getattr(sim_info, "career_tracker", None)
        if tracker is None:
            return ""
        careers = None
        if hasattr(tracker, "get_all_careers"):
            try:
                careers = tracker.get_all_careers()
            except Exception:
                careers = None
        if careers is None:
            careers = getattr(tracker, "careers", None)
        items = list(careers.values()) if isinstance(careers, dict) else list(careers or ())
        for career in items:
            raw = _safe_name(career)
            cleaned = _humanize_tuning_name(
                raw,
                strip_prefixes=("career_adult_", "career_teen_", "career_child_", "career_parttime_", "career_"),
            )
            if cleaned and "career" not in cleaned.lower():
                return cleaned
            raw_cls = _safe_name(type(career))
            cleaned_cls = _humanize_tuning_name(
                raw_cls,
                strip_prefixes=("career_adult_", "career_teen_", "career_child_", "career_parttime_", "career_"),
            )
            if cleaned_cls and cleaned_cls.lower() not in ("type", "object", "career", "simple namespace", "simplenamespace"):
                return cleaned_cls
    except Exception:
        pass
    return ""


def _sim_aspiration_name(sim_info):
    try:
        asp = getattr(sim_info, "primary_aspiration", None)
        if asp is None:
            return ""
        raw = _safe_name(asp)
        return _humanize_tuning_name(
            raw,
            strip_prefixes=("aspiration_", "track_", "asp_"),
        )
    except Exception:
        pass
    return ""


def _sim_occult_name(sim_info):
    try:
        tracker = getattr(sim_info, "occult_tracker", None)
        # Prefer sim_info.occult_types bitmask / tracker.has_occult_type so occult Sims
        # in human form (current_occult_types == HUMAN) are still recognized.
        raw_mask = getattr(sim_info, "occult_types", None)
        if raw_mask is None and tracker is not None:
            raw_mask = getattr(tracker, "occult_types", None)
        if raw_mask is None and tracker is not None and hasattr(tracker, "get_current_occult_types"):
            try:
                raw_mask = tracker.get_current_occult_types()
            except Exception:
                raw_mask = None
        if raw_mask is None:
            return ""
        try:
            from sims.occult.occult_enums import OccultType
            has_fn = getattr(tracker, "has_occult_type", None) if tracker is not None else None
            for ot_name in ("VAMPIRE", "WITCH", "WEREWOLF", "MERMAID", "ALIEN", "FAIRY"):
                ot = getattr(OccultType, ot_name, None)
                if ot is None:
                    continue
                if callable(has_fn):
                    try:
                        if has_fn(ot):
                            return _humanize_tuning_name(ot_name, strip_prefixes=("occulttype.", "occult_"))
                    except Exception:
                        pass
                try:
                    if int(raw_mask) & int(ot):
                        return _humanize_tuning_name(ot_name, strip_prefixes=("occulttype.", "occult_"))
                except (TypeError, ValueError):
                    pass
        except Exception:
            pass
        if isinstance(raw_mask, (set, list, tuple)):
            iterable = list(raw_mask)
        else:
            iterable = [raw_mask]
        for ot in iterable:
            if ot is None:
                continue
            name = getattr(ot, "name", None)
            if name:
                nstr = str(name).strip().upper()
                if nstr and nstr not in ("HUMAN", "NONE", "UNKNOWN"):
                    return _humanize_tuning_name(nstr, strip_prefixes=("occulttype.", "occult_"))
            else:
                if isinstance(ot, int) and ot in (0, 1):
                    continue
                cleaned = _humanize_tuning_name(str(ot), strip_prefixes=("occulttype.", "occult_"))
                if cleaned and cleaned.upper() not in ("HUMAN", "NONE", "UNKNOWN"):
                    return cleaned
    except Exception:
        pass
    return ""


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
        "world": "",
        "region": "",
        "sim_time_hhmm": hhmm,
        "time_of_day": period,
        "weather": "Clear",
    }
    try:
        import services
        zone = services.current_zone()
        if zone is not None:
            zid = int(getattr(zone, "id", 0) or 0)
            info["zone_id"] = zid
            lot = getattr(zone, "lot", None)
            if lot is not None:
                lname = getattr(lot, "get_lot_name", lambda: None)()
                if lname:
                    info["name"] = str(lname)
            if zid:
                try:
                    persistence = services.get_persistence_service()
                    if persistence is not None and hasattr(persistence, "get_neighborhood_proto_buf_from_zone_id"):
                        nh_proto = persistence.get_neighborhood_proto_buf_from_zone_id(zid)
                        if nh_proto is not None:
                            nh_name = str(getattr(nh_proto, "name", "") or "").strip()
                            if nh_name:
                                info["world"] = nh_name
                except Exception:
                    pass
                try:
                    from world.region import get_region_instance_from_zone_id
                    region_inst = get_region_instance_from_zone_id(zid)
                    if region_inst is not None:
                        rname = _safe_name(region_inst, "")
                        if rname:
                            info["region"] = rname
                except Exception:
                    pass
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


def get_world_map(params=None):
    """Serialize playable worlds/neighborhoods and named lots from the active save."""
    del params
    current_lot = _get_lot_info()
    worlds_out = []
    try:
        import services
        persistence = services.get_persistence_service()
        if persistence is None or not hasattr(persistence, "get_save_game_data_proto"):
            return {"ok": True, "current_lot": current_lot, "worlds": worlds_out}
        save_proto = persistence.get_save_game_data_proto()
        if save_proto is None:
            return {"ok": True, "current_lot": current_lot, "worlds": worlds_out}

        region_map = {}
        try:
            from world.region import Region
            raw_map = getattr(Region, "REGION_DESCRIPTION_TUNING_MAP", None)
            if isinstance(raw_map, dict):
                region_map = raw_map
        except Exception:
            region_map = {}

        get_region_from_zone = None
        try:
            from world.region import get_region_instance_from_zone_id
            get_region_from_zone = get_region_instance_from_zone_id
        except Exception:
            get_region_from_zone = None

        zones_by_nh = {}
        for zproto in list(getattr(save_proto, "zones", None) or ()):
            nid = int(getattr(zproto, "neighborhood_id", 0) or 0)
            zid = int(getattr(zproto, "zone_id", 0) or 0)
            zname = str(getattr(zproto, "name", "") or "").strip()
            zdesc = str(getattr(zproto, "description", "") or "").strip()
            lot_desc_id = int(getattr(zproto, "lot_description_id", 0) or 0)
            if not nid or not zid:
                continue
            bucket = zones_by_nh.get(nid)
            if bucket is None:
                bucket = []
                zones_by_nh[nid] = bucket
            bucket.append({
                "zone_id": zid,
                "name": zname,
                "description": zdesc,
                "lot_description_id": lot_desc_id,
            })

        for nh in list(getattr(save_proto, "neighborhoods", None) or ()):
            nid = int(getattr(nh, "neighborhood_id", 0) or 0)
            nh_name = str(getattr(nh, "name", "") or "").strip()
            nh_desc = str(getattr(nh, "description", "") or "").strip()
            region_id = int(getattr(nh, "region_id", 0) or 0)
            region_tuning = ""
            if region_id and region_id in region_map:
                region_tuning = _safe_name(region_map.get(region_id), "")
            raw_lots = zones_by_nh.get(nid) or []
            if not region_tuning and get_region_from_zone is not None:
                for litem in raw_lots:
                    try:
                        rinst = get_region_from_zone(litem["zone_id"])
                        if rinst is not None:
                            region_tuning = _safe_name(rinst, "")
                            if region_tuning:
                                break
                    except Exception:
                        pass
            lots_out = []
            seen_lots = set()
            for litem in raw_lots:
                lname = litem["name"]
                if not lname:
                    continue
                lkey = lname.lower()
                if lkey in seen_lots:
                    continue
                seen_lots.add(lkey)
                lots_out.append({
                    "zone_id": litem["zone_id"],
                    "name": lname,
                    "description": litem["description"],
                })
                if len(lots_out) >= 20:
                    break
            if not nh_name and not region_tuning:
                continue
            worlds_out.append({
                "neighborhood_id": nid,
                "name": nh_name,
                "description": nh_desc,
                "region_id": region_id,
                "region_tuning": region_tuning,
                "lots": lots_out,
            })
            if len(worlds_out) >= 40:
                break
    except Exception:
        pass
    return {
        "ok": True,
        "current_lot": current_lot,
        "worlds": worlds_out,
    }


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


_VISIBLE_BODY_TYPE_NAMES = {
    1: "hat",
    2: "hair",
    5: "full_body",
    6: "top",
    7: "bottom",
    8: "shoes",
    10: "earrings",
    11: "glasses",
    12: "necklace",
    13: "gloves",
    14: "wrist_left",
    15: "wrist_right",
    28: "facial_hair",
    29: "lipstick",
    30: "eyeshadow",
    31: "eyeliner",
    32: "blush",
    34: "eyebrows",
    35: "eyes",
    36: "socks",
}


def _extract_outfit_part_names(parts_by_slot):
    """Best-effort engine debug names for visible CASP IDs (Python 3.7 safe)."""
    if not parts_by_slot:
        return {}
    get_name_fn = None
    try:
        from sims.outfits.outfit_utils import get_cas_part_name
        get_name_fn = get_cas_part_name
    except Exception:
        get_name_fn = None
    fallback_fns = None
    if get_name_fn is None:
        try:
            from sims4.hash_util import KEYNAMEMAPTYPE_OBJECTINSTANCES
            from sims4.resources import Types, get_debug_name, get_resource_key
            fallback_fns = (get_debug_name, get_resource_key, Types.CASPART, KEYNAMEMAPTYPE_OBJECTINSTANCES)
        except Exception:
            return {}
    names = {}
    for slot, raw_pid in parts_by_slot.items():
        try:
            pid = int(raw_pid or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        raw_name = ""
        try:
            if get_name_fn is not None:
                raw_name = str(get_name_fn(pid) or "").strip()
            elif fallback_fns is not None:
                get_dbg, get_rk, cas_type, tbl = fallback_fns
                raw_name = str(get_dbg(get_rk(pid, cas_type), table_type=tbl) or "").strip()
        except Exception:
            raw_name = ""
        if not raw_name:
            continue
        low = raw_name.lower()
        if raw_name.isdigit() or low.startswith("0x") or low == "unknown":
            continue
        names[str(slot)] = raw_name
    return names


def _extract_current_outfit_parts(sim_info, outfit_cat_val=None, outfit_idx=0, outfit_cat_name=""):
    """Extract visible CAS part IDs for a Sim's currently worn outfit (Python 3.7 safe)."""
    if sim_info is None:
        return {}
    cat_upper = str(outfit_cat_name or getattr(outfit_cat_val, "name", "") or "").strip().upper()
    # Path 1: direct sim_info.get_outfit(cat, idx)
    get_outfit_fn = getattr(sim_info, "get_outfit", None)
    if callable(get_outfit_fn) and outfit_cat_val is not None:
        try:
            outfit_data = get_outfit_fn(outfit_cat_val, int(outfit_idx or 0))
            if outfit_data is not None:
                part_ids = list(getattr(outfit_data, "part_ids", None) or ())
                body_types = list(getattr(outfit_data, "body_types", None) or ())
                if part_ids and not body_types:
                    try:
                        from cas.cas import get_caspart_bodytype
                        resolved_bts = []
                        for pid in part_ids:
                            try:
                                resolved_bts.append(int(get_caspart_bodytype(int(pid))))
                            except Exception:
                                resolved_bts.append(-1)
                        body_types = resolved_bts
                    except Exception:
                        body_types = []
                if part_ids and body_types:
                    parts = {}
                    for pid, bt in zip(part_ids, body_types):
                        try:
                            bt_int = int(bt)
                            pid_int = int(pid)
                        except (TypeError, ValueError):
                            continue
                        sname = _VISIBLE_BODY_TYPE_NAMES.get(bt_int)
                        if sname is not None and pid_int:
                            parts[sname] = pid_int
                    if parts:
                        return parts
        except Exception:
            pass

    # Path 2: fallback to parsing sim_info._base.outfits (or save_outfits()) protobuf
    try:
        base = getattr(sim_info, "_base", None)
        raw_outfits = getattr(base, "outfits", None) if base is not None else None
        if not raw_outfits and hasattr(sim_info, "save_outfits"):
            saved_msg = sim_info.save_outfits()
            if saved_msg is not None and hasattr(saved_msg, "SerializeToString"):
                raw_outfits = saved_msg.SerializeToString()
        if not raw_outfits:
            return {}
        from protocolbuffers import Outfits_pb2

        outfits_msg = Outfits_pb2.OutfitList()
        outfits_msg.ParseFromString(raw_outfits)
        all_outfits = list(outfits_msg.outfits)
        if not all_outfits:
            return {}

        target_outfit = None
        if outfit_cat_val is not None:
            try:
                target_cat_int = int(outfit_cat_val)
                matches = [o for o in all_outfits if int(getattr(o, "category", -1)) == target_cat_int]
                if matches:
                    idx_i = int(outfit_idx or 0)
                    target_outfit = matches[idx_i] if 0 <= idx_i < len(matches) else matches[0]
            except Exception:
                target_outfit = None
        if target_outfit is None:
            if outfit_cat_val is not None and cat_upper and cat_upper != "EVERYDAY":
                return {}
            target_outfit = all_outfits[0]

        parts = {}
        part_ids = list(target_outfit.parts.ids)
        body_types = list(target_outfit.body_types_list.body_types)
        for pid, bt in zip(part_ids, body_types):
            try:
                bt_int = int(bt)
                pid_int = int(pid)
            except (TypeError, ValueError):
                continue
            sname = _VISIBLE_BODY_TYPE_NAMES.get(bt_int)
            if sname is not None and pid_int:
                parts[sname] = pid_int
        return parts
    except Exception:
        return {}


def _serialize_sim(sim_info, actor_info=None, autonomy_lock=None, adapters=None, active_sim_id=0):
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
    outfit_cat_val = None
    outfit_idx = 0
    try:
        outfit_cat_val, outfit_idx = sim_info.get_current_outfit()
        outfit_cat = str(getattr(outfit_cat_val, "name", outfit_cat_val))
    except Exception:
        pass
    current_outfit_parts = _extract_current_outfit_parts(
        sim_info, outfit_cat_val, outfit_idx, outfit_cat_name=outfit_cat
    )
    current_outfit_part_names = _extract_outfit_part_names(current_outfit_parts)

    traits, trait_names = _sim_traits_and_names(sim_info)

    target_id_for_rel = int(getattr(actor_info, "sim_id", 0) or 0) if actor_info is not None and int(getattr(actor_info, "sim_id", 0) or 0) != sim_id else 0
    friendship, romance, bits, has_met = _sim_rel_summary(sim_info, target_id_for_rel)

    age_val = getattr(sim_info, "age", "YOUNGADULT")
    gender_val = getattr(sim_info, "gender", "FEMALE")
    gender_str = str(getattr(gender_val, "name", gender_val))
    entry = {
        "sim_id": sim_id,
        "name": _safe_name(sim_info, "Sim {}".format(sim_id)),
        "age": str(getattr(age_val, "name", age_val)),
        "gender": gender_str,
        "pronouns": _extract_sim_pronouns(sim_info, gender_str),
        "mood": mood_name,
        "mood_intensity": mood_intensity,
        "posture": posture,
        "carry_target": carry_target,
        "outfit_category": outfit_cat,
        "current_outfit_parts": current_outfit_parts,
        "motives": _sim_motives(sim_info),
        "active_buffs": _sim_buffs(sim_info),
        "traits": traits,
        "trait_names": trait_names,
        "career": _sim_career_name(sim_info),
        "aspiration": _sim_aspiration_name(sim_info),
        "occult": _sim_occult_name(sim_info),
        "is_active": bool(active_sim_id and sim_id == active_sim_id),
        "friendship": round(friendship, 1),
        "romance": round(romance, 1),
        "has_met": has_met,
        "relbits": bits,
        "running_interactions": running[:6],
        "in_social_group_with": social_peers,
        "autonomy_held": bool(autonomy_lock.is_locked(sim_id)) if autonomy_lock is not None else False,
        "instanced": bool(sim is not None),
    }
    if current_outfit_part_names:
        entry["current_outfit_part_names"] = current_outfit_part_names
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
    active_sid = 0
    try:
        import services
        sim_mgr = services.sim_info_manager()
        active_info = services.active_sim_info()
        active_sid = int(getattr(active_info, "sim_id", 0) or 0) if active_info is not None else 0
        if actor_sim_id:
            actor_info = sim_mgr.get(int(actor_sim_id))
        if actor_info is None:
            actor_info = active_info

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
                    sims_out.append(_serialize_sim(sinfo, actor_info, autonomy_lock, adapters, active_sim_id=active_sid))

        if actor_info is not None:
            actor_sim = actor_info.get_sim_instance()
            if int(actor_info.sim_id) not in seen_ids:
                seen_ids.add(int(actor_info.sim_id))
                sims_out.insert(0, _serialize_sim(actor_info, actor_info, autonomy_lock, adapters, active_sim_id=active_sid))

        if active_info is not None and active_sid and active_sid not in seen_ids:
            seen_ids.add(active_sid)
            active_serialized = _serialize_sim(active_info, actor_info, autonomy_lock, adapters, active_sim_id=active_sid)
            if actor_info is active_info:
                sims_out.insert(0, active_serialized)
            else:
                sims_out.append(active_serialized)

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
                sims_out.append(_serialize_sim(sinfo.sim_info, actor_info, autonomy_lock, adapters, active_sim_id=active_sid))
    except Exception:
        pass

    return {
        "active_sim_id": active_sid,
        "lot": _get_lot_info(),
        "sims": sims_out,
        "nearby_objects": _nearby_objects(actor_sim, radius=radius),
        "adapters": adapters.available_names() if adapters is not None else [],
        "adapter_capabilities": adapters.describe_all() if adapters is not None else {},
        "ui_mode": ui_mode,
    }
