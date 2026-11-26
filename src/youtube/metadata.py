import re

from ..ai.scripts import date_label


def _ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60:02}:{sec % 60:02}"


def short_date(lang: str, d) -> str:
    return d.strftime("%d %b %Y")


def build_title(cfg: dict, lang: str, d, headline: str) -> str:
    t = cfg["youtube"]["titles"][lang].format(date=short_date(lang, d), headline=headline)
    return t if len(t) <= 100 else t[:97].rstrip() + "..."


def build_tags(cfg: dict, stories: list[dict]) -> list[str]:
    tags = list(cfg["youtube"]["base_tags"])
    for s in stories:
        tags += s["cves"][:2]
        tags += [w for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{3,}", s["title"])][:2]
    seen, out = set(), []
    for t in tags:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def build_description(lang: str, stories: list[dict], story_offsets: list[float], d) -> str:
    head = "Today's top cybersecurity stories - " + short_date("en", d)
    out = [head, "", "00:00 Intro"]
    for story, offset in zip(stories, story_offsets):
        out.append(f"{_ts(offset)} {story['en']['headline']}")
    out += ["", "SOURCES"]
    for story in stories:
        out.append(f"• {story['en']['headline']}")
        for source in story["sources"]:
            out.append(f"   {source['name']} ({source['published_label']}): {source['url']}")
    out += ["", "Script prepared with AI assistance and narrated with a synthetic voice. Always verify details "
            "with the original sources before acting.", "#cybersecurity #infosec #cybernews"]
    return "\n".join(out)
