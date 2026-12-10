"""HTML/CSS animated scene templates. Animations are CSS keyframes that the renderer seeks frame by frame."""
import html

SEV_COLOR = {"Critical": "#ff3b5c", "High": "#ff8a3d", "Medium": "#ffd23f", "Low": "#3ddc97"}
LABELS = {
    "en": {"brand": "DAILY CYBERSECURITY DIGEST", "source": "Source", "sev": {k: k.upper() for k in SEV_COLOR},
           "ai": "AI-assisted narration"},
}
ICONS = {
    "what_happened": '<path d="M50 8 L92 86 H8 Z"/><path d="M50 36 V60 M50 70 V74"/>',
    "who_is_affected": '<circle cx="50" cy="50" r="38"/><circle cx="50" cy="50" r="24"/><circle cx="50" cy="50" r="8"/>',
    "why_it_matters": '<path d="M10 70 L35 45 L52 60 L90 20"/><path d="M70 20 H90 V40"/>',
    "what_to_do": '<rect x="18" y="10" width="64" height="80" rx="8"/><path d="M32 34 l8 8 l14 -14 M32 62 l8 8 l14 -14"/>',
    "intro": '<path d="M50 8 L88 22 V50 C88 74 70 90 50 96 C30 90 12 74 12 50 V22 Z"/><path d="M34 52 l12 12 l22 -24"/>',
    "outro": '<path d="M50 8 L88 22 V50 C88 74 70 90 50 96 C30 90 12 74 12 50 V22 Z"/><rect x="36" y="46" width="28" height="22" rx="4"/><path d="M42 46 v-8 a8 8 0 0 1 16 0 v8"/>',
}

CSS = """
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:1920px;height:1080px;overflow:hidden}
body{font-family:'Noto Sans',sans-serif;color:#e8f1ff;
 background:radial-gradient(1200px 700px at 80% 10%,#12306b 0%,transparent 60%),linear-gradient(160deg,#050b1c,#0a1530 60%,#050b1c)}
.grid{position:absolute;inset:0;background-image:linear-gradient(rgba(0,229,255,.07) 1px,transparent 1px),
 linear-gradient(90deg,rgba(0,229,255,.07) 1px,transparent 1px);background-size:64px 64px;
 animation:drift 8s linear infinite}
@keyframes drift{from{background-position:0 0}to{background-position:64px 64px}}
.scan{position:absolute;left:0;right:0;height:140px;background:linear-gradient(transparent,rgba(0,229,255,.10),transparent);
 animation:scan 4s linear infinite}
@keyframes scan{from{top:-140px}to{top:1080px}}
.top{position:absolute;top:44px;left:80px;right:80px;display:flex;justify-content:space-between;align-items:center;
 font-size:26px;letter-spacing:3px;color:#7fe7ff;animation:fade .6s both}
.chip{padding:8px 22px;border-radius:999px;font-weight:700;font-size:24px;letter-spacing:2px;color:#07101f;
 animation:pop .6s .2s both}
.headline{position:absolute;top:128px;left:80px;right:560px;font-size:34px;color:#9db4d8;animation:fade .7s .1s both}
.title{position:absolute;top:200px;left:80px;right:560px;font-size:84px;font-weight:800;line-height:1.15;
 animation:slide .7s .2s both}
.title span{background:linear-gradient(90deg,#00e5ff,#7c6bff);-webkit-background-clip:text;color:transparent}
ul{position:absolute;top:430px;left:80px;right:560px;list-style:none}
li{font-size:46px;line-height:1.35;margin-bottom:26px;padding-left:52px;position:relative;opacity:0;
 animation:slide .6s both}
li::before{content:"";position:absolute;left:0;top:16px;width:22px;height:22px;border-radius:6px;background:#00e5ff;
 box-shadow:0 0 18px #00e5ff}
li:nth-child(1){animation-delay:.7s}li:nth-child(2){animation-delay:1.1s}li:nth-child(3){animation-delay:1.5s}
li:nth-child(4){animation-delay:1.8s}li:nth-child(5){animation-delay:1.9s}li:nth-child(6){animation-delay:2.0s}
li:nth-child(7){animation-delay:2.1s}
.icon{position:absolute;right:120px;top:300px;width:380px;height:380px;animation:pop .9s .3s both}
.icon svg{width:100%;height:100%;fill:none;stroke:#00e5ff;stroke-width:3.5;stroke-linecap:round;stroke-linejoin:round;
 filter:drop-shadow(0 0 18px rgba(0,229,255,.7));animation:pulse 2.4s ease-in-out infinite}
.footer{position:absolute;bottom:150px;left:80px;right:80px;font-size:26px;color:#7f93b8;display:flex;
 justify-content:space-between;animation:fade .8s .5s both}
@keyframes fade{from{opacity:0}to{opacity:1}}
@keyframes slide{from{opacity:0;transform:translateY(28px)}to{opacity:1;transform:none}}
@keyframes pop{from{opacity:0;transform:scale(.6)}to{opacity:1;transform:none}}
@keyframes pulse{50%{filter:drop-shadow(0 0 34px rgba(0,229,255,1))}}
"""


def scene_html(scene: dict, lang: str, date_label: str) -> str:
    L = LABELS[lang]
    e = html.escape
    kind = scene["kind"]
    sev = scene.get("severity")
    chip = (f'<div class="chip" style="background:{SEV_COLOR[sev]}">{e(L["sev"][sev])}</div>' if sev else "")
    headline = f'<div class="headline">{e(scene["headline"])}</div>' if scene.get("headline") else ""
    bullets = "".join(f"<li>{e(b)}</li>" for b in scene["bullets"])
    src = f'{e(L["source"])}: {e(scene["source"])}' if scene.get("source") else e(L["ai"])
    icon = ICONS.get(kind, ICONS["intro"])
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS}</style></head><body>
<div class="grid"></div><div class="scan"></div>
<div class="top"><div>{e(L["brand"])} · {e(date_label)}</div>{chip}</div>
{headline}<div class="title"><span>{e(scene["title"])}</span></div>
<ul>{bullets}</ul>
<div class="icon"><svg viewBox="0 0 100 100">{icon}</svg></div>
<div class="footer"><div>{src}</div><div>{e(L["ai"]) if scene.get("source") else ""}</div></div>
</body></html>"""


def _thumbnail_html_basic(lang: str, date_label: str, headline: str, severity: str | None) -> str:
    L = LABELS[lang]
    e = html.escape
    col = SEV_COLOR.get(severity or "High")
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{CSS}
html,body{{width:1280px;height:720px}}
.t{{position:absolute;left:60px;top:90px;right:60px;font-size:40px;letter-spacing:4px;color:#7fe7ff}}
.h{{position:absolute;left:60px;top:200px;right:60px;font-size:78px;font-weight:800;line-height:1.15}}
.d{{position:absolute;left:60px;bottom:60px;font-size:40px;color:#fff;background:{col};color:#07101f;
 padding:10px 26px;border-radius:12px;font-weight:700}}
.l{{position:absolute;right:60px;bottom:60px;font-size:40px;color:#9db4d8}}
</style></head><body><div class="grid" style="animation:none"></div>
<div class="t">{e(L["brand"])}</div><div class="h">{e(headline)}</div>
<div class="d">{e(date_label)}</div><div class="l">"ENGLISH"</div></body></html>"""


# ---------------------------------------------------------------- cinematic thumbnail (cybernews-thumbnail-designer)
THUMB_ICONS = {
    "warning": ICONS["what_happened"],
    "shield": '<path d="M50 8 L88 22 V50 C88 74 70 90 50 96 C30 90 12 74 12 50 V22 Z"/>'
              '<path d="M50 34 V60 M50 72 V76"/>',   # exclamation, not a check mark: this is an alert
    "lock": '<rect x="22" y="44" width="56" height="44" rx="8"/><path d="M34 44 v-12 a16 16 0 0 1 32 0 v12"/>'
            '<path d="M50 60 v14"/>',
    "bug": '<ellipse cx="50" cy="58" rx="20" ry="26"/><circle cx="50" cy="26" r="9"/><path d="M50 32 V84 M30 52 H12 '
           'M70 52 H88 M31 68 L14 78 M69 68 L86 78 M33 40 L18 30 M67 40 L82 30"/>',
    "server": '<rect x="14" y="14" width="72" height="22" rx="5"/><rect x="14" y="40" width="72" height="22" rx="5"/>'
              '<rect x="14" y="66" width="72" height="22" rx="5"/><path d="M26 25 h4 M26 51 h4 M26 77 h4"/>',
    "key": '<circle cx="32" cy="50" r="16"/><path d="M48 50 H90 M74 50 V64 M84 50 V60"/>',
}
RED, YELLOW = "#ff2d4b", "#ffd23f"


def _fit_headline(words: list[str], width: int = 700, height: int = 440, char_w: float = 0.7, line_h: float = 1.04) -> int:
    """Largest font size (px) at which the words fit the box; widths are estimated for heavy upper-case type."""
    size = 150
    while size > 56:
        lines, cur = 1, 0.0
        for w in words:
            need = len(w) * char_w * size
            if need > width:                 # a single word wider than the column can never fit at this size
                lines += 99
            if cur == 0:
                cur = need
            elif cur + 0.4 * char_w * size + need <= width:
                cur += 0.4 * char_w * size + need
            else:
                lines, cur = lines + 1, need
        if lines * size * line_h <= height:
            return size
        size -= 4
    return 56


def thumbnail_html(lang: str, date_label: str, headline: str, severity: str | None, copy: dict | None = None) -> str:
    """1280x720 thumbnail. With `copy` (from ai/thumbnail.build_copy): black / dark blue / red / yellow cinematic
    layout with one dominant icon and 2-5 large words. Without it, the plain template is used."""
    if not copy:
        return _thumbnail_html_basic(lang, date_label, headline, severity)
    e = html.escape
    L = LABELS[lang]
    words = str(copy["headline"]).split()
    size = _fit_headline(words)
    hl = str(copy.get("highlight_word", "")).upper()
    spans = "".join(
        f'<span class="w{" hl" if w.strip("!?") == hl else ""}">{e(w)}</span> ' for w in words)
    sev = copy.get("severity") or severity or "High"
    chip_col = SEV_COLOR.get(sev, RED)
    icon = THUMB_ICONS.get(copy.get("visual"), THUMB_ICONS["shield"])
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0;padding:0}}
html,body{{width:1280px;height:720px;overflow:hidden}}
body{{font-family:'Noto Sans',sans-serif;color:#fff;
 background:radial-gradient(620px 520px at 82% 52%,rgba(255,45,75,.38) 0%,transparent 70%),
 radial-gradient(900px 500px at 8% 0%,#0d2a66 0%,transparent 65%),linear-gradient(150deg,#02050d,#07122b 55%,#02050d)}}
.grid{{position:absolute;inset:0;background-image:linear-gradient(rgba(0,160,255,.07) 1px,transparent 1px),
 linear-gradient(90deg,rgba(0,160,255,.07) 1px,transparent 1px);background-size:48px 48px}}
.vig{{position:absolute;inset:0;background:radial-gradient(ellipse at center,transparent 55%,rgba(0,0,0,.65) 100%)}}
.bar{{position:absolute;left:70px;top:70px;width:8px;height:64px;background:{YELLOW}}}
.brand{{position:absolute;left:96px;top:70px;font-size:26px;font-weight:700;letter-spacing:4px;color:#9fd8ff}}
.chip{{position:absolute;left:96px;top:104px;font-size:24px;font-weight:800;letter-spacing:2px;color:#07101f;
 background:{chip_col};padding:4px 16px;border-radius:8px}}
.h{{position:absolute;left:70px;top:170px;width:700px;height:440px;display:flex;align-items:center;
 font-size:{size}px;font-weight:900;line-height:1.04;text-transform:uppercase;text-shadow:0 6px 26px rgba(0,0,0,.85)}}
.h div{{width:100%}}
.w{{white-space:nowrap}}
.hl{{color:{YELLOW};text-shadow:0 0 34px rgba(255,210,63,.55),0 6px 26px rgba(0,0,0,.85)}}
.icon{{position:absolute;right:90px;top:150px;width:420px;height:420px}}
.icon svg{{width:100%;height:100%;fill:none;stroke:{RED};stroke-width:3.2;stroke-linecap:round;stroke-linejoin:round;
 filter:drop-shadow(0 0 22px rgba(255,45,75,.85))}}
.dot{{position:absolute;right:112px;top:132px;width:26px;height:26px;border-radius:50%;background:{YELLOW};
 box-shadow:0 0 24px {YELLOW}}}
.date{{position:absolute;left:70px;bottom:64px;font-size:30px;font-weight:700;color:#07101f;background:{YELLOW};
 padding:6px 22px;border-radius:10px}}
</style></head><body><div class="grid"></div><div class="vig"></div>
<div class="bar"></div><div class="brand">{e(L["brand"])}</div><div class="chip">{e(L["sev"].get(sev, sev.upper()))}</div>
<div class="h"><div>{spans}</div></div>
<div class="icon"><svg viewBox="0 0 100 100">{icon}</svg></div><div class="dot"></div>
<div class="date">{e(date_label)}</div></body></html>"""
