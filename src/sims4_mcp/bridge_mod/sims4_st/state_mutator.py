# -*- coding: utf-8 -*-
"""Live relationship, buff, trait, outfit, appearance, and CAS Sim creation mutators."""

import base64

from .config import log_warn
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


def _schedule_buff_removal(owner_or_sim_id, buff_handle, minutes):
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

        def _remove_cb(_handle):
            sinfo = services.sim_info_manager().get(sim_id)
            if sinfo is not None:
                sinfo.remove_buff(buff_handle)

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
        "buffs_added": [],
        "buffs_removed": [],
        "traits_added": [],
        "traits_removed": [],
        "skipped_traits": [],
        "loot_applied": [],
    }

    # 1. Relationship tracks + has_met + bits + sentiments
    rel_deltas = params.get("relationship_deltas") or {}
    if target_sim_id and (rel_deltas or params.get("add_rel_bits") or params.get("add_sentiments")):
        tid = int(target_sim_id)
        tracker = sim_info.relationship_tracker
        stat_mgr = services.get_instance_manager(Types.STATISTIC)
        bit_mgr = services.get_instance_manager(Types.RELATIONSHIP_BIT)

        has_met_bit = bit_mgr.get(BIT_HAS_MET)
        if has_met_bit is not None and not tracker.has_bit(tid, has_met_bit):
            tracker.add_relationship_bit(tid, has_met_bit)

        for key, delta in rel_deltas.items():
            if str(key).lower() == "friendship":
                track_id = TRACK_FRIENDSHIP
            elif str(key).lower() == "romance":
                track_id = TRACK_ROMANCE
            else:
                track_id = int(key)
            track = stat_mgr.get(track_id)
            if track is not None:
                tracker.add_relationship_score(tid, float(delta), track)
                applied["relationships"][str(key)] = float(tracker.get_relationship_score(tid, track) or 0.0)

        for bid in params.get("add_rel_bits") or []:
            bit = bit_mgr.get(int(bid))
            if bit is not None:
                tracker.add_relationship_bit(tid, bit)
        for bid in params.get("remove_rel_bits") or []:
            bit = bit_mgr.get(int(bid))
            if bit is not None:
                tracker.remove_relationship_bit(tid, bit)

        for sent in params.get("add_sentiments") or []:
            track = stat_mgr.get(int(sent.get("track_id") or 0))
            val = float(sent.get("value") or 10.0)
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

    # 3. Buffs (timed or session-managed)
    buff_mgr = services.get_instance_manager(Types.BUFF)
    duration_min = params.get("buff_duration_minutes")
    for bid in params.get("add_buffs") or []:
        buff = buff_mgr.get(int(bid))
        if buff is not None:
            handle = sim_info.add_buff_from_op(buff)
            applied["buffs_added"].append(int(bid))
            if duration_min and handle:
                _schedule_buff_removal(sim_info, handle, duration_min)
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
            from sims.outfits.outfit_enums import OutfitCategory
            cat = OutfitCategory[str(params["outfit_category"]).upper()]
            sim_info.set_current_outfit((cat, 0))
            sim_info.resend_current_outfit()
            applied["outfit_category"] = cat.name
        except Exception as exc:
            applied["outfit_error"] = str(exc)

    # 6. Per-Sim autonomy hold toggle
    if params.get("hold_autonomy") is not None and autonomy_lock is not None:
        if params["hold_autonomy"]:
            autonomy_lock.lock_sim(sim_id)
        else:
            autonomy_lock.unlock_sim(sim_id)
        applied["autonomy_held"] = bool(params["hold_autonomy"])

    applied["applied"] = True
    return applied


def _slot_name_to_body_type():
    from sims.outfits.outfit_enums import BodyType
    return {
        "hat": int(BodyType.HAT),
        "hair": int(BodyType.HAIR),
        "top": int(BodyType.UPPER_BODY),
        "bottom": int(BodyType.LOWER_BODY),
        "full_body": int(BodyType.FULL_BODY),
        "shoes": int(BodyType.SHOES),
        "eyes": int(BodyType.EYECOLOR),
    }


def _extract_everyday_cas_parts(raw_outfits):
    if not raw_outfits:
        return 0, {}
    try:
        from protocolbuffers import Outfits_pb2
        from sims.outfits.outfit_enums import OutfitCategory

        outfits_msg = Outfits_pb2.OutfitList()
        outfits_msg.ParseFromString(raw_outfits)
        outfit_count = len(outfits_msg.outfits)
        target_outfit = None
        for outfit in outfits_msg.outfits:
            if outfit.category == int(OutfitCategory.EVERYDAY):
                target_outfit = outfit
                break
        if target_outfit is None and outfits_msg.outfits:
            target_outfit = outfits_msg.outfits[0]
        if target_outfit is None:
            return outfit_count, {}

        inv_map = {}
        for sname, btype in _slot_name_to_body_type().items():
            inv_map[btype] = sname
        slots = {}
        part_ids = list(target_outfit.parts.ids)
        body_types = list(target_outfit.body_types_list.body_types)
        for pid, bt in zip(part_ids, body_types):
            sname = inv_map.get(int(bt))
            if sname is not None and int(pid):
                slots[sname] = int(pid)
        return outfit_count, slots
    except Exception:
        return 0, {}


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

    outfit_count, slot_map = _extract_everyday_cas_parts(raw_outfits)
    appearance["cas_parts_by_slot"] = slot_map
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


def _apply_sim_appearance(sim_info, appearance):
    """Apply saved appearance dict (physique, face, skin, voice, genetics, outfits)."""
    applied = []
    warnings = []
    if not appearance or not isinstance(appearance, dict):
        return applied, warnings

    if appearance.get("physique"):
        try:
            sim_info.physique = str(appearance["physique"])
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
            gen = getattr(sim_info, "genetic_data", None)
            if raw_gen and gen is not None and hasattr(gen, "MergeFromString"):
                gen.MergeFromString(raw_gen)
                applied.append("genetic_data")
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
        else:
            for method_name in (
                "resend_skin_tone",
                "resend_skin_tone_val_shift",
                "resend_facial_attributes",
                "resend_physique",
            ):
                fn = getattr(sim_info, method_name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
        for method_name in ("resend_outfits", "resend_current_outfit"):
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
    """Apply saved appearance and/or explicit CAS part slots to an existing Sim."""
    import services

    sim_id = int(params.get("sim_id") or 0)
    sim_info = services.sim_info_manager().get(sim_id)
    if sim_info is None:
        return {"ok": False, "error": "unknown sim_id {}".format(sim_id)}

    applied_fields, warnings = _apply_sim_appearance(sim_info, params.get("appearance") or {})
    applied_slots = []
    cas_parts = params.get("cas_parts_by_slot") or {}
    if cas_parts:
        try:
            applied_slots = _apply_cas_parts(sim_info, cas_parts)
        except Exception as exc:
            warnings.append("cas_parts: {}".format(exc))

    return {
        "ok": True,
        "sim_id": int(sim_info.sim_id),
        "applied_appearance": applied_fields,
        "applied_cas_slots": applied_slots,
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

    def _run_cmd(cmd_str):
        client_cheat = getattr(sims4.commands, "client_cheat", None)
        if callable(client_cheat):
            client_cheat(cmd_str, client_id)
            return
        exec_fn = getattr(sims4.commands, "execute", None)
        if callable(exec_fn):
            exec_fn(cmd_str, client_id)

    try:
        if full_edit:
            _run_cmd("cas.fulleditmode")
        _run_cmd("sims.modify_in_cas_with_householdId {}".format(int(sim_info.sim_id)))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "sim_id": int(sim_info.sim_id),
        "full_edit": full_edit,
    }


def _apply_cas_parts(sim_info, cas_parts_by_slot):
    """Apply validated CASP IDs to EVERYDAY outfit via Outfits_pb2 and resend."""
    if not cas_parts_by_slot:
        return []
    from protocolbuffers import Outfits_pb2
    from sims.outfits.outfit_enums import BodyType, OutfitCategory

    slot_map = _slot_name_to_body_type()

    outfits_msg = Outfits_pb2.OutfitList()
    outfits_msg.ParseFromString(sim_info._base.outfits)
    target_outfit = None
    for outfit in outfits_msg.outfits:
        if outfit.category == int(OutfitCategory.EVERYDAY):
            target_outfit = outfit
            break
    if target_outfit is None and outfits_msg.outfits:
        target_outfit = outfits_msg.outfits[0]
    if target_outfit is None:
        return []

    applied_slots = []
    part_ids = list(target_outfit.parts.ids)
    body_types = list(target_outfit.body_types_list.body_types)
    pairs = [(pid, bt) for pid, bt in zip(part_ids, body_types)]

    # Enforce FullBody vs Upper/Lower mutual exclusion
    if "full_body" in cas_parts_by_slot:
        pairs = [(pid, bt) for pid, bt in pairs if bt not in (int(BodyType.UPPER_BODY), int(BodyType.LOWER_BODY))]
    elif "top" in cas_parts_by_slot or "bottom" in cas_parts_by_slot:
        pairs = [(pid, bt) for pid, bt in pairs if bt != int(BodyType.FULL_BODY)]

    for slot_name, part_info in cas_parts_by_slot.items():
        btype = slot_map.get(slot_name)
        pid = int(part_info.get("id") or 0) if isinstance(part_info, dict) else int(part_info or 0)
        if btype is None or not pid:
            continue
        pairs = [(p, b) for p, b in pairs if b != btype]
        pairs.append((pid, btype))
        applied_slots.append(slot_name)

    del target_outfit.parts.ids[:]
    del target_outfit.body_types_list.body_types[:]
    for pid, btype in pairs:
        target_outfit.parts.ids.append(pid)
        target_outfit.body_types_list.body_types.append(btype)

    sim_info._base.outfits = outfits_msg.SerializeToString()
    sim_info.resend_outfits()
    sim_info.resend_current_outfit()
    return applied_slots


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
    if mode == "edit_existing" and blueprint.get("target_sim_id"):
        sim_info = sim_mgr.get(int(blueprint["target_sim_id"]))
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
    should_apply_look = (not reused_existing) or bool(blueprint.get("force_apply_appearance", False))

    if should_apply_look:
        merged_appearance = dict(blueprint.get("appearance") or {})
        for key in ("skin_tone", "skin_tone_val_shift", "physique"):
            if blueprint.get(key) is not None:
                merged_appearance[key] = blueprint[key]
        if merged_appearance:
            app_fields, app_warnings = _apply_sim_appearance(sim_info, merged_appearance)
            applied_appearance.extend(app_fields)
            warnings.extend(app_warnings)
        try:
            applied_slots = _apply_cas_parts(sim_info, blueprint.get("cas_parts_by_slot") or {})
        except Exception as exc:
            warnings.append("cas_parts: {}".format(exc))

    if blueprint.get("spawn_on_lot", True) and sim_info.get_sim_instance() is None:
        active_sim = active_info.get_sim_instance() if active_info is not None else None
        pos = active_sim.position if active_sim is not None else None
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

    return {
        "sim_id": int(sim_info.sim_id),
        "full_name": "{} {}".format(sim_info.first_name, sim_info.last_name).strip(),
        "traits": [int(t.guid64) for t in trait_objs],
        "applied_appearance": applied_appearance,
        "applied_cas_slots": applied_slots,
        "reused_existing": reused_existing,
        "visit_situation_id": visit_sit_id,
        "warnings": warnings,
    }
