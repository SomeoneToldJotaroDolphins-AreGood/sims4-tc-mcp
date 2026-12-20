"""SillyTavern Lorebook / Worldbook scanner with keyword, selective & token-budget control."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .config import resolve_home


class WorldbookEntry(BaseModel):
    uid: str | int = 0
    keys: list[str] = Field(default_factory=list)
    secondary_keys: list[str] = Field(default_factory=list)
    comment: str = ""
    content: str = ""
    constant: bool = False
    selective: bool = False
    order: int = 100
    enabled: bool = True
    case_sensitive: bool = False


class Worldbook(BaseModel):
    book_id: str
    name: str
    entries: list[WorldbookEntry] = Field(default_factory=list)


def _normalize_entries(raw_entries: Any) -> list[WorldbookEntry]:
    items = list(raw_entries.values()) if isinstance(raw_entries, dict) else list(raw_entries or [])
    out: list[WorldbookEntry] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        raw_keys = item.get("key") if "key" in item else item.get("keys", [])
        raw_sec = item.get("keysecondary") if "keysecondary" in item else item.get("secondary_keys", [])
        if isinstance(raw_keys, str):
            keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
        else:
            keys = [str(k) for k in (raw_keys or []) if k]
        if isinstance(raw_sec, str):
            sec = [k.strip() for k in raw_sec.split(",") if k.strip()]
        else:
            sec = [str(k) for k in (raw_sec or []) if k]
        enabled_raw = item.get("enabled")
        enabled = (not bool(item.get("disable", False))) if enabled_raw is None else bool(enabled_raw)
        uid_raw = item.get("uid")
        uid_val: str | int = idx if uid_raw is None else uid_raw
        order_raw = item.get("order")
        if order_raw is None:
            order_raw = item.get("insertion_order")
        try:
            order_val = 100 if order_raw is None else int(order_raw)
        except (TypeError, ValueError):
            order_val = 100
        out.append(
            WorldbookEntry(
                uid=uid_val,
                keys=keys,
                secondary_keys=sec,
                comment=str(item.get("comment") or ""),
                content=str(item.get("content") or ""),
                constant=bool(item.get("constant", False)),
                selective=bool(item.get("selective", False)),
                order=order_val,
                enabled=enabled,
                case_sensitive=bool(item.get("case_sensitive", False)),
            )
        )
    return out


def parse_worldbook_dict(raw: dict[str, Any], book_id: str = "embedded") -> Worldbook:
    return Worldbook(
        book_id=book_id,
        name=str(raw.get("name") or book_id),
        entries=_normalize_entries(raw.get("entries")),
    )


def load_worldbook(path: Path) -> Worldbook:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return parse_worldbook_dict(raw, book_id=path.stem)


def load_worldbooks(book_ids: list[str], home: Path | str | None = None) -> list[Worldbook]:
    root = resolve_home(home) / "worldbooks"
    books: list[Worldbook] = []
    for bid in book_ids:
        path = root / f"{bid}.json"
        if path.is_file():
            books.append(load_worldbook(path))
    return books


def list_worldbooks(home: Path | str | None = None) -> list[Worldbook]:
    root = resolve_home(home) / "worldbooks"
    if not root.is_dir():
        return []
    out: list[Worldbook] = []
    for p in sorted(root.glob("*.json")):
        if not p.is_file():
            continue
        try:
            out.append(load_worldbook(p))
        except (ValueError, KeyError, OSError, json.JSONDecodeError):
            continue
    return out


def _key_matches(key: str, haystack: str, case_sensitive: bool) -> bool:
    if len(key) >= 2 and key.startswith("/") and key.endswith("/"):
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            return re.search(key[1:-1], haystack, flags) is not None
        except re.error:
            return False
    if case_sensitive:
        return key in haystack
    return key.lower() in haystack.lower()


def scan_worldbooks(
    worldbooks: list[Worldbook],
    search_text: str,
    scene_tags: list[str] | None = None,
    token_budget: int = 600,
) -> list[WorldbookEntry]:
    """Select active Lorebook entries matched by text or live scene tags within token budget."""
    haystack = "\n".join([search_text] + list(scene_tags or []))
    candidates: list[WorldbookEntry] = []

    for book in worldbooks:
        for entry in book.entries:
            if not entry.enabled or not entry.content.strip():
                continue
            if entry.constant:
                candidates.append(entry)
                continue
            if not entry.keys:
                continue
            primary_hit = any(_key_matches(k, haystack, entry.case_sensitive) for k in entry.keys)
            if not primary_hit:
                continue
            if entry.selective and entry.secondary_keys:
                sec_hit = any(_key_matches(k, haystack, entry.case_sensitive) for k in entry.secondary_keys)
                if not sec_hit:
                    continue
            candidates.append(entry)

    # Constant entries first, then ascending order
    candidates.sort(key=lambda e: (0 if e.constant else 1, e.order))

    selected: list[WorldbookEntry] = []
    used_tokens = 0
    seen_contents: set[str] = set()
    for entry in candidates:
        if entry.content in seen_contents:
            continue
        est = max(1, len(entry.content) // 4)
        if selected and used_tokens + est > token_budget:
            continue
        seen_contents.add(entry.content)
        selected.append(entry)
        used_tokens += est
    return selected
