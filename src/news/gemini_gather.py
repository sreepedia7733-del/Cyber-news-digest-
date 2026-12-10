"""Gather today's top cyber stories with Gemini + Google Search grounding, then open each link.

The gathering "skill" (Cybersecurity News Intelligence Expert) is the text of prompts/gather.md. Gemini searches
the live web with the google_search tool and returns candidate stories as JSON. Each link is then opened and its
article text extracted by the same code the ChatGPT gatherer uses (news/gpt_gather.build_stories), so the rest of
the pipeline (Google Sheet, review, script) is unchanged.

Grounded answers only carry Google redirect links, so there is no "was this URL retrieved" allow-list here. An
invented or dead link fails when the page is opened, and a page that does not support its headline is rejected by
the Gemini review step.

Any failure raises GatherError; main.py then tries the next gatherer and finally the RSS feeds.
"""
import time
from datetime import datetime, timezone

import requests

from ..utils import env, load_prompt, log
from .gpt_gather import GatherError, _parse_items, build_stories

DEFAULT_SKILL = ("You are the Cybersecurity News Intelligence Expert. Use live web search to find the most "
                 "important cybersecurity news. Every story must come from a page you actually opened; use exact "
                 "article URLs. Return ONLY a JSON array of "
                 '{"title", "url", "source", "published": "YYYY-MM-DD"} objects, best first.')


def _task(n: int, hours: int) -> str:
    today = datetime.now(timezone.utc).strftime("%d %B %Y")
    return (f"Today is {today} (UTC). Find the {n} most important cybersecurity news stories published in the last "
            f"{hours} hours. Follow your instructions exactly and return only the JSON array.")


def _models(cfg: dict) -> list[str]:
    news, llm_cfg = cfg.get("news", {}), cfg.get("llm", {})
    models = list(news.get("gemini_search_models") or [])
    for m in [llm_cfg.get("model")] + list(llm_cfg.get("fallback_models") or []):
        if m and m not in models:
            models.append(m)
    return models or ["gemini-3.6-flash"]


def _call_gemini(cfg: dict, system: str, task: str) -> str:
    """Grounded Gemini call; returns the answer text."""
    timeout = float(cfg.get("news", {}).get("gemini_timeout_seconds", 120))
    last = None
    for model in _models(cfg):
        body = {"contents": [{"role": "user", "parts": [{"text": task}]}],
                "systemInstruction": {"parts": [{"text": system}]},
                "tools": [{"google_search": {}}],            # grounded search; JSON mime type is not allowed with it
                "generationConfig": {"temperature": 0.2}}
        for attempt in range(2):
            try:
                r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                  headers={"x-goog-api-key": env("GEMINI_API_KEY"), "Content-Type": "application/json"},
                                  json=body, timeout=timeout)
            except (requests.Timeout, requests.ConnectionError) as ex:
                last = f"{model}: {type(ex).__name__}"
                log.warning("Gemini gather %s: %s (attempt %d/2)", model, last, attempt + 1)
                time.sleep(5)
                continue
            if r.status_code == 429 and "PerDay" in r.text:
                last = f"{model}: daily quota exhausted"
                log.warning("Gemini gather %s", last)
                break                                              # next model
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"{model}: HTTP {r.status_code}"
                log.warning("Gemini gather %s: HTTP %s (attempt %d/2)", model, r.status_code, attempt + 1)
                try:
                    wait = float(r.headers.get("retry-after", 10) or 10)
                except ValueError:
                    wait = 10
                time.sleep(min(wait, 45))
                continue
            if r.status_code in (400, 401, 403, 404):
                last = f"{model}: HTTP {r.status_code} {r.text[:250]}"
                log.warning("Gemini gather unusable model/key: %s", last)
                break
            if not r.ok:
                raise GatherError(f"Gemini HTTP {r.status_code}: {r.text[:300]}")
            cands = r.json().get("candidates") or []
            text = "".join(p.get("text", "") for p in ((cands[0].get("content") or {}).get("parts", []) if cands else []))
            if not text.strip():
                last = f"{model}: empty answer"
                log.warning("Gemini gather %s", last)
                break
            log.info("Gemini gather used model %s", model)
            return text
    raise GatherError(f"Gemini grounded search failed: {last}")


def gather_with_gemini(cfg: dict, state: dict, exclude_urls=()) -> list[dict]:
    news = cfg.get("news", {})
    if not env("GEMINI_API_KEY", required=False):
        raise GatherError("GEMINI_API_KEY not set")
    want = int(news.get("max_stories", 7))
    pool = int(news.get("gpt_candidates", want * 2))
    hours = int(news.get("window_hours", 24))
    system = load_prompt("gather", DEFAULT_SKILL)
    text = _call_gemini(cfg, system, _task(pool, hours + 12))
    items = _parse_items(text)
    log.info("Gemini returned %d candidate stories", len(items))
    return build_stories(items, set(), cfg, state, exclude_urls, pool, "Gemini")
