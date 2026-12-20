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


REASONING_MIN_MAX_TOKENS = 2048
REASONING_RETRY_CAP_TOKENS = 4096
REASONING_MIN_TIMEOUT_S = 60.0

_REASONING_MODEL_TOKENS = (
    ":thinking",
    "-thinking",
    "/thinking",
    "deepseek-r1",
    "deepseek-reasoner",
    "qwq",
    "mimo-v2",
)
_OPENAI_REASONING_RE = re.compile(r"(^|/)o[134](-|$)")
_CLOSED_THINK_RE = re.compile(r"<(think|thought)>(.*?)</\1>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_RE = re.compile(r"<(think|thought)>(.*)$", re.DOTALL | re.IGNORECASE)


def is_reasoning_model_id(model_id: str) -> bool:
    """Heuristically identify reasoning/thinking model IDs."""
    low = (model_id or "").lower()
    return any(tok in low for tok in _REASONING_MODEL_TOKENS) or bool(_OPENAI_REASONING_RE.search(low))


def _coerce_text_and_thinking(raw: Any) -> tuple[str, str]:
    if raw is None:
        return "", ""
    if isinstance(raw, str):
        return raw, ""
    if isinstance(raw, list):
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        for block in raw:
            if isinstance(block, str):
                text_parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get("type") or "").lower()
                if btype in ("thinking", "reasoning", "thought"):
                    val = block.get("thinking") or block.get("reasoning") or block.get("text") or ""
                    if val:
                        thinking_parts.append(str(val))
                else:
                    val = block.get("text") or block.get("content") or ""
                    if val:
                        text_parts.append(str(val))
        return "".join(text_parts), "\n".join(thinking_parts)
    return str(raw), ""


def _strip_inline_thinking(text: str) -> tuple[str, str]:
    extracted: list[str] = []

    def _collect_closed(match: re.Match[str]) -> str:
        inner = match.group(2).strip()
        if inner:
            extracted.append(inner)
        return ""

    cleaned = _CLOSED_THINK_RE.sub(_collect_closed, text)

    unclosed = _UNCLOSED_THINK_RE.search(cleaned)
    if unclosed:
        inner = unclosed.group(2).strip()
        if inner:
            extracted.append(inner)
        cleaned = cleaned[: unclosed.start()]

    return cleaned.strip(), "\n".join(extracted).strip()


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMResponse(BaseModel):
    content: str = ""
    reasoning: str = ""
    finish_reason: str = ""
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
        self._reasoning_models: set[tuple[str, str]] = set()
        self._minimal_param_models: set[tuple[str, str]] = set()
        self._no_response_format_models: set[tuple[str, str]] = set()

    def _parse_response(self, raw: dict[str, Any], tier: TierModelConfig) -> LLMResponse:
        choices = raw.get("choices") or []
        if not choices:
            raise RuntimeError(f"Empty choices in LLM response: {raw}")
        first = choices[0]
        finish_reason = str(first.get("finish_reason") or "")
        msg = first.get("message") or {}

        raw_text, block_thinking = _coerce_text_and_thinking(msg.get("content"))
        cleaned_content, inline_thinking = _strip_inline_thinking(raw_text)

        explicit_raw = msg.get("reasoning") or msg.get("reasoning_content") or msg.get("thought")
        explicit_text, explicit_block = _coerce_text_and_thinking(explicit_raw)

        reasoning_parts = [
            part.strip()
            for part in (explicit_text, explicit_block, block_thinking, inline_thinking)
            if part and part.strip()
        ]
        reasoning = "\n".join(reasoning_parts)

        parsed_calls: list[ToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (json.JSONDecodeError, TypeError, ValueError):
                args = {}
            if not isinstance(args, dict):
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
            content=cleaned_content,
            reasoning=reasoning,
            finish_reason=finish_reason,
            tool_calls=parsed_calls,
            model=str(raw.get("model") or tier.model),
            provider=tier.provider,
            usage=usage,
        )

    async def chat(
        self,
        provider: ProviderConfig,
        tier: TierModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        base_url = provider.base_url.rstrip("/")
        url = f"{base_url}/chat/completions"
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

        model_key = (base_url, tier.model)
        effective_max_tokens = tier.max_tokens
        effective_timeout = tier.timeout_s
        if tier.max_tokens >= 64 and (
            model_key in self._reasoning_models or is_reasoning_model_id(tier.model)
        ):
            effective_max_tokens = max(tier.max_tokens, REASONING_MIN_MAX_TOKENS)
            effective_timeout = max(tier.timeout_s, REASONING_MIN_TIMEOUT_S)

        payload: dict[str, Any] = {
            "model": tier.model,
            "messages": messages,
            "temperature": tier.temperature,
            "max_tokens": effective_max_tokens,
        }
        if model_key not in self._minimal_param_models:
            top_p = getattr(tier, "top_p", None)
            if top_p is not None and "claude" not in tier.model.lower():
                payload["top_p"] = top_p
            presence_penalty = getattr(tier, "presence_penalty", None)
            if presence_penalty is not None:
                payload["presence_penalty"] = presence_penalty
            frequency_penalty = getattr(tier, "frequency_penalty", None)
            if frequency_penalty is not None:
                payload["frequency_penalty"] = frequency_penalty
            reasoning_effort = getattr(tier, "reasoning_effort", "").strip()
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if response_format and model_key not in self._no_response_format_models:
            payload["response_format"] = response_format

        optional_keys = [
            k for k in ("top_p", "presence_penalty", "frequency_penalty", "reasoning_effort", "response_format")
            if k in payload
        ]
        try:
            raw = await asyncio.to_thread(self._transport, url, headers, payload, effective_timeout)
        except RuntimeError as exc:
            if "HTTP 400" in str(exc) and optional_keys:
                self._minimal_param_models.add(model_key)
                if "response_format" in optional_keys:
                    self._no_response_format_models.add(model_key)
                for key in optional_keys:
                    payload.pop(key, None)
                raw = await asyncio.to_thread(self._transport, url, headers, payload, effective_timeout)
            else:
                raise
        resp = self._parse_response(raw, tier)
        if resp.reasoning.strip():
            self._reasoning_models.add(model_key)

        if (
            not resp.content.strip()
            and not resp.tool_calls
            and tier.max_tokens >= 64
            and (bool(resp.reasoning.strip()) or resp.finish_reason == "length")
        ):
            self._reasoning_models.add(model_key)
            retry_max_tokens = min(
                max(effective_max_tokens * 4, REASONING_MIN_MAX_TOKENS),
                REASONING_RETRY_CAP_TOKENS,
            )
            if retry_max_tokens > effective_max_tokens:
                retry_payload = {**payload, "max_tokens": retry_max_tokens}
                retry_timeout = max(effective_timeout, REASONING_MIN_TIMEOUT_S)
                raw2 = await asyncio.to_thread(
                    self._transport, url, headers, retry_payload, retry_timeout
                )
                resp2 = self._parse_response(raw2, tier)
                if resp2.reasoning.strip():
                    self._reasoning_models.add(model_key)
                resp2.usage = {
                    "prompt_tokens": int(resp.usage.get("prompt_tokens", 0))
                    + int(resp2.usage.get("prompt_tokens", 0)),
                    "completion_tokens": int(resp.usage.get("completion_tokens", 0))
                    + int(resp2.usage.get("completion_tokens", 0)),
                }
                return resp2

        return resp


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
