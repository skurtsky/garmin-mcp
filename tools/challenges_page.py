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


def _unit(c: dict) -> str:
    """The payload carries no unit field; steps is the one we can tell."""
    return "steps" if "step" in f"{c.get('name') or ''} {c.get('key') or ''}".lower() else ""


def _num(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return f"{int(f):,}" if f == int(f) else f"{f:,.1f}"


def status_info(c: dict, today: date) -> dict:
    """{'line': status text, 'started': bool, 'pct': 0-100 | None, 'progress': 'x of y unit' | None}"""
    start, end = _day(c.get("start_date")), _day(c.get("end_date"))
    if start and start > today:
        return {"line": _start_line(start, today), "started": False, "pct": None, "progress": None}
    cur, tgt = c.get("current_value"), c.get("target_value")
    pct = c.get("progress_pct")
    if pct is None and tgt and cur is not None:
        pct = cur / tgt * 100
    progress = None
    if cur is not None and tgt:
        unit = _unit(c)
        progress = f"{_num(cur)} of {_num(tgt)}" + (f" {unit}" if unit else "")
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
    return (f'<div class="ch-card"><div class="ch-badge">{_BADGE_SVG}</div>'
            f'<div class="ch-main"><div class="ch-name">{_e(c.get("name") or "Challenge")}</div>'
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


def render_challenges_body(challenges: list[dict], pinned: list[str], token: str | None = None,
                           today: date | None = None) -> str:
    today = today or _local_now().date()
    pins = set(pinned)
    ordered = order_for_page(challenges, pinned, today)
    cards = "".join(_card(c, today, _pin_form(c, challenge_key(c) in pins, token)) for c in ordered)
    if not cards:
        cards = '<div class="muted">No active challenges.</div>'
    back = _e(_pwa_asset_url("/dashboard", token))
    return (render_nav_html("today", token, title="Ridgeline")
            + f'<main class="ch-page"><a class="ch-back" href="{back}">&lsaquo; Today</a>'
            '<h1 class="ch-h1">Challenges</h1>'
            '<div class="muted" style="font-size:13px">Pinned challenges show on Today (up to 3).</div>'
            f'{cards}</main></body></html>')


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
.ch-badge { flex:none; display:grid; place-items:center; }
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
