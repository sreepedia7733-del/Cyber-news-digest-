"""Stage 2: Gemini reviews what ChatGPT gathered, cross-checks it, and links it to previous news.

For every gathered story (article text already fetched from its link):
  1. verify   - does the article text support the headline? is it real cybersecurity news? how important is it?
  2. compare  - across today's batch and the previous 30 days: drop duplicates, drop stories with nothing new,
                and mark stories that are a real development of an earlier one as follow-up updates.
Results are written to the Google Sheet. Returns the verified stories (best first) for stage 3, where Gemini
writes the summaries/scripts (ai/scripts.py).
Review failures are never fatal: an unreviewed story is passed on and still faces the script fact-check.
"""
from ..utils import log
from .llm import LLMUnavailable, generate_json
from .priority import is_critical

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
  Give the matching previous id as previous_id.
- updates: a TODAY'S story about an event in PREVIOUSLY COVERED that has a concrete new development
  (patch released, new exploitation, confirmed impact, attribution, arrests, restoration). update_summary:
  at most 40 words, only what is new, using only that story's summary. Do not infer.
- Only use ids that appear in the lists above. When unsure, leave a story out of all three lists (it stays new).

Return JSON:
{{"duplicates": [{{"keep": "id", "drop": ["id"]}}],
  "already_covered": [{{"id": "today id", "previous_id": "previous id"}}],
  "updates": [{{"id": "today id", "previous_id": "previous id", "update_summary": "..."}}]}}"""


def _fmt(items, with_date=False) -> str:
    return "\n".join(f'- id={i["id"]}{" date=" + i["date"] if with_date else ""} | {i["title"][:140]} | '
                     f'{(i.get("summary") or "")[:300]}' for i in items) or "(none)"


def review_candidates(candidates: list[dict], previous: list[dict], cfg: dict, sheet, today: str) -> list[dict]:
    max_review = int(cfg.get("news", {}).get("review_max", 16))
    rows: dict[str, dict] = {}          # story_id -> sheet fields
    logs: list[tuple[str, str]] = []
    verified: list[dict] = []
    unreviewed: list[dict] = []
    llm_down = False

    # ---- 1. verify each story against its own article text
    for i, s in enumerate(candidates):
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
        try:
            imp = max(1, min(10, int(v.get("importance", 5))))
        except (TypeError, ValueError):
            imp = 5
        s["review_summary"] = str(v.get("summary", ""))[:400]
        s["importance"] = imp
        rows[s["id"]] = {"importance": imp, "summary": s["review_summary"], "review_notes": str(v.get("reason", ""))}
        # A KEV-listed / CVSS>=9 story is never rejected here: the article page may just have been blocked (403).
        keep_anyway = v.get("verified") is not True and (s.get("kev") or float(s.get("cvss") or 0) >= 9.0)
        if keep_anyway:
            log.warning("REVIEW kept critical story despite reviewer doubt (%s): %s", str(v.get("reason", ""))[:100], s["title"][:70])
            imp = max(imp, 8)
            s["importance"] = imp
            rows[s["id"]]["importance"] = imp
        if v.get("verified") is True or keep_anyway:
            s["score"] = imp + (3 if s.get("kev") else 0)
            rows[s["id"]]["status"] = "verified"
            verified.append(s)
            log.info("REVIEW verified  (importance %d): %s", imp, s["title"][:80])
        else:
            rows[s["id"]]["status"] = "rejected"
            log.warning("REVIEW rejected: %s -- %s", s["title"][:70], str(v.get("reason", ""))[:150])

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
                    gone, kept = (keep, x) if (is_critical(by_id[x]) and not is_critical(by_id[keep])) else (x, keep)
                    drop.add(gone)       # never drop the critical copy in favour of a non-critical one
                    rows[gone].update(status="duplicate", review_notes=f"duplicate of {kept}")
        for item in c.get("already_covered", []) or []:
            x = item.get("id") if isinstance(item, dict) else item       # older replies were plain id strings
            p = item.get("previous_id") if isinstance(item, dict) else None
            if x not in by_id or x in drop:
                continue
            s = by_id[x]
            if is_critical(s):
                # Top critical news is never dropped. It repeats an earlier story, so keep it and label it an update.
                s["update_label"] = True
                s["update_summary"] = s.get("review_summary", "")[:300]
                if p in prev_by_id:
                    s.update({"is_followup": True, "previous_story_id": p, "previous_title": prev_by_id[p]["title"]})
                rows[x].update(status="update", update_of=p or "", update_summary=s["update_summary"])
                log.info("REVIEW critical story repeats earlier news - kept as an UPDATE: %s", s["title"][:70])
                continue
            drop.add(x)
            rows[x].update(status="already_covered", review_notes="already covered earlier, nothing new")
        for u in c.get("updates", []) or []:
            x, p = u.get("id"), u.get("previous_id")
            if x in by_id and p in prev_by_id and x not in drop and u.get("update_summary"):
                s = by_id[x]
                s.update({"is_followup": True, "previous_story_id": p, "previous_title": prev_by_id[p]["title"],
                          "update_summary": str(u["update_summary"])[:300]})
                rows[x].update(status="update", update_of=p, update_summary=s["update_summary"])
                logs.append((p, f"{today}: update - {s['update_summary']} ({s['url']})"))
                log.info("REVIEW update of earlier story '%s': %s", prev_by_id[p]["title"][:50], s["title"][:60])

    # ---- 3. save everything back to the sheet
    if sheet:
        try:
            sheet.update_many(today, [(sid, f) for sid, f in rows.items()], logs)
        except Exception as ex:
            log.warning("Google Sheet update failed (%s); continuing", str(ex)[:200])

    out = sorted([s for s in verified if s["id"] not in drop], key=lambda s: -s["score"]) + unreviewed
    log.info("Review done: %d verified, %d dropped (duplicate/already covered), %d rejected, %d unreviewed, "
             "%d updates to earlier news", len(verified) - len(drop), len(drop),
             sum(1 for r in rows.values() if r.get("status") == "rejected"), len(unreviewed),
             sum(1 for s in out if s.get("is_followup")))
    return out
