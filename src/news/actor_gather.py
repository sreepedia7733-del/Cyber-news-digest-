"""Gather the week's most active threat actors with ChatGPT web search, then open each link.

Flow
  1. ChatGPT searches the web for reporting from the last N days about threat actor behaviour (new campaigns,
     changed tactics or tooling, targeting shifts, ransomware group activity, law-enforcement action).
  2. Every URL must also appear in the search tool's citations/sources, so invented links are dropped.
  3. Items are grouped by actor (names and aliases are merged) and ranked by how many independent outlets
     reported on the actor during the window.
  4. For the top actors the linked articles are opened and their text extracted. That text is what the
     writer summarises and what the cross-check verifies against.

Any failure raises GatherError; the weekly job then sends a failure email (there is no RSS fallback,
because RSS items do not carry a reliable actor name).
"""
import hashlib
import re
from collections import Counter
from urllib.parse import urlsplit

from ..utils import env, log
from .gpt_gather import (CVE_RE, GatherError, _article_text, _call_openai, _canon, _extract, _label,
                         _parse_items, _too_old)

_NOISE_WORDS = {"group", "gang", "team", "ransomware", "hackers", "threat", "actor", "actors", "apt group"}


def _prompt(n: int, days: int) -> str:
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%d %B %Y")
    return f"""Today is {today} (UTC). Search the web for reporting from the last {days} days about the BEHAVIOUR of
named cyber threat actors: new campaigns, changes in tactics, techniques or tooling, shifts in targeting (sectors or
countries), ransomware or extortion group activity, and law-enforcement or government action against an actor.
Include nation-state groups, ransomware and extortion gangs, financially motivated crews and hacktivist groups.

Return up to {n} articles that together cover at least 6 different actors. Where an actor is covered by several
outlets, include up to 3 articles about it from different outlets.

Rules:
- Each article must be a page you actually opened. Prefer primary research (vendor threat-intelligence blogs,
  CISA/FBI/NCSC advisories, court or Europol/DOJ releases) or reputable outlets (BleepingComputer, The Hacker News,
  SecurityWeek, The Record, Dark Reading, Reuters, Ars Technica).
- The article must name the actor. No unattributed "a threat actor" stories, no opinion pieces, no vendor marketing.
- "actor" is the main name used in the article; "aliases" lists other names for the same actor ONLY if the
  article itself states them.
- Use the exact article URL, not a homepage or search page.

Return ONLY a JSON array, no prose, no markdown fences:
[{{"actor": "...", "aliases": ["..."], "actor_type": "nation-state|ransomware|cybercrime|hacktivist|other",
  "title": "...", "url": "https://...", "source": "outlet name", "published": "YYYY-MM-DD"}}]"""


def _key(name: str) -> str:
    words = [w for w in re.split(r"\s+", str(name).lower().strip()) if w not in _NOISE_WORDS]
    return re.sub(r"[^a-z0-9]", "", "".join(words))


def _group(items: list[dict]) -> list[dict]:
    """Merge items whose actor names/aliases overlap. Returns [{name, type, items}]."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for it in items:
        names = [it.get("actor", "")] + [a for a in (it.get("aliases") or []) if isinstance(a, str)]
        keys = [k for k in (_key(n) for n in names) if len(k) >= 3]
        it["_keys"] = keys
        for k in keys[1:]:
            union(keys[0], k)
    groups: dict[str, list[dict]] = {}
    for it in items:
        if it["_keys"]:
            groups.setdefault(find(it["_keys"][0]), []).append(it)
    out = []
    for members in groups.values():
        name = Counter(str(m["actor"]).strip() for m in members).most_common(1)[0][0]
        kind = Counter(str(m.get("actor_type") or "other").lower() for m in members).most_common(1)[0][0]
        out.append({"name": name, "type": kind, "items": members})
    return out


def _domain(url: str) -> str:
    return urlsplit(url).netloc.lower().removeprefix("www.")


def gather_actors(cfg: dict, state: dict, d) -> list[dict]:
    w = cfg.get("weekly", {})
    if not env("OPENAI_API_KEY", required=False):
        raise GatherError("OPENAI_API_KEY not set")
    days = int(w.get("window_days", 7))
    max_actors = int(w.get("max_actors", 5))
    per_actor = int(w.get("articles_per_actor", 3))
    min_chars = int(w.get("min_article_chars", 800))

    resp = _call_openai(cfg, _prompt(int(w.get("candidates", 24)), days))
    text, allowed = _extract(resp)
    raw = _parse_items(text)
    log.info("ChatGPT returned %d candidate articles (%d URLs retrieved by search)", len(raw), len(allowed))

    seen = {_canon(u) for u in state.get("urls", [])}
    items, used = [], set()
    for it in raw:
        cu = _canon(it["url"])
        if not str(it.get("actor", "")).strip():
            continue
        if allowed and cu not in allowed:
            log.warning("Dropped (URL not retrieved by the search tool, possibly invented): %s", it["url"][:100])
            continue
        if cu in seen or cu in used:
            continue
        if _too_old(str(it.get("published", "")), days + 1):
            log.info("Dropped (outside the %d-day window: %s): %s", days, it.get("published"), it["title"][:70])
            continue
        used.add(cu)
        items.append(it)

    groups = _group(items)
    for g in groups:
        g["domains"] = len({_domain(m["url"]) for m in g["items"]})
    ranked = sorted(groups, key=lambda g: (-g["domains"], -len(g["items"]), g["name"].lower()))
    log.info("Actor ranking: %s", ", ".join(f"{g['name']} ({g['domains']} outlets)" for g in ranked[:12]))

    actors = []
    for g in ranked[:max_actors * 2]:           # open links for a pool larger than needed; some will fail
        members, picked_domains, ordered = g["items"], set(), []
        for m in sorted(members, key=lambda m: _domain(m["url"]) in picked_domains):   # distinct outlets first
            picked_domains.add(_domain(m["url"]))
            ordered.append(m)
        articles = []
        for m in ordered:
            if len(articles) >= per_actor:
                break
            try:
                body = _article_text(m["url"])
            except Exception as ex:
                log.warning("Dropped (could not open link %s): %s", m["url"][:90], str(ex)[:120])
                continue
            if len(body) < min_chars:
                log.warning("Dropped (article text too short, %d chars): %s", len(body), m["url"][:90])
                continue
            source = str(m.get("source") or _domain(m["url"]))
            articles.append({"title": str(m["title"]).strip(), "url": m["url"].strip(), "source": source,
                             "published_label": _label(str(m.get("published", ""))), "text": body[:9000]})
        if not articles:
            log.warning("Dropped actor %s: no readable article", g["name"])
            continue
        blob = " ".join(a["title"] + " " + a["text"] for a in articles)
        actors.append({
            "id": hashlib.sha1(_key(g["name"]).encode()).hexdigest()[:12],
            "actor": g["name"], "actor_type": g["type"], "articles": articles,
            "sources": [{"name": a["source"], "url": a["url"], "published_label": a["published_label"]}
                        for a in articles],
            "all_urls": [a["url"] for a in articles],
            "cves": sorted({c.upper() for c in CVE_RE.findall(blob)}),
            "outlets": len({_domain(a["url"]) for a in articles}),
        })
    actors.sort(key=lambda a: (-a["outlets"], -len(a["articles"]), a["actor"].lower()))
    actors = actors[:max_actors]
    if not actors:
        raise GatherError("no usable threat actor articles after opening links")
    log.info("Actor gather: %d actors ready: %s", len(actors), ", ".join(a["actor"] for a in actors))
    return actors
