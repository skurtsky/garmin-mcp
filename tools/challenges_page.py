# tools/challenges_page.py
"""Challenges on Today (max 3 cards) and the See All page (/challenges).

Data is the existing ``get_adhoc_challenges`` tool (active badge + in-progress
virtual challenges). Pinned challenges live in the app_settings store under
``pinned_challenges`` as a JSON list of challenge keys (see ``challenge_key``).
The small ``get_pinned`` / ``set_pinned`` pair is deliberately generic so a
future widget picker (#176) can reuse the same store.

Today shows the pinned challenges (at most MAX_TODAY); with nothing pinned it
falls back to the soonest-ending active challenges. The See All page lists all
of them, pinned first, each with a pin / unpin button (a plain form POST to
/challenges/pin, so it works without JavaScript).
"""
import logging
import math
import re
from datetime import date
from urllib.parse import urlencode

from tools.dashboard import _STYLE, _e, _local_now, _pwa_asset_url
from tools.navbar import ICON_LINKS, THEME_BOOT, render_nav_html

logger = logging.getLogger(__name__)

PATH = "/challenges"
PIN_PATH = "/challenges/pin"
SETTING_KEY = "pinned_challenges"
MAX_TODAY = 3


# ── pin store ────────────────────────────────────────────────────────────────

def get_pinned() -> list[str]:
    """The pinned challenge keys, in pin order ([] when unset or no database)."""
    import db
    try:
        value = db.get_setting(SETTING_KEY)
    except Exception:  # noqa: BLE001 — no database: nothing is pinned
        logger.exception("Reading pinned challenges failed")
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def set_pinned(key: str, pinned: bool) -> list[str]:
    """Pin or unpin one challenge and persist the list; returns the new list."""
    import db
    keys = [k for k in get_pinned() if k != key]
    if pinned:
        keys.append(key)
    db.set_setting(SETTING_KEY, keys or None)
    return keys


def challenge_key(c: dict) -> str:
    """Stable identity: '<kind>:<id>' — badge and virtual challenges come from
    different endpoints, so a bare id could collide. Falls back to uuid, then
    the badge key / name when the payload has no id."""
    ident = c.get("id") or c.get("uuid") or c.get("key") or c.get("name") or ""
    return f"{c.get('kind') or 'challenge'}:{ident}"


# ── selection ────────────────────────────────────────────────────────────────

def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _end_sort(c: dict):
    end = _day(c.get("end_date"))
    return (end is None, end or date.max)


def active_challenges(challenges: list[dict], today: date) -> list[dict]:
    """Drop challenges that already ended; soonest-ending first."""
    live = [c for c in challenges or [] if not ((e := _day(c.get("end_date"))) and e < today)]
    return sorted(live, key=_end_sort)


def select_for_today(challenges: list[dict], pinned: list[str], today: date) -> list[dict]:
    """Up to MAX_TODAY pinned active challenges; soonest-ending active ones
    when nothing (still active) is pinned."""
    live = active_challenges(challenges, today)
    chosen = [c for c in live if challenge_key(c) in set(pinned)]
    return (chosen or live)[:MAX_TODAY]


def order_for_page(challenges: list[dict], pinned: list[str], today: date) -> list[dict]:
    """Every active challenge, pinned ones first (each group soonest-ending first)."""
    pins = set(pinned)
    live = active_challenges(challenges, today)
    return [c for c in live if challenge_key(c) in pins] + [c for c in live if challenge_key(c) not in pins]


def load_challenges() -> list[dict]:
    from tools.challenges import get_adhoc_challenges
    return get_adhoc_challenges()


# ── status text ──────────────────────────────────────────────────────────────

def _mon_day(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def _start_line(start: date, today: date) -> str:
    gap = (start - today).days
    if gap == 1:
        return "Starts Tomorrow"
    if gap < 7:
        return f"Starts {start.strftime('%A')}"
    return f"Starts {_mon_day(start)}"


def _end_line(end: date | None, today: date) -> str:
    if end is None:
        return "In progress"
    left = (end - today).days
    if left <= 0:
        return "Ends today"
    if left == 1:
        return "1 day left"
    return f"{left} days left"


# ── classification: icon, category and progress unit from the key ────────────
# The payload has no unit or category field, but the challenge `key` carries
# the semantics (verified against the live payload, Dec 3 2026). One mapping
# drives the fallback icon, the /challenges filter category and how the
# progress numbers are formatted (Garmin Connect's own formats).

_TIME_KEY = re.compile(r"hours?|\dhr(_|\d|$)")


def _classify(c: dict) -> dict:
    """{'icon': name, 'cats': [filter categories], 'unit': progress unit kind,
    'tag': 'Climb' | 'Hike' | None} for one challenge."""
    key = str(c.get("key") or c.get("name") or "").lower()
    if key.startswith("virtual_climb"):
        return {"icon": "mountain", "cats": ["Expeditions"], "unit": "elevation_m", "tag": "Climb"}
    if key.startswith("virtual_hike"):
        return {"icon": "mountain", "cats": ["Expeditions", "Hiking"], "unit": "distance_km", "tag": "Hike"}
    if key.startswith("virtual_"):
        return {"icon": "mountain", "cats": ["Expeditions"], "unit": "distance_km", "tag": None}
    timed = bool(_TIME_KEY.search(key))
    if "swim" in key:
        return {"icon": "waves", "cats": ["Swimming"], "unit": "swim_m", "tag": None}
    if "step" in key:
        return {"icon": "footprints", "cats": ["Steps"], "unit": "steps", "tag": None}
    if "yoga" in key:
        return {"icon": "person", "cats": ["Yoga"], "unit": "time" if timed else "count", "tag": None}
    if "strength" in key:
        return {"icon": "dumbbell", "cats": ["Strength"], "unit": "time" if timed else "count", "tag": None}
    if "cycle" in key or "cycling" in key or "trainingpeaks" in key:
        return {"icon": "bike", "cats": ["Cycling"], "unit": "time" if timed else "distance_km", "tag": None}
    if "run" in key:
        return {"icon": "shoe", "cats": ["Running"], "unit": "distance_km", "tag": None}
    if "walk" in key:
        return {"icon": "footprints", "cats": ["Walking"], "unit": "time" if timed else "distance_km", "tag": None}
    return {"icon": "star", "cats": ["Social/Other"],
            "unit": "count_likes" if "like" in key else "count", "tag": None}


def challenge_icon(c: dict) -> str:
    return _classify(c)["icon"]


def challenge_categories(c: dict) -> list[str]:
    return _classify(c)["cats"]


_CHIP_ORDER = ["Expeditions", "Steps", "Running", "Cycling", "Strength",
               "Swimming", "Walking", "Hiking", "Yoga", "Social/Other"]


def _trunc1(v: float) -> str:
    """One decimal, truncated (Garmin shows 227.3 for 227.382), thousands
    separators; a bare '0' for zero, as Garmin does."""
    if not v:
        return "0"
    return f"{math.floor(abs(v) * 10) / 10 * (1 if v >= 0 else -1):,.1f}"


def _fmt_duration(seconds) -> str:
    """Garmin's compact duration: '23m' under an hour, '1h 34m' at/over one,
    whole hours as '15h'. Minutes are floored, as Garmin floors them."""
    mins = int(float(seconds) // 60)
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h" if rem == 0 else f"{hours}h {rem}m"


def _progress_text(c: dict, cur, tgt) -> str:
    """'x of y unit • N%' in Garmin Connect's formats. Distance values are
    metres, time values are seconds; the percent is always appended (floored,
    like Garmin's) when there is a progress bar."""
    unit = _classify(c)["unit"]
    if unit == "steps":
        body = f"{float(cur):,.0f} of {float(tgt):,.0f} steps"
    elif unit == "swim_m":
        body = f"{float(cur):,.0f} of {float(tgt):,.0f} m"
    elif unit == "elevation_m":
        body = f"{_trunc1(float(cur))} of {_trunc1(float(tgt))} m"
    elif unit == "distance_km":
        body = f"{_trunc1(float(cur) / 1000)} of {_trunc1(float(tgt) / 1000)} km"
    elif unit == "time":
        body = f"{_fmt_duration(cur)} of {_fmt_duration(tgt)}"
    elif unit == "count_likes":
        body = f"{float(cur):,.0f} of {float(tgt):,.0f} likes"
    else:
        body = f"{float(cur):,.0f} of {float(tgt):,.0f} activities"
    return f"{body} • {int(float(cur) / float(tgt) * 100)}%"


def status_info(c: dict, today: date) -> dict:
    """{'line': status text, 'started': bool, 'pct': 0-100 | None, 'progress': 'x of y unit • N%' | None}"""
    start, end = _day(c.get("start_date")), _day(c.get("end_date"))
    if start and start > today:
        return {"line": _start_line(start, today), "started": False, "pct": None, "progress": None}
    cur, tgt = c.get("current_value"), c.get("target_value")
    pct = c.get("progress_pct")
    if pct is None and tgt and cur is not None:
        pct = cur / tgt * 100
    progress = None
    if cur is not None and tgt:
        progress = _progress_text(c, cur, tgt)
    return {"line": _end_line(end, today), "started": True,
            "pct": None if pct is None else max(0.0, min(100.0, float(pct))), "progress": progress}


# ── rendering ────────────────────────────────────────────────────────────────

_BADGE_SVG = (
    '<svg viewBox="0 0 48 48" width="44" height="44" aria-hidden="true">'
    '<circle cx="24" cy="24" r="22" fill="color-mix(in srgb, var(--color-accent) 18%, transparent)" '
    'stroke="var(--color-accent)" stroke-width="2"/>'
    '<path d="M24 12l3.7 7.6 8.3 1.2-6 5.9 1.4 8.3L24 31l-7.4 3.9 1.4-8.3-6-5.9 8.3-1.2z" '
    'fill="var(--color-accent)"/></svg>'
)

# Per-type fallback glyphs (used when Garmin's badge art is missing or fails
# to load), drawn in the same disc as the star so the cards stay uniform.
_GLYPHS = {
    "shoe": '<path d="M7 31c4-1 7-3 9-6l3-4c3 3 6 5 10 6l9 2c2 .4 3 1.4 3 3v3H7z M7 39h34" fill="none" stroke-width="2.4"/>',
    "bike": '<circle cx="14" cy="33" r="6"/><circle cx="35" cy="33" r="6"/>'
            '<path d="M14 33L22 19h6l7 14M22 19l4 14H14M28 19l3-5h4" fill="none" stroke-width="2.4"/>',
    "waves": '<path d="M6 21q6-6 12 0t12 0 12 0M6 31q6-6 12 0t12 0 12 0" fill="none" stroke-width="2.4"/>',
    "footprints": '<ellipse cx="18" cy="17" rx="4.4" ry="6.5" transform="rotate(-12 18 17)"/>'
                  '<ellipse cx="31" cy="32" rx="4.4" ry="6.5" transform="rotate(-12 31 32)"/>'
                  '<circle cx="12" cy="9" r="1.8"/><circle cx="18" cy="7" r="1.8"/><circle cx="24" cy="8" r="1.8"/>'
                  '<circle cx="25" cy="24" r="1.8"/><circle cx="31" cy="22" r="1.8"/><circle cx="37" cy="23" r="1.8"/>',
    "dumbbell": '<path d="M9 18v12M15 13v22M33 13v22M39 18v12M15 24h18" fill="none" stroke-width="2.6"/>',
    "person": '<circle cx="24" cy="14" r="4.4"/><path d="M8 37q16-11 32 0M14 30q10 5 20 0" fill="none" stroke-width="2.4"/>',
    "mountain": '<path d="M5 39L19 15l8 11 4-6 12 19z" fill="none" stroke-width="2.4"/>'
                '<path d="M15 22l4-3 3 3" fill="none" stroke-width="2"/>',
}


def _icon_svg(name: str) -> str:
    if name == "star" or name not in _GLYPHS:
        return _BADGE_SVG
    return ('<svg viewBox="0 0 48 48" width="44" height="44" aria-hidden="true">'
            '<circle cx="24" cy="24" r="22" fill="color-mix(in srgb, var(--color-accent) 18%, transparent)" '
            'stroke="var(--color-accent)" stroke-width="2"/>'
            f'<g stroke="var(--color-accent)" fill="var(--color-accent)">{_GLYPHS[name]}</g></svg>')


_BADGE_URL = "https://connect.garmin.com/images/badges/xxhdpi/badge_{uuid}_lrg.png"


def _badge_art(c: dict) -> str:
    """The card's badge slot: Garmin's real badge art (the challenge uuid IS
    the badge image hash) over the per-type icon, which shows when there is
    no uuid or the image fails to load."""
    icon = _icon_svg(challenge_icon(c))
    uuid = str(c.get("uuid") or "").strip()
    if not uuid:
        return f'<div class="ch-badge">{icon}</div>'
    img = (f'<img class="ch-badge-img" src="{_e(_BADGE_URL.format(uuid=uuid))}" alt="" '
           'width="40" height="47" loading="lazy" onerror="this.remove()">')
    return f'<div class="ch-badge">{icon}{img}</div>'

_PIN_SVG = ('<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" '
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<path d="M12 17v5M8 3h8l-1 6 3 4H6l3-4z"/></svg>')


def _card(c: dict, today: date, pin_form: str = "") -> str:
    info = status_info(c, today)
    bar = ""
    if info["started"] and (info["pct"] is not None or info["progress"]):
        pct = info["pct"] or 0
        bar = (f'<div class="ch-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" '
               f'aria-valuenow="{pct:.0f}"><i style="width:{pct:.1f}%"></i></div>')
        if info["progress"]:
            bar += f'<div class="ch-prog">{_e(info["progress"])}</div>'
    cls = _classify(c)
    tag = f' <span class="ch-tag">{_e(cls["tag"])}</span>' if cls["tag"] else ""
    cats = " ".join(cls["cats"])
    return (f'<div class="ch-card" data-cat="{_e(cats)}">{_badge_art(c)}'
            f'<div class="ch-main"><div class="ch-name">{_e(c.get("name") or "Challenge")}{tag}</div>'
            f'<div class="ch-status">{_e(info["line"])}</div>{bar}</div>{pin_form}</div>')


def _page_url(token: str | None, path: str = PATH) -> str:
    return _pwa_asset_url(path, token)


def render_today_section(challenges: list[dict] | None, pinned: list[str], token: str | None = None,
                         today: date | None = None) -> str:
    """The Today page's Challenges section; '' when there is nothing to show."""
    today = today or _local_now().date()
    chosen = select_for_today(challenges or [], pinned, today)
    if not chosen:
        return ""
    return (f'<section class="ch-sec"><style>{CHALLENGES_CSS}</style>'
            '<div class="ch-head"><div class="section-title" style="margin:0">Challenges</div>'
            f'<a class="ch-all" href="{_e(_page_url(token))}">See All</a></div>'
            + "".join(_card(c, today) for c in chosen) + "</section>")


def _pin_form(c: dict, pinned: bool, token: str | None) -> str:
    label = "Unpin challenge" if pinned else "Pin challenge"
    return (f'<form method="post" action="{_e(_page_url(token, PIN_PATH))}" class="ch-pinform">'
            f'<input type="hidden" name="key" value="{_e(challenge_key(c))}">'
            f'<input type="hidden" name="pinned" value="{"0" if pinned else "1"}">'
            f'<button type="submit" class="ch-pin" aria-pressed="{"true" if pinned else "false"}" '
            f'aria-label="{label}" title="{label}">{_PIN_SVG}</button></form>')


def _filter_chips(challenges: list[dict]) -> str:
    """Category filter chips for the See All page (progressive enhancement:
    without JS everything stays visible). Only categories actually present
    get a chip; 'All' is the default."""
    present = set()
    for c in challenges:
        present.update(challenge_categories(c))
    chips = ['<button type="button" class="ch-chip on" data-filter="All">All</button>']
    for cat in _CHIP_ORDER:
        if cat in present:
            chips.append(f'<button type="button" class="ch-chip" data-filter="{_e(cat)}">{_e(cat)}</button>')
    if len(chips) == 1:
        return ""
    return ('<div class="ch-chips" role="group" aria-label="Filter challenges by category">'
            + "".join(chips) + "</div>"
            "<script>document.querySelectorAll('.ch-chip').forEach(function(b){"
            "b.addEventListener('click',function(){"
            "document.querySelectorAll('.ch-chip').forEach(function(x){x.classList.toggle('on',x===b)});"
            "var f=b.getAttribute('data-filter');"
            "document.querySelectorAll('.ch-card').forEach(function(card){"
            "card.style.display=(f==='All'||(card.getAttribute('data-cat')||'').split(' ').indexOf(f)>=0)?'':'none';"
            "});});});</script>")


def render_challenges_body(challenges: list[dict], pinned: list[str], token: str | None = None,
                           today: date | None = None) -> str:
    today = today or _local_now().date()
    pins = set(pinned)
    ordered = order_for_page(challenges, pinned, today)
    chips = _filter_chips(ordered)
    cards = "".join(_card(c, today, _pin_form(c, challenge_key(c) in pins, token)) for c in ordered)
    if not cards:
        cards = '<div class="muted">No active challenges.</div>'
    back = _e(_pwa_asset_url("/dashboard", token))
    return (render_nav_html("today", token, title="Ridgeline")
            + f'<main class="ch-page"><a class="ch-back" href="{back}">&lsaquo; Today</a>'
            '<h1 class="ch-h1">Challenges</h1>'
            '<div class="muted" style="font-size:13px">Pinned challenges show on Today (up to 3).</div>'
            f'{chips}{cards}</main></body></html>')


def _head(token: str | None) -> str:
    return (
        "<!doctype html>"
        '<html lang="en"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        '<meta name="mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        f'<link rel="manifest" href="{_e(_pwa_asset_url("/manifest.webmanifest", token))}">'
        f"{THEME_BOOT}{ICON_LINKS}"
        "<title>Challenges · Ridgeline</title>"
        f"<style>{_STYLE}{CHALLENGES_CSS}</style>"
        "</head><body>"
    )


def render_challenges_page(token: str | None = None) -> str:
    """The whole page for /challenges; a failure is shown in the page."""
    try:
        return _head(token) + render_challenges_body(load_challenges(), get_pinned(), token)
    except Exception as e:  # noqa: BLE001 — shown in the page, never raised
        logger.exception("Challenges render failed")
        return (_head(token) + render_nav_html("today", token, title="Ridgeline")
                + f'<main class="ch-page"><div class="err">Challenges error: {_e(e)}</div></main></body></html>')


def handle_pin(body: str) -> bool:
    """Apply a pin form POST (key=…&pinned=1|0); False for a bad request."""
    from urllib.parse import parse_qs
    form = parse_qs(body)
    key = (form.get("key") or [""])[0].strip()
    if not key:
        return False
    set_pinned(key, (form.get("pinned") or ["1"])[0] == "1")
    return True


def pin_redirect_url(token: str | None) -> str:
    return PATH + (f"?{urlencode({'token': token})}" if token else "")


CHALLENGES_CSS = """
.ch-sec { display:flex; flex-direction:column; gap:10px; }
.ch-head { display:flex; justify-content:space-between; align-items:center; }
.ch-all { color:var(--color-accent-400); font-size:14px; text-decoration:none; min-height:44px; display:inline-flex; align-items:center; }
.ch-card { background:var(--color-surface); border-radius:14px; padding:14px 16px; box-shadow:var(--shadow-sm);
  display:flex; align-items:center; gap:14px; }
.ch-badge { flex:none; display:grid; place-items:center; position:relative; width:44px; height:48px; }
.ch-badge-img { position:absolute; inset:0; margin:auto; max-width:44px; max-height:48px; }
.ch-tag { font-size:10px; font-weight:600; letter-spacing:.04em; text-transform:uppercase; color:var(--color-accent-400);
  border:1px solid var(--color-accent-700); border-radius:99px; padding:1px 7px; vertical-align:2px; }
.ch-chips { display:flex; gap:8px; flex-wrap:wrap; }
.ch-chip { border:1px solid var(--color-neutral-700); background:var(--color-surface); color:var(--color-neutral-300);
  border-radius:99px; padding:8px 14px; font-size:13px; cursor:pointer; min-height:36px; }
.ch-chip.on { background:var(--color-accent); border-color:var(--color-accent); color:#fff; }
.ch-main { flex:1; min-width:0; display:flex; flex-direction:column; gap:6px; }
.ch-name { font-size:15px; font-weight:600; }
.ch-status { font-size:12px; color:var(--color-neutral-500); }
.ch-bar { height:6px; border-radius:99px; background:var(--color-neutral-800); overflow:hidden; }
.ch-bar i { display:block; height:100%; background:var(--color-accent); border-radius:99px; }
.ch-prog { font-size:12px; color:var(--color-neutral-300); }
.ch-pinform { margin:0; }
.ch-pin { width:44px; height:44px; border:0; border-radius:10px; background:transparent; color:var(--color-neutral-500); cursor:pointer; display:grid; place-items:center; }
.ch-pin[aria-pressed=true] { color:var(--color-accent); }
.ch-page { max-width:560px; margin:0 auto; padding:calc(8px + env(safe-area-inset-top, 0px)) 16px 40px; display:flex; flex-direction:column; gap:12px; }
.ch-back { align-self:flex-start; min-height:44px; display:inline-flex; align-items:center; color:var(--color-accent-400); text-decoration:none; font-size:15px; }
.ch-h1 { font-size:30px; font-weight:600; letter-spacing:-.01em; margin:0; }
.td-challenges { display:none; }
@media (min-width: 900px) { .td-challenges { display:block; margin-top:16px; } }
"""
