# -*- coding: utf-8 -*-
"""Live relationship, buff, trait, outfit, and CAS Sim creation mutators."""

from .config import log_warn
from .context import BIT_HAS_MET, TRACK_FRIENDSHIP, TRACK_ROMANCE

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


def _apply_cas_parts(sim_info, cas_parts_by_slot):
    """Apply validated CASP IDs to EVERYDAY outfit via Outfits_pb2 and resend."""
    if not cas_parts_by_slot:
        return []
    from protocolbuffers import Outfits_pb2
    from sims.outfits.outfit_enums import BodyType, OutfitCategory

    slot_map = {
        "hat": int(BodyType.HAT),
        "hair": int(BodyType.HAIR),
        "top": int(BodyType.UPPER_BODY),
        "bottom": int(BodyType.LOWER_BODY),
        "full_body": int(BodyType.FULL_BODY),
        "shoes": int(BodyType.SHOES),
        "eyes": int(BodyType.EYECOLOR),
    }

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


def generate_sim_from_card(blueprint):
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
    sim_info = None
    if mode == "edit_existing" and blueprint.get("target_sim_id"):
        sim_info = sim_mgr.get(int(blueprint["target_sim_id"]))

    if sim_info is None:
        creator = SimCreator(
            gender=gender,
            age=age,
            first_name=str(blueprint.get("first_name") or "New"),
            last_name=str(blueprint.get("last_name") or "Sim"),
            traits=tuple(trait_objs),
        )
        sim_infos, _ = SimSpawner.create_sim_infos(
            (creator,),
            account=services.account_service().get_current_account(),
            creation_source="Sims4ST:generate_sim_from_card",
        )
        sim_info = sim_infos[0]
    else:
        sim_info.first_name = str(blueprint.get("first_name") or sim_info.first_name)
        sim_info.last_name = str(blueprint.get("last_name") or sim_info.last_name)
        for tobj in trait_objs:
            sim_info.add_trait(tobj)

    warnings = list(blueprint.get("warnings") or [])
    applied_slots = []
    try:
        applied_slots = _apply_cas_parts(sim_info, blueprint.get("cas_parts_by_slot") or {})
    except Exception as exc:
        warnings.append("cas_parts: {}".format(exc))

    if blueprint.get("spawn_on_lot", True) and sim_info.get_sim_instance() is None:
        active_info = services.active_sim_info()
        active_sim = active_info.get_sim_instance() if active_info is not None else None
        pos = active_sim.position if active_sim is not None else None
        SimSpawner.spawn_sim(sim_info, sim_position=pos)

    return {
        "sim_id": int(sim_info.sim_id),
        "full_name": "{} {}".format(sim_info.first_name, sim_info.last_name).strip(),
        "traits": [int(t.guid64) for t in trait_objs],
        "applied_cas_slots": applied_slots,
        "warnings": warnings,
    }
