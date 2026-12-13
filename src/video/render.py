"""Render scenes -> animated clips -> joined MP4 with burned subtitles, music and loudness normalisation."""
import base64
import shutil
from pathlib import Path

from ..utils import ROOT, log, run, settings
from .scenes import scene_html, thumbnail_html


def _scene_clip(page, scene, lang, date_label, audio, dur, wd: Path, idx: int, cfg: dict) -> Path:
    v = cfg["video"]
    frames = wd / f"frames_{idx:03d}"
    frames.mkdir(exist_ok=True)
    page.set_content(scene_html(scene, lang, date_label), wait_until="load")
    page.evaluate("document.fonts.ready")
    n = int(v["anim_seconds"] * v["anim_fps"])
    for i in range(n):
        t = i * 1000 / v["anim_fps"]
        page.evaluate("t=>document.getAnimations().forEach(a=>{a.pause();a.currentTime=t})", t)
        page.screenshot(path=str(frames / f"{i:03d}.png"))
    total = dur + v["scene_pad_seconds"]
    clip = wd / f"clip_{idx:03d}.mp4"
    run(["ffmpeg", "-y", "-framerate", str(v["anim_fps"]), "-i", str(frames / "%03d.png"), "-i", str(audio),
         "-filter_complex",
         f"[0:v]tpad=stop_mode=clone:stop_duration={total + 1},fps={v['fps']},format=yuv420p[v];"
         f"[1:a]apad=pad_dur={v['scene_pad_seconds']},aresample=48000[a]",
         "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
         "-c:a", "aac", "-ac", "2", "-b:a", "160k", str(clip)])
    shutil.rmtree(frames, ignore_errors=True)  # keep runner disk small
    return clip


def render_video(scenes, audio_paths, durations, lang, date_label, wd: Path, srt_path: Path, out_mp4: Path,
                 thumb_headline: str, thumb_severity: str | None, thumb_bg: Path | None = None) -> Path:
    from playwright.sync_api import sync_playwright
    cfg = settings()
    v = cfg["video"]
    clips = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])   # /dev/shm is tiny on CI

        def new_page():
            pg = browser.new_page(viewport={"width": v["width"], "height": v["height"]})
            pg.set_default_timeout(60_000)
            return pg

        page = new_page()
        for i, (sc, au, du) in enumerate(zip(scenes, audio_paths, durations)):
            log.info("[%s] scene %d/%d (%s, %.1fs)", lang, i + 1, len(scenes), sc["kind"], du)
            for attempt in range(3):      # one stuck/crashed page must not sink the whole video
                try:
                    clips.append(_scene_clip(page, sc, lang, date_label, au, du, wd, i, cfg))
                    break
                except Exception as ex:
                    log.warning("scene %d attempt %d failed: %s: %s", i + 1, attempt + 1, type(ex).__name__, str(ex)[:300])
                    shutil.rmtree(wd / f"frames_{i:03d}", ignore_errors=True)
                    if attempt == 2:
                        raise
                    try:
                        page.close()
                    except Exception:
                        pass
                    page = new_page()
        tpage = browser.new_page(viewport={"width": 1280, "height": 720})
        bg_uri = None
        if thumb_bg and Path(thumb_bg).exists():
            bg_uri = "data:image/jpeg;base64," + base64.b64encode(Path(thumb_bg).read_bytes()).decode()
        tpage.set_content(thumbnail_html(lang, date_label, thumb_headline, thumb_severity, bg_uri), wait_until="load")
        tpage.evaluate("document.fonts.ready")
        if bg_uri:
            thumb_path = wd / "thumb.jpg"
            tpage.screenshot(path=str(thumb_path), type="jpeg", quality=88)
        else:
            thumb_path = wd / "thumb.png"
            tpage.screenshot(path=str(thumb_path))
        browser.close()

    (wd / "list.txt").write_text("".join(f"file '{c.name}'\n" for c in clips))
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", "joined.mp4"], cwd=wd)

    music = ROOT / v["music_file"]
    style = ("FontName=Noto Sans,FontSize=15,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
             "BackColour=&H80000000,BorderStyle=3,Outline=1,Shadow=0,MarginV=42,Alignment=2")
    vf = f"[0:v]subtitles={srt_path.name}:force_style='{style}'[v]"
    if music.exists():
        af = (f"[1:a]volume={v['music_volume']},aloop=loop=-1:size=2000000000[m];"
              "[0:a][m]amix=inputs=2:duration=first:dropout_transition=0,loudnorm=I=-16:TP=-1.5:LRA=11[a]")
        inputs = ["-i", "joined.mp4", "-i", str(music)]
    else:
        af = "[0:a]loudnorm=I=-16:TP=-1.5:LRA=11[a]"
        inputs = ["-i", "joined.mp4"]
    shutil.copy(srt_path, wd / srt_path.name) if srt_path.parent != wd else None
    run(["ffmpeg", "-y", *inputs, "-filter_complex", f"{vf};{af}", "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-r", str(v["fps"]), "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", out_mp4.name], cwd=wd)
    for c in clips:
        c.unlink(missing_ok=True)
    (wd / "joined.mp4").unlink(missing_ok=True)
    return thumb_path
