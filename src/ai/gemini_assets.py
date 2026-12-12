"""Gemini-made extras: video title, hashtags/tags and thumbnail artwork.

Prompts live in config/prompts/*.md so they are easy to edit (paste your own skill text there; placeholders such as
{headlines} are replaced). Every function falls back to the pipeline's normal value on any problem, so a Gemini
outage, quota limit or odd answer can never break a run.
"""
import base64
import re
import time
from pathlib import Path

import requests

from ..utils import ROOT, env, log, run, settings
from .llm import generate_json

PROMPT_DIR = ROOT / "config" / "prompts"


def _cfg() -> dict:
    return settings().get("gemini_assets") or {}


def _prompt(name: str, **values) -> str:
    text = (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def _bullets(headlines: list[str]) -> str:
    return "\n".join(f"- {h}" for h in headlines)


def make_title(fallback: str, headlines: list[str], brand: str, date_label: str) -> str:
    if not _cfg().get("title"):
        return fallback
    try:
        out = generate_json(_prompt("title", headlines=_bullets(headlines), brand=brand, date=date_label,
                                    fallback=fallback), None, temperature=0.7, role="meta")
        title = " ".join(str(out.get("title", "")).split())
        if 15 <= len(title) <= 100 and "<" not in title and ">" not in title:
            return title
        log.warning("Gemini title rejected (length/format): %r", title[:120])
    except Exception as ex:
        log.warning("Gemini title failed, using default: %s: %s", type(ex).__name__, str(ex)[:200])
    return fallback


def make_hashtags(headlines: list[str], brand: str) -> tuple[list[str], list[str]]:
    """Returns (hashtags, extra_tags); both empty on any problem."""
    if not _cfg().get("hashtags"):
        return [], []
    try:
        out = generate_json(_prompt("hashtags", headlines=_bullets(headlines), brand=brand), None,
                            temperature=0.4, role="meta")
        hashtags, seen = [], set()
        for h in out.get("hashtags", []):
            h = str(h).strip()
            if re.fullmatch(r"#[A-Za-z0-9_]{2,30}", h) and h.lower() not in seen:
                seen.add(h.lower())
                hashtags.append(h)
        tags, seen_t, total = [], set(), 0
        for t in out.get("tags", []):
            t = " ".join(str(t).split())
            if 2 <= len(t) <= 30 and "<" not in t and ">" not in t and t.lower() not in seen_t and total + len(t) < 300:
                seen_t.add(t.lower())
                tags.append(t)
                total += len(t) + 1
        return hashtags[:12], tags[:15]
    except Exception as ex:
        log.warning("Gemini hashtags failed, using defaults: %s: %s", type(ex).__name__, str(ex)[:200])
        return [], []


def merge_tags(base: list[str], extra: list[str], limit_chars: int = 450) -> list[str]:
    out, seen, total = [], set(), 0
    for t in list(base) + list(extra):
        if t.lower() in seen or total + len(t) + 1 > limit_chars:
            continue
        seen.add(t.lower())
        out.append(t)
        total += len(t) + 1
    return out


def apply_hashtags(description: str, hashtags: list[str]) -> str:
    if not hashtags:
        return description
    lines = description.rstrip().splitlines()
    if lines and lines[-1].lstrip().startswith("#"):
        lines.pop()                                    # replace the static hashtag line
    lines.append(" ".join(hashtags))
    return "\n".join(lines)[:4900]


def make_thumbnail_background(headline: str, brand: str, out_dir: Path) -> Path | None:
    """Gemini draws text-free artwork; the headline is overlaid afterwards by the normal thumbnail template."""
    cfg = _cfg()
    if not cfg.get("thumbnail"):
        return None
    model = cfg.get("thumbnail_model", "gemini-2.5-flash-image")
    body = {"contents": [{"role": "user", "parts": [{"text": _prompt("thumbnail", headline=headline, brand=brand)}]}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    for attempt in range(2):
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": env("GEMINI_API_KEY"), "Content-Type": "application/json"},
                              json=body, timeout=120)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            for cand in r.json().get("candidates", []):
                for part in (cand.get("content") or {}).get("parts", []):
                    blob = part.get("inlineData") or part.get("inline_data")
                    if blob and blob.get("data"):
                        raw = out_dir / "thumb_bg_raw.bin"
                        raw.write_bytes(base64.b64decode(blob["data"]))
                        bg = out_dir / "thumb_bg.jpg"
                        run(["ffmpeg", "-y", "-i", str(raw), "-vf",
                             "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720", "-q:v", "3", str(bg)])
                        raw.unlink(missing_ok=True)
                        if bg.exists() and bg.stat().st_size > 5000:
                            return bg
            raise RuntimeError("no image in the response")
        except Exception as ex:
            log.warning("Gemini thumbnail attempt %d failed: %s: %s", attempt + 1, type(ex).__name__, str(ex)[:250])
            time.sleep(5)
    log.warning("Using the standard HTML thumbnail instead")
    return None
