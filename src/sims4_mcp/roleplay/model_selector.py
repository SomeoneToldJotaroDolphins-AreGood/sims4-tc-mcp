"""Interactive NanoGPT model selector for Sims 4-ST routing tiers."""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .config import (
    ProviderConfig,
    RoleplayConfig,
    RoutingProfileConfig,
    TierModelConfig,
    default_config,
    init_workspace,
    load_config,
    load_env_file,
    save_config,
    save_env_var,
)
from .llm_client import (
    REASONING_MIN_MAX_TOKENS,
    REASONING_MIN_TIMEOUT_S,
    is_reasoning_model_id,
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


def _fallback_decision_options() -> list[ModelOption]:
    return [
        ModelOption(
            id=model_id,
            name=desc,
            owned_by="nanogpt",
            tool_calling=True,
            available=True,
            provider="nanogpt_decisions",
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
    norm_unit = unit.strip() if unit else ""
    suffix = "" if norm_unit in ("", "1M", "per_million_tokens") else f"/{norm_unit}"
    return f"{_fmt_single_price(prompt_p)} / {_fmt_single_price(completion_p)}{suffix}"


def _default_transport(url: str, headers: dict[str, str], timeout_s: float) -> Any:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_model_entry(
    entry: dict[str, Any],
    *,
    provider: str = "nanogpt",
    is_decision: bool = False,
) -> ModelOption | None:
    model_id = str(entry.get("id") or "").strip()
    if not model_id:
        return None
    if entry.get("available") is False:
        return None
    dec_meta = entry.get("decision_input")
    if isinstance(dec_meta, dict) and dec_meta.get("available") is False:
        return None

    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
        pricing = {}
    caps = entry.get("capabilities")
    if not isinstance(caps, dict):
        caps = {}
    supported_raw = entry.get("supported_parameters")
    supported = (
        {str(p).strip().lower() for p in supported_raw if p is not None}
        if isinstance(supported_raw, list)
        else set()
    )

    prompt_price = _safe_float(pricing.get("prompt"))
    completion_price = _safe_float(pricing.get("completion"))
    raw_unit = pricing.get("unit")
    unit = str(raw_unit).strip() if raw_unit else "1M"
    if provider == "openrouter" and not raw_unit:
        if prompt_price is not None and 0 < prompt_price < 0.01:
            prompt_price = prompt_price * 1_000_000
        if completion_price is not None and 0 < completion_price < 0.01:
            completion_price = completion_price * 1_000_000
        unit = "1M"

    tool_calling = (
        True
        if is_decision
        else bool(caps.get("tool_calling") or ("tools" in supported))
    )
    reasoning = bool(
        caps.get("reasoning")
        or ("reasoning" in supported)
        or ("include_reasoning" in supported)
    )

    return ModelOption(
        id=model_id,
        name=str(entry.get("name") or model_id),
        owned_by=str(entry.get("owned_by") or ""),
        context_length=_safe_int(entry.get("context_length")),
        prompt_price=prompt_price,
        completion_price=completion_price,
        currency=str(pricing.get("currency") or "USD"),
        unit=unit,
        tool_calling=tool_calling,
        reasoning=reasoning,
        vision=bool(caps.get("vision")),
        available=True,
        provider=provider,
    )


def _fetch_catalog_urls(
    urls: tuple[str, ...],
    *,
    api_key: str,
    timeout_s: float,
    transport: Callable[[str, dict[str, str], float], Any] | None,
    provider: str,
    is_decision: bool,
) -> list[ModelOption]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "sims4-tc-mcp/1.0",
    }
    cleaned_key = api_key.strip()
    if cleaned_key:
        headers["Authorization"] = f"Bearer {cleaned_key}"
        headers["x-api-key"] = cleaned_key

    fetch_fn = transport or _default_transport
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
            parsed = _parse_model_entry(item, provider=provider, is_decision=is_decision)
            if parsed is not None:
                options.append(parsed)
    options.sort(key=lambda m: m.id.lower())
    return options


def fetch_nanogpt_models(
    api_key: str = "",
    base_url: str = NANOGPT_DEFAULT_BASE_URL,
    timeout_s: float = 20.0,
    transport: Callable[[str, dict[str, str], float], Any] | None = None,
) -> list[ModelOption]:
    """Fetch available chat/tool models from NanoGPT's OpenAI-compatible models endpoint."""
    base = (base_url or NANOGPT_DEFAULT_BASE_URL).rstrip("/")
    return _fetch_catalog_urls(
        (f"{base}/models?detailed=true", f"{base}/models"),
        api_key=api_key,
        timeout_s=timeout_s,
        transport=transport,
        provider="nanogpt",
        is_decision=False,
    )


def fetch_nanogpt_decision_models(
    api_key: str = "",
    base_url: str = NANOGPT_DEFAULT_BASE_URL,
    timeout_s: float = 20.0,
    transport: Callable[[str, dict[str, str], float], Any] | None = None,
) -> list[ModelOption]:
    """Fetch available Decision models from NanoGPT's ``/api/v1/decision-models`` catalog."""
    base = (base_url or NANOGPT_DEFAULT_BASE_URL).rstrip("/")
    if base.endswith("/decisions"):
        base = base[: -len("/decisions")]
    return _fetch_catalog_urls(
        (f"{base}/decision-models", f"{base}/models?detailed=true&output_modalities=decisions"),
        api_key=api_key,
        timeout_s=timeout_s,
        transport=transport,
        provider="nanogpt_decisions",
        is_decision=True,
    )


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
    decision_models: list[ModelOption] | None = None,
    start_in_decisions: bool = False,
) -> ModelOption | None:
    from rich.prompt import Prompt
    from rich.table import Table

    query = ""
    tool_only = False
    decisions_pool = decision_models if decision_models is not None else []
    decisions_only = bool(start_in_decisions and decisions_pool)
    page = 0

    while True:
        active_pool = decisions_pool if decisions_only else models
        filtered = filter_models(
            active_pool,
            query,
            tool_calling_only=(tool_only and not decisions_only),
        )
        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        start = page * page_size
        end = min(total, start + page_size)

        flags: list[str] = []
        if decisions_only:
            flags.append("nanogpt-decisions")
        if tool_only and not decisions_only:
            flags.append("tools-only")
        if query:
            flags.append(f"filter={query!r}")
        flag_note = f" [{', '.join(flags)}]" if flags else ""

        source_label = "NanoGPT Decisions" if decisions_only else "NanoGPT"
        table = Table(
            title=f"{source_label} Models for {label} — showing {start + 1 if total else 0}-{end} of {total} (page {page + 1}/{total_pages}){flag_note}",
            expand=False,
        )
        table.add_column("#", justify="right", style="cyan", no_wrap=True)
        table.add_column("Model ID", style="bold")
        table.add_column("Tools", justify="center", no_wrap=True)
        table.add_column("Think", justify="center", no_wrap=True)
        table.add_column("Ctx", justify="right", no_wrap=True)
        table.add_column("$/1M in/out", justify="right", no_wrap=True)

        for offset, model in enumerate(filtered[start:end], start=start + 1):
            table.add_row(
                str(offset),
                model.id,
                "yes" if model.tool_calling else "-",
                "yes" if (model.reasoning or is_reasoning_model_id(model.id)) else "-",
                format_context(model.context_length),
                format_price(model.prompt_price, model.completion_price, model.unit),
            )
        if not filtered:
            table.add_row("-", "No matching models", "-", "-", "-", "-")

        console.print()
        console.print(table)
        dec_hint = " · !decisions/!jev toggle" if decisions_pool and not start_in_decisions else ""
        console.print(
            f"[dim]Commands: # to select · search text to filter · !tools toggle{dec_hint} · !clear reset · n/p page · b back[/dim]"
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
        if decisions_pool and not start_in_decisions and low in ("!jev", "!decisions"):
            decisions_only = not decisions_only
            page = 0
            continue
        if low == "!tools":
            tool_only = not tool_only
            page = 0
            continue
        if low in ("!clear", "!all"):
            query = ""
            tool_only = False
            if not start_in_decisions:
                decisions_only = False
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


def fetch_provider_models(
    provider_name: str,
    provider_cfg: ProviderConfig,
    *,
    api_key: str = "",
    timeout_s: float = 15.0,
    transport: Callable[[str, dict[str, str], float], Any] | None = None,
) -> list[ModelOption]:
    """Fetch available models for any configured provider using its protocol."""
    if provider_name == "dry_run":
        return [
            ModelOption(
                id="dry-run-local",
                name="Dry Run (Offline Mock)",
                tool_calling=True,
                provider="dry_run",
            )
        ]

    if provider_cfg.protocol == "decisions" or provider_name == "nanogpt_decisions":
        try:
            options = fetch_nanogpt_decision_models(
                api_key=api_key,
                base_url=provider_cfg.base_url,
                timeout_s=timeout_s,
                transport=transport,
            )
        except Exception:
            options = []
        if not options:
            options = _fallback_decision_options()
        return [replace(opt, provider=provider_name) for opt in options]

    if provider_cfg.protocol == "systemone":
        return [
            ModelOption(
                id=model_id,
                name=desc,
                owned_by="typesafe",
                tool_calling=True,
                provider=provider_name,
            )
            for model_id, desc in JEV_MODELS
        ]

    if provider_name == "nanogpt" or "nano-gpt.com" in (provider_cfg.base_url or ""):
        options = fetch_nanogpt_models(
            api_key=api_key,
            base_url=provider_cfg.base_url,
            timeout_s=timeout_s,
            transport=transport,
        )
        if provider_name != "nanogpt":
            return [replace(opt, provider=provider_name) for opt in options]
        return options

    base = (provider_cfg.base_url or "").rstrip("/")
    return _fetch_catalog_urls(
        (f"{base}/models",),
        api_key=api_key,
        timeout_s=timeout_s,
        transport=transport,
        provider=provider_name,
        is_decision=False,
    )


def apply_model_to_tier(
    tier_cfg: TierModelConfig,
    *,
    provider: str,
    model: str,
    tier_key: str,
    reasoning: bool = False,
    protocol: str = "openai",
) -> None:
    """Assign provider/model to a tier while applying protocol and reasoning floors."""
    tier_cfg.provider = provider
    tier_cfg.model = model
    if protocol in ("decisions", "systemone"):
        tier_cfg.temperature = 0.0
        tier_cfg.max_tokens = 1
        tier_cfg.timeout_s = min(max(tier_cfg.timeout_s, 10.0), 20.0)
        return
    if (reasoning or is_reasoning_model_id(model)) and tier_key != "router":
        min_tokens = {"standard": 2400, "premium": 3072}.get(tier_key, REASONING_MIN_MAX_TOKENS)
        min_timeout = {"standard": 75.0, "premium": 90.0}.get(tier_key, REASONING_MIN_TIMEOUT_S)
        tier_cfg.max_tokens = max(tier_cfg.max_tokens, min_tokens)
        tier_cfg.timeout_s = max(tier_cfg.timeout_s, min_timeout)
        if not tier_cfg.reasoning_effort:
            tier_cfg.reasoning_effort = "medium" if tier_key == "premium" else "low"


def _apply_chosen_model(tier_cfg: TierModelConfig, chosen: ModelOption, tier_key: str) -> None:
    protocol = "decisions" if chosen.provider == "nanogpt_decisions" else "openai"
    apply_model_to_tier(
        tier_cfg,
        provider=chosen.provider,
        model=chosen.id,
        tier_key=tier_key,
        reasoning=chosen.reasoning,
        protocol=protocol,
    )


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
    decision_fetcher: Callable[..., list[ModelOption]] | None = None,
) -> int:
    """Interactive NanoGPT chat + Decision model fetcher & per-tier selector."""
    from rich.prompt import Prompt

    rp_home = init_workspace(home)
    load_env_file(rp_home)
    cfg = load_config(rp_home)

    if "nanogpt" not in cfg.providers:
        cfg.providers["nanogpt"] = ProviderConfig(
            base_url=NANOGPT_DEFAULT_BASE_URL,
            api_key_env="NANOGPT_API_KEY",
        )
    prov = cfg.providers["nanogpt"]
    if "nanogpt_decisions" not in cfg.providers:
        cfg.providers["nanogpt_decisions"] = ProviderConfig(
            base_url=f"{prov.base_url.rstrip('/')}/decisions",
            api_key_env=prov.api_key_env or "NANOGPT_API_KEY",
            protocol="decisions",
        )
    if "typesafe" not in cfg.providers:
        cfg.providers["typesafe"] = ProviderConfig(
            base_url="https://api.typesafe.ai/v1",
            api_key_env="TYPESAFE_API_KEY",
            protocol="systemone",
        )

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

    dec_fetch_fn = decision_fetcher or fetch_nanogpt_decision_models
    try:
        decision_models = dec_fetch_fn(api_key=api_key, base_url=prov.base_url) or _fallback_decision_options()
    except Exception:
        decision_models = _fallback_decision_options()

    console.print(
        f"[green]Loaded {len(models)} NanoGPT models (+ {len(decision_models)} decision models).[/green]"
    )

    valid_choices = [str(i) for i in range(1, len(TIER_USE_CASES) + 1)] + ["j", "a", "s", "q"]
    while True:
        console.print()
        _render_assignments_table(console, profile)
        console.print(
            "[dim][1-6] select tier model · [j] pick NanoGPT Decision model (Jev/PPLX/Mercury) for Router+Actions · [a] apply one to all · [s] save · [q] cancel[/dim]"
        )
        action = Prompt.ask("Action", choices=valid_choices, default="s", console=console)

        if action == "q":
            return 0

        if action == "j":
            chosen_dec = _pick_model_from_catalog(
                console,
                decision_models,
                "Router + Action Recognizer (NanoGPT Decisions)",
                decision_models=decision_models,
                start_in_decisions=True,
            )
            if chosen_dec is not None:
                for tier_key in ("router", "action_recognizer"):
                    tier_cfg = getattr(profile, tier_key)
                    tier_cfg.provider = chosen_dec.provider
                    tier_cfg.model = chosen_dec.id
                    tier_cfg.temperature = 0.0
                console.print(
                    f"[green]Assigned {chosen_dec.id} ({chosen_dec.provider}) to Router & Action Recognizer.[/green]"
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
                    _apply_chosen_model(tier_cfg, chosen, tier_key)
                console.print(f"[green]Assigned {chosen.id} to all tiers.[/green]")
            continue

        tier_key, label, _desc = TIER_USE_CASES[int(action) - 1]
        is_decision_tier = tier_key in ("router", "action_recognizer")
        if is_decision_tier:
            console.print(
                "[dim]Tip: type !jev or !decisions to browse NanoGPT Decision models (Jev, Mercury, PPLX), or !tools for tool-calling LLMs.[/dim]"
            )
        chosen = _pick_model_from_catalog(
            console,
            models,
            label,
            decision_models=decision_models if is_decision_tier else None,
        )
        if chosen is not None:
            tier_cfg = getattr(profile, tier_key)
            _apply_chosen_model(tier_cfg, chosen, tier_key)
            console.print(f"[green]{label} -> {chosen.provider}/{chosen.id}[/green]")
