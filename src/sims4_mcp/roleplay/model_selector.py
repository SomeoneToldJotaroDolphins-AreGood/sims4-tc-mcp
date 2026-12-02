"""Interactive NanoGPT model selector for Sims 4-ST routing tiers."""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import (
    ProviderConfig,
    RoleplayConfig,
    RoutingProfileConfig,
    default_config,
    init_workspace,
    load_config,
    load_env_file,
    save_config,
    save_env_var,
)
from .systemone import JEV_MODELS

NANOGPT_DEFAULT_BASE_URL = "https://nano-gpt.com/api/v1"

TIER_USE_CASES: tuple[tuple[str, str, str], ...] = (
    ("router", "Router (intent)", "Fast turn-complexity & tier classifier"),
    ("action_recognizer", "Action Recognizer (tools)", "Parallel Sim action, animation & mood/state tool-caller"),
    ("cheap", "Cheap (dialogue)", "Casual banter & lightweight dialogue prose"),
    ("standard", "Standard (dialogue)", "Main roleplay dialogue & everyday scenes"),
    ("premium", "Premium (dialogue)", "Dramatic turning points, plots & rich prose"),
    ("summarizer", "Summarizer (memory)", "Rolling scene summaries & episodic memory"),
)


@dataclass(frozen=True)
class ModelOption:
    id: str
    name: str
    owned_by: str = ""
    context_length: int | None = None
    prompt_price: float | None = None
    completion_price: float | None = None
    currency: str = "USD"
    unit: str = "1M"
    tool_calling: bool = False
    reasoning: bool = False
    vision: bool = False
    available: bool = True
    provider: str = "nanogpt"


def _jev_model_options() -> list[ModelOption]:
    return [
        ModelOption(
            id=model_id,
            name=desc,
            owned_by="typesafe",
            tool_calling=True,
            available=True,
            provider="typesafe",
        )
        for model_id, desc in JEV_MODELS
    ]


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(parsed) or math.isinf(parsed):
        return None
    return parsed


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = int(float(val))
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def format_context(ctx: int | None) -> str:
    if ctx is None or ctx <= 0:
        return "-"
    if ctx >= 1_000_000:
        scaled = ctx / 1_000_000
        return f"{int(scaled)}M" if scaled.is_integer() else f"{scaled:.1f}M"
    if ctx >= 1_000:
        return f"{round(ctx / 1_000)}k"
    return str(ctx)


def _fmt_single_price(val: float | None) -> str:
    if val is None:
        return "-"
    if val == 0:
        return "$0"
    if val >= 1:
        return f"${val:.2f}".rstrip("0").rstrip(".")
    return f"${val:.4f}".rstrip("0").rstrip(".")


def format_price(prompt_p: float | None, completion_p: float | None, unit: str = "1M") -> str:
    if prompt_p is None and completion_p is None:
        return "-"
    suffix = f"/{unit}" if unit and unit != "1M" else ""
    return f"{_fmt_single_price(prompt_p)} / {_fmt_single_price(completion_p)}{suffix}"


def _default_transport(url: str, headers: dict[str, str], timeout_s: float) -> Any:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_model_entry(entry: dict[str, Any]) -> ModelOption | None:
    model_id = str(entry.get("id") or "").strip()
    if not model_id:
        return None
    if entry.get("available") is False:
        return None

    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        pricing = {}
    caps = entry.get("capabilities")
    if not isinstance(caps, dict):
        caps = {}

    return ModelOption(
        id=model_id,
        name=str(entry.get("name") or model_id),
        owned_by=str(entry.get("owned_by") or ""),
        context_length=_safe_int(entry.get("context_length")),
        prompt_price=_safe_float(pricing.get("prompt")),
        completion_price=_safe_float(pricing.get("completion")),
        currency=str(pricing.get("currency") or "USD"),
        unit=str(pricing.get("unit") or "1M"),
        tool_calling=bool(caps.get("tool_calling")),
        reasoning=bool(caps.get("reasoning")),
        vision=bool(caps.get("vision")),
        available=True,
    )


def fetch_nanogpt_models(
    api_key: str = "",
    base_url: str = NANOGPT_DEFAULT_BASE_URL,
    timeout_s: float = 20.0,
    transport: Callable[[str, dict[str, str], float], Any] | None = None,
) -> list[ModelOption]:
    """Fetch available models from NanoGPT's OpenAI-compatible models endpoint."""
    base = (base_url or NANOGPT_DEFAULT_BASE_URL).rstrip("/")
    headers = {
        "Accept": "application/json",
        "User-Agent": "sims4-tc-mcp/1.0",
    }
    cleaned_key = api_key.strip()
    if cleaned_key:
        headers["Authorization"] = f"Bearer {cleaned_key}"
        headers["x-api-key"] = cleaned_key

    fetch_fn = transport or _default_transport
    urls = (f"{base}/models?detailed=true", f"{base}/models")
    payload: Any = None
    last_exc: Exception | None = None
    for idx, url in enumerate(urls):
        try:
            payload = fetch_fn(url, headers, timeout_s)
            break
        except (urllib.error.HTTPError, urllib.error.URLError, RuntimeError, ValueError, OSError) as exc:
            last_exc = exc
            if idx == len(urls) - 1:
                raise
    if payload is None and last_exc is not None:
        raise last_exc

    raw_items: Any = payload
    if isinstance(payload, dict):
        raw_items = payload.get("data", payload.get("models", []))
    if not isinstance(raw_items, list):
        return []

    options: list[ModelOption] = []
    for item in raw_items:
        if isinstance(item, dict):
            parsed = _parse_model_entry(item)
            if parsed is not None:
                options.append(parsed)
    options.sort(key=lambda m: m.id.lower())
    return options


def filter_models(
    models: list[ModelOption],
    query: str = "",
    *,
    tool_calling_only: bool = False,
) -> list[ModelOption]:
    """Filter models by space-separated search tokens and optional tool-calling flag."""
    tokens = [tok.lower() for tok in query.strip().split() if tok.strip()]
    out: list[ModelOption] = []
    for model in models:
        if tool_calling_only and not model.tool_calling:
            continue
        if tokens:
            haystack = f"{model.id} {model.name} {model.owned_by}".lower()
            if not all(tok in haystack for tok in tokens):
                continue
        out.append(model)
    return out


def _render_assignments_table(console: Any, profile: RoutingProfileConfig) -> None:
    from rich.table import Table

    table = Table(title="NanoGPT Routing Tiers (nanogpt_balanced)", expand=False)
    table.add_column("#", justify="right", style="cyan", no_wrap=True)
    table.add_column("Use Case", style="bold")
    table.add_column("Purpose", style="dim")
    table.add_column("Provider", no_wrap=True)
    table.add_column("Model ID", style="green")

    for idx, (tier_key, label, desc) in enumerate(TIER_USE_CASES, start=1):
        tc = getattr(profile, tier_key)
        table.add_row(str(idx), label, desc, tc.provider, tc.model)

    console.print(table)


def _pick_model_from_catalog(
    console: Any,
    models: list[ModelOption],
    label: str,
    *,
    page_size: int = 15,
    allow_jev: bool = False,
) -> ModelOption | None:
    from rich.prompt import Prompt
    from rich.table import Table

    query = ""
    tool_only = False
    jev_only = False
    page = 0

    while True:
        active_pool = _jev_model_options() if jev_only else models
        filtered = filter_models(
            active_pool,
            query,
            tool_calling_only=(tool_only and not jev_only),
        )
        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        end = min(total, start + page_size)

        flags: list[str] = []
        if jev_only:
            flags.append("typesafe-jev")
        if tool_only and not jev_only:
            flags.append("tools-only")
        if query:
            flags.append(f"filter={query!r}")
        flag_note = f" [{', '.join(flags)}]" if flags else ""

        source_label = "TypeSafe Jev" if jev_only else "NanoGPT"
        table = Table(
            title=f"{source_label} Models for {label} — showing {start + 1 if total else 0}-{end} of {total} (page {page + 1}/{total_pages}){flag_note}",
            expand=False,
        )
        table.add_column("#", justify="right", style="cyan", no_wrap=True)
        table.add_column("Model ID", style="bold")
        table.add_column("Tools", justify="center", no_wrap=True)
        table.add_column("Ctx", justify="right", no_wrap=True)
        table.add_column("$/1M in/out", justify="right", no_wrap=True)

        for offset, model in enumerate(filtered[start:end], start=start + 1):
            table.add_row(
                str(offset),
                model.id,
                "yes" if model.tool_calling else "-",
                format_context(model.context_length),
                "$0.042 / $0" if model.provider == "typesafe" else format_price(
                    model.prompt_price, model.completion_price, model.unit
                ),
            )
        if not filtered:
            table.add_row("-", "No matching models", "-", "-", "-")

        console.print()
        console.print(table)
        jev_hint = " · !jev TypeSafe SystemOne" if allow_jev else ""
        console.print(
            f"[dim]Commands: # to select · search text to filter · !tools toggle{jev_hint} · !clear reset · n/p page · b back[/dim]"
        )
        raw = Prompt.ask("Model / Filter", default="", show_default=False, console=console).strip()

        if not raw:
            if page + 1 < total_pages:
                page += 1
            continue
        low = raw.lower()
        if low in ("b", "back"):
            return None
        if low == "n":
            if page + 1 < total_pages:
                page += 1
            continue
        if low == "p":
            if page > 0:
                page -= 1
            continue
        if allow_jev and low == "!jev":
            jev_only = not jev_only
            page = 0
            continue
        if low == "!tools":
            tool_only = not tool_only
            page = 0
            continue
        if low in ("!clear", "!all"):
            query = ""
            tool_only = False
            jev_only = False
            page = 0
            continue
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= total:
                return filtered[idx - 1]
            console.print(f"[red]Invalid index {idx}; choose 1-{total}.[/red]")
            continue
        query = raw
        page = 0


def _ensure_typesafe_key(console: Any, cfg: RoleplayConfig, rp_home: Path) -> None:
    from rich.prompt import Prompt

    prov = cfg.providers["typesafe"]
    key_env = prov.api_key_env or "TYPESAFE_API_KEY"
    if os.environ.get(key_env, "").strip():
        return
    entered = Prompt.ask(
        f"{key_env} (saved to {rp_home / '.env'}; Enter to skip)",
        password=True,
        default="",
        console=console,
    ).strip()
    if entered:
        save_env_var(key_env, entered, rp_home)
        console.print(f"[green]Saved {key_env} to {rp_home / '.env'} (0600)[/green]")


def run_nanogpt_model_selector_tui(
    console: Any,
    home: Path | str | None = None,
    *,
    fetcher: Callable[..., list[ModelOption]] | None = None,
) -> int:
    """Interactive NanoGPT + TypeSafe Jev fetcher & per-tier model selector."""
    from rich.prompt import Prompt

    rp_home = init_workspace(home)
    load_env_file(rp_home)
    cfg = load_config(rp_home)

    if "nanogpt" not in cfg.providers:
        cfg.providers["nanogpt"] = ProviderConfig(
            base_url=NANOGPT_DEFAULT_BASE_URL,
            api_key_env="NANOGPT_API_KEY",
        )
    if "typesafe" not in cfg.providers:
        cfg.providers["typesafe"] = ProviderConfig(
            base_url="https://api.typesafe.ai/v1",
            api_key_env="TYPESAFE_API_KEY",
            protocol="systemone",
        )
    prov = cfg.providers["nanogpt"]

    if "nanogpt_balanced" not in cfg.profiles:
        defaults = default_config()
        cfg.profiles["nanogpt_balanced"] = defaults.profiles.get(
            "nanogpt_balanced",
            RoutingProfileConfig(),
        )
    profile = cfg.profiles["nanogpt_balanced"]

    key_env = prov.api_key_env or "NANOGPT_API_KEY"
    api_key = os.environ.get(key_env, "").strip()
    if not api_key:
        entered = Prompt.ask(
            f"{key_env} (optional for public list; saved to {rp_home / '.env'}, Enter to skip)",
            password=True,
            default="",
            console=console,
        ).strip()
        if entered:
            save_env_var(key_env, entered, rp_home)
            api_key = entered
            console.print(f"[green]Saved {key_env} to {rp_home / '.env'} (0600)[/green]")

    console.print(f"[dim]Fetching models from {prov.base_url}…[/dim]")
    fetch_fn = fetcher or fetch_nanogpt_models
    try:
        models = fetch_fn(api_key=api_key, base_url=prov.base_url)
    except Exception as exc:
        console.print(f"[red]Failed to fetch NanoGPT models:[/red] {exc}")
        return 1

    if not models:
        console.print("[yellow]No available NanoGPT models returned.[/yellow]")
        return 1

    console.print(f"[green]Loaded {len(models)} NanoGPT models.[/green]")

    valid_choices = [str(i) for i in range(1, len(TIER_USE_CASES) + 1)] + ["j", "a", "s", "q"]
    while True:
        console.print()
        _render_assignments_table(console, profile)
        console.print(
            "[dim][1-6] select tier model · [j] use TypeSafe Jev for Router+Actions · [a] apply one NanoGPT model to all · [s] save · [q] cancel[/dim]"
        )
        action = Prompt.ask("Action", choices=valid_choices, default="s", console=console)

        if action == "q":
            return 0

        if action == "j":
            jev_choices = [m[0] for m in JEV_MODELS]
            jev_model = Prompt.ask(
                "TypeSafe Jev model",
                choices=jev_choices,
                default=jev_choices[0],
                console=console,
            )
            for tier_key in ("router", "action_recognizer"):
                tier_cfg = getattr(profile, tier_key)
                tier_cfg.provider = "typesafe"
                tier_cfg.model = jev_model
                tier_cfg.temperature = 0.0
            _ensure_typesafe_key(console, cfg, rp_home)
            console.print(
                f"[green]Assigned {jev_model} (TypeSafe System One) to Router & Action Recognizer.[/green]"
            )
            continue

        if action == "s":
            if any(
                getattr(profile, tier_key).provider == "typesafe"
                for tier_key, _label, _desc in TIER_USE_CASES
            ):
                _ensure_typesafe_key(console, cfg, rp_home)
            make_active = Prompt.ask(
                "Set nanogpt_balanced as active profile?",
                choices=["yes", "no"],
                default="yes",
                console=console,
            )
            if make_active == "yes":
                cfg.active_profile = "nanogpt_balanced"
            saved_path = save_config(cfg, rp_home)
            console.print(
                f"[green]Saved models to[/green] {saved_path} "
                f"[dim](active_profile={cfg.active_profile})[/dim]"
            )
            return 0

        if action == "a":
            chosen = _pick_model_from_catalog(console, models, "all 6 tiers")
            if chosen is not None:
                for tier_key, _label, _desc in TIER_USE_CASES:
                    tier_cfg = getattr(profile, tier_key)
                    tier_cfg.provider = chosen.provider
                    tier_cfg.model = chosen.id
                console.print(f"[green]Assigned {chosen.id} to all tiers.[/green]")
            continue

        tier_key, label, _desc = TIER_USE_CASES[int(action) - 1]
        is_decision_tier = tier_key in ("router", "action_recognizer")
        if is_decision_tier:
            console.print(
                "[dim]Tip: type !jev to pick TypeSafe Jev (System One), or !tools for tool-calling LLMs.[/dim]"
            )
        chosen = _pick_model_from_catalog(console, models, label, allow_jev=is_decision_tier)
        if chosen is not None:
            tier_cfg = getattr(profile, tier_key)
            tier_cfg.provider = chosen.provider
            tier_cfg.model = chosen.id
            console.print(f"[green]{label} -> {chosen.provider}/{chosen.id}[/green]")
