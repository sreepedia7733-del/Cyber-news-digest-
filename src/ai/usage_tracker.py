"""Persistent LLM usage tracking. Daily boundaries use Asia/Kolkata."""
from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "state"
REPORT_DIR = ROOT / "reports"
DAILY_JSON = STATE_DIR / "llm_usage_daily.json"
CSV_FILE = REPORT_DIR / "llm_usage.csv"


def _now():
    return datetime.now(IST)


def _load_daily():
    today = _now().date().isoformat()
    try:
        data = json.loads(DAILY_JSON.read_text(encoding="utf-8"))
        if data.get("date_ist") == today:
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {"date_ist": today, "requests": [], "totals": {}}


def record(provider: str, model: str, status: str, usage: dict | None = None,
           error: str | None = None, estimated_cost_usd: float | None = None):
    """Record one provider attempt. Usage values may be unavailable for failed calls."""
    usage = usage or {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    now = _now()
    item = {
        "timestamp_ist": now.isoformat(timespec="seconds"),
        "date_ist": now.date().isoformat(),
        "provider": provider,
        "model": model,
        "status": status,
        "input_tokens": prompt,
        "output_tokens": completion,
        "total_tokens": total,
        "estimated_cost_usd": estimated_cost_usd,
        "error": (error or "")[:500],
    }

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    data = _load_daily()
    data["requests"].append(item)
    totals = data.setdefault("totals", {}).setdefault(provider, {
        "requests": 0, "successes": 0, "failures": 0,
        "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
        "estimated_cost_usd": 0.0,
    })
    totals["requests"] += 1
    totals["successes" if status == "success" else "failures"] += 1
    totals["input_tokens"] += prompt
    totals["output_tokens"] += completion
    totals["total_tokens"] += total
    if estimated_cost_usd is not None:
        totals["estimated_cost_usd"] += float(estimated_cost_usd)

    tmp = DAILY_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, DAILY_JSON)

    fields = list(item.keys())
    write_header = not CSV_FILE.exists() or CSV_FILE.stat().st_size == 0
    with CSV_FILE.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if write_header:
            writer.writeheader()
        writer.writerow(item)


def summary():
    """Return today's recorded totals, grouped by provider."""
    return _load_daily()
