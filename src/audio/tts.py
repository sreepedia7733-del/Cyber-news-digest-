"""Text-to-speech (edge-tts primary, Google Cloud TTS REST fallback) + SRT subtitle generation."""
import asyncio
import base64
import re
import time
from pathlib import Path

import requests

from ..utils import env, log, media_duration, settings


async def _edge(text: str, voice: str, rate: str, out: str) -> None:
    import edge_tts
    await edge_tts.Communicate(text, voice, rate=rate).save(out)


def _google(text: str, g: dict, out: str) -> None:
    r = requests.post(
        "https://texttospeech.googleapis.com/v1/text:synthesize",
        params={"key": env("GOOGLE_TTS_API_KEY")},
        json={"input": {"text": text}, "voice": {"languageCode": g["lang"], "name": g["name"]},
              "audioConfig": {"audioEncoding": "MP3"}}, timeout=90)
    r.raise_for_status()
    Path(out).write_bytes(base64.b64decode(r.json()["audioContent"]))


def synth(text: str, lang: str, out: str) -> float:
    v = settings()["voices"][lang]
    last = None
    for attempt in range(4):
        try:
            asyncio.run(asyncio.wait_for(_edge(text, v["edge"], v["rate"], out), timeout=90))
            if Path(out).exists() and Path(out).stat().st_size > 1000:
                return media_duration(out)
            last = "empty audio file"
        except Exception as ex:
            last = f"{type(ex).__name__}: {ex}"
        log.warning("edge-tts attempt %d failed: %s", attempt + 1, last)
        time.sleep(3 * (attempt + 1))          # back off: rate limits/blocks rarely clear instantly
    if env("GOOGLE_TTS_API_KEY", required=False):
        log.warning("Using Google Cloud TTS fallback")
        for attempt in range(3):
            try:
                _google(text, v["google"], out)
                return media_duration(out)
            except Exception as ex:
                last = f"{type(ex).__name__}: {ex}"
                log.warning("Google TTS attempt %d failed: %s", attempt + 1, last)
                time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"TTS failed on edge-tts and Google TTS. Last error: {last}")
    raise RuntimeError(f"TTS failed (edge-tts blocked/limited and no GOOGLE_TTS_API_KEY set). Last error: {last}")


def _chunks(narration: str, max_chars: int = 84) -> list[str]:
    parts = []
    for sent in re.split(r"(?<=[.!?।])\s+", narration.strip()):
        while len(sent) > max_chars:
            cut = max(sent.rfind(",", 0, max_chars), sent.rfind(" ", 0, max_chars))
            cut = cut if cut > 20 else max_chars
            parts.append(sent[:cut + 1].strip())
            sent = sent[cut + 1:].strip()
        if sent:
            parts.append(sent)
    return parts


def _ts(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def build_srt(scenes: list[dict], durations: list[float], pad: float) -> tuple[str, list[float]]:
    """Return (srt_text, scene_start_offsets). Timing is proportional to characters within each scene."""
    lines, t0, idx, offsets = [], 0.0, 1, []
    for sc, dur in zip(scenes, durations):
        offsets.append(t0)
        chunks = _chunks(sc["narration"])
        total = sum(len(c) for c in chunks) or 1
        t = t0
        for c in chunks:
            span = dur * len(c) / total
            lines.append(f"{idx}\n{_ts(t)} --> {_ts(t + span - 0.05)}\n{c}\n")
            idx += 1
            t += span
        t0 += dur + pad
    return "\n".join(lines), offsets
