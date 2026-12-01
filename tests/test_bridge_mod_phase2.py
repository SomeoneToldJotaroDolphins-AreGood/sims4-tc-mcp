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

    # Build full Phase 2 artifacts
    out_dir = tmp_path / "Mods" / "Sims4ST"
    res = bridge_builder.build_all(out_dir, port=45799, reply_ui_mode="modal")
    assert res["ok"] is True

    script_zip = out_dir / "Sims4ST_Bridge.ts4script"
    pie_pkg = out_dir / "Sims4ST_PieMenu.package"
    cfg_json = out_dir / "sims4_st_bridge.json"
    assert script_zip.is_file()
    assert pie_pkg.is_file()
    assert cfg_json.is_file()

    with zipfile.ZipFile(script_zip) as zf:
        names = set(zf.namelist())
        assert "sims4_st/__init__.py" in names
        assert "sims4_st/ipc.py" in names
        assert "sims4_st/ui/pie_menu.py" in names
        assert "mod_version.py" in names

    pie_resources = read_retail_package(pie_pkg)
    assert len(pie_resources) == 8  # 1 STBL + 2 PieMenuCategory + 5 ImmediateSuperInteraction
    stbl_res = [r for r in pie_resources if r.type == TYPE_STBL][0]
    parsed_strings = parse_retail_stbl_v5(stbl_res.data)
    assert "Roleplay" in parsed_strings.values()
    assert "Converse..." in parsed_strings.values()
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
    assert ui.set_ui_mode("notification") == "notification"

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
