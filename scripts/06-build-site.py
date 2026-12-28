#!/usr/bin/env python3
"""Stage 6 -- build the static search site into site/ from corpus/corpus.json.

Produces one HTML page per session plus an index page with a Pagefind
search UI (filters: type, year, speaker, country). Every transcript
segment is an anchor target and carries a deep-link to that exact second
of the YouTube video, so a search result lands you on the matching
passage with the video link right there.

After running this, index the output:

    npx -y pagefind --site site

(06-build-site.py calls that automatically unless --no-index is passed.)

Usage:
    python3 scripts/06-build-site.py [--no-index]
"""
import datetime
import hashlib
import html
import json
import os
import re
import shutil
import struct
import subprocess
import unicodedata
import sys
import zipfile
from fpdf import FPDF
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib_sentences import split_sentences
import lib_speakers
from lib_speakers import is_not_speaker
from lib_media import TYPES, label, slug  # noqa: E402
import lib_seo  # noqa: E402
import lib_frame  # noqa: E402  shared techspressionism.com menu + footer (WordPress is the source)
import lib_wikipedia  # noqa: E402
import lib_voicehints  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CORPUS_JSON = ROOT / "corpus" / "corpus.json"
SITE_DIR = ROOT / "site"
SCREENSHARES = {}      # video_id -> [{start, end, name}], from data/screenshares/*.json (Stage 3e: found from the recording's own video)
for _p in sorted((ROOT / "data" / "screenshares").glob("*.json")) if (ROOT / "data" / "screenshares").is_dir() else []:
    _d = json.loads(_p.read_text())
    SCREENSHARES[_d["video_id"]] = _d["shares"]
THUMBNAILS_SRC_DIR = ROOT / "assets" / "thumbnails"  # tracked in git -- CI has no access to raw/
OG_DEFAULT_SRC = ROOT / "assets" / "og-default.jpg"   # 1200x630 share picture for every page that is not a recording (Colin, 2026-09-24)
OG_SRC_DIR = ROOT / "assets" / "og"      # tracked in git -- one 1200x630 picture per recording (scripts/collect-og-images.py)
OG_OUT_DIR = SITE_DIR / "og"
OG_W, OG_H = 1200, 630
THUMBNAILS_OUT_DIR = SITE_DIR / "thumbnails"
SMALL_THUMBS_SRC_DIR = ROOT / "assets" / "thumbnails-small"   # 240 px, for the sidebar lists (make-small-thumbnails.py)
SMALL_THUMBS_OUT_DIR = SITE_DIR / "thumbnails-small"

MONTHS = ["", "January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]


def e(s):
    return html.escape(str(s) if s is not None else "")


# "Suggest a correction": a link after each passage that opens the Gravity Form on techspressionism.com with
# the recording, time and passage already filled in (Gravity Forms populates fields from the address).
# Hidden unless data/site-config.json sets suggest_url, so nothing changes on the site until that is set.
SITE_CONFIG = json.loads((ROOT / "data" / "site-config.json").read_text()) if (ROOT / "data" / "site-config.json").exists() else {}
# Merged/removed artist pages: old id -> new id (or null for the artist index). See data/artist-redirects.json.
# Recordings discussed in The Techspressionist Journal: slug -> [{title, url}]. See data/journal-mentions.json.
JOURNAL_MENTIONS = {k: v for k, v in json.loads((ROOT / "data" / "journal-mentions.json").read_text()).items() if k != "_comment"} \
    if (ROOT / "data" / "journal-mentions.json").exists() else {}
# Press articles about a recording: slug -> [{title, outlet, date, url, language}]. See data/press-mentions.json (Colin 2026-12-15, Salon 113 India).
PRESS_MENTIONS = {k: v for k, v in json.loads((ROOT / "data" / "press-mentions.json").read_text()).items() if k != "_comment"} \
    if (ROOT / "data" / "press-mentions.json").exists() else {}
ARTIST_REDIRECTS = {k: v for k, v in json.loads((ROOT / "data" / "artist-redirects.json").read_text()).items() if k != "_comment"} \
    if (ROOT / "data" / "artist-redirects.json").exists() else {}
SUGGEST_MAX = 1200  # characters of the passage carried in the address; a longer one is cut at a word boundary
# "▶ watch" links start a few seconds BEFORE the passage: speech timing is only accurate to about a second
# (a few seconds on recordings whose Zoom timing was converted), and a listener needs a beat of context.
# The printed timecode and the citation keep the exact time.
WATCH_LEAD_IN = max(0, int(SITE_CONFIG.get("watch_lead_in_seconds", 3)))
# the timecode pills seek the inline player to just before the paragraph's first word
# recordings listed newest first by number, except those named in data/site-config.json "list_at_bottom" (the oldest recording of a series,
# numbered later than it was recorded): they go to the bottom of their list
LIST_AT_BOTTOM = set(SITE_CONFIG.get("list_at_bottom", []))


def list_order(x):
    return (f"{x.get('type', 'salon')}-{int(x['number']):03d}" in LIST_AT_BOTTOM, -x["number"])


PILL_LEAD_IN = max(0.0, float(SITE_CONFIG.get("pill_lead_in_seconds", 1)))


# Each page links back to the recording's own page on techspressionism.com (data/site-pages.json).
_SITE_PAGES_PATH = ROOT / "data" / "site-pages.json"
SITE_PAGES = json.loads(_SITE_PAGES_PATH.read_text()).get("pages", {}) if _SITE_PAGES_PATH.exists() else {}


_LINK_STATUS_PATH = ROOT / "data" / "link-status.json"
LINK_STATUS = json.loads(_LINK_STATUS_PATH.read_text()) if _LINK_STATUS_PATH.exists() else {}


_LINK_OVERRIDES_PATH = ROOT / "data" / "link-overrides.json"
URL_OVERRIDES = (json.loads(_LINK_OVERRIDES_PATH.read_text()).get("_urls", {}) if _LINK_OVERRIDES_PATH.exists() else {})   # {old address: new, or "" for plain text} in video descriptions


def link_ok(url):
    """False for an address the link check found broken or parked (data/link-status.json); such links are left out of the pages."""
    return LINK_STATUS.get(url, {}).get("status") not in ("broken", "parked")


def canonical_base():
    """The archive's final public address (data/site-config.json). The environment variable TVA_CANONICAL_BASE overrides it,
    to try a build with the final address (staging) without editing the config."""
    return (os.environ.get("TVA_CANONICAL_BASE") or SITE_CONFIG.get("canonical_base") or "").strip().rstrip("/")


def noindex():
    """True while search engines should not list the pages: data/site-config.json "beta_noindex", or the environment variable
    TVA_NOINDEX=1, which forces it for one build. The GitHub Pages test copy is built with TVA_NOINDEX=1 (see .github/workflows/deploy.yml),
    so it stays out of search results after the real site at techspressionism.com/archive/ has been opened to them."""
    return bool(SITE_CONFIG.get("beta_noindex")) or os.environ.get("TVA_NOINDEX") == "1"


_RECORDING_PAGE = re.compile(r"^((?:salon|interview|roundtable|presentation)-[0-9]{3})\.html$")
_ARTIST_PAGE = re.compile(r"^artist-(.+)\.html$")
ASSET_PREFIXES = ("style.css", "artist-images/", "thumbnails/", "thumbnails-small/", "pagefind/", "data/", "times/", "transcripts/", "llms.txt", "sitemap.xml")


CSS_VERSION = ""      # set in main() from the stylesheet's content
PAGE_NAMES = {}       # recording id (salon-081) -> the address folder it has on the site (salon-081-open-studios); set in main()


def page_name(entry):
    """A recording's address: its id (which never changes) plus the words that describe it: the interviewee for an interview, the title for the rest.
    The words are for people, search engines and AI tools reading the link; the id is what makes it unique."""
    rid = slug(entry)
    words = entry.get("interviewee") if entry.get("type") == "interview" else entry.get("session_title")
    text = str(words or "").translate(str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "ß": "ss", "đ": "d", "ł": "l", "Ł": "L"}))
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text.replace("&", " and ")).strip("-")
    parts, size = [], len(rid)
    for w in text.split("-"):
        if w and size + 1 + len(w) <= 64:
            parts.append(w)
            size += 1 + len(w)
    return rid + ("-" + "-".join(parts) if parts else "")


def clean_path(target):
    """The address a page has on the site, without .html (a folder with an index page, like a WordPress page):
    salon-081.html -> salon-081/, artist-x.html -> artist/x/, about.html -> about/, index.html?type=Salon -> ?type=Salon.
    Anything else (an asset, an absolute address) is returned unchanged."""
    path, rest = re.match(r"^([^?#]*)(.*)$", target).groups()
    if path == "index.html":
        return rest
    if path == "about.html":
        return "about/" + rest
    if path in ("salons.html", "interviews.html", "roundtables.html", "presentations.html", "artists.html"):
        return path[:-5] + "/" + rest
    m = _RECORDING_PAGE.match(path)
    if m:
        return PAGE_NAMES.get(m.group(1), m.group(1)) + "/" + rest
    m = _ARTIST_PAGE.match(path)
    if m:
        return "artist/" + m.group(1) + "/" + rest
    return target


def nest(page_html, depth):
    """Make a finished page ready to sit `depth` folders below the site root: its links to other pages become clean addresses and every
    relative link and asset path gets the matching number of ../ in front. (Recording pages and About are one folder down, artist pages two.)"""
    root = "../" * depth
    home = root or "./"
    if CSS_VERSION:                                   # a changed stylesheet gets a new address, so visitors never see a stale one
        page_html = page_html.replace('href="style.css"', f'href="style.css?v={CSS_VERSION}"')

    def fix(target):
        if not target or re.match(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//|#|/|\{|')", target):
            return target
        path, rest = re.match(r"^([^?#]*)(.*)$", target).groups()
        if path == "index.html":
            return home + rest
        c = clean_path(target)
        if c != target:
            return root + c
        if path.startswith(ASSET_PREFIXES):
            return root + target
        return target
    page_html = re.sub(r'\b(href|src|action|data-href)="([^"]*)"', lambda m: f'{m.group(1)}="{fix(m.group(2))}"', page_html)
    return page_html.replace("location.href='index.html'", f"location.href='{home}'")


def write_moved_stub(old, new, target_id=None):
    """The recording's first address (salon-081/) keeps working: a page that sends the visitor to the new one and names it as the canonical address.
    (A permanent 301 redirect for the same addresses can be added in Yoast: wordpress/yoast-redirects.csv.)"""
    if old == new:
        return
    target = canonical_url(f"{target_id or old}.html")   # the new address, absolute when the final address is known (target_id: the recording's base id, for an earlier titled address)
    href = target or f"../{new}/"
    (SITE_DIR / old).mkdir(parents=True, exist_ok=True)
    (SITE_DIR / old / "index.html").write_text(
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><title>This page has moved</title>'
        f'<link rel="canonical" href="{e(href)}"><meta http-equiv="refresh" content="0; url={e(href)}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
        f'<body><p>This page has moved to <a href="{e(href)}">{e(href)}</a>.</p></body></html>\n')


def write_artist_redirect_stub(old_id, new_id):
    """A merged/removed artist page (data/artist-redirects.json) keeps its old address working: a page that sends the
    visitor to the artist it was merged into, or to the artist index if there is no replacement, and names that as the
    canonical address -- so the URL returns 200 with a redirect instead of 404ing once the real page is gone from the build."""
    target = canonical_url(f"artist-{new_id}.html" if new_id else "artists.html")
    href = target or (f"../{new_id}/" if new_id else "../../artists/")
    folder = SITE_DIR / "artist" / old_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "index.html").write_text(
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><title>This page has moved</title>'
        f'<link rel="canonical" href="{e(href)}"><meta http-equiv="refresh" content="0; url={e(href)}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
        f'<body><p>This page has moved to <a href="{e(href)}">{e(href)}</a>.</p></body></html>\n')


def favicon_tags():
    """The same icons as the rest of techspressionism.com (its own <head> declares these three); the images are read from there,
    so the archive follows if the icon is ever changed. Addresses are in data/site-config.json (favicon_url, favicon_192_url, favicon_tile_url)."""
    small = SITE_CONFIG.get("favicon_url") or "https://techspressionism.com/wp-content/uploads/2020/10/T_LOGO_32.jpg"
    big = SITE_CONFIG.get("favicon_192_url") or "https://techspressionism.com/wp-content/uploads/2020/10/T_LOGO_57.jpg"
    tile = SITE_CONFIG.get("favicon_tile_url") or "https://techspressionism.com/wp-content/uploads/2020/10/T_LOGO_72.jpg"
    return (f'<link rel="icon" href="{e(small)}" type="image/jpeg">\n<link rel="icon" sizes="192x192" href="{e(big)}" type="image/jpeg">\n'
            f'<meta name="msapplication-TileImage" content="{e(tile)}">\n')


def write_page(rel_dir, page_html, depth):
    """Write site/<rel_dir>/index.html (the home page when rel_dir is empty)."""
    folder = SITE_DIR / rel_dir if rel_dir else SITE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    if 'rel="icon"' not in page_html:
        page_html = page_html.replace("</head>", favicon_tags() + "</head>", 1)
    (folder / "index.html").write_text(nest(page_html, depth))


def canonical_url(filename):
    base = canonical_base()
    return f"{base}/{clean_path(filename)}" if base else ""


def add_robots(page_html, filename=""):
    """Head tags that steer search engines. While the archive is in beta (data/site-config.json:
    "beta_noindex": true) every page asks not to be listed; it stays fully usable for anyone with the
    address. Set to false at launch. When "canonical_base" is set (the archive's final public address,
    e.g. https://techspressionism.com/archive/) every page also names its own canonical address, so a
    second copy of the site (such as the GitHub one) is never mistaken for the original."""
    tags = []
    if noindex():
        tags.append('<meta name="robots" content="noindex, nofollow">')
    else:      # indexable: full snippets, large image previews and video previews are allowed (search and AI answers may quote and show the page)
        tags.append('<meta name="robots" content="index, follow, max-snippet:-1, max-image-preview:large, max-video-preview:-1">')
    canon = canonical_url("" if filename == "index.html" else filename)
    if canon:
        tags.append(f'<link rel="canonical" href="{e(canon)}">')
    if not tags:
        return page_html
    return page_html.replace('<meta charset="utf-8">', '<meta charset="utf-8">\n' + "\n".join(tags), 1)


def suggest_link(entry, start, paragraph):
    base = (SITE_CONFIG.get("suggest_url") or "").strip()
    if not base:
        return ""
    names = {"recording": "recording", "time": "time", "text": "passage", **SITE_CONFIG.get("suggest_params", {})}
    text = paragraph if len(paragraph) <= SUGGEST_MAX else paragraph[:paragraph.rfind(" ", 0, SUGGEST_MAX)]
    query = urlencode({names["recording"]: slug(entry), names["time"]: int(start), names["text"]: text})
    return (f'<a class="suggest" href="{e(base + ("&" if "?" in base else "?") + query)}" target="_blank" '
            f'rel="noopener" data-pagefind-ignore title="Suggest a correction to the passage above" aria-label="Suggest a correction"><span class="sg-long">Suggest a correction</span><span class="sg-short" aria-hidden="true">Suggest edit</span></a>')


def facet(s):
    """A filter value that won't break Pagefind's generated <label for=...>
    (quotes) or its comma-separated filter parsing."""
    s = str(s or "")
    for ch in '"“”‘’,':
        s = s.replace(ch, "" if ch != "," else " ")
    return e(re.sub(r"\s+", " ", s).strip())


def fmt_date(iso):
    """Chicago Manual of Style date order: Month Day, Year. Partial dates
    ("2023-03", "2000") stay partial rather than inventing a day."""
    if not iso:
        return "date unknown"
    try:
        parts = iso.split("-")
        if len(parts) == 1:
            return parts[0]
        if len(parts) == 2:
            return f"{MONTHS[int(parts[1])]} {parts[0]}"
        y, m, d = parts
        return f"{MONTHS[int(m)]} {int(d)}, {y}"
    except Exception:
        return iso


SERIES = {
    "salon": lambda n: f"Techspressionist Salon {n}",
    "interview": lambda n: f"Techspressionist Artist Interview Series #{n}",
    "roundtable": lambda n: f"Techspressionism Roundtable {int(n):02d}",
    "presentation": lambda n: "Hello Uzbekistan Presentations",
}
BRAND = "Techspressionism Video Archive"
FLAG_LABELS = {   # plain-English phrasing for entry["flags"] codes, for the unobtrusive note under a recording (never a raw flag code)
    "moderator_missing": "no moderator is credited",
    "recording_date_estimated_from_upload": "the recording date is estimated from the upload date",
    "session_title_unparseable": "the session title couldn't be read from the source",
    "speaker_index_missing": "no structured speaker list was available for this recording",
    "speaker_index_partially_unparseable": "the speaker list was generated with AI assistance and may be incomplete",
}
TITLE_BRAND = "Techspressionism Archive"   # shorter brand suffix used only in <title> tags, to leave room for the page's distinctive,
                                            # searchable content within Google's ~60-char SERP title display; BRAND itself (visible
                                            # headers, citations, og:site_name, social_title) is unchanged everywhere else


def series_name(entry):
    if entry.get("series"):
        return entry["series"]
    return SERIES[entry.get("type", "salon")](entry["number"])


def date_is_estimate(entry):
    return "recording_date_estimated_from_upload" in (entry.get("flags") or [])


def participants_line(entry):
    """Who is speaking when a transcript carries no per-speaker labels."""
    if entry.get("interviewee"):
        return f"{entry['interviewee']}, interviewed by {entry['interviewer']}" if entry.get("interviewer") else entry["interviewee"]
    return ""


def hhmmss(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


HOME_SVG = ('<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false"><path fill="currentColor" '
            'd="M12 3 2 12h3v8h5v-6h4v6h5v-8h3z"/></svg>')


LANGUAGES = [
    ("es", "Español"), ("fr", "Français"), ("de", "Deutsch"), ("it", "Italiano"),
    ("pt", "Português"), ("nl", "Nederlands"), ("el", "Ελληνικά"),
    ("ru", "Русский"), ("ar", "العربية"),
    ("zh-CN", "中文"), ("ja", "日本語"), ("ko", "한국어"), ("hi", "हिन्दी"),
]


GLOBAL_LANG_JS = """<script>
document.addEventListener("DOMContentLoaded", function () {
  // lock the site title's rendered width to the menu bar's (Salons // Interviews // ...) own rendered width,
  // in the tablet tier (45rem-63.99rem, i.e. 720-1023px) where they share a grid row -- per Colin 2026-09-22
  // ("lock the width of the site title to the width of the menu bar beneath it"). Deferred to DOMContentLoaded:
  // on the home page this script runs before header.site exists yet (the wpstrip there is a standalone bar
  // ahead of it, not merged into .hright like every other page). Measures actual rendered widths rather than
  // hand-tuning another font-size/em ratio -- a CSS formula alone kept drifting out of sync with the menu
  // row's own real width. Below 720px (the true-phone tier), title/links/search each stack on their own row
  // (see the max-width:44.99rem block) and just use the plain CSS formula -- no menu bar alongside to lock to.
  var title = document.querySelector("header.site .wrap > strong");
  var link = title && title.querySelector("a");
  var menu = document.querySelector("header.site .browse-links");
  if (!title || !link || !menu) return;   // [BETA] removed from the title (Colin, 10 December 2026): lock the title link itself
  function lockWidth() {
    if (window.innerWidth < 720 || window.innerWidth >= 1024) { title.style.fontSize = ""; return; }   // outside the tablet tier: desktop has its own fixed size, true phone uses the plain CSS formula
    title.style.fontSize = "";   // clear any previous lock first, back to the CSS formula's own baseline
    var textWidth = link.getBoundingClientRect().width;
    var menuWidth = menu.getBoundingClientRect().width;
    if (!textWidth || !menuWidth) return;
    var currentSize = parseFloat(getComputedStyle(title).fontSize);
    title.style.fontSize = (currentSize * (menuWidth / textWidth)) + "px";
  }
  lockWidth();
  window.addEventListener("resize", lockWidth);
});
</script>
"""   # emitted once only, from the main (non-sticky) wpstrip -- one Google Translate instance covers the whole
      # page regardless of how many dropdown UIs (main + the sticky-header clone) drive it via tvaSetLanguage


def build_wp_strip(sticky=False, merged=True, variant="", include_global=True):
    """A home link back to the main Techspressionism site. Also the language switcher (Google's free Website
    Translator, same underlying service the GTranslate plugin on techspressionism.com itself wraps) -- a custom
    <select> driving it via the "googtrans" cookie instead of Google's own default widget UI, which is unstyled
    and pushes the whole page down with its own banner. Both are wrapped in .wpgroup.

    merged=True (every page except home's desktop/tablet copy) returns just the .wpgroup markup, meant to be
    embedded inside .hright right before the search box: .hright's own align-items:stretch makes .wpgroup
    exactly as wide as the search box, so a plain justify-content:center on .wpgroup centers its contents over
    it with no JS needed -- and folding it into the existing header removes the separate top bar altogether,
    shortening the header and moving the page's content up, per Colin 2026-09-22. merged=False returns the old
    standalone full-width bar (only the home page's desktop/tablet copy still uses this: its "Google-like"
    vertically-centered landing layout floats this bar independently at the absolute top, outside the centered
    block -- see body.home:not(.searching) .wpstrip, now scoped to min-width:45rem).

    sticky=True builds the copy that lives inside the sticky mini-header (#stickytitle), so it's still reachable
    without scrolling back to the top, per Colin 2026-09-22.

    variant: an extra id suffix (beyond -sticky) for when a single page carries more than two simultaneous
    copies -- the home page, since 2026-09-23, renders BOTH a desktop/tablet-only standalone copy (unchanged,
    merged=False, variant="-desktop") and a mobile-only copy merged into .hright exactly like every other page
    (variant="-mobile"), each hidden by CSS outside its own tier, so home's mobile header can match every other
    page's mobile header exactly while its tablet/desktop view stays pixel-unchanged.

    include_global=False suppresses the hidden #google_translate_element div and GLOBAL_LANG_JS (the shared
    tvaSetLanguage()/Google Translate setup) -- needed on a page's SECOND non-sticky copy (home's mobile-variant
    one) so that setup is emitted exactly once per page, not duplicated. Every instance, sticky or not, still
    gets its own tiny cookie-restore script (each dropdown needs its own id-scoped copy)."""
    # Colin, 10 December 2026: archive pages use the main site's own header controls -- its outline home icon
    # beside the menu button (scripts/lib_frame.py) and the site-wide GTranslate widget for translation -- so the
    # archive's own home link and Language pill are gone. An empty .wpgroup keeps their slot (34px tall, same
    # width), so the title, category links and search box stay exactly where they were.
    wpgroup = '<div class="wpgroup" aria-hidden="true"></div>'
    html = wpgroup if merged else f'<div class="wpstrip">{wpgroup}</div>'
    if sticky or not include_global:
        return html
    return html + "\n" + GLOBAL_LANG_JS


WP_MENU_CSS = """
/* the home link + language selector: on every page except home, merged into header.site's .hright (see
   build_wp_strip and the grid rules in the desktop media query below); the home page alone still uses this as
   a standalone full-width bar, since its landing layout floats it independently at the top */
.wpstrip { display:flex; align-items:center; justify-content:flex-end; padding:.35rem 1.25rem; background:var(--card); border-bottom:1px solid var(--line); }
@media (max-width:44.99rem) { .wpstrip { justify-content:center; border-bottom-color:var(--accent); } }   /* true phone only, per Colin 2026-09-22 -- centered there, but locked to the right (the default justify-content:flex-end) at the tablet tier and up, matching desktop; was max-width:63.99rem (centered through the whole tablet tier too, which he didn't want) */
.wpgroup { display:flex; align-items:center; justify-content:center; }   /* home link + language selector as one unit; justify-content:center only does anything once .hright's align-items:stretch has made this exactly as wide as the search box below it (the merged, non-home case) -- centers it over that box with no JS, per Colin 2026-09-22 */
.wphome { display:inline-flex; align-items:center; gap:.4rem; font-size:1rem; line-height:1.4; color:#000; text-decoration:none; }
.wphome:hover, .wphome:focus-visible { color:var(--accent); text-decoration:none; }
.wphome svg { flex:none; color:var(--accent); }   /* the home icon is red even though the text beside it is black */
.langswitch { margin-left:.9rem; }
.langswitch select { font:inherit; font-size:.85rem; padding:.3rem 2.1rem .3rem .8rem; border:2px solid var(--accent); border-radius:1.2rem; background:#fff url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 6"><path d="M1 1l4 4 4-4" fill="none" stroke="%23FF0000" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>') no-repeat right .8rem center; background-size:.65rem; color:var(--accent); cursor:pointer; appearance:none; -webkit-appearance:none; }   /* same pill shape/coloring as the Citation Format dropdown; custom arrow (not the native one) because Chrome pins its own select arrow flush to the border regardless of padding-right -- confirmed live 2026-09-22 that padding alone can't move it, so this is the one dropdown on the site that deviates from the "keep native arrow" pattern used for Citation Format */
/* Google's own translate banner/UI is unstyled and pushes the page down 40px -- replaced with the plain
   select above (driven by the googtrans cookie), so the actual widget stays invisible */
.goog-te-banner-frame, .goog-te-gadget-icon, .skiptranslate iframe { display:none !important; }
body { top:0 !important; }
#google_translate_element { display:none !important; }
"""


def build_header(corpus, active="", sid="", strip=True, h1=False, video_scope=False):
    """The site header: title, [BETA], category links, search box (the type pills are in the markup but hidden
    for now, see HIDE_PILLS_CSS). The SAME markup on every page, so it always looks the same. The category links
    (build_browse_links) are spelled out at every width now, mobile included -- no more BROWSE // dropdown
    (Colin, 2026-09-22: wanted the categories visible immediately everywhere, on every device).

    strip: True for the normal home-link/language-selector, "sticky" for the copy that lives inside the sticky
    mini-header (its own element ids, reuses the main copy's Google Translate setup), False for none. h1=True
    (the home page's own MAIN header only, never its sticky copy) renders BOTH a desktop/tablet-only standalone
    bar before <header> (unchanged) and a mobile-only copy merged into .hright like every other page -- each
    hidden by CSS outside its own tier, so home's mobile header matches every other page's exactly while its
    tablet/desktop view stays pixel-unchanged (Colin, 23 September 2026). Everywhere else (including home's own
    sticky copy, which is identical to every other page's) it's simply merged into .hright, right before the
    search box (see build_wp_strip)."""
    pre_html, hright_prefix = "", ""
    if strip:
        if h1 and strip is True:
            pre_html = build_wp_strip(merged=False, variant="-desktop")
            hright_prefix = build_wp_strip(merged=True, variant="-mobile", include_global=False)
        else:
            hright_prefix = build_wp_strip(sticky=(strip == "sticky"), merged=True)
    return (pre_html + '<header class="site"><div class="wrap">' + ('<h1 class="sitetitle">' if h1 else '') + '<strong><a href="index.html">Techspressionism Video Archive</a></strong>' + ('</h1>' if h1 else '') + '\n'
            + build_topnav(corpus, active) + '\n'
            + build_browse_links(corpus, active) + '\n'
            f'<div class="hright">{hright_prefix}<form class="hsearch{" scoped" if video_scope else ""}" action="index.html" method="get" role="search">'
            '<input type="search" name="q" placeholder="Search transcripts&hellip;" aria-label="Search transcripts" aria-describedby="shint" required>'
            + ('<label class="vscope" title="Search only this video"><input type="checkbox" aria-label="Search only this video"><span>in this video</span></label>' if video_scope else '') +
            '<span class="shint" id="shint">Finds any word spoken in the recordings and plays the video from that moment.</span></form></div></div></header>')


FONT_LINKS = '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n<link href="https://fonts.googleapis.com/css2?family=Kanit:ital,wght@1,400;1,700;1,800&family=Lato:ital,wght@0,400;0,700;1,400;1,700&display=swap" rel="stylesheet">'
LISTED = []          # the people who have a page: those heard or named in the recordings
WIKI = {}            # artist id -> Wikipedia introduction / free picture (scripts/lib_wikipedia.py), refreshed at every build
PEOPLE = []          # people directory (data/people.json) with archive statistics, set in main()
PERSON_BY_NORM = {}  # normalised name (or alias) -> person
ARTIST_COUNT = 0     # people listed by default under Artists (heard or mentioned in the recordings)
ARTIST_ENTRY = {"label": "Artist", "plural": "Artists"}
TIMES = {}           # slug -> sentence times for the search results (written to site/times/)
AUTO_PRESENTATION_SLUGS = []   # slugs where presentation_index() detected a participant timecode itself (no manual data to use) -- printed at the end so Colin can spot-check them
def build_browse_links(corpus, active=""):
    """Category links: red links separated by black double slashes. Shown under the search box on the desktop
    home page, and in the header on every other page (build_header). Every category, Artists included, points at
    its own landing page (build_category_page / build_artists_page); a click on the home page itself is still
    intercepted and filters in place instead of navigating (see browseSel handling below) -- the href still
    matters for a modified click (open in new tab, etc.)."""
    links = []
    for key, info in list(TYPES.items()) + [("artist", ARTIST_ENTRY)]:
        if key == "artist" and ARTIST_COUNT or any(x.get("type", "salon") == key for x in corpus):
            href = f"{info['plural'].lower()}.html"
            links.append(f'<a href="{href}" data-type="{info["label"]}" '
                         f'aria-current="{"true" if info["label"] == active else "false"}">{info["plural"]}</a>')
    sep = '<span class="bsep">//</span>'
    return '<nav class="browse-links" aria-label="Browse by category">' + sep.join(links) + '</nav>'


NAV_CORPUS = []      # set in main(): the header pills show a count per type


def build_topnav(corpus, active=""):
    """The type pills in the header, with counts. On the home page they filter in place (script below);
    on every other page they are links to the home page filtered to that type."""
    def chip(label, text, n, href):
        return (f'<a class="chip" href="{href}" data-type="{label}" aria-current="{"true" if label == active else "false"}">'
                f'{text}<span class="n">{n}</span></a>')
    chips = [chip("", "All", len(corpus), "index.html")]
    for info in TYPES.values():
        n = sum(1 for x in corpus if TYPES[x.get("type", "salon")]["label"] == info["label"])
        if n:
            chips.append(chip(info["label"], info["plural"], n, f"{info['plural'].lower()}.html"))
    return f'<nav class="topnav" id="typebar" aria-label="Recording types">{"".join(chips)}</nav>'

STYLE = """
/* Type and colours follow techspressionism.com: headings Kanit italic, body Lato 17px black, links red and never underlined */
h1, h2, h3, h4, header.site strong { font-family:"Kanit",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:italic; }
h1 { font-weight:800; }
h2, h3, h4, header.site strong { font-weight:700; }
h3.para-time { font-family:inherit; font-weight:400; font-style:normal; }
:root { --fg:#000; --muted:#666; --bg:#fff; --card:#fff; --accent:#FF0000; --line:#e2e2e2; }
* { box-sizing: border-box; }
body { margin:0; font:17px/1.5 "Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
       color:var(--fg); background:var(--bg); }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:none; }
header.site { border-top:1px solid var(--line); border-bottom:1px solid var(--line); background:var(--card); padding:1.4rem 1.25rem; }   /* the top border replaces the separate wpstrip bar's own border-bottom, now that the home link/language selector merged into .hright instead of sitting above header.site in its own row, per Colin 2026-09-22. Top/bottom padding widened from .9rem -- the home link/language selector sat too tight against the top of the page, per Colin 2026-09-22 */
@media (min-width:45rem) { body.home header.site { border-top:0; } }   /* home's desktop/tablet copy alone still shows the wpstrip bar above this (its own border-bottom already draws the line); this new border-top would otherwise double up right underneath it. Mobile gets the normal border like every other page now (Colin, 23 September 2026: home's mobile header must match every other page's exactly) */
header.site .wrap { max-width:84rem; margin:0 auto; display:flex; gap:1rem; align-items:baseline; flex-wrap:wrap; }
header.site strong { font-size:1.1rem; white-space:nowrap; text-transform:uppercase; }
header.site strong a { color:inherit; }
h1.sitetitle { display:contents; font:inherit; margin:0; }   /* the home page's real <h1>: the site title, which looks exactly like the title on the other pages */
header.site .wrap { container-type:inline-size; }
@media (max-width:63.99rem) {   /* phone/tablet layout (the desktop layout starts at 64rem) */
  header.site .wrap { row-gap:.1rem; }
  header.site strong { line-height:1.1; }
  header.site .topnav { flex:1 1 100%; justify-content:center; margin-top:.4rem; }   /* the pills fill the width, centred, in rows */
  header.site .topnav a.chip { flex:1 1 auto; text-align:center; }
  header.site .wrap > .d { display:none; }
}
@media (max-width:44.99rem) {   /* true phone: not enough room for the tablet tier's side-by-side treatment below,
     so everything stacks on its own full-width row -- in this order, per Colin 2026-09-22: home link/language
     selector (centered) above the logo+links (also centered), then the search box (full width) last. .hright
     is dissolved (display:contents) so .wpgroup and the search form can be freely reordered as if they were
     .wrap's own direct flex items, independent of each other -- they'd otherwise be stuck adjacent, trapped
     together inside .hright's own box. Unscoped from body:not(.home) on 2026-09-23: the home page's mobile
     view now uses this exact same treatment as every other page (Colin: "use the mobile header and mobile
     sticky header that is used on all of the other pages"); its desktop/tablet view is untouched, handled by
     the min-width:45rem-scoped body.home rules further down winning there on specificity. Each selector here
     keeps a leading "body" type-selector it never functionally needed before -- when these were scoped
     body:not(.home), the :not(.home) pseudo-class itself contributed a class's worth of specificity (per spec,
     :not() counts its argument's specificity), which is what actually beat each property's plain, unconditional
     header.site base rule (equal-specificity ties go to whichever comes LATER in the file, and several of those
     base rules come after this block) -- bare "header.site .hright" etc., with that pseudo-class simply removed,
     ties its base rule and silently loses, which is exactly what broke .hright's display:contents dissolve here
     first. "body" is a cheap, always-true stand-in for that same specificity point, without re-introducing any
     home/not-home distinction. */
  body header.site strong { display:block; flex:1 1 100%; order:0; white-space:nowrap; font-size:min(calc(100cqw / 16.75), 1.65rem); line-height:1.2; }
  body header.site .wrap > .browse-links { flex:1 1 100%; order:1; margin-top:.4rem; }
  body header.site strong { text-align:center; }
  body header.site .wrap > .browse-links { justify-content:center; }
  body header.site .hright { display:contents; }
  body header.site .wpgroup { order:-1; flex:1 1 100%; margin:0 0 .4rem; }
  body header.site .hsearch { order:2; flex:1 1 100%; margin:.5rem 0 0; }
  body header.site .hsearch input { width:100%; }
}
@media (min-width:45rem) and (max-width:63.99rem) {   /* tablet: same grid structure as the desktop tier below --
     title top-left, the home-link/language-selector/search block ("search block") spanning both rows on the
     right and vertically centered against their combined height, category links spanning the full width below
     both. Was flexbox (each sharing/dropping to its own row based on available width), which left the search
     block sitting lower than the title+links "logo block" whenever it didn't fit next to the links row -- per
     Colin 2026-09-22 ("the search block is still too low... aligned vertically with the logo block"); flexbox
     can't span multiple wrapped lines the way grid can, so this borrows the desktop tier's own solution instead
     of hand-tuning another pixel offset. Scoped off the home page, which keeps its own single-column layout
     (build_wp_strip's merged=False path never puts anything but the search form in .hright here anyway). */
  body:not(.home) header.site .wrap { display:grid; grid-template-columns:auto 1fr minmax(0,auto); grid-template-rows:auto auto; align-items:center; column-gap:1rem; row-gap:.15rem; }   /* minmax(0,auto) on the search block's column (was plain auto): between 45rem and ~48rem the title plus the full-width search block didn't fit, so the red "in this video" box ran past the screen edge; now the search block narrows to the room left instead (Colin, 9 December 2026). column-gap was 1.75rem: with the search box no longer capped narrower than .wpgroup (below), title+gap+.hright could again run past the available width at some sizes in this tier; the narrower gap buys back the room */
  body:not(.home) header.site strong { grid-column:1; grid-row:1; flex:none; align-self:end; }   /* align-self:end (not the grid's own align-items:center) -- .hright spans both rows, and a row-spanning item's height inflates BOTH spanned tracks well beyond what title/links alone need, which left them centered inside that extra space with a wide gap between them. Bottom-aligning title and top-aligning links (below) closes that inner gap; the outer padding this frees up above/below the pair is harmless. Per Colin 2026-09-23: "the logo is too far from the links below it." */
  body:not(.home) header.site .browse-links { grid-column:1 / -1; grid-row:2; flex:none; margin-top:0; justify-self:start; align-self:start; }   /* justify-self:start -- a grid item defaults to stretching across its spanned columns, which would make this row-2 item's own rendered width equal the FULL row width instead of its actual (shorter) text content, throwing off the title-width-lock script (GLOBAL_LANG_JS) that measures it */
  body:not(.home) header.site .hright { grid-column:3; grid-row:1 / 3; align-self:center; justify-self:end; flex:none; margin:0; min-width:0; max-width:100%; }
  body:not(.home) header.site .hsearch input { width:100%; }   /* stretches to match .wpgroup's own natural width above it (per .hright's align-items:stretch) -- a max-width cap here previously left it short of the language dropdown's right edge (Colin, 23 September 2026). .hright's own width is set by .wpgroup's natural content size regardless of what this rule does, so capping the input never actually addressed the horizontal overflow it was added for; verified separately that this tier no longer overflows at the widths that used to (see title-width-lock in GLOBAL_LANG_JS). */
}
.topnav { display:flex; flex-wrap:wrap; gap:.4rem; align-items:center; }
.topnav a.chip { font-size:.9rem; line-height:1.4; padding:.25rem .8rem; border:1px solid var(--line); background:var(--card); border-radius:1.2rem; color:var(--fg); }
.topnav a.chip:hover { border-color:var(--accent); color:var(--accent); }
.topnav a.chip[aria-current="true"] { background:var(--accent); border-color:var(--accent); color:#fff; }
.topnav .n { opacity:.7; font-size:.8em; margin-left:.3rem; }
header.site .hright { margin:0 0 0 auto; display:flex; flex-direction:column; gap:.4rem; }
header.site .hsearch { margin:0; position:relative; }
/* What the box does (Colin, 10 December 2026: "some way of explaining what it actually does"): shown under the box while it is focused and still empty */
header.site .hsearch .shint { display:none; position:absolute; left:0; right:0; top:100%; z-index:30; margin-top:4px; padding:.45rem .7rem; background:#fff; border:1px solid var(--line); font-size:.8rem; font-weight:400; line-height:1.35; color:#444; white-space:normal; text-align:left; }
header.site .hsearch:focus-within input[type=search]:placeholder-shown ~ .shint { display:block; }
header.site .hsearch input { font:inherit; font-weight:700; width:18rem; max-width:100%; height:2.9rem; padding:.4rem 1rem .4rem 2.8rem; border:2px solid var(--accent); border-radius:0; color:var(--fg);
  background:#fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23666' stroke-width='2.4' stroke-linecap='round'%3E%3Ccircle cx='10.5' cy='10.5' r='6.5'/%3E%3Cpath d='M15.5 15.5 21 21'/%3E%3C/svg%3E") no-repeat 1rem center / 1.2rem; }
header.site .hsearch input::placeholder { color:#757575; opacity:1; }
header.site .hsearch input::-webkit-search-cancel-button { cursor:pointer; }
header.site .hsearch input:focus { outline:none; border-color:var(--accent); }
main { max-width:60rem; margin:0 auto; padding:1.5rem 1.25rem; }   /* bottom padding used to be 4rem, room for the footer that lived at the end of <main> -- now that it's removed (per Colin) that was just dead blank space full-width below the content, so it matches the top padding instead */
h1 { font-size:1.7rem; margin:.2rem 0 .3rem; }
h1 .topic { color:var(--muted); font-weight:400; }
h1 .h1-sep { color:var(--accent); font-weight:400; margin:0 .35em; }   /* two red slashes between "Interview 1" and the title, lighter than the bold h1 around them, per Colin; margin gives them breathing room from the text on both sides */
h1.rec-title { margin-top:2rem; padding-top:1rem; border-top:1px solid var(--accent); }   /* a red rule above the title too, matching the category page's .cat-latest treatment (the SYNOPSIS heading right below already gets one of its own, so this closes the "line above and below" look Colin liked there), per Colin 2026-09-22 */
h1.rec-title.wrapped .h1-sep { display:none; }   /* too long for one line (a long title, or a narrow/phone screen): JS below detects the title wrapped to its own line and adds this class -- drop the "//", the title goes red and starts its own line cleanly (same pattern as .cat-latest.wrapped on category pages) */
h1.rec-title.wrapped .topic { display:block; color:var(--accent); }
h1.rec-title.wrapped { line-height:1.1; }   /* the two lines ("Interview 30" / the title) sat a full body line-height apart; pulled together, per Colin 2026-09-23 */
.linkline { white-space:nowrap; font-size:min(1em, calc((100vw - 2.5rem) / 23.5)); }   /* one line on a phone (the text is about 22.2em wide) */
.meta { color:var(--muted); margin:.2rem 0 1.2rem; }
.meta .mod-line { }   /* "moderated by"/"interviewed by"/"curated by": forced onto its own line on desktop when it would otherwise wrap mid-phrase -- see the desktop media query and PLAYER_JS's wrap check; left alone on mobile, per Colin */
.speakers { list-style:none; padding:0; margin:0 0 1.5rem; display:flex; flex-direction:column; gap:.5rem; }   /* one participant per line, per Colin */
.speakers li { font-size:.92rem; display:flex; align-items:center; flex-wrap:wrap; gap:.5rem; }
.speakers .country { color:var(--muted); }
.speakers a.name { color:#000; text-decoration:none; }   /* black, not the sitewide red link color -- the red is reserved for the timecode */
.speakers a.name:hover, .speakers a.name:focus-visible { text-decoration:underline; }
.speakers a.turn-t { color:#fff; background:var(--accent); border-radius:.7rem; padding:.05rem .55rem; font-size:.78em; font-weight:700; text-decoration:none; white-space:nowrap; flex:none; }   /* jump to when their turn starts, per Colin 2026-09-22: reuses the manually-curated or transcript-detected timecode from presentation_index() -- precedes the name */
.speakers a.turn-t:hover, .speakers a.turn-t:focus-visible { background:#b30000; }
.flags { font-size:.8rem; color:var(--muted); margin:0 0 1.5rem; }   /* plain, unobtrusive note, styled like .syn-note -- not a warning box (2026-09-22, per Colin: it read like a bug report, not a footnote) */
section.seg { padding:.9rem 0; border-top:1px solid var(--line); }
.seg-head { display:flex; align-items:baseline; gap:.7rem; margin:0 0 .7rem; font-size:1rem; scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 56.25vw) + 4.6rem); }
.seg-head .speaker { font-weight:inherit; }
.read-actions { display:none; margin:1.2rem 0; }   /* Colin, 2026-09-29: moved above the Video Description/Synopsis so the transcript -- the core functionality -- sits above the fold. No red top border (Colin, 2026-09-30: removed on all devices) */
.read-btn, .watch-btn { flex:1 1 0; min-width:0; padding:.85rem .6rem; border:2px solid var(--accent); border-radius:999px; color:#fff; font:inherit; font-size:1rem; font-weight:800;
                        letter-spacing:.06em; text-transform:uppercase; line-height:1.2; cursor:pointer; text-align:center; text-decoration:none; display:inline-block; }   /* 999px (not a fixed rem value) so the ends are always fully circular regardless of the button's actual height, matching the red timecode pills above -- per Colin 2026-09-22, 1.2rem wasn't enough to fully round a button this tall. text-align/text-decoration/display added when a category page's featured section started rendering these as <a> instead of <button> (no transcript on that page for a real button to toggle) -- an anchor doesn't center its own text or become a flex item sized by padding the way a button does by default */
.watch-btn { background:var(--accent); }
.watch-btn:hover { background:#d60000; border-color:#d60000; }
.read-btn { background:#767676; border-color:#767676; }   /* gray: just open the transcript */
.read-btn:hover { background:#5f5f5f; border-color:#5f5f5f; }
@media (max-width:44.99rem) { .read-btn, .watch-btn { padding:.55rem .5rem; font-size:.7rem; letter-spacing:normal; border-width:1.5px; } }   /* phone: less chunky, per Colin 2026-09-30 -- still a real tap target (about 38-40px tall with this padding+line-height), just not as tall as the desktop size. Font small enough (and letter-spacing dropped) that "Watch with transcript" fits on one line at this width instead of wrapping to two, per Colin 2026-09-30 */
.js .read-actions { display:flex; gap:.6rem; }   /* scrolls with the rest of the content, per Colin -- no longer locked to the bottom edge of the pinned video */
.js .transcript { display:none; scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 56.25vw) + 4.6rem); }
.js .layout.reading .transcript { display:block; }
.layout.from-search .read-actions, .layout.reading .read-actions { display:none !important; }   /* opening the transcript is for good; there is no Hide button */
/* touch devices (phones AND tablets -- touch = phones and tablets, per Colin 2026-09-23): no Read transcript button up top; instead a collapsed READ TRANSCRIPT bar below all the page's content, which opens the transcript in place. On a category page the same bar links to the recording's transcript. */
.transcript-toggle { display:none; }
@media (pointer: coarse) {
  .read-btn { display:none; }
  .js .transcript-toggle { display:flex; align-items:center; justify-content:space-between; width:100%; margin:1.5rem 0 1rem; padding:1.75rem 0 .3rem; border:0; border-top:1px solid var(--accent); background:none; color:#000; font:inherit; font-size:1.1rem; letter-spacing:.02em; text-transform:uppercase; text-align:left; cursor:pointer; text-decoration:none; }
  .js .transcript-toggle::after { content:""; flex:none; width:.6rem; height:.6rem; margin-right:.4rem; border:solid var(--accent); border-width:0 3px 3px 0; transform:rotate(45deg); transition:transform .15s; }
  .js .transcript-toggle[aria-expanded="true"]::after { transform:rotate(-135deg); }
  .js a.transcript-toggle::after { transform:rotate(-45deg); }   /* a link to the recording page, not an expander: chevron points right */
}
.watch-yt { margin:.8rem 0 0; text-align:center; font-size:.95rem; }   /* below the Read/Watch transcript buttons, per Colin -- the "View on techspressionism.com" / "Looking for the next Salon?" links that used to share this line were dropped, not moved. Watch on YouTube // Print transcript (PDF) // Download transcript (.DOCX / PDF) all share this one line, per Colin 2026-09-22 */
.print-btn { font:inherit; font-size:inherit; color:#000; background:none; border:none; text-decoration:underline; cursor:pointer; padding:0; }
.print-btn:hover, .print-btn:focus-visible { color:var(--accent); }
.watch-yt a { color:#000; text-decoration:underline; }   /* sitewide links skip the underline and rely on the accent color instead, but these are recolored to plain black (matching this line's surrounding text/buttons) -- without it they were indistinguishable from plain text now that this line mixes links, a button, and plain "//" separators */
@media (max-width:30rem) { .watch-yt { font-size:.8rem; } .watch-yt .sub-yt { display:none; } }   /* a phone: "Subscribe" alone and slightly smaller type, so the Watch / Subscribe / Print / Download line stays at two rows (iPhone SE to Plus widths) */
.dl-select { margin-left:.3rem; padding:.1rem .3rem; font:inherit; font-size:.95rem; color:#000; background:#fff; border:1px solid var(--line); border-radius:.25rem; }
@media (max-width:63.99rem) { .layout.reading .para, .layout.reading h3.para-time, .layout.reading .seg-head { scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 56.25vw) + 1rem); } }
.watch-next { display:none; }
.watch-next ul { list-style:none; margin:0; padding:0; max-height:calc(100vh - 6rem); overflow-y:auto; scrollbar-width:thin; border-top:1px solid var(--line); }
.watch-next li { border-bottom:1px solid var(--line); }
.watch-next a { display:flex; gap:.8rem; align-items:center; padding:.5rem .3rem; color:var(--fg); }
.watch-next img, .watch-next .nothumb { flex:none; width:96px; height:54px; border-radius:.25rem; background:#ddd; object-fit:cover; }
.watch-next .txt { min-width:0; }
.watch-next .t { display:block; }
.watch-next a:hover { background:var(--card); text-decoration:none; color:var(--accent); }
.watch-next li.cur a { background:#fdebc8; font-weight:600; }
.watch-next .num { color:var(--muted); font-variant-numeric:tabular-nums; }
.watch-next .d { display:block; color:var(--muted); font-size:.85rem; }
section.people { margin:0 0 1rem; }
section.people h2 { margin:1.2rem 0 .8rem; padding-top:1.75rem; border-top:1px solid var(--accent); font-size:1.1rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; letter-spacing:.02em; text-transform:uppercase; color:#000; }   /* same treatment as SYNOPSIS, per Colin; always visible now, not an expandable <details> */
section.people .speakers { margin-bottom:.5rem; }
section.seg.cont { border-top:0; padding-top:0; }
section.seg.cont .speaker, .vh { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; }
section.seg.cont .seg-head { margin:0; }
/* transcript in the TED layout: a timecode pill above each paragraph; the video plays beside (wide) or above (narrow) */
main.watch-page { max-width:84rem; }
.side { display:contents; }   /* narrow: lets the sticky player stay pinned while the whole transcript scrolls */
.stickyheader { display:none; position:fixed; top:0; left:0; right:0; z-index:40; }
.stickyheader.on { display:block; }
@media (max-height:520px) and (max-width:63.99rem) { .stickyheader, .stickyheader.on { display:none !important; } }   /* a phone held sideways: the slim site bar over the pinned video would take a third of the screen */
.stickyheader header.site { padding-top:1rem; padding-bottom:2.2rem; }   /* more bottom padding than top -- per Colin 2026-09-22, the menu links sat too tight against the scrollable content right below the sticky header; 1.25rem still wasn't enough. Both widened again later that day -- the home link/language selector sat too tight against the top of the sticky bar */
.player-box { position:sticky; top:var(--title-h, 0px); z-index:20; background:#000; margin:0 -1.25rem 1rem; }
.pin-bar { display:none; }
@media (pointer: coarse) {   /* iPhone/Android zoom the page in when a field with text smaller than 16px gets focus: every field is 16px on a touch screen so tapping the search box never zooms (Colin 2026-09-24) */
  input:not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="submit"]), select, textarea { font-size:16px !important; }
}
header.site .hsearch.scoped { display:flex; align-items:stretch; min-width:0; }   /* video and category pages: a red "in this video" box with the checkbox is locked to the right end, the input takes the rest (Colin 2026-09-23) */
header.site .hsearch.scoped input[type="search"] { flex:1 1 0; width:0; min-width:0; font-size:.8rem; padding-left:2.3rem; background-size:1rem; background-position:.75rem center; padding-right:.4rem; }
header.site .hsearch .vscope { flex:none; box-sizing:border-box; display:flex; align-items:center; justify-content:center; gap:.5rem; margin:0; padding:0 .8rem; background:var(--accent); color:#fff; border:2px solid var(--accent); border-left:0; font-size:.9rem; font-weight:700; line-height:1.1; white-space:nowrap; cursor:pointer; }
header.site .hsearch label.vscope input[type="checkbox"] { width:1.1rem; height:1.1rem; min-width:0; margin:0; padding:0; flex:none; border:0; accent-color:#fff; cursor:pointer; }
.vsearch { background:var(--card); border-top:1px solid var(--line); border-bottom:1px solid var(--line); margin:0 -1.25rem 1rem; padding:.7rem 1.25rem; scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 0px) + .5rem); }
.vsearch[hidden] { display:none; }
.vs-head { display:flex; justify-content:space-between; align-items:baseline; gap:.8rem; margin:0 0 .3rem; font-size:.92rem; }
.vs-close { font:inherit; background:none; border:0; padding:0; color:var(--accent); text-decoration:underline; cursor:pointer; flex:none; }
.vs-list { list-style:none; margin:0; padding:0; }
.vs-item { padding:.65rem 0; border-top:1px solid var(--line); }
.vs-who { font-family:"Kanit",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:italic; font-weight:700; font-size:.92rem; color:var(--accent); }
.vs-text { margin:.15rem 0 .45rem; line-height:1.5; }
.vs-text mark { background:#fdebc8; color:inherit; }
a.vs-watch { display:inline-flex; align-items:center; gap:.5rem; background:var(--accent); color:#fff; border-radius:1.2rem; padding:.3rem 1.1rem; font-size:.92rem; font-weight:700; line-height:1.4; font-variant-numeric:tabular-nums; text-decoration:none; }
a.vs-watch:hover { background:#d60000; text-decoration:none; }
a.vs-watch svg { width:.72rem; height:.85rem; color:#fff; flex:none; }
a.vs-watch .vs-word { letter-spacing:.05em; font-size:.8rem; }
@media (min-width:64rem) { .vsearch { margin:0 0 1rem; padding:.7rem .9rem; border:1px solid var(--line); border-radius:.4rem; } }
@media (max-width:44.99rem) {   /* PHONE ONLY (Colin 2026-09-23): the pinned video sits at the very top of the screen, a thin red strip with a down arrow above it slides the site header down (and back up) so the extra room goes to the transcript by default */
  html.pinbar { --title-h:2rem; }
  body.category-page .catpage-grid, body.category-page .cat-main, body.category-page .cat-featured { display:contents; }   /* the video's sticky range would otherwise end with .cat-featured, scrolling it away once Recent reaches it; flattened so it stays pinned down the whole page */
  body.category-page .cat-recent-label { margin-top:2rem; }
  .player-box { transition:top .25s ease; }
  body .stickyheader.pin-drawer { display:block; transform:translateY(-105%); visibility:hidden; transition:transform .25s ease, visibility 0s linear .25s; }
  body .stickyheader.pin-drawer.open { transform:none; visibility:visible; transition:transform .25s ease; }
  .pin-bar { display:flex; align-items:center; justify-content:center; position:absolute; left:0; right:0; top:-2rem; height:2rem; margin:0; padding:0; border:0; border-radius:0; background:#e3e3e3; color:#000; cursor:pointer; opacity:0; pointer-events:none; transition:opacity .15s ease; -webkit-tap-highlight-color:transparent; }
  .player-box.pinned .pin-bar { opacity:1; pointer-events:auto; }
  .pin-bar svg { width:1.1rem; height:.7rem; transition:transform .25s ease; }
  .pin-bar[aria-expanded="true"] { opacity:0; pointer-events:none; }   /* header showing: the strip disappears, the video slides up under the header */
}
.player-frame { position:relative; aspect-ratio:16/9; background:#000; }
.player-frame { width:min(100%, calc(48vh * 16 / 9)); margin:0 auto; }   /* stacked layout: the pinned video takes at most about half the screen height, so a phone held sideways or a short tablet still shows the transcript below it (black bars at the sides) */
.player-frame iframe, .player-frame img { position:absolute; inset:0; width:100%; height:100%; border:0; object-fit:cover; }
.player-frame .poster { position:absolute; inset:0; width:100%; height:100%; padding:0; border:0; background:#000; cursor:pointer; }
.player-frame .bigplay { position:absolute; left:50%; top:50%; width:4.2rem; height:4.2rem; margin:-2.1rem 0 0 -2.1rem; border-radius:50%; background:rgba(240,240,240,.92); display:flex; align-items:center; justify-content:center; transition:transform .15s; }
.player-frame .poster:hover .bigplay, .player-frame .poster:focus-visible .bigplay { transform:scale(1.08); }
.player-frame .bigplay svg { width:1.5rem; height:1.7rem; margin-left:.25rem; fill:#111; }
.para { margin:0 0 1.5rem; scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 56.25vw) + 4.6rem); }
h3.para-time { margin:0; font-size:1rem; font-weight:400; line-height:1.4; scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 56.25vw) + 4.6rem); }
.para p { margin:.6rem 0 0; font-size:1.05rem; line-height:1.65; }
a.pill { display:inline-flex; align-items:center; gap:.4rem; background:#f0f0f0; color:#333; border-radius:1.2rem; padding:.22rem .8rem .22rem .62rem; font-size:.92rem; line-height:1.4; font-variant-numeric:tabular-nums; }
a.pill:hover { background:#e7e7e7; text-decoration:none; }
/* red WATCH on every turn while the video is stopped; while it plays, the CURRENT turn's button is a gray PAUSE (so a reader can stop the video and read)
   and the other turns keep their red WATCH button, which jumps to that place in the video */
div.para-foot a.pill .pause-word, div.para-foot a.pill svg.i-pause { display:none; }
.layout.is-playing .para.active div.para-foot a.pill.pill-watch { background:#f0f0f0; color:#333; }
.layout.is-playing .para.active div.para-foot a.pill.pill-watch:hover { background:#e7e7e7; }
.layout.is-playing .para.active div.para-foot a.pill.pill-watch svg { color:#333; }
.layout.is-playing .para.active div.para-foot a.pill .watch-word, .layout.is-playing .para.active div.para-foot a.pill svg:not(.i-pause) { display:none; }
.layout.is-playing .para.active div.para-foot a.pill .pause-word { display:block; letter-spacing:.05em; font-size:.8rem; }
.layout.is-playing .para.active div.para-foot a.pill svg.i-pause { display:block; }
.synopsis { margin:.2rem 0 1rem; }
section.synopsis h2, section.video-desc h2, section.journal-mentions h2 { margin:1.2rem 0 .8rem; padding-top:1.75rem; border-top:1px solid var(--accent); font-size:1.1rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; letter-spacing:.02em; text-transform:uppercase; color:#000; }   /* explicit margin/border/padding + the extra "section." for specificity -- .person h2 (same specificity, later in the stylesheet) was silently winning the cascade on all of these; font-size matches "Recent Salons" (.cat-kicker.cat-recent-label), per Colin; margin-bottom widened .3rem->.8rem for more room before the synopsis text, per Colin */
.synopsis .syn-text { margin:0; line-height:1.55; }
.synopsis .syn-help { margin:0 0 .6rem; font-size:.85rem; color:var(--muted); }   /* one short line under the Synopsis heading: how the links work (Colin 2026-09-24) */
.video-desc { margin:.2rem 0 1rem; }
.journal-mentions ul { margin:0 0 1rem; padding:0; list-style:none; line-height:1.55; }
.journal-mentions a { color:inherit; text-decoration:underline; text-decoration-color:var(--accent); text-underline-offset:2px; }
.video-desc .vd-text p { margin:0 0 .7rem; line-height:1.55; }
.video-desc .vd-text a { color:inherit; text-decoration:underline; text-decoration-color:var(--muted); text-underline-offset:2px; overflow-wrap:anywhere; }
.video-desc .vd-extra[hidden] { display:none; }   /* long descriptions: everything after the cutoff sentence is hidden until Read more, rather than a CSS clamp -- so the cut always lands at the end of a sentence, never mid-line or mid-sentence */
.video-desc .vd-more { margin:.1rem 0 0; padding:0; border:0; background:none; font:inherit; font-size:.9rem; font-weight:700; color:var(--accent); cursor:pointer; }
.video-desc .vd-more[hidden] { display:none; }
.artists-more { margin:.5rem auto 0; max-width:40rem; font-size:.92rem; color:var(--muted); }
.synopsis a.syn-t { color:inherit; border-bottom:1px solid var(--accent); }
.synopsis a.syn-t:hover { color:var(--accent); text-decoration:none; }
.synopsis .syn-time { margin-left:.25rem; font-size:.75em; font-weight:700; color:var(--accent); white-space:nowrap; }
.synopsis .syn-note { margin:1rem 0 0; font-size:.8rem; color:var(--muted); }
.synopsis .syn-draft { color:var(--accent); letter-spacing:0; text-transform:none; margin-left:.4rem; }
.synopsis a.syn-person { color:inherit; text-decoration:underline; text-decoration-color:var(--muted); text-underline-offset:2px; }   /* a person's name, linked to their artist page: quiet, so it never competes with the syn-t "watch this" links */
.synopsis a.syn-person:hover { color:var(--accent); text-decoration-color:var(--accent); }
.synopsis .syn-more { margin:.3rem 0 0; padding:0; border:0; background:none; font:inherit; font-size:.9rem; font-weight:700; color:var(--accent); cursor:pointer; }
.synopsis .syn-more[hidden] { display:none; }
@media (max-width:63.99rem) { .js .synopsis.clamped .syn-text { display:-webkit-box; -webkit-line-clamp:4; -webkit-box-orient:vertical; overflow:hidden; } }   /* on a phone: four lines and Read more */
.description { margin:.2rem 0 1rem; }   /* closed by default (a <details>); the synopsis above is the main summary, this is background for anyone who wants more */
.description summary { cursor:pointer; font-size:.78rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; letter-spacing:.07em; text-transform:uppercase; color:#000; }
.description summary:hover { color:var(--accent); }
.description p { margin:.5rem 0 0; line-height:1.55; }
.description .desc-note { margin-top:.6rem; font-size:.8rem; color:var(--muted); }
/* Category landing pages (site/salons/, /interviews/, /roundtables/, /presentations/): featured + recent + full list.
   Mobile: .cat-main and .cat-list simply stack in document order (featured video, recent strip, then the full list) --
   no extra CSS needed for that. Desktop: a two-column grid, the list acting as a sidebar, same breakpoint as everywhere else. */
.catpage-grid .cat-kicker, .side .cat-kicker { margin:0 0 .6rem; font-size:.85rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; letter-spacing:.06em; text-transform:uppercase; color:#000; }   /* black, lighter (Lato regular, not the inherited Kanit italic 700/800 -- Kanit has no lighter weight loaded); beats .person h1/h2 on specificity, not just source order */
.cat-kicker.cat-recent-label { font-size:1.1rem; margin-bottom:1.2rem; }   /* "Recent Salons" etc.: bigger than "All Salons" and "Summary", which share the base .cat-kicker size, and more room before the thumbnail row */
.cat-featured { margin:0 0 1.5rem; }
/* Category index pages (/salons/, /interviews/, /roundtables/, /presentations/), Colin 10 December 2026: latest as a
   full-width card, the next two as half-width cards, then the full list. Every card opens the recording's own page. */
.cat-index { max-width:50rem; margin:0 auto; }
.cat-index .cat-cta-lead, .cat-index .cat-cta { max-width:none; }
.ci-card { display:block; color:inherit; text-decoration:none; }
.ci-card:hover, .ci-card:focus-visible { text-decoration:none; }
.ci-card:hover .ci-title, .ci-card:focus-visible .ci-title { color:var(--accent); }
.ci-img { display:block; }
.ci-img img { display:block; width:100%; height:auto; aspect-ratio:16/9; object-fit:cover; border-radius:4px; background:#eee; }
.ci-text { display:block; }
.ci-hero .ci-text { margin:.9rem 0 0; }
.ci-eyebrow { display:block; margin:0 0 .25rem; font-size:.8rem; font-weight:700; letter-spacing:.07em; text-transform:uppercase; color:var(--accent); }
.ci-title { display:block; color:#000; }
.ci-hero .ci-title { font-family:"Kanit",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:italic; font-weight:700; font-size:clamp(1.35rem, 4.2vw, 2rem); line-height:1.12; text-transform:uppercase; }
.ci-half .ci-title { margin:.55rem 0 0; font-weight:700; font-size:1rem; line-height:1.3; }
.ci-date { display:block; margin:.25rem 0 0; color:var(--muted); font-size:.88rem; line-height:1.35; }
.ci-pair { display:grid; grid-template-columns:1fr 1fr; gap:1.2rem; margin:1.8rem 0 2.2rem; }
.cat-index .cat-list { margin:0 0 2rem; }
.cat-index .cat-list h2 { margin:0 0 .8rem; padding:0 0 .6rem; border-top:none; border-bottom:1px solid var(--accent); font-size:1.2rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; text-transform:uppercase; letter-spacing:.04em; color:#000; }
.cat-index > .cat-intro { margin-top:1rem; }

.cat-main > .cat-intro-hr { border:none; border-top:2px solid var(--accent); margin:0 0 1.2rem; }   /* red rule below the category intro text, per Colin 2026-09-27 (moving /interviews/ and /salon/ content here before those old pages redirect) */
.cat-main > p.intro.cat-intro { margin:0 0 .6rem; }
.cat-main > p.intro.cat-intro:has(+ .cat-intro-hr) { margin-bottom:1.2rem; }   /* interviews: no "Read more" between the paragraph and the rule, so it needs the fuller gap itself */
.cat-main > .cat-intro-more { margin:0 0 1.2rem; }
.cat-main > .cat-intro-more summary { cursor:pointer; font-weight:700; color:var(--accent); }
.cat-main > .cat-intro-more summary:hover { text-decoration:underline; }
.cat-main > .cat-intro-more p { color:var(--fg); max-width:44rem; margin:.6rem 0 0; line-height:1.55; }
.cat-cta { display:block; width:100%; margin:0 0 1.5rem; padding:18px 25px; box-sizing:border-box; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-size:16px; font-weight:400; text-align:center; text-decoration:none; color:#fff; background:var(--accent); border:1px solid transparent; border-radius:0; }   /* matches techspressionism.com's own WPBakery "RESERVE YOUR SPOT" button exactly (bg #FF0000, white Lato 400 16px, padding 18px 25px, square corners, full width), per Colin 2026-09-27 */
.cat-cta:hover, .cat-cta:focus-visible { background:#cc0000; color:#fff; text-decoration:none; }
.cat-cta-lead { margin:0 0 .6rem; font-size:.95rem; color:var(--fg); }   /* one-line context above the salon category page's TOP "Attend the next Salon" button, e.g. "Salons are free and open to all." -- Colin 2026-10-01 */
.side .cat-recent-label { margin-top:2rem; }
.rec-cta { margin:1.2rem 0 1.5rem; }   /* "Attend the next Salon" on a Salon recording page -- same .cat-cta button reused so it reads as the identical button everywhere, per Colin 2026-10-01: one below the video (before the synopsis/transcript) and, since Salon transcripts run long, one repeated at the end of the transcript for readers who scroll all the way through */
.catpage-grid .cat-latest { margin:2rem 0 .2rem; padding-top:1rem; border-top:1px solid var(--accent); font-size:1.35rem; font-weight:700; text-transform:uppercase; color:#000; }   /* "LATEST SALON // TITLE": black uppercase, only the // is red, a red rule above (same specificity trick as .cat-kicker, beats .person h1); font-weight:700 not the h1 default 800 -- lighter, per Colin; margin-top gives room between the video and this rule */
.cat-latest .cat-sep { color:var(--accent); font-weight:400; margin:0 .35em; }   /* extra room from the text on both sides, per Colin (matches h1 .h1-sep) */
.cat-latest .cat-title-link { color:inherit; }   /* plain text, not a link -- the video and the sidebar list are how you get to the recording */
.cat-latest.wrapped .cat-sep { display:none; }   /* too long for one line: JS below detects the title wrapped to its own line and adds this class -- drop the "//", the title goes red and starts its own line cleanly */
.cat-latest.wrapped .cat-title-link { display:block; color:var(--accent); }
.cat-featured .d { margin:0; color:#000; font-size:.9rem; }
.cat-recent { list-style:none; margin:0 0 2rem; padding:0; display:grid; grid-template-columns:repeat(auto-fit,minmax(9rem,1fr)); gap:1.2rem; }
.cat-recent a { display:block; color:inherit; }
.cat-recent img { width:100%; height:auto; border-radius:4px; display:block; margin-bottom:.4rem; }
.cat-recent .rc-title { display:block; font-weight:600; font-size:.92rem; line-height:1.3; }
.cat-recent .rc-date { display:block; color:var(--muted); font-size:.8rem; margin-top:.15rem; }
aside.cat-list h2, .watch-next h2 { margin:0 0 .8rem; padding:0 0 .6rem; border-top:none; border-bottom:1px solid var(--accent); font-size:1.2rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; text-transform:uppercase; letter-spacing:.04em; color:#000; }   /* the extra "aside." beats .person h2 on specificity (same trick as section.synopsis h2) -- black, larger, a red rule BELOW "All Salons" instead of above; .watch-next h2 (the same list on a recording page) matches, per Colin */
@media (min-width:64rem) {
  .catpage-grid { display:grid; grid-template-columns:minmax(0,1.7fr) minmax(20rem,1fr); gap:2.5rem; align-items:start; }
  aside.cat-list { position:sticky; top:1.5rem; max-height:calc(100vh - 3rem); display:flex; flex-direction:column; }   /* its own scrollable pane: the "All Salons" heading stays put while the list scrolls in the space below it, the rest of the page scrolls normally (Colin, 2026-09-22) */
  aside.cat-list h2 { flex:none; }
  aside.cat-list ul.sessions { flex:1 1 auto; min-height:0; overflow:auto; scrollbar-width:thin; }
}
.para-foot { margin:.55rem 0 0; display:flex; flex-wrap:wrap; align-items:center; gap:.5rem; }   /* the Cite button sits at the END of each turn, where the reader is when they finish it (the top of a long turn is often behind the pinned video) */
.cite-btn { display:none; font:inherit; font-size:.92rem; font-weight:700; line-height:1.4; margin:0; padding:.3rem 1rem; border:0; border-radius:1.2rem; background:var(--accent); color:#fff; cursor:pointer; }   /* needs the script: shown only when it runs */
.js .cite-btn { display:inline-flex; align-items:center; gap:.4rem; }
.cite-btn svg.i-up { width:.75rem; height:.75rem; flex:none; }
.cite-btn:hover, .cite-btn[aria-expanded="true"] { background:#b30000; }
form.mlist { margin:1.6rem 0 1rem; padding:1rem 0 0; border-top:1px solid var(--accent); }
form.mlist h2 { font-size:1rem; margin:0 0 .3rem; text-transform:uppercase; letter-spacing:.04em; }
form.mlist p { margin:.2rem 0 .6rem; font-size:.92rem; }
form.mlist .ml-row { display:flex; flex-wrap:wrap; gap:.5rem; }
form.mlist input[type=text], form.mlist input[type=email] { font:inherit; font-size:16px; padding:.4rem .8rem; border:2px solid var(--accent); border-radius:1.2rem; flex:1 1 8rem; min-width:0; }
form.mlist button { font:inherit; font-weight:700; font-size:.85rem; letter-spacing:.05em; padding:.45rem 1.2rem; border:0; border-radius:1.2rem; background:var(--accent); color:#fff; cursor:pointer; }
form.mlist button:hover { background:#b30000; }
form.mlist .ml-yt { margin:.7rem 0 0; font-size:.92rem; }
form.mlist .ml-yt a { font-weight:700; }
.para + .cite-card.para-cite { margin-top:-.7rem; scroll-margin-top:calc(var(--title-h, 0px) + var(--player-h, 56.25vw) + 3.6rem); scroll-margin-bottom:1rem; }
.cite-card .close-cite { font:inherit; font-size:.9rem; padding:.25rem .8rem; border:1px solid var(--line); border-radius:1.2rem; background:#fff; color:var(--muted); cursor:pointer; }
.cite-card .close-cite:hover { border-color:var(--accent); color:var(--accent); }
a.pill svg { width:.72rem; height:.85rem; color:#8a8a8a; flex:none; }
a.pill:hover svg, a.pill:focus-visible svg { color:#FF0000; }
a.pill:hover svg path, a.pill:focus-visible svg path { fill:currentColor; }   /* solid red triangle on hover */
.para .tx { border-radius:.15rem; }
.para.active .tx { background:#fdebc8; -webkit-box-decoration-break:clone; box-decoration-break:clone; }
html.sent-hl .para.active .tx { background:none; }   /* only the sentence being spoken is highlighted (Colin 2026-09-23) -- via the CSS Custom Highlight API; a browser without it keeps highlighting the whole turn */
::highlight(spoken) { background-color:#fdebc8; }
@media (min-width:64rem) {
  .layout { display:grid; grid-template-columns:minmax(0,1.7fr) minmax(24rem,1fr); gap:2.5rem; align-items:start; }
  .side { display:block; padding-right:2.5rem; }   /* desktop: the left column (video included) scrolls with the page -- not pinned, and no scroll box of its own (Colin 2026-10-05: a pinned video was a usability problem). Phone/tablet below 64rem keep the pinned video. */   /* padding-right: breathing room against this column's OWN scrollbar (it scrolls independently, sticky), not the browser's -- per Colin 2026-09-22, 1.25rem still wasn't enough. overflow-x:hidden avoids a second, horizontal scrollbar now that content is inset from the right edge */
  .player-box { position:static; margin:0 0 1rem; border-radius:.4rem; overflow:hidden; }   /* was static -- per Colin 2026-09-22, should stay pinned to the top of .side while scrolling within it, same as it already does on mobile (there against the whole page, since .side itself doesn't have its own scroll box below 64rem) */
  .layout.reading .side { align-self:stretch; }   /* with the transcript open the left column runs the whole length of the transcript, so the video can stay pinned beside it (Colin 2026-10-21: the video must stay in view while the transcript plays) */
  .layout.reading .player-box { position:sticky; top:calc(var(--title-h, 0px) + .75rem); z-index:20; }
  .layout.reading .right { position:sticky; top:calc(var(--title-h, 0px) + .75rem); max-height:calc(100vh - var(--title-h, 0px) - 1.5rem); overflow-y:auto; overscroll-behavior:contain; padding-right:.75rem; }   /* desktop, transcript open: the transcript is its own scrolling pane beside the pinned video, and the auto-follow scrolls only this pane, so the page content under the video stays put (Colin 2026-11-22) */
  .player-frame { width:min(100%, calc((100vh - var(--title-h, 0px) - 2rem) * 16 / 9)); }   /* desktop: never taller than the window, so the pinned video is always whole */
  .para, .seg-head, h3.para-time, .js .transcript { scroll-margin-top:1.5rem; }
  .js .watch-next { display:block; }
  .js .layout.reading .watch-next { display:none; }
  .meta .mod-line.wrapped { display:block; }   /* was breaking mid-phrase ("...North Bennington," / "VT USA"); force it onto its own line after the date instead, with normal wrapping still available within it if it's still too long alone */
}
a.suggest { display:inline-flex; align-items:center; font-size:.85rem; padding:.3rem .9rem; border:1px solid var(--line); border-radius:1.2rem; color:var(--muted); white-space:nowrap; background:var(--card); }   /* the third button at the end of a turn: about the passage above it */
a.suggest:hover { border-color:var(--accent); color:var(--accent); text-decoration:none; }
a.suggest .sg-short { display:none; }
@media (max-width:44.99rem) {   /* phone: Watch, Cite and the correction link on ONE line (Colin 2026-12-09); shorter label, tighter pills, still ~36px tap height */
  .para-foot { flex-wrap:nowrap; gap:.35rem; }
  .para-foot a.pill, .para-foot .cite-btn, .para-foot a.suggest { min-height:2.25rem; padding-top:.3rem; padding-bottom:.3rem; font-size:.85rem; }
  .para-foot a.pill { padding-left:.55rem; padding-right:.65rem; }
  .para-foot .cite-btn { padding-left:.75rem; padding-right:.8rem; }
  .para-foot a.suggest { padding-left:.6rem; padding-right:.6rem; }
  a.suggest .sg-long { display:none; }
  a.suggest .sg-short { display:inline; }
}
/* index */
.sessions { list-style:none; padding:0; margin:.3rem 0 0; }
.sessions li { display:flex; gap:.6rem; border-bottom:1px solid var(--line); padding:.7rem 0; }
.sessions .num { flex:none; min-width:2.6rem; color:var(--muted); font-variant-numeric:tabular-nums; }
.sessions .body { min-width:0; }
.sessions li { align-items:center; }
.sessions .thumb { display:block; flex:none; width:72px; height:40px; border-radius:.25rem; object-fit:cover; background:#ddd; }   /* a small thumbnail on a phone ... */
@media (min-width:64rem) { .sessions .thumb { width:96px; height:54px; } }   /* ... a larger one on a computer */
.sessions .d { display:block; color:var(--muted); font-size:.9rem; }   /* the date goes on its own line, aligned under the title */
.search-sort { display:none; float:right; margin:0; text-align:right; font-size:.9rem; }   /* floated right so it shares the same visual line as "N results for..." (deep inside #search's own managed DOM, not a true flex sibling) instead of sitting in its own row above it -- and out of normal flow entirely when hidden until a search happens, so it reserves no space either way; per Colin 2026-09-22 */
@media (max-width:44.99rem) { .search-sort { float:none; text-align:left; margin:0 0 .4rem; } }   /* phone: the float-shares-a-line trick above didn't leave "N results for..." and Sort by enough room, wrapping into an overlapping mess that also made the dropdown unclickable (it was floated behind the results message in paint order). Its own full-width row instead, per Colin 2026-09-23 ("should be on two lines... the sort dropdown does not work when I click it"). */
body.searching .search-sort { display:block; }
@media (min-width:45rem) {   /* tablet and desktop: "Sort by" sits on the same line as "N video search results", locked to the right; JS sets --sort-top from where that line actually is (a phone keeps them on two lines) */
  body.searching .search-sort { float:none; height:0; margin:0; position:relative; z-index:3; }
  .search-sort label { position:absolute; right:0; top:var(--sort-top, 2.3rem); margin:0; white-space:nowrap; }
  #search .pagefind-ui__message { padding-right:15rem; }
}
#artist-hit[hidden] { display:none; }
#artist-hit { margin:0 0 .2rem; }
.artist-card { display:flex; align-items:center; gap:.9rem; margin:.3rem 0 1rem; }   /* an artist's own page, first above the results: just the picture (if there is one), the name, "View artist page" after it, and the details underneath (Colin 2026-09-24) */
.artist-card img { width:3.6rem; height:3.6rem; flex:none; border-radius:50%; object-fit:cover; background:#eee; }
.artist-card .ac-body { min-width:0; }
.artist-card .ac-line { display:flex; flex-wrap:wrap; align-items:baseline; gap:.15rem .9rem; }
.artist-card .ac-name { font-family:"Kanit",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:italic; font-weight:700; font-size:1.3rem; line-height:1.2; color:var(--fg); text-decoration:none; }
.artist-card .ac-name:hover { color:var(--accent); }
.artist-card .ac-go { font-weight:700; font-size:.95rem; white-space:nowrap; }
.artist-card .ac-sub { display:block; margin-top:.15rem; font-size:.88rem; color:var(--muted); }
.search-sort select { font:inherit; font-size:.85rem; padding:.3rem 1.8rem .3rem .7rem; border:2px solid var(--accent); border-radius:1.2rem; background:#fff; color:var(--accent); cursor:pointer; margin-left:.5rem; }   /* same pill treatment as the Citation Format / language selects; margin-left for space from the "Sort by" label, per Colin 2026-09-22 */
#search { margin:0 0 .3rem; }   /* top margin removed -- was leaving too much space above the results line now that .search-sort shares it instead of sitting above, per Colin 2026-09-22 */
#search .pagefind-ui__results-area { margin-top:.3rem; }   /* Pagefind's own default (18px + another 18px of padding on the message right below) leaves too much dead space above "N results for...", per Colin */
#search .pagefind-ui__message { padding-top:0; }
/* the header search box replaces the widget's own input; the results live inside the widget's form, so hide only the input row */
#search .pagefind-ui__search-input, #search .pagefind-ui__search-clear { display:none; }
#search .pagefind-ui__form::before { display:none; }
.browse { margin:0 0 1.2rem; }
.browse-h { margin:0 0 .8rem; text-align:center; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; font-size:.85rem; font-weight:400; letter-spacing:.06em; text-transform:uppercase; color:#000; }
.browse-grid { list-style:none; margin:0; padding:0; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:1rem; }   /* 2x2 on phone and tablet, 4-up from the desktop breakpoint */
@media (min-width:64rem) {
  .browse-grid { grid-template-columns:repeat(4,minmax(0,1fr)); }
  .browse { position:relative; left:50%; width:min(60rem, 92vw); transform:translateX(-50%); }   /* wider than the 44rem intro column so the four cards are a readable size (Colin 2026-10-05) */
}
.browse-card { container-type:inline-size; display:block; height:100%; color:inherit; text-decoration:none; border:1px solid var(--line); border-radius:.4rem; overflow:hidden; background:#fff; }
.browse-card:hover, .browse-card:focus-visible { border-color:var(--accent); text-decoration:none; }
.browse-card img { display:block; width:100%; height:auto; aspect-ratio:16/9; object-fit:cover; background:#ddd; }
.bc-name { display:block; margin:.6rem .7rem .15rem; white-space:nowrap; font-family:"Kanit",sans-serif; font-style:italic; font-weight:800; font-size:min(1.05rem, calc((100cqw - 1.4rem) * .072)); line-height:1.15; text-transform:uppercase; color:var(--accent); }
.bc-sep { color:#000; }
.bc-count { color:var(--muted); font-weight:700; }
.bc-latest { display:block; margin:0 .7rem .7rem; font-size:.82rem; line-height:1.3; color:var(--fg); }
body.home:not(.searching) header.site .browse-links { visibility:hidden; height:0 !important; margin:0 !important; padding:0 !important; overflow:hidden; }   /* on the home page the category links now sit at the bottom of the intro block (.home-links), after the cards and intro text (Colin 2026-10-05); the header copy stays in the layout at zero height only because the tablet title-width lock above measures its width -- while searching it comes back as the usual category links under the search box */
.home-links { display:flex; flex-wrap:wrap; justify-content:center; gap:.3rem .8rem; margin:1.4rem 0 .4rem; font-size:1.05rem; }
.home-links .bsep { color:var(--fg); font-weight:700; }
.home-links a { color:var(--accent); }
body.searching #intro-block { display:none; }   /* while searching, the results come first */
#search .filters-toggle { display:none; width:100%; margin:.6rem 0 .2rem; padding:.45rem .9rem; border:1px solid var(--line); border-radius:1.2rem; background:var(--card); color:var(--fg); font:inherit; font-size:.95rem; cursor:pointer; align-items:center; justify-content:space-between; }
#search .filters-toggle:hover { border-color:var(--accent); }
@media (max-width:40rem) {   /* phones: filters collapsed behind one button */
  #search .filters-toggle { display:flex; }
  #search:not(.filters-open) .pagefind-ui__filter-panel { display:none; }
  #search .pagefind-ui__drawer { gap:.3rem; }
  #search .pagefind-ui__results-area { margin-top:0; }
  #search .pagefind-ui__message { padding-top:.5rem; padding-bottom:.5rem; }
}
.pagefind-ui { --pagefind-ui-scale:.9; --pagefind-ui-primary:var(--accent); --pagefind-ui-font:inherit; }
.pagefind-ui a, .pagefind-ui a:hover { text-decoration:none !important; }
.pagefind-ui mark { background:none; color:var(--accent); font-weight:700; padding:0; }
.beta { font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; font-weight:700; font-size:.6em; color:var(--accent); margin-left:.4em; white-space:nowrap; vertical-align:3px; }   /* default baseline alignment left more space above than below (small text's bottom sat on the big text's baseline) -- per Colin 2026-09-22. vertical-align:middle wasn't enough (still 13px above vs 8px below, the parent's line metrics don't put "middle" where you'd expect); +3px from baseline measured as the value that actually equalizes it (~10px both sides) */
.intro { color:var(--fg); max-width:44rem; margin:.2rem 0 .6rem; }
.intro.moment { border-left:2px solid var(--accent); padding-left:.8rem; margin:.2rem 0 1.4rem; }
.tagline { font-size:inherit; }   /* same size as the About heading; lines fill the width (no balanced wrapping) */
.intro .watch-ref { color:var(--accent); font-weight:600; }
.yt-jump { white-space:nowrap; font-size:.85em; }
.citation-info { margin-top:.5rem; padding:.5rem .7rem; background:var(--bg); border:1px solid var(--line); border-radius:.35rem; font-size:.85em; color:#333; }
.citation-info strong { display:block; margin-bottom:.2rem; color:var(--muted); font-size:.85em; font-weight:600; }
.citation-info .cite-text { font-family:Georgia,"Times New Roman",serif; }
/* the Copy citation button and the Citation Format Selector (CFS), sitewide -- the whole-session box, a search
   result's citation, and the card under a cited passage all share this one look and layout, per Colin: WATCH (if
   present), Copy Citation and the CFS all on one row. Pagefind's own UI ships a CSS reset
   (".pagefind-ui--reset :where(...)") that resets display/background/etc. back to the browser default at EQUAL
   specificity to a plain class selector, so on a search result specifically -- the one place these sit inside
   that reset's scope -- a bare ".copy-cite" was losing on every tied property (padding, border-radius,
   font-weight...); "button.copy-cite" (adding the element type) has just enough extra specificity to reliably
   beat the reset's :where() (always zero specificity) everywhere, with one rule, no separate #search override. */
.cite-actions { display:flex; align-items:center; flex-wrap:wrap; gap:.6rem; margin-top:1.2rem; }   /* more room above the Copy citation/Citation Format row, between it and the citation text above -- per Colin 2026-09-22 */
#search .cite-actions { display:flex; flex-wrap:wrap; gap:1.1rem; margin-top:1.1rem; }   /* flex-wrap explicit, not just inherited from the sitewide .cite-actions rule below -- Pagefind's own CSS reset (.pagefind-ui--reset, on this whole subtree) was winning that specific property, computing to nowrap regardless, which is what let WATCH/Copy Citation/Citation Format squeeze into an unbreakable row and wrap letter-by-letter on a phone instead of the group wrapping. More room both between WATCH / Copy Citation / CFS, and above the row, than the sitewide default -- too tight otherwise, per Colin */
button.copy-cite { font:inherit; font-size:.85rem; font-weight:700; padding:.4rem 1.1rem; border:none; border-radius:1.2rem; background:var(--line); color:#000; cursor:pointer; }   /* a light-gray pill with black text, everywhere, per Colin -- was red (and gray-but-square on a search result) */
button.copy-cite:hover, button.copy-cite:focus-visible { background:#cfcfcf; }
.cite-format { margin:0; font-size:.85rem; color:#000; font-weight:700; }   /* "Citation Format:" black and bold, same weight as Copy Citation, sitewide, per Colin */
@media (max-width:44.99rem) { .cite-actions .cite-format { flex:1 1 100%; margin-top:.5rem; } }   /* phone: always its own row below Watch/Copy Citation, rather than opportunistically wrapping -- squeezed onto the same row as those two, the format select (or a button's own label) could break its text instead of the whole group wrapping, per Colin 2026-09-23 */
.cite-format .cf-pill { position:relative; display:inline-flex; align-items:center; padding:.4rem 2.2rem .4rem 1.1rem; border:2px solid var(--accent); border-radius:1.2rem; background:#fff; color:var(--accent); font-size:.85rem; font-weight:700; line-height:1.3; cursor:pointer; }   /* one pill reading "Citation Format: MLA" with a down arrow, instead of a "Citation Format:" label beside a dropdown -- saves the row's width, per Colin 2026-09-23. The real <select> sits invisible over it (below), so a tap still opens the native picker (iOS wheel / Android list) and the list itself shows just Chicago, MLA, APA... */
.cite-format .cf-pill::after { content:""; position:absolute; right:1rem; top:50%; width:.45rem; height:.45rem; border:solid var(--accent); border-width:0 2px 2px 0; transform:translateY(-70%) rotate(45deg); pointer-events:none; }
.cite-format .cf-pill select { position:absolute; inset:0; width:100%; height:100%; margin:0; padding:0; border:0; opacity:0; cursor:pointer; font-size:16px; }   /* 16px: iOS zooms the page in on focusing anything smaller */
a.pill.pill-watch { background:var(--accent); color:#fff; font-weight:700; padding:.3rem 1.1rem; gap:.5rem; }
a.pill.pill-watch svg, a.pill.pill-watch:hover svg, a.pill.pill-watch:focus-visible svg { color:#fff; }
a.pill.pill-watch:hover { background:#d60000; }
a.pill.pill-watch .watch-word { letter-spacing:.05em; font-size:.8rem; }
#search .cite-actions a.pill { font-size:.85rem; padding:.18rem .65rem .18rem .55rem; }   /* the copy-cite button next to it is NOT height-matched to this on purpose -- it should look exactly like the one on a video page (same padding/font-size/border-radius), just gray instead of red, per Colin */
.cite-text.cite-code { display:block; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:.8rem; white-space:pre-wrap; overflow-wrap:anywhere; margin-top:.2rem; }
section.cite { margin:0 0 1.5rem; }   /* moved into the content pane, under "Watch on YouTube", per Colin -- no longer a separate boxed card below the two-column layout */
section.cite h2 { margin:1.2rem 0 .8rem; padding-top:1.75rem; border-top:1px solid var(--accent); font-size:1.1rem; font-weight:400; font-family:"Lato",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:normal; letter-spacing:.02em; text-transform:uppercase; color:#000; }   /* same treatment as SYNOPSIS/PARTICIPANTS, per Colin; the extra "section." beats .person h2 on specificity */
.cite blockquote { margin:0; font-size:.92rem; color:#333; }
.cite .cite-text.cite-code { color:#333; }   /* BibTeX/RIS: monospace comes from the shared .cite-text.cite-code rule; keep the same body color */
.cite .doi { color:var(--muted); }

/* search-result citations and the citation card under a cited passage */
#search .citation-info { margin-top:.6rem; padding:.55rem 0 0; border:0; border-top:1px solid #bbb; background:none; border-radius:0; }   /* a thin rule between the quoted text and its citation */
.citation-info strong.cite-head, .cite-card strong.cite-head { color:var(--accent); display:block; margin:0 0 .25rem; font-size:inherit; }   /* the citation itself starts on the next line */
.cite-card .continue-btn { font:inherit; font-size:.9rem; padding:.25rem .8rem; border:1px solid var(--accent); border-radius:1.2rem; background:#fff; color:var(--accent); cursor:pointer; }
.cite-card .continue-btn:hover { background:var(--accent); color:#fff; }
.cite-card { margin:0 0 1.5rem; padding:.7rem .9rem; border-left:3px solid var(--accent); background:#fafafa; }
.cite-card .cite-text { font-family:Georgia,"Times New Roman",serif; font-size:.95rem; }
.cite-card .cite-actions { display:flex; flex-wrap:wrap; gap:.5rem; margin-top:.5rem; }
.cite-card .continue-btn[hidden] { display:none; }
.player-box .tap-hint { display:block; background:#000; color:#fff; padding:.5rem .9rem; font-size:.9rem; line-height:1.35; text-align:center; }
.player-box .tap-hint[hidden] { display:none; }
.player-box .tap-bar { display:flex; align-items:center; justify-content:center; padding:.45rem .75rem; text-align:center; white-space:nowrap; background:#ff0033; color:#fff; font-family:"Kanit",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; font-style:italic; font-weight:700; font-size:clamp(.6rem, 3.3vw, 1.05rem); line-height:1.2; }   /* touch: a thin red bar directly BELOW the video (not over it -- an overlay hid the thumbnail) reading "Tap play to watch with transcript"; #ff0033 = YouTube's own red play button. The video's own play button is what's tapped; the page follows along once it plays. Hides when the video starts. Colin 2026-09-23. */
.player-box .tap-bar[hidden] { display:none; }
.player-box .yt-under { display:block; background:var(--card); padding:.4rem 1.25rem; font-size:.9rem; }
#search .cite-text a, .cite-card .cite-text a { color:var(--fg); text-decoration:none; overflow-wrap:anywhere; }   /* the YouTube address in a citation is a link, in black like the rest of the citation */
#search .pagefind-ui__result-tags { display:none; }   /* the gray metadata pills (date, series, session, video id ...) are not needed under a result */
#search .pagefind-ui__result-link::before { content:none; }   /* Pagefind's own default UI CSS puts a curly "⤷ " arrow before the speaker's name -- removed, per Colin 2026-09-22 */
#search .pagefind-ui__drawer { width:100%; }   /* Pagefind's own default leaves this width:auto, which should fill its block-level parent (.pagefind-ui__form) but in practice measured a shrink-to-fit ~105px instead, collapsing every result underneath it (title wrapping to 3 lines, citation text and buttons bleeding off the right edge of a phone). Forcing it explicitly is the actual fix; per Colin 2026-09-23. */
#search .pagefind-ui__result-inner, #search .pagefind-ui__result-nested, #search .pagefind-ui__result-inner *, #search .pagefind-ui__result-nested * { min-width:0; }   /* belt and suspenders alongside the width:100% above -- so nothing in this chain (result-inner > result-nested > citation-info > cite-actions ...) can still refuse to shrink below its own content's min-content size (in practice, a long citation URL) if the drawer fix above ever isn't enough on its own. Safe everywhere here: min-width:0 only ever allows shrinking, never forces it. Per Colin 2026-09-23. */
#search .citation-info { overflow-wrap:anywhere; }   /* belt and suspenders alongside min-width:0 above (the citation link itself already has overflow-wrap:anywhere, below) */
/* a red rule, with room above and below, before each following search result */
#search .pagefind-ui__result-nested + .pagefind-ui__result-nested { border-top:1px solid var(--accent); margin-top:1.5rem; padding-top:1.5rem; }
#search .pagefind-ui__result + .pagefind-ui__result { border-top:1px solid var(--accent); margin-top:1.8rem; padding-top:1.8rem; }
mark.hit { background:#ffef5c; color:inherit; padding:0 .1em; border-radius:.15em; }
/* the category links: visible at every width, on every page, per Colin (2026-09-22) -- no more BROWSE //
   dropdown on mobile; this base rule is the mobile size/wrap, the desktop media query below only repositions it */
header.site .browse-links { display:flex; flex-wrap:nowrap; white-space:nowrap; align-items:center; gap:.15em .35em; font-size:min(.85rem, calc((100vw - 2.5rem) / 27)); }   /* shrinks to fit one line on a narrow phone instead of wrapping to two, same trick as .linkline; desktop's own font-size (below) overrides this. Divisor has margin to spare beyond the measured fit (24.6em wide at 1em) for safety across devices/font rendering. */
header.site .browse-links .bsep { color:var(--fg); font-weight:700; }
header.site .browse-links a { color:var(--accent); text-decoration:none; }
header.site .browse-links a:hover, header.site .browse-links a:focus-visible { text-decoration:underline; }
header.site .browse-links a[aria-current="true"] { color:var(--fg); font-weight:700; }
/* ---- desktop (64rem and wider) ---- */
@media (min-width:64rem) {
  /* title+hright on row one, category links spanning the full width on row two, with hright (the language
     selector/home link stacked over the search box, see build_wp_strip) spanning BOTH rows and vertically
     centered against their combined height -- CSS Grid instead of flex, since flex's align-items:center can
     only center within a single wrapped line (title's row alone), which is what forced a hand-measured pixel
     offset before; grid's align-self:center on a row-spanning item centers against the true combined height of
     both rows with no magic numbers, however tall .hright's now-two-row content turns out to be. Scoped off the
     home page, which keeps its own single-column flex layout below. */
  body:not(.home) header.site .wrap { display:grid; grid-template-columns:auto 1fr auto; grid-template-rows:auto auto; align-items:center; column-gap:1.75rem; row-gap:.15rem; }
  body:not(.home) header.site strong { grid-column:1; grid-row:1; align-self:end; }   /* align-self:end, not the grid's own align-items:center -- .hright spans both rows, and a row-spanning item's height inflates BOTH spanned tracks beyond what title/links alone need, which left them centered inside that extra space with a wide gap between them. Bottom-aligning title and top-aligning links (below) closes that inner gap. Per Colin 2026-09-23: "the logo is too far from the links below it." */
  header.site .browse { display:none; }
  body:not(.home) header.site .hright { grid-column:3; grid-row:1 / 3; align-self:center; justify-self:end; margin:0; }
  header.site .hsearch input { width:100%; }   /* fills whatever width .hright/.wpgroup actually stretched to (was a fixed 19rem, which could come up slightly narrower than wpgroup's own natural content width -- e.g. on the Artists page, with no sidebar-width-sync JS to override it -- letting the language pill above visibly hang over the search box's right edge; per Colin 2026-09-22. JS-synced pages (recording/category) already set this inline anyway, so this only changes the ones that don't. */
  body:not(.home) header.site .browse-links { grid-column:1 / -1; grid-row:2; display:flex; flex-wrap:wrap; align-items:center; justify-content:flex-start; gap:.25rem .5rem; font-size:.95rem; align-self:start; }   /* the row-gap above now controls the vertical distance from the title; no separate margin-top needed */
  header.site .browse-links .bsep { color:var(--fg); font-weight:700; }
  header.site .browse-links a { color:var(--accent); text-decoration:none; }
  header.site .browse-links a:hover, header.site .browse-links a:focus-visible { text-decoration:underline; }
  header.site .browse-links a[aria-current="true"] { color:var(--fg); font-weight:700; }
  body:not(.home) header.site strong { font-size:1.65rem; }   /* measured to match the title link's width to the menu row's width (excluding [BETA], which is allowed to extend past) */
}
/* home page: like Google, the search box is the star, with the categories as links under it -- this layout
   (wpstrip top-right, centered title/search/links column) applies at the tablet/desktop tiers (min-width:45rem),
   UNCHANGED since 2026-09-22 ("the homepage layout should look like this at all 3 sizes"). On 2026-09-23 Colin
   asked for mobile alone to instead match every other page's mobile header exactly (own top border, standard
   search box, sticky header on scroll) -- so this whole block, previously unconditional at every width, is now
   scoped to min-width:45rem, and mobile falls through to the same shared phone-tier rules every other page
   already uses. These all keep their body.home specificity, so they still win over the general tablet/desktop
   rules regardless of media query order. */
@media (min-width:45rem) {
  body.home header.site { border-top:0; border-bottom:0; background:transparent; padding:3.2rem 1.25rem 0; width:100%; }   /* padding-top reserves room for .wpstrip, which floats position:absolute above this -- without it, a big enough title could rise up and overlap it */
  body.home header.site .wrap { flex-direction:column; align-items:center; gap:.8rem; max-width:none; padding:0 0 1.6rem; row-gap:.8rem; }   /* was 1.6rem -- too much air between the title and the links row below the search box, per Colin 2026-09-23 */
  body.home header.site strong { display:block; font-size:min(calc(100cqw / 16.75), 3.1rem); white-space:nowrap; line-height:1.15; text-align:center; }   /* shrink-to-fit so the title + [BETA] always stay on one line, scaling down as needed, rather than wrapping at narrow widths -- per Colin 2026-09-22 (18.97 is the title's own measured natural em-width, same formula as the non-home header's title) */
  body.home header.site .browse { display:none; }
  body.home header.site .hright { display:flex; order:2; margin:0; width:min(44rem, 100%); }   /* JS (home-width-sync below) overrides this inline to match the title's own rendered width exactly -- this is just the pre-JS/no-JS fallback. Was briefly full-width (2026-09-23 commit 83afdc4), which was actually the fix for a DIFFERENT complaint (the non-home category-page header, not home) applied to the wrong page; Colin caught it: "the search box on the homepage ... should be the same width as the logo instead of full-width." */
  body.home header.site .hright .wpgroup { display:none; }   /* the mobile-only merged copy (build_header's h1 dual-copy) never shows here -- this tier shows the standalone .wpstrip copy below instead, unchanged */
  body.home header.site .hsearch input { width:100%; height:3.7rem; font-size:1.2rem; padding-left:3.2rem; background-size:1.4rem; background-position:1.1rem center; }
  body.home header.site .browse-links { display:flex; flex-wrap:nowrap; order:3; justify-content:center; gap:.4rem .8rem; font-size:min(calc(100cqw / 33), 1.15rem); margin-top:0; }   /* shrink-to-fit so the links also always stay on one line -- per Colin 2026-09-22; 33 has a bit of slack beyond the measured natural width (31.24em) since flex-wrap:nowrap gives no room for rounding error the way wrapping would forgive. Higher specificity than the general rule above, so these win -- needs its own display:flex too: the base .browse-links{display:none} (mobile default) was never being overridden on the home page, so this row was silently invisible at any width */
  body.home .browse-links .bsep { color:var(--fg); font-weight:700; }
  body.home .browse-links a { color:var(--accent); }
  body.home .browse-links a[aria-current="true"] { color:var(--fg); font-weight:700; }
  /* like Google, the whole block sits in the vertical middle of the page until a search makes it longer --
     tablet/desktop only: on a phone this ran the content past the bottom of the screen for no benefit, so
     mobile just flows top-to-bottom like every other page instead (Colin, 23 September 2026) */
  body.home:not(.searching) { min-height:100vh; display:flex; flex-direction:column; justify-content:center; padding-bottom:4vh; }
  body.home:not(.searching) main { padding-top:0; padding-bottom:0; }
  body.home:not(.searching) .wpstrip { position:absolute; top:0; left:0; right:0; background:transparent; border-bottom:0; }   /* the menu button stays at the top right, outside the vertically centred content */
  body.home:not(.searching) #search { margin:0; }
  body.home.searching header.site .wrap { padding-top:2.5rem; }
  body.home .stickyheader { display:none !important; }   /* home's sticky header exists only for mobile parity with every other page -- tablet/desktop home never had one and still doesn't (Colin, 23 September 2026: "do not change the tablet or desktop view of the homepage at all") */
}
body.home main { max-width:44rem; width:100%; margin:0 auto; }
body.home.searching main { max-width:60rem; }
@media (min-width:45rem) { body.home.searching header.site .wrap { padding-bottom:.5rem; } body.home.searching main { padding-top:.4rem; } }   /* results start closer under the category links (Colin 2026-09-24) */   /* the search results (SERP) need more room than the landing page's search box -- 44rem was tight enough that the Watch/Copy Citation/Citation Format row could wrap, per Colin 2026-09-23 */
@media (max-width:44.99rem) {
  body.home .wpstrip { display:none; }   /* the desktop/tablet-only standalone copy -- mobile shows the merged header.site .hright > .wpgroup copy instead (build_header's h1 dual-copy), matching every other page's mobile header exactly (Colin, 23 September 2026) */
}
/* ---- print ("Print transcript (PDF)", also plain Cmd/Ctrl+P) ---- */
@media print {
  header.site, .stickyheader, #search, .wpstrip, .read-actions, .watch-yt,
  .cite-actions, .transcript-toggle, .right .watch-next, aside.cat-list, .para-foot, a.suggest, .syn-more,
  .sitefoot, .player-box, .vsearch, .vscope, button, .rec-cta, .rec-recent { display:none !important; }   /* the video player prints as a blank black rectangle (browsers don't render an <iframe>'s video content on paper) -- hiding it saves a wasted page's worth of space */
  .js .transcript { display:block !important; }   /* normally hidden until "Read transcript"/"Watch with transcript" is clicked -- always shown for print, regardless of on-screen state */
  .vd-extra { display:block !important; }   /* the collapsed remainder of a long Video Description -- always shown for print, same reasoning as the transcript above */
  .side { position:static !important; overflow:visible !important; max-height:none !important; padding:0 !important; }
  .layout { display:block !important; }   /* the two-column grid (content + transcript/sidebar) becomes one column, full width */
  .right { width:100% !important; }
  a { color:#000 !important; text-decoration:none !important; }
  .speakers a.turn-t, .synopsis a.syn-t { background:none !important; border:none !important; padding:0 !important; border-radius:0 !important; }   /* the red timecode pill in the participant list and the underlined timecode marker in the synopsis -- per Colin, plain text like a written report, no button/chip styling left over */
  .seg-head, .para { break-inside:avoid; }   /* don't split a speaker turn or a paragraph across a page break where avoidable */
}
"""

# The search filter dropdowns (Country, Speaker, Type, Year) and the phone "Filters" button are hidden for now;
# the category pills in the header still filter. Set "show_search_filters": true in data/site-config.json to bring them back.
# The category pills in the header are hidden for now (they stay in the markup). "show_type_pills": true in
# data/site-config.json brings them back.
HIDE_PILLS_CSS = "\nheader.site .topnav { display:none !important; }\n"
SUBNAV_CSS = """
/* Subnav, sitewide rule (Colin 2026-12-10): current page red, other links black, hover red. Archive HOMEPAGE keeps all links red (Colin 2026-12-10 "Keep all red on archive homepage"). */
body:not(.home) header.site .browse-links a { color:var(--fg) !important; font-weight:400 !important; text-decoration:none !important; }
body:not(.home) header.site .browse-links a[aria-current="true"],
body:not(.home) header.site .browse-links a:hover,
body:not(.home) header.site .browse-links a:focus-visible { color:var(--accent) !important; }
"""
HIDE_FILTERS_CSS = "\n#search .pagefind-ui__filter-panel, #search .filters-toggle { display:none !important; }\n"

PAGE_TMPL = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Techspressionism Video Archive</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Kanit:ital,wght@1,400;1,700;1,800&family=Lato:ital,wght@0,400;0,700;1,400;1,700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="style.css">
<script>document.documentElement.className+=" js"</script>
</head>
<body>
{header}
<div class="stickyheader" id="stickytitle">{sticky_header}</div>
<main class="watch-page">
<article data-pagefind-body>
<div class="layout">
<div class="side">
{player}
<h1 class="rec-title" data-pagefind-meta="title:{meta_title}"><span class="rt-label">{label}</span> <span class="h1-sep">&#47;&#47;</span> <span class="topic">{topic}</span></h1>
<p class="meta">
{date_word} <span data-pagefind-filter="year:{year}" data-pagefind-meta="date:{date_iso}" data-pagefind-sort="date:{date_iso}">{recorded}</span>{moderator}{curator}
<span data-pagefind-filter="type:{type_cap}" data-pagefind-meta="type:{type_cap}" hidden></span>
<span data-pagefind-meta="youtube:{url}" hidden></span>
<span data-pagefind-meta="video_id:{video_id}" hidden></span>
<span data-pagefind-meta="session:{number}" hidden></span>
<span data-pagefind-meta="series:{series}" hidden></span>
<span data-pagefind-meta="participants:{participants}" hidden></span>
<span data-pagefind-meta="topic:{topic_meta}" hidden></span>
</p>
{read_actions}
{synopsis}
{description}
{speakers}
{flags}
{watch_yt}
{cite_section}
{recent_salons}
{salon_cta_top}
{footer}
</div>
<div class="right">
{watch_next}
<button type="button" class="transcript-toggle" id="transcript-toggle" aria-expanded="false" aria-controls="transcript" data-pagefind-ignore>Read transcript</button>
<div class="transcript" id="transcript">
{segments}
{salon_cta_bottom}
</div>
</div>
</div>
</article>
</main>
{player_js}
</body>
</html>
"""


# kept in sync with CITE_FORMATS in CITE_JS by hand (one's Python, one's JS) -- the server only needs this
# to pre-render the <select> so it's there on first paint; CITE_JS's citeApply() re-syncs it to the browser's
# remembered choice once it runs.
CITE_FORMATS_PY = [("chicago", "Chicago"), ("mla", "MLA"), ("apa", "APA"), ("bibtex", "BibTeX"), ("ris", "RIS (Zotero, EndNote)")]


def cite_format_select_html():
    """The Citation Format Selector (CFS): pre-rendered server-side (defaulting to Chicago) so it's there
    without JS; CITE_JS takes over from here, matching the one already on every search-result citation."""
    opts = "".join(f'<option value="{v}"{" selected" if v == "chicago" else ""}>{e(label)}</option>' for v, label in CITE_FORMATS_PY)
    return (f'<div class="cite-format"><label class="cf-pill"><span class="cf-text">Citation Format: {e(CITE_FORMATS_PY[0][1].split()[0])}</span>'
            f'<select class="cite-format-select" aria-label="Citation Format">{opts}</select></label></div>')


def build_citation(entry):
    """The 'Cite this session' box: a Chicago-style citation (unchanged wording/behavior) plus a data-cite JSON
    payload so the same CITE_JS that drives a search result's citation format selector (CFS: Chicago/MLA/APA/
    BibTeX/RIS, choice remembered in the browser) can drive this one too, per Colin -- it was missing entirely
    before. No single moment applies to a whole session, so "seconds" is left out of the payload; citeFormats()
    (CITE_JS) knows to drop each format's timestamp phrase when that happens. The plain-text "chicago" value is
    passed through as an override so the default view's wording/tone is exactly what it always was (no author
    named for a multi-presenter session) -- only the other four formats are new."""
    title = e(entry.get("session_title") or "Untitled")
    series = e(series_name(entry))
    date = entry.get("date_recorded")
    when = f"{'published' if date_is_estimate(entry) else 'recorded'} {fmt_date(date)}" if date else ""
    if entry.get("interviewee"):
        head = f"{e(participants_line(entry))}, {series}"
        head += f", {when}." if when else "."
    elif when:
        head = f"{series}, &ldquo;{title},&rdquo; {when}."
    else:
        head = f"{series}, &ldquo;{title}.&rdquo;"
    doi = SITE_CONFIG.get("zenodo_doi") or ""
    doi_html = (f'<a href="https://doi.org/{e(doi)}">https://doi.org/{e(doi)}</a>.' if doi
                else '[DOI pending Zenodo deposit]')   # concept DOI: resolves to the latest archived version
    html = f'{head} <em>{BRAND}</em>. <span class="doi">{doi_html}</span>'
    chicago_plain = re.sub(r"<[^>]+>", "", html).replace("&ldquo;", '"').replace("&rdquo;", '"').replace("&amp;", "&")
    who = participants_line(entry) or series_name(entry)   # no one named speaker for most sessions (several presenters); the series name is a more honest stand-in than "Unidentified speaker"
    data = json.dumps({"speaker": who, "series": series_name(entry), "topic": entry.get("session_title") or "Untitled",
                        "date": date or "", "url": entry["url"], "chicago": chicago_plain}, ensure_ascii=False)
    return html, data


PLAY_SVG = '<svg viewBox="0 0 12 14" aria-hidden="true"><path d="M1 0.5v13l10.5-6.5z"/></svg>'
UP_SVG = '<svg class="i-up" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 10.5V2M2.4 5.4 6 1.8l3.6 3.6" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
PAUSE_SVG = '<svg class="i-pause" viewBox="0 0 12 14" aria-hidden="true"><path d="M2 1.5h2.8v11H2zM7.2 1.5H10v11H7.2z" fill="currentColor"/></svg>'
PILL_SVG = ('<svg viewBox="0 0 12 14" aria-hidden="true"><path d="M1.6 1.6v10.8l9-5.4z" fill="none" '
            'stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>')


def pill_time(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def build_player(entry):
    """The video, inline. Nothing is fetched from YouTube until a visitor presses play or a
    timecode: until then the box shows the recording's promo graphic (the YouTube thumbnail,
    cached by Stage 1), so opening a page tells YouTube nothing about the visitor."""
    video_id = entry["video_id"]
    alt = e(f"Play {label(entry)} — {entry.get('session_title') or 'Untitled'}")
    cite_data = json.dumps({"series": series_name(entry), "topic": entry.get("session_title") or "Untitled",
                            "date": entry.get("date_recorded") or "", "youtube": entry["url"],
                            "participants": participants_line(entry)}, ensure_ascii=False)
    img = (f'<img src="thumbnails/{e(video_id)}.jpg" alt="" loading="lazy">'
           if (THUMBNAILS_SRC_DIR / f"{video_id}.jpg").exists() else "")
    return (f'<div class="player-box" id="player-box" data-video="{e(video_id)}" data-slug="{e(slug(entry))}" data-lead="{PILL_LEAD_IN:g}" data-cite="{e(cite_data)}" data-pagefind-ignore>'
            f'<div class="player-frame" id="player"><button type="button" class="poster" aria-label="{alt}">{img}'
            f'<span class="bigplay">{PLAY_SVG}</span></button></div></div>')


CATEGORY_PLAYER_JS = """<script>
(function () {   // a category page's featured video: click the poster, load the iframe API, play -- none of the
                 // transcript-page's reading/search machinery applies here (no transcript DOM to toggle or
                 // search), so this stays deliberately small; CITE_JS is injected below for the "Cite this
                 // session" box, which the featured section now also carries, per Colin 2026-09-22
  var box = document.getElementById('player-box');
  if (!box) return;
  var vid = box.dataset.video, poster = box.querySelector('.poster'), loading = false;
  var tapMode = /iP(hone|ad|od)/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1) || /Android/i.test(navigator.userAgent) || (window.matchMedia && window.matchMedia('(pointer: coarse)').matches), tapLabel = null;
  poster.addEventListener('click', function () {
    if (loading) return;
    loading = true;
    if (tapMode) { tapLabel = document.createElement('div'); tapLabel.className = 'tap-bar'; tapLabel.setAttribute('aria-hidden', 'true'); tapLabel.textContent = 'Tap play to watch'; box.appendChild(tapLabel);
    }
    window.onYouTubeIframeAPIReady = function () {
      document.getElementById('player').innerHTML = '<div id="yt"></div>';
      new YT.Player('yt', {
        videoId: vid, width: '100%', height: '100%',
        playerVars: tapMode ? { rel: 0, playsinline: 1, modestbranding: 1, cc_load_policy: 0 } : { rel: 0, playsinline: 1, modestbranding: 1, cc_load_policy: 0, autoplay: 1 },   // phones and tablets (iOS and Android) refuse to start this embed from a tap on the poster -- the tap has to land on the YouTube player itself -- so there it loads with sound on and a "tap play" label; desktop keeps autoplay (Colin, 23 September 2026)
        events: { onReady: function (ev) { try { ev.target.unloadModule('captions'); ev.target.unloadModule('cc'); } catch (e) {} },
                  onStateChange: function (ev) { if ((ev.data === 1 || ev.data === 3) && tapLabel) tapLabel.hidden = true; } }
      });
    };
    var s = document.createElement('script');
    s.src = 'https://www.youtube.com/iframe_api';
    document.head.appendChild(s);
  });
})();
(function () {   // "LATEST SALON // TITLE": if the title wraps to its own line (long title, or a narrow/phone screen),
                 // drop the "//", turn the title red, and force it to start that second line cleanly
  var h = document.querySelector('.cat-latest'), eyebrow = h && h.querySelector('.cat-eyebrow'), link = h && h.querySelector('.cat-title-link');
  if (!h || !eyebrow || !link) return;
  function checkWrap() { h.classList.toggle('wrapped', link.offsetTop > eyebrow.offsetTop); }
  checkWrap();
  window.addEventListener('resize', checkWrap);
})();
(function () {   // the header search box matches the sidebar's width -- the sidebar is a fluid grid column (fr-based),
                 // so a fixed CSS width can't track it; measured and kept in sync instead. Every matching input, not
                 // just the first: the sticky mini-header (#stickytitle) carries its own separate copy of the search
                 // box, which was silently staying at the unmatched default width since querySelector only finds one.
  var sidebar = document.querySelector('.cat-list'), inputs = document.querySelectorAll('header.site .hsearch input[type="search"]');
  if (!sidebar || !inputs.length) return;
  function match() {
    var w = window.innerWidth >= 1024 ? sidebar.getBoundingClientRect().width + 'px' : '';
    inputs.forEach(function (input) { if (input.form && input.form.querySelector('.vscope')) return;   // video/category pages: the search+checkbox box keeps the home link/language selector's width instead
    input.style.width = w; });
  }
  match();
  window.addEventListener('resize', match);
})();
document.addEventListener('click', function (ev) {   // the "Cite this session" box's Copy citation button --
                 // CITE_JS (injected above) only renders the citation text into data-citation, it doesn't listen
                 // for the click itself (that lives in PLAYER_JS, paired with reading-mode machinery this page
                 // doesn't have), so this page needs its own copy of the same small handler, per Colin 2026-09-22
  var b = ev.target.closest && ev.target.closest('.copy-cite');
  if (b && navigator.clipboard) {
    ev.preventDefault();
    navigator.clipboard.writeText(b.dataset.citation).then(function () {
      var o = b.textContent; b.textContent = 'Copied'; setTimeout(function () { b.textContent = o; }, 1500);
    });
  }
});
</script>"""


ARTISTS_PAGE_JS = """<script>
(function () {   // filter the directory as you type (the same behavior as the home page's in-place Artists group);
                 // the A-Z jump bar stays up throughout -- someone filtering might still want to jump a letter (Colin, 2026-09-22)
  var box = document.getElementById('artist-filter');
  if (!box) return;
  function filterArtists() {
    var q = box.value.trim().toLowerCase();
    document.querySelectorAll('#artist-list li').forEach(function (li) { li.hidden = !!q && li.dataset.name.indexOf(q) < 0; });
  }
  box.addEventListener('input', filterArtists);
  filterArtists();
})();
(function () {   // once the page header has scrolled away, a slim sticky bar with the site title/search keeps the
                 // way home in reach -- same pattern as the recording pages (see PLAYER_JS's titleBar()), just not
                 // shared code since this page has no player/reading-mode machinery to hang it off of. --title-h is
                 // read by .artist-sticky-tools below to sit right under whichever header is currently showing.
  var bar = document.getElementById('stickytitle'), pageHeader = document.querySelector('header.site');
  function titleBar() {
    if (!bar || !pageHeader) return;
    var on = pageHeader.getBoundingClientRect().bottom < 0;
    if (on !== bar.classList.contains('on')) {
      bar.classList.toggle('on', on);
      document.documentElement.style.setProperty('--title-h', on ? bar.offsetHeight + 'px' : '0px');
    }
  }
  titleBar(); window.addEventListener('scroll', titleBar, { passive: true }); window.addEventListener('resize', titleBar);
})();
(function () {   // the sticky search/azbar bar's own height isn't knowable in plain CSS -- measured here and
                 // exposed as --tools-h so #artist-list li[id]'s scroll-margin-top can clear it when jumping via the A-Z bar
  var tools = document.querySelector('.artist-sticky-tools');
  if (!tools) return;
  function sizeTools() { document.documentElement.style.setProperty('--tools-h', tools.offsetHeight + 'px'); }
  sizeTools(); window.addEventListener('resize', sizeTools);
})();
</script>"""


CITE_JS = """// ---- citation formats: Chicago (the default), MLA, APA, BibTeX, RIS. The choice is remembered in the browser. ----
var CITE_FORMATS = [["chicago", "Chicago"], ["mla", "MLA"], ["apa", "APA"], ["bibtex", "BibTeX"], ["ris", "RIS (Zotero, EndNote)"]];
var CITE_MONTHS_LONG = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
var CITE_MONTHS_MLA = ["", "Jan.", "Feb.", "Mar.", "Apr.", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec."];
var CITE_NL = String.fromCharCode(10), CITE_BS = String.fromCharCode(92);
var citeMem = null;     // kept in the page too, so the choice holds all visit long even where the browser refuses storage
function citeStored() { if (citeMem) return citeMem; try { var v = localStorage.getItem("tvaCiteFormat"); if (v) return v; } catch (e) {} return "chicago"; }
function citeStore(v) { citeMem = v; try { localStorage.setItem("tvaCiteFormat", v); } catch (e) {} }
function citeEsc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }
function citeHms(sec) { sec = Math.floor(sec || 0); var t = function (n) { return String(n).padStart(2, "0"); }; return t(Math.floor(sec / 3600)) + ":" + t(Math.floor(sec % 3600 / 60)) + ":" + t(sec % 60); }
function citeYMD(iso) { var p = (iso || "").split("-").map(Number); return { y: p[0] || 0, m: p[1] || 0, d: p[2] || 0 }; }
function citeDateLong(p) { if (!p.y) return ""; if (!p.m) return String(p.y); return CITE_MONTHS_LONG[p.m] + (p.d ? " " + p.d + ", " : " ") + p.y; }
function citeDateMla(p) { if (!p.y) return ""; if (!p.m) return String(p.y); return (p.d ? p.d + " " : "") + CITE_MONTHS_MLA[p.m] + " " + p.y; }
function citeToday() { var d = new Date(); return d.getDate() + " " + CITE_MONTHS_MLA[d.getMonth() + 1] + " " + d.getFullYear(); }
function citeIsPerson(n) { return n && !/^Unidentified/i.test(n) && !/\d/.test(n) && n.indexOf(",") < 0 && n.indexOf(" and ") < 0 && n.indexOf("&") < 0; }   /* a series name ("Techspressionist Salon 110", the CFS's fallback "author" for a whole-session citation with no single named speaker) always has a digit; a real person's name never does */
function citeLegalName(n) { return String(n).replace(/ +aka .*$/i, "").trim(); }   /* "Paul D. Miller aka DJ Spooky that Subliminal Kid" -> "Paul D. Miller": the name-splitting formats (APA, BibTeX, RIS) would otherwise take "Kid" as the surname and every other word as an initial */
function citeApaName(n) {
  n = citeLegalName(n);
  var t = n.trim().split(/ +/);
  if (!citeIsPerson(n) || t.length < 2) return n.trim();
  return t[t.length - 1] + ", " + t.slice(0, -1).map(function (x) { return x.charAt(0).toUpperCase() + "."; }).join(" ");
}
function citeBibEsc(s) { return String(s).replace(/&/g, CITE_BS + "&").replace(/%/g, CITE_BS + "%"); }
function citeFormats(i) {
  // i.seconds is omitted for a whole-session citation (the "Cite this session" box, per Colin -- no one
  // moment to point at): every format below drops its timestamp phrase gracefully instead of showing 00:00:00
  var title = (i.series || "Techspressionism") + ": " + (i.topic || "Untitled");
  var pub = "Techspressionism Video Archive", p = citeYMD(i.date), ts = i.seconds != null ? citeHms(i.seconds) : "", url = i.url || "", who = i.speaker || "Unidentified speaker";
  var mla = who + '. "' + title + '." ' + pub + ", " + (p.y ? citeDateMla(p) + ", " : "") + (ts ? ts + ", " : "") + url + ". Accessed " + citeToday() + ".";
  var apa = citeApaName(who) + " " + (p.y ? "(" + citeDateLong(p).replace(/^([A-Za-z]+) ([0-9]+), ([0-9]+)$/, "$3, $1 $2").replace(/^([A-Za-z]+) ([0-9]+)$/, "$2, $1") + ")" : "(n.d.)") +
    ". " + title + (ts ? " [Video transcript excerpt, " + ts + "]" : " [Video]") + ". " + pub + ". " + url;
  var whoL = citeLegalName(who), last = (whoL.split(/ +/).pop() || "tva").toLowerCase().replace(/[^a-z]/g, "") || "tva";
  var bib = ["@misc{" + last + (p.y || "nd") + (ts ? "t" + Math.floor(i.seconds || 0) : "") + ",",
    "  author = {" + citeBibEsc(whoL) + "},", "  title = {" + citeBibEsc(title) + "},",
    "  howpublished = {" + pub + ", streaming video},"].concat(p.y ? ["  year = {" + p.y + "},"] : [], p.m ? ["  month = {" + CITE_MONTHS_LONG[p.m].slice(0, 3).toLowerCase() + "},"] : [],
    (ts ? ["  note = {Transcript passage at " + ts + (p.y ? "; recorded " + citeDateLong(p) : "") + "},"] : []),
    ["  url = {" + url + "}", "}"]).join(CITE_NL);
  var ris = ["TY  - VIDEO", "AU  - " + (citeIsPerson(whoL) ? (whoL.split(/ +/).length > 1 ? whoL.split(/ +/).pop() + ", " + whoL.split(/ +/).slice(0, -1).join(" ") : whoL) : whoL),
    "TI  - " + title, "T2  - " + pub].concat(p.y ? ["PY  - " + p.y, "DA  - " + p.y + "/" + (p.m ? String(p.m).padStart(2, "0") : "") + "/" + (p.d ? String(p.d).padStart(2, "0") : "") + "/"] : [],
    (ts ? ["N1  - Transcript passage at " + ts] : []),
    ["UR  - " + url, "ER  - "]).join(CITE_NL);
  return { chicago: i.chicago || who + ', "' + title + '," ' + pub + ", " + (p.y ? citeDateLong(p) : "n.d.") + (ts ? ", streaming video, " + ts : "") + ", " + url + ".", mla: mla, apa: apa, bibtex: bib, ris: ris };
}
function citeFormatSelect(current) {
  return '<div class="cite-format"><label class="cf-pill"><span class="cf-text">Citation Format: ' + citeFormatName(current) + '</span><select class="cite-format-select" aria-label="Citation Format">' +
    CITE_FORMATS.map(function (f) { return '<option value="' + f[0] + '"' + (f[0] === current ? " selected" : "") + ">" + f[1] + "</option>"; }).join("") + "</select></label></div>";
}
// the visible text of the format pill: "Citation Format: MLA" (the select itself is invisible on top of it, so a tap opens the native picker) -- short name only, "RIS (Zotero, EndNote)" shows as "RIS"
function citeFormatName(v) { for (var i = 0; i < CITE_FORMATS.length; i++) if (CITE_FORMATS[i][0] === v) return CITE_FORMATS[i][1].split(" ")[0]; return v; }
// a web address inside a citation becomes a link (Copy Citation still copies plain text)
function citeLinkify(escaped) { return escaped.replace(/(https?:[/][/][^ ,<]+?)(?=[.]?(?:[ ,]|$))/g, '<a href="$1" target="_blank" rel="noopener">$1</a>'); }
function citeRender(info, fmt) {
  var text = citeFormats(info)[fmt] || citeFormats(info).chicago, code = fmt === "bibtex" || fmt === "ris";
  return { text: text, html: code ? citeEsc(text) : citeLinkify(citeEsc(text)), code: code };
}
function citeApply(block) {
  var info; try { info = JSON.parse(block.getAttribute("data-cite")); } catch (e) { return; }
  var fmt = citeStored(), r = citeRender(info, fmt), ct = block.querySelector(".cite-text"), b = block.querySelector(".copy-cite"), s = block.querySelector(".cite-format-select");
  if (ct) { ct.innerHTML = r.html; ct.classList.toggle("cite-code", r.code); }
  if (b) b.setAttribute("data-citation", r.text);
  if (s) { s.value = fmt; var t = s.parentNode && s.parentNode.querySelector(".cf-text"); if (t) t.textContent = "Citation Format: " + citeFormatName(fmt); }
}
// a "Cite this session" box already in the page at load (the recording page's own, or a category page's
// featured one) needs this run once up front -- otherwise its Copy citation button's data-citation is never
// set until the format dropdown is touched at least once. A search result's own citation card isn't caught
// here (it doesn't exist yet at this point) but doesn't need to be: it calls citeApply(card) itself when built.
[].slice.call(document.querySelectorAll("[data-cite]")).forEach(citeApply);
document.addEventListener("change", function (ev) {
  var s = ev.target.closest && ev.target.closest(".cite-format-select");
  if (!s) return;
  citeStore(s.value);
  [].slice.call(document.querySelectorAll("[data-cite]")).forEach(citeApply);
  // a longer format (BibTeX, RIS) grows the citation text and pushes everything below it further down the
  // page without the viewport following -- keep the dropdown the person just used in view instead of letting
  // it (and everything after it) slide below the fold. "nearest" is a no-op if it's already visible.
  s.scrollIntoView({ block: "nearest", behavior: "smooth" });
});
"""


PLAYER_JS = """<script>
(function () {
  (function () {      // the summary: on a phone four lines and "Read more"
    var syn = document.querySelector('.synopsis');
    if (!syn || window.innerWidth >= 1024) return;
    var txt = syn.querySelector('.syn-text'), more = syn.querySelector('.syn-more');
    syn.classList.add('clamped');
    if (txt.scrollHeight > txt.clientHeight + 2) {
      more.hidden = false;
      more.addEventListener('click', function () { syn.classList.toggle('clamped'); more.textContent = syn.classList.contains('clamped') ? 'Read more' : 'Show less'; });
    } else syn.classList.remove('clamped');
  })();
  var autoplayOnLoad = false;      // set when the visitor pressed Watch with transcript: the player, once loaded, starts by itself
  var layout = document.querySelector('.layout'), btn = document.getElementById('read-btn');
  var qs = new URLSearchParams(location.search);       // a link from a search result carries: play=1, at (seconds), to, hl (search words), cite
  var cited = qs.get('play') === '1' && qs.get('at') !== null;
  var citeAt = cited ? parseFloat(qs.get('at')) : 0, stopAt = qs.get('to') ? parseFloat(qs.get('to')) : null;
  var hitWords = (qs.get('hl') || '').split(',').filter(Boolean), citeText = qs.get('cite') || '';
  var citedMode = false, continueBtn = null;
  if (cited) layout.classList.add('from-search');      // arrived from a search result: no Read/Hide transcript button
  // Desktop arrivals (a search result, a summary timestamp, an artist page's WATCH): the start of the turn goes to the
  // vertical middle of the visible area under the sticky title bar, instead of the very top edge where that bar covers it
  // (Colin, 23 September 2026). The bar only switches on once the page has scrolled, so its height isn't known until
  // after the first move -- hence the second placement. Touch layouts (stacked, video pinned on top) keep their own
  // scroll-margin behaviour.
  function centerTurn(el, smooth) {
    if (!el) return;
    var turn = (el.closest && el.closest('.para')) || el;
    if (window.innerWidth < 1024) {      // phones/tablets: the middle of the space BELOW the pinned video, not of the whole screen (that put the turn behind the video; Colin 2026-12-14)
      var narrowPlace = function (behavior) {
        var th = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--title-h')) || 0, ph = box ? box.offsetHeight : 0;
        var vh = (window.visualViewport && window.visualViewport.height) || window.innerHeight, mid = (th + ph + vh) / 2;
        window.scrollTo({ top: Math.max(0, turn.getBoundingClientRect().top + window.pageYOffset - mid + 20), behavior: behavior });
      };
      narrowPlace(smooth ? 'smooth' : 'auto');
      setTimeout(function () { narrowPlace('auto'); }, smooth ? 700 : 150);      // the video pins and the tap-to-play bar changes height after the first move
      setTimeout(function () { if (Date.now() - lastUser > 1500) narrowPlace('auto'); }, 1500);
      return;
    }
    function place(behavior) {
      var pn = txPane();
      if (pn) { var b = txBand(); pn.scrollTo({ top: Math.max(0, pn.scrollTop + turn.getBoundingClientRect().top - (b.top + b.bottom) / 2), behavior: behavior }); return; }
      var h = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--title-h')) || 0;
      window.scrollTo({ top: Math.max(0, turn.getBoundingClientRect().top + window.pageYOffset - (h + (window.innerHeight - h) / 2)), behavior: behavior });
    }
    place(smooth ? 'smooth' : 'auto');
    setTimeout(function () { place('auto'); }, smooth ? 700 : 150);
  }
  // A link that points at a moment (?watch=1&at=, a shared #t... address): put the sentence being spoken at that moment in the middle of the
  // screen, and keep it there while the page settles -- web fonts and the video player change the height of everything above the transcript
  // after the first placement, and a video the browser will not start by itself has no playback to bring the text back. Stops at the first
  // scroll, wheel or key press by the reader, and after a few seconds. Desktop only; narrower screens use centerTurn.
  function settleOn(i, t) {
    if (!paras[i]) return;
    if (window.innerWidth < 1024) { centerTurn(paras[i], false); return; }
    var t0 = Date.now(), done = false;
    function place() {
      if (done || lastUser || Date.now() - t0 > 6000) { done = true; return; }
      var now = t, k = i;
      if (ready && player && player.getPlayerState && player.getPlayerState() === 1) { now = player.getCurrentTime(); for (var q = 0; q < starts.length; q++) if (starts[q] <= now + 0.5) k = q; }      // playing: follow the video, not the moment first asked for
      var y = typeof spokenY === 'function' ? spokenY(k, now) : null;
      if (y === null) { centerTurn(paras[k], false); return; }
      var b = txBand(), d = y - (b.top + b.bottom) / 2;
      if (Math.abs(d) > 40) txScrollBy(d);
    }
    place();
    [150, 500, 1200, 2500, 4500].forEach(function (ms) { setTimeout(place, ms); });
    window.addEventListener('load', function () { setTimeout(place, 100); });
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { setTimeout(place, 50); });
  }
  // Desktop (1024px+): with the transcript open the video is pinned beside it (CSS .layout.reading .player-box), so it stays in sight
  // while the transcript plays. With the transcript closed it scrolls with the page, so a watch control that starts playback there
  // first scrolls it back into view. revealVideo() is that step; it returns true on desktop. (Colin 2026-10-06, pinned again 2026-10-21)
  var followPause = false;
  function desktopLayout() { return window.innerWidth >= 1024; }
  // Desktop with the transcript open: the transcript column is its own scrolling pane (CSS .layout.reading .right), so following
  // the spoken words scrolls only that pane and the page beside the pinned video stays still (Colin 2026-11-22). txPane() is that
  // pane when it is in use, else null (the window scrolls, as before); txBand() is the part of the screen the transcript shows in.
  var rightCol = document.querySelector('.layout > .right');
  function txPane() { return (rightCol && desktopLayout() && layout.classList.contains('reading') && rightCol.scrollHeight > rightCol.clientHeight + 1) ? rightCol : null; }
  function txBand() {
    var barH = (bar && bar.classList.contains('on')) ? bar.offsetHeight : 0, pn = txPane();
    if (!pn) return { top: barH, bottom: window.innerHeight };
    var r = pn.getBoundingClientRect();
    return { top: Math.max(r.top, barH), bottom: Math.min(r.bottom, window.innerHeight) };
  }
  function txScrollBy(d) { var pn = txPane(); if (pn) pn.scrollBy(0, d); else window.scrollBy(0, d); }
  function revealVideo() {
    var vb = document.getElementById('player-box');
    if (!vb || !desktopLayout()) return false;
    if (layout.classList.contains('reading')) return true;
    var h = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--title-h')) || 0, r = vb.getBoundingClientRect();
    if (r.top >= h && r.bottom <= window.innerHeight) return true;
    window.scrollTo({ top: Math.max(0, r.top + window.pageYOffset - h - 16), behavior: 'smooth' });
    return true;
  }
  function reading(on, scroll) {
    layout.classList.toggle('reading', on);
    btn.setAttribute('aria-expanded', String(on));
    btn.textContent = on ? 'Hide transcript' : 'Read transcript';
    var tg = document.getElementById('transcript-toggle'); if (tg) tg.setAttribute('aria-expanded', String(on));
    if (on && scroll) { holdUntil = Date.now() + 1800; document.getElementById('transcript').scrollIntoView({ behavior: 'smooth', block: 'start' }); }   // no following while that scroll runs
  }
  var pbox = document.getElementById('player-box');
  var hint = null;      // a line under the video, for phones that will not start a video by themselves
  if (pbox) { hint = document.createElement('div'); hint.className = 'tap-hint'; hint.hidden = true; pbox.appendChild(hint); }
  function showHint(msg) { if (hint) { hint.textContent = msg; hint.hidden = false; } }
  function sizePlayer() { if (pbox) document.documentElement.style.setProperty('--player-h', pbox.offsetHeight + 'px'); }
  sizePlayer(); window.addEventListener('resize', sizePlayer);
  var bar = document.getElementById('stickytitle'), pageHeader = document.querySelector('header.site');
  function titleBar() {     // once the page header has scrolled away, a slim bar with the site title keeps the way home in reach
    if (!bar || !pageHeader) return;
    if (window.matchMedia && window.matchMedia('(max-width: 44.99rem)').matches) return;      // phone: the red strip above the pinned video opens the header instead (PIN_BAR_JS)
    var on = pageHeader.getBoundingClientRect().bottom < 0;
    if (on !== bar.classList.contains('on')) {
      bar.classList.toggle('on', on);
      document.documentElement.style.setProperty('--title-h', on ? bar.offsetHeight + 'px' : '0px');
    }
  }
  titleBar(); window.addEventListener('scroll', titleBar, { passive: true }); window.addEventListener('resize', titleBar);
  if (window.ResizeObserver && pbox) new ResizeObserver(sizePlayer).observe(pbox);
  var printBtn = document.getElementById('print-btn');   // @media print forces the transcript visible regardless of on-screen state, so this can just open the print dialog directly
  if (printBtn) printBtn.addEventListener('click', function () { window.print(); });
  if (btn) {
    var TOUCH_STACKED = !!(window.matchMedia && window.matchMedia('(pointer: coarse) and (max-width: 63.99rem)').matches);   // phone or tablet in the stacked (single-column) layout
    var tgl = document.getElementById('transcript-toggle'), transcriptEl = document.getElementById('transcript'), actionsEl = document.getElementById('read-actions');
    if (TOUCH_STACKED) {
      // the READ TRANSCRIPT bar sits directly under the Watch with transcript button, and the transcript opens right under the bar
      // (Colin 2026-09-23); the footer goes to the very end of the page
      if (tgl && transcriptEl && actionsEl && actionsEl.parentNode) { actionsEl.parentNode.insertBefore(tgl, actionsEl.nextSibling); actionsEl.parentNode.insertBefore(transcriptEl, tgl.nextSibling); }
      var foot = document.querySelector('.side .sitefoot'); if (foot && layout.parentNode) layout.parentNode.appendChild(foot);
    }
    function barBelowVideo() {      // scroll so the READ TRANSCRIPT bar sits just under the pinned video (and title bar), the transcript text starting right below it
      if (!tgl) return;
      function place(behavior) {
        var cs = getComputedStyle(document.documentElement), h = parseFloat(cs.getPropertyValue('--title-h')) || 0, ph = parseFloat(cs.getPropertyValue('--player-h')) || 0;
        window.scrollTo({ top: Math.max(0, tgl.getBoundingClientRect().top + window.pageYOffset - (h + ph + 8)), behavior: behavior });
      }
      place('smooth'); setTimeout(function () { place('auto'); }, 700);      // the sticky title bar only switches on once the page has scrolled, so its height isn't known until after the first move
    }
    function openTranscript() { if (TOUCH_STACKED) { reading(true, false); barBelowVideo(); } else reading(true, true); }
    if (tgl) tgl.addEventListener('click', function () { var open = layout.classList.contains('reading'); if (open) reading(false, false); else openTranscript(); });
    if (/[?&]read=1(&|$)/.test(location.search)) setTimeout(openTranscript, 0);      // from a category page's READ TRANSCRIPT bar
    btn.addEventListener('click', function () { reading(true, true); if (typeof preload === 'function') preload(); });
    var wbtn = document.getElementById('watch-btn');
    if (wbtn) wbtn.addEventListener('click', function () {     // open the transcript AND start the video: the transcript then scrolls along with it
      if (desktopLayout()) { reading(true, false); revealVideo(); } else openTranscript();
      if (typeof ensureFreshPlayer === 'function') ensureFreshPlayer();
    });
    var autoplay = /[?&]play=1(&|$)/.test(location.search);
    // A "watch" link with a #t... address: the browser would jump to that address by itself once the page has loaded and land the passage at the
    // very top edge, so the address is set aside for now (the page places the passage mid-screen itself) and put back a little later.
    var hashId = location.hash.slice(1), origHref = location.href;
    if (autoplay && hashId && desktopLayout()) {
      try { history.replaceState(null, '', location.pathname + location.search); } catch (e) {}
      window.addEventListener('load', function () { setTimeout(function () { try { history.replaceState(null, '', origHref); } catch (e) {} }, 1500); });
    }
    if (/[?&]watch=1(&|$)/.test(location.search)) setTimeout(function () {    // arrived from a category page's "Watch with transcript" (no at=) or an artist page's WATCH (at= their words): same as pressing it here (deferred so the player code below has finished setting up)
      var wa = qs.get('at'), wat = wa !== null ? parseFloat(wa) : NaN;
      reading(true, false);
      if (!isNaN(wat)) {
        var wi = 0;
        for (var wk = 0; wk < starts.length; wk++) if (starts[wk] <= wat + 0.99) wi = wk;      // the address carries the whole second of the turn's start (164 for a turn that starts at 164.6)
        forced = wi; mark(wi); holdUntil = Date.now() + 2200;
        settleOn(wi, wat);
        ensureFreshPlayer(Math.max(0, wat - lead));
      } else { revealVideo(); ensureFreshPlayer(); if (TOUCH_STACKED) barBelowVideo(); }
    }, 0);
    function fromHash() {                    // a search result or shared link points at a moment: open the transcript there
      var id = hashId || location.hash.slice(1), el = id && document.getElementById(id);
      hashId = '';
      if (el && document.getElementById('transcript').contains(el)) {
        reading(true, false);
        var hp = el.closest('.para') || el, ha = parseFloat(qs.get('at')), auto = autoplay, isCited = cited;
        autoplay = false;
        setTimeout(function () {      // (after the player code further down has set up its turn list)
          var hi = -1, k;
          if (!isNaN(ha)) for (k = 0; k < starts.length; k++) if (starts[k] <= ha + 0.99) hi = k;      // the address carries the whole second of the turn's start
          if (hi < 0) hi = paras.indexOf(hp);
          if (hi < 0) for (k = 0; k < paras.length; k++) if (el.compareDocumentPosition(paras[k]) & Node.DOCUMENT_POSITION_FOLLOWING) { hi = k; break; }      // the address is on a heading above its turn
          if (hi >= 0) settleOn(hi, isNaN(ha) ? starts[hi] : ha); else centerTurn(el, false);      // the passage goes to the middle of the screen; on desktop the video is pinned beside it
          if (!auto) return;
          if (hi >= 0) { forced = hi; mark(hi); holdUntil = Date.now() + 2200; }      // a "watch" link: the passage is marked at once, even where the browser will not start the video by itself
          if (isCited) setTimeout(startCited, 300);      // "watch" from a search result, if the browser allows the video to start
          else {
            var pill = hi >= 0 && paras[hi].querySelector('a.pill');
            if (pill) setTimeout(function () { pill.click(); }, 300);
          }
        }, 0);
      }
    }
    fromHash();
    window.addEventListener('hashchange', fromHash);
    var cur = document.querySelector('.watch-next li.cur'), list = cur && cur.parentElement;
    if (list && list.clientHeight) list.scrollTop = cur.offsetTop - list.clientHeight / 2;
  }
  function highlightHits(para) {           // only the search words are marked, not the whole paragraph
    if (!hitWords.length) return;
    var BS = String.fromCharCode(92), LN = BS + 'p{L}' + BS + 'p{N}', SPECIAL = '.*+?^${}()|[]' + BS;
    var alt = hitWords.map(function (h) { return h.split('').map(function (ch) { return SPECIAL.indexOf(ch) >= 0 ? BS + ch : ch; }).join(''); }).join('|');
    var re = new RegExp('(?<![' + LN + '])(' + alt + ')(?![' + LN + '])', 'giu');
    var tx = para.querySelector('.tx'), walker = document.createTreeWalker(tx, NodeFilter.SHOW_TEXT), nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(function (n) {
      var s = n.nodeValue, last = 0, m, frag = document.createDocumentFragment(), any = false;
      re.lastIndex = 0;
      while ((m = re.exec(s))) {
        any = true;
        frag.appendChild(document.createTextNode(s.slice(last, m.index)));
        var mk = document.createElement('mark'); mk.className = 'hit'; mk.textContent = m[0]; frag.appendChild(mk);
        last = m.index + m[0].length;
      }
      if (any) { frag.appendChild(document.createTextNode(s.slice(last))); n.parentNode.replaceChild(frag, n); }
    });
  }
  function startCited() {
    var seek = Math.max(0, citeAt - lead);
    var i0 = 0;
    for (var i = 0; i < starts.length; i++) if (starts[i] <= citeAt + 0.01) i0 = i;
    var i1 = i0;
    while (i1 + 1 < starts.length && (stopAt === null || starts[i1 + 1] < stopAt)) i1++;
    for (var k = i0; k <= i1; k++) highlightHits(paras[k]);
    if (citeText) {                        // the citation sits right under the cited text, to copy once the clip has been watched
      var card = document.createElement('div');
      card.className = 'cite-card';
      var pdata = {};
      try { pdata = JSON.parse(pbox.getAttribute('data-cite') || '{}'); } catch (e) { pdata = {}; }
      var cinfo = { speaker: citeText.split(', "')[0], series: pdata.series, topic: pdata.topic, date: pdata.date, seconds: citeAt,
                    url: (pdata.youtube || '') + '&t=' + Math.floor(citeAt) + 's', chicago: citeText };
      card.setAttribute('data-cite', JSON.stringify(cinfo));
      card.innerHTML = '<strong class="cite-head">Citation information:</strong> <span class="cite-text" translate="no"></span>'
        + '<div class="cite-actions"><button type="button" class="copy-cite">Copy Citation</button>'
        + '<button type="button" class="continue-btn" hidden>Continue watching &#9654;</button>' + citeFormatSelect(citeStored()) + '</div>';
      citeApply(card);
      continueBtn = card.querySelector('.continue-btn');
      paras[i1].parentNode.insertBefore(card, paras[i1].nextSibling);
    }
    citedMode = true;
    ensureFreshPlayer(seek);
  }
  document.addEventListener('click', function (ev) {
    var c = ev.target.closest && ev.target.closest('.continue-btn');
    if (c) { stopAt = null; c.hidden = true; if (c.closest('.para-cite')) closeParaCite(); revealVideo(); if (player) tryPlay(); return; }
    var b = ev.target.closest && ev.target.closest('.copy-cite');
    if (b && navigator.clipboard) {
      ev.preventDefault();
      navigator.clipboard.writeText(b.dataset.citation).then(function () {
        var o = b.textContent; b.textContent = 'Copied'; setTimeout(function () { b.textContent = o; }, 1500);
      });
    }
  });
  var box = document.getElementById('player-box');
  if (!box) return;
  // a moment named in the summary: open the transcript there and play from it
  var vid = box.dataset.video, lead = parseFloat(box.dataset.lead) || 0;
  var paras = [].slice.call(document.querySelectorAll('.para[data-t]'));
  var starts = paras.map(function (p) { return parseFloat(p.dataset.t); });
  var player = null, ready = false, failed = false, queue = [], forced = null, active = -1, lastUser = 0, pendingSeek = null;
  // YouTube's own captions are switched off here: the transcript beside the video is the text, and two sets of words are confusing
  function captionsOff() { try { player.unloadModule('captions'); player.unloadModule('cc'); } catch (e) {} }
  function setPlaying(on) { layout.classList.toggle('is-playing', on); }   // playing (or buffering): the turn buttons are gray PAUSE buttons
  function whenReady(fn) { if (ready) fn(false); else { queue.push(function () { fn(true); }); load(); } }   // fn(deferred) -- deferred
    // is true when the player wasn't ready in time and this call is running later, from the onReady queue, outside the
    // tap that asked for it; tryPlay() uses that to skip straight to a muted start instead of trying (and failing) an
    // unmuted one first, per Colin 2026-09-23 ("Watch with transcript ... does not autoplay ... recurring bug")
  var loading = false;
  // Starting the video: a computer allows this straight after a click. A phone only starts a video inside a tap
  // itself, so (1) on a touch screen the player is made ready at the first touch or scroll, long before a watch
  // button is pressed, so the video starts inside that tap; (2) if the phone still refuses -- e.g. arriving here
  // from a search result, where the tap that got us here was on the SEARCH page, not this one, so this page never
  // gets its own "inside a tap" moment at all -- the video is started muted instead (phones allow that) and a line
  // says how to turn the sound on; (3) if even that is refused, a line asks for a tap on the video's own play button.
  function tryPlay(deferred) {
    // (Colin 2026-09-23: "never mute the video" -- the video is only ever started with its sound on. If the browser refuses
    // that, a line asks for a tap on the video's own play button instead.)
    player.playVideo();
    setTimeout(function () {
      var s1 = player.getPlayerState();
      if (s1 === 1 || s1 === 3) return;
      showHint('Tap the \u25B6 on the video to start it. The transcript then scrolls along.');
    }, 1200);
  }
  if (('ontouchstart' in window) || navigator.maxTouchPoints > 0) {
    ['touchstart', 'scroll'].forEach(function (n) { window.addEventListener(n, function () { preload(); }, { passive: true, once: true }); });
  }
  function preload() { if (box && !player) load(); }   // opening the transcript is the sign of intent: have the player ready before the first WATCH tap (a phone only starts a video inside the tap)
  // Any tap that means "start (or jump to a moment in) the video" goes through here, not a bare whenReady()+tryPlay().
  // iOS Safari won't reliably honor a postMessage playVideo()/mute()/seekTo() sent to an ALREADY-LOADED, idle iframe
  // as "inside a tap", no matter how synchronously it's called from here -- but it DOES honor autoplay+muted+start
  // baked into a fresh embed's own construction, the same way it honors a native <video autoplay muted playsinline>.
  // So: if the player is sitting idle (the common case -- preload already built one, quietly, on the first touch or
  // scroll, well before any watch tap), it's torn down and rebuilt fresh with the real intent baked in, rather than
  // remote-controlled after the fact. If it's already actively playing, no rebuild is needed -- just seek if asked.
  // Per Colin, 23 September 2026: "on my iphone, none of the watch buttons start the video ... recurring bug."
  // iPhone/iPad: Safari confirmed (Colin's own phone, Low Power Mode off, 23 September 2026) to refuse even a muted,
  // baked-in autoplay from a tap on OUR button -- a tap only counts as a gesture for the YouTube player if it lands on
  // the player itself (it is a separate, cross-origin page). So on iOS nothing here tries to start the video: it is
  // cued at the requested moment, unmuted, with a line saying to tap its own play button. Once the visitor has done
  // that once, Safari lets the page control the same player, so later WATCH/timestamp taps seek and play normally.
  var TAP_MODE = /iP(hone|ad|od)/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1) || /Android/i.test(navigator.userAgent) || (window.matchMedia && window.matchMedia('(pointer: coarse)').matches);   // any phone or tablet, iOS or Android; a desktop or laptop (even a touch one) keeps autoplay
  var tapOverlay = null;
  function fmtTime(t) { t = Math.floor(t); var h = Math.floor(t / 3600), m = Math.floor(t % 3600 / 60), sec = t % 60; return (h ? h + ':' + (m < 10 ? '0' : '') : '') + m + ':' + (sec < 10 ? '0' : '') + sec; }
  function showTapOverlay(seconds) {      // a big "tap play" label over the top of the video; taps pass straight through it to the player itself
    if (!pbox) return;
    if (!tapOverlay) { tapOverlay = document.createElement('div'); tapOverlay.className = 'tap-bar'; tapOverlay.setAttribute('aria-hidden', 'true'); pbox.appendChild(tapOverlay); }
    tapOverlay.textContent = 'Tap the play button to watch with transcript';
    tapOverlay.hidden = false;
  }
  function hideTapOverlay() { if (tapOverlay) tapOverlay.hidden = true; }
  var hasPlayed = false;
  function ensureFreshPlayer(seek) {
    var hasSeek = typeof seek === 'number' && !isNaN(seek);
    if (TAP_MODE) {
      autoplayOnLoad = false;
      pendingSeek = hasSeek ? Math.max(0, Math.floor(seek)) : null;
      if (ready && player && hasPlayed) { hideTapOverlay(); if (hasSeek) player.seekTo(seek, true); player.playVideo(); return; }
      if (ready && player) { try { player.cueVideoById({ videoId: vid, startSeconds: hasSeek ? seek : 0 }); } catch (e) {} }
      else { queue.push(function () { if (hasSeek) { try { player.cueVideoById({ videoId: vid, startSeconds: seek }); } catch (e) {} } }); load(); }
      showTapOverlay(hasSeek ? seek : 0);
      return;
    }
    autoplayOnLoad = true;
    pendingSeek = hasSeek ? Math.max(0, Math.floor(seek)) : null;
    var playing = ready && player && player.getPlayerState && (player.getPlayerState() === 1 || player.getPlayerState() === 3);
    if (playing) {
      if (pendingSeek !== null) player.seekTo(seek, true);
      tryPlay(false);
      return;
    }
    if (player) { try { player.destroy(); } catch (e) {} player = null; ready = false; loading = false; failed = false; }
    whenReady(function (deferred) { tryPlay(deferred); });
  }
  function load() {
    if (player || failed || loading) return;
    loading = true;
    window.onYouTubeIframeAPIReady = function () {
      document.getElementById('player').innerHTML = '<div id="yt"></div>';
      var vars = { rel: 0, playsinline: 1, modestbranding: 1, cc_load_policy: 0, autoplay: autoplayOnLoad ? 1 : 0 };
      if (pendingSeek !== null) vars.start = pendingSeek;
      player = new YT.Player('yt', {
        videoId: vid, width: '100%', height: '100%',
        playerVars: vars,
        events: {
          onReady: function () { ready = true; captionsOff(); queue.splice(0).forEach(function (f) { f(); }); },
          onStateChange: function (ev) { setPlaying(ev.data === 1 || ev.data === 3); if (ev.data === 1 || ev.data === 3) hideTapOverlay(); if (ev.data === 1) { captionsOff(); hasPlayed = true; citedMode = false; } },
          onError: function () { failed = true; queue = []; }
        }
      });
    };
    var s = document.createElement('script');
    s.src = 'https://www.youtube.com/iframe_api';
    s.onerror = function () { failed = true; };
    document.head.appendChild(s);
  }
  // the Cite button on a paragraph: pause the video and show that paragraph's citation right under it
  function closeParaCite() {
    [].slice.call(document.querySelectorAll('.para-cite')).forEach(function (c) { c.parentNode.removeChild(c); });
    [].slice.call(document.querySelectorAll('.cite-btn[aria-expanded="true"]')).forEach(function (b) { b.setAttribute('aria-expanded', 'false'); });
  }
  document.addEventListener('click', function (ev) {
    var cb = ev.target.closest && ev.target.closest('.cite-btn'), x = ev.target.closest && ev.target.closest('.close-cite');
    if (x) { closeParaCite(); return; }
    if (!cb) return;
    var para = cb.closest('.para'), open = cb.getAttribute('aria-expanded') === 'true';
    closeParaCite();
    if (open || !para) return;
    var wasPlaying = !!(ready && player && player.getPlayerState && player.getPlayerState() === 1);
    if (wasPlaying) player.pauseVideo();
    var pdata = {}, seg = para.closest('.seg'), sp = seg && seg.querySelector('.seg-head .speaker'), speaker = sp ? sp.textContent.trim() : '';
    try { pdata = JSON.parse(box.getAttribute('data-cite') || '{}'); } catch (e) { pdata = {}; }
    if (!speaker || ['unattributed', 'transcript', 'discussion', 'announcements'].indexOf(speaker.toLowerCase()) >= 0) speaker = pdata.participants || 'Unidentified speaker';
    var at = parseFloat(para.dataset.t) || 0;
    var info = { speaker: speaker, series: pdata.series, topic: pdata.topic, date: pdata.date, seconds: at, url: (pdata.youtube || '') + '&t=' + Math.floor(at) + 's' };
    var card = document.createElement('div');
    card.className = 'cite-card para-cite';
    card.setAttribute('data-cite', JSON.stringify(info));
    card.innerHTML = '<strong class="cite-head">Citation information:</strong> <span class="cite-text" translate="no"></span>'
      + '<div class="cite-actions"><button type="button" class="copy-cite">Copy Citation</button>'
      + '<button type="button" class="continue-btn"' + (wasPlaying ? '' : ' hidden') + '>Continue watching &#9654;</button>'
      + '<button type="button" class="close-cite">Close</button>' + citeFormatSelect(citeStored()) + '</div>';
    citeApply(card);
    para.parentNode.insertBefore(card, para.nextSibling);
    cb.setAttribute('aria-expanded', 'true');
    if (card.scrollIntoView) card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  });
  box.querySelector('.poster').addEventListener('click', function () {
    ensureFreshPlayer();
    var r = box.getBoundingClientRect();      // a short screen (a phone held sideways): the video may be only partly in view when tapped, so bring all of it up
    if (r.bottom > window.innerHeight || r.top < 0) window.scrollTo({ top: Math.max(0, r.top + window.pageYOffset - (parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--title-h')) || 0)), behavior: 'smooth' });
  });
  document.addEventListener('click', function (ev) {
    var a = ev.target.closest && ev.target.closest('a.pill');
    if (!a || failed || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;   // no player: the link opens YouTube
    ev.preventDefault();
    var hit = a.closest('.para');
    if (layout.classList.contains('is-playing') && hit && hit.classList.contains('active') && a.closest('.para-foot') && ready && player) { player.pauseVideo(); return; }   // the current turn's PAUSE: stop the video so the reader can read
    var para = a.closest('.para'), i = paras.indexOf(para), seek = parseFloat(a.dataset.seek);
    stopAt = null; citedMode = false; if (continueBtn) continueBtn.hidden = true;
    closeParaCite();      // playing on: the open citation card folds away
    forced = i; mark(i);
    if (window.innerWidth < 1024 && para) { holdUntil = Date.now() + 1600; centerTurn(para, true); }      // phones/tablets: the turn moves to the middle below the pinned video at once, before playback starts (on iPhone YouTube's own play button still has to be tapped; Colin 2026-12-14)
    ensureFreshPlayer(seek);
  });
  document.addEventListener('click', function (ev) {         // a moment named in the summary: open the transcript there and play from it
    var a = ev.target.closest && ev.target.closest('a.syn-t');
    if (!a || failed || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;
    ev.preventDefault();
    var at = parseFloat(a.dataset.t), i = 0;
    for (var k = 0; k < starts.length; k++) if (starts[k] <= at + 0.5) i = k;
    stopAt = null; citedMode = false; closeParaCite();
    reading(true, false); holdUntil = Date.now() + 2200;
    forced = i; mark(i);
    centerTurn(paras[i], true);
    ensureFreshPlayer(at);
  });
  window.tvaPlayAt = function (at) {      // "Search only this video" results: play from that moment, the transcript following along
    var i = 0;
    for (var k = 0; k < starts.length; k++) if (starts[k] <= at + 0.5) i = k;
    stopAt = null; citedMode = false; closeParaCite();
    reading(true, false); holdUntil = Date.now() + 2200;
    forced = i; mark(i);
    if (window.matchMedia && window.matchMedia('(max-width: 44.99rem)').matches) {      // phone: scroll on to the turn so the video pins to the top (gray bar above it) with that turn just below it
      var turn = paras[i], place = function (behavior) {
        var cs = getComputedStyle(document.documentElement), th = parseFloat(cs.getPropertyValue('--title-h')) || 0, ph = pbox ? pbox.offsetHeight : 0;
        window.scrollTo({ top: Math.max(0, turn.getBoundingClientRect().top + window.pageYOffset - (th + ph + 16)), behavior: behavior });
      };
      ensureFreshPlayer(at);      // first: the tap-to-play bar under the video is part of the pinned height being cleared
      place('smooth'); setTimeout(function () { place('auto'); }, 700); setTimeout(function () { place('auto'); }, 1500);
      return;
    }
    centerTurn(paras[i], true);
    ensureFreshPlayer(at);
  };
  ['wheel', 'touchmove', 'keydown'].forEach(function (n) { window.addEventListener(n, function () { lastUser = Date.now(); followPause = false; }, { passive: true }); });
  function mark(i, follow) {
    if (citedMode || i === active) return;
    if (active >= 0) paras[active].classList.remove('active');
    active = i;
    if (i < 0) { setSentence(-1); return; }
    paras[i].classList.add('active');
    setSentence(i, starts[i]);
  }
  var HL = !!(window.CSS && CSS.highlights && window.Highlight), hlKey = '';      // only the sentence being spoken is highlighted, not the whole turn
  if (HL) document.documentElement.classList.add('sent-hl');
  if (HL && active >= 0) setSentence(active, starts[active]);
  function textRange(tx, a, b) {
    var w = document.createTreeWalker(tx, NodeFilter.SHOW_TEXT), node, seen = 0, r = document.createRange(), gotStart = false;
    while ((node = w.nextNode())) {
      var len = node.nodeValue.length;
      if (!gotStart && a < seen + len) { r.setStart(node, a - seen); gotStart = true; }
      if (gotStart && b <= seen + len) { r.setEnd(node, b - seen); return r; }
      seen += len;
    }
    return null;
  }
  function setSentence(i, t) {
    if (!HL) return;
    if (i < 0) { CSS.highlights.delete('spoken'); hlKey = ''; return; }
    var m = model(paras[i]);
    if (!m.tx || !m.len) return;
    var a = 0, b = m.len;
    if (m.starts) {
      var j = 0;
      for (var q = 0; q < m.times.length; q++) if (m.times[q] <= t + 0.25) j = q;
      a = m.starts[j]; b = j + 1 < m.starts.length ? m.starts[j + 1] : m.len;
    }
    var text = m.tx.textContent;
    while (b > a && text.charCodeAt(b - 1) <= 32) b--;
    var key = i + ':' + a;
    if (key === hlKey) return;
    var r = textRange(m.tx, a, b);
    if (r) { CSS.highlights.set('spoken', new Highlight(r)); hlKey = key; }
  }
  // while the video plays, the timecode on the current turn's gray PAUSE button counts up with the video; when the transcript moves on to the next
  // turn, that one goes back to its own start time and the next turn's button starts counting from there
  // Follow along: while the video plays, the part being spoken is kept vertically centred in the view. The paragraph carries its sentences'
  // start times (data-st); the spot inside the current sentence is worked out from how far through it the video is, and the page glides
  // so that spot sits in the middle of the space beside/below the video. A reader who scrolls is left alone for a few seconds.
  var models = new WeakMap(), remaining = 0, gliding = false, glideAt = 0, holdUntil = 0;
  var ABBR = { 'mr.': 1, 'mrs.': 1, 'ms.': 1, 'dr.': 1, 'st.': 1, 'vs.': 1, 'etc.': 1, 'e.g.': 1, 'i.e.': 1, 'no.': 1, 'jr.': 1, 'sr.': 1, 'prof.': 1 };
  var CLOSERS = String.fromCharCode(34, 39, 8221, 8217, 41, 93), ENDERS = '.?!' + String.fromCharCode(8230);
  function endsSentence(w) {
    var k = w.length - 1;
    while (k > 0 && CLOSERS.indexOf(w.charAt(k)) >= 0) k--;
    return ENDERS.indexOf(w.charAt(k)) >= 0 && !ABBR[w.toLowerCase()];
  }
  function model(p) {
    var m = models.get(p);
    if (m) return m;
    var tx = p.querySelector('.tx'), text = tx ? tx.textContent : '', times = (p.dataset.st || '').split(',').filter(Boolean).map(Number);
    var starts = [], fresh = true, i = 0, n = text.length;
    while (i < n) {
      while (i < n && (text.charCodeAt(i) <= 32 || text.charCodeAt(i) === 160)) i++;
      if (i >= n) break;
      var a = i;
      while (i < n && text.charCodeAt(i) > 32 && text.charCodeAt(i) !== 160) i++;
      if (fresh) starts.push(a);
      fresh = endsSentence(text.slice(a, i));
    }
    var distinct = times.some(function (x) { return x !== times[0]; });
    m = { tx: tx, len: n, starts: (starts.length === times.length && distinct) ? starts : null, times: times };
    models.set(p, m);
    return m;
  }
  function charRect(tx, offset) {
    var w = document.createTreeWalker(tx, NodeFilter.SHOW_TEXT), node, seen = 0;
    while ((node = w.nextNode())) {
      var len = node.nodeValue.length;
      if (offset < seen + len) {
        var r = document.createRange(), k = offset - seen;
        r.setStart(node, k); r.setEnd(node, Math.min(k + 1, len));
        var rects = r.getClientRects();
        return rects.length ? rects[0] : null;
      }
      seen += len;
    }
    return null;
  }
  function spokenY(i, t) {
    var p = paras[i], m = model(p);
    if (!m.tx || !m.len) return null;
    var a = 0, b = m.len, t0 = starts[i], t1 = i + 1 < starts.length ? starts[i + 1] : t0 + m.len / 13;
    if (m.starts) {
      var j = 0;
      for (var q = 0; q < m.times.length; q++) if (m.times[q] <= t + 0.25) j = q;
      a = m.starts[j]; b = j + 1 < m.starts.length ? m.starts[j + 1] : m.len;
      t0 = m.times[j]; t1 = j + 1 < m.times.length ? m.times[j + 1] : Math.max(t0 + 1, i + 1 < starts.length ? starts[i + 1] : t0 + (b - a) / 13);
    }
    var frac = t1 > t0 ? Math.min(1, Math.max(0, (t - t0) / (t1 - t0))) : 0;
    var rect = charRect(m.tx, Math.min(m.len - 1, Math.floor(a + frac * (b - a))));
    return rect ? rect.top + rect.height / 2 : null;
  }
  function followSpoken(t) {
    if (followPause || Date.now() - lastUser < 3000 || Date.now() < holdUntil) return;
    var y = spokenY(active, t);
    if (y === null) return;
    var narrow = window.innerWidth < 1024, vh = (window.visualViewport && window.visualViewport.height) || window.innerHeight;      // visualViewport: on iPhone Safari the bottom toolbar covers part of innerHeight
    var band = narrow ? { top: Math.max(box.getBoundingClientRect().bottom, btn ? btn.getBoundingClientRect().bottom : 0), bottom: vh } : txBand();
    var top = band.top, center = (band.top + band.bottom) / 2;
    // Phones and tablets (Colin 2026-12-14): the spoken line is kept in the middle of the space below the pinned video at all times, the transcript
    // scrolling to keep it there (only the very start of a recording, where the page cannot scroll up any further, sits higher).
    // Desktop: scrolling starts only once the spoken part has reached the middle: until then it simply moves down the screen by itself (the first turn of a
    // recording starts near the top of the text). If it is out of sight (the reader scrolled away, or the video jumped), it is brought back to the middle.
    if (narrow ? Math.abs(y - center) < 6 : (y <= center && y >= top)) { remaining = 0; return; }
    remaining = y - center;
    if (gliding && Date.now() - glideAt > 1500) gliding = false;      // a glide frame that never came (page was in the background) must not block the next one
    if (!gliding) { gliding = true; glideAt = Date.now(); requestAnimationFrame(glide); }
  }
  function glide() {
    if (Math.abs(remaining) < 1) { remaining = 0; gliding = false; return; }
    glideAt = Date.now();
    var step = remaining * 0.2;
    if (Math.abs(step) < 1) step = remaining;
    txScrollBy(step);
    remaining -= step;
    requestAnimationFrame(glide);
  }
  var ticking = -1;
  function clockText(sec) {
    sec = Math.floor(sec); var h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), sc = sec % 60, two = function (n) { return String(n).padStart(2, '0'); };
    return h ? h + ':' + two(m) + ':' + two(sc) : two(m) + ':' + two(sc);
  }
  function setClock(i, sec) { var pt = paras[i] && paras[i].querySelector('.para-foot a.pill .pt'); if (pt) pt.textContent = clockText(sec); }
  function resetClock() { if (ticking >= 0) { setClock(ticking, starts[ticking]); ticking = -1; } }
  setInterval(function () {
    if (!ready || !player.getCurrentTime) return;
    var t = player.getCurrentTime(), st = player.getPlayerState(), playing = st === 1;
    setPlaying(st === 1 || st === 3);
    if (hint && !hint.hidden && st === 1 && !player.isMuted()) hint.hidden = true;
    if (stopAt !== null && playing && t >= stopAt) {         // the cited text is over: stop, and offer to carry on
      player.pauseVideo(); stopAt = null;
      if (continueBtn) {
        continueBtn.hidden = false;
        var cc = continueBtn.closest('.cite-card');
        if (cc && desktopLayout()) { followPause = true; cc.scrollIntoView({ behavior: 'smooth', block: 'center' }); }      // desktop: the video is not pinned, so bring the citation card and its Continue button into view
      }
      return;
    }
    if ((st === -1 || st === 5) && t < 1 && active >= 0) return;      // the video has not started (a phone that waits for a tap): keep the passage a link marked, instead of going back to the first turn
    if (forced !== null) {
      if (t >= starts[forced] || t < starts[forced] - lead - 2) forced = null; else return;   // hold the clicked paragraph through the lead-in
    }
    var lo = 0, hi = starts.length - 1, idx = -1;
    while (lo <= hi) { var mid = (lo + hi) >> 1; if (starts[mid] <= t + 0.25) { idx = mid; lo = mid + 1; } else hi = mid - 1; }
    if (playing || idx !== active) mark(idx, playing);
    if (playing && !citedMode && active >= 0) setSentence(active, t);
    if ((st === 1 || st === 3) && !citedMode && active >= 0) {
      if (ticking !== active) { resetClock(); ticking = active; }
      setClock(active, Math.max(t, starts[active]));
      if (st === 1) followSpoken(t);
    } else resetClock();
  }, 250);
})();
(function () {   // "Salon 110 // Title": if the title wraps to its own line (long title, or a narrow/phone screen),
                 // drop the "//", turn the title red, and force it to start that second line cleanly (same pattern as category pages)
  var h = document.querySelector('.rec-title'), lbl = h && h.querySelector('.rt-label'), topic = h && h.querySelector('.topic');
  if (!h || !lbl || !topic) return;
  // "wrapped" if the title starts its own line already (the label+// pattern on category pages), OR -- since the
  // label here ("Salon 110") is shorter than "Latest Salon", a few words of the title can still fit on line one
  // and only the rest wraps mid-title -- if the title itself spans more than one line, however it started
  function checkWrap() { h.classList.toggle('wrapped', topic.offsetTop > lbl.offsetTop || topic.getClientRects().length > 1); }
  checkWrap();
  window.addEventListener('resize', checkWrap);
})();
(function () {   // "Recorded June 4, 2026 // moderated by Colin Goldberg -- North Bennington, VT USA": on desktop,
                 // if that's too long for one line, break it after the date rather than wherever it naturally would
                 // (mid-name, mid-location); left alone on mobile, per Colin -- narrow screens already need their
                 // own line for this most of the time anyway, so there's no single "right" break point to pin there
  var mods = document.querySelectorAll('.meta .mod-line');
  if (!mods.length) return;
  function checkWrap() {
    if (window.innerWidth < 1024) { mods.forEach(function (m) { m.classList.remove('wrapped'); }); return; }
    mods.forEach(function (m) { m.classList.toggle('wrapped', m.getClientRects().length > 1); });
  }
  checkWrap();
  window.addEventListener('resize', checkWrap);
})();
(function () {   // the header search box matches the "All Salons" sidebar's width here too, same as category
                 // pages -- .watch-next only exists once JS turns it on, and toggles hidden in reading mode, so a
                 // ResizeObserver (not just a resize listener) catches it appearing/disappearing, not just resizing
  var sidebar = document.querySelector('.watch-next'), inputs = document.querySelectorAll('header.site .hsearch input[type="search"]');
  if (!sidebar || !inputs.length) return;
  function match() {
    var w = window.innerWidth >= 1024 ? sidebar.getBoundingClientRect().width : 0;
    inputs.forEach(function (input) { if (input.form && input.form.querySelector('.vscope')) return;
    input.style.width = w ? w + 'px' : ''; });
  }
  match();
  window.addEventListener('resize', match);
  if (window.ResizeObserver) new ResizeObserver(match).observe(sidebar);
})();
</script>"""


PIN_BAR_JS = """<script>
(function () {   // PHONE ONLY: when the video is pinned to the top, a thin red strip above it (down arrow, centred) slides the site
                 // header down over the page and back up again, so the transcript gets the room by default and the header is
                 // still one tap away (Colin 2026-09-23). --title-h is the height of everything stacked above the video.
  var pbox = document.getElementById('player-box'), drawer = document.getElementById('stickytitle');
  if (!pbox || !drawer || !window.matchMedia) return;
  var mq = window.matchMedia('(max-width: 44.99rem)'), root = document.documentElement, bar = null, open = false, lockUntil = 0;
  function titleH() { return open ? drawer.offsetHeight : (bar ? bar.offsetHeight : 0); }      // header open: the red strip steps aside and the video sits right under the header
  function apply() { root.style.setProperty('--title-h', titleH() + 'px'); }
  function setOpen(v) {
    open = v; drawer.classList.toggle('open', v);
    bar.setAttribute('aria-expanded', v ? 'true' : 'false'); bar.setAttribute('aria-label', v ? 'Hide site header' : 'Show site header');
    apply(); lockUntil = Date.now() + 320;
  }
  function check() {
    if (!bar || Date.now() < lockUntil) return;
    var pinned = pbox.getBoundingClientRect().top <= titleH() + 1;
    pbox.classList.toggle('pinned', pinned);
    if (!pinned && open) setOpen(false);
  }
  function enable() {
    if (bar) return;
    bar = document.createElement('button'); bar.type = 'button'; bar.className = 'pin-bar'; bar.setAttribute('aria-controls', 'stickytitle'); bar.setAttribute('aria-expanded', 'false'); bar.setAttribute('aria-label', 'Show site header');
    bar.innerHTML = '<svg viewBox="0 0 16 10" aria-hidden="true"><path d="M1.5 1.5 8 8l6.5-6.5" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    bar.addEventListener('click', function () { setOpen(!open); });
    pbox.insertBefore(bar, pbox.firstChild);
    root.classList.add('pinbar'); drawer.classList.remove('on'); drawer.classList.add('pin-drawer');
    apply(); check();
  }
  function disable() {
    if (!bar) return;
    bar.remove(); bar = null; open = false;
    root.classList.remove('pinbar'); drawer.classList.remove('open', 'pin-drawer'); pbox.classList.remove('pinned'); root.style.removeProperty('--title-h');
    window.dispatchEvent(new Event('scroll'));      // lets the wider layouts' own header logic re-evaluate
  }
  window.tvaPinReset = function () { if (bar && open) setOpen(false); };      // "in this video" WATCH: header tucks away so the video sits at the very top under the gray bar
  function sync() { if (mq.matches) enable(); else disable(); }
  window.addEventListener('scroll', check, { passive: true });
  function userScroll(ev) { if (open && Date.now() > lockUntil && !drawer.contains(ev.target)) setOpen(false); }   // scrolling the page (finger or wheel, not the app's own follow-along scrolling) tucks the header away again
  document.addEventListener('touchmove', userScroll, { passive: true }); document.addEventListener('wheel', userScroll, { passive: true });
  window.addEventListener('resize', function () { if (bar) { apply(); check(); } });
  if (mq.addEventListener) mq.addEventListener('change', sync); else if (mq.addListener) mq.addListener(sync);
  sync();
})();
</script>"""

PLAYER_JS = PLAYER_JS.replace("<script>" + chr(10) + "(function () {", "<script>" + chr(10) + CITE_JS + chr(10) + "(function () {", 1)
CATEGORY_PLAYER_JS = CATEGORY_PLAYER_JS.replace("<script>" + chr(10) + "(function () {", "<script>" + chr(10) + CITE_JS + chr(10) + "(function () {", 1)   # the featured recording's "Cite this session" box (copy-cite button, citation format selector) now needs CITE_JS too, per Colin 2026-09-22
VSEARCH_JS = r"""<script>
(function () {   // "Search only this video": a checkbox under the header search box. Ticked, a search is answered here -- results listed right
                 // below the pinned video, from this recording's own sentence times (times/<slug>.json) -- instead of going to the archive search.
  var pbox = document.getElementById('player-box');
  if (!pbox || !pbox.dataset.slug) return;
  var slug = pbox.dataset.slug, checks = document.querySelectorAll('.vscope input'), panel = null, data = null, loading = null, timer = null, seq = 0;
  if (!checks.length) return;
  // Most-used search terms, for Colin (2026-09-28): same fire-and-forget logger as the main search page's,
  // duplicated here since this is a separate script -- see its comment there for what it does and doesn't send.
  var logTimer, lastLogged = '';
  function logSearch(raw) {
    if (location.hostname !== 'techspressionism.com') return;
    clearTimeout(logTimer);
    var term = raw.trim();
    if (term.length < 2) return;
    logTimer = setTimeout(function () {
      var key = term.toLowerCase();
      if (key === lastLogged) return;
      lastLogged = key;
      fetch('https://techspressionism.com/stats/log.php', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ term: term, scope: 'video', page: location.pathname }), keepalive: true,
      }).catch(function () {});
    }, 1200);
  }
  var css = document.querySelector('link[rel="stylesheet"][href*="style.css"]'), root = css ? css.href.replace(/style\.css.*$/, '') : location.pathname.replace(/[^\/]*$/, '');
  var BS = String.fromCharCode(92), LN = BS + 'p{L}' + BS + 'p{N}', SPECIAL = '.*+?^${}()|[]' + BS;
  function esc(t) { return t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
  function escRe(t) { var o = ''; for (var i = 0; i < t.length; i++) o += (SPECIAL.indexOf(t.charAt(i)) >= 0 ? BS : '') + t.charAt(i); return o; }
  function clock(sec) { sec = Math.floor(sec); var h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60, two = function (n) { return String(n).padStart(2, '0'); }; return h ? h + ':' + two(m) + ':' + two(s) : two(m) + ':' + two(s); }
  function terms(q) {        // "quoted phrases" stay together, everything else is a whole word
    var out = [], re = /"([^"]+)"|(\S+)/g, m;
    while ((m = re.exec(q))) { var t = (m[1] || m[2]).replace(/^["“”]+|["“”]+$/g, '').trim(); if (t) out.push(t.toLowerCase()); }
    return out;
  }
  function load() {
    if (!loading) loading = fetch(root + 'times/' + slug + '.json').then(function (r) { return r.ok ? r.json() : null; }).then(function (d) { data = d; return d; }).catch(function () { return null; });
    return loading;
  }
  function ensurePanel() {
    if (panel) return panel;
    panel = document.createElement('div'); panel.className = 'vsearch'; panel.id = 'vsearch'; panel.hidden = true; panel.setAttribute('data-pagefind-ignore', '');
    panel.setAttribute('aria-live', 'polite');
    pbox.parentNode.insertBefore(panel, pbox.nextSibling);
    panel.addEventListener('click', function (ev) {
      if (ev.target.closest('.vs-close')) { panel.hidden = true; return; }
      var a = ev.target.closest('a.vs-watch');
      if (a && window.tvaPlayAt && !ev.metaKey && !ev.ctrlKey && !ev.shiftKey && !ev.button) { ev.preventDefault(); panel.hidden = true; if (window.tvaPinReset) window.tvaPinReset(); window.tvaPlayAt(parseFloat(a.dataset.t)); }
    });
    return panel;
  }
  function hrefAt(sec) {
    var w = document.querySelector('a.watch-btn');
    return w ? w.href + (w.href.indexOf('?') >= 0 ? '&' : '?') + 'at=' + Math.floor(sec) : '#';
  }
  function render(q, d, jump) {
    var p = ensurePanel(), ts = terms(q), res = [];
    if (d && ts.length) {
      var regs = ts.map(function (t) { return new RegExp('(?<![' + LN + '])' + escRe(t) + '(?![' + LN + '])', 'giu'); });
      d.s.forEach(function (sn) {
        var text = sn[1].replace(/(^|[\s(])_([^_\s][^_]*?)_(?=[\s.,;:!?)]|$)/g, '$1$2');
        for (var k = 0; k < regs.length; k++) { regs[k].lastIndex = 0; if (!regs[k].test(text)) return; }
        var spans = [];
        regs.forEach(function (re) { re.lastIndex = 0; var m; while ((m = re.exec(text))) { spans.push([m.index, m.index + m[0].length]); if (!m[0].length) re.lastIndex++; } });
        spans.sort(function (a, b) { return a[0] - b[0]; });
        var html = '', pos = 0;
        spans.forEach(function (sp) { if (sp[0] < pos) { if (sp[1] > pos) { html += '<mark>' + esc(text.slice(pos, sp[1])) + '</mark>'; pos = sp[1]; } return; } html += esc(text.slice(pos, sp[0])) + '<mark>' + esc(text.slice(sp[0], sp[1])) + '</mark>'; pos = sp[1]; });
        html += esc(text.slice(pos));
        res.push({ t: sn[0], who: (d.p[sn[2]] || [])[1] || '', html: html });
      });
    }
    var cap = 200, shown = res.slice(0, cap);
    var head = '<div class="vs-head"><strong>' + (res.length ? res.length + (res.length === 1 ? ' match' : ' matches') + ' in this video for “' + esc(q.trim()) + '”' : 'No matches in this video for “' + esc(q.trim()) + '”') + (res.length > cap ? ' (first ' + cap + ' shown)' : '') + '</strong><button type="button" class="vs-close">Close</button></div>';
    p.innerHTML = head + (shown.length ? '<ul class="vs-list">' + shown.map(function (r) {
      return '<li class="vs-item">' + (r.who && !/^(unattributed|transcript|discussion|announcements)$/i.test(r.who) ? '<div class="vs-who">' + esc(r.who) + '</div>' : '') + '<p class="vs-text">' + r.html + '</p>'
        + '<a class="vs-watch" href="' + hrefAt(r.t) + '" data-t="' + r.t + '"><span class="vs-word">WATCH</span><svg viewBox="0 0 10 12" aria-hidden="true"><path d="M1 1l8 5-8 5z" fill="currentColor"/></svg>' + clock(r.t) + '</a></li>';
    }).join('') + '</ul>' : '');
    p.hidden = false;
    document.documentElement.style.setProperty('--player-h', pbox.offsetHeight + 'px');
    if (jump) p.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  function run(q, jump) {
    var n = ++seq;
    if (!terms(q).length) { if (panel) panel.hidden = true; return; }
    load().then(function (d) { if (n === seq) render(q, d, jump); });
  }
  function syncWidth() {      // the red checkbox box is exactly as wide as the language selector above it (Colin 2026-09-23)
    document.querySelectorAll('.hright').forEach(function (h) {
      var sel = h.querySelector('.langswitch select'), v = h.querySelector('.vscope');
      if (sel && v && sel.offsetWidth) v.style.width = sel.offsetWidth + 'px';
    });
  }
  syncWidth(); window.addEventListener('resize', syncWidth); window.addEventListener('load', syncWidth);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(syncWidth);
  if (window.ResizeObserver) document.querySelectorAll('.langswitch select').forEach(function (sel) { new ResizeObserver(syncWidth).observe(sel); });
  function inputOf(box) { var hr = box.closest('.hright'); return hr ? hr.querySelector('.hsearch input[type="search"]') : null; }
  function scoped(form) { var hr = form.closest('.hright'), c = hr && hr.querySelector('.vscope input'); return !!(c && c.checked); }
  checks.forEach(function (c) {
    c.addEventListener('change', function () {
      checks.forEach(function (o) { o.checked = c.checked; });
      var inp = inputOf(c);
      if (!c.checked) { seq++; if (panel) panel.hidden = true; }
      else if (inp) { if (inp.value.trim()) { run(inp.value, true); logSearch(inp.value); } else inp.focus(); }
    });
  });
  document.querySelectorAll('header.site .hsearch, .stickyheader .hsearch').forEach(function (form) {
    form.addEventListener('submit', function (ev) { if (!scoped(form)) return; ev.preventDefault(); var inp = form.querySelector('input[type="search"]'); run(inp.value, true); logSearch(inp.value); if (document.activeElement) document.activeElement.blur(); });
    form.querySelector('input[type="search"]').addEventListener('input', function (ev) {
      if (!scoped(form)) return;
      clearTimeout(timer); var v = ev.target.value; timer = setTimeout(function () { run(v, true); }, 250);
      logSearch(ev.target.value);
    });
  });
})();
</script>"""
PLAYER_JS += PIN_BAR_JS
CATEGORY_PLAYER_JS += PIN_BAR_JS
PLAYER_JS += VSEARCH_JS
CATEGORY_PLAYER_JS += VSEARCH_JS


def emphasize(escaped):
    """_Title_ markers from Stage 5 -> <em>. Runs on already-escaped text; a
    doubled underscore (the '[__]' blank-audio artifact) never matches."""
    return re.sub(r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])", r"<em>\1</em>", escaped)


def build_watch_next(entry, siblings):
    """Desktop sidebar (TED's 'Watch next' spot): every recording of the same type, newest first.
    Replaced by the transcript when 'Read transcript' is pressed."""
    info = TYPES[entry.get("type", "salon")]
    rows = []
    for x in siblings:
        when = fmt_date(x.get("date_recorded"))
        when = f"published {when}" if date_is_estimate(x) else when
        current = x is entry
        li_class = ' class="cur"' if current else ""
        aria = ' aria-current="page"' if current else ""
        title = e(x.get("session_title") or "Untitled")
        small = SMALL_THUMBS_SRC_DIR / f"{x['video_id']}.jpg"
        thumb = (f'<img src="thumbnails-small/{e(x["video_id"])}.jpg" alt="" width="96" height="54" loading="lazy">'
                 if small.exists() else '<span class="nothumb"></span>')
        rows.append(
            f'<li{li_class}><a href="{slug(x)}.html"{aria}>{thumb}'
            f'<span class="txt"><span class="t"><span class="num">#{x["number"]}</span> {title}</span>'
            f'<span class="d">{e(when)}</span></span></a></li>')
    return f'<aside class="watch-next" data-pagefind-ignore><h2>All {e(info["plural"])}</h2><ul>' + "".join(rows) + "</ul></aside>"


def hhmmss_full(seconds):
    """Always H:MM:SS with the hour present and everything zero-padded (unlike hhmmss(), which drops a
    leading 0 hour) -- so a downloaded transcript's turn timecodes parse back unambiguously via
    import-edited-transcript.py regardless of a recording's length."""
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def editor_instructions():
    """The note printed near the top of every downloadable transcript (all three formats). The submission line
    points at data/site-config.json "editor_submit_url" (the Volunteer Transcript Edit page, wordpress/transcript-
    editor-page.html) once Colin has set it -- same pattern as suggest_url for the correction form -- and falls
    back to generic wording before that."""
    submit = (SITE_CONFIG.get("editor_submit_url") or "").strip()
    how = (f'send it back using the form at {submit}.' if submit else 'save/export this as the TXT format and send that file back.')
    return (
        "This transcript includes a timecode before each speaker's name, e.g. [00:06:12] Name. "
        "These are for reference only (to locate a passage in the recording) and will not appear on the "
        "archive website. In the TRANSCRIPT section below: edit the text freely -- fix wording, punctuation, "
        "or errors -- and correct a speaker's name if it's wrong. Please do not change or remove the "
        "timecodes themselves, and please keep each turn's paragraph breaks as they are. The Synopsis and "
        "Participants sections above are included for context only -- they are not editable here; edits made "
        f"there will not be applied. To submit your edits, {how}")


def transcript_report_blocks(entry):
    """The content of a recording's downloadable transcript (DOCX/PDF/TXT), as plain content blocks --
    [(kind, text)], kind one of "title"/"meta"/"note"/"h2"/"speaker"/"p" -- independent of any markup
    format, consumed by write_docx()/write_pdf()/write_txt(). Every turn gets its own [H:MM:SS] Name
    heading (not merged across consecutive same-speaker turns, per Colin 2026-09-30): the timecode is
    also how a downloaded-and-edited TXT copy is matched back to the corpus by
    scripts/import-edited-transcript.py, so every turn needs one, not just the first of a run."""
    blocks = [("title", entry_heading(entry))]
    date = entry.get("date_recorded")
    when = f"{'Published' if date_is_estimate(entry) else 'Recorded'} {fmt_date(date)}" if date else ""
    mod = ""
    if entry.get("interviewer"):
        mod = f" · interviewed by {entry['interviewer']}"
    elif entry.get("moderator") and re.search(r"[^\W_]", str(entry["moderator"])):
        mod = f" · moderated by {entry['moderator']}"
    if when or mod:
        blocks.append(("meta", f"{when}{mod}".lstrip(" ·")))
    blocks.append(("note", editor_instructions()))
    reviewed = load_synopsis(entry)
    if reviewed:
        blocks.append(("h2", "Synopsis"))
        blocks.append(("p", synopsis_plain(reviewed)))
    people = _entry_people_broad(entry)
    if people:
        blocks.append(("h2", f"Participants ({len(people)})"))
        blocks.append(("p", ", ".join(people)))
    blocks.append(("h2", "Transcript"))   # "Cite this session" removed here per Colin 2026-09-22 -- the citation is for the web page, not a document meant to be read/printed
    all_unattributed = not any(seg.get("speaker") for seg in entry["segments"])
    for seg in entry["segments"]:
        speaker = seg.get("speaker") or ("Transcript" if all_unattributed else "Unattributed")
        blocks.append(("speaker", f"[{hhmmss_full(seg.get('start'))}] {speaker}"))
        for para in (seg.get("text") or "").split("\n\n"):
            para = para.strip()
            if para:
                blocks.append(("p", para))
    return blocks


def _docx_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _docx_paragraph(text, bold=False, italic=False, size=None, space_after=200, space_before=0, color=None):
    rpr = ("<w:b/>" if bold else "") + ("<w:i/>" if italic else "") + \
          (f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>' if size else "") + (f'<w:color w:val="{color}"/>' if color else "")
    rpr_xml = f"<w:rPr>{rpr}</w:rPr>" if rpr else ""
    before_attr = f' w:before="{space_before}"' if space_before else ""
    return (f'<w:p><w:pPr><w:spacing w:after="{space_after}"{before_attr}/>{rpr_xml}</w:pPr>'
            f'<w:r>{rpr_xml}<w:t xml:space="preserve">{_docx_escape(text)}</w:t></w:r></w:p>')


def write_docx(blocks, path):
    """A minimal but valid .docx (Office Open XML is just a zip of XML parts) -- no python-docx dependency,
    since the content here (headings and plain paragraphs, no tables/images) doesn't need one."""
    styled = {
        "title": lambda t: _docx_paragraph(t, bold=True, size="36", space_after=160),
        "meta": lambda t: _docx_paragraph(t, italic=True, size="20", color="595959", space_after=280),
        "note": lambda t: _docx_paragraph(t, italic=True, size="19", color="595959", space_after=280),
        "h2": lambda t: _docx_paragraph(t, bold=True, size="26", space_after=140, space_before=400),   # extra space above each section heading, per Colin 2026-09-22
        "speaker": lambda t: _docx_paragraph(t, bold=True, size="21", space_after=60, space_before=240),   # extra space above each new speaker turn, per Colin 2026-09-22
        "p": lambda t: _docx_paragraph(t, size="21", space_after=160),
    }
    body = "".join(styled[kind](text) for kind, text in blocks)
    body += ('<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
             '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>')
    document_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                     '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                     f'<w:body>{body}</w:body></w:document>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                      '<Default Extension="xml" ContentType="application/xml"/>'
                      '<Override PartName="/word/document.xml" '
                      'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                      '</Types>')
    pkg_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
                'Target="word/document.xml"/></Relationships>')
    doc_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"></Relationships>')
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", pkg_rels)
        z.writestr("word/document.xml", document_xml)
        z.writestr("word/_rels/document.xml.rels", doc_rels)


SYSTEM_PDF_FONT = "/System/Library/Fonts/Supplemental/Arial Unicode.ttf"   # broad coverage: tried the much smaller plain
    # Arial.ttf (750KB vs. 23MB, ~5.6x faster per PDF -- fpdf2 re-parses a font from scratch on every add_font() call,
    # no cross-call caching) but it can't render the stray CJK/Korean characters that are a KNOWN Whisper transcription
    # error in ~40 sessions (see review/whisper-hallucinations.csv) -- fpdf2 logged "missing glyph" warnings and those
    # characters would render broken or drop silently. For a citation-focused archive, correctness of what's actually
    # in the corpus outweighs the ~30s of extra build time this costs across all 148 recordings.
SYSTEM_PDF_FONT_BOLD = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"   # Latin-only (no broad-coverage bold TTF
    # ships on macOS) -- fine here, since bold is only ever used for the title/section headings/speaker names, never
    # transcript body text, so the missing-glyph risk that ruled out plain Arial.ttf above doesn't apply to it
PDF_FONT_CACHE = Path.home() / ".cache" / "techspressionism-archive" / "PdfFont.ttf"   # a copy outside the repo (git has
    # no business tracking a copy of a system font) that this can rely on existing even if SYSTEM_PDF_FONT ever moves
PDF_FONT_CACHE_BOLD = Path.home() / ".cache" / "techspressionism-archive" / "PdfFontBold.ttf"


def _pdf_font_path():
    if not PDF_FONT_CACHE.exists() and Path(SYSTEM_PDF_FONT).exists():
        PDF_FONT_CACHE.parent.mkdir(parents=True, exist_ok=True)
        # plain copy, not copy2: copy2 also tries to preserve the source's metadata, and this
        # source is a SIP-protected macOS system file whose special flags can't be set on the
        # destination -- copy2 raises PermissionError on chflags even though the copy itself
        # (the only part that matters here) succeeds (Colin, 23 September 2026).
        shutil.copy(SYSTEM_PDF_FONT, PDF_FONT_CACHE)
    return PDF_FONT_CACHE if PDF_FONT_CACHE.exists() else None


def _pdf_font_path_bold():
    if not PDF_FONT_CACHE_BOLD.exists() and Path(SYSTEM_PDF_FONT_BOLD).exists():
        PDF_FONT_CACHE_BOLD.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SYSTEM_PDF_FONT_BOLD, PDF_FONT_CACHE_BOLD)
    return PDF_FONT_CACHE_BOLD if PDF_FONT_CACHE_BOLD.exists() else None


def _pdf_safe_text(text, family):
    """Helvetica is a core PDF font: Latin-1 only. GitHub Actions' Linux runner never has
    SYSTEM_PDF_FONT (a macOS path), so every CI-built PDF -- meaning every PDF a real visitor
    ever downloads, since the live site is always built by CI, never from Colin's own Mac --
    hits this fallback. A handful of sessions have a stray non-Latin-1 character in the
    transcript (Whisper CJK/Korean hallucinations, an occasional emoji): fpdf2 raises and
    crashes the ENTIRE site build the moment one reaches multi_cell() on this font, which is
    what broke every deploy since PDF downloads were added (Colin, 23 September 2026 --
    found while chasing an unrelated deploy failure). Replacing the unencodable character
    keeps the build from ever crashing again; it costs a '?' in place of what was already an
    ASR error, not real spoken content, in the rare session that has one."""
    if family != "Helvetica":
        return text
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return text.encode("latin-1", errors="replace").decode("latin-1")


def write_pdf(blocks, path):
    pdf = FPDF(format="Letter")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(20, 18, 20)
    pdf.add_page()
    font_path = _pdf_font_path()
    bold_path = _pdf_font_path_bold()
    if font_path:
        pdf.add_font("Body", "", str(font_path))
        family = "Body"
        if bold_path:
            pdf.add_font("Body", "B", str(bold_path))
        bold_available = bool(bold_path)
    else:
        family = "Helvetica"   # font missing (not on this machine) -- falls back to core fonts, Latin-1 only
        bold_available = True   # Helvetica's bold variant is a built-in core font, always available
    # (size, color, space after, space before, bold) -- space before puts real separation above each section
    # heading and above each new speaker turn (a visible "line break between turns"), rather than just the
    # uniform small gap "after" every block; bold on "speaker" makes names stand out from the turn's own text.
    # All per Colin 2026-09-22.
    styled = {
        "title": (16, (0, 0, 0), 6, 0, True),
        "meta": (10, (90, 90, 90), 8, 0, False),
        "note": (9.5, (90, 90, 90), 8, 0, False),
        "h2": (13, (0, 0, 0), 5, 5, True),
        "speaker": (11, (0, 0, 0), 2, 4, True),
        "p": (10.5, (20, 20, 20), 4, 0, False),
    }
    for kind, text in blocks:
        size, color, after, before, bold = styled[kind]
        if before:
            pdf.ln(before * 0.3)
        pdf.set_font(family, "B" if (bold and bold_available) else "", size)
        pdf.set_text_color(*color)
        pdf.multi_cell(0, size * 0.5, _pdf_safe_text(text, family))
        pdf.ln(after * 0.3)
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(path))


def write_txt(blocks, path):
    """Plain-text transcript download -- the same content as the DOCX/PDF, in the format
    scripts/import-edited-transcript.py expects back: every block on its own line (an "h2" block
    prefixed "## "), separated by one blank line, each turn starting with a bare
    "[H:MM:SS] Speaker Name" line. This is the format an editor should send back with corrections."""
    lines = []
    for kind, text in blocks:
        lines.append(("## " if kind == "h2" else "") + text)
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def build_participants_and_flags(entry):
    """The Participants section + the "speaker list was AI-generated" style flags note -- shared between the
    individual recording page and a category page's featured section (Colin, 2026-09-22: wanted the category
    page to replicate this content, not just the video+synopsis it had before)."""
    pindex = presentation_index(entry)
    pindex = sorted(pindex, key=lambda p: p[2][0] if p[2] else float("inf"))   # in order of when their turn starts; anyone with no timecode falls to the end
    countries = sorted({loc for _, loc, _, _ in pindex if loc})

    if pindex:
        def turn_pill(starts):
            if not starts:
                return ""
            t = starts[0]
            return (f'<a class="turn-t syn-t" href="{slug(entry)}.html?watch=1&amp;at={int(t)}" data-t="{int(t)}" title="Watch from {hhmmss(t)}">'
                    f'&#9654; {hhmmss(t)}</a> ')
        sp_items = "".join(
            f'<li data-pagefind-filter="speaker:{facet(name)}">{turn_pill(starts)}{participant_name(name, "name")}'
            + (f' <span class="country">{e(loc)}</span>' if loc else "")
            + "</li>"
            for name, loc, starts, auto in pindex
        )
        country_tags = "".join(
            f'<span data-pagefind-filter="country:{facet(c)}" hidden></span>' for c in countries
        )
        speakers_html = (f'<section class="people"><h2>Participants ({len(pindex)})</h2>'
                         f'<ul class="speakers">{sp_items}</ul>{country_tags}</section>')
    else:
        speakers_html = ""

    speakers_html += interviewee_exhibitions(entry)

    shares = SCREENSHARES.get(entry.get("video_id")) or []
    if shares:      # Colin 2026-09-23: where each screen share starts and who shared, right under the participants, styled the same
        share_items = "".join(
            f'<li><a class="turn-t syn-t" href="{slug(entry)}.html?watch=1&amp;at={int(sh["start"])}" data-t="{int(sh["start"])}" title="Watch from {hhmmss(sh["start"])}">&#9654; {hhmmss(sh["start"])}</a> '
            f'{participant_name(sh["name"], "name")} <span class="country">{max(1, round((sh["end"] - sh["start"]) / 60))} min</span></li>'
            for sh in shares)
        speakers_html += (f'<section class="people screenshares" data-pagefind-ignore><h2>Screen shares ({len(shares)})</h2>'
                          f'<ul class="speakers">{share_items}</ul></section>')

    flags_html = ""
    shown_flags = [f for f in (entry.get("flags") or [])
                   # per-utterance Zoom speaker labels make a missing timestamp index moot
                   if not (f == "speaker_index_missing" and entry.get("transcript_source") == "zoom-transcript")]
    if shown_flags:
        phrases = [FLAG_LABELS.get(f, f.replace("_", " ")) for f in shown_flags]
        flags_html = f'<p class="flags" data-pagefind-ignore>Note: {e("; ".join(phrases))}.</p>'
    return speakers_html, flags_html


def download_select_html(entry):
    """"Download transcript as" format picker (PDF/DOCX/TXT), per Colin 2026-09-30: self-serve for anyone,
    including a volunteer editor -- all three formats carry the same content (timecodes + speaker names +
    editor instructions), so the TXT one downloaded here is exactly the file scripts/import-edited-transcript.py
    expects back. Each option's real target lives in data-href (not value) so nest() -- which only rewrites
    href/src/action/data-href, never a bare value -- still turns it into the right ../relative address."""
    opts = "".join(f'<option data-href="transcripts/{slug(entry)}.{ext}">{label}</option>'
                    for ext, label in (("pdf", "PDF"), ("docx", "DOCX"), ("txt", "TXT (for editors)")))
    return ('<span class="dl-select-wrap">Download transcript as '
            f'<select class="dl-select" data-pagefind-ignore aria-label="Download transcript as">'
            f'<option value="" selected>choose a format…</option>{opts}</select></span>'
            "<script>(function(){var s=document.currentScript.previousElementSibling.querySelector('select');"
            "s.addEventListener('change',function(){var o=s.selectedOptions[0];if(o&&o.dataset.href)location.href=o.dataset.href;});"
            "})();</script>")


def build_actions_and_cite(entry, link_to=None):
    """The read-actions buttons, "Watch on YouTube // Print // Download" line, and "Cite this session" box --
    shared between the individual recording page and a category page's featured section, per Colin 2026-09-22.

    link_to=None (the individual recording page itself): Read transcript/Watch with transcript are the real
    JS-driven toggle buttons, and Print transcript triggers this page's own window.print().

    link_to=<url> (a category page's featured section, which has no transcript/DOM to toggle or print): the
    same-looking buttons are plain links to the recording's own page instead, since there's nothing here for
    them to act on; Print transcript links straight to the downloadable PDF (the generated file already is the
    plain/printable version)."""
    url = entry["url"]
    sub = subscribe_link_html(short=True)
    citation_html, cite_data = build_citation(entry)
    dl_select = download_select_html(entry)
    if link_to is None:
        read_actions = ('<div class="read-actions" id="read-actions" data-pagefind-ignore>'
                         '<button type="button" class="watch-btn" id="watch-btn" aria-controls="transcript">Watch with transcript</button>'
                         '<button type="button" class="read-btn" id="read-btn" aria-expanded="false" aria-controls="transcript">Read transcript</button></div>')
        watch_yt = (f'<p class="watch-yt" data-pagefind-ignore><a href="{e(url)}">Watch on YouTube</a> &#47;&#47; {sub}'
                    f'<button type="button" class="print-btn" id="print-btn">Print transcript (PDF)</button> &#47;&#47; '
                    f'{dl_select}</p>')
    else:
        target = e(link_to)
        read_actions = (f'<div class="read-actions" data-pagefind-ignore>'
                         f'<a class="watch-btn" href="{target}{"&amp;" if "?" in target else "?"}watch=1">Watch with transcript</a>'
                         f'<a class="read-btn" href="{target}">Read transcript</a></div>')
        watch_yt = (f'<p class="watch-yt" data-pagefind-ignore><a href="{e(url)}">Watch on YouTube</a> &#47;&#47; {sub}'
                    f'<a href="{e(transcript_pdf_href(entry))}">Print transcript (PDF)</a> &#47;&#47; '
                    f'{dl_select}</p>')
    cite_section = (f'<section class="cite" data-pagefind-ignore><h2>Cite this session</h2>'
                     f'<div data-cite="{e(cite_data)}"><blockquote class="cite-text" translate="no">{citation_html}</blockquote>'
                     f'<div class="cite-actions"><button type="button" class="copy-cite">Copy citation</button>{cite_format_select_html()}</div></div></section>')
    return read_actions, watch_yt, cite_section


def interviewee_exhibitions(entry):
    """On an interview page: the exhibitions of the person interviewed, newest (Paris) first, linked to the shows and to
    the Exhibitions list on their artist page (Colin 2026-12-17: Paris listed on interview pages too)."""
    who = entry.get("interviewee") if entry.get("type") == "interview" else None
    p = PERSON_BY_NORM.get(person_key(who)) if who else None
    if not p or not p.get("heard"):
        return ""
    exhibitions = dict(p["exhibitions"])
    if p.get("ts_profile") and link_ok(p["ts_profile"]) and "southampton" not in exhibitions:
        exhibitions["southampton"] = []
    if not exhibitions:
        return ""
    labels = p["exhibition_labels"]
    items = []
    for slug_ in exhibitions:
        info = labels.get(slug_, {})
        title = e(info.get("label", slug_.title()))
        link = (f'<a class="name" href="{e(info["url"])}" target="_blank" rel="noopener">{title}</a>'
                if link_ok(info.get("url", "")) else title)
        note = {"gallery": "gallery exhibition", "reel": "exhibition video reel"}.get(p.get("paris_role")) if slug_ == "paris" else ""
        items.append(f'<li>{link}' + (f' <span class="country">{e(note)}</span>' if note else "") + '</li>')
    return (f'<section class="people interviewee-exhibitions" data-pagefind-ignore><h2>{e(p["name"])}: Exhibitions ({len(items)})</h2>'
            f'<ul class="speakers">{"".join(items)}</ul>'
            f'<p class="note"><a href="artist-{e(p["id"])}.html#exhibitions">Details on the artist page</a></p></section>')


def build_session_page(entry, siblings=()):
    number = entry["number"]
    video_id = entry["video_id"]
    url = entry["url"]
    stype = entry["type"]

    year = (entry.get("date_recorded") or "")[:4] or "unknown"
    speakers_html, flags_html = build_participants_and_flags(entry)

    all_unattributed = not any(seg.get("speaker") for seg in entry["segments"])
    seg_html = []
    prev_speaker = object()
    used_ids = set()
    for seg in entry["segments"]:
        used_ids.add(f't{int(seg.get("start") or 0)}')
    times_p, times_s = [], []       # paragraphs [anchor id, speaker] and sentences [start time, text, paragraph index]
    for seg in entry["segments"]:
        start = int(seg.get("start") or 0)
        speaker = seg.get("speaker") or ("Transcript" if all_unattributed else "Unattributed")
        # paragraph breaks are real "\n\n" in the text -- browsers collapse raw whitespace inside a
        # single <p>, so each becomes its own block, with its own timecode pill (the time the
        # paragraph's first word is spoken). The pill's link leads in a few seconds; its label is exact.
        raw = (seg.get("text") or "").split("\n\n")
        starts = seg.get("para_starts") or []
        blocks = []
        for k, para in enumerate(raw):
            para = para.strip()
            if not para:
                continue
            t0 = starts[k] if k < len(starts) and starts[k] is not None else (start if k == 0 else None)
            if t0 is None:
                blocks.append(f"<div class=\"para\"><p><span class=\"tx\">{emphasize(e(para))}</span>{suggest_link(entry, start, para)}</p></div>")
                continue
            seek = round(max(0.0, t0 - PILL_LEAD_IN), 2)
            yt = f"{url}&t={int(seek)}s"
            # each paragraph after the first is a heading with an id, so search results can point at
            # the paragraph (exact time) rather than at the start of the whole turn; the hidden name
            # keeps the speaker in the result's title. The first paragraph shares the turn heading's id.
            pid = f"t{int(t0)}"
            if k == 0 or pid in used_ids:
                head_open, head_name, head_id = '<h3 class="para-time">', "", ""
            else:
                used_ids.add(pid)
                head_open, head_id = f'<h3 class="para-time" id="{pid}">', pid
                head_name = f'<span class="speaker vh">{e(speaker)}</span>'
            sentences = split_sentences(para)
            st = (seg.get("sentence_times") or [])
            st = st[k] if k < len(st) else []
            if len(st) != len(sentences):
                st = [round(t0, 2)] * len(sentences)      # never guess a finer time than the paragraph's own
            times_p.append([f"t{start}" if k == 0 else (head_id or None), speaker])
            times_s += [[tt, s_text, len(times_p) - 1] for (_a, _b, s_text), tt in zip(sentences, st)]
            # the heading (an anchor for search results, with the hidden speaker name) is empty to the eye; the WATCH/PAUSE button and the Cite button
            # are at the END of the turn, where the reader is when they finish it, and both act on the passage above them
            heading = f'{head_open}{head_name}</h3>' if head_id else ""
            blocks.append(
                f'<div class="para" data-t="{t0}" data-st="{",".join(f"{x:g}" for x in st)}">'
                f'{heading}'
                f'<p><span class="tx">{emphasize(e(para))}</span></p>'
                f'<div class="para-foot" data-pagefind-ignore>'
                f'<a class="pill pill-watch" href="{e(yt)}" data-seek="{seek:g}"><span class="watch-word">WATCH</span><span class="pause-word">PAUSE</span>{PILL_SVG}{PAUSE_SVG}<span class="pt">{pill_time(t0)}</span></a>'
                f'<button type="button" class="cite-btn" aria-expanded="false" title="Cite the passage above (pauses the video)">{UP_SVG}Cite</button>{suggest_link(entry, t0, para)}</div></div>')
        cont = speaker == prev_speaker          # same speaker carrying on: no repeated name
        prev_speaker = speaker
        # a passage whose speaker is not identified is not offered as a search result (a citation needs a speaker);
        # the page still shows it. data/site-config.json "search_unidentified_speakers": true brings them back.
        unidentified = not seg.get("speaker") or is_not_speaker(seg.get("speaker"))
        no_index = " data-pagefind-ignore" if unidentified and not SITE_CONFIG.get("search_unidentified_speakers") else ""
        person_href = person_link(seg.get("speaker") or "") if not unidentified else ""
        speaker_html = f'<a href="{person_href}">{e(speaker)}</a>' if person_href else e(speaker)
        seg_html.append(
            f'<section class="seg{" cont" if cont else ""}"{no_index}>'
            f'<h2 class="seg-head" id="t{start}"><span class="speaker">{speaker_html}</span></h2>'
            f'{"".join(blocks) or "<div class=para><p></p></div>"}'
            f'</section>'
        )

    TIMES[slug(entry)] = {"p": times_p, "s": times_s}
    moderator = f'<span class="mod-line"> &middot; moderated by {e(entry["moderator"])}</span>' if entry.get("moderator") and re.search(r"[^\W_]", str(entry["moderator"])) else ""
    if entry.get("interviewer"):
        moderator = f'<span class="mod-line"> &middot; interviewed by {e(entry["interviewer"])}</span>'
    curator = f'<span class="mod-line"> &middot; curated by {e(entry["curator"])}</span>' if entry.get("curator") else ""
    read_actions, watch_yt, cite_section = build_actions_and_cite(entry)
    salon_cta = SALON_REC_CTA if stype == "salon" else ""
    # every type (Colin 2026-10-02): same strip, same spot (after the cite box, before the CTA and footer) as its category page
    recent = [x for x in sorted(siblings, key=list_order) if x is not entry][:3]
    recent_html = ""
    if recent:
        recent_html = (f'<div class="rec-recent" data-pagefind-ignore><h2 class="cat-kicker cat-recent-label">Recent {e(TYPES[stype]["plural"])}</h2>\n'
                       f'<ul class="cat-recent">' + "".join(recent_card_html(x) for x in recent) + '</ul></div>')

    return PAGE_TMPL.format(
        title=e(f"{label(entry)} — {entry.get('session_title') or 'Untitled'}"),
        meta_title=e(f"{label(entry)} — {entry.get('session_title') or 'Untitled'}"),
        label=e(label(entry)),
        series=e(series_name(entry)),
        participants=e(participants_line(entry)),
        date_word="Published" if date_is_estimate(entry) else "Recorded",
        player=build_player(entry),
        watch_next=build_watch_next(entry, siblings) if siblings else "",
        header=build_header(NAV_CORPUS, TYPES[entry.get('type', 'salon')]['label'], video_scope=True),
        sticky_header=build_header(NAV_CORPUS, TYPES[entry.get('type', 'salon')]['label'], sid='-sticky', strip="sticky", video_scope=True),
        player_js=PLAYER_JS,
        type=e(stype),
        type_cap=e(TYPES[stype]["label"]),
        year=e(year),
        date_iso=e(entry.get("date_recorded") or ""),
        video_id=e(video_id),
        number=number,
        topic=e(entry.get("session_title") or ""),
        topic_meta=e(entry.get("session_title") or "Untitled"),
        recorded=e(fmt_date(entry.get("date_recorded"))),
        moderator=moderator,
        curator=curator,
        url=e(url),
        speakers=speakers_html,
        synopsis=journal_mentions_html(entry) + press_mentions_html(entry) + video_description_html(entry) + synopsis_html(entry),
        description=description_html(entry),
        flags=flags_html,
        read_actions=read_actions,
        recent_salons=recent_html,
        salon_cta_top=salon_cta + MAILING_BOX,
        salon_cta_bottom=salon_cta,
        watch_yt=watch_yt,
        cite_section=cite_section,
        segments="\n".join(seg_html),
        footer=FOOTER,
    )


INDEX_TMPL = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Techspressionism Video Archive</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Kanit:ital,wght@1,400;1,700;1,800&family=Lato:ital,wght@0,400;0,700;1,400;1,700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="style.css">
<script>document.documentElement.className+=" js"</script>
<link href="pagefind/pagefind-ui.css" rel="stylesheet">
<script src="pagefind/pagefind-ui.js"></script>
</head>
<body class="home">
{header}
<div class="stickyheader" id="stickytitle">{sticky_header}</div>
<main>
<div id="intro-block">
<p class="intro moment">Every recording in the archive is transcribed line by line. Moment search finds a word, name or idea across all recordings and opens the video at the point where it is spoken. For example: <a href="index.html?q=pen+plotter">pen plotter</a>, <a href="index.html?q=glitch">glitch</a> or <a href="index.html?q=Expressionism">Expressionism</a>.</p>
{browse}
<p class="intro">The Techspressionism Video Archive is a searchable, citable archive of recordings related to Techspressionism published from {first_year}&ndash;{latest_year}.
The Archive can serve as a research tool for scholars, historians, and anyone with an interest in Techspressionism.
<a href="about.html">More about the Archive and how to cite it.</a></p>
<p class="intro">The Archive includes transcripts of Techspressionist <a href="salons.html">salons</a>, artist <a href="interviews.html">interviews</a>,
<a href="roundtables.html">roundtable discussions</a>, and artist <a href="presentations.html">presentations</a>.
<strong>Transcripts are machine-generated and contain errors</strong>: <strong>verify every quote against the recording before citing.</strong></p>
<p class="intro">Built in Python with Claude Code. As of {as_of}, {n_recordings} recordings have been processed, with a running total of {hours:,} hours transcribed.</p>
{home_links}
</div>
<div id="artist-hit" data-pagefind-ignore hidden></div>
<div class="search-sort" data-pagefind-ignore><label>Sort by <select id="sort-select" aria-label="Sort search results by">
<option value="">Relevance</option>
<option value="date">Date (newest first)</option>
</select></label></div>
<div id="search"></div>
<script>
{cite_js}
const CITATION_MONTHS = ["", "January", "February", "March", "April", "May", "June", "July",
  "August", "September", "October", "November", "December"];

function chicagoDate(iso) {{
  // Chicago Manual of Style date order: Month Day, Year. "n.d." (no date)
  // is CMOS's own convention for a missing publication date. Partial
  // dates ("2023-03", "2000") stay partial.
  if (!iso) return "n.d.";
  const [y, m, d] = iso.split("-").map(Number);
  if (!m) return String(y);
  if (!d) return CITATION_MONTHS[m] + " " + y;
  return CITATION_MONTHS[m] + " " + d + ", " + y;
}}

function hhmmss(totalSeconds) {{
  const s = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  const mm = h ? String(m).padStart(2, "0") : String(m);
  const ss = String(sec).padStart(2, "0");
  return h ? (h + ":" + mm + ":" + ss) : (mm + ":" + ss);
}}

function escapeHtml(s) {{
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}}

// Chicago-style citation for one quoted passage, built entirely from public
// session metadata -- no per-speaker first/last-name splitting (this corpus
// has ~460 speaker names in too many inconsistent formats -- handles,
// duo credits, non-Western orderings -- to invert reliably), so names stay
// in the natural order they're recorded in.
const PILL_SVG = {pill_svg_js};

// The result text is the WHOLE sentence containing the match (search hit words highlighted), found in the
// page text by the hit's word position: back to the previous sentence end, forward to the next one.
const SENTENCE_END = /[.?!\u2026]["'\u201d\u2019)\]]*$/;
const NOT_SENTENCE_END = new Set(["mr.", "mrs.", "ms.", "dr.", "st.", "vs.", "etc.", "e.g.", "i.e.", "no.", "jr.", "sr.", "prof."]);
function endsSentence(word) {{
  return SENTENCE_END.test(word) && !NOT_SENTENCE_END.has(word.toLowerCase());
}}
function sentenceParts(result, sr) {{
  const locs = (sr.locations || []).slice().sort((a, b) => a - b);
  if (!locs.length || !result.content) return null;
  const words = result.content.split(/\s+/);
  const first = locs[0];
  if (first >= words.length) return null;
  let start = first, end = first;
  while (start > 0 && first - start < 60 && !endsSentence(words[start - 1])) start--;
  while (end < words.length - 1 && end - first < 80 && !endsSentence(words[end])) end++;
  const hitIdx = new Set(locs), out = [], hits = new Set();
  for (let i = start; i <= end; i++) {{
    const w = escapeHtml(words[i]);
    if (hitIdx.has(i)) {{ out.push("<mark>" + w + "</mark>"); hits.add(words[i].replace(/[^\p{{L}}\p{{N}}'’-]+/gu, "").toLowerCase()); }}
    else out.push(w);
  }}
  return {{
    html: (start > 0 && !endsSentence(words[start - 1]) ? "… " : "") + out.join(" ") + (end < words.length - 1 && !endsSentence(words[end]) ? " …" : ""),
    text: words.slice(start, end + 1).join(" "),
    hits: [...hits].filter(Boolean)
  }};
}}

// ---- citations: the matched sentence with the sentence before and after it -------------------------------------
const CITES = new Map();
let citeSeq = 0;

// the YouTube address at the end of a citation is a link (Copy Citation still copies plain text)
function linkifyCitation(citation) {{
  return escapeHtml(citation).replace(/(https?:[/][/][^ ]+?)([.]?)$/, '<a href="$1" target="_blank" rel="noopener">$1</a>$2');
}}

function citationBlock(c) {{
  const meta = c.result.meta || {{}};
  const info = citationInfo(c.result, c.sr, c.at);
  const citation = info.chicago;
  const fmt = citeStored(), shown = citeRender(info, fmt);
  const yt = meta.youtube;
  const page = c.sr.url.split("#")[0];
  const here = page + "?play=1&at=" + c.at.toFixed(2) + (c.to != null ? "&to=" + c.to.toFixed(2) : "")
    + "&hl=" + encodeURIComponent(c.hits.join(",")) + "&cite=" + encodeURIComponent(citation) + "#" + c.anchor;
  return '<div class="citation-info" data-cid="' + c.id + '" data-cite="' + escapeHtml(JSON.stringify(info)) + '"' + (c.done ? ' data-enhanced="1"' : "") + '>'
    + '<strong class="cite-head">Citation information:</strong> <span class="cite-text' + (shown.code ? " cite-code" : "") + '">' + shown.html + '</span>'
    + '<div class="cite-actions"><a class="pill pill-watch" href="' + escapeHtml(here) + '" title="Watch here: opens the transcript at this sentence and plays the clip"><span class="watch-word">WATCH</span>' + {pill_svg_js} + pillTime(c.at) + '</a>'
    + '<button type="button" class="copy-cite" data-citation="' + escapeHtml(shown.text) + '">Copy Citation</button>'
    + citeFormatSelect(fmt) + '</div></div>';
}}

const timesCache = new Map();
function loadTimes(page) {{
  const m = page.match(new RegExp("((?:salon|interview|roundtable|presentation)-[0-9]{{3}})(?:-[a-z0-9-]*)?(?:[.]html|/)?(?:[?#]|$)"));
  if (!m) return Promise.resolve(null);
  if (!timesCache.has(m[1])) {{
    timesCache.set(m[1], fetch(location.pathname.replace(/[^\/]*$/, "") + "times/" + m[1] + ".json")
      .then((r) => (r.ok ? r.json() : null)).catch(() => null));
  }}
  return timesCache.get(m[1]);
}}

const normText = (s) => s.toLowerCase().replace(/[^\p{{L}}\p{{N}}]+/gu, "");
const plainItalics = (s) => s.replace(/(^|[\s(])_([^_\s][^_]*?)_(?=[\s.,;:!?)]|$)/g, "$1$2");
// (no backslashes below: this text passes through Python string formatting)
const BS = String.fromCharCode(92);
const LN = BS + "p{{L}}" + BS + "p{{N}}";
const RE_SPECIAL = ".*+?^${{}}()|[]" + BS;
const escapeRe = (s) => s.split("").map((ch) => (RE_SPECIAL.indexOf(ch) >= 0 ? BS + ch : ch)).join("");
function markHits(text, hits) {{
  const safe = escapeHtml(plainItalics(text));
  if (!hits.length) return safe;
  return safe.replace(new RegExp("(?<![" + LN + "])(" + hits.map(escapeRe).join("|") + ")(?![" + LN + "])", "giu"), "<mark>$1</mark>");
}}

async function enhanceCitations(root) {{
  for (const el of root.querySelectorAll(".citation-info:not([data-enhanced])")) {{
    const c = CITES.get(Number(el.dataset.cid));
    if (!c || c.busy) continue;
    c.busy = true;
    const data = await loadTimes(c.sr.url);
    if (!el.isConnected) {{ c.busy = false; continue; }}
    const pi = data ? data.p.findIndex((p) => p[0] === c.anchor) : -1;
    const target = normText(c.sentenceText || "");
    const list = data ? data.s : [];
    let gi = -1;
    if (pi >= 0 && target) gi = list.findIndex((s) => s[2] === pi && normText(s[1]) === target);
    if (gi < 0) {{ el.setAttribute("data-enhanced", "1"); c.busy = false; continue; }}   // no exact match: keep the paragraph-level result
    const speaker = data.p[pi][1];
    const same = (i) => list[i] && data.p[list[i][2]][1] === speaker;
    // the full sentence with the match; a short one is joined to its neighbours in the same turn (next first, then the one
    // before) until the quote has about 20 words (Colin 2026-12-18: every result a full sentence, never a fragment)
    const words = (i) => list[i][1].split(/\s+/).filter(Boolean).length;
    let lo = gi, hi = gi, n = words(gi);
    while (n < 20) {{
      if (same(hi + 1) && hi - gi < 2) {{ hi++; n += words(hi); }}
      else if (same(lo - 1) && gi - lo < 2) {{ lo--; n += words(lo); }}
      else break;
    }}
    const after = list[hi + 1];
    c.at = list[lo][0];
    c.to = after ? after[0] : list[hi][0] + 8;
    if (lo < gi) c.anchor = data.p[list[lo][2]][0] || c.anchor;
    c.done = true;
    let html = "";
    for (let i = lo; i < gi; i++) html += markHits(list[i][1], c.hits) + " ";
    html += c.sentenceHtml;
    for (let i = gi + 1; i <= hi; i++) html += " " + markHits(list[i][1], c.hits);
    el.parentElement.innerHTML = html + citationBlock(c);
    c.busy = false;
  }}
}}

// One word matches WHOLE WORDS: the search engine's default also matches word beginnings and word stems, so "hat" finds
// hate, hated, hatch ...; quoting the word makes it exact ("hat" finds hat and hats). Several words: the recording must
// contain ALL of them, anywhere (searching python matlab finds the recordings that mention both). They are sent
// unquoted on purpose: the search engine reads adjacent quoted words ("python" "matlab") as ONE exact phrase, which found
// nothing unless the two words stood side by side (reported by a team member 25 Sep 2026). Words the visitor put in
// quotes (a phrase) are left as typed.
// Everyday filler words (with, the, of ...) are left out of a several-word search: they appear in every recording, so they matched everywhere and
// the excerpts showed them instead of the words that were searched ("photography with python", 25 Sep 2026). If nothing else is left they stay.
const FILLER = new Set("a an the and or but nor of to in on at by for with from as into onto about over under between through during without within is are was were be been am it its this that these those i you he she we they me him her us them my your his our their what which who whom whose when where why how do does did has have had not no yes so if then than there here also just very can could should would will shall may might must".split(" "));
function exactQuery(text) {{
  const v = text.trim();
  if (!v || v.indexOf('"') >= 0) return v;
  const all = v.split(/\s+/);
  const kept = all.filter((w) => !FILLER.has(w.toLowerCase().replace(/[^a-z']/g, "")));
  const words = kept.length ? kept : all;
  return words.length === 1 ? '"' + words[0] + '"' : words.join(" ");
}}

// Most-used search terms, for Colin (2026-09-28): fire-and-forget, production only (never from staging or a
// local preview), no cookie/IP/visitor identity sent -- just the term itself, once it settles for a moment.
// Debounced here (not the 150ms UI-responsiveness one above) so a term isn't logged once per keystroke.
let _tvaLogTimer, _tvaLastLogged = "";
function tvaLogSearch(raw, scope) {{
  if (location.hostname !== "techspressionism.com") return;
  clearTimeout(_tvaLogTimer);
  const term = raw.trim();
  if (term.length < 2) return;
  _tvaLogTimer = setTimeout(() => {{
    const key = term.toLowerCase();
    if (key === _tvaLastLogged) return;
    _tvaLastLogged = key;
    fetch("https://techspressionism.com/stats/log.php", {{
      method: "POST", headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ term, scope, page: location.pathname }}), keepalive: true,
    }}).catch(() => {{}});
  }}, 1200);
}}

function pillTime(seconds) {{
  seconds = Math.floor(seconds);
  const h = Math.floor(seconds / 3600), m = Math.floor(seconds % 3600 / 60), s = seconds % 60;
  const two = (n) => String(n).padStart(2, "0");
  return h ? h + ":" + two(m) + ":" + two(s) : two(m) + ":" + two(s);
}}

function buildCitation(result, sr, seconds) {{
  return citationInfo(result, sr, seconds).chicago;
}}

function citationInfo(result, sr, seconds) {{
  const meta = result.meta || {{}};
  const unlabeled = !sr.title || !sr.title.trim() || ["unattributed", "transcript", "discussion", "announcements"].includes(sr.title.trim().toLowerCase());
  const speaker = !unlabeled ? sr.title.trim() : (meta.participants || "Unidentified speaker");
  const videoTitle = (meta.series || "Techspressionism") + ": " + (meta.topic || "Untitled");
  const publisher = "Techspressionism Video Archive";
  const date = chicagoDate(meta.date);
  const timestamp = hhmmss(seconds);
  const url = (meta.youtube || "") + (meta.youtube ? "&t=" + Math.floor(seconds) + "s" : "");
  const chicago = speaker + ', "' + videoTitle + '," ' + publisher + ", " + date + ", streaming video, " + timestamp + ", " + url + ".";
  return {{ speaker: speaker, series: meta.series || "Techspressionism", topic: meta.topic || "Untitled", date: meta.date || "", seconds: seconds, url: url, chicago: chicago }};
}}

window.addEventListener('DOMContentLoaded', () => {{
  // PagefindUI's `sort` option is only read once, at construction (confirmed against the bundled
  // pagefind-ui.js: it's a Svelte prop, and its own triggerSearch()/triggerFilters() reach into the
  // component's internal $$set() for everything EXCEPT sort, which isn't reactive that way) -- so changing
  // sort later means destroying this instance and building a fresh one, not mutating the live one.
  function makeUi(sortValue) {{
    return new PagefindUI({{
      element: "#search",
      // resolve the bundle relative to wherever index.html actually sits
      // (site root locally, project subpath on GitHub Pages)
      bundlePath: location.pathname.replace(/[^/]*$/, "") + "pagefind/",
      showSubResults: true,
      showImages: false,
      pageSize: 8,
      sort: sortValue,
      translations: {{ placeholder: "Search transcripts…", zero_results: "No matches for [SEARCH_TERM]", many_results: "[COUNT] video search results for [SEARCH_TERM]", one_result: "[COUNT] video search result for [SEARCH_TERM]" }},
      processResult: (result) => {{
        // Pagefind derives its own base URL from bundlePath, so result URLs
        // already resolve correctly under a project subpath. Add a direct
        // deep-link to the matching second of the video, plus a ready-to-paste
        // Chicago-style citation, on each sub-result.
        const yt = result.meta && result.meta.youtube;
        for (const sr of (result.sub_results || [])) {{
          sr.title = (sr.title || "").replace(/^\s*WATCH\s*/, "");      // the timecode button's word is not part of the speaker's name
          const m = (sr.url || "").match(/#(t\d+)/);
          if (!yt || !m) continue;
          const parts = sentenceParts(result, sr);      // the whole sentence that matched, not a fixed-length snippet
          const c = {{ id: ++citeSeq, result, sr, anchor: m[1], at: parseInt(m[1].slice(1), 10), to: null,
                      hits: parts ? parts.hits : [], sentenceHtml: parts ? parts.html : sr.excerpt, sentenceText: parts ? parts.text : "", done: false }};
          CITES.set(c.id, c);
          sr.excerpt = c.sentenceHtml + citationBlock(c);       // provisional; enhanceCitations() adds the sentences before and after
        }}
        return result;
      }},
    }});
  }}
  let ui = makeUi(null);
  // header search boxes on transcript pages send visitors here as ?q=term
  const params = new URLSearchParams(location.search);
  const q = params.get("q");
  if (q) {{ ui.triggerSearch(exactQuery(q)); tvaLogSearch(q, "site"); }}

  // phones: the filter dropdowns (Country, Speaker, Type, Year) sit behind one "Filters" button so the results start higher
  const searchBox = document.getElementById("search");
  const sortBox = document.querySelector(".search-sort");
  let sortObserver;
  function alignSort() {{
    if (!sortBox || window.innerWidth < 720) return;
    const msg = searchBox.querySelector(".pagefind-ui__message"), label = sortBox.querySelector("label");
    if (!msg || !label) return;
    const lineH = Math.min(msg.offsetHeight, 40);
    let top = Math.max(0, msg.getBoundingClientRect().top - sortBox.getBoundingClientRect().top + (lineH - label.offsetHeight) / 2);
    sortBox.style.setProperty("--sort-top", top + "px");
    // then line the two pieces of text up on their baselines: a zero-size inline probe shows where each line's baseline is (Colin 2026-09-24)
    const baseline = (el) => {{ const probe = document.createElement("span"); probe.style.cssText = "display:inline-block;width:0;height:0;vertical-align:baseline"; el.insertBefore(probe, el.firstChild); const y = probe.getBoundingClientRect().bottom; probe.remove(); return y; }};
    const delta = baseline(msg) - baseline(label);
    sortObserver.takeRecords();      // the probes' own insert/remove must not trigger this again
    if (Math.abs(delta) > 0.25 && Math.abs(delta) < 40) sortBox.style.setProperty("--sort-top", (top + delta) + "px");
  }}
  sortObserver = new MutationObserver(() => {{ enhanceCitations(searchBox); alignSort(); }});
  sortObserver.observe(searchBox, {{ childList: true, subtree: true }});
  window.addEventListener("resize", alignSort);
  function filterCount(panel) {{
    let n = 0;
    for (const block of panel.querySelectorAll(".pagefind-ui__filter-block")) {{
      const name = (block.querySelector("summary") || {{}}).textContent || "";
      if (name.trim().toLowerCase() === "type") continue;      // the category pills at the top already show this one
      n += block.querySelectorAll("input:checked").length;
    }}
    return n;
  }}
  function hideEmptyFilters(panel) {{      // a filter value with no results for this search is not worth showing (unless it is ticked, so it can be unticked)
    for (const block of panel.querySelectorAll(".pagefind-ui__filter-block")) {{
      let shown = 0;
      for (const v of block.querySelectorAll(".pagefind-ui__filter-value")) {{
        const label = v.querySelector("label");
        const empty = /\(0\)\s*$/.test(label ? label.textContent : "") && !(v.querySelector("input") || {{}}).checked;
        const want = empty ? "none" : "";
        if (v.style.display !== want) v.style.display = want;
        if (!empty) shown++;
      }}
      const want = shown ? "" : "none";
      if (block.style.display !== want) block.style.display = want;
    }}
  }}
  function syncFiltersButton() {{
    const panel = searchBox.querySelector(".pagefind-ui__filter-panel");
    if (!panel) return;
    hideEmptyFilters(panel);
    let btn = searchBox.querySelector(".filters-toggle");
    if (!btn) {{
      btn = document.createElement("button");
      btn.type = "button";
      btn.className = "filters-toggle";
      btn.setAttribute("aria-expanded", String(searchBox.classList.contains("filters-open")));
      btn.addEventListener("click", () => {{
        const open = searchBox.classList.toggle("filters-open");
        btn.setAttribute("aria-expanded", String(open));
        syncFiltersButton();
      }});
      panel.parentElement.insertBefore(btn, panel);
    }}
    const n = filterCount(panel);
    const label = "<span>Filters" + (n ? " (" + n + ")" : "") + "</span><span aria-hidden='true'>" + (searchBox.classList.contains("filters-open") ? "&#9650;" : "&#9660;") + "</span>";
    if (btn.dataset.label !== label) {{      // only when it changed: writing to the page re-triggers this observer
      btn.dataset.label = label;
      btn.innerHTML = label;
    }}
  }}
  new MutationObserver(syncFiltersButton).observe(searchBox, {{ childList: true, subtree: true }});
  searchBox.addEventListener("change", syncFiltersButton);
  syncFiltersButton();

  // category links (header pills, Browse dropdown, the spelled-out row under the search box) are plain
  // navigation everywhere, forever, sitewide (Colin, 2026-09-22) -- no more in-place ?type= filtering here;
  // each one already has its own real href/data-href to its category's own landing page, nothing to wire up

  // the header search box is the search box: it drives the results shown on this page
  const headerSearch = document.querySelector("header.site .hsearch");
  const headerInput = headerSearch.querySelector("input");
  headerInput.removeAttribute("required");
  headerSearch.addEventListener("submit", (ev) => ev.preventDefault());
  let searchTimer;
  headerInput.addEventListener("input", () => {{
    clearTimeout(searchTimer);
    document.body.classList.toggle("searching", !!headerInput.value.trim());
    searchTimer = setTimeout(() => ui.triggerSearch(exactQuery(headerInput.value)), 150);
    tvaLogSearch(headerInput.value, "site");
  }});
  if (q) {{ headerInput.value = q; document.body.classList.add("searching"); }}

  // an artist who has a page in this archive: a card linking to it comes first, above the results, whenever the search is their name
  const artistBox = document.getElementById("artist-hit");
  let artists = null, tokenCount = new Map();
  const fold = (s) => s.normalize("NFD").replace(new RegExp("[" + String.fromCharCode(768) + "-" + String.fromCharCode(879) + "]", "g"), "").toLowerCase().replace(/[^a-z0-9 ]+/g, " ").replace(/ +/g, " ").trim();
  function artistHits(text) {{
    const f = fold(text);
    if (!artists || f.length < 3) return [];
    const qt = f.split(" "), hits = [];
    for (const a of artists) {{
      let best = 0;
      for (const n of [a.n].concat(a.a || [])) {{
        const nf = fold(n), nt = nf.split(" ");
        if (nf === f) best = 3;
        else if (qt.length >= 2 && qt.every((t, i) => nt.some((x) => (i === qt.length - 1 ? x.startsWith(t) : x === t)))) best = Math.max(best, 2);   // "carla gann" while still typing
        else if (qt.length === 1 && qt[0].length >= 4 && nt.includes(qt[0]) && tokenCount.get(qt[0]) === 1) best = Math.max(best, 1);   // a surname (or one-word name) only one artist has
      }}
      if (best) hits.push([best, a]);
    }}
    return hits.sort((x, y) => y[0] - x[0]).slice(0, 3).map((x) => x[1]);
  }}
  function showArtist(text) {{
    if (!artistBox) return;
    artistBox.textContent = "";
    const hits = document.body.classList.contains("searching") ? artistHits(text) : [];
    artistBox.hidden = !hits.length;
    for (const a of hits) {{
      const card = document.createElement("div"); card.className = "artist-card";
      if (a.i) {{ const img = document.createElement("img"); img.src = a.i; img.alt = ""; img.width = 58; img.height = 58; card.appendChild(img); }}
      const body = document.createElement("div"); body.className = "ac-body";
      const line = document.createElement("div"); line.className = "ac-line";
      const nm = document.createElement("a"); nm.className = "ac-name"; nm.href = a.u; nm.textContent = a.n;
      const go = document.createElement("a"); go.className = "ac-go"; go.href = a.u; go.textContent = "View artist page \u2192";
      line.appendChild(nm); line.appendChild(go);
      const sub = document.createElement("span"); sub.className = "ac-sub";
      sub.textContent = [a.l, a.r ? a.r + (a.r === 1 ? " recording" : " recordings") : "", a.m ? a.m + (a.m === 1 ? " mention" : " mentions") : ""].filter(Boolean).join(" \u00b7 ");
      body.appendChild(line); body.appendChild(sub); card.appendChild(body); artistBox.appendChild(card);
    }}
  }}
  fetch("data/artists-search.json").then((r) => (r.ok ? r.json() : [])).then((d) => {{
    artists = d;
    for (const a of d) {{ for (const t of new Set([a.n].concat(a.a || []).flatMap((n) => fold(n).split(" ")))) tokenCount.set(t, (tokenCount.get(t) || 0) + 1); }}
    showArtist(headerInput.value);
  }}).catch(() => {{}});
  headerInput.addEventListener("input", () => showArtist(headerInput.value));

  // Relevance (Pagefind's own default ranking) or newest-first, by each recording's own date_recorded
  // (data-pagefind-sort="date:..." in PAGE_TMPL). Verified live that PagefindUI's `sort` option only takes
  // effect at construction (not a later $$set()), so a change here destroys and rebuilds the whole UI rather
  // than trying to mutate the live one. Per Colin 2026-09-22.
  const sortSelect = document.getElementById("sort-select");
  if (sortSelect) {{
    sortSelect.addEventListener("change", () => {{
      ui.destroy();
      ui = makeUi(sortSelect.value === "date" ? {{ date: "desc" }} : null);
      ui.triggerSearch(exactQuery(headerInput.value));
    }});
  }}
}});

// event delegation: result cards render/re-render as the user types, so a
// single document-level listener beats wiring one per (transient) button
document.addEventListener('click', (e) => {{
  const btn = e.target.closest('.copy-cite');
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  navigator.clipboard.writeText(btn.dataset.citation).then(() => {{
    const original = btn.textContent;
    btn.textContent = 'Copied';
    setTimeout(() => {{ btn.textContent = original; }}, 1500);
  }});
}});
(function () {{   // once the page header has scrolled away, a slim sticky bar with the site title/search keeps the
                   // way home in reach -- same pattern as every other page (see PLAYER_JS's/ARTISTS_PAGE_JS's own
                   // titleBar()); mobile-only in practice, since .stickyheader is hidden outright at min-width:45rem
                   // for the home page (Colin, 23 September 2026: home's mobile view should match every other
                   // page's, tablet/desktop unchanged).
  var bar = document.getElementById('stickytitle'), pageHeader = document.querySelector('header.site');
  function titleBar() {{
    if (!bar || !pageHeader) return;
    var on = pageHeader.getBoundingClientRect().bottom < 0;
    if (on !== bar.classList.contains('on')) {{
      bar.classList.toggle('on', on);
      document.documentElement.style.setProperty('--title-h', on ? bar.offsetHeight + 'px' : '0px');
    }}
  }}
  titleBar(); window.addEventListener('scroll', titleBar, {{ passive: true }}); window.addEventListener('resize', titleBar);
}})();
(function () {{   // tablet/desktop only: the search box (.hright) should be exactly as wide as the title text
                   // above it, not a fixed rem cap that only approximates it -- per Colin 2026-09-23 ("the search
                   // box ... should be the same width as the logo").
  var title = document.querySelector('header.site .wrap h1.sitetitle strong'), hright = document.querySelector('header.site .hright');
  function syncWidth() {{
    if (!title || !hright) return;
    if (window.innerWidth < 720) {{ hright.style.width = ''; return; }}
    var w = title.getBoundingClientRect().width;
    if (w) hright.style.width = w + 'px';
  }}
  syncWidth(); window.addEventListener('resize', syncWidth);
}})();
</script>
</main>
</body>
</html>
"""



def person_key(name):
    s = unicodedata.normalize("NFKD", re.sub(r"\s*\([^)]*\)", "", name or "")).encode("ascii", "ignore").decode().lower()
    s = re.split(r"\s*/\s*", s)[0]
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", s)).strip()


NO_ARTIST_PAGE = {"chatgpt",       # a voice heard in a recording that is not a person with an artist page
                  "james dawson",  # asked not to be listed (Colin 2026-12-14): transcripts keep his words, no artist page or links
                  "sue beyer"}     # asked to be removed (Colin 2026-12-24): no artist page or links; never re-add


def clean_credits(credits):
    """Exhibition credit lines without repeats. The exhibition pages carry most captions twice (once under the image, once in
    the text), sometimes with a stray "unframed framed." (the image toggle's labels), a doubled full stop or other punctuation;
    those copies showed as duplicate artworks on artist pages (Colin 2026-12-14, Cynthia Beth Rubin's page)."""
    out, seen = [], set()
    for c in credits or []:
        c = re.sub(r"\s*\bunframed\s+framed\.?\s*$", "", c.strip(), flags=re.I)
        c = re.sub(r"\.{2,}$", ".", re.sub(r"\s+", " ", c)).strip()
        if c and c[-1] not in ".!?\")": c += "."
        c = re.sub(r"\s+,", ",", c)
        work = re.match(r"(.+?),\s*((?:19|20)\d\d)", c)      # same artist, title and year = the same artwork, whatever the wording after it
        key = re.sub(r"[^0-9a-z]+", "", (work.group(1) + work.group(2) if work else c).lower())
        if c and key not in seen:
            seen.add(key); out.append(c)
    return out


PARIS_PAGES = {}     # archive artist id -> their page on techspressionism.com/paris/ (data/paris-show.json "artist_pages")


def add_paris_show(exhibitions):
    """The Paris show (data/paris-show.json, Colin 2026-12-17): it has no WordPress artist list that build-people.py reads,
    so it is merged here. Gallery artists get their group and dates, reel artists a line saying their work is in the
    exhibition video reel screened at the show. Listed first: it is the newest show."""
    path = ROOT / "data" / "paris-show.json"
    if not path.exists():
        return
    show = json.loads(path.read_text())
    slug_ = show["slug"]
    exhibitions[slug_] = {"label": show["label"], "url": show["url"], "reel_video": "", "n_artists": 0}
    for pid, page in show.get("artist_pages", {}).items():     # featured artists' own Paris pages (Colin 2026-12-28)
        PARIS_PAGES[pid] = show["url"].rstrip("/") + f"/{page}/"
    credits = {}
    for group, g in show["groups"].items():
        for n in g["artists"]:
            credits.setdefault(n, []).append(f"Gallery exhibition, {group}: {g['dates']}")
    for n in show["reel"]["artists"]:
        credits.setdefault(n, []).append(f"Work in the exhibition video reel, screened at the show: {show['reel']['dates']}")
    missing = []
    for n, lines in credits.items():
        p = PERSON_BY_NORM.get(person_key(show.get("aliases", {}).get(n, n)))
        if p is None:
            missing.append(n)
            continue
        as_ = show.get("credit_as", {}).get(p["name"])
        if as_:
            lines = [ln.replace("video reel,", f"video reel (as {as_}),") for ln in lines]
        p["exhibitions"] = {slug_: lines, **{k: v for k, v in p["exhibitions"].items() if k != slug_}}
        p.setdefault("paris_role", "gallery" if any(ln.startswith("Gallery") for ln in lines) else "reel")
        exhibitions[slug_]["n_artists"] += 1
    print(f"Paris show: {exhibitions[slug_]['n_artists']} of {len(credits)} artists matched in the directory "
          f"({len(missing)} not in it: they have no artist page)")


def load_people(corpus):
    """People from data/people.json plus what the recordings say about them: where they speak (identified
    speaker only) and where others name them (whole full name, in a passage whose speaker is identified)."""
    global PEOPLE, PERSON_BY_NORM, ARTIST_COUNT
    path = ROOT / "data" / "people.json"
    if not path.exists():
        return
    data = json.loads(path.read_text())
    PEOPLE = data["people"]
    exhibitions = data["exhibitions"]
    status = json.loads((ROOT / "data" / "link-status.json").read_text()) if (ROOT / "data" / "link-status.json").exists() else {}
    overrides = ROOT / "data" / "artist-location-overrides.json"   # "City, ST, USA" / "City, PR, Canada" (Colin 2026-12-10)
    locs = json.loads(overrides.read_text()).get("locations", {}) if overrides.exists() else {}
    PERSON_BY_NORM.clear()
    for p in PEOPLE:
        if p.get("id") in locs:
            p["location"] = locs[p["id"]]
        p["exhibition_labels"] = exhibitions
        p["speaks"], p["mentions"], p["interviews"] = {}, [], []
        for n in [p["name"]] + p.get("aliases", []):
            k = person_key(n)
            if k and k not in PERSON_BY_NORM:
                PERSON_BY_NORM[k] = p
    for p in PEOPLE:       # then under the spelling the transcripts use (data/speaker_aliases.json), when nobody has it yet: Index "Beau Tardy Artist" = speaker "Beau Tardy"
        for n in [p["name"]] + p.get("aliases", []):
            k = person_key(lib_speakers.canonical_name(n) or "")
            if k and k not in PERSON_BY_NORM:
                PERSON_BY_NORM[k] = p
        for kind in list(p["links"]):               # links found broken or parked are left out (listed in review/broken-links.csv)
            p["links"][kind] = [u for u in p["links"][kind] if status.get(u, {}).get("status") not in ("broken", "parked")]
    add_paris_show(exhibitions)
    # who has an interview video of their own (the person interviewed, not the interviewer)
    for ent in corpus:
        who = ent.get("interviewee") if ent.get("type") == "interview" else None
        p = PERSON_BY_NORM.get(person_key(who)) if who else None
        if p is not None:
            p["interviews"].append(ent)
    for p in PEOPLE:
        p["interviews"].sort(key=lambda en: (en.get("date_recorded") or "", en["number"]))
    # where people speak
    for ent in corpus:
        for seg in ent["segments"]:
            sp = seg.get("speaker")
            if not sp or is_not_speaker(sp):
                continue
            # a joint label ("A & B", "A / B and C") counts for each of the people it names (lib_speakers DUOS)
            for who in lib_speakers.DUOS.get(re.sub(r"\s+", " ", sp).strip().lower()) or [sp]:
                p = PERSON_BY_NORM.get(person_key(who))
                if p is None or person_key(who) in NO_ARTIST_PAGE:
                    continue
                key = (ent.get("type", "salon"), ent["number"])
                r = p["speaks"].setdefault(key, {"ent": ent, "turns": 0, "words": 0, "first": seg["start"], "first_text": seg["text"], "quote_at": None, "quote_text": None, "longest": (0, None, None)})
                r["turns"] += 1
                nw = len(seg["text"].split())
                r["words"] += nw
                if seg["start"] < r["first"]:
                    r["first"], r["first_text"] = seg["start"], seg["text"]
                # the quote: their earliest turn that says something (12+ words), else their longest; a bare fragment such as
                # "3 retrograde." or "Thank you." is never quoted (Colin 2026-12-18, Cristina Ballesteros, Salon 112)
                if nw >= 12 and (r["quote_at"] is None or seg["start"] < r["quote_at"]):
                    r["quote_at"], r["quote_text"] = seg["start"], seg["text"]
                if nw > r["longest"][0]:
                    r["longest"] = (nw, seg["start"], seg["text"])
    # where others name them
    names = {}
    for p in PEOPLE:
        for n in [p["name"]] + p.get("aliases", []):
            if person_key(n) in NO_ARTIST_PAGE:
                continue
            if (len(n.split()) >= 2 and len(n) >= 6 and "/" not in n) or lib_voicehints.distinctive_handle(n):     # a full name, or a distinctive handle such as ScoJo
                names.setdefault(n.lower(), p)
    if names:
        rx = re.compile(r"(?<![\w])(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?![\w])", re.I)
        for ent in corpus:
            for seg in ent["segments"]:
                sp = seg.get("speaker")
                if not sp or is_not_speaker(sp):
                    continue
                st = seg.get("sentence_times") or []
                turn_spans, turn_at = [], {}      # every sentence of the whole turn, so a short one can take its neighbours from the next paragraph too
                for k_, para_ in enumerate(seg["text"].split("\n\n")):
                    for i_, sp_ in enumerate(split_sentences(para_)):
                        turn_at[(k_, i_)] = len(turn_spans); turn_spans.append(sp_)
                for k, para in enumerate(seg["text"].split("\n\n")):
                    if not rx.search(para):
                        continue
                    spans = split_sentences(para)
                    times = st[k] if k < len(st) and len(st[k]) == len(spans) else None
                    for i, (a, z, txt) in enumerate(spans):
                        for m in rx.finditer(txt):
                            p = names[m.group(1).lower()]
                            if PERSON_BY_NORM.get(person_key(sp)) is p:
                                continue
                            tm = (times[i] if times else (seg.get("para_starts") or [seg["start"]])[k] or seg["start"])
                            if not any(x[3] == tm and x[0] is ent for x in p["mentions"]):
                                p["mentions"].append((ent, sp, txt, tm, turn_spans, turn_at.get((k, i), 0)))      # the paragraph's sentences + this one's index: short sentences get their neighbours on the artist page
    ARTIST_COUNT = sum(1 for p in PEOPLE if p["speaks"] or p["mentions"])
    for p in PEOPLE:
        p["heard"] = bool(p["speaks"] or p["mentions"])
    LISTED[:] = [p for p in PEOPLE if p["heard"]]


def person_link(name):
    p = PERSON_BY_NORM.get(person_key(name))
    return f"artist-{p['id']}.html" if p and p.get("heard") else ""


def participant_name(name, css_class=""):
    """A participant's name in the Participants list: a link to their artist page when they have one."""
    href = person_link(name)
    cls = f' class="{css_class}"' if css_class else ""
    return f'<a{cls} href="{href}">{e(name)}</a>' if href else e(name)


def yt_moment(ent, seconds):
    """A YouTube address at the second (one second early)."""
    return f"{ent['url']}&t={max(0, int(seconds) - 1)}s"


def watch_pill(href, seconds, label="WATCH"):
    return (f'<a class="pill pill-watch" href="{e(href)}" target="_blank" rel="noopener">'
            f'<span class="watch-word">{label}</span>{PILL_SVG}{pill_time(seconds)}</a>')


def archive_moment_pill(ent, seconds):
    """WATCH on an artist page: the archive's own recording page at that moment (transcript open, video cued there),
    not a YouTube tab -- Colin 2026-09-23. ?watch=1&at=SECONDS is handled by the recording page's script."""
    slug_ = f"{ent.get('type', 'salon')}-{int(ent['number']):03d}"
    return (f'<a class="pill pill-watch" href="{slug_}.html?watch=1&amp;at={max(0, int(seconds))}">'
            f'<span class="watch-word">WATCH</span>{PILL_SVG}{pill_time(seconds)}</a>')


def portrait_figure(p):
    """The artist's black-and-white square headshot, a still from a recording in this archive (data/artist-portraits.json,
    made by scripts/make-portraits.py), with a very small caption linking to that moment of the public recording and
    the licence (Colin 2026-11-21)."""
    pr = PORTRAITS.get(p["id"])
    if not pr or not (PORTRAIT_DIR / pr["file"]).exists():
        return ""
    (SITE_DIR / "artist-images").mkdir(exist_ok=True)
    shutil.copy2(PORTRAIT_DIR / pr["file"], SITE_DIR / "artist-images" / f'portrait-{pr["file"]}')
    if pr.get("credit"):   # a portrait the artist supplied, credited to its photographer (Joseph Nechvatal, Colin 2026-12-15)
        return (f'<figure class="person-portrait"><img src="artist-images/portrait-{e(pr["file"])}" width="{PORTRAIT_W}" height="{PORTRAIT_H}" '
                f'alt="Black-and-white portrait of {e(p["name"])}, photo by {e(pr["credit"])}">'
                f'<figcaption>{e(p["name"])}. Photo: {e(pr["credit"])}</figcaption></figure>')
    en = next((x for x in NAV_CORPUS if slug(x) == pr["recording"]), None)
    if en is None:
        return ""
    t = None if pr.get("t") is None else max(0, int(pr["t"]))   # t null = exact moment unknown: no "at" time (Victor Acevedo, Colin 2026-12-12)
    href = f"https://www.youtube.com/watch?v={en['video_id']}" + (f"&t={t}s" if t is not None else "")
    lic_url = SITE_CONFIG.get("license_url") or "https://creativecommons.org/licenses/by/4.0/"
    lic = SITE_CONFIG.get("license_name") or "CC BY 4.0"
    # Wikimedia Commons attribution style (author, licence, "via" source), with the exact watch moment so the still can be cited
    cap = (f'{e(p["name"])}, still from <a href="{e(href)}" target="_blank" rel="noopener">{e(series_name(en))} '
           f'({e(fmt_date(en.get("date_recorded")))}){" at " + pill_time(t) if t is not None else ""}</a>. '
           f'{e(SITE_CONFIG.get("organization_name") or "Techspressionism")}, '
           f'<a href="{e(lic_url)}" target="_blank" rel="noopener">{e(lic)}</a>, via YouTube')
    return (f'<figure class="person-portrait"><img src="artist-images/portrait-{e(pr["file"])}" width="{PORTRAIT_W}" height="{PORTRAIT_H}" '
            f'alt="Black-and-white portrait of {e(p["name"])}, still from {e(series_name(en))} ({e((en.get("date_recorded") or "")[:4])})">'
            f'<figcaption>{cap}</figcaption></figure>')


PORTRAIT_SLOT = "<!--ts-portrait-slot-->"
# on a phone the artist's name stays on one line: shrink its font until it fits; desktop untouched (Colin 2026-12-12)
NAME_FIT_JS = ("<script>(function(){var h=document.currentScript.parentNode.querySelector('h1');if(!h)return;"
               "function f(){h.style.fontSize='';h.style.whiteSpace='';if(!window.matchMedia('(max-width:640px)').matches)return;"
               "h.style.whiteSpace='nowrap';var w=h.clientWidth,s=h.scrollWidth;"
               "if(s>w){var z=parseFloat(getComputedStyle(h).fontSize);h.style.fontSize=(Math.floor(z*w/s*0.97*10)/10)+'px';}}"
               "f();window.addEventListener('resize',f);if(document.fonts&&document.fonts.ready)document.fonts.ready.then(f);})();</script>")


def build_person_page(p, variant=False):
    """variant=True: the page as it looks once a portrait is published from the review tool on the site (the ts-portraits
    plugin): no Wikipedia picture, and a slot the plugin fills with the approved headshot and its caption."""
    labels = p["exhibition_labels"]
    def count_link(n, one, many, anchor):
        return f'<a href="#{anchor}">{n:,} {one if n == 1 else many}</a>'
    profile = p.get("ts_profile") if p.get("ts_profile") and link_ok(p["ts_profile"]) else ""
    # every profile on techspressionism.com is a page of the Southampton exhibition, so the link sits under that show
    exhibitions = dict(p["exhibitions"])
    if profile and "southampton" not in exhibitions:
        exhibitions["southampton"] = []
    facts = []
    if p["speaks"]:
        facts.append(count_link(len(p["speaks"]), "recording", "recordings", "recordings"))
        facts.append(count_link(sum(r["turns"] for r in p["speaks"].values()), "time speaking", "times speaking", "recordings"))
    if p["mentions"]:
        facts.append(count_link(len(p["mentions"]), "mention", "mentions", "mentions"))
    if exhibitions:
        facts.append(count_link(len(exhibitions), "exhibition", "exhibitions", "exhibitions"))
    facts_html = ' <span class="fsep">/</span> '.join(facts)
    if p["speaks"] and len(facts) > 2:   # the slash after "times speaking": on a phone it becomes a line break (Colin 2026-12-12)
        facts_html = ' <span class="fsep">/</span> '.join(facts[:2]) + ' <span class="fsep fsep-brk">/</span> ' + ' <span class="fsep">/</span> '.join(facts[2:])
    links = []
    for k, en in enumerate(p["interviews"]):
        many = f" ({e(fmt_date(en.get('date_recorded')))})" if len(p["interviews"]) > 1 else ""
        links.append(f'<a href="{en.get("type", "interview")}-{int(en["number"]):03d}.html">Artist Interview{many} &#8599;</a>')   # the interview's page in this archive
    if p["id"] in PIONEERS.get("ids", []):     # two-way link with the Pioneers page (Colin 2026-12-13)
        links.append(f'<a href="{e(PIONEERS["page"])}#{e(p["id"])}">Pioneers &#8599;</a>')
    if PARIS_PAGES.get(p["id"]):               # their featured-artist page for the Paris show (Colin 2026-12-28)
        links.append(f'<a href="{e(PARIS_PAGES[p["id"]])}" target="_blank" rel="noopener">Paris 2027 &#8599;</a>')
    for kind, text in (("website", "Website"), ("instagram", "Instagram"), ("wikipedia", "Wikipedia"), ("nft", "NFT"), ("twitter", "Twitter")):
        for u in p["links"].get(kind, [])[:2]:
            links.append(f'<a href="{e(u)}" target="_blank" rel="noopener">{text} &#8599;</a>')
    parts = []
    portrait = PORTRAIT_SLOT if variant else portrait_figure(p)
    artwork = []
    work = SOUTHAMPTON_ART.get(p["id"])
    if work and (SOUTHAMPTON_ART_DIR / work["file"]).exists():    # their work in the Southampton show, linked to its exhibition page
        (SITE_DIR / "artist-images").mkdir(exist_ok=True)
        shutil.copy2(SOUTHAMPTON_ART_DIR / work["file"], SITE_DIR / "artist-images" / f'art-{work["file"]}')
        w_, h_ = jpeg_size(SOUTHAMPTON_ART_DIR / work["file"]) or (1200, 1200)
        cap_ = work.get("caption") or ""
        artwork.append(f'<figure class="person-artwork"><a href="{e(work["profile"])}" target="_blank" rel="noopener">'
                       f'<img src="artist-images/art-{e(work["file"])}" width="{w_}" height="{h_}" alt="{e(cap_ or "Work by " + p["name"])}"></a>'
                       + (f'<figcaption>{e(cap_)}</figcaption>' if cap_ else '') + '</figure>')
    pa = PIONEERS.get("art", {}).get(p["id"])
    if pa and pa.get("archive") and (PIONEERS_ART_DIR / pa["archive"]["file"]).exists():      # the artist chose a different (current) work for the archive page; the Pioneers card keeps its own (Annette Weintraub, Colin 2026-12-16)
        pa = dict(pa["archive"], link=False)
    if (not artwork or (pa or {}).get("extra")) and pa and (PIONEERS_ART_DIR / pa["file"]).exists():   # "extra": shown alongside existing artwork (earliest work, Colin 2026-12-13)   # no Southampton work: the Pioneers card image (Colin 2026-12-13)
        (SITE_DIR / "artist-images").mkdir(exist_ok=True)
        shutil.copy2(PIONEERS_ART_DIR / pa["file"], SITE_DIR / "artist-images" / f'pioneer-art-{pa["file"]}')
        w_, h_ = jpeg_size(PIONEERS_ART_DIR / pa["file"]) or (1200, 1200)
        img_ = f'<img src="artist-images/pioneer-art-{e(pa["file"])}" width="{w_}" height="{h_}" alt="{e(pa.get("caption") or "Work by " + p["name"])}">'
        artwork.append('<figure class="person-artwork">' + (f'<a href="{e(PIONEERS["page"])}#{e(p["id"])}">{img_}</a>' if pa.get("link", True) else img_)
                       + (f'<figcaption>{e(pa["caption"])}</figcaption>' if pa.get("caption") else '') + '</figure>')
    if not portrait:                   # no headshot: the Southampton artwork stays at the top, as before
        parts += artwork
        artwork = []
    head_at = len(parts)
    parts.append(f'<h1>{e(p["name"])}</h1>')
    born = WIKI_BIRTHS.get(p["id"])
    if born and (born.get("year") or born.get("place")):
        parts.append(f'<p class="born">Born {e(", ".join(x for x in (born.get("year"), born.get("place")) if x))}</p>')
    if p.get("location"):
        parts.append(f'<p class="where">{e(p["location"])}</p>')
    if p.get("aliases"):
        parts.append(f'<p class="where">Also appears as {e(", ".join(p["aliases"]))}</p>')
    if portrait:                       # name, birth and location as one block: on a phone it is centred, its lines sharing the name's left edge (Colin 2026-12-12); no style of its own on desktop
        parts[head_at:] = ['<div class="person-name">' + "".join(parts[head_at:]) + NAME_FIT_JS + '</div>']
    if links:
        parts.append(f'<p class="links">{"".join(links)}</p>')
    if facts_html:
        parts.append(f'<p class="facts">{facts_html}</p>')
    if portrait:                       # headshot on the left, name and details in a block to its right (Colin 2026-11-22)
        parts[head_at:] = ['<div class="person-head">' + portrait + '<div class="person-info">' + "".join(parts[head_at:]) + '</div></div>']
    wiki = WIKI.get(p["id"])
    mine = ARTIST_PROFILES.get(p["id"])
    if mine and mine.get("bio"):      # the artist's own words (approved by the archive's editor), credited as such
        paras_m = "".join(f"<p>{e(t)}</p>" for t in mine["bio"].split("\n") if t.strip())
        parts.append(f'<section class="about-artist" data-pagefind-ignore><h2>About this artist</h2>{paras_m}'
                     f'<p class="note wiki-credit">{e(mine.get("credit") or "Written by the artist.")}</p></section>')
    elif wiki and wiki.get("text"):      # "About this artist": Wikipedia's introduction, no links, credited with the retrieval date (Colin 2026-09-24)
        when = datetime.date.fromisoformat(wiki["retrieved"])
        paras_w = "".join(f"<p>{e(t)}</p>" for t in wiki["text"].split("\n\n") if t.strip())
        parts.append(f'<section class="about-artist" data-pagefind-ignore><h2>About this artist</h2>{paras_w}'
                     f'<p class="note wiki-credit">Source: <a href="{e(wiki["url"])}" target="_blank" rel="noopener">Wikipedia, &ldquo;{e(wiki["title"])}&rdquo;</a>, '
                     f'text available under <a href="https://creativecommons.org/licenses/by-sa/4.0/" target="_blank" rel="noopener">CC BY-SA 4.0</a>. '
                     f'Retrieved {when.day} {when.strftime("%B %Y")}.</p></section>')
    parts += artwork                   # with a headshot on top, the artwork comes after the name, details and "About this artist", centred (Colin 2026-11-22)
    if exhibitions:
        rows = []
        for slug, credits in exhibitions.items():
            info = labels.get(slug, {})
            title = e(info.get("label", slug.title()))
            link = (f'<a href="{e(info.get("url", "#"))}" target="_blank" rel="noopener">{title}</a>'
                    if link_ok(info.get("url", "")) else title)
            sub = "".join(f'<span class="sub">{e(c)}</span><br>' for c in clean_credits(credits)[:3])
            if slug == "paris" and PARIS_PAGES.get(p["id"]):
                sub += f'<span class="sub"><a href="{e(PARIS_PAGES[p["id"]])}" target="_blank" rel="noopener">Exhibition artist page &#8599;</a></span><br>'
            if slug == "southampton" and profile:
                sub += f'<span class="sub"><a href="{e(profile)}" target="_blank" rel="noopener">Exhibition artist profile &#8599;</a></span><br>'
            reel = [r for r in p["reels"] if r["exhibition"] == slug]
            pills = "".join(watch_pill(f"https://www.youtube.com/watch?v={r['video']}&t={max(0, r['t'] - 1)}s", r["t"], "Watch on YouTube") for r in reel[:1])
            rows.append(f'<li class="rowitem"><div><strong>{link}</strong><br>{sub}</div>{pills}</li>')
        parts.append('<h2 id="exhibitions">Exhibitions and collaborations</h2><ul>' + "".join(rows) + '</ul>'
                     '<p class="note">From the exhibition pages on techspressionism.com. "Watch on YouTube" opens the exhibition reel at this artist\'s entry (a separate video from the archive recordings, so it opens on YouTube itself).</p>')
    if p["speaks"]:
        items = sorted(p["speaks"].values(), key=lambda r: (r["ent"].get("date_recorded") or "", r["ent"]["number"]), reverse=True)
        def first_sentence(text, cap=320, min_len=20):      # min_len in WORDS (Colin 2026-12-18: full sentences, about 20 words)
            # enough of the turn the WATCH button opens to give real context (Colin, 28 Sep 2026: a lone short
            # sentence like "Great." or "Thank you, Michael." reads as no quote at all) -- keep adding sentences
            # while the quote so far is under min_len, up to cap; a run-on with no punctuation is cut at a word boundary
            para = re.sub(r"_([^_]+)_", r"\1", " ".join((text or "").split("\n\n"))).strip()      # the whole turn, so a short first paragraph continues into the next
            spans = split_sentences(para)
            if not spans:
                sent = para
            else:
                sent = spans[0][2]
                for _s0, _e0, more in spans[1:]:
                    if len(sent.split()) >= min_len or len(sent) + len(more) > cap:
                        break
                    sent = sent + " " + more
            if len(sent) > cap:
                cut = sent.rfind(" ", 0, cap)
                sent = sent[:cut if cut > 0 else cap].rstrip(" ,;:") + " \u2026"
            return sent
        def row(r):
            en = r["ent"]
            slug_ = f"{en.get('type', 'salon')}-{int(en['number']):03d}"
            q_text = r.get("quote_text") or r["longest"][2]
            q_at = r.get("quote_at") if r.get("quote_text") else r["longest"][1]
            quote = first_sentence(q_text)
            if len(re.sub(r"[^A-Za-z]", "", quote or "")) < 25:      # still a fragment: no quote rather than a meaningless one
                quote, q_at = "", r["first"]
            quote_html = f'<br>&ldquo;{e(quote)}&rdquo;' if quote else ""
            title = en.get("session_title") or ""
            return (f'<li class="rowitem"><div><a href="{slug_}.html"><strong>{e(label(en))}</strong></a> &middot; {e(fmt_date(en.get("date_recorded")))}'
                    f'<br><span class="sub">{e(title)}{" &middot; " if title else ""}spoke {r["turns"]} time{"s" if r["turns"] != 1 else ""}</span>{quote_html}</div>'
                    f'{archive_moment_pill(en, q_at)}</li>')      # WATCH opens the turn that is quoted
        first, rest = items[:3], items[3:]
        more = f'<details><summary>Show {len(rest)} more recordings</summary><ul>{"".join(row(r) for r in rest)}</ul></details>' if rest else ""
        parts.append(f'<h2 id="recordings">Speaking in the archive</h2><ul>{"".join(row(r) for r in first)}</ul>{more}'
                     '<p class="note">Newest first. WATCH opens that recording here in the archive, at the turn quoted.</p>')
    if p["mentions"]:
        ms = sorted(p["mentions"], key=lambda m: (m[0].get("date_recorded") or "", m[3]), reverse=True)
        name_rx = re.compile("|".join(re.escape(n) for n in sorted([p["name"]] + p.get("aliases", []), key=len, reverse=True)), re.I)
        def snippet(txt, spans, k, min_len=20, cap=420, runon=600, span=250):      # min_len in WORDS (Colin 2026-12-18)
            # the full sentence that names them, never a fixed-length window (Colin 2026-12-14, after Roz Dimon found the short
            # mentions hard to follow: "it should be the full sentence containing the search term"). A sentence that is still
            # very short or broken ("Roz Dimon, she actually came up with.") takes a neighbouring sentence, whole, until it
            # reads as a passage: the next one when it trails off ("...signed on to give..."), otherwise the one before first.
            # Speech recognition sometimes runs for minutes with no full stop; such a "sentence" (over runon characters) is
            # still shown as a wide window around the name, cut at word boundaries.
            if spans and k is not None and k < len(spans):
                lo = hi = k
                def size(l, h): return sum(len(spans[j][2]) + 1 for j in range(l, h + 1))
                def nwords(l, h): return sum(len(spans[j][2].split()) for j in range(l, h + 1))
                trails = spans[k][2].rstrip("\"'\u201d\u2019)]").endswith(("\u2026", "..."))
                while nwords(lo, hi) < min_len:
                    nxt = hi + 1 < len(spans) and size(lo, hi + 1) <= cap
                    prv = lo > 0 and size(lo - 1, hi) <= cap
                    if nxt:      # the next sentence first, then the one before (Colin 2026-12-18)
                        hi += 1
                    elif prv:
                        lo -= 1
                    else:
                        break
                txt = " ".join(spans[j][2] for j in range(lo, hi + 1))
            if len(txt) <= runon:
                return txt
            m = name_rx.search(txt)
            if not m:
                return txt[:runon].rsplit(" ", 1)[0] + " \u2026"
            a, b = max(0, m.start() - span), min(len(txt), m.end() + span)
            if a > 0:
                q = txt.find(" ", a)
                a = q + 1 if 0 <= q < m.start() else m.start()
            if b < len(txt):
                q = txt.rfind(" ", m.end(), b)
                b = q if q > m.end() else m.end()
            return ("\u2026 " if a > 0 else "") + txt[a:b].strip() + (" \u2026" if b < len(txt) else "")
        def mrow(m):
            en, sp, txt, tm = m[:4]
            txt = snippet(txt, *(m[4:6] if len(m) >= 6 else (None, None)))
            body = e(re.sub(name_rx, lambda x: "\x00" + x.group(0) + "\x01", txt)).replace("\x00", "<mark>").replace("\x01", "</mark>")
            return (f'<li class="rowitem"><div>&ldquo;{body}&rdquo;<br><span class="sub">{e(sp)} &middot; {e(label(en))} &middot; '
                    f'{e(fmt_date(en.get("date_recorded")))}</span></div>{archive_moment_pill(en, tm)}</li>')
        first, rest = ms[:3], ms[3:60]
        more = f'<details><summary>Show {len(rest)} more</summary><ul>{"".join(mrow(m) for m in rest)}</ul></details>' if rest else ""
        parts.append(f'<h2 id="mentions">Mentioned by others</h2><ul>{"".join(mrow(m) for m in first)}</ul>{more}'
                     f'<p class="note">Passages where a speaker names them in full ({len(ms)} in all, newest first). Only passages with an identified speaker are shown.</p>')
    if not (p["speaks"] or p["mentions"] or exhibitions):
        parts.append('<p class="note">Nothing from the recordings yet. The details above come from the artist index on techspressionism.com.</p>')
    body = "\n".join(parts)
    img = (wiki or {}).get("image")
    up = (ROOT / "assets" / "artist-uploads" / mine["image"]) if mine and mine.get("image") else None
    if up and up.exists():                 # a picture the artist sent (approved by the archive's editor)
        shutil.copy2(up, SITE_DIR / "artist-images" / up.name)
        w_, h_ = (jpeg_size(up) or (640, 640)) if up.suffix == ".jpg" else (640, 640)
        photo = (f'<aside class="person-photo"><figure><img src="artist-images/{e(up.name)}" width="{w_}" height="{h_}" alt="Picture of {e(p["name"])}" loading="lazy">'
                 f'<figcaption>Picture provided by the artist</figcaption></figure></aside>')
        body = f'<div class="person-cols has-photo">{photo}<div class="person-main">\n{body}\n</div></div>'
    elif portrait:
        pass                           # the headshot replaces the Wikipedia picture (Colin 2026-11-21)
    elif img and (lib_wikipedia.IMG_DIR / f"{p['id']}.jpg").exists():      # a freely licensed Wikipedia picture: left column on desktop, on top on a phone
        w_, h_ = jpeg_size(lib_wikipedia.IMG_DIR / f"{p['id']}.jpg") or (640, 640)
        author = re.sub(r"\s+", " ", img.get("author") or "").strip()
        author = (author[:117].rstrip() + "…") if len(author) > 120 else author
        lic = f'<a href="{e(img["license_url"])}" target="_blank" rel="noopener">{e(img["license"])}</a>' if img.get("license_url") else e(img["license"])
        cap = (f'{e(author) + ", " if author else ""}{lic}, via '
               f'<a href="{e(img["page"])}" target="_blank" rel="noopener">Wikimedia Commons</a>')
        photo = (f'<aside class="person-photo"><figure><img src="artist-images/{e(p["id"])}.jpg" width="{w_}" height="{h_}" '
                 f'alt="Picture from the Wikipedia article on {e(p["name"])}" loading="lazy"><figcaption>{cap}</figcaption></figure></aside>')
        body = f'<div class="person-cols has-photo">{photo}<div class="person-main">\n{body}\n</div></div>'
    head = build_header(NAV_CORPUS, "Artist")
    return (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<title>{e(p["name"])} · Techspressionism Video Archive</title>\n{FONT_LINKS}\n<link rel="stylesheet" href="style.css">\n'
            f'<script>document.documentElement.className+=" js"</script>\n</head>\n<body class="person-page">\n{head}\n<main class="person">\n{body}\n</main>\n</body>\n</html>\n')


PERSON_CSS = """
main.person { max-width:52rem; }
main.person:has(.person-cols.has-photo) { max-width:66rem; }   /* room for the picture column */
.person-photo figure { margin:0 0 1.2rem; }
.person-photo img { display:block; width:100%; height:auto; border-radius:.3rem; }
@media (max-width:47.99rem) { .person-photo img { width:auto; max-width:100%; max-height:20rem; } }   /* a phone: the picture on top, but not taller than a screenful */
.person-photo figcaption { margin-top:.4rem; font-size:.75rem; line-height:1.35; color:var(--muted); overflow-wrap:anywhere; }
.person-photo figcaption a { color:inherit; text-decoration:underline; }
@media (min-width:48rem) { .person-cols.has-photo { display:grid; grid-template-columns:15rem minmax(0,1fr); gap:2.2rem; align-items:start; }
@media (min-width:64rem) { .person-cols.has-photo { gap:4.5rem; grid-template-columns:16rem minmax(0,1fr); } }   /* desktop: a wider gutter between the picture and the text (Colin 2026-09-24) */ .person-photo { position:sticky; top:1rem; } }   /* left column on tablet and desktop; on a phone the picture simply comes first, above the details */
.about-artist p { margin:0 0 .7rem; line-height:1.55; }
.about-artist .wiki-credit { margin-top:.2rem; }
main.person.category { max-width:84rem; }   /* wider: the category pages' two-column featured+list grid needs the room the plain person/about layout doesn't */
.person h1 { margin:.2rem 0 .1rem; font-size:2.2rem; }
.person-portrait { margin:0 0 1.1rem; width:14rem; max-width:62vw; }   /* the headshot: first on the page, flush with the text's left edge */
.person-portrait img { display:block; width:100%; height:auto; aspect-ratio:1/1; }
.person-portrait figcaption { margin-top:.35rem; font-size:.6rem; line-height:1.3; color:var(--muted); }   /* a small photo caption, well under body size */
.person-portrait figcaption a { color:inherit; text-decoration:underline; }
.person-artwork { margin:0 0 1.2rem; }
.person-artwork img { display:block; max-width:100%; width:auto; height:auto; max-height:34rem; }
.person-artwork figcaption { margin-top:.4rem; font-size:.75rem; line-height:1.35; color:var(--muted); }
.person-head { display:flex; align-items:flex-start; gap:1.6rem; margin:0 0 1.6rem; }   /* headshot left, name and details right (Colin 2026-11-22) */
.person-head .person-portrait { flex:0 0 auto; margin:0; }
.person-info { flex:1 1 auto; min-width:0; }
.person-info h1 { margin-top:0; }
.person-info .facts { margin-bottom:0; }
.person-head ~ .person-artwork { text-align:center; }
.person-head ~ .person-artwork img { margin:0 auto; }
@media (max-width:640px) { .person-head { display:block; } .person-head .person-portrait { margin:0 auto 1.1rem; } .person-head .person-portrait figcaption { text-align:center; } .person-head .person-name { text-align:center; } .person-head .links { justify-content:center; } .person-head .facts { text-align:center; } .person-head .facts .fsep-brk { display:block; height:0; margin:0; overflow:hidden; } }   /* a phone: headshot, caption, name (one line, see NAME_FIT_JS), location, links and counts centred; counts break after "times speaking"; desktop unchanged (Colin 2026-12-12) */
.person .born { margin:0 0 .2rem; }
.person .where { color:var(--muted); margin:0 0 .8rem; }
.person .links { display:flex; flex-wrap:wrap; gap:.4rem 1.4rem; margin:0 0 1.5rem; }
.person h2 { font-size:1.25rem; margin:2rem 0 .6rem; border-top:1px solid var(--accent); padding-top:1rem; }
.person p.facts { margin:.4rem 0 0; font-size:1.1rem; }   /* one line, slash-separated, per Colin -- was a stacked bulleted list */
.person p.facts .fsep { color:var(--muted); margin:0 .15em; }
.artists-page { max-width:52rem; margin:0 auto; }   /* narrower than main.person.category's 84rem (which exists for the OTHER category pages' two-column featured+list grid -- Artists doesn't use that layout at all), matching individual artist pages' own width so the list's names aren't flush to the edge, per Colin 2026-09-22 */
.artists-head { margin-bottom:.8rem; text-align:center; }   /* centered above the search box, red rule below removed, per Colin 2026-09-22 (was left-aligned + a red rule + far more padding/margin, back when the rule needed the breathing room); scoped to the Artists category page only, individual artist pages untouched */
.artists-head p.d { margin:0; }   /* the count line's own default <p> margin (1em top+bottom) was the real gap under "Artists" -- per Colin 2026-09-22 */
.person h2[id] { scroll-margin-top:1rem; }
.person ul { list-style:none; padding:0; margin:0; }
.rowitem { display:flex; gap:1rem; align-items:center; justify-content:space-between; padding:.7rem 0; border-bottom:1px solid var(--line); }
.rowitem .sub { color:var(--muted); font-size:.92rem; }
.rowitem .pill { flex:none; }
.person .note { color:var(--muted); font-size:.9rem; margin-top:.6rem; }
.cite-example { border-left:3px solid var(--accent); padding:.2rem 0 .2rem 1rem; }
.sitefoot { margin:2.5rem 0 0; text-align:center; font-size:.85rem; color:var(--muted); }   /* no max-width/auto-margin needed now -- it lives inside the content column itself (.side / .cat-main), not as its own full-width section after </main> */
.sitefoot a { color:var(--muted); }
.about ul { list-style:disc; padding-left:1.4rem; margin:.5rem 0; }
.about li { margin:.3rem 0; }
.person details summary { cursor:pointer; color:var(--accent); margin:.8rem 0 .2rem; }
.person mark { background:#ffef5c; color:inherit; padding:0 .1em; border-radius:.15em; }
@media (max-width:40rem) { .rowitem { flex-direction:column; align-items:flex-start; } }
/* the search box + A-Z bar stay pinned under the header while the list scrolls beneath them -- top tracks
   --title-h (0px normally, the sticky mini-header's own height once it's on, set by ARTISTS_PAGE_JS's titleBar())
   so this sits right under whichever header is currently showing; the background+padding trick keeps the list's
   rows from visibly poking out above this block's own edges once it's pinned, per Colin 2026-09-22 */
.artist-sticky-tools { position:sticky; top:var(--title-h, 0px); z-index:10; background:var(--bg); padding-top:1rem; margin-top:-1rem; border-bottom:1px solid var(--line); }
/* the Artists directory's search-by-last-name box -- styled to match the home page's own search box (same
   height, font size, padding, border and icon treatment), centered at the same max-width, per Colin 2026-09-22 */
.artist-tools { margin:0 auto 1.5rem; max-width:44rem; display:flex; flex-wrap:wrap; gap:.6rem 1.2rem; align-items:center; }
.artist-tools input[type=search] { font:inherit; font-weight:700; font-size:1.2rem; width:100%; height:3.7rem; padding:.4rem 1rem .4rem 3.2rem; border:2px solid var(--accent); border-radius:0; color:var(--fg); flex:1 1 auto;
  background:#fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23666' stroke-width='2.4' stroke-linecap='round'%3E%3Ccircle cx='10.5' cy='10.5' r='6.5'/%3E%3Cpath d='M15.5 15.5 21 21'/%3E%3C/svg%3E") no-repeat 1.1rem center / 1.4rem; }
.artist-tools input[type=search]::placeholder { color:#757575; opacity:1; }
.artist-tools input[type=search]::-webkit-search-cancel-button { cursor:pointer; }
.artist-tools input[type=search]:focus { outline:none; border-color:var(--accent); }
.artist-tools label { font-size:.95rem; }
.azbar { display:flex; flex-wrap:wrap; gap:.15rem .7rem; justify-content:center; margin:0 0 .8rem; font-weight:700; }
.azbar[hidden] { display:none; }
#artist-list li[hidden], ul.sessions li[hidden] { display:none !important; }     /* the row styles set display:flex, which would otherwise override the hidden attribute (the filter box did nothing) */
#artist-list li[id] { scroll-margin-top:calc(var(--title-h, 0px) + var(--tools-h, 5rem) + .5rem); }   /* clears the sticky header (when on) plus the sticky search/azbar bar now pinned above the list -- --tools-h is measured by ARTISTS_PAGE_JS since that bar's height isn't otherwise knowable in plain CSS; 5rem is just the fallback before JS runs */
#artist-list a { font-weight:700; }   /* per Colin 2026-09-22; scoped to the Artists directory list only, not the other category pages' own .sessions lists */
"""


def session_row_html(entry):
    """One <li> in a full recordings list (the home page's per-type list, and a category page's sidebar)."""
    topic = entry.get("session_title") or "Untitled"
    by = f' <span class="d">interviewed by {e(entry["interviewer"])}</span>' if entry.get("interviewer") else ""
    when = fmt_date(entry.get("date_recorded"))
    when = f"published {when}" if date_is_estimate(entry) else when
    small = SMALL_THUMBS_SRC_DIR / f"{entry['video_id']}.jpg"
    thumb = (f'<img class="thumb" src="thumbnails-small/{e(entry["video_id"])}.jpg" alt="" width="96" height="54" loading="lazy">'
             if small.exists() else "")
    return (f'<li>{thumb}<span class="num">#{entry["number"]}</span>'
            f'<span class="body"><a href="{slug(entry)}.html">{e(topic)}</a>{by}'
            f'<span class="d">{e(when)}</span></span></li>')


def recent_card_html(entry):
    """One card in a category page's 'recent' strip: a bigger thumbnail than the list rows get, since there are only a few."""
    small = SMALL_THUMBS_SRC_DIR / f"{entry['video_id']}.jpg"
    thumb = (f'<img src="thumbnails-small/{e(entry["video_id"])}.jpg" alt="" width="160" height="90" loading="lazy">'
             if small.exists() else "")
    when = fmt_date(entry.get("date_recorded"))
    when = f"published {when}" if date_is_estimate(entry) else when
    return (f'<li><a href="{slug(entry)}.html">{thumb}'
            f'<span class="rc-title">{e(entry.get("session_title") or "Untitled")}</span>'
            f'<span class="rc-date">{e(when)}</span></a></li>')


# The old /interviews/ and /salon/ pages' own intro text, carried over before those WordPress pages redirect
# to these (Colin, 2026-09-27) -- wording as given/as scraped, with the interview text's original "of of"
# fixed to "of" (2026-09-27). Placed above the latest recording, with a red rule below; keyed by stype
# so other category pages are untouched. The salon text's first paragraph is always shown; the rest (the
# "What is a Techspressionist Salon?" accordion's remaining paragraphs on the WP page) sits behind a native
# <details>/<summary> "Read more", per Colin -- same mechanism as description_html()'s "About this Interview".
CATEGORY_INTRO = {
    "interview": (
        '<p class="intro cat-intro"><b>Techspressionist Interviews</b> are self-produced videos of artists interviewing '
        'other artists in the spirit of Warhol&rsquo;s <a href="https://en.wikipedia.org/wiki/Interview_(magazine)">'
        'Interview Magazine</a>. Many thanks to artist <a href="https://www.instagram.com/rozolution/">Roz Dimon</a> '
        'developing the Interview Series initiative and drafting the '
        '<a href="https://techspressionism.com/wp-content/uploads/2021/01/Techspressionist_Interview_Series_Suggested_Format_1.2.pdf">format</a>. '
        'These videos are also published to the <a href="https://www.youtube.com/channel/UCIu-35fUEUTDDhRqa5z6zXQ">'
        'Techspressionism YouTube Channel.</a></p>'
        '<p class="intro cat-intro">Meet more artists of the movement in the '
        '<a href="https://techspressionism.com/artists/">Techspressionist Visual Artist Index</a>.</p>'
        '<hr class="cat-intro-hr">'
    ),
    "salon": (
        '<p class="intro cat-intro"><b>Techspressionist Salons</b> are a time and place in cyberspace where artists '
        'gather once a month to hang out, share their work and discuss matters relating to art, philosophy, and '
        'technology. These meetups were conceived as a modern counterpart to the Surrealist salons of the 1920s and '
        '1930s, in which artists could meet informally to socialize and discuss ideas. Techspressionism is a 100% '
        'volunteer-based international artist community.</p>'
        '<details class="cat-intro-more" data-pagefind-ignore><summary>Read more</summary>'
        '<p>The First Techspressionist Salon was held on September 1, 2020, and included artists Colin Goldberg, '
        'Patrick Lichty, Steve Miller and Oz Van Rosen, as well as art historian Helen Harrison.</p>'
        '<p>In 1990, after serving as curator of the Parrish Art Museum in Southampton, NY, director of the Public '
        'Art Preservation Committee in Manhattan, and curator of Guild Hall Museum in East Hampton, Ms. Harrison '
        'became the director of the Pollock-Krasner House and Study Center, a National Historic Landmark museum and '
        'the former home of Abstract Expressionist painters Jackson Pollock and Lee Krasner. She served as Director '
        'of this National Historic Landmark museum and research collection in East Hampton from 1990 until retiring '
        'from her post in 2024. Ms. Harrison continues to serve Techspressionist artistic community in an advisory '
        'role.</p>'
        '<p>During this first Salon session, the working definition of Techspressionism was decided upon by the '
        'participants as: &ldquo;An artistic approach in which technology is utilized as a means to express '
        'emotional experience.&rdquo;</p>'
        '<p>Artist Davonte Bradley (aka DAVO) proposed the idea of recording the Salons and publishing them on the '
        'Techspressionism YouTube Channel, which was implemented starting with Salon #8.</p>'
        '<p>Salons are moderated by a rotating panel of artist volunteers. After the recording ends, artists are '
        'welcome to hang out for the afterparty (aka advisory board meeting), in which the topic for the next Salon '
        'is decided upon, and other community-related ideas are discussed.</p>'
        '</details>'
        '<hr class="cat-intro-hr">'
    ),
    "roundtable": (
        '<p class="intro cat-intro"><b>Techspressionist Roundtables</b> are small, invitation-only Zoom discussions '
        'featuring a moderator and a select group of artists and curators from the community. Each session centers '
        'on a specific Techspressionist theme and emphasizes genuine dialogue over formal presentations, fostering '
        'candid, creative exchange.</p>'
        '<hr class="cat-intro-hr">'
    ),
}

# Roundtable 1 ("Curators in Conversation", Christiane Paul & Helen Harrison) is featured on the Roundtables
# category page in place of the latest roundtable, to highlight it -- Colin, 2026-09-27. Matched by number, not
# name text, so it keeps working if the session is ever retitled.
CATEGORY_FEATURED_OVERRIDE = {"roundtable": 1}

# The salon category page's "Attend the next Salon" call-to-action, styled to match techspressionism.com's own
# WPBakery "RESERVE YOUR SPOT" button (same colors, padding, font) so it reads as one brand crossing from the
# archive back to the main site (Colin 2026-09-27; sends visitors to techspressionism.com/salon/ to RSVP on
# Zoom). Sits below the featured recording and the "About Salons" intro, above the Recent strip (Colin
# 2026-10-02), with one line of context ahead of it. Same text/style as SALON_REC_CTA on recording pages.
CATEGORY_CTA_TOP = {
    "salon": ('<p class="cat-cta-lead">Salons are free and open to all.</p>'
               '<a class="cat-cta" href="https://techspressionism.com/salon/">ATTEND THE NEXT SALON</a>'),
}

# Same button again, for an individual Salon recording page (not interviews/roundtables/presentations --
# Colin, 2026-10-01: "individual salon recording pages... matter more" since that's where search/YouTube/
# shared-link traffic actually lands). Reused on both build_session_page() placements: below the "Cite this
# session" box and the Recent Salons strip (moved down from just under the video, Colin 2026-10-02), and
# again after the full transcript, for a reader who scrolls all the way through a long Salon session.
SALON_REC_CTA = '<a class="cat-cta rec-cta" href="https://techspressionism.com/salon/" data-pagefind-ignore>ATTEND THE NEXT SALON</a>'


# Mailing-list box on every recording page (Colin 2026-12-09: the mailing list and YouTube subscribers are the top conversions).
# Posts to the site's own Mailchimp for WordPress form 154 (the footer signup, double opt-in on: nobody is added until they
# confirm by email), with the same FNAME/LNAME/EMAIL fields. Sits in the left column after the cite box and Salon button, so
# it is visible on phones too (where the transcript is collapsed). Counts a GA4 newsletter_signup (form_source archive_box)
# on techspressionism.com only, like the shared footer's events; the Subscribe link carries ts-yt-sub for youtube_subscribe.
# site-config mailing_list_form_id "" drops the box.
def mailing_list_box_html():
    form_id = str(SITE_CONFIG.get("mailing_list_form_id", "154") or "")
    if not form_id:
        return ""
    action = SITE_CONFIG.get("mailing_list_action", "/")
    yt = SITE_CONFIG.get("youtube_subscribe_url", "https://www.youtube.com/channel/UCIu-35fUEUTDDhRqa5z6zXQ?sub_confirmation=1")
    yt_line = (f'<p class="ml-yt"><a class="ts-yt-sub" href="{e(yt)}" target="_blank" rel="noopener">Subscribe on YouTube</a> for new recordings.</p>' if yt else "")
    return (f'<form class="mlist mc4wp-form mc4wp-form-{e(form_id)}" method="post" action="{e(action)}" data-id="{e(form_id)}" data-pagefind-ignore>'
            '<h2>Get Salon invitations and new recordings by email</h2>'
            '<p>Salon dates and Zoom links, new archive recordings, and the monthly Artist Resources list of open calls and grants. '
            'We email you a link to confirm first.</p>'
            '<div class="ml-row"><input type="text" name="FNAME" placeholder="First name" aria-label="First name" required autocomplete="given-name">'
            '<input type="text" name="LNAME" placeholder="Last name" aria-label="Last name" required autocomplete="family-name">'
            '<input type="email" name="EMAIL" placeholder="Email" aria-label="Email" required autocomplete="email">'
            '<button type="submit">SIGN UP</button></div>'
            f'<input type="hidden" name="_mc4wp_form_id" value="{e(form_id)}">'
            + yt_line +
            '<script>(function(f){f.addEventListener("submit",function(){if(/(^|\\.)techspressionism\\.com$/.test(location.hostname)&&typeof window.gtag==="function")'
            'window.gtag("event","newsletter_signup",{form_source:"archive_box",transport_type:"beacon"});});})(document.currentScript.parentNode);</script>'
            '</form>')


MAILING_BOX = mailing_list_box_html()


def build_category_page(stype, entries):
    """A landing page for one recording type (Salon/Interview/Roundtable/Presentation): its most recent recording,
    playable inline, a strip of the next few with thumbnails, then the full list -- so techspressionism.com's own
    menu can link straight at "what's new" in a category, rather than the whole archive home page. Colin's plan,
    2026-09-22. Written to site/<plural>/index.html (e.g. site/salons/), depth 1 like the About page."""
    info = TYPES[stype]
    ordered = sorted(entries, key=list_order)          # newest first, the same order the home page's list uses
    override_num = CATEGORY_FEATURED_OVERRIDE.get(stype)
    if override_num is not None:      # highlight one specific recording instead of the latest -- see CATEGORY_FEATURED_OVERRIDE
        featured = next((x for x in ordered if x.get("number") == override_num), ordered[0])
        recent = [x for x in ordered if x is not featured][:3]     # still the 3 most recent, per Colin -- not "next after featured"
        eyebrow = "Featured"
    else:
        featured, recent = ordered[0], ordered[1:4]
        eyebrow = "Latest"
    # Colin, 10 December 2026: the category page is an index, not a recording page ("full width, two half width
    # then the scrolling list view ... each individual recording page looks like Carla's. Just not the category
    # page"). Latest as one full-width card, the next two as half-width cards, then the whole list; each card
    # opens the recording's own page. Same layout at every screen size.
    def card(x, kind):
        when = fmt_date(x.get("date_recorded"))
        when = f"published {when}" if date_is_estimate(x) else when
        by = f' &middot; interviewed by {e(x["interviewer"])}' if x.get("interviewer") else ""
        src = f"thumbnails/{e(x['video_id'])}.jpg"
        label = f'<span class="ci-eyebrow">{e(eyebrow)} {e(info["label"])}</span>' if kind == "hero" else ""
        return (f'<a class="ci-card ci-{kind}" href="{slug(x)}.html"><span class="ci-img"><img src="{src}" alt="" loading="{"eager" if kind == "hero" else "lazy"}"></span>'
                f'<span class="ci-text">{label}<span class="ci-title">{e(x.get("session_title") or "Untitled")}</span>'
                f'<span class="ci-date">{e(when)}{by}</span></span></a>')
    rows = "\n".join(session_row_html(x) for x in ordered)
    pair = "".join(card(x, "half") for x in recent[:2])
    body = f"""<div class="cat-index">
{CATEGORY_CTA_TOP.get(stype, "")}
{card(featured, "hero")}
{f'<div class="ci-pair">{pair}</div>' if pair else ""}
<section class="cat-list" id="cat-all"><h2>{e(info['label'])} archive ({len(ordered)})</h2><ul class="sessions">{rows}</ul></section>
{CATEGORY_INTRO.get(stype, "")}
{FOOTER}
</div>"""

    page = canonical_url(f"{info['plural'].lower()}/")
    desc = lib_seo.clip_text(f"{'A featured' if override_num is not None else 'The most recent'} Techspressionism {info['label']} and the full archive of "
                              f"{len(ordered)} recordings, each with a searchable, citable transcript.")
    head = build_header(NAV_CORPUS, "")
    sticky_head = build_header(NAV_CORPUS, "", sid="-sticky", strip="sticky")
    ld = lib_seo.about_graph(base=canonical_url(""), brand=BRAND, org_name=ORG_NAME, org_url=ORG_URL, page_url=page, description=desc,
                             trail=[(BRAND, canonical_url("")), (info["plural"], page)]) if page else None
    html_page = (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
                 f'<title>{e(info["plural"])}</title>\n{FONT_LINKS}\n<link rel="stylesheet" href="style.css">\n'
                 f'<script>document.documentElement.className+=" js"</script>\n</head>\n<body class="person-page cat-index-page">\n{head}\n'
                 f'<div class="stickyheader" id="stickytitle">{sticky_head}</div>\n'
                 f'<main class="person category">\n{body}\n</main>\n</body>\n</html>\n')
    seo = dict(title=f"{info['plural']} — {BRAND}", social_title=f"{info['plural']} — {BRAND}", description=desc, url=page,
               image=default_share_image()[0] if page else "", image_size=default_share_image()[1],
               og_type="website", jsonld=ld, meta=[], alternates=[], video_embed="")
    return add_seo(html_page, f"{info['plural'].lower()}.html", seo)


def build_artist_directory_html():
    """The full Artists A-Z directory: search-by-last-name box, jump bar, list. Shared by the home page's
    in-place-filterable Artists group and the dedicated /artists/ page (Colin, 2026-09-22: gave Artists a real
    page/address so the category-links row never has to fall back to a query string for it).

    Only people who actually speak in at least one recording are listed (p["speaks"]) -- someone merely named
    by someone else (p["mentions"], no p["speaks"]) is left off, per Colin 2026-09-22. This is a display-only
    filter: LISTED itself (and thus who gets their own /artist-*.html page) is untouched, since a named-only
    person can still be legitimately linked to from a transcript mention elsewhere on the site."""
    rows, letters = [], []
    def initial(name):       # the list is in last-name order; A-Z jump links go to the first name under each letter
        c = unicodedata.normalize("NFKD", name.split()[-1]).encode("ascii", "ignore").decode()[:1].upper()
        return c if c.isalpha() else "#"
    for pp in sorted((p for p in LISTED if p["speaks"]), key=lambda x: (x["name"].split()[-1].lower(), x["name"].lower())):
        bits = [f'{len(pp["speaks"])} recording{"s" if len(pp["speaks"]) != 1 else ""}']
        sub = " &middot; ".join(x for x in [e(pp.get("location") or "")] + bits if x)
        ini = initial(pp["name"])
        anchor = ""
        if ini not in letters:
            letters.append(ini)
            anchor = f' id="az-{"other" if ini == "#" else ini}"'
        rows.append(f'<li{anchor} data-name="{e(pp["name"].lower())}"><span class="body">'
                    f'<a href="artist-{pp["id"]}.html">{e(pp["name"])}</a><span class="d">{sub}</span></span></li>')
    # the tools+azbar are wrapped together so they can be pinned as one sticky unit under the header on the /artists/
    # page (the list itself, a sibling, isn't part of that wrapper -- it just scrolls normally underneath), per Colin 2026-09-22
    return ('<div class="artist-sticky-tools"><div class="artist-tools"><input type="search" id="artist-filter" placeholder="Find an artist by last name&hellip;" aria-label="Find an artist by last name">'
            '</div>'
            '<nav class="azbar" id="azbar" aria-label="Jump to a letter">' + " ".join(
                f'<a href="#az-{"other" if x == "#" else x}">{x}</a>' for x in sorted(letters, key=lambda x: (x == "#", x))) + '</nav></div>'
            '<ul class="sessions" id="artist-list">' + "\n".join(rows) + "</ul>")


def build_artists_page(corpus):
    """The Artists directory as its own page (/artists/), depth 1 like the other category pages. Same content
    as the home page's in-place-filterable Artists group (build_artist_directory_html()), just given a real,
    crawlable address. The count here is people who actually speak in a recording (matching the list, which
    leaves off named-only people -- see build_artist_directory_html) -- narrower than ARTIST_COUNT, which also
    counts named-only people for the nav link's own visibility check elsewhere, per Colin 2026-09-22."""
    speaking_count = sum(1 for p in LISTED if p["speaks"])
    body = (f'<div class="artists-page"><div class="artists-head"><h1>Artists</h1>'
            f'<p class="d">{speaking_count} artists in the video archive.</p>'
            f'<p class="artists-more">For the full list of artists in the Techspressionism community, visit the '
            f'<a href="https://techspressionism.com/artists/">Techspressionism Artist Index (techspressionism.com/artists)</a>.</p></div>'
            f'{build_artist_directory_html()}</div>')
    page = canonical_url("artists/")
    desc = lib_seo.clip_text(f"Everyone who speaks in a Techspressionism Video Archive recording -- {speaking_count} artists, "
                              "searchable by name, each with links to every recording they're in.")
    head = build_header(NAV_CORPUS, "")
    sticky_head = build_header(NAV_CORPUS, "", sid="-sticky", strip="sticky")
    ld = lib_seo.about_graph(base=canonical_url(""), brand=BRAND, org_name=ORG_NAME, org_url=ORG_URL, page_url=page, description=desc,
                             trail=[(BRAND, canonical_url("")), ("Artists", page)]) if page else None
    html_page = (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
                 f'<title>Artists</title>\n{FONT_LINKS}\n<link rel="stylesheet" href="style.css">\n'
                 f'<script>document.documentElement.className+=" js"</script>\n</head>\n<body class="person-page category-page">\n{head}\n'
                 f'<div class="stickyheader" id="stickytitle">{sticky_head}</div>\n'
                 f'<main class="person category">\n{body}\n</main>\n{ARTISTS_PAGE_JS}\n</body>\n</html>\n')
    seo = dict(title=f"Artists — {BRAND}", social_title=f"Artists — {BRAND}", description=desc, url=page,
               image=default_share_image()[0] if page else "", image_size=default_share_image()[1],
               og_type="website", jsonld=ld, meta=[], alternates=[], video_embed="")
    return add_seo(html_page, "artists.html", seo)


def build_browse_row(corpus):
    """The home page's "Browse the archive" row: one card per recording type, each showing the newest recording of
    that type by date_recorded (NOT by number: the numbering does not follow the calendar for presentations),
    linking to the category page. Static HTML, no JS. Where several recordings share the newest date, the lowest
    number wins (Presentations 5/7/8 are all 2026-07-12; #5 is the one Colin names as the newest)."""
    cards = []
    for t, info in TYPES.items():
        entries = [x for x in corpus if x.get("type", "salon") == t and x.get("date_recorded")]
        if not entries:
            continue
        latest = max(entries, key=lambda x: (x["date_recorded"], -int(x["number"])))
        title = latest.get("session_title") or "Untitled"
        try:
            when = datetime.date.fromisoformat(latest["date_recorded"][:10]).strftime("%b %Y")
        except ValueError:
            when = latest["date_recorded"][:4]
        count = sum(1 for x in corpus if x.get("type", "salon") == t)
        alt = e("Latest " + info["label"] + ": " + title)
        thumb = (f'<img src="thumbnails/{e(latest["video_id"])}.jpg" alt="{alt}" width="640" height="360" loading="lazy">'
                 if (THUMBNAILS_SRC_DIR / f"{latest['video_id']}.jpg").exists() else "")
        cards.append(f'<li><a class="browse-card" href="{info["plural"].lower()}.html">{thumb}'
                     f'<span class="bc-name">{e(info["plural"])} <span class="bc-meta"><span class="bc-sep">//</span> <span class="bc-count">{count} {"video" if count == 1 else "videos"}</span></span></span>'
                     f'<span class="bc-latest">Latest: {e(title)} &middot; {e(when)}</span></a></li>')
    return ('<section class="browse" data-pagefind-ignore><h2 class="browse-h">Browse the archive</h2>'
            '<ul class="browse-grid">' + "".join(cards) + '</ul></section>') if cards else ""


def build_index(corpus):
    """The home page: search first, a link to each category's own landing page -- no per-category listing lives
    here any more (Colin, 2026-09-22: those were reachable in place via a query-string URL, which he ruled out
    sitewide/forever; browsing now always means a real navigation to that category's real page)."""
    spans = {}
    for t in TYPES:
        entries = [x for x in corpus if x.get("type", "salon") == t]
        if not entries:
            continue
        # date range of the category; year-only placeholder dates (e.g. "2000") are ignored, and
        # data/site-config.json "series_start_years" can set the year a series began (Salons: 2020)
        yrs = [int(x["date_recorded"][:4]) for x in entries if len(x.get("date_recorded") or "") >= 7]
        if yrs:
            first = min(yrs + [int(SITE_CONFIG.get("series_start_years", {}).get(TYPES[t]["label"], min(yrs)))])
            spans[TYPES[t]["label"]] = (len(entries), first, max(yrs))
    latest_year = max((int(x["date_recorded"][:4]) for x in corpus if x.get("date_recorded")), default=2020)
    first_year = min((v[1] for v in spans.values()), default=latest_year)      # start of the earliest series (data/site-config.json series_start_years can set it)
    hours = round(sum(x.get("duration_seconds") or 0 for x in corpus) / 3600)
    as_of = datetime.date.today().strftime("%B %Y")
    return INDEX_TMPL.format(
        latest_year=latest_year,
        first_year=first_year,
        hours=hours,
        as_of=as_of,
        n_recordings=len(corpus),
        browse=build_browse_row(corpus),
        home_links=build_browse_links(corpus).replace('class="browse-links"', 'class="browse-links home-links"'),
        watch_lead_in=WATCH_LEAD_IN,
        header=build_header(corpus, "", h1=True),
        sticky_header=build_header(corpus, "", sid="-sticky", strip="sticky"),
        pill_svg_js=json.dumps(PILL_SVG),
        cite_js=CITE_JS,
        pill_lead=f"{PILL_LEAD_IN:g}",
    )


# ---- search-engine and AI-discovery markup (see lib_seo.py) ---------------------------------------------------------

ORG_NAME = SITE_CONFIG.get("organization_name") or "Techspressionism"
ORG_URL = SITE_CONFIG.get("organization_url") or "https://techspressionism.com/"
SERIES_GROUP = {"salon": "Techspressionist Salons", "interview": "Techspressionist Artist Interview Series",
                "roundtable": "Techspressionism Roundtables", "presentation": "Presentations"}


def entry_heading(entry):
    series, title = series_name(entry), (entry.get("session_title") or "").strip()
    return f"{series}: {title}" if title and title != series else series


def entry_people(entry):
    """People who speak or are interviewed, in order, without duplicates."""
    names = []
    for n in ([entry.get("interviewee"), entry.get("interviewer")] if entry.get("interviewee")
              else [s["name"] for s in entry.get("speakers", [])]):
        if n and not is_not_speaker(n) and n not in names:
            names.append(n)
    return names


def _entry_people_broad(entry):
    """entry_people(), broadened with segment-level speaker attribution when the curated "speakers" list is
    empty -- some salons (e.g. 26, 29, 49) never got a structured speaker index but do have real per-turn
    attribution in their segments (same gap synopsis_html() already works around)."""
    people = entry_people(entry)
    if people:
        return people
    names = {s.get("speaker") for s in entry.get("segments", []) if s.get("speaker") and not is_not_speaker(s.get("speaker"))}
    return sorted(names)


ARTIST_SEARCH_SIGNALS = json.loads((ROOT / "data" / "artist-search-signals.json").read_text()) \
    if (ROOT / "data" / "artist-search-signals.json").exists() else {"gsc": {}, "researched": {}}


def artist_prominence(name):
    """A rough score for 'is this person worth leading a multi-speaker salon/roundtable <title> with', highest
    confidence first: (1) real Search Console query data for this name (data/artist-search-signals.json) --
    weighted toward a GOOD RANKING POSITION over raw impressions, since the goal is what we can realistically
    rank for, not total search volume (a name with lots of impressions but a position past ~10 means we're not
    winning that search, so it scores below even an untested name); (2) a live web-search prominence tier (0-3,
    Wikipedia/museum/press) done for the archive's most frequent salon participants, same file; (3) falls back to
    this archive's own data/people.json (has a Wikipedia/website link, exhibition count) for everyone else."""
    gsc = ARTIST_SEARCH_SIGNALS["gsc"].get(name)
    if gsc and gsc["impressions"] >= 10:   # below that, "position" is too few data points to trust (could be 1 fluke impression)
        pos = gsc["position"]
        if pos <= 5:
            return 90 - pos
        elif pos <= 12:
            return 60 - pos
        return 15   # real searches happen, but we don't currently rank for it -- don't lead a title with it
    tier = ARTIST_SEARCH_SIGNALS["researched"].get(name)
    if tier is not None:
        return tier * 10
    p = PERSON_BY_NORM.get(person_key(name))
    if not p:
        return 0
    links = p.get("links", {})
    score = 1.5 if links.get("wikipedia") else 0
    score += 0.5 if links.get("website") else 0
    score += 0.3 if links.get("instagram") else 0
    score += min(len(p.get("exhibitions") or {}), 3) * 0.2
    return score * 3


_BARE_DATE_TITLE = re.compile(r"^[A-Z][a-z]+ \d{1,2},? \d{4}$")   # "December 7, 2023" used as a placeholder topic, not a real one


def _is_namelist_title(text):
    """True when a salon/roundtable's session_title is just a plain roster of participant surnames/names
    (common on early salons, e.g. "Dimon, Kralikova, Lichty, Kell, Moses") or a bare placeholder date
    ("December 7, 2023") rather than an actual topic."""
    text = (text or "").strip()
    if _BARE_DATE_TITLE.match(text):
        return True
    # a roster has a separator ("A, B, C" / "A and B" / "A & B"); a short Title Case TOPIC ("Talking About Co-Working",
    # "Loop Art Critique") has none and must not be taken for one (it was dropped from 26 <title> tags)
    if not re.search(r",| and | & ", text):
        return False
    return bool(text) and len(text) < 90 and bool(re.fullmatch(r"([A-Z][\w.'À-ſ-]*\.?,?\s*){2,8}", text.replace(" and ", ", ").replace(" & ", ", ")))


SEO_DISPLAY_NAME = {
    # the corpus's full/formal name is right for transcript attribution and citations, but not what people
    # search: use the name people actually know them by wherever a name is inserted into SEO title/description
    # text specifically (never in the transcript, visible headers, or citations -- those stay exact). Add a
    # line when someone's recording-credited name and their famous/searched name genuinely diverge.
    "Paul D. Miller aka DJ Spooky that Subliminal Kid": "DJ Spooky aka Paul D. Miller",
    "Göksu Ilgaz Koçakcıgil AKA Skywaterr": "Skywaterr aka Göksu Ilgaz Koçakcıgil",
}


def seo_display_name(name):
    return SEO_DISPLAY_NAME.get(name, name)


def title_for_entry_meta(entry):
    """The name/heading to use in the <title> tag: entry_heading() as-is, UNLESS this is a salon/roundtable with
    2+ speakers and one participant clearly stands out as search-worthy (artist_prominence()) -- then that
    person's name is added AFTER the salon's own name (was first until 2026-11-06), since that's what people actually search for.
    When the existing session_title is itself just a name list, it's dropped entirely rather than repeating the
    lead name a second time. An interview leads with its (display-name) interviewee first, same reasoning, ahead
    of the "Techspressionist Artist Interview Series #N" series text rather than after it -- that series text is
    ~47 characters on its own, pushing the actual searched name toward/past typical SERP truncation otherwise."""
    name = entry_heading(entry)
    if entry.get("type") == "interview":
        iv = entry.get("interviewee")
        if not iv:
            return name
        # Growth plan (Colin 2026-12-09): name first, then what the talk is about, then the short series label.
        # Searches for an artist's name showed these pages at positions 1-3 with a 0.5% click rate; a title that
        # says what the viewer will find is meant to lift that. The topic comes from data/seo-topics.json.
        topic = seo_topic(entry)
        short = f"Techspressionist Interview {entry['number']}" if entry.get("number") else series_name(entry)
        return (f"{seo_display_name(iv)} in conversation: {topic} — {short}" if topic
                else f"{seo_display_name(iv)} in conversation — {short}")
    if entry.get("type") not in ("salon", "roundtable"):
        return name
    people = _entry_people_broad(entry)
    if len(people) < 2:
        return name
    lead = max(people, key=artist_prominence)
    if artist_prominence(lead) < 15:
        return name
    series = series_name(entry)
    topic = (entry.get("session_title") or "").strip()
    real_topic = topic and not _is_namelist_title(topic) and lead.lower() not in topic.lower()
    lead = seo_display_name(lead)
    # Recording first, artist after (Colin, 2026-11-06: a browser tab that starts with an artist's name reads as that artist's page,
    # e.g. Salon 112 showed "Karen LaFleur"). The most-searched participant is still named, just after the salon.
    if not real_topic:
        return f"{series} — {lead}"
    return f"{series}: {topic} — {lead}"


SYNOPSES_DIR = ROOT / "data" / "synopses"
SEO_TOPICS_FILE = ROOT / "data" / "seo-topics.json"
_SEO_TOPICS = None


def seo_topic(entry):
    """The hand-written search-title topic for a recording (data/seo-topics.json), or ""."""
    global _SEO_TOPICS
    if _SEO_TOPICS is None:
        _SEO_TOPICS = json.loads(SEO_TOPICS_FILE.read_text(encoding="utf-8")).get("topics", {}) if SEO_TOPICS_FILE.exists() else {}
    key = slug(entry)
    return next((t for k, t in _SEO_TOPICS.items() if key == k or key.startswith(k + "-")), "")


_EARLY_LIFE = re.compile(r"^(?:growing up|her upbringing|his upbringing|her family|his family|his schooling|her school)", re.I)


def interview_description(entry, reviewed):
    """Interview <meta description> (growth plan, Colin 2026-12-09): what the page is and who it is with, then three
    things the talk covers, taken in order from the reviewed synopsis's timestamped points (early-life points skipped)."""
    iv = seo_display_name(entry["interviewee"])
    year = "" if date_is_estimate(entry) else (entry.get("date_recorded") or "")[:4]
    if year and year < "2020":                                # the interview series began in 2021; an earlier date is a data error, not shown
        year = ""
    topic = seo_topic(entry)
    if topic:                                                 # the hand-written topic reads cleanly out of context
        lead = f"Video and full transcript of a Techspressionist interview with {iv}" + (f" ({year})" if year else "") + f" on {topic}."
        tail = " Every passage links to its moment in the video."
        return lead + tail if len(lead + tail) <= 158 else lib_seo.clip_text(lead)
    points = [m.group(2) for m in SYN_POINT.finditer(reviewed)]
    points = [t for t in points if not _EARLY_LIFE.match(t)][:3] or points[:3]
    if len(points) >= 2:
        about = ", ".join(points[:-1]) + " and " + points[-1]
    else:
        about = points[0] if points else ""
    lead = f"Video and full transcript of a Techspressionist interview with {iv}" + (f" ({year})" if year else "")
    return lib_seo.clip_text(lead + (f", on {about}." if about else "."))


def load_synopsis(entry, drafts=False):
    """The recording's synopsis (data/synopses/<slug>.txt: a first line "status: reviewed" or "status: draft", a blank line, then the paragraph).
    Only REVIEWED synopses are published; drafts show only when drafts=True (the GitHub test copy sets TVA_SHOW_DRAFTS=1)."""
    path = SYNOPSES_DIR / f"{slug(entry)}.txt"
    if not path.exists():
        return ""
    head, _, body = path.read_text(encoding="utf-8").partition("\n\n")
    status = head.replace("status:", "").strip().lower()
    if status == "reviewed" or (drafts and status == "draft"):
        return " ".join(body.split())
    return ""


SYN_POINT = re.compile(r"\[\[(\d+(?::\d{2}){1,2})\|([^\]]+)\]\]")


def synopsis_plain(text):
    """The synopsis without its timestamp links, for descriptions and structured data."""
    return SYN_POINT.sub(lambda m: m.group(2), text)


def _split_points(text):
    pos = 0
    for m in SYN_POINT.finditer(text):
        yield text[pos:m.start()]
        yield m
        pos = m.end()
    yield text[pos:]


DESCRIPTIONS_DIR = ROOT / "data" / "descriptions"


def load_description(entry):
    """Bio / background text pulled from the recording's old page on techspressionism.com (data/descriptions/<slug>.txt:
    a first line "status: reviewed" or "status: draft", a blank line, then the text, as plain paragraphs separated
    by blank lines -- no [[timestamp]] markers, since this text isn't tied to moments in the video).
    Unlike a synopsis, a draft description is invisible EVERYWHERE, staging included, until Colin reviews it and
    flips it to reviewed: this is content pulled wholesale from another page, not written for the archive, so it
    needs a look before it's shown at all (2026-09-22)."""
    path = DESCRIPTIONS_DIR / f"{slug(entry)}.txt"
    if not path.exists():
        return ""
    head, _, body = path.read_text(encoding="utf-8").partition("\n\n")
    if head.replace("status:", "").strip().lower() != "reviewed":
        return ""
    return body.strip()


def description_html(entry):
    text = load_description(entry)
    if not text:
        return ""
    paras = "".join(f"<p>{e(p)}</p>" for p in text.split("\n\n") if p.strip())
    label = {"interview": "About this Interview", "roundtable": "About this Roundtable"}.get(entry.get("type"), "Background")
    return (f'<details class="description" data-pagefind-ignore><summary>{e(label)}</summary>{paras}'
            '<p class="desc-note">Background text from techspressionism.com, not written for the archive.</p></details>')


ARTIST_PROFILES = {}       # artist id -> {bio, image} approved by the archive's editor (data/artist-profiles/<id>.json); shown instead of the Wikipedia text and picture
_ap = ROOT / "data" / "artist-profiles"
if _ap.is_dir():
    for _f in sorted(_ap.glob("*.json")):
        _d = json.loads(_f.read_text())
        ARTIST_PROFILES[_d["artist_id"]] = _d
# the artist's work in the Southampton exhibition, shown at the top of their page, and the birth year / place from Wikipedia under the name
# (Colin 2026-11-08; both written by scripts/fetch-southampton-art.py, pictures in assets/southampton-art/)
PORTRAIT_DIR = ROOT / "assets" / "artist-portraits"      # B&W square headshots from the recordings (scripts/make-portraits.py)
PORTRAIT_W, PORTRAIT_H = 1080, 1080      # square, clean crop (Colin 2026-11-21 evening)
PORTRAITS = json.loads((ROOT / "data" / "artist-portraits.json").read_text()) if (ROOT / "data" / "artist-portraits.json").exists() else {}
SOUTHAMPTON_ART_DIR = ROOT / "assets" / "southampton-art"
PIONEERS = json.loads((ROOT / "data" / "pioneers.json").read_text()) if (ROOT / "data" / "pioneers.json").exists() else {}
PIONEERS_ART_DIR = ROOT / "assets" / "pioneers-art"
SOUTHAMPTON_ART = json.loads((ROOT / "data" / "southampton-art.json").read_text()) if (ROOT / "data" / "southampton-art.json").exists() else {}
WIKI_BIRTHS = json.loads((ROOT / "data" / "wikipedia-births.json").read_text()) if (ROOT / "data" / "wikipedia-births.json").exists() else {}
VIDEO_DESCRIPTIONS = {}
_vd = ROOT / "data" / "video-descriptions.json"
if _vd.exists():
    VIDEO_DESCRIPTIONS = json.loads(_vd.read_text())      # video id -> the narrative part of its YouTube description (scripts/extract-video-descriptions.py)


VD_PREVIEW_CHARS = 480   # roughly the old ~6-line clamp's worth of text


def split_at_sentence(text, target_chars):
    """The preview/remainder split point for a long description: the end of the last sentence at or before
    target_chars, so "Read more" never lands mid-sentence (Colin, 2026-09-29) -- never mid-letter either, since
    unlike a CSS line-clamp this is a real text split, not a visual cutoff. Falls back to the first sentence end
    of all if even one sentence alone runs past target_chars, rather than ever cutting one open."""
    if len(text) <= target_chars:
        return text, ""
    ends = [m.end() for m in re.finditer(r'[.!?][\'"”’]?(?=\s|\n|$)', text)]
    if not ends or ends[-1] >= len(text) - 1:
        return text, ""      # no clean sentence break, or the only break is basically the end already
    before = [p for p in ends if p <= target_chars]
    cut = before[-1] if before else ends[0]
    if cut >= len(text) - 1:
        return text, ""
    return text[:cut].rstrip(), text[cut:].lstrip()


def journal_mentions_html(entry):
    """"In the Journal": links to Techspressionist Journal issues that discuss this recording, above the video description."""
    items = JOURNAL_MENTIONS.get(slug(entry))
    if not items:
        return ""
    rows = "".join(f'<li>Discussed in <a href="{e(m["url"])}">{e(m["title"])}</a></li>' for m in items)
    return f'<section class="journal-mentions" data-pagefind-ignore><h2>In the Journal</h2><ul>{rows}</ul></section>'


def press_mentions_html(entry):
    """"Press": articles about this recording, newest first, after "In the Journal" (same plain link style)."""
    items = PRESS_MENTIONS.get(slug(entry))
    if not items:
        return ""
    def row(m):
        lang = m.get("language") or ""
        lang_attr = ' lang="fr"' if lang == "French" else ""
        note = f" (in {e(lang)})" if lang else ""
        return f'<li><a href="{e(m["url"])}" target="_blank" rel="noopener"{lang_attr}>{e(m["title"])}</a>, {e(m["outlet"])}, {e(m["date"])}{note}</li>'
    rows = "".join(row(m) for m in items)
    return f'<section class="journal-mentions press-mentions" data-pagefind-ignore><h2>Press</h2><ul>{rows}</ul></section>'


def video_description_html(entry):
    """"Video Description": the narrative text of the recording's YouTube description (no presenter/time-code lists), above the synopsis."""
    text = VIDEO_DESCRIPTIONS.get(entry.get("video_id"))
    if not text:
        return ""
    def para(p):
        out, pos = [], 0
        for m in re.finditer(r"https?://[^\s<>\"]+", p):
            url = m.group(0).rstrip(".,;:")
            while url.endswith(")") and url.count(")") > url.count("("):      # a closing bracket of the sentence, not of the address (Steve_Miller_(artist) keeps its own; link audit 2026-12-14)
                url = url[:-1].rstrip(".,;:")
            out.append(e(p[pos:m.start()]))
            shown = URL_OVERRIDES.get(url, url) if url in URL_OVERRIDES else url
            if not shown or not link_ok(shown):      # dead and nothing to replace it with: the address stays as plain text, not a link
                out.append(e(url))
            else:
                out.append(f'<a href="{e(shown)}" target="_blank" rel="noopener nofollow">{e(shown)}</a>')
            pos = m.start() + len(url)
        out.append(e(p[pos:]))
        return "<p>" + "".join(out) + "</p>"
    def paras_html(t):
        return "".join(para(p) for p in t.split("\n\n") if p.strip())
    visible, remainder = split_at_sentence(text, VD_PREVIEW_CHARS)
    if not remainder:
        return f'<section class="video-desc" data-pagefind-ignore><h2>Video Description</h2><div class="vd-text">{paras_html(visible)}</div></section>'
    return (f'<section class="video-desc" data-pagefind-ignore><h2>Video Description</h2>'
            f'<div class="vd-text">{paras_html(visible)}<div class="vd-extra">{paras_html(remainder)}</div></div>'
            '<button type="button" class="vd-more" hidden>Read more</button>'
            "<script>(function(){var s=document.currentScript.parentNode,x=s.querySelector('.vd-extra'),b=s.querySelector('.vd-more');"
            "x.hidden=true;b.hidden=false;b.addEventListener('click',function(){var open=x.hidden;x.hidden=!open;"
            "b.textContent=open?'Show less':'Read more';});})();</script></section>")


def synopsis_html(entry):
    text = load_synopsis(entry, drafts=os.environ.get("TVA_SHOW_DRAFTS") == "1")
    if not text:
        return ""
    draft = load_synopsis(entry) == ""

    def point(m):                    # [[11:43|The Garden of Emoji Delights]] -> a link that plays the video from that moment
        parts = [int(x) for x in m.group(1).split(":")]
        sec = parts[0] * 60 + parts[1] if len(parts) == 2 else parts[0] * 3600 + parts[1] * 60 + parts[2]
        return (f'<a class="syn-t" href="{slug(entry)}.html?watch=1&amp;at={sec}" data-t="{sec}" title="Watch from {m.group(1)}">{e(m.group(2))}'
                f'<span class="syn-time">&#9654; {m.group(1)}</span></a>')

    # a participant's name, in the PLAIN text between watch-links (never inside one -- a link can't nest inside
    # a link), gets linked to their artist page too, first mention only, so it doesn't compete with the syn-t
    # links: quiet styling (see .syn-person), and only names who actually have a page (person_link). Read off
    # entry["segments"]' own per-turn speaker attribution, not the entry-level "speakers" list -- some salons
    # (e.g. 29, 49) never got a structured speaker index but do have real per-turn attribution.
    seg_names = {s for s in (seg.get("speaker") for seg in entry.get("segments", [])) if s and not is_not_speaker(s)}
    moderator = re.split(r"\s*(?:-|//)\s*", entry.get("moderator") or "", 1)[0].strip() or None   # some moderator fields carry " - AZ USA" / " // Montreal CA"; strip it to match the plain name used in the synopsis
    candidates = set(entry_people(entry)) | seg_names | {moderator}   # the moderator isn't always in speakers/segments (e.g. no structured speaker index), but should still link when mentioned
    names = sorted({n for n in candidates if n and person_link(n)}, key=len, reverse=True)
    name_re = re.compile("|".join(re.escape(n) for n in names)) if names else None
    linked_names = set()

    def link_names(segment):
        if not name_re:
            return e(segment)
        out, pos = [], 0
        for m in name_re.finditer(segment):
            name = m.group(0)
            out.append(e(segment[pos:m.start()]))
            if name in linked_names:
                out.append(e(name))
            else:
                linked_names.add(name)
                out.append(f'<a class="syn-person" href="{person_link(name)}">{e(name)}</a>')
            pos = m.end()
        out.append(e(segment[pos:]))
        return "".join(out)

    body = "".join(point(m) if isinstance(m, re.Match) else link_names(m) for m in _split_points(text))
    # bold the leading "Salon 58, "Dreams"" (series + number + quoted title) most synopses open with, per Colin
    body = re.sub(r'^([A-Z][^&<]*?\d+, &quot;[^&]*?&quot;)', r"<strong>\1</strong>", body, count=1)
    tag = ' <span class="syn-draft">DRAFT: not yet reviewed, shown only on the test site</span>' if draft else ""
    return (f'<section class="synopsis" data-pagefind-ignore><h2>Synopsis{tag}</h2><p class="syn-help">Click a time code to jump to that point in the video, or an artist&rsquo;s name to learn more about them.</p><p class="syn-text">{body}</p>'
            '<button type="button" class="syn-more" hidden>Read more</button>'
            '<p class="syn-note">This summary was written with AI assistance from the recording&rsquo;s transcript and reviewed by the archive&rsquo;s editor. '
            'The timestamps link to the moments discussed. Please check details against the video.</p></section>')


def _ranked_names_clause(people):
    """Up to 3 names, ranked by artist_prominence() (real search data first, see title_for_entry_meta's
    docstring), joined naturally: "X, Y and Z" for 3 or fewer people total, "X, Y, Z and others" for more.
    Each name is passed through seo_display_name() at this final join step only -- everywhere else (ranking,
    the "does the topic already name this person" check in entry_description()) still compares original names."""
    ranked = sorted(people, key=lambda n: -artist_prominence(n))
    top = [seo_display_name(n) for n in ranked[:3]]
    if len(ranked) <= 3:
        return (", ".join(top[:-1]) + f" and {top[-1]}") if len(top) > 1 else (top[0] if top else "")
    return ", ".join(top) + " and others"


def _has_brand_mention(text):
    return "techspressionis" in (text or "").lower()   # catches Techspressionism/Techspressionist, any case


def _ensure_brand_mention(text, prefix):
    """Per Colin: every meta description should carry "Techspressionism" or "Techspressionist" in its VISIBLE
    (untruncated) text. Most already do naturally (entry_heading()-based text, home/about/category copy); this
    is the safety net for the rest (synopsis-derived text, person-page bios) -- prepend a short brand-bearing
    phrase and re-clip, rather than appending, so it survives truncation instead of risking being the part cut."""
    if _has_brand_mention(text):
        return text
    return lib_seo.clip_text(f"{prefix} {text}")


def entry_description(entry):
    """The page's <meta description> / OG / JSON-LD description -- separate from the VISIBLE synopsis
    (synopsis_html()), same as the <title> tag is separate from the visible H1: this can lead with whichever
    participant is actually worth searching for without touching the curated synopsis prose at all."""
    people = _entry_people_broad(entry)
    etype = entry.get("type", "salon")
    kind = TYPES[etype]["label"].lower()
    brand_kind = "Techspressionism roundtable" if etype == "roundtable" else f"Techspressionist {kind}"
    if etype in ("salon", "roundtable", "presentation") and len(people) >= 2:
        # no single natural "star" among a multi-speaker session (unlike an interview, which always leads with
        # the interviewee) -- lead with whoever is actually worth searching for instead, per Colin: "optimize
        # all recordings for the most searched artists... put in context of what the recording is about.
        # Thus leveraging the names in all Salons" -- takes priority over the synopsis for this reason alone;
        # every salon/roundtable/presentation already has a reviewed synopsis, so without this override this
        # logic would never actually run.
        topic = (entry.get("session_title") or "").strip()
        names = _ranked_names_clause(people)
        # a topic that's really just this same roster under another name (e.g. one long participant name the
        # namelist regex can't parse, like "Paul D. Miller aka DJ Spooky...") shouldn't repeat as the "about"
        real_topic = topic and not _is_namelist_title(topic) and not any(p.lower() in topic.lower() for p in people[:3])
        about = f"discussing their work in {topic}" if real_topic else "discussing their work"
        lead = f"This {brand_kind} features artists {names}, {about}."
        tail = " Timestamped to the exact moment in the video."
        return lib_seo.clip_text(lead + tail if len(lead) < 120 else lead)
    reviewed = load_synopsis(entry)
    if reviewed and etype == "interview" and entry.get("interviewee"):
        return interview_description(entry, reviewed)
    if reviewed:                                             # a reviewed synopsis is the page's description
        return _ensure_brand_mention(lib_seo.clip_text(synopsis_plain(reviewed)), f"{series_name(entry)}:")
    date = entry.get("date_recorded")
    when = f", {'published' if date_is_estimate(entry) else 'recorded'} {fmt_date(date)}" if date else ""
    with_ = ""
    if people:
        with_ = " With " + ", ".join(people[:4]) + (" and others" if len(people) > 4 else "") + "."
    return lib_seo.clip_text(f"Searchable, timestamped transcript of {entry_heading(entry)}{when}.{with_} "
                             "Every passage links to the exact moment in the video.")


def entry_clips(entry):
    """[(speaker, start, end)]: one per stretch of an identified speaker of two minutes or more (at most 40, in time order)."""
    segs = [s for s in entry["segments"] if s.get("start") is not None]
    runs = []
    for i, s in enumerate(segs):
        sp = s.get("speaker")
        if runs and runs[-1][0] == sp:
            continue
        runs.append((sp, int(s["start"])))
    duration = int(entry.get("duration_seconds") or 0)
    clips = []
    for k, (sp, start) in enumerate(runs):
        end = runs[k + 1][1] if k + 1 < len(runs) else duration
        if sp and not is_not_speaker(sp) and end - start >= 120:
            clips.append((sp, start, end))
    return sorted(sorted(clips, key=lambda c: c[1] - c[2])[:40], key=lambda c: c[1])


def presentation_index(entry):
    """The Participants list, each name paired with a jump-to-timecode for where their real turn first starts
    -- salons and presentations only (an interview or roundtable is just people talking throughout; there's no
    "their turn starts here" to mark). A manually-curated timed speaker index (data/sessions.json, itself
    usually harvested straight from the timecoded list Colin already puts in the YouTube description) is used
    as-is when present. Otherwise -- or for a listed name with no time attached -- the timecode is detected
    straight from the transcript: entry_clips() already finds every stretch where one identified speaker
    holds the floor for two minutes or more (merging consecutive segments, skipping unidentified speech and
    brief interjections); reused here, with the moderator's own stretches filtered out (introducing/hosting
    isn't presenting -- entry_clips has no notion of a moderator). One timecode per person -- the first
    qualifying turn, even if they also have a later one (e.g. answering a question in Q&A). Returns
    [(name, location_or_country, [start_seconds] or [], auto), ...] in first-appearance order; auto is True
    when the time came from detection rather than Colin's own curated data."""
    speakers = entry.get("speakers", [])
    if entry.get("type") not in ("salon", "presentation"):
        return [(s["name"], s.get("location") or s.get("country"), [s["start"]] if s.get("start") is not None else [], False)
                for s in speakers]
    moderator = re.split(r"\s*(?:-|//)\s*", entry.get("moderator") or "", 1)[0].strip() or None
    first_turn = {}
    for sp, start, _end in entry_clips(entry):
        if sp and sp != moderator:
            first_turn[sp] = min(start, first_turn[sp]) if sp in first_turn else start
    if speakers:
        result = [(s["name"], s.get("location") or s.get("country"),
                   [s["start"]] if s.get("start") is not None else ([first_turn[s["name"]]] if s["name"] in first_turn else []),
                   s.get("start") is None and s["name"] in first_turn)
                  for s in speakers]
    else:
        # no manually-curated list at all: build the participants list straight from the transcript
        result = [(name, None, [start], True) for name, start in sorted(first_turn.items(), key=lambda kv: kv[1])]
    if any(auto for _, _, _, auto in result):
        AUTO_PRESENTATION_SLUGS.append(slug(entry))
    return result


def transcript_md_href(entry):
    return f"transcripts/{slug(entry)}.md"


def transcript_docx_href(entry):
    return f"transcripts/{slug(entry)}.docx"


def transcript_pdf_href(entry):
    return f"transcripts/{slug(entry)}.pdf"


def transcript_txt_href(entry):
    return f"transcripts/{slug(entry)}.txt"


def jpeg_size(path):
    """(width, height) of a JPEG, read from its header; None if unreadable."""
    try:
        d = Path(path).read_bytes()
        i = 2
        while i + 9 < len(d):
            if d[i] != 0xFF:
                i += 1
                continue
            if d[i + 1] in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", d[i + 5:i + 9])
                return w, h
            i += 2 + struct.unpack(">H", d[i + 2:i + 4])[0]
    except (OSError, struct.error):
        pass
    return None


def share_thumb(video_id):
    """(public address, (width, height)) of a recording's own share picture, or ("", size) if it has none (the caller uses the default)."""
    if (OG_SRC_DIR / f"{video_id}.jpg").exists():
        return canonical_url(f"og/{video_id}.jpg"), (str(OG_W), str(OG_H))
    return "", (str(OG_W), str(OG_H))


def seo_for_entry(entry):
    base_home = canonical_url("")
    name = entry_heading(entry)
    title = f"{name} (Transcript)"
    desc = entry_description(entry)
    page = canonical_url(f"{slug(entry)}.html")
    thumb, thumb_size = share_thumb(entry["video_id"])
    if page and not thumb:       # no picture of its own yet: the default share image (assets/og-default.jpg); listed in review/og-image-report.csv
        thumb, thumb_size = default_share_image()[0], default_share_image()[1]
    yt_thumb = canonical_url(f"thumbnails/{entry['video_id']}.jpg") if (THUMBNAILS_SRC_DIR / f"{entry['video_id']}.jpg").exists() else ""
    people = entry_people(entry)
    ld = None
    if page:
        info = TYPES[entry.get("type", "salon")]
        ld = lib_seo.video_graph(
            base=base_home, brand=BRAND, org_name=ORG_NAME, org_url=ORG_URL, page_url=page, name=title, description=desc, thumb=yt_thumb or thumb,
            share_image=thumb, transcript_url=canonical_url(transcript_md_href(entry)),
            video_id=entry["video_id"], upload_date=entry.get("date_published") or entry.get("date_recorded") or "",
            recorded=None if date_is_estimate(entry) else entry.get("date_recorded"), duration=entry.get("duration_seconds"),
            series_name=entry.get("series") or SERIES_GROUP[entry.get("type", "salon")],
            people=[(n, canonical_url(person_link(n)) if person_link(n) else "") for n in people],
            clips=[(f"{sp}", s, e_) for sp, s, e_ in entry_clips(entry)],
            trail=[(BRAND, base_home), (info["plural"], canonical_url(f"{info['plural'].lower()}.html")), (name, page)])
    meta = lib_seo.scholar_meta(title=name, authors=people, recorded=entry.get("date_recorded"), publisher=BRAND, url=page or clean_path(f"{slug(entry)}.html"),
                                source_url=entry["url"]) if page else []
    alt = [("text/markdown", canonical_url(transcript_md_href(entry)) or transcript_md_href(entry), f"{name}: transcript as Markdown")]
    when = entry.get("date_recorded") or entry.get("date_published") or ""
    extra = [("video:release_date", when)]
    if entry.get("duration_seconds"):
        extra.append(("video:duration", str(int(entry["duration_seconds"]))))
    return dict(title=f"{title_for_entry_meta(entry)} · {TITLE_BRAND}", social_title=title, description=desc, url=page, image=thumb,
                image_size=thumb_size, image_alt=f"Video thumbnail: {name}", og_extra=extra,
                og_type="video.other", jsonld=ld, meta=meta, alternates=alt, video_embed=f"https://www.youtube.com/embed/{entry['video_id']}")


PERSON_ROLES_FILE = ROOT / "data" / "person-roles.json"
_PERSON_ROLES = None


def person_role(p):
    """'Artist' for everyone with an artist page unless data/person-roles.json says otherwise ("" = no role shown)."""
    global _PERSON_ROLES
    if _PERSON_ROLES is None:
        _PERSON_ROLES = json.loads(PERSON_ROLES_FILE.read_text()).get("roles", {}) if PERSON_ROLES_FILE.exists() else {}
    return _PERSON_ROLES.get(p["id"], "Artist")


def person_role_sentence(name, role, location):
    """'Lee Day is an artist based in Bearsville, NY, USA.' -- the opening of an artist page's meta description."""
    plural = role.endswith("s") and not role.endswith("ss")
    noun = role[0].lower() + role[1:]       # "Art historian" -> "art historian"; the name keeps its own styling (cari ann shim sham)
    if plural:
        lead = f"{name} are {noun}"
    else:
        lead = f"{name} is {'an' if noun[:1] in 'aeiou' else 'a'} {noun}"
    return f"{lead} based in {location}." if location else f"{lead}."


def seo_for_person(p):
    page = canonical_url(f"artist-{p['id']}.html")
    n_rec, n_men = len(p["speaks"]), len(p["mentions"])
    role = person_role(p)
    name = seo_display_name(p["name"])      # the name people search ("DJ Spooky aka Paul D. Miller"); the visible H1 is unchanged
    if role:
        # Colin 2026-12-21: "Name, Artist" in the title and an "is an artist based in ..." description, so a search for
        # "Lee Day artist" finds the page as well as "Lee Day". Counts follow while there is room (about 158 characters).
        plural = role.endswith("s") and not role.endswith("ss")
        bits = []
        if n_rec:
            bits.append(f"{'Speak' if plural else 'Speaks'} in {n_rec} recording{'s' if n_rec != 1 else ''}")
        if n_men:
            bits.append(f"{'are' if plural else 'is'} named in {n_men} passage{'s' if n_men != 1 else ''}" if bits
                        else f"Named in {n_men} passage{'s' if n_men != 1 else ''}")
        counts = " and ".join(bits)
        lead = person_role_sentence(name, role, p.get("location"))
        options = ([f"{lead} {counts} in the Techspressionism Video Archive, with timestamped quotes and links.",
                    f"{lead} {counts} in the Techspressionism Video Archive."] if counts else []) + \
                  [f"{lead} Talks, quotes and links in the Techspressionism Video Archive.",
                   f"{lead} In the Techspressionism Video Archive."]
        desc = next((o for o in options if len(o) <= 158), lib_seo.clip_text(options[-1]))
        title_name = f"{name}, {role}"
    else:
        bits = []
        if n_rec:
            bits.append(f"speaks in {n_rec} recording{'s' if n_rec != 1 else ''}")
        if n_men:
            bits.append(f"is named in {n_men} passage{'s' if n_men != 1 else ''}")
        if p["exhibitions"]:
            bits.append(f"appears in {len(p['exhibitions'])} exhibition{'s' if len(p['exhibitions']) != 1 else ''} on techspressionism.com")
        lead = name + (f" ({p['location']})" if p.get("location") else "")
        desc = _ensure_brand_mention(lib_seo.clip_text(
            f"{lead} {' and '.join(bits) if bits else 'appears in the Techspressionism Video Archive'}. "
            "Timestamped transcript passages with links to the video, and links to their website and social pages."),
            "In the Techspressionism Video Archive,")
        title_name = name
    same_as = [u for k in ("website", "instagram", "wikipedia", "twitter", "nft") for u in p["links"].get(k, [])]
    ld = None
    if page:
        base_home = canonical_url("")
        apps = [(entry_heading(r["ent"]), canonical_url(f"{slug(r['ent'])}.html")) for r in
                sorted(p["speaks"].values(), key=lambda r: r["ent"].get("date_recorded") or "", reverse=True)[:10]]
        # jobTitle only for one person (a duo or pair is not one Person with a job title)
        job = role if role and not (role.endswith("s") and not role.endswith("ss")) and "duo" not in role.lower() else ""
        ld = lib_seo.person_graph(base=base_home, brand=BRAND, org_name=ORG_NAME, org_url=ORG_URL, page_url=page, name=p["name"], description=desc,
                                  aliases=p.get("aliases") or [], same_as=same_as, appearances=apps,
                                  trail=[(BRAND, base_home), ("Artists", canonical_url("artists.html")), (p["name"], page)],
                                  job_title=job, location=p.get("location") or "", page_name=title_name)
    if not page:
        image, size = "", ("1280", "720")
    else:
        image, size = default_share_image()
    return dict(title=f"{title_name} · {TITLE_BRAND}", social_title=f"{title_name} · {BRAND}", description=desc,
                url=page, image=image, image_size=size, image_alt=f"{p['name']}: {BRAND}", og_type="profile", jsonld=ld, meta=[], alternates=[], video_embed="")


def archive_stats(corpus):
    years = [int(x["date_recorded"][:4]) for x in corpus if len(x.get("date_recorded") or "") >= 7 and not date_is_estimate(x)]   # a year-only placeholder date is ignored
    first = min(years + [int(v) for v in SITE_CONFIG.get("series_start_years", {}).values()]) if years else 2020
    return {"n": len(corpus), "hours": round(sum(x.get("duration_seconds") or 0 for x in corpus) / 3600),
            "first": first, "last": max(years) if years else first,
            "by_type": {k: sum(1 for x in corpus if x.get("type", "salon") == k) for k in TYPES},
            "as_of": datetime.date.today().strftime("%B %Y")}


def archive_summary(st):
    return lib_seo.clip_text(
        f"{st['n']} Techspressionism salons, interviews, roundtables & presentations ({st['hours']} hrs, {st['first']}–{st['last']}) "
        f"— searchable, citable, linked to the exact video moment.")


def default_share_image():
    """The picture shown when a page that is not a recording is shared: assets/og-default.jpg, 1200x630, published at og/default.jpg.
    Falls back to the techspressionism.com image in data/site-config.json only if that file is missing."""
    if OG_DEFAULT_SRC.exists():
        return canonical_url("og/default.jpg"), (str(OG_W), str(OG_H))
    return (SITE_CONFIG.get("og_image_url") or "https://techspressionism.com/wp-content/uploads/2022/04/techspressionism_digital_and_beyond.jpg",
            (str(SITE_CONFIG.get("og_image_width") or 1920), str(SITE_CONFIG.get("og_image_height") or 1440)))


def make_og_images(corpus):
    """Publish each recording's share picture (assets/og/<video id>.jpg, 1200x630, collected by scripts/collect-og-images.py from the
    local video folders and the techspressionism.com featured images) as site/og/<id>.jpg, plus og/default.jpg (assets/og-default.jpg)
    for every page without one. Returns how many recordings have their own picture."""
    OG_OUT_DIR.mkdir(exist_ok=True)
    if OG_DEFAULT_SRC.exists():
        shutil.copy2(OG_DEFAULT_SRC, OG_OUT_DIR / "default.jpg")
    have = 0
    for entry in corpus:
        src = OG_SRC_DIR / f"{entry['video_id']}.jpg"
        if src.exists():
            shutil.copy2(src, OG_OUT_DIR / src.name)
            have += 1
    return have


def seo_for_home(corpus):
    st = archive_stats(corpus)
    desc = archive_summary(st)
    page = canonical_url("")
    ld = None
    if page:
        ld = lib_seo.home_graph(base=page, brand=BRAND, org_name=ORG_NAME, org_url=ORG_URL, description=desc, first_year=st["first"],
                                last_year=st["last"], csv_url=canonical_url("data/recordings.csv"), license_url=SITE_CONFIG.get("license_url") or "",
                                doi=SITE_CONFIG.get("zenodo_doi") or "", youtube_channel=SITE_CONFIG.get("youtube_channel_url") or "")
    return dict(title=f"{BRAND}: Watch and Search Salons, Interviews & More", social_title=BRAND, description=desc,
                url=page, image=default_share_image()[0] if page else "", image_size=default_share_image()[1], og_type="website", jsonld=ld, meta=[],
                alternates=[("text/plain", canonical_url("llms.txt") or "llms.txt", "llms.txt")], video_embed="")


def subscribe_url():
    """The channel's subscribe link: ?sub_confirmation=1 opens YouTube's subscribe prompt on arrival (Claude, 2026-10-29, for
    the YouTube subscriber initiative). site-config youtube_subscribe_url overrides it; set it to "" to drop every Subscribe link."""
    return SITE_CONFIG.get("youtube_subscribe_url", "https://www.youtube.com/@techspressionism?sub_confirmation=1")


def subscribe_link_html(trail=" &#47;&#47; ", short=False):
    """'Subscribe on YouTube' for the Watch on YouTube line, followed by the line's own separator; empty when switched off.
    short: the words ' on YouTube' sit in a span that a narrow phone hides (CSS .sub-yt), so the line does not grow a row."""
    u = subscribe_url()
    label = 'Subscribe<span class="sub-yt"> on YouTube</span>' if short else 'Subscribe on YouTube'
    return f'<a href="{e(u)}" target="_blank" rel="noopener">{label}</a>{trail}' if u else ""


FOOTER = ('<footer class="sitefoot" data-pagefind-ignore><a href="about.html">About the archive and how to cite it</a> &middot; '
          '<a href="https://techspressionism.com/artists/">Artist Index</a> &middot; '
          '<a href="data/recordings.csv">Recordings (CSV)</a> &middot; <a href="llms.txt">llms.txt</a>'
          + (f' &middot; {subscribe_link_html(trail="")}' if subscribe_url() else '')
          # "Cite this archive" with the Zenodo concept DOI (Colin 2026-11-24): its own line under the links, so academics see a citable DOI on every page
          + (f'<br><span class="cite-archive">Cite this archive: <a href="https://doi.org/{e(SITE_CONFIG["zenodo_doi"])}">doi:{e(SITE_CONFIG["zenodo_doi"])}</a></span>'
             if SITE_CONFIG.get("zenodo_doi") else '') + '</footer>')


def google_tag_snippet():
    """The Google Tag that reports into the same GA4 property as the rest of techspressionism.com (data/site-config.json google_tag_id).
    The archive is static files outside WordPress's own templating, so Site Kit's tag never reached these pages before this."""
    tag_id = SITE_CONFIG.get("google_tag_id")
    if not tag_id:
        return ""
    return (f'<script async src="https://www.googletagmanager.com/gtag/js?id={e(tag_id)}"></script>\n'
            f'<script>window.dataLayer=window.dataLayer||[];function gtag(){{dataLayer.push(arguments);}}'
            f'gtag(\'js\',new Date());gtag(\'config\',\'{tag_id}\');</script>\n')


def add_seo(page_html, filename, seo):
    """Replace the <title>, add the description / social / JSON-LD tags before </head>, and the small footer
    inside <main> (the fallback for a single-column page -- a two-column page already places FOOTER itself,
    at the bottom of its own content column rather than after the whole layout)."""
    title = seo["title"]
    suffix = f" · {TITLE_BRAND}"
    if len(title) > 100 and title.endswith(suffix):        # search results show about 60 characters: a long title keeps its own words, not the site name
        title = title[:-len(suffix)]
    page_html = re.sub(r"<title>.*?</title>", lambda m: f"<title>{e(title)}</title>", page_html, count=1, flags=re.S)
    tags = lib_seo.head_tags(title=seo["social_title"], description=seo["description"], url=seo["url"], image=seo["image"],
                             og_type=seo["og_type"], site_name=BRAND, jsonld=seo["jsonld"], meta=seo["meta"],
                             alternates=seo["alternates"], video_embed=seo["video_embed"], image_size=seo.get("image_size", ("1280", "720")),
                             discovery=([("sitemap", "application/xml", canonical_url("sitemap.xml"), "Sitemap"),
                                         ("alternate", "text/plain", canonical_url("llms.txt"), "llms.txt: Markdown index of the archive for AI tools")]
                                        if canonical_base() else ()),
                             image_alt=seo.get("image_alt") or (SITE_CONFIG.get("og_image_alt") or "Techspressionism Video Archive: a searchable, citable archive of Techspressionism salons, interviews, roundtables and presentations" if seo["image"] else ""), og_extra=seo.get("og_extra", ()))
    page_html = page_html.replace("</head>", google_tag_snippet() + tags + "\n</head>", 1)
    if "sitefoot" not in page_html:
        page_html = page_html.replace("</main>", FOOTER + "\n</main>", 1)
    return page_html


def build_collab_page():
    """Unlisted collaborator brief (Colin, 2026-09-30, for Michael Pilosov): not linked from anywhere on the
    site, always noindex regardless of the site's own beta/launch state (not the toggleable add_robots() --
    this page should never be found by search, full stop). Content mirrors the Claude Docs brief; kept as a
    static page here (not data-driven) so it survives every future push-live run untouched -- deploy-wpengine.sh
    rsyncs --delete against site/, so anything not generated by this build would be wiped by the next live push."""
    repo = "https://github.com/techspressionism/techspressionism-archive"
    body = f"""<h1>Techspressionism Archive — Collaborator Brief for Michael</h1>
<p class="meta">30 September 2026 &middot; Colin Goldberg</p>
<p>This project is the Techspressionism Video Archive: a searchable, citable archive of 148 Techspressionism
Zoom salons, interviews, roundtables and presentations, built as a static site. Staging:
<a href="https://techspressionism.github.io/techspressionism-archive/" target="_blank" rel="noopener">techspressionism.github.io/techspressionism-archive</a>.
Live: <a href="https://techspressionism.com/archive/" target="_blank" rel="noopener">techspressionism.com/archive</a>.</p>

<h2>How it's built</h2>
<p>Raw Zoom/YouTube recordings &rarr; transcribed (Zoom's own transcript when available, else Whisper) &rarr; corrected
(a controlled vocabulary for recurring mishearings, hand-verified text/speaker fixes, pyannote voice diarization for
un-diarized recordings) &rarr; merged into one file, <code>corpus/corpus.json</code> &rarr; a Python static-site builder
renders it to plain HTML plus a search index &rarr; deployed to GitHub Pages (staging) and WP Engine (live).</p>
<p>No framework, no database, no server-side code. Everything is plain Python scripts, numbered by pipeline stage
(<a href="{e(repo)}/tree/main/scripts" target="_blank" rel="noopener"><code>scripts/01-...</code> through <code>scripts/06-...</code></a>).</p>

<h2>Where things live (<a href="{e(repo)}" target="_blank" rel="noopener">github.com/techspressionism/techspressionism-archive</a>, public)</h2>
<table>
<tr><th>Folder</th><th>What's in it</th></tr>
<tr><td><code>corpus/</code></td><td>The built transcripts, one JSON + one Markdown per recording, tracked in git</td></tr>
<tr><td><code>data/</code></td><td>Config, the vocabulary correction list, per-recording corrections</td></tr>
<tr><td><code>scripts/</code></td><td>The whole pipeline</td></tr>
<tr><td><code>site/</code></td><td>Build output, regenerated, not tracked</td></tr>
<tr><td><code>raw/</code></td><td>Intermediate pipeline cache (audio, Whisper output) &mdash; not tracked, not needed for site/search work</td></tr>
<tr><td><code>private/</code></td><td>Colin's own working notes and credentials &mdash; not shared, not needed for search work</td></tr>
</table>

<h2>Custom tools built for this project</h2>
<p>Beyond the numbered pipeline stages, a few purpose-built tools worth knowing about:</p>
<ul>
<li><strong>Nametag</strong> (<a href="{e(repo)}/blob/main/scripts/03c-nametag.py" target="_blank" rel="noopener"><code>scripts/03c-nametag.py</code></a>) &mdash; reads on-screen Zoom speaker-name labels off the video via OCR, for recordings where the transcript source alone doesn't say who's speaking.</li>
<li><strong>Diarization</strong> (<a href="{e(repo)}/blob/main/scripts/03d-diarize.py" target="_blank" rel="noopener"><code>scripts/03d-diarize.py</code></a>) &mdash; pyannote voice-clustering splits a recording into anonymous voices, then names them by combining with Nametag's readings.</li>
<li><strong>voice-match.py</strong> &mdash; biometric voice enrollment/matching (currently only Colin is enrolled; privacy-gated, a match is always a suggestion a human confirms, never auto-applied).</li>
<li><strong>TextReview</strong> (<a href="{e(repo)}/blob/main/scripts/textreview.py" target="_blank" rel="noopener"><code>scripts/textreview.py</code></a>, run locally) &mdash; Colin's correction UI: fix wording next to the video, approve or revert, all logged.</li>
<li><strong>NameReview</strong> (<a href="{e(repo)}/blob/main/scripts/namereview.py" target="_blank" rel="noopener"><code>scripts/namereview.py</code></a>, run locally) &mdash; put a name on each diarized voice once, confirmed by listening to short audio clips.</li>
<li><strong>TSedit</strong> &mdash; a fuller invite-only review/edit web app for Wikipedia-style logged corrections by multiple people; built and tested, not yet deployed.</li>
<li><strong>Editable transcript round-trip</strong> (<a href="{e(repo)}/blob/main/scripts/import-edited-transcript.py" target="_blank" rel="noopener"><code>scripts/import-edited-transcript.py</code></a>) &mdash; download a transcript as .txt with timecodes, edit it externally, send it back to apply the corrections.</li>
</ul>

<h2>Deploying: staging and live</h2>
<p>Two separate destinations, two separate triggers:</p>
<p><strong>Staging</strong> &mdash; any push to <code>main</code> on GitHub. A GitHub Actions workflow builds the site
automatically and publishes it to techspressionism.github.io/techspressionism-archive. This is the review copy:
noindexed, not the public address, used to check a change before it goes further. Nothing manual about it &mdash;
merging a PR to <code>main</code> is enough.</p>
<p><strong>Live</strong> &mdash; a separate, deliberate step: <a href="{e(repo)}/blob/main/scripts/push-live.sh" target="_blank" rel="noopener"><code>scripts/push-live.sh</code></a>,
run by Colin only (it needs his WP Engine SSH key unlocked). It checks the latest commit is on GitHub and staging
deployed cleanly, builds a production version of the site (a different canonical URL baked in), takes a rollback
snapshot, copies the built site over SSH (rsync) to WP Engine &mdash; the actual host for techspressionism.com &mdash;
and then checks the live pages. WP Engine is a managed WordPress host; the archive itself isn't a WordPress feature,
it's a static site copied into a subfolder (<code>archive/</code>) of that same install, served at
techspressionism.com/archive.</p>
<p>So: a merged PR reaches staging on its own. Reaching the live site is always Colin's own separate action, never automatic.</p>

<h2>Where his search experience fits</h2>
<p>Search today is <a href="https://pagefind.app" target="_blank" rel="noopener">Pagefind</a>: a static, client-side
index built at site-build time, no server. This is the most likely place for him to add real value &mdash; query
relevance, ranking, the existing type/year/speaker/country filters, or a different engine entirely if Pagefind's
ceiling is too low.</p>

<h2>Getting started</h2>
<ol>
<li>Clone the repo: <code>git clone {e(repo)}.git</code></li>
<li><code>python3 -m venv .venv &amp;&amp; .venv/bin/pip install -r requirements.txt</code> (only Stage 3, Whisper transcription, needs this; most scripts are stdlib-only)</li>
<li><code>python3 scripts/06-build-site.py</code> builds <code>site/</code> from the current <code>corpus/corpus.json</code></li>
<li><code>cd site &amp;&amp; python3 -m http.server</code> to preview locally</li>
<li><a href="{e(repo)}/blob/main/README.md" target="_blank" rel="noopener"><code>README.md</code></a> has more pipeline detail, though parts are dated;
<a href="{e(repo)}/blob/main/docs/Techspressionism-Archive-Manual.md" target="_blank" rel="noopener"><code>docs/Techspressionism-Archive-Manual.md</code></a> is the reader-facing guide</li>
</ol>

<h2>Access Colin needs to grant</h2>
<ul class="checklist">
<li>Add Michael as a collaborator on the GitHub repo (<a href="{e(repo)}/settings/access" target="_blank" rel="noopener">Settings &rarr; Collaborators</a>) &mdash; covers cloning, branching, and opening pull requests.</li>
<li>Only if he'll run the heavier local pipeline stages (Whisper transcription, voice diarization) that need the original recordings: share remote access to Colin's Mac, where the source videos live.</li>
<li>Not needed for search/site work, hold unless he's doing a live deploy himself: WP Engine SSH access.</li>
</ul>

<h2>How we'll collaborate (recommended)</h2>
<p>Branch + pull request, always &mdash; never a direct commit to <code>main</code>. Colin and Claude push to
<code>main</code> regularly for day-to-day content work, so a long-lived branch will drift fast; keep branches
short-lived and pull <code>main</code> often.</p>
<p>Given his strength, the cleanest split of ownership: Michael takes the search/Pagefind side
(<code>scripts/06-build-site.py</code>'s search integration, the Pagefind config and index behavior); Colin + Claude
keep owning the transcript pipeline and corpus corrections. Two people editing the <em>same</em> file at the same
time is the main source of merge pain here &mdash; scoping his early work to search-specific code keeps that low
while he gets oriented.</p>
<p>Open a PR even for a small change, with a one-line description of what and why. That gives Colin a clean point
to review and approve before it reaches <code>main</code>, and a record of why each change was made &mdash; useful
later, since this is a one-person-plus-Claude project becoming a two-person one.</p>
<p>Anything touching what's already live, or the deploy process itself (<code>push-live.sh</code>, WP Engine
credentials), stays a deliberate, separate step with Colin's go-ahead &mdash; Michael's work reaches staging through
an ordinary PR merge; going live is not automatic.</p>
"""
    style = """<style>
  .collab-page{max-width:42rem;margin:0 auto;padding:2.5rem 1.25rem 4rem;line-height:1.55;color:#222}
  .collab-page h1{font-family:"Kanit",sans-serif;font-style:italic;font-weight:800;font-size:1.8rem;margin:0 0 .3rem}
  .collab-page .meta{color:#666;margin:0 0 1.5rem;font-size:.92rem}
  .collab-page h2{font-family:"Lato",sans-serif;text-transform:uppercase;letter-spacing:.02em;font-size:1.05rem;border-top:1px solid #FF0000;padding-top:1.5rem;margin:2.2rem 0 .8rem}
  .collab-page p{margin:0 0 1rem}
  .collab-page code{background:#f3f3f3;padding:.1rem .3rem;border-radius:.2rem;font-size:.92em}
  .collab-page table{border-collapse:collapse;width:100%;margin:0 0 1rem;font-size:.95rem}
  .collab-page th,.collab-page td{text-align:left;padding:.4rem .6rem;border:1px solid #ddd;vertical-align:top}
  .collab-page ul,.collab-page ol{margin:0 0 1rem;padding-left:1.4rem}
  .collab-page li{margin:0 0 .4rem}
  .collab-page ul.checklist{list-style:none;padding-left:0}
  .collab-page ul.checklist li{padding-left:1.6rem;position:relative}
  .collab-page ul.checklist li::before{content:"\\2610";position:absolute;left:0;color:#FF0000}
  .collab-page a{color:#FF0000}
</style>"""
    return (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<meta name="robots" content="noindex, nofollow">\n'
            f'<title>Collaborator Brief — Techspressionism Archive</title>\n{FONT_LINKS}\n{style}\n'
            f'</head>\n<body>\n<main class="collab-page">\n{body}\n</main>\n</body>\n</html>\n')


def build_about(corpus):
    st = archive_stats(corpus)
    tn = st["by_type"]
    example = max((x for x in corpus if x.get("type", "salon") == "salon"), key=lambda x: x["number"])
    ex_title = entry_heading(example)
    ex_cite = (f'Speaker Name, &ldquo;{e(series_name(example))}: {e(example.get("session_title") or "Untitled")},&rdquo; {e(BRAND)}, '
               f'{e(fmt_date(example.get("date_recorded")))}, streaming video, 00:12:34, {e(example["url"])}&amp;t=754s.')
    page = canonical_url("about.html")
    desc = lib_seo.clip_text("What the Techspressionism Video Archive contains, how its transcripts are made and how accurate they are, "
                             "how to cite a passage, and where to download the data.")
    body = f"""<h1>About the {e(BRAND)}</h1>
<p>The {e(BRAND)} is a searchable, citable archive of the recordings published on the Techspressionism YouTube channel.
It holds {st['n']} recordings, {st['hours']} hours in all, made between {st['first']} and {st['last']}: {tn.get('salon', 0)} Techspressionist
<a href="salons.html">salons</a>, {tn.get('interview', 0)} artist <a href="interviews.html">interviews</a>,
{tn.get('roundtable', 0)} <a href="roundtables.html">roundtables</a> and {tn.get('presentation', 0)} <a href="presentations.html">presentations</a>.
It is a research tool for scholars, historians, students and anyone interested in Techspressionism, the art and technology community
described at <a href="{e(ORG_URL)}" target="_blank" rel="noopener">techspressionism.com</a>. As of {st['as_of']}.</p>
<h2>What you can do here</h2>
<ul>
<li><strong>Search</strong> every recording at once from the home page. A search matches whole words and shows the sentence in context with a citation.</li>
<li><strong>Read a transcript</strong> beside its video. Every paragraph carries a timecode button that plays the video from that moment.</li>
<li><strong>Find an artist</strong> in the <a href="artists.html">Artists</a> list: where they speak, where others name them, and links to their own pages.</li>
</ul>
<h2>How the transcripts are made</h2>
<p>Where Zoom produced a transcript it is used, because it labels who is speaking; otherwise the audio is transcribed with Whisper, an open
speech-recognition program, and where neither exists YouTube's captions are used. Timestamps are matched to the YouTube video, including for recordings
edited before upload. A speaker's name is shown only when it is supported by Zoom's own label, the speaker list in the video description, or a person who
has listened and confirmed it. Otherwise the passage is marked <em>Unattributed</em> and is not offered as a search result, because a passage
without a confirmed speaker cannot be cited.</p>
<p><strong>Transcripts are machine-generated and contain errors.</strong> Names, art terms and technical vocabulary are the most likely to be wrong.
Verify every quotation against the recording before citing it.</p>
<h2>How to cite</h2>
<p>Cite the passage with its speaker, the recording, the date, the timestamp and the YouTube address of the recording, which is permanent.
Every search result offers a ready-made citation with a Copy Citation button. The form is:</p>
<p class="cite-example">{ex_cite}</p>
<p>The example uses {e(ex_title)}; each recording page also shows its own citation line.</p>
{f'<p>To cite the archive as a whole, cite its permanent deposit: Goldberg, Colin. <em>{e(BRAND)}</em>. Zenodo. <a href="https://doi.org/{e(SITE_CONFIG["zenodo_doi"])}">https://doi.org/{e(SITE_CONFIG["zenodo_doi"])}</a>.</p>' if SITE_CONFIG.get("zenodo_doi") else ''}
<h2>Data and reuse</h2>
<ul>
<li><a href="data/recordings.csv">recordings.csv</a>: every recording with its title, dates, YouTube address and duration.</li>
<li>Each transcript as plain Markdown: <code>transcripts/&lt;recording&gt;.md</code>, for example <a href="{e(transcript_md_href(example))}">{e(slug(example))}.md</a>.
The recording pages link to theirs.</li>
<li><a href="llms.txt">llms.txt</a>: a Markdown index of the archive for AI assistants and search tools.{' <a href="sitemap.xml">sitemap.xml</a> lists every page.' if canonical_base() else ''}</li>
{f'<li>Permanent deposit with a DOI: <a href="https://doi.org/{e(SITE_CONFIG["zenodo_doi"])}">{e(SITE_CONFIG["zenodo_doi"])}</a>.</li>' if SITE_CONFIG.get("zenodo_doi") else ''}
</ul>
{f'<p>Reuse of the transcripts: <a href="{e(SITE_CONFIG["license_url"])}">{e(SITE_CONFIG.get("license_name") or "licence")}</a>.</p>' if SITE_CONFIG.get("license_url") else ''}
<p class="note">The archive is in beta and pages may change. Sources: the recordings on the
<a href="{e(SITE_CONFIG.get('youtube_channel_url') or 'https://www.youtube.com/@techspressionism')}" target="_blank" rel="noopener">Techspressionism YouTube channel</a>
and the exhibition and artist pages on techspressionism.com.</p>"""
    head = build_header(NAV_CORPUS, "")
    ld = lib_seo.about_graph(base=canonical_url(""), brand=BRAND, org_name=ORG_NAME, org_url=ORG_URL, page_url=page, description=desc,
                             trail=[(BRAND, canonical_url("")), ("About", page)]) if page else None
    html_page = (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
                 f'<title>About the {e(BRAND)}</title>\n{FONT_LINKS}\n<link rel="stylesheet" href="style.css">\n'
                 f'<script>document.documentElement.className+=" js"</script>\n</head>\n<body class="person-page">\n{head}\n<main class="person about">\n{body}\n</main>\n</body>\n</html>\n')
    seo = dict(title=f"About the {BRAND}", social_title=f"About the {BRAND}", description=desc, url=page,
               image=default_share_image()[0] if page else "", image_size=default_share_image()[1],
               og_type="website", jsonld=ld, meta=[], alternates=[], video_embed="")
    return add_seo(html_page, "about.html", seo)


def write_site_files(corpus):
    """Files for crawlers and AI tools: sitemap.xml, llms.txt, robots.txt, the Markdown transcripts and the recordings table."""
    (SITE_DIR / "transcripts").mkdir(exist_ok=True)
    (SITE_DIR / "data").mkdir(exist_ok=True)
    for old in (SITE_DIR / "transcripts").glob("*.md"):
        old.unlink()
    for entry in corpus:
        src = ROOT / "corpus" / f"{slug(entry)}.md"
        if src.exists():
            shutil.copy2(src, SITE_DIR / "transcripts" / src.name)
        blocks = transcript_report_blocks(entry)
        write_docx(blocks, SITE_DIR / "transcripts" / f"{slug(entry)}.docx")
        write_pdf(blocks, SITE_DIR / "transcripts" / f"{slug(entry)}.pdf")
        write_txt(blocks, SITE_DIR / "transcripts" / f"{slug(entry)}.txt")
    csv_src = ROOT / "data" / "recordings.csv"
    if csv_src.exists():
        shutil.copy2(csv_src, SITE_DIR / "data" / "recordings.csv")
    base_home = canonical_url("")
    absu = lambda rel: canonical_url(rel) or clean_path(rel)
    st = archive_stats(corpus)
    groups = []
    for key, info in TYPES.items():
        items = []
        for x in sorted((c for c in corpus if c.get("type", "salon") == key), key=list_order):
            people = entry_people(x)
            note = "; ".join(bit for bit in [fmt_date(x.get("date_recorded")) if x.get("date_recorded") else "",
                                              ", ".join(people[:4]) + (" and others" if len(people) > 4 else "")] if bit)
            items.append((entry_heading(x), absu(transcript_md_href(x)), note))
        if items:
            groups.append((f"{info['plural']} ({len(items)})", items))
    (SITE_DIR / "llms.txt").write_text(lib_seo.llms_txt(
        brand=BRAND, summary=archive_summary(st), base=base_home, about_url=absu("about.html"), csv_url=absu("data/recordings.csv"),
        groups=groups, artists_url=absu("artists.html"), sitemap_url=absu("sitemap.xml"), doi=SITE_CONFIG.get("zenodo_doi") or ""), encoding="utf-8")
    if base_home:
        def changed(*paths):
            """The date (YYYY-MM-DD) of the newest commit that touched any of the paths; empty when git cannot say."""
            try:
                out = subprocess.run(["git", "log", "-1", "--format=%cs", "--", *paths], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.strip()
            except Exception:
                out = ""
            return out
        latest = changed("corpus", "data/people.json", "scripts/06-build-site.py")
        pages = [{"loc": base_home, "lastmod": latest}, {"loc": canonical_url("about.html"), "lastmod": latest}]
        pages += [{"loc": canonical_url(f"{info['plural'].lower()}.html"), "lastmod": latest} for info in TYPES.values()]
        if ARTIST_COUNT:
            pages.append({"loc": canonical_url("artists.html"), "lastmod": latest})
        for x in corpus:
            thumb = canonical_url(f"thumbnails/{x['video_id']}.jpg")
            pages.append({"loc": canonical_url(f"{slug(x)}.html"), "lastmod": changed(f"corpus/{slug(x)}.md") or latest, "video": {
                "thumb": thumb, "title": f"{entry_heading(x)} (Transcript)", "description": entry_description(x),
                "embed": f"https://www.youtube.com/embed/{x['video_id']}", "duration": x.get("duration_seconds") or 0,
                "published": x.get("date_published") or x.get("date_recorded") or ""}})
        people_changed = changed("data/people.json") or latest
        pages += [{"loc": canonical_url(f"artist-{pp['id']}.html"), "lastmod": latest if (pp["speaks"] or pp["mentions"]) else people_changed} for pp in LISTED]
        (SITE_DIR / "sitemap.xml").write_text(lib_seo.sitemap_xml(pages), encoding="utf-8")
        if not noindex():                              # robots.txt only once the archive is meant to be found
            (SITE_DIR / "robots.txt").write_text(lib_seo.robots_txt(canonical_url("sitemap.xml"), SITE_CONFIG.get("allow_ai_training_crawlers", True)), encoding="utf-8")
        else:
            (SITE_DIR / "robots.txt").unlink(missing_ok=True)
    else:
        (SITE_DIR / "sitemap.xml").unlink(missing_ok=True)
        (SITE_DIR / "robots.txt").unlink(missing_ok=True)




def main():
    no_index = "--no-index" in sys.argv
    with open(CORPUS_JSON) as f:
        corpus = json.load(f)

    NAV_CORPUS[:] = corpus
    PAGE_NAMES.clear()
    PAGE_NAMES.update({slug(x): page_name(x) for x in corpus})
    load_people(corpus)
    SITE_DIR.mkdir(exist_ok=True)
    global CSS_VERSION
    css_text = STYLE + PERSON_CSS + WP_MENU_CSS + SUBNAV_CSS + ("" if SITE_CONFIG.get("show_search_filters") else HIDE_FILTERS_CSS) + ("" if SITE_CONFIG.get("show_type_pills") else HIDE_PILLS_CSS)
    CSS_VERSION = hashlib.md5(css_text.encode()).hexdigest()[:8]
    (SITE_DIR / "style.css").write_text(STYLE + PERSON_CSS + WP_MENU_CSS + SUBNAV_CSS + ("" if SITE_CONFIG.get("show_search_filters") else HIDE_FILTERS_CSS) + ("" if SITE_CONFIG.get("show_type_pills") else HIDE_PILLS_CSS))
    for old in SITE_DIR.glob("*.html"):                     # the old .html addresses are gone
        if old.name != "index.html":
            old.unlink()
    for folder in [d for d in SITE_DIR.iterdir() if d.is_dir() and re.match(
            r"^(?:(?:salon|interview|roundtable|presentation)-[0-9]{3}(?:-[a-z0-9-]+)?|about|artist|salons|interviews|roundtables|presentations)$", d.name)]:
        shutil.rmtree(folder)
    write_page("", add_seo(add_robots(build_index(corpus), "index.html"), "index.html", seo_for_home(corpus)), 0)
    write_page("about", add_robots(build_about(corpus), "about.html"), 1)
    write_page("collab", build_collab_page(), 1)   # unlisted collaborator brief -- never linked, always noindex; see build_collab_page()
    by_type = {}
    for entry in sorted(corpus, key=list_order):      # newest first, as on the home page
        by_type.setdefault(entry.get("type", "salon"), []).append(entry)
    for stype, entries in by_type.items():             # one landing page per category: featured + recent + full list
        info = TYPES[stype]
        write_page(info["plural"].lower(), add_robots(build_category_page(stype, entries), f"{info['plural'].lower()}.html"), 1)
    if ARTIST_COUNT:                                    # Artists' own landing page: the full A-Z directory, no featured/recent (not recordings)
        write_page("artists", add_robots(build_artists_page(corpus), "artists.html"), 1)
    for entry in corpus:
        write_page(PAGE_NAMES[slug(entry)], add_seo(add_robots(build_session_page(entry, by_type[entry.get('type', 'salon')]), f"{slug(entry)}.html"),
                                                    f"{slug(entry)}.html", seo_for_entry(entry)), 1)
        write_moved_stub(slug(entry), PAGE_NAMES[slug(entry)])
    # A recording whose title changed keeps its earlier titled address working (data/session-slug-redirects.json: old -> base id)
    _sr = ROOT / "data" / "session-slug-redirects.json"
    for _old, _base in ({k: v for k, v in json.loads(_sr.read_text()).items() if k != "_comment"} if _sr.exists() else {}).items():
        if _base in PAGE_NAMES and _old != PAGE_NAMES[_base] and not (SITE_DIR / _old / "index.html").exists():
            write_moved_stub(_old, PAGE_NAMES[_base], _base)

    if os.environ.get("TVA_WIKIPEDIA_OFFLINE") == "1":
        WIKI.update(lib_wikipedia.refresh(LISTED, offline=True))
    else:
        WIKI.update(lib_wikipedia.refresh(LISTED))       # checks each article's revision; only changed ones are fetched again
    (SITE_DIR / "artist-images").mkdir(exist_ok=True)
    for pid, w in WIKI.items():
        if w.get("image") and (lib_wikipedia.IMG_DIR / f"{pid}.jpg").exists():
            shutil.copy2(lib_wikipedia.IMG_DIR / f"{pid}.jpg", SITE_DIR / "artist-images" / f"{pid}.jpg")
    for pp in LISTED:                                   # only artists heard or named in the recordings have a page
        write_page(f"artist/{pp['id']}", add_seo(add_robots(build_person_page(pp), f"artist-{pp['id']}.html"),
                                                 f"artist-{pp['id']}.html", seo_for_person(pp)), 2)
    # the with-portrait version of every artist page, for the review tool's Publish button (uploaded to the plugin, never deployed as is)
    VARIANT_DIR = ROOT / "site-variants"
    VARIANT_DIR.mkdir(exist_ok=True)
    for pp in LISTED:
        v = add_seo(add_robots(build_person_page(pp, variant=True), f"artist-{pp['id']}.html"), f"artist-{pp['id']}.html", seo_for_person(pp))
        if 'rel="icon"' not in v:
            v = v.replace("</head>", favicon_tags() + "</head>", 1)
        (VARIANT_DIR / f"{pp['id']}.html").write_text(nest(v, 2))
    listed_ids = {pp["id"] for pp in LISTED}
    for old_id, new_id in ARTIST_REDIRECTS.items():
        if old_id not in listed_ids:                    # never shadow a real page with a stale redirect entry
            write_artist_redirect_stub(old_id, new_id)
    (SITE_DIR / "data").mkdir(exist_ok=True)      # the names the home page's search checks a query against, to put an artist's own page first
    (SITE_DIR / "data" / "artists-search.json").write_text(json.dumps([
        {"n": pp["name"], "a": pp.get("aliases") or [], "u": f"artist/{pp['id']}/", "l": pp.get("location") or "", "r": len(pp["speaks"]), "m": len(pp["mentions"]),
         "i": (f"artist-images/portrait-{PORTRAITS[pp['id']]['file']}" if pp["id"] in PORTRAITS and (PORTRAIT_DIR / PORTRAITS[pp["id"]]["file"]).exists()
               else f"artist-images/{pp['id']}.jpg" if (WIKI.get(pp["id"]) or {}).get("image") else "")} for pp in LISTED], ensure_ascii=False, separators=(",", ":")))
    write_site_files(corpus)
    print(f"{len(LISTED)} artist pages (people heard or named in the recordings; {len(PEOPLE)} in the directory)")
    if AUTO_PRESENTATION_SLUGS:
        print(f"{len(AUTO_PRESENTATION_SLUGS)} sessions got a Participants timecode detected from the transcript "
              f"(no manually-curated one to use) -- spot-check: {', '.join(AUTO_PRESENTATION_SLUGS[:8])}"
              + (f", +{len(AUTO_PRESENTATION_SLUGS) - 8} more" if len(AUTO_PRESENTATION_SLUGS) > 8 else ""))
    (SITE_DIR / "times").mkdir(exist_ok=True)
    for sl, data in TIMES.items():
        (SITE_DIR / "times" / f"{sl}.json").write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    THUMBNAILS_OUT_DIR.mkdir(exist_ok=True)
    SMALL_THUMBS_OUT_DIR.mkdir(exist_ok=True)
    for src in SMALL_THUMBS_SRC_DIR.glob("*.jpg"):
        shutil.copy2(src, SMALL_THUMBS_OUT_DIR / src.name)
    copied = 0
    for entry in corpus:
        src = THUMBNAILS_SRC_DIR / f"{entry['video_id']}.jpg"
        if src.exists():
            shutil.copy2(src, THUMBNAILS_OUT_DIR / src.name)
            copied += 1
    framed = lib_frame.apply_frame(SITE_DIR, lib_frame.load_frame(SITE_CONFIG))
    print(f"Site frame: main-site menu and footer added to {framed} pages")
    print(f"Wrote {len(corpus) + 2} files to {SITE_DIR}, copied {copied} promo images, {make_og_images(corpus)} share pictures (of {len(corpus)}; the rest use the default)")

    if no_index:
        print("Skipped Pagefind indexing (--no-index). Run: npx -y pagefind --site site")
        return

    print("Running Pagefind...")
    result = subprocess.run(
        ["npx", "-y", "pagefind", "--site", str(SITE_DIR)],
        capture_output=True, text=True,
    )
    print(result.stdout[-2000:])
    if result.returncode != 0:
        print(result.stderr[-2000:], file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
