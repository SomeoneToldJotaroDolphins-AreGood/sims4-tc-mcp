"""Marinara-style narrative memory, scene beat tracking, and director presets."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .config import resolve_home


class DirectorPreset(BaseModel):
    name: str = "Marinara Director"
    system_preamble: str = (
        "You are embodying {{char}} authentically inside a live The Sims 4 scene with {{user}}.\n"
        "Write strictly from {{char}}'s perspective; NEVER write dialogue, thoughts, or actions for {{user}}.\n"
        "Treat [Current Scene] (location, time, weather, moods, postures, and relationship stage) as physical reality: "
        "react to whether {{char}} and {{user}} just met or know each other, whether someone looks stressed, tired, or flirty, "
        "and what is actually in the room.\n"
        "Always treat each Sim's Current Live Look and [Current Scene] as ground truth — if their live outfit differs from their static bio, describe what they are actually wearing now.\n"
        "Prioritize distinct voice, subtext, wit, body language, and emotional continuity over generic small talk or therapy-speak.\n"
        "Animations and game state run automatically in parallel — stay 100% in character and never output OOC notes, JSON, tool calls, or game IDs."
    )
    pacing_rules: str = (
        '- Blend crisp spoken dialogue in "quotes" with brief *physical beats* that feel natural and grounded.\n'
        '- Avoid repetitive AI clichés ("smiles softly", "chuckles warmly", "a mix of...", "shivers down her spine"), '
        "never echo {{user}}'s last sentence back verbatim, and don't force a question at the end of every turn.\n"
        "- Match emotional escalation to actual friendship/romance and current mood; let quiet moments breathe and raise the stakes only when earned.\n"
        "- React naturally to {{user}}'s *actions* and interruptions without hijacking their turn."
    )


class SceneMemory(BaseModel):
    session_id: str
    rolling_summary: str = ""
    pinned_facts: list[str] = Field(default_factory=list)
    active_scene_goal: str = ""
    emotional_tone: str = "warm"
    beat_count: int = 0
    turns_since_summary: int = 0
    last_actions: list[str] = Field(default_factory=list)
    appearance_cache: dict[str, dict[str, str]] = Field(default_factory=dict)
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0


class TurnRecord(BaseModel):
    role: str
    speaker: str
    content: str
    actions: list[dict] = Field(default_factory=list)
    mutations: list[dict] = Field(default_factory=list)
    router_tier: str = ""
    model_used: str = ""
    action_model: str = ""
    action_error: str = ""
    action_status: str = ""
    router_summary: dict[str, Any] = Field(default_factory=dict)


def load_director_preset(preset_id: str, home: Path | str | None = None) -> DirectorPreset:
    path = resolve_home(home) / "presets" / f"{preset_id}.toml"
    if not path.is_file():
        return DirectorPreset()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return DirectorPreset.model_validate(data)


def format_director_block(
    preset: DirectorPreset,
    reply_ui_mode: str = "notification",
    *,
    char_name: str = "",
    user_name: str = "",
    extra_macros: dict[str, str] | None = None,
) -> str:
    if reply_ui_mode == "hud":
        length_hint = "Target 1-2 crisp paragraphs (2-4 vivid sentences) suitable for the floating chat HUD."
    elif reply_ui_mode == "notification":
        length_hint = "Target 1-3 crisp sentences (under ~380 chars) so the in-game notification toast reads cleanly."
    else:
        length_hint = "Target 2-5 rich sentences suitable for the focused in-game reading dialog."
    block = (
        f"[{preset.name}]\n"
        f"{preset.system_preamble.strip()}\n\n"
        f"Pacing & Choreography:\n{preset.pacing_rules.strip()}\n"
        f"- {length_hint}"
    )
    if char_name:
        block = re.sub(r"\{\{char\}\}", lambda _m: char_name, block, flags=re.IGNORECASE)
    if user_name:
        block = re.sub(r"\{\{user\}\}", lambda _m: user_name, block, flags=re.IGNORECASE)
    if extra_macros:
        for key, val in extra_macros.items():
            if not key:
                continue
            block = re.sub(r"\{\{" + re.escape(key) + r"\}\}", lambda _m, v=str(val): v, block, flags=re.IGNORECASE)
    return block


class SessionStore:
    """File-backed session history (.jsonl) + Marinara state (memory.json)."""

    def __init__(self, session_id: str, home: Path | str | None = None) -> None:
        self.session_id = session_id
        self.dir = resolve_home(home) / "sessions" / session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.memory_path = self.dir / "memory.json"
        self.history_path = self.dir / "history.jsonl"

    def load_memory(self) -> SceneMemory:
        if not self.memory_path.is_file():
            return SceneMemory(session_id=self.session_id)
        return SceneMemory.model_validate(
            json.loads(self.memory_path.read_text(encoding="utf-8"))
        )

    def save_memory(self, mem: SceneMemory) -> None:
        self.memory_path.write_text(
            mem.model_dump_json(indent=2), encoding="utf-8"
        )

    def append_turn(self, turn: TurnRecord) -> None:
        with self.history_path.open("a", encoding="utf-8") as fh:
            fh.write(turn.model_dump_json() + "\n")

    def recent_turns(self, limit: int = 14) -> list[TurnRecord]:
        if limit <= 0 or not self.history_path.is_file():
            return []
        lines = [ln for ln in self.history_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return [TurnRecord.model_validate(json.loads(ln)) for ln in lines[-limit:]]

    def clear(self) -> None:
        if self.history_path.exists():
            self.history_path.unlink()
        if self.memory_path.exists():
            self.memory_path.unlink()
