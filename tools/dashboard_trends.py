# tools/dashboard_trends.py
"""The Trends tab's fitness & fatigue card and desktop master chart.

Fitness (42-day average of Garmin load), fatigue (7-day) and form (their
difference) over the selected range, then projected forward — dashed — over
the plan's upcoming sessions. The goal race gets a marker, the race-day form
target and a strip under the chart, but only when it falls inside that
projected window.

Scrubbing the chart (hover or drag) reads any day. The Metrics tab's desktop
master chart (``compare``) overlays any mix of the nine lines.

The charts are server-rendered SVG; ``TRENDS_JS`` only handles the scrub and
the master chart's line picker, reading the days from a JSON data island.
"""
import html
import json
from datetime import date

from tools import training_load

FITNESS_COLOR = "#9184d9"
FATIGUE_COLOR = "#e2734a"
RACE_COLOR = "#b5abfc"
FRESH = "#4aa7d8"
AMBER = "#d9a441"
W, H = 360, 200


def _e(v) -> str:
    return "&mdash;" if v is None else html.escape(str(v))


def _mon_day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def _dow_mon_day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.strftime('%a %b')} {d.day}"


def _signed(v: int) -> str:
    return f"+{v}" if v > 0 else str(v)


def window(series: list[dict], today: str, days: int) -> tuple[list[dict], int]:
    """The last ``days`` actual days through today plus up to ``days`` days
    of projection; returns (window, index of today)."""
    actual = [p for p in series if p["date"] <= today][-days:]
    proj = [p for p in series if p["date"] > today][:days]
    return actual + proj, len(actual) - 1


def _metric_daily(trends: dict, key: str) -> dict[str, float]:
    daily = (((trends or {}).get("metrics") or {}).get(key) or {}).get("daily") or []
    return {str(p.get("date"))[:10]: p.get("value") for p in daily if p.get("value") is not None}


def _chart_svg(win: list[dict], ti: int, race_idx: int | None) -> str:
    n = len(win)
    max_v = max([max(p["fitness"], p["fatigue"]) for p in win] + [1]) * 1.1
    f_lo, f_hi = _form_domain(win)

    def x(i):
        # Each day owns an equal slot and sits at its centre, so the first and
        # last bars sit fully inside the chart instead of straddling its edges.
        return (i + 0.5) / n * W

    def y(v):
        return 8 + (1 - v / max_v) * 112

    def fy(f):
        return 140 + ((f_hi - f) / (f_hi - f_lo)) * 60

    def line(key, a, b):
        return " ".join(f"{'L' if k else 'M'}{x(a + k):.1f} {y(p[key]):.1f}" for k, p in enumerate(win[a:b + 1]))

    last = n - 1
    ctl, atl = line("fitness", 0, ti), line("fatigue", 0, ti)
    ctl_p, atl_p = (line("fitness", ti, last), line("fatigue", ti, last)) if last > ti else ("", "")
    area = f"{ctl} L{x(ti):.1f} 120 L{x(0):.1f} 120 Z"
    slot = W / n
    bw = max(1.0, slot * 0.7)
    bars = {}
    for i, p in enumerate(win):
        color = training_load.form_zone(p["form"])["color"]
        y0, y1 = fy(0), fy(p["form"])
        key = (color, p["projected"])
        bars[key] = bars.get(key, "") + (f"M{x(i) - bw / 2:.1f} {min(y0, y1):.1f}h{bw:.1f}"
                                         f"v{max(1, abs(y1 - y0)):.1f}h{-bw:.1f}Z")
    stroke = 'fill="none" vector-effect="non-scaling-stroke" stroke-linejoin="round" stroke-linecap="round"'
    kids = [
        f'<rect x="0" y="{fy(-10):.1f}" width="{W}" height="{fy(-30) - fy(-10):.1f}" fill="#4fae72" opacity="0.07"/>',
        f'<line x1="0" x2="{W}" y1="{fy(0):.1f}" y2="{fy(0):.1f}" style="stroke:var(--color-neutral-700)" stroke-width="1" vector-effect="non-scaling-stroke"/>',
        f'<line x1="0" x2="{W}" y1="120" y2="120" style="stroke:var(--color-neutral-800)" stroke-width="1" vector-effect="non-scaling-stroke"/>',
        *(f'<path d="{d}" fill="{c}" opacity="{0.35 if proj else 0.9}"/>' for (c, proj), d in bars.items()),
        f'<path d="{area}" fill="{FITNESS_COLOR}" opacity="0.12"/>',
        f'<path d="{atl}" stroke="{FATIGUE_COLOR}" stroke-width="1.5" {stroke}/>',
        f'<path d="{ctl}" stroke="{FITNESS_COLOR}" stroke-width="2.25" {stroke}/>',
    ]
    if ctl_p:
        kids += [f'<path d="{atl_p}" stroke="{FATIGUE_COLOR}" stroke-width="1.5" stroke-dasharray="3 3" opacity="0.8" {stroke}/>',
                 f'<path d="{ctl_p}" stroke="{FITNESS_COLOR}" stroke-width="2" stroke-dasharray="3 3" opacity="0.8" {stroke}/>']
    kids.append(f'<line x1="{x(ti):.1f}" x2="{x(ti):.1f}" y1="0" y2="{H}" stroke="#75798c" stroke-width="1" '
                f'stroke-dasharray="2 3" vector-effect="non-scaling-stroke"/>')
    if race_idx is not None:
        a = max(ti, race_idx - 3)
        kids.append(f'<rect x="{x(a):.1f}" y="{fy(15):.1f}" width="{x(race_idx) - x(a):.1f}" height="{fy(5) - fy(15):.1f}" '
                    f'fill="{FRESH}" opacity="0.16"/>')
        kids.append(f'<line x1="{x(race_idx) - 0.5:.1f}" x2="{x(race_idx) - 0.5:.1f}" y1="10" y2="{H}" stroke="{RACE_COLOR}" '
                    'stroke-width="1.5" vector-effect="non-scaling-stroke"/>')
    kids.append(f'<line class="ff-hover" x1="0" x2="0" y1="0" y2="{H}" style="stroke:var(--color-text)" stroke-width="1" opacity="0" '
                'vector-effect="non-scaling-stroke"/>')
    # One transparent hit slot per day: hovering it shows every value for that
    # day as a native tooltip (the readout above the chart tracks it too).
    for i, p in enumerate(win):
        tip = (f"{_dow_mon_day(p['date'])}{' (planned)' if p['projected'] else ''}: "
               f"load {p['load']} · fitness {round(p['fitness'])} · fatigue {round(p['fatigue'])} · form {_signed(round(p['form']))}")
        kids.append(f'<rect class="ff-slot" x="{i * slot:.1f}" y="0" width="{slot:.1f}" height="{H}" fill="transparent">'
                    f'<title>{_e(tip)}</title></rect>')
    # No overflow:visible — nothing may draw outside the chart box.
    return (f'<svg viewBox="0 0 {W} {H}" preserveAspectRatio="none" class="ff-svg" '
            f'style="width:100%;height:{H}px;display:block;overflow:hidden">{"".join(kids)}</svg>')


def _form_domain(win: list[dict]) -> tuple[float, float]:
    """Form axis range: the usual -45..25 band widened to hold every value."""
    forms = [p["form"] for p in win]
    return min([-45] + forms), max([25] + forms)


def _y_axis(win: list[dict]) -> str:
    """HTML y-axis labels for both panels of the chart (the SVG is stretched,
    so text lives outside it). Positions are in px: the svg is H px tall."""
    max_v = max([max(p["fitness"], p["fatigue"]) for p in win] + [1]) * 1.1
    f_lo, f_hi = _form_domain(win)
    ticks = [(8 + (1 - v / max_v) * 112, str(round(v))) for v in (max_v, max_v / 2, 0)]
    ticks += [(140 + ((f_hi - v) / (f_hi - f_lo)) * 60, _signed(round(v))) for v in (f_hi, 0, f_lo)]
    labels = "".join(f'<span class="ff-ytick" style="top:{t:.1f}px">{label}</span>' for t, label in ticks)
    return (f'<div class="ff-yaxis" aria-label="Y axis" style="height:{H}px">'
            f'<span class="ff-ycap" style="top:-12px">Load</span>'
            f'<span class="ff-ycap" style="top:122px">Form</span>{labels}</div>')


def _form_text(form: int) -> tuple[str, str]:
    z = training_load.form_zone(form)
    return z["color"], z["label"]


def _race_strip(goal: dict, rf: dict) -> str:
    ok = rf["on_target"]
    color = FRESH if ok else AMBER
    label = "Fresh · on target" if ok else f"{'Too fresh' if rf['too_fresh'] else rf['zone']['label']} · target +5 to +15"
    days = goal["days_left"]
    return f"""
      <div class="ff-race">
        {_ph("flag-checkered", 16, RACE_COLOR)}
        <div style="flex:1;min-width:0;font-size:12px"><div>{_e(goal["name"])}</div>
          <div style="color:var(--color-neutral-500)">{_dow_mon_day(goal["date"])} · {days} day{"" if days == 1 else "s"} · projected from plan</div></div>
        <div style="text-align:right"><div style="font-size:15px;color:{color}">{_signed(rf["form"])}</div>
          <div style="font-size:10px;color:{color}">{label}</div></div>
      </div>"""


def _ph(name, size=16, color=None) -> str:
    from tools.dashboard import _ph as ph
    return ph(name, size, color)


def render(fit: dict | None, goal: dict | None, days: int) -> str:
    """The fitness & fatigue card for one range: no overlays, no metric cards.
    Empty when there's no load series to draw."""
    series = (fit or {}).get("series") or []
    today = (fit or {}).get("today")
    win, ti = window(series, today, days) if series and today else ([], -1)
    if not (len(win) >= 2 and ti >= 0):
        return ""

    now = win[ti]
    first = win[0]
    d_ctl = round(now["fitness"] - first["fitness"])
    race_idx, race_strip = None, ""
    last_proj = win[-1]["date"] if len(win) - 1 > ti else None
    if goal and goal.get("days_left") is not None and 0 <= goal["days_left"] and (
            goal["date"] == today or (last_proj and today < goal["date"] <= last_proj)):
        race_idx = next((i for i, p in enumerate(win) if p["date"] == goal["date"]), None)
        rf = training_load.race_day_form(win, goal["date"])
        if race_idx is not None and rf:
            race_strip = _race_strip(goal, rf)
        else:
            race_idx = None
    form_color, form_label = _form_text(now["form"])
    days_json = [{"d": p["date"], "l": p["load"], "c": round(p["fitness"]), "a": round(p["fatigue"]), "f": p["form"],
                  "p": p["projected"]} for p in win]
    zones = "".join(f'<span class="ff-leg"><span style="background:{c}"></span>{label}</span>'
                    for _, _, label, c in training_load.FORM_ZONES)
    race_flag = ""
    race_leg = ""
    if race_idx is not None:
        right = (len(win) - race_idx - 0.5) / len(win) * 100
        race_flag = (f'<div class="ff-flag" style="right:{right:.1f}%">{_ph("flag-checkered", 12)}Race</div>')
        race_leg = (f'<span class="ff-leg"><span style="width:10px;height:7px;border:1px dashed {FRESH};'
                    f'background:color-mix(in srgb, {FRESH} 18%, transparent)"></span>Race-day target</span>')
    end_label = f"{_mon_day(win[-1]['date'])}{' (planned)' if win[-1]['projected'] else ''}"
    days_blob = json.dumps(days_json).replace("<", "\\u003c")
    zone_meta = json.dumps({z[1]: [z[0] if z[0] != float("-inf") else -999, z[2], z[3]] for z in training_load.FORM_ZONES})
    return f"""
    <div class="ff-wrap" data-ti="{ti}">
      <script type="application/json" class="ff-data">{days_blob}</script>
      <script type="application/json" class="ff-zones">{zone_meta}</script>
      <div class="card ff-card">
        <div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px">
          <div style="display:flex;align-items:center;gap:6px;color:var(--color-neutral-500)">{_ph("chart-line", 14)}<div class="kicker">Fitness &amp; fatigue</div></div>
          <div class="ff-when" style="font-size:11px;color:var(--color-neutral-500)" data-today="Today · load {now['load']}">Today · load {now['load']}</div>
        </div>
        <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px">
          <div><div class="kicker ff-key"><span style="background:{FITNESS_COLOR}"></span>Fitness</div>
            <div class="ff-ctl" style="font-size:24px">{round(now['fitness'])}</div>
            <div class="ff-ctl-sub" style="font-size:11px;color:{'#4fae72' if d_ctl >= 0 else '#cf8a80'}"
                data-today="{'↑' if d_ctl >= 0 else '↓'} {abs(d_ctl)} since {_mon_day(first['date'])}"
                data-today-color="{'#4fae72' if d_ctl >= 0 else '#cf8a80'}">{'↑' if d_ctl >= 0 else '↓'} {abs(d_ctl)} since {_mon_day(first['date'])}</div></div>
          <div><div class="kicker ff-key"><span style="background:{FATIGUE_COLOR}"></span>Fatigue</div>
            <div class="ff-atl" style="font-size:24px">{round(now['fatigue'])}</div>
            <div style="font-size:11px;color:var(--color-neutral-500)">7-day</div></div>
          <div><div class="kicker">Form</div>
            <div class="ff-form" style="font-size:24px;color:{form_color}">{_signed(now['form'])}</div>
            <div class="ff-form-label" style="font-size:11px;color:{form_color}">{form_label}</div></div>
        </div>
        <div style="position:relative;padding-top:12px">
          {_y_axis(win)}
          <div style="position:relative;margin-left:34px">
            {race_flag}
            <div class="ff-chart">{_chart_svg(win, ti, race_idx)}</div>
            <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--color-neutral-600);margin-top:4px">
              <span>{_mon_day(first['date'])}</span><span>{_mon_day(win[ti]['date'])} (today)</span><span>{end_label}</span></div>
          </div>
        </div>
        <div class="ff-legend">{zones}
          {'<span class="ff-leg"><span style="width:12px;height:0;border-top:1.5px dashed #9397ab;border-radius:0"></span>Planned</span>' if len(win) - 1 > ti else ""}
          {race_leg}
        </div>
        {race_strip}
      </div>
    </div>"""


# ── desktop compare chart ────────────────────────────────────────────────────
# (key, label, unit, lower is better, colour); fitness / fatigue / form come
# from the load series, the rest from the trends metrics.
COMPARE_LINES = (
    ("fitness", "Fitness", "", False, FITNESS_COLOR),
    ("fatigue", "Fatigue", "", True, FATIGUE_COLOR),
    ("form", "Form", "", False, FRESH),
    ("hrv", "HRV", "ms", False, "#7fc9b0"),
    ("rhr", "Resting HR", "bpm", True, "#cf5a4e"),
    ("sleep_score", "Sleep score", "/100", False, "#6f9ce8"),
    ("training_load", "Acute load", "", True, "#b5abfc"),
    ("stress", "Stress", "avg", True, AMBER),
    ("steps", "Steps", "", False, "#4fae72"),
)
COMPARE_DEFAULT = ("fitness", "fatigue", "hrv")


def _pct_over_range(daily: dict[str, float], dates: list[str]) -> str:
    """"+18% over the range": this range's average against the range before."""
    cur = [daily[d] for d in dates if daily.get(d) is not None]
    if not cur or not dates:
        return ""
    first = date.fromisoformat(dates[0])
    prev = [v for d, v in daily.items() if v is not None and 1 <= (first - date.fromisoformat(d)).days <= len(dates)]
    if not prev or not sum(prev):
        return ""
    pct = round((sum(cur) / len(cur) - sum(prev) / len(prev)) / abs(sum(prev) / len(prev)) * 100)
    return f"{'+' if pct > 0 else ''}{pct}% over the range"


def compare(fit: dict | None, trends: dict | None, days: int) -> str:
    """Desktop Trends: any mix of the nine lines on one chart, each scaled to
    its own range so they can be compared, with a tile per line below that
    reads the range average, or the day under the cursor."""
    series = (fit or {}).get("series") or []
    today = (fit or {}).get("today")
    daily = {key: _metric_daily(trends, key) for key, *_ in COMPARE_LINES[3:]}
    daily.update({"fitness": {}, "fatigue": {}, "form": {}})
    if series and today:
        actual = [p for p in series if p["date"] <= today]
        for key, field in (("fitness", "fitness"), ("fatigue", "fatigue"), ("form", "form")):
            daily[key] = {p["date"]: p[field] for p in actual}
    dates = sorted(set().union(*[set(v) for v in daily.values()]))
    if today:
        dates = [d for d in dates if d <= today]
    dates = dates[-days:]
    if len(dates) < 2:
        return ""
    lines = []
    for key, label, unit, lower_better, color in COMPARE_LINES:
        vals = [daily[key].get(d) for d in dates]
        present = [v for v in vals if v is not None]
        lines.append({
            "key": key, "label": label, "unit": unit, "color": color, "vals": vals,
            "avg": round(sum(present) / len(present)) if present else None,
            "sub": _pct_over_range(daily[key], dates) if present else "No data in this range",
        })
    blob = json.dumps({"dates": dates, "lines": lines, "default": list(COMPARE_DEFAULT)}).replace("<", "\\u003c")
    chips = "".join(
        f'<button type="button" class="tc-chip" data-tc-key="{l["key"]}" style="--c:{l["color"]}"'
        f'{" disabled" if l["avg"] is None else ""}><span></span>{_e(l["label"])}</button>' for l in lines)
    return f"""
    <div class="tr-compare" data-tc>
      <script type="application/json" class="tc-data">{blob}</script>
      <div class="card" style="padding:16px;gap:14px">
        <div class="tc-chips">{chips}</div>
        <div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px">
          <div style="font-size:12px;color:var(--color-neutral-500)">Each line is scaled to its own range so trends can be compared. Hover to read a day. Gaps in a line mean no data was recorded that day.</div>
          <div class="tc-date" style="font-size:12px;color:var(--color-neutral-300)"></div></div>
        <div class="tc-yaxis" aria-label="Y axis: each line's low and high"></div>
        <div class="tc-chart"></div>
        <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--color-neutral-600)">
          <span>{_mon_day(dates[0])}</span><span>{_mon_day(dates[len(dates) // 2])}</span><span>{_mon_day(dates[-1])}</span></div>
      </div>
      <div class="tc-tiles"></div>
    </div>"""


TRENDS_CSS = """
.tr-compare { display:none; flex-direction:column; gap:12px; }
.tc-chips { display:flex; flex-wrap:wrap; gap:8px; }
.tc-chip { display:inline-flex; align-items:center; gap:7px; padding:6px 12px; border-radius:999px; border:1px solid var(--color-divider);
  background:transparent; color:var(--color-neutral-400); font:inherit; font-size:12px; cursor:pointer; }
.tc-chip span { width:8px; height:8px; border-radius:50%; background:var(--c); }
.tc-chip.on { color:var(--color-text); border-color:var(--c); background:color-mix(in srgb, var(--c) 14%, transparent); }
.tc-chip:disabled { opacity:.4; cursor:default; }
.tc-chart { height:340px; cursor:crosshair; }
.tc-yaxis { display:flex; flex-wrap:wrap; gap:4px 16px; font-size:11px; color:var(--color-neutral-500); }
.tc-yaxis i { font-style:normal; color:var(--color-neutral-600); }
.tc-chart svg { width:100%; height:100%; display:block; }
.tc-tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; }
.tc-tile { display:flex; flex-direction:column; gap:6px; padding:14px; border-radius:8px; background:var(--color-surface);
  box-shadow:var(--shadow-sm); border-top:3px solid var(--c); }
@media (min-width: 900px) {
  .tr-compare { display:flex; }
}

.ff-wrap { grid-column:1/-1; display:flex; flex-direction:column; gap:12px; }
.ff-card { padding:16px; gap:12px; box-shadow:0 0 0 1px var(--color-accent-700); }
.ff-key { display:flex; align-items:center; gap:5px; }
.ff-key span { width:10px; height:2px; border-radius:2px; display:inline-block; }
.ff-chart { position:relative; cursor:crosshair; touch-action:none; }
.ff-yaxis { position:absolute; left:0; top:12px; width:30px; font-size:10px; color:var(--color-neutral-600); pointer-events:none; }
.ff-ytick { position:absolute; right:0; transform:translateY(-50%); line-height:1; }
.ff-ycap { position:absolute; left:0; font-size:9px; text-transform:uppercase; letter-spacing:.04em; color:var(--color-neutral-500); }
.ff-flag { position:absolute; top:-2px; display:flex; align-items:center; gap:3px; font-size:10px; color:#b5abfc; z-index:1; pointer-events:none; }
.ff-legend { display:flex; flex-wrap:wrap; gap:6px 12px; font-size:10px; color:var(--color-neutral-500); }
.ff-leg { display:flex; align-items:center; gap:5px; }
.ff-leg[hidden] { display:none; }
.ff-leg > span:first-child { width:7px; height:7px; border-radius:2px; display:inline-block; }
.ff-race { display:flex; align-items:center; gap:10px; padding:10px 12px; border-radius:8px; background:var(--color-inset); }
"""

TRENDS_JS = """
(function () {
  // Desktop compare chart: chips pick the lines, the chart draws each scaled
  // to its own range, the tiles read the range average or the hovered day.
  var KEY = 'dash-trend-lines';
  var sel = null;
  function load(def) {
    if (sel) return sel;
    try { var v = JSON.parse(localStorage.getItem(KEY) || 'null'); if (Array.isArray(v)) sel = v; } catch (e) { /* no storage */ }
    return (sel = sel || def.slice());
  }
  function save() { try { localStorage.setItem(KEY, JSON.stringify(sel)); } catch (e) { /* no storage */ } }
  function fmtDate(iso) {
    var d = new Date(iso + 'T00:00:00');
    return d.toLocaleDateString('en-US', { weekday: 'short' }) + ' ' + d.toLocaleDateString('en-US', { month: 'short' }) + ' ' + d.getDate();
  }
  var blocks = [];
  function fmtVal(v) { return v == null ? '\u2014' : Math.abs(v) >= 1000 ? Math.round(v).toLocaleString() : String(Math.round(v)); }
  document.querySelectorAll('[data-tc]').forEach(function (box) {
    var data = JSON.parse(box.querySelector('.tc-data').textContent);
    var chart = box.querySelector('.tc-chart'), tiles = box.querySelector('.tc-tiles'), dateEl = box.querySelector('.tc-date'), yax = box.querySelector('.tc-yaxis');
    var hover = null;
    var W = 800, H = 300, PAD = 16, n = data.dates.length;
    // Inset by PAD so the first/last points and stroke are never clipped at the edge.
    function x(i) { return PAD + i / (n - 1) * (W - 2 * PAD); }
    function draw() {
      var on = data.lines.filter(function (l) { return sel.indexOf(l.key) >= 0 && l.avg !== null; });
      box.querySelectorAll('.tc-chip').forEach(function (c) { c.classList.toggle('on', sel.indexOf(c.getAttribute('data-tc-key')) >= 0); });
      var svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none">';
      [20, 100, 180, 260].forEach(function (y) {
        svg += '<line x1="0" x2="' + W + '" y1="' + y + '" y2="' + y + '" stroke="var(--color-divider-soft)" vector-effect="non-scaling-stroke"></line>';
      });
      var axis = '';
      on.forEach(function (l) {
        var present = l.vals.filter(function (v) { return v != null; });
        var lo = Math.min.apply(null, present), hi = Math.max.apply(null, present), d = '', started = false;
        l.vals.forEach(function (v, i) {
          if (v == null) { started = false; return; }
          var y = 20 + (1 - (v - lo) / ((hi - lo) || 1)) * 240;
          d += (started ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y.toFixed(1);
          started = true;
        });
        if (hover !== null && l.vals[hover] != null) {
          var hy = 20 + (1 - (l.vals[hover] - lo) / ((hi - lo) || 1)) * 240;
          svg += '<circle cx="' + x(hover).toFixed(1) + '" cy="' + hy.toFixed(1) + '" r="4" fill="' + l.color + '"><title>' + l.label + ': ' + fmtVal(l.vals[hover]) + ' ' + l.unit + '</title></circle>';
        }
        axis += '<div class="tc-ylab" style="color:' + l.color + '"><span>' + l.label + '</span> ' + fmtVal(hi) + ' <i>high</i> · ' + fmtVal(lo) + ' <i>low</i></div>';
        svg += '<path d="' + d + '" fill="none" stroke="' + l.color + '" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"></path>';
      });
      if (hover !== null) svg += '<line x1="' + x(hover) + '" x2="' + x(hover) + '" y1="0" y2="' + H + '" stroke="var(--color-neutral-400)" vector-effect="non-scaling-stroke"></line>';
      chart.innerHTML = svg + '</svg>';
      if (yax) yax.innerHTML = axis;
      dateEl.textContent = hover !== null ? fmtDate(data.dates[hover]) : '';
      tiles.innerHTML = on.map(function (l) {
        var v = hover !== null ? l.vals[hover] : l.avg;
        return '<div class="tc-tile" style="--c:' + l.color + '"><div class="kicker">' + l.label + '</div>'
          + '<div style="display:flex;align-items:baseline;gap:5px"><div style="font-size:30px;line-height:1">' + fmtVal(v) + '</div>'
          + '<div style="font-size:11px;color:var(--color-neutral-500)">' + l.unit + '</div></div>'
          + '<div style="font-size:11px;color:var(--color-neutral-500)">' + (hover !== null ? (l.vals[hover] == null ? 'No reading' : 'on this day') : l.sub) + '</div></div>';
      }).join('');
    }
    function at(e) {
      var r = chart.getBoundingClientRect();
      var f = ((e.clientX - r.left) / r.width * W - PAD) / (W - 2 * PAD);
      return Math.max(0, Math.min(n - 1, Math.round(f * (n - 1))));
    }
    chart.addEventListener('mousemove', function (e) { var i = at(e); if (i !== hover) { hover = i; draw(); } });
    chart.addEventListener('mouseleave', function () { hover = null; draw(); });
    box.querySelectorAll('.tc-chip').forEach(function (c) {
      c.addEventListener('click', function () {
        var k = c.getAttribute('data-tc-key'), i = sel.indexOf(k);
        if (i >= 0) sel.splice(i, 1); else sel.push(k);
        save(); blocks.forEach(function (b) { b(); });
      });
    });
    load(data.default);
    blocks.push(draw);
    draw();
  });
})();

(function () {
  function fmtDate(iso) {
    var d = new Date(iso + 'T00:00:00');
    return d.toLocaleDateString('en-US', { weekday: 'short' }) + ' ' + d.toLocaleDateString('en-US', { month: 'short' }) + ' ' + d.getDate();
  }
  function zoneOf(zones, f) {
    var keys = Object.keys(zones);
    for (var i = 0; i < keys.length; i++) if (f > zones[keys[i]][0]) return zones[keys[i]];
    return zones[keys[keys.length - 1]];
  }
  document.querySelectorAll('.ff-wrap[data-ti]').forEach(function (wrap) {
    var days = JSON.parse(wrap.querySelector('.ff-data').textContent);
    var zones = JSON.parse(wrap.querySelector('.ff-zones').textContent);
    var ti = parseInt(wrap.getAttribute('data-ti'), 10);
    var chart = wrap.querySelector('.ff-chart');
    var hover = wrap.querySelector('.ff-hover');
    var q = function (sel) { return wrap.querySelector(sel); };

    function show(i) {
      var now = i === null || i === ti;
      var day = days[now ? ti : i];
      q('.ff-ctl').textContent = day.c;
      q('.ff-atl').textContent = day.a;
      var z = zoneOf(zones, day.f);
      q('.ff-form').textContent = (day.f > 0 ? '+' : '') + day.f;
      q('.ff-form').style.color = z[2];
      q('.ff-form-label').textContent = z[1];
      q('.ff-form-label').style.color = z[2];
      var sub = q('.ff-ctl-sub');
      sub.textContent = now ? sub.getAttribute('data-today') : '42-day';
      sub.style.color = now ? sub.getAttribute('data-today-color') : '#9397ab';
      var when = q('.ff-when');
      when.textContent = now ? when.getAttribute('data-today') : fmtDate(day.d) + ' · ' + (day.p ? 'planned ' : 'load ') + day.l;
      if (hover) {
        var x = ((i === null ? 0 : i) + 0.5) / days.length * 360;
        hover.setAttribute('x1', x); hover.setAttribute('x2', x);
        hover.setAttribute('opacity', i === null ? 0 : 0.6);
      }
    }
    function indexFrom(e) {
      var r = chart.getBoundingClientRect();
      var cx = e.touches && e.touches.length ? e.touches[0].clientX : e.clientX;
      return Math.min(days.length - 1, Math.floor(Math.max(0, Math.min(1, (cx - r.left) / r.width)) * days.length));
    }
    function scrub(e) { show(indexFrom(e)); }
    chart.addEventListener('mousemove', scrub);
    chart.addEventListener('touchstart', scrub, { passive: true });
    chart.addEventListener('touchmove', scrub, { passive: true });
    chart.addEventListener('mouseleave', function () { show(null); });
    chart.addEventListener('touchend', function () { show(null); });
  });
})();
"""
