"""Shared site frame: the main techspressionism.com menu and footer on every archive page.

WordPress is the single source (Colin, 9 December 2026: "one site, not two"; WP is the source of truth and the
archive follows). The WordPress child theme serves the current menu and footer at /wp-json/ts/v1/frame as
{version, menu_html, footer_html, css}. This module:

  1. load_frame(): fetches that endpoint at build time (data/site-config.json "frame_url"), saves a copy to
     data/site-frame.json, and falls back to that saved copy when the site cannot be reached (offline builds, CI
     without network). No copy and no network = no frame, and the archive builds exactly as before.
  2. apply_frame(): bakes it into every built page -- the menu button goes in the archive header at the
     same spot as on the main site, the menu overlay and the shared footer go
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
    # Menu button in exactly the main site's spot (Colin, 9 December 2026: "the same place as on the main site on
    # both mobile and desktop"). Avada header v6 there: three 30x2px black lines 8px apart, 22px below the top of
    # the page, right edge on the 1200px content column, or 40px from the screen edge when narrower. The button
    # box adds 13px/29px of tap area around the lines, so top/right are offset by that much.
    "header.site{position:relative}"
    ".tsf-toggle.tsf-archive{position:absolute;top:9px;right:calc(max(40px,(100% - 1200px)/2) - 29px);"
    "width:88px;height:44px;padding:13px 29px;margin:0;background:transparent;border:0;cursor:pointer;z-index:50;"
    "display:flex;flex-direction:column;justify-content:space-between}"
    ".tsf-toggle.tsf-archive span{display:block;width:30px;height:2px;background:#000;border-radius:0}"
    # Keep the archive's own site-link/language row clear of the button. Desktop (64rem+): the right-hand group
    # moves left by just enough; the title, category links and player do not move. Tablet and phones: no room
    # for the full row, so the house link shows its icon only there and the row ends left of the button (the words stay for screen readers, and the menu itself links home).
    "@media (min-width:64rem){body:not(.home) header.site .hright{margin-right:"
    "calc(max(40px,(100vw - 1200px)/2) + 50px - max(20px,(100vw - 1344px)/2))}}"
    "@media (max-width:63.99rem){header.site .wphome span{position:absolute!important;width:1px;height:1px;overflow:hidden;"
    "clip:rect(0 0 0 0);white-space:nowrap}header.site .wphome svg{width:22px;height:22px}}"
    "@media (min-width:45rem) and (max-width:63.99rem){body:not(.home) header.site .wpgroup{padding-right:70px!important}"
    "body:not(.home) header.site .hright{width:19.5rem}}"
    "@media (max-width:44.99rem){header.site .wpgroup{padding-right:64px!important;justify-content:flex-start!important}}"
    "@media (min-width:45rem){body.home .wpstrip .wpgroup{padding-right:calc(max(40px,(100vw - 1200px)/2) + 34px)!important}}"
    # Same header controls as the main site (Colin, 10 December 2026: "the same exact header", home icon and
    # hamburger in the same exact position, translation by the same widget). Avada there: the outline home icon,
    # 34x22, 18px below the top, its right edge 14px left of the menu lines. The archive's own home link and
    # Language pill are gone; their empty .wpgroup slot keeps the rest of the header where it was.
    ".tsf-home.tsf-archive{position:absolute;top:18px;right:calc(max(40px,(100% - 1200px)/2) + 44px);z-index:50;"
    "display:block;line-height:0;color:#000}"
    ".tsf-home.tsf-archive svg{display:block;width:34px;height:22px}"
    ".tsf-home.tsf-archive:hover,.tsf-home.tsf-archive:focus-visible{color:#f00}"
    "header.site .wpgroup,.wpstrip .wpgroup{height:34px;padding:0!important}"
    "@media (min-width:64rem){body:not(.home) header.site .wpgroup{width:313px}}"
    "body.tsf-open{overflow:hidden}"
    ".tsf-footer{margin-top:0}"
)

HOME_LINK = ('<a class="tsf-home tsf-archive" href="https://techspressionism.com/" aria-label="Techspressionism.com home">'
             '<svg viewBox="0 0 34 22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="square" '
             'stroke-linejoin="miter" aria-hidden="true"><path d="M1 11 17 1.5 33 11"/><path d="M3 9.5V21M31 9.5V21"/></svg></a>')

# The site-wide GTranslate floating language switcher, with the settings techspressionism.com uses (widget
# 56693233, read from the live page 10 December 2026). Same googtrans cookie, so a language picked on either
# side carries over. dwf.js is the plugin's own file on the same domain.
HEADER_UI = ('<script defer src="https://techspressionism.com/?rest_route=/ts/v1/header-ui.js" data-pagefind-ignore></script>')   # sitewide header (Colin 2026-12-14): EN|FR switcher, search panel (Moment search default on /archive/), Kanit wordmark; served by WP, hides .tsf-home and the GTranslate float itself
GTRANSLATE = """<div class="gtranslate_wrapper" id="gt-wrapper-56693233" data-pagefind-ignore></div>
<script>window.gtranslateSettings=window.gtranslateSettings||{};window.gtranslateSettings[56693233]={"default_language":"en","languages":["ar","zh-CN","nl","en","fr","de","el","iw","hi","id","it","ja","ko","fa","pl","pt","ru","es","sv","th","tr","uk","vi"],"url_structure":"none","flag_style":"3d","flag_size":24,"wrapper_selector":"#gt-wrapper-56693233","alt_flags":[],"switcher_open_direction":"top","switcher_horizontal_position":"right","switcher_vertical_position":"bottom","switcher_text_color":"#666","switcher_arrow_color":"#666","switcher_border_color":"#ccc","switcher_background_color":"#fff","switcher_background_shadow_color":"#efefef","switcher_background_hover_color":"#fff","dropdown_text_color":"#000","dropdown_hover_color":"#fff","dropdown_background_color":"#eee","flags_location":"/wp-content/plugins/gtranslate/flags/"};</script>
<script src="/wp-content/plugins/gtranslate/js/dwf.js" data-no-optimize="1" data-no-minify="1" data-gt-orig-url="/archive/" data-gt-orig-domain="techspressionism.com" data-gt-widget-id="56693233" defer></script>"""

LIVE_JS = """<script data-pagefind-ignore>
(function(){
  var ov=document.getElementById('tsf-overlay'); if(!ov) return;
  // Focus moves to the close button only for keyboard users, so a tap does not draw a red focus box around the X.
  function open(kb){ov.hidden=false;document.body.classList.add('tsf-open');document.querySelectorAll('.tsf-toggle').forEach(function(b){b.setAttribute('aria-expanded','true')});var c=ov.querySelector('.tsf-close');if(c&&kb)c.focus();}
  function close(){ov.hidden=true;document.body.classList.remove('tsf-open');document.querySelectorAll('.tsf-toggle').forEach(function(b){b.setAttribute('aria-expanded','false')});}
  document.addEventListener('click',function(e){
    if(e.target.closest('.tsf-toggle')){e.preventDefault();open(e.detail===0);}
    else if(e.target.closest('.tsf-close')){e.preventDefault();close();}
  });
  document.addEventListener('keydown',function(e){if(e.key==='Escape'&&!ov.hidden)close();});
  // Live sync (Colin, 10 December 2026: "any time there is a menu change, it should be reflected on archive
  // pages", "this needs to happen automatically"): on every page view, load the current WordPress frame and
  // swap in its menu overlay, footer and CSS wherever they differ from what this page was built with. No
  // version check, so a CSS-only change on the WordPress side shows up too. No archive push needed.
  if(!window.fetch) return;
  fetch('/wp-json/ts/v1/frame',{credentials:'omit',cache:'no-cache'}).then(function(r){return r.ok?r.json():null}).then(function(f){
    if(!f||!f.menu_html) return;
    var t=document.createElement('template');
    t.innerHTML=f.menu_html; var nov=t.content.querySelector('.tsf-overlay');
    if(nov&&nov.innerHTML!==ov.innerHTML){var open_=!ov.hidden;ov.innerHTML=nov.innerHTML;ov.hidden=!open_;}
    if(f.footer_html){t.innerHTML=f.footer_html; var nf=t.content.querySelector('.tsf-footer'); var of=document.querySelector('.tsf-footer');
      if(nf&&of&&nf.innerHTML!==of.innerHTML){nf.setAttribute('data-pagefind-ignore','');of.replaceWith(nf);}}
    var st=document.getElementById('tsf-css'); var css=(f.css||'')+""" + json.dumps(ARCHIVE_CSS) + """;
    if(st&&st.textContent!==css) st.textContent=css;
    if(f.version) document.documentElement.setAttribute('data-tsf-version',f.version);
  }).catch(function(){});
})();
</script>"""


# Same conversion-click events as the main site (WordPress child theme block "TS conversion events"), for the
# subscribe/follow links in the shared footer. The archive already loads the site's Google tag.
CONVERSION_JS = """<script data-pagefind-ignore id="ts-conversion-events">
(function(){
  // Conversion clicks -> GA4 events (Colin 9 Dec 2026: YouTube subscribes, Instagram follows, Salon and
  // Co-Working registrations are conversions). Sends only on techspressionism.com, so staging never
  // writes into the live analytics property; elsewhere it logs to the console for testing.
  function kind(a){
    var h=(a.getAttribute('href')||'').toLowerCase(), t=(a.textContent||'').toLowerCase(), p=location.pathname;
    if(a.classList.contains('ts-yt-sub')||h.indexOf('sub_confirmation')>-1) return 'youtube_subscribe';
    if(/instagram\\.com\\/techspressionism\\/?$/.test(h)) return 'instagram_follow';
    if(a.classList.contains('ts-register-btn')||(/^\\/salon\\//.test(p)&&(/\\/zoom\\/?$/.test(h)||h.indexOf('zoom.us')>-1))) return 'salon_register';
    if(/^\\/work\\//.test(p)&&(h.indexOf('zoom.us')>-1||/register/.test(t))) return 'coworking_register';
    return null;
  }
  document.addEventListener('click',function(e){
    var a=e.target.closest&&e.target.closest('a[href]'); if(!a) return;
    var k=kind(a); if(!k) return;
    var d={link_url:a.href,link_text:(a.textContent||'').trim().slice(0,80),transport_type:'beacon'};
    if(/(^|\\.)techspressionism\\.com$/.test(location.hostname)&&typeof window.gtag==='function') window.gtag('event',k,d);
    else if(window.console) console.log('[ts-conversion]',k,d.link_text);
  },true);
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
        if '<header class="site">' in html:
            html = html.replace('<header class="site">', '<header class="site">' + HOME_LINK + toggle.replace('class="tsf-toggle"', 'class="tsf-toggle tsf-archive"'), 1)
        else:
            html = re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + toggle.replace('class="tsf-toggle"', 'class="tsf-toggle tsf-fixed"'), html, count=1)
        html = html.replace("</head>", css + "\n</head>", 1)
        html = re.sub(r"<html\b", f'<html data-tsf-version="{version}"', html, count=1)
        idx = html.rfind("</body>")
        html = html[:idx] + overlay + "\n" + footer + "\n" + LIVE_JS + "\n" + CONVERSION_JS + "\n" + GTRANSLATE + "\n" + HEADER_UI + "\n" + html[idx:]
        page.write_text(html, encoding="utf-8")
        n += 1
    return n
