"""Thin LLM client: Anthropic (official SDK) or any OpenAI-compatible API.

Every call returns an `LLMResult` that says who actually wrote the text
(provider, model, time taken, tokens), so the page can show it.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass

import anthropic
import httpx

from app.config import Settings

# Models that accept the server-side refusal fallback (`fallbacks: "default"`).
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(RuntimeError):
    """An AI call failed. The message is written for a person to read."""


@dataclass
class LLMResult:
    text: str
    provider: str  # "anthropic" | "openai" | "mock"
    model: str
    seconds: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None

    def meta(self) -> dict:
        d = asdict(self)
        d.pop("text")
        return d


def status(settings: Settings) -> dict:
    """What the app will use, without calling anything. Shown as the badge."""
    provider = settings.provider()
    if provider == "mock":
        return {
            "provider": "mock",
            "model": "",
            "state": "practice",
            "label": "Practice mode: not using AI",
            "hint": "MOCK_LLM is on in fun/.env, so results are filled from your master resume without AI. "
            "Remove that line (or set MOCK_LLM=0) and restart to use Claude.",
        }
    if provider == "anthropic":
        return {
            "provider": "anthropic",
            "model": settings.anthropic_model,
            "state": "ready",
            "label": f"Connected to Claude ({settings.anthropic_model})",
            "hint": "Your Anthropic key is set. Press Test connection to check it works.",
        }
    if provider == "openai":
        return {
            "provider": "openai",
            "model": settings.openai_model,
            "state": "ready",
            "label": f"Using OpenAI-compatible API ({settings.openai_model})",
            "hint": "This is not Claude. To use Claude, put ANTHROPIC_API_KEY in fun/.env "
            "(or set AI_PROVIDER=anthropic) and restart.",
        }
    return {
        "provider": None,
        "model": "",
        "state": "missing",
        "label": "No API key",
        "hint": "Add ANTHROPIC_API_KEY=... to fun/.env, then restart the app.",
    }


async def complete(settings: Settings, system: str, user: str, max_tokens: int = 16000) -> LLMResult:
    provider = settings.provider()
    started = time.monotonic()
    if provider == "anthropic":
        result = await _anthropic(settings, system, user, max_tokens)
    elif provider == "openai":
        result = await _openai_compatible(settings, system, user)
    else:
        raise LLMError("No API key set. Add ANTHROPIC_API_KEY=... to fun/.env and restart the app.")
    result.seconds = round(time.monotonic() - started, 1)
    return result


async def test_connection(settings: Settings) -> LLMResult:
    """A tiny real call to prove the key, model and credits all work."""
    return await complete(
        settings,
        "You are a connection check. Reply with exactly: OK",
        "Connection check. Reply with OK.",
        max_tokens=2000,
    )


async def _anthropic(settings: Settings, system: str, user: str, max_tokens: int) -> LLMResult:
    model = settings.anthropic_model
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=600.0)
    kwargs: dict = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }
    if settings.anthropic_effort and _supports_effort(model):
        kwargs["output_config"] = {"effort": settings.anthropic_effort}
    try:
        if model in _FALLBACK_MODELS:
            # If a safety check declines the request, the API retries on a
            # fallback model inside the same call; `message.model` says which ran.
            async with client.beta.messages.stream(
                betas=[_FALLBACK_BETA], fallbacks="default", **kwargs
            ) as stream:
                message = await stream.get_final_message()
        else:
            async with client.messages.stream(**kwargs) as stream:
                message = await stream.get_final_message()
    except anthropic.AuthenticationError as exc:
        raise LLMError(
            "Claude rejected the API key (bad or revoked key). Check ANTHROPIC_API_KEY in fun/.env, then restart."
        ) from exc
    except anthropic.PermissionDeniedError as exc:
        raise LLMError(f"This API key isn't allowed to use {model}. ({_api_message(exc)})") from exc
    except anthropic.NotFoundError as exc:
        raise LLMError(
            f"Claude doesn't know the model name '{model}'. Fix ANTHROPIC_MODEL in fun/.env "
            "(for example claude-opus-5-5 or claude-sonnet-5-5), or delete that line to use the default."
        ) from exc
    except anthropic.RateLimitError as exc:
        raise LLMError("Claude says too many requests right now. Wait a minute and try again.") from exc
    except anthropic.BadRequestError as exc:
        msg = _api_message(exc)
        if "credit" in msg.lower() or "billing" in msg.lower():
            raise LLMError(
                "Your Anthropic account is out of credits. Add credits at console.anthropic.com "
                "(Billing), then try again."
            ) from exc
        raise LLMError(f"Claude couldn't run this request: {msg}") from exc
    except anthropic.APIStatusError as exc:
        msg = _api_message(exc)
        if "credit" in msg.lower() or "billing" in msg.lower() or exc.status_code == 402:
            raise LLMError(
                "Your Anthropic account is out of credits. Add credits at console.anthropic.com "
                "(Billing), then try again."
            ) from exc
        raise LLMError(f"Claude had a problem ({exc.status_code}): {msg}. Try again in a minute.") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError("Couldn't reach Claude. Check your internet connection and try again.") from exc

    if message.stop_reason == "refusal":
        raise LLMError("Claude declined this request. Try rewording the job description.")
    # Opus/Sonnet 5.x replies can start with a thinking block, so pick only text blocks.
    text = "".join(b.text for b in message.content if getattr(b, "type", "") == "text").strip()
    if not text:
        raise LLMError("Claude answered but sent no text. Try again.")
    if message.stop_reason == "max_tokens":
        raise LLMError("Claude's answer was cut off (too long). Try again, or shorten your sources.")
    usage = message.usage
    return LLMResult(
        text=text,
        provider="anthropic",
        model=message.model or model,
        input_tokens=getattr(usage, "input_tokens", None),
        output_tokens=getattr(usage, "output_tokens", None),
    )


def _supports_effort(model: str) -> bool:
    # Effort exists on Claude 4.6 and later (all of the 5.x family).
    return model.startswith(("claude-fable", "claude-mythos", "claude-opus-5", "claude-sonnet-5", "claude-haiku-5",
                             "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6"))


def _api_message(exc: anthropic.APIStatusError) -> str:
    body = exc.body
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    return str(exc.message)[:300]


async def _openai_compatible(settings: Settings, system: str, user: str) -> LLMResult:
    url = settings.openai_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.openai_api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": settings.openai_model,
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=240.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LLMError(f"Couldn't reach {settings.openai_base_url}: {exc}") from exc
    if resp.status_code == 401:
        raise LLMError("The OpenAI-compatible API rejected the key (OPENAI_API_KEY).")
    if resp.status_code >= 400:
        raise LLMError(f"OpenAI-compatible API error {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    try:
        text = data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise LLMError(f"Unexpected OpenAI response shape: {str(data)[:300]}") from exc
    usage = data.get("usage") or {}
    return LLMResult(
        text=text,
        provider="openai",
        model=data.get("model") or settings.openai_model,
        input_tokens=usage.get("prompt_tokens"),
        output_tokens=usage.get("completion_tokens"),
    )
