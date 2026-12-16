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

from ..utils import log
from .llm import LLMUnavailable, generate_json
from .priority import is_critical, is_update

SYSTEM = ("You are a careful cybersecurity news writer for a daily YouTube explainer. "
          "Use ONLY facts present in the supplied source text. Never invent CVE IDs, numbers, names, dates or "
          "attribution. If something is unknown, leave it out. Paraphrase fully; never copy sentences.")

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
- When unsure, leave the detail out. A shorter accurate segment is better than a fuller one with a guess.

VERIFIED FACTS (if the source text starts with a VERIFIED FACTS block, it comes from NVD / the CISA catalog and counts as source text):
- If it says a CVE is in the CISA Known Exploited Vulnerabilities catalog, say in why_it_matters that attackers are already
  exploiting it. Never write "could be exploited" for a flaw the facts say is exploited.
- Give a severity score only if it appears in the source text or the VERIFIED FACTS, and call it "the NVD base score" when
  it comes from NVD. Do not quote two different scores for one flaw.
- Write for someone new to the topic: explain jargon in half a sentence the first time it appears, and keep numbers
  (CVE ID, score, versions) to one short sentence per scene."""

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


REPAIR_PROMPT = """A fact-checker flagged these claims in the SEGMENT as not supported by the SOURCE TEXT:
{issues}

Return the SAME JSON structure again. Remove or soften ONLY the flagged claims so they match the source text exactly
(for example "maximum severity" becomes the exact score or wording the source uses). Keep everything else, the scene
order and the bullet counts unchanged. Do not add any new claim.

SOURCE TEXT
{text}

SEGMENT
{segment}"""


class StoryRejected(Exception):
    def __init__(self, message: str = "", issues=None):
        super().__init__(message)
        self.issues = issues or []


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
        raise StoryRejected(f"fact-check failed: {verdict.get('issues')}", issues=verdict.get("issues") or [])


def _facts_block(story: dict) -> str:
    """Trusted facts (NVD / CISA KEV) put in front of the source text so the writer AND the fact-checker see them.

    Many article pages (e.g. cisa.gov) answer 403 to the runner, so without this block the checker saw only a thin
    summary and rejected true claims such as the CVSS score or 'actively exploited'.
    """
    lines = []
    if story.get("cves"):
        lines.append("CVE IDs: " + ", ".join(story["cves"]))
    if story.get("cvss"):
        lines.append(f"NVD CVSS base score: {story['cvss']}")
    if story.get("kev_notes"):
        lines.append(story["kev_notes"])
    elif story.get("kev"):
        lines.append("Listed in the CISA Known Exploited Vulnerabilities catalog, i.e. known to be exploited in the wild.")
    return ("VERIFIED FACTS (from NVD and CISA, trusted):\n" + "\n".join(lines) + "\n\n") if lines else ""


def _sentences(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text or "")
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if 40 <= len(x.strip()) <= 320]


def _pick(sents: list[str], pattern: str, used: set, n: int) -> list[str]:
    out = []
    for x in sents:
        if x not in used and re.search(pattern, x, re.I):
            out.append(x)
            used.add(x)
            if len(out) == n:
                break
    return out


def safe_segment(story: dict) -> dict:
    """Last-resort segment for a top critical story: built WITHOUT a model, only from verified metadata and
    sentences copied from the source text, so it cannot add an unsupported claim. Used when the writer or the
    fact-checker keeps failing, or when every LLM provider is down. The story is published instead of dropped."""
    sents, used = _sentences(story["text"]), set()
    title = story["title"].strip()
    cves = story.get("cves") or []
    kev = bool(story.get("kev"))
    cvss = story.get("cvss")
    headline = title if len(title) <= 70 else title[:67].rstrip() + "..."

    happened = sents[:3] or [story["text"][:300]]
    used.update(happened)
    who = _pick(sents, r"affect|version|product|user|customer|organi[sz]ation|vendor|device", used, 2)
    why = _pick(sents, r"attack|exploit|execut|denial|disclos|impact|risk|critical|severity|takeover", used, 2)
    todo = _pick(sents, r"patch|update|mitigat|upgrade|apply|recommend|workaround|fix", used, 2)

    why_lead = []
    if kev:
        why_lead.append("The US cyber agency CISA lists this flaw as exploited in the wild, so attackers are already using it.")
    if cvss:
        why_lead.append(f"The NVD base score is {cvss} out of 10.")
    best_practice = ("Check whether you run the affected product, apply the vendor's fixes or mitigations, "
                     "and limit network exposure of the affected systems.")
    ids = (", ".join(cves) + ". ") if cves else ""
    seg = {
        "headline": headline,
        "severity": "Critical" if (kev or (cvss or 0) >= 9) else "High",
        "safe_fallback": True,
        "scenes": [
            {"kind": "what_happened", "title": "What happened",
             "bullets": [title[:60], f"Tracked as {cves[0]}" if cves else f"Reported by {story['source']}",
                         f"Published {story['published_label']}"],
             "narration": " ".join(happened) + (f" The flaw is tracked as {ids}".rstrip() if cves else "")},
            {"kind": "who_is_affected", "title": "Who is affected",
             "bullets": ["Products named in the advisory", "Check the versions you run", f"Source: {story['source']}"],
             "narration": " ".join(who) or "The affected products and versions are listed in the source advisory. "
                                           "Check them against the systems you run."},
            {"kind": "why_it_matters", "title": "Why it matters",
             "bullets": ["Known exploited by attackers" if kev else "Rated critical in the source",
                         f"NVD base score {cvss}" if cvss else "Impact is described in the source",
                         "Unpatched systems stay exposed"],
             "narration": " ".join(why_lead + why) or "The source rates this issue as critical, so unpatched systems stay exposed."},
            {"kind": "what_to_do", "title": "What you should do",
             "bullets": ["Check if you run the product", "Apply vendor fixes or mitigations", "Limit network exposure"],
             "narration": " ".join(todo + [best_practice])},
        ],
    }
    _validate_shape(seg)
    return seg


def build_story_en(story: dict) -> dict:
    """Write one story. Top critical stories are never rejected: after the normal attempts they get a repair pass
    (remove only the flagged claims) and finally a model-free safe segment."""
    critical = is_critical(story)
    source_text = _facts_block(story) + story["text"]
    title = story["title"]
    system = SYSTEM
    if is_update(story):
        if story.get("is_followup"):
            title = f"Follow-up to: {story.get('previous_title', '')} — {title}"
            context = ("This is a follow-up to a previously published story. Clearly explain only the new development "
                       "and why it changes the earlier situation. Do not repeat the original story as if it were new.")
        else:
            title = f"Update: {title}"
            context = ("This topic was covered earlier. Open the first scene with one short line such as 'Earlier we "
                       "covered this topic; here is what is new', then explain what is new without repeating the whole story.")
        source_text = "EDITORIAL CONTEXT: " + context + "\n\nSOURCE TEXT:\n" + source_text
        system += " Treat this item as an update to an earlier story; clearly label the development as an update."
    base_prompt = STORY_PROMPT.format(
        title=title, published=story["published_label"], source=story["source"], url=story["url"],
        cves=", ".join(story["cves"]) or "none", cvss=story.get("cvss") or "n/a",
        kev="YES" if story.get("kev") else "no", text=source_text)

    feedback, problems = "", []
    flagged = None                                      # (segment, issues) of the last draft that failed the fact-check
    attempts = MAX_ATTEMPTS + (1 if critical else 0)
    try:
        for attempt in range(attempts):
            seg = None
            try:
                seg = generate_json(base_prompt + feedback, system, temperature=0.2)
                _check_segment(seg, story, source_text)
                if attempt:
                    log.info("Story passed on regeneration: %s", story["title"][:70])
                return seg
            except LLMUnavailable:
                raise                                   # handled below (critical) or by main.py (others)
            except StoryRejected as ex:
                problems = [str(ex)]
                flagged = (seg, ex.issues) if (seg and ex.issues) else flagged
            except RuntimeError as ex:                  # e.g. model returned invalid JSON three times
                problems = [f"model error: {ex}"]
            log.info("Draft %d/%d rejected for '%s': %s", attempt + 1, attempts, story["title"][:60], problems[0][:300])
            feedback = ("\n\nYOUR PREVIOUS DRAFT WAS REJECTED FOR THIS REASON:\n" + problems[0] +
                        "\nWrite the segment again. Remove or correct every flagged claim so it matches the source text "
                        "exactly, and leave out any other detail you are not certain the source states.")
        if critical and flagged:                        # keep the good draft, cut only the flagged claims
            try:
                seg = generate_json(REPAIR_PROMPT.format(
                    issues="\n".join(f"- {i}" for i in flagged[1]), text=source_text,
                    segment=json.dumps(flagged[0], ensure_ascii=False)), SYSTEM, temperature=0.0)
                _check_segment(seg, story, source_text)
                log.info("Critical story passed after repairing flagged claims: %s", story["title"][:70])
                return seg
            except LLMUnavailable:
                raise
            except (StoryRejected, RuntimeError) as ex:
                log.info("Repair pass failed for '%s': %s", story["title"][:60], str(ex)[:200])
    except LLMUnavailable as ex:
        if not critical:
            raise
        log.warning("LLM unavailable for critical story '%s' (%s); using the safe segment", story["title"][:60], str(ex)[:120])
    if critical:
        log.warning("Critical story kept with the safe segment (built only from verified facts): %s", story["title"][:70])
        return safe_segment(story)
    raise StoryRejected(f"rejected after {attempts} attempts: {problems[0]}")


# ---- Static intro/outro (no LLM, no hallucination risk) -------------------------------------------------------


def date_label(lang: str, d) -> str:
    return d.strftime("%d %B %Y")


def _tag(story: dict) -> str:
    return " (Update)" if is_update(story) else ""


def agenda_items(stories: list[dict]) -> list[str]:
    """'Story 1: headline (Update)' lines used by the intro slide, the description and the outro."""
    return [f"Story {i + 1}: {s['en']['headline']}{_tag(s)}" for i, s in enumerate(stories)]


def build_scenes(lang: str, stories: list[dict], d) -> list[dict]:
    """Flatten verified English stories into an ordered scene list:
    intro (agenda) -> for each story: title card + 4 scenes -> outro (recap)."""
    dl, n = date_label("en", d), len(stories)
    items = agenda_items(stories)
    spoken = " ".join(f"Story {i + 1}{', an update' if is_update(s) else ''}: {s['en']['headline']}." for i, s in enumerate(stories))
    intro = (f"Welcome to the Daily Cybersecurity Digest for {dl}. Things we are covering today. "
             f"{'One story' if n == 1 else f'{n} stories'}. {spoken} "
             "Each story has four parts: what happened, who is affected, why it matters, and what you should do. "
             "The script for this video was prepared with AI assistance, and every story's sources are listed "
             "in the description.")
    scenes = [{"kind": "intro", "title": "Things we are covering today", "bullets": items[:7], "narration": intro,
               "story_idx": None, "severity": None, "source": None, "compact": True}]
    for i, story in enumerate(stories):
        seg = story["en"]
        upd = is_update(story)
        # title card: tells the viewer exactly where a story starts (also becomes the YouTube chapter)
        scenes.append({"kind": "story_title", "title": f"Story {i + 1} of {n}",
                       "bullets": [seg["headline"]] + (["Update to an earlier story"] if upd else []),
                       "narration": f"Story {i + 1} of {n}{', an update' if upd else ''}. {seg['headline']}.",
                       "headline": "", "story_idx": i, "severity": seg["severity"], "source": None})
        for scene in seg["scenes"]:
            scenes.append({**scene, "headline": f"Story {i + 1} of {n} · {seg['headline']}{_tag(story)}",
                           "story_idx": i, "severity": seg["severity"],
                           "source": f'{story["source"]} · {story["published_label"]}'})
    # outro: recap the topics, then the first action of each story (already fact-checked bullets)
    actions = []
    for i, story in enumerate(stories):
        todo = next((sc for sc in story["en"]["scenes"] if sc["kind"] == "what_to_do"), None)
        if todo and todo.get("bullets"):
            actions.append((i + 1, todo["bullets"][0].rstrip(". ")))
    outro = ("That's everything for today. " + spoken + " Before you go: " +
             " ".join(f"For story {no}: {a}." for no, a in actions[:4]) +
             " Sources are listed in the description. See you tomorrow.")
    scenes.append({"kind": "outro", "title": "Today's recap",
                   "bullets": [f"Story {no}: {a}" for no, a in actions[:4]] or ["Patch promptly", "Limit exposure"],
                   "narration": outro, "story_idx": None, "severity": None, "source": None, "compact": True})
    return scenes
