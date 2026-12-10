"""Stage 2: Gemini reviews what ChatGPT gathered, cross-checks it, and links it to previous news.

For every gathered story (article text already fetched from its link):
  1. verify   - does the article text support the headline? is it real cybersecurity news? how important is it?
  2. compare  - across today's batch and the previous 30 days: drop duplicates, drop stories with nothing new,
                and mark stories that are a real development of an earlier one as follow-up updates.
Results are written to the Google Sheet. Returns the verified stories (best first) for stage 3, where Gemini
writes the summaries/scripts (ai/scripts.py).
Review failures are never fatal: an unreviewed story is passed on and still faces the script fact-check
(set news.allow_unreviewed: false to hold such stories back instead).

Durable state: each story's verdict is saved to the sheet and to the local story cache THE MOMENT it exists, not
at the end of the batch. A retry (after a timeout, cooldown or crash) reuses every verdict already saved today
and only spends LLM calls on the stories that still have none.
"""
from ..story_cache import text_hash
from ..utils import log
from .llm import LLMUnavailable, generate_json

SYSTEM = ("You are a careful cybersecurity news editor. Judge ONLY from the text supplied. "
          "Never use outside knowledge to decide that something is true.")

VERIFY_PROMPT = """Review one gathered news story.

HEADLINE (from a news-gathering assistant): {title}
SOURCE: {source}   PUBLISHED: {published}   LINK: {url}

ARTICLE TEXT (fetched from the link):
{text}

Decide:
- verified: true only if the article text supports the headline's main claim AND this is genuine cybersecurity
  news (vulnerability, exploitation, breach, malware/ransomware campaign, nation-state activity, security
  policy/law). False for paywalls, cookie notices, error pages, opinion/marketing, or a headline the text does
  not support.
- importance: integer 1-10 for a general technical audience (10 = actively exploited critical flaw or massive
  breach; 1 = minor).
- summary: at most 45 words, using only facts stated in the article text.

Return JSON: {{"verified": true|false, "importance": 1-10, "summary": "...", "reason": "<=25 words"}}"""

COMPARE_PROMPT = """Compare today's verified cybersecurity stories with each other and with previously covered stories.

TODAY'S STORIES:
{today}

PREVIOUSLY COVERED (last 30 days):
{previous}

Rules:
- duplicates: stories in TODAY'S list that report the same event; keep the best one, drop the others.
- already_covered: a TODAY'S story about an event already in PREVIOUSLY COVERED that adds nothing new.
- updates: a TODAY'S story about an event in PREVIOUSLY COVERED that has a concrete new development
  (patch released, new exploitation, confirmed impact, attribution, arrests, restoration). update_summary:
  at most 40 words, only what is new, using only that story's summary. Do not infer.
- Only use ids that appear in the lists above. When unsure, leave a story out of all three lists (it stays new).

Return JSON:
{{"duplicates": [{{"keep": "id", "drop": ["id"]}}],
  "already_covered": ["id"],
  "updates": [{{"id": "today id", "previous_id": "previous id", "update_summary": "..."}}]}}"""

# A story whose sheet/cache status is one of these already has a real LLM verdict: never review it again.
FINAL = {"verified", "rejected", "duplicate", "already_covered", "update", "used"}


def _fmt(items, with_date=False) -> str:
    return "\n".join(f'- id={i["id"]}{" date=" + i["date"] if with_date else ""} | {i["title"][:140]} | '
                     f'{(i.get("summary") or "")[:300]}' for i in items) or "(none)"


def _hash(s: dict) -> str:
    return text_hash(s["title"], s["text"][:5000])


def _rank(v: dict) -> int:
    """How far a saved result got: 1 = verified, 2 = decided by the compare step or rejected."""
    return 1 if v.get("status") == "verified" else 2


def _prior(s: dict, sheet_rows: dict, cache) -> dict | None:
    """The most advanced saved verdict for this story (local cache first on a tie), or None."""
    best = None
    c = cache.get_review(s["id"], _hash(s)) if cache else None
    for cand in (c, sheet_rows.get(s["id"])):
        if cand and cand.get("status") in FINAL and (best is None or _rank(cand) > _rank(best)):
            best = cand
    return best


def _importance(v) -> int:
    try:
        return max(1, min(10, int(v)))
    except (TypeError, ValueError):
        return 5


def review_candidates(candidates: list[dict], previous: list[dict], cfg: dict, sheet, today: str,
                      cache=None) -> list[dict]:
    news_cfg = cfg.get("news", {})
    max_review = int(news_cfg.get("review_max", 16))
    allow_unreviewed = bool(news_cfg.get("allow_unreviewed", True))
    rows: dict[str, dict] = {}          # story_id -> sheet fields
    logs: list[tuple[str, str]] = []
    verified: list[dict] = []
    unreviewed: list[dict] = []
    resumed_updates: list[dict] = []    # follow-up links decided in an earlier attempt today
    skipped_final = reused = 0
    llm_down = False
    sheet_ok = True                     # flips off after the first failed per-story write (don't burn retries)

    sheet_rows: dict[str, dict] = {}
    if sheet:
        try:
            sheet_rows = sheet.read_day(today)
        except Exception as ex:
            log.warning("Could not read today's saved reviews from the sheet (%s)", str(ex)[:200])

    def save_now(s: dict, fields: dict) -> None:
        """Persist ONE story's verdict immediately (local cache + sheet) so a later failure cannot lose it."""
        nonlocal sheet_ok
        if cache:
            cache.put_review(s["id"], _hash(s), fields)
        if sheet and sheet_ok:
            try:
                sheet.update_one(today, s["id"], fields)
            except Exception as ex:
                sheet_ok = False
                log.warning("Per-story sheet save failed (%s); the cache keeps the verdicts and the sheet is "
                            "written once at the end of review", str(ex)[:200])

    # ---- 1. verify each story against its own article text (skipping any verdict already saved today)
    for i, s in enumerate(candidates):
        prior = _prior(s, sheet_rows, cache)
        if prior:
            status = prior["status"]
            if status in ("verified", "update"):
                imp = _importance(prior.get("importance"))
                s["review_summary"] = str(prior.get("summary") or s["title"])[:400]
                s["importance"] = imp
                s["score"] = imp + (3 if s.get("kev") else 0)
                rows[s["id"]] = {"importance": imp, "summary": s["review_summary"],
                                 "review_notes": str(prior.get("review_notes", "")), "status": "verified"}
                if status == "update" and prior.get("update_of") and prior.get("update_summary"):
                    resumed_updates.append({"id": s["id"], "previous_id": prior["update_of"],
                                            "update_summary": prior["update_summary"]})
                verified.append(s)
                reused += 1
                log.info("REVIEW reused saved verdict (verified, importance %d): %s", imp, s["title"][:80])
            else:   # rejected / duplicate / already_covered / used: already decided, keep it out
                skipped_final += 1
                log.info("REVIEW skipped, already decided earlier today (%s): %s", status, s["title"][:80])
            continue
        if i >= max_review or llm_down:
            unreviewed.append(s)
            continue
        try:
            v = generate_json(VERIFY_PROMPT.format(
                title=s["title"], source=s["source"], published=s["published_label"], url=s["url"],
                text=s["text"][:5000]), SYSTEM, temperature=0.0, role="review")
        except LLMUnavailable as ex:
            log.error("Review: LLM unavailable, passing the remaining stories on unreviewed: %s", str(ex)[:200])
            llm_down = True
            unreviewed.append(s)
            continue
        except Exception as ex:
            log.warning("Review failed for '%s': %s", s["title"][:60], str(ex)[:150])
            unreviewed.append(s)
            continue
        imp = _importance(v.get("importance", 5))
        s["review_summary"] = str(v.get("summary", ""))[:400]
        s["importance"] = imp
        rows[s["id"]] = {"importance": imp, "summary": s["review_summary"], "review_notes": str(v.get("reason", ""))}
        if v.get("verified") is True:
            s["score"] = imp + (3 if s.get("kev") else 0)
            rows[s["id"]]["status"] = "verified"
            verified.append(s)
            log.info("REVIEW verified  (importance %d): %s", imp, s["title"][:80])
        else:
            rows[s["id"]]["status"] = "rejected"
            log.warning("REVIEW rejected: %s -- %s", s["title"][:70], str(v.get("reason", ""))[:150])
        save_now(s, rows[s["id"]])          # <- saved the moment this single story has its verdict

    # ---- 2. duplicates / already covered / updates to previous news
    drop: set[str] = set()
    if verified:
        today_items = [{"id": s["id"], "title": s["title"], "summary": s["review_summary"]} for s in verified]
        try:
            c = generate_json(COMPARE_PROMPT.format(today=_fmt(today_items), previous=_fmt(previous[:60], True)),
                              SYSTEM, temperature=0.0, role="review")
        except Exception as ex:
            log.warning("Review comparison failed (%s); treating all verified stories as new", str(ex)[:150])
            c = {}
        by_id = {s["id"]: s for s in verified}
        prev_by_id = {p["id"]: p for p in previous}
        for d in c.get("duplicates", []) or []:
            keep = d.get("keep")
            for x in d.get("drop", []) or []:
                if x in by_id and keep in by_id and x != keep:
                    drop.add(x)
                    rows[x].update(status="duplicate", review_notes=f"duplicate of {keep}")
        for x in c.get("already_covered", []) or []:
            if x in by_id and x not in drop:
                drop.add(x)
                rows[x].update(status="already_covered", review_notes="already covered earlier, nothing new")
        fresh_updates = c.get("updates", []) or []
        seen_update_ids = {u.get("id") for u in fresh_updates}
        for u in fresh_updates + [r for r in resumed_updates if r["id"] not in seen_update_ids]:
            x, p = u.get("id"), u.get("previous_id")
            if x in by_id and p in prev_by_id and x not in drop and u.get("update_summary"):
                s = by_id[x]
                s.update({"is_followup": True, "previous_story_id": p, "previous_title": prev_by_id[p]["title"],
                          "update_summary": str(u["update_summary"])[:300]})
                rows[x].update(status="update", update_of=p, update_summary=s["update_summary"])
                logs.append((p, f"{today}: update - {s['update_summary']} ({s['url']})"))
                log.info("REVIEW update of earlier story '%s': %s", prev_by_id[p]["title"][:50], s["title"][:60])

    # ---- 3. save everything back (the compare outcome is only known now; verdicts were already saved above)
    if cache:
        by_all = {s["id"]: s for s in candidates}
        for sid, f in rows.items():
            if sid in by_all:
                cache.put_review(sid, _hash(by_all[sid]), f)
    if sheet:
        try:
            sheet.update_many(today, [(sid, f) for sid, f in rows.items()], logs)
        except Exception as ex:
            log.warning("Google Sheet update failed (%s); continuing", str(ex)[:200])

    out = sorted([s for s in verified if s["id"] not in drop], key=lambda s: -s["score"])
    if allow_unreviewed:
        out += unreviewed
    elif unreviewed:
        log.warning("Holding back %d unreviewed stories (news.allow_unreviewed is false); a retry will review them",
                    len(unreviewed))
    log.info("Review done: %d verified (%d reused from earlier today), %d dropped (duplicate/already covered), "
             "%d rejected, %d unreviewed, %d already decided earlier, %d updates to earlier news",
             len(verified) - len(drop), reused, len(drop),
             sum(1 for r in rows.values() if r.get("status") == "rejected"), len(unreviewed), skipped_final,
             sum(1 for s in out if s.get("is_followup")))
    return out
