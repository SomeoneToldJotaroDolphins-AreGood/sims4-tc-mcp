"""Auto-setup tests (detection, token, config, service unit)."""

import json
import stat
import sys

import pytest

from sims4_mcp import config, setup


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """Isolate HOME, config paths and caches."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(setup, "APP_DIR", tmp_path / ".config" / "sims4-tc-mcp")
    monkeypatch.setattr(setup, "CONFIG_FILE", setup.APP_DIR / "config.json")
    monkeypatch.setattr(setup, "TOKEN_FILE", setup.APP_DIR / "token")
    monkeypatch.setattr(setup, "ENV_FILE", setup.APP_DIR / "env")
    monkeypatch.setattr(setup, "SERVICE_FILE",
                        tmp_path / ".config" / "systemd" / "user"
                        / "sims4-tc-mcp.service")
    monkeypatch.setattr(setup, "DESKTOP_FILE",
                        tmp_path / ".local" / "share" / "applications"
                        / "sims4-tc-mcp.desktop")
    return tmp_path


def _make_steam_prefix(home, user="steamuser"):
    docs = (home / ".steam/steam/steamapps/compatdata/1222670/pfx/drive_c"
            / "users" / user / "Documents/Electronic Arts/The Sims 4")
    (docs / "Mods").mkdir(parents=True)
    (docs / "Saves").mkdir()
    return docs


def test_detects_steam_proton_user_dir(sandbox):
    docs = _make_steam_prefix(sandbox)
    found = setup.detect_user_dir()
    assert found == docs
    paths = setup.detect_paths()
    assert paths["SIMS4_USER_DIR"] == str(docs)
    assert paths["SIMS4_MODS_DIR"] == str(docs / "Mods")


def test_detects_native_documents_dir(sandbox):
    docs = sandbox / "Documents/Electronic Arts/The Sims 4"
    (docs / "Mods").mkdir(parents=True)
    assert setup.detect_user_dir() == docs


def test_prefers_prefix_with_mods(sandbox):
    _make_steam_prefix(sandbox, user="steamuser")
    other = sandbox / "Documents/Electronic Arts/The Sims 4"
    other.mkdir(parents=True)
    found = setup.detect_user_dir()
    assert (found / "Mods").is_dir()


def test_detects_extracted_indexes(sandbox):
    tuning = sandbox / "sims4/extracted/tuning"
    tuning.mkdir(parents=True)
    (tuning / "buff.xml").write_text("<Buff/>")
    tdesc = sandbox / "sims4/extracted/tdesc"
    tdesc.mkdir(parents=True)
    (tdesc / "trait.tdesc").write_text("<tdesc/>")
    scripts = sandbox / "sims4/decompiled"
    (scripts / "base").mkdir(parents=True)
    (scripts / "base" / "sims.py").write_text("x = 1\n")

    paths = setup.detect_paths()
    assert paths["SIMS4_EXTRACTED_TUNING_DIR"] == str(tuning)
    assert paths["SIMS4_TDESC_DIR"] == str(tdesc)
    assert paths["SIMS4_DECOMPILED_SCRIPTS_DIR"] == str(scripts)


def test_token_is_stable_and_private(sandbox):
    first = setup.ensure_token()
    second = setup.ensure_token()
    assert first == second and len(first) == 48
    mode = stat.S_IMODE(setup.TOKEN_FILE.stat().st_mode)
    assert mode == 0o600


def test_port_falls_back_when_busy(sandbox):
    import socket
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        chosen = setup.pick_port(busy, attempts=10)
    assert chosen != busy


def test_build_and_write_config(sandbox, monkeypatch):
    docs = _make_steam_prefix(sandbox)
    cfg = setup.build_config(host="0.0.0.0", port=7999, token="t" * 48)
    assert cfg["transport"] == "streamable-http"
    assert cfg["paths"]["SIMS4_USER_DIR"] == str(docs)
    assert cfg["token"] == "t" * 48
    path = setup.write_config(cfg)
    assert json.loads(path.read_text())["port"] == 7999
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_env_file_contains_paths(sandbox):
    _make_steam_prefix(sandbox)
    cfg = setup.build_config(port=7999, token="abc")
    env = setup.write_env_file(cfg).read_text()
    assert "SIMS4_MCP_TRANSPORT=streamable-http" in env
    assert "SIMS4_MCP_AUTH_TOKEN=abc" in env
    assert "SIMS4_USER_DIR=" in env


def test_service_unit_points_at_checkout(sandbox):
    cfg = setup.build_config(port=7999, token="abc")
    unit = setup.service_unit(cfg)
    assert "[Service]" in unit
    assert str(setup.ENV_FILE) in unit
    assert "sims4-tc-mcp" in unit


def test_launcher_entry_is_executable_desktop_file(sandbox):
    cfg = setup.build_config(port=7999, token="abc")
    entry = setup.launcher_entry()
    assert entry.startswith("[Desktop Entry]")
    assert "sims4-tc-mcp-setup" in entry
    path = setup.install_launcher()
    assert stat.S_IMODE(path.stat().st_mode) & 0o111


def test_client_snippet_shape(sandbox):
    cfg = setup.build_config(port=7999, token="abc")
    snippet = setup.client_snippet(cfg, host="10.0.0.5")
    entry = snippet["sims4-tc-mcp"]
    assert entry["url"] == "http://10.0.0.5:7999/mcp"
    assert entry["headers"]["Authorization"] == "Bearer abc"


def test_config_module_reads_saved_config(sandbox, monkeypatch):
    _make_steam_prefix(sandbox)
    cfg = setup.build_config(host="0.0.0.0", port=7777, token="saved-token")
    setup.write_config(cfg)
    monkeypatch.setenv("SIMS4_MCP_CONFIG", str(setup.CONFIG_FILE))
    for key in ("SIMS4_MCP_TRANSPORT", "SIMS4_MCP_HOST", "SIMS4_MCP_PORT",
                "SIMS4_MCP_AUTH_TOKEN", "SIMS4_USER_DIR"):
        monkeypatch.delenv(key, raising=False)

    assert config.transport() == "streamable-http"
    assert config.http_host() == "0.0.0.0"
    assert config.http_port() == 7777
    assert config.auth_token() == "saved-token"
    docs = cfg["paths"]["SIMS4_USER_DIR"]
    assert config.sims4_user_dir() is not None
    assert str(config.sims4_user_dir()) == docs


def test_env_overrides_saved_config(sandbox, monkeypatch):
    cfg = setup.build_config(port=7777, token="saved-token")
    setup.write_config(cfg)
    monkeypatch.setenv("SIMS4_MCP_CONFIG", str(setup.CONFIG_FILE))
    monkeypatch.setenv("SIMS4_MCP_PORT", "8888")
    monkeypatch.setenv("SIMS4_MCP_AUTH_TOKEN", "env-token")
    assert config.http_port() == 8888
    assert config.auth_token() == "env-token"


def test_setup_main_writes_config(sandbox, monkeypatch):
    _make_steam_prefix(sandbox)
    called = {}
    monkeypatch.setattr(setup, "pick_port", lambda *a, **k: 7999)
    import sims4_mcp.server as server
    monkeypatch.setattr(server, "run_http", lambda: called.setdefault("run", 1))
    monkeypatch.setattr(sys, "argv", ["sims4-tc-mcp-setup"])
    assert setup.main([]) == 0
    assert called.get("run") == 1
    saved = json.loads(setup.CONFIG_FILE.read_text())
    assert saved["port"] == 7999
    assert saved["token"]


def test_status_without_config(sandbox, capsys):
    assert setup.status() == 1
    assert "not configured" in capsys.readouterr().out


def test_extractor_command_prefers_path(monkeypatch, tmp_path):
    monkeypatch.setattr(setup.shutil, "which",
                        lambda name: "/usr/bin/ts4-extract"
                        if name == "ts4-extract" else None)
    assert setup.extractor_command() == ["/usr/bin/ts4-extract"]


def test_extractor_command_falls_back_to_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    monkeypatch.setattr(setup, "EXTRACTOR_DEFAULT_CHECKOUT", tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\n")
    command = setup.extractor_command()
    assert command and command[-1] == "ts4-extract"
    assert "run" in command


def test_extractor_command_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    monkeypatch.delenv("TS4_EXTRACT_DIR", raising=False)
    monkeypatch.setattr(setup, "EXTRACTOR_DEFAULT_CHECKOUT",
                        tmp_path / "missing")
    assert setup.extractor_command() is None


def test_update_installation_runs_git_uv_and_restarts_service(sandbox, monkeypatch, tmp_path):
    main_repo = tmp_path / "Sims4Modding"
    ext_repo = tmp_path / "ts4-extract"
    main_repo.mkdir()
    ext_repo.mkdir()
    (ext_repo / ".git").mkdir()
    (ext_repo / "pyproject.toml").write_text("[project]\n")

    monkeypatch.setattr(setup, "repo_root", lambda: main_repo)
    monkeypatch.setenv("TS4_EXTRACT_DIR", str(ext_repo))
    monkeypatch.setattr(setup, "_service_active", lambda: True)
    monkeypatch.setattr(setup.shutil, "which", lambda name: f"/usr/bin/{name}")

    calls = []

    class _Proc:
        def __init__(self, rc=0, stdout="Already up to date."):
            self.returncode = rc
            self.stdout = stdout
            self.stderr = ""

    def fake_run(cmd, capture_output=True, text=True, check=False):
        calls.append(cmd)
        return _Proc()

    monkeypatch.setattr(setup.subprocess, "run", fake_run)
    res = setup.update_installation(restart_service=True, update_extractor=True)
    assert res["ok"] is True
    assert res["restarted_service"] is True
    names = [s["name"] for s in res["steps"]]
    assert names == [
        "git pull (sims4-tc-mcp)",
        "uv sync (sims4-tc-mcp)",
        "git pull (ts4-extract)",
        "uv sync (ts4-extract)",
        "restart sims4-tc-mcp.service",
    ]
    assert ["--user", "restart", "sims4-tc-mcp.service"] == calls[-1][1:]


def test_update_cli_flag_and_tui_menu(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(
        setup,
        "update_installation",
        lambda restart_service=True, update_extractor=True: {
            "ok": True,
            "restarted_service": False,
            "steps": [{"name": "git pull (sims4-tc-mcp)", "ok": True, "output": "ok"}],
        },
    )
    rc = setup.main(["--update"])
    assert rc == 0
    assert "[OK] git pull (sims4-tc-mcp)" in capsys.readouterr().out

    from rich.console import Console
    c = Console(record=True)
    setup._menu(c)
    menu_text = c.export_text()
    assert "Update server & TUI" in menu_text
    assert "Start Roleplay Daemon" in menu_text
    assert "Build & deploy mod" in menu_text
    assert "Select NanoGPT / Jev models" in menu_text
    assert "Reindex catalog / DBs" in menu_text


def test_roleplay_env_file_roundtrip_and_daemon_profile(tmp_path, monkeypatch):
    from sims4_mcp.roleplay.config import load_env_file, save_env_var
    from sims4_mcp.roleplay.daemon import RoleplayDaemon
    from sims4_mcp.roleplay.llm_client import DryRunLLMClient

    rp_home = tmp_path / "st_home"
    rp_home.mkdir()
    (rp_home / ".env").write_text(
        '# comment\n\nOPENROUTER_API_KEY="sk-quoted"\nNANOGPT_API_KEY=\'ng-single\'\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("NANOGPT_API_KEY", raising=False)

    loaded = load_env_file(rp_home)
    assert loaded == {"OPENROUTER_API_KEY": "sk-quoted", "NANOGPT_API_KEY": "ng-single"}
    assert loaded["OPENROUTER_API_KEY"] == "sk-quoted"

    env_path = save_env_var("OPENROUTER_API_KEY", "  sk-new-secret  ", rp_home)
    assert env_path == rp_home / ".env"
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert "OPENROUTER_API_KEY=sk-new-secret" in env_path.read_text(encoding="utf-8")
    assert "NANOGPT_API_KEY=ng-single" in env_path.read_text(encoding="utf-8")

    # Daemon loads .env on init and respects profile="dry_run" before instantiating LLM client
    monkeypatch.delenv("CUSTOM_TEST_KEY", raising=False)
    save_env_var("CUSTOM_TEST_KEY", "abc123", rp_home)
    monkeypatch.delenv("CUSTOM_TEST_KEY", raising=False)
    daemon = RoleplayDaemon(home=rp_home, port=0, control_port=0, profile="dry_run")
    assert daemon.config.active_profile == "dry_run"
    assert isinstance(daemon.llm, DryRunLLMClient)
    import os
    assert os.environ["CUSTOM_TEST_KEY"] == "abc123"


def test_deploy_roleplay_mod(sandbox):
    missing = setup.deploy_roleplay_mod({"paths": {}})
    assert missing["ok"] is False
    assert "SIMS4_MODS_DIR" in missing["error"]

    docs = _make_steam_prefix(sandbox)
    mods_dir = docs / "Mods"
    out = mods_dir / "Sims4ST"
    out.mkdir(parents=True, exist_ok=True)
    (out / "Sims4ST_PieMenu.package").write_bytes(b"stale")
    res = setup.deploy_roleplay_mod({"paths": {"SIMS4_MODS_DIR": str(mods_dir)}}, reply_ui_mode="modal")
    assert res["ok"] is True
    assert res["removed_stale_pie_menu"] is True
    assert (out / "Sims4ST_Bridge.ts4script").is_file()
    assert not (out / "Sims4ST_PieMenu.package").exists()
    assert json.loads((out / "sims4_st_bridge.json").read_text())["reply_ui_mode"] == "modal"


def test_run_roleplay_daemon_tui_key_save_and_dry_fallback(tmp_path, monkeypatch):
    from rich.console import Console
    from sims4_mcp.roleplay import daemon as daemon_mod
    from sims4_mcp.roleplay import hud as hud_mod

    rp_home = tmp_path / "st_tui"
    daemon_invoked: list[list[str]] = []
    hud_invoked: list[list[str]] = []
    monkeypatch.setattr(daemon_mod, "main", lambda argv=None: daemon_invoked.append(list(argv or [])) or 0)
    monkeypatch.setattr(hud_mod, "main", lambda argv=None: hud_invoked.append(list(argv or [])) or 0)

    # Case 1: missing OPENROUTER_API_KEY -> prompt saves to .env (0600) and starts headless daemon ("no" HUD)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    answers_1 = iter(["openrouter_balanced", "sk-test-key", "no"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers_1))

    rc1 = setup.run_roleplay_daemon_tui(Console(record=True), home=rp_home)
    assert rc1 == 0
    env_file = rp_home / ".env"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert "OPENROUTER_API_KEY=sk-test-key" in env_file.read_text(encoding="utf-8")
    assert daemon_invoked[-1] == ["--home", str(rp_home.resolve()), "--profile", "openrouter_balanced"]

    # Case 2: blank key -> falls back cleanly to dry_run + launches HUD ("yes")
    rp_home_2 = tmp_path / "st_tui_2"
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    answers_2 = iter(["openrouter_balanced", "", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers_2))

    rc2 = setup.run_roleplay_daemon_tui(Console(record=True), home=rp_home_2)
    assert rc2 == 0
    assert not (rp_home_2 / ".env").exists()
    assert hud_invoked[-1] == ["--home", str(rp_home_2.resolve()), "--profile", "dry_run", "--dry-run"]

    # Case 3: nanogpt_jev uses NanoGPT Decisions API -> single NANOGPT_API_KEY only
    rp_home_3 = tmp_path / "st_tui_3"
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("NANOGPT_API_KEY", raising=False)
    answers_3 = iter(["nanogpt_jev", "ng-only-key", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers_3))

    rc3 = setup.run_roleplay_daemon_tui(Console(record=True), home=rp_home_3)
    assert rc3 == 0
    env_text_3 = (rp_home_3 / ".env").read_text(encoding="utf-8")
    assert "NANOGPT_API_KEY=ng-only-key" in env_text_3
    assert "TYPESAFE_API_KEY" not in env_text_3
    assert hud_invoked[-1] == ["--home", str(rp_home_3.resolve()), "--profile", "nanogpt_jev"]

    # Case 4: custom mixed profile (typesafe + nanogpt) prompts for both keys
    from sims4_mcp.roleplay.config import load_config, save_config
    rp_home_4 = tmp_path / "st_tui_4"
    cfg_4 = load_config(rp_home_4)
    cfg_4.profiles["nanogpt_jev"].router.provider = "typesafe"
    cfg_4.profiles["nanogpt_jev"].router.model = "jev-latest"
    save_config(cfg_4, rp_home_4)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("NANOGPT_API_KEY", raising=False)
    answers_4 = iter(["nanogpt_jev", "jv-test-key", "ng-test-key", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(answers_4))

    rc4 = setup.run_roleplay_daemon_tui(Console(record=True), home=rp_home_4)
    assert rc4 == 0
    env_text_4 = (rp_home_4 / ".env").read_text(encoding="utf-8")
    assert "TYPESAFE_API_KEY=jv-test-key" in env_text_4
    assert "NANOGPT_API_KEY=ng-test-key" in env_text_4


def test_uv_binary_falls_back_to_local_bin(sandbox, monkeypatch):
    local_bin = sandbox / ".local" / "bin"
    local_bin.mkdir(parents=True)
    uv_exe = local_bin / "uv"
    uv_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_exe.chmod(0o755)
    monkeypatch.setattr(setup.shutil, "which", lambda _name: None)
    assert setup.uv_binary() == str(uv_exe)


def test_run_reindex_tui_and_cli_flag(sandbox, monkeypatch, capsys):
    from rich.console import Console
    from sims4_mcp.tuning import catalog

    calls: list[dict] = []

    def fake_build_catalog_index(**kwargs):
        calls.append(kwargs)
        cb = kwargs.get("progress_cb")
        if cb is not None:
            cb({"phase": "running_extractor"})
            cb({"phase": "ingesting_stbl", "stbl_loaded": 120})
            cb({"phase": "ingesting_items", "stbl_loaded": 120, "jsonl_items_loaded": 45})
            cb({"phase": "done", "total_items": 45})
        return {
            "status": "ok",
            "stbl_loaded": 120,
            "jsonl_items_loaded": 45,
            "xml_items_loaded": 0,
            "total_items": 45,
        }

    monkeypatch.setattr(catalog, "build_catalog_index", fake_build_catalog_index)
    monkeypatch.setattr(catalog, "real_casp_count", lambda: 30)
    monkeypatch.setattr(catalog, "catalog_status", lambda: {"indexed": True, "items": 45, "stbl_strings": 120})

    # Cancel path
    cancel_answers = iter(["cancel"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(cancel_answers))
    assert setup.run_reindex_tui(Console(record=True), {"paths": {}}) == 0
    assert calls == []

    # Catalog mode with force=yes
    cat_answers = iter(["catalog", "yes"])
    monkeypatch.setattr("rich.prompt.Prompt.ask", lambda *a, **kw: next(cat_answers))
    con = Console(record=True)
    cfg = {"paths": {"SIMS4_MODS_DIR": "/fake/mods", "SIMS4_GAME_DIR": "/fake/game"}}
    assert setup.run_reindex_tui(con, cfg) == 0
    out_text = con.export_text()
    assert "Reindex complete" in out_text
    assert "CASP parts: 30" in out_text
    assert calls[-1]["run_extractor"] is True
    assert calls[-1]["include_vanilla"] is True
    assert calls[-1]["force"] is True
    assert calls[-1]["mods_dir"] == "/fake/mods"
    assert calls[-1]["game_dir"] == "/fake/game"

    # CLI --reindex success
    capsys.readouterr()
    assert setup.main(["--reindex"]) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json["ok"] is True
    assert cli_json["casp_count"] == 30

    # CLI --reindex failure
    monkeypatch.setattr(
        catalog,
        "build_catalog_index",
        lambda **kwargs: {"status": "extractor_not_found", "hint": "Install ts4-extract"},
    )
    assert setup.main(["--reindex"]) == 1
    fail_json = json.loads(capsys.readouterr().out)
    assert fail_json["ok"] is False
