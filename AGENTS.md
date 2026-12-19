# AGENTS.md — Sims 4-ST & `sims4-tc-mcp`

## Architecture Overview
This workspace (`/home/baris/Sims4Modding`) and companion extractor (`/home/baris/Projects/ts4-extract`) implement **Sims 4-ST**, a 3-layer all-in-game AI roleplay visualizer & agentic bridge for *The Sims 4*:

1. **Layer 1 (`sims4_mcp/tuning/`, `sims4_mcp/dbpf/`, `sims4_mcp/server.py`, `ts4-extract`):**
   Static Tuning/TDESC/STBL/CASP/Mods indexers + MCP server (`sims4-tc-mcp`) exposing 24+ tools over stdio / streamable-http.
2. **Layer 2 (`sims4_mcp/roleplay/`):**
   Headless SillyTavern + Marinara-style multi-model router, V2 Character Card (JSON/PNG) & Persona loader, Lorebook/Worldbook scanner, rolling memory, and `sims4-st-daemon`.
3. **Layer 3 (`sims4_mcp/bridge_mod/sims4_st/` + `sims4_mcp/bridge_builder.py`):**
   In-game embedded Python 3.7 `.ts4script` bridge (`Sims4ST_Bridge.ts4script`) + retail companion `.package` (`Sims4ST_PieMenu.package`), plus the Phase 1 CLI mock (`sims4-st-mock`).

---

## MCP Server Ownership & Game-PC Sync Workflow
- **Remote / Game-PC Execution:** The live `sims4-tc-mcp` MCP server runs on the user's game PC where it has direct access to the Steam/Proton Sims 4 user folder, `Mods/`, and extracted tuning/TDESC corpora.
- **Permission to Extend:** Agents are authorized and encouraged to extend, optimize, and add diagnostic, indexing, or build tools directly in `sims4-tc-mcp` and `ts4-extract` whenever needed.
- **Always Commit & Push:** After verifying tests pass, always commit your changes and `git push` them to `origin` before concluding so the game PC can immediately `git pull` them.
- **Mandatory Handoff Rule:** Whenever you modify MCP server tools, indexers, or `ts4-extract`, you **must explicitly tell the user** in your response when to:
  1. Run `git pull` (and `uv sync` if `pyproject.toml` or dependencies changed) on the game PC.
  2. Restart the `sims4-tc-mcp` service/server so the updated MCP tools and schemas take effect.
  3. Trigger index refreshes (e.g. `rebuild_indexes(..., background=True)` or `rebuild_catalog_index(..., background=True)`).
- Keep all MCP long-running index builds non-blocking (support `background=True`) so HTTP/MCP clients do not time out when scanning full vanilla corpora.

---

## Hard Technical Constraints
- **Embedded Python 3.7.0 (`src/sims4_mcp/bridge_mod/sims4_st/`):**
  - Strictly Python 3.7.0 syntax and stdlib only (`socket`, `threading`, `queue`, `json`, `time`, `os`, `traceback`, `collections`).
  - **No** external pip packages, **no** `from __future__ import annotations`, **no** PEP 585 (`list[int]`), **no** PEP 604 (`X | Y`), **no** walrus `:=`, **no** 3.8+ `typing` symbols (`Literal`, `TypedDict`, `Protocol`, `Final`, `Annotated`, `Self`) or 3.9+ stdlib (`str.removeprefix`, `asyncio.to_thread`, `zoneinfo`, `tomllib`).
  - Every file under `bridge_mod/sims4_st/` must pass `sims4_mcp.pyengine.gatekeeper.check_source()` with zero issues.
  - Guard all game-runtime auto-initialization so importing `sims4_st` inside host Python 3.12 `pytest` never fails or leaks background threads.
- **Main-Thread Marshaling:**
  - Never call Sims 4 simulation or UI APIs (`services`, `SimInfo`, `UiDialog*`, `alarms`, `Zone`) from background socket threads.
  - Background socket threads communicate exclusively via `queue.Queue`; a throttled `Zone.update` hook drains inbound RPCs on the main simulation thread.
- **Retail Binary Codecs:**
  - Any `.package` built for the real game `Mods/` folder must use retail DBPF 2.1 index v7.3 + retail STBL v5 in `sims4_mcp/dbpf/retail.py`.
  - Preserve `sims4_mcp/dbpf/package.py` and `sims4_mcp/stbl/stbl.py` intact for backward compatibility with existing tests.
