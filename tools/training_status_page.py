# tools/training_status_page.py
"""Training Status page (/training-status) — opened from the Today tab's In
Focus Training status card (Kurt's "Training Status Detail" design, issue 197).

Sections, top to bottom: the header (sport, status badge, "About training
statuses", a one-line summary), the acute:chronic load gauge, 28 days of acute
load, load focus (anaerobic / high aerobic / low aerobic against their
optimal ranges), what's driving training readiness, HRV (7-day trend and 28
days against the baseline) and VO2max.

Built like tools/recovery.py: the numbers are the synced daily_metrics
payloads (PostgreSQL) the Today tab already reads — training_status_data,
training_data (readiness contributors, acute load) and readiness_data (HRV) —
so there are no new Garmin calls on the happy path. A day the sync hasn't
stored yet (or a deployment without PostgreSQL) falls back to the live Garmin
tools for that one day, cached in the dashboard's section cache.

Gaps are shown, not hidden: payloads synced before the load-focus fields were
added to get_training_status carry no load-focus targets or chronic-load
range; the page says so and derives the optimal band from the 28-day average
(0.8-1.3 x chronic) instead.

?date=YYYY-MM-DD picks the day (default today; up to a year back). The charts
read out a day on hover / tap via a small inline script (_JS).
"""
import json
import logging
from datetime import date, timedelta

from tools.dashboard import (_STYLE, _e, _fetch_parallel, _get_cached, _humanize, _label, _local_now,
                             _pwa_asset_url, _readiness_color, _safe, _set_cached,
                             _training_status_info, _training_status_icon, _stroke_icon)
from tools.navbar import ICON_LINKS, THEME_BOOT, render_nav_html
from tools.recovery import RECOVERY_CSS, _FACTOR_COLORS, _I_DOWN, _I_LEFT, _I_RIGHT, _icon

logger = logging.getLogger(__name__)

PATH = "/training-status"
HISTORY_DAYS = 365
CHART_DAYS = 28
_LIVE_TTL = 300

_GREEN, _AMBER, _RED, _BLUE = "#4fae72", "#d9a441", "#cf5a4e", "#6f9ce8"
GAUGE_MAX = 2.0
OPTIMAL_ACWR = (0.8, 1.3)

_STATUS_COPY = {
    "PEAKING": "You're race-ready: load is balanced and your fitness is at its peak.",
    "PRODUCTIVE": "Your training is improving your fitness. Keep the load steady and recover well.",
    "MAINTAINING": "Your current load is keeping your fitness where it is. Add a little to improve.",
    "RECOVERY": "Your load is light enough for your body to recover and adapt.",
    "STRAINED": "Your load is high for your recovery. Take it easier to avoid overreaching.",
    "UNPRODUCTIVE": "You're training hard, but fitness isn't improving. Prioritise recovery.",
    "OVERREACHING": "Your load is too high for too long. Rest to avoid injury and burnout.",
    "DETRAINING": "Your load has been low for a while and fitness is slipping.",
    "PAUSED": "Garmin has paused training status, usually after a break in wearing the watch.",
    "NO_STATUS": "Garmin hasn't produced a training status yet.",
}

_STATUS_GLOSSARY = [
    ("Peaking", "Load is balanced and fitness is at its best: ideal for racing."),
    ("Productive", "Load is improving your fitness."),
    ("Maintaining", "Load is enough to hold your fitness."),
    ("Recovery", "Light load lets your body recover."),
    ("Unproductive", "High load, but fitness isn't improving."),
    ("Strained", "High load without enough recovery."),
    ("Overreaching", "Load is too high for too long."),
    ("Detraining", "Load is too low to hold fitness."),
]

# Garmin's trainingBalanceFeedbackPhrase → coaching line.
_FOCUS_COPY = {
    "BALANCED": "Your load is balanced across the three categories. Keep mixing intensities.",
    "ANAEROBIC_SHORTAGE": "Add short, hard intervals to build speed and power.",
    "AEROBIC_HIGH_SHORTAGE": "Add tempo and threshold work to raise your aerobic ceiling.",
    "AEROBIC_LOW_SHORTAGE": "Add easy, longer sessions to build your aerobic base.",
    "AEROBIC_HIGH_SHORTAGE_NO_ANAEROBIC": "Add tempo and threshold work to raise your aerobic ceiling.",
    "AEROBIC_LOW_SHORTAGE_NO_ANAEROBIC": "Add easy, longer sessions to build your aerobic base.",
    "ANAEROBIC_OVERLOAD": "Short, hard work dominates. Ease off and add aerobic volume.",
    "AEROBIC_HIGH_OVERLOAD": "Hard aerobic work dominates. Add easy sessions around it.",
    "AEROBIC_LOW_OVERLOAD": "Easy volume dominates. Add some quality to the mix.",
}

_FOCUS_HEAD = {"AEROBIC_HIGH": "High aerobic", "AEROBIC_LOW": "Low aerobic", "ANAEROBIC": "Anaerobic"}

_FOCUS_BARS = [("anaerobic", "Anaerobic", "#cf5a4e"), ("aerobic_high", "High aerobic", "#d9a441"),
               ("aerobic_low", "Low aerobic", "#6f9ce8")]

# (label, key in training_data.readiness, note)
_CONTRIBUTORS = [
    ("HRV", "hrv_factor", "7-day average against your baseline"),
    ("Load ratio", "acwr_factor", "Acute against chronic training load"),
    ("Stress history", "stress_history_factor", "Recent stress"),
    ("Recovery time", "recovery_time_factor", "Time until fully recovered"),
    ("Sleep history", "sleep_history_factor", "Recent nights"),
    ("Last night's sleep", "sleep_score_factor", "Last night"),
]


# ── DATA ────────────────────────────────────────────────────────────────────

def _parse_day(value, today: date) -> date:
    """?date= as a date, clamped to the last year; anything else is today."""
    try:
        day = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return today
    return min(today, max(today - timedelta(days=HISTORY_DAYS), day))


def _live_day(iso: str) -> dict:
    """One day's payloads from the live Garmin tools (no stored row)."""
    key = f"training_status_page:{iso}"
    cached, _err, fresh = _get_cached(key, _LIVE_TTL)
    if cached is not None and fresh:
        return cached
    from tools.health import get_daily_readiness, get_training_readiness, get_training_status
    results = _fetch_parallel({
        "ts": (get_training_status, (iso,), {}),
        "readiness": (get_daily_readiness, (iso,), {}),
        "training": (get_training_readiness, (iso,), {}),
    })
    out = {k: v or {} for k, (v, _) in results.items()}
    _set_cached(key, out)
    return out


def build_training_status_data(day_param: str | None = None) -> dict:
    """Everything the page shows for one day (see the module docstring)."""
    import db
    today = _local_now().date()
    day = _parse_day(day_param, today)
    start = day - timedelta(days=CHART_DAYS - 1)
    days: dict[str, dict] = {}
    athlete: dict = {}
    if db.is_configured():
        rows, err = _safe(db.get_training_status_days, start.isoformat(), day.isoformat())
        for r in rows or []:
            days[str(r["metric_date"])] = {
                "ts": r.get("training_status_data") or {}, "readiness": r.get("readiness_data") or {},
                "training": r.get("training_data") or {},
            }
        if err:
            logger.warning("Training status: stored days unavailable: %s", err)
        athlete = _safe(db.get_athlete_profile_from_db)[0] or {}
    # A stored payload without 'load_focus' came from a get_training_status
    # that predates the page's detail fields (#204: the sync job was still on
    # the old image), so treat it as a miss and fetch the day live. A live
    # failure leaves the stored payload in place.
    stored_ts = (days.get(day.isoformat()) or {}).get("ts")
    if not stored_ts or "load_focus" not in stored_ts:
        live = _live_day(day.isoformat())
        days[day.isoformat()] = {**days.get(day.isoformat(), {}), **{k: v for k, v in live.items() if v}}
    return {"date": day.isoformat(), "today": today.isoformat(), "days": days, "athlete": athlete}


# ── FORMATTING ──────────────────────────────────────────────────────────────

def _f(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _num(value, digits: int = 0) -> str:
    v = _f(value)
    if v is None:
        return "&mdash;"
    return f"{v:.{digits}f}" if digits else str(round(v))


def _day_short(d: date) -> str:
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def _series(data: dict, getter) -> list[tuple[date, float | None]]:
    """The 28 days ending on the viewed day, oldest first, as (date, value)."""
    end = date.fromisoformat(data["date"])
    out = []
    for i in range(CHART_DAYS - 1, -1, -1):
        d = end - timedelta(days=i)
        out.append((d, _f(getter((data.get("days") or {}).get(d.isoformat()) or {}))))
    return out


def _acute(d: dict):
    v = ((d.get("training") or {}).get("readiness") or {}).get("acute_load")
    return v if v is not None else (d.get("ts") or {}).get("acute_load")


def _hrv(d: dict):
    return ((d.get("readiness") or {}).get("hrv") or {}).get("last_night_avg")


# ── CHARTS (inline SVG, read out by _JS) ────────────────────────────────────

_W, _H, _PAD_T, _PAD_B = 600, 180, 12, 6


def _line_chart(chart_id: str, series: list[tuple[date, float | None]], band: tuple[float, float] | None,
                avg: float | None, color: str, unit: str, band_label: str, avg_label: str | None) -> str:
    """A 28-day line with an optional shaded band and a dashed average line,
    plus one invisible hit column per day for the hover / tap readout."""
    vals = [v for _, v in series if v is not None]
    if not vals:
        return '<div class="rc-small">No data for these 28 days.</div>'
    lo = min(vals + ([band[0]] if band else []) + ([avg] if avg is not None else []))
    hi = max(vals + ([band[1]] if band else []) + ([avg] if avg is not None else []))
    span = (hi - lo) or 1.0
    lo, hi = lo - span * 0.1, hi + span * 0.1
    n = len(series)

    def x(i):
        return (i + 0.5) / n * _W

    def y(v):
        return _PAD_T + (1 - (v - lo) / (hi - lo)) * (_H - _PAD_T - _PAD_B)

    parts = []
    if band:
        parts.append(f'<rect class="ts-band" x="0" y="{y(band[1]):.1f}" width="{_W}" height="{max(y(band[0]) - y(band[1]), 1):.1f}" rx="4"></rect>')
    if avg is not None:
        parts.append(f'<line class="ts-avg" x1="0" x2="{_W}" y1="{y(avg):.1f}" y2="{y(avg):.1f}"></line>')
    path, run = [], False
    for i, (_, v) in enumerate(series):
        if v is None:
            run = False
            continue
        path.append(f'{"L" if run else "M"}{x(i):.1f},{y(v):.1f}')
        run = True
    parts.append(f'<path d="{" ".join(path)}" fill="none" stroke="{color}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"></path>')
    for i, (_, v) in enumerate(series):
        if v is not None:
            parts.append(f'<circle class="ts-pt" data-i="{i}" cx="{x(i):.1f}" cy="{y(v):.1f}" r="3.5" fill="{color}"></circle>')
    cols = "".join(
        f'<rect class="ts-hit" data-chart="{chart_id}" data-i="{i}" x="{i / n * _W:.1f}" y="0" width="{_W / n:.1f}" height="{_H}" '
        f'fill="transparent"><title>{_e(_day_short(d))}: {_e(_num(v, 1 if v is not None and v % 1 else 0))} {unit}</title></rect>'
        for i, (d, v) in enumerate(series))
    points = [{"d": _day_short(d), "v": v} for d, v in series]
    points_json = json.dumps(points).replace("</", "<\\/")
    legend = [f'<span><i class="rc-lg-band"></i>{band_label}</span>'] if band else []
    if avg is not None and avg_label:
        legend.append(f'<span><i class="rc-lg-avg"></i>{avg_label}</span>')
    first, last = series[0][0], series[-1][0]
    return f"""
    <div class="ts-chart" data-chart-id="{chart_id}" data-unit="{unit}">
      <div class="rc-sp rc-readout" aria-live="polite"><span data-readout-day>{_e(_day_short(last))}</span>
        <span><b data-readout-val>{_num(series[-1][1], 1 if (series[-1][1] or 0) % 1 else 0)}</b> <span class="rc-unit">{unit}</span></span></div>
      <svg viewBox="0 0 {_W} {_H}" preserveAspectRatio="none" class="ts-svg" role="img" aria-label="{chart_id} over 28 days">{"".join(parts)}{cols}</svg>
      <div class="rc-sp rc-small"><span>{_e(_day_short(first))}</span><span>{_e(_day_short(last))}</span></div>
      <div class="rc-legend">{"".join(legend)}</div>
      <script type="application/json" data-points>{points_json}</script>
    </div>"""


# ── SECTIONS ────────────────────────────────────────────────────────────────

def _head_section(day: date, today: date, ts: dict, token) -> str:
    label, color = _training_status_info(ts.get("status"))
    sport = _humanize(ts.get("sport")) or "Training"
    summary = _STATUS_COPY.get(_status_key(ts), _STATUS_COPY["NO_STATUS"])
    gloss = "".join(f"<div><b>{_e(n)}</b> &middot; {_e(t)}</div>" for n, t in _STATUS_GLOSSARY)
    return f"""
  <section class="rc-card" data-sec="status" aria-label="Training status">
    <div class="rc-sp"><div class="rc-kick">{_e(sport)} &middot; TRAINING STATUS</div>
      <div class="rc-small">{"Today" if day == today else _e(_day_short(day))}</div></div>
    <div class="rc-hero">
      <div class="t-tile" style="width:56px;height:56px;flex:0 0 auto;background:color-mix(in srgb, {color} 18%, transparent);color:{color}">{_stroke_icon(_training_status_icon(ts.get("status")), 28)}</div>
      <div class="rc-hero-t"><span class="rc-pillstat" style="align-self:flex-start;background:color-mix(in srgb, {color} 18%, transparent);color:{color}" data-status-badge>{_e(label)}</span>
        <div class="rc-body">{_e(summary)}</div></div>
    </div>
    <details class="rc-details"><summary><span class="rc-kick">About training statuses</span><span class="rc-toggle">{_icon(_I_DOWN, 16)}</span></summary>
      <div class="ts-gloss rc-note">{gloss}</div></details>
  </section>"""


def _status_key(ts: dict) -> str | None:
    from tools.dashboard import _training_status_key
    return _training_status_key(ts.get("status"))


def _acwr_section(ts: dict) -> str:
    acwr = _f(ts.get("acwr"))
    lo, hi = OPTIMAL_ACWR
    segs = [(0, lo, "#5b8fd8"), (lo, hi, _GREEN), (hi, GAUGE_MAX, _AMBER)]
    bar = "".join(f'<div style="position:absolute;top:0;bottom:0;left:{a / GAUGE_MAX * 100:.1f}%;width:{(b - a) / GAUGE_MAX * 100:.1f}%;background:{c}"></div>'
                  for a, b, c in segs)
    marker = ""
    value = "&mdash;"
    color = "var(--color-neutral-500)"
    if acwr is not None:
        pct = max(0.0, min(1.0, acwr / GAUGE_MAX)) * 100
        color = _GREEN if lo <= acwr <= hi else _AMBER
        value = f"{acwr:.2f}"
        marker = (f'<div class="ts-marker" style="left:{pct:.1f}%" role="img" aria-label="Load ratio {acwr:.2f}"></div>')
    status = _label(ts.get("acwr_status")) if ts.get("acwr_status") else ""
    ticks = "".join(f'<span style="left:{v / GAUGE_MAX * 100:.1f}%">{t}</span>'
                    for v, t in ((0, "0"), (lo, str(lo)), (hi, str(hi)), (GAUGE_MAX, "2.0")))
    return f"""
  <section class="rc-card" data-sec="acwr" aria-label="Acute chronic load ratio">
    <div class="rc-sp"><div class="rc-kick">Acute : chronic load</div><div class="rc-small">Optimal {lo}&ndash;{hi}</div></div>
    <div class="rc-hv"><span class="rc-big" style="color:{color}" data-acwr>{value}</span><span class="rc-small" style="color:{color}">{status}</span></div>
    <div class="ts-gauge"><div class="ts-gauge-bar">{bar}</div>{marker}<div class="ts-ticks">{ticks}</div></div>
    <div class="rc-note">Your acute load (the last 7 days) divided by your chronic load (the last 28 days). Between {lo} and {hi}
      you're training enough to improve without overreaching; below {lo} you're easing off, above {hi} you're
      ramping up faster than your body is used to.</div>
  </section>"""


def _load_section(data: dict, ts: dict) -> str:
    series = _series(data, _acute)
    vals = [v for _, v in series if v is not None]
    chronic = _f(ts.get("chronic_load"))
    if chronic is None and vals:
        chronic = sum(vals) / len(vals)
    cmin, cmax = _f(ts.get("chronic_load_min")), _f(ts.get("chronic_load_max"))
    band = (cmin, cmax) if cmin is not None and cmax is not None else (
        (chronic * OPTIMAL_ACWR[0], chronic * OPTIMAL_ACWR[1]) if chronic else None)
    derived = "" if (cmin is not None and cmax is not None) else (
        '<div class="rc-small">Garmin\'s optimal range isn\'t stored for this day; the band shows 0.8&ndash;1.3&times; your 28-day average.</div>' if band else "")
    latest = next((v for _, v in reversed(series) if v is not None), None)
    chart = _line_chart("load", series, band, chronic, _BLUE, "load", "Optimal range", "Chronic (28-day average)")
    return f"""
  <section class="rc-card" data-sec="load" aria-label="Acute training load">
    <div class="rc-sp"><div class="rc-kick">Acute training load</div><div class="rc-small">28 days</div></div>
    <div class="rc-hv"><span class="rc-big">{_num(latest)}</span><span class="rc-small">chronic {_num(chronic)}</span></div>
    {chart}{derived}
  </section>"""


def _focus_headline(key: str) -> str:
    """'AEROBIC_HIGH_SHORTAGE' -> 'High aerobic shortage' (the design's wording)."""
    for raw, text in _FOCUS_HEAD.items():
        if key.startswith(raw + "_"):
            rest = key[len(raw) + 1:].replace("_NO_ANAEROBIC", "").replace("_", " ").lower()
            return f"{text} {rest}".strip()
    return _humanize(key)


def _focus_section(ts: dict) -> str:
    phrase = ts.get("load_balance")
    key = str(phrase or "").strip().upper().replace(" ", "_").replace("-", "_")
    focus = ts.get("load_focus") or {}
    head = _focus_headline(key) if phrase else "No load focus"
    coach = _FOCUS_COPY.get(key, "Garmin hasn't assessed your load focus yet." if not phrase else "Balance your training across all three intensities.")
    bars = []
    have_any = False
    for k, name, color in _FOCUS_BARS:
        b = focus.get(k) or {}
        load, lo, hi = _f(b.get("load")), _f(b.get("min")), _f(b.get("max"))
        if load is None:
            bars.append(f'<div class="rc-fac"><div class="rc-sp rc-fac-t"><span>{name}</span><span class="rc-small">No data</span></div>'
                        '<div class="rc-track"></div></div>')
            continue
        have_any = True
        if lo is not None and hi is not None:
            state, scolor = (("Below range", _AMBER) if load < lo else ("Above range", _RED) if load > hi else ("In range", _GREEN))
            top = max(hi * 1.25, load * 1.05, 1)
            zone = (f'<div class="ts-zone" style="left:{lo / top * 100:.1f}%;width:{(hi - lo) / top * 100:.1f}%"></div>')
            rng = f"optimal {_num(lo)}&ndash;{_num(hi)}"
        else:
            state, scolor, top, zone, rng = "", "var(--color-neutral-400)", max(load * 1.25, 1), "", "optimal range not stored"
        bars.append(f"""
        <div class="rc-fac" data-focus-bar="{k}">
          <div class="rc-sp rc-fac-t"><span>{name}</span><span><span class="rc-small">{_num(load)} &middot; {rng}</span>
            <b style="color:{scolor}">{state}</b></span></div>
          <div class="rc-track ts-track">{zone}<div style="width:{min(100, load / top * 100):.1f}%;background:{color}"></div></div>
        </div>""")
    note = "" if have_any else '<div class="rc-small">Load-focus values weren\'t stored for this day (they sync from the day the page shipped).</div>'
    return f"""
  <section class="rc-card" data-sec="focus" aria-label="Load focus">
    <div class="rc-sp"><div class="rc-kick">Load focus</div><div class="rc-small">Last 4 weeks</div></div>
    <div><div class="rc-headline">{_e(head)}</div><div class="rc-body">{_e(coach)}</div></div>
    <div class="rc-facs" style="padding:0">{"".join(bars)}</div>{note}
  </section>"""


def _readiness_section(data: dict, day_d: dict) -> str:
    tr = (day_d.get("training") or {}).get("readiness") or {}
    score = _f(tr.get("score"))
    color = _readiness_color(tr.get("level")) if score is not None else "var(--color-neutral-600)"
    deg = round(max(0, min(100, score or 0)) * 3.6)
    rows = []
    for label, key, note in _CONTRIBUTORS:
        pct, fb = _f(tr.get(f"{key}_percent")), tr.get(f"{key}_feedback")
        if pct is None and not fb:
            rows.append(f'<div class="rc-fac"><div class="rc-sp rc-fac-t"><span>{label}</span><span class="rc-small">No data</span></div></div>')
            continue
        fc = _FACTOR_COLORS.get(str(fb or "").upper(), "var(--color-accent)")
        rows.append(f"""
        <div class="rc-fac" data-contrib="{key}">
          <div class="rc-sp rc-fac-t"><span>{label}</span><span><b style="color:{fc}">{_num(pct)}%</b>
            <span class="rc-small">{_label(fb) if fb else ""}</span></span></div>
          <div class="rc-track"><div style="width:{max(3, min(100, pct or 0)):.0f}%;background:{fc}"></div></div>
          <div class="rc-small">{note}</div>
        </div>""")
    return f"""
  <section class="rc-card" data-sec="readiness" aria-label="What's driving readiness">
    <div class="rc-kick">What's driving readiness</div>
    <div class="rc-hero">
      <div class="rc-ring" role="img" aria-label="Training readiness {_num(score)} of 100"
           style="background:conic-gradient({color} {deg}deg, var(--color-neutral-800) 0deg)">
        <div class="rc-ring-in"><div class="rc-ring-v">{_num(score)}</div>
          <div class="rc-ring-l" style="color:{color}">{_label(tr.get("level")) if tr.get("level") else "&nbsp;"}</div></div>
      </div>
      <div class="rc-hero-t"><div class="rc-headline">{_e(_humanize(tr.get("feedback_short")) or "No readiness score")}</div>
        <div class="rc-body">The six signals Garmin weighs for today's training readiness.</div></div>
    </div>
    <div class="rc-facs">{"".join(rows)}</div>
  </section>"""


def _hrv_section(data: dict, day_d: dict) -> str:
    hrv = (day_d.get("readiness") or {}).get("hrv") or {}
    weekly, last = _f(hrv.get("weekly_avg")), _f(hrv.get("last_night_avg"))
    lo, hi = _f(hrv.get("baseline_low")), _f(hrv.get("baseline_high"))
    series = _series(data, _hrv)
    vals = [v for _, v in series[-7:] if v is not None]
    seven = weekly if weekly is not None else (sum(vals) / len(vals) if vals else None)
    status = hrv.get("status")
    scolor = {"BALANCED": _GREEN, "UNBALANCED": _AMBER}.get(str(status or "").upper(), _RED if status else "var(--color-neutral-500)")
    band = (lo, hi) if lo is not None and hi is not None else None
    chart = _line_chart("hrv", series, band, None, "#a07fe0", "ms", "Baseline", None)
    return f"""
  <section class="rc-card" data-sec="hrv" aria-label="HRV">
    <div class="rc-sp"><div class="rc-kick">HRV</div>
      <span class="rc-small" style="color:{scolor}">{_label(status) if status else ""}</span></div>
    <div class="rc-tiles" style="grid-template-columns:repeat(2, minmax(0, 1fr))">
      <div class="rc-tile"><div class="rc-stat-l">7-day average</div><div class="rc-stat-v" data-hrv-weekly>{_num(seven)}<span class="rc-unit"> ms</span></div></div>
      <div class="rc-tile"><div class="rc-stat-l">Last night</div><div class="rc-stat-v">{_num(last)}<span class="rc-unit"> ms</span></div></div>
    </div>
    {chart}
  </section>"""


def _vo2_section(ts: dict, athlete: dict) -> str:
    vo2 = ts.get("vo2max") or {}
    run = vo2.get("running") if vo2.get("running") is not None else athlete.get("vo2max_running")
    ride = vo2.get("cycling") if vo2.get("cycling") is not None else athlete.get("vo2max_cycling")
    return f"""
  <section class="rc-card" data-sec="vo2" aria-label="VO2max">
    <div class="rc-kick">VO2max</div>
    <div class="rc-tiles" style="grid-template-columns:repeat(2, minmax(0, 1fr))">
      <div class="rc-tile"><div class="rc-stat-l">Running</div><div class="rc-stat-v rc-lg" data-vo2="running">{_num(run, 1 if _f(run) is not None and _f(run) % 1 else 0)}<span class="rc-unit"> ml/kg/min</span></div></div>
      <div class="rc-tile"><div class="rc-stat-l">Cycling</div><div class="rc-stat-v rc-lg" data-vo2="cycling">{_num(ride, 1 if _f(ride) is not None and _f(ride) % 1 else 0)}<span class="rc-unit"> ml/kg/min</span></div></div>
    </div>
  </section>"""


# ── PAGE ────────────────────────────────────────────────────────────────────

def _page_url(day: date, today: date, token) -> str:
    url = _pwa_asset_url(PATH, token)
    if day != today:
        url += ("&" if "?" in url else "?") + f"date={day.isoformat()}"
    return url


def render_training_status_body(data: dict, token: str | None = None) -> str:
    day = date.fromisoformat(data["date"])
    today = date.fromisoformat(data["today"])
    lowest = today - timedelta(days=HISTORY_DAYS)
    day_d = (data.get("days") or {}).get(data["date"]) or {}
    ts = day_d.get("ts") or {}
    label = "Today" if day == today else _day_short(day) + (f" {day.year}" if day.year != today.year else "")
    prev_link = (f'<a class="rc-icbtn" href="{_e(_page_url(day - timedelta(days=1), today, token))}" aria-label="Previous day" rel="prev">{_icon(_I_LEFT, 18)}</a>'
                 if day > lowest else '<span class="rc-icbtn" aria-hidden="true" style="opacity:.35"></span>')
    next_link = (f'<a class="rc-icbtn" href="{_e(_page_url(day + timedelta(days=1), today, token))}" aria-label="Next day" rel="next">{_icon(_I_RIGHT, 18)}</a>'
                 if day < today else '<span class="rc-icbtn" aria-hidden="true" style="opacity:.35"></span>')
    back = _pwa_asset_url("/dashboard", token)
    if day != today:
        back += ("&" if "?" in back else "?") + f"date={day.isoformat()}"
    config = json.dumps({"date": data["date"], "today": today.isoformat(), "min": lowest.isoformat(),
                         "base": _pwa_asset_url(PATH, token)}).replace("</", "<\\/")
    main = f"""
<main class="rc ts">
  <a class="rc-back" href="{_e(back)}">{_icon(_I_LEFT, 20)}Back to Today</a>
  <div class="rc-head">
    <h1 class="rc-h1">Training status</h1>
    <div class="ts-picker" role="group" aria-label="Choose day">{prev_link}
      <label class="rc-date" aria-label="Choose day, showing {_e(label)}"><span>{_e(label)}</span>
        <input type="date" id="ts-date" value="{data["date"]}" min="{lowest.isoformat()}" max="{today.isoformat()}"></label>{next_link}</div>
  </div>
  {_head_section(day, today, ts, token)}
  <div class="rc-row">{_acwr_section(ts)}{_focus_section(ts)}</div>
  {_load_section(data, ts)}
  {_readiness_section(data, day_d)}
  <div class="rc-row">{_hrv_section(data, day_d)}{_vo2_section(ts, data.get("athlete") or {})}</div>
</main>"""
    nav = render_nav_html("today", token, title="Ridgeline")
    return f"{nav}{main}<script>window.__TS = {config};</script><script>{_JS}</script></body></html>"


def render_training_status_html(data: dict, token: str | None = None) -> str:
    return _head(token) + render_training_status_body(data, token)


def _head(token: str | None) -> str:
    return (
        "<!doctype html>"
        '<html lang="en"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        '<meta name="mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
        f'<link rel="manifest" href="{_e(_pwa_asset_url("/manifest.webmanifest", token))}">'
        f"{THEME_BOOT}{ICON_LINKS}"
        "<title>Training status · Ridgeline</title>"
        f"<style>{_STYLE}{RECOVERY_CSS}{TS_CSS}</style>"
        "</head><body>"
    )


def render_training_status_page(day_param: str | None, token: str | None = None) -> str:
    """The whole page for /training-status; a failure is shown in the page."""
    try:
        return render_training_status_html(build_training_status_data(day_param), token)
    except Exception as e:  # noqa: BLE001 — shown in the page, never raised
        logger.exception("Training status render failed")
        return (_head(token) + render_nav_html("today", token, title="Ridgeline")
                + f'<main class="rc"><div class="err">Training status error: {_e(e)}</div></main></body></html>')


TS_CSS = """
.ts-picker { display:flex; align-items:center; gap:2px; }
.ts-picker .rc-icbtn { text-decoration:none; }
.ts-picker .rc-date { position:relative; }
.ts-picker input[type=date] { position:absolute; inset:0; opacity:0; width:100%; cursor:pointer; }
.ts-gloss { display:flex; flex-direction:column; gap:8px; padding:4px 0 8px; }
.ts-gauge { position:relative; height:44px; }
.ts-gauge-bar { position:absolute; left:0; right:0; top:10px; height:10px; border-radius:999px; overflow:hidden; }
.ts-marker { position:absolute; top:3px; width:4px; height:24px; margin-left:-2px; border-radius:2px; background:var(--color-text);
  box-shadow:0 0 0 2px var(--color-surface); }
.ts-ticks { position:absolute; left:0; right:0; top:30px; height:14px; font-size:10px; color:var(--color-neutral-500); }
.ts-ticks span { position:absolute; transform:translateX(-50%); }
.ts-ticks span:first-child { transform:none; }
.ts-ticks span:last-child { transform:translateX(-100%); }
.ts-svg { width:100%; height:180px; display:block; }
.ts-band { fill:rgba(79,174,114,.14); stroke:rgba(79,174,114,.5); stroke-dasharray:4 3; vector-effect:non-scaling-stroke; }
.ts-avg { stroke:color-mix(in srgb, var(--color-text) 60%, transparent); stroke-width:1.5; stroke-dasharray:5 4; vector-effect:non-scaling-stroke; }
.ts-hit { cursor:pointer; }
.ts-hit.on { fill:color-mix(in srgb, var(--color-text) 8%, transparent); }
.ts-chart { display:flex; flex-direction:column; gap:6px; }
.ts-track { position:relative; }
.ts-zone { position:absolute; top:-2px; bottom:-2px; border:1.5px solid var(--color-text); border-radius:4px; opacity:.55; }
.ts-track > div:not(.ts-zone) { position:relative; }
@media (min-width: 900px) { .ts-svg { height:220px; } }
"""

_JS = r"""
(function () {
  var C = window.__TS; if (!C) return;
  function all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  // Day picker: the native date input and the prev / next links are navigations.
  var input = document.getElementById('ts-date');
  if (input) input.addEventListener('change', function () {
    var v = input.value; if (!v || v < C.min || v > C.today) return;
    var u = new URL(C.base, window.location.origin);
    if (v !== C.today) u.searchParams.set('date', v);
    window.location.href = u.toString();
  });
  // Chart readout: hover or tap a day.
  all('.ts-chart').forEach(function (chart) {
    var pts = JSON.parse(chart.querySelector('[data-points]').textContent);
    var day = chart.querySelector('[data-readout-day]'), val = chart.querySelector('[data-readout-val]');
    function pick(i) {
      var p = pts[i]; if (!p) return;
      day.textContent = p.d; val.textContent = p.v == null ? '—' : (Math.round(p.v * 10) / 10);
      all('.ts-hit', chart).forEach(function (h) { h.classList.toggle('on', +h.getAttribute('data-i') === i); });
    }
    all('.ts-hit', chart).forEach(function (h) {
      var i = +h.getAttribute('data-i');
      h.addEventListener('mouseenter', function () { pick(i); });
      h.addEventListener('click', function () { pick(i); });
      h.addEventListener('touchstart', function () { pick(i); }, { passive: true });
    });
  });
})();
"""
