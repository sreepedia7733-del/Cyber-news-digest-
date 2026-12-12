"""Publish each day's digest as a podcast episode.

Spotify has no upload API: it polls a podcast RSS feed. So this module extracts the audio from the finished
video, saves it next to a feed.xml in the GitHub Pages checkout (site_dir), and adds an <item> for the day.
The workflow then pushes site_dir to the gh-pages branch. Submit the feed URL to Spotify for Creators once.
"""
import email.utils
import re
import shutil
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from ..utils import ROOT, env, log, media_duration, now_ist, run

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ET.register_namespace("itunes", ITUNES)


def _it(tag: str) -> str:
    return f"{{{ITUNES}}}{tag}"


def _clean_description(desc: str) -> str:
    # drop YouTube-style chapter lines ("00:45 Story title") that make no sense in a podcast app
    lines = [ln for ln in desc.splitlines() if not re.match(r"^\s*\d{1,2}:\d{2}", ln)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:3900]


def _new_feed(pc: dict, base: str) -> ET.ElementTree:
    rss = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = pc["title"]
    ET.SubElement(ch, "link").text = base
    ET.SubElement(ch, "description").text = pc["description"]
    ET.SubElement(ch, "language").text = "en"
    ET.SubElement(ch, _it("author")).text = pc.get("author", pc["title"])
    ET.SubElement(ch, _it("explicit")).text = "false"
    ET.SubElement(ch, _it("type")).text = "episodic"
    ET.SubElement(ch, _it("image"), {"href": f"{base}/cover.jpg"})
    ET.SubElement(ch, _it("category"), {"text": "Technology"})
    owner = ET.SubElement(ch, _it("owner"))
    ET.SubElement(owner, _it("name")).text = pc.get("author", pc["title"])
    ET.SubElement(owner, _it("email")).text = env("PODCAST_EMAIL", required=False) or env("MAIL_TO", required=False) or ""
    return ET.ElementTree(rss)


def publish(mp4: Path, thumb: Path | None, title: str, description: str, d, cfg: dict) -> str | None:
    """Add the day's episode to the feed. Returns the episode URL, or None if podcasting is disabled."""
    pc = cfg.get("podcast") or {}
    if not pc.get("enabled"):
        return None
    base = pc["base_url"].rstrip("/")
    site = (ROOT / pc.get("site_dir", "site")).resolve()
    (site / "episodes").mkdir(parents=True, exist_ok=True)

    # cover art (Spotify wants a square 1400-3000px JPG/PNG): made once from the video thumbnail
    cover = site / "cover.jpg"
    if not cover.exists() and thumb and Path(thumb).exists():
        run(["ffmpeg", "-y", "-i", str(thumb), "-vf", "crop=ih:ih,scale=1400:1400", "-q:v", "2", str(cover)])

    mp3 = site / "episodes" / f"cybernews-{d.isoformat()}.mp3"
    run(["ffmpeg", "-y", "-i", str(mp4), "-vn", "-ac", "1", "-ar", "44100", "-b:a", "96k", str(mp3)])
    seconds = int(media_duration(mp3))
    url = f"{base}/episodes/{mp3.name}"

    feed_path = site / "feed.xml"
    tree = ET.parse(feed_path) if feed_path.exists() else _new_feed(pc, base)
    ch = tree.getroot().find("channel")
    guid = f"cybernews-{d.isoformat()}"
    for old in ch.findall("item"):      # re-running the same day replaces that day's episode
        if (old.findtext("guid") or "") == guid:
            ch.remove(old)

    item = ET.Element("item")
    ET.SubElement(item, "title").text = title
    ET.SubElement(item, "description").text = _clean_description(description)
    ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = guid
    ET.SubElement(item, "pubDate").text = email.utils.format_datetime(now_ist())
    ET.SubElement(item, "enclosure", {"url": url, "length": str(mp3.stat().st_size), "type": "audio/mpeg"})
    ET.SubElement(item, _it("duration")).text = str(seconds)
    ET.SubElement(item, _it("explicit")).text = "false"
    first_item = ch.find("item")        # newest first
    if first_item is None:
        ch.append(item)
    else:
        ch.insert(list(ch).index(first_item), item)

    ET.indent(tree, space="  ")
    tree.write(feed_path, encoding="utf-8", xml_declaration=True)
    (site / ".nojekyll").touch()
    log.info("Podcast episode added: %s (%d s). Feed: %s/feed.xml", url, seconds, base)
    return url
