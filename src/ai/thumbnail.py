"""Thumbnail copy: the cybernews-thumbnail-designer skill (prompts/thumbnail.md) decides what the thumbnail says
and which single visual it shows. video/scenes.thumbnail_html draws it (1280x720, no image-generation model).

build_copy() never raises: if Gemini is unavailable, or its answer breaks a rule, a plain wording derived from the
verified story's own severity / KEV flag is used instead, so the video is never held up by the thumbnail.

Rules enforced in code (on top of the skill's own content rules):
- 2 to 5 words, upper-case, plain text.
- Claim words (zero-day, ransomware, breach, exploited, hackers) are only allowed when the story text supports them.
- One visual from a fixed icon set; no logos, no invented imagery.
"""
import re

from ..utils import load_prompt, log
from .llm import generate_json

VISUALS = ["warning", "shield", "lock", "bug", "server", "key"]
MAX_WORDS = 5

DEFAULT_SKILL = ("Act as a YouTube thumbnail designer for cybersecurity news. Create ONE clickable thumbnail for the "
                 "most important verified story. Never invent a breach, hacker, logo or attack, and never present an "
                 "unconfirmed incident as confirmed.")

# claim word in the thumbnail text -> phrases of which at least one must appear in the story text
SUPPORT = {
    "ZERO-DAY": ["zero-day", "zero day", "0-day"], "ZERO": ["zero-day", "zero day", "0-day"],
    "RANSOMWARE": ["ransomware"], "BREACH": ["breach"], "BREACHED": ["breach"],
    "EXPLOITED": ["exploit"], "EXPLOITATION": ["exploit"],
    "HACKERS": ["hacker", "threat actor", "attacker"], "HACKED": ["hack", "compromis"],
}


def pick_top(stories: list[dict]) -> dict:
    """The most important story: actively exploited first, then review importance, then rank score."""
    return max(stories, key=lambda s: (bool(s.get("kev")), s.get("importance", 0), s.get("score", 0)))


def _fallback(story: dict) -> dict:
    sev = (story.get("en") or {}).get("severity", "High")
    if story.get("is_followup"):
        head, visual = "SECURITY UPDATE", "shield"
    elif story.get("kev"):
        head, visual = "ACTIVELY EXPLOITED FLAW", "warning"
    elif sev == "Critical":
        head, visual = "CRITICAL SECURITY FLAW", "warning"
    else:
        head, visual = "CYBER SECURITY ALERT", "shield"
    return {"headline": head, "highlight_word": head.split()[0], "visual": visual, "severity": sev, "source": "fallback"}


def _clean_headline(raw: str) -> str | None:
    text = re.sub(r"[^A-Za-z0-9\-!?' ]+", " ", str(raw or "")).upper()
    words = text.split()
    if not 2 <= len(words) <= MAX_WORDS:
        return None
    return " ".join(words)


def _supported(headline: str, story_text: str) -> bool:
    low = story_text.lower()
    for word in re.findall(r"[A-Z0-9\-]+", headline):
        needs = SUPPORT.get(word)
        if needs and not any(n in low for n in needs):
            return False
    return True


def build_copy(stories: list[dict]) -> dict:
    top = pick_top(stories)
    base = _fallback(top)
    seg = top.get("en") or {}
    story_text = " ".join([top.get("title", ""), top.get("text", ""), top.get("review_summary", "")])
    others = [s["en"]["headline"] for s in stories if s is not top and s.get("en")]
    prompt = f"""The pipeline draws the thumbnail itself, so do not describe an image generator. Choose the thumbnail
wording and the one dominant visual for this episode. Return JSON only.

MOST IMPORTANT VERIFIED STORY
Headline: {seg.get('headline', top['title'])}
Severity: {seg.get('severity', 'High')}   Actively exploited (CISA KEV): {'YES' if top.get('kev') else 'no'}
Update to an earlier story: {'YES - ' + str(top.get('update_summary', '')) if top.get('is_followup') else 'no'}
Verified summary: {(top.get('review_summary') or '')[:400] or top['title']}
Other stories in the episode: {'; '.join(others) or 'none'}

Return: {{"headline": "2-5 words, UPPER CASE, plain text, no emojis, factually supported by the story",
"highlight_word": "one word taken from the headline",
"visual": one of {VISUALS},
"reason": "<=20 words on why the wording is supported by the story"}}"""
    try:
        out = generate_json(prompt, load_prompt("thumbnail", DEFAULT_SKILL), temperature=0.4, role="write")
        head = _clean_headline(out.get("headline"))
        if not head:
            raise ValueError(f"headline not 2-{MAX_WORDS} words: {out.get('headline')!r}")
        if not _supported(head, story_text):
            raise ValueError(f"headline makes a claim the story text does not support: {head!r}")
        words = head.split()
        hl = str(out.get("highlight_word", "")).upper().strip("!?")
        base.update(headline=head, highlight_word=hl if hl in [w.strip("!?") for w in words] else words[-1].strip("!?"),
                    visual=out.get("visual") if out.get("visual") in VISUALS else base["visual"], source="gemini")
        log.info("Thumbnail copy (%s): %s | visual=%s | %s", base["source"], head, base["visual"],
                 str(out.get("reason", ""))[:120])
    except Exception as ex:
        log.warning("Thumbnail skill unavailable or rejected (%s); using plain wording '%s'",
                    str(ex)[:200], base["headline"])
    return base
