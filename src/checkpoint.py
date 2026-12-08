"""Per-day phase checkpoints so a re-run resumes where the last run failed instead of starting over.

Phases, in order:
  gather     news gathering (ChatGPT -> Gemini -> RSS) + follow-up candidates
  validate   news validation & verification (follow-up triage, per-story review, duplicate check)
  summarize  one verified, fact-checked summary per story
  content    video content: scene script, narration audio, subtitles, title/description/tags
  video      video creation (render, MP4, thumbnail, quality gate)
  publish    YouTube upload + dedupe state + sheet + report

Each phase writes out/<date>/checkpoints/<n>_<phase>.json when it finishes (some also save partial progress, e.g.
one summary at a time). Checkpoints live under out/ together with the audio and MP4, so one cache of out/ keeps
everything. Checkpoints are per IST date: tomorrow's run always starts fresh.
"""
import json
import os
from datetime import datetime
from pathlib import Path

from .utils import IST, log

PHASES = ["gather", "validate", "summarize", "content", "video", "publish"]


class Checkpoints:
    def __init__(self, out_dir: Path):
        self.dir = Path(out_dir) / "checkpoints"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, phase: str) -> Path:
        return self.dir / f"{PHASES.index(phase) + 1:02d}_{phase}.json"

    def load(self, phase: str) -> dict | None:
        """Saved data for a phase (complete or partial), or None."""
        try:
            return json.loads(self._path(phase).read_text(encoding="utf-8")).get("data")
        except (OSError, ValueError):
            return None

    def saved_at(self, phase: str) -> str:
        try:
            return json.loads(self._path(phase).read_text(encoding="utf-8")).get("saved_at", "")
        except (OSError, ValueError):
            return ""

    def save(self, phase: str, data: dict) -> None:
        p = self._path(phase)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"phase": phase, "saved_at": datetime.now(IST).isoformat(timespec="seconds"),
                                   "data": data}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, p)

    def clear_from(self, phase: str) -> None:
        """Forget `phase` and everything after it."""
        for ph in PHASES[PHASES.index(phase):]:
            self._path(ph).unlink(missing_ok=True)
        log.info("Checkpoints cleared from phase '%s' onwards", phase)

    def status(self) -> str:
        done = [ph for ph in PHASES if self._path(ph).exists()]
        return ", ".join(done) or "none"
