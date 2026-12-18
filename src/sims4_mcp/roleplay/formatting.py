"""Pure-stdlib formatting helpers shared by the model selector and GTK4 HUD."""

from __future__ import annotations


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
