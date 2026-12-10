"""YouTube SEO metadata: the cybernews-hashtag-generator skill (prompts/seo.md) writes the title options, the
description intro, hashtags, tags, related searches and call to action. Code adds what must be exact: the chapter
timestamps (from the real scene offsets), the source list and the AI disclosure.

build() returns None if Gemini is unavailable, and main.py then uses the plain metadata builders, so the video is
never held up by this step. Each field of an answer that breaks a rule falls back on its own.

Rules enforced in code (on top of the skill's own rules):
- Only CVE ids that belong to the episode's stories may appear anywhere in the text.
- "Breaking" / "just in" wording is removed unless every story was published within the last day.
- Title <= 100 characters, exactly 5 or fewer hashtags, tags free of angle brackets and '#'.
"""
import re
from datetime import datetime

from ..utils import load_prompt, log
from .llm import generate_json

DEFAULT_SKILL = ("Act as a YouTube SEO strategist for cybersecurity news. Use only what is in the supplied stories. "
                 "Never claim breaking news unless the dates support it. Avoid keyword stuffing.")
DISCLOSURE = ("Script prepared with AI assistance and narrated with a synthetic voice. Always verify details with "
              "the original sources before acting.")
DEFAULT_HASHTAGS = ["Cybersecurity", "CyberNews", "InfoSec", "ThreatIntelligence", "CyberSecurityUpdates"]
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.I)
BREAKING_RE = re.compile(r"\b(breaking|just in)\b", re.I)


def _ts(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m:02}:{s:02}"


def _fresh(stories: list[dict], d) -> bool:
    """True only if every story was published today or yesterday."""
    for s in stories:
        try:
            pub = datetime.strptime(s["published_label"], "%d %b %Y").date()
        except (KeyError, ValueError):
            return False
        if (d - pub).days > 1:
            return False
    return True


def _facts(stories: list[dict]) -> str:
    rows = []
    for i, s in enumerate(stories, 1):
        seg = s["en"]
        summary = (s.get("review_summary") or seg["scenes"][0]["narration"])[:350]
        upd = f" | UPDATE to an earlier story: {s.get('update_summary', '')}" if s.get("is_followup") else ""
        rows.append(f"{i}. {seg['headline']} | severity {seg['severity']} | source {s['source']} "
                    f"({s['published_label']}) | CVEs: {', '.join(s['cves']) or 'none'} | actively exploited "
                    f"(CISA KEV): {'yes' if s.get('kev') else 'no'}{upd}\n   summary: {summary}")
    return "\n".join(rows)


def _prompt(stories: list[dict], d, fresh: bool) -> str:
    breaking = ("The stories are all from the last day, so 'latest' wording is fine, but do not overstate."
                if fresh else "Do NOT use the words 'breaking' or 'just in': not every story is from the last 24 hours.")
    return f"""Create the YouTube metadata for today's video. Return JSON only.

EPISODE DATE: {d.strftime('%d %B %Y')}
STORIES IN THE VIDEO (this is everything the video covers):
{_facts(stories)}

The pipeline adds the chapter timestamps, the source list and the AI disclosure itself, so do not write those.
Do not mention any story, company, CVE id, number or claim that is not in the list above. {breaking}

Return: {{"titles": [exactly 5 titles, each at most 95 characters],
"best_title": "the strongest of the five, copied exactly",
"best_title_reason": "at most 30 words",
"primary_keyword": "the main search phrase",
"description_intro": "two short sentences; the primary keyword appears naturally in the first sentence",
"hashtags": [exactly 5 hashtags, one word each, no # sign],
"tags": [exactly 15 YouTube tags, each at most 40 characters],
"related_searches": [5 to 8 search queries viewers might use],
"call_to_action": "one or two honest sentences, no exaggeration"}}"""


def build(cfg: dict, stories: list[dict], story_offsets: list[float], outro_offset: float | None, d) -> dict | None:
    fresh = _fresh(stories, d)
    allowed_cves = {c.upper() for s in stories for c in s["cves"]}

    def ok(text: str) -> bool:
        if {c.upper() for c in CVE_RE.findall(text)} - allowed_cves:
            return False
        return fresh or not BREAKING_RE.search(text)

    try:
        out = generate_json(_prompt(stories, d, fresh), load_prompt("seo", DEFAULT_SKILL), temperature=0.4, role="write")
    except Exception as ex:
        log.warning("SEO skill unavailable (%s); using the plain title/description/tags", str(ex)[:200])
        return None

    # ---- title
    candidates = [out.get("best_title")] + list(out.get("titles") or [])
    title = next((t.strip() for t in candidates
                  if isinstance(t, str) and 15 <= len(t.strip()) <= 100 and "<" not in t and ok(t)), None)
    if not title:
        log.warning("SEO skill gave no usable title; using the plain title")
        return None

    # ---- description pieces
    intro = out.get("description_intro")
    if not (isinstance(intro, str) and 20 <= len(intro) <= 450 and ok(intro)):
        intro = f"{stories[0]['en']['headline']}. Today's cybersecurity news digest for {d.strftime('%d %B %Y')}."
    cta = out.get("call_to_action")
    if not (isinstance(cta, str) and 10 <= len(cta) <= 300 and ok(cta)):
        cta = "Subscribe for a daily, source-checked cybersecurity news digest."
    searches = [q.strip() for q in (out.get("related_searches") or [])
                if isinstance(q, str) and 3 <= len(q.strip()) <= 80 and ok(q)][:8]

    hashtags, seen = [], set()
    for h in list(out.get("hashtags") or []) + DEFAULT_HASHTAGS:
        t = re.sub(r"[^A-Za-z0-9]", "", str(h))
        if t and len(t) <= 30 and t.lower() not in seen and ok(t):
            seen.add(t.lower())
            hashtags.append(t)
    hashtags = hashtags[:5]

    tags, seen = [], set()

    def add_tag(t) -> None:
        t = re.sub(r"[<>#]", "", str(t)).strip()
        if 2 <= len(t) <= 60 and t.lower() not in seen and ok(t):
            seen.add(t.lower())
            tags.append(t)
    for t in (out.get("tags") or [])[:15]:
        add_tag(t)
    for t in cfg["youtube"]["base_tags"]:
        add_tag(t)
    for s in stories:
        for c in s["cves"][:2]:
            add_tag(c)

    # ---- description: skill text + exact chapters, sources and disclosure from code
    lines = [intro.strip(), "", cta.strip(), "", "CHAPTERS", "00:00 Intro"]
    for story, off in zip(stories, story_offsets):
        lines.append(f"{_ts(off)} {story['en']['headline']}")
    if outro_offset is not None:
        lines.append(f"{_ts(outro_offset)} Wrap-up and what to do")
    if searches:
        lines += ["", "RELATED SEARCHES"] + [f"• {q}" for q in searches]
    lines += ["", "SOURCES"]
    for story in stories:
        lines.append(f"• {story['en']['headline']}")
        for src in story["sources"]:
            lines.append(f"   {src['name']} ({src['published_label']}): {src['url']}")
    lines += ["", DISCLOSURE, " ".join("#" + h for h in hashtags)]

    log.info("SEO title: %s | hashtags: %s | reason: %s", title, hashtags, str(out.get("best_title_reason", ""))[:120])
    return {"title": title, "description": "\n".join(lines), "tags": tags,
            "seo": {"titles": out.get("titles"), "best_title_reason": out.get("best_title_reason"),
                    "primary_keyword": out.get("primary_keyword"), "hashtags": hashtags,
                    "related_searches": searches}}
