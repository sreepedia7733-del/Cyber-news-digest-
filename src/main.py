"""Pipeline orchestrator.  python -m src.main [--dry-run] [English-only] [--skip-upload]"""
import argparse
import json
import sys
import traceback
from pathlib import Path

from . import notify
from .ai import scripts
from .ai.scripts import StoryRejected
from .ai import llm
from .audio import tts
from .news.fetch import get_followup_candidates, get_top_stories
from .news.gpt_gather import gather_with_chatgpt
from .news.sheet import SheetStore
from .ai import review
from .story_cache import StoryCache, text_hash
from .utils import ROOT, load_state, log, media_duration, now_ist, save_state, settings, setup_logging
from .video.render import render_video
from .youtube import metadata, upload


def build_language(lang, stories, d, out_dir: Path, cfg, args, state_urls):
    lang = "en"
    wd = out_dir / lang
    wd.mkdir(parents=True, exist_ok=True)
    scenes = scripts.build_scenes(lang, stories, d)
    (wd / "script.json").write_text(json.dumps(scenes, ensure_ascii=False, indent=1), encoding="utf-8")

    audio_paths, durations = [], []
    for i, sc in enumerate(scenes):
        p = wd / f"a_{i:03d}.mp3"
        durations.append(tts.synth(sc["narration"], lang, str(p)))
        audio_paths.append(p)
    pad = cfg["video"]["scene_pad_seconds"]
    srt, offsets = tts.build_srt(scenes, durations, pad)
    srt_path = wd / f"subtitles_{lang}.srt"
    srt_path.write_text(srt, encoding="utf-8")
    total_min = (sum(durations) + pad * len(durations)) / 60
    log.info("[%s] narration length %.1f min", lang, total_min)

    mp4 = wd / f"digest_{lang}.mp4"
    top = stories[0]
    thumb = render_video(scenes, audio_paths, durations, lang, scripts.date_label(lang, d), wd, srt_path, mp4,
                         top[lang]["headline"], top[lang]["severity"])
    for a in audio_paths:
        a.unlink(missing_ok=True)

    # ---- quality gate ----
    q = cfg["quality"]
    problems = []
    if not mp4.exists() or mp4.stat().st_size < 5_000_000:
        problems.append("MP4 missing or suspiciously small")
    else:
        vid_min = media_duration(mp4) / 60
        if not q["min_minutes"] <= vid_min <= q["max_minutes"]:
            problems.append(f"duration {vid_min:.1f} min outside {q['min_minutes']}-{q['max_minutes']} min")
    # first scene of each story = offsets of scenes whose story_idx changes
    story_offsets, seen = [], set()
    for sc, off in zip(scenes, offsets):
        if sc["story_idx"] is not None and sc["story_idx"] not in seen:
            seen.add(sc["story_idx"])
            story_offsets.append(off)

    title = metadata.build_title(cfg, lang, d, top[lang]["headline"])
    desc = metadata.build_description(lang, stories, story_offsets, d)
    tags = metadata.build_tags(cfg, stories)
    (wd / "metadata.json").write_text(json.dumps({"title": title, "description": desc, "tags": tags, "problems": problems},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
    if args.dry_run or args.skip_upload:
        log.info("[%s] dry run: skipping upload. Problems: %s", lang, problems or "none")
        return None, problems

    publish_at = None if problems else upload.next_publish_time(cfg["publish_time_ist"].strip())
    vid = upload.upload(str(mp4), str(thumb), str(srt_path), title, desc, tags,
                        cfg["youtube"]["language_codes"][lang], cfg["youtube"]["category_id"], publish_at)
    return (vid, publish_at), problems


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
    d = now_ist().date()
    out_dir = ROOT / "out" / d.isoformat()
    setup_logging(out_dir / "run.log")
    langs = ["en"]
    state = load_state()
    today = d.isoformat()
    cache = StoryCache(today)     # verdicts + fact-checked scripts already done today survive a retry

    try:
        # First look for developments to stories published during the previous 30 days.
        followup_candidates = get_followup_candidates(cfg, state)
        followups, followup_urls = [], set()
        validation_issues = []
        for candidate in followup_candidates:
            followup_urls.add(candidate["canonical_url"])
            fkey = f"fu:{candidate['story_id']}"
            fhash = text_hash(candidate["title"], candidate["text"])
            try:
                hit = cache.get_script(fkey, fhash)      # already validated AND fact-checked earlier today
                if hit:
                    verdict = {"material_update": True,
                               "update_summary": hit["meta"].get("update_summary", "Verified development")}
                else:
                    verdict = scripts.validate_followup(candidate)
                if not verdict.get("material_update"):
                    log.info("FOLLOW-UP REJECTED (%s): %s", verdict.get("reason", "not material"), candidate["title"][:80])
                    continue
                item = {
                    "id": candidate["story_id"], "title": candidate["title"], "url": candidate["url"],
                    "source": candidate["source"], "published_label": candidate["published_label"],
                    "sources": [{"name": candidate["source"], "url": candidate["url"],
                                 "published_label": candidate["published_label"]}],
                    "cves": candidate["cves"], "cvss": None, "epss": None, "kev": False,
                    "score": 0, "text": candidate["text"], "all_urls": candidate["all_urls"],
                    "is_followup": True, "previous_story_id": candidate["story_id"],
                    "previous_title": candidate["previous_title"],
                    "update_summary": verdict.get("update_summary", "Verified development"),
                }
                if hit:
                    item["en"] = hit["en"]
                    log.info("FOLLOW-UP script reused from earlier today: %s", candidate["title"][:70])
                else:
                    item["en"] = scripts.build_story_en(item)
                    cache.put_script(fkey, fhash, item["en"], {"update_summary": item["update_summary"]})   # save now
                followups.append(item)
                log.info("FOLLOW-UP ACCEPTED: %s -> %s", candidate["previous_title"][:55], candidate["title"][:70])
            except StoryRejected as ex:
                issue = f"Follow-up validation rejected '{candidate['title'][:80]}': {ex}"
                validation_issues.append(issue)
                log.warning("%s", issue)
            except llm.LLMUnavailable as ex:
                issue = f"LLM unavailable during follow-ups, skipping the rest: {str(ex)[:300]}"
                validation_issues.append(issue)
                log.error("%s", issue)
                break
            except Exception as ex:
                issue = f"Follow-up failed '{candidate['title'][:80]}': {type(ex).__name__}: {str(ex)[:200]}"
                validation_issues.append(issue)
                log.exception("%s", issue)

        # Give priority to follow-ups, but preserve slots for genuinely new stories.
        followups = followups[:cfg["news"]["max_stories"]]
        candidates = []
        if cfg["news"].get("gatherer", "chatgpt") == "chatgpt":
            try:
                candidates = gather_with_chatgpt(cfg, state, exclude_urls=followup_urls)
            except Exception as ex:
                log.warning("ChatGPT gathering failed (%s); using RSS feeds instead", str(ex)[:300])
        rss = get_top_stories(cfg, state, exclude_urls=followup_urls) \
            if len(candidates) < cfg["news"]["max_stories"] * 2 else []
        have = {c["url"] for c in candidates}
        candidates += [s for s in rss if s["url"] not in have]    # RSS tops up if ChatGPT returned too few

        # ---- Stage 1 done: save everything that was gathered to the Google Sheet (before any review)
        sheet = None
        try:
            sheet = SheetStore.from_env()
            if sheet:
                sheet.append_gathered(today, candidates)
        except Exception as ex:
            log.warning("Google Sheet save failed (%s); continuing without it", str(ex)[:200])
            sheet = None

        # ---- Stage 2: Gemini reviews and cross-checks the gathered news against previous news
        previous = []
        try:
            # exclude today: on a retry today's own verified rows must not count as "previously covered"
            previous = sheet.read_recent(30, exclude_day=today) if sheet else []
        except Exception as ex:
            log.warning("Could not read previous news from the sheet (%s)", str(ex)[:200])
        known = {p["id"] for p in previous}
        previous += [{"id": k, "title": v.get("title", ""), "summary": (v.get("summary") or "")[:300],
                      "date": str(v.get("first_published", ""))[:10]}
                     for k, v in state.get("stories", {}).items() if k not in known and v.get("title")]
        candidates = review.review_candidates(candidates, previous, cfg, sheet, today, cache)
        # ---- Stage 3 (below): Gemini summarises the reviewed stories into the day's script
        stories = list(followups)
        for s in candidates:
            if len(stories) >= cfg["news"]["max_stories"]:
                break
            try:
                shash = text_hash(s["title"], s["text"], s.get("update_summary", ""), s.get("previous_title", ""))
                hit = cache.get_script(s["id"], shash)
                if hit:
                    s["en"] = hit["en"]
                    log.info("ACCEPTED (script reused from earlier today): %s", s["title"][:80])
                else:
                    s["en"] = scripts.build_story_en(s)
                    cache.put_script(s["id"], shash, s["en"])     # saved the moment it passes the fact-check
                    log.info("ACCEPTED: %s", s["title"][:80])
                stories.append(s)
            except StoryRejected as ex:
                issue = f"New-story validation rejected '{s['title'][:80]}': {ex}"
                validation_issues.append(issue)
                log.warning("%s", issue)
            except llm.LLMUnavailable as ex:
                # Every provider is down/cooling: further stories would fail the same way. Stop and
                # keep what was already accepted instead of crashing the whole run.
                issue = f"LLM unavailable, stopped after {len(stories)} stories: {str(ex)[:300]}"
                validation_issues.append(issue)
                log.error("%s", issue)
                break
            except Exception as ex:   # one bad story must not sink the run
                issue = f"Story failed '{s['title'][:80]}': {type(ex).__name__}: {str(ex)[:200]}"
                validation_issues.append(issue)
                log.exception("%s", issue)
        if len(stories) < cfg["news"]["min_stories"]:
            message = (f"VALIDATION ALERT: Cyber Digest {d}: only {len(stories)} verified stories "
                       f"(minimum {cfg['news']['min_stories']}). No video produced.")
            log.error(message)
            notify.send_email("WARNING: Cyber Digest validation failed",
                              message + "\n\n" + "\n".join(validation_issues) + "\n\n--- last log lines ---\n" + _log_tail(out_dir),
                              attachments=[out_dir / "run.log"])
            return 1
        (out_dir / "stories.json").write_text(json.dumps(stories, ensure_ascii=False, indent=1, default=str),
                                              encoding="utf-8")
        report = []
        for lang in langs:
            result, problems = build_language(lang, stories, d, out_dir, cfg, args, state["urls"])
            if result:
                vid, when = result
                report.append(f"{lang.upper()}: https://youtu.be/{vid} " +
                              (f"scheduled {when.astimezone().isoformat()}" if when else "PRIVATE (needs review)"))
            if problems:
                report.append(f"{lang.upper()} quality issues: {'; '.join(problems)}")
        if not (args.dry_run or args.skip_upload):
            for s in stories:
                state["urls"] += s["all_urls"]
                state["cves"] += s["cves"]
                if s.get("is_followup"):
                    tracked = state.get("stories", {}).get(s["previous_story_id"], {})
                    tracked.setdefault("title", s.get("previous_title", ""))   # previous story may come from the sheet
                    tracked.setdefault("summary", "")
                    tracked.setdefault("urls", [])
                    tracked.setdefault("cves", [])
                    tracked.setdefault("first_published", d.isoformat())
                    tracked.setdefault("verified_updates", []).append({
                        "date": d.isoformat(), "title": s["title"], "summary": s.get("update_summary", ""),
                        "source": s["url"], "verified": True,
                    })
                    tracked["last_checked"] = d.isoformat()
                    tracked["last_updated"] = d.isoformat()
                    state.setdefault("stories", {})[s["previous_story_id"]] = tracked
                else:
                    state.setdefault("stories", {})[s["id"]] = {
                        "title": s["title"], "summary": s["text"][:1200], "urls": s["all_urls"],
                        "cves": s["cves"], "first_published": now_ist().isoformat(),
                        "last_checked": d.isoformat(), "last_updated": None, "verified_updates": [],
                    }
            save_state(state)
            if sheet:
                try:
                    sheet.mark_used(today, [s["id"] for s in stories])
                except Exception as ex:
                    log.warning("Could not mark stories as used in the sheet: %s", str(ex)[:200])
        report_text = (("DRY RUN complete" if args.dry_run else "Cyber Digest daily report") + f" {d}\n"
                       + f"Stories included: {len(stories)}\n"
                       + f"Verified follow-up updates: {sum(1 for s_ in stories if s_.get('is_followup'))}\n"
                       + f"Validation rejections: {len(validation_issues)}\n"
                       + "LLM calls - " + ", ".join(f"{k}: {v}" for k, v in llm.USAGE.items()) + "\n"
                       + "\n".join(report))
        notify.send(report_text, subject=f"Cyber Digest daily report - {d}")
        if validation_issues:
            notify.send_email("WARNING: Cyber Digest content validation issues",
                              f"{d} - Some candidate stories were rejected by validation.\n\n"
                              + "\n".join(validation_issues))
        return 0
    except Exception as ex:
        log.error("Pipeline failed: %s", traceback.format_exc())
        notify.send_email(f"ALERT: Cyber Digest pipeline failed - {str(ex)[:80]}",
                          f"Cyber Digest FAILED {d}: {ex}\n\n{traceback.format_exc()}\n--- last log lines ---\n{_log_tail(out_dir)}",
                          attachments=[out_dir / "run.log"])
        return 1


if __name__ == "__main__":
    sys.exit(main())