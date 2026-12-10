import json
import logging
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent
IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("digest")


def load_yaml(rel: str):
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def settings() -> dict:
    return load_yaml("config/settings.yaml")


def load_prompt(name: str, default: str = "") -> str:
    """Text of prompts/<name>.md (the pipeline's 'skills'); `default` if the file is missing or empty."""
    try:
        text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8").strip()
    except OSError:
        return default
    return text or default


def now_ist() -> datetime:
    return datetime.now(IST)


def env(name: str, required: bool = True) -> str | None:
    val = os.environ.get(name)
    if required and not val:
        raise RuntimeError(f"Missing required environment variable/secret: {name}")
    return val


def run(cmd: list[str], cwd: str | Path | None = None) -> None:
    log.debug("run: %s", " ".join(map(str, cmd)))
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed: {' '.join(map(str, cmd))}\n{proc.stderr[-2000:]}")


def media_duration(path: str | Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def _state_blob():
    """Cloud Storage object holding published.json, or None when running locally (uses git-committed file)."""
    bucket = os.environ.get("STATE_BUCKET")
    if not bucket:
        return None
    from google.cloud import storage
    return storage.Client().bucket(bucket).blob("published.json")


def load_state() -> dict:
    p = ROOT / "state" / "published.json"
    blob = _state_blob()
    if blob is not None:
        from google.api_core.exceptions import NotFound
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            blob.download_to_filename(str(p))
            log.info("Loaded dedupe state from gs://%s", os.environ["STATE_BUCKET"])
        except NotFound:
            log.info("No dedupe state in bucket yet (first run)")
        # Any other error propagates: running with empty state would republish old stories.
    state = json.loads(p.read_text()) if p.exists() else {}
    state.setdefault("urls", [])
    state.setdefault("cves", [])
    state.setdefault("stories", {})
    return state


def save_state(state: dict) -> None:
    state["urls"] = state["urls"][-600:]
    state["cves"] = state["cves"][-600:]
    state.setdefault("stories", {})
    p = ROOT / "state" / "published.json"
    p.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    blob = _state_blob()
    if blob is not None:
        blob.upload_from_filename(str(p))
        log.info("Saved dedupe state to gs://%s", os.environ["STATE_BUCKET"])


def setup_logging(logfile: Path | None = None) -> None:
    handlers = [logging.StreamHandler()]
    if logfile:
        logfile.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(logfile, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def sleep_polite(seconds: float) -> None:
    time.sleep(seconds)
