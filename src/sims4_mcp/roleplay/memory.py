"""Marinara-style narrative memory, scene beat tracking, and director presets."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field

from .config import resolve_home


class DirectorPreset(BaseModel):
    name: str = "Marinara Director"
    system_preamble: str = (
        "You are directing and embodying a character inside The Sims 4 in real time."
    )
    pacing_rules: str = (
        "Keep dialogue concise, vivid, and grounded in the room; physical Sim animations and state updates are handled in parallel."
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
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0


class TurnRecord(BaseModel):
    role: str
    speaker: str
    content: str
    actions: list[dict] = Field(default_factory=list)
    mutations: list[dict] = Field(default_factory=list)
    router_tier: str = ""


def load_director_preset(preset_id: str, home: Path | str | None = None) -> DirectorPreset:
    path = resolve_home(home) / "presets" / f"{preset_id}.toml"
    if not path.is_file():
        return DirectorPreset()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return DirectorPreset.model_validate(data)


def format_director_block(preset: DirectorPreset, reply_ui_mode: str = "notification") -> str:
    if reply_ui_mode == "hud":
        length_hint = "Target 2-4 vivid sentences suitable for the floating chat HUD."
    elif reply_ui_mode == "notification":
        length_hint = "Target 1-3 crisp sentences (under ~380 chars) so the in-game notification toast reads cleanly."
    else:
        length_hint = "Target 2-5 rich sentences suitable for the focused in-game reading dialog."
    return (
        f"[{preset.name}]\n"
        f"{preset.system_preamble.strip()}\n\n"
        f"Pacing & Choreography:\n{preset.pacing_rules.strip()}\n"
        f"- {length_hint}"
    )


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
        if not self.history_path.is_file():
            return []
        lines = [ln for ln in self.history_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return [TurnRecord.model_validate(json.loads(ln)) for ln in lines[-limit:]]

    def clear(self) -> None:
        if self.history_path.exists():
            self.history_path.unlink()
        if self.memory_path.exists():
            self.memory_path.unlink()
