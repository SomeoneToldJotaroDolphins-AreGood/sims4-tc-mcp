# -*- coding: utf-8 -*-
"""Live relationship, buff, trait, outfit, appearance, and CAS Sim creation mutators."""

import base64

from .config import log_info, log_warn
from .context import BIT_HAS_MET, TRACK_FRIENDSHIP, TRACK_ROMANCE
from .executor import _ensure_has_met, _ensure_visit_situation

SAFE_TRAIT_TYPES = set((
    "PERSONALITY",
    "GAMEPLAY",
    "GAMEPLAY_GENERIC",
    "REWARD",
    "CHILD_REWARD",
    "LIKE",
    "DISLIKE",
    "LIFESTYLE",
    "FEAR",
))

_MOOD_ALIASES = {
    "romantic": "flirty",
    "seductive": "flirty",
    "passionate": "flirty",
    "affectionate": "flirty",
    "cheerful": "happy",
    "glad": "happy",
    "warm": "happy",
    "pleased": "happy",
    "funny": "playful",
    "amused": "playful",
    "silly": "playful",
    "goofy": "playful",
    "awkward": "embarrassed",
    "shy": "embarrassed",
    "blushing": "embarrassed",
    "embarrassing": "embarrassed",
    "mad": "angry",
    "furious": "angry",
    "annoyed": "angry",
    "irritated": "angry",
    "upset": "sad",
    "melancholy": "sad",
    "heartbroken": "sad",
    "gloomy": "sad",
    "stressed": "tense",
    "anxious": "tense",
    "nervous": "tense",
    "uncomfortable": "tense",
    "proud": "confident",
    "bold": "confident",
    "self_assured": "confident",
    "creative": "inspired",
    "energetic": "energized",
    "excited": "energized",
    "concentrated": "focused",
    "confused": "dazed",
}

_PREFERRED_MOOD_BUFF_NAMES = {
    "flirty": (
        "e_buff_flirty",
        "buff_emotion_flirty_high",
        "buff_emotion_flirty",
        "buff_flirtyhigh",
        "buffs_coresocialbuffs_hotnheavy",
        "buff_coresocial_flirty",
    ),
    "happy": (
        "e_buff_happy",
        "buff_emotion_happy_high",
        "buff_emotion_happy",
        "buff_coresocial_happy",
        "buffs_coresocialbuffs_flattered",
    ),
    "playful": (
        "e_buff_playful",
        "buff_emotion_playful_high",
        "buff_emotion_playful",
        "buff_coresocial_playful",
    ),
    "confident": (
        "e_buff_confident",
        "buff_emotion_confident_high",
        "buff_emotion_confident",
    ),
    "embarrassed": (
        "e_buff_embarrassed",
        "buff_emotion_embarrassed_high",
        "buff_emotion_embarrassed",
        "buff_coresocial_embarrassing",
    ),
    "angry": (
        "e_buff_angry",
        "buff_emotion_angry_high",
        "buff_emotion_angry",
        "buff_coresocial_angry",
    ),
    "sad": (
        "e_buff_sad",
        "buff_emotion_sad_high",
        "buff_emotion_sad",
    ),
    "tense": (
        "e_buff_tense",
        "buff_emotion_tense_high",
        "buff_emotion_tense",
    ),
    "bored": (
        "e_buff_bored",
        "buff_emotion_bored_high",
        "buff_emotion_bored",
        "buff_coresocial_bored",
    ),
    "inspired": (
        "e_buff_inspired",
        "buff_emotion_inspired_high",
        "buff_emotion_inspired",
    ),
    "focused": (
        "e_buff_focused",
        "buff_emotion_focused_high",
        "buff_emotion_focused",
    ),
    "energized": (
        "e_buff_energized",
        "buff_emotion_energized_high",
        "buff_emotion_energized",
    ),
    "dazed": (
        "e_buff_dazed",
        "buff_emotion_dazed_high",
        "buff_emotion_dazed",
    ),
}

_EXCLUDED_MOOD_BUFF_TOKENS = (
    "trait_",
    "career",
    "toddler",
    "infant",
    "child",
    "pet_",
    "dog_",
    "cat_",
    "horse_",
    "ghost",
    "vampire",
    "werewolf",
    "pregnant",
    "sick",
    "death",
    "grim",
    "lottrait",
    "weather",
    "holiday",
    "hidden",
    "moodbuff_hidden",
    "furious_confident",
    "wedding",
    "cheating",
)

_MOOD_BUFF_CACHE = {"mgr_id": None, "size": -1, "by_mood": {}}
_APPLIED_MOOD_BUFFS = {}  # sim_id -> [(mood_name, buff_type)]


def _normalize_mood_name(raw):
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    if text.startswith("mood_"):
        text = text[5:]
    text = text.replace("-", "_").replace(" ", "_")
    return _MOOD_ALIASES.get(text, text)


def _resolve_live_mood_buff(buff_mgr, mood_name):
    norm_mood = _normalize_mood_name(mood_name)
    if not norm_mood or buff_mgr is None:
        return None
    types_map = getattr(buff_mgr, "types", None)
    if not isinstance(types_map, dict):
        return None
    mgr_id = id(buff_mgr)
    size = len(types_map)
    if _MOOD_BUFF_CACHE["mgr_id"] != mgr_id or _MOOD_BUFF_CACHE["size"] != size:
        _MOOD_BUFF_CACHE["mgr_id"] = mgr_id
        _MOOD_BUFF_CACHE["size"] = size
        _MOOD_BUFF_CACHE["by_mood"] = {}
    cached_by_mood = _MOOD_BUFF_CACHE["by_mood"]
    if norm_mood in cached_by_mood:
        return cached_by_mood[norm_mood]

    buffs = [b for b in list(types_map.values()) if b is not None]
    preferred = _PREFERRED_MOOD_BUFF_NAMES.get(norm_mood, ())
    if preferred:
        by_lname = {}
        for b in buffs:
            bname = str(getattr(b, "__name__", "") or "").lower()
            if bname and bname not in by_lname:
                by_lname[bname] = b
        for pref_name in preferred:
            hit = by_lname.get(pref_name)
            if hit is not None:
                cached_by_mood[norm_mood] = hit
                return hit

    target_mood_exact = "mood_" + norm_mood
    target_mood_suffix = "_" + norm_mood
    best_buff = None
    best_score = -1
    for b in buffs:
        mood_type = getattr(b, "mood_type", None)
        if mood_type is None:
            continue
        mname = str(getattr(mood_type, "__name__", "") or "").lower()
        if mname != target_mood_exact and not mname.endswith(target_mood_suffix):
            continue
        if getattr(b, "visible", True) is False:
            continue
        bname = str(getattr(b, "__name__", "") or "")
        lname = bname.lower()
        if any(tok in lname for tok in _EXCLUDED_MOOD_BUFF_TOKENS):
            continue
        weight = int(getattr(b, "mood_weight", 0) or 0)
        if weight <= 0:
            continue
        if weight == 2:
            score = 30
        elif weight == 3:
            score = 25
        elif weight >= 4:
            score = 18
        else:
            score = 10
        if "e_buff_" in lname or "coresocial" in lname or "emotion" in lname:
            score += 15
        if getattr(b, "commodity", None) is not None:
            score += 6
        if best_buff is None or score > best_score:
            best_buff = b
            best_score = score

    cached_by_mood[norm_mood] = best_buff
    return best_buff


def _apply_buff_to_sim(sim_info, buff, duration_min=None):
    handle = None
    if hasattr(sim_info, "add_buff_from_op"):
        try:
            res = sim_info.add_buff_from_op(buff)
            if isinstance(res, int) and not isinstance(res, bool):
                handle = res
        except Exception:
            handle = None
    has_buff_fn = getattr(sim_info, "has_buff", None)
    if callable(has_buff_fn):
        if not has_buff_fn(buff):
            debug_add = getattr(sim_info, "debug_add_buff_by_type", None)
            if callable(debug_add):
                try:
                    debug_add(buff)
                except Exception:
                    pass
        if not has_buff_fn(buff):
            add_fn = getattr(sim_info, "add_buff", None)
            if callable(add_fn):
                try:
                    res_handle = add_fn(buff)
                    if isinstance(res_handle, int) and not isinstance(res_handle, bool):
                        handle = res_handle
                except Exception:
                    pass
    added_ok = bool(has_buff_fn(buff)) if callable(has_buff_fn) else True
    if duration_min and added_ok:
        _schedule_buff_removal(sim_info, handle, duration_min, buff=buff)
    return added_ok


def _schedule_buff_removal(owner_or_sim_id, buff_handle, minutes, buff=None):
    try:
        import weakref
        import alarms
        import clock
        import services

        sim_id = int(getattr(owner_or_sim_id, "sim_id", owner_or_sim_id) or 0)
        alarm_owner = owner_or_sim_id
        try:
            weakref.ref(alarm_owner)
        except TypeError:
            alarm_owner = services.current_zone()
        if alarm_owner is None:
            return

        valid_handle = (
            buff_handle
            if isinstance(buff_handle, int) and not isinstance(buff_handle, bool) and buff_handle > 0
            else None
        )
        if valid_handle is None and buff is None:
            return

        def _remove_cb(_handle):
            sinfo = services.sim_info_manager().get(sim_id)
            if sinfo is None:
                return
            if valid_handle is not None and hasattr(sinfo, "remove_buff"):
                sinfo.remove_buff(valid_handle)
            elif buff is not None and hasattr(sinfo, "remove_buff_by_type"):
                sinfo.remove_buff_by_type(buff)

        alarms.add_alarm(
            alarm_owner,
            clock.interval_in_sim_minutes(float(minutes)),
            _remove_cb,
        )
    except Exception:
        pass


def mutate_game_state(params, autonomy_lock=None):
    """Apply relationship deltas, bits, sentiments, loot, buffs, traits, or outfit switches."""
    import services
    from sims4.resources import Types

    sim_mgr = services.sim_info_manager()
    sim_id = int(params.get("sim_id") or 0)
    sim_info = sim_mgr.get(sim_id)
    if sim_info is None:
        return {"applied": False, "error": "unknown sim_id {}".format(sim_id)}

    target_sim_id = params.get("target_sim_id")
    target_info = sim_mgr.get(int(target_sim_id)) if target_sim_id else None
    applied = {
        "sim_id": sim_id,
        "relationships": {},
        "relationship_deltas": {},
        "buffs_added": [],
        "buffs_removed": [],
        "buffs_missing": [],
        "buff_names_added": [],
        "traits_added": [],
        "traits_removed": [],
        "skipped_traits": [],
        "loot_applied": [],
    }

    # 1. Relationship tracks + has_met + bits + sentiments
    rel_deltas = params.get("relationship_deltas") or {}
    adding_rel = bool(rel_deltas or params.get("add_rel_bits") or params.get("add_sentiments"))
    removing_rel = bool(params.get("remove_rel_bits"))
    if target_sim_id and (adding_rel or removing_rel):
        tid = int(target_sim_id)
        tracker = sim_info.relationship_tracker
        stat_mgr = services.get_instance_manager(Types.STATISTIC)
        bit_mgr = services.get_instance_manager(Types.RELATIONSHIP_BIT)

        if adding_rel:
            has_met_bit = bit_mgr.get(BIT_HAS_MET)
            if has_met_bit is not None and not tracker.has_bit(tid, has_met_bit):
                tracker.add_relationship_bit(tid, has_met_bit)

        for key, delta in rel_deltas.items():
            try:
                if str(key).lower() == "friendship":
                    track_id = TRACK_FRIENDSHIP
                elif str(key).lower() == "romance":
                    track_id = TRACK_ROMANCE
                else:
                    track_id = int(key)
                delta_f = float(delta)
            except (TypeError, ValueError):
                continue
            track = stat_mgr.get(track_id)
            if track is not None:
                tracker.add_relationship_score(tid, delta_f, track)
                applied["relationships"][str(key)] = round(float(tracker.get_relationship_score(tid, track) or 0.0), 1)
                applied["relationship_deltas"][str(key)] = round(delta_f, 1)

        for bid in params.get("add_rel_bits") or []:
            try:
                bit = bit_mgr.get(int(bid))
            except (TypeError, ValueError):
                continue
            if bit is not None:
                tracker.add_relationship_bit(tid, bit)
        for bid in params.get("remove_rel_bits") or []:
            try:
                bit = bit_mgr.get(int(bid))
            except (TypeError, ValueError):
                continue
            if bit is not None:
                tracker.remove_relationship_bit(tid, bit)

        for sent in params.get("add_sentiments") or []:
            if not isinstance(sent, dict):
                continue
            try:
                track_id = int(sent.get("track_id") or 0)
                val = float(sent.get("value") or 10.0)
            except (TypeError, ValueError, AttributeError):
                continue
            track = stat_mgr.get(track_id)
            if track is not None:
                tracker.add_relationship_score(tid, val, track)
                if sent.get("bidirectional") and target_info is not None:
                    target_info.relationship_tracker.add_relationship_score(sim_id, val, track)

    # 2. Vanilla/Mod LootActions
    loot_ids = params.get("apply_loot_ids") or []
    if loot_ids:
        from event_testing.resolver import DoubleSimResolver, SingleSimResolver
        action_mgr = services.get_instance_manager(Types.ACTION)
        resolver = DoubleSimResolver(sim_info, target_info) if target_info is not None else SingleSimResolver(sim_info)
        for lid in loot_ids:
            loot = action_mgr.get(int(lid))
            if loot is not None:
                loot.apply_to_resolver(resolver)
                applied["loot_applied"].append(int(lid))

    # 3. Mood resolution & Buffs (timed or session-managed)
    buff_mgr = services.get_instance_manager(Types.BUFF)
    duration_min = params.get("buff_duration_minutes")
    added_buff_ids = set()

    if params.get("mood"):
        mood_req = _normalize_mood_name(params.get("mood"))
        if mood_req:
            applied["mood_requested"] = mood_req
            prev_entries = _APPLIED_MOOD_BUFFS.get(sim_id) or []
            kept_entries = []
            for prev_mood, prev_buff in prev_entries:
                if prev_mood != mood_req and prev_buff is not None:
                    try:
                        if hasattr(sim_info, "remove_buff_by_type"):
                            sim_info.remove_buff_by_type(prev_buff)
                            prev_gid = int(getattr(prev_buff, "guid64", 0) or 0)
                            if prev_gid:
                                applied["buffs_removed"].append(prev_gid)
                    except Exception:
                        pass
                else:
                    kept_entries.append((prev_mood, prev_buff))
            live_mood_buff = _resolve_live_mood_buff(buff_mgr, mood_req)
            if live_mood_buff is not None:
                dur = duration_min if duration_min else (
                    120 if getattr(live_mood_buff, "commodity", None) is None else None
                )
                ok_mood = _apply_buff_to_sim(sim_info, live_mood_buff, duration_min=dur)
                if ok_mood:
                    mgid = int(getattr(live_mood_buff, "guid64", 0) or 0)
                    if mgid:
                        applied["buffs_added"].append(mgid)
                        added_buff_ids.add(mgid)
                    mname = str(getattr(live_mood_buff, "__name__", "") or mood_req)
                    applied["buff_names_added"].append(mname)
                    _APPLIED_MOOD_BUFFS[sim_id] = [(mood_req, live_mood_buff)]
                else:
                    _APPLIED_MOOD_BUFFS[sim_id] = kept_entries
            else:
                _APPLIED_MOOD_BUFFS[sim_id] = kept_entries

    for bid in params.get("add_buffs") or []:
        bid_int = int(bid)
        if bid_int in added_buff_ids:
            continue
        buff = buff_mgr.get(bid_int)
        if buff is None:
            applied["buffs_missing"].append(bid_int)
            continue
        ok_buff = _apply_buff_to_sim(sim_info, buff, duration_min=duration_min)
        if ok_buff:
            applied["buffs_added"].append(bid_int)
            added_buff_ids.add(bid_int)
            bname = str(getattr(buff, "__name__", "") or "")
            if bname:
                applied["buff_names_added"].append(bname)
    for bid in params.get("remove_buffs") or []:
        buff = buff_mgr.get(int(bid))
        if buff is not None:
            sim_info.remove_buff_by_type(buff)
            applied["buffs_removed"].append(int(bid))

    # 4. Safe Trait mutations (guard occult / gender / hidden lifecycle traits)
    trait_mgr = services.get_instance_manager(Types.TRAIT)
    force_traits = bool(params.get("force_traits", False))
    for tid in params.get("add_traits") or []:
        trait = trait_mgr.get(int(tid))
        if trait is None:
            continue
        tname = str(getattr(getattr(trait, "trait_type", ""), "name", "")).upper()
        if not force_traits and tname and tname not in SAFE_TRAIT_TYPES:
            log_warn("Refused unsafe trait mutation {} ({})".format(tid, tname))
            applied["skipped_traits"].append(int(tid))
            continue
        sim_info.add_trait(trait)
        applied["traits_added"].append(int(tid))
    for tid in params.get("remove_traits") or []:
        trait = trait_mgr.get(int(tid))
        if trait is not None:
            sim_info.remove_trait(trait)
            applied["traits_removed"].append(int(tid))

    # 5. Outfit switch
    if params.get("outfit_category"):
        try:
            cat, cat_name = _resolve_outfit_category_enum(params["outfit_category"])
            if cat is None:
                raise ValueError("unknown outfit category {}".format(params["outfit_category"]))
            _ensure_categories_exist(sim_info, [cat])
            sim_info.set_current_outfit((cat, 0))
            sim_info.resend_current_outfit()
            applied["outfit_category"] = getattr(cat, "name", cat_name)
        except Exception as exc:
            applied["outfit_error"] = str(exc)

    # 6. Per-Sim autonomy hold toggle
    if params.get("hold_autonomy") is not None and autonomy_lock is not None:
        if params["hold_autonomy"]:
            autonomy_lock.lock_sim(sim_id)
        else:
            autonomy_lock.unlock_sim(sim_id)
        applied["autonomy_held"] = bool(params["hold_autonomy"])

    if hasattr(sim_info, "get_mood"):
        try:
            cur_mood = sim_info.get_mood()
            if cur_mood is not None:
                applied["current_mood"] = str(getattr(cur_mood, "__name__", cur_mood))
        except Exception:
            pass

    applied["applied"] = True
    return applied


_OUTFIT_CATEGORY_NAMES = (
    "EVERYDAY",
    "FORMAL",
    "ATHLETIC",
    "SLEEP",
    "PARTY",
    "SWIMWEAR",
    "HOTWEATHER",
    "COLDWEATHER",
)

_SLOT_ALIASES = {
    "upper_body": "top",
    "lower_body": "bottom",
    "eyecolor": "eyes",
    "lips_tick": "lipstick",
    "makeup": "lipstick",
    "brows": "eyebrows",
    "beard": "facial_hair",
    "fullbody": "full_body",
}


def _slot_name_to_body_type():
    from sims.outfits.outfit_enums import BodyType

    candidates = (
        ("hat", ("HAT",)),
        ("hair", ("HAIR",)),
        ("head", ("HEAD",)),
        ("teeth", ("TEETH",)),
        ("full_body", ("FULL_BODY",)),
        ("top", ("UPPER_BODY",)),
        ("bottom", ("LOWER_BODY",)),
        ("shoes", ("SHOES",)),
        ("earrings", ("EARRINGS",)),
        ("glasses", ("GLASSES",)),
        ("necklace", ("NECKLACE",)),
        ("gloves", ("GLOVES",)),
        ("wrist_left", ("WRIST_LEFT",)),
        ("wrist_right", ("WRIST_RIGHT",)),
        ("facial_hair", ("FACIAL_HAIR",)),
        ("lipstick", ("LIPS_TICK", "LIPSTICK")),
        ("eyeshadow", ("EYE_SHADOW", "EYESHADOW")),
        ("eyeliner", ("EYE_LINER", "EYELINER")),
        ("blush", ("BLUSH",)),
        ("facepaint", ("FACEPAINT",)),
        ("eyebrows", ("EYEBROWS",)),
        ("eyes", ("EYECOLOR",)),
        ("socks", ("SOCKS",)),
        ("tights", ("TIGHTS",)),
    )
    mapping = {}
    for slot_name, enum_names in candidates:
        for ename in enum_names:
            val = getattr(BodyType, ename, None)
            if val is not None:
                mapping[slot_name] = int(val)
                break
    return mapping


def _resolve_body_type_id(slot_name, slot_map):
    raw = str(slot_name or "").strip().lower().replace("-", "_").replace(" ", "_")
    norm = _SLOT_ALIASES.get(raw, raw)
    if norm in slot_map:
        return slot_map[norm], norm
    if norm.startswith("body_type_"):
        try:
            return int(norm[10:]), norm
        except ValueError:
            return None, norm
    return None, norm


def _parse_part_id(part_info):
    if part_info is None:
        return None
    if isinstance(part_info, dict):
        if part_info.get("remove"):
            return None
        val = part_info.get("id")
        if val is None:
            return None
        pid = int(val, 16) if isinstance(val, str) and val.strip().lower().startswith("0x") else int(val)
        return None if pid == 0 else pid
    if isinstance(part_info, str):
        text = part_info.strip().lower()
        if not text or text in ("none", "remove", "clear", "0"):
            return None
        return int(text, 16) if text.startswith("0x") else int(text)
    pid = int(part_info)
    return None if pid == 0 else pid


def _resolve_outfit_category_enum(name):
    from sims.outfits.outfit_enums import OutfitCategory

    norm = str(name or "EVERYDAY").strip().upper().replace("-", "").replace("_", "").replace(" ", "")
    for cat_name in _OUTFIT_CATEGORY_NAMES:
        if cat_name.replace("_", "") == norm:
            val = getattr(OutfitCategory, cat_name, None)
            if val is not None:
                return val, cat_name
    val = getattr(OutfitCategory, norm, None)
    if val is not None:
        return val, norm
    return None, norm


def _extract_outfits_by_category(raw_outfits):
    if not raw_outfits:
        return 0, {}, {}
    try:
        from protocolbuffers import Outfits_pb2
        from sims.outfits.outfit_enums import OutfitCategory

        outfits_msg = Outfits_pb2.OutfitList()
        outfits_msg.ParseFromString(raw_outfits)
        outfit_count = len(outfits_msg.outfits)
        inv_map = {}
        for sname, btype in _slot_name_to_body_type().items():
            inv_map[btype] = sname

        cat_int_to_name = {}
        for cname in _OUTFIT_CATEGORY_NAMES:
            cval = getattr(OutfitCategory, cname, None)
            if cval is not None:
                cat_int_to_name[int(cval)] = cname

        by_category = {}
        for outfit in outfits_msg.outfits:
            cname = cat_int_to_name.get(int(getattr(outfit, "category", 0)))
            if cname is None:
                continue
            if cname in by_category:
                continue
            slots = {}
            part_ids = list(outfit.parts.ids)
            body_types = list(outfit.body_types_list.body_types)
            for pid, bt in zip(part_ids, body_types):
                sname = inv_map.get(int(bt))
                if sname is not None and int(pid):
                    slots[sname] = int(pid)
            by_category[cname] = slots

        everyday_slots = {}
        if "EVERYDAY" in by_category:
            everyday_slots = dict(by_category["EVERYDAY"])
        elif by_category:
            first_key = next(iter(by_category))
            everyday_slots = dict(by_category[first_key])
        return outfit_count, everyday_slots, by_category
    except Exception:
        return 0, {}, {}


def _extract_everyday_cas_parts(raw_outfits):
    outfit_count, everyday_slots, _by_cat = _extract_outfits_by_category(raw_outfits)
    return outfit_count, everyday_slots


def _extract_facial_sliders(raw_face):
    if not raw_face:
        return None
    try:
        from protocolbuffers import PersistenceBlobs_pb2

        blob = PersistenceBlobs_pb2.BlobSimFacialCustomizationData()
        blob.ParseFromString(raw_face)
        sculpts = [int(s) for s in list(getattr(blob, "sculpts", ()))]
        face_mods = []
        for mod in list(getattr(blob, "face_modifiers", ())):
            key = int(getattr(mod, "key", 0))
            amt = float(getattr(mod, "amount", 0.0))
            face_mods.append({"key": key, "hex_key": "0x{:016X}".format(key), "amount": round(amt, 6)})
        body_mods = []
        for mod in list(getattr(blob, "body_modifiers", ())):
            key = int(getattr(mod, "key", 0))
            amt = float(getattr(mod, "amount", 0.0))
            body_mods.append({"key": key, "hex_key": "0x{:016X}".format(key), "amount": round(amt, 6)})
        return {
            "sculpts": sculpts,
            "face_modifiers": face_mods,
            "body_modifiers": body_mods,
        }
    except Exception:
        return None


def _parse_modifier_key(entry):
    raw_key = entry.get("key")
    if raw_key is None:
        raw_key = entry.get("hex_key")
    if raw_key is None:
        return None
    if isinstance(raw_key, str):
        text = raw_key.strip()
        return int(text, 16) if text.lower().startswith("0x") else int(text)
    return int(raw_key)


def _apply_modifier_list(target_list, patch_items, replace=False):
    existing = {}
    order = []
    if not replace:
        for mod in list(target_list):
            k = int(getattr(mod, "key", 0))
            existing[k] = float(getattr(mod, "amount", 0.0))
            if k not in order:
                order.append(k)
    for entry in patch_items or []:
        if not isinstance(entry, dict):
            continue
        k = _parse_modifier_key(entry)
        if k is None:
            continue
        if entry.get("amount") is None:
            existing.pop(k, None)
            continue
        if k not in existing:
            order.append(k)
        existing[k] = float(entry["amount"])
    del target_list[:]
    for k in order:
        if k not in existing:
            continue
        new_mod = target_list.add()
        new_mod.key = int(k)
        new_mod.amount = float(existing[k])


def _apply_facial_sliders(sim_info, sliders):
    from protocolbuffers import PersistenceBlobs_pb2

    blob = PersistenceBlobs_pb2.BlobSimFacialCustomizationData()
    raw_existing = getattr(sim_info, "facial_attributes", None)
    if raw_existing:
        blob.ParseFromString(raw_existing)

    replace = bool(sliders.get("replace", False))
    if "sculpts" in sliders and sliders["sculpts"] is not None:
        new_sculpts = []
        for s in sliders["sculpts"]:
            val = int(s, 16) if isinstance(s, str) and s.strip().lower().startswith("0x") else int(s)
            new_sculpts.append(val)
        del blob.sculpts[:]
        blob.sculpts.extend(new_sculpts)
    elif replace:
        del blob.sculpts[:]

    if "face_modifiers" in sliders or replace:
        _apply_modifier_list(blob.face_modifiers, sliders.get("face_modifiers") or [], replace=replace)
    if "body_modifiers" in sliders or replace:
        _apply_modifier_list(blob.body_modifiers, sliders.get("body_modifiers") or [], replace=replace)

    sim_info.facial_attributes = blob.SerializeToString()


def _encode_bytes_b64(raw):
    if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
        return base64.b64encode(bytes(raw)).decode("ascii")
    return ""


def _decode_bytes_b64(val):
    if not val:
        return None
    if isinstance(val, (bytes, bytearray)):
        return bytes(val)
    return base64.b64decode(str(val).encode("ascii"))


def _normalize_age_name(age_val):
    raw = str(getattr(age_val, "name", age_val or "YOUNGADULT")).upper()
    mapping = {
        "TODDLER": "toddler",
        "CHILD": "child",
        "TEEN": "teen",
        "YOUNGADULT": "young_adult",
        "ADULT": "adult",
        "ELDER": "elder",
    }
    return mapping.get(raw, "young_adult")


def capture_sim_appearance(params):
    """Capture a Sim's full visual appearance, outfits, sliders, skin, and voice."""
    import services

    sim_id = int(params.get("sim_id") or 0)
    sim_info = services.sim_info_manager().get(sim_id)
    if sim_info is None:
        return {"ok": False, "error": "unknown sim_id {}".format(sim_id)}

    appearance = {}
    physique = getattr(sim_info, "physique", None)
    if physique is not None:
        appearance["physique"] = str(physique)
    skin_tone = getattr(sim_info, "skin_tone", None)
    if skin_tone is not None:
        try:
            appearance["skin_tone"] = int(skin_tone)
        except Exception:
            pass
    skin_shift = getattr(sim_info, "skin_tone_val_shift", None)
    if skin_shift is not None:
        try:
            appearance["skin_tone_val_shift"] = float(skin_shift)
        except Exception:
            pass
    voice_pitch = getattr(sim_info, "voice_pitch", None)
    if voice_pitch is not None:
        try:
            appearance["voice_pitch"] = float(voice_pitch)
        except Exception:
            pass
    voice_actor = getattr(sim_info, "voice_actor", None)
    if voice_actor is not None:
        try:
            appearance["voice_actor"] = int(voice_actor)
        except Exception:
            pass
    voice_effect = getattr(sim_info, "voice_effect", None)
    if voice_effect is not None:
        try:
            appearance["voice_effect"] = int(voice_effect)
        except Exception:
            pass

    try:
        raw_face = getattr(sim_info, "facial_attributes", None)
        face_b64 = _encode_bytes_b64(raw_face)
        if face_b64:
            appearance["facial_attributes_b64"] = face_b64
    except Exception:
        pass

    raw_outfits = None
    try:
        base = getattr(sim_info, "_base", None)
        if base is not None:
            raw_outfits = getattr(base, "outfits", None)
        if not raw_outfits and hasattr(sim_info, "save_outfits"):
            saved_msg = sim_info.save_outfits()
            if saved_msg is not None and hasattr(saved_msg, "SerializeToString"):
                raw_outfits = saved_msg.SerializeToString()
        outfits_b64 = _encode_bytes_b64(raw_outfits)
        if outfits_b64:
            appearance["outfits_b64"] = outfits_b64
    except Exception:
        pass

    try:
        gen = getattr(sim_info, "genetic_data", None)
        raw_gen = None
        if isinstance(gen, (bytes, bytearray)):
            raw_gen = gen
        elif gen is not None and hasattr(gen, "SerializeToString"):
            raw_gen = gen.SerializeToString()
        gen_b64 = _encode_bytes_b64(raw_gen)
        if gen_b64:
            appearance["genetic_data_b64"] = gen_b64
    except Exception:
        pass

    outfit_count, slot_map, by_category = _extract_outfits_by_category(raw_outfits)
    appearance["cas_parts_by_slot"] = slot_map
    if by_category:
        appearance["outfits_by_category"] = by_category
    decoded_sliders = _extract_facial_sliders(getattr(sim_info, "facial_attributes", None))
    if decoded_sliders is not None:
        appearance["facial_sliders"] = decoded_sliders
    appearance["age"] = _normalize_age_name(getattr(sim_info, "age", "YOUNGADULT"))
    gender_raw = str(getattr(getattr(sim_info, "gender", None), "name", getattr(sim_info, "gender", "FEMALE"))).upper()
    appearance["gender"] = "male" if gender_raw == "MALE" else "female"

    full_name = "{} {}".format(
        str(getattr(sim_info, "first_name", "") or ""),
        str(getattr(sim_info, "last_name", "") or ""),
    ).strip()
    if not full_name:
        full_name = str(getattr(sim_info, "full_name", "") or "Sim {}".format(sim_id))

    return {
        "ok": True,
        "sim_id": int(sim_info.sim_id),
        "full_name": full_name,
        "outfit_count": outfit_count,
        "appearance": appearance,
    }


def _normalize_physique_string(raw_val):
    """Normalize a physique value to Sims 4's 6-float 'heavy,fit,lean,bony,0.0,0.0' format."""
    if raw_val is None:
        return None
    text = str(raw_val).strip()
    if not text:
        return None
    parts = [p.strip() for p in text.split(",")]
    if len(parts) == 2:
        try:
            fat = float(parts[0])
            muscle = float(parts[1])
        except (TypeError, ValueError):
            return text
        if fat > 1.0:
            fat = 1.0
        elif fat < -1.0:
            fat = -1.0
        if muscle > 1.0:
            muscle = 1.0
        elif muscle < -1.0:
            muscle = -1.0
        heavy = fat if fat > 0.0 else 0.0
        lean = -fat if fat < 0.0 else 0.0
        fit = muscle if muscle > 0.0 else 0.0
        bony = -muscle if muscle < 0.0 else 0.0
        return "{:.3f},{:.3f},{:.3f},{:.3f},0.0,0.0".format(heavy, fit, lean, bony)
    if len(parts) in (4, 6):
        nums = []
        for p in parts:
            try:
                v = float(p)
            except (TypeError, ValueError):
                return text
            if v > 1.0:
                v = 1.0
            elif v < 0.0:
                v = 0.0
            nums.append(v)
        while len(nums) < 6:
            nums.append(0.0)
        return "{:.3f},{:.3f},{:.3f},{:.3f},{:.1f},{:.1f}".format(
            nums[0], nums[1], nums[2], nums[3], nums[4], nums[5]
        )
    return text


def _apply_sim_appearance(sim_info, appearance):
    """Apply saved appearance dict (physique, face, skin, voice, genetics, outfits)."""
    applied = []
    warnings = []
    if not appearance or not isinstance(appearance, dict):
        return applied, warnings

    if appearance.get("physique"):
        try:
            norm_phys = _normalize_physique_string(appearance["physique"])
            if norm_phys:
                sim_info.physique = norm_phys
                applied.append("physique")
        except Exception as exc:
            warnings.append("physique: {}".format(exc))

    if appearance.get("skin_tone"):
        try:
            sim_info.skin_tone = int(appearance["skin_tone"])
            applied.append("skin_tone")
        except Exception as exc:
            warnings.append("skin_tone: {}".format(exc))

    if appearance.get("skin_tone_val_shift") is not None:
        try:
            sim_info.skin_tone_val_shift = float(appearance["skin_tone_val_shift"])
            applied.append("skin_tone_val_shift")
        except Exception as exc:
            warnings.append("skin_tone_val_shift: {}".format(exc))

    if appearance.get("facial_attributes_b64"):
        try:
            raw_face = _decode_bytes_b64(appearance["facial_attributes_b64"])
            if raw_face:
                sim_info.facial_attributes = raw_face
                applied.append("facial_attributes")
        except Exception as exc:
            warnings.append("facial_attributes: {}".format(exc))

    if isinstance(appearance.get("facial_sliders"), dict) and (
        appearance["facial_sliders"].get("sculpts") is not None
        or appearance["facial_sliders"].get("face_modifiers") is not None
        or appearance["facial_sliders"].get("body_modifiers") is not None
    ):
        try:
            _apply_facial_sliders(sim_info, appearance["facial_sliders"])
            if "facial_sliders" not in applied:
                applied.append("facial_sliders")
        except Exception as exc:
            warnings.append("facial_sliders: {}".format(exc))

    for field, caster in (("voice_pitch", float), ("voice_actor", int), ("voice_effect", int)):
        if field in appearance and appearance[field] is not None:
            try:
                setattr(sim_info, field, caster(appearance[field]))
                applied.append(field)
            except Exception as exc:
                warnings.append("{}: {}".format(field, exc))

    if appearance.get("genetic_data_b64"):
        try:
            raw_gen = _decode_bytes_b64(appearance["genetic_data_b64"])
            if raw_gen:
                gen = getattr(sim_info, "genetic_data", None)
                if gen is not None and hasattr(gen, "ParseFromString"):
                    gen.ParseFromString(raw_gen)
                    applied.append("genetic_data")
                elif gen is not None and hasattr(gen, "MergeFromString"):
                    if hasattr(gen, "Clear"):
                        gen.Clear()
                    gen.MergeFromString(raw_gen)
                    applied.append("genetic_data")
                else:
                    sim_info.genetic_data = raw_gen
                    applied.append("genetic_data")
                resend_gen = getattr(sim_info, "resend_genetic_data", None)
                if callable(resend_gen):
                    try:
                        resend_gen()
                    except Exception:
                        pass
        except Exception as exc:
            warnings.append("genetic_data: {}".format(exc))

    outfits_applied = False
    if appearance.get("outfits_b64"):
        try:
            raw_outfits = _decode_bytes_b64(appearance["outfits_b64"])
            base = getattr(sim_info, "_base", None)
            if raw_outfits and base is not None:
                base.outfits = raw_outfits
                applied.append("outfits")
                outfits_applied = True
        except Exception as exc:
            warnings.append("outfits: {}".format(exc))

    if applied:
        if hasattr(sim_info, "resend_physical_attributes"):
            try:
                sim_info.resend_physical_attributes()
            except Exception as exc:
                warnings.append("resend_physical_attributes: {}".format(exc))
        for method_name in (
            "resend_skin_tone",
            "resend_skin_tone_val_shift",
            "resend_facial_attributes",
            "resend_physique",
            "resend_outfits",
            "resend_current_outfit",
        ):
            fn = getattr(sim_info, method_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        if outfits_applied and hasattr(sim_info, "set_current_outfit"):
            try:
                from sims.outfits.outfit_enums import OutfitCategory
                sim_info.set_current_outfit((OutfitCategory.EVERYDAY, 0))
            except Exception:
                pass

    return applied, warnings


def apply_sim_appearance_rpc(params):
    """Apply saved appearance, facial sliders, and/or multi-outfit CAS part slots to an existing Sim."""
    import services

    sim_id = int(params.get("sim_id") or 0)
    sim_info = services.sim_info_manager().get(sim_id)
    if sim_info is None:
        return {"ok": False, "error": "unknown sim_id {}".format(sim_id)}

    appearance_in = dict(params.get("appearance") or {})
    if params.get("facial_sliders") and not appearance_in.get("facial_sliders"):
        appearance_in["facial_sliders"] = params["facial_sliders"]

    applied_fields, warnings = _apply_sim_appearance(sim_info, appearance_in)
    applied_slots = []
    applied_outfits = {}
    cas_parts = params.get("cas_parts_by_slot") or {}
    outfits_by_cat = params.get("outfits_by_category") or {}
    target_cat = params.get("outfit_category") or "EVERYDAY"
    clear_unlisted_acc = bool(params.get("clear_unlisted_accessories", False))

    if cas_parts:
        try:
            applied_slots = _apply_cas_parts(
                sim_info,
                cas_parts,
                outfit_category=target_cat,
                clear_unlisted_accessories=clear_unlisted_acc,
                warnings=warnings,
            )
        except Exception as exc:
            warnings.append("cas_parts: {}".format(exc))

    if outfits_by_cat:
        try:
            applied_outfits = _apply_outfits_by_category(
                sim_info,
                outfits_by_cat,
                clear_unlisted_accessories=clear_unlisted_acc,
                warnings=warnings,
            )
        except Exception as exc:
            warnings.append("outfits_by_category: {}".format(exc))

    switch_to = params.get("switch_to_outfit")
    if switch_to and hasattr(sim_info, "set_current_outfit"):
        try:
            cat_enum, _cat_name = _resolve_outfit_category_enum(switch_to)
            if cat_enum is not None:
                sim_info.set_current_outfit((cat_enum, 0))
                if hasattr(sim_info, "resend_current_outfit"):
                    sim_info.resend_current_outfit()
        except Exception as exc:
            warnings.append("switch_to_outfit: {}".format(exc))

    log_info(
        "apply_sim_appearance sim={} fields={} slots={} outfits={} warnings={}".format(
            int(sim_info.sim_id),
            applied_fields,
            applied_slots,
            list(applied_outfits.keys()) if isinstance(applied_outfits, dict) else [],
            warnings[:5],
        )
    )
    return {
        "ok": True,
        "sim_id": int(sim_info.sim_id),
        "applied_appearance": applied_fields,
        "applied_cas_slots": applied_slots,
        "applied_outfits": applied_outfits,
        "warnings": warnings,
    }


def open_sim_in_cas(params):
    """Open a Sim in native Create-a-Sim (with cas.fulleditmode enabled by default)."""
    import services
    import sims4.commands

    sim_id = int(params.get("sim_id") or 0)
    sim_info = services.sim_info_manager().get(sim_id)
    if sim_info is None:
        return {"ok": False, "error": "unknown sim_id {}".format(sim_id)}

    client_id = 0
    try:
        cm = services.client_manager()
        if cm is not None and hasattr(cm, "get_first_client"):
            client = cm.get_first_client()
            if client is not None:
                client_id = int(getattr(client, "id", 0) or 0)
    except Exception:
        client_id = 0

    full_edit = bool(params.get("full_edit", True))

    def _run_server_cmd(cmd_str):
        exec_fn = getattr(sims4.commands, "execute", None)
        if callable(exec_fn):
            exec_fn(cmd_str, client_id)
            return
        client_cheat = getattr(sims4.commands, "client_cheat", None)
        if callable(client_cheat):
            client_cheat(cmd_str, client_id)

    def _run_client_cmd(cmd_str):
        client_cheat = getattr(sims4.commands, "client_cheat", None)
        if callable(client_cheat):
            client_cheat(cmd_str, client_id)
            return
        exec_fn = getattr(sims4.commands, "execute", None)
        if callable(exec_fn):
            exec_fn(cmd_str, client_id)

    get_inst = getattr(sim_info, "get_sim_instance", None)
    sim_inst = get_inst() if callable(get_inst) else None
    hh_id = int(getattr(sim_info, "household_id", 0) or 0)
    if sim_inst is None and callable(get_inst) and hh_id > 0:
        dispatched_cmd = "sims.exit2caswithhouseholdid {} {}".format(int(sim_info.sim_id), hh_id)
        use_client = True
    else:
        dispatched_cmd = "sims.modify_in_cas_with_householdId {}".format(int(sim_info.sim_id))
        use_client = False

    try:
        if full_edit:
            _run_server_cmd("testingcheats on")
            _run_client_cmd("cas.fulleditmode")
        if use_client:
            _run_client_cmd(dispatched_cmd)
        else:
            _run_server_cmd(dispatched_cmd)
    except Exception as exc:
        log_warn("open_sim_in_cas failed sim={} cmd={} err={}".format(int(sim_info.sim_id), dispatched_cmd, exc))
        return {"ok": False, "error": str(exc)}

    log_info(
        "open_sim_in_cas sim={} hh={} instanced={} client_id={} cmd={}".format(
            int(sim_info.sim_id),
            hh_id,
            sim_inst is not None,
            client_id,
            dispatched_cmd,
        )
    )
    return {
        "ok": True,
        "sim_id": int(sim_info.sim_id),
        "full_edit": full_edit,
        "command": dispatched_cmd,
    }


_DEFAULT_COLOR_SHIFT = 4611686018427387904  # 1 << 62 (Outfits_pb2.PartData default)


def filter_valid_casparts(params):
    """Return {str(part_id): body_type} for CASP IDs valid in the running game client."""
    raw_ids = params.get("part_ids") or []
    try:
        from cas.cas import get_caspart_bodytype
    except Exception:
        return {"ok": True, "available": False, "checked": 0, "valid_count": 0, "valid_body_types": {}}
    if not callable(get_caspart_bodytype):
        return {"ok": True, "available": False, "checked": 0, "valid_count": 0, "valid_body_types": {}}

    checked = []
    seen = set()
    for raw_pid in raw_ids:
        if len(checked) >= 2000:
            break
        try:
            pid = int(raw_pid)
        except Exception:
            continue
        if pid <= 0 or pid in seen:
            continue
        seen.add(pid)
        checked.append(pid)

    valid_body_types = {}
    for pid in checked:
        try:
            bt = get_caspart_bodytype(pid)
            if bt is not None and int(bt) > 0:
                valid_body_types[str(pid)] = int(bt)
        except Exception:
            continue

    return {
        "ok": True,
        "available": True,
        "checked": len(checked),
        "valid_count": len(valid_body_types),
        "valid_body_types": valid_body_types,
    }


def _is_valid_live_caspart(part_id):
    """Verify a CASP ID exists in the live game client before equipping it."""
    try:
        from cas.cas import get_caspart_bodytype
    except Exception:
        return True
    if not callable(get_caspart_bodytype):
        return True
    try:
        bt = get_caspart_bodytype(int(part_id))
        if bt is None:
            return True
        return int(bt) > 0
    except Exception:
        return False


def _next_outfit_id(outfits_msg):
    """Return a unique non-zero outfit_id for Outfits_pb2.OutfitData (required field)."""
    try:
        import id_generator
        gen_fn = getattr(id_generator, "generate_object_id", None)
        if callable(gen_fn):
            oid = int(gen_fn())
            if oid > 0:
                return oid
    except Exception:
        pass
    max_id = 1000
    for outfit in outfits_msg.outfits:
        try:
            oid = int(getattr(outfit, "outfit_id", 0) or 0)
            if oid > max_id:
                max_id = oid
        except Exception:
            pass
    return max_id + 1


def _ensure_categories_exist(sim_info, cat_enums):
    """Let the C++ engine initialize missing outfit categories before protobuf edits."""
    has_fn = getattr(sim_info, "has_outfit", None)
    gen_fn = getattr(sim_info, "generate_outfit", None)
    if not (callable(has_fn) and callable(gen_fn)):
        return
    for cat_enum in cat_enums:
        if cat_enum is None:
            continue
        try:
            if not has_fn((cat_enum, 0)):
                gen_fn(cat_enum, 0)
        except Exception:
            pass


def _refresh_sim_visuals(sim_info, modified_cats=None):
    """Mark modified outfits dirty and push full visual updates to the client."""
    dirty_fn = getattr(sim_info, "set_outfit_dirty", None)
    modified_cat_ints = set()
    if modified_cats:
        for cat_enum in modified_cats:
            if cat_enum is None:
                continue
            try:
                modified_cat_ints.add(int(cat_enum))
            except Exception:
                pass
            if callable(dirty_fn):
                try:
                    dirty_fn(cat_enum)
                except Exception:
                    pass
    tracker = getattr(sim_info, "appearance_tracker", None)
    eval_fn = getattr(tracker, "evaluate_appearance_modifiers", None) if tracker is not None else None
    if callable(eval_fn):
        try:
            eval_fn()
        except Exception:
            pass
    resend_outfits = getattr(sim_info, "resend_outfits", None)
    if callable(resend_outfits):
        try:
            resend_outfits()
        except Exception:
            pass
    if modified_cat_ints:
        get_cur = getattr(sim_info, "get_current_outfit", None)
        set_cur = getattr(sim_info, "set_current_outfit", None)
        if callable(get_cur) and callable(set_cur):
            try:
                cur_outfit = get_cur()
                if cur_outfit and len(cur_outfit) >= 1 and int(cur_outfit[0]) in modified_cat_ints:
                    set_cur(cur_outfit)
            except Exception:
                pass
    for method_name in ("resend_current_outfit", "resend_physical_attributes"):
        fn = getattr(sim_info, method_name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def _apply_slots_to_outfit_msg(target_outfit, cas_parts_by_slot, slot_map, clear_unlisted_accessories=False, warnings=None):
    from sims.outfits.outfit_enums import BodyType

    applied_slots = []
    part_ids = list(target_outfit.parts.ids)
    body_types = list(target_outfit.body_types_list.body_types)

    shifts_msg = getattr(target_outfit, "part_shifts", None)
    shifts_field = getattr(shifts_msg, "color_shift", None) if shifts_msg is not None else None
    shifts_list = list(shifts_field) if shifts_field is not None else None

    obj_ids_msg = getattr(target_outfit, "object_ids", None)
    obj_ids_field = getattr(obj_ids_msg, "object_id", None) if obj_ids_msg is not None else None
    obj_ids_list = list(obj_ids_field) if obj_ids_field is not None else None

    layer_ids_msg = getattr(target_outfit, "layer_ids", None)
    layer_ids_field = getattr(layer_ids_msg, "layer_id", None) if layer_ids_msg is not None else None
    layer_ids_list = list(layer_ids_field) if layer_ids_field is not None else None

    pairs = []
    for idx, (pid, bt) in enumerate(zip(part_ids, body_types)):
        shift_val = (
            shifts_list[idx]
            if (shifts_list is not None and idx < len(shifts_list))
            else _DEFAULT_COLOR_SHIFT
        )
        obj_val = (
            obj_ids_list[idx]
            if (obj_ids_list is not None and idx < len(obj_ids_list))
            else 0
        )
        layer_val = (
            layer_ids_list[idx]
            if (layer_ids_list is not None and idx < len(layer_ids_list))
            else 0
        )
        pairs.append((pid, bt, shift_val, obj_val, layer_val))

    # Normalize keys first so aliases like upper_body/fullbody honor mutual exclusion
    normalized = []
    has_full_body = False
    has_top_or_bottom = False
    specified_btypes = set()
    for raw_slot, part_info in cas_parts_by_slot.items():
        btype, norm_name = _resolve_body_type_id(raw_slot, slot_map)
        if btype is None:
            continue
        specified_btypes.add(int(btype))
        pid = _parse_part_id(part_info)
        if pid is not None and not _is_valid_live_caspart(pid):
            if warnings is not None:
                warnings.append("invalid_casp {}: {}".format(norm_name, pid))
            continue
        normalized.append((norm_name, btype, pid))
        if norm_name == "full_body" and pid is not None:
            has_full_body = True
        elif norm_name in ("top", "bottom") and pid is not None:
            has_top_or_bottom = True

    if clear_unlisted_accessories:
        for acc_name, acc_bt in (
            ("hat", int(getattr(BodyType, "HAT", 1))),
            ("glasses", int(getattr(BodyType, "GLASSES", 11))),
        ):
            if acc_bt not in specified_btypes:
                normalized.append((acc_name, acc_bt, None))

    upper_bt = int(getattr(BodyType, "UPPER_BODY", 6))
    lower_bt = int(getattr(BodyType, "LOWER_BODY", 7))
    full_bt = int(getattr(BodyType, "FULL_BODY", 5))
    if has_full_body:
        pairs = [item for item in pairs if item[1] not in (upper_bt, lower_bt)]
        normalized = [item for item in normalized if item[1] not in (upper_bt, lower_bt)]
    elif has_top_or_bottom:
        pairs = [item for item in pairs if item[1] != full_bt]

    for norm_name, btype, pid in normalized:
        pairs = [item for item in pairs if item[1] != btype]
        if pid is not None:
            pairs.append((pid, btype, _DEFAULT_COLOR_SHIFT, 0, 0))
            applied_slots.append(norm_name)
        else:
            applied_slots.append("-{}".format(norm_name))

    del target_outfit.parts.ids[:]
    del target_outfit.body_types_list.body_types[:]
    if shifts_field is not None:
        del shifts_field[:]
    if obj_ids_field is not None:
        del obj_ids_field[:]
    if layer_ids_field is not None:
        del layer_ids_field[:]

    for pid, btype, shift_val, obj_val, layer_val in pairs:
        target_outfit.parts.ids.append(pid)
        target_outfit.body_types_list.body_types.append(btype)
        if shifts_field is not None:
            shifts_field.append(shift_val)
        if obj_ids_field is not None:
            obj_ids_field.append(obj_val)
        if layer_ids_field is not None:
            layer_ids_field.append(layer_val)

    return applied_slots


def _find_or_create_outfit(outfits_msg, cat_enum):
    from sims.outfits.outfit_enums import OutfitCategory

    target_int = int(cat_enum)
    everyday_outfit = None
    everyday_int = int(getattr(OutfitCategory, "EVERYDAY", 0))
    for outfit in outfits_msg.outfits:
        ocat = int(getattr(outfit, "category", -1))
        if ocat == target_int:
            return outfit
        if ocat == everyday_int and everyday_outfit is None:
            everyday_outfit = outfit

    add_fn = getattr(outfits_msg.outfits, "add", None)
    if callable(add_fn):
        new_oid = _next_outfit_id(outfits_msg)
        new_outfit = add_fn()
        new_outfit.outfit_id = int(new_oid)
        new_outfit.category = target_int
        if everyday_outfit is not None:
            ev_ids = list(everyday_outfit.parts.ids)
            ev_bts = list(everyday_outfit.body_types_list.body_types)
            for pid, bt in zip(ev_ids, ev_bts):
                new_outfit.parts.ids.append(pid)
                new_outfit.body_types_list.body_types.append(bt)

            ev_shifts = getattr(getattr(everyday_outfit, "part_shifts", None), "color_shift", None)
            nw_shifts = getattr(getattr(new_outfit, "part_shifts", None), "color_shift", None)
            if ev_shifts is not None and nw_shifts is not None:
                for idx in range(len(ev_ids)):
                    nw_shifts.append(ev_shifts[idx] if idx < len(ev_shifts) else _DEFAULT_COLOR_SHIFT)

            ev_objs = getattr(getattr(everyday_outfit, "object_ids", None), "object_id", None)
            nw_objs = getattr(getattr(new_outfit, "object_ids", None), "object_id", None)
            if ev_objs is not None and nw_objs is not None:
                for idx in range(len(ev_ids)):
                    nw_objs.append(ev_objs[idx] if idx < len(ev_objs) else 0)

            ev_layers = getattr(getattr(everyday_outfit, "layer_ids", None), "layer_id", None)
            nw_layers = getattr(getattr(new_outfit, "layer_ids", None), "layer_id", None)
            if ev_layers is not None and nw_layers is not None:
                for idx in range(len(ev_ids)):
                    nw_layers.append(ev_layers[idx] if idx < len(ev_layers) else 0)
        return new_outfit

    if everyday_outfit is not None:
        return everyday_outfit
    if outfits_msg.outfits:
        return outfits_msg.outfits[0]
    return None


def _apply_outfits_by_category(sim_info, outfits_by_category, clear_unlisted_accessories=False, warnings=None):
    """Apply multi-outfit CASP overrides across EVERYDAY/FORMAL/ATHLETIC/SLEEP/PARTY/SWIMWEAR/HOTWEATHER/COLDWEATHER."""
    if not outfits_by_category:
        return {}
    from protocolbuffers import Outfits_pb2

    slot_map = _slot_name_to_body_type()
    resolved_items = []
    for cat_key, slot_dict in outfits_by_category.items():
        if not isinstance(slot_dict, dict) or not slot_dict:
            continue
        cat_enum, cat_name = _resolve_outfit_category_enum(cat_key)
        if cat_enum is None:
            continue
        resolved_items.append((cat_enum, cat_name, slot_dict))

    if not resolved_items:
        return {}

    _ensure_categories_exist(sim_info, [item[0] for item in resolved_items])

    outfits_msg = Outfits_pb2.OutfitList()
    outfits_msg.ParseFromString(sim_info._base.outfits)

    applied_by_cat = {}
    modified_cats = []
    for cat_enum, cat_name, slot_dict in resolved_items:
        target_outfit = _find_or_create_outfit(outfits_msg, cat_enum)
        if target_outfit is None:
            continue
        slots_applied = _apply_slots_to_outfit_msg(
            target_outfit,
            slot_dict,
            slot_map,
            clear_unlisted_accessories=clear_unlisted_accessories,
            warnings=warnings,
        )
        applied_by_cat[cat_name] = slots_applied
        if slots_applied:
            target_outfit.outfit_id = _next_outfit_id(outfits_msg)
        modified_cats.append(cat_enum)

    if applied_by_cat:
        sim_info._base.outfits = outfits_msg.SerializeToString()
        _refresh_sim_visuals(sim_info, modified_cats)
    return applied_by_cat


def _apply_cas_parts(
    sim_info,
    cas_parts_by_slot,
    outfits_by_category=None,
    outfit_category="EVERYDAY",
    clear_unlisted_accessories=False,
    warnings=None,
):
    """Apply validated CASP IDs to ``outfit_category`` (default EVERYDAY) and optional multi-outfit dict."""
    if not cas_parts_by_slot and not outfits_by_category:
        return []
    from protocolbuffers import Outfits_pb2

    slot_map = _slot_name_to_body_type()
    cats_to_ensure = []
    primary_cat_enum = None
    if cas_parts_by_slot:
        primary_cat_enum, _cat_name = _resolve_outfit_category_enum(outfit_category or "EVERYDAY")
        if primary_cat_enum is not None:
            cats_to_ensure.append(primary_cat_enum)
    extra_items = []
    if outfits_by_category:
        for cat_key, slot_dict in outfits_by_category.items():
            if not isinstance(slot_dict, dict) or not slot_dict:
                continue
            cat_enum, _cat_name = _resolve_outfit_category_enum(cat_key)
            if cat_enum is None:
                continue
            cats_to_ensure.append(cat_enum)
            extra_items.append((cat_enum, slot_dict))

    _ensure_categories_exist(sim_info, cats_to_ensure)

    outfits_msg = Outfits_pb2.OutfitList()
    outfits_msg.ParseFromString(sim_info._base.outfits)

    applied_slots = []
    modified_cats = []
    if cas_parts_by_slot:
        target_outfit = None
        if primary_cat_enum is not None:
            target_outfit = _find_or_create_outfit(outfits_msg, primary_cat_enum)
        elif outfits_msg.outfits:
            target_outfit = outfits_msg.outfits[0]
        if target_outfit is not None:
            applied_slots = _apply_slots_to_outfit_msg(
                target_outfit,
                cas_parts_by_slot,
                slot_map,
                clear_unlisted_accessories=clear_unlisted_accessories,
                warnings=warnings,
            )
            if applied_slots:
                target_outfit.outfit_id = _next_outfit_id(outfits_msg)
            if primary_cat_enum is not None:
                modified_cats.append(primary_cat_enum)

    for cat_enum, slot_dict in extra_items:
        target_outfit = _find_or_create_outfit(outfits_msg, cat_enum)
        if target_outfit is not None:
            extra_applied = _apply_slots_to_outfit_msg(
                target_outfit,
                slot_dict,
                slot_map,
                clear_unlisted_accessories=clear_unlisted_accessories,
                warnings=warnings,
            )
            if extra_applied:
                target_outfit.outfit_id = _next_outfit_id(outfits_msg)
            modified_cats.append(cat_enum)

    sim_info._base.outfits = outfits_msg.SerializeToString()
    _refresh_sim_visuals(sim_info, modified_cats)
    return applied_slots


def delete_sim(params, autonomy_lock=None):
    """Permanently delete an NPC Sim (cancels queue, destroys instance, removes SimInfo, cleans empty household)."""
    import services

    sim_id = int(params.get("sim_id") or 0)
    if not sim_id:
        return {"ok": False, "error": "missing sim_id"}

    sim_mgr = services.sim_info_manager()
    sim_info = sim_mgr.get(sim_id)
    if sim_info is None:
        return {"ok": False, "error": "unknown sim_id {}".format(sim_id)}

    active_info = None
    try:
        active_info = services.active_sim_info()
    except Exception:
        active_info = None

    if active_info is not None:
        active_id = int(getattr(active_info, "sim_id", 0) or 0)
        if active_id == sim_id:
            return {"ok": False, "error": "cannot_delete_active_sim", "sim_id": sim_id}
        active_hh_id = int(getattr(active_info, "household_id", 0) or 0)
        target_hh_id = int(getattr(sim_info, "household_id", 0) or 0)
        if (
            not bool(params.get("allow_active_household", False))
            and active_hh_id > 0
            and target_hh_id == active_hh_id
        ):
            return {"ok": False, "error": "cannot_delete_active_household_sim", "sim_id": sim_id}

    full_name = "{} {}".format(
        str(getattr(sim_info, "first_name", "") or ""),
        str(getattr(sim_info, "last_name", "") or ""),
    ).strip()
    if not full_name:
        full_name = str(getattr(sim_info, "full_name", "") or "Sim {}".format(sim_id))

    if autonomy_lock is not None:
        try:
            autonomy_lock.unlock_sim(sim_id)
        except Exception:
            pass

    hh = getattr(sim_info, "household", None)
    active_hh = getattr(active_info, "household", None) if active_info is not None else None

    sim = None
    get_inst = getattr(sim_info, "get_sim_instance", None)
    if callable(get_inst):
        try:
            sim = get_inst()
        except Exception:
            sim = None

    if sim is not None:
        queue = getattr(sim, "queue", None)
        cancel_all = getattr(queue, "cancel_all", None) if queue is not None else None
        if callable(cancel_all):
            try:
                cancel_all()
            except Exception:
                pass
        try:
            sit_mgr_fn = getattr(services, "get_zone_situation_manager", None)
            if callable(sit_mgr_fn):
                sit_mgr = sit_mgr_fn()
                if sit_mgr is not None and hasattr(sit_mgr, "get_situations_sim_is_in"):
                    for sit in list(sit_mgr.get_situations_sim_is_in(sim) or ()):
                        sid = getattr(sit, "id", None)
                        if sid is not None and hasattr(sit_mgr, "remove_sim_from_situation"):
                            try:
                                sit_mgr.remove_sim_from_situation(sim, sid)
                            except Exception:
                                pass
        except Exception:
            pass
        destroy_fn = getattr(sim, "destroy", None)
        if callable(destroy_fn):
            try:
                destroy_fn(source=sim, cause="Sims4ST delete_sim")
            except TypeError:
                try:
                    destroy_fn()
                except Exception:
                    pass
            except Exception:
                pass

    rem_info_fn = getattr(sim_info, "remove_permanently", None)
    if callable(rem_info_fn):
        try:
            rem_info_fn(household=hh)
        except TypeError:
            try:
                rem_info_fn()
            except Exception:
                pass
        except Exception:
            pass

    try:
        still_present = sim_mgr.get(sim_id) is not None
    except Exception:
        still_present = False
    if still_present and hasattr(sim_mgr, "remove_permanently"):
        try:
            sim_mgr.remove_permanently(sim_info)
        except Exception:
            pass

    hh_cleaned = False
    if hh is not None and hh is not active_hh:
        is_empty = False
        try:
            is_empty = len(hh) == 0
        except Exception:
            is_empty = False
        if is_empty:
            try:
                hh_mgr_fn = getattr(services, "household_manager", None)
                if callable(hh_mgr_fn):
                    hh_mgr = hh_mgr_fn()
                    if hh_mgr is not None and hasattr(hh_mgr, "remove"):
                        hh_mgr.remove(hh)
                        hh_cleaned = True
            except Exception:
                pass

    log_info(
        "delete_sim sim={} name={} household_cleaned={}".format(
            sim_id,
            full_name,
            hh_cleaned,
        )
    )
    return {
        "ok": True,
        "sim_id": sim_id,
        "full_name": full_name,
        "deleted": True,
        "household_cleaned": hh_cleaned,
    }


def generate_sim_from_card(blueprint, autonomy_lock=None):
    """Spawn or edit a Sim in-game using a Character Card CAS blueprint."""
    import services
    from sims.sim_info_types import Age, Gender
    from sims.sim_spawner import SimCreator, SimSpawner
    from sims4.resources import Types

    sim_mgr = services.sim_info_manager()
    trait_mgr = services.get_instance_manager(Types.TRAIT)

    age_map = {
        "toddler": Age.TODDLER,
        "child": Age.CHILD,
        "teen": Age.TEEN,
        "young_adult": Age.YOUNGADULT,
        "adult": Age.ADULT,
        "elder": Age.ELDER,
    }
    gender = Gender.MALE if str(blueprint.get("gender", "female")).lower() == "male" else Gender.FEMALE
    age = age_map.get(str(blueprint.get("age", "young_adult")).lower(), Age.YOUNGADULT)

    trait_objs = []
    for t in blueprint.get("traits") or []:
        tid = int(t["id"]) if isinstance(t, dict) else int(t)
        tobj = trait_mgr.get(tid)
        if tobj is not None:
            trait_objs.append(tobj)

    mode = blueprint.get("mode", "spawn")
    reuse_existing = bool(blueprint.get("reuse_existing", False))
    target_first = str(blueprint.get("first_name") or "New").strip()
    target_last = str(blueprint.get("last_name") or "Sim").strip()
    active_info = services.active_sim_info()
    active_sim_id = int(getattr(active_info, "sim_id", 0) or 0) if active_info is not None else 0

    def _matches_name(candidate):
        c_first = str(getattr(candidate, "first_name", "") or "").strip().lower()
        c_last = str(getattr(candidate, "last_name", "") or "").strip().lower()
        return c_first == target_first.lower() and c_last == target_last.lower()

    sim_info = None
    if mode == "edit_existing":
        tid = blueprint.get("target_sim_id")
        if tid:
            sim_info = sim_mgr.get(int(tid))
        if sim_info is None:
            return {"ok": False, "error": "unknown target_sim_id {}".format(tid)}
    elif mode == "spawn" and reuse_existing:
        if blueprint.get("target_sim_id"):
            cand = sim_mgr.get(int(blueprint["target_sim_id"]))
            if (
                cand is not None
                and int(getattr(cand, "sim_id", 0) or 0) != active_sim_id
                and _matches_name(cand)
            ):
                sim_info = cand
        if sim_info is None and hasattr(sim_mgr, "values"):
            fallback_match = None
            for cand in list(sim_mgr.values() or ()):
                cand_id = int(getattr(cand, "sim_id", 0) or 0)
                if cand_id == active_sim_id or not _matches_name(cand):
                    continue
                if hasattr(cand, "get_sim_instance") and cand.get_sim_instance() is not None:
                    sim_info = cand
                    break
                if fallback_match is None:
                    fallback_match = cand
            if sim_info is None:
                sim_info = fallback_match

    reused_existing = bool(sim_info is not None and mode == "spawn")

    if sim_info is None:
        creator = SimCreator(
            gender=gender,
            age=age,
            first_name=target_first,
            last_name=target_last,
            traits=tuple(trait_objs),
        )
        sim_infos, _ = SimSpawner.create_sim_infos(
            (creator,),
            account=services.account_service().get_current_account(),
            creation_source="Sims4ST:generate_sim_from_card",
        )
        sim_info = sim_infos[0]
    else:
        sim_info.first_name = target_first or sim_info.first_name
        sim_info.last_name = target_last or sim_info.last_name
        for tobj in trait_objs:
            sim_info.add_trait(tobj)

    warnings = list(blueprint.get("warnings") or [])
    applied_appearance = []
    applied_slots = []
    applied_outfits = {}
    should_apply_look = (not reused_existing) or bool(blueprint.get("force_apply_appearance", False))

    if should_apply_look:
        merged_appearance = dict(blueprint.get("appearance") or {})
        for key in ("skin_tone", "skin_tone_val_shift", "physique"):
            if blueprint.get(key) is not None:
                merged_appearance[key] = blueprint[key]
        if blueprint.get("facial_sliders") and not merged_appearance.get("facial_sliders"):
            merged_appearance["facial_sliders"] = blueprint["facial_sliders"]
        if merged_appearance:
            app_fields, app_warnings = _apply_sim_appearance(sim_info, merged_appearance)
            applied_appearance.extend(app_fields)
            warnings.extend(app_warnings)
        clear_unlisted_acc = bool(blueprint.get("clear_unlisted_accessories", True))
        try:
            applied_slots = _apply_cas_parts(
                sim_info,
                blueprint.get("cas_parts_by_slot") or {},
                clear_unlisted_accessories=clear_unlisted_acc,
                warnings=warnings,
            )
        except Exception as exc:
            warnings.append("cas_parts: {}".format(exc))
        outfits_by_cat = blueprint.get("outfits_by_category") or {}
        if outfits_by_cat:
            try:
                applied_outfits = _apply_outfits_by_category(
                    sim_info,
                    outfits_by_cat,
                    clear_unlisted_accessories=clear_unlisted_acc,
                    warnings=warnings,
                )
            except Exception as exc:
                warnings.append("outfits_by_category: {}".format(exc))

    if blueprint.get("spawn_on_lot", True) and sim_info.get_sim_instance() is None:
        active_sim = active_info.get_sim_instance() if active_info is not None else None
        pos = active_sim.position if active_sim is not None else None
        loc = getattr(active_sim, "location", None) if active_sim is not None else None
        if loc is not None:
            try:
                SimSpawner.spawn_sim(sim_info, sim_location=loc, use_fgl=True)
            except TypeError:
                SimSpawner.spawn_sim(sim_info, sim_position=pos)
        else:
            SimSpawner.spawn_sim(sim_info, sim_position=pos)

    if active_info is not None and int(getattr(active_info, "sim_id", 0) or 0) != int(sim_info.sim_id):
        _ensure_has_met(active_info, sim_info)

    visit_sit_id = None
    if autonomy_lock is not None:
        autonomy_lock.lock_sim(int(sim_info.sim_id))
        visit_map = getattr(autonomy_lock, "_visit_situations", None)
        if isinstance(visit_map, dict):
            visit_sit_id = visit_map.get(int(sim_info.sim_id))
    else:
        visit_sit_id = _ensure_visit_situation(sim_info)

    log_info(
        "generate_sim_from_card sim={} reused={} slots={} outfits={} warnings={}".format(
            int(sim_info.sim_id),
            reused_existing,
            applied_slots,
            list(applied_outfits.keys()) if isinstance(applied_outfits, dict) else [],
            warnings[:5],
        )
    )
    return {
        "sim_id": int(sim_info.sim_id),
        "full_name": "{} {}".format(sim_info.first_name, sim_info.last_name).strip(),
        "traits": [int(t.guid64) for t in trait_objs],
        "applied_appearance": applied_appearance,
        "applied_cas_slots": applied_slots,
        "applied_outfits": applied_outfits,
        "reused_existing": reused_existing,
        "visit_situation_id": visit_sit_id,
        "warnings": warnings,
    }
