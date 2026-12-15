"""Weekly threat actor scripts: summarise -> source-grounded accuracy check (same pattern as scripts.py)."""
import json
import re

from ..utils import log
from .llm import LLMUnavailable, generate_json
from .scripts import CHECK_PROMPT, StoryRejected, _words

BRAND = "WEEKLY THREAT ACTOR REPORT"
ACTOR_KINDS = ["actor_profile", "actor_activity", "actor_tactics", "actor_defense"]
MAX_ATTEMPTS = 2

SYSTEM = ("You are a careful threat-intelligence writer for a weekly YouTube explainer. "
          "Use ONLY facts present in the supplied source text. Never invent names, aliases, CVE IDs, numbers, "
          "dates, victims or attribution. If something is unknown, leave it out. Paraphrase fully; never copy "
          "sentences.")

ACTOR_PROMPT = """Write one threat actor segment for a spoken weekly video.

THREAT ACTOR: {actor}   (type reported: {actor_type})
Verified CVEs mentioned in the sources: {cves}

SOURCE TEXTS (one or more articles from the past week)
{text}

Return JSON exactly in this shape:
{{
  "headline": "<=70 chars on-screen headline about this actor's behaviour this week",
  "scenes": [
    {{"kind": "actor_profile",  "title": "Who they are",            "bullets": ["<=9 words", "...", "..."], "narration": "80-110 words"}},
    {{"kind": "actor_activity", "title": "What they did this week", "bullets": ["..."], "narration": "80-110 words"}},
    {{"kind": "actor_tactics",  "title": "How they operate",        "bullets": ["..."], "narration": "80-110 words"}},
    {{"kind": "actor_defense",  "title": "How to defend",           "bullets": ["..."], "narration": "80-110 words"}}
  ]
}}
Rules: 3 bullets per scene; narration is plain spoken English for a general technical audience, no URLs, no
markdown, no emojis, no IP addresses, file hashes or domain names.

ACCURACY RULES (every claim is fact-checked against the source texts; unsupported claims get the segment rejected):
- Attribution: say who attributes activity to the actor ("researchers at X say", "the report links this to").
  Keep the source's confidence wording ("suspected", "likely", "assessed"). Never upgrade it to certainty.
- Name aliases, sponsors, home countries or motives ONLY if a source states them.
- Describe tactics, tools and malware only as the sources do. Do not add techniques, MITRE IDs or capabilities
  that are not stated.
- Keep quantities, victim counts, sectors, countries, dates and versions exact. Do not say "dozens" for "several".
- Do not claim impact, success or financial loss the sources do not state. Do not describe motive unless stated.
- If two sources disagree, leave the disputed detail out or say that the reports differ.
- how-to-defend advice must follow from the sources or be standard best practice (patching, MFA, monitoring,
  network segmentation, offline backups).
- When unsure, leave the detail out. A shorter accurate segment is better than a fuller one with a guess."""


def _source_blob(actor: dict) -> str:
    parts = []
    for i, a in enumerate(actor["articles"], 1):
        parts.append(f"SOURCE {i}: {a['source']} ({a['published_label']}) - {a['title']}\n{a['text'][:5500]}")
    return "\n\n".join(parts)


def _validate_shape(seg: dict) -> None:
    scenes = seg.get("scenes", [])
    if [s.get("kind") for s in scenes] != ACTOR_KINDS:
        raise StoryRejected("scene structure wrong")
    for s in scenes:
        if not (3 <= len(s.get("bullets", [])) <= 4) or not s.get("narration", "").strip():
            raise StoryRejected("bullets/narration missing")
    if not str(seg.get("headline", "")).strip():
        raise StoryRejected("headline missing")


def _check_segment(seg: dict, actor: dict, source_text: str) -> None:
    _validate_shape(seg)
    blob = " ".join([seg["headline"]] + [s["narration"] + " ".join(s["bullets"]) for s in seg["scenes"]])
    allowed = set(actor["cves"]) | {c.upper() for c in re.findall(r"CVE-\d{4}-\d{4,7}", source_text, re.I)}
    bad = {c.upper() for c in re.findall(r"CVE-\d{4}-\d{4,7}", blob, re.I)} - allowed
    if bad:
        raise StoryRejected(f"unverified CVE ids in script: {sorted(bad)}; remove them")
    total = sum(_words(s["narration"]) for s in seg["scenes"])
    if not 220 <= total <= 560:
        raise StoryRejected(f"narration length {total} words is out of range; it must be 220-560 words in total")
    verdict = generate_json(CHECK_PROMPT.format(text=source_text, segment=json.dumps(seg, ensure_ascii=False)),
                            SYSTEM, temperature=0.0, role="check")    # independent model cross-checks the writer
    if not verdict.get("ok"):
        raise StoryRejected(f"fact-check failed: {verdict.get('issues')}")


def build_actor_segment(actor: dict) -> dict:
    source_text = _source_blob(actor)
    base_prompt = ACTOR_PROMPT.format(actor=actor["actor"], actor_type=actor.get("actor_type", "other"),
                                      cves=", ".join(actor["cves"]) or "none", text=source_text)
    feedback, problems = "", []
    for attempt in range(MAX_ATTEMPTS):
        try:
            seg = generate_json(base_prompt + feedback, SYSTEM, temperature=0.2)
            _check_segment(seg, actor, source_text)
            if attempt:
                log.info("Actor passed on regeneration: %s", actor["actor"])
            return seg
        except LLMUnavailable:
            raise
        except StoryRejected as ex:
            problems = [str(ex)]
        except RuntimeError as ex:
            problems = [f"model error: {ex}"]
        log.info("Draft %d/%d rejected for '%s': %s", attempt + 1, MAX_ATTEMPTS, actor["actor"], problems[0][:300])
        feedback = ("\n\nYOUR PREVIOUS DRAFT WAS REJECTED FOR THIS REASON:\n" + problems[0] +
                    "\nWrite the segment again. Remove or correct every flagged claim so it matches the source texts "
                    "exactly, and leave out any other detail you are not certain the sources state.")
    raise StoryRejected(f"rejected after {MAX_ATTEMPTS} attempts: {problems[0]}")


def _join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def build_scenes(actors: list[dict], range_label: str) -> list[dict]:
    """Flatten verified actor segments into an ordered scene list (static intro/outro, no LLM)."""
    names = [a["actor"] for a in actors]
    intro = (f"Welcome to the Weekly Threat Actor Report for {range_label}. This week we look at "
             f"{len(actors)} threat actors with notable reported activity: {_join_names(names)}. "
             "The script for this video was prepared with AI assistance, and every source is listed "
             "in the description.")
    outro = ("That's the week in threat actor activity. Check your exposure to the tactics we covered, keep systems "
             "patched, enforce multi-factor authentication, and keep monitoring. See you next week.")
    scenes = [{"kind": "intro", "title": "This week's threat actors", "bullets": names[:7], "narration": intro,
               "story_idx": None, "severity": None, "source": None, "brand": BRAND}]
    for i, actor in enumerate(actors):
        seg = actor["script"]
        outlets = ", ".join(dict.fromkeys(a["source"] for a in actor["articles"]))
        for scene in seg["scenes"]:
            scenes.append({**scene, "headline": seg["headline"], "story_idx": i, "severity": None,
                           "source": outlets, "brand": BRAND})
    scenes.append({"kind": "outro", "title": "Stay ahead", "bullets": [
        "Patch promptly", "Enable MFA", "Monitor for these behaviours"], "narration": outro,
        "story_idx": None, "severity": None, "source": None, "brand": BRAND})
    return scenes
