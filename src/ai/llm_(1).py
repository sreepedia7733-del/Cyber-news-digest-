"""LLM provider chain: Gemini -> OpenAI -> OpenRouter -> Groq.

Public API remains generate() and generate_json() for compatibility with Cyber Digest.
API keys are read only from environment variables; never place keys in YAML or source.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any

import requests

from ..utils import env, log, settings
from . import usage_tracker

_last_call = 0.0
USAGE = {"gemini": 0, "openai": 0, "openrouter": 0, "groq": 0}


class _Retryable(RuntimeError):
    def __init__(self, msg: str, wait: float = 0):
        super().__init__(msg)
        self.wait = wait


def _throttle(interval: float) -> None:
    global _last_call
    wait = max(0.0, float(interval) - (time.time() - _last_call))
    if wait:
        time.sleep(wait)
    _last_call = time.time()


def _usage_from_openai(data: dict) -> dict:
    u = data.get("usage") or {}
    return {
        "input_tokens": u.get("prompt_tokens", u.get("input_tokens", 0)),
        "output_tokens": u.get("completion_tokens", u.get("output_tokens", 0)),
        "total_tokens": u.get("total_tokens", 0),
    }


def _usage_from_gemini(data: dict) -> dict:
    u = data.get("usageMetadata") or {}
    return {
        "input_tokens": u.get("promptTokenCount", 0),
        "output_tokens": u.get("candidatesTokenCount", 0),
        "total_tokens": u.get("totalTokenCount", 0),
    }


def _post(url: str, headers: dict, body: dict) -> dict:
    try:
        r = requests.post(url, headers=headers, json=body, timeout=75)
    except requests.RequestException as ex:
        raise _Retryable(f"network/timeout error: {type(ex).__name__}") from ex
    if r.status_code == 429 or r.status_code in (500, 502, 503, 504):
        try:
            wait = float(r.headers.get("retry-after", 0))
        except (TypeError, ValueError):
            wait = 0
        raise _Retryable(f"HTTP {r.status_code}: {r.text[:250]}", wait)
    if not r.ok:
        # Do not retry invalid keys, unsupported models, or malformed requests.
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:350]}")
    try:
        return r.json()
    except ValueError as ex:
        raise RuntimeError("Provider returned a non-JSON response") from ex


def _gemini(prompt, system, json_mode, temperature, model):
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    data = _post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        {"x-goog-api-key": env("GEMINI_API_KEY"), "Content-Type": "application/json"},
        body,
    )
    try:
        text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    except (KeyError, IndexError, TypeError) as ex:
        raise RuntimeError("Gemini response did not contain generated text") from ex
    return text, _usage_from_gemini(data)


def _openai_compatible(provider, api_key, base_url, model, prompt, system,
                       json_mode, temperature, extra_headers=None):
    messages = ([{"role": "system", "content": system}] if system else [])
    messages.append({"role": "user", "content": prompt})
    body = {"model": model, "messages": messages, "temperature": temperature}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    headers.update(extra_headers or {})
    data = _post(base_url.rstrip("/") + "/chat/completions", headers, body)
    try:
        text = data["choices"][0]["message"]["content"]
        if isinstance(text, list):
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
    except (KeyError, IndexError, TypeError) as ex:
        raise RuntimeError(f"{provider} response did not contain generated text") from ex
    return str(text), _usage_from_openai(data)


def _call_provider(provider, cfg, prompt, system, json_mode, temperature):
    if provider == "gemini":
        model = cfg["model"]
        return model, _gemini(prompt, system, json_mode, temperature, model)

    if provider == "openai":
        if not cfg.get("openai_enabled", False):
            raise RuntimeError("OpenAI is disabled in config (openai_enabled: false)")
        model = cfg.get("openai_model")
        if not model:
            raise RuntimeError("Set llm.openai_model in config/settings.yaml")
        result = _openai_compatible(
            "OpenAI", env("OPENAI_API_KEY"), "https://api.openai.com/v1",
            model, prompt, system, json_mode, temperature,
        )
        return model, result

    if provider == "openrouter":
        model = cfg.get("openrouter_model")
        if not model:
            raise RuntimeError("Set llm.openrouter_model in config/settings.yaml")
        headers = {"HTTP-Referer": cfg.get("openrouter_site_url", "https://github.com/"),
                   "X-Title": cfg.get("openrouter_app_name", "Cyber Digest")}
        result = _openai_compatible(
            "OpenRouter", env("OPENROUTER_API_KEY"), "https://openrouter.ai/api/v1",
            model, prompt, system, json_mode, temperature, headers,
        )
        return model, result

    if provider == "groq":
        model = cfg.get("groq_model")
        if not model:
            raise RuntimeError("Set llm.groq_model in config/settings.yaml")
        result = _openai_compatible(
            "Groq", env("GROQ_API_KEY"), "https://api.groq.com/openai/v1",
            model, prompt, system, json_mode, temperature,
        )
        return model, result

    raise RuntimeError(f"Unknown LLM provider: {provider}")


def _cost_estimate(cfg, provider, model, usage):
    """Only calculate cost when explicit per-million-token prices are configured."""
    pricing = (cfg.get("pricing_usd_per_1m") or {}).get(provider) or {}
    if not pricing:
        return None
    input_rate = pricing.get("input")
    output_rate = pricing.get("output")
    if input_rate is None or output_rate is None:
        return None
    return (
        int(usage.get("input_tokens") or 0) * float(input_rate)
        + int(usage.get("output_tokens") or 0) * float(output_rate)
    ) / 1_000_000


def _provider_order(cfg):
    order = cfg.get("provider_order") or ["gemini", "openai", "openrouter", "groq"]
    result = []
    for provider in order:
        if provider not in ("gemini", "openai", "openrouter", "groq"):
            continue
        if provider == "openai" and not cfg.get("openai_enabled", False):
            continue
        key_names = {
            "gemini": "GEMINI_API_KEY",
            "openai": "OPENAI_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            "groq": "GROQ_API_KEY",
        }
        if env(key_names[provider], required=False):
            result.append(provider)
    return result


def generate(prompt: str, system: str | None = None, json_mode: bool = False,
             temperature: float = 0.4) -> str:
    """Generate text using configured provider order; fall through on provider errors."""
    cfg = settings()["llm"]
    order = _provider_order(cfg)
    if not order:
        raise RuntimeError(
            "No enabled LLM provider has a configured API key. Check GitHub Actions env mapping and llm config."
        )

    errors = []
    for provider in order:
        attempts = int(cfg.get("attempts_per_provider", 2))
        for attempt in range(attempts):
            _throttle(float(cfg.get("min_interval_seconds", 2)))
            model = cfg.get({
                "gemini": "model",
                "openai": "openai_model",
                "openrouter": "openrouter_model",
                "groq": "groq_model",
            }[provider], "unknown")
            try:
                model, (output, usage) = _call_provider(
                    provider, cfg, prompt, system, json_mode, temperature
                )
                USAGE[provider] += 1
                usage_tracker.record(
                    provider, model, "success", usage,
                    estimated_cost_usd=_cost_estimate(cfg, provider, model, usage),
                )
                log.info("LLM success: provider=%s model=%s input_tokens=%s output_tokens=%s",
                         provider, model, usage.get("input_tokens", 0), usage.get("output_tokens", 0))
                return output
            except _Retryable as ex:
                errors.append(f"{provider}/{model}: {ex}")
                usage_tracker.record(provider, model, "failed", error=str(ex))
                wait = min(max(ex.wait, 3 * (attempt + 1)), 20)
                log.warning("%s model %s retry %d/%d: %s; wait %.0fs",
                            provider, model, attempt + 1, attempts, ex, wait)
                if attempt + 1 < attempts:
                    time.sleep(wait)
            except Exception as ex:
                errors.append(f"{provider}/{model}: {ex}")
                usage_tracker.record(provider, model, "failed", error=str(ex))
                log.warning("%s model %s failed; trying next provider: %s",
                            provider, model, ex)
                break

    raise RuntimeError("All configured LLM providers failed: " + " | ".join(errors))


def generate_json(prompt: str, system: str | None = None, temperature: float = 0.3) -> dict:
    for attempt in range(3):
        raw = generate(prompt, system, json_mode=True, temperature=temperature)
        raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError as ex:
            log.warning("Bad JSON from LLM (attempt %d): %s", attempt + 1, ex)
    raise RuntimeError("LLM did not return valid JSON")


def get_usage_summary():
    """Convenience wrapper for email/report code."""
    return usage_tracker.summary()
