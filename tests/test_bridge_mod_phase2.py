"""Phase 2 tests: Python 3.7 Bridge Mod gatekeeper, retail DBPF/STBL, live IPC pump & MCP tools."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import zipfile
from pathlib import Path

import pytest

from sims4_mcp import bridge_builder, server
from sims4_mcp.bridge_mod.sims4_st.adapters import AdapterRegistry
from sims4_mcp.bridge_mod.sims4_st.adapters.wickedwhims import WickedWhimsAdapter
from sims4_mcp.bridge_mod.sims4_st.config import BridgeConfig
from sims4_mcp.bridge_mod.sims4_st.executor import SceneAutonomyLock
from sims4_mcp.bridge_mod.sims4_st.ipc import BridgeIPCClient
from sims4_mcp.bridge_mod.sims4_st.ui.native_dialogs import (
    NativeRoleplayUI,
    escape_scaleform_text,
    paginate_text,
)
from sims4_mcp.dbpf.retail import (
    RetailResource,
    build_retail_stbl_v5,
    parse_retail_stbl_v5,
    read_retail_package,
    write_retail_package,
)
from sims4_mcp.live_bridge.mock_bridge import MockWorldState
from sims4_mcp.models import TYPE_INTERACTION, TYPE_STBL
from sims4_mcp.pyengine.gatekeeper import check_file, check_source
from sims4_mcp.roleplay.config import init_workspace
from sims4_mcp.roleplay.daemon import RoleplayDaemon


def test_all_bridge_mod_files_pass_py37_gatekeeper():
    root = Path(__file__).resolve().parents[1] / "src" / "sims4_mcp" / "bridge_mod" / "sims4_st"
    py_files = sorted(root.rglob("*.py"))
    assert len(py_files) >= 12
    for path in py_files:
        res = check_file(str(path))
        assert res.compatible, f"{path} failed 3.7 check: {res.as_dict()}"


@pytest.mark.parametrize(
    "construct,source",
    [
        ("typing.Literal", "from typing import Literal\nX = Literal['a']\n"),
        ("functools.cached_property", "from functools import cached_property\n"),
        ("str.removeprefix", "x = 'abc'.removeprefix('a')\n"),
        ("import tomllib", "import tomllib\n"),
        ("asyncio.to_thread", "import asyncio\nasync def f(): await asyncio.to_thread(print)\n"),
    ],
)
def test_gatekeeper_flags_post37_stdlib_and_typing(construct, source):
    res = check_source(source)
    assert not res.compatible
    assert any(i.construct == construct for i in res.issues)


def test_retail_dbpf_and_stbl_roundtrip_and_build_all(tmp_path):
    stbl_blob = build_retail_stbl_v5({0x80000001: "Roleplay", 0x80000002: "Converse..."})
    assert parse_retail_stbl_v5(stbl_blob) == {0x80000001: "Roleplay", 0x80000002: "Converse..."}

    pkg_path = tmp_path / "test_retail.package"
    write_retail_package(
        [
            RetailResource(type=TYPE_STBL, group=0x80000000, instance=0x0000000000000001, data=stbl_blob),
            RetailResource(type=TYPE_INTERACTION, group=0, instance=0x8000000000001234, data=b"<I/>" * 60),
        ],
        pkg_path,
    )
    read_back = read_retail_package(pkg_path)
    assert len(read_back) == 2
    assert parse_retail_stbl_v5(read_back[0].data)[0x80000002] == "Converse..."

    # Build full Phase 2 artifacts and ensure stale Sims4ST_PieMenu.package is removed
    out_dir = tmp_path / "Mods" / "Sims4ST"
    stale_pie = out_dir / "Sims4ST_PieMenu.package"
    out_dir.mkdir(parents=True, exist_ok=True)
    stale_pie.write_bytes(b"stale")
    res = bridge_builder.build_all(out_dir, port=45799, reply_ui_mode="modal")
    assert res["ok"] is True
    assert res["removed_stale_pie_menu"] is True

    script_zip = out_dir / "Sims4ST_Bridge.ts4script"
    cfg_json = out_dir / "sims4_st_bridge.json"
    assert script_zip.is_file()
    assert not stale_pie.exists()
    assert cfg_json.is_file()

    with zipfile.ZipFile(script_zip) as zf:
        names = set(zf.namelist())
        assert "sims4_st/__init__.py" in names
        assert "sims4_st_loader.pyc" in names
        assert "sims4_st_loader.py" not in names
        assert "sims4_st/ipc.py" in names
        assert "sims4_st/commands.py" in names
        assert "sims4_st/ui/pie_menu.py" not in names
        assert "mod_version.py" in names

        from sims4_mcp.pyengine.pyc import MAGIC_3394, parse_pyc_header
        assert parse_pyc_header(zf.read("sims4_st_loader.pyc"))["magic"] == MAGIC_3394

    assert json.loads(cfg_json.read_text())["reply_ui_mode"] == "modal"


def test_real_py37_ipc_client_and_main_thread_pump(tmp_path):
    async def run():
        home = init_workspace(tmp_path / "st_home")
        daemon = RoleplayDaemon(
            home=home,
            host="127.0.0.1",
            port=0,
            control_port=0,
            dry_run=True,
        )
        await daemon.start()

        world = MockWorldState(with_ww_mock=True)
        ipc = BridgeIPCClient(
            host=daemon.hub.host,
            port=daemon.hub.actual_port,
            adapters_provider=lambda: ["wickedwhims"],
            rpc_dispatcher=world.handle_rpc,
        )
        ipc.start()
        try:
            # Wait for handshake and pump main thread
            deadline = time.monotonic() + 5.0
            while not ipc.is_connected and time.monotonic() < deadline:
                ipc.pump_main_thread()
                await asyncio.sleep(0.02)
            assert ipc.is_connected

            # Send player_input event from Python 3.7 BridgeIPCClient
            ipc.send_event("player_input", {
                "text": '"Hey there!" *Smiles at Jane while drinking water*',
            })

            deadline = time.monotonic() + 10.0
            while not world.rendered_replies and time.monotonic() < deadline:
                ipc.pump_main_thread()
                await asyncio.sleep(0.02)

            assert len(world.rendered_replies) == 1
            assert any(a.get("target_object") == "Water Glass" for a in world.action_log)
            assert world.sims[2001].friendship == 37
        finally:
            ipc.stop()
            await daemon.stop()

    asyncio.run(run())


def test_ui_helpers_autonomy_lock_and_adapters(monkeypatch):
    assert escape_scaleform_text("<a & b>") == "&lt;a &amp; b&gt;"
    pages = paginate_text("One sentence. Two sentence. Three sentence.", max_chars=26)
    assert len(pages) >= 2

    ui = NativeRoleplayUI(ui_mode="modal")
    assert ui.ui_mode == "modal"
    assert ui.set_ui_mode("hud") == "hud"
    assert ui.set_ui_mode("notification") == "notification"
    assert BridgeConfig({"reply_ui_mode": "hud"}).reply_ui_mode == "hud"

    lock = SceneAutonomyLock(default_seconds=1)
    lock.lock_sim(1001, seconds=10)
    assert lock.is_locked(1001) is True
    lock.unlock_sim(1001)
    assert lock.is_locked(1001) is False

    # Adapter absent by default, available when wickedwhims module present
    reg = AdapterRegistry()
    assert reg.available_names() == []
    assert reg.invoke("wickedwhims", "get_state")["status"] == "adapter_not_loaded"

    monkeypatch.setitem(sys.modules, "wickedwhims", object())
    reg2 = AdapterRegistry([WickedWhimsAdapter()])
    assert reg2.available_names() == ["wickedwhims"]
    assert "wickedwhims" in reg2.describe_all()


def test_phase2_mcp_tools(tmp_path, monkeypatch):
    mods_dir = tmp_path / "Mods"
    mods_dir.mkdir()
    (mods_dir / "WickedWhims_Test.ts4script").write_bytes(b"zip")
    pkg_path = mods_dir / "custom.package"
    write_retail_package(
        [RetailResource(type=TYPE_STBL, group=0x80000000, instance=1,
                        data=build_retail_stbl_v5({0x1: "Hello"}))],
        pkg_path,
    )
    monkeypatch.setenv("SIMS4_MODS_DIR", str(mods_dir))

    mods = server.list_installed_mods()
    assert mods["ok"] is True
    assert "wickedwhims" in mods["detected_script_mods"]
    assert mods["package_count"] == 1
    assert mods["script_count"] == 1

    insp = server.inspect_retail_package(str(pkg_path))
    assert insp["ok"] is True
    assert insp["total_entries"] == 1
    assert insp["entries"][0]["stbl_sample"] == ["Hello"]

    built = server.build_sims4_st_artifacts(output_dir=str(tmp_path / "dist"))
    assert built["ok"] is True
    assert (tmp_path / "dist" / "Sims4ST_Bridge.ts4script").is_file()

    diag = server.diagnose_bridge()
    assert diag["ok"] is True
    assert diag["mods_dir"] == str(mods_dir)
    assert "sims4st_files" in diag
    assert "daemon_status" in diag
    assert "daemon_log_tail" in diag

    # Background index job test
    job = server.rebuild_indexes(tuning=False, python_api=False, tdesc=True, background=True)
    assert job["status"] == "started"
    for _ in range(50):
        st = server.get_index_job_status(job["job_id"])
        if st.get("status") in ("done", "error"):
            break
        time.sleep(0.05)
    assert st["status"] == "done", st
    assert "tdesc" in st["result"]

    # Background catalog job exposes live progress
    jsonl_path = tmp_path / "bg_catalog.jsonl"
    jsonl_path.write_text(
        json.dumps({"record": "stbl", "key": 0x11223344, "text": "Bg Hair", "source": "vanilla:base"}) + "\n"
        + json.dumps({
            "record": "casp",
            "instance": 0x8000000000001234,
            "name": "yfHair_Bg",
            "body_type": 2,
            "part_title_key": 0x11223344,
            "source": "vanilla:base",
        }) + "\n",
        encoding="utf-8",
    )
    cat_job = server.rebuild_catalog_index(
        catalog_jsonl=str(jsonl_path),
        force=True,
        background=True,
    )
    assert cat_job["status"] == "started"
    for _ in range(50):
        cat_st = server.get_index_job_status(cat_job["job_id"])
        if cat_st.get("status") in ("done", "error"):
            break
        time.sleep(0.05)
    assert cat_st["status"] == "done", cat_st
    assert cat_st["progress"]["phase"] == "done"
    assert cat_st["result"]["total_items"] == 1

    # Filtered inspect_retail_package (type_filter + limit) & group filter
    pkg_all = tmp_path / "inspect_sample.package"
    write_retail_package(
        [
            RetailResource(type=TYPE_STBL, group=0x80000000, instance=1, data=build_retail_stbl_v5({0x1: "A"})),
            *[
                RetailResource(type=TYPE_INTERACTION, group=0, instance=10 + i, data=b"<I/>")
                for i in range(5)
            ],
        ],
        pkg_all,
    )
    insp_filtered = server.inspect_retail_package(str(pkg_all), type_filter=f"0x{TYPE_STBL:08X}", limit=1)
    assert insp_filtered["total_entries"] == 6
    assert insp_filtered["returned"] == 1
    assert insp_filtered["entries"][0]["type"] == "STBL"
    insp_grp = server.inspect_retail_package(str(pkg_all), group_filter="0x80000000", limit=10)
    assert insp_grp["returned"] == 1


def test_analyze_last_ui_exception_returns_raw_excerpt(tmp_path):
    from sims4_mcp.live_bridge.diagnostics import analyze_last_exception

    (tmp_path / "lastUIException.txt").write_text(
        "<report><version>2</version><type>ui</type><desyncdata>"
        "TypeError: Error #1009: Cannot access a property or method of a null object reference.\n"
        "\tat widgets.Gameplay.PieMenu::PieMenuMain/Populate()\n"
        "</desyncdata></report>",
        encoding="utf-8",
    )
    res = analyze_last_exception(str(tmp_path))
    assert res["found"] is True
    assert res["exception_type"] == "TypeError"
    assert "Error #1009" in res["message"]
    assert "PieMenuMain/Populate" in res["raw_excerpt"]


def test_list_installed_mods_handles_symlinked_mods_dir(tmp_path, monkeypatch):
    real_steam = tmp_path / "local_share_steam" / "Mods"
    (real_steam / "Sims4ST").mkdir(parents=True)
    (real_steam / "Sims4ST" / "Sims4ST_Bridge.ts4script").write_bytes(b"zip")
    write_retail_package(
        [RetailResource(type=TYPE_STBL, group=0x80000000, instance=1,
                        data=build_retail_stbl_v5({0x1: "Hi"}))],
        real_steam / "Sims4ST" / "Sims4ST_PieMenu.package",
    )
    symlink_root = tmp_path / "steam_symlink"
    symlink_root.symlink_to(tmp_path / "local_share_steam")
    monkeypatch.setenv("SIMS4_MODS_DIR", str(symlink_root / "Mods"))

    mods = server.list_installed_mods()
    assert mods["ok"] is True
    assert mods["script_count"] == 1
    assert mods["package_count"] == 1
    assert "sims4_st" in mods["detected_script_mods"]
    assert mods["scripts"][0]["path"] == "Sims4ST/Sims4ST_Bridge.ts4script"
    assert mods["packages"][0]["path"] == "Sims4ST/Sims4ST_PieMenu.package"


def test_ts4_api_contracts_mocked(tmp_path, monkeypatch):
    """Verify TS4 bridge_mod & cards calls match decompiled TS4 game APIs."""
    import enum
    import types
    import weakref

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod
    from sims4_mcp.roleplay.cards import _BODY_TYPE_SLOTS

    # 1. BodyType slot IDs in cards.py match TS4 BodyType enum values
    assert _BODY_TYPE_SLOTS["full_body"] == 5
    assert _BODY_TYPE_SLOTS["shoes"] == 8
    assert _BODY_TYPE_SLOTS["eyes"] == 35

    # 2. Fake TS4 modules matching real decompiled signatures
    class Age(enum.IntEnum):
        TODDLER = 2
        CHILD = 4
        TEEN = 8
        YOUNGADULT = 16
        ADULT = 32
        ELDER = 64

    class Gender(enum.IntEnum):
        MALE = 4096
        FEMALE = 8192

    class WeatherType(enum.IntEnum):
        Sunny = 1
        Warm = 2

    class BodyType(enum.IntEnum):
        HAT = 1
        HAIR = 2
        FULL_BODY = 5
        UPPER_BODY = 6
        LOWER_BODY = 7
        SHOES = 8
        EYECOLOR = 35

    class OutfitCategory(enum.IntEnum):
        EVERYDAY = 0

    class AutonomyState(enum.IntEnum):
        DISABLED = 0
        LIMITED_ONLY = 1
        FULL = 3

    class FinishingType(enum.IntEnum):
        USER_CANCEL = 5

    class FakeAutonomySettings:
        def __init__(self):
            self.values = {0: AutonomyState.FULL}

        def get_setting(self, _setting_cls, group):
            return self.values[group]

        def set_setting(self, val, group):
            self.values[group] = val

    class FakeAutonomyComp:
        def __init__(self):
            self.settings = FakeAutonomySettings()

        def get_autonomy_settings(self):
            return self.settings

        def get_autonomy_settings_group(self):
            return 0

    class FakeCommodityStat:
        def __init__(self, name, val):
            self.stat_type = type(name, (), {"__name__": name})
            self._val = val

        def get_value(self):
            return self._val

    class FakeCommodityTracker:
        """TS4 BaseStatisticTracker.__iter__ yields stat classes, not instances."""

        def __init__(self):
            self._stats = [FakeCommodityStat("motive_Hunger", -24.4)]

        def __iter__(self):
            return iter([s.stat_type for s in self._stats])

        def get_value(self, stat_type):
            for s in self._stats:
                if s.stat_type is stat_type:
                    return s._val
            return None

        def get_all_commodities(self):
            return list(self._stats)

    class FakeRelTracker:
        def get_relationship_score(self, _tid, _track):
            return 25.0

        def has_bit(self, _tid, _bit):
            return True

        def get_all_bits(self, _tid):
            return []

        def add_relationship_bit(self, *_a):
            pass

        def add_relationship_score(self, *_a):
            pass

    class FakeSimInfo:
        def __init__(self, sim_id, sim_obj):
            self.sim_id = sim_id
            self.full_name = "Jane Doe"
            self.age = Age.YOUNGADULT
            self.gender = Gender.FEMALE
            self.commodity_tracker = FakeCommodityTracker()
            self.relationship_tracker = FakeRelTracker()
            self.trait_tracker = types.SimpleNamespace(personality_traits=())
            self._sim_obj = sim_obj
            self.removed_buffs = []

        def get_sim_instance(self):
            return self._sim_obj

        def get_mood(self):
            return type("Happy", (), {"__name__": "Mood_Happy"})

        def get_mood_intensity(self):
            return 2

        def get_current_outfit(self):
            return (OutfitCategory.EVERYDAY, 0)

        def get_active_buff_types(self):
            return ()

        def add_buff_from_op(self, buff):
            return 42

        def remove_buff(self, handle):
            self.removed_buffs.append(handle)

    class FakeMixerHostSI:
        affordance = object()
        social_group = set()

        def get_name(self):
            return "sim_Chat"

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.position = types.SimpleNamespace(x=0.0, y=0.0, z=0.0)
            self.routing_surface = None
            self.autonomy_component = FakeAutonomyComp()
            self.posture_state = types.SimpleNamespace(posture_name="Stand")
            self.posture = types.SimpleNamespace(carry_target=None)
            self.host_si = FakeMixerHostSI()
            self.pushed_supers = []

        def get_all_running_and_queued_interactions(self):
            return [self.host_si]

        def push_super_affordance(self, aff, target, context):
            self.pushed_supers.append((aff, target, context))
            return types.SimpleNamespace(test_result=types.SimpleNamespace(reason="ok"))

    sim_a = FakeSim(1001)
    sim_b = FakeSim(2001)
    sim_a.host_si.social_group = {sim_a, sim_b}
    info_a = FakeSimInfo(1001, sim_a)
    info_b = FakeSimInfo(2001, sim_b)

    alarm_calls = []

    def fake_add_alarm(owner, span, cb):
        # Match TS4 AlarmHandle: owner MUST be weakref-able (not int!)
        ref = weakref.ref(owner)
        alarm_calls.append((ref, span, cb))
        return object()

    aop_calls = []

    class FakeAOP:
        def __init__(self, affordance, target, sa, si):
            aop_calls.append((affordance, target, sa, si))

        def test_and_execute(self, context):
            return True

    cancelled_calls = []

    class FakeWWSimInteraction:
        def cancel(self, cancel_type, cancel_reason_msg=""):
            cancelled_calls.append((cancel_type, cancel_reason_msg))

    FakeWWSimInteraction.__name__ = "WickedWhimsSexInteraction"

    # Build lightweight fake TS4 sys.modules tree
    fake_aff_super = type("SuperAff", (), {"is_super": True, "guid64": 100})
    fake_aff_mixer = type("MixerAff", (), {"is_super": False, "guid64": 200})
    fake_buff = type("TestBuff", (), {"guid64": 300})

    class FakeMgr:
        def __init__(self, mapping):
            self._m = mapping

        def get(self, k):
            return self._m.get(k)

    class FakeSimMgr(FakeMgr):
        def instanced_sims_gen(self):
            return iter([sim_a, sim_b])

    fake_sim_mgr = FakeSimMgr({1001: info_a, 2001: info_b})
    fake_inter_mgr = FakeMgr({100: fake_aff_super, 200: fake_aff_mixer, 13998: fake_aff_super, 24071: fake_aff_super})
    fake_buff_mgr = FakeMgr({300: fake_buff})

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: fake_sim_mgr
    services_mod.active_sim_info = lambda: info_a
    services_mod.current_zone = lambda: types.SimpleNamespace(id=77, lot=None)
    services_mod.venue_service = lambda: None
    services_mod.weather_service = lambda: types.SimpleNamespace(
        get_current_weather_types=lambda: {WeatherType.Warm, WeatherType.Sunny}
    )
    services_mod.time_service = lambda: types.SimpleNamespace(sim_now=types.SimpleNamespace(hour=lambda: 12, minute=lambda: 30, day=lambda: 1))
    services_mod.object_manager = lambda: types.SimpleNamespace(values=lambda: ())
    services_mod.game_clock_service = lambda: types.SimpleNamespace(clock_speed=1)
    services_mod.account_service = lambda: types.SimpleNamespace(get_current_account=lambda: object())
    services_mod.get_instance_manager = lambda t: {
        1: fake_inter_mgr,
        2: fake_buff_mgr,
        3: FakeMgr({}),
        4: FakeMgr({}),
        5: FakeMgr({}),
        6: FakeMgr({}),
    }.get(t, FakeMgr({}))

    # Dialog & TextInput mocks matching TS4 AutoFactoryInit signatures
    shown_dialogs = []

    class FakeDialogInstance:
        def __init__(self, owner, resolver=None, icon=None, **kwargs):
            self.owner = owner
            self.resolver = resolver
            self.icon = icon
            self.kwargs = kwargs
            self.accepted = True
            self.text_input_responses = {"text_input": "Hello!"}
            self.listeners = []

        def add_listener(self, cb):
            self.listeners.append(cb)

        def show_dialog(self, **kwargs):
            shown_dialogs.append((self, kwargs))

    def make_dialog_cls():
        class _Dialog:
            @classmethod
            def TunableFactory(cls):
                return types.SimpleNamespace(default=lambda owner, **kw: FakeDialogInstance(owner, **kw))
        return _Dialog

    class FakeTextInputLenFixed:
        def __init__(self, *, min_length=None, max_length=20):
            self.min_length = min_length
            self.max_length = max_length

    class FakeUiTextInput:
        def __init__(self, *, sort_order, default_text=None, initial_value=None, title=None,
                     length_restriction=None, restricted_characters=None, check_profanity=False, height=None):
            self.sort_order = sort_order
            self.default_text = default_text
            self.initial_value = initial_value
            self.title = title
            self.length_restriction = length_restriction
            self.restricted_characters = restricted_characters
            self.check_profanity = check_profanity
            self.height = height

    # Stub module hierarchy cleanly via monkeypatch
    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(
            INTERACTION=1, BUFF=2, STATISTIC=3, RELATIONSHIP_BIT=4, ACTION=5, TRAIT=6,
        )),
        "sims4.tuning": types.ModuleType("sims4.tuning"),
        "sims4.tuning.instance_manager": types.SimpleNamespace(Types=types.SimpleNamespace()),
        "sims4.localization": types.SimpleNamespace(LocalizationHelperTuning=types.SimpleNamespace(get_raw_text=lambda s: s)),
        "autonomy": types.ModuleType("autonomy"),
        "autonomy.settings": types.SimpleNamespace(AutonomyState=AutonomyState),
        "alarms": types.SimpleNamespace(add_alarm=fake_add_alarm),
        "clock": types.SimpleNamespace(interval_in_sim_minutes=lambda m: float(m)),
        "interactions": types.ModuleType("interactions"),
        "interactions.aop": types.SimpleNamespace(AffordanceObjectPair=FakeAOP),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type("IC", (), {"SOURCE_SCRIPT": 1, "__init__": lambda self, *a, **kw: None}),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=0, FIRST=1, LAST=2),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
        "interactions.interaction_finisher": types.SimpleNamespace(FinishingType=FinishingType),
        "event_testing": types.ModuleType("event_testing"),
        "event_testing.resolver": types.SimpleNamespace(SingleSimResolver=lambda s: ("resolver", s)),
        "distributor": types.ModuleType("distributor"),
        "distributor.shared_messages": types.SimpleNamespace(IconInfoData=lambda obj_instance=None: ("icon", obj_instance)),
        "ui": types.ModuleType("ui"),
        "ui.ui_dialog": types.SimpleNamespace(UiDialog=make_dialog_cls(), UiDialogResponse=lambda **kw: kw),
        "ui.ui_dialog_generic": types.SimpleNamespace(UiDialogTextInputOkCancel=make_dialog_cls()),
        "ui.ui_dialog_notification": types.SimpleNamespace(UiDialogNotification=make_dialog_cls()),
        "ui.ui_text_input": types.SimpleNamespace(UiTextInput=FakeUiTextInput, _TextInputLengthFixed=FakeTextInputLenFixed),
        "sims": types.ModuleType("sims"),
        "sims.outfits": types.ModuleType("sims.outfits"),
        "sims.outfits.outfit_enums": types.SimpleNamespace(BodyType=BodyType, OutfitCategory=OutfitCategory),
        "sims.sim_info_types": types.SimpleNamespace(Age=Age, Gender=Gender),
        "sims.sim_spawner": types.SimpleNamespace(
            SimCreator=lambda gender=None, age=None, first_name="", last_name="", traits=(): types.SimpleNamespace(
                gender=gender, age=age, first_name=first_name, last_name=last_name, traits=traits
            ),
            SimSpawner=type(
                "FakeSimSpawner",
                (),
                {
                    "create_sim_infos": classmethod(
                        lambda cls, sim_creators, household=None, account=None, creation_source=None: (
                            (
                                [
                                    types.SimpleNamespace(
                                        sim_id=3001,
                                        first_name=sim_creators[0].first_name,
                                        last_name=sim_creators[0].last_name,
                                        _base=types.SimpleNamespace(outfits=b"raw"),
                                        get_sim_instance=lambda: None,
                                        resend_outfits=lambda: None,
                                        resend_current_outfit=lambda: None,
                                    )
                                ],
                                None,
                            )
                            if created_spawns.append((sim_creators, account, creation_source)) is None
                            else ()
                        )
                    ),
                    "spawn_sim": classmethod(
                        lambda cls, sim_info, sim_position=None: spawned_coords.append((sim_info.sim_id, sim_position))
                    ),
                },
            ),
        ),
        "protocolbuffers": types.ModuleType("protocolbuffers"),
        "protocolbuffers.Outfits_pb2": types.SimpleNamespace(
            OutfitList=lambda: fake_outfit_list,
        ),
        "wickedwhims": types.SimpleNamespace(),
    }

    class FakeOutfitMsg:
        def __init__(self):
            self.category = int(OutfitCategory.EVERYDAY)
            self.parts = types.SimpleNamespace(ids=[101, 102, 103])
            self.body_types_list = types.SimpleNamespace(
                body_types=[int(BodyType.UPPER_BODY), int(BodyType.LOWER_BODY), int(BodyType.EYECOLOR)]
            )

    class FakeOutfitList:
        def __init__(self):
            self.outfits = [FakeOutfitMsg()]
            self.serialized = False

        def ParseFromString(self, _raw):
            pass

        def SerializeToString(self):
            self.serialized = True
            return b"outfits_blob"

    fake_outfit_list = FakeOutfitList()
    created_spawns = []
    spawned_coords = []
    info_a._base = types.SimpleNamespace(outfits=b"raw")
    info_a.resend_calls = 0
    info_a.resend_outfits = lambda: setattr(info_a, "resend_calls", info_a.resend_calls + 1)
    info_a.resend_current_outfit = lambda: setattr(info_a, "resend_calls", info_a.resend_calls + 1)

    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)

    # Check A: AutonomyComponent settings lock & unlock
    lock = exec_mod.SceneAutonomyLock(default_seconds=60)
    assert lock.lock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.DISABLED
    assert lock.unlock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.FULL

    # Check B: Mixer pushed via AffordanceObjectPair onto host SI
    res = exec_mod.execute_sim_actions([{"sim_id": 1001, "affordance_id": 200, "target_sim_id": 2001}])
    assert res["results"][0]["status"] == "mixer_queued"
    assert aop_calls and aop_calls[0][0] is fake_aff_mixer and aop_calls[0][3] is sim_a.host_si

    # Check C: Context collection (weather types plural, CommodityTracker get_all_commodities, enum .name)
    ctx_data = ctx_mod.get_scene_context({"actor_sim_id": 1001, "target_sim_id": 2001})
    assert ctx_data["lot"]["weather"] == "Sunny, Warm"
    actor_entry = [s for s in ctx_data["sims"] if s["sim_id"] == 1001][0]
    assert actor_entry["age"] == "YOUNGADULT"
    assert actor_entry["gender"] == "FEMALE"
    assert actor_entry["motives"]["hunger"] == -24
    assert ctx_mod._safe_name(types.SimpleNamespace(full_name="", first_name="Nova", last_name="Curious")) == "Nova Curious"
    empty_obj = type("EmptyName", (), {"full_name": "", "__str__": lambda _self: ""})()
    assert ctx_mod._safe_name(empty_obj, fallback="Sim 1") == "Sim 1"

    # Check D: Timed buff removal passes weakrefable sim_info (not int) + callback removes buff
    mut_res = mut_mod.mutate_game_state({"sim_id": 1001, "add_buffs": [300], "buff_duration_minutes": 15})
    assert mut_res["applied"] is True
    assert len(alarm_calls) == 1
    assert alarm_calls[0][0]() is info_a
    alarm_calls[0][2](None)
    assert info_a.removed_buffs == [42]

    # Check E: NativeRoleplayUI input dialog builds UiTextInput with _TextInputLengthFixed + attribute-accessible text_inputs + icon_override
    ui = NativeRoleplayUI()
    submitted = []
    ui.open_input_dialog(1001, 2001, "Jane Doe", lambda txt: submitted.append(txt))
    assert len(shown_dialogs) == 1
    dlg_inst, show_kw = shown_dialogs[0]
    ti_map = dlg_inst.kwargs["text_inputs"]
    ti = ti_map["text_input"]
    assert hasattr(ti_map, "text_input") and ti_map.text_input is ti
    assert list(ti_map.items()) == [("text_input", ti)]
    assert ti.length_restriction.max_length == 400
    assert callable(dlg_inst.icon) and dlg_inst.icon(dlg_inst.resolver) == ("icon", info_b)
    assert show_kw["icon_override"] == ("icon", info_b)
    dlg_inst.listeners[0](dlg_inst)
    assert submitted == ["Hello!"]

    # Check F: WickedWhims adapter cancels with FinishingType.USER_CANCEL
    sim_a.host_si = FakeWWSimInteraction()
    ww_res = WickedWhimsAdapter().execute("stop_animation", {"sim_id": 1001})
    assert ww_res["stopped"] == 1
    assert cancelled_calls[0][0] == FinishingType.USER_CANCEL

    # Check G: CAS part mutation uses BodyType.EYECOLOR (35) & FULL_BODY (5) exclusion
    applied_slots = mut_mod._apply_cas_parts(info_a, {"eyes": 987654, "full_body": 111222})
    assert set(applied_slots) == {"eyes", "full_body"}
    outfit_out = fake_outfit_list.outfits[0]
    pairs_out = dict(zip(outfit_out.body_types_list.body_types, outfit_out.parts.ids))
    assert pairs_out[35] == 987654
    assert pairs_out[5] == 111222
    assert 6 not in pairs_out and 7 not in pairs_out
    assert fake_outfit_list.serialized is True and info_a.resend_calls == 2

    # Check H: generate_sim_from_card calls SimSpawner.create_sim_infos without invalid 'is_npc' kwarg
    spawn_res = mut_mod.generate_sim_from_card({
        "first_name": "Jane",
        "last_name": "Doe",
        "age": "young_adult",
        "gender": "female",
        "spawn_on_lot": True,
    })
    assert spawn_res["sim_id"] == 3001
    assert spawn_res["full_name"] == "Jane Doe"
    assert len(created_spawns) == 1
    assert created_spawns[0][2] == "Sims4ST:generate_sim_from_card"
    assert spawned_coords == [(3001, sim_a.position)]


def test_bridge_object_resolution_multipart_bed_and_live_adaptation(monkeypatch):
    import enum
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class Age(enum.IntEnum):
        CHILD = 4
        YOUNGADULT = 16

    class FakeTag:
        value_to_name = {
            2176: "Func_Bed",
            424: "BuyCat_Bed",
            1107: "BuildBuy_Color_Brown",
            1929: "Fire_Flammable",
        }

    class FakeDefinition:
        id = 49855
        name = None
        cls = type("object_bedDouble_01", (), {})

        def __repr__(self):
            return "<Definition: 49855>"

    aff_sit_sofa = type("sit_On_Sofa", (), {"is_super": True, "guid64": 31564})
    aff_sit_bed_ct = type("seating_Sit_Bed_CT", (), {"is_super": True, "guid64": 288608})
    aff_sit_bed_yae = type("seating_Sit_Bed_YAE", (), {"is_super": True, "guid64": 288609})
    aff_bed_nap = type("bed_Nap", (), {"is_super": True, "guid64": 13091})
    aff_debug = type("debug_SetState", (), {"is_super": True, "guid64": 99999, "debug": True})
    aff_smile = type("mixer_social_Smile", (), {"is_super": False, "guid64": 25824})

    class FakePart:
        def __init__(self, idx, in_use, supported):
            self.part_group_index = idx
            self.in_use = in_use
            self._supported = supported

        def is_disabled(self):
            return False

        def supports_affordance(self, aff):
            return aff in self._supported

    class FakeBed:
        id = 777001
        is_sim = False
        definition = FakeDefinition()
        position = types.SimpleNamespace(x=2.0, y=0.0, z=3.0)
        routing_surface = "ground"
        in_use = True

        def __init__(self):
            self.parts = [
                FakePart(0, True, {aff_bed_nap}),
                FakePart(1, False, {aff_sit_bed_ct, aff_sit_bed_yae}),
            ]

        def get_tags(self):
            return [1929, 1107, 2176, 424]

        def super_affordances(self):
            return [aff_debug, aff_sit_bed_ct, aff_sit_bed_yae, aff_bed_nap]

    class FakeWallDecor:
        id = 777002
        is_sim = False
        definition = type("DefWall", (), {"id": 111, "name": "object_Painting_Wall", "cls": type("WallDecor", (), {})})()
        position = types.SimpleNamespace(x=0.5, y=0.0, z=0.5)
        routing_surface = "ground"
        in_use = False

        def get_tags(self):
            return [1929]

        def super_affordances(self):
            return []

    bed = FakeBed()
    decor = FakeWallDecor()

    class FakeSim:
        sim_id = 1001
        is_sim = True
        position = types.SimpleNamespace(x=0.0, y=0.0, z=0.0)
        routing_surface = "ground"
        pushed = []

        def get_all_running_and_queued_interactions(self):
            return []

        def push_super_affordance(self, aff, target, context):
            self.pushed.append((aff, target, context.source))
            if aff is aff_sit_bed_yae and isinstance(target, FakePart) and not target.in_use:
                return types.SimpleNamespace(test_result=types.SimpleNamespace(reason="ok"))
            return False

    sim = FakeSim()
    sim_info = types.SimpleNamespace(
        sim_id=1001,
        full_name="Nova Curious",
        age=Age.YOUNGADULT,
        gender="FEMALE",
        get_sim_instance=lambda: sim,
    )
    sim.sim_info = sim_info

    class FakeMgr:
        def __init__(self, m):
            self._m = m

        def get(self, k):
            return self._m.get(k)

        def values(self):
            return self._m.values()

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: FakeMgr({1001: sim_info})
    services_mod.object_manager = lambda: FakeMgr({bed.id: bed, decor.id: decor})
    services_mod.get_instance_manager = lambda _t: FakeMgr({
        31564: aff_sit_sofa,
        288608: aff_sit_bed_ct,
        288609: aff_sit_bed_yae,
        13091: aff_bed_nap,
        25824: aff_smile,
    })

    mods = {
        "services": services_mod,
        "tag": types.SimpleNamespace(Tag=FakeTag),
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(INTERACTION=1)),
        "interactions": types.ModuleType("interactions"),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    assert ctx_mod._object_name(bed) == "object_bedDouble_01"
    assert ctx_mod._resolve_tag_name(2176) == "func_bed"

    nearby = ctx_mod._nearby_objects(sim, radius=16.0)
    assert nearby[0]["name"] == "object_bedDouble_01"
    assert "func_bed" in nearby[0]["tags"]
    assert any(a["id"] == 288609 for a in nearby[0]["affordances"])

    # 1. Requested sit_On_Sofa (31564) rejected on bed -> adapts to seating_Sit_Bed_YAE (288609) on free FakePart(1)
    res = exec_mod.execute_sim_actions([{
        "sim_id": 1001,
        "affordance_id": 31564,
        "target_object_tag": "bed",
        "intent": "sit",
    }])
    assert len(res["results"]) == 1
    item = res["results"][0]
    assert item["status"] == "queued"
    assert item["adapted"] is True
    assert item["affordance_id"] == 288609
    assert item["target_object"] == "object_bedDouble_01"
    assert sim.pushed[-1][0] is aff_sit_bed_yae
    assert sim.pushed[-1][1] is bed.parts[1]
    assert sim.pushed[-1][2] == 10  # SOURCE_SCRIPT_WITH_USER_INTENT

    # 2. Failed object action must NOT fall back to social smile onto the bed or self, and reports available_affordances
    sim.pushed.clear()
    fail_res = exec_mod.execute_sim_actions([{
        "sim_id": 1001,
        "affordance_id": 13091,
        "target_object_tag": "bed",
        "intent": "cook",
    }])
    fitem = fail_res["results"][0]
    assert fitem["status"] == "failed"
    assert fitem["fallback_used"] is False
    assert fitem["target_object"] == "object_bedDouble_01"
    assert any(a["id"] == 288609 for a in fitem["available_affordances"])
    assert not any(aff is aff_smile for aff, _, _ in sim.pushed)


def test_executor_has_met_self_target_and_sim_chat_fallback(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class FakeTracker:
        def __init__(self):
            self.bits = set()

        def has_bit(self, other_id, bit):
            return (other_id, bit) in self.bits

        def add_relationship_bit(self, other_id, bit):
            self.bits.add((other_id, bit))

    has_met_bit = object()

    class FakeSimObj:
        def __init__(self, sim_id, x=0.0):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = types.SimpleNamespace(x=x, z=0.0)
            self.routing_surface = 0
            self.pushed = []
            self.sim_info = None

        def get_all_running_and_queued_interactions(self):
            return []

        def push_super_affordance(self, aff, target, _ctx):
            self.pushed.append((aff, target))
            return types.SimpleNamespace(interaction=None)

    class FakeSimInfo:
        def __init__(self, sim_id, inst, name):
            self.sim_id = sim_id
            self.full_name = name
            self._inst = inst
            self.relationship_tracker = FakeTracker()
            inst.sim_info = self

        def get_sim_instance(self):
            return self._inst

        def get_mood(self):
            return None

        def get_mood_intensity(self):
            return 0

        def get_current_outfit(self):
            return ("EVERYDAY", 0)

    sim_a = FakeSimObj(1001, x=0.0)
    sim_b = FakeSimObj(2001, x=25.0)
    info_a = FakeSimInfo(1001, sim_a, "Nova")
    info_b = FakeSimInfo(2001, sim_b, "Summer")
    aff_chat = type("sim_Chat", (), {"is_super": True, "guid64": 13998})

    class FakeMgr:
        def __init__(self, m):
            self._m = m

        def get(self, k):
            return self._m.get(k)

        def values(self):
            return self._m.values()

        def instanced_sims_gen(self):
            return list(self._m.values())

    sim_mgr = FakeMgr({1001: info_a, 2001: info_b})
    sim_mgr.instanced_sims_gen = lambda: [sim_a, sim_b]

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.active_sim_info = lambda: info_a
    services_mod.object_manager = lambda: FakeMgr({})
    services_mod.get_instance_manager = lambda t: (
        FakeMgr({13998: aff_chat}) if t == 1 else FakeMgr({ctx_mod.BIT_HAS_MET: has_met_bit})
    )
    services_mod.current_zone = lambda: None
    services_mod.venue_service = lambda: None
    services_mod.weather_service = lambda: None
    services_mod.time_service = lambda: None

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)),
        "interactions": types.ModuleType("interactions"),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1. Self-target social rejected cleanly
    self_res = exec_mod.execute_sim_actions([{"sim_id": 1001, "affordance_id": 13998, "target_sim_id": 1001}])
    assert self_res["results"][0]["reason"] == "self_target_social"

    # 2. Unacquainted pair gets BIT_HAS_MET added and falls back from missing 25824 to sim_Chat (13998)
    res = exec_mod.execute_sim_actions([{"sim_id": 1001, "affordance_id": 999999, "target_sim_id": 2001}])
    assert res["results"][0]["status"] == "fallback_queued"
    assert res["results"][0]["fallback_affordance_id"] == 13998
    assert info_a.relationship_tracker.has_bit(2001, has_met_bit)
    assert info_b.relationship_tracker.has_bit(1001, has_met_bit)

    # 3. get_scene_context widens sim search up to 50m so partner at x=25 is included with radius=12
    sc = ctx_mod.get_scene_context({"actor_sim_id": 1001, "radius": 12.0})
    assert [s["sim_id"] for s in sc["sims"]] == [1001, 2001]

    # 4. _sample_object_affordances skips infant_/ghost_/picker_ noise
    noisy_obj = types.SimpleNamespace(
        super_affordances=lambda: [
            type("infant_PlayIn_Generic", (), {"guid64": 1, "cheat": False, "debug": False}),
            type("Gardening_Ghost_Decay_Plants", (), {"guid64": 2, "cheat": False, "debug": False}),
            type("simPicker_Chat", (), {"guid64": 3, "cheat": False, "debug": False}),
            type("seating_Sit", (), {"guid64": 31564, "cheat": False, "debug": False}),
        ]
    )
    sampled = ctx_mod._sample_object_affordances(noisy_obj, limit=6)
    assert [a["id"] for a in sampled] == [31564]


def test_autonomy_lock_fills_and_freezes_needs(monkeypatch):
    import enum
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st.config import BridgeConfig
    from sims4_mcp.bridge_mod.sims4_st.ipc import BridgeIPCClient
    from sims4_mcp.bridge_mod.sims4_st.runtime import BridgeRuntime

    class AutonomyState(enum.IntEnum):
        DISABLED = 0
        LIMITED_ONLY = 1
        FULL = 3

    class FakeAutonomySettings:
        def __init__(self):
            self.values = {0: AutonomyState.FULL}

        def get_setting(self, _setting_cls, group):
            return self.values[group]

        def set_setting(self, val, group):
            self.values[group] = val

    class FakeAutonomyComp:
        def __init__(self):
            self.settings = FakeAutonomySettings()

        def get_autonomy_settings(self):
            return self.settings

        def get_autonomy_settings_group(self):
            return 0

    class FakeMotive:
        def __init__(self, name, value, visible=True, best_value=100.0, initial_modifiers=()):
            self.stat_type = type(name, (), {"__name__": name})
            self.value = value
            self._visible = visible
            self.best_value = best_value
            self.max_value = 100.0
            self.modifiers = list(initial_modifiers)
            self.progress_calls = 0

        def is_visible(self):
            return self._visible

        def get_value(self):
            return self.value

        def set_value(self, val):
            self.value = val

        def has_decay_rate_modifier(self, val):
            return val in self.modifiers

        def get_decay_rate_modifier(self):
            return 0 if 0 in self.modifiers else 1.0

        def add_decay_rate_modifier(self, val):
            self.modifiers.append(val)

        def remove_decay_rate_modifier(self, val):
            self.modifiers.remove(val)

        def send_commodity_progress_msg(self):
            self.progress_calls += 1

    class FakeTrackerPrimary:
        def __init__(self, comms):
            self._comms = comms
            self.best_value_calls = []

        def get_all_commodities(self):
            return list(self._comms)

        def get_statistic(self, stat_type, add=False):
            for c in self._comms:
                if c.stat_type is stat_type:
                    return c
            return None

        def set_all_commodities_to_best_value(self, visible_only=False):
            self.best_value_calls.append(visible_only)
            for c in self._comms:
                if not visible_only or c.is_visible():
                    c.set_value(c.best_value)

    class FakeTrackerFallback:
        def __init__(self, comms):
            self._comms = comms

        def get_all_commodities(self):
            return list(self._comms)

        def get_statistic(self, stat_type, add=False):
            for c in self._comms:
                if c.stat_type is stat_type:
                    return c
            return None

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.autonomy_component = FakeAutonomyComp()

    class FakeSimInfo:
        def __init__(self, sim_id, sim_obj, tracker):
            self.sim_id = sim_id
            self._sim_obj = sim_obj
            self.commodity_tracker = tracker

        def get_sim_instance(self):
            return self._sim_obj

    hunger = FakeMotive("motive_Hunger", -40.0, visible=True)
    # Pre-existing zero decay modifier (e.g. player cheat) must be preserved on unlock
    energy = FakeMotive("motive_Energy", -10.0, visible=True, initial_modifiers=(0,))
    hidden = FakeMotive("commodity_HiddenSkill", 5.0, visible=False)
    tracker_a = FakeTrackerPrimary([hunger, energy, hidden])
    sim_a = FakeSim(1001)
    info_a = FakeSimInfo(1001, sim_a, tracker_a)

    fb_bladder = FakeMotive("motive_Bladder", -55.0, visible=True)
    fb_hidden = FakeMotive("commodity_Internal", 12.0, visible=False)
    tracker_b = FakeTrackerFallback([fb_bladder, fb_hidden])
    sim_b = FakeSim(2001)
    info_b = FakeSimInfo(2001, sim_b, tracker_b)

    sim_map = {1001: info_a, 2001: info_b}
    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda sid: sim_map.get(sid))

    monkeypatch.setitem(sys.modules, "services", services_mod)
    monkeypatch.setitem(sys.modules, "autonomy", types.ModuleType("autonomy"))
    monkeypatch.setitem(sys.modules, "autonomy.settings", types.SimpleNamespace(AutonomyState=AutonomyState))

    # 1. lock_sim fills visible motives via set_all_commodities_to_best_value(visible_only=True)
    #    and freezes decay only on visible motives that weren't already frozen.
    lock = SceneAutonomyLock(default_seconds=60, freeze_needs=True, need_fill_interval_s=5.0)
    assert lock.lock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.DISABLED
    assert tracker_a.best_value_calls == [True]
    assert hunger.value == 100.0
    assert energy.value == 100.0
    assert hidden.value == 5.0
    assert hunger.modifiers == [0]
    assert hunger.progress_calls == 1
    assert energy.modifiers == [0]  # not duplicated
    assert energy.progress_calls == 0
    assert hidden.modifiers == []

    # 2. Re-locking tops up motives without duplicating the 0 decay modifier
    hunger.value = 30.0
    assert lock.lock_sim(1001)
    assert tracker_a.best_value_calls == [True, True]
    assert hunger.value == 100.0
    assert hunger.modifiers == [0]
    assert hunger.progress_calls == 1

    # 3. unlock_sim restores autonomy and removes ONLY modifiers added by SceneAutonomyLock
    assert lock.unlock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.FULL
    assert hunger.modifiers == []
    assert hunger.progress_calls == 2
    assert energy.modifiers == [0]  # pre-existing cheat preserved!
    assert energy.progress_calls == 0

    # 4. BridgeRuntime.handle_rpc("release_autonomy", {}) unlocks all locked Sims
    rt = BridgeRuntime(config=BridgeConfig({"scene_lock_seconds": 60, "freeze_needs_while_locked": True}))
    rt.autonomy_lock.lock_sim(1001)
    rt.autonomy_lock.lock_sim(2001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.DISABLED
    assert sim_b.autonomy_component.settings.values[0] == AutonomyState.DISABLED
    assert fb_bladder.value == 100.0  # fallback fill path
    assert fb_hidden.value == 12.0
    assert fb_bladder.modifiers == [0]
    assert fb_hidden.modifiers == []
    rel_res = rt.handle_rpc("release_autonomy", {})
    assert rel_res == {"released": True}
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.FULL
    assert sim_b.autonomy_component.settings.values[0] == AutonomyState.FULL
    assert hunger.modifiers == []
    assert energy.modifiers == [0]
    assert fb_bladder.modifiers == []

    # 5. pump_main_thread() triggers tick() -> refills drained motives & unlocks on expiry
    now_holder = {"t": 100.0}
    monkeypatch.setattr("sims4_mcp.bridge_mod.sims4_st.executor.time.monotonic", lambda: now_holder["t"])
    lock_tick = SceneAutonomyLock(default_seconds=20, freeze_needs=True, need_fill_interval_s=5.0)
    ipc = BridgeIPCClient(on_tick=lock_tick.tick)
    hunger.value = -25.0
    lock_tick.lock_sim(1001, seconds=20)
    assert hunger.value == 100.0
    assert hunger.modifiers == [0]

    # Drain mid-lock; before interval, no refill yet
    hunger.value = 10.0
    now_holder["t"] = 102.0
    ipc.pump_main_thread()
    assert hunger.value == 10.0

    # After interval, tick refills motives while keeping lock active
    now_holder["t"] = 106.0
    ipc.pump_main_thread()
    assert hunger.value == 100.0
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.DISABLED

    # After expiry, tick unlocks and restores autonomy + decay even with no incoming RPCs
    now_holder["t"] = 121.0
    ipc.pump_main_thread()
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.FULL
    assert hunger.modifiers == []
    assert energy.modifiers == [0]

    # 6. freeze_needs=False leaves motives and decay untouched
    hunger.value = -33.0
    prog_before = hunger.progress_calls
    lock_off = SceneAutonomyLock(default_seconds=60, freeze_needs=False)
    assert lock_off.lock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.DISABLED
    assert hunger.value == -33.0
    assert hunger.modifiers == []
    assert lock_off.unlock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.FULL
    assert hunger.progress_calls == prog_before


def test_visit_situation_keep_in_scene_and_executor_hardening(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    class FakeInteraction:
        def __init__(self, name, guid64=0, target=None, tags=()):
            self.affordance = type(name, (), {"__name__": name, "guid64": guid64})
            self.target = target
            self._tags = tags
            self.cancelled = []

        def get_tags(self):
            return self._tags

        def cancel(self, finishing_type, cancel_reason_msg=""):
            self.cancelled.append((finishing_type, cancel_reason_msg))

    class FakeTracker:
        def __init__(self):
            self.bits = set()

        def has_bit(self, other_id, bit):
            return (other_id, bit) in self.bits

        def add_relationship_bit(self, other_id, bit):
            self.bits.add((other_id, bit))

    class LeaveSituation:
        def __init__(self, sid):
            self.id = sid

    class VisitSituation:
        def __init__(self, sid):
            self.id = sid

    class FakeSitType:
        @staticmethod
        def default_job():
            return "visitor_job"

    class FakeGuestInfo:
        def __init__(self, sim_id, job, purpose):
            self.sim_id = sim_id
            self.job = job
            self.purpose = purpose

        @classmethod
        def construct_from_purpose(cls, sim_id, job, purpose):
            return cls(sim_id, job, purpose)

    class FakeGuestList:
        def __init__(self, invite_only=False):
            self.invite_only = invite_only
            self.guests = []

        def add_guest_info(self, info):
            self.guests.append(info)

    class FakeSitMgr:
        _leave_situation_id = 999
        DEFAULT_VISIT_SITUATION = FakeSitType
        LEAVE_INTERACTION_TAGS = frozenset({"leave_tag"})

        def __init__(self):
            self.removed = []
            self.destroyed = []
            self.created = []
            self.sim_sits = {}
            self.active_sits = {}

        def get_situations_sim_is_in(self, sim):
            return list(self.sim_sits.get(sim.sim_id, ()))

        def remove_sim_from_situation(self, sim, sit_id):
            self.removed.append((sim.sim_id, sit_id))
            self.sim_sits[sim.sim_id] = [s for s in self.sim_sits.get(sim.sim_id, ()) if s.id != sit_id]

        def get(self, sit_id):
            return self.active_sits.get(sit_id)

        def create_visit_situation(self, sim, duration_override=None):
            sit_id = 500 + len(self.created)
            self.created.append(("visit", sim.sim_id, duration_override))
            self.active_sits[sit_id] = VisitSituation(sit_id)
            return sit_id

        def create_situation(self, sit_type, guest_list=None, user_facing=False, duration_override=None):
            sit_id = 700 + len(self.created)
            self.created.append(("create", sit_type, guest_list, user_facing, duration_override))
            self.active_sits[sit_id] = VisitSituation(sit_id)
            return sit_id

        def destroy_situation_by_id(self, sit_id):
            self.destroyed.append(sit_id)
            self.active_sits.pop(sit_id, None)

    class FakePart:
        def __init__(self, idx):
            self.idx = idx
            self.in_use = False

        def is_disabled(self):
            return False

        def supports_affordance(self, _aff):
            return True

    class FakeBench:
        id = 888001
        is_sim = False
        definition = type("Def", (), {"id": 30099, "name": "object_sitDecoBenchCE3x1_01", "cls": None})()
        position = types.SimpleNamespace(x=1.0, z=1.0)
        routing_surface = 0
        in_use = False

        def __init__(self):
            self.parts = [FakePart(0), FakePart(1)]

        def get_tags(self):
            return ["buycatss_outdoorbench"]

        def super_affordances(self):
            return []

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = types.SimpleNamespace(x=0.0, z=0.0)
            self.routing_surface = 0
            self.interactions = []
            self.pushed = []
            self.sim_info = None

        def get_all_running_and_queued_interactions(self):
            return list(self.interactions)

        def push_super_affordance(self, aff, target, _ctx):
            self.pushed.append((aff, target))
            return types.SimpleNamespace(interaction=None)

    class FakeSimInfo:
        def __init__(self, sim_id, name, sim_obj=None, is_selectable=False):
            self.sim_id = sim_id
            self.first_name, self.last_name = (name.split(" ", 1) + [""])[:2]
            self.full_name = name
            self._sim_obj = sim_obj
            self.is_selectable = is_selectable
            self.is_npc = not is_selectable
            self.relationship_tracker = FakeTracker()
            if sim_obj is not None:
                sim_obj.sim_info = self

        def get_sim_instance(self):
            return self._sim_obj

        def get_mood(self):
            return None

        def get_mood_intensity(self):
            return 0

        def get_current_outfit(self):
            return ("EVERYDAY", 0)

    has_met_bit = object()
    player_sim = FakeSim(1001)
    npc_sim = FakeSim(2001)
    player_info = FakeSimInfo(1001, "Nova Curious", player_sim, is_selectable=True)
    npc_info = FakeSimInfo(2001, "Jane Doe", npc_sim, is_selectable=False)
    gone_info = FakeSimInfo(3001, "Departed Sim", None, is_selectable=False)
    spawned_info = FakeSimInfo(4001, "Jane Doe", None, is_selectable=False)

    leave_si = FakeInteraction("npc_leave_lot_now", guid64=111)
    npc_sim.interactions.append(leave_si)
    bench = FakeBench()
    aff_sit = type("seating_Sit", (), {"is_super": True, "guid64": 31564})
    aff_chat = type("sim_Chat", (), {"is_super": True, "guid64": 13998})
    sit_mgr = FakeSitMgr()
    sit_mgr.sim_sits[2001] = [LeaveSituation(999)]

    sim_map = {1001: player_info, 2001: npc_info, 3001: gone_info, 4001: spawned_info}

    class FakeMgr:
        def __init__(self, m):
            self._m = m

        def get(self, k):
            return self._m.get(k)

        def values(self):
            return self._m.values()

        def instanced_sims_gen(self):
            return [s._sim_obj for s in self._m.values() if s._sim_obj is not None]

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: FakeMgr(sim_map)
    services_mod.active_sim_info = lambda: player_info
    services_mod.object_manager = lambda: FakeMgr({bench.id: bench})
    services_mod.get_zone_situation_manager = lambda: sit_mgr
    services_mod.account_service = lambda: types.SimpleNamespace(get_current_account=lambda: "acct")
    services_mod.current_zone = lambda: None
    services_mod.venue_service = lambda: None
    services_mod.weather_service = lambda: None
    services_mod.time_service = lambda: None
    services_mod.get_instance_manager = lambda t: (
        FakeMgr({31564: aff_sit, 13998: aff_chat})
        if t == 1
        else FakeMgr({ctx_mod.BIT_HAS_MET: has_met_bit})
        if t == 2
        else FakeMgr({})
    )

    class FakeSimCreator:
        def __init__(self, **kw):
            self.kw = kw

    class FakeSimSpawner:
        @staticmethod
        def create_sim_infos(creators, **_kw):
            return ([spawned_info], None)

        @staticmethod
        def spawn_sim(_sinfo, sim_position=None):
            return True

    mods = {
        "services": services_mod,
        "date_and_time": types.SimpleNamespace(TimeSpan=types.SimpleNamespace(ZERO=0)),
        "interactions": types.ModuleType("interactions"),
        "interactions.interaction_finisher": types.SimpleNamespace(
            FinishingType=types.SimpleNamespace(SITUATIONS=17)
        ),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
        "situations": types.ModuleType("situations"),
        "situations.situation_guest_list": types.SimpleNamespace(
            SituationGuestInfo=FakeGuestInfo,
            SituationGuestList=FakeGuestList,
            SituationInvitationPurpose=types.SimpleNamespace(INVITED=1),
        ),
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(
            Types=types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2, TRAIT=3)
        ),
        "sims": types.ModuleType("sims"),
        "sims.sim_info_types": types.SimpleNamespace(
            Age=types.SimpleNamespace(TODDLER=1, CHILD=2, TEEN=3, YOUNGADULT=4, ADULT=5, ELDER=6),
            Gender=types.SimpleNamespace(MALE=1, FEMALE=2),
        ),
        "sims.sim_spawner": types.SimpleNamespace(SimCreator=FakeSimCreator, SimSpawner=FakeSimSpawner),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1. generate_sim_from_card sets has_met, locks NPC, creates visit situation with TimeSpan.ZERO
    lock = exec_mod.SceneAutonomyLock(default_seconds=60, freeze_needs=False)
    spawn_res = mut_mod.generate_sim_from_card(
        {"first_name": "Jane", "last_name": "Doe", "age": "young_adult", "gender": "female", "spawn_on_lot": True},
        autonomy_lock=lock,
    )
    assert spawn_res["visit_situation_id"] == 700
    assert player_info.relationship_tracker.has_bit(4001, has_met_bit)
    assert spawned_info.relationship_tracker.has_bit(1001, has_met_bit)
    assert lock.is_locked(4001)

    # 2. Locking NPC cancels leave_lot, removes LeaveSituation, creates visit situation, unlock destroys it
    assert lock.lock_sim(2001)
    assert leave_si.cancelled == [(17, "Sims4ST keep in scene")]
    assert (2001, 999) in sit_mgr.removed
    assert ("visit", 2001, 0) in sit_mgr.created
    npc_visit_id = lock._visit_situations[2001]
    assert lock.unlock_sim(2001)
    assert npc_visit_id in sit_mgr.destroyed

    # 3. execute_sim_actions rejects uninstanced target cleanly
    uninst = exec_mod.execute_sim_actions(
        [{"sim_id": 1001, "affordance_id": 13998, "target_sim_id": 3001}],
        autonomy_lock=lock,
    )
    assert uninst["results"][0]["status"] == "failed"
    assert uninst["results"][0]["reason"] == "target_sim_not_instanced"

    # 4. execute_sim_actions locks target_sim_id and skips duplicate opposing social in same batch
    dup_res = exec_mod.execute_sim_actions(
        [
            {"sim_id": 1001, "affordance_id": 13998, "target_sim_id": 2001},
            {"sim_id": 2001, "affordance_id": 13998, "target_sim_id": 1001},
        ],
        autonomy_lock=lock,
    )
    assert dup_res["results"][0]["status"] == "queued"
    assert dup_res["results"][1]["status"] == "skipped_duplicate_social"
    assert lock.is_locked(1001) and lock.is_locked(2001)

    # 5. Distinct multi-part bench slots assigned in one batch + already_active check
    bench_res = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 31564, "target_object_id": bench.id},
        {"sim_id": 2001, "affordance_id": 31564, "target_object_id": bench.id},
    ])
    assert bench_res["results"][0]["status"] == "queued"
    assert bench_res["results"][1]["status"] == "queued"
    assert player_sim.pushed[-1][1] is bench.parts[0]
    assert npc_sim.pushed[-1][1] is bench.parts[1]

    player_sim.interactions.append(FakeInteraction("seating_Sit", guid64=31564, target=bench.parts[0]))
    already_res = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 31564, "target_object_id": bench.id},
    ])
    assert already_res["results"][0]["status"] == "already_active"

    # 6. context.py omits uninstanced target_sim_id, adds instanced flag, filters noise, prioritizes seating_Sit
    sc = ctx_mod.get_scene_context({"actor_sim_id": 1001, "target_sim_id": 3001, "radius": 12.0})
    assert all(s["sim_id"] != 3001 for s in sc["sims"])
    assert all(s["instanced"] is True for s in sc["sims"])

    sample_obj = types.SimpleNamespace(
        super_affordances=lambda: [
            type("Gardening_Water_Unit_autonomous", (), {"guid64": 1, "cheat": False, "debug": False}),
            type("Gardening_Harvest_Continuation", (), {"guid64": 2, "cheat": False, "debug": False}),
            type("Purchase_Seeds_Common", (), {"guid64": 3, "cheat": False, "debug": False}),
            type("knitting_CreateObject_Finished", (), {"guid64": 4, "cheat": False, "debug": False}),
            type("generic_SitIntimate", (), {"guid64": 5, "cheat": False, "debug": False}),
            type("generic_SofaNap", (), {"guid64": 6, "cheat": False, "debug": False}),
            type("seating_Sit", (), {"guid64": 31564, "cheat": False, "debug": False}),
        ]
    )
    sampled = ctx_mod._sample_object_affordances(sample_obj, limit=6)
    assert [a["id"] for a in sampled] == [31564, 6]


def test_capture_apply_reuse_sim_appearance_and_open_cas(monkeypatch):
    import base64
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    class FakeBodyType:
        HAT = 1
        HAIR = 2
        FULL_BODY = 5
        UPPER_BODY = 6
        LOWER_BODY = 7
        SHOES = 8
        EYECOLOR = 35

    class FakeOutfitCategory:
        EVERYDAY = 0

    class FakeOutfitMsg:
        def __init__(self, ids=(101, 202, 303), btypes=(2, 6, 7)):
            self.category = FakeOutfitCategory.EVERYDAY
            self.parts = types.SimpleNamespace(ids=list(ids))
            self.body_types_list = types.SimpleNamespace(body_types=list(btypes))

    class FakeOutfitList:
        def __init__(self):
            self.outfits = [FakeOutfitMsg()]

        def ParseFromString(self, raw):
            if raw == b"saved_outfits_blob":
                self.outfits = [FakeOutfitMsg(ids=(999, 888, 777), btypes=(2, 6, 7))]

        def SerializeToString(self):
            return b"saved_outfits_blob"

    class FakeGeneticData:
        def __init__(self, raw=b""):
            self.raw = raw

        def SerializeToString(self):
            return self.raw

        def MergeFromString(self, data):
            self.raw = data

    class FakeSimInfo:
        def __init__(self, sim_id, first_name, last_name, inst=None):
            self.sim_id = sim_id
            self.first_name = first_name
            self.last_name = last_name
            self.age = types.SimpleNamespace(name="YOUNGADULT")
            self.gender = types.SimpleNamespace(name="FEMALE")
            self.physique = "0.2,0.5"
            self.skin_tone = 12345
            self.skin_tone_val_shift = -0.25
            self.voice_pitch = 0.65
            self.voice_actor = 2
            self.voice_effect = 0
            self.facial_attributes = b"face_bytes_v1"
            self.genetic_data = FakeGeneticData(b"gen_bytes_v1")
            self._base = types.SimpleNamespace(outfits=b"saved_outfits_blob")
            self._inst = inst
            self.resent = []
            self.outfits_set = []
            self.relationship_tracker = types.SimpleNamespace(
                has_bit=lambda _o, _b: True,
                add_relationship_bit=lambda _o, _b: None,
            )

        def get_sim_instance(self):
            return self._inst

        def add_trait(self, _t):
            pass

        def resend_physical_attributes(self):
            self.resent.append("physical")

        def resend_outfits(self):
            self.resent.append("outfits")

        def resend_current_outfit(self):
            self.resent.append("current_outfit")

        def set_current_outfit(self, val):
            self.outfits_set.append(val)

    active_info = FakeSimInfo(1001, "Nova", "Curious", inst=types.SimpleNamespace(position=None))
    jane_src = FakeSimInfo(2001, "Jane", "Doe", inst=None)
    jane_fresh = FakeSimInfo(3001, "Jane", "Doe", inst=None)
    jane_fresh.physique = "0,0"
    jane_fresh.skin_tone = 1
    jane_fresh.facial_attributes = b""
    jane_fresh._base.outfits = b""
    jane_fresh.genetic_data = FakeGeneticData(b"")

    sim_map = {1001: active_info, 2001: jane_src}
    create_calls = []
    spawn_calls = []
    cheat_calls = []

    class FakeMgr:
        def __init__(self, m):
            self._m = m

        def get(self, k):
            return self._m.get(k)

        def values(self):
            return self._m.values()

    class FakeSimSpawner:
        @staticmethod
        def create_sim_infos(creators, **_kw):
            create_calls.append(creators[0])
            sim_map[3001] = jane_fresh
            return ([jane_fresh], None)

        @staticmethod
        def spawn_sim(sinfo, sim_position=None):
            spawn_calls.append(sinfo.sim_id)
            return True

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: FakeMgr(sim_map)
    services_mod.active_sim_info = lambda: active_info
    services_mod.account_service = lambda: types.SimpleNamespace(get_current_account=lambda: "acct")
    services_mod.client_manager = lambda: types.SimpleNamespace(
        get_first_client=lambda: types.SimpleNamespace(id=7)
    )
    services_mod.get_instance_manager = lambda _t: FakeMgr({})

    sims4_mod = types.ModuleType("sims4")
    sims4_commands_mod = types.SimpleNamespace(
        client_cheat=lambda cmd, cid: cheat_calls.append((cmd, cid))
    )
    sims4_mod.commands = sims4_commands_mod

    mods = {
        "services": services_mod,
        "protocolbuffers": types.SimpleNamespace(
            Outfits_pb2=types.SimpleNamespace(OutfitList=FakeOutfitList)
        ),
        "sims4": sims4_mod,
        "sims4.resources": types.SimpleNamespace(
            Types=types.SimpleNamespace(TRAIT=1, RELATIONSHIP_BIT=2)
        ),
        "sims4.commands": sims4_commands_mod,
        "sims": types.ModuleType("sims"),
        "sims.outfits": types.ModuleType("sims.outfits"),
        "sims.outfits.outfit_enums": types.SimpleNamespace(
            BodyType=FakeBodyType,
            OutfitCategory=FakeOutfitCategory,
        ),
        "sims.sim_info_types": types.SimpleNamespace(
            Age=types.SimpleNamespace(TODDLER=1, CHILD=2, TEEN=3, YOUNGADULT=4, ADULT=5, ELDER=6),
            Gender=types.SimpleNamespace(MALE=1, FEMALE=2),
        ),
        "sims.sim_spawner": types.SimpleNamespace(
            SimCreator=lambda **kw: kw,
            SimSpawner=FakeSimSpawner,
        ),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1. Capture Jane's look
    cap = mut_mod.capture_sim_appearance({"sim_id": 2001})
    assert cap["ok"] is True
    assert cap["full_name"] == "Jane Doe"
    assert cap["outfit_count"] == 1
    app = cap["appearance"]
    assert app["physique"] == "0.2,0.5"
    assert app["skin_tone"] == 12345
    assert app["skin_tone_val_shift"] == -0.25
    assert app["voice_pitch"] == 0.65
    assert app["voice_actor"] == 2
    assert base64.b64decode(app["facial_attributes_b64"]) == b"face_bytes_v1"
    assert base64.b64decode(app["outfits_b64"]) == b"saved_outfits_blob"
    assert base64.b64decode(app["genetic_data_b64"]) == b"gen_bytes_v1"
    assert app["cas_parts_by_slot"] == {"hair": 999, "top": 888, "bottom": 777}

    # 2. Spawn with reuse_existing=True reuses existing Jane Doe (2001), no create_sim_infos call
    reuse_res = mut_mod.generate_sim_from_card({
        "first_name": "Jane",
        "last_name": "Doe",
        "age": "young_adult",
        "gender": "female",
        "reuse_existing": True,
        "spawn_on_lot": True,
        "appearance": app,
    })
    assert reuse_res["sim_id"] == 2001
    assert reuse_res["reused_existing"] is True
    assert create_calls == []
    assert spawn_calls == [2001]

    # 3. Spawn with reuse_existing=False creates fresh copy (3001) and restores full saved appearance
    fresh_res = mut_mod.generate_sim_from_card({
        "first_name": "Jane",
        "last_name": "Doe",
        "age": "young_adult",
        "gender": "female",
        "reuse_existing": False,
        "spawn_on_lot": True,
        "appearance": app,
    })
    assert fresh_res["sim_id"] == 3001
    assert fresh_res["reused_existing"] is False
    assert len(create_calls) == 1
    assert jane_fresh.physique == "0.200,0.500,0.000,0.000,0.0,0.0"
    assert jane_fresh.skin_tone == 12345
    assert jane_fresh.facial_attributes == b"face_bytes_v1"
    assert jane_fresh._base.outfits == b"saved_outfits_blob"
    assert jane_fresh.genetic_data.raw == b"gen_bytes_v1"
    assert "physical" in jane_fresh.resent
    assert "outfits" in jane_fresh.resent
    assert "outfits" in fresh_res["applied_appearance"]

    # 4. apply_sim_appearance_rpc applies appearance onto target
    jane_fresh.physique = "0,0"
    apply_res = mut_mod.apply_sim_appearance_rpc({
        "sim_id": 3001,
        "appearance": {"physique": "0.8,0.1"},
    })
    assert apply_res["ok"] is True
    assert jane_fresh.physique == "0.800,0.100,0.000,0.000,0.0,0.0"

    # 5. open_sim_in_cas runs cas.fulleditmode + sims.modify_in_cas_with_householdId
    cas_res = mut_mod.open_sim_in_cas({"sim_id": 2001, "full_edit": True})
    assert cas_res == {
        "ok": True,
        "sim_id": 2001,
        "full_edit": True,
        "command": "sims.modify_in_cas_with_householdId 2001",
    }
    assert cheat_calls == [
        ("testingcheats on", 7),
        ("cas.fulleditmode", 7),
        ("sims.modify_in_cas_with_householdId 2001", 7),
    ]


def test_social_mixer_deferred_queue_and_live_social_adaptation(monkeypatch):
    import sys
    import time
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    exec_mod._SOCIAL_INDEX_CACHE.update({"mgr_id": None, "size": -1, "items": []})

    class FakeTracker:
        def __init__(self):
            self.bits = set()

        def has_bit(self, other_id, bit):
            return (other_id, bit) in self.bits

        def add_relationship_bit(self, other_id, bit):
            self.bits.add((other_id, bit))

    class FakeSimObj:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = types.SimpleNamespace(x=0.0, z=0.0)
            self.routing_surface = 0
            self.running_sis = []
            self.pushed_supers = []
            self.sim_info = None

        def get_all_running_and_queued_interactions(self):
            return list(self.running_sis)

        def push_super_affordance(self, aff, target, _ctx):
            self.pushed_supers.append((aff, target))
            si = types.SimpleNamespace(
                affordance=aff,
                target=target,
                target_sim=target,
                social_group=None,
                is_running=False,
            )
            self.running_sis.append(si)
            return types.SimpleNamespace(interaction=si)

    class FakeSimInfo:
        def __init__(self, sim_id, inst):
            self.sim_id = sim_id
            self.age = types.SimpleNamespace(name="YOUNGADULT")
            self._inst = inst
            self.relationship_tracker = FakeTracker()
            inst.sim_info = self

        def get_sim_instance(self):
            return self._inst

    sim_a = FakeSimObj(1001)
    sim_b = FakeSimObj(2001)
    info_a = FakeSimInfo(1001, sim_a)
    info_b = FakeSimInfo(2001, sim_b)

    aff_chat = type("sim_Chat", (), {"is_super": True, "guid64": 13998, "cheat": False, "debug": False})
    aff_hug_missing_gate = type(
        "mixer_social_Hug_Friendly_Middlescore_NoMoodTest",
        (),
        {"is_super": False, "guid64": 316225, "cheat": False, "debug": False},
    )
    aff_hug_live = type(
        "mixer_social_Hug_targeted_Friendly_alwaysOn",
        (),
        {"is_super": False, "guid64": 25691, "cheat": False, "debug": False},
    )
    aff_hug_toddler = type(
        "mixer_social_Hug_toddler",
        (),
        {"is_super": False, "guid64": 25692, "cheat": False, "debug": False},
    )

    aop_log = []
    reject_modes = {"nat": True, "test": False}

    class FakeAOP:
        def __init__(self, affordance, target, sa, si):
            self.affordance = affordance
            self.target = target
            self.sa = sa
            self.si = si

        def test_and_execute(self, _ctx):
            aop_log.append(("test", self.affordance.guid64, self.si is not None))
            if self.si is None and reject_modes["nat"]:
                return False
            if reject_modes["test"]:
                return False
            return True

        def execute(self, _ctx):
            aop_log.append(("force", self.affordance.guid64, self.si is not None))
            return True

    class FakeMgr:
        def __init__(self, mapping):
            self.types = dict(mapping)

        def get(self, k):
            return self.types.get(k)

    sim_mgr = FakeMgr({1001: info_a, 2001: info_b})
    inter_mgr = FakeMgr({
        13998: aff_chat,
        316225: aff_hug_missing_gate,
        25691: aff_hug_live,
        25692: aff_hug_toddler,
    })
    bit_mgr = FakeMgr({ctx_mod.BIT_HAS_MET: object()})

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.get_instance_manager = lambda t: (
        inter_mgr if t == 1 else bit_mgr
    )

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)),
        "interactions": types.ModuleType("interactions"),
        "interactions.aop": types.SimpleNamespace(AffordanceObjectPair=FakeAOP),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # Case 1: Sims not yet in sim_Chat -> mixer_deferred -> tick fires Hug once social_group is ready
    pq = exec_mod.PendingMixerQueue(poll_interval_s=0.1)
    res_def = exec_mod.execute_sim_actions(
        [{"sim_id": 1001, "affordance_id": 316225, "target_sim_id": 2001, "intent": "hug"}],
        pending_mixers=pq,
    )
    assert res_def["results"][0]["status"] == "mixer_deferred"
    assert pq.pending_count() == 1
    assert sim_a.pushed_supers and sim_a.pushed_supers[0][0] is aff_chat

    # Not running yet -> tick waits
    assert pq.tick(now=time.monotonic() + 0.5) == 0
    assert pq.pending_count() == 1

    # sim_Chat transitions to active social_group -> tick dispatches Hug on host_si
    sim_a.running_sis[0].social_group = {sim_a, sim_b}
    sim_a.running_sis[0].is_running = True
    assert pq.tick(now=time.monotonic() + 1.0) == 1
    assert pq.pending_count() == 0
    assert any(kind == "test" and gid == 316225 and has_si for kind, gid, has_si in aop_log)

    # Case 2: Missing Hug ID adapts to live alwaysOn Hug (skipping toddler) + soft-gate force execute
    inter_mgr.types.pop(316225)
    exec_mod._SOCIAL_INDEX_CACHE.update({"mgr_id": None, "size": -1, "items": []})
    reject_modes["test"] = True
    aop_log.clear()

    res_adapt = exec_mod.execute_sim_actions(
        [{"sim_id": 1001, "affordance_id": 316225, "target_sim_id": 2001, "intent": "I hug her"}],
        pending_mixers=pq,
    )
    item = res_adapt["results"][0]
    assert item["status"] == "mixer_forced"
    assert item["affordance_id"] == 25691
    assert item["adapted"] is True
    assert item["fallback_used"] is False
    assert any(kind == "force" and gid == 25691 and has_si for kind, gid, has_si in aop_log)
    assert not any(gid == 25692 for _k, gid, _h in aop_log)


def test_live_mood_resolution_and_reliable_buff_application(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    mut_mod._MOOD_BUFF_CACHE.update({"mgr_id": None, "size": -1, "by_mood": {}})
    mut_mod._APPLIED_MOOD_BUFFS.clear()

    mood_flirty = type("Mood_Flirty", (), {})
    mood_playful = type("Mood_Playful", (), {})

    buff_flirty_hidden = type(
        "MoodBuff_Hidden_Flirty",
        (),
        {"guid64": 12838, "mood_type": mood_flirty, "mood_weight": 2, "visible": False},
    )
    buff_flirty_toddler = type(
        "buff_Toddler_Flirty",
        (),
        {"guid64": 90001, "mood_type": mood_flirty, "mood_weight": 2, "visible": True},
    )
    buff_flirty_weak = type(
        "buff_Random_Flirty_Low",
        (),
        {"guid64": 90002, "mood_type": mood_flirty, "mood_weight": 1, "visible": True},
    )
    buff_flirty_good = type(
        "buff_Custom_Flirty_Spark",
        (),
        {"guid64": 90003, "mood_type": mood_flirty, "mood_weight": 2, "visible": True},
    )
    buff_playful_good = type(
        "e_buff_playful",
        (),
        {"guid64": 90004, "mood_type": mood_playful, "mood_weight": 2, "visible": True},
    )

    class FakeSimInfo:
        def __init__(self):
            self.sim_id = 1001
            self.active_buffs = set()
            self.debug_calls = []
            self.removed = []

        def add_buff_from_op(self, _buff):
            # Simulate op silently refusing / failing to apply
            return None

        def debug_add_buff_by_type(self, buff):
            self.debug_calls.append(buff)
            self.active_buffs.add(buff)

        def remove_buff_by_type(self, buff):
            self.removed.append(buff)
            self.active_buffs.discard(buff)

        def has_buff(self, buff):
            return buff in self.active_buffs

        def get_mood(self):
            if buff_playful_good in self.active_buffs:
                return mood_playful
            if buff_flirty_good in self.active_buffs:
                return mood_flirty
            return type("Mood_Fine", (), {})

    sinfo = FakeSimInfo()

    class FakeMgr:
        def __init__(self, mapping):
            self.types = dict(mapping)

        def get(self, k):
            return self.types.get(k)

    sim_mgr = FakeMgr({1001: sinfo})
    buff_mgr = FakeMgr({
        12838: buff_flirty_hidden,
        90001: buff_flirty_toddler,
        90002: buff_flirty_weak,
        90003: buff_flirty_good,
        90004: buff_playful_good,
    })

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.get_instance_manager = lambda _t: buff_mgr
    services_mod.current_zone = lambda: None

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(BUFF=2, TRAIT=3, STATISTIC=4, RELATIONSHIP_BIT=5, ACTION=6)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1. mood='flirty' picks visible weight-2 buff and falls back to debug_add_buff_by_type
    res1 = mut_mod.mutate_game_state({"sim_id": 1001, "mood": "flirty", "add_buffs": [999999]})
    assert res1["applied"] is True
    assert res1["mood_requested"] == "flirty"
    assert res1["buffs_added"] == [90003]
    assert res1["buffs_missing"] == [999999]
    assert res1["current_mood"] == "Mood_Flirty"
    assert buff_flirty_good in sinfo.debug_calls
    assert buff_flirty_hidden not in sinfo.active_buffs
    assert buff_flirty_toddler not in sinfo.active_buffs

    # 2. Switching to mood='playful' removes previous tracked flirty mood buff
    res2 = mut_mod.mutate_game_state({"sim_id": 1001, "mood": "playful"})
    assert res2["applied"] is True
    assert res2["mood_requested"] == "playful"
    assert res2["buffs_added"] == [90004]
    assert 90003 in res2["buffs_removed"]
    assert buff_flirty_good in sinfo.removed
    assert res2["current_mood"] == "Mood_Playful"


def test_action_and_mutation_debug_metadata_enrichment(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.is_sim = True
            self.running_sis = []
            self.posture = None

        def get_all_running_and_queued_interactions(self):
            return list(self.running_sis)

        def push_super_affordance(self, _aff, _target, _ctx):
            return types.SimpleNamespace(success=True, execute_result=True)

    class FakeRelTracker:
        def __init__(self):
            self.scores = {}
            self.bits = set()

        def has_bit(self, tid, bit):
            return (tid, bit) in self.bits

        def add_relationship_bit(self, tid, bit):
            self.bits.add((tid, bit))

        def add_relationship_score(self, tid, delta, track):
            key = (tid, track)
            # Simulate float noise like 8.399999999999
            self.scores[key] = self.scores.get(key, 5.4) + float(delta)

        def get_relationship_score(self, tid, track):
            return self.scores.get((tid, track), 0.0)

    class FakeSimInfo:
        def __init__(self, sim_id, full_name):
            self.sim_id = sim_id
            self.full_name = full_name
            self.sim = FakeSim(sim_id)
            self.relationship_tracker = FakeRelTracker()

        def get_sim_instance(self):
            return self.sim

        def get_mood(self):
            return type("Mood_Happy", (), {})

    info_a = FakeSimInfo(1001, "Alex Player")
    info_b = FakeSimInfo(2001, "Jane Doe")

    aff_missing = type("si_BrokenSocial", (), {"guid64": 555001, "is_super": True})
    aff_chat = type("sim_Chat", (), {"guid64": exec_mod.SIM_CHAT_AFFORDANCE_ID, "is_super": True})
    track_friendship = object()
    buff_happy = type("Buff_Happy", (), {"guid64": 10655})

    class FakeSimFailSuper(FakeSim):
        def push_super_affordance(self, aff, _target, _ctx):
            if aff is aff_missing:
                return False
            return True

    info_a.sim = FakeSimFailSuper(1001)

    class FakeAOP:
        def __init__(self, affordance, target, si=None, **_kw):
            self.affordance = affordance
            self.target = target
            self.si = si

        def test(self, _ctx):
            if self.affordance is aff_missing:
                return False
            return True

        def execute(self, _ctx):
            return self.affordance is aff_chat

    class FakeMgr:
        def __init__(self, mapping):
            self.types = dict(mapping)

        def get(self, k):
            return self.types.get(k)

    sim_mgr = FakeMgr({1001: info_a, 2001: info_b})
    inter_mgr = FakeMgr({555001: aff_missing, exec_mod.SIM_CHAT_AFFORDANCE_ID: aff_chat})
    stat_mgr = FakeMgr({ctx_mod.TRACK_FRIENDSHIP: track_friendship})
    bit_mgr = FakeMgr({ctx_mod.BIT_HAS_MET: object()})
    buff_mgr = FakeMgr({10655: buff_happy})

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.current_zone = lambda: None
    services_mod.get_instance_manager = lambda t: {
        1: inter_mgr,
        2: buff_mgr,
        4: stat_mgr,
        5: bit_mgr,
    }.get(t)

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(
            Types=types.SimpleNamespace(INTERACTION=1, BUFF=2, TRAIT=3, STATISTIC=4, RELATIONSHIP_BIT=5, ACTION=6)
        ),
        "interactions": types.ModuleType("interactions"),
        "interactions.aop": types.SimpleNamespace(AffordanceObjectPair=FakeAOP),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    act_res = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 555001, "target_sim_id": 2001},
    ])
    entry = act_res["results"][0]
    assert entry["status"] == "fallback_queued"
    assert entry["sim_name"] == "Alex Player"
    assert entry["target_sim_name"] == "Jane Doe"
    assert entry["requested_affordance"] == "si_BrokenSocial"
    assert entry["fallback_affordance"] == "sim_Chat"
    assert entry["fallback_reason"]

    # Force float precision artifact like 5.3999999999999 + 3.0 = 8.3999999999999
    info_b.relationship_tracker.scores[(1001, track_friendship)] = 5.399999999999
    mut_res = mut_mod.mutate_game_state({
        "sim_id": 2001,
        "target_sim_id": 1001,
        "relationship_deltas": {"friendship": 3},
        "add_buffs": [10655],
    })
    assert mut_res["relationships"]["friendship"] == 8.4
    assert mut_res["relationship_deltas"]["friendship"] == 3.0
    assert mut_res["buff_names_added"] == ["Buff_Happy"]


def test_kiss_never_adapts_to_offer_rose_and_prefers_exact_force(monkeypatch):
    import sys
    import time
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    exec_mod._SOCIAL_INDEX_CACHE.update({"mgr_id": None, "size": -1, "items": []})

    aff_chat = type("sim_Chat", (), {"guid64": 13998, "is_super": True, "cheat": False, "debug": False})
    aff_kiss = type(
        "mixer_social_Kiss_targeted_romance_middleScore",
        (),
        {"guid64": 28612, "is_super": False, "cheat": False, "debug": False},
    )
    aff_kiss_cheek = type(
        "mixer_social_KissCheek_targeted_romance_alwaysOn",
        (),
        {"guid64": 97070, "is_super": False, "cheat": False, "debug": False},
    )
    aff_offer_rose = type(
        "mixer_social_OfferRose_targeted_romance_emotionSpeficic",
        (),
        {"guid64": 25864, "is_super": False, "cheat": False, "debug": False},
    )
    aff_flirt = type(
        "mixer_social_Flirt_targeted_romance_alwaysOn",
        (),
        {"guid64": 26162, "is_super": False, "cheat": False, "debug": False},
    )
    aff_jealousy = type(
        "reaction_Jealousy_Kiss_LovedOne",
        (),
        {"guid64": 125245, "is_super": True, "cheat": False, "debug": False},
    )
    aff_wedding_auto = type(
        "Wedding_BrideGroom_Kiss_Auto",
        (),
        {"guid64": 14565, "is_super": False, "cheat": False, "debug": False},
    )

    class FakeHostSI:
        def __init__(self, target):
            self.affordance = aff_chat
            self.target = target
            self.target_sim = target
            self.social_group = {target}
            self.is_running = True

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.is_sim = True
            self.running_sis = []
            self.pushed_supers = []

        def get_all_running_and_queued_interactions(self):
            return list(self.running_sis)

        def push_super_affordance(self, aff, target, _ctx):
            self.pushed_supers.append((aff, target))
            si = FakeHostSI(target)
            self.running_sis.append(si)
            return types.SimpleNamespace(success=True, interaction=si)

    class FakeRelTracker:
        def __init__(self):
            self.bits = set()

        def has_bit(self, tid, bit):
            return (tid, bit) in self.bits

        def add_relationship_bit(self, tid, bit):
            self.bits.add((tid, bit))

    class FakeSimInfo:
        def __init__(self, sim_id, sim_obj):
            self.sim_id = sim_id
            self.age = types.SimpleNamespace(name="YOUNGADULT")
            self._sim_obj = sim_obj
            self.relationship_tracker = FakeRelTracker()

        def get_sim_instance(self):
            return self._sim_obj

    sim_a = FakeSim(1001)
    sim_b = FakeSim(2001)
    sim_a.running_sis.append(FakeHostSI(sim_b))
    info_a = FakeSimInfo(1001, sim_a)
    info_b = FakeSimInfo(2001, sim_b)

    aop_log = []

    class FakeAOP:
        def __init__(self, affordance, target, sa, si=None):
            self.affordance = affordance
            self.target = target
            self.sa = sa
            self.si = si

        def test_and_execute(self, _ctx):
            aop_log.append(("test", self.affordance.guid64))
            # Romance gate rejects Kiss (28612) while OfferRose (25864) would pass if tried
            if self.affordance.guid64 == 28612:
                return False
            return True

        def execute(self, _ctx):
            aop_log.append(("force", self.affordance.guid64))
            return True

    class FakeMgr:
        def __init__(self, mapping):
            self.types = dict(mapping)

        def get(self, k):
            return self.types.get(k)

    sim_mgr = FakeMgr({1001: info_a, 2001: info_b})
    inter_mgr = FakeMgr({
        13998: aff_chat,
        28612: aff_kiss,
        97070: aff_kiss_cheek,
        25864: aff_offer_rose,
        26162: aff_flirt,
        125245: aff_jealousy,
        14565: aff_wedding_auto,
    })
    bit_mgr = FakeMgr({ctx_mod.BIT_HAS_MET: object()})

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.get_instance_manager = lambda t: inter_mgr if t == 1 else bit_mgr

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)),
        "interactions": types.ModuleType("interactions"),
        "interactions.aop": types.SimpleNamespace(AffordanceObjectPair=FakeAOP),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1. Strict stem matching never returns OfferRose, Flirt, Jealousy, or Wedding Auto for "I try to kiss her"
    matches = exec_mod._find_live_social_affordances(
        sim_a,
        sim_b,
        requested_affordance=aff_kiss_cheek,
        intent="I try to kiss her",
        sim_info=info_a,
        inter_mgr=inter_mgr,
    )
    match_ids = [m.guid64 for m in matches]
    assert match_ids == [28612]
    assert 25864 not in match_ids
    assert 26162 not in match_ids
    assert 125245 not in match_ids
    assert 14565 not in match_ids

    # 2. execute_sim_actions force-executes Kiss (28612) instead of swapping to OfferRose (25864)
    res = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 28612, "target_sim_id": 2001, "intent": "kiss"},
    ])
    item = res["results"][0]
    assert item["status"] == "mixer_forced"
    assert item["affordance_id"] == 28612
    assert item.get("adapted", False) is False
    assert aop_log == [("test", 28612), ("test", 28612), ("force", 28612)]

    # 3. PendingMixerQueue.tick() also force-executes primary Kiss (28612) before trying any fallback
    aop_log.clear()
    pq = exec_mod.PendingMixerQueue(poll_interval_s=0.1)
    pq.enqueue(1001, 2001, 28612, intent="kiss", fallback_ids=[25864])
    assert pq.tick(now=time.monotonic() + 0.5) == 1
    assert aop_log == [("test", 28612), ("test", 28612), ("force", 28612)]


def test_complete_autonomy_suppression_hooks_and_sweeps(monkeypatch):
    import enum
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod
    from sims4_mcp.bridge_mod.sims4_st.config import BridgeConfig
    from sims4_mcp.bridge_mod.sims4_st.runtime import BridgeRuntime

    class AutonomyState(enum.IntEnum):
        DISABLED = 0
        LIMITED_ONLY = 1
        FULL = 3

    class InteractionSource(enum.IntEnum):
        PIE_MENU = 1
        AUTONOMY = 2
        SCRIPT_WITH_USER_INTENT = 10

    class FinishingType(enum.IntEnum):
        USER_CANCEL = 3
        SITUATIONS = 17

    class TestResult:
        def __init__(self, result, reason=None):
            self.result = result
            self.reason = reason

        def __bool__(self):
            return bool(self.result)

    class EnqueueResult:
        NONE = "NONE"

    class PushInteractionResult:
        PUSHED = 0
        NO_RESULT = 2

    class FakeAutonomySettings:
        def __init__(self):
            self.values = {0: AutonomyState.FULL}

        def get_setting(self, _cls, group):
            return self.values[group]

        def set_setting(self, val, group):
            self.values[group] = val

    class AutonomyComponent:
        def __init__(self, owner):
            self.owner = owner
            self.settings = FakeAutonomySettings()
            self.calls = []

        def get_autonomy_settings(self):
            return self.settings

        def get_autonomy_settings_group(self):
            return 0

        def cancel_actively_running_full_autonomy_request(self, long_delay=False):
            self.calls.append(("cancel_full", long_delay))

        def _destroy_full_autonomy_alarm(self):
            self.calls.append(("destroy_full_alarm",))

        def _destroy_get_comfortable_alarm(self):
            self.calls.append(("destroy_comfort_alarm",))

        def start_autonomy_alarm(self):
            self.calls.append(("start_alarm",))

        def _test_full_autonomy(self):
            return TestResult(True, "allowed")

        def run_subaction_autonomy(self):
            return "RAN_SUBACTION"

        def push_get_comfortable_interaction(self):
            return "PUSHED_COMFORT"

        def _push_interaction(self, _sel):
            return PushInteractionResult.PUSHED

        def queue_autonomy_request(self, _req):
            return "QUEUED"

    class FakeSI:
        def __init__(self, name, source, is_carry=False):
            self.affordance = type(name, (), {})
            self.context = types.SimpleNamespace(source=source)
            self.is_carry_interaction = is_carry
            self.cancelled = []

        def cancel(self, finishing_type, cancel_reason_msg=""):
            self.cancelled.append((finishing_type, cancel_reason_msg))

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.autonomy_component = AutonomyComponent(self)
            self.interactions = []

        def get_all_running_and_queued_interactions(self):
            return list(self.interactions)

    class FakeSimInfo:
        def __init__(self, sim_id, sim_obj):
            self.sim_id = sim_id
            self._sim_obj = sim_obj

        def get_sim_instance(self):
            return self._sim_obj

    sim_locked = FakeSim(1001)
    sim_partner = FakeSim(2001)
    sim_other = FakeSim(3001)

    si_auto = FakeSI("fridge_GrabSnack", InteractionSource.AUTONOMY)
    si_stand = FakeSI("sim_Stand", InteractionSource.AUTONOMY)
    si_pie = FakeSI("mixer_social_Kiss", InteractionSource.PIE_MENU)
    si_script = FakeSI("sim_Chat", InteractionSource.SCRIPT_WITH_USER_INTENT)
    sim_locked.interactions.extend([si_auto, si_stand, si_pie, si_script])

    sim_map = {
        1001: FakeSimInfo(1001, sim_locked),
        2001: FakeSimInfo(2001, sim_partner),
        3001: FakeSimInfo(3001, sim_other),
    }
    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda sid: sim_map.get(sid))

    autonomy_comp_mod = types.SimpleNamespace(
        AutonomyComponent=AutonomyComponent,
        PushInteractionResult=PushInteractionResult,
    )
    mods = {
        "services": services_mod,
        "autonomy": types.ModuleType("autonomy"),
        "autonomy.settings": types.SimpleNamespace(AutonomyState=AutonomyState),
        "autonomy.autonomy_component": autonomy_comp_mod,
        "event_testing": types.ModuleType("event_testing"),
        "event_testing.results": types.SimpleNamespace(TestResult=TestResult, EnqueueResult=EnqueueResult),
        "interactions": types.ModuleType("interactions"),
        "interactions.context": types.SimpleNamespace(InteractionSource=InteractionSource),
        "interactions.interaction_finisher": types.SimpleNamespace(FinishingType=FinishingType),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    exec_mod._ACTIVE_AUTONOMY_LOCKS.clear()
    try:
        rt = BridgeRuntime(config=BridgeConfig({"scene_lock_seconds": 600, "freeze_needs_while_locked": False}))
        held = rt.handle_rpc("hold_autonomy", {"sim_ids": [1001, 2001]})
        assert held == {"held": [1001, 2001]}

        # 1. DISABLED set, alarms cancelled, autonomous interaction cancelled while stand/pie/script kept
        assert sim_locked.autonomy_component.settings.values[0] == AutonomyState.DISABLED
        assert sim_partner.autonomy_component.settings.values[0] == AutonomyState.DISABLED
        assert sim_other.autonomy_component.settings.values[0] == AutonomyState.FULL
        assert ("cancel_full", True) in sim_locked.autonomy_component.calls
        assert ("destroy_full_alarm",) in sim_locked.autonomy_component.calls
        assert ("destroy_comfort_alarm",) in sim_locked.autonomy_component.calls
        assert si_auto.cancelled == [(FinishingType.USER_CANCEL, "Sims4ST autonomy locked")]
        assert si_stand.cancelled == []
        assert si_pie.cancelled == []
        assert si_script.cancelled == []

        # 2. Guarded AutonomyComponent methods blocked for locked Sim, untouched for unlocked Sim
        assert bool(sim_locked.autonomy_component._test_full_autonomy()) is False
        assert sim_locked.autonomy_component.run_subaction_autonomy() == EnqueueResult.NONE
        assert sim_locked.autonomy_component.push_get_comfortable_interaction() is None
        assert sim_locked.autonomy_component._push_interaction(object()) == PushInteractionResult.NO_RESULT
        assert sim_locked.autonomy_component.queue_autonomy_request(object()) is None

        assert bool(sim_other.autonomy_component._test_full_autonomy()) is True
        assert sim_other.autonomy_component.run_subaction_autonomy() == "RAN_SUBACTION"
        assert sim_other.autonomy_component.push_get_comfortable_interaction() == "PUSHED_COMFORT"
        assert sim_other.autonomy_component._push_interaction(object()) == PushInteractionResult.PUSHED
        assert sim_other.autonomy_component.queue_autonomy_request(object()) == "QUEUED"

        # 3. tick() sweeps newly queued autonomous interactions
        late_auto = FakeSI("tv_Watch", InteractionSource.AUTONOMY)
        sim_locked.interactions.append(late_auto)
        now_val = rt.autonomy_lock._last_autonomy_sweep_ts + 2.0
        rt.autonomy_lock.tick(now=now_val)
        assert late_auto.cancelled == [(FinishingType.USER_CANCEL, "Sims4ST autonomy locked")]

        # 4. unlock restores state, restarts alarm, and unblocks methods
        assert rt.autonomy_lock.unlock_sim(1001) is True
        assert sim_locked.autonomy_component.settings.values[0] == AutonomyState.FULL
        assert ("start_alarm",) in sim_locked.autonomy_component.calls
        assert bool(sim_locked.autonomy_component._test_full_autonomy()) is True
        assert sim_locked.autonomy_component.run_subaction_autonomy() == "RAN_SUBACTION"
        rt.autonomy_lock.unlock_all()
    finally:
        exec_mod._ACTIVE_AUTONOMY_LOCKS.clear()
        exec_mod._uninstall_autonomy_component_hooks(AutonomyComponent)


def test_forced_mixer_bypasses_execute_time_tests_clears_lockout_and_validates_host_si(monkeypatch):
    import enum
    import functools
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    exec_mod._SOCIAL_INDEX_CACHE.update({"mgr_id": None, "size": -1, "items": []})

    logged_info = []
    logged_warn = []
    monkeypatch.setattr(exec_mod, "log_info", lambda msg: logged_info.append(msg))
    monkeypatch.setattr(exec_mod, "log_warn", lambda msg: logged_warn.append(msg))

    class FinishingType(enum.Enum):
        NATURAL = 1
        FAILED_TESTS = 2

    class TestResult:
        TRUE = None

        def __init__(self, result, reason=""):
            self.result = bool(result)
            self.reason = reason

        def __bool__(self):
            return self.result

    TestResult.TRUE = TestResult(True)

    class ExecuteResult:
        def __init__(self, result, interaction=None, test_result=None):
            self.result = bool(result)
            self.interaction = interaction
            self.test_result = test_result

        def __bool__(self):
            return self.result

    class FlexMethod:
        def __init__(self, func):
            self._func = func

        def __get__(self, inst, owner):
            return functools.partial(self._func, owner, inst)

    class FakeSocialGroup(set):
        def __init__(self, members):
            super().__init__(members)
            self._mixer_lock_out_registry = {}

    class FakeMixerInteraction:
        def __init__(self, affordance, sim, target, super_interaction=None):
            self.affordance = affordance
            self.sim = sim
            self.target = target
            self.super_interaction = super_interaction
            self.is_finishing = False
            self.is_super = False
            self.finishing_type = None
            self.cancel_reason_msg = None
            self._finish_callbacks = []

        @FlexMethod
        def test(cls, inst, skip_safe_tests=False, **kwargs):
            return TestResult(False, "middlescore_gate_failed")

        def register_on_finishing_callback(self, cb):
            self._finish_callbacks.append(cb)

        def trigger_finish(self, finishing_type, cancel_reason_msg=""):
            self.finishing_type = finishing_type
            self.cancel_reason_msg = cancel_reason_msg
            for cb in list(self._finish_callbacks):
                cb(self)

    class FakeHostSI:
        def __init__(self, affordance, target, social_group=None, is_super=True, is_finishing=False, is_running=True):
            self.affordance = affordance
            self.target = target
            self.target_sim = target
            self.social_group = social_group
            self.is_super = is_super
            self.is_finishing = is_finishing
            self.is_running = is_running

    class FakeSim:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.is_sim = True
            self.running_sis = []
            self.pushed_supers = []

        def get_all_running_and_queued_interactions(self):
            return list(self.running_sis)

        def push_super_affordance(self, aff, target, _ctx):
            self.pushed_supers.append((aff, target))
            si = FakeHostSI(aff, target, social_group=None, is_super=True, is_running=False)
            self.running_sis.append(si)
            return ExecuteResult(True, interaction=si)

    class FakeRelTracker:
        def __init__(self):
            self.bits = set()

        def has_bit(self, tid, bit):
            return (tid, bit) in self.bits

        def add_relationship_bit(self, tid, bit):
            self.bits.add((tid, bit))

    class FakeSimInfo:
        def __init__(self, sim_id, sim_obj):
            self.sim_id = sim_id
            self.age = types.SimpleNamespace(name="YOUNGADULT")
            self._sim_obj = sim_obj
            self.relationship_tracker = FakeRelTracker()

        def get_sim_instance(self):
            return self._sim_obj

    aff_chat = type("sim_Chat", (), {"guid64": 13998, "is_super": True, "cheat": False, "debug": False})
    aff_hug = type(
        "mixer_social_Hug_Friendly_Middlescore_NoMoodTest",
        (),
        {"guid64": 316225, "is_super": False, "cheat": False, "debug": False},
    )

    sim_a = FakeSim(1001)
    sim_b = FakeSim(2001)
    info_a = FakeSimInfo(1001, sim_a)
    info_b = FakeSimInfo(2001, sim_b)

    sg = FakeSocialGroup({sim_a, sim_b})
    sg._mixer_lock_out_registry[aff_hug] = object()

    bad_mixer_si = FakeHostSI(aff_hug, sim_b, social_group=sg, is_super=False, is_finishing=False, is_running=True)
    bad_finishing_si = FakeHostSI(aff_chat, sim_b, social_group=sg, is_super=True, is_finishing=True, is_running=True)
    bad_transition_si = FakeHostSI(aff_chat, sim_b, social_group=None, is_super=True, is_finishing=False, is_running=True)
    good_host_si = FakeHostSI(aff_chat, sim_b, social_group=sg, is_super=True, is_finishing=False, is_running=True)

    # 4. _find_host_social_si skips mixer, finishing SI, and social_group=None SI
    sim_a.running_sis = [bad_mixer_si, bad_finishing_si, bad_transition_si]
    assert exec_mod._find_host_social_si(sim_a, sim_b, require_running=True) is None

    sim_a.running_sis = [bad_mixer_si, bad_finishing_si, bad_transition_si, good_host_si]
    assert exec_mod._find_host_social_si(sim_a, sim_b, require_running=True) is good_host_si

    aop_records = []
    created_interactions = []

    class FakeAOP:
        def __init__(self, affordance, target, sa, si, **kwargs):
            self.affordance = affordance
            self.target = target
            self.sa = sa
            self.si = si
            self.kwargs = dict(kwargs)
            aop_records.append(self)

        def test_and_execute(self, _ctx):
            return ExecuteResult(False, test_result=TestResult(False, "middlescore_gate_failed"))

        def execute(self, ctx):
            inst = FakeMixerInteraction(self.affordance, ctx.sim, self.target, super_interaction=self.si)
            created_interactions.append(inst)
            return ExecuteResult(True, interaction=inst)

    class FakeMgr:
        def __init__(self, mapping):
            self.types = dict(mapping)

        def get(self, k):
            return self.types.get(k)

    sim_mgr = FakeMgr({1001: info_a, 2001: info_b})
    inter_mgr = FakeMgr({13998: aff_chat, 316225: aff_hug})
    bit_mgr = FakeMgr({ctx_mod.BIT_HAS_MET: object()})

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.get_instance_manager = lambda t: inter_mgr if t == 1 else bit_mgr

    class FakeInteractionContext:
        SOURCE_SCRIPT = 4
        SOURCE_SCRIPT_WITH_USER_INTENT = 10

        def __init__(self, s, src, pri, insert_strategy=None):
            self.sim = s
            self.source = src
            self.priority = pri
            self.insert_strategy = insert_strategy

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)),
        "event_testing": types.ModuleType("event_testing"),
        "event_testing.results": types.SimpleNamespace(TestResult=TestResult),
        "interactions": types.ModuleType("interactions"),
        "interactions.aop": types.SimpleNamespace(AffordanceObjectPair=FakeAOP),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=FakeInteractionContext,
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1 & 2. Execute-time bypass, lockout cleared, and force_reason surfaced
    res = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 316225, "target_sim_id": 2001, "intent": "hug"},
    ])
    item = res["results"][0]
    assert item["status"] == "mixer_forced"
    assert item["affordance_id"] == 316225
    assert item["force_reason"] == "middlescore_gate_failed"
    assert aff_hug not in sg._mixer_lock_out_registry

    forced_aop = aop_records[-1]
    assert forced_aop.kwargs.get("skip_safe_tests") is True
    assert forced_aop.kwargs.get("skip_test_on_execute") is True

    inst = created_interactions[-1]
    # Execute-time queue test passes for this forced instance
    assert bool(inst.test(skip_safe_tests=True)) is True

    # Class / other instances are NOT mutated
    fresh_inst = FakeMixerInteraction(aff_hug, sim_a, sim_b, super_interaction=good_host_si)
    assert bool(fresh_inst.test(skip_safe_tests=True)) is False
    assert bool(FakeMixerInteraction.test(skip_safe_tests=True)) is False

    # Finishing states still fail the per-instance test
    inst.is_finishing = True
    assert bool(inst.test(skip_safe_tests=True)) is False
    inst.is_finishing = False
    good_host_si.is_finishing = True
    assert bool(inst.test(skip_safe_tests=True)) is False
    good_host_si.is_finishing = False
    assert bool(inst.test(skip_safe_tests=True)) is True

    # 5. Cancel diagnostics warn on FAILED_TESTS and stay quiet on NATURAL
    logged_warn.clear()
    inst.trigger_finish(FinishingType.NATURAL)
    assert logged_warn == []
    inst.trigger_finish(FinishingType.FAILED_TESTS, cancel_reason_msg="Failed tests")
    assert len(logged_warn) == 1
    assert "FAILED_TESTS" in logged_warn[0]
    assert "mixer_social_Hug_Friendly_Middlescore_NoMoodTest" in logged_warn[0]

    # 3. Native AOP without host SI passes push_super_on_prepare=True
    aop_records.clear()
    ctx = sys.modules["interactions.context"].InteractionContext(sim_a, 10, 2)
    ok_nat, nat_status, _nat_err = exec_mod._try_native_social_mixer_aop(
        aff_hug, sim_b, aff_chat, ctx, allow_force_execute=True
    )
    assert ok_nat is True
    assert nat_status == "mixer_forced"
    assert aop_records[0].kwargs.get("push_super_on_prepare") is True
    assert aop_records[0].kwargs.get("skip_safe_tests") is True
    assert aop_records[0].kwargs.get("skip_test_on_execute") is True


def test_delete_sim_destroys_removes_cleans_empty_household_and_guards_active(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import runtime as rt_mod
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod

    events = []
    monkeypatch.setattr(mut_mod, "log_info", lambda msg: events.append(("log", msg)))

    class FakeHousehold:
        def __init__(self, hid, members):
            self.id = hid
            self.members = list(members)

        def __len__(self):
            return len(self.members)

    class FakeQueue:
        def __init__(self, sim_id):
            self.sim_id = sim_id

        def cancel_all(self):
            events.append(("cancel_all", self.sim_id))

    class FakeSimInstance:
        def __init__(self, sim_id):
            self.sim_id = sim_id
            self.queue = FakeQueue(sim_id)

        def destroy(self, source=None, cause=None):
            events.append(("destroy", self.sim_id, cause))

    class FakeSimInfo:
        def __init__(self, sim_id, first_name, last_name, household, sim_inst=None):
            self.sim_id = sim_id
            self.first_name = first_name
            self.last_name = last_name
            self.household = household
            self.household_id = household.id
            self._inst = sim_inst

        def get_sim_instance(self):
            return self._inst

        def remove_permanently(self, household=None):
            events.append(("remove_permanently", self.sim_id))
            if household is not None and self in household.members:
                household.members.remove(self)
            sim_map.pop(self.sim_id, None)

    active_hh = FakeHousehold(10, [])
    active_info = FakeSimInfo(1001, "Nova", "Curious", active_hh, FakeSimInstance(1001))
    roommate_info = FakeSimInfo(1002, "Room", "Mate", active_hh, FakeSimInstance(1002))
    active_hh.members.extend([active_info, roommate_info])

    npc_hh = FakeHousehold(20, [])
    npc_info = FakeSimInfo(2002, "Jane", "Doe", npc_hh, FakeSimInstance(2002))
    npc_hh.members.append(npc_info)

    sim_map = {1001: active_info, 1002: roommate_info, 2002: npc_info}
    hh_removed = []
    sit_removed = []

    class FakeSitMgr:
        def get_situations_sim_is_in(self, sim):
            return [types.SimpleNamespace(id=777)] if sim.sim_id == 2002 else []

        def remove_sim_from_situation(self, sim, sid):
            sit_removed.append((sim.sim_id, sid))

    class FakeHHMgr:
        def remove(self, hh):
            hh_removed.append(hh.id)

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda sid: sim_map.get(sid))
    services_mod.active_sim_info = lambda: active_info
    services_mod.get_zone_situation_manager = lambda: FakeSitMgr()
    services_mod.household_manager = lambda: FakeHHMgr()
    monkeypatch.setitem(sys.modules, "services", services_mod)

    unlocked = []
    fake_lock = types.SimpleNamespace(
        sweep_expired=lambda: None,
        unlock_sim=lambda sid: unlocked.append(sid),
    )

    # 1. Refuses active Sim and active household Sim
    res_active = mut_mod.delete_sim({"sim_id": 1001}, autonomy_lock=fake_lock)
    assert res_active["ok"] is False
    assert res_active["error"] == "cannot_delete_active_sim"

    res_hh = mut_mod.delete_sim({"sim_id": 1002}, autonomy_lock=fake_lock)
    assert res_hh["ok"] is False
    assert res_hh["error"] == "cannot_delete_active_household_sim"

    # 2. Deletes duplicate NPC Sim via runtime RPC, cleans empty household
    rt = rt_mod.BridgeRuntime()
    rt.autonomy_lock = fake_lock
    res_del = rt.handle_rpc("delete_sim", {"sim_id": 2002})
    assert res_del == {
        "ok": True,
        "sim_id": 2002,
        "full_name": "Jane Doe",
        "deleted": True,
        "household_cleaned": True,
    }
    assert unlocked == [2002]
    assert sit_removed == [(2002, 777)]
    assert ("cancel_all", 2002) in events
    assert ("destroy", 2002, "Sims4ST delete_sim") in events
    assert ("remove_permanently", 2002) in events
    assert 2002 not in sim_map
    assert hh_removed == [20]

    # 3. Unknown Sim returns ok=False
    res_missing = mut_mod.delete_sim({"sim_id": 2002}, autonomy_lock=fake_lock)
    assert res_missing["ok"] is False


def test_filter_valid_affordances_walk_to_sim_and_self_stand(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod
    from sims4_mcp.bridge_mod.sims4_st import runtime as rt_mod

    class FakeVec3:
        def __init__(self, x, y, z):
            self.x = float(x)
            self.y = float(y)
            self.z = float(z)

    class FakeTerrainPoint:
        def __init__(self, location):
            self.location = location

        @classmethod
        def create_for_position_and_orientation(cls, pos, routing_surface):
            return types.SimpleNamespace(position=pos, routing_surface=routing_surface, is_terrain=True)

    class FakePickInfo:
        def __init__(self, pick_type=0, target=None, location=None, routing_surface=None, lot_id=None, level=0):
            self.pick_type = pick_type
            self.target = target
            self.location = location
            self.routing_surface = routing_surface
            self.lot_id = lot_id
            self.level = level

    class FakePickType:
        PICK_TERRAIN = 6
        PICK_FLOOR = 5

    class FakeInteractionContext:
        SOURCE_SCRIPT = 1
        SOURCE_SCRIPT_WITH_USER_INTENT = 2

        def __init__(self, sim, source, priority, insert_strategy=None, pick=None):
            self.sim = sim
            self.source = source
            self.priority = priority
            self.insert_strategy = insert_strategy
            self.pick = pick

    services_mod = types.ModuleType("services")
    monkeypatch.setitem(sys.modules, "services", services_mod)

    sims4_pkg = types.ModuleType("sims4")
    resources_mod = types.ModuleType("sims4.resources")
    resources_mod.Types = types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)
    math_mod = types.ModuleType("sims4.math")
    math_mod.Vector3 = FakeVec3
    sims4_pkg.resources = resources_mod
    sims4_pkg.math = math_mod
    monkeypatch.setitem(sys.modules, "sims4", sims4_pkg)
    monkeypatch.setitem(sys.modules, "sims4.resources", resources_mod)
    monkeypatch.setitem(sys.modules, "sims4.math", math_mod)

    inter_pkg = types.ModuleType("interactions")
    prio_mod = types.ModuleType("interactions.priority")
    prio_mod.Priority = types.SimpleNamespace(Low=1, High=2, Critical=3)
    ctx_mod = types.ModuleType("interactions.context")
    ctx_mod.InteractionContext = FakeInteractionContext
    ctx_mod.QueueInsertStrategy = types.SimpleNamespace(NEXT=1, FIRST=2, LAST=3)
    inter_pkg.priority = prio_mod
    inter_pkg.context = ctx_mod
    monkeypatch.setitem(sys.modules, "interactions", inter_pkg)
    monkeypatch.setitem(sys.modules, "interactions.priority", prio_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", ctx_mod)

    terrain_mod = types.ModuleType("objects.terrain")
    terrain_mod.TerrainPoint = FakeTerrainPoint
    objects_pkg = types.ModuleType("objects")
    objects_pkg.terrain = terrain_mod
    monkeypatch.setitem(sys.modules, "objects", objects_pkg)
    monkeypatch.setitem(sys.modules, "objects.terrain", terrain_mod)

    pick_mod = types.ModuleType("server.pick_info")
    pick_mod.PickInfo = FakePickInfo
    pick_mod.PickType = FakePickType
    server_pkg = types.ModuleType("server")
    server_pkg.pick_info = pick_mod
    monkeypatch.setitem(sys.modules, "server", server_pkg)
    monkeypatch.setitem(sys.modules, "server.pick_info", pick_mod)

    class FakeAff:
        def __init__(self, gid, name, is_super=True, cheat=False, debug=False):
            self.guid64 = gid
            self.__name__ = name
            self.is_super = is_super
            self.cheat = cheat
            self.debug = debug

    aff_chat = FakeAff(13998, "sim_Chat")
    aff_gonear = FakeAff(77365, "terrain-gonear")
    aff_gohere = FakeAff(14410, "terrain-gohere")
    aff_stand = FakeAff(13983, "sim-stand")
    aff_cheat = FakeAff(99001, "cheat_Aff", cheat=True)
    aff_debug = FakeAff(99002, "debug_Aff", debug=True)

    aff_map = {
        13998: aff_chat,
        77365: aff_gonear,
        14410: aff_gohere,
        13983: aff_stand,
        99001: aff_cheat,
        99002: aff_debug,
    }

    pushed_calls = []
    reject_gonear_terrain = [False]
    reject_all_terrain = [False]

    class FakeSim:
        def __init__(self, sim_id, pos, fwd):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = pos
            self.forward = fwd
            self.routing_surface = ("world", 0)
            self.parts = ()
            self.sim_info = None

        def get_all_running_and_queued_interactions(self):
            return []

        def super_affordances(self):
            return [aff_stand]

        def push_super_affordance(self, affordance, target, context):
            pushed_calls.append((self.sim_id, affordance.guid64, target, getattr(context, "pick", None)))

            class _RejectResult:
                def __init__(self, reason):
                    self.test_result = types.SimpleNamespace(reason=reason)

                def __bool__(self):
                    return False

            if affordance.guid64 in (77365, 14410) and reject_all_terrain[0]:
                return _RejectResult("routing_blocked")
            if (
                affordance.guid64 == 14410
                and reject_gonear_terrain[0]
                and getattr(getattr(context, "pick", None), "pick_type", None) == FakePickType.PICK_TERRAIN
            ):
                return _RejectResult("no_terrain_pick")
            return True

    sim_a = FakeSim(1001, FakeVec3(0.0, 0.0, 0.0), FakeVec3(0.0, 0.0, 1.0))
    sim_b = FakeSim(2002, FakeVec3(5.0, 0.0, 0.0), FakeVec3(-1.0, 0.0, 0.0))

    class FakeSimInfo:
        def __init__(self, sim_inst, first, last):
            self.sim_id = sim_inst.sim_id
            self.first_name = first
            self.last_name = last
            self.age = types.SimpleNamespace(name="YOUNGADULT")
            self._inst = sim_inst
            sim_inst.sim_info = self

        def get_sim_instance(self):
            return self._inst

    info_map = {
        1001: FakeSimInfo(sim_a, "Nova", "Curious"),
        2002: FakeSimInfo(sim_b, "Jane", "Doe"),
    }

    services_mod = sys.modules["services"]
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda sid: info_map.get(sid))
    services_mod.get_instance_manager = lambda _t: types.SimpleNamespace(get=lambda aid: aff_map.get(int(aid)), types=aff_map)
    services_mod.active_lot_id = lambda: 4242
    services_mod.active_lot = lambda: types.SimpleNamespace(is_position_on_lot=lambda _pos: True)

    # 1. filter_valid_affordances via BridgeRuntime RPC
    rt = rt_mod.BridgeRuntime()
    vres = rt.handle_rpc("filter_valid_affordances", {"affordance_ids": [77365, 259665, 99001, 99002, 13983, 77365]})
    assert vres["ok"] is True
    assert vres["available"] is True
    assert vres["valid_ids"] == [77365, 13983]
    assert vres["invalid_ids"] == [259665, 99001, 99002]

    # 2. Direct walk_to_sim routes via exact terrain-gohere (14410) FIRST with lot_id + level in PickInfo
    res_walk = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 77365, "action_type": "walk_to_sim", "intent": "walk towards Jane"}
    ])["results"][0]
    assert res_walk["status"] == "queued"
    assert res_walk["affordance_id"] == 14410
    assert res_walk.get("adapted") is None
    assert res_walk["fallback_used"] is False
    assert res_walk.get("chat_chained") is True
    assert pushed_calls[0][1] == 14410
    assert getattr(pushed_calls[0][2], "is_terrain", False) is True
    assert pushed_calls[0][3].pick_type == FakePickType.PICK_TERRAIN
    assert pushed_calls[0][3].lot_id == 4242
    assert pushed_calls[0][3].level == 0
    assert pushed_calls[1][1] == 13998

    # 3. Unloaded DLC affordance (259665 Fox_Walk_ToPoint) with walk intent routes via terrain-gohere (14410)
    res_rec = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 259665, "intent": "walk towards Jane"}
    ])["results"][0]
    assert res_rec["status"] == "queued"
    assert res_rec["affordance_id"] == 14410
    assert res_rec["adapted"] is True
    assert res_rec["requested_affordance_id"] == 259665

    # 4. PICK_TERRAIN rejection falls back to PICK_FLOOR cleanly on terrain-gohere (14410)
    reject_gonear_terrain[0] = True
    pushed_calls.clear()
    res_floor = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 77365, "action_type": "walk_to_sim", "intent": "approach"}
    ])["results"][0]
    assert res_floor["status"] == "queued"
    assert res_floor["affordance_id"] == 14410
    assert pushed_calls[0][3].pick_type == FakePickType.PICK_TERRAIN
    assert pushed_calls[1][3].pick_type == FakePickType.PICK_FLOOR

    # 5. If all terrain pushes fail, falls back to sim_Chat (13998)
    reject_gonear_terrain[0] = False
    reject_all_terrain[0] = True
    pushed_calls.clear()
    res_fb = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 77365, "action_type": "walk_to_sim", "intent": "walk towards Jane"}
    ])["results"][0]
    assert res_fb["status"] == "fallback_queued"
    assert res_fb["fallback_used"] is True
    assert res_fb["fallback_affordance_id"] == 13998

    # 6. Self-targeted stand up + unloaded ID recovery
    res_stand = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 13983, "intent": "stand up"}
    ])["results"][0]
    assert res_stand["status"] == "queued"
    assert res_stand["affordance_id"] == 13983

    res_stand_rec = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 999999, "intent": "stand up"}
    ])["results"][0]
    assert res_stand_rec["status"] == "queued"
    assert res_stand_rec["affordance_id"] == 13983
    assert res_stand_rec["adapted"] is True


def test_attractor_point_ignored_sit_intimate_skipped_and_walk_away_routing(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class FakeVec3:
        def __init__(self, x, y, z):
            self.x = float(x)
            self.y = float(y)
            self.z = float(z)

    class FakeTerrainPoint:
        @classmethod
        def create_for_position_and_orientation(cls, pos, routing_surface):
            return types.SimpleNamespace(position=pos, routing_surface=routing_surface, is_terrain=True)

    class FakePickInfo:
        def __init__(self, pick_type=0, target=None, location=None, routing_surface=None, lot_id=None, level=0):
            self.pick_type = pick_type
            self.target = target
            self.location = location
            self.routing_surface = routing_surface
            self.lot_id = lot_id
            self.level = level

    class FakePickType:
        PICK_TERRAIN = 6
        PICK_FLOOR = 5

    class FakeInteractionContext:
        SOURCE_SCRIPT = 1
        SOURCE_SCRIPT_WITH_USER_INTENT = 2

        def __init__(self, sim, source, priority, insert_strategy=None, pick=None):
            self.sim = sim
            self.source = source
            self.priority = priority
            self.insert_strategy = insert_strategy
            self.pick = pick

    services_mod = types.ModuleType("services")
    monkeypatch.setitem(sys.modules, "services", services_mod)

    sims4_pkg = types.ModuleType("sims4")
    resources_mod = types.ModuleType("sims4.resources")
    resources_mod.Types = types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)
    math_mod = types.ModuleType("sims4.math")
    math_mod.Vector3 = FakeVec3
    sims4_pkg.resources = resources_mod
    sims4_pkg.math = math_mod
    monkeypatch.setitem(sys.modules, "sims4", sims4_pkg)
    monkeypatch.setitem(sys.modules, "sims4.resources", resources_mod)
    monkeypatch.setitem(sys.modules, "sims4.math", math_mod)

    inter_pkg = types.ModuleType("interactions")
    prio_mod = types.ModuleType("interactions.priority")
    prio_mod.Priority = types.SimpleNamespace(Low=1, High=2, Critical=3)
    ctx_mod = types.ModuleType("interactions.context")
    ctx_mod.InteractionContext = FakeInteractionContext
    ctx_mod.QueueInsertStrategy = types.SimpleNamespace(NEXT=1, FIRST=2, LAST=3)
    inter_pkg.priority = prio_mod
    inter_pkg.context = ctx_mod
    monkeypatch.setitem(sys.modules, "interactions", inter_pkg)
    monkeypatch.setitem(sys.modules, "interactions.priority", prio_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", ctx_mod)

    terrain_mod = types.ModuleType("objects.terrain")
    terrain_mod.TerrainPoint = FakeTerrainPoint
    objects_pkg = types.ModuleType("objects")
    objects_pkg.terrain = terrain_mod
    monkeypatch.setitem(sys.modules, "objects", objects_pkg)
    monkeypatch.setitem(sys.modules, "objects.terrain", terrain_mod)

    pick_mod = types.ModuleType("server.pick_info")
    pick_mod.PickInfo = FakePickInfo
    pick_mod.PickType = FakePickType
    server_pkg = types.ModuleType("server")
    server_pkg.pick_info = pick_mod
    monkeypatch.setitem(sys.modules, "server", server_pkg)
    monkeypatch.setitem(sys.modules, "server.pick_info", pick_mod)

    # 1. _find_object_for_action skips object_AttractorPoint and default_jig
    attractor = types.SimpleNamespace(
        id=1, is_sim=False, position=FakeVec3(0.5, 0.0, 0.0), routing_surface=("world", 0),
        definition=types.SimpleNamespace(name="object_AttractorPoint"), get_tags=lambda: (), parts=(), in_use=False,
    )
    jig = types.SimpleNamespace(
        id=2, is_sim=False, position=FakeVec3(0.6, 0.0, 0.0), routing_surface=("world", 0),
        definition=types.SimpleNamespace(name="default_jig"), get_tags=lambda: (), parts=(), in_use=False,
    )
    bench = types.SimpleNamespace(
        id=3, is_sim=False, position=FakeVec3(2.0, 0.0, 0.0), routing_surface=("world", 0),
        definition=types.SimpleNamespace(name="object_sitDecoBenchCE3x1_01"), get_tags=lambda: (), parts=(), in_use=False,
    )
    actor = types.SimpleNamespace(sim_id=1001, is_sim=True, position=FakeVec3(0.0, 0.0, 0.0), forward=FakeVec3(1.0, 0.0, 0.0), routing_surface=("world", 0))
    services_mod.object_manager = lambda: {1: attractor, 2: jig, 3: bench}
    assert exec_mod._find_object_for_action(actor, target_object_tag="object") is bench
    services_mod.object_manager = lambda: {1: attractor, 2: jig}
    assert exec_mod._find_object_for_action(actor, target_object_tag="object") is None

    # 2. _find_live_object_affordances skips generic_SitIntimate when sitting normally
    aff_intimate = types.SimpleNamespace(guid64=13441, __name__="generic_SitIntimate", cheat=False, debug=False)
    aff_sit = types.SimpleNamespace(guid64=31564, __name__="seating_Sit", cheat=False, debug=False)
    bench.super_affordances = lambda: [aff_intimate, aff_sit]
    live_sit = exec_mod._find_live_object_affordances(actor, bench, intent="sit on bench")
    assert [a.guid64 for a in live_sit] == [31564]

    # 3. walk_away_from_sim routes farther from target_sim via terrain-gohere and never falls back to sim_Chat
    aff_chat = types.SimpleNamespace(guid64=13998, __name__="sim_Chat", is_super=True, cheat=False, debug=False)
    aff_gonear = types.SimpleNamespace(guid64=77365, __name__="terrain-gonear", is_super=True, cheat=False, debug=False)
    aff_gohere = types.SimpleNamespace(guid64=14410, __name__="terrain-gohere", is_super=True, cheat=False, debug=False)
    aff_map = {13998: aff_chat, 77365: aff_gonear, 14410: aff_gohere}

    pushed = []
    fail_terrain = [False]

    class _Reject:
        def __init__(self, reason):
            self.test_result = types.SimpleNamespace(reason=reason)

        def __bool__(self):
            return False

    class _Sim:
        def __init__(self, sim_id, pos, fwd):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = pos
            self.forward = fwd
            self.routing_surface = ("world", 0)
            self.parts = ()
            self.sim_info = None

        def get_all_running_and_queued_interactions(self):
            return []

        def push_super_affordance(self, affordance, target, context):
            pushed.append((affordance.guid64, target))
            if fail_terrain[0] and affordance.guid64 in (14410, 77365):
                return _Reject("routing_blocked")
            return True

    sim_a = _Sim(1001, FakeVec3(1.0, 0.0, 0.0), FakeVec3(1.0, 0.0, 0.0))
    sim_b = _Sim(2002, FakeVec3(0.0, 0.0, 0.0), FakeVec3(1.0, 0.0, 0.0))
    info_a = types.SimpleNamespace(sim_id=1001, first_name="Nova", last_name="Curious", age=types.SimpleNamespace(name="YOUNGADULT"), get_sim_instance=lambda: sim_a)
    info_b = types.SimpleNamespace(sim_id=2002, first_name="Jane", last_name="Doe", age=types.SimpleNamespace(name="YOUNGADULT"), get_sim_instance=lambda: sim_b)
    sim_a.sim_info = info_a
    sim_b.sim_info = info_b
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda sid: {1001: info_a, 2002: info_b}.get(sid))
    services_mod.get_instance_manager = lambda _t: types.SimpleNamespace(get=lambda aid: aff_map.get(int(aid)), types=aff_map)

    res_away = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 14410, "action_type": "walk_away_from_sim", "intent": "I walk away"}
    ])["results"][0]
    assert res_away["status"] == "queued"
    assert res_away["affordance_id"] == 14410
    dest_pos = pushed[0][1].position
    assert (dest_pos.x ** 2 + dest_pos.z ** 2) ** 0.5 > 1.0

    fail_terrain[0] = True
    pushed.clear()
    res_away_fail = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 14410, "action_type": "walk_away_from_sim", "intent": "I walk away"}
    ])["results"][0]
    assert res_away_fail["status"] == "failed"
    assert res_away_fail["fallback_used"] is False
    assert all(gid != 13998 for gid, _ in pushed)


def test_mutual_walk_to_sim_converges_at_midpoint_and_multipart_bench_seating(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class FakeVec3:
        def __init__(self, x, y, z):
            self.x = float(x)
            self.y = float(y)
            self.z = float(z)

    class FakeTerrainPoint:
        @classmethod
        def create_for_position_and_orientation(cls, pos, routing_surface):
            return types.SimpleNamespace(position=pos, routing_surface=routing_surface, is_terrain=True)

    class FakePickInfo:
        def __init__(self, pick_type=0, target=None, location=None, routing_surface=None, lot_id=None, level=0):
            self.pick_type = pick_type
            self.target = target
            self.location = location
            self.routing_surface = routing_surface
            self.lot_id = lot_id
            self.level = level

    class FakePickType:
        PICK_TERRAIN = 6
        PICK_FLOOR = 5

    class FakeInteractionContext:
        SOURCE_SCRIPT = 1
        SOURCE_SCRIPT_WITH_USER_INTENT = 2

        def __init__(self, sim, source, priority, insert_strategy=None, pick=None):
            self.sim = sim
            self.source = source
            self.priority = priority
            self.insert_strategy = insert_strategy
            self.pick = pick

    class FakeSurface:
        primary_id = 100
        secondary_id = 1

        def __eq__(self, other):
            return isinstance(other, FakeSurface) and self.primary_id == other.primary_id and self.secondary_id == other.secondary_id

    services_mod = types.ModuleType("services")
    monkeypatch.setitem(sys.modules, "services", services_mod)

    sims4_pkg = types.ModuleType("sims4")
    resources_mod = types.ModuleType("sims4.resources")
    resources_mod.Types = types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)
    math_mod = types.ModuleType("sims4.math")
    math_mod.Vector3 = FakeVec3
    sims4_pkg.resources = resources_mod
    sims4_pkg.math = math_mod
    monkeypatch.setitem(sys.modules, "sims4", sims4_pkg)
    monkeypatch.setitem(sys.modules, "sims4.resources", resources_mod)
    monkeypatch.setitem(sys.modules, "sims4.math", math_mod)

    inter_pkg = types.ModuleType("interactions")
    prio_mod = types.ModuleType("interactions.priority")
    prio_mod.Priority = types.SimpleNamespace(Low=1, High=2, Critical=3)
    ctx_mod = types.ModuleType("interactions.context")
    ctx_mod.InteractionContext = FakeInteractionContext
    ctx_mod.QueueInsertStrategy = types.SimpleNamespace(NEXT=1, FIRST=2, LAST=3)
    inter_pkg.priority = prio_mod
    inter_pkg.context = ctx_mod
    monkeypatch.setitem(sys.modules, "interactions", inter_pkg)
    monkeypatch.setitem(sys.modules, "interactions.priority", prio_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", ctx_mod)

    terrain_mod = types.ModuleType("objects.terrain")
    terrain_mod.TerrainPoint = FakeTerrainPoint
    objects_pkg = types.ModuleType("objects")
    objects_pkg.terrain = terrain_mod
    monkeypatch.setitem(sys.modules, "objects", objects_pkg)
    monkeypatch.setitem(sys.modules, "objects.terrain", terrain_mod)

    pick_mod = types.ModuleType("server.pick_info")
    pick_mod.PickInfo = FakePickInfo
    pick_mod.PickType = FakePickType
    server_pkg = types.ModuleType("server")
    server_pkg.pick_info = pick_mod
    monkeypatch.setitem(sys.modules, "server", server_pkg)
    monkeypatch.setitem(sys.modules, "server.pick_info", pick_mod)

    # 1. Mutual walk_to_sim converges at midpoint with terrain height snapping and PickInfo lot_id/level
    aff_gohere = types.SimpleNamespace(guid64=14410, __name__="terrain-gohere", is_super=True, cheat=False, debug=False)
    aff_gonear = types.SimpleNamespace(guid64=77365, __name__="terrain-gonear", is_super=True, cheat=False, debug=False)
    aff_sit = types.SimpleNamespace(guid64=31564, __name__="seating_Sit", is_super=True, cheat=False, debug=False)
    aff_map = {14410: aff_gohere, 77365: aff_gonear, 31564: aff_sit}

    pushed_walk = {}
    surf = FakeSurface()

    class _Sim:
        def __init__(self, sim_id, pos, fwd):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = pos
            self.forward = fwd
            self.routing_surface = surf
            self.parts = ()
            self.sim_info = None
            self.queue = []
            self.pushed_targets = []

        def get_all_running_and_queued_interactions(self):
            return list(self.queue)

        def push_super_affordance(self, affordance, target, context):
            if affordance.guid64 in (14410, 77365):
                pushed_walk[self.sim_id] = (affordance.guid64, target.position, getattr(context, "pick", None))
            else:
                self.pushed_targets.append((affordance.guid64, target))
            return True

    sim_a = _Sim(1001, FakeVec3(0.0, 0.0, 0.0), FakeVec3(1.0, 0.0, 0.0))
    sim_b = _Sim(2002, FakeVec3(10.0, 0.0, 0.0), FakeVec3(-1.0, 0.0, 0.0))
    info_a = types.SimpleNamespace(sim_id=1001, first_name="Nova", last_name="Curious", age=types.SimpleNamespace(name="YOUNGADULT"), get_sim_instance=lambda: sim_a)
    info_b = types.SimpleNamespace(sim_id=2002, first_name="Jane", last_name="Doe", age=types.SimpleNamespace(name="YOUNGADULT"), get_sim_instance=lambda: sim_b)
    sim_a.sim_info = info_a
    sim_b.sim_info = info_b

    sim_mgr = types.SimpleNamespace(
        get=lambda sid: {1001: info_a, 2002: info_b}.get(sid),
        instanced_sims_gen=lambda: (sim_a, sim_b),
    )
    terrain_obj = types.SimpleNamespace(
        get_routing_surface_height_at=lambda _x, _z, _surf: 152.5,
    )
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.get_instance_manager = lambda _t: types.SimpleNamespace(get=lambda aid: aff_map.get(int(aid)), types=aff_map)
    services_mod.terrain_service = lambda: types.SimpleNamespace(terrain_object=lambda: terrain_obj)
    services_mod.active_lot_id = lambda: 777
    services_mod.active_lot = lambda: types.SimpleNamespace(is_position_on_lot=lambda _p: True)

    res_mutual = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 77365, "action_type": "walk_to_sim", "intent": "walk towards Jane"},
        {"sim_id": 2002, "target_sim_id": 1001, "affordance_id": 77365, "action_type": "walk_to_sim", "intent": "walk towards Nova"},
    ])["results"]
    assert all(r["status"] == "queued" and r["affordance_id"] == 14410 for r in res_mutual)
    pos_a = pushed_walk[1001][1]
    pos_b = pushed_walk[2002][1]
    assert abs(pos_a.x - 4.45) < 0.05
    assert abs(pos_b.x - 5.55) < 0.05
    assert pos_a.y == 152.5
    assert pos_b.y == 152.5
    assert pushed_walk[1001][2].lot_id == 777
    assert pushed_walk[1001][2].level == 1

    # 2. 3-seat bench + overlapping nap part: same-batch seating claims distinct adjacent seats
    class FakeBenchPart:
        def __init__(self, idx, def_name, owner):
            self.part_group_index = idx
            self.part_definition = types.SimpleNamespace(__name__=def_name)
            self.part_owner = owner
            self.in_use = False
            self._overlapping = []
            self._adjacent = []

        def is_disabled(self):
            return False

        def supports_affordance(self, _aff):
            return True

        def get_overlapping_parts(self):
            return list(self._overlapping)

        def adjacent_parts_gen(self):
            return iter(self._adjacent)

    bench = types.SimpleNamespace(
        id=9001, is_sim=False, definition=types.SimpleNamespace(name="object_sitDecoBenchCE3x1_01"),
        position=FakeVec3(5.0, 0.0, 5.0), routing_surface=surf, get_tags=lambda: (), in_use=False,
    )
    p0 = FakeBenchPart(0, "objectPart_Sit", bench)
    p1 = FakeBenchPart(1, "objectPart_Sit", bench)
    p2 = FakeBenchPart(2, "objectPart_Sit", bench)
    p3_nap = FakeBenchPart(3, "objectPart_Nap", bench)
    p0._adjacent = [p1]
    p1._adjacent = [p0, p2]
    p2._adjacent = [p1]
    p0._overlapping = [p3_nap]
    p1._overlapping = [p3_nap]
    p2._overlapping = [p3_nap]
    p3_nap._overlapping = [p0, p1, p2]
    bench.parts = [p0, p1, p2, p3_nap]
    services_mod.object_manager = lambda: {9001: bench}

    res_sit_batch = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 31564, "target_object_id": 9001, "intent": "sit on bench"},
        {"sim_id": 2002, "affordance_id": 31564, "target_object_id": 9001, "intent": "sit on bench"},
    ])["results"]
    assert all(r["status"] == "queued" for r in res_sit_batch)
    assert sim_a.pushed_targets[-1][1] is p0
    assert sim_b.pushed_targets[-1][1] is p1

    # 3. Across separate turns: Sim A has seating_Sit queued on p0 (in_use still False) -> Sim B picks adjacent p1
    sim_a.queue = [types.SimpleNamespace(target=p0, affordance=aff_sit)]
    sim_b.pushed_targets.clear()
    res_sit_later = exec_mod.execute_sim_actions([
        {"sim_id": 2002, "affordance_id": 31564, "target_object_id": 9001, "intent": "sit on bench"},
    ])["results"][0]
    assert res_sit_later["status"] == "queued"
    assert sim_b.pushed_targets[-1][1] is p1

    # 4. When all seats are queued/occupied, fail cleanly with all_parts_busy instead of stealing p0
    sim_c = _Sim(3003, FakeVec3(2.0, 0.0, 2.0), FakeVec3(1.0, 0.0, 0.0))
    info_c = types.SimpleNamespace(sim_id=3003, first_name="Alex", last_name="Solano", age=types.SimpleNamespace(name="YOUNGADULT"), get_sim_instance=lambda: sim_c)
    sim_c.sim_info = info_c
    p1.in_use = True
    p2.in_use = True
    sim_mgr.get = lambda sid: {1001: info_a, 2002: info_b, 3003: info_c}.get(sid)
    sim_mgr.instanced_sims_gen = lambda: (sim_a, sim_b, sim_c)
    res_full = exec_mod.execute_sim_actions([
        {"sim_id": 3003, "affordance_id": 31564, "target_object_id": 9001, "intent": "sit on bench"},
    ])["results"][0]
    assert res_full["status"] == "failed"
    assert res_full["reason"] == "all_parts_busy"


def test_walk_to_object_exact_plant_and_bystander_isolation(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class FakeVec3:
        def __init__(self, x, y, z):
            self.x = float(x)
            self.y = float(y)
            self.z = float(z)

    class FakeTerrainPoint:
        @classmethod
        def create_for_position_and_orientation(cls, pos, routing_surface):
            return types.SimpleNamespace(position=pos, routing_surface=routing_surface, is_terrain=True)

    class FakePickInfo:
        def __init__(self, pick_type=0, target=None, location=None, routing_surface=None, lot_id=None, level=0):
            self.pick_type = pick_type
            self.target = target
            self.location = location
            self.routing_surface = routing_surface
            self.lot_id = lot_id
            self.level = level

    class FakePickType:
        PICK_TERRAIN = 6
        PICK_FLOOR = 5

    class FakeInteractionContext:
        SOURCE_SCRIPT = 1
        SOURCE_SCRIPT_WITH_USER_INTENT = 2
        SOURCE_PIE_MENU = 3

        def __init__(self, sim, source, priority, insert_strategy=None, pick=None):
            self.sim = sim
            self.source = source
            self.priority = priority
            self.insert_strategy = insert_strategy
            self.pick = pick

    class FakePushResult:
        NO_RESULT = 99

    class FakeAutonomyComponent:
        def __init__(self, owner):
            self.owner = owner

        def _push_interaction(self, _si):
            return "pushed"

        def is_object_autonomously_available(self, _obj, *args, **kwargs):
            return True

    services_mod = types.ModuleType("services")
    monkeypatch.setitem(sys.modules, "services", services_mod)

    sims4_pkg = types.ModuleType("sims4")
    resources_mod = types.ModuleType("sims4.resources")
    resources_mod.Types = types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)
    math_mod = types.ModuleType("sims4.math")
    math_mod.Vector3 = FakeVec3
    sims4_pkg.resources = resources_mod
    sims4_pkg.math = math_mod
    monkeypatch.setitem(sys.modules, "sims4", sims4_pkg)
    monkeypatch.setitem(sys.modules, "sims4.resources", resources_mod)
    monkeypatch.setitem(sys.modules, "sims4.math", math_mod)

    inter_pkg = types.ModuleType("interactions")
    prio_mod = types.ModuleType("interactions.priority")
    prio_mod.Priority = types.SimpleNamespace(Low=1, High=2, Critical=3)
    ctx_mod = types.ModuleType("interactions.context")
    ctx_mod.InteractionContext = FakeInteractionContext
    ctx_mod.QueueInsertStrategy = types.SimpleNamespace(NEXT=1, FIRST=2, LAST=3)
    inter_pkg.priority = prio_mod
    inter_pkg.context = ctx_mod
    monkeypatch.setitem(sys.modules, "interactions", inter_pkg)
    monkeypatch.setitem(sys.modules, "interactions.priority", prio_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", ctx_mod)

    auto_pkg = types.ModuleType("autonomy")
    auto_comp_mod = types.ModuleType("autonomy.autonomy_component")
    auto_comp_mod.AutonomyComponent = FakeAutonomyComponent
    auto_comp_mod.PushInteractionResult = FakePushResult
    auto_pkg.autonomy_component = auto_comp_mod
    monkeypatch.setitem(sys.modules, "autonomy", auto_pkg)
    monkeypatch.setitem(sys.modules, "autonomy.autonomy_component", auto_comp_mod)

    terrain_mod = types.ModuleType("objects.terrain")
    terrain_mod.TerrainPoint = FakeTerrainPoint
    objects_pkg = types.ModuleType("objects")
    objects_pkg.terrain = terrain_mod
    monkeypatch.setitem(sys.modules, "objects", objects_pkg)
    monkeypatch.setitem(sys.modules, "objects.terrain", terrain_mod)

    pick_mod = types.ModuleType("server.pick_info")
    pick_mod.PickInfo = FakePickInfo
    pick_mod.PickType = FakePickType
    server_pkg = types.ModuleType("server")
    server_pkg.pick_info = pick_mod
    monkeypatch.setitem(sys.modules, "server", server_pkg)
    monkeypatch.setitem(sys.modules, "server.pick_info", pick_mod)

    # 1. _find_object_for_action prefers exact "snapdragon" over closer "chrysanthemum"
    chrys = types.SimpleNamespace(
        id=1, is_sim=False, position=FakeVec3(1.0, 0.0, 0.0), routing_surface=("world", 0),
        definition=types.SimpleNamespace(name="object_GardeningPlant_Flower_chrysanthemum_public_garden"),
        get_tags=lambda: (), parts=(), in_use=False,
    )
    snap = types.SimpleNamespace(
        id=2, is_sim=False, position=FakeVec3(12.0, 0.0, 0.0), routing_surface=("world", 0),
        definition=types.SimpleNamespace(name="object_GardeningPlant_Flower_snapdragon_wild"),
        get_tags=lambda: (), parts=(), in_use=False,
    )
    aff_gohere = types.SimpleNamespace(guid64=14410, __name__="terrain-gohere", is_super=True, cheat=False, debug=False)
    aff_map = {14410: aff_gohere}

    pushed_walk = {}

    class _Sim:
        def __init__(self, sim_id, pos, is_selectable=False):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = pos
            self.forward = FakeVec3(1.0, 0.0, 0.0)
            self.routing_surface = ("world", 0)
            self.parts = ()
            self.queue = []
            self.autonomy_component = FakeAutonomyComponent(self)
            self.sim_info = types.SimpleNamespace(
                sim_id=sim_id, first_name="S", last_name=str(sim_id),
                is_selectable=is_selectable, age=types.SimpleNamespace(name="YOUNGADULT"),
                get_sim_instance=lambda s=self: s,
            )

        def get_all_running_and_queued_interactions(self):
            return list(self.queue)

        def push_super_affordance(self, affordance, target, _context):
            pushed_walk[self.sim_id] = (affordance.guid64, target.position)
            return True

    sim_a = _Sim(1001, FakeVec3(0.0, 0.0, 0.0), is_selectable=True)
    sim_b = _Sim(2002, FakeVec3(0.5, 0.0, 0.0), is_selectable=False)
    bystander_npc = _Sim(3003, FakeVec3(3.0, 0.0, 0.0), is_selectable=False)
    household_sel = _Sim(4004, FakeVec3(3.0, 0.0, 0.0), is_selectable=True)

    services_mod.object_manager = lambda: {1: chrys, 2: snap}
    services_mod.get_instance_manager = lambda _t: types.SimpleNamespace(get=lambda aid: aff_map.get(int(aid)), types=aff_map)
    sim_info_map = {s.sim_id: s.sim_info for s in (sim_a, sim_b, bystander_npc, household_sel)}
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(
        get=lambda sid: sim_info_map.get(sid),
        instanced_sims_gen=lambda: (sim_a, sim_b, bystander_npc, household_sel),
    )

    assert exec_mod._find_object_for_action(sim_a, target_object_tag="snapdragon") is snap

    # 2. walk_to_object routes two Sims side-by-side to the snapdragon via terrain-gohere (14410)
    res_wo = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 14410, "action_type": "walk_to_object", "target_object_tag": "snapdragon", "intent": "walk to snapdragon"},
        {"sim_id": 2002, "affordance_id": 14410, "action_type": "walk_to_object", "target_object_tag": "snapdragon", "intent": "walk to snapdragon"},
    ])["results"]
    assert all(r["status"] == "queued" and r["affordance_id"] == 14410 for r in res_wo)
    pa = pushed_walk[1001][1]
    pb = pushed_walk[2002][1]
    assert ((pa.x - pb.x) ** 2 + (pa.z - pb.z) ** 2) ** 0.5 > 1.0
    assert abs(pa.x - 12.0) < 2.5

    # 3. Bystander isolation: AutonomyComponent hooks + cancellation + social group removal
    removed_from_group = []

    class FakeGroup:
        def __init__(self, members):
            self._members = list(members)

        def __iter__(self):
            return iter(self._members)

        def remove(self, sim):
            removed_from_group.append(sim.sim_id)
            if sim in self._members:
                self._members.remove(sim)

    grp = FakeGroup([sim_a, sim_b, bystander_npc])
    cancelled_log = []
    bystander_si = types.SimpleNamespace(
        target=sim_a, target_sim=sim_a, social_group=grp,
        context=types.SimpleNamespace(source=FakeInteractionContext.SOURCE_SCRIPT),
        cancel=lambda _ft, cancel_reason_msg="": cancelled_log.append(("npc", cancel_reason_msg)),
    )
    bystander_npc.queue.append(bystander_si)

    # Selectable household Sim explicit pie-menu click must be preserved
    sel_pie_si = types.SimpleNamespace(
        target=sim_a, target_sim=sim_a, social_group=None,
        context=types.SimpleNamespace(source=FakeInteractionContext.SOURCE_PIE_MENU),
        cancel=lambda _ft, cancel_reason_msg="": cancelled_log.append(("pie", cancel_reason_msg)),
    )
    household_sel.queue.append(sel_pie_si)

    lock = exec_mod.SceneAutonomyLock(default_seconds=600, freeze_needs=False)
    try:
        lock.lock_sim(1001)
        lock.lock_sim(2002)

        assert ("npc", "Sims4ST bystander blocked") in cancelled_log
        assert ("pie", "Sims4ST bystander blocked") not in cancelled_log
        assert 3003 in removed_from_group

        # Hooks block bystander autonomy targeting locked Sims while allowing unlocked targets
        assert bystander_npc.autonomy_component.is_object_autonomously_available(sim_a) is False
        assert bystander_npc.autonomy_component.is_object_autonomously_available(household_sel) is True
        assert bystander_npc.autonomy_component._push_interaction(bystander_si) == FakePushResult.NO_RESULT
        other_si = types.SimpleNamespace(target=household_sel, target_sim=household_sel, social_group=None)
        assert bystander_npc.autonomy_component._push_interaction(other_si) == "pushed"
    finally:
        lock.unlock_all()
        exec_mod._uninstall_autonomy_component_hooks(FakeAutonomyComponent)


def test_auto_chat_after_walk_chained_mixer_ensure_chat_and_distance_to_actor(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class FakeVec3:
        def __init__(self, x, y, z):
            self.x = float(x)
            self.y = float(y)
            self.z = float(z)

    class FakeTerrainPoint:
        @classmethod
        def create_for_position_and_orientation(cls, pos, routing_surface):
            return types.SimpleNamespace(position=pos, routing_surface=routing_surface, is_terrain=True)

    class FakePickInfo:
        def __init__(self, pick_type=0, target=None, location=None, routing_surface=None, lot_id=None, level=0):
            self.pick_type = pick_type
            self.target = target
            self.location = location
            self.routing_surface = routing_surface
            self.lot_id = lot_id
            self.level = level

    class FakePickType:
        PICK_TERRAIN = 6
        PICK_FLOOR = 5

    class FakeInteractionContext:
        SOURCE_SCRIPT = 1
        SOURCE_SCRIPT_WITH_USER_INTENT = 2

        def __init__(self, sim, source, priority, insert_strategy=None, pick=None):
            self.sim = sim
            self.source = source
            self.priority = priority
            self.insert_strategy = insert_strategy
            self.pick = pick

    class FakeQueueInsert:
        NEXT = 1
        FIRST = 2
        LAST = 3

    services_mod = types.ModuleType("services")
    monkeypatch.setitem(sys.modules, "services", services_mod)

    sims4_pkg = types.ModuleType("sims4")
    resources_mod = types.ModuleType("sims4.resources")
    resources_mod.Types = types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)
    math_mod = types.ModuleType("sims4.math")
    math_mod.Vector3 = FakeVec3
    sims4_pkg.resources = resources_mod
    sims4_pkg.math = math_mod
    monkeypatch.setitem(sys.modules, "sims4", sims4_pkg)
    monkeypatch.setitem(sys.modules, "sims4.resources", resources_mod)
    monkeypatch.setitem(sys.modules, "sims4.math", math_mod)

    inter_pkg = types.ModuleType("interactions")
    prio_mod = types.ModuleType("interactions.priority")
    prio_mod.Priority = types.SimpleNamespace(Low=1, High=2, Critical=3)
    ctx_mod_stub = types.ModuleType("interactions.context")
    ctx_mod_stub.InteractionContext = FakeInteractionContext
    ctx_mod_stub.QueueInsertStrategy = FakeQueueInsert
    inter_pkg.priority = prio_mod
    inter_pkg.context = ctx_mod_stub
    monkeypatch.setitem(sys.modules, "interactions", inter_pkg)
    monkeypatch.setitem(sys.modules, "interactions.priority", prio_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", ctx_mod_stub)

    terrain_mod = types.ModuleType("objects.terrain")
    terrain_mod.TerrainPoint = FakeTerrainPoint
    objects_pkg = types.ModuleType("objects")
    objects_pkg.terrain = terrain_mod
    monkeypatch.setitem(sys.modules, "objects", objects_pkg)
    monkeypatch.setitem(sys.modules, "objects.terrain", terrain_mod)

    pick_mod = types.ModuleType("server.pick_info")
    pick_mod.PickInfo = FakePickInfo
    pick_mod.PickType = FakePickType
    server_pkg = types.ModuleType("server")
    server_pkg.pick_info = pick_mod
    monkeypatch.setitem(sys.modules, "server", server_pkg)
    monkeypatch.setitem(sys.modules, "server.pick_info", pick_mod)

    aff_gohere = types.SimpleNamespace(guid64=14410, __name__="terrain-gohere", is_super=True, cheat=False, debug=False)
    aff_chat = types.SimpleNamespace(guid64=13998, __name__="sim_Chat", is_super=True, cheat=False, debug=False)
    aff_stand = types.SimpleNamespace(guid64=13983, __name__="sim-stand", is_super=True, cheat=False, debug=False)
    aff_kiss = types.SimpleNamespace(guid64=28612, __name__="mixer_social_Kiss", is_super=False, cheat=False, debug=False)
    aff_map = {14410: aff_gohere, 13998: aff_chat, 13983: aff_stand, 28612: aff_kiss}

    pushed = []

    class _Sim:
        def __init__(self, sim_id, pos):
            self.sim_id = sim_id
            self.is_sim = True
            self.position = pos
            self.forward = FakeVec3(1.0, 0.0, 0.0)
            self.routing_surface = ("world", 0)
            self.parts = ()
            self.queue = []
            self.sim_info = types.SimpleNamespace(
                sim_id=sim_id, first_name="S", last_name=str(sim_id),
                age=types.SimpleNamespace(name="YOUNGADULT"),
                gender=types.SimpleNamespace(name="FEMALE"),
                get_sim_instance=lambda s=self: s,
            )

        def get_all_running_and_queued_interactions(self):
            return list(self.queue)

        def push_super_affordance(self, affordance, target, context):
            pushed.append((self.sim_id, affordance.guid64, context.insert_strategy))
            return types.SimpleNamespace(interaction=types.SimpleNamespace(
                affordance=affordance, target=target, is_super=True, is_finishing=False, social_group=None
            ))

    sim_a = _Sim(1001, FakeVec3(0.0, 0.0, 0.0))
    sim_b = _Sim(2002, FakeVec3(3.0, 0.0, 4.0))  # distance = 5.0m
    info_map = {1001: sim_a.sim_info, 2002: sim_b.sim_info}
    services_mod.sim_info_manager = lambda: types.SimpleNamespace(get=lambda sid: info_map.get(sid))
    services_mod.get_instance_manager = lambda _t: types.SimpleNamespace(get=lambda aid: aff_map.get(int(aid)), types=aff_map)

    # 1. _serialize_sim computes distance_to_actor
    ser_b = ctx_mod._serialize_sim(sim_b.sim_info, sim_a.sim_info)
    assert ser_b["distance_to_actor"] == 5.0

    # 2. Mutual walk_to_sim auto-chains sim_Chat (13998) with LAST ONCE per pair
    res_walk = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 77365, "action_type": "walk_to_sim"},
        {"sim_id": 2002, "target_sim_id": 1001, "affordance_id": 77365, "action_type": "walk_to_sim"},
    ])["results"]
    assert res_walk[0].get("chat_chained") is True
    assert res_walk[1].get("chat_chained") is None
    assert [p for p in pushed if p[1] == 13998] == [(1001, 13998, FakeQueueInsert.LAST)]

    # 3. Walk + chained mixer skips auto-chat and queues sim_Chat(LAST) + defers mixer
    pushed.clear()
    pending_q = exec_mod.PendingMixerQueue()
    native_called = []
    monkeypatch.setattr(exec_mod, "_try_native_social_mixer_aop", lambda *_a, **_kw: native_called.append(True) or (True, "mixer_queued", None))
    res_chain = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 13983, "intent": "stand up"},
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 28612, "insert_strategy": "last", "chained": True, "intent": "kiss"},
    ], pending_mixers=pending_q)["results"]
    assert res_chain[0]["status"] == "queued"
    assert res_chain[1]["status"] == "mixer_deferred"
    assert native_called == []
    assert pending_q.pending_count() == 1
    assert pushed == [(1001, 13983, FakeQueueInsert.NEXT), (1001, 13998, FakeQueueInsert.LAST)]

    # 4. ensure_chat_nearby: queues when close, skips when too far, already_active when chatting
    pushed.clear()
    r_close = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 13998, "action_type": "ensure_chat_nearby", "max_distance": 6.0}
    ])["results"][0]
    assert r_close["status"] == "queued"

    sim_b.position = FakeVec3(10.0, 0.0, 0.0)
    r_far = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 13998, "action_type": "ensure_chat_nearby", "max_distance": 6.0}
    ])["results"][0]
    assert r_far["status"] == "skipped_too_far"

    sim_b.position = FakeVec3(1.0, 0.0, 0.0)
    sim_a.queue = [types.SimpleNamespace(target=sim_b, affordance=aff_chat, is_super=True, is_finishing=False, social_group={sim_a, sim_b})]
    r_active = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "target_sim_id": 2002, "affordance_id": 13998, "action_type": "ensure_chat_nearby", "max_distance": 6.0}
    ])["results"][0]
    assert r_active["status"] == "already_active"


def test_context_extract_pronouns_and_active_sim_profile(monkeypatch):
    import sys
    import types
    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod

    # 1. Colon-delimited custom packed_pronouns
    sim_custom = types.SimpleNamespace(packed_pronouns="xe:xem:xyr:xyrs:xemself")
    p_custom = ctx_mod._extract_sim_pronouns(sim_custom, "FEMALE")
    assert p_custom["subjective"] == "xe"
    assert p_custom["objective"] == "xem"
    assert p_custom["possessive_dependent"] == "xyr"
    assert p_custom["possessive_independent"] == "xyrs"
    assert p_custom["reflexive"] == "xemself"
    assert p_custom["label"] == "xe/xem"
    assert p_custom["custom"] is True

    # 2. Protobuf SimPronounList-like object
    proto_list = types.SimpleNamespace(pronouns=[
        types.SimpleNamespace(case=1, pronoun="they"),
        types.SimpleNamespace(case=2, pronoun="them"),
        types.SimpleNamespace(case=3, pronoun="their"),
        types.SimpleNamespace(case=4, pronoun="theirs"),
        types.SimpleNamespace(case=5, pronoun="themselves"),
    ])
    p_proto = ctx_mod._extract_sim_pronouns(types.SimpleNamespace(_base=types.SimpleNamespace(packed_pronouns=proto_list)), "MALE")
    assert p_proto["label"] == "they/them"
    assert p_proto["custom"] is True
    assert p_proto["reflexive"] == "themselves"

    # 3. Gender fallbacks
    assert ctx_mod._extract_sim_pronouns(types.SimpleNamespace(packed_pronouns=""), "MALE")["label"] == "he/him"
    assert ctx_mod._extract_sim_pronouns(types.SimpleNamespace(packed_pronouns=""), "FEMALE")["label"] == "she/her"
    assert ctx_mod._extract_sim_pronouns(types.SimpleNamespace(packed_pronouns=""), "NONBINARY")["label"] == "they/them"
    assert ctx_mod._extract_sim_pronouns(types.SimpleNamespace(packed_pronouns=""), "FEMALE")["custom"] is False

    # 4. _serialize_sim & get_scene_context expose pronouns, trait_names, career, aspiration, occult, is_active, active_sim_id
    def _make_trait(gid, name):
        t = types.SimpleNamespace(guid64=gid, tuning_name=name)
        return t

    career_obj = types.SimpleNamespace(tuning_name="career_Adult_TechGuru")
    asp_obj = types.SimpleNamespace(tuning_name="aspiration_ComputerWhiz")
    occult_type = types.SimpleNamespace(name="VAMPIRE")

    info_nova = types.SimpleNamespace(
        sim_id=1001,
        full_name="Nova Curious",
        age=types.SimpleNamespace(name="YOUNGADULT"),
        gender=types.SimpleNamespace(name="FEMALE"),
        packed_pronouns="they:them:their:theirs:themselves",
        trait_tracker=types.SimpleNamespace(personality_traits=[
            _make_trait(11, "trait_Curious"),
            _make_trait(12, "trait_Genius"),
            _make_trait(13, "trait_Geek"),
        ]),
        career_tracker=types.SimpleNamespace(careers={1: career_obj}),
        primary_aspiration=asp_obj,
        occult_tracker=types.SimpleNamespace(get_current_occult_types=lambda: [occult_type]),
        get_sim_instance=lambda: None,
        get_mood=lambda: types.SimpleNamespace(tuning_name="Mood_Fine"),
        get_mood_intensity=lambda: 0,
        get_current_outfit=lambda: (types.SimpleNamespace(name="EVERYDAY"), 0),
    )

    info_other = types.SimpleNamespace(
        sim_id=2002,
        full_name="Marcus Flex",
        age=types.SimpleNamespace(name="ADULT"),
        gender=types.SimpleNamespace(name="MALE"),
        packed_pronouns="",
        trait_tracker=types.SimpleNamespace(personality_traits=[_make_trait(21, "trait_Active")]),
        career_tracker=None,
        primary_aspiration=None,
        occult_tracker=types.SimpleNamespace(get_current_occult_types=lambda: [types.SimpleNamespace(name="HUMAN")]),
        get_sim_instance=lambda: types.SimpleNamespace(sim_id=2002, position=types.SimpleNamespace(x=0.0, y=0.0, z=0.0)),
        get_mood=lambda: types.SimpleNamespace(tuning_name="Mood_Fine"),
        get_mood_intensity=lambda: 0,
        get_current_outfit=lambda: (types.SimpleNamespace(name="EVERYDAY"), 0),
    )

    fake_mgr = types.SimpleNamespace(
        get=lambda sid: {1001: info_nova, 2002: info_other}.get(int(sid)),
        instanced_sims_gen=lambda: [],
    )
    fake_services = types.SimpleNamespace(
        sim_info_manager=lambda: fake_mgr,
        active_sim_info=lambda: info_nova,
    )
    monkeypatch.setitem(sys.modules, "services", fake_services)

    scene = ctx_mod.get_scene_context({"target_sim_id": 2002})
    assert scene["active_sim_id"] == 1001
    by_id = {s["sim_id"]: s for s in scene["sims"]}
    assert by_id[1001]["is_active"] is True
    assert by_id[1001]["pronouns"]["label"] == "they/them"
    assert by_id[1001]["pronouns"]["custom"] is True
    assert by_id[1001]["trait_names"] == ["Curious", "Genius", "Geek"]
    assert by_id[1001]["career"] == "Tech Guru"
    assert by_id[1001]["aspiration"] == "Computer Whiz"
    assert by_id[1001]["occult"] == "Vampire"
    assert by_id[2002]["is_active"] is False
    assert by_id[2002]["pronouns"]["label"] == "he/him"
    assert by_id[2002]["pronouns"]["custom"] is False
    assert by_id[2002]["occult"] == ""


def test_context_extracts_current_outfit_parts(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod

    class FakeOutfitData:
        part_ids = [101, 202, 303, 404, 999]
        body_types = [2, 6, 7, 8, 42]  # hair, top, bottom, shoes, tights (ignored)

    info = types.SimpleNamespace(
        sim_id=1001,
        full_name="Jane Doe",
        age=types.SimpleNamespace(name="YOUNGADULT"),
        gender=types.SimpleNamespace(name="FEMALE"),
        get_sim_instance=lambda: None,
        get_mood=lambda: types.SimpleNamespace(tuning_name="Mood_Happy"),
        get_mood_intensity=lambda: 1,
        get_current_outfit=lambda: (types.SimpleNamespace(name="PARTY"), 0),
        get_outfit=lambda cat, idx: FakeOutfitData(),
    )
    fake_mgr = types.SimpleNamespace(
        get=lambda sid: info if int(sid) == 1001 else None,
        instanced_sims_gen=lambda: [],
    )
    fake_services = types.SimpleNamespace(
        sim_info_manager=lambda: fake_mgr,
        active_sim_info=lambda: info,
    )
    monkeypatch.setitem(sys.modules, "services", fake_services)

    scene = ctx_mod.get_scene_context()
    parts = scene["sims"][0]["current_outfit_parts"]
    assert parts == {"hair": 101, "top": 202, "bottom": 303, "shoes": 404}


def test_first_kiss_and_normal_kiss_sibling_adaptation(monkeypatch):
    import sys
    import time
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    def _mk_aff(name, gid, is_super=False):
        return types.SimpleNamespace(__name__=name, guid64=gid, is_super=is_super, cheat=False, debug=False)

    aff_chat = _mk_aff("sim_Chat", 13998, is_super=True)
    aff_kiss = _mk_aff("mixer_social_Kiss_targeted_romance_middleScore", 28612)
    aff_first_kiss = _mk_aff("mixer_social_FirstKiss_targeted_romance_STC", 26131)

    class FakeHostSI:
        def __init__(self, target):
            self.affordance = aff_chat
            self.is_super = True
            self.is_finishing = False
            self.is_running = True
            self.target = target
            self.social_group = [sim_a, target]

    class FakeSim:
        def __init__(self, sid):
            self.sim_id = sid
            self.is_sim = True
            self.position = types.SimpleNamespace(x=0.0, y=0.0, z=0.0)
            self.routing_surface = 0
            self.host_si = None

        def get_all_running_and_queued_interactions(self):
            return [self.host_si] if self.host_si else []

        def push_super_affordance(self, aff, target, ctx):
            return True

    sim_a = FakeSim(1001)
    sim_b = FakeSim(2001)
    sim_a.host_si = FakeHostSI(sim_b)
    info_a = types.SimpleNamespace(sim_id=1001, full_name="Nova", age="YOUNGADULT", get_sim_instance=lambda: sim_a, relationship_tracker=types.SimpleNamespace(has_bit=lambda *_: True, add_relationship_bit=lambda *_: None))
    info_b = types.SimpleNamespace(sim_id=2001, full_name="Jane", age="YOUNGADULT", get_sim_instance=lambda: sim_b, relationship_tracker=types.SimpleNamespace(has_bit=lambda *_: True, add_relationship_bit=lambda *_: None))

    gate = {"allow": {26131}}
    aop_log = []

    class FakeAOP:
        def __init__(self, affordance, target, sa, si, **kwargs):
            self.affordance = affordance

        def test_and_execute(self, _ctx):
            aop_log.append(("test", self.affordance.guid64))
            return self.affordance.guid64 in gate["allow"]

        def execute(self, _ctx):
            aop_log.append(("force", self.affordance.guid64))
            return True

    class FakeMgr:
        def __init__(self, mapping):
            self.types = dict(mapping)

        def get(self, k):
            return self.types.get(k)

    sim_mgr = FakeMgr({1001: info_a, 2001: info_b})
    inter_mgr = FakeMgr({13998: aff_chat, 28612: aff_kiss, 26131: aff_first_kiss})
    bit_mgr = FakeMgr({ctx_mod.BIT_HAS_MET: object()})

    services_mod = types.ModuleType("services")
    services_mod.sim_info_manager = lambda: sim_mgr
    services_mod.get_instance_manager = lambda t: inter_mgr if t == 1 else bit_mgr

    mods = {
        "services": services_mod,
        "sims4": types.ModuleType("sims4"),
        "sims4.resources": types.SimpleNamespace(Types=types.SimpleNamespace(INTERACTION=1, RELATIONSHIP_BIT=2)),
        "interactions": types.ModuleType("interactions"),
        "interactions.aop": types.SimpleNamespace(AffordanceObjectPair=FakeAOP),
        "interactions.context": types.SimpleNamespace(
            InteractionContext=type(
                "IC",
                (),
                {
                    "SOURCE_SCRIPT": 4,
                    "SOURCE_SCRIPT_WITH_USER_INTENT": 10,
                    "__init__": lambda self, s, src, pri, insert_strategy=None: setattr(self, "source", src),
                },
            ),
            QueueInsertStrategy=types.SimpleNamespace(NEXT=1, FIRST=2, LAST=0),
        ),
        "interactions.priority": types.SimpleNamespace(Priority=types.SimpleNamespace(Low=1, High=2, Critical=3)),
    }
    for k, v in mods.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 1. Requesting Kiss (28612) before First Kiss adapts natively to FirstKiss (26131) without forcing
    res1 = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 28612, "target_sim_id": 2001, "intent": "kiss"},
    ])
    item1 = res1["results"][0]
    assert item1["affordance_id"] == 26131
    assert item1["adapted"] is True
    assert item1["status"] == "mixer_queued"
    assert aop_log == [("test", 28612), ("test", 26131)]

    # 2. Requesting FirstKiss (26131) after already kissed adapts natively to Kiss (28612)
    aop_log.clear()
    gate["allow"] = {28612}
    res2 = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 26131, "target_sim_id": 2001, "intent": "first kiss"},
    ])
    item2 = res2["results"][0]
    assert item2["affordance_id"] == 28612
    assert item2["adapted"] is True
    assert item2["status"] == "mixer_queued"
    assert aop_log == [("test", 26131), ("test", 28612)]

    # 3. PendingMixerQueue.tick() adapts 28612 -> 26131 natively before forcing 28612
    aop_log.clear()
    gate["allow"] = {26131}
    pq = exec_mod.PendingMixerQueue(poll_interval_s=0.1)
    pq.enqueue(1001, 2001, 28612, intent="kiss")
    assert pq.tick(now=time.monotonic() + 0.5) == 1
    assert aop_log == [("test", 28612), ("test", 26131)]

    # 4. If BOTH fail native test, falls back to forcing requested affordance (28612)
    aop_log.clear()
    gate["allow"] = set()
    res4 = exec_mod.execute_sim_actions([
        {"sim_id": 1001, "affordance_id": 28612, "target_sim_id": 2001, "intent": "kiss"},
    ])
    item4 = res4["results"][0]
    assert item4["affordance_id"] == 28612
    assert item4["status"] == "mixer_forced"
    assert aop_log == [("test", 28612), ("test", 26131), ("test", 28612), ("force", 28612)]


def test_anti_sitting_autonomy_hooks_and_sources(monkeypatch):
    import enum
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod

    class FakeSource(enum.IntEnum):
        PIE_MENU = 0
        AUTONOMY = 1
        SCRIPT = 4
        SOCIAL_ADJUSTMENT = 7
        GET_COMFORTABLE = 9
        SCRIPT_WITH_USER_INTENT = 10

    class FakeAutonomyComponent:
        def _create_get_comfortable_alarm(self, *args, **kwargs):
            return "alarm"

    class FakeSocialGroup:
        def __init__(self, members):
            self._contained_sims = list(members)

        def __iter__(self):
            return iter(self._contained_sims)

        def _pick_worst_placed_sim(self):
            return self._contained_sims[0]

    autonomy_mod = types.ModuleType("autonomy.autonomy_component")
    autonomy_mod.AutonomyComponent = FakeAutonomyComponent
    group_mod = types.ModuleType("socials.group")
    group_mod.SocialGroup = FakeSocialGroup
    ctx_sys = types.SimpleNamespace(
        InteractionSource=FakeSource,
        InteractionContext=types.SimpleNamespace(
            SOURCE_AUTONOMY=FakeSource.AUTONOMY,
            SOURCE_GET_COMFORTABLE=FakeSource.GET_COMFORTABLE,
            SOURCE_SOCIAL_ADJUSTMENT=FakeSource.SOCIAL_ADJUSTMENT,
        ),
    )

    monkeypatch.setitem(sys.modules, "autonomy.autonomy_component", autonomy_mod)
    monkeypatch.setitem(sys.modules, "socials.group", group_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", ctx_sys)

    # _is_autonomous_interaction cancels GET_COMFORTABLE and seating SOCIAL_ADJUSTMENT, never user/script
    si_comf = types.SimpleNamespace(context=types.SimpleNamespace(source=FakeSource.GET_COMFORTABLE), affordance=types.SimpleNamespace(__name__="seating_Sit"))
    si_adj_sit = types.SimpleNamespace(context=types.SimpleNamespace(source=FakeSource.SOCIAL_ADJUSTMENT), affordance=types.SimpleNamespace(__name__="seating_Sit"), target=None)
    si_adj_step = types.SimpleNamespace(context=types.SimpleNamespace(source=FakeSource.SOCIAL_ADJUSTMENT), affordance=types.SimpleNamespace(__name__="terrain-gohere"), target=None)
    si_user = types.SimpleNamespace(context=types.SimpleNamespace(source=FakeSource.SCRIPT_WITH_USER_INTENT), affordance=types.SimpleNamespace(__name__="seating_Sit"))
    si_pie = types.SimpleNamespace(context=types.SimpleNamespace(source=FakeSource.PIE_MENU), affordance=types.SimpleNamespace(__name__="seating_Sit"))

    assert exec_mod._is_autonomous_interaction(si_comf) is True
    assert exec_mod._is_autonomous_interaction(si_adj_sit) is True
    assert exec_mod._is_autonomous_interaction(si_adj_step) is False
    assert exec_mod._is_autonomous_interaction(si_user) is False
    assert exec_mod._is_autonomous_interaction(si_pie) is False

    # Install hooks and verify SocialGroup._pick_worst_placed_sim + _create_get_comfortable_alarm respect lock
    exec_mod._install_autonomy_component_hooks()
    lock = exec_mod.SceneAutonomyLock(default_seconds=60, freeze_needs=False)
    try:
        lock.lock_sim(1001)
        sim_locked = types.SimpleNamespace(sim_id=1001)
        sim_free = types.SimpleNamespace(sim_id=9999)
        grp_locked = FakeSocialGroup([sim_locked, sim_free])
        grp_free = FakeSocialGroup([sim_free])
        assert grp_locked._pick_worst_placed_sim() is None
        assert grp_free._pick_worst_placed_sim() is sim_free

        comp_locked = FakeAutonomyComponent()
        comp_locked.owner = sim_locked
        comp_free = FakeAutonomyComponent()
        comp_free.owner = sim_free
        assert comp_locked._create_get_comfortable_alarm() is None
        assert comp_free._create_get_comfortable_alarm() == "alarm"
    finally:
        lock.unlock_all()
        exec_mod._uninstall_autonomy_component_hooks()


def test_player_action_observer_and_runtime_integration(monkeypatch, tmp_path):
    import enum
    import types

    from sims4_mcp.bridge_mod.sims4_st import observer as obs_mod
    from sims4_mcp.bridge_mod.sims4_st.runtime import BridgeRuntime
    from sims4_mcp.pyengine.packager import build_ts4script

    # 1. Verify observer.py passes strict Python 3.7 gatekeeper and full build_ts4script
    obs_path = Path(__file__).resolve().parents[1] / "src" / "sims4_mcp" / "bridge_mod" / "sims4_st" / "observer.py"
    gk_res = check_file(str(obs_path))
    assert gk_res.compatible, gk_res.as_dict()
    built = build_ts4script(
        str(obs_path.parents[1]),
        str(tmp_path / "Sims4ST_Bridge.ts4script"),
        module_name="sims4_st",
        strict=True,
        emit_py37_loader=True,
    )
    assert built.compatible, built.as_dict()

    # 2. Fake TS4 services & enums
    class FakeSource(enum.IntEnum):
        PIE_MENU = 0
        AUTONOMY = 1
        SCRIPT = 4
        SCRIPT_WITH_USER_INTENT = 10

    fake_ctx_mod = types.ModuleType("interactions.context")
    fake_ctx_mod.InteractionSource = FakeSource
    fake_ctx_mod.InteractionContext = types.SimpleNamespace(
        SOURCE_PIE_MENU=FakeSource.PIE_MENU,
        SOURCE_AUTONOMY=FakeSource.AUTONOMY,
        SOURCE_SCRIPT=FakeSource.SCRIPT,
        SOURCE_SCRIPT_WITH_USER_INTENT=FakeSource.SCRIPT_WITH_USER_INTENT,
    )
    monkeypatch.setitem(sys.modules, "interactions.context", fake_ctx_mod)

    active_info = types.SimpleNamespace(sim_id=1001, full_name="Nova Curious", is_selectable=True)
    other_info = types.SimpleNamespace(sim_id=2001, full_name="Jane Doe", is_selectable=False)
    fake_services = types.ModuleType("services")
    fake_services.active_sim_info = lambda: active_info
    monkeypatch.setitem(sys.modules, "services", fake_services)

    actor_sim = types.SimpleNamespace(sim_id=1001, is_sim=True, sim_info=active_info)
    target_sim = types.SimpleNamespace(sim_id=2001, is_sim=True, sim_info=other_info)
    sofa_obj = types.SimpleNamespace(
        id=5003,
        is_sim=False,
        definition=types.SimpleNamespace(name="object_sitSofa_01"),
        get_tags=lambda: ["func_sofa"],
    )
    terrain_obj = types.SimpleNamespace(id=99, is_sim=False, is_terrain=True)

    class FakeInteraction:
        def _trigger_interaction_start_event(self):
            return "started"

    emitted = []
    obs = obs_mod.PlayerActionObserver(on_action=emitted.append, enabled=True, cooldown_s=0.0)
    assert obs.install(FakeInteraction) is True
    assert obs.install(FakeInteraction) is True  # idempotent
    assert obs.install(FakeInteraction) is True

    def _make_si(
        inst_id,
        aff_id,
        aff_name,
        *,
        source=FakeSource.PIE_MENU,
        sim=actor_sim,
        target=target_sim,
        is_social=True,
        is_super=False,
        visible=True,
        cheat=False,
        debug=False,
        immediate=False,
        category_name="pieMenuCategory_Romance",
        social_group=None,
    ):
        aff = types.SimpleNamespace(
            guid64=aff_id,
            __name__=aff_name,
            is_social=is_social,
            is_super=is_super,
            visible=visible,
            cheat=cheat,
            debug=debug,
            immediate=immediate,
            category=types.SimpleNamespace(__name__=category_name) if category_name else None,
            interaction_category_tags=[],
        )
        return types.SimpleNamespace(
            id=inst_id,
            sim=sim,
            target=target,
            affordance=aff,
            is_social=is_social,
            is_super=is_super,
            visible=visible,
            immediate=immediate,
            social_group=social_group,
            context=types.SimpleNamespace(source=source),
        )

    try:
        # Hook forwards original return value and emits PIE_MENU social mixer
        orig_si = _make_si(101, 28612, "mixer_social_Kiss_targeted_romance_middleScore")
        wrapped_obj = FakeInteraction()
        wrapped_obj.__dict__.update(orig_si.__dict__)
        assert wrapped_obj._trigger_interaction_start_event() == "started"
        assert len(emitted) == 1
        assert emitted[0]["actor_sim_id"] == 1001
        assert emitted[0]["target_sim_id"] == 2001
        assert emitted[0]["target_sim_name"] == "Jane Doe"
        assert emitted[0]["interaction_kind"] == "social_mixer"
        assert emitted[0]["pie_category"] == "Romance"

        # Deduplicate same interaction instance ID
        assert obs.observe_interaction(orig_si) is None

        # Anti-loop: ignore SCRIPT_WITH_USER_INTENT, SCRIPT, AUTONOMY, and bool False
        assert obs.observe_interaction(_make_si(102, 26162, "mixer_social_Flirt", source=FakeSource.SCRIPT_WITH_USER_INTENT)) is None
        assert obs.observe_interaction(_make_si(103, 26162, "mixer_social_Flirt", source=FakeSource.SCRIPT)) is None
        assert obs.observe_interaction(_make_si(104, 26162, "mixer_social_Flirt", source=FakeSource.AUTONOMY)) is None
        assert obs.observe_interaction(_make_si(105, 26162, "mixer_social_Flirt", source=False)) is None

        # Ignore non-active Sim
        assert obs.observe_interaction(_make_si(106, 26162, "mixer_social_Flirt", sim=target_sim, target=actor_sim)) is None

        # Ignore noise interactions: sim_Chat, terrain-gohere, terrain target, picker, cheat, debug, invisible, immediate (non-outfit)
        assert obs.observe_interaction(_make_si(107, 13998, "sim_Chat")) is None
        assert obs.observe_interaction(_make_si(108, 14410, "terrain-gohere", target=terrain_obj, is_social=False, is_super=True)) is None
        assert obs.observe_interaction(_make_si(109, 55555, "some_picker_dialog", is_social=False, is_super=True)) is None
        assert obs.observe_interaction(_make_si(110, 55556, "cool_action", cheat=True)) is None
        assert obs.observe_interaction(_make_si(111, 55557, "cool_action", debug=True)) is None
        assert obs.observe_interaction(_make_si(112, 55558, "cool_action", visible=False)) is None
        assert obs.observe_interaction(_make_si(113, 55559, "random_immediate", immediate=True)) is None

        # Group social extracts members from social_group when target is None
        grp_ev = obs.observe_interaction(
            _make_si(114, 25670, "mixer_socials_TellJoke_group_Funny", target=None, social_group=[actor_sim, target_sim])
        )
        assert grp_ev is not None
        assert grp_ev["social_group_sim_ids"] == [2001]
        assert grp_ev["target_sim_id"] == 2001

        # Object super interaction
        obj_ev = obs.observe_interaction(
            _make_si(115, 31564, "seating_Sit", target=sofa_obj, is_social=False, is_super=True, category_name="")
        )
        assert obj_ev is not None
        assert obj_ev["interaction_kind"] == "object_super"
        assert obj_ev["target_object_id"] == 5003
        assert obj_ev["target_object_name"] == "object_sitSofa_01"

        # Defense-in-depth record_script_action suppresses matching (sim_id, aff_id)
        obs.record_script_action(1001, 25864, ttl_s=10.0)
        assert obs.observe_interaction(_make_si(116, 25864, "mixer_social_OfferRose")) is None

        # Cooldown blocks rapid distinct actions
        obs.set_cooldown(10.0)
        assert obs.observe_interaction(_make_si(117, 97070, "mixer_social_KissCheek")) is None
    finally:
        obs.uninstall(FakeInteraction)
        assert FakeInteraction not in obs_mod._ORIG_OBSERVER_METHODS

    # 3. BridgeRuntime set_action_observer RPC & execute_sim_actions recording
    rt = BridgeRuntime(config=BridgeConfig({"observe_player_actions": True, "observe_cooldown_s": 2.0}))
    assert rt.action_observer.enabled is True
    rpc_out = rt.handle_rpc("set_action_observer", {"enabled": False, "cooldown_s": 5.5})
    assert rpc_out == {"enabled": False, "cooldown_s": 5.5, "hooked": False}
    assert rt.action_observer.enabled is False
    assert rt.action_observer.cooldown_s == 5.5

    monkeypatch.setattr(
        "sims4_mcp.bridge_mod.sims4_st.runtime.execute_sim_actions",
        lambda *_a, **_kw: {"results": [{"sim_id": 1001, "affordance_id": 25864, "requested_affordance_id": 26162, "status": "queued"}]},
    )
    rt.handle_rpc("execute_sim_actions", {"actions": []})
    assert (1001, 25864) in rt.action_observer._recent_script_actions
    assert (1001, 26162) in rt.action_observer._recent_script_actions


def test_observer_retry_picker_and_target_participant(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import observer as obs_mod
    from sims4_mcp.bridge_mod.sims4_st.executor import PendingMixerQueue

    class FakeSource:
        PIE_MENU = 0
        AUTONOMY = 1
        SCRIPT = 4
        SCRIPT_WITH_USER_INTENT = 10

    class FakeContext:
        SOURCE_PIE_MENU = FakeSource.PIE_MENU
        SOURCE_SCRIPT_WITH_USER_INTENT = FakeSource.SCRIPT_WITH_USER_INTENT

    class FakeParticipantType:
        TargetSim = 2

    fake_ctx_mod = types.ModuleType("interactions.context")
    fake_ctx_mod.InteractionSource = FakeSource
    fake_ctx_mod.InteractionContext = FakeContext
    fake_inter_mod = types.ModuleType("interactions")
    fake_inter_mod.ParticipantType = FakeParticipantType
    monkeypatch.setitem(sys.modules, "interactions", fake_inter_mod)
    monkeypatch.setitem(sys.modules, "interactions.context", fake_ctx_mod)

    emitted = []
    obs = obs_mod.PlayerActionObserver(on_action=emitted.append, enabled=True, cooldown_s=0.0)

    # First ensure_installed fails silently when interactions.base.interaction isn't importable
    monkeypatch.setitem(sys.modules, "interactions.base", types.ModuleType("interactions.base"))
    monkeypatch.delitem(sys.modules, "interactions.base.interaction", raising=False)
    assert obs.ensure_installed(retry_interval_s=0.0) is False
    assert obs.is_installed is False

    # Once module becomes available, ensure_installed retries and installs hook
    class FakeInteraction:
        def _trigger_interaction_start_event(self):
            return "started"

    fake_bi = types.ModuleType("interactions.base.interaction")
    fake_bi.Interaction = FakeInteraction
    monkeypatch.setitem(sys.modules, "interactions.base.interaction", fake_bi)
    assert obs.ensure_installed(retry_interval_s=0.0) is True
    assert obs.is_installed is True

    try:
        actor_sim = types.SimpleNamespace(
            sim_id=1001,
            first_name="Nova",
            last_name="Curious",
            full_name="Nova Curious",
            is_sim=True,
            sim_info=types.SimpleNamespace(sim_id=1001, is_selectable=True, full_name="Nova Curious"),
        )
        target_sim = types.SimpleNamespace(
            sim_id=2001,
            first_name="Jane",
            last_name="Doe",
            full_name="Jane Doe",
            is_sim=True,
            sim_info=types.SimpleNamespace(sim_id=2001, is_selectable=False, full_name="Jane Doe"),
        )

        # SCRIPT_WITH_USER_INTENT rejected without recent Pie Menu click
        def _make_si(iid, aid, aname, source=FakeSource.SCRIPT_WITH_USER_INTENT, target=None, part_target=None):
            aff = types.SimpleNamespace(
                guid64=aid,
                __name__=aname,
                is_social=True,
                is_super=False,
                cheat=False,
                debug=False,
                visible=True,
                immediate=False,
                category=None,
                interaction_category_tags=(),
            )
            si = types.SimpleNamespace(
                id=iid,
                sim=actor_sim,
                target=target,
                affordance=aff,
                context=types.SimpleNamespace(source=source),
                is_social=True,
                is_super=False,
                visible=True,
                immediate=False,
                social_group=None,
                get_participant=lambda p: part_target if p == FakeParticipantType.TargetSim else None,
            )
            return si

        assert obs.observe_interaction(_make_si(201, 28612, "mixer_social_Kiss")) is None

        # Allowed once backed by record_pie_click, and resolves target via get_participant(TargetSim)
        obs.record_pie_click(1001, 28612, "mixer_social_Kiss")
        ev = obs.observe_interaction(_make_si(202, 28612, "mixer_social_Kiss", target=None, part_target=target_sim))
        assert ev is not None
        assert ev["target_sim_id"] == 2001
        assert ev["target_sim_name"] == "Jane Doe"

        # Picker click allows subsequent SCRIPT_WITH_USER_INTENT continuation
        obs.record_pie_click(1001, 90001, "fridge_Cook_Picker")
        ev2 = obs.observe_interaction(
            _make_si(203, 90002, "fridge_Cook_GrilledCheese", source=FakeSource.SCRIPT_WITH_USER_INTENT)
        )
        assert ev2 is not None
        assert ev2["affordance_id"] == 90002

        # AI-recorded script action STILL suppressed even if Pie Menu click exists
        obs.record_pie_click(1001, 26162, "mixer_social_Flirt")
        obs.record_script_action(1001, 26162, ttl_s=10.0)
        assert obs.observe_interaction(_make_si(204, 26162, "mixer_social_Flirt")) is None

        # AUTONOMY is always rejected
        assert obs.observe_interaction(_make_si(205, 90003, "auton_act", source=FakeSource.AUTONOMY)) is None
    finally:
        obs.uninstall()

    # PendingMixerQueue invokes on_dispatched callback
    recorded = []
    pmq = PendingMixerQueue(poll_interval_s=0.0, on_dispatched=lambda sid, aid, req: recorded.append((sid, aid, req)))
    pmq.enqueue(1001, 2001, 28612, intent="kiss")

    fake_aff = types.SimpleNamespace(guid64=28612, __name__="mixer_social_Kiss", is_super=False)
    fake_host = types.SimpleNamespace(affordance=types.SimpleNamespace(guid64=13998, __name__="sim_Chat"))
    fake_sim_inst = types.SimpleNamespace(sim_id=1001, get_all_running_and_queued_interactions=lambda: [fake_host])
    fake_tgt_inst = types.SimpleNamespace(sim_id=2001)
    fake_services = types.ModuleType("services")
    fake_services.sim_info_manager = lambda: {
        1001: types.SimpleNamespace(get_sim_instance=lambda: fake_sim_inst),
        2001: types.SimpleNamespace(get_sim_instance=lambda: fake_tgt_inst),
    }
    fake_services.get_instance_manager = lambda _t: {28612: fake_aff}
    fake_res = types.ModuleType("sims4.resources")
    fake_res.Types = types.SimpleNamespace(INTERACTION=1)
    fake_prio = types.ModuleType("interactions.priority")
    fake_prio.Priority = types.SimpleNamespace(Low=0, High=1, Critical=2)
    fake_ctx_mod.QueueInsertStrategy = types.SimpleNamespace(NEXT=0, FIRST=1, LAST=2)

    class _FakeExecCtx:
        SOURCE_SCRIPT = 4
        SOURCE_SCRIPT_WITH_USER_INTENT = 10

        def __init__(self, *args, **kwargs):
            self.source = 10

    fake_ctx_mod.InteractionContext = _FakeExecCtx
    monkeypatch.setitem(sys.modules, "services", fake_services)
    monkeypatch.setitem(sys.modules, "sims4.resources", fake_res)
    monkeypatch.setitem(sys.modules, "interactions.priority", fake_prio)
    monkeypatch.setattr("sims4_mcp.bridge_mod.sims4_st.executor._find_host_social_si", lambda *_a, **_kw: fake_host)
    monkeypatch.setattr("sims4_mcp.bridge_mod.sims4_st.executor._push_mixer_on_host", lambda *_a, **_kw: (True, None))

    import time

    assert pmq.tick(now=time.monotonic() + 1.0) == 1
    assert recorded == [(1001, 28612, 28612)]


def test_context_outfit_bathing_no_everyday_fallback_and_part_names(monkeypatch):
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod

    class _FakeOutfit:
        def __init__(self, category, pids, bts):
            self.category = category
            self.parts = types.SimpleNamespace(ids=pids)
            self.body_types_list = types.SimpleNamespace(body_types=bts)

    class _FakeOutfitList:
        def __init__(self):
            self.outfits = []

        def ParseFromString(self, blob):
            self.outfits = list(blob)

    fake_pb = types.ModuleType("protocolbuffers")
    fake_outfits_pb2 = types.SimpleNamespace(OutfitList=_FakeOutfitList)
    fake_pb.Outfits_pb2 = fake_outfits_pb2
    monkeypatch.setitem(sys.modules, "protocolbuffers", fake_pb)
    monkeypatch.setitem(sys.modules, "protocolbuffers.Outfits_pb2", fake_outfits_pb2)

    everyday_outfit = _FakeOutfit(0, [111, 222], [2, 6])
    saved_info = types.SimpleNamespace(
        _base=types.SimpleNamespace(outfits=None),
        save_outfits=lambda: types.SimpleNamespace(SerializeToString=lambda: [everyday_outfit]),
        get_outfit=None,
    )

    # BATHING (category 5) must NOT silently fall back to EVERYDAY (category 0)
    assert ctx_mod._extract_current_outfit_parts(saved_info, 5, 0, outfit_cat_name="BATHING") == {}
    # EVERYDAY falls back cleanly via save_outfits() when _base.outfits is empty
    assert ctx_mod._extract_current_outfit_parts(saved_info, 0, 0, outfit_cat_name="EVERYDAY") == {
        "hair": 111,
        "top": 222,
    }

    # Engine debug part names extracted safely, ignoring raw hex/numeric names
    fake_ou = types.ModuleType("sims.outfits.outfit_utils")
    part_name_map = {111: "yfHair_LongWavy_Brown", 222: "0x0000DE", 333: "333"}
    fake_ou.get_cas_part_name = lambda pid: part_name_map.get(int(pid), "")
    monkeypatch.setitem(sys.modules, "sims.outfits.outfit_utils", fake_ou)
    assert ctx_mod._extract_outfit_part_names({"hair": 111, "top": 222, "bottom": 333}) == {
        "hair": "yfHair_LongWavy_Brown",
    }


def test_bridge_regression_fixes(monkeypatch):
    import enum
    import sys
    import types

    from sims4_mcp.bridge_mod.sims4_st import context as ctx_mod
    from sims4_mcp.bridge_mod.sims4_st import executor as exec_mod
    from sims4_mcp.bridge_mod.sims4_st import state_mutator as mut_mod
    from sims4_mcp.bridge_mod.sims4_st.ui.native_dialogs import escape_scaleform_text

    # 1. escape_scaleform_text is idempotent
    once = escape_scaleform_text("a < b & c > d")
    assert once == "a &lt; b &amp; c &gt; d"
    assert escape_scaleform_text(once) == once

    # 2. PendingMixerQueue keeps multiple mixers per Sim in FIFO order
    dispatched = []
    aff_map = {5001: types.SimpleNamespace(guid64=5001), 5002: types.SimpleNamespace(guid64=5002)}
    sim_obj_101 = object()
    sim_obj_202 = object()
    sim_info_map = {
        101: types.SimpleNamespace(get_sim_instance=lambda: sim_obj_101),
        202: types.SimpleNamespace(get_sim_instance=lambda: sim_obj_202),
    }
    fake_types = types.SimpleNamespace(INTERACTION=1)
    fake_res_mod = types.ModuleType("sims4.resources")
    fake_res_mod.Types = fake_types
    fake_sims4_mod = types.ModuleType("sims4")
    fake_sims4_mod.resources = fake_res_mod
    fake_pmq_services = types.SimpleNamespace(
        sim_info_manager=lambda: sim_info_map,
        get_instance_manager=lambda _t: aff_map,
    )
    monkeypatch.setitem(sys.modules, "sims4", fake_sims4_mod)
    monkeypatch.setitem(sys.modules, "sims4.resources", fake_res_mod)
    monkeypatch.setitem(sys.modules, "services", fake_pmq_services)
    monkeypatch.setattr(exec_mod, "_find_host_social_si", lambda _s, _t, require_running=True: object())
    monkeypatch.setattr(exec_mod, "_make_context", lambda *_a, **_kw: object())
    monkeypatch.setattr(
        exec_mod,
        "_push_mixer_on_host",
        lambda _host, aff, _target, _ctx, allow_force_execute=False: (dispatched.append(aff.guid64) or True, ""),
    )
    import time
    pmq = exec_mod.PendingMixerQueue(poll_interval_s=0.0)
    pmq.enqueue(101, 202, 5001)
    pmq.enqueue(101, 202, 5002)
    assert pmq.pending_count() == 2
    t_ready = time.monotonic() + 1.0
    pmq.tick(now=t_ready)
    pmq.tick(now=t_ready)
    assert dispatched == [5001, 5002]
    assert pmq.pending_count() == 0

    # 3. _ensure_visit_situation does not adopt pre-existing game situations
    destroyed = []
    pre_sit = type("PartySituation", (), {"id": 777})()
    fake_sit_mgr = types.SimpleNamespace(
        _leave_situation_id=999,
        get_situations_sim_is_in=lambda _sim: [pre_sit],
        remove_sim_from_situation=lambda _sim, _sid: None,
        destroy_situation_by_id=lambda sid: destroyed.append(sid),
        create_situation=lambda *_a, **_kw: 888,
    )
    fake_services = types.SimpleNamespace(get_zone_situation_manager=lambda: fake_sit_mgr)
    monkeypatch.setitem(sys.modules, "services", fake_services)
    monkeypatch.setattr(exec_mod, "_is_npc_sim_info", lambda _si: True)
    monkeypatch.setattr(exec_mod, "_cancel_leave_interactions", lambda _sim: None)
    fake_sim_info = types.SimpleNamespace(get_sim_instance=lambda: object())
    assert exec_mod._ensure_visit_situation(fake_sim_info, tracked_situation_id=None) is None
    assert destroyed == []

    # 4. mutate_game_state supports remove_rel_bits & edit_existing rejects missing Sim
    class _FakeRelTracker:
        def __init__(self):
            self.removed = []

        def remove_relationship_bit(self, target_id, bit_obj):
            self.removed.append((target_id, bit_obj))

    rel_tracker = _FakeRelTracker()
    sim_info = types.SimpleNamespace(
        sim_id=101,
        full_name="Test Sim",
        relationship_tracker=rel_tracker,
    )
    bit_obj = object()
    mut_types = types.SimpleNamespace(STATISTIC=1, RELATIONSHIP_BIT=2, BUFF=3, TRAIT=4, MOOD=5)
    mut_res_mod = types.ModuleType("sims4.resources")
    mut_res_mod.Types = mut_types
    mut_sims4_mod = types.ModuleType("sims4")
    mut_sims4_mod.resources = mut_res_mod
    mut_services = types.SimpleNamespace(
        sim_info_manager=lambda: {101: sim_info},
        get_instance_manager=lambda t: {4567: bit_obj} if t == mut_types.RELATIONSHIP_BIT else {},
        active_sim_info=lambda: sim_info,
    )
    monkeypatch.setitem(sys.modules, "sims4", mut_sims4_mod)
    monkeypatch.setitem(sys.modules, "sims4.resources", mut_res_mod)
    monkeypatch.setitem(sys.modules, "services", mut_services)
    res_mut = mut_mod.mutate_game_state({
        "sim_id": 101,
        "target_sim_id": 202,
        "remove_rel_bits": [4567],
    })
    assert res_mut["applied"] is True
    assert rel_tracker.removed == [(202, bit_obj)]

    class _Age(enum.IntEnum):
        TODDLER = 2
        CHILD = 4
        TEEN = 8
        YOUNGADULT = 16
        ADULT = 32
        ELDER = 64

    class _Gender(enum.IntEnum):
        MALE = 4096
        FEMALE = 8192

    fake_sims_pkg = types.ModuleType("sims")
    fake_sit_mod = types.ModuleType("sims.sim_info_types")
    fake_sit_mod.Age = _Age
    fake_sit_mod.Gender = _Gender
    fake_spawner_mod = types.ModuleType("sims.sim_spawner")
    fake_spawner_mod.SimCreator = object
    fake_spawner_mod.SimSpawner = object
    monkeypatch.setitem(sys.modules, "sims", fake_sims_pkg)
    monkeypatch.setitem(sys.modules, "sims.sim_info_types", fake_sit_mod)
    monkeypatch.setitem(sys.modules, "sims.sim_spawner", fake_spawner_mod)
    edit_res = mut_mod.generate_sim_from_card({"mode": "edit_existing", "sim_id": 999999})
    assert edit_res["ok"] is False

    # 5. _sim_occult_name checks occult_types bitmask / tracker
    class _OccultType(enum.IntEnum):
        HUMAN = 1
        VAMPIRE = 2

    fake_occult_mod = types.ModuleType("sims.occult.occult_enums")
    fake_occult_mod.OccultType = _OccultType
    monkeypatch.setitem(sys.modules, "sims.occult.occult_enums", fake_occult_mod)
    vamp_info = types.SimpleNamespace(occult_types=int(_OccultType.VAMPIRE), occult_tracker=None)
    assert ctx_mod._sim_occult_name(vamp_info) == "Vampire"
    tracker_info = types.SimpleNamespace(
        occult_types=0,
        occult_tracker=types.SimpleNamespace(has_occult_type=lambda ot: ot == _OccultType.VAMPIRE),
    )
    assert ctx_mod._sim_occult_name(tracker_info) == "Vampire"









