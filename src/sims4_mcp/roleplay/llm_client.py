"""Provider-agnostic OpenAI-compatible async LLM client + offline DryRun client."""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

from pydantic import BaseModel, Field

from .config import ProviderConfig, TierModelConfig


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMResponse(BaseModel):
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    model: str = ""
    provider: str = ""
    usage: dict[str, int] = Field(default_factory=dict)


class LLMClient(Protocol):
    async def chat(
        self,
        provider: ProviderConfig,
        tier: TierModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse: ...


def _default_http_transport(url: str, headers: dict[str, str], body: dict, timeout_s: float) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"LLM HTTP {exc.code} from {url}: {err_body[:400]}") from exc


class OpenAICompatClient:
    """Async OpenAI-compatible client (OpenRouter, NanoGPT, Ollama, OpenAI, vLLM)."""

    def __init__(
        self,
        transport: Callable[[str, dict[str, str], dict, float], dict] | None = None,
    ) -> None:
        self._transport = transport or _default_http_transport

    async def chat(
        self,
        provider: ProviderConfig,
        tier: TierModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        url = f"{provider.base_url.rstrip('/')}/chat/completions"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            **provider.default_headers,
        }
        if provider.api_key_env:
            api_key = os.environ.get(provider.api_key_env, "").strip()
            if not api_key:
                raise RuntimeError(
                    f"Missing API key environment variable {provider.api_key_env!r} "
                    f"for provider {tier.provider!r}"
                )
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "model": tier.model,
            "messages": messages,
            "temperature": tier.temperature,
            "max_tokens": tier.max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if response_format:
            payload["response_format"] = response_format

        raw = await asyncio.to_thread(self._transport, url, headers, payload, tier.timeout_s)
        choices = raw.get("choices") or []
        if not choices:
            raise RuntimeError(f"Empty choices in LLM response: {raw}")
        msg = choices[0].get("message") or {}
        content = msg.get("content") or ""
        parsed_calls: list[ToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                args = {}
            parsed_calls.append(
                ToolCall(
                    id=str(tc.get("id") or f"call_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=args,
                )
            )
        usage_raw = raw.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
            "completion_tokens": int(usage_raw.get("completion_tokens") or 0),
        }
        return LLMResponse(
            content=content,
            tool_calls=parsed_calls,
            model=str(raw.get("model") or tier.model),
            provider=tier.provider,
            usage=usage,
        )


_ACTION_CUE_RE = re.compile(r"\*([^*]+)\*")


class DryRunLLMClient:
    """Zero-cost deterministic mock LLM for testing the full router & tool loop offline."""

    async def chat(
        self,
        provider: ProviderConfig,
        tier: TierModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        # 1. Summarizer call
        if any("Summarize the recent roleplay" in str(m.get("content", "")) for m in messages):
            return LLMResponse(
                content="Alex and Jane shared conversation and warm gestures in Willow Creek.",
                model="dry-run-summarizer",
                provider="dry_run",
                usage={"prompt_tokens": 40, "completion_tokens": 18},
            )

        # 2. Router classification call
        if response_format and response_format.get("type") == "json_object":
            last_user = next(
                (str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"),
                "",
            )
            cues = _ACTION_CUE_RE.findall(last_user)
            lower = last_user.lower()
            interaction_type = "casual_banter"
            recommended_tier = "cheap"
            needs_mutation = False
            mod_hint = None

            if any(w in lower for w in ("love", "kiss", "confess", "marry", "heart")):
                interaction_type = "emotional_milestone"
                recommended_tier = "premium"
                needs_mutation = True
            elif any(w in lower for w in ("spawn", "create sim", "makeover", "cas")):
                interaction_type = "cas_request"
                recommended_tier = "standard"
            elif any(w in lower for w in ("wicked", "arousal", "ww ")):
                interaction_type = "mod_event"
                recommended_tier = "standard"
                mod_hint = "wickedwhims"
            elif cues:
                interaction_type = "physical_scene"
                recommended_tier = "standard"

            extracted_cues = []
            for cue in cues:
                cl = cue.lower()
                req_obj = None
                if "water" in cl:
                    req_obj = "water"
                elif "coffee" in cl:
                    req_obj = "coffee"
                elif "bed" in cl:
                    req_obj = "bed"
                elif "sofa" in cl or "couch" in cl:
                    req_obj = "sofa"
                elif "chair" in cl:
                    req_obj = "chair"
                elif "sit" in cl:
                    req_obj = "sofa"
                extracted_cues.append({"actor": "persona", "intent": cue.strip(), "requires_object": req_obj})

            decision = {
                "interaction_type": interaction_type,
                "recommended_tier": recommended_tier,
                "needs_catalog_lookup": bool(extracted_cues or needs_mutation),
                "action_cues": extracted_cues,
                "needs_state_mutation": needs_mutation,
                "mod_adapter_hint": mod_hint,
                "reasoning": f"dry-run classified {interaction_type}",
            }
            return LLMResponse(
                content=json.dumps(decision),
                model="dry-run-router",
                provider="dry_run",
                usage={"prompt_tokens": 60, "completion_tokens": 45},
            )

        # 3. Dialogue writer call (no tools provided)
        if not tools:
            return self._final_reply(messages, tier)

        # 4. Action recognizer tool loop: finish cleanly once tool results arrive
        if messages and messages[-1].get("role") == "tool":
            return LLMResponse(
                content="OK",
                model="dry-run-action-recognizer",
                provider="dry_run",
                usage={"prompt_tokens": 50, "completion_tokens": 5},
            )

        # Otherwise extract pre-resolved IDs & Sim IDs from prompt context and emit tool calls
        system_and_context = "\n".join(str(m.get("content", "")) for m in messages)
        last_user = next(
            (str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"),
            "",
        )
        persona_id = self._extract_int(system_and_context, r"Persona Sim ID:\s*(\d+)", 1001)
        target_id = self._extract_int(system_and_context, r"Character Sim ID:\s*(\d+)", 2001)

        actions: list[dict[str, Any]] = []
        cues = _ACTION_CUE_RE.findall(last_user)
        lower_cues = " ".join(cues).lower() + " " + last_user.lower()

        if "water" in lower_cues or "drink" in lower_cues:
            actions.append({
                "sim_id": persona_id,
                "affordance_id": 13328,
                "target_object_tag": "water",
                "fallback_gesture": "mixer_social_Smile",
                "fallback_affordance_id": 25824,
            })
        if "coffee" in lower_cues:
            actions.append({
                "sim_id": persona_id,
                "affordance_id": 13319,
                "target_object_tag": "coffee",
                "fallback_gesture": "mixer_social_Smile",
                "fallback_affordance_id": 25824,
            })
        if "bed" in lower_cues and any(w in lower_cues for w in ("sit", "sat", "perch")):
            actions.append({
                "sim_id": persona_id,
                "affordance_id": 288609,
                "target_object_tag": "bed",
                "intent": "sit",
            })
        elif "bed" in lower_cues and any(w in lower_cues for w in ("nap", "sleep", "lie", "rest")):
            actions.append({
                "sim_id": persona_id,
                "affordance_id": 13091,
                "target_object_tag": "bed",
                "intent": "nap",
            })
        elif any(w in lower_cues for w in ("sit", "sofa", "couch", "chair")):
            sit_tag = "chair" if "chair" in lower_cues else "sofa"
            actions.append({
                "sim_id": persona_id,
                "affordance_id": 31564,
                "target_object_tag": sit_tag,
                "intent": "sit",
            })
        if "smile" in lower_cues:
            actions.append({
                "sim_id": persona_id,
                "affordance_id": 25824,
                "target_sim_id": target_id,
                "fallback_gesture": "sim_Chat",
            })
        if "flirt" in lower_cues or "love" in lower_cues:
            actions.append({
                "sim_id": target_id,
                "affordance_id": 25667,
                "target_sim_id": persona_id,
                "fallback_gesture": "mixer_social_Smile",
            })
        else:
            actions.append({
                "sim_id": target_id,
                "affordance_id": 25824,
                "target_sim_id": persona_id,
                "fallback_gesture": "sim_Chat",
            })

        tool_calls = [
            ToolCall(
                id="dry_actions_1",
                name="execute_sim_actions",
                arguments={"actions": actions},
            )
        ]

        if any(w in lower_cues for w in ("love", "flirt", "hug")):
            tool_calls.append(
                ToolCall(
                    id="dry_mutate_1",
                    name="mutate_game_state",
                    arguments={
                        "sim_id": target_id,
                        "target_sim_id": persona_id,
                        "relationship_deltas": {"friendship": 4, "romance": 8},
                        "add_buffs": [12488],
                    },
                )
            )
        else:
            tool_calls.append(
                ToolCall(
                    id="dry_mutate_1",
                    name="mutate_game_state",
                    arguments={
                        "sim_id": target_id,
                        "target_sim_id": persona_id,
                        "relationship_deltas": {"friendship": 2},
                        "add_buffs": [12490],
                    },
                )
            )

        return LLMResponse(
            content="",
            tool_calls=tool_calls,
            model="dry-run-action-recognizer",
            provider="dry_run",
            usage={"prompt_tokens": 120, "completion_tokens": 55},
        )

    def _final_reply(self, messages: list[dict[str, Any]], tier: TierModelConfig) -> LLMResponse:
        last_user = next(
            (str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"),
            "",
        )
        lower = last_user.lower()
        if "love" in lower:
            reply = "*her breath catches slightly as a warm flush rises to her cheeks* \"You have no idea how long I've wanted to hear you say that.\""
        elif "water" in lower or "drink" in lower:
            reply = "*smiles warmly as she watches you take a sip* \"Doing much better now that you're here. Rough day, or just catching up?\""
        else:
            reply = "*tilts her head with an easy smile* \"I'm glad you stopped by. What's on your mind?\""
        return LLMResponse(
            content=reply,
            model=f"dry-run-{tier.model}",
            provider="dry_run",
            usage={"prompt_tokens": 150, "completion_tokens": 35},
        )

    @staticmethod
    def _extract_int(text: str, pattern: str, default: int) -> int:
        m = re.search(pattern, text)
        return int(m.group(1)) if m else default
