"""Weekly threat actor behaviour video.  python -m src.weekly_main [--dry-run] [--skip-upload]

Separate track from the daily digest: its own gatherer (src/news/actor_gather.py), scripts
(src/ai/actor_scripts.py) and dedupe state (state/weekly.json). TTS, rendering and YouTube upload are shared.
"""
import argparse
import json
import sys
import traceback
from datetime import timedelta
from pathlib import Path

from . import notify
from .ai import actor_scripts, llm
from .ai.scripts import StoryRejected
from .audio import tts
from .news.actor_gather import gather_actors
from .utils import ROOT, log, media_duration, now_ist, settings, setup_logging
from .video.render import render_video
from .youtube import upload

STATE_PATH = ROOT / "state" / "weekly.json"


def load_weekly_state() -> dict:
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    state.setdefault("urls", [])
    state.setdefault("weeks", {})
    return state


def save_weekly_state(state: dict) -> None:
    state["urls"] = state["urls"][-400:]
    state["weeks"] = dict(list(sorted(state["weeks"].items()))[-26:])
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=1, ensure_ascii=False))


def _ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60:02}:{sec % 60:02}"


def _range_label(d, days: int) -> str:
    start = d - timedelta(days=days - 1)
    return f"{start:%d %b} to {d:%d %b %Y}"


def build_title(w: dict, range_label: str, actors: list[dict]) -> str:
    headline = "Top actors: " + ", ".join(a["actor"] for a in actors[:3])
    t = w["title"].format(range=range_label, headline=headline)
    return t if len(t) <= 100 else t[:97].rstrip() + "..."


def build_description(actors: list[dict], story_offsets: list[float], range_label: str) -> str:
    out = [f"The most active threat actors this week - {range_label}", "", "00:00 Intro"]
    for a, off in zip(actors, story_offsets):
        out.append(f"{_ts(off)} {a['actor']}: {a['script']['headline']}")
    out += ["", "SOURCES"]
    for a in actors:
        out.append(f"• {a['actor']}")
        for s in a["sources"]:
            out.append(f"   {s['name']} ({s['published_label']}): {s['url']}")
    out += ["", "Actors are ranked by how many independent outlets reported on them this week. Attribution is as "
            "stated by the cited sources. Script prepared with AI assistance and narrated with a synthetic voice. "
            "Always verify details with the original sources before acting.",
            "#cybersecurity #threatintelligence #infosec"]
    return "\n".join(out)


def build_tags(w: dict, actors: list[dict]) -> list[str]:
    tags = list(w["base_tags"])
    for a in actors:
        tags.append(a["actor"])
        tags += a["cves"][:2]
    seen, out = set(), []
    for t in tags:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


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
    w = cfg["weekly"]
    d = now_ist().date()
    out_dir = ROOT / "out" / f"weekly-{d.isoformat()}"
    setup_logging(out_dir / "run.log")
    state = load_weekly_state()
    range_label = _range_label(d, int(w.get("window_days", 7)))
    week_key = f"{d.isocalendar().year}-W{d.isocalendar().week:02d}"

    try:
        candidates = gather_actors(cfg, state, d)

        actors, issues = [], []
        for a in candidates:
            try:
                a["script"] = actor_scripts.build_actor_segment(a)
                actors.append(a)
                log.info("ACCEPTED actor: %s", a["actor"])
            except StoryRejected as ex:
                issues.append(f"Actor '{a['actor']}' rejected: {ex}")
                log.warning("%s", issues[-1])
            except llm.LLMUnavailable as ex:
                issues.append(f"LLM unavailable, stopped after {len(actors)} actors: {str(ex)[:300]}")
                log.error("%s", issues[-1])
                break
            except Exception as ex:      # one bad actor must not sink the run
                issues.append(f"Actor '{a['actor']}' failed: {type(ex).__name__}: {str(ex)[:200]}")
                log.exception("%s", issues[-1])
        if len(actors) < int(w.get("min_actors", 2)):
            message = (f"VALIDATION ALERT: Weekly Threat Actor Report {d}: only {len(actors)} verified actors "
                       f"(minimum {w.get('min_actors', 2)}). No video produced.")
            log.error(message)
            notify.send_email("WARNING: Weekly Threat Actor Report validation failed",
                              message + "\n\n" + "\n".join(issues) + "\n\n--- last log lines ---\n" + _log_tail(out_dir),
                              attachments=[out_dir / "run.log"])
            return 1
        (out_dir / "actors.json").write_text(json.dumps(actors, ensure_ascii=False, indent=1, default=str),
                                             encoding="utf-8")

        # ---- voice, render, quality gate
        lang, wd = "en", out_dir / "en"
        wd.mkdir(parents=True, exist_ok=True)
        scenes = actor_scripts.build_scenes(actors, range_label)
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
        log.info("narration length %.1f min", (sum(durations) + pad * len(durations)) / 60)

        mp4 = wd / "weekly_threat_actors.mp4"
        thumb = render_video(scenes, audio_paths, durations, lang, range_label, wd, srt_path, mp4,
                             "Top actors: " + ", ".join(a["actor"] for a in actors[:3]), None,
                             brand=actor_scripts.BRAND)
        for a_path in audio_paths:
            a_path.unlink(missing_ok=True)

        problems = []
        if not mp4.exists() or mp4.stat().st_size < 1_000_000:
            problems.append("MP4 missing or suspiciously small")
        else:
            vid_min = media_duration(mp4) / 60
            lo, hi = float(w.get("min_minutes", 3)), float(w.get("max_minutes", 25))
            if not lo <= vid_min <= hi:
                problems.append(f"duration {vid_min:.1f} min outside {lo:g}-{hi:g} min")
        story_offsets, seen = [], set()
        for sc, off in zip(scenes, offsets):
            if sc["story_idx"] is not None and sc["story_idx"] not in seen:
                seen.add(sc["story_idx"])
                story_offsets.append(off)

        title = build_title(w, range_label, actors)
        desc = build_description(actors, story_offsets, range_label)
        tags = build_tags(w, actors)
        (wd / "metadata.json").write_text(json.dumps({"title": title, "description": desc, "tags": tags,
                                                      "problems": problems}, ensure_ascii=False, indent=1),
                                          encoding="utf-8")

        report = []
        vid = None
        if args.dry_run or args.skip_upload:
            log.info("dry run: skipping upload. Problems: %s", problems or "none")
        else:
            publish_at = None if problems else upload.next_publish_time(w["publish_time_ist"].strip())
            vid = upload.upload(str(mp4), str(thumb), str(srt_path), title, desc, tags,
                                cfg["youtube"]["language_codes"][lang], cfg["youtube"]["category_id"], publish_at)
            report.append(f"https://youtu.be/{vid} " +
                          (f"scheduled {publish_at.astimezone().isoformat()}" if publish_at else "PRIVATE (needs review)"))
            state["urls"] += [u for a in actors for u in a["all_urls"]]
            state["weeks"][week_key] = {"date": d.isoformat(), "actors": [a["actor"] for a in actors], "video": vid}
            save_weekly_state(state)
        if problems:
            report.append(f"Quality issues: {'; '.join(problems)}")

        report_text = (("DRY RUN complete" if args.dry_run else "Weekly Threat Actor Report") + f" {range_label}\n"
                       + "Actors: " + ", ".join(a["actor"] for a in actors) + "\n"
                       + f"Validation rejections: {len(issues)}\n"
                       + "LLM calls - " + ", ".join(f"{k}: {v}" for k, v in llm.USAGE.items()) + "\n"
                       + "\n".join(report))
        notify.send(report_text, subject=f"Weekly Threat Actor Report - {d}")
        if issues:
            notify.send_email("WARNING: Weekly Threat Actor Report validation issues",
                              f"{d} - Some actors were rejected by validation.\n\n" + "\n".join(issues))
        return 0
    except Exception as ex:
        log.error("Weekly pipeline failed: %s", traceback.format_exc())
        notify.send_email(f"ALERT: Weekly Threat Actor Report failed - {str(ex)[:80]}",
                          f"Weekly Threat Actor Report FAILED {d}: {ex}\n\n{traceback.format_exc()}\n"
                          f"--- last log lines ---\n{_log_tail(out_dir)}", attachments=[out_dir / "run.log"])
        return 1


if __name__ == "__main__":
    sys.exit(main())
