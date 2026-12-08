"""Pipeline orchestrator, split into resumable phases (see checkpoint.py):

  1 gather -> 2 validate -> 3 summarize -> 4 content -> 5 video -> 6 publish

Every phase saves a checkpoint when it finishes. If a run fails, run the same job again: finished phases are loaded
from their checkpoints and the pipeline carries on from the phase that failed. Nothing is fetched, reviewed,
summarised, voiced or rendered twice, and a video that was already uploaded is never uploaded again.

  python -m src.main [--dry-run] [--skip-upload] [--restart] [--from-phase PHASE]
    --restart            ignore all checkpoints for today and start from news gathering
    --from-phase PHASE   redo PHASE and every phase after it (gather|validate|summarize|content|video|publish)
"""
import argparse
import json
import sys
import traceback
from pathlib import Path

from . import notify
from .ai import llm, review, scripts
from .ai.scripts import StoryRejected
from .audio import tts
from .board import write_board
from .checkpoint import PHASES, Checkpoints
from .news.fetch import get_followup_candidates, get_top_stories
from .news.gpt_gather import gather_news
from .news.sheet import SheetStore
from .utils import ROOT, load_state, log, media_duration, now_ist, save_state, settings, setup_logging
from .video.render import render_video
from .youtube import metadata, upload

LANG = "en"


class PipelineStop(Exception):
    """A phase finished without enough material to continue. Alert is sent; exit code 1."""


# ================================================================ phase 1: news gathering
def phase_gather(cfg, state, cp: Checkpoints, today: str, sheet):
    saved = cp.load("gather")
    if saved:
        log.info("PHASE 1/6 gather: resumed from checkpoint (%d stories, %d follow-up candidates)",
                 len(saved["candidates"]), len(saved["followup_candidates"]))
        return saved["followup_candidates"], saved["candidates"]
    log.info("PHASE 1/6 gather: running")
    # First look for developments to stories published during the previous 30 days.
    followup_candidates = get_followup_candidates(cfg, state)
    followup_urls = {c["canonical_url"] for c in followup_candidates}
    candidates = []
    if cfg["news"].get("gatherer", "chatgpt") == "chatgpt":
        try:
            candidates = gather_news(cfg, state, exclude_urls=followup_urls)      # ChatGPT, then Gemini
        except Exception as ex:
            log.warning("ChatGPT and Gemini gathering both failed (%s); using RSS feeds instead", str(ex)[:300])
    rss = get_top_stories(cfg, state, exclude_urls=followup_urls) \
        if len(candidates) < cfg["news"]["max_stories"] * 2 else []
    have = {c["url"] for c in candidates}
    candidates += [s for s in rss if s["url"] not in have]        # RSS tops up if the gatherers returned too few
    if not candidates and not followup_candidates:
        # Nothing is saved, so the next run gathers again instead of resuming from an empty result.
        raise RuntimeError("No news could be gathered (ChatGPT, Gemini and RSS all returned nothing)")
    if sheet:                                                       # save everything gathered, before any review
        try:
            sheet.append_gathered(today, candidates)
        except Exception as ex:
            log.warning("Google Sheet save failed (%s); continuing without it", str(ex)[:200])
    cp.save("gather", {"followup_candidates": followup_candidates, "candidates": candidates})
    return followup_candidates, candidates


# ================================================================ phase 2: validation & verification
def phase_validate(cfg, state, cp: Checkpoints, today: str, sheet, followup_candidates, candidates):
    saved = cp.load("validate") or {}
    if saved.get("result"):
        r = saved["result"]
        log.info("PHASE 2/6 validate: resumed from checkpoint (%d follow-ups, %d reviewed stories)",
                 len(r["followups"]), len(r["candidates"]))
        return r["followups"], r["candidates"], r["issues"]
    log.info("PHASE 2/6 validate: running (verdicts from an earlier attempt are reused)")
    fcache = saved.get("followup_cache", {})
    rcache = saved.get("review_cache", {})
    issues: list[str] = []
    complete = True

    def checkpoint_partial():
        cp.save("validate", {"followup_cache": fcache, "review_cache": rcache, "result": None})

    # ---- follow-ups: does the new article contain a material development of an earlier story?
    followups = []
    for cand in followup_candidates:
        key = f'{cand["story_id"]}|{cand["canonical_url"]}'
        try:
            verdict = fcache.get(key)
            if verdict is None:
                verdict = scripts.validate_followup(cand)
                fcache[key] = verdict
                checkpoint_partial()
        except llm.LLMUnavailable as ex:
            issues.append(f"LLM unavailable during follow-ups, skipping the rest: {str(ex)[:300]}")
            log.error("%s", issues[-1])
            complete = False
            break
        except Exception as ex:
            issues.append(f"Follow-up failed '{cand['title'][:80]}': {type(ex).__name__}: {str(ex)[:200]}")
            log.exception("%s", issues[-1])
            complete = False
            continue
        if not verdict.get("material_update"):
            log.info("FOLLOW-UP REJECTED (%s): %s", verdict.get("reason", "not material"), cand["title"][:80])
            continue
        followups.append({
            "id": cand["story_id"], "title": cand["title"], "url": cand["url"],
            "source": cand["source"], "published_label": cand["published_label"],
            "sources": [{"name": cand["source"], "url": cand["url"], "published_label": cand["published_label"]}],
            "cves": cand["cves"], "cvss": None, "epss": None, "kev": False,
            "score": 0, "text": cand["text"], "all_urls": cand["all_urls"],
            "is_followup": True, "previous_story_id": cand["story_id"], "previous_title": cand["previous_title"],
            "update_summary": verdict.get("update_summary", "Verified development"),
        })
    followups = followups[:cfg["news"]["max_stories"]]    # follow-ups first, but keep slots for genuinely new stories

    # ---- new stories: verify against their article, drop duplicates, link to earlier news
    previous = []
    try:
        previous = sheet.read_recent(30) if sheet else []
    except Exception as ex:
        log.warning("Could not read previous news from the sheet (%s)", str(ex)[:200])
    known = {p["id"] for p in previous}
    previous += [{"id": k, "title": v.get("title", ""), "summary": (v.get("summary") or "")[:300],
                  "date": str(v.get("first_published", ""))[:10]}
                 for k, v in state.get("stories", {}).items() if k not in known and v.get("title")]
    try:
        reviewed = review.review_candidates(candidates, previous, cfg, sheet, today, cache=rcache)
    finally:
        checkpoint_partial()
    max_review = int(cfg["news"].get("review_max", 16))
    if not all(c["id"] in rcache for c in candidates[:max_review]):
        complete = False                                  # some stories could not be reviewed (LLM down, errors)
    if any(v.get("verified") is True for k, v in rcache.items() if k != "_compare") and "_compare" not in rcache:
        complete = False                                  # duplicate/update check did not run

    result = {"followups": followups, "candidates": reviewed, "issues": issues}
    if complete:
        cp.save("validate", {"followup_cache": fcache, "review_cache": rcache, "result": result})
    else:
        log.warning("PHASE 2/6 validate: incomplete, continuing with what we have; a re-run reuses the verdicts "
                    "already obtained and only asks for the missing ones")
    return followups, reviewed, issues


# ================================================================ phase 3: summarise each story
def phase_summarize(cfg, cp: Checkpoints, followups, candidates, issues: list[str]):
    saved = cp.load("summarize") or {}
    if saved.get("complete"):
        log.info("PHASE 3/6 summarize: resumed from checkpoint (%d stories)", len(saved["stories"]))
        return saved["stories"]
    log.info("PHASE 3/6 summarize: running (%d summaries already done)", len(saved.get("stories", [])))
    stories = list(saved.get("stories", []))
    tried = set(saved.get("tried", []))
    want, minimum = cfg["news"]["max_stories"], cfg["news"]["min_stories"]

    def checkpoint(complete=False):
        cp.save("summarize", {"stories": stories, "tried": sorted(tried), "complete": complete})

    for s in followups + candidates:
        key = f'{s["id"]}|{s["url"]}'
        if len(stories) >= want:
            break
        if key in tried:
            continue
        try:
            s["en"] = scripts.build_story_en(s)
            stories.append(s)
            tried.add(key)
            log.info("ACCEPTED: %s", s["title"][:80])
        except StoryRejected as ex:
            tried.add(key)
            issues.append(f"{'Follow-up' if s.get('is_followup') else 'New-story'} validation rejected "
                          f"'{s['title'][:80]}': {ex}")
            log.warning("%s", issues[-1])
        except llm.LLMUnavailable as ex:
            # Every provider is down/cooling: further stories would fail the same way. Keep what is done.
            issues.append(f"LLM unavailable, stopped after {len(stories)} stories: {str(ex)[:300]}")
            log.error("%s", issues[-1])
            break
        except Exception as ex:                          # one bad story must not sink the run; retried on re-run
            issues.append(f"Story failed '{s['title'][:80]}': {type(ex).__name__}: {str(ex)[:200]}")
            log.exception("%s", issues[-1])
        checkpoint()

    if len(stories) < minimum:
        checkpoint()                                     # partial: a re-run carries on with the remaining stories
        raise PipelineStop(f"only {len(stories)} verified stories (minimum {minimum})")
    checkpoint(complete=True)                            # the story list is now frozen for the video
    return stories


# ================================================================ phase 4: content for the video
def phase_content(cfg, cp: Checkpoints, stories, d, wd: Path):
    saved = cp.load("content") or {}
    audio_ok = bool(saved.get("complete")) and all((wd / f"a_{i:03d}.mp3").exists()
                                                   for i in range(len(saved.get("scenes", []))))
    video = cp.load("video")
    video_ok = bool(video and video.get("complete") and (ROOT / video["mp4"]).exists())
    if saved.get("complete") and (audio_ok or video_ok):
        log.info("PHASE 4/6 content: resumed from checkpoint (%d scenes)", len(saved["scenes"]))
        return saved
    if saved.get("complete"):
        log.warning("PHASE 4/6 content: checkpoint found but its audio files are gone; rebuilding the audio")
        saved = {}
    log.info("PHASE 4/6 content: running")
    wd.mkdir(parents=True, exist_ok=True)
    scenes = scripts.build_scenes(LANG, stories, d)
    (wd / "script.json").write_text(json.dumps(scenes, ensure_ascii=False, indent=1), encoding="utf-8")
    durations = {int(k): v for k, v in (saved.get("durations") or {}).items()}
    for i, sc in enumerate(scenes):
        p = wd / f"a_{i:03d}.mp3"
        if i in durations and p.exists():
            continue                                     # voiced in an earlier attempt
        durations[i] = tts.synth(sc["narration"], LANG, str(p))
        cp.save("content", {"complete": False, "scenes": scenes, "durations": durations})
    dur_list = [durations[i] for i in range(len(scenes))]
    pad = cfg["video"]["scene_pad_seconds"]
    srt, offsets = tts.build_srt(scenes, dur_list, pad)
    srt_path = wd / f"subtitles_{LANG}.srt"
    srt_path.write_text(srt, encoding="utf-8")
    total_min = (sum(dur_list) + pad * len(dur_list)) / 60
    log.info("[%s] narration length %.1f min", LANG, total_min)

    story_offsets, seen = [], set()                      # first scene of each story
    for sc, off in zip(scenes, offsets):
        if sc["story_idx"] is not None and sc["story_idx"] not in seen:
            seen.add(sc["story_idx"])
            story_offsets.append(off)
    top = stories[0]
    data = {"complete": True, "scenes": scenes, "durations": durations, "srt": str(srt_path.relative_to(ROOT)),
            "title": metadata.build_title(cfg, LANG, d, top[LANG]["headline"]),
            "description": metadata.build_description(LANG, stories, story_offsets, d),
            "tags": metadata.build_tags(cfg, stories)}
    cp.save("content", data)
    return data


# ================================================================ phase 5: video creation
def phase_video(cfg, cp: Checkpoints, stories, content, d, wd: Path):
    saved = cp.load("video")
    if saved and saved.get("complete") and (ROOT / saved["mp4"]).exists():
        log.info("PHASE 5/6 video: resumed from checkpoint (%s)", saved["mp4"])
        return saved
    log.info("PHASE 5/6 video: running")
    scenes = content["scenes"]
    audio_paths = [wd / f"a_{i:03d}.mp3" for i in range(len(scenes))]
    durations = [content["durations"][str(i)] if str(i) in content["durations"] else content["durations"][i]
                 for i in range(len(scenes))]
    mp4 = wd / f"digest_{LANG}.mp4"
    top = stories[0]
    thumb = render_video(scenes, audio_paths, durations, LANG, scripts.date_label(LANG, d), wd,
                         ROOT / content["srt"], mp4, top[LANG]["headline"], top[LANG]["severity"])

    q = cfg["quality"]                                   # ---- quality gate
    problems = []
    if not mp4.exists() or mp4.stat().st_size < 5_000_000:
        problems.append("MP4 missing or suspiciously small")
    else:
        vid_min = media_duration(mp4) / 60
        if not q["min_minutes"] <= vid_min <= q["max_minutes"]:
            problems.append(f"duration {vid_min:.1f} min outside {q['min_minutes']}-{q['max_minutes']} min")
    data = {"complete": True, "mp4": str(mp4.relative_to(ROOT)), "thumb": str(Path(thumb).relative_to(ROOT)),
            "problems": problems}
    cp.save("video", data)
    for a in audio_paths:                                # narration audio is only needed until the MP4 exists
        a.unlink(missing_ok=True)
    (wd / "metadata.json").write_text(json.dumps({"title": content["title"], "description": content["description"],
                                                  "tags": content["tags"], "problems": problems},
                                                 ensure_ascii=False, indent=1), encoding="utf-8")
    return data


# ================================================================ phase 6: publish
def phase_publish(cfg, state, cp: Checkpoints, args, stories, content, video, d, today: str, sheet) -> list[str]:
    report = []
    if video["problems"]:
        report.append(f"{LANG.upper()} quality issues: {'; '.join(video['problems'])}")
    if args.dry_run or args.skip_upload:
        log.info("PHASE 6/6 publish: skipped (dry run). Problems: %s", video["problems"] or "none")
        return report

    pub = cp.load("publish")
    if pub and pub.get("video_id"):
        log.info("PHASE 6/6 publish: video %s was already uploaded in an earlier attempt; not uploading again",
                 pub["video_id"])
    else:
        log.info("PHASE 6/6 publish: uploading")
        publish_at = None if video["problems"] else upload.next_publish_time(cfg["publish_time_ist"].strip())
        vid = upload.upload(str(ROOT / video["mp4"]), str(ROOT / video["thumb"]), str(ROOT / content["srt"]),
                            content["title"], content["description"], content["tags"],
                            cfg["youtube"]["language_codes"][LANG], cfg["youtube"]["category_id"], publish_at)
        pub = {"video_id": vid, "publish_at": publish_at.isoformat() if publish_at else None, "finalized": False}
        cp.save("publish", pub)                          # written at once: a crash below must never re-upload
    when = f" scheduled {pub['publish_at']}" if pub.get("publish_at") else " PRIVATE (needs review)"
    report.insert(0, f"{LANG.upper()}: https://youtu.be/{pub['video_id']}{when}")

    if not pub.get("finalized"):                         # remember what was published so it is never repeated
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
        cp.save("publish", {**pub, "finalized": True})
    return report


# ================================================================ orchestration
def _log_tail(out_dir: Path, n: int = 80) -> str:
    try:
        return "\n".join((out_dir / "run.log").read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return "(no run.log)"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="build everything, upload nothing")
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--restart", action="store_true", help="ignore today's checkpoints and start from the beginning")
    ap.add_argument("--from-phase", choices=PHASES, help="redo this phase and every phase after it")
    args = ap.parse_args()

    cfg = settings()
    d = now_ist().date()
    today = d.isoformat()
    out_dir = ROOT / "out" / today
    wd = out_dir / LANG
    setup_logging(out_dir / "run.log")
    cp = Checkpoints(out_dir)
    if args.restart:
        cp.clear_from(PHASES[0])
    elif args.from_phase:
        cp.clear_from(args.from_phase)
    log.info("Checkpoints found for %s: %s", today, cp.status())
    state = load_state()
    phase = "start"
    validation_issues: list[str] = []

    try:
        done = cp.load("publish")
        if done and done.get("finalized") and not (args.dry_run or args.skip_upload):
            log.info("Today's video (%s) is already published; nothing to do. Use --restart to build it again.",
                     done["video_id"])
            return 0

        sheet = None
        try:
            sheet = SheetStore.from_env()
        except Exception as ex:
            log.warning("Google Sheet unavailable (%s); continuing without it", str(ex)[:200])

        phase = "gather"
        followup_candidates, candidates = phase_gather(cfg, state, cp, today, sheet)
        write_board(out_dir, cp)
        phase = "validate"
        followups, candidates, validation_issues = phase_validate(
            cfg, state, cp, today, sheet, followup_candidates, candidates)
        write_board(out_dir, cp)
        phase = "summarize"
        stories = phase_summarize(cfg, cp, followups, candidates, validation_issues)
        (out_dir / "stories.json").write_text(json.dumps(stories, ensure_ascii=False, indent=1, default=str),
                                              encoding="utf-8")
        write_board(out_dir, cp)
        phase = "content"
        content = phase_content(cfg, cp, stories, d, wd)
        write_board(out_dir, cp)
        phase = "video"
        video = phase_video(cfg, cp, stories, content, d, wd)
        write_board(out_dir, cp)
        phase = "publish"
        report = phase_publish(cfg, state, cp, args, stories, content, video, d, today, sheet)

        report_text = (("DRY RUN complete" if args.dry_run else "Cyber Digest daily report") + f" {d}\n"
                       + f"Stories included: {len(stories)}\n"
                       + f"Verified follow-up updates: {sum(1 for s_ in stories if s_.get('is_followup'))}\n"
                       + f"Validation rejections: {len(validation_issues)}\n"
                       + "LLM calls - " + ", ".join(f"{k}: {v}" for k, v in llm.USAGE.items()) + "\n"
                       + "\n".join(report))
        board = write_board(out_dir, cp)
        notify.send_email(f"Cyber Digest daily report - {d}", report_text, attachments=[board] if board else None)
        if validation_issues:
            notify.send_email("WARNING: Cyber Digest content validation issues",
                              f"{d} - Some candidate stories were rejected by validation.\n\n"
                              + "\n".join(validation_issues))
        return 0
    except PipelineStop as ex:
        message = f"VALIDATION ALERT: Cyber Digest {d}: {ex}. No video produced."
        log.error(message)
        notify.send_email("WARNING: Cyber Digest validation failed",
                          message + "\n\nFinished phases are saved. Run the same job again to resume at phase "
                          f"'{phase}'.\n\n" + "\n".join(validation_issues)
                          + "\n\n--- last log lines ---\n" + _log_tail(out_dir),
                          attachments=[out_dir / "run.log"])
        return 1
    except Exception as ex:
        log.error("Pipeline failed in phase '%s': %s", phase, traceback.format_exc())
        board = write_board(out_dir, cp)
        notify.send_email(f"ALERT: Cyber Digest pipeline failed in phase '{phase}' - {str(ex)[:60]}",
                          f"Cyber Digest FAILED {d} in phase '{phase}': {ex}\n\n"
                          f"Phases already finished are saved ({cp.status()}). Run the same job again and it resumes "
                          f"at '{phase}' without repeating the earlier phases.\n\n"
                          f"{traceback.format_exc()}\n--- last log lines ---\n{_log_tail(out_dir)}",
                          attachments=[out_dir / "run.log"] + ([board] if board else []))
        return 1


if __name__ == "__main__":
    sys.exit(main())
