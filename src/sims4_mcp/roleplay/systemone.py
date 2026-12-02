"""TypeSafe AI System One ("Jev") client for calibrated decisions, routing, and choice selection."""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

from pydantic import BaseModel, Field

from .config import ProviderConfig, TierModelConfig

JEV_MODELS: tuple[tuple[str, str], ...] = (
    ("jev-latest", "TypeSafe Jev (latest System One decision model)"),
    ("jev-preview", "TypeSafe Jev (preview System One decision model)"),
    ("jev-1.14.0", "TypeSafe Jev 1.14.0 (pinned)"),
    ("jev-1.13.0", "TypeSafe Jev 1.13.0 (pinned)"),
)


class SystemOneAnswer(BaseModel):
    type: str = ""
    choice: str | None = None
    noul: float | None = None
    score: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None


class SystemOneResponse(BaseModel):
    model: str = ""
    provider: str = ""
    answers: dict[str, SystemOneAnswer] = Field(default_factory=dict)
    usage: dict[str, int] = Field(default_factory=dict)


def _default_systemone_transport(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout_s: float,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"SystemOne HTTP {exc.code} from {url}: {err_body[:400]}") from exc


def _parse_answer(qtype: str, item: Any) -> SystemOneAnswer:
    if isinstance(item, SystemOneAnswer):
        return item
    if not isinstance(item, dict):
        return SystemOneAnswer(type=qtype)
    probs_raw = item.get("probabilities") or {}
    probs = {str(k): float(v) for k, v in probs_raw.items()} if isinstance(probs_raw, dict) else {}
    return SystemOneAnswer(
        type=str(item.get("type") or qtype),
        choice=str(item["choice"]) if item.get("choice") is not None else None,
        noul=float(item["noul"]) if item.get("noul") is not None else None,
        score=float(item["score"]) if item.get("score") is not None else None,
        probabilities=probs,
        confidence=float(item["confidence"]) if item.get("confidence") is not None else None,
    )


class SystemOneClient:
    """Async client for TypeSafe AI ``POST /v1/systemone`` (Jev) endpoints."""

    def __init__(
        self,
        transport: Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]] | None = None,
    ) -> None:
        self._transport = transport or _default_systemone_transport

    async def decide(
        self,
        *,
        provider: ProviderConfig,
        tier: TierModelConfig,
        state: Any,
        questions: dict[str, dict[str, Any]],
    ) -> SystemOneResponse:
        base = provider.base_url.rstrip("/")
        url = base if base.endswith(("/systemone", "/decisions")) else f"{base}/systemone"

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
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
            "state": state,
            "questions": questions,
        }
        raw = await asyncio.to_thread(self._transport, url, headers, payload, tier.timeout_s)
        if not isinstance(raw, dict):
            raise RuntimeError(f"Unexpected SystemOne response payload type: {type(raw).__name__}")

        answers: dict[str, SystemOneAnswer] = {}
        raw_answers = raw.get("answers")
        if isinstance(raw_answers, dict):
            for qname, item in raw_answers.items():
                answers[str(qname)] = _parse_answer("", item)

        for key, qtype in (("choices", "choice"), ("nouls", "noul"), ("scores", "score")):
            bucket = raw.get(key)
            if isinstance(bucket, dict):
                for qname, item in bucket.items():
                    answers.setdefault(str(qname), _parse_answer(qtype, item))

        usage_raw = raw.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or usage_raw.get("input_tokens") or 0),
            "completion_tokens": int(usage_raw.get("completion_tokens") or usage_raw.get("output_tokens") or 0),
        }
        return SystemOneResponse(
            model=str(raw.get("model") or tier.model),
            provider=tier.provider,
            answers=answers,
            usage=usage,
        )
