# -*- coding: utf-8 -*-
"""Sim action & mixer dispatcher with per-Sim autonomy lock and 3-tier fallbacks."""

import math
import re
import time
import weakref

from .config import log_info, log_warn
from .context import BIT_HAS_MET, _object_name, _resolve_tag_name, _safe_name, _sample_object_affordances

SIM_CHAT_AFFORDANCE_ID = 13998
SMILE_AFFORDANCE_ID = 25824
TERRAIN_GONEAR_AFFORDANCE_ID = 77365
TERRAIN_GOHERE_AFFORDANCE_ID = 14410
SIM_STAND_AFFORDANCE_ID = 13983
FIRST_KISS_AFFORDANCE_ID = 26131
KISS_AFFORDANCE_ID = 28612
_ROMANTIC_LIP_KISS_IDS = frozenset((28612, 25865, 25872, 25873))
_SEAT_TAG_SUBSTRINGS = ("chair", "sofa", "couch", "bench", "loveseat", "stool", "recliner", "bed", "seating")

_WALK_TO_SIM_PRIMARY_TOKENS = frozenset(("walk", "approach", "stroll", "stride"))
_WALK_TO_SIM_PHRASES = (
    "step closer", "move closer", "come closer", "come over",
    "walk over", "walk up", "walk toward", "walk to",
)
_WALK_AWAY_PHRASES = (
    "walk away", "step back", "back away", "move away", "pull away", "pull back",
)
_IGNORED_ACTION_OBJECTS = (
    "attractorpoint", "default_jig", "func_jig", "func_spawner", "social_jig",
)
_EXPLICIT_SOCIAL_VERBS = frozenset((
    "hug", "embrace", "cuddle", "kiss", "smooch", "makeout", "flirt", "wink",
    "seduc", "compliment", "flatter", "joke", "laugh", "wave", "greet",
    "comfort", "cheer", "console", "highfive", "apologize", "argue", "yell",
    "insult", "slap", "dance", "whisper", "tease", "caress", "rose",
))
_STAND_INTENT_TOKENS = frozenset(("stand", "standup", "getup"))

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
    "browse", "make", "stand", "dance", "clean", "listen", "paint",
    "sing", "exercise", "workout", "swim", "garden", "grab", "pour", "brew",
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
    "snapdragon": ("snapdragon", "flower", "plant", "garden"),
    "chrysanthemum": ("chrysanthemum", "flower", "plant", "garden"),
    "bluebell": ("bluebell", "flower", "plant", "garden"),
    "rose": ("rose", "flower", "plant", "garden"),
    "flower": ("flower", "snapdragon", "chrysanthemum", "rose", "bluebell", "lily", "tulip", "plant"),
    "plant": ("plant", "flower", "bush", "tree", "gardeningplant"),
    "bush": ("bush", "plant", "gardeningplant"),
    "tree": ("tree", "apple", "plant", "gardeningplant"),
    "garden": ("garden", "gardeningplant", "planter", "soil"),
    "mushroom": ("mushroom", "tuber", "plant", "gardeningplant"),
    "strawberry": ("strawberry", "bush", "plant", "gardeningplant"),
    "apple": ("apple", "tree", "plant", "gardeningplant"),
    "potato": ("potato", "tuber", "plant", "gardeningplant"),
}
_SOCIAL_STRUCTURAL_TOKENS = frozenset((
    "mixer", "social", "socials", "socialmixer", "socialmixerinteraction",
    "targeted", "group", "romance", "romantic", "friendly", "funny",
    "mischief", "mean", "always", "on", "alwayson", "emotion", "specific",
    "emotionspecific", "emotionspeficic", "middle", "middlescore", "high",
    "highscore", "low", "lowscore", "score", "stc", "nomoodtest", "no",
    "mood", "test", "looping", "si", "touching", "user", "directed",
    "userdirected", "sim", "interaction", "super", "auto", "autonomous",
    "target", "actor", "basic", "success", "fail", "failure", "succeed",
    "greeting", "greetings", "paired", "sitintimate", "sittogether",
    "ct", "yae", "ctyae", "child", "teen", "toddler", "adult", "elder",
    "infant", "single", "only", "notvisible", "seating",
    "try", "tries", "tried", "trying", "want", "wants", "wanted",
    "lean", "leans", "leaned", "leaning", "go", "goes", "going",
    "give", "gives", "giving", "make", "makes", "making",
    "get", "gets", "getting", "let", "lets",
    "softly", "gently", "warmly", "sweetly", "slowly", "quickly",
    "passionately", "playfully", "quietly", "closer", "close",
))
_SOCIAL_INTENT_SYNONYMS = {
    "hug": ("hug", "warmhug", "embrace", "cuddle"),
    "embrace": ("embrace", "hug", "warmhug", "cuddle"),
    "cuddle": ("cuddle", "hug", "embrace"),
    "kiss": ("kiss", "kisscheek", "kissneck", "kisslips", "firstkiss", "passionatekiss", "suavekiss", "makeout", "smooch"),
    "smooch": ("kiss", "kisscheek", "smooch", "makeout"),
    "makeout": ("makeout", "kiss", "passionatekiss"),
    "flirt": ("flirt", "pickupline", "fondness", "seduc", "complimentappearance"),
    "wink": ("wink", "flirt", "pickupline"),
    "seduc": ("seduc", "flirt", "pickupline"),
    "compliment": ("compliment", "flatter", "admiration", "complimentappearance"),
    "flatter": ("flatter", "compliment", "admiration"),
    "joke": ("joke", "telljoke"),
    "laugh": ("laugh", "joke", "telljoke"),
    "wave": ("wave", "greet", "hello"),
    "greet": ("greet", "wave", "hello"),
    "comfort": ("comfort", "brightenday", "cheer", "console", "hug"),
    "cheer": ("cheer", "brightenday", "comfort"),
    "console": ("console", "comfort", "brightenday", "hug"),
    "hold": ("holdhand", "holdhands", "embrace"),
    "hand": ("holdhand", "holdhands"),
    "highfive": ("highfive",),
    "apologize": ("apologize", "sorry"),
    "sorry": ("apologize", "sorry"),
    "argue": ("argue", "yell", "fight", "shout"),
    "yell": ("yell", "argue", "shout"),
    "insult": ("insult", "mock", "taunt"),
    "slap": ("slap", "fight"),
    "dance": ("dance", "slowdance"),
    "whisper": ("whisper", "secret"),
    "tease": ("tease", "flirt", "joke"),
    "caress": ("caress", "caresscheek", "stroke"),
    "rose": ("offerrose", "rose", "flower"),
    "flower": ("offerrose", "rose", "flower"),
}
_BAD_SOCIAL_TOKENS = (
    "toddler", "infant", "child", "childonly", "pet", "dog", "cat", "horse",
    "fox", "foal", "chicken", "cow", "llama", "sheep", "goat", "rabbit",
    "ghost", "vampire", "werewolf", "mermaid", "spellcaster", "alien", "servo",
    "grim", "death", "carry_hug", "stuffedanimal", "debug", "cheat",
    "autonomous_only", "_autonomous", "picker", "leave_lot", "leavelot",
    "saygoodbye", "npc_", "tutorial", "ftue", "askmovein", "invite_to_household",
    "burglar", "interrogation", "hospital", "liveevents",
    "clubinteractiongroup", "situationgoal",
    "reaction_", "crib_", "bassinet_", "highchair_", "changingtable_",
    "jealousy", "immediate_",
    "snowpal", "tree", "plant", "pillow", "mascot", "plush", "toy", "doll", "baby",
)
_SOCIAL_INDEX_CACHE = {"mgr_id": None, "size": -1, "items": []}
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


_LEAVE_SUBSTRINGS = (
    "leave_lot",
    "leavelot",
    "npc_leave",
    "gohome",
    "leave_now",
    "walkby_leave",
    "saygoodbye",
)


def _is_npc_sim_info(sim_info):
    if sim_info is None:
        return False
    if getattr(sim_info, "is_selectable", False) is True:
        return False
    if getattr(sim_info, "is_npc", True) is False:
        return False
    return True


def _is_leave_interaction(si, leave_tags=None):
    aff = getattr(si, "affordance", None)
    aname = str(getattr(aff, "__name__", "") or getattr(si, "__name__", "") or "").lower()
    for sub in _LEAVE_SUBSTRINGS:
        if sub in aname:
            return True
    if leave_tags:
        for obj in (si, aff):
            if obj is None:
                continue
            get_tags = getattr(obj, "get_tags", None)
            if callable(get_tags):
                try:
                    tags = get_tags() or ()
                    for tag in tags:
                        if tag in leave_tags:
                            return True
                except Exception:
                    pass
    return False


def _cancel_leave_interactions(sim):
    if sim is None:
        return 0
    leave_tags = None
    try:
        import services
        sit_mgr_fn = getattr(services, "get_zone_situation_manager", None)
        if callable(sit_mgr_fn):
            sit_mgr = sit_mgr_fn()
            if sit_mgr is not None:
                leave_tags = getattr(sit_mgr, "LEAVE_INTERACTION_TAGS", None)
    except Exception:
        pass
    finishing_type = 0
    try:
        from interactions.interaction_finisher import FinishingType
        finishing_type = FinishingType.SITUATIONS
    except Exception:
        pass
    cancelled = 0
    try:
        interactions = list(sim.get_all_running_and_queued_interactions() or ())
    except Exception:
        return 0
    for si in interactions:
        if not _is_leave_interaction(si, leave_tags=leave_tags):
            continue
        cancel_fn = getattr(si, "cancel", None)
        if callable(cancel_fn):
            try:
                cancel_fn(finishing_type, cancel_reason_msg="Sims4ST keep in scene")
                cancelled += 1
            except Exception:
                pass
    return cancelled


def _ensure_visit_situation(sim_info, tracked_situation_id=None):
    if not _is_npc_sim_info(sim_info):
        return None
    try:
        import services
        sit_mgr_fn = getattr(services, "get_zone_situation_manager", None)
        if not callable(sit_mgr_fn):
            return tracked_situation_id
        sit_mgr = sit_mgr_fn()
        if sit_mgr is None:
            return tracked_situation_id

        sim = sim_info.get_sim_instance() if hasattr(sim_info, "get_sim_instance") else None
        leave_sit_id = getattr(sit_mgr, "_leave_situation_id", -1)
        existing_keep_id = None
        if sim is not None:
            _cancel_leave_interactions(sim)
            if hasattr(sit_mgr, "get_situations_sim_is_in"):
                try:
                    situations = list(sit_mgr.get_situations_sim_is_in(sim) or ())
                except Exception:
                    situations = []
                for sit in situations:
                    sid = getattr(sit, "id", None)
                    sname = type(sit).__name__.lower()
                    is_leave_or_walkby = (
                        "leave" in sname
                        or "walkby" in sname
                        or (sid is not None and sid == leave_sit_id)
                    )
                    if is_leave_or_walkby:
                        if sid is not None and hasattr(sit_mgr, "remove_sim_from_situation"):
                            try:
                                sit_mgr.remove_sim_from_situation(sim, sid)
                            except Exception:
                                pass
                    elif sid is not None:
                        if tracked_situation_id is not None and sid == tracked_situation_id:
                            existing_keep_id = sid
                        elif existing_keep_id is None:
                            # Do NOT adopt pre-existing game situations (Date, Wedding, Party, staff)
                            # into tracked_situation_id, or unlock_sim() would destroy them.
                            existing_keep_id = -1

        if existing_keep_id is not None:
            return tracked_situation_id if existing_keep_id == -1 else existing_keep_id

        if tracked_situation_id is not None and hasattr(sit_mgr, "get"):
            try:
                if sit_mgr.get(tracked_situation_id) is not None:
                    return tracked_situation_id
            except Exception:
                pass

        dur = None
        try:
            from date_and_time import TimeSpan
            dur = TimeSpan.ZERO
        except Exception:
            dur = None

        if sim is not None and hasattr(sit_mgr, "create_visit_situation"):
            try:
                sit_id = sit_mgr.create_visit_situation(sim, duration_override=dur)
            except TypeError:
                sit_id = sit_mgr.create_visit_situation(sim)
            if sit_id:
                return sit_id

        visit_type = getattr(sit_mgr, "DEFAULT_VISIT_SITUATION", None)
        if visit_type is not None and hasattr(sit_mgr, "create_situation"):
            from situations.situation_guest_list import (
                SituationGuestInfo,
                SituationGuestList,
                SituationInvitationPurpose,
            )
            guest_list = SituationGuestList(invite_only=True)
            guest_info = SituationGuestInfo.construct_from_purpose(
                int(sim_info.sim_id),
                visit_type.default_job(),
                SituationInvitationPurpose.INVITED,
            )
            guest_list.add_guest_info(guest_info)
            try:
                sit_id = sit_mgr.create_situation(
                    visit_type,
                    guest_list=guest_list,
                    user_facing=False,
                    duration_override=dur,
                )
            except TypeError:
                sit_id = sit_mgr.create_situation(
                    visit_type,
                    guest_list=guest_list,
                    user_facing=False,
                )
            if sit_id:
                return sit_id
    except Exception:
        pass
    return tracked_situation_id


def _release_visit_situation(situation_id):
    if not situation_id:
        return
    try:
        import services
        sit_mgr_fn = getattr(services, "get_zone_situation_manager", None)
        if not callable(sit_mgr_fn):
            return
        sit_mgr = sit_mgr_fn()
        if sit_mgr is not None and hasattr(sit_mgr, "destroy_situation_by_id"):
            sit_mgr.destroy_situation_by_id(situation_id)
    except Exception:
        pass


_ACTIVE_AUTONOMY_LOCKS = weakref.WeakSet()
_ORIG_AUTONOMY_METHODS = {}  # (cls, method_name) -> original callable


def _is_sim_autonomy_locked(sim_id):
    if not sim_id:
        return False
    sid = int(sim_id)
    now_ts = time.monotonic()
    for lock in list(_ACTIVE_AUTONOMY_LOCKS):
        entry = lock._locks.get(sid)
        if entry is not None and now_ts < entry[0]:
            return True
    return False


def _is_component_owner_locked(comp):
    owner = getattr(comp, "owner", None)
    if owner is None:
        return False
    sid = int(getattr(owner, "sim_id", 0) or 0)
    return sid != 0 and _is_sim_autonomy_locked(sid)


def _get_all_locked_sim_ids():
    locked = set()
    now_ts = time.monotonic()
    for lock in list(_ACTIVE_AUTONOMY_LOCKS):
        for sid, entry in list(lock._locks.items()):
            if entry is not None and now_ts < entry[0]:
                locked.add(int(sid))
    return locked


def _interaction_targets_locked_sim(interaction, locked_ids):
    if interaction is None or not locked_ids:
        return False
    for attr in ("target", "target_sim"):
        t = getattr(interaction, attr, None)
        if t is not None and getattr(t, "is_sim", False):
            tsid = int(getattr(t, "sim_id", 0) or 0)
            if tsid and tsid in locked_ids:
                return True
    sg = getattr(interaction, "social_group", None)
    if sg is not None:
        try:
            for member in list(sg):
                msid = int(getattr(member, "sim_id", 0) or 0)
                if msid and msid in locked_ids:
                    return True
        except Exception:
            pass
    return False


def _cancel_bystander_interactions_targeting(locked_ids):
    if not locked_ids:
        return 0
    try:
        import services
        sim_mgr = services.sim_info_manager()
        if sim_mgr is None:
            return 0
        other_sims = []
        inst_gen = getattr(sim_mgr, "instanced_sims_gen", None)
        if callable(inst_gen):
            other_sims = list(inst_gen() or ())
        elif hasattr(sim_mgr, "values"):
            for sinfo in list(sim_mgr.values() or ()):
                if hasattr(sinfo, "get_sim_instance"):
                    inst = sinfo.get_sim_instance()
                    if inst is not None:
                        other_sims.append(inst)
    except Exception:
        return 0

    finishing_type = 0
    try:
        from interactions.interaction_finisher import FinishingType
        finishing_type = getattr(FinishingType, "USER_CANCEL", getattr(FinishingType, "SITUATIONS", 0))
    except Exception:
        pass
    pie_source = None
    try:
        from interactions.context import InteractionContext
        pie_source = getattr(InteractionContext, "SOURCE_PIE_MENU", None)
    except Exception:
        pass

    cancelled = 0
    for other_sim in other_sims:
        if other_sim is None:
            continue
        osid = int(getattr(other_sim, "sim_id", 0) or 0)
        if osid in locked_ids:
            continue
        sinfo = getattr(other_sim, "sim_info", None)
        is_sel = bool(getattr(sinfo, "is_selectable", False) is True) if sinfo is not None else False
        get_q = getattr(other_sim, "get_all_running_and_queued_interactions", None)
        if callable(get_q):
            try:
                interactions = list(get_q() or ())
            except Exception:
                interactions = []
            for si in interactions:
                if not _interaction_targets_locked_sim(si, locked_ids):
                    continue
                ctx = getattr(si, "context", None)
                if is_sel and pie_source is not None and ctx is not None and getattr(ctx, "source", None) == pie_source:
                    continue
                cancel_fn = getattr(si, "cancel", None)
                if callable(cancel_fn):
                    try:
                        cancel_fn(finishing_type, cancel_reason_msg="Sims4ST bystander blocked")
                        cancelled += 1
                    except Exception:
                        pass
                sg = getattr(si, "social_group", None)
                if sg is not None and callable(getattr(sg, "remove", None)):
                    try:
                        sg.remove(other_sim)
                    except Exception:
                        pass
        get_groups = getattr(other_sim, "get_groups_for_sim_gen", None)
        if callable(get_groups):
            try:
                for grp in list(get_groups() or ()):
                    has_locked = False
                    try:
                        for member in list(grp):
                            msid = int(getattr(member, "sim_id", 0) or 0)
                            if msid and msid in locked_ids:
                                has_locked = True
                                break
                    except Exception:
                        pass
                    if has_locked and callable(getattr(grp, "remove", None)):
                        try:
                            grp.remove(other_sim)
                        except Exception:
                            pass
            except Exception:
                pass
    return cancelled


def _wrap_is_obj_auto_available(orig):
    def _guarded(self, obj, *args, **kwargs):
        if not _is_component_owner_locked(self) and obj is not None and getattr(obj, "is_sim", False):
            osid = int(getattr(obj, "sim_id", 0) or 0)
            if osid and _is_sim_autonomy_locked(osid):
                return False
        return orig(self, obj, *args, **kwargs)
    return _guarded


def _install_social_group_hooks():
    """Prevent SocialGroup from shifting/sitting locked RP Sims during conversations."""
    try:
        from socials.group import SocialGroup
    except Exception:
        return False
    if getattr(SocialGroup, "_sims4_st_patched", False):
        return True
    orig = getattr(SocialGroup, "_pick_worst_placed_sim", None)
    if orig is None:
        return False

    def _wrap_pick_worst_placed_sim(orig_fn):
        def _guarded(self, *args, **kwargs):
            locked_ids = _get_all_locked_sim_ids()
            if locked_ids:
                members = ()
                try:
                    members = list(self)
                except Exception:
                    members = list(getattr(self, "_contained_sims", ()) or ())
                for member in members:
                    msid = int(getattr(member, "sim_id", 0) or 0)
                    if msid and msid in locked_ids:
                        return None
            return orig_fn(self, *args, **kwargs)
        return _guarded

    _ORIG_AUTONOMY_METHODS[(SocialGroup, "_pick_worst_placed_sim")] = orig
    setattr(SocialGroup, "_pick_worst_placed_sim", _wrap_pick_worst_placed_sim(orig))
    SocialGroup._sims4_st_patched = True
    return True


def _install_autonomy_component_hooks():
    """Guard AutonomyComponent and SocialGroup methods for locked Sims only (idempotent per class)."""
    _install_social_group_hooks()
    try:
        from autonomy.autonomy_component import AutonomyComponent
    except Exception:
        return False
    if getattr(AutonomyComponent, "_sims4_st_patched", False):
        return True

    def _wrap_test_full_autonomy(orig):
        def _guarded(self, *args, **kwargs):
            if _is_component_owner_locked(self):
                try:
                    from event_testing.results import TestResult
                    return TestResult(False, "Sims4ST autonomy locked")
                except Exception:
                    return False
            return orig(self, *args, **kwargs)
        return _guarded

    def _wrap_run_subaction_autonomy(orig):
        def _guarded(self, *args, **kwargs):
            if _is_component_owner_locked(self):
                try:
                    from event_testing.results import EnqueueResult
                    return EnqueueResult.NONE
                except Exception:
                    return None
            return orig(self, *args, **kwargs)
        return _guarded

    def _wrap_return_none(orig):
        def _guarded(self, *args, **kwargs):
            if _is_component_owner_locked(self):
                return None
            return orig(self, *args, **kwargs)
        return _guarded

    def _wrap_push_interaction(orig):
        def _guarded(self, *args, **kwargs):
            def _no_result():
                try:
                    from autonomy.autonomy_component import PushInteractionResult
                    return PushInteractionResult.NO_RESULT
                except Exception:
                    return 2

            if _is_component_owner_locked(self):
                return _no_result()
            if args:
                locked_ids = _get_all_locked_sim_ids()
                if locked_ids and _interaction_targets_locked_sim(args[0], locked_ids):
                    return _no_result()
            return orig(self, *args, **kwargs)
        return _guarded

    wrappers = (
        ("_test_full_autonomy", _wrap_test_full_autonomy),
        ("run_subaction_autonomy", _wrap_run_subaction_autonomy),
        ("push_get_comfortable_interaction", _wrap_return_none),
        ("_create_get_comfortable_alarm", _wrap_return_none),
        ("_push_interaction", _wrap_push_interaction),
        ("queue_autonomy_request", _wrap_return_none),
        ("is_object_autonomously_available", _wrap_is_obj_auto_available),
    )
    for mname, factory in wrappers:
        orig = getattr(AutonomyComponent, mname, None)
        if orig is None:
            continue
        _ORIG_AUTONOMY_METHODS[(AutonomyComponent, mname)] = orig
        setattr(AutonomyComponent, mname, factory(orig))

    AutonomyComponent._sims4_st_patched = True
    return True


def _uninstall_autonomy_component_hooks(target_cls=None):
    for key in list(_ORIG_AUTONOMY_METHODS.keys()):
        cls, mname = key
        if target_cls is not None and cls is not target_cls:
            continue
        orig = _ORIG_AUTONOMY_METHODS.pop(key)
        try:
            setattr(cls, mname, orig)
        except Exception:
            pass
        try:
            cls._sims4_st_patched = False
        except Exception:
            pass


def _is_seating_target_or_affordance(si, aname):
    if "sit" in aname or "seating" in aname:
        return True
    target = getattr(si, "target", None)
    if target is None or getattr(target, "is_sim", False):
        return False
    tname = _object_name(target).lower()
    if any(sub in tname for sub in _SEAT_TAG_SUBSTRINGS):
        return True
    get_tags = getattr(target, "get_tags", None)
    if callable(get_tags):
        try:
            for tag in list(get_tags() or ()):
                tn = _resolve_tag_name(tag)
                if any(sub in tn for sub in _SEAT_TAG_SUBSTRINGS):
                    return True
        except Exception:
            pass
    return False


def _is_autonomous_interaction(si):
    if si is None:
        return False
    autonomy_sources = set()
    social_adj_sources = set()
    try:
        from interactions.context import InteractionSource
        for attr_name in ("AUTONOMY", "GET_COMFORTABLE"):
            src_val = getattr(InteractionSource, attr_name, None)
            if src_val is not None:
                autonomy_sources.add(src_val)
        adj_val = getattr(InteractionSource, "SOCIAL_ADJUSTMENT", None)
        if adj_val is not None:
            social_adj_sources.add(adj_val)
    except Exception:
        pass
    try:
        from interactions.context import InteractionContext
        for attr_name in ("SOURCE_AUTONOMY", "SOURCE_GET_COMFORTABLE"):
            src_val = getattr(InteractionContext, attr_name, None)
            if src_val is not None:
                autonomy_sources.add(src_val)
        adj_val = getattr(InteractionContext, "SOURCE_SOCIAL_ADJUSTMENT", None)
        if adj_val is not None:
            social_adj_sources.add(adj_val)
    except Exception:
        pass
    if not autonomy_sources and not social_adj_sources:
        return False

    ctx = getattr(si, "context", None)
    if ctx is None:
        return False
    src = getattr(ctx, "source", None)
    in_autonomy = src in autonomy_sources
    in_social_adj = src in social_adj_sources
    if not in_autonomy and not in_social_adj:
        return False

    # Preserve core posture / carry safety interactions so Sims never T-pose or drop items
    if getattr(si, "is_carry_interaction", False):
        return False
    aff = getattr(si, "affordance", None)
    aname = str(getattr(aff, "__name__", "") or getattr(si, "__name__", "") or "").lower()
    if aname in ("sim_stand", "sim_standexclusive", "stand") or "posture" in aname:
        return False
    if in_social_adj and not in_autonomy:
        return _is_seating_target_or_affordance(si, aname)
    return True


def _cancel_autonomous_interactions(sim):
    if sim is None:
        return 0
    finishing_type = 0
    try:
        from interactions.interaction_finisher import FinishingType
        finishing_type = getattr(FinishingType, "USER_CANCEL", getattr(FinishingType, "SITUATIONS", 0))
    except Exception:
        pass
    cancelled = 0
    try:
        interactions = list(sim.get_all_running_and_queued_interactions() or ())
    except Exception:
        return 0
    for si in interactions:
        if not _is_autonomous_interaction(si):
            continue
        cancel_fn = getattr(si, "cancel", None)
        if callable(cancel_fn):
            try:
                cancel_fn(finishing_type, cancel_reason_msg="Sims4ST autonomy locked")
                cancelled += 1
            except Exception:
                pass
    return cancelled


def _cancel_comp_autonomy_alarms(comp):
    if comp is None:
        return
    cancel_req = getattr(comp, "cancel_actively_running_full_autonomy_request", None)
    if callable(cancel_req):
        try:
            cancel_req(long_delay=True)
        except TypeError:
            try:
                cancel_req()
            except Exception:
                pass
        except Exception:
            pass
    for attr in ("_destroy_full_autonomy_alarm", "_destroy_get_comfortable_alarm"):
        fn = getattr(comp, attr, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def _apply_autonomy_disabled_state(comp):
    """Set AutonomyState.DISABLED (falling back to LIMITED_ONLY) and return previous state."""
    from autonomy.settings import AutonomyState
    target_state = getattr(AutonomyState, "DISABLED", getattr(AutonomyState, "LIMITED_ONLY", 0))
    prev_state = None
    if hasattr(comp, "get_autonomy_settings") and hasattr(comp, "get_autonomy_settings_group"):
        settings = comp.get_autonomy_settings()
        group = comp.get_autonomy_settings_group()
        prev_state = settings.get_setting(AutonomyState, group)
        if prev_state != target_state:
            settings.set_setting(target_state, group)
    elif hasattr(comp, "get_autonomy_state_setting") and hasattr(comp, "set_autonomy_state_setting"):
        prev_state = comp.get_autonomy_state_setting()
        if prev_state != target_state:
            comp.set_autonomy_state_setting(target_state)
    return prev_state


class SceneAutonomyLock(object):
    """Fully suppresses autonomy (full, subaction, comfort, queued) for participating roleplay Sims."""

    def __init__(self, default_seconds=600, freeze_needs=True, need_fill_interval_s=5.0, autonomy_sweep_interval_s=1.0):
        self.default_seconds = int(default_seconds)
        self.freeze_needs = bool(freeze_needs)
        self.need_fill_interval_s = float(need_fill_interval_s)
        self.autonomy_sweep_interval_s = float(autonomy_sweep_interval_s)
        self._locks = {}  # sim_id -> (expire_ts, prev_autonomy_state, frozen_stat_types)
        self._visit_situations = {}  # sim_id -> situation_id
        self._last_need_fill_ts = 0.0
        self._last_autonomy_sweep_ts = 0.0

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
    def _sim_instance(sim_id):
        sinfo = SceneAutonomyLock._sim_info(sim_id)
        return sinfo.get_sim_instance() if sinfo is not None else None

    @staticmethod
    def _autonomy_component(sim_id):
        sim = SceneAutonomyLock._sim_instance(sim_id)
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

    def _ensure_npc_stay(self, sid):
        try:
            sinfo = self._sim_info(sid)
            if sinfo is None:
                return None
            sit_id = _ensure_visit_situation(sinfo, self._visit_situations.get(sid))
            if sit_id is not None:
                self._visit_situations[sid] = sit_id
            return sit_id
        except Exception:
            return self._visit_situations.get(sid)

    def _suppress_sim_autonomy_runtime(self, sid, capture_prev=False):
        prev_state = None
        try:
            comp = self._autonomy_component(sid)
            if comp is not None:
                prev_state = _apply_autonomy_disabled_state(comp)
                _cancel_comp_autonomy_alarms(comp)
        except Exception:
            pass
        try:
            sim = self._sim_instance(sid)
            if sim is not None:
                _cancel_autonomous_interactions(sim)
        except Exception:
            pass
        return prev_state if capture_prev else None

    def lock_sim(self, sim_id, seconds=None):
        sid = int(sim_id)
        dur = int(seconds) if seconds is not None else self.default_seconds
        now_ts = time.monotonic()
        expire = now_ts + max(5, dur)
        _ACTIVE_AUTONOMY_LOCKS.add(self)
        _install_autonomy_component_hooks()
        if sid in self._locks:
            _, prev_state, frozen = self._locks[sid]
            captured = self._suppress_sim_autonomy_runtime(sid, capture_prev=(prev_state is None))
            if prev_state is None and captured is not None:
                prev_state = captured
            updated_frozen = self._apply_need_protection(sid, frozen)
            self._locks[sid] = (expire, prev_state, updated_frozen)
            self._ensure_npc_stay(sid)
            return True
        prev_state = self._suppress_sim_autonomy_runtime(sid, capture_prev=True)
        if not self._locks:
            self._last_need_fill_ts = now_ts
            self._last_autonomy_sweep_ts = now_ts
        frozen = self._apply_need_protection(sid)
        self._locks[sid] = (expire, prev_state, frozen)
        self._ensure_npc_stay(sid)
        _cancel_bystander_interactions_targeting(set(self._locks.keys()))
        return True

    def unlock_sim(self, sim_id):
        sid = int(sim_id)
        entry = self._locks.pop(sid, None)
        if not self._locks:
            _ACTIVE_AUTONOMY_LOCKS.discard(self)
        sit_id = self._visit_situations.pop(sid, None)
        if sit_id is not None:
            _release_visit_situation(sit_id)
        if entry is None:
            return False
        _, prev_state, frozen = entry
        try:
            comp = self._autonomy_component(sid)
            if comp is not None:
                if prev_state is not None:
                    if hasattr(comp, "get_autonomy_settings") and hasattr(comp, "get_autonomy_settings_group"):
                        comp.get_autonomy_settings().set_setting(prev_state, comp.get_autonomy_settings_group())
                    elif hasattr(comp, "set_autonomy_state_setting"):
                        comp.set_autonomy_state_setting(prev_state)
                start_alarm = getattr(comp, "start_autonomy_alarm", None)
                if callable(start_alarm):
                    try:
                        start_alarm()
                    except Exception:
                        pass
        except Exception:
            pass
        self._release_need_protection(sid, frozen)
        return True

    def unlock_all(self):
        for sid in list(self._locks.keys()):
            self.unlock_sim(sid)
        _ACTIVE_AUTONOMY_LOCKS.discard(self)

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
        if not self._locks:
            return 0

        if now_ts - self._last_autonomy_sweep_ts >= self.autonomy_sweep_interval_s:
            self._last_autonomy_sweep_ts = now_ts
            locked_ids = set(self._locks.keys())
            for sid in list(locked_ids):
                entry = self._locks.get(sid)
                if entry is not None and entry[1] is None:
                    captured = self._suppress_sim_autonomy_runtime(sid, capture_prev=True)
                    if captured is not None:
                        self._locks[sid] = (entry[0], captured, entry[2])
                else:
                    self._suppress_sim_autonomy_runtime(sid, capture_prev=False)
                try:
                    sim = self._sim_instance(sid)
                    if sim is not None:
                        _cancel_leave_interactions(sim)
                except Exception:
                    pass
            _cancel_bystander_interactions_targeting(locked_ids)

        if now_ts - self._last_need_fill_ts < self.need_fill_interval_s:
            return 0
        self._last_need_fill_ts = now_ts
        refreshed = 0
        for sid, entry in list(self._locks.items()):
            expire, prev_state, frozen = entry
            if self.freeze_needs:
                updated_frozen = self._apply_need_protection(sid, frozen)
                self._locks[sid] = (expire, prev_state, updated_frozen)
            self._ensure_npc_stay(sid)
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

    raw_tag = str(target_object_tag or "").strip().lower()
    primary_tokens = [p for p in _TOKEN_SPLIT_RE.split(raw_tag) if p and p not in _STOP_WORDS]
    if not primary_tokens and raw_tag:
        primary_tokens = [raw_tag]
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
        if any(bad in oname for bad in _IGNORED_ACTION_OBJECTS):
            continue
        if any(bad in tn for tn in tag_names for bad in _IGNORED_ACTION_OBJECTS):
            continue
        exact_primary_hit = False
        for tok in primary_tokens:
            if tok in oname or any(tok in tn for tn in tag_names):
                exact_primary_hit = True
                break
        tag_hit = exact_primary_hit
        if not tag_hit:
            for tok in search_tokens:
                if tok in oname or any(tok in tn for tn in tag_names):
                    tag_hit = True
                    break
        if not tag_hit:
            continue
        in_radius_bucket = 0 if dist <= float(radius) else 1
        same_level = getattr(obj, "routing_surface", None) == sim_surface
        has_free = _has_free_slot(obj)
        rank = (not exact_primary_hit, in_radius_bucket, not same_level, not has_free, dist)
        if best_rank is None or rank < best_rank:
            best = obj
            best_rank = rank
    return best


def _is_valid_host_super_si(si):
    if si is None or getattr(si, "is_finishing", False):
        return False
    is_si_super = getattr(si, "is_super", None)
    if is_si_super is False:
        return False
    aff = getattr(si, "affordance", None)
    if is_si_super is None and aff is not None and not getattr(aff, "is_super", True):
        return False
    return True


def _is_host_social_si_ready(si, target_sim):
    if not _is_valid_host_super_si(si):
        return False
    sg = getattr(si, "social_group", None)
    if sg is not None:
        return bool(target_sim in sg)
    if hasattr(si, "social_group"):
        return False
    return bool(getattr(si, "is_running", getattr(si, "running", False)))


def _find_host_social_si(sim, target_sim, require_running=False):
    best_ready = None
    best_queued = None
    for si in list(sim.get_all_running_and_queued_interactions() or ()):
        if not _is_valid_host_super_si(si):
            continue
        if _is_host_social_si_ready(si, target_sim):
            best_ready = si
            break
        si_target = getattr(si, "target", None)
        si_target_sim = getattr(si, "target_sim", None)
        if si_target is target_sim or si_target_sim is target_sim:
            aff = getattr(si, "affordance", None)
            gid = int(getattr(aff, "guid64", 0) or 0)
            if gid == SIM_CHAT_AFFORDANCE_ID or "social" in type(si).__name__.lower():
                if best_queued is None:
                    best_queued = si
    if require_running:
        return best_ready
    return best_ready if best_ready is not None else best_queued


def _make_context(sim, priority_name="high", insert_name="next", pick=None):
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
    prio = pmap.get(str(priority_name).lower(), Priority.High)
    ins = imap.get(str(insert_name).lower(), QueueInsertStrategy.NEXT)
    if pick is not None:
        try:
            return InteractionContext(sim, source, prio, insert_strategy=ins, pick=pick)
        except TypeError:
            pass
    return InteractionContext(sim, source, prio, insert_strategy=ins)


def filter_valid_affordances(params):
    """Return valid/invalid affordance IDs loaded in the running game client."""
    raw_ids = params.get("affordance_ids") or []
    try:
        import services
        from sims4.resources import Types
        inter_mgr = services.get_instance_manager(Types.INTERACTION)
    except Exception:
        return {"ok": True, "available": False, "checked": 0, "valid_ids": [], "invalid_ids": []}
    if inter_mgr is None or not callable(getattr(inter_mgr, "get", None)):
        return {"ok": True, "available": False, "checked": 0, "valid_ids": [], "invalid_ids": []}

    checked = []
    seen = set()
    for raw_aid in raw_ids:
        if len(checked) >= 500:
            break
        try:
            aid = int(raw_aid)
        except Exception:
            continue
        if aid <= 0 or aid in seen:
            continue
        seen.add(aid)
        checked.append(aid)

    valid_ids = []
    invalid_ids = []
    for aid in checked:
        try:
            aff = inter_mgr.get(aid)
        except Exception:
            aff = None
        if aff is not None and not getattr(aff, "cheat", False) and not getattr(aff, "debug", False):
            valid_ids.append(aid)
        else:
            invalid_ids.append(aid)

    return {
        "ok": True,
        "available": True,
        "checked": len(checked),
        "valid_ids": valid_ids,
        "invalid_ids": invalid_ids,
    }


def _make_vector3(x, y, z, template=None):
    try:
        from sims4.math import Vector3
        return Vector3(float(x), float(y), float(z))
    except Exception:
        pass
    if template is not None:
        try:
            return type(template)(float(x), float(y), float(z))
        except Exception:
            pass

    class _SimpleVec3(object):
        def __init__(self, vx, vy, vz):
            self.x = float(vx)
            self.y = float(vy)
            self.z = float(vz)

    return _SimpleVec3(x, y, z)


def _compute_approach_position(sim, target_sim, standoff=1.1):
    tpos = getattr(target_sim, "position", None)
    if tpos is None:
        return None
    spos = getattr(sim, "position", None)
    tx = float(getattr(tpos, "x", 0.0))
    ty = float(getattr(tpos, "y", 0.0))
    tz = float(getattr(tpos, "z", 0.0))
    if spos is not None:
        dx = float(getattr(spos, "x", tx)) - tx
        dz = float(getattr(spos, "z", tz)) - tz
        dist = math.sqrt(dx * dx + dz * dz)
        if dist > float(standoff) + 0.2 and dist > 0.0001:
            scale = float(standoff) / dist
            return _make_vector3(tx + dx * scale, ty, tz + dz * scale, template=tpos)
    fwd = getattr(target_sim, "forward", None)
    if fwd is not None:
        fx = float(getattr(fwd, "x", 0.0))
        fz = float(getattr(fwd, "z", 0.0))
        flen = math.sqrt(fx * fx + fz * fz)
        if flen > 0.0001:
            scale = 0.9 / flen
            return _make_vector3(tx + fx * scale, ty, tz + fz * scale, template=tpos)
    return _make_vector3(tx, ty, tz, template=tpos)


def _compute_retreat_position(sim, target_sim, retreat_dist=3.5):
    tpos = getattr(target_sim, "position", None)
    if tpos is None:
        return None
    spos = getattr(sim, "position", None)
    tx = float(getattr(tpos, "x", 0.0))
    ty = float(getattr(tpos, "y", 0.0))
    tz = float(getattr(tpos, "z", 0.0))
    dist_r = float(retreat_dist)
    if spos is not None:
        dx = float(getattr(spos, "x", tx)) - tx
        dz = float(getattr(spos, "z", tz)) - tz
        dist = math.sqrt(dx * dx + dz * dz)
        if dist >= 0.2:
            scale = max(dist_r, dist + 2.0) / dist
            return _make_vector3(tx + dx * scale, ty, tz + dz * scale, template=tpos)
    fwd = getattr(target_sim, "forward", None)
    if fwd is not None:
        fx = -float(getattr(fwd, "x", 0.0))
        fz = -float(getattr(fwd, "z", 0.0))
        flen = math.sqrt(fx * fx + fz * fz)
        if flen > 0.0001:
            scale = dist_r / flen
            return _make_vector3(tx + fx * scale, ty, tz + fz * scale, template=tpos)
    return _make_vector3(tx + dist_r, ty, tz, template=tpos)


def _snap_position_y(pos, routing_surface):
    if pos is None or routing_surface is None:
        return pos
    try:
        import services
        ts = getattr(services, "terrain_service", None)
        t_obj = None
        if callable(ts):
            t_svc = ts()
            if t_svc is not None and callable(getattr(t_svc, "terrain_object", None)):
                t_obj = t_svc.terrain_object()
        elif ts is not None and callable(getattr(ts, "terrain_object", None)):
            t_obj = ts.terrain_object()
        height_fn = getattr(t_obj, "get_routing_surface_height_at", None) if t_obj is not None else None
        if callable(height_fn):
            h = height_fn(float(pos.x), float(pos.z), routing_surface)
            if isinstance(h, (int, float)) and not isinstance(h, bool):
                return _make_vector3(pos.x, h, pos.z, template=pos)
    except Exception:
        pass
    return pos


def _compute_meeting_positions(sim_a, sim_b, separation=1.1):
    apos = getattr(sim_a, "position", None)
    bpos = getattr(sim_b, "position", None)
    asurf = getattr(sim_a, "routing_surface", None)
    bsurf = getattr(sim_b, "routing_surface", None)
    if apos is None or bpos is None:
        return None, None, bsurf or asurf

    ax = float(getattr(apos, "x", 0.0))
    ay = float(getattr(apos, "y", 0.0))
    az = float(getattr(apos, "z", 0.0))
    bx = float(getattr(bpos, "x", 0.0))
    by = float(getattr(bpos, "y", 0.0))
    bz = float(getattr(bpos, "z", 0.0))

    same_surface = (asurf is not None and bsurf is not None and asurf == bsurf) or (asurf is None or bsurf is None)
    shared_surface = asurf if (asurf is not None and same_surface) else (bsurf or asurf)
    if same_surface:
        mid = _make_vector3((ax + bx) * 0.5, (ay + by) * 0.5, (az + bz) * 0.5, template=bpos)
    else:
        mid = _make_vector3(bx, by, bz, template=bpos)

    mid = _snap_position_y(mid, shared_surface)
    try:
        import placement
        start_loc = placement.create_starting_location(position=mid, routing_surface=shared_surface)
        fgl_ctx = placement.create_fgl_context_for_sim(start_loc, sim_a)
        fgl_res = placement.find_good_location(fgl_ctx)
        if fgl_res and fgl_res[0] is not None:
            mid = _snap_position_y(fgl_res[0], shared_surface)
    except Exception:
        pass

    dx = bx - ax
    dz = bz - az
    dist = math.sqrt(dx * dx + dz * dz)
    if dist < 0.05:
        ux, uz = 1.0, 0.0
    else:
        ux, uz = dx / dist, dz / dist

    half = float(separation) * 0.5
    mx = float(getattr(mid, "x", (ax + bx) * 0.5))
    my = float(getattr(mid, "y", by))
    mz = float(getattr(mid, "z", (az + bz) * 0.5))
    pos_a = _snap_position_y(_make_vector3(mx - ux * half, my, mz - uz * half, template=bpos), shared_surface)
    pos_b = _snap_position_y(_make_vector3(mx + ux * half, my, mz + uz * half, template=bpos), shared_surface)
    return pos_a, pos_b, shared_surface


def _make_terrain_point_and_pick(
    sim,
    target_sim,
    pick_type,
    retreat=False,
    override_pos=None,
    override_surface=None,
):
    if override_pos is not None:
        pos = override_pos
    else:
        pos = (
            _compute_retreat_position(sim, target_sim)
            if retreat
            else _compute_approach_position(sim, target_sim)
        )
    if pos is None:
        return None, None
    routing_surface = (
        override_surface
        if override_surface is not None
        else (getattr(target_sim, "routing_surface", None) or getattr(sim, "routing_surface", None))
    )
    pos = _snap_position_y(pos, routing_surface)
    try:
        import placement
        start_loc = placement.create_starting_location(position=pos, routing_surface=routing_surface)
        fgl_ctx = placement.create_fgl_context_for_sim(start_loc, sim)
        fgl_res = placement.find_good_location(fgl_ctx)
        if fgl_res and fgl_res[0] is not None:
            pos = _snap_position_y(fgl_res[0], routing_surface)
    except Exception:
        pass

    terrain_pt = None
    try:
        from objects.terrain import TerrainPoint
        create_fn = getattr(TerrainPoint, "create_for_position_and_orientation", None)
        if callable(create_fn):
            terrain_pt = create_fn(pos, routing_surface)
        if terrain_pt is None:
            import routing
            loc = routing.Location(pos, None, routing_surface)
            terrain_pt = TerrainPoint(loc)
    except Exception:
        terrain_pt = None

    level = 0
    try:
        level = int(getattr(routing_surface, "secondary_id", 0) or 0)
    except Exception:
        level = 0

    lot_id = 0
    try:
        import services
        on_lot = True
        active_lot_fn = getattr(services, "active_lot", None)
        if callable(active_lot_fn):
            lot = active_lot_fn()
            if lot is not None and callable(getattr(lot, "is_position_on_lot", None)):
                on_lot = bool(lot.is_position_on_lot(pos))
        if on_lot:
            lot_id_fn = getattr(services, "active_lot_id", None)
            if callable(lot_id_fn):
                lot_id = int(lot_id_fn() or 0)
    except Exception:
        lot_id = 0

    pick = None
    try:
        from server.pick_info import PickInfo
        try:
            pick = PickInfo(
                pick_type=pick_type,
                target=terrain_pt,
                location=pos,
                routing_surface=routing_surface,
                lot_id=lot_id,
                level=level,
            )
        except TypeError:
            pick = PickInfo(
                pick_type=pick_type,
                target=terrain_pt,
                location=pos,
                routing_surface=routing_surface,
            )
    except Exception:
        pick = None

    return terrain_pt, pick


def _compute_object_approach_position(sim, target_obj, standoff=1.2, side_offset=0.0):
    opos = getattr(target_obj, "position", None)
    if opos is None:
        return None
    spos = getattr(sim, "position", None)
    ox = float(getattr(opos, "x", 0.0))
    oy = float(getattr(opos, "y", 0.0))
    oz = float(getattr(opos, "z", 0.0))
    if spos is not None:
        dx = float(getattr(spos, "x", ox)) - ox
        dz = float(getattr(spos, "z", oz)) - oz
        dist = math.sqrt(dx * dx + dz * dz)
        if dist >= 0.05:
            ux, uz = dx / dist, dz / dist
        else:
            ux, uz = 0.0, 1.0
    else:
        ux, uz = 0.0, 1.0
    px, pz = -uz, ux
    tx = ox + ux * float(standoff) + px * float(side_offset)
    tz = oz + uz * float(standoff) + pz * float(side_offset)
    surface = getattr(target_obj, "routing_surface", None) or getattr(sim, "routing_surface", None)
    return _snap_position_y(_make_vector3(tx, oy, tz, template=opos), surface)


def _dispatch_walk_to_object(sim, target_obj, inter_mgr, priority_name="high", insert_name="next", side_offset=0.0):
    if inter_mgr is None or target_obj is None:
        return False, "failed", "walk_unavailable", None
    pos = _compute_object_approach_position(sim, target_obj, side_offset=side_offset)
    if pos is None:
        return False, "failed", "object_position_unavailable", None
    routing_surface = getattr(target_obj, "routing_surface", None) or getattr(sim, "routing_surface", None)
    return _dispatch_walk_to_sim(
        sim,
        target_obj,
        inter_mgr,
        priority_name=priority_name,
        insert_name=insert_name,
        override_pos=pos,
        override_surface=routing_surface,
    )


def _dispatch_walk_to_sim(
    sim,
    target_sim,
    inter_mgr,
    priority_name="high",
    insert_name="next",
    retreat=False,
    override_pos=None,
    override_surface=None,
):
    if inter_mgr is None or target_sim is None:
        return False, "failed", "walk_unavailable", None
    order = (TERRAIN_GOHERE_AFFORDANCE_ID, TERRAIN_GONEAR_AFFORDANCE_ID)
    aff_cands = []
    for cid in order:
        cand = inter_mgr.get(cid)
        if cand is not None:
            aff_cands.append(cand)
    if not aff_cands:
        return False, "failed", "walk_unavailable", None

    try:
        from server.pick_info import PickType
        pick_types = (PickType.PICK_TERRAIN, PickType.PICK_FLOOR)
    except Exception:
        pick_types = (6, 5)

    last_reason = None
    for aff in aff_cands:
        for ptype in pick_types:
            terrain_pt, pick = _make_terrain_point_and_pick(
                sim,
                target_sim,
                ptype,
                retreat=retreat,
                override_pos=override_pos,
                override_surface=override_surface,
            )
            if terrain_pt is None:
                last_reason = "terrain_point_unavailable"
                continue
            ctx = _make_context(sim, priority_name=priority_name, insert_name=insert_name, pick=pick)
            try:
                res = sim.push_super_affordance(aff, terrain_pt, ctx)
            except Exception:
                last_reason = "walk_push_error"
                continue
            if res:
                return True, "queued", None, aff
            last_reason = _reject_reason(res, "push_rejected")
    return False, "failed", last_reason or "walk_unavailable", None


def _is_walk_away_action(act, aff_id, affordance, has_other_target_sim):
    if not has_other_target_sim:
        return False
    act_type = str(act.get("action_type") or "").lower()
    if act_type == "walk_away_from_sim":
        return True
    intent = str(act.get("intent") or "").strip().lower()
    has_away_phrase = any(phrase in intent for phrase in _WALK_AWAY_PHRASES) if intent else False
    try:
        aid_int = int(aff_id or 0)
    except (TypeError, ValueError):
        aid_int = 0
    if aid_int == TERRAIN_GOHERE_AFFORDANCE_ID and act_type != "walk_to_sim" and has_away_phrase:
        return True
    if affordance is None and has_away_phrase:
        return True
    return False


def _is_walk_to_sim_action(act, aff_id, affordance, has_other_target_sim):
    if not has_other_target_sim:
        return False
    if str(act.get("action_type") or "").lower() == "walk_to_sim":
        return True
    try:
        aid_int = int(aff_id or 0)
    except (TypeError, ValueError):
        aid_int = 0
    if aid_int in (TERRAIN_GONEAR_AFFORDANCE_ID, TERRAIN_GOHERE_AFFORDANCE_ID):
        return True
    if affordance is not None:
        return False
    intent = str(act.get("intent") or "").strip().lower()
    if not intent:
        return False
    raw_tokens = set(_split_tokens(intent))
    for tok in list(raw_tokens):
        for root in _normalize_action_token(tok):
            if root in _EXPLICIT_SOCIAL_VERBS:
                return False
    for phrase in _WALK_TO_SIM_PHRASES:
        if phrase in intent:
            return True
    for tok in raw_tokens:
        for root in _normalize_action_token(tok):
            if root in _WALK_TO_SIM_PRIMARY_TOKENS:
                return True
    return False


def _reject_reason(res, default_reason="push_rejected"):
    if res is None:
        return default_reason
    t_res = getattr(res, "test_result", None)
    reason = getattr(t_res, "reason", None) if t_res is not None else getattr(res, "reason", None)
    return str(reason) if reason else default_reason


def _make_aop(affordance, target, sa, si, **kwargs):
    from interactions.aop import AffordanceObjectPair
    if kwargs:
        try:
            return AffordanceObjectPair(affordance, target, sa, si, **kwargs)
        except TypeError:
            pass
    return AffordanceObjectPair(affordance, target, sa, si)


def _clear_social_group_lockout(host_si, affordance):
    sg = getattr(host_si, "social_group", None)
    reg = getattr(sg, "_mixer_lock_out_registry", None)
    if isinstance(reg, dict) and affordance in reg:
        reg.pop(affordance, None)
        return True
    return False


def _bypass_execute_time_tests(exec_res, affordance=None):
    inst = getattr(exec_res, "interaction", None)
    if inst is None:
        return False
    test_result_cls = None
    true_res = True
    try:
        from event_testing.results import TestResult
        test_result_cls = TestResult
        true_res = getattr(TestResult, "TRUE", None)
        if true_res is None:
            true_res = TestResult(True)
    except Exception:
        test_result_cls = None
        true_res = True

    def _fail_result(reason):
        if test_result_cls is not None:
            try:
                return test_result_cls(False, reason)
            except Exception:
                return False
        return False

    def _forced_test(*args, **kwargs):
        if getattr(inst, "is_finishing", False):
            return _fail_result("interaction_finishing")
        if getattr(inst, "sim", None) is None:
            return _fail_result("no_sim")
        host_si = getattr(inst, "super_interaction", None)
        if host_si is not None and getattr(host_si, "is_finishing", False):
            return _fail_result("host_si_finishing")
        return true_res

    try:
        setattr(inst, "test", _forced_test)
        return True
    except Exception:
        return False


def _attach_cancel_diagnostics(res, affordance, sim=None, target=None, forced=False, initial_reason=None):
    inst = getattr(res, "interaction", None)
    if inst is None:
        return False
    reg_cb = getattr(inst, "register_on_finishing_callback", None)
    if not callable(reg_cb):
        return False

    sim_id = int(getattr(sim, "sim_id", 0) or 0) if sim is not None else 0
    target_id = int(getattr(target, "sim_id", 0) or 0) if target is not None else 0
    aff_name = str(getattr(affordance, "__name__", "") or "")
    aff_gid = int(getattr(affordance, "guid64", 0) or 0)

    def _on_finish(finished_inst):
        finisher = getattr(finished_inst, "_finisher", None)
        ftype = getattr(finished_inst, "finishing_type", None)
        if ftype is None and finisher is not None:
            ftype = getattr(finisher, "finishing_type", None)
        if ftype is None:
            return
        fname = str(getattr(ftype, "name", ftype))
        if "NATURAL" in fname.upper():
            return
        reason_msg = getattr(finished_inst, "cancel_reason_msg", None)
        if not reason_msg and finisher is not None:
            reason_msg = getattr(finisher, "cancel_reason_msg", None)
        log_warn(
            "mixer_finished_abnormally sim={} target={} aff={}({}) forced={} finishing_type={} cancel_reason={} initial_reject={}".format(
                sim_id,
                target_id,
                aff_name,
                aff_gid,
                bool(forced),
                fname,
                reason_msg or "",
                initial_reason or "",
            )
        )

    try:
        reg_cb(_on_finish)
        return True
    except Exception:
        return False


def _push_mixer_on_host(host_si, affordance, target, context, allow_force_execute=False):
    sa = getattr(host_si, "affordance", None)
    aop_kwargs = {}
    if allow_force_execute:
        _clear_social_group_lockout(host_si, affordance)
        aop_kwargs["skip_safe_tests"] = True
        aop_kwargs["skip_test_on_execute"] = True
    aop = _make_aop(affordance, target, sa, host_si, **aop_kwargs)
    res = aop.test_and_execute(context)
    if res:
        _attach_cancel_diagnostics(
            res,
            affordance,
            sim=getattr(context, "sim", None),
            target=target,
            forced=False,
        )
        return True, None
    err = _reject_reason(res, "mixer_rejected")
    if allow_force_execute:
        exec_fn = getattr(aop, "execute", None)
        if callable(exec_fn):
            try:
                exec_res = exec_fn(context)
                if exec_res:
                    _bypass_execute_time_tests(exec_res, affordance=affordance)
                    _attach_cancel_diagnostics(
                        exec_res,
                        affordance,
                        sim=getattr(context, "sim", None),
                        target=target,
                        forced=True,
                        initial_reason=err,
                    )
                    log_info(
                        "mixer_forced aff={}({}) target={} initial_reject={}".format(
                            getattr(affordance, "__name__", ""),
                            int(getattr(affordance, "guid64", 0) or 0),
                            int(getattr(target, "sim_id", 0) or 0),
                            err,
                        )
                    )
                    return True, None
            except Exception:
                pass
        push_fn = getattr(host_si, "push_mixer_interaction", None)
        if callable(push_fn):
            try:
                push_res = push_fn(affordance, target=target)
                if push_res:
                    _bypass_execute_time_tests(push_res, affordance=affordance)
                    _attach_cancel_diagnostics(
                        push_res,
                        affordance,
                        sim=getattr(context, "sim", None),
                        target=target,
                        forced=True,
                        initial_reason=err,
                    )
                    log_info(
                        "mixer_forced aff={}({}) target={} initial_reject={}".format(
                            getattr(affordance, "__name__", ""),
                            int(getattr(affordance, "guid64", 0) or 0),
                            int(getattr(target, "sim_id", 0) or 0),
                            err,
                        )
                    )
                    return True, None
            except Exception:
                pass
    return False, err


def _try_native_social_mixer_aop(affordance, target, chat_aff, context, allow_force_execute=False):
    if chat_aff is None:
        return False, "mixer_failed", "no_social_host"
    aop_kwargs = {"push_super_on_prepare": True}
    if allow_force_execute:
        aop_kwargs["skip_safe_tests"] = True
        aop_kwargs["skip_test_on_execute"] = True
    aop = _make_aop(affordance, target, chat_aff, None, **aop_kwargs)
    res = aop.test_and_execute(context)
    if res:
        _attach_cancel_diagnostics(
            res,
            affordance,
            sim=getattr(context, "sim", None),
            target=target,
            forced=False,
        )
        return True, "mixer_queued", None
    err = _reject_reason(res, "mixer_rejected")
    if allow_force_execute:
        exec_fn = getattr(aop, "execute", None)
        if callable(exec_fn):
            try:
                exec_res = exec_fn(context)
                if exec_res:
                    _bypass_execute_time_tests(exec_res, affordance=affordance)
                    _attach_cancel_diagnostics(
                        exec_res,
                        affordance,
                        sim=getattr(context, "sim", None),
                        target=target,
                        forced=True,
                        initial_reason=err,
                    )
                    log_info(
                        "mixer_forced aff={}({}) target={} initial_reject={}".format(
                            getattr(affordance, "__name__", ""),
                            int(getattr(affordance, "guid64", 0) or 0),
                            int(getattr(target, "sim_id", 0) or 0),
                            err,
                        )
                    )
                    return True, "mixer_forced", None
            except Exception:
                pass
    return False, "mixer_failed", err


def _normalize_action_token(tok):
    """Return candidate base verb roots for an English action token."""
    t = str(tok or "").strip().lower()
    if not t:
        return []
    roots = [t]
    if len(t) > 4 and t.endswith("ing"):
        stem = t[:-3]
        roots.append(stem)
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            roots.append(stem[:-1])
        roots.append(stem + "e")
    elif len(t) > 3 and t.endswith("ed"):
        stem = t[:-2]
        roots.append(stem)
        if len(stem) >= 2 and stem[-1] == stem[-2]:
            roots.append(stem[:-1])
        roots.append(t[:-1])
    elif len(t) > 4 and t.endswith("es"):
        roots.append(t[:-2])
        roots.append(t[:-1])
    elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        roots.append(t[:-1])
    dedup = []
    seen = set()
    for r in roots:
        if r and len(r) >= 2 and r not in seen:
            seen.add(r)
            dedup.append(r)
    return dedup


def _social_stem_tokens(text):
    tokens = []
    for tok in _split_tokens(text or ""):
        if tok in _AGE_AND_NOISE_TOKENS or tok in _SOCIAL_STRUCTURAL_TOKENS:
            continue
        tokens.append(tok)
    return tokens


def _get_loaded_social_affordances(inter_mgr):
    if inter_mgr is None:
        return []
    types_map = getattr(inter_mgr, "types", None)
    if not isinstance(types_map, dict):
        return []
    mgr_id = id(inter_mgr)
    size = len(types_map)
    if _SOCIAL_INDEX_CACHE["mgr_id"] == mgr_id and _SOCIAL_INDEX_CACHE["size"] == size:
        return _SOCIAL_INDEX_CACHE["items"]
    items = []
    for aff in list(types_map.values()):
        if aff is None:
            continue
        if getattr(aff, "cheat", False) or getattr(aff, "debug", False):
            continue
        gid = int(getattr(aff, "guid64", 0) or 0)
        if not gid or gid == SIM_CHAT_AFFORDANCE_ID:
            continue
        aname = str(getattr(aff, "__name__", "") or "")
        if not aname:
            continue
        lname = aname.lower()
        if "sim_chat" in lname:
            continue
        cls_low = type(aff).__name__.lower()
        is_super = bool(getattr(aff, "is_super", True))
        if is_super and "social" not in cls_low and "social" not in lname:
            continue
        stem_tokens = frozenset(_social_stem_tokens(aname))
        items.append((aff, gid, aname, lname, set(_split_tokens(aname)), stem_tokens))
    _SOCIAL_INDEX_CACHE["mgr_id"] = mgr_id
    _SOCIAL_INDEX_CACHE["size"] = size
    _SOCIAL_INDEX_CACHE["items"] = items
    return items


def _expand_social_tokens(intent, req_name=""):
    raw_stems = _social_stem_tokens(intent or "") + _social_stem_tokens(req_name or "")
    primary = []
    primary_seen = set()
    for tok in raw_stems:
        for root in _normalize_action_token(tok):
            if root in _SOCIAL_STRUCTURAL_TOKENS or root in _AGE_AND_NOISE_TOKENS:
                continue
            if root not in primary_seen:
                primary_seen.add(root)
                primary.append(root)

    synonyms = []
    syn_seen = set()
    for tok in list(primary):
        if tok in _SOCIAL_INTENT_SYNONYMS:
            for syn in _SOCIAL_INTENT_SYNONYMS[tok]:
                if syn not in primary_seen and syn not in syn_seen:
                    syn_seen.add(syn)
                    synonyms.append(syn)
        else:
            for key, syns in _SOCIAL_INTENT_SYNONYMS.items():
                if len(key) >= 3 and tok.startswith(key):
                    if key not in primary_seen and key not in syn_seen:
                        syn_seen.add(key)
                        synonyms.append(key)
                    for syn in syns:
                        if syn not in primary_seen and syn not in syn_seen:
                            syn_seen.add(syn)
                            synonyms.append(syn)
    return primary, synonyms


def _find_live_social_affordances(
    sim,
    target_sim,
    requested_affordance=None,
    intent=None,
    sim_info=None,
    inter_mgr=None,
):
    if inter_mgr is None:
        try:
            import services
            from sims4.resources import Types
            inter_mgr = services.get_instance_manager(Types.INTERACTION)
        except Exception:
            return []
    req_gid = int(getattr(requested_affordance, "guid64", 0) or 0) if requested_affordance is not None else 0
    req_name = str(getattr(requested_affordance, "__name__", "") or "") if requested_affordance is not None else ""
    primary_tokens, synonym_tokens = _expand_social_tokens(intent, req_name)
    if not primary_tokens and not synonym_tokens:
        return []
    primary_set = set(primary_tokens)
    desired_set = primary_set | set(synonym_tokens)
    allow_greeting = bool(desired_set.intersection(("wave", "greet", "hello")))
    allow_wedding = bool(desired_set.intersection(("wedding", "propose", "marry")))
    allow_sit_intimate = bool(desired_set.intersection(("sit", "cuddle")))
    allow_paired_dance = "dance" in desired_set
    allow_blow_kiss = "blow" in primary_set
    allow_kiss_hands = bool(primary_set.intersection(("hand", "hands")))

    sinfo = sim_info or getattr(sim, "sim_info", None)
    age_val = getattr(sinfo, "age", None) if sinfo is not None else None
    age_str = str(getattr(age_val, "name", age_val or "")).upper()
    is_yae = age_str in ("YOUNGADULT", "ADULT", "ELDER")
    is_ct = age_str in ("CHILD", "TEEN")
    is_toddler = age_str == "TODDLER"

    scored = []
    for entry in _get_loaded_social_affordances(inter_mgr):
        aff, gid, aname, lname, token_set, stem_tokens = entry
        if requested_affordance is not None and (aff is requested_affordance or (req_gid and gid == req_gid)):
            continue
        if any(bad in lname and bad.strip("_") not in desired_set for bad in _BAD_SOCIAL_TOKENS):
            continue
        if lname.endswith("_auto") or "_auto_" in lname:
            continue
        if not allow_greeting and "greeting" in lname:
            continue
        if not allow_wedding and ("wedding" in lname or "propose" in lname):
            continue
        if not allow_sit_intimate and ("sitintimate" in lname or "sittogether" in lname):
            continue
        if not allow_paired_dance and "paireddancing" in lname:
            continue
        if not stem_tokens:
            continue

        stem_joined = "".join(stem_tokens)
        match_score = 0
        for kw in primary_tokens:
            if kw in stem_tokens:
                match_score += 40
            elif len(kw) >= 3 and (any(kw in st for st in stem_tokens) or kw in stem_joined):
                match_score += 28
        for kw in synonym_tokens:
            if kw in stem_tokens:
                match_score += 24
            elif len(kw) >= 4 and (any(kw in st for st in stem_tokens) or kw in stem_joined):
                match_score += 14
        if match_score <= 0:
            continue

        score = match_score
        if not allow_blow_kiss and ("blowakiss" in lname or "blowkiss" in lname):
            score -= 12
        if not allow_kiss_hands and "kisshands" in lname:
            score -= 12
        if "alwayson" in lname:
            score += 6
        if "nomoodtest" in lname or "lowscore" in lname:
            score += 4
        if "targeted" in lname or "mixer_social" in lname:
            score += 2
        if "middlescore" in lname:
            score -= 2
        if "highscore" in lname:
            score -= 4
        if age_str:
            if is_yae:
                if "yae" in token_set or "ctyae" in token_set:
                    score += 3
                if token_set.intersection(("ct", "child", "childonly", "toddler", "toddleronly")):
                    score -= 8
            elif is_ct:
                if "ct" in token_set or "ctyae" in token_set:
                    score += 3
                if token_set.intersection(("yae", "toddler", "toddleronly")):
                    score -= 8
            elif is_toddler:
                if "toddler" in token_set or "toddleronly" in token_set:
                    score += 3
                if token_set.intersection(("yae", "ct", "ctyae")):
                    score -= 8
        scored.append((score, aname, aff))

    scored.sort(key=lambda item: (-item[0], item[1].lower()))
    return [aff for _, _, aff in scored[:6]]


def _kiss_sibling_affordances(affordance, inter_mgr):
    """Return FirstKiss <-> Kiss native sibling affordances so kiss gating adapts seamlessly."""
    if affordance is None or inter_mgr is None:
        return []
    gid = int(getattr(affordance, "guid64", 0) or 0)
    if gid in _ROMANTIC_LIP_KISS_IDS:
        target_ids = (FIRST_KISS_AFFORDANCE_ID,) if gid == KISS_AFFORDANCE_ID else (FIRST_KISS_AFFORDANCE_ID, KISS_AFFORDANCE_ID)
    elif gid == FIRST_KISS_AFFORDANCE_ID:
        target_ids = (KISS_AFFORDANCE_ID,)
    else:
        return []
    out = []
    for cid in target_ids:
        cand = inter_mgr.get(cid)
        if cand is not None and cand is not affordance:
            out.append(cand)
    return out


class PendingMixerQueue(object):
    """Defers social mixers until sim_Chat is actively running on the Sim."""

    def __init__(self, poll_interval_s=0.25, on_dispatched=None):
        self._pending = {}  # sim_id -> list of entry dicts (FIFO)
        self._poll_interval_s = float(poll_interval_s)
        self._on_dispatched = on_dispatched

    def enqueue(
        self,
        sim_id,
        target_sim_id,
        affordance_id,
        intent=None,
        fallback_ids=None,
        priority="high",
        insert_strategy="next",
        ttl_seconds=25.0,
    ):
        now_ts = time.monotonic()
        sid = int(sim_id)
        entry = {
            "sim_id": sid,
            "target_sim_id": int(target_sim_id),
            "affordance_id": int(affordance_id or 0),
            "intent": intent,
            "fallback_ids": [int(fid) for fid in (fallback_ids or ()) if fid],
            "priority": priority or "high",
            "insert_strategy": insert_strategy or "next",
            "expire_ts": now_ts + float(ttl_seconds),
            "next_try_ts": now_ts + 0.15,
            "attempts": 0,
        }
        queue_list = self._pending.get(sid)
        if not isinstance(queue_list, list):
            queue_list = []
            self._pending[sid] = queue_list
        queue_list.append(entry)

    def clear(self):
        self._pending.clear()

    def pending_count(self):
        total = 0
        for q in self._pending.values():
            total += len(q) if isinstance(q, list) else 1
        return total

    def tick(self, now=None):
        if not self._pending:
            return 0
        now_ts = time.monotonic() if now is None else float(now)
        try:
            import services
            from sims4.resources import Types
            sim_mgr = services.sim_info_manager()
            inter_mgr = services.get_instance_manager(Types.INTERACTION)
        except Exception:
            return 0
        if sim_mgr is None or inter_mgr is None:
            return 0

        dispatched = 0
        for sid, queue_list in list(self._pending.items()):
            if not isinstance(queue_list, list) or not queue_list:
                self._pending.pop(sid, None)
                continue
            entry = queue_list[0]
            if now_ts >= entry["expire_ts"]:
                queue_list.pop(0)
                if not queue_list:
                    self._pending.pop(sid, None)
                log_warn(
                    "pending_mixer_expired sim={} target={} aff={} intent={}".format(
                        entry["sim_id"],
                        entry["target_sim_id"],
                        entry["affordance_id"],
                        entry.get("intent") or "",
                    )
                )
                continue
            if now_ts < entry["next_try_ts"]:
                continue
            entry["next_try_ts"] = now_ts + self._poll_interval_s

            sim_info = sim_mgr.get(int(entry["sim_id"]))
            target_info = sim_mgr.get(int(entry["target_sim_id"]))
            sim = sim_info.get_sim_instance() if sim_info is not None else None
            target_sim = target_info.get_sim_instance() if target_info is not None else None
            if sim is None or target_sim is None:
                self._pending.pop(sid, None)
                continue

            host_si = _find_host_social_si(sim, target_sim, require_running=True)
            if host_si is None:
                if _find_host_social_si(sim, target_sim, require_running=False) is None and entry["attempts"] == 0:
                    chat_aff = inter_mgr.get(SIM_CHAT_AFFORDANCE_ID)
                    if chat_aff is not None:
                        try:
                            ctx = _make_context(sim, entry["priority"], entry["insert_strategy"])
                            sim.push_super_affordance(chat_aff, target_sim, ctx)
                        except Exception:
                            pass
                    entry["attempts"] += 1
                continue

            ctx = _make_context(sim, entry["priority"], entry["insert_strategy"])
            primary = inter_mgr.get(int(entry["affordance_id"])) if entry["affordance_id"] else None
            pushed = False
            actual_aff = primary
            if primary is not None:
                try:
                    ok_mix, _err = _push_mixer_on_host(
                        host_si,
                        primary,
                        target_sim,
                        ctx,
                        allow_force_execute=False,
                    )
                except Exception:
                    ok_mix = False
                if ok_mix:
                    pushed = True

            # Try native FirstKiss <-> Kiss sibling BEFORE forcing primary
            if not pushed and primary is not None:
                for sib in _kiss_sibling_affordances(primary, inter_mgr):
                    try:
                        ok_sib, _err_sib = _push_mixer_on_host(
                            host_si,
                            sib,
                            target_sim,
                            ctx,
                            allow_force_execute=False,
                        )
                    except Exception:
                        ok_sib = False
                    if ok_sib:
                        pushed = True
                        actual_aff = sib
                        break

            # Force-execute primary before trying unrelated fallbacks
            if not pushed and primary is not None:
                try:
                    ok_mix, _err = _push_mixer_on_host(
                        host_si,
                        primary,
                        target_sim,
                        ctx,
                        allow_force_execute=True,
                    )
                except Exception:
                    ok_mix = False
                if ok_mix:
                    pushed = True
                    actual_aff = primary

            if not pushed:
                raw_cands = []
                for fid in entry.get("fallback_ids") or ():
                    fb_aff = inter_mgr.get(int(fid))
                    if fb_aff is not None:
                        raw_cands.append(fb_aff)
                raw_cands.extend(
                    _find_live_social_affordances(
                        sim,
                        target_sim,
                        requested_affordance=primary,
                        intent=entry.get("intent"),
                        sim_info=sim_info,
                        inter_mgr=inter_mgr,
                    )
                )
                primary_gid = int(getattr(primary, "guid64", 0) or 0) if primary is not None else 0
                candidates = []
                seen_keys = set()
                if primary is not None:
                    seen_keys.add(primary_gid if primary_gid else id(primary))
                for cand in raw_cands:
                    if cand is None:
                        continue
                    cgid = int(getattr(cand, "guid64", 0) or 0)
                    key = cgid if cgid else id(cand)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        candidates.append(cand)

                for allow_force in (False, True):
                    for cand in candidates:
                        try:
                            ok_mix, _err = _push_mixer_on_host(
                                host_si,
                                cand,
                                target_sim,
                                ctx,
                                allow_force_execute=allow_force,
                            )
                        except Exception:
                            ok_mix = False
                        if ok_mix:
                            pushed = True
                            actual_aff = cand
                            break
                    if pushed:
                        break

            if pushed:
                queue_list.pop(0)
                if not queue_list:
                    self._pending.pop(sid, None)
                dispatched += 1
                disp_gid = int(getattr(actual_aff, "guid64", 0) or entry["affordance_id"])
                disp_name = str(getattr(actual_aff, "__name__", "") or "")
                if self._on_dispatched is not None:
                    try:
                        self._on_dispatched(entry["sim_id"], disp_gid, entry["affordance_id"])
                    except Exception:
                        pass
                log_info(
                    "pending_mixer_dispatched sim={} target={} aff={}({}) requested={} attempts={}".format(
                        entry["sim_id"],
                        entry["target_sim_id"],
                        disp_name,
                        disp_gid,
                        entry["affordance_id"],
                        entry["attempts"],
                    )
                )
            else:
                entry["attempts"] += 1
                if entry["attempts"] >= 12:
                    queue_list.pop(0)
                    if not queue_list:
                        self._pending.pop(sid, None)
                    log_warn(
                        "pending_mixer_exhausted sim={} target={} aff={} intent={}".format(
                            entry["sim_id"],
                            entry["target_sim_id"],
                            entry["affordance_id"],
                            entry.get("intent") or "",
                        )
                    )
        return dispatched


def _part_and_overlapping_ids(part):
    ids = {id(part)}
    get_ov = getattr(part, "get_overlapping_parts", None)
    if callable(get_ov):
        try:
            for op in (get_ov() or ()):
                if op is not None:
                    ids.add(id(op))
        except Exception:
            pass
    return ids


def _collect_busy_parts_and_adjacent(target, sim=None, claimed_parts=None):
    parts = list(getattr(target, "parts", None) or ())
    part_by_id = {id(p): p for p in parts}
    busy_ids = set(claimed_parts or ())
    occupied_parts = []

    for p in parts:
        pid = id(p)
        if pid in busy_ids:
            occupied_parts.append(p)
            continue
        is_mine = False
        in_use_by = getattr(p, "in_use_by", None)
        if sim is not None and callable(in_use_by):
            try:
                is_mine = bool(in_use_by(sim))
            except Exception:
                is_mine = False
        if bool(getattr(p, "in_use", False)) and not is_mine:
            busy_ids.update(_part_and_overlapping_ids(p))
            occupied_parts.append(p)
            continue
        get_users = getattr(p, "get_users", None)
        if callable(get_users):
            try:
                users = get_users(sims_only=True) or ()
                if any(u is not None and u is not sim for u in users):
                    busy_ids.update(_part_and_overlapping_ids(p))
                    occupied_parts.append(p)
                    continue
            except Exception:
                pass
        if sim is not None and not is_mine:
            may_res = getattr(p, "may_reserve", None)
            if callable(may_res):
                try:
                    if not may_res(sim):
                        busy_ids.add(pid)
                except Exception:
                    pass

    # Detect parts already targeted by other Sims' running or queued interactions (across turns)
    try:
        import services
        sim_mgr = services.sim_info_manager()
        other_sims = []
        inst_gen = getattr(sim_mgr, "instanced_sims_gen", None)
        if callable(inst_gen):
            other_sims = list(inst_gen() or ())
        elif hasattr(sim_mgr, "values"):
            for sinfo in list(sim_mgr.values() or ()):
                if hasattr(sinfo, "get_sim_instance"):
                    inst = sinfo.get_sim_instance()
                    if inst is not None:
                        other_sims.append(inst)
        for other_sim in other_sims:
            if other_sim is None or other_sim is sim:
                continue
            get_q = getattr(other_sim, "get_all_running_and_queued_interactions", None)
            if not callable(get_q):
                continue
            for si in list(get_q() or ()):
                si_target = getattr(si, "target", None)
                if si_target is None:
                    continue
                if id(si_target) in part_by_id or getattr(si_target, "part_owner", None) is target:
                    busy_ids.update(_part_and_overlapping_ids(si_target))
                    occupied_parts.append(si_target)
    except Exception:
        pass

    adjacent_ids = set()
    for op in occupied_parts:
        adj_fn = getattr(op, "adjacent_parts_gen", None)
        if callable(adj_fn):
            try:
                for adj_p in (adj_fn() or ()):
                    if adj_p is not None and id(adj_p) not in busy_ids:
                        adjacent_ids.add(id(adj_p))
            except Exception:
                pass
    return busy_ids, adjacent_ids


def _candidate_targets(target, affordance, claimed_parts=None, sim=None):
    parts = list(getattr(target, "parts", None) or ())
    if not parts:
        return [target]
    busy_ids, adjacent_ids = _collect_busy_parts_and_adjacent(
        target, sim=sim, claimed_parts=claimed_parts
    )
    aff_name = str(getattr(affordance, "__name__", "") or "").lower()
    is_sit_aff = "sit" in aff_name and "nap" not in aff_name and "sleep" not in aff_name

    adj_preferred = []
    preferred = []
    nap_or_other_free = []
    enabled_parts = []
    for p in parts:
        is_dis = getattr(p, "is_disabled", None)
        if callable(is_dis) and is_dis():
            continue
        enabled_parts.append(p)
        pid = id(p)
        if pid in busy_ids:
            continue
        supports = getattr(p, "supports_affordance", None)
        is_sup = bool(supports(affordance)) if callable(supports) else True
        part_def_name = str(getattr(getattr(p, "part_definition", None), "__name__", "") or "").lower()
        is_nap_part = is_sit_aff and ("nap" in part_def_name or "sleep" in part_def_name)
        if is_sup and not is_nap_part and pid in adjacent_ids:
            adj_preferred.append(p)
        elif is_sup and not is_nap_part:
            preferred.append(p)
        else:
            nap_or_other_free.append(p)

    free_ordered = adj_preferred + preferred + nap_or_other_free
    if free_ordered:
        dedup = []
        seen_ids = set()
        for item in free_ordered:
            oid = id(item)
            if oid not in seen_ids:
                seen_ids.add(oid)
                dedup.append(item)
        return dedup

    if not busy_ids:
        return [target]
    if len(enabled_parts) == 1:
        only_id = id(enabled_parts[0])
        if only_id not in busy_ids and not (claimed_parts and only_id in claimed_parts):
            return [target]
    return []


def _push_super_with_parts(sim, affordance, target, context, claimed_parts=None):
    cands = _candidate_targets(target, affordance, claimed_parts=claimed_parts, sim=sim)
    if not cands:
        return False, "failed", "all_parts_busy", target
    last_reason = None
    for cand in cands:
        res = sim.push_super_affordance(affordance, cand, context)
        if res:
            if claimed_parts is not None and cand is not target:
                claimed_parts.update(_part_and_overlapping_ids(cand))
                actual_target = getattr(getattr(res, "interaction", None), "target", None)
                if actual_target is not None and actual_target is not target:
                    claimed_parts.update(_part_and_overlapping_ids(actual_target))
            return True, "queued", None, cand
        last_reason = _reject_reason(res, "push_rejected")
    return False, "failed", last_reason or "push_rejected", target


def _is_already_running_on_target(sim, affordance, target):
    if target is None or getattr(target, "is_sim", False):
        return False
    req_gid = int(getattr(affordance, "guid64", 0) or 0)
    if not req_gid:
        return False
    target_set = {id(target)}
    parts = getattr(target, "parts", None)
    if parts:
        for p in parts:
            target_set.add(id(p))
    try:
        interactions = list(sim.get_all_running_and_queued_interactions() or ())
    except Exception:
        return False
    for si in interactions:
        si_aff = getattr(si, "affordance", None)
        si_gid = int(getattr(si_aff, "guid64", 0) or 0)
        if si_gid != req_gid:
            continue
        si_target = getattr(si, "target", None)
        if si_target is not None and id(si_target) in target_set:
            return True
    return False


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
        if (
            ("sitintimate" in lname or "sittogether" in lname or "generic_sit" in lname)
            and "intimate" not in desired_raw
            and "cuddle" not in desired_raw
        ):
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


def _dispatch_single(
    sim,
    affordance,
    target,
    context,
    kind="auto",
    claimed_parts=None,
    allow_force_execute=False,
    pending_mixers=None,
    intent=None,
    fallback_ids=None,
    priority="high",
    insert_strategy="next",
    chained=False,
    out_adapted=None,
):
    is_super = getattr(affordance, "is_super", True)
    is_chained_last = bool(chained or str(insert_strategy).lower() == "last")
    if kind == "mixer" or (kind == "auto" and not is_super):
        host_si = _find_host_social_si(sim, target, require_running=True)
        if host_si is not None:
            try:
                ok_mix, err = _push_mixer_on_host(
                    host_si,
                    affordance,
                    target,
                    context,
                    allow_force_execute=allow_force_execute,
                )
                if ok_mix:
                    status_label = "mixer_forced" if allow_force_execute else "mixer_queued"
                    return True, status_label, None
                return False, "mixer_failed", err
            except Exception:
                if hasattr(host_si, "push_mixer_interaction"):
                    res = host_si.push_mixer_interaction(affordance, target=target)
                    return bool(res), "mixer_queued" if res else "mixer_failed", None if res else "push_rejected"
                return False, "mixer_failed", "mixer_aop_error"

        # No running social host yet: try native pie-menu AOP first (unless chained behind another action), then host via sim_Chat
        import services
        from sims4.resources import Types
        inter_mgr = services.get_instance_manager(Types.INTERACTION)
        chat_aff = inter_mgr.get(SIM_CHAT_AFFORDANCE_ID)
        kiss_sibs = _kiss_sibling_affordances(affordance, inter_mgr)
        if chat_aff is not None:
            if not is_chained_last:
                try:
                    ok_nat, nat_status, _nat_err = _try_native_social_mixer_aop(
                        affordance,
                        target,
                        chat_aff,
                        context,
                        allow_force_execute=allow_force_execute,
                    )
                    if ok_nat:
                        return True, nat_status, None
                except Exception:
                    pass
                if not allow_force_execute and kiss_sibs:
                    for sib in kiss_sibs:
                        try:
                            ok_sib, sib_status, _sib_err = _try_native_social_mixer_aop(
                                sib,
                                target,
                                chat_aff,
                                context,
                                allow_force_execute=False,
                            )
                            if ok_sib:
                                if out_adapted is not None:
                                    out_adapted["affordance"] = sib
                                return True, sib_status, None
                        except Exception:
                            pass

            queued_host = _find_host_social_si(sim, target, require_running=False)
            if queued_host is None:
                chat_res = sim.push_super_affordance(chat_aff, target, context)
                if not chat_res:
                    return False, "mixer_failed", _reject_reason(chat_res, "chat_rejected")
                new_host = getattr(chat_res, "interaction", None) or _find_host_social_si(
                    sim, target, require_running=False
                )
            else:
                new_host = queued_host

            if new_host is not None and _is_host_social_si_ready(new_host, target):
                try:
                    ok_mix, _ = _push_mixer_on_host(
                        new_host,
                        affordance,
                        target,
                        context,
                        allow_force_execute=allow_force_execute,
                    )
                    if ok_mix:
                        status_label = "mixer_forced" if allow_force_execute else "mixer_queued"
                        return True, status_label, None
                except Exception:
                    pass
                if hasattr(new_host, "push_mixer_interaction"):
                    try:
                        mix_res = new_host.push_mixer_interaction(affordance, target=target)
                        if mix_res:
                            return True, "mixer_queued", None
                    except Exception:
                        pass

            if pending_mixers is not None:
                sim_id = int(getattr(sim, "sim_id", 0) or 0)
                target_id = int(getattr(target, "sim_id", 0) or 0)
                aff_gid = int(getattr(affordance, "guid64", 0) or 0)
                if sim_id and target_id:
                    merged_fallbacks = [int(fid) for fid in (fallback_ids or ()) if fid]
                    for sib in kiss_sibs:
                        sgid = int(getattr(sib, "guid64", 0) or 0)
                        if sgid and sgid not in merged_fallbacks:
                            merged_fallbacks.append(sgid)
                    pending_mixers.enqueue(
                        sim_id,
                        target_id,
                        aff_gid,
                        intent=intent,
                        fallback_ids=merged_fallbacks,
                        priority=priority,
                        insert_strategy=insert_strategy,
                    )
                    log_info(
                        "mixer_deferred sim={} target={} aff={}({}) intent={}".format(
                            sim_id,
                            target_id,
                            getattr(affordance, "__name__", ""),
                            aff_gid,
                            intent or "",
                        )
                    )
                    return True, "mixer_deferred", None

            if new_host is not None:
                try:
                    ok_mix, _ = _push_mixer_on_host(
                        new_host,
                        affordance,
                        target,
                        context,
                        allow_force_execute=allow_force_execute,
                    )
                    if ok_mix:
                        return True, "mixer_queued", None
                except Exception:
                    pass
                if hasattr(new_host, "push_mixer_interaction"):
                    try:
                        mix_res = new_host.push_mixer_interaction(affordance, target=target)
                        if mix_res:
                            return True, "mixer_queued", None
                    except Exception:
                        pass
            return True, "mixer_hosted_via_chat", None
        return False, "mixer_failed", "no_social_host"

    ok, status, reason, _used_target = _push_super_with_parts(
        sim, affordance, target, context, claimed_parts=claimed_parts
    )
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


def _safe_int(val, default=0):
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def execute_sim_actions(actions, config=None, autonomy_lock=None, pending_mixers=None):
    """Dispatch resolved Tuning IDs to Persona and/or Character Sim(s) on the main thread."""
    import services
    from sims4.resources import Types

    sim_mgr = services.sim_info_manager()
    inter_mgr = services.get_instance_manager(Types.INTERACTION)
    allow_temp_props = getattr(config, "allow_temp_props", True) if config is not None else True

    results = []
    claimed_parts = set()
    dispatched_social_pairs = set()
    queued_chat_after_walk_pairs = set()
    sims_with_followup = set()
    seen_sim_ids = set()
    for act in actions or []:
        sid_f = _safe_int(act.get("sim_id")) if isinstance(act, dict) else 0
        if not sid_f:
            continue
        is_fu = bool(act.get("chained")) or str(act.get("insert_strategy") or "").lower() == "last"
        if sid_f in seen_sim_ids and is_fu:
            sims_with_followup.add(sid_f)
        seen_sim_ids.add(sid_f)
    walk_obj_counts = {}
    walk_obj_batch_totals = {}
    for act in actions or []:
        if str(act.get("action_type") or "").lower() == "walk_to_object":
            wkey = act.get("target_object_id") or str(act.get("target_object_tag") or "").lower()
            if wkey:
                walk_obj_batch_totals[wkey] = walk_obj_batch_totals.get(wkey, 0) + 1

    # Pre-compute shared meeting points when two Sims walk toward each other in the same batch
    mutual_walk_targets = {}
    walk_pairs = {}
    for act in actions or []:
        sid_p = _safe_int(act.get("sim_id")) if isinstance(act, dict) else 0
        tsid_p = _safe_int(act.get("target_sim_id")) if isinstance(act, dict) else 0
        if not sid_p or not tsid_p or sid_p == tsid_p:
            continue
        act_type_p = str(act.get("action_type") or "").lower()
        if act_type_p == "walk_away_from_sim":
            continue
        try:
            aid_p = int(act.get("affordance_id") or 0)
        except (TypeError, ValueError):
            aid_p = 0
        if act_type_p == "walk_to_sim" or aid_p in (TERRAIN_GONEAR_AFFORDANCE_ID, TERRAIN_GOHERE_AFFORDANCE_ID):
            walk_pairs[(sid_p, tsid_p)] = True
    seen_mutual = set()
    for (sid_a, sid_b) in list(walk_pairs.keys()):
        pair_key = frozenset((sid_a, sid_b))
        if (sid_b, sid_a) in walk_pairs and pair_key not in seen_mutual:
            seen_mutual.add(pair_key)
            sinfo_a = sim_mgr.get(sid_a)
            sinfo_b = sim_mgr.get(sid_b)
            inst_a = sinfo_a.get_sim_instance() if sinfo_a is not None else None
            inst_b = sinfo_b.get_sim_instance() if sinfo_b is not None else None
            if inst_a is not None and inst_b is not None:
                pos_a, pos_b, shared_surf = _compute_meeting_positions(inst_a, inst_b)
                if pos_a is not None and pos_b is not None:
                    mutual_walk_targets[sid_a] = (pos_a, shared_surf)
                    mutual_walk_targets[sid_b] = (pos_b, shared_surf)

    for act in actions or []:
        if not isinstance(act, dict):
            continue
        sim_id = _safe_int(act.get("sim_id"))
        sim_info = sim_mgr.get(sim_id)
        sim = sim_info.get_sim_instance() if sim_info is not None else None
        sim_name = _safe_name(sim_info, "Sim {}".format(sim_id)) if sim_info is not None else ""
        if sim is None:
            fail_entry = {"sim_id": sim_id, "status": "failed", "reason": "sim_not_instanced"}
            if sim_name:
                fail_entry["sim_name"] = sim_name
            results.append(fail_entry)
            continue

        aff_id = _safe_int(act.get("affordance_id")) or None
        target_sim_id = _safe_int(act.get("target_sim_id")) or None
        if target_sim_id and int(target_sim_id) == sim_id:
            fail_entry = {
                "sim_id": sim_id,
                "target_sim_id": int(target_sim_id),
                "requested_affordance_id": aff_id,
                "status": "failed",
                "reason": "self_target_social",
                "fallback_used": False,
            }
            if sim_name:
                fail_entry["sim_name"] = sim_name
                fail_entry["target_sim_name"] = sim_name
            results.append(fail_entry)
            continue

        target_obj_id = act.get("target_object_id")
        target_obj_tag = act.get("target_object_tag")

        target = None
        target_sim_obj = None
        tinfo = None
        target_sim_name = ""
        if target_sim_id:
            tinfo = sim_mgr.get(int(target_sim_id))
            target_sim_name = _safe_name(tinfo, "Sim {}".format(target_sim_id)) if tinfo is not None else ""
            target_sim_obj = tinfo.get_sim_instance() if tinfo is not None else None
            if target_sim_obj is None:
                fail_entry = {
                    "sim_id": sim_id,
                    "requested_affordance_id": aff_id,
                    "target_sim_id": int(target_sim_id),
                    "status": "failed",
                    "reason": "target_sim_not_instanced",
                    "fallback_used": False,
                }
                if sim_name:
                    fail_entry["sim_name"] = sim_name
                if target_sim_name:
                    fail_entry["target_sim_name"] = target_sim_name
                results.append(fail_entry)
                continue
            target = target_sim_obj

        if autonomy_lock is not None:
            autonomy_lock.lock_sim(sim_id)
            if target_sim_obj is not None:
                autonomy_lock.lock_sim(int(target_sim_id))

        _cancel_leave_interactions(sim)
        if target_sim_obj is not None:
            _cancel_leave_interactions(target_sim_obj)

        affordance = inter_mgr.get(_safe_int(aff_id)) if _safe_int(aff_id) else None

        if not target_sim_id:
            if target_obj_id or target_obj_tag:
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

        priority_name = act.get("priority", "high")
        insert_name = act.get("insert_strategy", "next")
        context = _make_context(
            sim,
            priority_name=priority_name,
            insert_name=insert_name,
        )

        is_obj_target = bool(target is not None and not getattr(target, "is_sim", False))
        has_other_target_sim = bool(
            target_sim_obj is not None
            and int(getattr(target_sim_obj, "sim_id", 0) or 0) != sim_id
        )
        social_pair_key = frozenset((sim_id, int(target_sim_id))) if has_other_target_sim else None
        req_aff_name = getattr(affordance, "__name__", "") if affordance is not None else ""
        if has_other_target_sim:
            if social_pair_key in dispatched_social_pairs and not act.get("chained"):
                skip_entry = {
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "requested_affordance_id": aff_id,
                    "status": "skipped_duplicate_social",
                    "fallback_used": False,
                }
                if sim_name:
                    skip_entry["sim_name"] = sim_name
                if target_sim_name:
                    skip_entry["target_sim_name"] = target_sim_name
                if req_aff_name:
                    skip_entry["requested_affordance"] = req_aff_name
                results.append(skip_entry)
                continue
            target_sinfo = getattr(target_sim_obj, "sim_info", None) or tinfo
            _ensure_has_met(sim_info, target_sinfo)

        if is_obj_target and affordance is not None and _is_already_running_on_target(sim, affordance, target):
            active_entry = {
                "sim_id": sim_id,
                "affordance_id": int(aff_id),
                "affordance": getattr(affordance, "__name__", ""),
                "target_object": _object_name(target),
                "status": "already_active",
                "fallback_used": False,
            }
            if sim_name:
                active_entry["sim_name"] = sim_name
            results.append(active_entry)
            continue

        orig_affordance = affordance
        req_aff_name = getattr(orig_affordance, "__name__", "") if orig_affordance is not None else ""
        missing_obj = bool((target_obj_id or target_obj_tag) and target is None)
        last_reason = None

        # Ambient nearby chat: push sim_Chat if Sims are close and not yet chatting
        if has_other_target_sim and str(act.get("action_type") or "").lower() == "ensure_chat_nearby":
            if _find_host_social_si(sim, target_sim_obj, require_running=False) is not None:
                active_chat = {
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "affordance_id": SIM_CHAT_AFFORDANCE_ID,
                    "affordance": "sim_Chat",
                    "status": "already_active",
                    "fallback_used": False,
                }
                if sim_name:
                    active_chat["sim_name"] = sim_name
                if target_sim_name:
                    active_chat["target_sim_name"] = target_sim_name
                results.append(active_chat)
                continue
            max_dist = float(act.get("max_distance") or 6.0)
            spos = getattr(sim, "position", None)
            tpos = getattr(target_sim_obj, "position", None)
            if spos is not None and tpos is not None:
                dx = float(getattr(tpos, "x", 0.0)) - float(getattr(spos, "x", 0.0))
                dz = float(getattr(tpos, "z", 0.0)) - float(getattr(spos, "z", 0.0))
                dist = math.sqrt(dx * dx + dz * dz)
                if dist > max_dist:
                    far_entry = {
                        "sim_id": sim_id,
                        "target_sim_id": int(target_sim_id),
                        "affordance_id": SIM_CHAT_AFFORDANCE_ID,
                        "status": "skipped_too_far",
                        "distance": round(dist, 2),
                        "fallback_used": False,
                    }
                    if sim_name:
                        far_entry["sim_name"] = sim_name
                    if target_sim_name:
                        far_entry["target_sim_name"] = target_sim_name
                    results.append(far_entry)
                    continue
            chat_aff = inter_mgr.get(SIM_CHAT_AFFORDANCE_ID)
            if chat_aff is None:
                results.append({
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "affordance_id": SIM_CHAT_AFFORDANCE_ID,
                    "status": "failed",
                    "reason": "chat_unavailable",
                    "fallback_used": False,
                })
                continue
            chat_ctx = _make_context(sim, priority_name="high", insert_name="last")
            chat_res = sim.push_super_affordance(chat_aff, target_sim_obj, chat_ctx)
            if chat_res:
                dispatched_social_pairs.add(social_pair_key)
                chat_entry = {
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "affordance_id": SIM_CHAT_AFFORDANCE_ID,
                    "affordance": getattr(chat_aff, "__name__", "sim_Chat"),
                    "status": "queued",
                    "fallback_used": False,
                }
                if sim_name:
                    chat_entry["sim_name"] = sim_name
                if target_sim_name:
                    chat_entry["target_sim_name"] = target_sim_name
                results.append(chat_entry)
            else:
                results.append({
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "affordance_id": SIM_CHAT_AFFORDANCE_ID,
                    "status": "failed",
                    "reason": _reject_reason(chat_res, "chat_rejected"),
                    "fallback_used": False,
                })
            continue

        # Route directly to a nearby/lot object or plant when action_type == "walk_to_object".
        if is_obj_target and not missing_obj and str(act.get("action_type") or "").lower() == "walk_to_object":
            wkey = target_obj_id or str(target_obj_tag or "").lower()
            widx = walk_obj_counts.get(wkey, 0)
            walk_obj_counts[wkey] = widx + 1
            wtot = walk_obj_batch_totals.get(wkey, 1)
            side_offset = 0.0 if wtot <= 1 else (-0.65 if widx % 2 == 0 else 0.65)
            ok_wo, status_wo, wo_reason, used_wo_aff = _dispatch_walk_to_object(
                sim,
                target,
                inter_mgr,
                priority_name=priority_name,
                insert_name=insert_name,
                side_offset=side_offset,
            )
            if ok_wo:
                wo_entry = {
                    "sim_id": sim_id,
                    "affordance_id": int(getattr(used_wo_aff, "guid64", 0) or TERRAIN_GOHERE_AFFORDANCE_ID),
                    "affordance": getattr(used_wo_aff, "__name__", "terrain-gohere"),
                    "target_object": _object_name(target),
                    "status": status_wo,
                    "fallback_used": False,
                }
                if sim_name:
                    wo_entry["sim_name"] = sim_name
                results.append(wo_entry)
                continue
            err_wo = {
                "sim_id": sim_id,
                "requested_affordance_id": aff_id,
                "target_object": _object_name(target),
                "status": "failed",
                "reason": wo_reason or "walk_unavailable",
                "fallback_used": False,
            }
            if sim_name:
                err_wo["sim_name"] = sim_name
            results.append(err_wo)
            continue

        # Route away from another Sim for walk-away / step-back actions without falling back to sim_Chat.
        is_walk_away = _is_walk_away_action(act, aff_id, affordance, has_other_target_sim)
        if is_walk_away:
            ok_away, status_away, away_reason, used_away_aff = _dispatch_walk_to_sim(
                sim,
                target_sim_obj,
                inter_mgr,
                priority_name=priority_name,
                insert_name=insert_name,
                retreat=True,
            )
            if ok_away:
                used_away_gid = int(getattr(used_away_aff, "guid64", 0) or 0)
                away_entry = {
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "affordance_id": used_away_gid,
                    "affordance": getattr(used_away_aff, "__name__", ""),
                    "status": status_away,
                    "fallback_used": False,
                }
                if sim_name:
                    away_entry["sim_name"] = sim_name
                if target_sim_name:
                    away_entry["target_sim_name"] = target_sim_name
                try:
                    req_aid_int = int(aff_id or 0)
                except (TypeError, ValueError):
                    req_aid_int = 0
                if req_aid_int and req_aid_int != used_away_gid:
                    away_entry["adapted"] = True
                    away_entry["requested_affordance_id"] = aff_id
                    if req_aff_name:
                        away_entry["requested_affordance"] = req_aff_name
                    away_entry["adapt_reason"] = "affordance_unavailable" if affordance is None else "walk_away_routing"
                results.append(away_entry)
                continue
            last_reason = away_reason
            err_entry = {
                "sim_id": sim_id,
                "target_sim_id": int(target_sim_id),
                "requested_affordance_id": aff_id,
                "status": "failed",
                "reason": last_reason or "walk_unavailable",
                "fallback_used": False,
            }
            if sim_name:
                err_entry["sim_name"] = sim_name
            if target_sim_name:
                err_entry["target_sim_name"] = target_sim_name
            if req_aff_name:
                err_entry["requested_affordance"] = req_aff_name
            log_warn(
                "action_failed sim={} target_sim={} aff={}({}) loaded={} intent={} reason={}".format(
                    sim_id,
                    int(target_sim_id),
                    req_aff_name,
                    aff_id,
                    orig_affordance is not None,
                    act.get("intent") or "",
                    err_entry["reason"],
                )
            )
            results.append(err_entry)
            continue

        # Route directly to another Sim for walk/approach actions instead of pushing a bogus affordance.
        if _is_walk_to_sim_action(act, aff_id, affordance, has_other_target_sim):
            ov_pos, ov_surf = mutual_walk_targets.get(sim_id, (None, None))
            ok_walk, status_walk, walk_reason, used_walk_aff = _dispatch_walk_to_sim(
                sim,
                target_sim_obj,
                inter_mgr,
                priority_name=priority_name,
                insert_name=insert_name,
                override_pos=ov_pos,
                override_surface=ov_surf,
            )
            if ok_walk:
                used_walk_gid = int(getattr(used_walk_aff, "guid64", 0) or 0)
                walk_entry = {
                    "sim_id": sim_id,
                    "target_sim_id": int(target_sim_id),
                    "affordance_id": used_walk_gid,
                    "affordance": getattr(used_walk_aff, "__name__", ""),
                    "status": status_walk,
                    "fallback_used": False,
                }
                if sim_name:
                    walk_entry["sim_name"] = sim_name
                if target_sim_name:
                    walk_entry["target_sim_name"] = target_sim_name
                try:
                    req_aid_int = int(aff_id or 0)
                except (TypeError, ValueError):
                    req_aid_int = 0
                is_planned_walk_swap = (
                    str(act.get("action_type") or "").lower() == "walk_to_sim"
                    and req_aid_int in (TERRAIN_GONEAR_AFFORDANCE_ID, TERRAIN_GOHERE_AFFORDANCE_ID)
                )
                if req_aid_int and req_aid_int != used_walk_gid and not is_planned_walk_swap:
                    walk_entry["adapted"] = True
                    walk_entry["requested_affordance_id"] = aff_id
                    if req_aff_name:
                        walk_entry["requested_affordance"] = req_aff_name
                    walk_entry["adapt_reason"] = "affordance_unavailable" if affordance is None else "walk_to_sim_routing"
                # Auto-chain sim_Chat after walking up to another Sim unless a chained followup exists
                if (
                    sim_id not in sims_with_followup
                    and int(target_sim_id) not in sims_with_followup
                    and social_pair_key not in queued_chat_after_walk_pairs
                    and _find_host_social_si(sim, target_sim_obj, require_running=False) is None
                ):
                    chat_aff = inter_mgr.get(SIM_CHAT_AFFORDANCE_ID)
                    if chat_aff is not None:
                        try:
                            chat_ctx = _make_context(sim, priority_name="high", insert_name="last")
                            if sim.push_super_affordance(chat_aff, target_sim_obj, chat_ctx):
                                queued_chat_after_walk_pairs.add(social_pair_key)
                                walk_entry["chat_chained"] = True
                        except Exception:
                            pass
                results.append(walk_entry)
                continue
            last_reason = walk_reason

        adapted_initial = False
        if has_other_target_sim and affordance is None and act.get("intent"):
            init_socials = _find_live_social_affordances(
                sim,
                target_sim_obj,
                intent=act.get("intent"),
                sim_info=sim_info,
                inter_mgr=inter_mgr,
            )
            if init_socials:
                affordance = init_socials[0]
                adapted_initial = True
        elif not has_other_target_sim and not is_obj_target and not missing_obj and affordance is None and act.get("intent"):
            intent_low = str(act.get("intent") or "").lower()
            intent_toks = set(_split_tokens(intent_low))
            if (
                intent_toks.intersection(_STAND_INTENT_TOKENS)
                or "stand up" in intent_low
                or "get up" in intent_low
            ):
                stand_aff = inter_mgr.get(SIM_STAND_AFFORDANCE_ID)
                if stand_aff is not None:
                    affordance = stand_aff
                    adapted_initial = True

        if affordance is not None and not missing_obj:
            adapted_info = {}
            ok, status, reason = _dispatch_single(
                sim,
                affordance,
                target,
                context,
                kind=act.get("interaction_kind", "auto"),
                claimed_parts=claimed_parts,
                allow_force_execute=False,
                pending_mixers=pending_mixers,
                intent=act.get("intent"),
                priority=priority_name,
                insert_strategy=insert_name,
                chained=bool(act.get("chained", False)),
                out_adapted=adapted_info,
            )
            last_reason = reason
            if ok:
                actual_aff = adapted_info.get("affordance") or affordance
                used_sibling = actual_aff is not affordance
                if social_pair_key is not None:
                    dispatched_social_pairs.add(social_pair_key)
                res_entry = {
                    "sim_id": sim_id,
                    "affordance_id": int(getattr(actual_aff, "guid64", 0) or aff_id or 0),
                    "affordance": getattr(actual_aff, "__name__", ""),
                    "status": status,
                    "fallback_used": False,
                }
                if sim_name:
                    res_entry["sim_name"] = sim_name
                if has_other_target_sim:
                    res_entry["target_sim_id"] = int(target_sim_id)
                    if target_sim_name:
                        res_entry["target_sim_name"] = target_sim_name
                if used_sibling:
                    res_entry["adapted"] = True
                    res_entry["requested_affordance_id"] = aff_id
                    if req_aff_name:
                        res_entry["requested_affordance"] = req_aff_name
                    res_entry["adapt_reason"] = "first_kiss_gate"
                elif adapted_initial:
                    res_entry["adapted"] = True
                    res_entry["requested_affordance_id"] = aff_id
                    if req_aff_name:
                        res_entry["requested_affordance"] = req_aff_name
                    res_entry["adapt_reason"] = "affordance_unavailable"
                if is_obj_target:
                    res_entry["target_object"] = _object_name(target)
                results.append(res_entry)
                continue

        # Try native FirstKiss <-> Kiss sibling BEFORE force-executing a gated kiss mixer
        if has_other_target_sim and not missing_obj and affordance is not None:
            orig_reason = last_reason
            sib_dispatched = False
            for sib_aff in _kiss_sibling_affordances(affordance, inter_mgr):
                ok_sib, status_sib, _reason_sib = _dispatch_single(
                    sim,
                    sib_aff,
                    target_sim_obj,
                    context,
                    kind=act.get("interaction_kind", "auto"),
                    claimed_parts=claimed_parts,
                    allow_force_execute=False,
                    pending_mixers=None,
                    intent=act.get("intent"),
                    priority=priority_name,
                    insert_strategy=insert_name,
                    chained=bool(act.get("chained", False)),
                )
                if ok_sib and status_sib != "mixer_deferred":
                    dispatched_social_pairs.add(social_pair_key)
                    sib_entry = {
                        "sim_id": sim_id,
                        "target_sim_id": int(target_sim_id),
                        "affordance_id": int(getattr(sib_aff, "guid64", 0) or 0),
                        "affordance": getattr(sib_aff, "__name__", ""),
                        "requested_affordance_id": aff_id,
                        "status": status_sib,
                        "adapted": True,
                        "fallback_used": False,
                        "adapt_reason": orig_reason or "first_kiss_gate",
                    }
                    if sim_name:
                        sib_entry["sim_name"] = sim_name
                    if target_sim_name:
                        sib_entry["target_sim_name"] = target_sim_name
                    if req_aff_name:
                        sib_entry["requested_affordance"] = req_aff_name
                    results.append(sib_entry)
                    sib_dispatched = True
                    break
            if sib_dispatched:
                continue

        # Force-execute the exact requested social mixer BEFORE trying alternatives,
        # so a romance/STC score gate never swaps e.g. Kiss for Offer Rose.
        if has_other_target_sim and not missing_obj:
            orig_reason = last_reason
            if affordance is not None and not getattr(affordance, "is_super", True):
                ok_pf, status_pf, reason_pf = _dispatch_single(
                    sim,
                    affordance,
                    target_sim_obj,
                    context,
                    kind=act.get("interaction_kind", "auto"),
                    claimed_parts=claimed_parts,
                    allow_force_execute=True,
                    pending_mixers=pending_mixers,
                    intent=act.get("intent"),
                    priority=priority_name,
                    insert_strategy=insert_name,
                    chained=bool(act.get("chained", False)),
                )
                if ok_pf:
                    dispatched_social_pairs.add(social_pair_key)
                    pf_entry = {
                        "sim_id": sim_id,
                        "target_sim_id": int(target_sim_id),
                        "affordance_id": int(getattr(affordance, "guid64", 0) or aff_id or 0),
                        "affordance": getattr(affordance, "__name__", ""),
                        "status": status_pf,
                        "fallback_used": False,
                    }
                    if status_pf == "mixer_forced" and orig_reason:
                        pf_entry["force_reason"] = orig_reason
                    if sim_name:
                        pf_entry["sim_name"] = sim_name
                    if target_sim_name:
                        pf_entry["target_sim_name"] = target_sim_name
                    if adapted_initial:
                        pf_entry["adapted"] = True
                        pf_entry["requested_affordance_id"] = aff_id
                        if req_aff_name:
                            pf_entry["requested_affordance"] = req_aff_name
                        pf_entry["adapt_reason"] = "affordance_unavailable"
                    results.append(pf_entry)
                    continue
                last_reason = reason_pf

            live_socials = _find_live_social_affordances(
                sim,
                target_sim_obj,
                requested_affordance=affordance,
                intent=act.get("intent"),
                sim_info=sim_info,
                inter_mgr=inter_mgr,
            )
            social_ok = False
            for live_aff in live_socials:
                ok_s, status_s, reason_s = _dispatch_single(
                    sim,
                    live_aff,
                    target_sim_obj,
                    context,
                    kind=act.get("interaction_kind", "auto"),
                    claimed_parts=claimed_parts,
                    allow_force_execute=False,
                    pending_mixers=pending_mixers,
                    intent=act.get("intent"),
                    priority=priority_name,
                    insert_strategy=insert_name,
                )
                if ok_s:
                    dispatched_social_pairs.add(social_pair_key)
                    adapted_entry = {
                        "sim_id": sim_id,
                        "target_sim_id": int(target_sim_id),
                        "affordance_id": int(getattr(live_aff, "guid64", 0) or 0),
                        "affordance": getattr(live_aff, "__name__", ""),
                        "requested_affordance_id": aff_id,
                        "status": status_s,
                        "adapted": True,
                        "fallback_used": False,
                    }
                    if sim_name:
                        adapted_entry["sim_name"] = sim_name
                    if target_sim_name:
                        adapted_entry["target_sim_name"] = target_sim_name
                    if req_aff_name:
                        adapted_entry["requested_affordance"] = req_aff_name
                    if orig_reason:
                        adapted_entry["adapt_reason"] = orig_reason
                    results.append(adapted_entry)
                    social_ok = True
                    break
                last_reason = reason_s
            if social_ok:
                continue

            force_candidates = []
            seen_force = set()
            for cand in live_socials:
                if cand is None or getattr(cand, "is_super", True):
                    continue
                cgid = int(getattr(cand, "guid64", 0) or 0)
                key = cgid if cgid else id(cand)
                if key not in seen_force:
                    seen_force.add(key)
                    force_candidates.append(cand)
            for cand in force_candidates:
                ok_f, status_f, reason_f = _dispatch_single(
                    sim,
                    cand,
                    target_sim_obj,
                    context,
                    kind=act.get("interaction_kind", "auto"),
                    claimed_parts=claimed_parts,
                    allow_force_execute=True,
                    pending_mixers=pending_mixers,
                    intent=act.get("intent"),
                    priority=priority_name,
                    insert_strategy=insert_name,
                )
                if ok_f:
                    dispatched_social_pairs.add(social_pair_key)
                    res_entry = {
                        "sim_id": sim_id,
                        "target_sim_id": int(target_sim_id),
                        "affordance_id": int(getattr(cand, "guid64", 0) or 0),
                        "affordance": getattr(cand, "__name__", ""),
                        "requested_affordance_id": aff_id,
                        "status": status_f,
                        "fallback_used": False,
                    }
                    if status_f == "mixer_forced" and orig_reason:
                        res_entry["force_reason"] = orig_reason
                    if sim_name:
                        res_entry["sim_name"] = sim_name
                    if target_sim_name:
                        res_entry["target_sim_name"] = target_sim_name
                    if req_aff_name:
                        res_entry["requested_affordance"] = req_aff_name
                    if cand is not orig_affordance:
                        res_entry["adapted"] = True
                        if orig_reason:
                            res_entry["adapt_reason"] = orig_reason
                    results.append(res_entry)
                    social_ok = True
                    break
                last_reason = reason_f
            if social_ok:
                continue

        # Live object affordance adaptation if requested affordance was rejected or missing
        if is_obj_target and not missing_obj and (affordance is not None or act.get("intent")):
            orig_reason = last_reason
            adapted_ok = False
            for live_aff in _find_live_object_affordances(
                sim,
                target,
                requested_affordance=affordance,
                intent=act.get("intent"),
                sim_info=sim_info,
            ):
                ok_live, status_live, reason_live, _used_cand = _push_super_with_parts(
                    sim, live_aff, target, context, claimed_parts=claimed_parts
                )
                if ok_live:
                    adapted_entry = {
                        "sim_id": sim_id,
                        "affordance_id": int(getattr(live_aff, "guid64", 0) or 0),
                        "affordance": getattr(live_aff, "__name__", ""),
                        "requested_affordance_id": aff_id,
                        "target_object": _object_name(target),
                        "status": status_live,
                        "adapted": True,
                        "fallback_used": False,
                    }
                    if sim_name:
                        adapted_entry["sim_name"] = sim_name
                    if req_aff_name:
                        adapted_entry["requested_affordance"] = req_aff_name
                    if orig_reason:
                        adapted_entry["adapt_reason"] = orig_reason
                    results.append(adapted_entry)
                    adapted_ok = True
                    break
                last_reason = reason_live
            if adapted_ok:
                continue

        # Live self-affordance adaptation if a self-targeted action was rejected or missing
        if not has_other_target_sim and not is_obj_target and not missing_obj and (affordance is not None or act.get("intent")):
            orig_reason = last_reason
            self_ok = False
            for live_aff in _find_live_object_affordances(
                sim,
                sim,
                requested_affordance=affordance,
                intent=act.get("intent"),
                sim_info=sim_info,
            ):
                ok_live, status_live, reason_live, _used_cand = _push_super_with_parts(
                    sim, live_aff, sim, context, claimed_parts=claimed_parts
                )
                if ok_live:
                    self_entry = {
                        "sim_id": sim_id,
                        "affordance_id": int(getattr(live_aff, "guid64", 0) or 0),
                        "affordance": getattr(live_aff, "__name__", ""),
                        "requested_affordance_id": aff_id,
                        "status": status_live,
                        "adapted": True,
                        "fallback_used": False,
                    }
                    if sim_name:
                        self_entry["sim_name"] = sim_name
                    if req_aff_name:
                        self_entry["requested_affordance"] = req_aff_name
                    if orig_reason:
                        self_entry["adapt_reason"] = orig_reason
                    results.append(self_entry)
                    self_ok = True
                    break
                last_reason = reason_live
            if self_ok:
                continue

        # Fallback tier: never push a social mixer onto a furniture object or self
        explicit_fb_id = act.get("fallback_affordance_id")
        fb_reason = "missing_object" if missing_obj else (last_reason or "affordance_unavailable")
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
                ok, _fb_status, _fb_reason = _dispatch_single(
                    sim, cand_aff, target_sim_obj, context, kind="auto", claimed_parts=claimed_parts
                )
                if ok:
                    dispatched_social_pairs.add(social_pair_key)
                    fb_entry = {
                        "sim_id": sim_id,
                        "target_sim_id": int(target_sim_id),
                        "requested_affordance_id": aff_id,
                        "fallback_affordance_id": cid,
                        "fallback_affordance": getattr(cand_aff, "__name__", ""),
                        "fallback_gesture": act.get("fallback_gesture") or ("sim_Chat" if cid == SIM_CHAT_AFFORDANCE_ID else "smile"),
                        "fallback_reason": fb_reason,
                        "status": "fallback_queued",
                        "fallback_used": True,
                    }
                    if sim_name:
                        fb_entry["sim_name"] = sim_name
                    if target_sim_name:
                        fb_entry["target_sim_name"] = target_sim_name
                    if req_aff_name:
                        fb_entry["requested_affordance"] = req_aff_name
                    results.append(fb_entry)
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
                    fb_entry = {
                        "sim_id": sim_id,
                        "requested_affordance_id": aff_id,
                        "fallback_affordance_id": int(explicit_fb_id),
                        "fallback_affordance": getattr(cand_fb, "__name__", ""),
                        "fallback_gesture": act.get("fallback_gesture") or "smile",
                        "fallback_reason": fb_reason,
                        "status": "fallback_queued",
                        "fallback_used": True,
                    }
                    if sim_name:
                        fb_entry["sim_name"] = sim_name
                    if req_aff_name:
                        fb_entry["requested_affordance"] = req_aff_name
                    results.append(fb_entry)
                    continue

        err_entry = {
            "sim_id": sim_id,
            "requested_affordance_id": aff_id,
            "status": "failed",
            "reason": fb_reason,
            "fallback_used": False,
        }
        if sim_name:
            err_entry["sim_name"] = sim_name
        if req_aff_name:
            err_entry["requested_affordance"] = req_aff_name
        if has_other_target_sim:
            err_entry["target_sim_id"] = int(target_sim_id)
            if target_sim_name:
                err_entry["target_sim_name"] = target_sim_name
        if is_obj_target:
            err_entry["target_object"] = _object_name(target)
            err_entry["available_affordances"] = _sample_object_affordances(target, limit=6)
        log_warn(
            "action_failed sim={} target_sim={} aff={}({}) loaded={} intent={} reason={}".format(
                sim_id,
                int(target_sim_id) if has_other_target_sim else 0,
                req_aff_name,
                aff_id,
                orig_affordance is not None,
                act.get("intent") or "",
                fb_reason,
            )
        )
        results.append(err_entry)
    return {"results": results}
