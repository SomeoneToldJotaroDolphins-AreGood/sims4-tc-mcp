"""One-click setup for the Sims 4 MCP server.

Detects the game's user folder (native Linux, EA app, Steam Play/Proton,
Lutris, Flatpak Steam), generates a bearer token, writes a config file so
later starts need no environment variables, and can install a systemd user
service plus a desktop launcher.

Usage::

    uv run sims4-tc-mcp-setup              # detect, write config, serve
    uv run sims4-tc-mcp-setup --service    # ... and install autostart
    uv run sims4-tc-mcp-setup --launcher   # ... and add a menu icon
    uv run sims4-tc-mcp-setup --status     # show what was detected
    uv run sims4-tc-mcp-setup --print-client-config
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

APP_NAME = "sims4-tc-mcp"
APP_DIR = Path.home() / ".config" / APP_NAME
CONFIG_FILE = APP_DIR / "config.json"
TOKEN_FILE = APP_DIR / "token"
ENV_FILE = APP_DIR / "env"
SERVICE_FILE = Path.home() / ".config" / "systemd" / "user" / f"{APP_NAME}.service"
DESKTOP_FILE = (Path.home() / ".local" / "share" / "applications"
                / f"{APP_NAME}.desktop")

SIMS4_STEAM_APPID = "1222670"
DEFAULT_PORT = 7348

_PATH_KEYS = (
    "SIMS4_USER_DIR",
    "SIMS4_MODS_DIR",
    "SIMS4_EXTRACTED_TUNING_DIR",
    "SIMS4_TDESC_DIR",
    "SIMS4_DECOMPILED_SCRIPTS_DIR",
)


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def user_dir_candidates() -> list[Path]:
    """Every plausible ``Documents/Electronic Arts/The Sims 4`` location."""
    home = Path.home()
    found: list[Path] = [
        home / "Documents" / "Electronic Arts" / "The Sims 4",
        home / ".local/share/feral-interactive/TheSims4/VFS/Prefs"
        / "Electronic Arts" / "The Sims 4",
    ]
    steam_roots = [
        home / ".steam/steam",
        home / ".local/share/Steam",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    users_glob = "*/Documents/Electronic Arts/The Sims 4"
    for root in steam_roots:
        compat = root / "steamapps" / "compatdata" / SIMS4_STEAM_APPID
        found += sorted((compat / "pfx" / "drive_c" / "users").glob(users_glob))
    found += sorted((home / "Games").glob("*/drive_c/users/" + users_glob))

    seen: set[Path] = set()
    unique: list[Path] = []
    for path in found:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def detect_user_dir() -> Path | None:
    """Pick the user folder, preferring one that already has saves/mods."""
    candidates = [p for p in user_dir_candidates() if p.is_dir()]
    for path in candidates:
        if (path / "Mods").is_dir() or (path / "Saves").is_dir():
            return path
    return candidates[0] if candidates else None


def _contains(directory: Path, suffix: str, minimum: int = 1) -> bool:
    try:
        count = 0
        for _ in directory.rglob(f"*{suffix}"):
            count += 1
            if count >= minimum:
                return True
    except OSError:
        return False
    return False


def detect_tuning_dir() -> Path | None:
    home = Path.home()
    for path in (home / "sims4/extracted/tuning",
                 home / "Sims4/extracted/tuning",
                 home / "Documents/Sims 4 Studio/Tuning"):
        if path.is_dir() and _contains(path, ".xml"):
            return path
    return None


def detect_tdesc_dir() -> Path | None:
    home = Path.home()
    for path in (home / "sims4/extracted/tdesc",
                 home / "Sims4/extracted/tdesc"):
        if path.is_dir() and _contains(path, ".tdesc"):
            return path
    return None


def detect_scripts_dir() -> Path | None:
    home = Path.home()
    for path in (home / "sims4/decompiled", home / "Sims4/decompiled"):
        if path.is_dir() and _contains(path, ".py"):
            return path
    return None


# ---------------------------------------------------------------------------
# Companion extractor (ts4-extract)
# ---------------------------------------------------------------------------

EXTRACTOR_NAME = "ts4-extract"
EXTRACTOR_DEFAULT_CHECKOUT = Path.home() / "Projects" / "ts4-extract"


def extractor_checkout_dir() -> Path | None:
    """Return the local ``ts4-extract`` git checkout if present."""
    candidates = []
    env = os.environ.get("TS4_EXTRACT_DIR", "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    candidates.append(EXTRACTOR_DEFAULT_CHECKOUT)
    for candidate in candidates:
        if (candidate / ".git").exists() and (candidate / "pyproject.toml").is_file():
            return candidate
    return None


def extractor_command() -> list[str] | None:
    """How to invoke the companion extractor, if it is available.

    Order: a ``ts4-extract`` on PATH, then a checkout pointed at by
    ``TS4_EXTRACT_DIR``, then the default ``~/Projects/ts4-extract``
    checkout run through ``uv``.
    """
    exe = shutil.which(EXTRACTOR_NAME)
    if exe:
        return [exe]
    candidates = []
    env = os.environ.get("TS4_EXTRACT_DIR", "").strip()
    if env:
        candidates.append(Path(env).expanduser())
    candidates.append(EXTRACTOR_DEFAULT_CHECKOUT)
    for candidate in candidates:
        if (candidate / "pyproject.toml").is_file():
            return [uv_binary(), "run", "--directory", str(candidate),
                    EXTRACTOR_NAME]
    return None


def extract_game_data() -> int:
    """Run the extractor to (re)build the tuning + TDESC corpora."""
    command = extractor_command()
    if command is None:
        print("ts4-extract was not found.\n"
              "Install it from "
              "https://github.com/SomeoneToldJotaroDolphins-AreGood/"
              "ts4-extract (or set TS4_EXTRACT_DIR to its checkout).")
        return 1
    print(f"running: {' '.join(command)}", flush=True)
    return subprocess.run(command, check=False).returncode


def decompile_game_scripts(jobs: int = 4) -> int:
    """Run ts4-extract --only scripts to decompile base/core/simulation/generated.zip."""
    command = extractor_command()
    if command is None:
        print("ts4-extract was not found.\n"
              "Install it from "
              "https://github.com/SomeoneToldJotaroDolphins-AreGood/"
              "ts4-extract (or set TS4_EXTRACT_DIR to its checkout).")
        return 1
    full_cmd = list(command) + ["--only", "scripts", "--jobs", str(max(1, jobs))]
    print(f"running: {' '.join(full_cmd)}", flush=True)
    return subprocess.run(full_cmd, check=False).returncode


def detect_paths() -> dict[str, str | None]:
    user = detect_user_dir()
    return {
        "SIMS4_USER_DIR": str(user) if user else None,
        "SIMS4_MODS_DIR": (str(user / "Mods")
                           if user and (user / "Mods").is_dir() else None),
        "SIMS4_EXTRACTED_TUNING_DIR": _as_str(detect_tuning_dir()),
        "SIMS4_TDESC_DIR": _as_str(detect_tdesc_dir()),
        "SIMS4_DECOMPILED_SCRIPTS_DIR": _as_str(detect_scripts_dir()),
    }


def _as_str(path: Path | None) -> str | None:
    return str(path) if path else None


# ---------------------------------------------------------------------------
# Token, port, network
# ---------------------------------------------------------------------------


def ensure_token() -> str:
    """Reuse the stored token, or create one with 0600 permissions."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            _chmod(TOKEN_FILE, 0o600)
            return token
    token = secrets.token_hex(24)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    _chmod(TOKEN_FILE, 0o600)
    return token


def _chmod(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


def stop_service() -> None:
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "stop", f"{APP_NAME}.service"],
                       check=False)


def _port_free(port: int, host: str = "0.0.0.0") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(preferred: int = DEFAULT_PORT, host: str = "0.0.0.0",
              attempts: int = 50) -> int:
    for port in range(preferred, preferred + attempts):
        if _port_free(port, host):
            return port
    raise RuntimeError(
        f"no free TCP port in {preferred}-{preferred + attempts - 1}")


def lan_ip() -> str | None:
    """Best-effort local address (does not send any packets)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def is_listening(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((host, port)) == 0


# ---------------------------------------------------------------------------
# Config files
# ---------------------------------------------------------------------------


def build_config(host: str = "0.0.0.0", port: int | None = None,
                 token: str | None = None,
                 overrides: dict[str, str | None] | None = None) -> dict:
    paths = detect_paths()
    for key, value in (overrides or {}).items():
        if value:
            paths[key] = value
    return {
        "transport": "streamable-http",
        "host": host,
        "port": port if port is not None else pick_port(DEFAULT_PORT, host),
        "token": token if token is not None else ensure_token(),
        "paths": paths,
    }


def write_config(config: dict) -> Path:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(config, indent=2) + "\n",
                           encoding="utf-8")
    _chmod(CONFIG_FILE, 0o600)
    return CONFIG_FILE


def write_env_file(config: dict) -> Path:
    """Environment file consumed by the systemd unit."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    lines = [
        f"SIMS4_MCP_TRANSPORT={config['transport']}",
        f"SIMS4_MCP_HOST={config['host']}",
        f"SIMS4_MCP_PORT={config['port']}",
        f"SIMS4_MCP_AUTH_TOKEN={config['token']}",
    ]
    for key, value in config.get("paths", {}).items():
        if value:
            lines.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _chmod(ENV_FILE, 0o600)
    return ENV_FILE


def client_snippet(config: dict, host: str | None = None) -> dict:
    """The OpenCode ``mcp.servers`` entry for a client on the LAN."""
    address = host or lan_ip() or "127.0.0.1"
    return {
        "sims4-tc-mcp": {
            "type": "remote",
            "url": f"http://{address}:{config['port']}/mcp",
            "headers": {"Authorization": f"Bearer {config['token']}"},
            "timeout": {"startup": 20000},
        }
    }


def repo_root() -> Path:
    """The checkout this package was installed from (editable install)."""
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").is_file():
        return candidate
    return Path.cwd()


def uv_binary() -> str:
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "uv",
        Path.home() / ".cargo" / "bin" / "uv",
        Path(sys.executable).resolve().parent / "uv",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return "uv"


# ---------------------------------------------------------------------------
# systemd + desktop launcher
# ---------------------------------------------------------------------------


def service_unit(config: dict) -> str:
    repo = repo_root()
    uv = uv_binary()
    return f"""[Unit]
Description=Sims 4 MCP server ({APP_NAME})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={repo}
EnvironmentFile={ENV_FILE}
ExecStart={uv} run --directory {repo} sims4-tc-mcp
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def install_service(config: dict) -> Path:
    write_env_file(config)
    SERVICE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SERVICE_FILE.write_text(service_unit(config), encoding="utf-8")
    if shutil.which("systemctl"):
        for args in (["daemon-reload"],
                     ["enable", "--now", f"{APP_NAME}.service"]):
            subprocess.run(["systemctl", "--user", *args], check=False)
    return SERVICE_FILE


def launcher_entry() -> str:
    repo = repo_root()
    uv = uv_binary()
    command = f'cd "{repo}" && "{uv}" run sims4-tc-mcp-setup --tui'
    return f"""[Desktop Entry]
Type=Application
Version=1.0
Name=Sims 4 MCP Server
Comment=Start the Sims 4 MCP server (auto-detects game folders)
Exec=bash -lc '{command}'
Terminal=true
Icon=utilities-terminal
Categories=Development;Utility;
Keywords=sims4;mcp;modding;
"""


def install_launcher() -> Path:
    DESKTOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    DESKTOP_FILE.write_text(launcher_entry(), encoding="utf-8")
    _chmod(DESKTOP_FILE, 0o755)
    return DESKTOP_FILE


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def summary(config: dict) -> str:
    """Plain-text variant of :func:`_print_summary` (logs, non-TTY use)."""
    paths = config.get("paths", {})
    lines = [
        f"config : {CONFIG_FILE}",
        f"token  : {TOKEN_FILE}",
        f"url    : http://{lan_ip() or '127.0.0.1'}:{config['port']}/mcp",
        "",
        "detected game paths:",
    ]
    for key in _PATH_KEYS:
        lines.append(f"  {key:<30} {paths.get(key) or '— not found'}")
    missing = [k for k in _PATH_KEYS if not paths.get(k)]
    if missing:
        lines += ["", "tip: pass --user-dir/--tuning-dir/--tdesc-dir/--scripts-dir",
                  "     to override anything that was not detected."]
    lines += ["", "client config (merge under mcp.servers):",
              json.dumps(client_snippet(config), indent=2)]
    return "\n".join(lines)

def _print_summary(console, config: dict) -> None:
    """Pretty version of :func:`summary` for terminals."""
    from rich.panel import Panel
    from rich.text import Text

    _tui_banner(console)
    console.print()
    _dashboard(console, config)

    missing = [k for k in _PATH_KEYS if not config.get("paths", {}).get(k)]
    if missing:
        hint = Text()
        hint.append("tip  ", style="bold yellow")
        hint.append("--user-dir / --tuning-dir / --tdesc-dir / --scripts-dir "
                    "override what was not detected", style="dim")
        console.print(hint)
        console.print()

    snippet = json.dumps(client_snippet(config), indent=2)
    console.print(Panel(snippet, title="client config · merge under mcp.servers",
                        border_style="cyan", padding=(0, 1)))
    where = Text()
    where.append("config  ", style="dim")
    where.append(str(CONFIG_FILE), style="dim")
    where.append("\n")
    where.append("token   ", style="dim")
    where.append(str(TOKEN_FILE), style="dim")
    console.print(where)
    console.print()
    footer = Text()
    footer.append("next  ", style="bold cyan")
    footer.append("sims4-tc-mcp-setup --tui", style="")
    footer.append("  ·  ", style="dim")
    footer.append("--service", style="")
    footer.append("  ·  ", style="dim")
    footer.append("--launcher", style="")
    console.print(footer)


def status() -> int:
    from rich.console import Console

    if not CONFIG_FILE.exists():
        print(f"not configured yet ({CONFIG_FILE} missing)")
        print("run: uv run sims4-tc-mcp-setup")
        return 1
    config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    console = Console()
    _tui_banner(console)
    console.print()
    _dashboard(console, config)
    from rich.text import Text
    state = Text()
    state.append("● ", style="bold green"
                 if is_listening(int(config["port"])) else "bold red")
    state.append("running" if is_listening(int(config["port"]))
                 else "not running")
    state.append(f" on port {config['port']}", style="dim")
    console.print()
    console.print(state)
    return 0


# ---------------------------------------------------------------------------
# TUI
# ---------------------------------------------------------------------------


def _apply_overrides(config: dict,
                     overrides: dict[str, str | None] | None) -> dict:
    paths = config.setdefault("paths", {})
    for key, value in (overrides or {}).items():
        if value:
            paths[key] = value
    return config


def _load_or_build(host: str = "0.0.0.0",
                   overrides: dict[str, str | None] | None = None) -> dict:
    if CONFIG_FILE.exists():
        try:
            config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(config, dict) and config.get("token"):
                return _apply_overrides(config, overrides)
        except ValueError:
            pass
    config = build_config(host=host, overrides=overrides)
    write_config(config)
    write_env_file(config)
    return config


_TUI_ART = (
    "███████╗██╗███╗   ███╗███████╗    ██╗  ██╗",
    "██╔════╝██║████╗ ████║██╔════╝    ██║  ██║",
    "███████╗██║██╔████╔██║███████╗    ███████║",
    "╚════██║██║██║╚██╔╝██║╚════██║    ╚════██║",
    "███████║██║██║ ╚═╝ ██║███████║         ██║",
    "╚══════╝╚═╝╚═╝     ╚═╝╚══════╝         ╚═╝",
)


def _tui_banner(console) -> None:
    from rich.text import Text

    width = max(len(line) for line in _TUI_ART) + 4
    console.print(Text("╭" + "─" * width + "╮", style="cyan"))
    for line in _TUI_ART:
        console.print(Text("│ " + line.ljust(width - 2) + " │", style="cyan"))
    console.print(Text("│ " + "M C P   S E R V E R".ljust(width - 2) + " │",
                       style="bold green"))
    console.print(Text("╰" + "─" * width + "╯", style="cyan"))
    console.print(Text("  build · inspect · debug Sims 4 mods over MCP",
                       style="dim"))


_PATH_LABELS = {
    "SIMS4_USER_DIR": "user folder",
    "SIMS4_MODS_DIR": "mods",
    "SIMS4_EXTRACTED_TUNING_DIR": "tuning xml",
    "SIMS4_TDESC_DIR": "tdesc",
    "SIMS4_DECOMPILED_SCRIPTS_DIR": "decompiled",
}


def _short(path: str, limit: int = 32) -> str:
    return path if len(path) <= limit else "…" + path[-(limit - 1):]


def _dashboard(console, config: dict) -> None:
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    paths = config.get("paths", {})
    running = is_listening(int(config["port"]))
    url = f"http://{lan_ip() or '127.0.0.1'}:{config['port']}/mcp"

    server = Text()
    server.append("● ", style="bold green" if running else "bold red")
    server.append("running" if running else "stopped",
                  style="green" if running else "red")
    server.append(f"   port {config['port']}\n", style="dim")
    server.append(url + "\n", style="cyan")
    server.append("token  ", style="dim")
    server.append(_short(str(TOKEN_FILE), 22), style="dim")

    # Keep the right column from wrapping: the panel takes 3/5 of the width.
    limit = max(16, int(console.width * 0.60) - 26)
    data = Text()
    keys = list(_PATH_KEYS)
    for index, key in enumerate(keys):
        value = paths.get(key)
        found = bool(value)
        data.append("✓ " if found else "— ",
                    style="green" if found else "yellow")
        data.append(_PATH_LABELS.get(key, key).ljust(12), style="bold")
        data.append((_short(value, limit) if value else "not found"),
                    style="" if found else "dim")
        if index < len(keys) - 1:
            data.append("\n")

    grid = Table.grid(expand=True, padding=(0, 1))
    grid.add_column(ratio=2)
    grid.add_column(ratio=3)
    grid.add_row(
        Panel(server, title="server", border_style="cyan", padding=(0, 1)),
        Panel(data, title="game data", border_style="cyan", padding=(0, 1)),
    )
    console.print(grid)


def _menu(console) -> None:
    from rich.table import Table

    items = [
        ("1", "Start server now", "5", "Show client config"),
        ("2", "Install background service", "6", "Add desktop icon"),
        ("3", "Re-detect game folders", "7", "Stop background service"),
        ("4", "Change port", "8", "Extract tuning + TDESC  (ts4-extract)"),
        ("9", "Update server & TUI", "d", "Decompile game scripts  (ts4-extract)"),
        ("r", "Start Roleplay Daemon", "b", "Build & deploy mod  (Mods/Sims4ST)"),
        ("m", "Select NanoGPT / Jev models", "i", "Reindex catalog / DBs"),
        ("", "", "q", "Quit"),
    ]
    table = Table.grid(padding=(0, 1))
    table.add_column(justify="right", style="bold cyan", width=1)
    table.add_column(width=29)
    table.add_column(justify="right", style="bold cyan", width=1)
    table.add_column(width=38)
    for left_num, left, right_num, right in items:
        table.add_row(left_num, left, right_num, right)
    console.print(table)


def _run_update_step(name: str, cmd: list[str]) -> dict:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        out = (proc.stdout or proc.stderr or "").strip()
        return {
            "name": name,
            "cmd": cmd,
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "output": out[-300:] if out else "",
        }
    except OSError as exc:
        return {
            "name": name,
            "cmd": cmd,
            "ok": False,
            "returncode": 1,
            "output": str(exc),
        }


def update_installation(restart_service: bool = True,
                        update_extractor: bool = True) -> dict:
    """Pull latest changes via git, run ``uv sync``, and restart the systemd service."""
    repo = repo_root()
    uv = uv_binary()
    git = shutil.which("git") or "git"
    steps: list[dict] = []

    steps.append(_run_update_step("git pull (sims4-tc-mcp)",
                                  [git, "-C", str(repo), "pull", "--ff-only"]))
    steps.append(_run_update_step("uv sync (sims4-tc-mcp)",
                                  [uv, "sync", "--directory", str(repo)]))

    if update_extractor:
        ext_dir = extractor_checkout_dir()
        if ext_dir is not None:
            steps.append(_run_update_step("git pull (ts4-extract)",
                                          [git, "-C", str(ext_dir), "pull", "--ff-only"]))
            steps.append(_run_update_step("uv sync (ts4-extract)",
                                          [uv, "sync", "--directory", str(ext_dir)]))
            cargo_manifest = ext_dir / "rust" / "ts4-decompile" / "Cargo.toml"
            cargo_bin = shutil.which("cargo") or (
                str(Path.home() / ".cargo" / "bin" / "cargo")
                if (Path.home() / ".cargo" / "bin" / "cargo").is_file()
                else None
            )
            if cargo_manifest.is_file() and cargo_bin:
                steps.append(_run_update_step(
                    "cargo build (ts4-decompile)",
                    [cargo_bin, "build", "--release", "--manifest-path", str(cargo_manifest)],
                ))

    restarted = False
    if restart_service and shutil.which("systemctl") and (_service_active() or SERVICE_FILE.is_file()):
        res = _run_update_step(f"restart {APP_NAME}.service",
                               ["systemctl", "--user", "restart", f"{APP_NAME}.service"])
        steps.append(res)
        restarted = bool(res["ok"])

    return {
        "ok": all(s["ok"] for s in steps),
        "restarted_service": restarted,
        "steps": steps,
    }


def _required_api_key_envs(rp_cfg, profile_name: str) -> list[str]:
    """Return unique required provider API key env vars across all profile tiers."""
    profile = rp_cfg.profiles.get(profile_name)
    if profile is None:
        return []
    seen: list[str] = []
    for tier_name in ("router", "action_recognizer", "cheap", "standard", "premium", "summarizer"):
        tier = getattr(profile, tier_name, None)
        if tier is None:
            continue
        provider = rp_cfg.providers.get(tier.provider)
        if provider is not None and provider.api_key_env and provider.api_key_env not in seen:
            seen.append(provider.api_key_env)
    return seen


def _required_api_key_env(rp_cfg, profile_name: str) -> str | None:
    """Return the first required provider API key env var for a routing profile."""
    envs = _required_api_key_envs(rp_cfg, profile_name)
    return envs[0] if envs else None


def deploy_roleplay_mod(config: dict, reply_ui_mode: str = "hud") -> dict:
    """Build and deploy Sims 4-ST artifacts directly into ``SIMS4_MODS_DIR/Sims4ST``."""
    mods_dir = (config.get("paths") or {}).get("SIMS4_MODS_DIR")
    if not mods_dir:
        return {"ok": False, "error": "SIMS4_MODS_DIR not detected (press 3 to re-detect)"}
    from . import bridge_builder

    return bridge_builder.build_all(
        Path(mods_dir) / "Sims4ST",
        reply_ui_mode=reply_ui_mode,
    )


def run_roleplay_daemon_tui(console, home: Path | str | None = None) -> int:
    """Interactive prompt for profile + private .env API key, then start sims4-st-daemon."""
    from rich.prompt import Prompt

    from .roleplay import hud as hud_mod
    from .roleplay.config import init_workspace, load_config, load_env_file, save_env_var
    from .roleplay.daemon import main as daemon_main

    rp_home = init_workspace(home)
    load_env_file(rp_home)
    rp_cfg = load_config(rp_home)

    profile_names = list(rp_cfg.profiles.keys())
    if "dry_run" not in profile_names:
        profile_names.append("dry_run")
    default_profile = rp_cfg.active_profile if rp_cfg.active_profile in profile_names else "dry_run"

    console.print(f"[dim]Roleplay config:[/dim] {rp_home / 'config.toml'}")
    chosen = Prompt.ask("Profile", choices=profile_names, default=default_profile)

    for key_env in _required_api_key_envs(rp_cfg, chosen):
        if not os.environ.get(key_env, "").strip():
            entered = Prompt.ask(
                f"{key_env} (saved to {rp_home / '.env'}; leave blank for dry_run)",
                password=True,
                default="",
            )
            if entered and entered.strip():
                save_env_var(key_env, entered.strip(), rp_home)
                console.print(f"[green]Saved {key_env} to {rp_home / '.env'} (0600)[/green]")
            else:
                chosen = "dry_run"
                console.print("[yellow]No API key entered; starting in dry_run mode.[/yellow]")
                break

    use_hud = Prompt.ask("Launch floating HUD chat bar?", choices=["yes", "no"], default="yes")
    argv = ["--home", str(rp_home), "--profile", chosen]
    if chosen == "dry_run":
        argv.append("--dry-run")
    try:
        if use_hud == "yes":
            console.print(f"[dim]Starting Sims 4-ST HUD + daemon (profile={chosen})…[/dim]")
            return hud_mod.main(argv)
        console.print(f"[dim]Starting Sims 4-ST daemon (profile={chosen}) — press Ctrl+C to stop.[/dim]")
        return daemon_main(argv)
    except KeyboardInterrupt:
        return 0


def _format_reindex_status(progress: dict) -> str:
    phase = str(progress.get("phase") or "working")
    if phase == "clearing":
        return "[cyan]Clearing existing catalog…[/cyan]"
    if phase == "running_extractor":
        return "[cyan]Running ts4-extract to export STBL/CASP/tuning…[/cyan]"
    if phase == "extractor_done":
        ext = progress.get("extractor_summary") or {}
        if ext:
            return (
                f"[cyan]Export done (CASP {ext.get('casp_count', 0)}, "
                f"STBL {ext.get('stbl_count', 0)}, tuning {ext.get('tuning_count', 0)})…[/cyan]"
            )
        return "[cyan]Extractor finished; starting ingestion…[/cyan]"
    if phase == "ingesting_stbl":
        return f"[cyan]Ingesting STBL strings… {progress.get('stbl_loaded', 0):,}[/cyan]"
    if phase == "ingesting_items":
        return (
            f"[cyan]Ingesting catalog items… {progress.get('jsonl_items_loaded', 0):,} "
            f"(STBL {progress.get('stbl_loaded', 0):,})[/cyan]"
        )
    if phase == "scanning_xml":
        return f"[cyan]Scanning tuning XML… {progress.get('xml_items_loaded', 0):,}[/cyan]"
    if phase in ("tuning", "python_api", "tdesc"):
        return f"[cyan]Rebuilding {phase} index…[/cyan]"
    if phase == "done":
        return f"[cyan]Finalizing… {progress.get('total_items', 0):,} total items[/cyan]"
    return f"[cyan]Reindexing ({phase})…[/cyan]"


def reindex_catalog_and_indexes(
    config: dict,
    *,
    mode: str = "catalog",
    force: bool = False,
    progress_cb: Callable[[dict], None] | None = None,
) -> dict:
    """Run catalog and/or static DB reindexing using paths from ``config``."""
    from .tuning import catalog

    valid_modes = ("catalog", "mods-only", "indexes", "all")
    if mode not in valid_modes:
        return {"ok": False, "mode": mode, "error": f"Unknown mode: {mode}"}

    paths = config.get("paths") or {}
    t0 = time.monotonic()
    result: dict = {"ok": True, "mode": mode}

    if mode in ("catalog", "mods-only", "all"):
        cat_res = catalog.build_catalog_index(
            tuning_dir=paths.get("SIMS4_EXTRACTED_TUNING_DIR"),
            mods_dir=paths.get("SIMS4_MODS_DIR"),
            game_dir=paths.get("SIMS4_GAME_DIR"),
            run_extractor=True,
            include_vanilla=(mode != "mods-only"),
            force=force,
            progress_cb=progress_cb,
        )
        result["catalog"] = cat_res
        if cat_res.get("status") != "ok":
            result["ok"] = False

    if mode in ("indexes", "all"):
        from .pyengine import astindex
        from .tdesc import tdesc as tdesc_mod
        from .tuning import indexer as tuning_indexer

        indexes_res: dict = {}
        if progress_cb is not None:
            progress_cb({"phase": "tuning"})
        indexes_res["tuning"] = tuning_indexer.build_index(force=force)
        if progress_cb is not None:
            progress_cb({"phase": "python_api"})
        indexes_res["python_api"] = astindex.build_index(force=force)
        if progress_cb is not None:
            progress_cb({"phase": "tdesc"})
        indexes_res["tdesc"] = {"classes": tdesc_mod.build_index(force=force)}
        result["indexes"] = indexes_res

    result["casp_count"] = catalog.real_casp_count()
    result["elapsed_sec"] = round(time.monotonic() - t0, 2)
    return result


def run_reindex_tui(console, config: dict) -> int:
    """Interactive TUI prompt for reindexing ``catalog_index.db`` and static DBs."""
    from rich.prompt import Prompt

    from .tuning import catalog

    cur = catalog.catalog_status()
    cur_casp = catalog.real_casp_count()
    console.print(
        f"[dim]Current catalog:[/dim] {cur.get('items', 0):,} items · "
        f"{cur_casp:,} CASP parts · {cur.get('stbl_strings', 0):,} STBL strings"
    )
    mode = Prompt.ask(
        "Mode",
        choices=["catalog", "all", "mods-only", "indexes", "cancel"],
        default="catalog",
    )
    if mode == "cancel":
        return 0
    force_ans = Prompt.ask("Force clean rebuild?", choices=["no", "yes"], default="no")
    force = force_ans == "yes"

    with console.status("[cyan]Reindexing…[/cyan]") as spin:
        res = reindex_catalog_and_indexes(
            config,
            mode=mode,
            force=force,
            progress_cb=lambda p: spin.update(_format_reindex_status(p)),
        )

    elapsed = res.get("elapsed_sec", 0.0)
    if res.get("ok"):
        console.print(f"[green]✓ Reindex complete[/green] ({mode}, {elapsed:.1f}s)")
    else:
        console.print(f"[red]✗ Reindex failed[/red] ({mode}, {elapsed:.1f}s)")

    cat_res = res.get("catalog")
    if isinstance(cat_res, dict):
        if cat_res.get("status") == "ok":
            console.print(
                f"  CASP parts: {res.get('casp_count', 0):,}  ·  "
                f"STBL: {cat_res.get('stbl_loaded', 0):,}  ·  "
                f"JSONL items: {cat_res.get('jsonl_items_loaded', 0):,}  ·  "
                f"XML items: {cat_res.get('xml_items_loaded', 0):,}  ·  "
                f"Total: {cat_res.get('total_items', 0):,}"
            )
        else:
            console.print(f"  [yellow]status:[/yellow] {cat_res.get('status')}")
            if cat_res.get("hint"):
                console.print(f"  [dim]{cat_res['hint']}[/dim]")
            if cat_res.get("stderr"):
                console.print(f"  [dim]{cat_res['stderr']}[/dim]")

    idx_res = res.get("indexes")
    if isinstance(idx_res, dict):
        t_res = idx_res.get("tuning") or {}
        p_res = idx_res.get("python_api") or {}
        d_res = idx_res.get("tdesc") or {}
        console.print(
            f"  Indexes — tuning: {t_res.get('status', 'ok')}  ·  "
            f"python_api: {p_res.get('status', 'ok')}  ·  "
            f"tdesc classes: {d_res.get('classes', 0):,}"
        )

    return 0 if res.get("ok") else 1


def tui(host: str = "0.0.0.0",
        overrides: dict[str, str | None] | None = None) -> int:
    """Interactive menu for non-technical users."""
    from rich.console import Console
    from rich.prompt import Prompt

    console = Console()
    config = _load_or_build(host, overrides)
    choices = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "d", "r", "b", "m", "i", "q"]

    while True:
        if console.is_terminal:
            console.clear()
        _tui_banner(console)
        console.print()
        _dashboard(console, config)
        console.print()
        _menu(console)
        console.print()
        choice = Prompt.ask("Choose", choices=choices, default="1")

        if choice == "q":
            return 0
        if choice == "1":
            write_config(config)
            write_env_file(config)
            console.print("[dim]Press Ctrl+C to stop.[/dim]")
            try:
                from . import server
                server.run_http()
            except KeyboardInterrupt:
                pass
        elif choice == "2":
            write_config(config)
            path = install_service(config)
            console.print(f"[green]service installed:[/green] {path}")
            console.print(f"  systemctl --user status {APP_NAME}")
            console.print(f"[yellow]tip:[/yellow] allow TCP {config['port']} "
                          "in your firewall")
        elif choice == "3":
            overrides = detect_paths()
            config["paths"] = overrides
            write_config(config)
            write_env_file(config)
            console.print("[green]re-detected.[/green]")
        elif choice == "4":
            raw = Prompt.ask("Port", default=str(config["port"]))
            try:
                port = int(raw)
                config["port"] = port
                write_config(config)
                write_env_file(config)
            except ValueError:
                console.print("[red]not a number[/red]")
        elif choice == "5":
            console.print_json(json.dumps(client_snippet(config)))
        elif choice == "6":
            console.print(f"[green]launcher:[/green] {install_launcher()}")
        elif choice == "7":
            stop_service()
            console.print("[green]service stopped.[/green]")
        elif choice == "8":
            code = extract_game_data()
            if code == 0:
                config["paths"] = detect_paths()
                write_config(config)
                write_env_file(config)
                console.print("[green]extracted; detected paths refreshed.[/green]")
                console.print("[dim]rebuild_indexes(tuning=true, tdesc=true) "
                              "in your MCP client to search them.[/dim]")
            else:
                console.print("[yellow]extractor did not finish cleanly "
                              f"(exit {code}).[/yellow]")
        elif choice == "d":
            code = decompile_game_scripts()
            if code == 0:
                config["paths"] = detect_paths()
                write_config(config)
                write_env_file(config)
                console.print("[green]scripts decompiled; paths refreshed.[/green]")
                console.print("[dim]Run rebuild_indexes(python_api=true, background=true) "
                              "in your MCP client to index them.[/dim]")
            else:
                console.print("[yellow]decompiler did not finish cleanly "
                              f"(exit {code}).[/yellow]")
        elif choice == "r":
            run_roleplay_daemon_tui(console)
        elif choice == "m":
            from .roleplay.model_selector import run_nanogpt_model_selector_tui

            run_nanogpt_model_selector_tui(console)
        elif choice == "i":
            run_reindex_tui(console, config)
        elif choice == "b":
            ui_mode = Prompt.ask("UI mode", choices=["hud", "notification", "modal"], default="hud")
            res = deploy_roleplay_mod(config, reply_ui_mode=ui_mode)
            if res.get("ok"):
                out_dir = res.get("output_dir", "")
                console.print(f"[green]Deployed Sims 4-ST mod files to:[/green] {out_dir}")
                console.print("  - Sims4ST_Bridge.ts4script")
                console.print("  - sims4_st_bridge.json")
                if res.get("removed_stale_pie_menu"):
                    console.print("  [dim]- Removed legacy Sims4ST_PieMenu.package[/dim]")
            else:
                console.print(f"[red]Deploy failed:[/red] {res.get('error', 'unknown error')}")
        elif choice == "9":
            console.print("[cyan]Updating server & TUI…[/cyan]")
            summary = update_installation(restart_service=True, update_extractor=True)
            for step in summary["steps"]:
                mark = "[green]✓[/green]" if step["ok"] else "[red]✗[/red]"
                console.print(f"  {mark} {step['name']}")
                if step.get("output"):
                    console.print(f"    [dim]{step['output']}[/dim]")
            if summary["ok"]:
                console.print("[green]Update complete.[/green]")
                if console.is_terminal:
                    Prompt.ask("Press Enter to reload TUI", default="", show_default=False)
                    os.execv(sys.executable, [sys.executable, *sys.argv])
            else:
                console.print("[yellow]Update finished with errors.[/yellow]")
        Prompt.ask("Press Enter", default="", show_default=False)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _service_active() -> bool:
    if not shutil.which("systemctl"):
        return False
    result = subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", f"{APP_NAME}.service"],
        check=False)
    return result.returncode == 0


def auto(host: str = "0.0.0.0",
         overrides: dict[str, str | None] | None = None) -> int:
    """Zero-question path: detect, configure, run in the background."""
    config = _load_or_build(host, overrides)
    write_config(config)
    write_env_file(config)
    from rich.console import Console
    _print_summary(Console(), config)

    if shutil.which("systemctl"):
        install_service(config)
        if _service_active():
            print(f"\nOK: {APP_NAME} is running in the background", flush=True)
            print(f"     systemctl --user status {APP_NAME}", flush=True)
            return 0
        print("\nsystemd user service could not start; running in the "
              "foreground instead", flush=True)
    from . import server
    server.run_http()
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{APP_NAME}-setup",
        description="Detect Sims 4 folders, configure and start the MCP "
                    "server.")
    parser.add_argument("--tui", action="store_true",
                        help="interactive menu (recommended for desktop use)")
    parser.add_argument("--auto", action="store_true",
                        help="no questions: configure and start in the "
                             "background (systemd user service)")
    parser.add_argument("--serve", action="store_true",
                        help="start the HTTP server after writing config "
                             "(default)")
    parser.add_argument("--service", action="store_true",
                        help="install + enable a systemd user service")
    parser.add_argument("--launcher", action="store_true",
                        help="install a desktop launcher for one-click start")
    parser.add_argument("--extract", action="store_true",
                        help="run ts4-extract to rebuild the tuning + TDESC "
                             "corpora before starting")
    parser.add_argument("--decompile", action="store_true",
                        help="run ts4-extract --only scripts to decompile "
                             "game Python archives")
    parser.add_argument("--status", action="store_true",
                        help="show detection + running state, then exit")
    parser.add_argument("--update", action="store_true",
                        help="git pull, uv sync, and restart background service")
    parser.add_argument("--roleplay", action="store_true",
                        help="prompt for API key if needed and start sims4-st-daemon")
    parser.add_argument("--models", action="store_true",
                        help="fetch NanoGPT / TypeSafe Jev models and configure routing tiers")
    parser.add_argument("--deploy-mod", action="store_true",
                        help="build and deploy Sims 4-ST bridge files into Mods/Sims4ST")
    parser.add_argument("--reindex", action="store_true",
                        help="rebuild catalog_index.db from vanilla + Mods CASP/STBL/tuning")
    parser.add_argument("--print-client-config", action="store_true",
                        help="print the OpenCode entry and exit")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--token", default=None,
                        help="use this bearer token instead of generating one")
    parser.add_argument("--user-dir", default=None)
    parser.add_argument("--mods-dir", default=None)
    parser.add_argument("--tuning-dir", default=None)
    parser.add_argument("--tdesc-dir", default=None)
    parser.add_argument("--scripts-dir", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    overrides = {
        "SIMS4_USER_DIR": args.user_dir,
        "SIMS4_MODS_DIR": args.mods_dir,
        "SIMS4_EXTRACTED_TUNING_DIR": args.tuning_dir,
        "SIMS4_TDESC_DIR": args.tdesc_dir,
        "SIMS4_DECOMPILED_SCRIPTS_DIR": args.scripts_dir,
    }
    if args.status:
        return status()
    if args.update:
        summary = update_installation(restart_service=True, update_extractor=True)
        for step in summary["steps"]:
            mark = "OK" if step["ok"] else "ERR"
            print(f"[{mark}] {step['name']}", flush=True)
            if step.get("output"):
                print(f"     {step['output']}", flush=True)
        return 0 if summary["ok"] else 1
    if args.deploy_mod:
        config = _load_or_build(args.host, overrides)
        res = deploy_roleplay_mod(config)
        print(json.dumps(res, indent=2), flush=True)
        return 0 if res.get("ok") else 1
    if args.reindex:
        config = _load_or_build(args.host, overrides)
        res = reindex_catalog_and_indexes(config, mode="catalog", force=False)
        print(json.dumps(res, indent=2), flush=True)
        return 0 if res.get("ok") else 1
    if args.roleplay:
        from rich.console import Console
        return run_roleplay_daemon_tui(Console())
    if args.models:
        from rich.console import Console
        from .roleplay.model_selector import run_nanogpt_model_selector_tui

        return run_nanogpt_model_selector_tui(Console())
    if args.decompile:
        code = decompile_game_scripts()
        config = _load_or_build(args.host, overrides)
        config["paths"] = detect_paths()
        write_config(config)
        write_env_file(config)
        return code
    if args.extract:
        code = extract_game_data()
        if code != 0:
            print(f"extractor exited with {code}", flush=True)
        for key, value in detect_paths().items():
            if value and not overrides.get(key):
                overrides[key] = value
    if args.tui:
        return tui(host=args.host, overrides=overrides)
    if args.auto:
        return auto(host=args.host, overrides=overrides)

    config = build_config(host=args.host, port=args.port, token=args.token,
                          overrides=overrides)
    write_config(config)
    write_env_file(config)

    if args.print_client_config:
        print(json.dumps(client_snippet(config), indent=2), flush=True)
        return 0

    from rich.console import Console
    console = Console()
    _print_summary(console, config)

    if args.service:
        console.print(f"[green]service:[/green] {install_service(config)}")
    if args.launcher:
        console.print(f"[green]launcher:[/green] {install_launcher()}")

    if args.service:
        console.print("\ninstalled; manage with:")
        console.print(f"  systemctl --user status {APP_NAME}")
        console.print(f"  journalctl --user -u {APP_NAME} -f")
        return 0

    from . import server

    console.print("\n[dim]starting server (Ctrl+C to stop)…[/dim]")
    server.run_http()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
