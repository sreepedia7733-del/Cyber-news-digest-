"""OpenAI / Gemini / Perplexity with role-based routing. JSON helper included.

Design notes
- 429s are classified: a daily-quota 429 parks that model for the rest of the run, a per-minute
  429 honours the server's retryDelay / Retry-After, and nothing ever sleeps past a per-call budget.
- Cooldowns are per (provider, model) and are NOT reset when another provider fails, so once
  everything is down later calls fail instantly with LLMUnavailable instead of re-burning minutes.
- LLMUnavailable subclasses RuntimeError, so existing `except RuntimeError` code keeps working,
  but callers can catch it specifically and stop the run early.
"""
import json
import re
import time

import requests

from ..utils import env, log, settings

try:
    from . import usage_tracker
except Exception:      # tracking is optional
    usage_tracker = None


def _track(provider, model, status, error=None):
    if usage_tracker is None:
        return
    try:
        usage_tracker.record(provider, model, status, error=str(error) if error else None)
    except Exception:
        pass


class LLMUnavailable(RuntimeError):
    """Every provider/model is exhausted or cooling down; retrying right now is pointless."""


class _Retryable(RuntimeError):
    def __init__(self, msg: str, wait: float = 0.0, daily: bool = False):
        super().__init__(msg)
        self.wait = wait
        self.daily = daily


class _Fatal(RuntimeError):
    """Auth / unknown model / forbidden: will not fix itself during this run."""


USAGE = {"gemini": 0, "perplexity": 0, "openai": 0, "openrouter": 0, "cloudflare": 0}   # calls served per provider (daily email)
_cooldown: dict[tuple[str, str], float] = {}     # (provider, model) -> unix time it may be tried again
_last_call = 0.0
LONG_COOLDOWN = 6 * 3600                         # "for the rest of this run"


# ---------------------------------------------------------------- helpers
def _throttle(interval: float) -> None:
    global _last_call
    wait = interval - (time.time() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.time()


def _timeout() -> float:
    """Per-request timeout. 180s per call was why a hung Gemini endpoint stalled the run for minutes."""
    return float(settings()["llm"].get("request_timeout_seconds", 60))


def _cooling(provider: str, model: str) -> bool:
    return _cooldown.get((provider, model), 0.0) > time.time()


def _retry_after(r: requests.Response) -> float:
    try:
        return float(r.headers.get("retry-after", 0))
    except ValueError:
        return 0.0


def _gemini_429(r: requests.Response) -> tuple[float, bool]:
    """Return (seconds to wait, is_daily_quota) from a Gemini 429 body."""
    wait, daily = _retry_after(r), False
    try:
        for d in r.json().get("error", {}).get("details", []):
            t = d.get("@type", "")
            if t.endswith("RetryInfo"):
                m = re.match(r"([\d.]+)s", str(d.get("retryDelay", "")))
                if m:
                    wait = max(wait, float(m.group(1)))
            if t.endswith("QuotaFailure"):
                for v in d.get("violations", []):
                    if "PerDay" in f"{v.get('quotaId', '')}{v.get('quotaMetric', '')}":
                        daily = True
    except (ValueError, AttributeError):
        pass
    return wait, daily


# ---------------------------------------------------------------- raw calls
def _gemini(prompt, system, json_mode, temperature, model) -> str:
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
        json=body, timeout=_timeout(),
    )
    if r.status_code == 429:
        wait, daily = _gemini_429(r)
        raise _Retryable(f"retryable 429{' (daily quota)' if daily else ''}", wait, daily)
    if r.status_code in (500, 502, 503, 504):
        raise _Retryable(f"retryable {r.status_code}", _retry_after(r))
    if r.status_code in (401, 403, 404):
        raise _Fatal(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
    r.raise_for_status()
    cands = r.json().get("candidates") or []
    if not cands or "content" not in cands[0]:
        raise RuntimeError(f"Gemini returned no content (blocked?): {r.text[:300]}")
    return "".join(p.get("text", "") for p in cands[0]["content"].get("parts", []))


def _openrouter(prompt, system, json_mode, temperature, model) -> str:
    """OpenRouter (OpenAI-compatible gateway to many models). response_format is not sent because many routed
    models reject it; JSON is requested in the prompt and generate_json strips fences / retries."""
    cfg = settings()["llm"]
    if json_mode:
        prompt += "\n\nRespond with ONLY one valid JSON object. No prose, no markdown fences."
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = requests.post(cfg.get("openrouter_url", "https://openrouter.ai/api/v1/chat/completions"),
                      headers={"Authorization": f"Bearer {env('OPENROUTER_API_KEY')}",
                               "X-Title": "Cyber News Digest"},
                      # Without max_tokens OpenRouter reserves the model's maximum (65536) against the balance and
                      # answers 402 when credits are low, even though replies are tiny. Cap it.
                      json={"model": model, "messages": msgs, "temperature": temperature,
                            "max_tokens": int(cfg.get("openrouter_max_tokens", 3000))}, timeout=_timeout())
    if r.status_code in (429, 500, 502, 503, 504):
        raise _Retryable(f"OpenRouter retryable {r.status_code}: {r.text[:200]}", _retry_after(r))
    if r.status_code in (400, 401, 402, 403, 404):    # 402 = out of credits
        raise _Fatal(f"OpenRouter HTTP {r.status_code}: {r.text[:300]}")
    if not r.ok:
        raise RuntimeError(f"OpenRouter HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    if data.get("error"):                              # OpenRouter can return 200 with an error body
        raise RuntimeError(f"OpenRouter error: {str(data['error'])[:300]}")
    return data["choices"][0]["message"]["content"] or ""


def _perplexity(prompt, system, json_mode, temperature, model) -> str:
    """Perplexity Sonar (chat-completions style). Sonar has no json_object mode, so JSON is requested in the
    prompt; generate_json already strips code fences and retries on bad JSON. Citation markers like [1] that
    Sonar sometimes appends are stripped from JSON output."""
    cfg = settings()["llm"]
    url = cfg.get("perplexity_url", "https://api.perplexity.ai/v1/sonar")
    if json_mode:
        prompt += "\n\nRespond with ONLY one valid JSON object. No prose, no markdown fences, no citation markers."
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = requests.post(url, headers={"Authorization": f"Bearer {env('PERPLEXITY_API_KEY')}",
                                    "Content-Type": "application/json"},
                      json={"model": model, "messages": msgs, "temperature": temperature}, timeout=_timeout())
    if r.status_code in (429, 500, 502, 503, 504):
        raise _Retryable(f"Perplexity retryable {r.status_code}: {r.text[:200]}", _retry_after(r))
    if r.status_code in (401, 403, 404):
        raise _Fatal(f"Perplexity HTTP {r.status_code} at {url}: {r.text[:300]}")
    if not r.ok:
        raise RuntimeError(f"Perplexity HTTP {r.status_code}: {r.text[:400]}")
    text = r.json()["choices"][0]["message"]["content"]
    return re.sub(r"\[\d{1,2}\]", "", text) if json_mode else text


def _cloudflare(prompt, system, json_mode, temperature, model) -> str:
    """Cloudflare Workers AI (REST). Free tier = 10,000 Neurons/day shared across models, so it is used for the
    short 'review' jobs first and as a last resort elsewhere. JSON is requested in the prompt (small free models
    do not all support response_format); generate_json strips fences and retries on bad JSON."""
    cfg = settings()["llm"]
    account = env("CLOUDFLARE_ACCOUNT_ID")
    if json_mode:
        prompt += "\n\nRespond with ONLY one valid JSON object. No prose, no markdown fences."
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = requests.post(
        f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{model}",
        headers={"Authorization": f"Bearer {env('CLOUDFLARE_API_TOKEN')}", "Content-Type": "application/json"},
        json={"messages": msgs, "temperature": temperature,
              "max_tokens": int(cfg.get("cloudflare_max_tokens", 1500))}, timeout=_timeout())
    body = r.text[:300]
    # Out of the daily free Neurons: will not recover until 00:00 UTC, so park it for this run.
    if "daily free allocation" in r.text or '"code":4006' in r.text.replace(" ", ""):
        raise _Fatal(f"Cloudflare daily free allocation exhausted: {body}")
    if r.status_code in (429, 500, 502, 503, 504):
        raise _Retryable(f"Cloudflare retryable {r.status_code}: {body}", _retry_after(r))
    if r.status_code in (400, 401, 403, 404):
        raise _Fatal(f"Cloudflare HTTP {r.status_code}: {body}")
    if not r.ok:
        raise RuntimeError(f"Cloudflare HTTP {r.status_code}: {body}")
    data = r.json()
    if not data.get("success", True):
        raise RuntimeError(f"Cloudflare error: {str(data.get('errors'))[:300]}")
    result = data.get("result") or {}
    text = result.get("response") if isinstance(result, dict) else None
    if isinstance(text, (dict, list)):          # some models return already-parsed JSON
        text = json.dumps(text)
    if not text:
        raise RuntimeError(f"Cloudflare returned no text: {body}")
    return text


_openai_ok_models: list[str] | None = None


def _openai(prompt, system, json_mode, temperature, model) -> str:
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = {"model": model, "messages": msgs}
    if temperature is not None and not re.match(r"(o\d|gpt-5)", model):   # reasoning models reject temperature
        body["temperature"] = temperature
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = requests.post(settings()["llm"].get("openai_url", "https://api.openai.com/v1/chat/completions"),
                      headers={"Authorization": f"Bearer {env('OPENAI_API_KEY')}"}, json=body, timeout=_timeout())
    if r.status_code == 429 and "insufficient_quota" in r.text:
        raise _Fatal(f"OpenAI quota/billing exhausted: {r.text[:200]}")
    if r.status_code in (429, 500, 502, 503, 504):
        raise _Retryable(f"OpenAI retryable {r.status_code}: {r.text[:200]}", _retry_after(r))
    if r.status_code in (400, 401, 403, 404):
        raise _Fatal(f"OpenAI HTTP {r.status_code}: {r.text[:300]}")
    if not r.ok:
        raise RuntimeError(f"OpenAI HTTP {r.status_code}: {r.text[:400]}")
    return r.json()["choices"][0]["message"]["content"] or ""


def _openai_models(cfg) -> list[str]:
    """Configured OpenAI models this key can use; if none match, pick chat models from /v1/models."""
    global _openai_ok_models
    if _openai_ok_models is not None:
        return _openai_ok_models
    wanted = list(cfg.get("openai_models") or ["gpt-4o-mini"])
    try:
        r = requests.get("https://api.openai.com/v1/models",
                         headers={"Authorization": f"Bearer {env('OPENAI_API_KEY')}"}, timeout=30)
        r.raise_for_status()
        available = sorted(m["id"] for m in r.json().get("data", []))
        _openai_ok_models = [m for m in wanted if m in available]
        if len(_openai_ok_models) < len(wanted):
            log.warning("OpenAI models not available to this key: %s",
                        [m for m in wanted if m not in available])
        if not _openai_ok_models:
            skip = re.compile(r"audio|realtime|tts|whisper|transcribe|image|embed|moderation|search|"
                              r"instruct|codex|dall|sora|preview|\d{4}-\d{2}-\d{2}", re.I)
            _openai_ok_models = [m for m in available if m.startswith(("gpt-", "o")) and not skip.search(m)]
            log.warning("Using OpenAI models picked automatically: %s (set llm.openai_models to choose)",
                        _openai_ok_models[:6])
    except Exception as ex:
        log.warning("Could not list OpenAI models (%s); trying the configured names as-is", ex)
        _openai_ok_models = wanted
    return _openai_ok_models


# ---------------------------------------------------------------- retry wrapper
def _run(provider: str, model: str, fn, attempts: int, budget: float) -> str:
    """Call fn() with bounded, server-guided retries. Raises RuntimeError and parks the model on failure."""
    spent, last = 0.0, None
    for attempt in range(attempts):
        _throttle(settings()["llm"]["min_interval_seconds"])
        try:
            out = fn()
            USAGE[provider] += 1
            _track(provider, model, "success")
            return out
        except _Retryable as ex:
            last = ex
            _track(provider, model, "retryable_error", ex)
            if ex.daily:
                _cooldown[(provider, model)] = time.time() + LONG_COOLDOWN
                log.warning("%s %s daily quota exhausted -> skipping it for this run", provider, model)
                break
            wait = ex.wait or min(15 * 2 ** attempt, 60)
            if attempt == attempts - 1 or spent + wait > budget:
                _cooldown[(provider, model)] = time.time() + max(wait, 60)
                log.warning("%s %s attempt %d/%d failed: %s -> cooling down %.0fs",
                            provider, model, attempt + 1, attempts, ex, max(wait, 60))
                break
            log.warning("%s %s attempt %d/%d failed: %s (waiting %.0fs)",
                        provider, model, attempt + 1, attempts, ex, wait)
            time.sleep(wait)
            spent += wait
        except (requests.Timeout, requests.ConnectionError) as ex:
            # Network hang/reset: allow one retry, then park the model for a few minutes.
            last = ex
            if attempt >= 1:
                _cooldown[(provider, model)] = time.time() + 300
                log.warning("%s %s timed out/unreachable twice -> cooling down 300s: %s",
                            provider, model, str(ex)[:150])
                break
            log.warning("%s %s timed out/unreachable (attempt %d/%d): %s",
                        provider, model, attempt + 1, attempts, str(ex)[:150])
            time.sleep(5)
        except _Fatal as ex:
            last = ex
            _track(provider, model, "fatal_error", ex)
            _cooldown[(provider, model)] = time.time() + LONG_COOLDOWN
            log.warning("%s %s unusable for this run: %s", provider, model, ex)
            break
        except Exception as ex:          # malformed/blocked response: try the next model, don't park this one
            last = ex
            log.warning("%s %s failed (not retryable): %s", provider, model, ex)
            break
    raise RuntimeError(f"{provider} {model}: {last}")


def _try_provider(provider: str, cfg, prompt, system, json_mode, temperature) -> str:
    attempts = int(cfg.get("attempts_per_model", 3))
    budget = float(cfg.get("max_wait_per_call_seconds", 90))
    if provider == "gemini":
        models = [cfg["model"]] + list(cfg.get("fallback_models") or [])
        call = _gemini
    elif provider == "openai":
        models = _openai_models(cfg)
        call = _openai
    elif provider == "openrouter":
        models = list(cfg.get("openrouter_models") or ["openrouter/auto"])
        call = _openrouter
    elif provider == "perplexity":
        models = list(cfg.get("perplexity_models") or ["sonar"])
        call = _perplexity
    elif provider == "cloudflare":
        models = list(cfg.get("cloudflare_models") or ["@cf/meta/llama-3.1-8b-instruct"])
        call = _cloudflare
    else:
        raise RuntimeError(f"unknown provider {provider}")
    errors = []
    for model in models:
        if _cooling(provider, model):
            errors.append(f"{provider} {model}: cooling down")
            continue
        try:
            return _run(provider, model, lambda m=model: call(prompt, system, json_mode, temperature, m),
                        attempts, budget)
        except RuntimeError as ex:
            errors.append(str(ex))
    raise RuntimeError("; ".join(errors) or f"{provider}: no usable models")


# ---------------------------------------------------------------- public API
DEFAULT_ROLES = {
    # ChatGPT gathers (see news/gpt_gather.py); Gemini reviews + summarises; OpenAI fact-checks the script.
    # Cloudflare's free tier (10,000 Neurons/day) is small: it takes the short review jobs first so Gemini's quota
    # is kept for drafting, and is only a last resort for the longer write/check jobs.
    "write": ["gemini", "openai", "openrouter", "perplexity", "cloudflare"],    # Gemini summarises the day's content
    "review": ["cloudflare", "gemini", "openrouter", "openai", "perplexity"],   # reviews what ChatGPT gathered
    "check": ["openai", "openrouter", "gemini", "perplexity", "cloudflare"],    # script fact-check, different family
}


def generate(prompt: str, system: str | None = None, json_mode: bool = False, temperature: float = 0.4,
             role: str = "write") -> str:
    """Providers are tried in role order. Raises LLMUnavailable when nothing can serve the call."""
    cfg = settings()["llm"]
    keys = {"gemini": "GEMINI_API_KEY", "perplexity": "PERPLEXITY_API_KEY",
            "openai": "OPENAI_API_KEY", "openrouter": "OPENROUTER_API_KEY",
            "cloudflare": "CLOUDFLARE_API_TOKEN"}
    order = (cfg.get("roles") or {}).get(role) or DEFAULT_ROLES.get(role) or cfg.get("provider_order") \
        or ["gemini", "perplexity"]
    providers = [p for p in order if p in keys and (p == "gemini" or env(keys[p], required=False))
                 and (p != "cloudflare" or env("CLOUDFLARE_ACCOUNT_ID", required=False))]
    max_idle = float(cfg.get("max_wait_per_call_seconds", 90))
    errors: list[str] = []
    for round_ in range(2):
        errors = []
        for p in providers:
            try:
                return _try_provider(p, cfg, prompt, system, json_mode, temperature)
            except RuntimeError as ex:
                errors.append(str(ex))
        # Everything failed. If something comes back soon (per-minute limit), wait once, otherwise give up.
        upcoming = [t - time.time() for t in _cooldown.values() if t > time.time()]
        soonest = min(upcoming) if upcoming else None
        if round_ == 0 and soonest is not None and soonest <= max_idle:
            log.warning("All providers cooling down; waiting %.0fs for the earliest to recover", soonest)
            time.sleep(soonest + 1)
            continue
        break
    raise LLMUnavailable("LLM unavailable. " + " | ".join(errors))


def generate_json(prompt: str, system: str | None = None, temperature: float = 0.3, role: str = "write") -> dict:
    for attempt in range(3):
        raw = generate(prompt, system, json_mode=True, temperature=temperature, role=role)
        raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError as ex:
            log.warning("Bad JSON from LLM (attempt %d): %s", attempt + 1, ex)
    raise RuntimeError("LLM did not return valid JSON")
