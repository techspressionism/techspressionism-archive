"""Shared site frame: the main techspressionism.com menu and footer on every archive page.

WordPress is the single source (Colin, 9 December 2026: "one site, not two"; WP is the source of truth and the
archive follows). The WordPress child theme serves the current menu and footer at /wp-json/ts/v1/frame as
{version, menu_html, footer_html, css}. This module:

  1. load_frame(): fetches that endpoint at build time (data/site-config.json "frame_url"), saves a copy to
     data/site-frame.json, and falls back to that saved copy when the site cannot be reached (offline builds, CI
     without network). No copy and no network = no frame, and the archive builds exactly as before.
  2. apply_frame(): bakes it into every built page -- the menu button goes at the start of the header's
     .wpgroup (next to "Techspressionism.com" and the language menu), the menu overlay and the shared footer go
     just before </body>, the CSS into <head>. Nothing else in the archive's own layout changes: its title,
     category links, search box, player, transcripts and artist pages are untouched.
  3. A small script on each page re-fetches the endpoint (same origin, cached 5 minutes by WordPress) and swaps
     in the newer menu/footer only when its version differs from the baked one, so a menu change made in
     WordPress shows up on the archive without a rebuild.

Everything the frame adds carries data-pagefind-ignore, so archive search results never match menu or footer text.
"""
import json
import re
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRAME_CACHE = ROOT / "data" / "site-frame.json"
DEFAULT_FRAME_URL = "https://techspressionism.com/wp-json/ts/v1/frame"

# Archive-only adjustments: the menu button sits inline in the archive header instead of fixed at the corner.
ARCHIVE_CSS = (
    ".wpgroup .tsf-toggle{position:static;width:36px;height:36px;padding:7px;margin-right:6px;color:#000;flex:0 0 auto}"
    ".wpgroup .tsf-toggle span{background:#000}"
    "body.tsf-open{overflow:hidden}"
    ".tsf-footer{margin-top:0}"
)

LIVE_JS = """<script data-pagefind-ignore>
(function(){
  var ov=document.getElementById('tsf-overlay'); if(!ov) return;
  function open(){ov.hidden=false;document.body.classList.add('tsf-open');document.querySelectorAll('.tsf-toggle').forEach(function(b){b.setAttribute('aria-expanded','true')});var c=ov.querySelector('.tsf-close');if(c)c.focus();}
  function close(){ov.hidden=true;document.body.classList.remove('tsf-open');document.querySelectorAll('.tsf-toggle').forEach(function(b){b.setAttribute('aria-expanded','false')});}
  document.addEventListener('click',function(e){
    if(e.target.closest('.tsf-toggle')){e.preventDefault();open();}
    else if(e.target.closest('.tsf-close')){e.preventDefault();close();}
  });
  document.addEventListener('keydown',function(e){if(e.key==='Escape'&&!ov.hidden)close();});
  // Live refresh: swap in the current WordPress menu/footer if it changed since this page was built.
  var baked=document.documentElement.getAttribute('data-tsf-version');
  if(!window.fetch||!baked) return;
  fetch('/wp-json/ts/v1/frame',{credentials:'omit'}).then(function(r){return r.ok?r.json():null}).then(function(f){
    if(!f||!f.version||f.version===baked) return;
    var t=document.createElement('template');
    t.innerHTML=f.menu_html; var nov=t.content.querySelector('.tsf-overlay'); var nav=nov&&nov.querySelector('nav');
    if(nav){var old=ov.querySelector('nav'); if(old) old.replaceWith(nav);}
    t.innerHTML=f.footer_html; var nf=t.content.querySelector('.tsf-footer'); var of=document.querySelector('.tsf-footer');
    if(nf&&of){nf.setAttribute('data-pagefind-ignore','');of.replaceWith(nf);}
    var st=document.getElementById('tsf-css'); if(st&&f.css) st.textContent=f.css+""" + json.dumps(ARCHIVE_CSS) + """;
    document.documentElement.setAttribute('data-tsf-version',f.version);
  }).catch(function(){});
})();
</script>"""


def load_frame(site_config):
    """The current frame from WordPress, else the saved copy, else None."""
    url = site_config.get("frame_url", DEFAULT_FRAME_URL)
    if url:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "techspressionism-archive-build"})
            with urllib.request.urlopen(req, timeout=15) as r:
                frame = json.loads(r.read().decode("utf-8"))
            if frame.get("menu_html") and frame.get("footer_html"):
                FRAME_CACHE.write_text(json.dumps(frame, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                return frame
        except Exception as exc:  # offline or the endpoint is not live yet
            print(f"Site frame: could not fetch {url} ({exc.__class__.__name__}); using the saved copy")
    if FRAME_CACHE.exists():
        return json.loads(FRAME_CACHE.read_text(encoding="utf-8"))
    return None


def apply_frame(site_dir, frame):
    """Bake the frame into every built HTML page. Returns the number of pages changed."""
    if not frame:
        return 0
    toggle_m = re.search(r'<button class="tsf-toggle".*?</button>', frame["menu_html"], re.S)
    overlay_m = re.search(r'<div class="tsf-overlay".*</div>\s*$', frame["menu_html"], re.S)
    if not toggle_m or not overlay_m:
        return 0
    toggle = toggle_m.group(0)
    overlay = overlay_m.group(0).replace('<div class="tsf-overlay"', '<div class="tsf-overlay" data-pagefind-ignore', 1)
    footer = frame["footer_html"].replace('<footer class="tsf-footer"', '<footer class="tsf-footer" data-pagefind-ignore', 1)
    css = f'<style id="tsf-css">{frame.get("css", "")}{ARCHIVE_CSS}</style>'
    version = frame.get("version", "")
    n = 0
    for page in Path(site_dir).rglob("*.html"):
        html = page.read_text(encoding="utf-8")
        if "tsf-overlay" in html or "</body>" not in html:
            continue
        if '<div class="wpgroup">' in html:
            html = html.replace('<div class="wpgroup">', '<div class="wpgroup">' + toggle)
        else:
            html = html.replace("<body", "<body", 1)
            html = re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + toggle.replace('class="tsf-toggle"', 'class="tsf-toggle tsf-fixed"'), html, count=1)
        html = html.replace("</head>", css + "\n</head>", 1)
        html = re.sub(r"<html\b", f'<html data-tsf-version="{version}"', html, count=1)
        idx = html.rfind("</body>")
        html = html[:idx] + overlay + "\n" + footer + "\n" + LIVE_JS + "\n" + html[idx:]
        page.write_text(html, encoding="utf-8")
        n += 1
    return n
