"""Durable per-day cache so a retry never repeats work that already succeeded.

Two kinds of results are kept, each written to disk the moment it exists (not at the end of the batch):
  review  - the review verdict for a gathered story (verified / rejected / ...), keyed by story id
  scripts - the English script that already passed the source-grounded fact-check, keyed by story id

An entry is only reused when its content hash still matches the story's text, so a changed article is
re-checked. The file holds one day; a new day starts empty. It never holds article text, only verdicts and
finished scripts. Nothing here may break the pipeline: every disk problem is logged and ignored.
"""
import hashlib
import json
import os
import tempfile
from pathlib import Path

from .utils import ROOT, log

PATH = ROOT / "state" / "story_cache.json"


def text_hash(*parts) -> str:
    return hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:16]


class StoryCache:
    def __init__(self, day: str, path: Path | str = PATH):
        self.day, self.path = day, Path(path)
        self.data = {"day": day, "review": {}, "scripts": {}}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if loaded.get("day") == day:
                self.data["review"] = loaded.get("review") or {}
                self.data["scripts"] = loaded.get("scripts") or {}
                log.info("Story cache: resuming %d review verdicts and %d scripts from earlier today",
                         len(self.data["review"]), len(self.data["scripts"]))
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------ review verdicts
    def get_review(self, story_id: str, h: str) -> dict | None:
        e = self.data["review"].get(story_id)
        return e if e and e.get("hash") == h else None

    def put_review(self, story_id: str, h: str, fields: dict) -> None:
        self.data["review"][story_id] = {**self.data["review"].get(story_id, {}), **fields, "hash": h}
        self._flush()

    # ------------------------------------------------------------ fact-checked scripts
    def get_script(self, key: str, h: str) -> dict | None:
        e = self.data["scripts"].get(key)
        return e if e and e.get("hash") == h and e.get("en") else None

    def put_script(self, key: str, h: str, en: dict, meta: dict | None = None) -> None:
        self.data["scripts"][key] = {"hash": h, "en": en, "meta": meta or {}}
        self._flush()

    # ------------------------------------------------------------ disk
    def _flush(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)          # atomic: a crash mid-write cannot corrupt the cache
        except OSError as ex:
            log.warning("Story cache write failed (%s); continuing without it", str(ex)[:150])
