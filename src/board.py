"""Excel scribble board: out/<date>/news_board.xlsx

One workbook per day that shows, at a glance, what every phase produced. It is rebuilt from the phase checkpoints
after each phase, so it always matches what the pipeline actually saved. Sheets:
  Overview     which phases are done / partly done / not started, and when
  Gathered     every story gathered (title, link, source, CVEs, KEV)
  Validation   the verdict for each story (verified?, importance, why) and whether it was kept
  Summaries    the stories that made it into the video, with severity and narration length
  Video        title, description, tags, files, quality problems, YouTube id
Writing the board is best effort: it never stops the pipeline.
"""
from pathlib import Path

from .checkpoint import PHASES, Checkpoints
from .utils import log

HEADER_FILL = "1F3A5F"


def _cell(v, limit=1500):
    if isinstance(v, (list, tuple, set)):
        v = ", ".join(map(str, v))
    return str(v if v is not None else "")[:limit]


def _sheet(wb, title, headers, rows, widths=None):
    from openpyxl.styles import Alignment, Font, PatternFill
    ws = wb.create_sheet(title)
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=HEADER_FILL)
        c.alignment = Alignment(vertical="center")
    for r in rows:
        ws.append([_cell(x) for x in r])
    for i, w in enumerate(widths or [], start=1):
        ws.column_dimensions[chr(64 + i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    return ws


def write_board(out_dir: Path, cp: Checkpoints) -> Path | None:
    try:
        from openpyxl import Workbook
        wb = Workbook()
        wb.remove(wb.active)

        gather = cp.load("gather") or {}
        validate = cp.load("validate") or {}
        summarize = cp.load("summarize") or {}
        content = cp.load("content") or {}
        video = cp.load("video") or {}
        publish = cp.load("publish") or {}

        # ---- Overview
        def state(phase):
            d = cp.load(phase)
            if d is None:
                return "not started"
            complete = {"validate": bool(d.get("result")), "summarize": bool(d.get("complete")),
                        "content": bool(d.get("complete")), "video": bool(d.get("complete")),
                        "publish": bool(d.get("finalized"))}.get(phase, True)
            return "done" if complete else "partly done"
        _sheet(wb, "Overview", ["Phase", "Status", "Saved at"],
               [(f"{i}. {ph}", state(ph), cp.saved_at(ph)) for i, ph in enumerate(PHASES, 1)], [22, 16, 28])

        # ---- Gathered
        cands = gather.get("candidates", [])
        _sheet(wb, "Gathered", ["ID", "Title", "Link", "Source", "Published", "CVEs", "KEV", "Article chars"],
               [(c["id"], c["title"], c["url"], c.get("source"), c.get("published_label"), c.get("cves"),
                 "yes" if c.get("kev") else "", len(c.get("text", ""))) for c in cands]
               + [(c["story_id"], c["title"], c["url"], c.get("source"), c.get("published_label"), c.get("cves"),
                   "", len(c.get("text", ""))) for c in gather.get("followup_candidates", [])],
               [14, 60, 50, 22, 14, 24, 6, 12])

        # ---- Validation
        rcache = validate.get("review_cache", {})
        kept = {c["id"] for c in (validate.get("result") or {}).get("candidates", [])}
        followup_ids = {f["id"] for f in (validate.get("result") or {}).get("followups", [])}
        vrows = []
        for c in cands:
            v = rcache.get(c["id"])
            if v is None:
                vrows.append((c["id"], c["title"], "not reviewed", "", "", ""))
                continue
            verdict = "verified" if v.get("verified") is True else "rejected"
            vrows.append((c["id"], c["title"], verdict, v.get("importance"), v.get("reason"), v.get("summary")))
        _sheet(wb, "Validation", ["ID", "Title", "Verdict", "Importance", "Reason", "Summary (from article)"], vrows,
               [14, 60, 14, 11, 40, 70])
        _ = kept, followup_ids

        # ---- Summaries
        srows = []
        for i, s in enumerate(summarize.get("stories", []), 1):
            en = s.get("en", {})
            words = sum(len(sc.get("narration", "").split()) for sc in en.get("scenes", []))
            srows.append((i, en.get("headline"), en.get("severity"), "follow-up" if s.get("is_followup") else "new",
                          s.get("source"), s.get("url"), words))
        _sheet(wb, "Summaries", ["#", "Headline", "Severity", "Type", "Source", "Link", "Narration words"], srows,
               [5, 60, 10, 10, 22, 50, 14])

        # ---- Video
        info = [("Title", content.get("title")), ("Description", content.get("description")),
                ("Tags", content.get("tags")), ("Scenes", len(content.get("scenes", [])) or ""),
                ("Video file", video.get("mp4")), ("Thumbnail", video.get("thumb")),
                ("Quality problems", video.get("problems") or ("none" if video else "")),
                ("YouTube video id", publish.get("video_id")), ("Scheduled for", publish.get("publish_at"))]
        _sheet(wb, "Video", ["Item", "Value"], info, [22, 110])

        path = Path(out_dir) / "news_board.xlsx"
        tmp = path.with_suffix(".tmp.xlsx")
        wb.save(tmp)
        tmp.replace(path)
        return path
    except Exception as ex:                     # the board is a convenience, never a reason to fail the run
        log.warning("Could not write the Excel board: %s", str(ex)[:200])
        return None
