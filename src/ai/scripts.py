"""AI content engine: summarise -> English script -> source-grounded accuracy check.

Changes vs the previous version
- build_story_en now does generate -> check -> (one) regenerate with the checker's feedback, instead of
  rejecting a story on the first fact-check failure.
- The story prompt has explicit "do not embellish" rules aimed at the failures seen in the logs
  (severity wording, quantities, scope, timing, causes, impact, version ranges).
- The checker receives the segment as JSON (not a Python repr) and a precise list of what to flag.
- LLMUnavailable is never swallowed here, so main.py can stop the run early.
"""
import json
import re

from ..utils import load_prompt, log
from .llm import LLMUnavailable, generate_json

# The presentation / video-writing skill lives in prompts/presentation.md; the fallback keeps the old behaviour.
SYSTEM = load_prompt("presentation",
                     "You are a careful cybersecurity news writer for a daily YouTube explainer. "
                     "Use ONLY facts present in the supplied source text. Never invent CVE IDs, numbers, names, dates "
                     "or attribution. If something is unknown, leave it out. Paraphrase fully; never copy sentences.")

SCENE_KINDS = ["what_happened", "who_is_affected", "why_it_matters", "what_to_do"]

MAX_ATTEMPTS = 2   # first draft + one regeneration using the checker's feedback

STORY_PROMPT = """Write one story segment for a spoken video.

STORY
Title: {title}
Published: {published}
Primary source: {source} ({url})
Verified CVEs: {cves}
CVSS (NVD): {cvss}   CISA KEV (actively exploited list): {kev}

SOURCE TEXT
{text}

Return JSON exactly in this shape:
{{
  "headline": "<=70 chars on-screen headline",
  "severity": "Critical|High|Medium|Low",
  "scenes": [
    {{"kind": "what_happened",   "title": "What happened",    "bullets": ["<=9 words", "...", "..."], "narration": "80-100 words"}},
    {{"kind": "who_is_affected", "title": "Who is affected",  "bullets": ["..."], "narration": "80-100 words"}},
    {{"kind": "why_it_matters",  "title": "Why it matters",   "bullets": ["..."], "narration": "80-100 words"}},
    {{"kind": "what_to_do",      "title": "What you should do","bullets": ["..."], "narration": "80-100 words"}}
  ]
}}
Rules: 3 bullets per scene; narration is plain spoken English for a general technical audience, no URLs, no
markdown, no emojis; practical advice in what_to_do must follow from the source or be standard best practice
(patching, MFA, monitoring); severity must reflect the source (KEV or active exploitation => High or Critical).

ACCURACY RULES (every claim is fact-checked against the source text; unsupported claims get the story rejected):
- Do not add impact the source does not state. No "full takeover", "total control", "persistent access",
  "complete compromise" etc. unless those words/ideas are in the source. Describe impact exactly as stated.
- Copy severity words from the source exactly ("critical-severity" stays critical, never "high-severity").
- Keep quantities exact: "one user" is not "several users"; "up to 14 million" is not "14 million".
- Keep scope exact: who is covered and who is exempt, which versions are affected and which are already patched.
  Never turn a "through version X" range into "all versions up to X" if the source says some are patched.
- Do not state when something was discovered, when action was taken, or why something was or wasn't affected
  unless the source says so. "Not affected" must not become "not stored" or "immediately contained".
- Do not call something illegal, mandatory or banned unless the source says exactly that for exactly that group.
- When unsure, leave the detail out. A shorter accurate segment is better than a fuller one with a guess."""

CHECK_PROMPT = """You are a strict fact-checker. Compare the SEGMENT (JSON) against the SOURCE TEXT.
Flag any claim in the segment that is contradicted by, or not supported by, the source text. Pay special
attention to: severity wording, quantities (one vs several, exact counts), who/what is in or out of scope,
affected vs patched versions, timing (when discovered/acted), causes and reasons, impact beyond what is stated,
legal status (illegal/required/voluntary), and attribution.
Generic best-practice advice in what_to_do (patch, MFA, monitoring) is allowed.
Do NOT flag paraphrasing, tone or style, and do not flag a fact that is present in the source.

SOURCE TEXT
{text}

SEGMENT
{segment}

Return JSON: {{"ok": true|false, "issues": ["<quote the unsupported claim and say what the source says>"]}}
(ok=false if ANY unsupported or wrong claim)."""


class StoryRejected(Exception):
    pass


def _words(s: str) -> int:
    return len(s.split())


def _validate_shape(seg: dict) -> None:
    scenes = seg.get("scenes", [])
    if [s.get("kind") for s in scenes] != SCENE_KINDS:
        raise StoryRejected("scene structure wrong")
    for s in scenes:
        if not (3 <= len(s.get("bullets", [])) <= 4) or not s.get("narration", "").strip():
            raise StoryRejected("bullets/narration missing")
    if seg.get("severity") not in ("Critical", "High", "Medium", "Low"):
        raise StoryRejected("bad severity")


def validate_followup(candidate: dict) -> dict:
    """Ask the model whether a candidate contains a material new development.

    This is a triage step, not independent proof. Accepted claims still pass the regular
    source-grounded script fact-check before they can be narrated.
    """
    prompt = f"""Compare a previously published cybersecurity story with a newly collected article.
Return JSON with: material_update (boolean), update_summary (short string), reason (short string).
Only set material_update=true when the new article contains a concrete new development
(e.g. patch released, confirmed impact, attribution update, service restoration, new exploitation evidence).
Do not accept a duplicate, opinion, recycled headline, or unrelated story. Do not infer facts.

PREVIOUS STORY: {candidate['previous_title']}
PREVIOUS SUMMARY: {candidate.get('previous_summary', '')}
PREVIOUS CVEs: {', '.join(candidate.get('previous_cves', [])) or 'none'}
NEW ARTICLE TITLE: {candidate['title']}
NEW ARTICLE SOURCE: {candidate['source']} ({candidate['url']})
NEW ARTICLE TEXT:
{candidate['text'][:6000]}
"""
    verdict = generate_json(prompt, SYSTEM, temperature=0.0, role="check")
    return verdict


def _check_segment(seg: dict, story: dict, source_text: str) -> None:
    """Raise StoryRejected with a specific, actionable message if the draft is not acceptable."""
    _validate_shape(seg)
    # Code-level checks: CVE IDs must be in verified list or the source text
    blob = " ".join([seg["headline"]] + [s["narration"] + " ".join(s["bullets"]) for s in seg["scenes"]])
    allowed = set(story["cves"]) | {c.upper() for c in re.findall(r"CVE-\d{4}-\d{4,7}", story["text"], re.I)}
    bad = {c.upper() for c in re.findall(r"CVE-\d{4}-\d{4,7}", blob, re.I)} - allowed
    if bad:
        raise StoryRejected(f"unverified CVE ids in script: {sorted(bad)}; remove them")
    total = sum(_words(s["narration"]) for s in seg["scenes"])
    if not 200 <= total <= 520:
        raise StoryRejected(f"narration length {total} words is out of range; it must be 200-520 words in total")
    # LLM claim check against the source
    verdict = generate_json(CHECK_PROMPT.format(text=source_text, segment=json.dumps(seg, ensure_ascii=False)),
                            SYSTEM, temperature=0.0, role="check")   # independent model cross-checks the writer
    if not verdict.get("ok"):
        raise StoryRejected(f"fact-check failed: {verdict.get('issues')}")


def build_story_en(story: dict) -> dict:
    source_text = story["text"]
    title = story["title"]
    system = SYSTEM
    if story.get("is_followup"):
        title = f"Follow-up to: {story.get('previous_title', '')} — {title}"
        source_text = ("EDITORIAL CONTEXT: This is a follow-up to a previously published story. Clearly explain only "
                       "the new development and why it changes the earlier situation. Do not repeat the original story "
                       "as if it were new.\n\nNEW DEVELOPMENT SOURCE TEXT:\n" + source_text)
        system += " Treat follow-up items as updates to an earlier story; clearly label the development as an update."
    base_prompt = STORY_PROMPT.format(
        title=title, published=story["published_label"], source=story["source"], url=story["url"],
        cves=", ".join(story["cves"]) or "none", cvss=story.get("cvss") or "n/a",
        kev="YES" if story.get("kev") else "no", text=source_text)

    feedback, problems = "", []
    for attempt in range(MAX_ATTEMPTS):
        try:
            seg = generate_json(base_prompt + feedback, system, temperature=0.2)
            _check_segment(seg, story, source_text)
            if attempt:
                log.info("Story passed on regeneration: %s", story["title"][:70])
            return seg
        except LLMUnavailable:
            raise                                   # nothing to retry with; let main.py stop the run
        except StoryRejected as ex:
            problems = [str(ex)]
        except RuntimeError as ex:                  # e.g. model returned invalid JSON three times
            problems = [f"model error: {ex}"]
        log.info("Draft %d/%d rejected for '%s': %s", attempt + 1, MAX_ATTEMPTS, story["title"][:60], problems[0][:300])
        feedback = ("\n\nYOUR PREVIOUS DRAFT WAS REJECTED FOR THIS REASON:\n" + problems[0] +
                    "\nWrite the segment again. Remove or correct every flagged claim so it matches the source text "
                    "exactly, and leave out any other detail you are not certain the source states.")
    raise StoryRejected(f"rejected after {MAX_ATTEMPTS} attempts: {problems[0]}")


# ---- Static intro/outro (no LLM, no hallucination risk) -------------------------------------------------------


def date_label(lang: str, d) -> str:
    return d.strftime("%d %B %Y")


def build_scenes(lang: str, stories: list[dict], d) -> list[dict]:
    """Flatten verified English stories into an ordered scene list."""
    dl, n = date_label("en", d), len(stories)
    heads = [s["en"]["headline"] for s in stories]
    top = "Here is today's top story." if n == 1 else f"Here are today's {n} most important stories."
    intro = (f"Welcome to the Daily Cybersecurity Digest for {dl}. {top} "
             "The script for this video was prepared with AI assistance, and every story's sources are listed "
             "in the description.")
    outro = ("That's everything for today. Patch promptly, turn on multi-factor authentication, and be careful "
             "with unexpected links and attachments. See you tomorrow.")
    scenes = [{"kind": "intro", "title": "Today's top story" if n == 1 else "Today's top stories",
               "bullets": heads[:7], "narration": intro,
               "story_idx": None, "severity": None, "source": None}]
    for i, story in enumerate(stories):
        seg = story["en"]
        for scene in seg["scenes"]:
            scenes.append({**scene, "headline": seg["headline"], "story_idx": i, "severity": seg["severity"],
                           "source": f'{story["source"]} · {story["published_label"]}'})
    scenes.append({"kind": "outro", "title": "Stay safe today", "bullets": [
        "Patch promptly", "Enable MFA", "Verify before you click"], "narration": outro,
        "story_idx": None, "severity": None, "source": None})
    return scenes
