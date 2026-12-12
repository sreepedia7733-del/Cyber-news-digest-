"""Weekly threat-actor report (runs on Sundays).  python -m src.threat.report [--dry-run] [--skip-upload]

Pipeline: collect last week's vendor/government research -> match articles to tracked threat actors (aliases) ->
for each active actor write a short source-grounded segment, fact-checked against the articles -> video -> YouTube.
Attribution is only ever stated as "reported by <source>"; segments that the fact-check rejects are dropped.
"""
import argparse
import json
import re
import sys
import traceback
from datetime import timedelta
from pathlib import Path

from .. import notify
from ..ai import gemini_assets, llm
from ..ai.llm import LLMUnavailable, generate_json
from ..ai.scripts import CHECK_PROMPT, StoryRejected
from ..audio import tts
from ..news.fetch import collect_items, fetch_article
from ..utils import ROOT, load_yaml, log, media_duration, now_ist, settings, setup_logging
from ..video import scenes as video_scenes
from ..video.endcard import end_card
from ..video.render import render_video
from ..youtube import upload

SYSTEM = ("You are a careful threat-intelligence writer for a weekly YouTube explainer. Use ONLY facts present in "
          "the labelled source texts. Never invent CVE IDs, malware names, victims, numbers, dates or attribution. "
          "Paraphrase fully; never copy sentences. STYLE: sound like a sharp, engaging explainer host; open with a hook "
          "on why this group's activity matters, use short vivid sentences and concrete source-backed details, no hype.")

KINDS = ["what_happened", "who_is_affected", "what_to_do"]
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.I)

ACTOR_PROMPT = """Write one threat-actor segment for a weekly spoken video.

THREAT ACTOR: {name}   (also reported as: {aliases})

SOURCE TEXTS (each is labelled with its publisher; every claim must come from these)
{text}

Return JSON exactly in this shape:
{{
  "headline": "<=70 chars on-screen headline about this group's activity",
  "scenes": [
    {{"kind": "what_happened",   "title": "This week's activity", "bullets": ["<=9 words", "...", "..."], "narration": "70-95 words"}},
    {{"kind": "who_is_affected", "title": "Targets and tools",    "bullets": ["..."], "narration": "70-95 words"}},
    {{"kind": "what_to_do",      "title": "Defender takeaways",   "bullets": ["..."], "narration": "60-85 words"}}
  ]
}}
Rules: 3 bullets per scene; plain spoken English, no URLs, markdown or emojis.

ACCURACY RULES (every claim is fact-checked against the sources; unsupported claims get the segment rejected):
- ATTRIBUTION: name the reporting source for attribution claims ("Microsoft reports...", "according to ESET...").
  Never state that this group is behind an attack as established fact unless the source says so plainly; if the
  source says "likely", "suspected" or "linked to", keep that wording.
- Do not add victims, countries, sectors, tools, malware names, CVE IDs, counts or dates that are not in the sources.
- Keep quantities and scope exact. Do not add impact the source does not state.
- Do not mix up two different groups; only describe activity the sources tie to {name}.
- Defender takeaways must come from the sources or be standard best practice (patching, MFA, monitoring).
- When unsure, leave the detail out. A shorter accurate segment is better than a fuller one with a guess."""


def load_actors() -> list[dict]:
    actors = []
    for a in load_yaml("config/threat_actors.yaml")["actors"]:
        pats = [re.compile(r"(?<![A-Za-z0-9])" + re.escape(str(al)) + r"(?![A-Za-z0-9])", re.I) for al in a["aliases"]]
        actors.append({**a, "patterns": pats})
    return actors


def group_by_actor(items: list[dict], actors: list[dict]) -> dict[str, list[dict]]:
    """An article belongs to an actor if its title names one of the aliases, or its summary does at least twice."""
    groups: dict[str, list[dict]] = {}
    for it in items:
        for a in actors:
            in_title = any(p.search(it["title"]) for p in a["patterns"])
            in_summary = sum(len(p.findall(it["summary"])) for p in a["patterns"]) >= 2
            if in_title or in_summary:
                groups.setdefault(a["name"], []).append(it)
    for name, its in groups.items():       # same article can arrive from two feeds
        seen, uniq = set(), []
        for it in sorted(its, key=lambda x: (not x["primary"], -x["activity"].timestamp())):
            if it["url"] not in seen:
                seen.add(it["url"])
                uniq.append(it)
        groups[name] = uniq
    return groups


def week_end(d):
    """Report runs early Monday; the week it covers ended on Sunday."""
    return d - timedelta(days=1) if d.weekday() == 0 else d


def _label(dt) -> str:
    return dt.astimezone(now_ist().tzinfo).strftime("%d %b %Y")


def gather_texts(its: list[dict], tc: dict) -> tuple[str, list[dict]]:
    """Fetch up to `articles_per_actor` articles; return labelled combined text and the sources actually used."""
    parts, used = [], []
    for it in its[: tc["articles_per_actor"] + 2]:
        if len(used) >= tc["articles_per_actor"]:
            break
        text, _meta = fetch_article(it)
        text = text or it["summary"]
        if len(text) < 300:
            continue
        parts.append(f"[SOURCE: {it['source']} | published {_label(it['published'])} | {it['raw_url']}]\n"
                     f"{text[: tc['max_chars_per_article']]}")
        used.append({"name": it["source"], "url": it["raw_url"], "published_label": _label(it["published"])})
    return "\n\n".join(parts), used


def _check(seg: dict, source_text: str) -> None:
    scenes = seg.get("scenes", [])
    if [s.get("kind") for s in scenes] != KINDS or not seg.get("headline"):
        raise StoryRejected("scene structure wrong")
    for s in scenes:
        if not (3 <= len(s.get("bullets", [])) <= 4) or not s.get("narration", "").strip():
            raise StoryRejected("bullets/narration missing")
    blob = seg["headline"] + " " + " ".join(s["narration"] + " " + " ".join(s["bullets"]) for s in scenes)
    bad = {c.upper() for c in CVE_RE.findall(blob)} - {c.upper() for c in CVE_RE.findall(source_text)}
    if bad:
        raise StoryRejected(f"CVE ids not in the sources: {sorted(bad)}; remove them")
    words = sum(len(s["narration"].split()) for s in scenes)
    if not 150 <= words <= 360:
        raise StoryRejected(f"narration length {words} words is out of range; it must be 150-360 words in total")
    verdict = generate_json(CHECK_PROMPT.format(text=source_text, segment=json.dumps(seg, ensure_ascii=False)),
                            SYSTEM, temperature=0.0, role="check")
    if not verdict.get("ok"):
        raise StoryRejected(f"fact-check failed: {verdict.get('issues')}")


def build_actor_segment(actor: dict, source_text: str) -> dict:
    base = ACTOR_PROMPT.format(name=actor["name"], aliases=", ".join(map(str, actor["aliases"])), text=source_text)
    feedback = ""
    for attempt in range(2):
        try:
            seg = generate_json(base + feedback, SYSTEM, temperature=0.2)
            _check(seg, source_text)
            return seg
        except LLMUnavailable:
            raise
        except (StoryRejected, RuntimeError) as ex:
            problem = str(ex)
        log.info("Draft %d/2 rejected for %s: %s", attempt + 1, actor["name"], problem[:300])
        feedback = ("\n\nYOUR PREVIOUS DRAFT WAS REJECTED FOR THIS REASON:\n" + problem +
                    "\nWrite it again. Remove or correct every flagged claim so it matches the sources exactly.")
    raise StoryRejected(f"rejected after 2 attempts: {problem}")


def build_scenes(segments: list[dict], quiet: list[str], d, tc: dict) -> list[dict]:
    dl = d.strftime("%d %B %Y")
    names = [s["actor"]["name"] for s in segments]
    spoken = ", ".join(names[:-1]) + (" and " if len(names) > 1 else "") + names[-1]
    intro = (f"Welcome to the {tc['brand'].title()} for the week ending {dl}. This week we cover {len(names)} "
             f"threat actors with newly reported activity: {spoken}. Everything here is as reported by the named "
             "security vendors and agencies, and attribution can change as investigations continue. The script was "
             "prepared with AI assistance, and every source is listed in the description.")
    scenes = [{"kind": "intro", "title": "Threat actors this week", "bullets": names[:7], "narration": intro,
               "story_idx": None, "severity": None, "source": None}]
    for i, s in enumerate(segments):
        srcs = ", ".join(dict.fromkeys(x["name"] for x in s["sources"]))
        for sc in s["seg"]["scenes"]:
            scenes.append({**sc, "headline": s["seg"]["headline"], "story_idx": i, "severity": None,
                           "source": f"{srcs} · week ending {dl}"})
    if quiet:
        scenes.append({"kind": "quiet", "title": "Quiet this week", "bullets": quiet[:6],
                       "narration": "No newly reported activity was found this week in the sources we monitor for: "
                                    + ", ".join(quiet[:8]) + ". That does not mean these groups are inactive, only "
                                    "that nothing new was published.",
                       "story_idx": None, "severity": None, "source": None})
    scenes.append({"kind": "outro", "title": "Stay safe this week", "bullets": [
        "Patch exposed systems", "Enable MFA", "Hunt for reported indicators"],
        "narration": "That's the weekly threat actor report. Keep systems patched, use multi-factor authentication, "
                     "and check your logs against the indicators the vendors publish.",
        "story_idx": None, "severity": None, "source": None})
    scenes.append(end_card("weekly"))
    return scenes


def build_description(segments, scenes, offsets, d, tc) -> str:
    def ts(sec):
        sec = int(sec)
        return f"{sec // 60:02}:{sec % 60:02}"
    lines = [f"{tc['brand'].title()} - week ending {d.strftime('%d %B %Y')}.",
             "Activity is summarised as reported by the named security vendors and agencies; attribution may change.",
             "", "Chapters", "00:00 Overview"]
    first = {}
    for sc, off in zip(scenes, offsets):
        if sc["story_idx"] is not None and sc["story_idx"] not in first:
            first[sc["story_idx"]] = off
    for i, s in enumerate(segments):
        lines.append(f"{ts(first.get(i, 0))} {s['actor']['name']}")
    lines += ["", "Sources"]
    for s in segments:
        lines.append(f"{s['actor']['name']}:")
        lines += [f"- {x['name']}: {x['url']}" for x in s["sources"]]
    lines += ["", "AI-assisted narration. Not a substitute for your own threat-intelligence feeds."]
    return "\n".join(lines)[:4900]


def _log_tail(out_dir: Path, n: int = 80) -> str:
    try:
        return "\n".join((out_dir / "run.log").read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "(no run.log)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="build everything, upload nothing")
    ap.add_argument("--skip-upload", action="store_true")
    args = ap.parse_args()

    cfg = settings()
    tc = cfg["threat"]
    d = now_ist().date()
    wk = week_end(d)                                      # date shown in the video
    out_dir = ROOT / "out" / f"threat-{d.isoformat()}"
    setup_logging(out_dir / "run.log")
    video_scenes.LABELS["en"]["brand"] = tc["brand"]        # on-screen header for this video series
    try:
        actors = load_actors()
        feeds = load_yaml("config/feeds.yaml")["feeds"] + load_yaml("config/threat_feeds.yaml")["feeds"]
        items = collect_items(feeds, tc["window_hours"])
        groups = group_by_actor(items, actors)
        log.info("%d items -> %d tracked actors with reported activity", len(items), len(groups))
        if not groups:
            msg = f"Weekly Threat Actor Report {d}: no tracked actor appeared in the monitored feeds this week. No video."
            log.warning(msg)
            notify.send_email("NOTICE: weekly threat report skipped (no activity)", msg, attachments=[out_dir / "run.log"])
            return 0

        ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        by_name = {a["name"]: a for a in actors}
        segments, issues = [], []
        for name, its in ranked:
            if len(segments) >= tc["max_actors"]:
                break
            actor = by_name[name]
            try:
                text, used = gather_texts(its, tc)
                if not used:
                    issues.append(f"{name}: no usable article text")
                    continue
                seg = build_actor_segment(actor, text)
                segments.append({"actor": actor, "seg": seg, "sources": used})
                log.info("ACCEPTED: %s (%d sources)", name, len(used))
            except LLMUnavailable as ex:
                issues.append(f"LLM unavailable, stopped after {len(segments)} actors: {str(ex)[:300]}")
                log.error("%s", issues[-1])
                break
            except StoryRejected as ex:
                issues.append(f"{name} rejected: {ex}")
                log.warning("%s", issues[-1])
            except Exception as ex:
                issues.append(f"{name} failed: {type(ex).__name__}: {str(ex)[:200]}")
                log.exception("%s", issues[-1])

        if len(segments) < tc["min_actors"]:
            message = f"VALIDATION ALERT: Weekly Threat Report {d}: only {len(segments)} verified actors (minimum {tc['min_actors']}). No video produced."
            log.error(message)
            notify.send_email("WARNING: Weekly threat report validation failed",
                              message + "\n\n" + "\n".join(issues) + "\n\n--- last log lines ---\n" + _log_tail(out_dir),
                              attachments=[out_dir / "run.log"])
            return 1

        covered = {s["actor"]["name"] for s in segments}
        quiet = [a["name"] for a in actors if a["name"] not in groups and a["name"] not in covered]
        scenes = build_scenes(segments, quiet, wk, tc)
        wd = out_dir / "en"
        wd.mkdir(parents=True, exist_ok=True)
        (wd / "script.json").write_text(json.dumps(scenes, ensure_ascii=False, indent=1), encoding="utf-8")

        audio_paths, durations = [], []
        for i, sc in enumerate(scenes):
            p = wd / f"a_{i:03d}.mp3"
            durations.append(tts.synth(sc["narration"], "en", str(p)))
            audio_paths.append(p)
        pad = cfg["video"]["scene_pad_seconds"]
        srt, offsets = tts.build_srt(scenes, durations, pad)
        srt_path = wd / "subtitles_en.srt"
        srt_path.write_text(srt, encoding="utf-8")

        headline = segments[0]["seg"]["headline"]
        mp4 = wd / "digest_en.mp4"
        thumb_bg = gemini_assets.make_thumbnail_background(headline, tc["brand"].title(), wd)
        thumb = render_video(scenes, audio_paths, durations, "en", wk.strftime("%d %B %Y"), wd, srt_path, mp4,
                             headline, None, thumb_bg)
        for a in audio_paths:
            a.unlink(missing_ok=True)

        problems = []
        if not mp4.exists() or mp4.stat().st_size < 1_000_000:
            problems.append("MP4 missing or suspiciously small")
        else:
            minutes = media_duration(mp4) / 60
            if not tc["min_minutes"] <= minutes <= tc["max_minutes"]:
                problems.append(f"duration {minutes:.1f} min outside {tc['min_minutes']}-{tc['max_minutes']} min")

        title = f"{tc['brand'].title()} | {wk.strftime('%d %b %Y')} | {headline}"
        title = title if len(title) <= 100 else title[:97].rstrip() + "..."
        desc = build_description(segments, scenes, offsets, wk, tc)
        tags = list(tc["base_tags"]) + [s["actor"]["name"].split(" (")[0] for s in segments]
        heads = [s["seg"]["headline"] for s in segments]
        title = gemini_assets.make_title(title, heads, tc["brand"].title(), wk.strftime("%d %b %Y"))
        hashtags, extra_tags = gemini_assets.make_hashtags(heads, tc["brand"].title())
        desc = gemini_assets.apply_hashtags(desc, hashtags)
        tags = gemini_assets.merge_tags(tags, extra_tags)
        (wd / "metadata.json").write_text(json.dumps({"title": title, "description": desc, "tags": tags,
                                                      "problems": problems}, ensure_ascii=False, indent=1), encoding="utf-8")
        report = [f"Actors covered: {', '.join(sorted(covered))}", f"Quiet: {len(quiet)} tracked groups"]
        if args.dry_run or args.skip_upload:
            log.info("dry run: skipping upload. Problems: %s", problems or "none")
        else:
            publish_at = None if problems else upload.next_publish_time(tc["publish_time_ist"])
            vid = upload.upload(str(mp4), str(thumb), str(srt_path), title, desc, tags,
                                cfg["youtube"]["language_codes"]["en"], cfg["youtube"]["category_id"], publish_at)
            report.append(f"https://youtu.be/{vid} " + (f"scheduled {publish_at.astimezone().isoformat()}" if publish_at
                                                         else "PRIVATE (needs review)"))
        if problems:
            report.append("Quality issues: " + "; ".join(problems))
        text = (("DRY RUN complete" if args.dry_run else "Weekly threat actor report") + f" {d}\n"
                + "LLM calls - " + ", ".join(f"{k}: {v}" for k, v in llm.USAGE.items()) + "\n" + "\n".join(report))
        notify.send(text, subject=f"Weekly Threat Actor Report - {d}")
        if issues:
            notify.send_email("WARNING: weekly threat report validation issues", f"{d}\n\n" + "\n".join(issues))
        return 0
    except Exception as ex:
        log.error("Weekly threat pipeline failed: %s", traceback.format_exc())
        notify.send_email(f"ALERT: Weekly threat report failed - {str(ex)[:80]}",
                          f"Weekly threat report FAILED {d}: {ex}\n\n{traceback.format_exc()}\n--- last log lines ---\n{_log_tail(out_dir)}",
                          attachments=[out_dir / "run.log"])
        return 1


if __name__ == "__main__":
    sys.exit(main())
