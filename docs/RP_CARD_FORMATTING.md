# Sims 4-ST Roleplay Character Card Formatting Guide

This guide summarizes our research on SillyTavern V2 character card formatting for
token efficiency, voice fidelity, and seamless integration with **Sims 4-ST**'s
live scene engine and dynamic CAS appearance macros.

## Format Comparison

| Format | Style | Token Efficiency | Voice Fidelity | Verdict for Sims 4-ST |
| --- | --- | --- | --- | --- |
| **W++** | Pseudo-code (`[trait = kind, +cheerful]`) | Poor (punctuation bloat) | Low (robotic) | **Legacy — always convert out** |
| **PList** | Compact key-value header (`[Name; Home: ...; Look: ...]`) | **Highest** | Low alone | **Use for hard facts & dynamic macros** |
| **Ali:Chat** | Mini dialogue/interview exchanges (`<START>`) | Medium | **Highest** | **Use for voice, quirks & rhythm** |
| **JED** | Tight justified prose (motives & conflicts) | Good | High (large LLMs) | **Use for core psychology & backstory** |
| **Sims 4-ST Hybrid (`plist_alichat`)** | PList header + JED core + Ali:Chat examples | **High** | **Highest** | **Recommended default** |

## Available Adaptation Modes

- `plist_alichat` *(default)*: Compact PList identity/world/live-look header + tight JED backstory + Ali:Chat `<START>` voice examples.
- `jed_prose`: Natural prose description optimized for large frontier models (Claude, DeepSeek, Gemini, GPT-4o).
- `compact_plist`: Ultra-dense token-saving PList for small context windows or fast local models.

## Dynamic Live Macros

Always replace hardcoded static outfits in card `description` and `first_mes` with
dynamic macros so in-game outfit switches and AI restyles stay synchronized:

| Macro | Resolves To |
| --- | --- |
| `{{char_appearance}}` / `{{appearance}}` | Full live appearance summary (hair, eyes, outfit, style note) |
| `{{char_outfit}}` / `{{outfit}}` | Current worn outfit phrase (falls back to sidecar `appearance_tags`) |
| `{{user_appearance}}` / `{{user_outfit}}` | Player Sim's live appearance / outfit |
| `{{location}}` | Current lot name |
| `{{world}}` | Current Sims 4 world/neighborhood name (or card's `home_world`) |
| `{{time}}` | Current in-game time period and clock (`Afternoon (14:20)`) |
| `{{weather}}` | Current weather condition |
| `{{mood}}` / `{{user_mood}}` | Current live Sim mood |
| `{{relationship}}` | Live friendship & romance stage |

## Hybrid `plist_alichat` Template

```text
description:
[Jane Doe; Identity: young adult female; Home: Crawdad Quarter, Willow Creek; Usual spot: Magnolia Blossom Park; Traits: Cheerful, Romantic, Bookworm; Current look: {{char_appearance}}]
Warm, perceptive regular at the riverside cafe who notices quiet details others rush past. Dislikes small talk that hides real feelings; opens up through dry humor and attentive presence.

personality:
Cheerful, witty, quietly romantic, deeply attentive to small gestures.

scenario:
Jane Doe and {{user}} cross paths at Magnolia Blossom Park, Willow Creek.

mes_example:
<START>
{{user}}: "Rough day?"
{{char}}: *slides a spare chair back with her foot* "Depends — are we complaining, or are we pretending we've got it all together?"

post_history_instructions:
Stay 100% in character as {{char}}. Never write dialogue, thoughts, or actions for {{user}}. Treat [Current Scene] and {{char}}'s live outfit ({{char_outfit}}) as physical reality.
```

## Non-Destructive Workflow & Sidecar Extraction

1. Original unadapted cards (`.json` or `.png`, plus any existing `.sims4.toml`/`.sims4.json`) are backed up once under `~/.config/sims4-st/characters/.originals/`.
2. Extracted visual details (`appearance_tags`) and personality traits (`trait_hints`) plus Sims 4 location anchors (`home_world`, `home_neighborhood`, `home_lot`, `adapted_format`) are saved to the card's sidecar so AI CAS generation builds the exact intended look while keeping live roleplay dynamic.
3. For PNG cards, existing `chara` and `ccv3` `tEXt` chunks are replaced with a fresh CRC32-verified V2 `chara` chunk so stale unadapted `ccv3` data never shadows the adapted card.
4. User-pinned sidecar fields (`sim_id`, `look_file`, `cas_parts`, `outfits`, `facial_sliders`, `tray_preset`, `skin_tone`, `physique`, `allowed_adapters`) are always preserved.
