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
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.LIMITED_ONLY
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
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.LIMITED_ONLY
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
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.LIMITED_ONLY
    assert sim_b.autonomy_component.settings.values[0] == AutonomyState.LIMITED_ONLY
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
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.LIMITED_ONLY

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
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.LIMITED_ONLY
    assert hunger.value == -33.0
    assert hunger.modifiers == []
    assert lock_off.unlock_sim(1001)
    assert sim_a.autonomy_component.settings.values[0] == AutonomyState.FULL
    assert hunger.progress_calls == prog_before

