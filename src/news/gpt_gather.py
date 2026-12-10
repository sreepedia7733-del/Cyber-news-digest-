"""Gather today's top cyber stories with ChatGPT (OpenAI Responses API + web_search), then open each link.

Flow
  1. ChatGPT searches the web and returns candidate stories as JSON (title, url, source, date).
  2. Every URL must also appear in the search tool's citations/sources, so invented links are dropped.
  3. Each link is opened and its article text is extracted. That text is what the writer summarises and what
     the Gemini cross-check verifies against, so the narration is grounded in the linked article itself.
  4. Stories are returned in the same dict shape the RSS pipeline produces.

Any failure raises GatherError; main.py then falls back to the RSS feeds.
"""
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit

import requests

from ..utils import env, log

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
def _prompt(n: int) -> str:
    today = datetime.now(timezone.utc).strftime("%d %B %Y")
    return f"""Today is {today} (UTC). Search the web for the {n} most important cybersecurity news stories from the
last 24 to 36 hours. Prioritise: actively exploited vulnerabilities (CISA KEV), critical patches, major data
breaches, ransomware and nation-state campaigns, and significant policy or law changes.

Rules:
- Each story must come from a page you actually opened. Prefer the primary source (CISA, vendor advisory,
  regulator) or a reputable outlet (BleepingComputer, The Hacker News, SecurityWeek, Dark Reading, Krebs,
  The Record, Ars Technica, Reuters).
- One story per event; no duplicates, no opinion pieces, no vendor marketing.
- Use the exact article URL, not a homepage or search page.

Return ONLY a JSON array, no prose, no markdown fences:
[{{"title": "...", "url": "https://...", "source": "outlet name", "published": "YYYY-MM-DD"}}]"""


def _call_openai(cfg: dict, prompt: str) -> dict:
    news = cfg.get("news", {})
    llm_cfg = cfg.get("llm", {})
    models = list(news.get("gpt_search_models") or llm_cfg.get("openai_search_models") or ["gpt-6.2-astra"])
    extra = list(llm_cfg.get("openai_models") or [])
    models += [m for m in extra if m not in models]
    timeout = float(news.get("gpt_timeout_seconds", 150))
    url = llm_cfg.get("openai_responses_url", "https://api.openai.com/v1/responses")
    headers = {"Authorization": f"Bearer {env('OPENAI_API_KEY')}", "Content-Type": "application/json"}
    last = None
    for model in models:
        body = {"model": model, "input": prompt,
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
def build_stories(items: list[dict], allowed: set[str], cfg: dict, state: dict, exclude_urls, pool: int,
                  label: str = "Gatherer") -> list[dict]:
    """Open every candidate link, extract the article text and return stories in the pipeline's dict shape.
    Shared by the ChatGPT and Gemini gatherers. `allowed` = canonical URLs the search tool really retrieved
    (empty set = skip that check; unreachable or too-short pages are still dropped)."""
    news = cfg.get("news", {})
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
        })
        if len(stories) >= pool:
            break
    if not stories:
        raise GatherError("no usable stories after opening links")
    log.info("%s gather: %d stories ready (links opened, text extracted)", label, len(stories))
    return stories


def gather_with_chatgpt(cfg: dict, state: dict, exclude_urls=()) -> list[dict]:
    news = cfg.get("news", {})
    if not env("OPENAI_API_KEY", required=False):
        raise GatherError("OPENAI_API_KEY not set")
    want = int(news.get("max_stories", 7))
    pool = int(news.get("gpt_candidates", want * 2))
    resp = _call_openai(cfg, _prompt(pool))
    text, allowed = _extract(resp)
    items = _parse_items(text)
    log.info("ChatGPT returned %d candidate stories (%d URLs retrieved by search)", len(items), len(allowed))
    return build_stories(items, allowed, cfg, state, exclude_urls, pool, "ChatGPT")
