"""News intelligence: collect -> date filter -> dedupe -> verify source -> enrich -> rank."""
import hashlib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import requests
import trafilatura
from rapidfuzz import fuzz

from ..utils import IST, log, load_yaml, sleep_polite, env

UA = {"User-Agent": "Mozilla/5.0 (compatible; CyberDigestBot/1.0)"}
UA_ARTICLE = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Safari/537.36", "Accept-Language": "en"}   # some sites 403 the bot UA
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.I)
TRACK_RE = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|cid$)")
KEYWORDS = {
    "zero-day": 10, "0-day": 10, "actively exploited": 10, "exploited in the wild": 10,
    "ransomware": 6, "supply chain": 6, "breach": 5, "critical": 5, "remote code execution": 5,
    "rce": 4, "backdoor": 4, "data leak": 4, "botnet": 3, "phishing": 2,
}
ENTERPRISE = ["microsoft", "cisco", "fortinet", "vmware", "palo alto", "ivanti", "chrome", "android",
              "windows", "linux", "citrix", "sap", "oracle", "apple", "aws", "azure"]
INDIA = ["india", "indian", "cert-in", "upi", "aadhaar", "rbi", "npci"]


def canonical(url: str) -> str:
    p = urlparse(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query) if not TRACK_RE.match(k)]
    host = p.netloc.lower().removeprefix("www.")
    return urlunparse((p.scheme or "https", host, p.path.rstrip("/"), "", urlencode(q), ""))


def collect_items(feeds: list[dict], window_hours: int) -> list[dict]:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=window_hours)
    items = []
    for f in feeds:
        try:
            r = requests.get(f["url"], headers=UA, timeout=25)
            r.raise_for_status()
            d = feedparser.parse(r.content)
        except Exception as ex:
            log.warning("Feed failed: %s (%s)", f["name"], ex)
            continue
        kept = 0
        for e in d.entries:
            pub_ts = e.get("published_parsed") or e.get("created_parsed")
            upd_ts = e.get("updated_parsed")
            activity_ts = upd_ts or pub_ts
            link = e.get("link")
            if not activity_ts or not link:
                continue
            activity = datetime(*activity_ts[:6], tzinfo=timezone.utc)
            pub = datetime(*pub_ts[:6], tzinfo=timezone.utc) if pub_ts else activity
            updated = datetime(*upd_ts[:6], tzinfo=timezone.utc) if upd_ts else None
            if not (cutoff <= activity <= now + timedelta(hours=1)):
                continue
            summary = re.sub(r"<[^>]+>", " ", e.get("summary", ""))
            title = e.get("title", "").strip()
            items.append({
                "title": title, "url": canonical(link), "raw_url": link, "source": f["name"],
                "primary": bool(f.get("primary")), "india": bool(f.get("india")),
                "published": pub, "updated": updated, "activity": activity,
                "summary": summary.strip()[:1500],
                "cves": {c.upper() for c in CVE_RE.findall(title + " " + summary)},
            })
            kept += 1
        log.info("Feed %-22s %d items in window", f["name"], kept)
    return items


def cluster(items: list[dict]) -> list[dict]:
    clusters: list[dict] = []
    for it in sorted(items, key=lambda x: x["published"]):
        for c in clusters:
            if (it["url"] in c["urls"] or (it["cves"] & c["cves"])
                    or fuzz.token_sort_ratio(it["title"], c["title"]) >= 72):
                c["items"].append(it)
                c["urls"].add(it["url"])
                c["cves"] |= it["cves"]
                break
        else:
            clusters.append({"title": it["title"], "items": [it], "urls": {it["url"]}, "cves": set(it["cves"])})
    for c in clusters:
        c["items"].sort(key=lambda x: (not x["primary"], x["published"]))
        c["title"] = c["items"][0]["title"]
    return clusters


def prelim_score(c: dict) -> float:
    blob = " ".join(i["title"] + " " + i["summary"] for i in c["items"]).lower()
    s = sum(w for k, w in KEYWORDS.items() if k in blob)
    s += min(len({i["source"] for i in c["items"]}), 5) * 4
    s += 5 if any(i["primary"] for i in c["items"]) else 0
    s += 8 if any(i["india"] for i in c["items"]) or any(k in blob for k in INDIA) else 0
    s += 4 if any(k in blob for k in ENTERPRISE) else 0
    return s + 3 * len(c["cves"])


def fetch_article(item: dict) -> tuple[str, dict]:
    """Return (text, meta). meta has canonical url and page publication date if declared."""
    try:
        r = requests.get(item["raw_url"], headers=UA_ARTICLE, timeout=25)
        r.raise_for_status()
        text = trafilatura.extract(r.text, include_comments=False) or ""
        md = trafilatura.extract_metadata(r.text)
        meta = {"url": getattr(md, "url", None), "date": getattr(md, "date", None)}
        return text, meta
    except Exception as ex:
        log.warning("Article fetch failed %s (%s)", item["raw_url"], ex)
        return "", {}


KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"


def load_kev_catalog() -> dict[str, dict]:
    """CISA KEV catalog as {CVE-ID: entry}. Empty dict if it cannot be loaded."""
    try:
        r = requests.get(KEV_URL, headers=UA_ARTICLE, timeout=40)
        r.raise_for_status()
        return {v["cveID"].upper(): v for v in r.json().get("vulnerabilities", [])}
    except Exception as ex:
        log.warning("KEV load failed: %s", ex)
        return {}


def load_kev() -> set[str]:
    return set(load_kev_catalog())


def kev_note(cves, catalog: dict[str, dict]) -> str:
    """Trusted facts from the CISA KEV catalog for the given CVEs (empty string if none are listed).

    cisa.gov article pages often answer 403 to the runner, so the fact-checker would otherwise never see
    that a flaw is actively exploited. These lines come from the catalog itself, not from a model.
    """
    lines = []
    for cve in cves:
        e = catalog.get(str(cve).upper())
        if e:
            lines.append(f"{e['cveID']}: listed in the CISA Known Exploited Vulnerabilities catalog "
                         f"(added {e.get('dateAdded', 'n/a')}), i.e. known to be exploited in the wild. "
                         f"Vendor/product: {e.get('vendorProject', 'n/a')} {e.get('product', '')}. "
                         f"{e.get('shortDescription', '')} Required action: {e.get('requiredAction', 'n/a')}")
    return "\n".join(lines)


def nvd_cvss(cve: str) -> tuple[bool, float | None]:
    """(exists_in_nvd, base_score)."""
    headers = dict(UA)
    key = env("NVD_API_KEY", required=False)
    if key:
        headers["apiKey"] = key
    try:
        r = requests.get("https://services.nvd.nist.gov/rest/json/cves/2.0", params={"cveId": cve},
                         headers=headers, timeout=40)
        if r.status_code != 200:
            return True, None  # cannot verify -> don't discard
        vulns = r.json().get("vulnerabilities", [])
        if not vulns:
            return False, None
        metrics = vulns[0]["cve"].get("metrics", {})
        for k in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
            if metrics.get(k):
                return True, float(metrics[k][0]["cvssData"]["baseScore"])
        return True, None
    except Exception as ex:
        log.warning("NVD lookup failed %s: %s", cve, ex)
        return True, None
    finally:
        sleep_polite(0.7 if key else 6.5)  # NVD public rate limit


def epss_scores(cves: list[str]) -> dict[str, float]:
    if not cves:
        return {}
    try:
        r = requests.get("https://api.first.org/data/v1/epss", params={"cve": ",".join(cves)}, timeout=30)
        return {d["cve"].upper(): float(d["epss"]) for d in r.json().get("data", [])}
    except Exception as ex:
        log.warning("EPSS failed: %s", ex)
        return {}


def fmt_ist(dt_utc: datetime) -> str:
    return dt_utc.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def get_top_stories(cfg: dict, state: dict, now: datetime | None = None,
                    exclude_urls: set[str] | None = None) -> list[dict]:
    ncfg = cfg["news"]
    now = now or datetime.now(IST)
    window = ncfg["window_hours_monday"] if now.weekday() == 0 else ncfg["window_hours"]
    items = collect_items(load_yaml("config/feeds.yaml")["feeds"], window)
    seen = set(state.get("urls", [])) | (exclude_urls or set())
    items = [i for i in items if i["url"] not in seen]
    clusters = [c for c in cluster(items) if not (c["urls"] & seen)]
    log.info("%d items -> %d unique stories after de-duplication", len(items), len(clusters))
    clusters.sort(key=prelim_score, reverse=True)

    kev_cat = load_kev_catalog()
    kev = set(kev_cat)
    cutoff_date = (datetime.now(timezone.utc) - timedelta(hours=window + 24)).date()
    stories = []
    for c in clusters[: ncfg["candidates"]]:
        prim = c["items"][0]
        text, meta = fetch_article(prim)
        # Original-source / date verification
        if meta.get("date"):
            try:
                if datetime.strptime(meta["date"][:10], "%Y-%m-%d").date() < cutoff_date:
                    log.info("Dropped (page date older than window): %s", prim["title"])
                    continue
            except ValueError:
                pass
        if not text:
            text = prim["summary"]
        if len(text) < 200:
            log.info("Dropped (no usable article text): %s", prim["title"])
            continue
        verified, cvss = [], None
        for cve in sorted(c["cves"])[:2]:
            ok, score = nvd_cvss(cve)
            if ok:
                verified.append(cve)
                cvss = max(cvss or 0, score or 0) or cvss
        epss = epss_scores(verified)
        is_kev = any(v in kev for v in verified)
        score = prelim_score(c) + (40 if is_kev else 0) + (cvss or 0) * 4 + max(epss.values(), default=0) * 20
        stories.append({
            "id": hashlib.sha1(prim["url"].encode()).hexdigest()[:8],
            "title": prim["title"], "url": meta.get("url") or prim["raw_url"], "source": prim["source"],
            "published_label": fmt_ist(prim["published"]),
            "sources": [{"name": i["source"], "url": i["raw_url"], "published_label": fmt_ist(i["published"])}
                        for i in c["items"][:4]],
            "cves": verified, "cvss": cvss, "epss": max(epss.values(), default=None), "kev": is_kev,
            "score": round(score, 1), "text": text[: ncfg["max_article_chars"]],
            "all_urls": sorted(c["urls"]), "kev_notes": kev_note(verified, kev_cat),
        })
    stories.sort(key=lambda s: s["score"], reverse=True)
    for s in stories:
        log.info("RANK %6.1f  KEV=%s CVSS=%s  %s", s["score"], s["kev"], s["cvss"], s["title"][:80])
    return stories


def get_followup_candidates(cfg: dict, state: dict, now: datetime | None = None) -> list[dict]:
    """Find recent feed items that may update a story published within the monitoring window.

    Matching is deliberately conservative: same CVE, same canonical URL, or strong title similarity.
    Gemini then decides whether the candidate contains a material, source-supported development.
    """
    now = now or datetime.now(IST)
    days = int(cfg.get("news", {}).get("followup_days", 30))
    tracked = state.get("stories", {})
    active = []
    for story_id, story in tracked.items():
        try:
            first = datetime.fromisoformat(story["first_published"])
            if first.tzinfo is None:
                first = first.replace(tzinfo=IST)
            if now - first.astimezone(IST) <= timedelta(days=days):
                active.append((story_id, story))
        except (KeyError, ValueError, TypeError):
            continue
    if not active:
        log.info("No previously published stories within %d-day follow-up window", days)
        return []

    window = int(cfg.get("news", {}).get("followup_window_hours", 36))
    items = collect_items(load_yaml("config/feeds.yaml")["feeds"], window)
    results, used = [], set()
    for item in sorted(items, key=lambda x: x.get("activity") or x["published"], reverse=True):
        for story_id, old in active:
            old_urls = set(old.get("urls", []))
            old_cves = {x.upper() for x in old.get("cves", [])}
            same_url = item["url"] in old_urls
            shared_cves = item["cves"] & old_cves
            title_score = fuzz.token_set_ratio(item["title"], old.get("title", ""))
            if not (same_url or shared_cves or title_score >= 84):
                continue
            # Do not reprocess the exact original article URL unless the feed explicitly reports a later update.
            if same_url and not item.get("updated"):
                continue
            key = (story_id, item["url"])
            if key in used:
                continue
            used.add(key)
            text, meta = fetch_article(item)
            if not text:
                text = item["summary"]
            if len(text) < 120:
                log.info("Follow-up candidate lacks usable text: %s", item["title"][:90])
                continue
            results.append({
                "story_id": story_id, "previous_title": old.get("title", ""),
                "previous_summary": old.get("summary", ""), "previous_cves": sorted(old_cves),
                "title": item["title"], "url": meta.get("url") or item["raw_url"],
                "canonical_url": item["url"], "source": item["source"],
                "published_label": fmt_ist(item.get("activity") or item["published"]),
                "text": text[:int(cfg.get("news", {}).get("max_article_chars", 6000))],
                "cves": sorted(item["cves"] | old_cves), "all_urls": [item["url"]],
                "match_reason": "same_url" if same_url else "shared_cve" if shared_cves else "title_similarity",
            })
            break
    log.info("Found %d follow-up candidates from %d active stories", len(results), len(active))
    return results
