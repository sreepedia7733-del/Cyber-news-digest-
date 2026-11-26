"""Gemini (free tier) with optional Groq fallback. JSON helper included."""
import json
import re
import time

import requests

from ..utils import env, log, settings

_last_call = 0.0


def _throttle(interval: float) -> None:
    global _last_call
    wait = interval - (time.time() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.time()


def _gemini(prompt: str, system: str | None, json_mode: bool, temperature: float, model: str) -> str:
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": env("GEMINI_API_KEY"), "Content-Type": "application/json"},
        json=body, timeout=180,
    )
    if r.status_code in (429, 500, 502, 503, 504):
        raise _Retryable(f"retryable {r.status_code}")
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


def _groq(prompt: str, system: str | None, json_mode: bool, temperature: float, model: str) -> str:
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = {"model": model, "messages": msgs, "temperature": temperature}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                      headers={"Authorization": f"Bearer {env('GROQ_API_KEY')}"}, json=body, timeout=180)
    if r.status_code in (429, 500, 502, 503, 504):
        try:
            wait = float(r.headers.get("retry-after", 0))
        except ValueError:
            wait = 0
        raise _Retryable(f"Groq retryable {r.status_code}: {r.text[:200]}", wait)
    if not r.ok:
        raise RuntimeError(f"Groq HTTP {r.status_code}: {r.text[:400]}")   # real reason shows in the log
    return r.json()["choices"][0]["message"]["content"]


class _Retryable(RuntimeError):
    def __init__(self, msg: str, wait: float = 0):
        super().__init__(msg)
        self.wait = wait


USAGE = {"gemini": 0, "groq": 0}       # calls served per provider this run (reported in the daily email)
_gemini_down_until = 0.0               # circuit breaker: skip Gemini for a while after it fully failed


def _try_gemini(cfg, prompt, system, json_mode, temperature):
    models = [cfg["model"]] + list(cfg.get("fallback_models") or [])
    attempts = int(cfg.get("attempts_per_model", 4))
    backoff = [15, 45, 90, 150]
    last = None
    for model in models:
        for attempt in range(attempts):
            _throttle(cfg["min_interval_seconds"])
            try:
                out = _gemini(prompt, system, json_mode, temperature, model)
                USAGE["gemini"] += 1
                return out
            except _Retryable as ex:
                last = ex
                log.warning("Gemini %s attempt %d/%d failed: %s", model, attempt + 1, attempts, ex)
                if attempt < attempts - 1:
                    time.sleep(backoff[min(attempt, len(backoff) - 1)])
            except Exception as ex:      # bad model name, auth, malformed response: retrying will not help
                last = ex
                log.warning("Gemini %s failed (not retryable): %s", model, ex)
                break
    raise RuntimeError(f"all Gemini models failed: {last}")


def _try_groq(cfg, prompt, system, json_mode, temperature):
    models = cfg.get("groq_models") or [cfg["groq_model"]]
    last = None
    for model in models:
        for attempt in range(3):
            try:
                out = _groq(prompt, system, json_mode, temperature, model)
                USAGE["groq"] += 1
                return out
            except _Retryable as ex:
                last = ex
                wait = min(max(ex.wait, 10 * (attempt + 1)), 90)   # honour Groq's Retry-After (capped)
                log.warning("Groq %s attempt %d/3 failed: %s (waiting %.0fs)", model, attempt + 1, ex, wait)
                time.sleep(wait)
            except Exception as ex:
                last = ex
                log.warning("Groq %s failed (not retryable): %s", model, ex)
                break
    raise RuntimeError(f"all Groq models failed: {last}")


def generate(prompt: str, system: str | None = None, json_mode: bool = False, temperature: float = 0.4) -> str:
    """Gemini first (with model fallbacks). If Gemini is down, Groq compiles the answer instead.
    After Gemini fails completely, it is skipped for 10 minutes so the rest of the run is not slowed down."""
    global _gemini_down_until
    cfg = settings()["llm"]
    have_groq = bool(env("GROQ_API_KEY", required=False))
    gemini_err = None
    if time.time() >= _gemini_down_until:
        try:
            return _try_gemini(cfg, prompt, system, json_mode, temperature)
        except RuntimeError as ex:
            gemini_err = ex
            if have_groq:
                _gemini_down_until = time.time() + 600
                log.warning("Gemini unavailable (%s) -> switching to Groq for the next 10 minutes", ex)
    else:
        log.info("Gemini marked down; using Groq")
    if not have_groq:
        raise RuntimeError(f"LLM failed (no GROQ_API_KEY set): {gemini_err}")
    try:
        return _try_groq(cfg, prompt, system, json_mode, temperature)
    except RuntimeError as groq_err:
        _gemini_down_until = 0.0     # let Gemini be tried again on the next call
        raise RuntimeError(f"LLM failed. Gemini: {gemini_err}; Groq: {groq_err}")


def generate_json(prompt: str, system: str | None = None, temperature: float = 0.3) -> dict:
    for attempt in range(3):
        raw = generate(prompt, system, json_mode=True, temperature=temperature)
        raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError as ex:
            log.warning("Bad JSON from LLM (attempt %d): %s", attempt + 1, ex)
    raise RuntimeError("LLM did not return valid JSON")
