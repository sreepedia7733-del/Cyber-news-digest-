"""Gather today's top cyber stories with ChatGPT (OpenAI Responses API + web_search), then open each link.

Flow
  1. ChatGPT, following config/cyber_news_instructions.md (previous IST day, sources, verification rules),
     searches the web and returns candidate stories as JSON (title, url, source, dates, category, status).
  2. Every URL must also appear in the search tool's citations/sources, so invented links are dropped.
  3. Each link is opened and its article text is extracted. That text is what the writer summarises and what
     the Gemini cross-check verifies against, so the narration is grounded in the linked article itself.
  4. Stories are returned as dicts in the shape the review and script stages expect.

Any failure raises GatherError; main.py logs it and the run ends at the min_stories check if nothing was gathered.
"""
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit, urlunsplit

import requests

from ..utils import ROOT, env, log

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.I)


class GatherError(RuntimeError):
    pass


def _canon(url: str) -> str:
    p = urlsplit(url.strip())
    return urlunsplit((p.scheme.lower(), p.netloc.lower().removeprefix("www."), p.path.rstrip("/"), "", ""))


# ---------------------------------------------------------------- 1. ask ChatGPT
INSTRUCTIONS_FILE = ROOT / "config" / "cyber_news_instructions.md"
IST = ZoneInfo("Asia/Kolkata")


def _instructions() -> str:
    """The cybersecurity news researcher instructions (config/cyber_news_instructions.md)."""
    try:
        return INSTRUCTIONS_FILE.read_text(encoding="utf-8")
    except OSError as ex:
        raise GatherError(f"cannot read {INSTRUCTIONS_FILE}: {ex}")


def _window() -> tuple[str, str]:
    """Previous calendar day in IST, as the instructions require."""
    day = datetime.now(IST).date() - timedelta(days=1)
    return day.strftime("%A %d %B %Y"), day.isoformat()


def _prompt(n: int) -> str:
    now = datetime.now(IST)
    label, iso = _window()
    return f"""Activate the cybersecurity news researcher for this run.

Current date/time: {now.strftime("%A %d %B %Y, %H:%M")} IST (UTC+05:30).
Reporting date: {label}. Reporting window: {iso} 00:00:00 to {iso} 23:59:59 IST.

This run is the COLLECTION stage of an automated pipeline, so the report format in the instructions is replaced by
the output contract below. Everything else in the instructions (reporting window, coverage including India,
sources, verification, selection and quality control) applies in full.

Research and verify roughly 10-20 candidates, then return up to {n} verified candidate stories, best first.
Never add a story just to reach {n}; fewer is correct when fewer pass verification.
Every story must come from a page you actually opened. Use the exact article or advisory URL, never a homepage
or search page; prefer the original source (advisory, vendor disclosure, regulator, researcher report).
An older incident is allowed only as a follow-up with a verified material update inside the window.

Return ONLY a JSON array, no prose, no markdown fences. Each item:
{{"title": "factual headline", "url": "https://...", "source": "outlet or organisation",
  "published": "YYYY-MM-DD (original publication date)", "incident_date": "YYYY-MM-DD or null",
  "updated": "YYYY-MM-DD or null (latest material update)",
  "category": "Vulnerability | Zero-day | Ransomware | Data Breach | Malware | APT | Threat Intelligence | Security Advisory | Security Research | India Cybersecurity",
  "source_status": "Official confirmation | Vendor/researcher finding | Independent reporting | Threat-actor claim | Unverified",
  "is_followup": false}}"""


def _call_openai(cfg: dict, prompt: str, instructions: str) -> dict:
    news = cfg.get("news", {})
    llm_cfg = cfg.get("llm", {})
    models = list(news.get("gpt_search_models") or llm_cfg.get("openai_search_models") or ["gpt-6.2-astra"])
    extra = list(llm_cfg.get("openai_models") or [])
    models += [m for m in extra if m not in models]
    timeout = float(news.get("gpt_timeout_seconds", 300))
    url = llm_cfg.get("openai_responses_url", "https://api.openai.com/v1/responses")
    headers = {"Authorization": f"Bearer {env('OPENAI_API_KEY')}", "Content-Type": "application/json"}
    last = None
    for model in models:
        body = {"model": model, "instructions": instructions, "input": prompt,
                "tools": [{"type": "web_search", "search_context_size": news.get("gpt_search_context", "medium")}],
                "include": ["web_search_call.action.sources"]}
        for attempt in range(2):
            try:
                r = requests.post(url, headers=headers, json=body, timeout=timeout)
            except (requests.Timeout, requests.ConnectionError) as ex:
                last = f"{model}: {type(ex).__name__}"
                log.warning("ChatGPT gather %s: %s (attempt %d/2)", model, last, attempt + 1)
                time.sleep(5)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                if "insufficient_quota" in r.text:
                    raise GatherError(f"OpenAI quota/billing exhausted: {r.text[:200]}")
                last = f"{model}: HTTP {r.status_code}"
                log.warning("ChatGPT gather %s: HTTP %s (attempt %d/2)", model, r.status_code, attempt + 1)
                time.sleep(min(float(r.headers.get("retry-after", 10) or 10), 60))
                continue
            if r.status_code in (400, 401, 403, 404):
                last = f"{model}: HTTP {r.status_code} {r.text[:250]}"
                log.warning("ChatGPT gather unusable model/key: %s", last)
                break                                           # try the next model
            if not r.ok:
                raise GatherError(f"OpenAI HTTP {r.status_code}: {r.text[:300]}")
            log.info("ChatGPT gather used model %s", model)
            return r.json()
    raise GatherError(f"ChatGPT web search failed: {last}")


def _extract(resp: dict) -> tuple[str, set[str]]:
    """Return (answer text, set of canonical URLs the search tool actually retrieved or cited)."""
    text, urls = "", set()
    for item in resp.get("output", []):
        if item.get("type") == "web_search_call":
            for src in (item.get("action") or {}).get("sources") or []:
                if src.get("url"):
                    urls.add(_canon(src["url"]))
        elif item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    text += part.get("text", "")
                    for ann in part.get("annotations", []) or []:
                        if ann.get("type") == "url_citation" and ann.get("url"):
                            urls.add(_canon(ann["url"]))
    if not text and resp.get("output_text"):
        text = resp["output_text"]
    return text, urls


def _parse_items(text: str) -> list[dict]:
    text = re.sub(r"```(?:json)?", "", text)
    a, b = text.find("["), text.rfind("]")
    if a < 0 or b <= a:
        raise GatherError("ChatGPT did not return a JSON list")
    try:
        items = json.loads(text[a:b + 1])
    except json.JSONDecodeError as ex:
        raise GatherError(f"ChatGPT returned invalid JSON: {ex}")
    return [i for i in items if isinstance(i, dict) and i.get("url") and i.get("title")]


# ---------------------------------------------------------------- 2. open each link
def _article_text(url: str) -> str:
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=30)
    r.raise_for_status()
    html = r.text
    try:
        import trafilatura
        text = trafilatura.extract(html, include_comments=False) or ""
        if len(text) > 400:
            return text.strip()
    except Exception:
        pass
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for t in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg"]):
            t.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        paras = [p.get_text(" ", strip=True) for p in root.find_all(["p", "li", "h2", "h3"])]
        text = "\n".join(p for p in paras if len(p) > 40)
    except ImportError:
        body = re.sub(r"(?is)<(script|style|nav|header|footer|aside|noscript|svg).*?</\1>", " ", html)
        text = re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", body))
    return text.strip()


def _kev_set() -> set[str]:
    try:
        r = requests.get(KEV_URL, headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        return {v["cveID"].upper() for v in r.json().get("vulnerabilities", [])}
    except Exception as ex:
        log.warning("Could not load CISA KEV list (%s); KEV flag left False", ex)
        return set()


def _label(published: str) -> str:
    try:
        return datetime.fromisoformat(published[:10]).strftime("%d %b %Y")
    except (ValueError, TypeError):
        return published or "today"


def _too_old(published: str, max_days: int) -> bool:
    try:
        d = datetime.fromisoformat(published[:10]).replace(tzinfo=timezone.utc)
        return d < datetime.now(timezone.utc) - timedelta(days=max_days)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- public
def gather_with_chatgpt(cfg: dict, state: dict, exclude_urls=()) -> list[dict]:
    news = cfg.get("news", {})
    if not env("OPENAI_API_KEY", required=False):
        raise GatherError("OPENAI_API_KEY not set")
    want = int(news.get("max_stories", 7))
    pool = int(news.get("gpt_candidates", want * 2))
    resp = _call_openai(cfg, _prompt(pool), _instructions())
    text, allowed = _extract(resp)
    items = _parse_items(text)
    log.info("ChatGPT returned %d candidate stories (%d URLs retrieved by search)", len(items), len(allowed))

    seen = {_canon(u) for u in list(state.get("urls", [])) + list(exclude_urls)}
    kev = None
    stories, used = [], set()
    min_chars = int(news.get("min_article_chars", 800))
    for it in items:
        url = it["url"].strip()
        cu = _canon(url)
        if allowed and cu not in allowed:
            log.warning("Dropped (URL not retrieved by the search tool, possibly invented): %s", url[:100])
            continue
        if cu in seen or cu in used:
            continue
        if _too_old(str(it.get("published", "")), int(news.get("max_age_days", 3))):
            log.info("Dropped (too old: %s): %s", it.get("published"), it["title"][:70])
            continue
        try:
            body = _article_text(url)
        except Exception as ex:
            log.warning("Dropped (could not open link %s): %s", url[:90], str(ex)[:120])
            continue
        if len(body) < min_chars:
            log.warning("Dropped (article text too short, %d chars): %s", len(body), url[:90])
            continue
        body = body[:14000]
        cves = sorted({c.upper() for c in CVE_RE.findall(it["title"] + " " + body)})
        if cves and kev is None:
            kev = _kev_set()
        used.add(cu)
        label = _label(str(it.get("published", "")))
        source = str(it.get("source") or urlsplit(url).netloc.removeprefix("www."))
        stories.append({
            "id": hashlib.sha1(cu.encode()).hexdigest()[:12],
            "title": it["title"].strip(), "url": url, "source": source, "published_label": label,
            "sources": [{"name": source, "url": url, "published_label": label}],
            "cves": cves, "cvss": None, "epss": None,
            "kev": bool(kev and any(c in kev for c in cves)),
            "score": 100 - len(stories), "text": body, "all_urls": [url],
            "category": str(it.get("category") or ""), "source_status": str(it.get("source_status") or ""),
            "incident_date": it.get("incident_date"), "updated": it.get("updated"),
        })
        if len(stories) >= pool:
            break
    if not stories:
        raise GatherError("no usable stories after opening links")
    log.info("ChatGPT gather: %d stories ready (links opened, text extracted)", len(stories))
    return stories
