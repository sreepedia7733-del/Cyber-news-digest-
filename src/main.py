"""Pipeline orchestrator.  python -m src.main [--dry-run] [--skip-upload] [--resume]"""
import argparse
import json
import sys
import traceback
import logging
from datetime import date, datetime
from pathlib import Path

from . import notify
from .ai import scripts
from .ai.scripts import StoryRejected
from .ai import llm
from .audio import tts
from .news.fetch import get_followup_candidates, get_top_stories
from .news.gpt_gather import gather_with_chatgpt
from .news.sheet import SheetStore
from .podcast import publish as podcast
from .ai import review
from .utils import ROOT, load_state, log, media_duration, now_ist, save_state, settings, setup_logging
from .video.render import render_video
from .youtube import metadata, upload


def _build_video(lang, stories, d, wd: Path, cfg):
    """Narration, video, quality gate and YouTube metadata. Returns (mp4, thumb, srt, title, desc, tags, problems)."""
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
    if not mp4.exists() or mp4.stat().st_size < 1_000_000:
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
    return mp4, thumb, srt_path, title, desc, tags, problems


def build_language(lang, stories, d, out_dir: Path, cfg, args, sheet=None, ckpt=None):
    lang = "en"
    wd = out_dir / lang
    wd.mkdir(parents=True, exist_ok=True)
    mp4, thumb = wd / f"digest_{lang}.mp4", wd / "thumb.png"
    srt_path, meta_path = wd / f"subtitles_{lang}.srt", wd / "metadata.json"

    token_file = wd / "checkpoint.token"      # which saved run this video was built from
    if (args.resume and ckpt and all(f.exists() for f in (mp4, thumb, srt_path, meta_path, token_file))
            and token_file.read_text().strip() == ckpt["token"]):
        # metadata.json is written last, so it only exists once the whole video is finished
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        title, desc, tags, problems = meta["title"], meta["description"], meta["tags"], meta["problems"]
        log.info("[%s] RESUME: reusing the video finished by the earlier attempt (no narration or rendering)", lang)
    else:
        mp4, thumb, srt_path, title, desc, tags, problems = _build_video(lang, stories, d, wd, cfg)
        if ckpt:
            token_file.write_text(ckpt["token"])

    if args.dry_run or args.skip_upload:
        log.info("[%s] dry run: skipping upload. Problems: %s", lang, problems or "none")
        return None, problems

    receipt = (ckpt or {}).get("upload")      # present when the earlier attempt already uploaded this video
    if receipt:
        vid = receipt["video_id"]
        publish_at = datetime.fromisoformat(receipt["publish_at"]) if receipt.get("publish_at") else None
        log.info("[%s] RESUME: the earlier attempt already uploaded video %s; not uploading again", lang, vid)
    else:
        publish_at = None if problems else upload.next_publish_time(cfg["publish_time_ist"].strip())
        vid = upload.upload(str(mp4), str(thumb), str(srt_path), title, desc, tags,
                            cfg["youtube"]["language_codes"][lang], cfg["youtube"]["category_id"], publish_at)
        if sheet and ckpt:
            try:
                sheet.save_upload(ckpt["date"], ckpt["token"],
                                  {"video_id": vid, "publish_at": publish_at.isoformat() if publish_at else None})
            except Exception as ex:
                log.warning("Could not save the upload receipt to the sheet: %s", str(ex)[:200])
    if not problems:
        try:    # the podcast must never sink the YouTube run
            podcast.publish(mp4, thumb, title, desc, d, cfg)
        except Exception as ex:
            log.warning("Podcast publish failed: %s: %s", type(ex).__name__, str(ex)[:300])
    return (vid, publish_at), problems


def _log_tail(out_dir: Path, n: int = 80) -> str:
    try:
        return "\n".join((out_dir / "run.log").read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "(no run.log)"


def gather_stories(cfg, state, d, out_dir: Path, sheet):
    """Stages 1-3: gather the news, review it, write the story scripts. Returns (stories, validation_issues, sheet),
    or None when too few verified stories were found (an alert e-mail has been sent)."""
    # First look for developments to stories published during the previous 30 days.
    followup_candidates = get_followup_candidates(cfg, state)
    followups, followup_urls = [], set()
    validation_issues = []
    for candidate in followup_candidates:
        followup_urls.add(candidate["canonical_url"])
        try:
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
            item["en"] = scripts.build_story_en(item)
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
    today = d.isoformat()
    try:
        if sheet:
            sheet.append_gathered(today, candidates)
    except Exception as ex:
        log.warning("Google Sheet save failed (%s); continuing without it", str(ex)[:200])
        sheet = None

    # ---- Stage 2: Gemini reviews and cross-checks the gathered news against previous news
    previous = []
    try:
        previous = sheet.read_recent(30) if sheet else []
    except Exception as ex:
        log.warning("Could not read previous news from the sheet (%s)", str(ex)[:200])
    known = {p["id"] for p in previous}
    previous += [{"id": k, "title": v.get("title", ""), "summary": (v.get("summary") or "")[:300],
                  "date": str(v.get("first_published", ""))[:10]}
                 for k, v in state.get("stories", {}).items() if k not in known and v.get("title")]
    candidates = review.review_candidates(candidates, previous, cfg, sheet, today)
    # ---- Stage 3 (below): Gemini summarises the reviewed stories into the day's script
    stories = list(followups)
    for s in candidates:
        if len(stories) >= cfg["news"]["max_stories"]:
            break
        try:
            s["en"] = scripts.build_story_en(s)
            stories.append(s)
            log.info("ACCEPTED: %s", s["title"][:80])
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
        return None
    (out_dir / "stories.json").write_text(json.dumps(stories, ensure_ascii=False, indent=1, default=str),
                                          encoding="utf-8")
    return stories, validation_issues, sheet


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="build everything, upload nothing")
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--resume", action="store_true",
                    help="continue an earlier attempt: reuse the stories saved in the Google Sheet and any finished video")
    args = ap.parse_args()

    cfg = settings()
    setup_logging()                      # console first; run.log is attached below, once the run's date is known
    real_run = not (args.dry_run or args.skip_upload)
    sheet = SheetStore.from_env()        # None when not configured or unreachable
    ckpt = None
    if args.resume and real_run:
        try:
            ckpt = sheet.load_checkpoint() if sheet else None
        except Exception as ex:
            log.warning("Could not read the run checkpoint from the sheet (%s); starting from the beginning", str(ex)[:200])
        if ckpt is None:
            log.info("RESUME requested, but there is no unfinished checkpoint; running from the beginning")
    d = date.fromisoformat(ckpt["date"]) if ckpt else now_ist().date()
    today = d.isoformat()
    out_dir = ROOT / "out" / today
    out_dir.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(out_dir / "run.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(fh)
    langs = ["en"]
    state = load_state()

    try:
        if ckpt:
            stories = ckpt["stories"]
            validation_issues = ckpt["validation_issues"]
            (out_dir / "stories.json").write_text(json.dumps(stories, ensure_ascii=False, indent=1, default=str),
                                                  encoding="utf-8")
            log.info("RESUME: continuing run %s from the Google Sheet checkpoint: %d stories were already gathered, "
                     "reviewed and scripted, so news gathering is skipped", ckpt["token"], len(stories))
        else:
            gathered = gather_stories(cfg, state, d, out_dir, sheet)
            if gathered is None:
                return 1
            stories, validation_issues, sheet = gathered
            if sheet and real_run:
                try:
                    ckpt = sheet.save_checkpoint(today, stories, validation_issues)
                except Exception as ex:
                    log.warning("Could not save the run checkpoint to the sheet (%s); a rerun would start over",
                                str(ex)[:200])
        report = []
        for lang in langs:
            result, problems = build_language(lang, stories, d, out_dir, cfg, args, sheet, ckpt)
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
                if ckpt:      # the run is complete: a later rerun must not resume it
                    try:
                        sheet.mark_checkpoint_done(today, ckpt["token"])
                    except Exception as ex:
                        log.warning("Could not mark the run checkpoint as done: %s", str(ex)[:200])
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