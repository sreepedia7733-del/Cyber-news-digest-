"""Google Sheet store for the daily news log (talks to the Sheets REST API with a service account).

Tab "Gathered" (created automatically). One row per story ChatGPT gathered:
  date, story_id, title, url, source, published, cves, kev, status, importance, review_notes, summary,
  update_of, update_summary, in_video, updates_log
status: gathered -> verified | rejected | duplicate | already_covered | update -> used (when it made the video)

Setup (once): enable the Google Sheets API in the GCP project, create a service account + JSON key, share the
spreadsheet with the service account's e-mail as Editor, then set secrets
  GOOGLE_SHEETS_CREDENTIALS = the whole JSON key,   SHEET_ID = the id from the sheet's URL.
Needs the `google-auth` package (already installed if you upload to YouTube with google-api-python-client).

Nothing here may break the pipeline: from_env() returns None when not configured, and callers wrap calls.
"""
import json
import time
from datetime import date, datetime, timedelta, timezone

from ..utils import env, log

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
CKPT_TAB = "Checkpoint"
CKPT_HEADERS = ["date", "kind", "token", "part", "total", "data"]
CKPT_LAST = chr(ord("A") + len(CKPT_HEADERS) - 1)
CKPT_CHUNK = 40_000          # characters per cell (Sheets allows 50,000)
TAB = "Gathered"
HEADERS = ["date", "story_id", "title", "url", "source", "published", "cves", "kev", "status", "importance",
           "review_notes", "summary", "update_of", "update_summary", "in_video", "updates_log"]
COL = {h: i for i, h in enumerate(HEADERS)}
LAST_COL = chr(ord("A") + len(HEADERS) - 1)
CELL_MAX = 1500


def _letter(h: str) -> str:
    return chr(ord("A") + COL[h])


def _cell(v) -> str:
    return str(v if v is not None else "")[:CELL_MAX]


class SheetStore:
    def __init__(self, sheet_id: str, creds_info: dict, session=None):
        if session is None:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2 import service_account
            session = AuthorizedSession(
                service_account.Credentials.from_service_account_info(creds_info, scopes=SCOPES))
        self.s = session
        self.base = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}"
        self._rows: list[list[str]] | None = None
        self._ensure_tab()

    @classmethod
    def from_env(cls):
        raw, sid = env("GOOGLE_SHEETS_CREDENTIALS", required=False), env("SHEET_ID", required=False)
        if not raw or not sid:
            log.warning("Google Sheet not configured (GOOGLE_SHEETS_CREDENTIALS / SHEET_ID missing): "
                        "gathered news will not be saved to a sheet")
            return None
        try:
            return cls(sid.strip(), json.loads(raw))
        except Exception as ex:
            log.warning("Google Sheet unavailable (%s: %s); continuing without it", type(ex).__name__, str(ex)[:200])
            return None

    # ------------------------------------------------------------ plumbing
    def _call(self, method: str, url: str, **kw):
        last = None
        for attempt in range(3):
            r = self.s.request(method, url, timeout=30, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {r.status_code}"
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Sheets API {r.status_code}: {r.text[:300]}")
            return r.json() if r.text else {}
        raise RuntimeError(f"Sheets API failed after retries: {last}")

    def _ensure_tab(self) -> None:
        meta = self._call("GET", self.base, params={"fields": "sheets.properties.title"})
        titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
        if TAB not in titles:
            self._call("POST", f"{self.base}:batchUpdate",
                       json={"requests": [{"addSheet": {"properties": {"title": TAB}}}]})
        head = self._call("GET", f"{self.base}/values/{TAB}!A1:{LAST_COL}1").get("values", [])
        if not head or head[0][:len(HEADERS)] != HEADERS:
            self._call("PUT", f"{self.base}/values/{TAB}!A1:{LAST_COL}1",
                       params={"valueInputOption": "RAW"}, json={"values": [HEADERS]})

    def _load(self, force: bool = False) -> list[list[str]]:
        if self._rows is None or force:
            data = self._call("GET", f"{self.base}/values/{TAB}!A2:{LAST_COL}").get("values", [])
            self._rows = [list(r) + [""] * (len(HEADERS) - len(r)) for r in data]
        return self._rows

    def _find(self, story_id: str, day: str | None = None) -> int | None:
        """Sheet row number (1-based, header is row 1) of the latest matching row."""
        for i in range(len(self._load()) - 1, -1, -1):
            r = self._rows[i]
            if r[COL["story_id"]] == story_id and (day is None or r[COL["date"]] == day):
                return i + 2
        return None

    # ------------------------------------------------------------ stage 1: save what ChatGPT gathered
    def append_gathered(self, day: str, items: list[dict]) -> int:
        rows = self._load()
        have = {(r[COL["date"]], r[COL["story_id"]]) for r in rows}
        new = []
        for s in items:
            if (day, s["id"]) in have:
                continue
            new.append([day, s["id"], _cell(s["title"]), s["url"], _cell(s["source"]), _cell(s["published_label"]),
                        ", ".join(s.get("cves", [])), "YES" if s.get("kev") else "", "gathered",
                        "", "", "", "", "", "", ""])
        if new:
            self._call("POST", f"{self.base}/values/{TAB}!A:{LAST_COL}:append",
                       params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json={"values": new})
            self._rows = None
        log.info("Google Sheet: saved %d newly gathered stories (%d already there)", len(new), len(items) - len(new))
        return len(new)

    # ------------------------------------------------------------ previous news
    def read_recent(self, days: int = 30) -> list[dict]:
        """Stories verified or used within the last `days` days, newest first."""
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        out = []
        for r in reversed(self._load(force=True)):
            if r[COL["date"]] >= cutoff and r[COL["status"]] in ("verified", "update", "used"):
                out.append({"id": r[COL["story_id"]], "title": r[COL["title"]], "url": r[COL["url"]],
                            "date": r[COL["date"]], "summary": r[COL["summary"]] or r[COL["title"]]})
        return out

    # ------------------------------------------------------------ stage 2/3: write review results back
    def update_many(self, day: str, updates: list[tuple[str, dict]], previous_logs: list[tuple[str, str]] = ()) -> None:
        """updates: [(story_id, {column: value})] for today's rows.
        previous_logs: [(previous_story_id, text)] appended to that earlier row's updates_log cell."""
        data = []
        self._load(force=True)
        for sid, fields in updates:
            row = self._find(sid, day)
            if not row:
                continue
            for col, val in fields.items():
                data.append({"range": f"{TAB}!{_letter(col)}{row}", "values": [[_cell(val)]]})
        for prev_id, text in previous_logs:
            row = self._find(prev_id)
            if not row:
                continue
            old = self._rows[row - 2][COL["updates_log"]]
            data.append({"range": f"{TAB}!{_letter('updates_log')}{row}",
                         "values": [[_cell((old + "\n" if old else "") + text)]]})
        if data:
            self._call("POST", f"{self.base}/values:batchUpdate",
                       json={"valueInputOption": "RAW", "data": data})
            self._rows = None

    def mark_used(self, day: str, ids: list[str]) -> None:
        self.update_many(day, [(i, {"status": "used", "in_video": "yes"}) for i in ids])

    # ------------------------------------------------------------ run checkpoint (so a rerun can resume)
    # Tab "Checkpoint": date, kind, token, part, total, data.  kind: stories | upload | done.
    # "stories" holds the finished, reviewed and scripted stories as JSON (split over several cells, a Sheets cell
    # holds at most 50,000 characters). "upload" holds the YouTube receipt, "done" marks a run that finished.
    def _ensure_ckpt_tab(self) -> None:
        if getattr(self, "_ckpt_ready", False):
            return
        meta = self._call("GET", self.base, params={"fields": "sheets.properties.title"})
        if CKPT_TAB not in [s["properties"]["title"] for s in meta.get("sheets", [])]:
            self._call("POST", f"{self.base}:batchUpdate",
                       json={"requests": [{"addSheet": {"properties": {"title": CKPT_TAB}}}]})
        head = self._call("GET", f"{self.base}/values/{CKPT_TAB}!A1:{CKPT_LAST}1").get("values", [])
        if not head or head[0][:len(CKPT_HEADERS)] != CKPT_HEADERS:
            self._call("PUT", f"{self.base}/values/{CKPT_TAB}!A1:{CKPT_LAST}1",
                       params={"valueInputOption": "RAW"}, json={"values": [CKPT_HEADERS]})
        self._ckpt_ready = True

    def _ckpt_append(self, rows: list[list]) -> None:
        self._call("POST", f"{self.base}/values/{CKPT_TAB}!A:{CKPT_LAST}:append",
                   params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}, json={"values": rows})

    def save_checkpoint(self, day: str, stories: list[dict], validation_issues: list[str]) -> dict:
        """Store the finished stories. Returns {"token", "date", "upload": None} for the rest of this run."""
        self._ensure_ckpt_tab()
        token = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        blob = json.dumps({"stories": stories, "validation_issues": validation_issues},
                          ensure_ascii=False, default=str)
        parts = [blob[i:i + CKPT_CHUNK] for i in range(0, len(blob), CKPT_CHUNK)] or [""]
        self._ckpt_append([[day, "stories", token, i, len(parts), p] for i, p in enumerate(parts)])
        log.info("Google Sheet: saved run checkpoint %s (%d stories, %d cells)", token, len(stories), len(parts))
        return {"token": token, "date": day, "upload": None}

    def save_upload(self, day: str, token: str, receipt: dict) -> None:
        self._ensure_ckpt_tab()
        self._ckpt_append([[day, "upload", token, 0, 1, json.dumps(receipt)]])

    def mark_checkpoint_done(self, day: str, token: str) -> None:
        self._ensure_ckpt_tab()
        self._ckpt_append([[day, "done", token, 0, 1, ""]])

    def load_checkpoint(self, max_age_days: int = 3) -> dict | None:
        """The newest saved run that has not finished, or None (then the run starts from the beginning).
        Returns {"token", "date", "stories", "validation_issues", "upload"}."""
        self._ensure_ckpt_tab()
        days = self._call("GET", f"{self.base}/values/{CKPT_TAB}!A2:A").get("values", [])
        cutoff = (date.today() - timedelta(days=max_age_days)).isoformat()
        first = next((i for i, r in enumerate(days) if r and r[0] >= cutoff), None)   # rows are in date order
        if first is None:
            return None
        rows = self._call("GET", f"{self.base}/values/{CKPT_TAB}!A{first + 2}:{CKPT_LAST}").get("values", [])
        rows = [list(r) + [""] * (len(CKPT_HEADERS) - len(r)) for r in rows]
        stories: dict[str, dict] = {}          # token -> {"date", "total", "parts": {i: text}}
        order, done, uploads = [], set(), {}
        for day, kind, token, part, total, data in rows:
            if kind == "stories":
                if token not in stories:
                    stories[token] = {"date": day, "total": int(total), "parts": {}}
                    order.append(token)
                stories[token]["parts"][int(part)] = data
            elif kind == "done":
                done.add(token)
            elif kind == "upload":
                uploads[token] = json.loads(data)
        for token in reversed(order):          # newest first
            c = stories[token]
            if len(c["parts"]) != c["total"]:
                continue                       # an interrupted save: ignore it, try the one before
            if token in done:
                return None                    # the newest run already finished, nothing to resume
            payload = json.loads("".join(c["parts"][i] for i in range(c["total"])))
            return {"token": token, "date": c["date"], "stories": payload["stories"],
                    "validation_issues": payload.get("validation_issues", []), "upload": uploads.get(token)}
        return None
