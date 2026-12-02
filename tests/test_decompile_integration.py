"""Integration tests for game script decompilation, astindex, MCP tools, and TUI option d."""

from __future__ import annotations

import json
from pathlib import Path

from sims4_mcp import server, setup
from sims4_mcp.pyengine import astindex


SAMPLE_DECOMPILED = '''# Reconstructed from CPython 3.7 bytecode (ui/ui_dialog_notification.py)
"""Notification UI module."""

class UiDialogBase:
    pass

class UiDialogNotification(UiDialogBase):
    """Notification toast dialog."""

    def show_dialog(self, title, text='hi', modal=False):
        """Show a native Sims 4 notification."""
        # attrs: _pending
        pass
'''


def test_astindex_and_read_game_python_source(tmp_path, monkeypatch):
    dec_dir = tmp_path / "decompiled"
    mod_file = dec_dir / "simulation" / "ui" / "ui_dialog_notification.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text(SAMPLE_DECOMPILED, encoding="utf-8")
    monkeypatch.setenv("SIMS4_DECOMPILED_SCRIPTS_DIR", str(dec_dir))

    idx = astindex.build_index(force=True)
    assert idx["status"] == "ok"
    assert idx["classes"] == 2
    assert idx["methods"] >= 1

    res = server.search_game_python_api("UiDialogNotification")
    assert res["status"] == "ok"
    assert any(r["name"] == "UiDialogNotification" for r in res["results"])
    assert any(r["module"] == "simulation.ui.ui_dialog_notification" for r in res["results"])

    mro = astindex.class_mro("UiDialogNotification")
    assert mro["mro"] == ["UiDialogNotification", "UiDialogBase"]

    src = server.read_game_python_source("ui.ui_dialog_notification", symbol="UiDialogNotification")
    assert src["found"] is True
    assert "def show_dialog(self, title, text='hi', modal=False):" in src["source"]
    assert src["path"] == "simulation/ui/ui_dialog_notification.py"


def test_decompile_mcp_tool_and_setup_cli(tmp_path, monkeypatch, capsys):
    dec_dir = tmp_path / "decompiled"
    mod_file = dec_dir / "simulation" / "ui" / "ui_dialog_notification.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text(SAMPLE_DECOMPILED, encoding="utf-8")

    monkeypatch.setattr(setup, "extractor_command", lambda: ["ts4-extract"])

    class _Proc:
        returncode = 0
        stdout = json.dumps({
            "status": "ok",
            "output_dir": str(dec_dir),
            "archives": 1,
            "files_written": 1,
            "errors": 0,
            "backend": "builtin",
        })
        stderr = ""

    seen_cmds = []

    def fake_run(cmd, capture_output=False, text=False, check=False):
        seen_cmds.append(cmd)
        return _Proc()

    monkeypatch.setattr(server.subprocess, "run", fake_run)
    res = server.decompile_game_scripts(
        output_dir=str(dec_dir),
        backend="builtin",
        jobs=2,
        auto_index=True,
        background=False,
    )
    assert res["status"] == "ok"
    assert res["python_api_index"]["classes"] == 2
    assert "--only" in seen_cmds[0] and "scripts" in seen_cmds[0]

    # Test setup --decompile CLI + TUI menu entry 'd'
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(setup, "APP_DIR", tmp_path / ".config" / "sims4-tc-mcp")
    monkeypatch.setattr(setup, "CONFIG_FILE", setup.APP_DIR / "config.json")
    monkeypatch.setattr(setup, "TOKEN_FILE", setup.APP_DIR / "token")
    monkeypatch.setattr(setup, "ENV_FILE", setup.APP_DIR / "env")
    monkeypatch.setattr(setup, "decompile_game_scripts", lambda jobs=4: 0)
    monkeypatch.setattr(setup, "pick_port", lambda *a, **k: 7348)

    rc = setup.main(["--decompile"])
    assert rc == 0

    from rich.console import Console
    c = Console(record=True)
    setup._menu(c)
    assert "Decompile game scripts" in c.export_text()
