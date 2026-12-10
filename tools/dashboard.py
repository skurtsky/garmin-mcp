# tools/dashboard.py
"""Server-rendered health dashboard — "Nocturne" design.

Gathers a live overview from the Garmin client and renders it as a single,
self-contained HTML page (inline CSS, no build step, no external requests —
the Phosphor icon font is embedded as a subsetted base64 woff2, and the small
amount of interactivity below is a handful of small inline `<script>` tags,
no CDN/library). Each request pulls fresh data server-side.

The four tabs (Today / Trends / Activity / Fitness) are all rendered into the
page on every load; switching tabs, the trend range (7d/14d/30d), and the
personal-records sport filter are pure CSS (`:checked` radio inputs driving
sibling visibility) — no JS is involved there.

Line/area trend charts and bar charts are touch/click-interactive: a small
inline JS module (`_CHART_JS`) reads each chart's data points off its markup
(a `data-points` JSON attribute on line charts, `data-date`/`data-value`
attributes on bar segments) and drives a shared tooltip + crosshair overlay
on mousemove/click/touch. The data itself stays server-rendered; JS only
handles pointer interaction.

The data-gathering entrypoint (`build_dashboard_data`) lazily imports the
underlying tool functions so that `render_dashboard_html` — a pure function of
a data dict — can be imported and exercised without a live Garmin session.
"""
import html
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

from tools.local_time import local_now, to_local, utc_offset_hours
from tools.navbar import ICON_LINKS, THEME_BOOT, render_nav_html
from tools import workout_steps
from tools.workout_detail import SHEET_DRAG_JS, WD_CSS, WD_JS

# Coming back to the app once the page is this old (seconds) refreshes it
# (see _APP_JS). 0 disables refreshing.
REFRESH_SECONDS = int(os.environ.get("DASHBOARD_REFRESH_SECONDS", "300"))

# The Trends tab's range toggle (7d/14d/30d) is backed by one get_trends() call
# fetched at this period; get_trends fetches its per-day metrics concurrently,
# but rhr/hrv/sleep_score/stress/training_load have no batch endpoint in the
# Garmin client, so each extra day still costs one more round-trip per metric.
# Defaults to 14d (2/3 of the toggle) rather than the full 30d/1m so a cold
# page load stays fast; bump to "1m" for the full 30d option if you don't mind
# the extra latency. Any of get_trends' periods works; only ranges <= the
# fetched window actually show a toggle button.
TREND_PERIOD = os.environ.get("DASHBOARD_TREND_PERIOD", "").strip() or "6m"

# CARTO's basemap tiles now need a free API key appended as ?key=...; without
# one every tile is a watermark PNG. The key is supplied at runtime only (never
# committed) via CARTO_BASEMAPS_API_KEY and injected into the tile URL below.
_CARTO_TILE_URL = "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png"


def map_tile_url() -> str:
    """Route-map tile URL template, with ?key= appended when a CARTO key is set.

    Read per call so the env var can change without re-importing. Unset/blank
    leaves the URL untouched (watermarked tiles, as before). The key is
    URL-encoded and never logged.
    """
    key = os.environ.get("CARTO_BASEMAPS_API_KEY", "").strip()
    if not key:
        return _CARTO_TILE_URL
    return f"{_CARTO_TILE_URL}?{urlencode({'key': key})}"


_TREND_METRICS = ["rhr", "hrv", "sleep_score", "stress", "steps", "training_load"]

logger = logging.getLogger(__name__)

# ── PER-SECTION CACHE WITH TIERED TTLS ──────────────────────────────────────
# Each dashboard section has its own TTL based on how often its underlying
# Garmin data actually changes.  Stale entries are served immediately while a
# background thread refreshes them (stale-while-revalidate).

_SECTION_CACHE_TTLS: dict[str, int] = {
    "readiness":        120,
    "health":           120,
    "sleep":            300,
    "training":         120,
    "training_status":  300,
    "training_status_daily_history": 300,
    "activities":       300,
    "week":             300,
    "trends":           900,
    "personal_records": 3600,
    "active_goals":     1800,
    "athlete":          3600,
    "last_sync":        120,
    "gear_status":      60,
}

# A past week's activities are effectively immutable (issue 85 — Activity
# tab week navigation), so once fetched they're cached generously — a
# separate key per week_offset (see _activity_week_cache_key), never
# confused with "week" (always the *current*, still-accumulating week).
_ACTIVITY_WEEK_TTL = 3600

# For past weeks: when activities last changed (db.get_activities_changed_at)
# as of each cached copy — a copy older than the latest add/remove is redone.
_past_week_stamps: dict[str, str | None] = {}

# (timestamp, value, error_message) per section key
_section_cache: dict[str, tuple[float, object, str | None]] = {}
_section_cache_lock = threading.Lock()
_refresh_in_progress: set[str] = set()
_bg_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="cache-refresh")


_PER_DAY_SECTIONS = ("readiness", "health", "sleep", "training")


def _drop_mismatched_sleep(data: dict) -> None:
    """One sleep source per date (issue 168): a sleep payload that names a
    different night than the day being shown is dropped rather than rendered,
    so no card can show sleep / HRV that disagrees with Readiness."""
    sleep = data.get("sleep")
    if isinstance(sleep, dict) and sleep.get("date") and str(sleep["date"])[:10] != data.get("date"):
        logger.warning("Dropping sleep payload for %s; Today is showing %s", sleep["date"], data.get("date"))
        data["sleep"] = None
        data["sleep_err"] = "sleep data is for a different night"


def _activity_week_cache_key(week_offset: int) -> str:
    return "week" if week_offset == 0 else f"week@offset={week_offset}"


def _clear_section_cache():
    """Drop all cached sections. Used by tests."""
    with _section_cache_lock:
        _section_cache.clear()
        _past_week_stamps.clear()
        _refresh_in_progress.clear()


def _tz_offset_hours() -> float:
    """The athlete's current offset from UTC in hours (see tools.local_time)."""
    return utc_offset_hours()


def _local_now() -> datetime:
    """Current time in the athlete's local zone."""
    return local_now()


VIEW_HISTORY_DAYS = 365   # how far back the Today tab's date picker goes


def parse_view_day(value) -> date | None:
    """The Today tab's ?date= as a past day to view, or None for today —
    which is also what a bad, future or over-a-year-old value means."""
    try:
        day = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    today = _local_now().date()
    return day if today - timedelta(days=VIEW_HISTORY_DAYS) <= day < today else None


def _safe(fn, *args, **kwargs):
    """Run a data fetch, returning (result, error_message). Never raises."""
    try:
        return fn(*args, **kwargs), None
    except Exception as e:  # noqa: BLE001 — a failed section must not break the page
        return None, f"{type(e).__name__}: {e}"


@contextmanager
def _timed(label: str):
    """Log how long one dashboard-data section took. Diagnostic only — logs
    at INFO so it shows up in normal server logs without extra config,
    letting a slow page load be traced to a specific section (DB query vs.
    a live Garmin call vs. something else) instead of guessed at."""
    t0 = time.monotonic()
    try:
        yield
    finally:
        logger.info("dashboard timing: %-24s %6.0fms", label, (time.monotonic() - t0) * 1000)


def _fetch_last_sync() -> dict:
    """Last device-sync info from Garmin (upload time + device name).

    Kept as a module-level helper so it can be patched in tests and so the
    live client import stays lazy. Only used by the live-Garmin fallback
    path (build_dashboard_data) — the DB path uses _fetch_last_sync_from_db.
    """
    from garmin_client import get_client

    info = get_client().get_device_last_used() or {}
    return {
        "device_name": info.get("lastUsedDeviceName"),
        "upload_time": info.get("lastUsedDeviceUploadTime"),
    }


def _fetch_last_sync_from_db() -> dict | None:
    """The most recent sync_garmin.py run, from Postgres's own sync_state
    table — not a live Garmin lookup. Returns None if the sync job has never
    recorded a run, same as the live version returning nothing to show.

    ``upload_time`` is epoch milliseconds, matching the shape the live
    Garmin device-upload lookup returns, so the same rendering helpers
    (_fmt_sync_time / _sync_time_utc_iso) handle either source unchanged.
    """
    import db

    rows = [r for r in db.get_sync_state().values() if r.get("last_sync_time")]
    if not rows:
        return None
    latest = max(r["last_sync_time"] for r in rows)
    return {"device_name": None, "upload_time": int(latest.timestamp() * 1000)}


def _fetch_parallel(tasks: dict) -> dict:
    """Run independent ``_safe()`` fetches concurrently.

    Each dashboard section is its own blocking network call (or, for trends/
    gear, a batch of them) with no dependency on any other section — running
    them one after another just adds up their latencies instead of
    overlapping them. ``tasks`` maps a result key to ``(fn, args, kwargs)``;
    returns a dict of the same keys to ``(result, error_message)`` pairs.
    """
    with ThreadPoolExecutor(max_workers=len(tasks) or 1) as pool:
        futures = {
            key: pool.submit(_safe, fn, *args, **kwargs)
            for key, (fn, args, kwargs) in tasks.items()
        }
        return {key: future.result() for key, future in futures.items()}


def _get_cached(key: str, ttl: int | None = None) -> tuple[object | None, str | None, bool]:
    """Return (value, error, is_fresh). value is None when nothing is cached.

    ``ttl`` overrides the section's usual TTL — used for the Activity tab's
    per-week-offset cache entries (see ``_activity_week_cache_key``), which
    aren't in ``_SECTION_CACHE_TTLS`` since their key is dynamic.
    """
    with _section_cache_lock:
        entry = _section_cache.get(key)
        if entry is None:
            return None, None, False
        ts, value, err = entry
        # per-day keys look like "sleep:2026-12-02" — the TTL is the section's
        ttl = ttl if ttl is not None else _SECTION_CACHE_TTLS.get(key.split(":", 1)[0], 120)
        return value, err, (time.monotonic() - ts) < ttl


def _set_cached(key: str, value, err: str | None = None):
    with _section_cache_lock:
        _section_cache[key] = (time.monotonic(), value, err)


def _refresh_section(key: str, fn, args, kwargs):
    """Background-refresh one section. Skips if already refreshing."""
    with _section_cache_lock:
        if key in _refresh_in_progress:
            return
        _refresh_in_progress.add(key)
    try:
        value, err = _safe(fn, *args, **kwargs)
        _set_cached(key, value, err)
    finally:
        with _section_cache_lock:
            _refresh_in_progress.discard(key)


def _build_trends_from_db(rows: list[dict], days: int) -> dict:
    """Reshape daily_metrics DB rows into the format _panel_trends expects."""
    metrics: dict[str, dict] = {}
    key_map = {
        "rhr": ("resting_hr", "bpm"),
        "hrv": ("hrv", "ms"),
        "sleep_score": ("sleep_score", "score"),
        "stress": ("stress", "level"),
        "steps": ("steps", "steps"),
        "training_load": ("training_load", "load"),
    }
    for key, (col, unit) in key_map.items():
        daily = [
            {"date": str(r["metric_date"]), "value": r.get(col)}
            for r in rows
        ]
        metrics[key] = {"unit": unit, "daily": daily}
    return {"period": TREND_PERIOD, "days": days, "metrics": metrics}


def _weeks_before_current(day: date, today: date) -> int:
    """How many weeks the Monday-to-Sunday week holding ``day`` is before
    the current one (the week_offset the weekly summaries take)."""
    return max(0, ((today - timedelta(days=today.weekday())) - (day - timedelta(days=day.weekday()))).days // 7)


def _past_week_from_db(week_offset: int) -> tuple[dict | None, str | None]:
    """One closed week's summary from PostgreSQL, via the per-offset cache.

    A past week's activities rarely change, so a week already viewed costs
    only a one-row lookup (issue 85) — unless the sync has added or removed
    an activity since it was cached (a backfill, or one deleted in Garmin
    Connect), which redoes it.
    """
    from tools.activities import get_weekly_summary_from_db
    cache_key = _activity_week_cache_key(week_offset)
    stamp = _activities_changed_at()
    cached_value, cached_err, is_fresh = _get_cached(cache_key, _ACTIVITY_WEEK_TTL)
    with _section_cache_lock:
        same_data = _past_week_stamps.get(cache_key) == stamp
    if is_fresh and same_data and (cached_value is not None or cached_err is not None):
        logger.info("dashboard timing: weekly_summary(offset=%s) served from cache", week_offset)
        return cached_value, cached_err
    with _timed(f"weekly_summary(offset={week_offset})"):
        value, err = _safe(get_weekly_summary_from_db, week_offset)
    _set_cached(cache_key, value, err)
    with _section_cache_lock:
        _past_week_stamps[cache_key] = stamp
    return value, err


def _activities_changed_at() -> str | None:
    import db
    try:
        return db.get_activities_changed_at()
    except Exception:  # noqa: BLE001 — without it, past weeks just keep their TTL
        logger.warning("Could not read when activities last changed", exc_info=True)
        return None


def _build_dashboard_data_from_db(week_offset: int = 0, day: date | None = None) -> dict | None:
    """Try to build dashboard data from PostgreSQL. Returns None if DB is
    empty or unavailable, signalling the caller to fall back to Garmin."""
    import db
    if not db.is_configured():
        return None

    _page_t0 = time.monotonic()
    try:
        now = _local_now()
        real_today = now.date()
        # The day the Today tab shows: today, or a past day picked in its
        # date picker, in which case everything "today" is as it was then.
        view = day or real_today
        today = view.isoformat()

        with _timed("today_metrics"):
            today_metrics = db.get_today_metrics(today)
        if today_metrics is None:
            return None  # DB has no data yet, fall back to Garmin

        # Trends: fetch 180 days from DB
        trend_start = (view - timedelta(days=179)).isoformat()
        with _timed("trend_metrics"):
            trend_rows = db.get_trend_metrics(trend_start, today)

        # Activities
        with _timed("recent_activities"):
            activities_rows = db.get_recent_activities(limit=20)
        activities = [r["summary"] for r in activities_rows if r.get("summary")]

        # Weekly summary: computed entirely from the activities table — no
        # live Garmin call. "week" is always the current week (feeds the
        # Today tab's load widget) and always freshly queried, since it's
        # still accumulating today. "activity_week" is whichever week the
        # Activity tab is browsing — the same object when week_offset is 0,
        # otherwise served from the same per-offset cache the live-Garmin
        # path uses (a closed week's activities don't change), so browsing
        # back to a week already viewed this session costs no DB round trip
        # at all rather than just a cheaper one (issue 85).
        from tools.activities import get_weekly_summary_from_db
        with _timed("weekly_summary(current)"):
            week_data, _ = _safe(get_weekly_summary_from_db, _weeks_before_current(view, real_today))
        if week_offset == 0 and not day:
            activity_week_data, activity_week_err = week_data, None
        elif week_offset == 0:   # a past day's week isn't the Activity tab's current week
            activity_week_data, activity_week_err = _safe(get_weekly_summary_from_db)
        else:
            activity_week_data, activity_week_err = _past_week_from_db(week_offset)

        # Profile, records, goals from DB
        with _timed("personal_records"):
            personal_records = db.get_personal_records_from_db()
        with _timed("athlete_profile"):
            athlete = db.get_athlete_profile_from_db()
        with _timed("active_goals"):
            active_goals = db.get_active_goals_from_db()

        # last_sync: the sync job's own record of when it last ran (from
        # sync_state), not a live device-upload lookup.
        with _timed("last_sync"):
            last_sync, sync_err = _safe(_fetch_last_sync_from_db)

        # Gear is DB-backed when DATABASE_URL is configured; build_gear_status
        # falls back to Garmin only when the synced gear catalog is empty or
        # the app is running without PostgreSQL.
        from tools.gear_tracker import build_gear_status
        with _timed("gear_status"):
            gear_status, gear_err = _safe(build_gear_status)

        with _timed("training_plan"):
            plan, plan_err = _safe(_plan_context, view, athlete)
        with _timed("redesign"):
            redesign, _ = _safe(_redesign_data, view, plan, athlete, personal_records)

        logger.info("dashboard timing: TOTAL %6.0fms (week_offset=%s)",
                    (time.monotonic() - _page_t0) * 1000, week_offset)

        data = {
            "date": today,
            "today": real_today.isoformat(),
            "generated_at": now.strftime("%Y-%m-%d %H:%M"),
            "tz_offset_hours": _tz_offset_hours(),
            "readiness": today_metrics.get("readiness_data"),
            "readiness_err": None,
            "health": today_metrics.get("health_data"),
            "health_err": None,
            "sleep": today_metrics.get("sleep_data"),
            "sleep_err": None,
            "training": today_metrics.get("training_data"),
            "training_err": None,
            "training_status": today_metrics.get("training_status_data"),
            "training_status_err": None,
            "training_status_daily_history": _daily_training_status_history(trend_rows, view, 90),
            "training_status_daily_history_err": None,
            "activities": activities,
            "activities_err": None,
            "week": week_data,
            "week_err": None,
            "activity_week": activity_week_data,
            "activity_week_err": activity_week_err,
            "activity_week_offset": week_offset,
            "trends": _build_trends_from_db(trend_rows, len(trend_rows)),
            "trends_err": None,
            "personal_records": personal_records or {},
            "personal_records_err": None,
            "active_goals": active_goals or [],
            "active_goals_err": None,
            "athlete": athlete,
            "athlete_err": None,
            "last_sync": last_sync,
            "last_sync_err": sync_err,
            "gear_status": gear_status,
            "gear_status_err": gear_err,
            "plan": plan,
            "plan_err": plan_err,
            "redesign": redesign or {},
            **_activity_bundle(week_offset, activity_week_data, real_today),
        }
        _drop_mismatched_sleep(data)
        return data
    except Exception as e:
        logger.warning(f"DB read failed, falling back to Garmin: {e}")
        return None


def build_dashboard_data(week_offset: int = 0, day: date | None = None) -> dict:
    """Fetch every dashboard section from the Garmin client, concurrently.

    Each section is fetched independently and its failure is captured rather
    than raised, so one unavailable metric never blanks the whole page.

    ``week_offset`` (0 = current week, 1 = last week, …) selects which week
    the Activity tab shows (issue 85 — week navigation); it never affects the
    Today tab's own "this week" widget, which always reflects the current
    week via the "week" key.

    ``day`` (a past day, from the Today tab's date picker) shows the Today
    tab as it was that day; None is today.
    """
    # Try PostgreSQL first (fast — no Garmin API calls for cached data)
    db_data = _build_dashboard_data_from_db(week_offset, day)
    if db_data is not None:
        return db_data

    # Fall back to Garmin live calls with per-section caching
    # Imported lazily so render_dashboard_html stays importable without a
    # configured Garmin client.
    from tools.health import (
        get_daily_health,
        get_daily_readiness,
        get_sleep,
        get_training_readiness,
        get_training_status,
        get_training_status_daily_history,
    )
    from tools.activities import get_activities, get_weekly_summary
    from tools.trends import get_trends
    from tools.performance import get_personal_records
    from tools.profile import get_athlete_profile
    from tools.challenges import get_active_goals
    from tools.gear_tracker import build_gear_status

    now = _local_now()
    view = day or now.date()
    today = view.isoformat()

    tasks = {
        "readiness":        (get_daily_readiness, (today,), {}),
        "health":           (get_daily_health, (today,), {}),
        "sleep":            (get_sleep, (today,), {}),
        "training":         (get_training_readiness, (today,), {}),
        "training_status":  (get_training_status, (today,), {}),
        "training_status_daily_history": (get_training_status_daily_history, (), {}),
        "activities":       (get_activities, (), {"limit": 20}),
        "week":             (get_weekly_summary, (), {}),
        "trends":           (get_trends, (), {"period": TREND_PERIOD, "metrics": _TREND_METRICS}),
        "personal_records": (get_personal_records, (), {}),
        "active_goals":     (get_active_goals, (), {}),
        "athlete":          (get_athlete_profile, (), {}),
        "last_sync":        (_fetch_last_sync, (), {}),
        "gear_status":      (build_gear_status, (), {}),
    }
    # cache key per task — same as the data key for every section above,
    # except "activity_week" below, whose cache key is offset-specific (see
    # _activity_week_cache_key) so a different past week never serves stale
    # data cached under a different offset.
    cache_keys = {key: key for key in tasks}
    # The per-day sections are cached per *date*, today included: an undated
    # "sleep" entry survives midnight and stale-while-revalidate would serve
    # yesterday's (or an older night's) sleep / HRV on the first load of the
    # new day, disagreeing with the other cards (issue 168).
    for key in _PER_DAY_SECTIONS:
        cache_keys[key] = f"{key}:{today}"

    # The Activity tab's own week when browsing away from the current week
    # (issue 85). Folded into the same fetch batch below — not bolted on
    # afterward — so it overlaps with every other section's fetch instead of
    # adding its own serial round-trip on top of an already-parallel page
    # load (that stacking is what made the nav arrows feel slow).
    if week_offset:
        tasks["activity_week"] = (get_weekly_summary, (), {"week_offset": week_offset})
        cache_keys["activity_week"] = _activity_week_cache_key(week_offset)
    elif day:
        tasks["activity_week"] = (get_weekly_summary, (), {})
        cache_keys["activity_week"] = _activity_week_cache_key(0)
    if day:
        back = _weeks_before_current(view, now.date())
        if back:
            tasks["week"] = (get_weekly_summary, (), {"week_offset": back})
            cache_keys["week"] = _activity_week_cache_key(back)

    data = {
        "date": today,
        "today": now.date().isoformat(),
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "tz_offset_hours": _tz_offset_hours(),
    }

    # Serve cached values where available; schedule background refreshes for
    # stale ones.  Only sections with no cached value at all are fetched
    # synchronously (first load after a container restart).
    missing_tasks: dict = {}
    for key, (fn, args, kwargs) in tasks.items():
        cache_key = cache_keys[key]
        ttl = _ACTIVITY_WEEK_TTL if key == "activity_week" else None
        cached_value, cached_err, is_fresh = _get_cached(cache_key, ttl)
        if cached_value is not None or cached_err is not None:
            data[key] = cached_value
            data[f"{key}_err"] = cached_err
            if not is_fresh:
                _bg_executor.submit(_refresh_section, cache_key, fn, args, kwargs)
        else:
            missing_tasks[key] = (fn, args, kwargs)

    if missing_tasks:
        results = _fetch_parallel(missing_tasks)
        for key, (value, err) in results.items():
            data[key] = value
            data[f"{key}_err"] = err
            _set_cached(cache_keys[key], value, err)

    # The training plan lives in PostgreSQL only, so it's there even when
    # the Garmin data above came live.
    data["plan"], data["plan_err"] = _safe(_plan_context, view, data.get("athlete"))
    data["redesign"] = _safe(_redesign_data, view, data["plan"], data.get("athlete"),
                             data.get("personal_records"))[0] or {}

    if not week_offset and not day:
        data["activity_week"] = data.get("week")
        data["activity_week_err"] = data.get("week_err")
    data["activity_week_offset"] = week_offset
    data.update(_activity_bundle(week_offset, data.get("activity_week"), now.date()))

    _drop_mismatched_sleep(data)
    return data


def _plan_context(today: date, athlete: dict | None) -> dict | None:
    """The active training plan as the Today and Fitness screens show it
    (tools/plan_today.py), or None without one."""
    from tools.plan_today import build_plan_context
    return build_plan_context(today, athlete)


def _activity_bundle(week_offset: int, week: dict | None, today: date) -> dict:
    """What the Activity tab adds to a week (PostgreSQL only): the week
    before, for the changes, and the plan sessions / commutes / result
    chips (tools/dashboard_activity.py)."""
    import db
    out = {"activity_prev_week": None, "activity_extras": None}
    if not week or not db.is_configured():
        return out
    from tools import dashboard_activity
    with _timed(f"activity_bundle(offset={week_offset})"):
        out["activity_prev_week"], _ = _past_week_from_db(week_offset + 1)
        out["activity_extras"], _ = _safe(dashboard_activity.week_extras, str(week.get("week_start"))[:10],
                                          str(week.get("week_end"))[:10], week.get("activities") or [], today)
    return out


def _redesign_data(today: date, plan: dict | None, athlete: dict | None, records: dict | None) -> dict:
    """The goal race, fitness / fatigue, race predictions, threshold history
    and records progress (tools/dashboard_data.py) — PostgreSQL only."""
    from tools import dashboard_data
    return dashboard_data.build(today, plan, athlete, records)


def get_activity_week_data(week_offset: int = 0) -> dict:
    """Just what the Activity tab needs to render one week — the data behind
    its in-place week navigation (``/dashboard/activity-week``), which swaps
    the tab's panel without rebuilding the whole dashboard.

    PostgreSQL first, the same as the full page; live Garmin (through the
    same section cache) only when the DB isn't configured or its read fails.
    """
    import db
    week_offset = max(0, week_offset)
    value, err = None, "no data"
    if db.is_configured():
        if week_offset:
            value, err = _past_week_from_db(week_offset)
        else:
            from tools.activities import get_weekly_summary_from_db
            value, err = _safe(get_weekly_summary_from_db)
    if value is None:
        from tools.activities import get_weekly_summary
        cache_key = _activity_week_cache_key(week_offset)
        ttl = _ACTIVITY_WEEK_TTL if week_offset else None
        cached_value, cached_err, is_fresh = _get_cached(cache_key, ttl)
        if cached_value is not None and is_fresh:
            value, err = cached_value, cached_err
        else:
            value, err = _safe(get_weekly_summary, week_offset=week_offset)
            if value is not None:
                _set_cached(cache_key, value, err)
    today = _local_now().date()
    return {
        "date": today.isoformat(),
        "activity_week": value,
        "activity_week_err": err,
        "activity_week_offset": week_offset,
        **_activity_bundle(week_offset, value, today),
    }


def get_dashboard_data(week_offset: int = 0, day: date | None = None) -> dict:
    """Public entry point — returns a snapshot, warm or cold."""
    data = build_dashboard_data(week_offset, day)
    # Challenges aren't part of the cached section pipeline; a failure leaves
    # the section out rather than blanking Today.
    from tools import challenges_page
    data["challenges"], data["challenges_err"] = _safe(challenges_page.load_challenges)
    data["pinned_challenges"] = challenges_page.get_pinned()
    return data


# ── FORMATTING HELPERS ──────────────────────────────────────────────────────

_ENUM_LABELS = {
    "GOOD_SLEEP_LAST_NIGHT": "Good sleep last night",
    "DAY_STRESSFUL_AND_INTENSIVE_EXERCISE": "Stressful day with intensive exercise",
}


def _humanize(value):
    """Map a raw Garmin enum string to human-readable text.

    Known values use a lookup table; anything that looks enum-like
    (ALL_CAPS and/or underscore_separated) is converted to sentence case.
    Already-readable phrases are returned unchanged.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return text
    if text in _ENUM_LABELS:
        return _ENUM_LABELS[text]
    letters = text.replace("_", "")
    if "_" in text or " " not in text or (letters.isalpha() and letters.isupper()):
        spaced = text.replace("_", " ").strip()
        return spaced[:1].upper() + spaced[1:].lower()
    return text


def _e(value) -> str:
    """HTML-escape a value for safe interpolation, mapping None to an em dash."""
    if value is None:
        return "&mdash;"
    return html.escape(str(value))


def _label(value) -> str:
    """Human-readable, HTML-escaped enum label ('—' when missing)."""
    human = _humanize(value)
    return html.escape(human) if human else "&mdash;"


def _num(value, suffix: str = "") -> str:
    """Render a numeric value with an optional suffix, or an em dash if missing."""
    if value is None:
        return "&mdash;"
    return f"{_e(value)}{html.escape(suffix)}"


def _trim(value: float, decimals: int = 2) -> str:
    """Fixed-point formatting with trailing zeros trimmed (19.20 -> 19.2)."""
    s = f"{value:.{decimals}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def _fmt_km(v):
    if v is None:
        return "&mdash;"
    # whole km from 100 up, at most one decimal below; never two
    return f"{_trim(v, 0 if abs(v) >= 100 else 1)} km"


def _fmt_dur(minutes):
    """Minutes as 'Xh YY' (>=60) or 'YY min'."""
    if minutes is None:
        return "&mdash;"
    total = round(minutes)
    h, m = divmod(total, 60)
    return f"{h}h{m:02d}" if h else f"{m} min"


def _fmt_hm_clock(hours: float):
    """Decimal hours as '<span>H<sub>h</sub>MM</span>' style pieces -> (h, mm)."""
    if hours is None:
        return None, None
    total_min = round(hours * 60)
    h, m = divmod(total_min, 60)
    return h, m


def _short_date(iso_date):
    """'2026-08-13...' -> '13 Aug'."""
    if not iso_date:
        return None
    try:
        d = date.fromisoformat(str(iso_date)[:10])
        return f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return None


def _mon_day(iso_date):
    """'2026-08-13...' -> 'Aug 13' (training-status widget's "Since ..." caption)."""
    if not iso_date:
        return None
    try:
        d = date.fromisoformat(str(iso_date)[:10])
        return f"{d.strftime('%b')} {d.day}"
    except ValueError:
        return None


def _mon_day_short(iso_date):
    """'2026-09-19...' -> '19 Sep' (the In Focus training-status strip)."""
    if not iso_date:
        return ""
    try:
        d = date.fromisoformat(str(iso_date)[:10])
        return f"{d.day} {d.strftime('%b')}"
    except ValueError:
        return ""


def _full_date(value):
    """A date-ish string -> 'Aug 13, 2026'; passthrough on parse failure."""
    if not value:
        return "&mdash;"
    text = str(value)[:10]
    try:
        d = date.fromisoformat(text)
        return f"{d.strftime('%b')} {d.day}, {d.year}"
    except ValueError:
        return _e(text)


def _month_year(value):
    """A date-ish string -> 'Aug 2026'; passthrough on parse failure."""
    if not value:
        return "&mdash;"
    text = str(value)[:10]
    try:
        d = date.fromisoformat(text)
        return d.strftime("%b %Y")
    except ValueError:
        return _e(text)


def _format_week_range(start: str, end: str) -> str:
    """'2026-08-17', '2026-08-23' -> 'Aug 17 – Aug 23, 2026' (the Activity
    tab's date-range indicator — issue 85). Spans a year boundary or a
    truncated/missing date gracefully."""
    try:
        s = date.fromisoformat(start)
        e = date.fromisoformat(end)
    except (ValueError, TypeError):
        return ""
    if s.year != e.year:
        return f"{s.strftime('%b')} {s.day}, {s.year} – {e.strftime('%b')} {e.day}, {e.year}"
    if s.month == e.month:
        return f"{s.strftime('%b')} {s.day}–{e.day}, {e.year}"
    return f"{s.strftime('%b')} {s.day} – {e.strftime('%b')} {e.day}, {e.year}"


# ── SPORT ICON / TINT ───────────────────────────────────────────────────────
# (Phosphor glyph, tint colour) per Garmin activity typeKey. The glyph is a
# PUA codepoint into the embedded subsetted Phosphor font (see _ICON_CSS).

_RUN = ""
_BIKE = ""
_SWIM = ""
_WALK = ""
_MOUNTAIN = ""
_BARBELL = ""
_LOTUS = ""
_BOAT = ""
_MEDAL = ""
_PULSE = ""
_WRENCH = ""
_HEARTBEAT = ""
_SPORT_STYLE = {
    "running": (_RUN, "#e2734a"), "trail_running": (_RUN, "#e2734a"),
    "treadmill_running": (_RUN, "#e2734a"), "track_running": (_RUN, "#e2734a"),
    "indoor_running": (_RUN, "#e2734a"),
    "road_biking": (_BIKE, "#4fae72"), "cycling": (_BIKE, "#4fae72"),
    "indoor_cycling": (_BIKE, "#4fae72"), "mountain_biking": (_BIKE, "#4fae72"),
    "gravel_cycling": (_BIKE, "#4fae72"), "virtual_ride": (_BIKE, "#4fae72"),
    "lap_swimming": (_SWIM, "#4aa7d8"), "open_water_swimming": (_SWIM, "#4aa7d8"),
    "swimming": (_SWIM, "#4aa7d8"),
    "walking": (_WALK, "#9397ab"), "hiking": (_MOUNTAIN, "#9397ab"),
    "strength_training": (_BARBELL, "#a07fe0"), "yoga": (_LOTUS, "#7fc9b0"),
    "cardio": (_PULSE, "#d9a441"), "rowing": (_BOAT, "#4aa7d8"),
    "indoor_rowing": (_BOAT, "#4aa7d8"), "elliptical": (_PULSE, "#d9a441"),
    "multi_sport": (_MEDAL, "var(--color-accent)"),
}
_DEFAULT_SPORT_STYLE = (_PULSE, "var(--color-neutral-500)")


def _sport_style(sport):
    return _SPORT_STYLE.get(str(sport or "").lower(), _DEFAULT_SPORT_STYLE)


def _sport_label(sport):
    return html.escape(str(sport or "activity").replace("_", " ").title())


def _activity_big_stat(a: dict) -> tuple[str, str]:
    """(headline, sub) for an activity row — distance for most sports, duration
    for sports Garmin doesn't report distance for (strength, yoga, ...)."""
    if a.get("distance_km"):
        return _fmt_km(a["distance_km"]), _fmt_dur(a.get("duration_min"))
    return _fmt_dur(a.get("duration_min")), _sport_label(a.get("type"))


# ── SPARKLINE / CHART GEOMETRY ──────────────────────────────────────────────

def _fill_gaps(vals: list):
    """Forward/back-fill None gaps in a numeric series so a path stays continuous.
    Returns None if every value is missing."""
    present = [v for v in vals if v is not None]
    if not present:
        return None
    filled, last = [], present[0]
    for v in vals:
        if v is not None:
            last = v
        filled.append(last)
    return filled


def _spark(vals: list, w: int = 300, h: int = 78, p: int = 9):
    """Line/area SVG path geometry for a numeric series. Mirrors the design's
    JS spark() helper. Returns None if there's nothing to draw."""
    filled = _fill_gaps(vals)
    if filled is None or len(filled) < 2:
        return None
    vmin, vmax = min(filled), max(filled)
    span = (vmax - vmin) or 1
    n = len(filled)

    def sx(i):
        return w / 2 if n == 1 else p + i * (w - 2 * p) / (n - 1)

    def sy(v):
        return h - p - ((v - vmin) / span) * (h - 2 * p)

    pts = [(sx(i), sy(v)) for i, v in enumerate(filled)]
    line = " ".join(f"{'L' if i else 'M'}{x:.1f} {y:.1f}" for i, (x, y) in enumerate(pts))
    area = f"{line} L{pts[-1][0]:.1f} {h} L{pts[0][0]:.1f} {h} Z"
    avg = sum(filled) / n
    return {
        "line": line, "area": area, "min": vmin, "max": vmax, "avg": avg,
        "avgY": round(sy(avg), 1), "last": filled[-1], "first": filled[0],
        "points": [(round(x, 2), round(y, 2)) for x, y in pts],
    }


def _chart(series: dict, label: str, unit: str, lower_better: bool, days: int,
           big: bool = False, stroke: str | None = None, fill: str | None = None,
           chart_id: str | None = None):
    """A Trends-tab metric card's display values, sliced to the trailing `days`."""
    daily = (series or {}).get("daily") or []
    sliced = daily[-days:]
    vals = [p.get("value") for p in sliced]
    s = _spark(vals)
    if s is None:
        return None

    # Compare this period's average to the previous period's average.
    prev_sliced = daily[-(2 * days):-days] if len(daily) >= 2 * days else []
    prev_vals = [p.get("value") for p in prev_sliced if p.get("value") is not None]
    if prev_vals:
        prev_avg = sum(prev_vals) / len(prev_vals)
        delta = s["avg"] - prev_avg
        good = delta <= 0 if lower_better else delta >= 0
    else:
        delta = None
        good = True

    f = (lambda v: f"{round(v):,}") if big else (lambda v: str(round(v)))
    filled = _fill_gaps(vals)
    unit_suffix = f" {unit}" if unit else ""
    points = [
        {"x": x, "y": y, "d": _short_date(sliced[i].get("date")) or "",
         "v": f"{f(filled[i])}{unit_suffix}", "n": f(filled[i])}
        for i, (x, y) in enumerate(s["points"])
    ]
    delta_str = f"{'+' if delta > 0 else ''}{f(delta)}" if delta is not None else ""
    return {
        "label": label, "unit": unit,
        "value": f(s["avg"]), "current": f(s["last"]), "avg": f(s["avg"]),
        "lo": f(s["min"]), "hi": f(s["max"]),
        "d0": _short_date(sliced[0].get("date")) or "", "d1": _short_date(sliced[-1].get("date")) or "",
        "delta": delta_str,
        "avgY": s["avgY"], "line": s["line"], "area": s["area"],
        "stroke": stroke or "var(--color-accent)", "fill": fill or "url(#gArea)",
        "deltaColor": "#7fc9b0" if good else "#cf8a80",
        "id": chart_id or "",
        "points_json": html.escape(json.dumps(points), quote=True),
    }


# ── ICON FONT (Phosphor, subsetted to the glyphs this page uses) ───────────

_PHOSPHOR_WOFF2_B64 = (
    "d09GMgABAAAAAA5wAA0AAAAAGhgAAA4fAAIZmgAAAAAAAAAAAAAAAAAAAAAAAAAAGxAcGgZgAIFMEQgKrWCmRQE2AiQDLAssAAQgBQYHIBtuFVGUjlYN4IuEbIpi9nJXPtQRvxpI47J5i7gU7C4bPBkhyaxR/Jy/96K8IMFTTUgqQawvDoWHaBALYknNkYonFVE6BWpGzUnFlFT54lT0B76X3Z7IBJOz2Q+i8IsisCmu3g3lWU3b02QNBF2A31PyTb5akAdw4Jt7VY9KVybbGbQDlbFkw7S4xzcvzVqDoJ8OANw7+39zpU1270qgurJARldW6Cox9+dmNzPZLHByROyKKJHkIubKJE/IGtHny0LJ2jYkcrpG0ZbeacD/Q5zWJYKH/gsEAoCGK9xxIWFh/SABGdpr5HAIUSfncJxkMXgAtYa6DmDR862R38EQF9R7E6M/68CfFo7daV+U8xFsFJiHLENnY1QgB+oTiWTcyMVROQiy/m+JdsAR41joOPyq4PWu12ffyN5Pfn+9tVtrRKuqVdNqaGVbZ7bu+W32nxanE0j/L0lGpOelo6RZnfd1Ku2U1PGXdvPaxUjeSZ5LnkgeSx5I7kvmSvr4zvU6AIILatuI0wkPrS8fxGWsEM5eS0vN3BGuW3ggoCgv18CHABxPeZ1yGCrkn4Za04SwKIvZTJtT4odi7FN8HHxtioAD3ert6u3a+9jYODg7uFxCd4NOSGqeqHzrXs5nW3na+wkzmc2OwAEEuvi7JPrY2XsHPBR2GGBRFJaIUdIs2gPQE3sP2hfoFl2XqIbaeEWtYZc87K2BxHK/ptVBChnsHQALNZdCU5Oin3UlZxZ2QMrcYViAXa07DHRV6FPV9D0AJb5ini6WXhDDO6l336F2BXr5ywvk16A21DH2oT1+TbSRBXfoPl9hFAVo1Q5MNOOiHV2Edq0RuBnHhANM30AcQx60eYIxZOALFYk4sSxNDN80D6hgQILRV0w7bQ9DxgaCwAIQZxNxjyYiQkaRGVWiO5wzSBcBAgNh1Y+gbMQQx1xzshrjIVSDt9U/UfjAOUO5zhPi1FGKmWLDEfCwP7vF3tA3ZYYQMKOotljL+8Dwzkx4G+YsLODvAfFqdipNA32fkfUJS5z+ja8v+wLj5lKBcmnjApo76455NqPyKgJK+U2o96xtxMQVMX6nU/4VxS8Mxc1h6heANDrhhCXVHP1qFBWGukWikCjm5MzT//AZ4dw/kIz2T/zoyV/9gcYkIwRpYzIbPzo5G4MJtBOQCHrxBIccyWIQhDvMUWDqOvNEwme+IhOC/RSPSv+EkKPzhxA1hro9cMYRh00pKFtW+GNWfV6iP9S2LGtXbImnddy++OwLpjAbX5TuCBsg3FxwA0N071s3K2nsGx/NwIAj9b54dEpBJSkzpKbKRWRC7HYqIsQ3p4u7isZFUV7vd/NrV56BSCAC6jR8195i4hvH2CO3Ldk0PHvot4dIb7a+dTNd+n8xeZOSb4sEj1wz4QMUUDHkV4fKvlNy+3t3ARyALKKCnTdKLKvkkYQ7G3YGFmx86aKvSbibPw46BPUPJQZCt9kQi5CDjv3UI3IYNwX0jeBf3CC89cyKz/VvX7/IbfYFdaoYAGsg+lRx2DSCPyq6k78ZZ/dhFq146RyVfK05Uyya+M7NOrKW7qsAumaTscbw+m/orm8gmP4emRBh2hAUGlN+Sb1gvwLiazmVCwlZuACV7vJnoP2JDJ4D23mUbUha0XHaHqrWQJJUbVnRyuO3RQaI8K+J9A6Bi2mnh46ICe1u4lqiJ6dA2sUCoGhlCrSgCvp2g/SP6D9D/1af7h/6imc3a7jQVzHhjFr+9JCrKE7T6CEOQwo7iulLwni4RDt+6GX/O/aaI/+Xfkbph3QPwbRgPG+kMloFglhhs2zTY3tFLyM2bh6V28s4Ys0WSIL//N6LogTpLXMBo1PsFhuGWBNVVUMZK9JvS8IxWc2ySr4fEtIgnD+wZQvq9j+UTi/Bcm+kiFSru+aCPiamCse//x6X9eKyjQMsYLOV5cj53+3xovmO7b3H0TOP2xq8jBowY38w9Qaq9BPOMBhT9PhAGA7b1KX48m7O7mFCfdWOgglDwEG90mWLe0mmWZlm2cI/sDTHxz+JJSaBnY/EyOrkFN2dYFwXrF2CEWO/OuxUiXancAf1RT32rWF5M2aJ6QJ7PlVC9YudvZa8fJ2UXwZ1LIeFh4ngDqQlix5OxSd3xL+N0AmOldgG63RYxbPmnRJx/mBaRVEbbciqv9bXA+dg1Y28h1i67/OjNGd29ANYKEe6+QWEv+trW2kNcZFoTi/aO4SQZc6CNy82igghzB9Yo21oaOfqWg2m9Hm7tHdYzKTdw7PB4U3X6Cp0ZtHE7iZ3w9CVodqvLgAol9+15G2RtZ3uV9qWhVkesiqDGUB/SyPvyib/XwuRUQCmepBUmrBJINiUACCr0gUvvJf88mttZqF2oBocZU1XHYGA6SaaBCCE+oshDpmtQ2IHsLInZunKHHbHu03GNk6bDOJspS/XwM5uHevNFljqnUFFMwhuq1WWKYYBTEKrl8MbjLu6l9nI5y1lyG97/7jJHOS7e7oLKvLhbImqeHVhiWPUQGptmHwvUucmPRIKHyWh76oUVAPAEr3H7PZb62MG9OjY0ceLYc7djY8PjWZA8Si3gBxA4O4Uh8oYMiSjsUwfqfumEQsioWgIX1I5kekR6VPH/vp19uXu61T1lGotc0jg7uXGN6jwWqkvjL5tlwVUc7nVAeidEJgYuH4uW86WDWKiQ+Pj755jAM1dt9jYsePc3MaNjW84a5UbADmUOWyOd6sN0mXVLITMt0eI9kSy3RK7bYaGYuEtrbnJbP7+LS3t2/crQFNzWl7ivMUkEjDacXtFkH3Fe7WsFxehXRDZlDg/D6m36D4FmZlJmuhoTVK8oqAPCRNgOnVWVn5Fs2hJ6mkAhMAr3JPneIeE5PpEUvXFYVNs14WSsDCJ8LptSliIhL4XbPEVFfF3EX2jgbJbWAoKa2wlIhsbzuP5lhXJhsbGD6S3viQ8B7L0/tC4IVm/cvNzcXJsVe+hpUU5RgnWYhNLeyo0MVmJSW/vq9Vv7iUl9YxRw4H6+jRLnxIQeqIFPauflIYdIG2MN1fIJcfpsrp8iS/XwsHnGRu06rj2GKURiTSj0E4d141UzXov5li4vpI8Mo8u28ERcr0LfMTnwkqImnXhCjlYnjG5UlehXecVGupRjHAC4+RNHCFPyGrIrxcILl//oXYEWU8ndSUUgc677IMp97unugIL9ovWZYezAyafO+vhgioy06+R7E7IsuLL4HqxIOppQZIy0eFg2b9vy24m09OnJpPl9t/cCodjaFLB0x07zNrDFBKvBPuxQF3h2tuEDxpFRyjSlU5u5Hy4nhw7oGc5uehShC0hcx1Z7FPLscDF49xrCjI0oNAoM0qrqqSPtbBwCkajRltQGEdhqFtHjAiQ/DeSA9b1lekiSiT9KLYqo/2+VdTTMyU/p1Hn2QhVzt8tKkzLnBteV9cla+mGH2Seqyg1t6ZPGgL/TxzV/4dbj2R/yQQyZnXnkO2ru6Xt2eNPUr/w3AWRJ66HZDr/6afYqs2dsyLbsM4AoDSKpeLE0VcGdtR3SRJ98/s4OzYLAMxmdXq6+s7QVNs7JHYYKORRXZeKJ3QJGi/NDD8vZUO9DI4D4jrDuHQLerbYwUPidDnZDwlD7tF0imLgoEAQ4iKzUXsp16IcCQVkCmZGaRLKI/tfGpkwR0OYjfzk5xEOLYC4qaHCgxWxdKZ6VtkqGrJeHHcvN7p+GrDIGhYXF3Zn6KsbfE74DBSCiqYoA8XKMcoW3o4k1tl2ksY2AHDPKQYOysubM1uVLgAAO3clB1aucNoOq9WNl4wavSz+TNAsldzij3IVBp6wPAGGCnmQrnfQZaNysbwyK345/1+hPB/7srPNLhs39stQLpKbs5ilfMGFRPyxMr9c4B7gxl/WA+asxXKj8nLvIG1wudyQ2yh0kz8SA7eiVPHDhyd5/PTOY2cFg6AXYX8lvQASavJLEI8anZenuDBs5pEji7MUK/5NkKUWF/d7ZgLMVsptztfAHmXwGNOa2c5+9YTlg/KHCQHAgWb47QlFM1Xdv9G4qOXmBKCmiebwvfDon3WSeIb8xFEwG78k6vhGBsyUJaOi4oXxAut20/a1lfGFYxdo4/kRV75lEgvZxjqOxisR3Wy+daxB5dFxPeNWFLSx3rlUBOUsyIVCG4kSKJll+SAAvlXdSO0THPyYK2Y5HFYM8Ojma8aaIU0FhYo/csOKFSvihhjiawMHxQ72wSP4rBnaVc8hI55WTbJ7+hm1XnsXYMDeA+GT7V5e9kmky99eEq6b3M1GovD85aTuVkX9ye3SaS1C5zc9rmrczVOxUMHhqBsjovPzo+8IQVCDNDvgrwB3OYgbrPWJxndfNduqiItaZTx/jhrYdHq/6qIQwFUAgouJ2NfcRA08d964lY1SFDTvoE0mXt72bZSyv0jUX0lt284gVqHf1WfZJLygXrEqrlrBRm0FrGvel3j4INIROQ0AE0F/p2uNvtVQqgOA0R/2yqqqbDCuaikD1a/bLnu4r5x98SJzkA8gQnuxMgB4h37uOF1x8mT3urqs3d3r759HX768fqxX5qhBWTQpBmDMHNsirtb1FdUphjzb6s0B/DN9HQW6qf9EnfjM1NWleHik3Dkz1hMHshVNigkTpE2K7LZb2oFG48DaW208J0XjB5vXXLvMu622dkyLk2ljYts4LWOYqM8Cq3HImPDv06wnGP8RDDPCnzlhnXZEMeBnyQRUu7WrwtinZo/oj0IXblTl6xDXNc+695t+PgjrdHDB2QVACCon/snRiBwSdx9/EUnsFhZ22KkFtbehATLIMBlpoyiA9QlD2OaLVxAeksJl3/ngAAAA"
)

_ICON_CSS = (
    "@font-face{font-family:'PhosphorSub';font-weight:400;font-style:normal;"
    f"src:url(data:font/woff2;base64,{_PHOSPHOR_WOFF2_B64}) format('woff2')}}"
    ".ph{font-family:'PhosphorSub';font-style:normal;speak:never;font-variant:normal;"
    "text-transform:none;line-height:1;-webkit-font-smoothing:antialiased}"
)


# ── DASHBOARD DATA SHAPING (build_dashboard_data() -> display-ready values) ─

_READINESS_COLORS = {
    "PRIME": "#4fae72", "HIGH": "#4fae72", "GOOD": "#4fae72",
    "MODERATE": "#d9a441", "FAIR": "#d9a441", "LOW": "#cf5a4e", "POOR": "#cf5a4e",
}


def _readiness_color(level):
    return _READINESS_COLORS.get(str(level or "").upper(), "var(--color-accent)")


# Garmin's trainingStatusFeedbackPhrase (e.g. "PRODUCTIVE_2") — (label, colour)
# per status. Colours follow the Garmin Connect app's own palette (issue 92).
_TRAINING_STATUS_INFO = {
    "PEAKING":      ("Peaking", "#9184d9"),        # purple
    "PRODUCTIVE":   ("Productive", "#4fae72"),     # green
    "MAINTAINING":  ("Maintaining", "#d9c23e"),    # yellow
    "STRAINED":     ("Strained", "#d9689a"),       # pink
    "UNPRODUCTIVE": ("Unproductive", "#e2734a"),   # orange
    "OVERREACHING": ("Overreaching", "#cf5a4e"),   # red
    "RECOVERY":     ("Recovery", "#4aa7d8"),       # blue
    "DETRAINING":   ("Detraining", "#9397ab"),     # gray
    "NO_STATUS":    ("No Status", "var(--color-neutral-500)"),
    "PAUSED":       ("Paused", "var(--color-neutral-600)"),
}
_DEFAULT_TRAINING_STATUS = _TRAINING_STATUS_INFO["NO_STATUS"]

# Small stroke icons (trend up/down/flat, pause, help) representing each
# training-status category — shown both in the widget's header kicker and,
# tinted to the status colour, in the badge next to the status name.
_TREND_UP_ICON = ('<polyline points="23 6 13.5 15.5 8.5 10.5 1 18"></polyline>'
                  '<polyline points="17 6 23 6 23 12"></polyline>')
_TREND_DOWN_ICON = ('<polyline points="23 18 13.5 8.5 8.5 13.5 1 6"></polyline>'
                    '<polyline points="17 18 23 18 23 12"></polyline>')
_TREND_FLAT_ICON = '<line x1="3" y1="12" x2="21" y2="12"></line>'
_PAUSE_ICON = '<rect x="6" y="4" width="4" height="16" rx="1"></rect><rect x="14" y="4" width="4" height="16" rx="1"></rect>'
_HELP_ICON = ('<circle cx="12" cy="12" r="10"></circle>'
             '<path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path>'
             '<line x1="12" y1="17.01" x2="12.01" y2="17.01"></line>')

_TRAINING_STATUS_ICON = {
    "PEAKING": _TREND_UP_ICON, "PRODUCTIVE": _TREND_UP_ICON,
    "MAINTAINING": _TREND_FLAT_ICON, "RECOVERY": _TREND_FLAT_ICON,
    "STRAINED": _TREND_DOWN_ICON, "UNPRODUCTIVE": _TREND_DOWN_ICON,
    "OVERREACHING": _TREND_DOWN_ICON, "DETRAINING": _TREND_DOWN_ICON,
    "PAUSED": _PAUSE_ICON, "NO_STATUS": _HELP_ICON,
}


def _stroke_icon(inner: str, size: int = 18) -> str:
    return (f'<svg viewBox="0 0 24 24" width="{size}" height="{size}" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{inner}</svg>')


def _training_status_key(raw) -> str | None:
    """Normalize a raw trainingStatusFeedbackPhrase ('PRODUCTIVE_2', 'no status')
    to its lookup key ('PRODUCTIVE', 'NO_STATUS')."""
    if not raw:
        return None
    parts = str(raw).strip().upper().replace("-", "_").replace(" ", "_").split("_")
    if len(parts) > 1 and parts[-1].isdigit():
        parts = parts[:-1]
    key = "_".join(p for p in parts if p)
    return key or None


def _training_status_info(raw) -> tuple[str, str]:
    """(label, colour) for a raw training-status phrase."""
    return _TRAINING_STATUS_INFO.get(_training_status_key(raw), _DEFAULT_TRAINING_STATUS)


def _training_status_icon(raw) -> str:
    """Inner SVG markup (trend up/down/flat, pause, or help) for a raw
    training-status phrase — pass to _stroke_icon() to render."""
    return _TRAINING_STATUS_ICON.get(_training_status_key(raw), _HELP_ICON)


def _daily_training_status_history(rows: list[dict], today: date, days: int = 28) -> list[dict]:
    """Daily training-status snapshots for the trailing `days` days ending on
    `today` (oldest first), sliced from the trend rows already fetched for
    the Trends tab's wide date window — no second DB query. Powers the Today
    tab's training-status history bar (issue 92) and the Trends tab's, which
    follows that tab's range (up to 90 days)."""
    by_date: dict[date, str] = {}
    for r in rows:
        status = (r.get("training_status_data") or {}).get("status")
        if not status:
            continue
        d = r.get("metric_date")
        if not isinstance(d, date):
            try:
                d = date.fromisoformat(str(d)[:10])
            except ValueError:
                continue
        by_date[d] = status

    return [
        {"date": (today - timedelta(days=i)).isoformat(), "status": by_date.get(today - timedelta(days=i))}
        for i in range(days - 1, -1, -1)
    ]


def _training_status_day_segments(days_slice: list[dict], gap: bool) -> str:
    """One `.js-bar` colour segment per day. With `gap`, each segment is a
    small rounded, gapped block (short ranges); without, segments sit flush
    against each other inside a rounded, clipped strip so same-coloured runs
    blend seamlessly (longer ranges)."""
    segments = []
    for day in days_slice:
        seg_label, seg_color = _training_status_info(day.get("status"))
        tooltip_date = _short_date(day.get("date")) or day.get("date") or ""
        radius = "border-radius:4px;" if gap else ""
        segments.append(
            f'<div class="js-bar" data-date="{_e(tooltip_date)}" data-value="{_e(seg_label)}" '
            f'style="flex:1;height:22px;{radius}background:{seg_color}"></div>'
        )
    return "".join(segments)


_RANGE_LABELS = {30: "1 month", 90: "3 months"}


def _acwr_gauge_pct(acwr):
    if acwr is None:
        return None
    lo, hi = 0.5, 1.8
    return round(max(0.0, min(1.0, (acwr - lo) / (hi - lo))) * 100, 1)


# ── CSS ──────────────────────────────────────────────────────────────────────

_STYLE = """
:root {
  color-scheme: dark;
  --color-bg: #161826; --color-surface: #232532; --color-text: #e9e9ed;
  --color-accent: #9184d9; --color-accent-2: #a7a1db;
  --color-divider: color-mix(in srgb, #e9e9ed 16%, transparent);
  --color-neutral-100: #f3f5fe; --color-neutral-200: #e4e7f5; --color-neutral-300: #cfd3e5;
  --color-neutral-400: #b2b6ca; --color-neutral-500: #9397ab; --color-neutral-600: #75798c;
  --color-neutral-700: #595d6c; --color-neutral-800: #3f424d; --color-neutral-900: #292b31;
  --color-accent-100: #f5f4ff; --color-accent-200: #e7e5fe; --color-accent-300: #d2cefd;
  --color-accent-400: #b5abfc; --color-accent-500: #968ae0; --color-accent-600: #796cbf;
  --color-accent-700: #5d5294; --color-accent-800: #423a6a; --color-accent-900: #2b2741;
  --font-heading: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
  --font-body: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
  --radius-md: 8px;
  --shadow-sm: 0 0 0 1px #3f424d;
  --shadow-md: 0 0 0 1px #595d6c, 0 6px 18px rgba(0,0,0,0.55);
  --color-divider-soft: rgba(233,233,237,.07); --color-inset: #1b1d2a; --color-backdrop: rgba(10,11,16,.65); --color-danger: #e0736f;
}
html[data-theme=light] {
  color-scheme: light;
  --color-bg:#f4f4f8; --color-surface:#ffffff; --color-text:#1c1e2a; --color-accent:#6e61c2; --color-accent-2:#6e61c2;
  --color-divider:color-mix(in srgb,#1c1e2a 13%,transparent);
  --color-neutral-100:#1c1e2a; --color-neutral-200:#2a2d3b; --color-neutral-300:#3f424d; --color-neutral-400:#595d6c;
  --color-neutral-500:#6b6f82; --color-neutral-600:#8a8ea2; --color-neutral-700:#c3c7d8; --color-neutral-800:#e2e5f0; --color-neutral-900:#eef0f7;
  --color-accent-100:#2b2741; --color-accent-200:#423a6a; --color-accent-300:#5d5294; --color-accent-400:#6e61c2;
  --color-accent-500:#796cbf; --color-accent-600:#968ae0; --color-accent-700:#b5abfc; --color-accent-800:#e7e5fe; --color-accent-900:#f1f0ff;
  --shadow-sm:0 0 0 1px #e2e5f0; --shadow-md:0 0 0 1px #cfd3e5,0 6px 18px rgba(28,30,42,.10);
  --color-divider-soft:rgba(28,30,42,.08); --color-inset:#eef0f7; --color-backdrop:rgba(28,30,42,.35); --color-danger:#c4524d;
}
* { box-sizing: border-box; }
html { touch-action: manipulation; -webkit-text-size-adjust:100%; }
/* The sticky header's blurred backdrop extends up under the notch / Dynamic
   Island (black-translucent status bar), with its content pushed below it. */
@media (max-width: 899px) {
  .topbar { padding-top: env(safe-area-inset-top, 0px); }
}
body { margin:0; background:var(--color-bg); color:var(--color-text); font-family:var(--font-body);
       font-size:15px; line-height:1.5; }
h1,h2,h3,h4 { font-family:var(--font-heading); font-weight:500; margin:0; }
.card { display:flex; flex-direction:column; gap:8px; padding:12px; border-radius:var(--radius-md);
        background:var(--color-surface); }
.muted { color:var(--color-neutral-500); }
.kicker { font-size:11px; letter-spacing:.12em; text-transform:uppercase; color:var(--color-neutral-500); }
.section-title { font-size:11px; letter-spacing:.12em; text-transform:uppercase;
                  color:var(--color-neutral-500); margin-bottom:8px; }
.err { color:#cf8a80; font-size:12px; padding:12px; }

/* ── icon-only radio → pill toggle (tabs / range / PR filter) ── */
input.hide { position:absolute; opacity:0; width:0; height:0; pointer-events:none; }
.pillbar { display:inline-flex; gap:4px; padding:3px; border-radius:999px;
           border:1px solid var(--color-divider); }
.pillbar label { border:0; cursor:pointer; font:inherit; font-size:11px; padding:5px 13px;
                 border-radius:999px; color:var(--color-neutral-500); display:inline-flex;
                 align-items:center; gap:5px; }
.tabpanel, .range-set, .pr-group, .activity-filter-section { display:none; }
#tab-today:checked ~ .tabpanels .tp-today,
#tab-trends:checked ~ .tabpanels .tp-trends,
#tab-activity:checked ~ .tabpanels .tp-activity,
#tab-you:checked ~ .tabpanels .tp-you,
#tab-gear:checked ~ .tabpanels .tp-gear { display:flex; }
#range-7:checked ~ .range-body .rs-7,
#range-14:checked ~ .range-body .rs-14,
#range-30:checked ~ .range-body .rs-30,
#range-42:checked ~ .range-body .rs-42,
#range-90:checked ~ .range-body .rs-90 { display:grid; }
.tr-pane { display:none; grid-column:1/-1; }
#trtab-fitness:checked ~ .range-body .tr-pane-fitness { display:flex; flex-direction:column; }
#trtab-metrics:checked ~ .range-body .tr-pane-metrics { display:flex; flex-direction:column; gap:12px; }
.tr-cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:12px; }
@media (min-width: 900px) {
  .tr-cards:not(.tr-cards-fallback) { display:none; }
  /* desktop: the tabs become an underline row under the title / range line */
  .rangebar .trrange { order:2; }
  .rangebar .trtabs { order:3; flex:0 0 100%; gap:28px; padding:0; border:0; border-radius:0;
                      border-bottom:1px solid var(--color-divider); }
  .rangebar .trtabs label { font-size:13px; padding:10px 0 11px; border-radius:0; margin-bottom:-1px;
                            border-bottom:2px solid transparent; }
  #trtab-fitness:checked ~ .rangebar label[for=trtab-fitness],
  #trtab-metrics:checked ~ .rangebar label[for=trtab-metrics] {
    background:transparent !important; color:var(--color-text) !important; border-bottom-color:var(--color-accent); font-weight:500; }
}
#activity-filter-all:checked ~ .tabpanels .activity-filter-all,
#activity-filter-triathlon:checked ~ .tabpanels .activity-filter-triathlon,
#activity-filter-bike:checked ~ .tabpanels .activity-filter-bike,
#activity-filter-run:checked ~ .tabpanels .activity-filter-run,
#activity-filter-swim:checked ~ .tabpanels .activity-filter-swim,
#activity-filter-other:checked ~ .tabpanels .activity-filter-other { display:flex; }
#prf-all:checked ~ .pr-body .pr-group,
#prf-run:checked ~ .pr-body .pr-group.pr-running,
#prf-bike:checked ~ .pr-body .pr-group.pr-cycling,
#prf-swim:checked ~ .pr-body .pr-group.pr-swimming { display:block; }
#range-7:checked ~ .rangebar label[for=range-7],
#range-14:checked ~ .rangebar label[for=range-14],
#range-30:checked ~ .rangebar label[for=range-30],
#range-42:checked ~ .rangebar label[for=range-42],
#range-90:checked ~ .rangebar label[for=range-90],
#trtab-fitness:checked ~ .rangebar label[for=trtab-fitness],
#trtab-metrics:checked ~ .rangebar label[for=trtab-metrics],
#activity-filter-all:checked ~ .tabpanels .activity-filterbar label[for=activity-filter-all],
#activity-filter-triathlon:checked ~ .tabpanels .activity-filterbar label[for=activity-filter-triathlon],
#activity-filter-bike:checked ~ .tabpanels .activity-filterbar label[for=activity-filter-bike],
#activity-filter-run:checked ~ .tabpanels .activity-filterbar label[for=activity-filter-run],
#activity-filter-swim:checked ~ .tabpanels .activity-filterbar label[for=activity-filter-swim],
#activity-filter-other:checked ~ .tabpanels .activity-filterbar label[for=activity-filter-other],
#prf-all:checked ~ .prbar label[for=prf-all],
#prf-run:checked ~ .prbar label[for=prf-run],
#prf-bike:checked ~ .prbar label[for=prf-bike],
#prf-swim:checked ~ .prbar label[for=prf-swim] {
  background: color-mix(in srgb, var(--color-accent) 20%, transparent);
  color: var(--color-accent-200);
}

/* ── top bar: the date, or Fitness's own back header ── */
.topbar-inner { max-width:1120px; margin:0 auto; padding:11px 16px; display:flex; align-items:center; gap:12px; }
.topbar-fitness { display:none; }
.dash-date-wrap { position:relative; flex:0 0 auto; }
.dash-date { width:36px; height:36px; display:grid; place-items:center; border-radius:50%; border:0; padding:0;
  cursor:pointer; color:var(--color-neutral-400); background:rgba(124,129,148,.16); font:inherit; }
.dash-date.past { color:var(--color-accent-200); background:color-mix(in srgb, var(--color-accent) 20%, transparent); }
.dash-date:focus-visible { outline:2px solid var(--color-accent); outline-offset:2px; }
.dp-cal { position:absolute; left:0; top:44px; z-index:30; width:336px; max-width:calc(100vw - 32px); box-sizing:border-box;
  background:var(--color-surface); border-radius:16px; padding:12px; box-shadow:var(--shadow-md);
  display:flex; flex-direction:column; gap:8px; }
.dp-cal[hidden] { display:none; }
.dp-sp { display:flex; align-items:center; justify-content:space-between; gap:8px; }
.dp-title { font-size:15px; font-weight:600; }
.dp-grid { display:grid; grid-template-columns:repeat(7, minmax(0, 1fr)); gap:2px; }
.dp-wd { text-align:center; font-size:11px; color:var(--color-neutral-500); }
.dp-day { height:44px; border:0; border-radius:10px; background:transparent; color:var(--color-text); padding:0;
  display:flex; flex-direction:column; align-items:center; justify-content:center; gap:4px; font:inherit; font-size:14px; cursor:pointer; }
.dp-day:hover:not(:disabled) { background:var(--color-neutral-900); }
.dp-day:disabled { color:var(--color-neutral-700); cursor:default; }
.dp-day.today { box-shadow:inset 0 0 0 1.5px var(--color-accent); }
.dp-day.sel, .dp-day.sel:hover { background:var(--color-accent); color:var(--color-bg); }
.dp-day i { width:5px; height:5px; border-radius:99px; }
.dp-foot { border-top:1px solid var(--color-divider-soft); padding-top:8px; }
.dp-icbtn { width:44px; height:44px; border:0; border-radius:10px; background:transparent; color:var(--color-neutral-300);
  display:grid; place-items:center; cursor:pointer; }
.dp-icbtn:disabled { opacity:.35; cursor:default; }
.dp-textbtn { min-height:36px; padding:0 10px; border:0; border-radius:8px; background:transparent; color:var(--color-accent-400);
  font:inherit; font-size:13px; font-weight:500; cursor:pointer; }
.dp-legend { display:flex; gap:10px; font-size:11px; color:var(--color-neutral-400); align-items:center; }
.dp-legend i { display:inline-block; width:7px; height:7px; border-radius:50%; margin-right:4px; }
#tab-trends:checked ~ .topbar .dash-date-wrap, #tab-activity:checked ~ .topbar .dash-date-wrap,
#tab-gear:checked ~ .topbar .dash-date-wrap { display:none; }
#tab-you:checked ~ .topbar .topbar-main { display:none; }
#tab-you:checked ~ .topbar .topbar-fitness { display:flex; }
.week-pill { display:flex; align-items:center; gap:6px; flex:0 0 auto; font-size:11px; padding:4px 10px; border-radius:999px;
  background:rgba(124,129,148,.16); color:var(--color-neutral-300); text-decoration:none; white-space:nowrap; }
.tabpanels { max-width:1280px; margin:0 auto; padding:16px; }
/* Today and Fitness are single phone-width columns up to a tablet; from 900px
   the desktop shell (rail + fluid main, 1280px, 24px padding) takes over. */
@media (max-width: 899px) {
  #tab-today:checked ~ .tabpanels, #tab-you:checked ~ .tabpanels { max-width:560px; padding-top:14px; }
}
.today-grid { display:flex; flex-direction:column; gap:12px; }
.today-col { display:contents; }
.t-desc { font-size:13px; color:var(--color-neutral-300); }
.sess-track { margin:0 -16px; padding:2px 28px; display:flex; align-items:stretch; gap:10px; overflow-x:auto; overflow-y:hidden;
  scroll-snap-type:x mandatory; scrollbar-width:none; overscroll-behavior-x:contain; touch-action:pan-x pan-y; }
.sess-track::-webkit-scrollbar { display:none; }
.sess-track:focus:not(:focus-visible) { outline:none; }
.sess-slide { flex:0 0 100%; min-width:0; scroll-snap-align:center; scroll-snap-stop:always; display:flex; }
.sess-slide > .t-card { flex:1; min-width:0; }
.sess-nav { display:none; width:28px; height:28px; border-radius:50%; border:1px solid var(--color-divider); background:transparent;
  color:var(--color-neutral-400); cursor:pointer; place-items:center; padding:0; }
.sess-nav:hover { color:var(--color-text); background:var(--color-neutral-900); }

/* ── Today (design 3a/3b) ── */
.phi { display:block; flex:0 0 auto; }
.t-card { background:var(--color-surface); border-radius:10px; padding:14px; box-shadow:var(--shadow-sm); }
.t-session { box-shadow:0 0 0 1px var(--color-neutral-700); display:flex; flex-direction:column; gap:10px; }
.t-kick { font-size:11px; letter-spacing:.12em; text-transform:uppercase; color:var(--color-neutral-500); }
.t-sub { font-size:12px; color:var(--color-neutral-400); }
.t-ring { width:52px; height:52px; border-radius:50%; flex:0 0 auto; display:grid; place-items:center; font-size:20px; font-weight:500; }
.t-tile { width:44px; height:44px; flex:0 0 auto; border-radius:10px; display:grid; place-items:center; }
.t-act { display:flex; align-items:center; gap:10px; padding:10px; border-radius:8px; background:var(--color-neutral-900); }
.t-btn { display:flex; justify-content:center; align-items:center; gap:6px; padding:8px; border-radius:8px; border:0;
  background:transparent; box-shadow:inset 0 0 0 1px var(--color-accent); color:var(--color-accent); font:inherit;
  font-size:13px; font-weight:500; cursor:pointer; text-decoration:none; }
.t-link { color:inherit; text-decoration:none; cursor:pointer; transition:transform .12s ease, box-shadow .12s ease; }
.t-link:hover { box-shadow:0 0 0 1px var(--color-accent-700); }
.t-link:active { transform:scale(.985); }
.t-btn:hover { background:color-mix(in srgb, var(--color-accent) 12%, transparent); }
/* A plan session's dialog (Today / Tomorrow cards), shown in the activity sheet. */
.pw { display:flex; flex-direction:column; gap:12px; padding-top:4px; }
.pw-details { font-size:13px; white-space:pre-wrap; line-height:1.6; padding:12px; border-radius:8px;
  background:var(--color-neutral-900); box-shadow:inset 0 0 0 1px var(--color-neutral-800); }
.focus-track { margin:0 -16px; padding:2px 28px; display:flex; gap:10px; overflow-x:auto; scroll-snap-type:x mandatory;
  scrollbar-width:none; overscroll-behavior-x:contain; }
.focus-track::-webkit-scrollbar { display:none; }
.focus-card { width:100%; height:280px; flex:0 0 100%; min-width:0; scroll-snap-align:center; scroll-snap-stop:always;
  background:var(--color-surface); border-radius:14px; padding:16px; box-shadow:var(--shadow-sm);
  display:flex; flex-direction:column; overflow:hidden; }
.focus-dot { width:6px; height:6px; padding:0; border:0; border-radius:999px; background:var(--color-neutral-700);
  cursor:pointer; transition:width .2s ease, background .2s ease; }
.focus-dot.on { width:18px; background:var(--color-accent); }

.fit-grid, .fit-col { display:flex; flex-direction:column; gap:12px; min-width:0; }
.fit-col { display:contents; }
.topbar-back { display:grid; cursor:pointer; color:var(--color-neutral-500); }
.topbar-title { font-size:15px; font-weight:500; line-height:1.2; }

/* ── Desktop (≥900px): the rail is the only chrome; the date, sync and week
   pill become the page header, and pages use two columns. ── */
@media (min-width: 900px) {
  .topbar { position:static !important; backdrop-filter:none !important; background:none !important; border-bottom:0 !important; }
  .topbar-inner { max-width:1280px; padding:24px 24px 0; }
  .topbar-title { font-size:24px; letter-spacing:-.015em; }
  .topbar-back { display:none; }
  /* Trends, Activity and Gear carry their own heading: keep just the sync line. */
  #tab-trends:checked ~ .topbar .topbar-title, #tab-activity:checked ~ .topbar .topbar-title,
  #tab-gear:checked ~ .topbar .topbar-title { display:none; }
  #tab-trends:checked ~ .topbar .week-pill, #tab-activity:checked ~ .topbar .week-pill,
  #tab-gear:checked ~ .topbar .week-pill { display:none; }
  .tabpanels { padding:20px 24px 32px; }
  /* Trends is a single column of charts: keep it a readable width, centred like the rest. */
  .tp-trends { width:100%; max-width:1040px; margin-left:auto; margin-right:auto; box-sizing:border-box; }
  .today-grid { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:12px; align-items:start; }
  .today-col { display:flex; flex-direction:column; gap:12px; min-width:0; }
  .sess-nav { display:grid; }
  .sess-track { margin:0; padding:2px 1px; }
  .sess-slide { flex-basis:100%; }
  .focus-track { margin:0; padding:0; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; overflow:visible; }
  .focus-card { width:auto; flex:initial; height:auto; min-height:280px; }
  .focus .focus-dot, .focus .focus-title { display:none; }
  .fit-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(380px,1fr)); gap:16px; align-items:start; }
  .fit-col { display:flex; flex-direction:column; gap:12px; min-width:0; }
}

/* ── Desktop Today (_desk_today): its own layout, swapped in at 900px. ── */
.today-desk, .tb-today-desk, .goal-pill { display:none; }
.td-pad { padding:20px 22px; border-radius:12px; display:flex; flex-direction:column; gap:16px; }
.td-hero { box-shadow:0 0 0 1px var(--color-neutral-700); }
.td-hero-body { display:flex; flex-wrap:wrap; gap:24px; }
.td-hero-main { flex:3 1 320px; min-width:0; display:flex; flex-direction:column; gap:12px; }
.wg-more { padding:8px 10px; font-size:12px; color:var(--color-neutral-500); }
.td-hero-side { flex:2 1 240px; min-width:0; display:flex; flex-direction:column; gap:10px; }
.td-title { font-size:24px; font-weight:500; letter-spacing:-.01em; line-height:1.25; }
.td-tiles { display:flex; flex-wrap:wrap; gap:8px; }
.td-tile { min-width:84px; padding:8px 12px; border-radius:8px; background:var(--color-inset);
  box-shadow:inset 0 0 0 1px var(--color-neutral-800); }
.td-tile-v { font-size:14px; font-weight:500; margin-top:2px; }
.td-ptags { display:flex; flex-wrap:wrap; gap:6px; }
.td-ptag { padding:3px 12px; border-radius:999px; font-size:12px; background:var(--color-neutral-800); color:var(--color-text); }
.td-desc { margin:0; font-size:14px; color:var(--color-neutral-300); max-width:62ch; }
.td-steps { font-size:13px; line-height:1.7; white-space:pre-wrap; padding:12px 14px; border-radius:8px;
  background:var(--color-inset); color:var(--color-neutral-200); }
.td-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:auto; }
.td-actions .t-btn { padding:8px 14px; }
.td-btn-primary { background:var(--color-accent); color:var(--color-bg); box-shadow:none; }
.td-btn-primary:hover { background:var(--color-accent-400); }
.td-tag { font-size:11px; padding:3px 10px; border-radius:6px; }
.td-hero-body + .td-other { margin-top:auto; }
.td-other { display:flex; flex-wrap:wrap; align-items:center; gap:12px 14px; padding:10px 14px; border-radius:10px;
  background:var(--color-inset); }
.td-chip { display:flex; align-items:center; gap:12px; padding:8px 12px; border-radius:10px; border:0; font:inherit;
  color:inherit; background:var(--color-surface); box-shadow:0 0 0 1px var(--color-neutral-800); cursor:pointer; }
.td-rest .td-chip { background:var(--color-inset); }
.td-chip:hover { box-shadow:0 0 0 1px var(--color-accent-700); }
.td-rest { display:flex; flex-wrap:wrap; align-items:center; gap:14px 24px; padding:16px 20px; border-radius:12px;
  box-shadow:0 0 0 1px var(--color-neutral-700); border-left:4px solid #7c8194; }
.td-ring { width:96px; height:96px; flex:0 0 auto; border-radius:50%; display:grid; place-items:center; }
.td-ring-in { width:80px; height:80px; border-radius:50%; background:var(--color-surface); display:grid; place-items:center; text-align:center; }
.td-metric { display:grid; grid-template-columns:minmax(0,1fr) 120px; gap:12px; align-items:center; padding:11px 0;
  border-top:1px solid var(--color-divider-soft); }
.td-metric-v { font-size:19px; font-weight:500; }
.td-unit { font-size:12px; font-weight:400; color:var(--color-neutral-500); }
.td-delta { font-size:12px; font-weight:400; }
.td-spark { width:120px; height:32px; display:block; }
.td-bar { height:6px; border-radius:999px; background:var(--color-neutral-800); overflow:hidden; }
.td-bar > div { height:100%; border-radius:999px; }
.td-week { padding:18px 22px; border-radius:12px; display:flex; flex-direction:column; gap:14px; }
.td-days { display:grid; grid-template-columns:repeat(7,minmax(0,1fr)); gap:8px; }
.td-day { display:flex; flex-direction:column; gap:8px; min-width:0; min-height:108px; padding:10px; border-radius:10px;
  background:var(--color-inset); }
.td-day.today { background:color-mix(in srgb, var(--color-accent) 14%, var(--color-surface)); box-shadow:0 0 0 1px var(--color-accent); }
.td-day-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:2px 4px; font-size:12px;
  color:var(--color-neutral-500); white-space:nowrap; }
.td-when { font-size:10px; letter-spacing:.1em; text-transform:uppercase; color:var(--color-accent-400); }
.td-sess { display:flex; gap:8px; min-width:0; padding:2px; margin:-2px; border-radius:6px; color:inherit; text-decoration:none; }
.td-sess.t-link:hover, a.td-sess:hover { box-shadow:none; }
.td-sess.t-link:hover .td-sess-name, a.td-sess:hover .td-sess-name { color:var(--color-accent-300); }
.td-faded { opacity:.65; }
.td-sess-bar { width:3px; flex:0 0 3px; align-self:stretch; border-radius:2px; }
.td-sess-name { display:block; font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.td-sess-sub { display:block; font-size:11px; color:var(--color-neutral-500); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.td-rest-line { display:flex; align-items:center; gap:6px; font-size:13px; color:var(--color-neutral-500); }
.goal-pill { align-items:center; gap:10px; flex:0 1 auto; min-width:0; padding:5px 14px 5px 6px; border-radius:999px; font-size:13px;
  background:var(--color-surface); box-shadow:0 0 0 1px var(--color-accent-700); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.goal-pill-n { display:grid; place-items:center; min-width:28px; height:28px; padding:0 6px; box-sizing:border-box; border-radius:999px;
  background:var(--color-accent); color:var(--color-bg); font-size:12px; font-weight:600; }
@media (min-width: 900px) {
  .tp-today .today-mob { display:none !important; }
  .today-desk { display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:16px; align-items:stretch;
    grid-template-areas:var(--td-narrow); }
  .td-cell { display:flex; flex-direction:column; min-width:0; }
  .td-cell > * { flex:1 1 auto; }
  /* Stretched to its row, Recovery keeps its content together at the top. */
  .td-cell .focus-card > div:last-child { margin-top:0 !important; }
  #tab-today:checked ~ .topbar .tb-today-desk { display:inline; }
  #tab-today:checked ~ .topbar .goal-pill { display:flex; }
}
@media (min-width: 1200px) {
  .today-desk { gap:20px; grid-template-areas:var(--td-wide); }
}

/* ── Desktop Today: the workout graph and step list (workout_steps.py) ── */
.wg { display:flex; flex-direction:column; gap:8px; }
.wg-plot { position:relative; height:110px; padding:0 2px; border-bottom:1px solid var(--color-neutral-800); }
.wg-bars { position:absolute; inset:0 2px; display:flex; align-items:flex-end; gap:2px; }
.wg-bar { flex:1 1 0; min-width:4px; padding:0; border:0; border-radius:3px 3px 0 0; cursor:pointer; opacity:.55;
  transition:opacity .12s ease; }
.wg-bar:hover { opacity:.8; }
.wg-bar.on { opacity:1; box-shadow:0 0 0 2px var(--color-text); }
.wg-bar.ramp { background:none; border-radius:0; }
.wg-bar.ramp svg { display:block; width:100%; height:100%; overflow:visible; }
.wg-bar.ramp.on { box-shadow:none; filter:drop-shadow(2px 0 0 var(--color-text)) drop-shadow(-2px 0 0 var(--color-text)) drop-shadow(0 -2px 0 var(--color-text)); }
.wg-bar:focus-visible { outline:2px solid var(--color-accent); outline-offset:2px; }
.wg-line { position:absolute; left:0; right:0; border-top:1px dashed var(--color-neutral-600); pointer-events:none; }
.wg-line span { position:absolute; right:0; top:-17px; font-size:10px; color:var(--color-neutral-500); }
.wg-axis { display:flex; justify-content:space-between; font-size:11px; color:var(--color-neutral-500); }
.wg-list { margin:0; padding:0; list-style:none; display:flex; flex-direction:column; font-size:13px; }
.wg-list > li { border-bottom:1px solid var(--color-divider-soft); }
.wg-list > li:last-child { border-bottom:0; }
.wg-row, .wg-srow { width:100%; display:grid; grid-template-columns:10px minmax(0,1fr) auto; gap:10px; align-items:center;
  padding:7px 6px; border:0; border-radius:6px; background:none; color:inherit; font:inherit; text-align:left; }
.wg-srow { grid-template-columns:minmax(0,1fr) auto; }
.wg-row { cursor:pointer; }
.wg-row:hover { background:var(--color-inset); }
.wg-row.on { background:color-mix(in srgb, var(--color-accent) 14%, transparent); }
.wg-row.in { padding-left:18px; grid-template-columns:10px minmax(0,1fr) auto; }
.wg-rep { padding:8px 6px 2px; font-size:11px; letter-spacing:.08em; text-transform:uppercase; color:var(--color-neutral-500); border-bottom:0 !important; }
.wg-sw { width:8px; height:8px; border-radius:2px; }
.wg-row-t { display:flex; flex-direction:column; min-width:0; }
.wg-row-s { font-size:11px; color:var(--color-neutral-500); }
.wg-row-a { color:var(--color-neutral-300); font-variant-numeric:tabular-nums; white-space:nowrap; }
.td-actions-wrap { display:flex; flex-direction:column; gap:6px; margin-top:auto; }
.td-actions-wrap .td-actions { margin-top:0; }
.td-gsend { width:38px; height:38px; flex:0 0 auto; display:grid; place-items:center; padding:0; border:0; border-radius:8px;
  background:transparent; color:var(--color-accent); box-shadow:inset 0 0 0 1px var(--color-accent); cursor:pointer; }
.td-gsend:hover { background:color-mix(in srgb, var(--color-accent) 12%, transparent); }
.td-gsend:focus-visible { outline:2px solid var(--color-accent); outline-offset:2px; }
.td-gsend .gs-tick { display:none; }
.td-gsend.sent .gs-tick { display:inline; }
.td-gsend.sent .gs-arrow { display:none; }
.td-gsend.sending .gs-arrow { animation:gs-push .9s ease-in-out infinite; }
@keyframes gs-push { 0%, 100% { transform:translateX(-2px); opacity:.5; } 50% { transform:translateX(1px); opacity:1; } }
@media (prefers-reduced-motion: reduce) { .td-gsend.sending .gs-arrow { animation:none; } }
.td-gsend[disabled] { cursor:not-allowed; }
.td-gsend[disabled]:not(.sent):not(.sending) { opacity:.4; color:var(--color-neutral-400); box-shadow:inset 0 0 0 1px var(--color-neutral-700); }
.td-gsend[disabled]:hover { background:transparent; }
.td-gsend.sent { color:#7fb87a; box-shadow:inset 0 0 0 1px color-mix(in srgb, #7fb87a 45%, transparent); }
.td-send-msg { font-size:12px; color:var(--color-neutral-400); min-height:0; }
.td-send-msg:empty { display:none; }
.td-send-msg.err { color:var(--color-danger); }

/* ── Today: a strength session as compact exercise blocks (_desk_strength_hero, _ts_mobile) ── */
.ts-top { display:flex; flex-wrap:wrap; align-items:flex-start; justify-content:space-between; gap:12px 24px; }
.ts-id { flex:1 1 320px; min-width:0; }
.ts-intent { margin:6px 0 0; font-size:14px; color:var(--color-neutral-300); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ts-actions { flex:0 0 auto; margin-top:0; }
.ts-body { display:flex; flex-direction:column; gap:10px; container-type:inline-size; }
.ts-summary { font-size:13px; color:var(--color-neutral-400); font-variant-numeric:tabular-nums; }
.ts-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
.ts-more { display:contents; }
.ts-more[hidden], .ts-list[hidden] { display:none; }
.ts-all { grid-column:1 / -1; justify-self:start; min-height:44px; padding:8px 16px; }
.ts-ex { display:flex; flex-direction:column; gap:3px; width:100%; min-width:0; padding:12px 14px; border:0; border-radius:10px;
  background:var(--color-inset); color:inherit; font:inherit; text-align:left; cursor:pointer; }
.ts-ex:hover { box-shadow:0 0 0 1px var(--color-accent-700); }
.ts-ex:focus-visible, .ts-toggle:focus-visible, .ts-all:focus-visible { outline:2px solid var(--color-accent); outline-offset:2px; }
.ts-head { display:flex; align-items:center; gap:10px; min-width:0; margin-bottom:3px; }
.ts-n { flex:0 0 auto; width:24px; height:24px; border-radius:50%; display:grid; place-items:center; font-size:12px; font-weight:600;
  background:color-mix(in srgb, var(--color-accent) 18%, transparent); color:var(--color-accent-300); }
.ts-name { min-width:0; font-size:14px; font-weight:500; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ts-row { display:grid; grid-template-columns:62px 96px minmax(0,1fr) auto; gap:10px; align-items:baseline; padding-left:34px;
  font-size:13px; font-variant-numeric:tabular-nums; }
.ts-row.warm { color:var(--color-neutral-400); }
.ts-k { font-size:11px; letter-spacing:.06em; text-transform:uppercase; color:var(--color-neutral-500); }
.ts-a, .ts-r { white-space:nowrap; }
.ts-l { min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ts-r { font-size:12px; color:var(--color-neutral-500); }
.ts-ir, .ts-cue { padding-left:34px; font-size:12px; color:var(--color-neutral-500); }
.ts-cue { color:var(--color-neutral-300); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ts-mob { display:flex; flex-direction:column; gap:8px; }
.ts-toggle { display:flex; align-items:center; justify-content:space-between; gap:8px; min-height:44px; padding:0 12px; border:0;
  border-radius:8px; background:var(--color-inset); color:inherit; font:inherit; font-size:13px; text-align:left; cursor:pointer;
  font-variant-numeric:tabular-nums; }
.ts-caret { display:grid; transition:transform .15s ease; }
.ts-toggle[aria-expanded="true"] .ts-caret { transform:rotate(180deg); }
.ts-list { display:flex; flex-direction:column; gap:8px; }
.ts-mob .ts-row { display:flex; flex-wrap:wrap; column-gap:10px; padding-left:34px; }
.ts-mob .ts-k { flex:0 0 56px; }
@container (max-width: 620px) { .ts-grid { grid-template-columns:minmax(0,1fr); } }
@media (prefers-reduced-motion: reduce) { .ts-caret { transition:none; } }

/* ── Fitness (design 4a) ── */
.f-row { display:grid; grid-template-columns:minmax(0,1fr) 64px 86px; gap:8px; align-items:center; padding:11px 14px; }
.f-ellipsis { font-size:11px; color:var(--color-neutral-600); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.f-tag { font-size:10px; letter-spacing:.08em; text-transform:uppercase; padding:2px 7px; border-radius:999px; white-space:nowrap; }
.f-seg { display:flex; border-radius:8px; overflow:hidden; box-shadow:inset 0 0 0 1px var(--color-divider); font-size:12px; }
.f-seg label { padding:5px 11px; color:var(--color-neutral-500); cursor:pointer; }
#fz-swim:checked ~ .f-seg-row label[for=fz-swim],
#fz-bike:checked ~ .f-seg-row label[for=fz-bike],
#fz-run:checked ~ .f-seg-row label[for=fz-run] {
  color:var(--color-accent-200); background:color-mix(in srgb, var(--color-accent) 20%, transparent); }
.card.f-zones { display:none; }
#fz-swim:checked ~ .f-zones-swim, #fz-bike:checked ~ .f-zones-bike, #fz-run:checked ~ .f-zones-run { display:flex; }
.f-zone4 { display:grid; grid-template-columns:30px minmax(0,1fr) 76px 62px; }
.f-zones-run .f-zone4 { grid-template-columns:30px minmax(0,1fr) 62px 80px; }
.f-zone3 { display:grid; grid-template-columns:30px minmax(0,1fr) 100px; }
.f-zhead { padding:8px 12px; font-size:11px; letter-spacing:.08em; text-transform:uppercase; color:var(--color-neutral-600);
  border-bottom:1px solid var(--color-divider-soft); }
.f-zrow { padding:9px 12px; font-size:13px; align-items:center; }
.f-prs { border-radius:10px; box-shadow:var(--shadow-sm); }
.f-prs summary { display:flex; align-items:center; gap:10px; padding:12px 14px; cursor:pointer; list-style:none; }
.f-prs summary::-webkit-details-marker { display:none; }
.f-prs-caret { display:grid; transition:transform .15s ease; }
.f-prs[open] .f-prs-caret { transform:rotate(90deg); }
.f-prs > div { padding:0 14px 14px !important; }

/* ── "Update FTP from test" dialog ── */
.ftp-dialog { position:fixed; inset:0; z-index:2147483647; display:grid; place-items:center; padding:16px; }
.ftp-dialog[hidden] { display:none; }
.ftp-dialog-backdrop { position:absolute; inset:0; background:var(--color-backdrop); }
.ftp-dialog-box { position:relative; width:min(400px,100%); background:var(--color-surface); border-radius:14px; padding:18px;
  display:flex; flex-direction:column; gap:12px; box-shadow:var(--shadow-md); }
.ftp-field { display:flex; flex-direction:column; gap:5px; font-size:12px; color:var(--color-neutral-400); }
.ftp-field input { font:inherit; font-size:16px; color:var(--color-text); background:var(--color-bg);
  border:1px solid var(--color-divider); border-radius:8px; padding:8px 10px; }
.ftp-error { font-size:12px; color:var(--color-danger); }
.ftp-error:empty { display:none; }
.ftp-btn { font:inherit; font-size:13px; padding:7px 14px; border-radius:8px; border:1px solid var(--color-divider);
  background:transparent; color:var(--color-text); cursor:pointer; }
.ftp-btn-primary { border-color:var(--color-accent); color:var(--color-accent); }
.ftp-btn:disabled { opacity:.5; cursor:default; }

/* ── gear tracker forms (issue 53's tab) ── */
.gear-form { display:flex; flex-wrap:wrap; gap:8px; align-items:flex-end; margin-top:10px;
             padding:10px; background:var(--color-neutral-900); border-radius:var(--radius-md); }
.gear-form label { font-size:10px; color:var(--color-neutral-500); display:flex;
                    flex-direction:column; gap:3px; }
.gear-form input, .gear-form select {
  font:inherit; font-size:12px; color:var(--color-text); background:var(--color-bg);
  border:1px solid var(--color-divider); border-radius:6px; padding:.35rem .5rem;
}
.gear-form button { font:inherit; font-size:12px; cursor:pointer; border-radius:6px;
                     border:1px solid var(--color-accent-700); background:transparent;
                     color:var(--color-accent-200); padding:.4rem .8rem; align-self:flex-end; }
.gear-form button:hover { background:color-mix(in srgb, var(--color-accent) 18%, transparent); }
details.gear-actions summary { cursor:pointer; list-style:none; color:var(--color-accent-300);
                                font-size:11px; display:inline-block; margin-right:14px; }
details.gear-actions summary::-webkit-details-marker { display:none; }
.gear-table { width:100%; border-collapse:collapse; }
.gear-table th, .gear-table td { text-align:left; padding:8px 10px; font-size:12px;
                                  border-bottom:1px solid var(--color-divider); }
.gear-table th { color:var(--color-neutral-500); font-weight:500; font-size:10px;
                  text-transform:uppercase; letter-spacing:.05em; }
.gear-table tr:last-child td { border-bottom:none; }
.gear-log-list { max-height:320px; overflow-y:auto; display:flex; flex-direction:column; gap:8px; }

/* ── gear tab (Nocturne mockup match, issue 63) ── */
.gt-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; }
.gt-bike-card { text-decoration:none; color:inherit; }
.gt-bike-card:hover { box-shadow:0 0 0 1px var(--color-accent-700); }
.gt-wearbar { height:5px; border-radius:999px; background:var(--color-neutral-800); overflow:hidden; }
.gt-wearbar > div { height:100%; border-radius:999px; }
.gt-badge { display:inline-flex; align-items:center; gap:5px; font-size:11px; font-weight:500;
            padding:3px 9px; border-radius:999px; border:1px solid; white-space:nowrap; }
details.gt-bike { background:var(--color-surface); border-radius:var(--radius-md);
                   margin-bottom:12px; scroll-margin-top:60px; }
details.gt-bike > summary { display:flex; align-items:center; justify-content:space-between;
                             padding:14px; cursor:pointer; list-style:none; }
details.gt-bike > summary::-webkit-details-marker { display:none; }
details.gt-bike > summary::after { content:'\\25BE'; color:var(--color-neutral-500);
                                    font-size:13px; transition:transform .15s; }
details.gt-bike[open] > summary::after { transform:rotate(180deg); }
.gt-comp-grid { display:grid; grid-template-columns:minmax(150px,1fr) 100px 100px 80px 150px 110px; gap:8px; align-items:center; }
.gt-comp-row { padding:8px 10px; border-radius:6px; text-decoration:none; color:inherit; cursor:pointer; }
.gt-comp-row:hover { filter:brightness(1.1); }
.gt-hist-extra { display:none; }
.gt-history label[for=gt-hist-lim] { display:none; }
.gt-hist-toggle { font-size:12px; color:var(--color-accent-300); cursor:pointer; }
#gt-hist-all:checked ~ .gt-history .gt-hist-extra { display:table-row; }
#gt-hist-all:checked ~ .gt-history label[for=gt-hist-all] { display:none; }
#gt-hist-all:checked ~ .gt-history label[for=gt-hist-lim] { display:inline; }
.gear-modal { display:none; position:fixed; inset:0; z-index:2147483647; align-items:center;
              justify-content:center; padding:16px; }
.gear-modal:target { display:flex; }
.gear-modal-backdrop { position:absolute; inset:0; background:var(--color-backdrop); }
.gear-modal-dialog { position:relative; z-index:1; width:100%; max-width:420px; max-height:85vh;
                      overflow-y:auto; background:var(--color-surface); border-radius:var(--radius-md);
                      padding:18px; display:flex; flex-direction:column; gap:12px; box-shadow:var(--shadow-md); }
.gear-modal-dialog-small { max-width:360px; }
.gt-service-list { display:flex; flex-direction:column; gap:5px; }
.gt-service-head, .gt-service-row { display:grid; grid-template-columns:minmax(82px,1fr) 72px 72px 28px 28px; gap:6px; align-items:center; }
.gt-service-head { padding:0 9px 3px; font-size:10px; text-transform:uppercase; letter-spacing:.05em; color:var(--color-neutral-500); }
.gt-service-row { padding:8px 9px; border-radius:6px; font-size:12px; }
.gt-service-log { color:var(--color-accent-200); text-decoration:none; border:1px solid var(--color-accent-700); border-radius:6px; width:24px; height:24px; display:grid; place-items:center; text-align:center; }
.gt-service-log svg { width:14px; height:14px; stroke:currentColor; fill:none; stroke-width:2; stroke-linecap:round; stroke-linejoin:round; }
.gt-service-log:hover { background:color-mix(in srgb, var(--color-accent) 18%, transparent); }

/* ── activity row (opens the activity-detail modal, issue 74) ── */
.actcard { padding:12px; border-radius:var(--radius-md); background:var(--color-surface);
           box-shadow:var(--shadow-sm); }

/* ── interactive charts (crosshair line/area + tappable bars) ── */
.js-bar { cursor:pointer; }
.chart-tooltip { display:none; position:fixed; z-index:2147483647; pointer-events:none;
  background:var(--color-neutral-900); border:1px solid var(--color-divider); border-radius:6px;
  padding:6px 10px; box-shadow:var(--shadow-md); white-space:nowrap; }
.chart-tooltip .tt-date { font-size:10px; color:var(--color-neutral-500); }
.chart-tooltip .tt-val { font-family:var(--font-heading); font-size:13px; margin-top:1px; }

/* ── activity rows (open the activity-detail modal, issue 74) ── */
.actcard-click { cursor:pointer; }
.actcard-click:hover { box-shadow:0 0 0 1px var(--color-accent-700); }

/* ── loading skeleton (_BOOT_HTML), shown until the streamed body arrives ── */
#dash-boot { position:fixed; inset:0; z-index:50; overflow:hidden; background:var(--color-bg); }
#dash-boot .boot-top { border-bottom:1px solid var(--color-divider); padding-top:env(safe-area-inset-top, 0px); }
#dash-boot .boot-inner { max-width:1120px; margin:0 auto; padding:11px 16px; display:flex; align-items:center; gap:12px; }
#dash-boot .boot-cards { flex-direction:column; align-items:stretch; gap:12px; padding-top:16px; }
#dash-boot .boot-nav { position:absolute; left:0; right:0; display:flex; justify-content:center; padding:0 16px;
  bottom:max(16px, calc(env(safe-area-inset-bottom, 0px) - 12px)); }
#dash-boot .boot-nav .sk { width:min(420px, 100%); height:58px; border-radius:999px; box-shadow:var(--shadow-md); }
.sk { border-radius:var(--radius-md); background:linear-gradient(100deg, var(--color-surface) 40%,
  color-mix(in srgb, var(--color-surface) 70%, var(--color-neutral-700)) 50%, var(--color-surface) 60%)
  var(--color-surface); background-size:200% 100%; animation:sk-shimmer 1.3s linear infinite; }
@keyframes sk-shimmer { from { background-position:100% 0; } to { background-position:-100% 0; } }

/* ── spinners: the Activity tab's week change (only after a short delay),
   and the top bar's "Updating" chip while a stale page is refreshed ── */
@keyframes dash-spin { to { transform:rotate(360deg); } }
.dash-updating { display:inline-flex; align-items:center; gap:6px; font-size:11px; color:var(--color-neutral-400); }
.dash-updating[hidden] { display:none; }
.dash-spin { width:12px; height:12px; border-radius:50%; border:2px solid var(--color-neutral-700);
  border-top-color:var(--color-accent); animation:dash-spin .8s linear infinite; }

/* ── a new Activity week slides in from the side it came from ── */
@keyframes dash-from-left { from { opacity:0; transform:translateX(-28px); } to { opacity:1; transform:none; } }
@keyframes dash-from-right { from { opacity:0; transform:translateX(28px); } to { opacity:1; transform:none; } }
.slide-from-left { animation:dash-from-left .22s ease-out; }
.slide-from-right { animation:dash-from-right .22s ease-out; }

/* ── tap feedback: a quick press so a tap visibly registered ── */
html { -webkit-tap-highlight-color:transparent; }
.pillbar label, .actcard-click, a[data-week], .btn, .t-btn, .focus-dot {
  transition:transform .12s ease, opacity .12s ease; }
.pillbar label:active, a[data-week]:active, .btn:active, .t-btn:active {
  transform:scale(.94); opacity:.75; }
.actcard-click:active { transform:scale(.985); }

@media (prefers-reduced-motion: reduce) {
  .sk, .slide-from-left, .slide-from-right { animation:none; }
}

/* ── activity-detail modal (issue 74) ── */
.activity-modal { display:none; position:fixed; inset:0; z-index:2147483647; }
.activity-modal.open { display:block; }
.activity-modal-backdrop { position:absolute; inset:0; background:var(--color-backdrop); }
.activity-modal-sheet { position:absolute; left:0; right:0; bottom:0; margin:0 auto; width:100%; max-width:520px;
  max-height:92vh; background:var(--color-surface); border-radius:16px 16px 0 0; box-shadow:var(--shadow-md);
  display:flex; flex-direction:column; transform:translateY(100%); transition:transform .25s ease; }
.activity-modal.open .activity-modal-sheet { transform:translateY(0); }
.activity-modal-draghandle { flex:0 0 auto; padding:10px 0 6px; touch-action:none; cursor:grab; }
.activity-modal-handle { width:36px; height:4px; border-radius:999px; background:var(--color-neutral-700);
  margin:0 auto; }
.activity-modal-close { position:absolute; top:8px; right:10px; width:28px; height:28px; border-radius:50%;
  border:none; background:var(--color-neutral-900); color:var(--color-neutral-400); font-size:15px;
  line-height:1; cursor:pointer; z-index:1; }
.activity-modal-body { overflow-y:auto; padding:8px 16px 28px; -webkit-overflow-scrolling:touch; }
/* Desktop, from the Activity tab: the detail is a panel beside the list, not a
   sheet over it. It opens on a click and closes on the same click again. */
@media (min-width: 900px) {
  .activity-modal.as-panel { pointer-events:none; }
  .activity-modal.as-panel .activity-modal-backdrop, .activity-modal.as-panel .activity-modal-draghandle { display:none; }
  .activity-modal.as-panel .activity-modal-sheet { pointer-events:auto; left:auto; right:24px; top:24px; bottom:auto; margin:0;
    width:420px; max-height:calc(100vh - 48px); border-radius:12px; transform:none; box-shadow:var(--shadow-sm); }
  .activity-modal.as-panel .activity-modal-body { padding-top:20px; }
  body.act-panel .tabpanels { max-width:none; margin:0; padding-right:468px; }
}
.actcard-click.is-open { box-shadow:0 0 0 1px var(--color-accent-700); }
.ad-stat-grid { display:grid; grid-template-columns:repeat(2,1fr); gap:12px; }
.ad-zone-row { display:grid; grid-template-columns:48px 64px 1fr 44px; align-items:center; gap:8px;
               font-size:11px; padding:4px 0; }
.ad-zone-row-head { font-size:10px; letter-spacing:.05em; text-transform:uppercase; }
.ad-zone-bar { height:6px; border-radius:999px; background:var(--color-neutral-800); overflow:hidden; }
.ad-zone-bar > div { height:100%; }
.ad-te-track { position:relative; height:6px; border-radius:999px; margin:8px 0 2px; }
.ad-splits-table { width:100%; border-collapse:collapse; font-size:12px; white-space:nowrap; }
.ad-splits-table th, .ad-splits-table td { text-align:right; padding:6px 10px; border-bottom:1px solid var(--color-divider); }
.ad-splits-table th:first-child, .ad-splits-table td:first-child { text-align:left; }
.ad-splits-table th { color:var(--color-neutral-500); font-weight:500; font-size:10px; text-transform:uppercase; letter-spacing:.05em; }
.ad-splits-table tr:last-child td { border-bottom:none; }
.ad-gear-row { display:grid; grid-template-columns:1fr 76px 100px; align-items:center; gap:8px;
               font-size:12px; padding:7px 0; border-bottom:1px solid var(--color-divider); }
.ad-gear-row-head { font-size:9px; letter-spacing:.05em; text-transform:uppercase; border-bottom:none; padding-bottom:2px; }
.ad-gear-row:last-of-type { border-bottom:none; }

/* ── HR/power chart card (issue 74 feedback) ── */
.ad-chart-zone { font-family:var(--font-heading); font-size:14px; flex:0 0 auto; }
.ad-bounds-bar { position:relative; display:flex; height:8px; border-radius:999px; overflow:visible; margin-top:6px; }
.ad-bounds-bar > div:not(.ad-chart-marker) { height:100%; }
.ad-bounds-bar > div:first-child { border-radius:999px 0 0 999px; }
.ad-bounds-bar > div:not(.ad-chart-marker):last-child { border-radius:0 999px 999px 0; }
.ad-chart-marker { position:absolute; top:50%; width:12px; height:12px; border-radius:50%;
  transform:translate(-50%,-50%); border:2px solid var(--color-bg); box-shadow:0 0 0 1px var(--color-neutral-700);
  transition:left .08s linear; }

/* ── route map (issue 74 feedback) ── */
#activity-map { height:220px; background:var(--color-neutral-900); }
.ad-map-weather { position:absolute; top:10px; right:10px; z-index:400; display:flex; flex-direction:column; gap:4px;
  background:var(--color-backdrop); backdrop-filter:blur(6px); border-radius:8px; padding:6px 9px;
  font-size:11px; color:var(--color-neutral-200); }
@media (max-width:600px) {
  #activity-map .leaflet-control-zoom, #activity-map .leaflet-control-attribution { display:none; }
}
""" + _ICON_CSS


# ── PANEL: TODAY ─────────────────────────────────────────────────────────────
# The unified Today screen (design 3a/3b): readiness, today's session (the
# planned workout joined with the Garmin activity that completed it — or a
# rest day), tomorrow and this week against the plan always come first, then
# an "In Focus" square you swipe between Training status and Recovery.

_PH_PATHS = {
    'check-circle': '<path d="M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm45.66,85.66-56,56a8,8,0,0,1-11.32,0l-24-24a8,8,0,0,1,11.32-11.32L112,148.69l50.34-50.35a8,8,0,0,1,11.32,11.32Z"/>',
    'circle': '<path d="M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm0,192a88,88,0,1,1,88-88A88.1,88.1,0,0,1,128,216Z"/>',
    'minus-circle': '<path d="M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm40,112H88a8,8,0,0,1,0-16h80a8,8,0,0,1,0,16Z"/>',
    'moon': '<path d="M233.54,142.23a8,8,0,0,0-8-2,88.08,88.08,0,0,1-109.8-109.8,8,8,0,0,0-10-10,104.84,104.84,0,0,0-52.91,37A104,104,0,0,0,136,224a103.09,103.09,0,0,0,62.52-20.88,104.84,104.84,0,0,0,37-52.91A8,8,0,0,0,233.54,142.23ZM188.9,190.34A88,88,0,0,1,65.66,67.11a89,89,0,0,1,31.4-26A106,106,0,0,0,96,56,104.11,104.11,0,0,0,200,160a106,106,0,0,0,14.92-1.06A89,89,0,0,1,188.9,190.34Z"/>',
    'gauge': '<path d="M207.06,72.67A111.24,111.24,0,0,0,128,40h-.4C66.07,40.21,16,91,16,153.13V176a16,16,0,0,0,16,16H224a16,16,0,0,0,16-16V152A111.25,111.25,0,0,0,207.06,72.67ZM224,176H119.71l54.76-75.3a8,8,0,0,0-12.94-9.42L99.92,176H32V153.13c0-3.08.15-6.12.43-9.13H56a8,8,0,0,0,0-16H35.27c10.32-38.86,44-68.24,84.73-71.66V80a8,8,0,0,0,16,0V56.33A96.14,96.14,0,0,1,221,128H200a8,8,0,0,0,0,16h23.67c.21,2.65.33,5.31.33,8Z"/>',
    'caret-right': '<path d="M181.66,133.66l-80,80a8,8,0,0,1-11.32-11.32L164.69,128,90.34,53.66a8,8,0,0,1,11.32-11.32l80,80A8,8,0,0,1,181.66,133.66Z"/>',
    'caret-left': '<path d="M165.66,202.34a8,8,0,0,1-11.32,11.32l-80-80a8,8,0,0,1,0-11.32l80-80a8,8,0,0,1,11.32,11.32L91.31,128Z"/>',
    'lightning': '<path d="M215.79,118.17a8,8,0,0,0-5-5.66L153.18,90.9l14.66-73.33a8,8,0,0,0-13.69-7l-112,120a8,8,0,0,0,3,13l57.63,21.61L88.16,238.43a8,8,0,0,0,13.69,7l112-120A8,8,0,0,0,215.79,118.17ZM109.37,214l10.47-52.38a8,8,0,0,0-5-9.06L62,132.71l84.62-90.66L136.16,94.43a8,8,0,0,0,5,9.06l52.8,19.8Z"/>',
    'trophy': '<path d="M232,64H208V48a8,8,0,0,0-8-8H56a8,8,0,0,0-8,8V64H24A16,16,0,0,0,8,80V96a40,40,0,0,0,40,40h3.65A80.13,80.13,0,0,0,120,191.61V216H96a8,8,0,0,0,0,16h64a8,8,0,0,0,0-16H136V191.58c31.94-3.23,58.44-25.64,68.08-55.58H208a40,40,0,0,0,40-40V80A16,16,0,0,0,232,64ZM48,120A24,24,0,0,1,24,96V80H48v32q0,4,.39,8Zm144-8.9c0,35.52-29,64.64-64,64.9a64,64,0,0,1-64-64V56H192ZM232,96a24,24,0,0,1-24,24h-.5a81.81,81.81,0,0,0,.5-8.9V80h24Z"/>',
    'arrows-clockwise': '<path d="M224,48V96a8,8,0,0,1-8,8H168a8,8,0,0,1,0-16h28.69L182.06,73.37a79.56,79.56,0,0,0-56.13-23.43h-.45A79.52,79.52,0,0,0,69.59,72.71,8,8,0,0,1,58.41,61.27a96,96,0,0,1,135,.79L208,76.69V48a8,8,0,0,1,16,0ZM186.41,183.29a80,80,0,0,1-112.47-.66L59.31,168H88a8,8,0,0,0,0-16H40a8,8,0,0,0-8,8v48a8,8,0,0,0,16,0V179.31l14.63,14.63A95.43,95.43,0,0,0,130,222.06h.53a95.36,95.36,0,0,0,67.07-27.33,8,8,0,0,0-11.18-11.44Z"/>',
    'chart-line': '<path d="M232,208a8,8,0,0,1-8,8H32a8,8,0,0,1-8-8V48a8,8,0,0,1,16,0v94.37L90.73,98a8,8,0,0,1,10.07-.38l58.81,44.11L218.73,90a8,8,0,1,1,10.54,12l-64,56a8,8,0,0,1-10.07.38L96.39,114.29,40,163.63V200H224A8,8,0,0,1,232,208Z"/>',
    'calendar-blank': '<path d="M208,32H184V24a8,8,0,0,0-16,0v8H88V24a8,8,0,0,0-16,0v8H48A16,16,0,0,0,32,48V208a16,16,0,0,0,16,16H208a16,16,0,0,0,16-16V48A16,16,0,0,0,208,32ZM72,48v8a8,8,0,0,0,16,0V48h80v8a8,8,0,0,0,16,0V48h24V80H48V48ZM208,208H48V96H208V208Z"/>',
    'arrow-counter-clockwise': '<path d="M224,128a96,96,0,0,1-94.71,96H128A95.38,95.38,0,0,1,62.1,197.8a8,8,0,0,1,11-11.63A80,80,0,1,0,71.43,71.39a3.07,3.07,0,0,1-.26.25L44.59,96H72a8,8,0,0,1,0,16H24a8,8,0,0,1-8-8V56a8,8,0,0,1,16,0V85.8L60.25,60A96,96,0,0,1,224,128Z"/>',
    'flag-checkered': '<path d="M227.32,48.75A8,8,0,0,0,218.76,50c-28,24.22-51.72,12.48-79.21-1.13C111.07,34.76,78.78,18.79,42.76,50A8,8,0,0,0,40,56V224a8,8,0,0,0,16,0V179.77c26.79-21.16,49.87-9.75,76.45,3.41,28.49,14.09,60.77,30.06,96.79-1.13a8,8,0,0,0,2.76-6V56A8,8,0,0,0,227.32,48.75ZM216,71.6v40.65c-14,11.06-27,13.22-40,10.88V79.34A60.05,60.05,0,0,0,216,71.6Zm-56,3.76v43c-6.66-2.67-13.43-6-20.45-9.48-8.82-4.37-18-8.91-27.55-12.18v-43c6.66,2.66,13.43,6,20.45,9.48C141.27,67.55,150.46,72.09,160,75.36ZM96,48.91V92.69a60.06,60.06,0,0,0-40,7.75V59.78C70,48.72,83,46.57,96,48.91ZM86.58,152A60.06,60.06,0,0,0,56,160.43V119.78c14-11.06,27-13.22,40-10.88v43.8A65.61,65.61,0,0,0,86.58,152ZM112,156.67v-43c6.66,2.66,13.43,6,20.45,9.48,8.82,4.37,18,8.9,27.55,12.17v43c-6.66-2.67-13.43-6-20.45-9.48C130.73,164.47,121.54,159.94,112,156.67Zm64,26.45v-43.8a65.61,65.61,0,0,0,9.42.72A60.11,60.11,0,0,0,216,131.57v40.68C202,183.31,189,185.46,176,183.12Z"/>',
    'check': '<path d="M229.66,77.66l-128,128a8,8,0,0,1-11.32,0l-56-56a8,8,0,0,1,11.32-11.32L96,188.69,218.34,66.34a8,8,0,0,1,11.32,11.32Z"/>',
    'caret-down': '<path d="M213.66,101.66l-80,80a8,8,0,0,1-11.32,0l-80-80A8,8,0,0,1,53.66,90.34L128,164.69l74.34-74.35a8,8,0,0,1,11.32,11.32Z"/>',
    'caret-up': '<path d="M213.66,165.66a8,8,0,0,1-11.32,0L128,91.31,53.66,165.66a8,8,0,0,1-11.32-11.32l80-80a8,8,0,0,1,11.32,0l80,80A8,8,0,0,1,213.66,165.66Z"/>',
    'x': '<path d="M205.66,194.34a8,8,0,0,1-11.32,11.32L128,139.31,61.66,205.66a8,8,0,0,1-11.32-11.32L116.69,128,50.34,61.66A8,8,0,0,1,61.66,50.34L128,116.69l66.34-66.35a8,8,0,0,1,11.32,11.32L139.31,128Z"/>',
    'arrows-left-right': '<path d="M213.66,181.66l-32,32a8,8,0,0,1-11.32-11.32L188.69,184H48a8,8,0,0,1,0-16H188.69l-18.35-18.34a8,8,0,0,1,11.32-11.32l32,32A8,8,0,0,1,213.66,181.66Zm-139.32-64a8,8,0,0,0,11.32-11.32L67.31,88H208a8,8,0,0,0,0-16H67.31L85.66,53.66A8,8,0,0,0,74.34,42.34l-32,32a8,8,0,0,0,0,11.32Z"/>',
    'bicycle': '<path d="M208,112a47.81,47.81,0,0,0-16.93,3.09L165.93,72H192a8,8,0,0,1,8,8,8,8,0,0,0,16,0,24,24,0,0,0-24-24H152a8,8,0,0,0-6.91,12l11.65,20H99.26L82.91,60A8,8,0,0,0,76,56H48a8,8,0,0,0,0,16H71.41L85.12,95.51,69.41,117.06a48.13,48.13,0,1,0,12.92,9.44l11.59-15.9L125.09,164A8,8,0,1,0,138.91,156l-30.32-52h57.48l11.19,19.17A48,48,0,1,0,208,112ZM80,160a32,32,0,1,1-20.21-29.74l-18.25,25a8,8,0,1,0,12.92,9.42l18.25-25A31.88,31.88,0,0,1,80,160Zm128,32a32,32,0,0,1-22.51-54.72L201.09,164A8,8,0,1,0,214.91,156L199.3,129.21A32,32,0,1,1,208,192Z"/>',
    'swimming-pool': '<path d="M88,149.39a8,8,0,0,0,8-8V128h64v15.29a8,8,0,0,0,16,0V32a8,8,0,0,0-16,0V48H96V32a8,8,0,0,0-16,0V141.39A8,8,0,0,0,88,149.39ZM96,112V96h64v16Zm64-48V80H96V64ZM24,168a8,8,0,0,1,8-8c14.42,0,22.19,5.18,28.44,9.34C66,173.06,70.42,176,80,176s14-2.94,19.56-6.66c6.24-4.16,14-9.34,28.43-9.34s22.2,5.18,28.44,9.34c5.58,3.72,10,6.66,19.57,6.66s14-2.94,19.56-6.66c6.25-4.16,14-9.34,28.44-9.34a8,8,0,0,1,0,16c-9.58,0-14,2.94-19.56,6.66-6.25,4.16-14,9.34-28.44,9.34s-22.2-5.18-28.44-9.34C142,178.94,137.57,176,128,176s-14,2.94-19.56,6.66c-6.24,4.16-14,9.34-28.43,9.34s-22.19-5.18-28.44-9.34C46,178.94,41.58,176,32,176A8,8,0,0,1,24,168Zm208,40a8,8,0,0,1-8,8c-9.58,0-14,2.94-19.56,6.66-6.25,4.16-14,9.34-28.44,9.34s-22.2-5.18-28.44-9.34C142,218.94,137.57,216,128,216s-14,2.94-19.56,6.66c-6.24,4.16-14,9.34-28.43,9.34s-22.19-5.18-28.44-9.34C46,218.94,41.58,216,32,216a8,8,0,0,1,0-16c14.42,0,22.19,5.18,28.44,9.34C66,213.06,70.42,216,80,216s14-2.94,19.56-6.66c6.24-4.16,14-9.34,28.43-9.34s22.2,5.18,28.44,9.34c5.58,3.72,10,6.66,19.57,6.66s14-2.94,19.56-6.66c6.25-4.16,14-9.34,28.44-9.34A8,8,0,0,1,232,208Z"/>',
    'sneaker-move': '<path d="M231.16,166.63l-28.63-14.31A47.74,47.74,0,0,1,176,109.39V80a8,8,0,0,0-8-8,48.05,48.05,0,0,1-48-48,8,8,0,0,0-12.83-6.37L30.13,76l-.2.16a16,16,0,0,0-1.24,23.75L142.4,213.66a8,8,0,0,0,5.66,2.34H224a16,16,0,0,0,16-16V180.94A15.92,15.92,0,0,0,231.16,166.63ZM224,200H151.37L40,88.63l12.87-9.76,38.79,38.79A8,8,0,0,0,103,106.34L65.74,69.11l40-30.31A64.15,64.15,0,0,0,160,87.5v21.89a63.65,63.65,0,0,0,35.38,57.24L224,180.94ZM70.8,184H32a8,8,0,0,1,0-16H70.8a8,8,0,1,1,0,16Zm40,24a8,8,0,0,1-8,8H48a8,8,0,0,1,0-16h54.8A8,8,0,0,1,110.8,208Z"/>',
    'mountains': '<path d="M164,80a28,28,0,1,0-28-28A28,28,0,0,0,164,80Zm0-40a12,12,0,1,1-12,12A12,12,0,0,1,164,40Zm90.88,155.92-54.56-92.08A15.87,15.87,0,0,0,186.55,96h0a15.85,15.85,0,0,0-13.76,7.84L146.63,148l-44.84-76.1a16,16,0,0,0-27.58,0L1.11,195.94A8,8,0,0,0,8,208H248a8,8,0,0,0,6.88-12.08ZM88,80l23.57,40H64.43ZM22,192l33-56h66l18.74,31.8,0,0L154,192Zm150.57,0-16.66-28.28L186.55,112,234,192Z"/>',
    'volleyball': '<path d="M128,24A104,104,0,1,0,232,128,104.11,104.11,0,0,0,128,24Zm81.74,136.58a88,88,0,0,1-93.49,3.78L132.62,136h83A87.16,87.16,0,0,1,209.74,160.58ZM91.12,48.11a87.57,87.57,0,0,1,24.22-7.2,88,88,0,0,1,50,79.09H132.62ZM215.63,120H181.37a104.18,104.18,0,0,0-35.78-78.23A88.18,88.18,0,0,1,215.63,120ZM77.27,56.13,94.39,85.78a104.14,104.14,0,0,0-49.86,70.09A87.95,87.95,0,0,1,77.27,56.13ZM58.9,182.43a88,88,0,0,1,43.49-82.79L118.76,128,77.27,199.87A88.62,88.62,0,0,1,58.9,182.43ZM128,216a87.5,87.5,0,0,1-36.88-8.11l17.13-29.67a104.23,104.23,0,0,0,85.53,8.17A87.81,87.81,0,0,1,128,216Z"/>',
    'barbell': '<path d="M248,120h-8V88a16,16,0,0,0-16-16H208V64a16,16,0,0,0-16-16H168a16,16,0,0,0-16,16v56H104V64A16,16,0,0,0,88,48H64A16,16,0,0,0,48,64v8H32A16,16,0,0,0,16,88v32H8a8,8,0,0,0,0,16h8v32a16,16,0,0,0,16,16H48v8a16,16,0,0,0,16,16H88a16,16,0,0,0,16-16V136h48v56a16,16,0,0,0,16,16h24a16,16,0,0,0,16-16v-8h16a16,16,0,0,0,16-16V136h8a8,8,0,0,0,0-16ZM32,168V88H48v80Zm56,24H64V64H88V192Zm104,0H168V64h24V175.82c0,.06,0,.12,0,.18s0,.12,0,.18V192Zm32-24H208V88h16Z"/>',
    'person-simple-walk': '<path d="M152,80a32,32,0,1,0-32-32A32,32,0,0,0,152,80Zm0-48a16,16,0,1,1-16,16A16,16,0,0,1,152,32Zm64,112a8,8,0,0,1-8,8c-35.31,0-52.95-17.81-67.12-32.12-2.74-2.77-5.36-5.4-8-7.84l-13.43,30.88,37.2,26.57A8,8,0,0,1,160,176v56a8,8,0,0,1-16,0V180.12l-31.07-22.2L79.34,235.19A8,8,0,0,1,72,240a7.84,7.84,0,0,1-3.19-.67,8,8,0,0,1-4.15-10.52l54.08-124.37c-9.31-1.65-20.92,1.2-34.7,8.58a163.88,163.88,0,0,0-30.57,21.77,8,8,0,0,1-10.95-11.66c2.5-2.35,61.69-57.23,98.72-25.08,3.83,3.32,7.48,7,11,10.57C166.19,122.7,179.36,136,208,136A8,8,0,0,1,216,144Z"/>',
}


def _ph(name: str, size: int = 16, color: str | None = None) -> str:
    """An inline Phosphor icon (the icon font is a subset without these)."""
    style = f' style="color:{color}"' if color else ""
    return (f'<svg viewBox="0 0 256 256" width="{size}" height="{size}" fill="currentColor" '
            f'aria-hidden="true" class="phi"{style}>{_PH_PATHS[name]}</svg>')


_STRESS_ZONES = [
    ("Rest", "rest_stress_mins", "#4fae72"),
    ("Low", "low_stress_mins", "#7fc9b0"),
    ("Med", "medium_stress_mins", "#d9a441"),
    ("High", "high_stress_mins", "#cf5a4e"),
]

# Plan sports' colours (the plan viewer's own), for session cards.
_PLAN_SPORT_COLORS = {
    "swim": "#5eb8c9", "bike": "#7fb87a", "run": "#d99a5e", "strength": "#9184d9",
    "brick": "#c97fa0", "race": "#d9b35a", "rest": "#7c8194", "other": "#7c8194",
}
_DONE_COLOR = "#7fb87a"
_SKIPPED_COLOR = "#d9a441"


def _plan_color(sport) -> str:
    return _PLAN_SPORT_COLORS.get(sport or "other", _PLAN_SPORT_COLORS["other"])


def _fmt_session_dur(minutes) -> str | None:
    """'40 min', '4h', '4h 45m' — the plan viewer's way of writing durations."""
    if not minutes:
        return None
    h, m = divmod(round(minutes), 60)
    return f"{h}h {m}m" if h and m else (f"{h}h" if h else f"{m} min")


def _workout_distance(w: dict) -> str | None:
    if w.get("distanceKm") is not None:
        return f"{_trim(w['distanceKm'], 2)} km"
    if w.get("distanceMeters") is not None:
        return f"{w['distanceMeters']:,} m"
    return None


def _workout_line(w: dict, planned_prefix: bool = False) -> str:
    """"4h 45m · 115 km · Zone 1-2" — duration, type (for a test) or zone."""
    dur = _fmt_session_dur(w.get("durationMinutes"))
    if dur and planned_prefix:
        dur = f"Planned {dur}"
    kind = (w.get("type") or "").capitalize() if w.get("is_test") else None
    parts = [dur, kind, _workout_distance(w), None if w.get("is_test") else w.get("primaryZone")]
    return " · ".join(_e(p) for p in parts if p)


def _readiness_card(data: dict) -> str:
    training = (data.get("training") or {}).get("readiness") or {}
    readiness = data.get("readiness") or {}
    if not training and data.get("training_err"):
        return f'<div class="card err">Training readiness unavailable — {_e(data.get("training_err"))}</div>'
    level = training.get("level")
    color = _readiness_color(level)
    hrv = readiness.get("hrv") or {}
    stats = readiness.get("daily_stats") or {}
    sleep_h, sleep_m = _fmt_hm_clock((data.get("sleep") or {}).get("total_sleep_hrs"))
    sub = " · ".join(p for p in (
        f"HRV {_label(hrv.get('status')).lower()}" if hrv.get("status") else None,
        f"slept {sleep_h}h{sleep_m:02d}" if sleep_h is not None else None) if p)
    title = _label(training.get("feedback_short")) if training.get("feedback_short") else _label(level)
    resting = stats.get("resting_hr")
    if resting is None:
        resting = ((data.get("health") or {}).get("heart_rate") or {}).get("resting_hr")

    def stat(label, value, unit):
        shown = f'{_num(value)}<span style="font-size:12px;color:var(--color-neutral-500)"> {unit}</span>' if value is not None and unit else _num(value)
        return f'<div><div class="t-kick">{label}</div><div style="font-size:15px">{shown}</div></div>'

    return f"""
    <div class="t-card" style="display:flex;flex-direction:column;gap:10px">
      <div class="t-kick">Readiness</div>
      <div style="display:flex;align-items:center;gap:14px">
        <div class="t-ring" style="box-shadow:inset 0 0 0 4px {color}">{_num(training.get("score"))}</div>
        <div style="flex:1;min-width:0">
          <div style="font-size:17px;font-weight:500">{title or "&mdash;"}</div>
          <div class="t-sub">{sub or "&mdash;"}</div>
        </div>
      </div>
      <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding-top:10px;border-top:1px solid var(--color-divider-soft)">
        {stat("HRV", hrv.get("last_night_avg"), "ms")}{stat("Resting HR", resting, "bpm")}{stat("Battery", (readiness.get("body_battery") or {}).get("current_level"), "")}
      </div>
    </div>"""


def _plan_workout_attrs(w: dict) -> str:
    """Makes a Today / Tomorrow card open its workout's dialog right here
    (``openPlanWorkout``, with the markup from ``_plan_workout_template``)."""
    if not w.get("id"):
        return ""
    return (f' data-plan-workout="{_e(w["id"])}" role="button" tabindex="0"'
            f' aria-label="{_e(w.get("name") or "Planned workout")} details"')


def _plan_workout_template(w: dict, when: str, token: str | None) -> str:
    """The workout dialog's content for one of Today's plan sessions — the
    plan viewer's dialog, read-only, in the activity sheet. Editing and
    ticking stay in the plan, one tap away."""
    color = _plan_color(w["sport"])
    tag = "font-size:11px;padding:3px 10px;border-radius:6px"
    outline = f'<span style="{tag};box-shadow:inset 0 0 0 1px var(--color-neutral-700);color:var(--color-neutral-300)">'
    tags = [f'<span style="{tag};background:color-mix(in srgb, {color} 16%, transparent);color:{color}">{_e(w["sport"])}</span>']
    tags += [f"{outline}{_e(t)}</span>" for t in (
        w.get("type"), when, _fmt_session_dur(w.get("durationMinutes")), _workout_distance(w), w.get("primaryZone")) if t]
    act = w.get("activity")
    done = ""
    if w.get("completed"):
        if act:
            facts = " · ".join(p for p in (f"{_trim(act['distance_km'], 2)} km" if act.get("distance_km") else None,
                                           _fmt_session_dur(act.get("duration_min"))) if p)
            done = f"""
        <div class="t-act actcard-click" onclick="openActivityModal({int(act['id'])})" role="button" tabindex="0">
          {_ph("check-circle", 18, _DONE_COLOR)}
          <div style="flex:1;min-width:0;font-size:13px;text-transform:none">Done with {_e(act.get("name") or "Garmin activity")}
            <div style="font-size:11px;color:var(--color-neutral-500)">{_e(facts)}</div></div>
          {_ph("caret-right", 14, "var(--color-neutral-600)")}
        </div>"""
        else:
            done = (f'<div style="display:flex;align-items:center;gap:6px;font-size:12px;color:{_DONE_COLOR}">'
                    f'{_ph("check-circle", 15)}Done</div>')
    desc = (f'<div style="font-size:13px;color:var(--color-neutral-300)">{_e(w["description"])}</div>'
            if w.get("description") else "")
    details = (f'<div class="pw-details">{_e(w["details"])}</div>' if w.get("details") else "")
    query = {"workout": w["id"], **({"token": token} if token else {})}
    return f"""
    <template id="plan-workout-{_e(w['id'])}">
      <div class="pw">
        <div style="font-size:18px;font-weight:500;padding-right:28px">{_e(w.get("name"))}</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px">{"".join(tags)}</div>
        {done}{desc}{details}
        <a class="t-btn" href="{_e('/training-plan?' + urlencode(query))}">Open in plan {_ph("caret-right", 14)}</a>
      </div>
    </template>"""


def _today_activities_card(acts: list[dict], rest_day: bool) -> str:
    """Garmin activities from today that no plan session is linked to — on a
    rest day, everything done today."""
    rows = ""
    for act in acts:
        icon, tint = _sport_style(act.get("type"))
        facts = " · ".join(p for p in (
            f"{_trim(act['distance_km'], 2)} km" if act.get("distance_km") else None,
            _fmt_session_dur(act.get("duration_min"))) if p)
        aid = int(act["id"])
        rows += f"""
      <div class="t-act actcard-click" onclick="openActivityModal({aid})" role="button" tabindex="0"
          onkeydown="if(event.key==='Enter'||event.key===' '){{event.preventDefault();openActivityModal({aid})}}">
        <i class="ph" style="font-size:18px;color:{tint}">{icon}</i>
        <div style="flex:1;min-width:0">
          <div style="font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="{_e(act.get("name"))}">{_e(act.get("name"))}</div>
          <div style="font-size:11px;color:var(--color-neutral-500)">{_e(facts)}</div>
        </div>
        {_ph("caret-right", 14, "var(--color-neutral-600)")}
      </div>"""
    kick = "Done today" if rest_day else "Also today"
    return f"""
    <div class="t-card" style="display:flex;flex-direction:column;gap:8px">
      <div class="t-kick">{kick}</div>{rows}
    </div>"""


def _session_line(w: dict, planned_prefix: bool = False) -> str:
    """The plan's start time ahead of :func:`_workout_line`: "18:30 · 25 min"."""
    line = _workout_line(w, planned_prefix)
    start = _e(w["startTime"]) if w.get("startTime") else ""
    return f"{start} · {line}" if start and line else (start or line)


def _sessions_card(workouts: list[dict], ftp_test: dict | None) -> str:
    """Today's sessions as one swipeable card: the next unfinished session
    first (by start time), completed ones after, dots showing the position.
    A single session is just its card."""
    if len(workouts) == 1:
        return _session_card(workouts[0], ftp_test)
    # Session 1 is the earliest scheduled; the card opens on the first one not
    # yet done (or the last, once they all are).
    ordered = sorted(enumerate(workouts), key=lambda iw: (iw[1].get("startTime") or "99:99", iw[0]))
    n = len(ordered)
    start = next((i for i, (_, w) in enumerate(ordered) if not w.get("completed")), n - 1)
    cards = "".join(
        f'<div class="sess-slide">{_session_card(w, ftp_test, f"Today&rsquo;s session &middot; {i} of {n}")}</div>'
        for i, (_, w) in enumerate(ordered, 1))
    dots = "".join(f'<button type="button" class="focus-dot{" on" if i == start else ""}" data-sess-dot="{i}" '
                   f'aria-label="Session {i + 1} of {n}"></button>' for i in range(n))
    return f"""
    <div class="sessions" data-sess-start="{start}" style="display:flex;flex-direction:column;gap:8px;min-width:0">
      <div class="sess-track" tabindex="0" aria-label="Today&rsquo;s sessions">{cards}</div>
      <div style="display:flex;justify-content:center;align-items:center;gap:10px">
        <button type="button" class="sess-nav" data-sess-step="-1" aria-label="Previous session">{_ph("caret-left", 13)}</button>
        <div style="display:flex;gap:6px">{dots}</div>
        <button type="button" class="sess-nav" data-sess-step="1" aria-label="Next session">{_ph("caret-right", 13)}</button>
      </div>
    </div>"""


def _session_card(w: dict, ftp_test: dict | None, kick: str = "Today&rsquo;s session") -> str:
    color = _plan_color(w["sport"])
    done = w.get("completed")
    status = (f'<div style="display:flex;align-items:center;gap:5px;font-size:11px;color:{_DONE_COLOR}">'
              f'{_ph("check-circle", 15)}Done</div>') if done else ""
    act = w.get("activity")
    act_row = _session_activity_row(act)
    ftp_row = _session_ftp_row(w, ftp_test)
    open_attrs = _plan_workout_attrs(w)
    desc_row = (f'<div class="t-desc">{_e(w["description"])}</div>' if w.get("description") else "")
    if _is_strength_model(w.get("steps")):
        desc_row += _ts_mobile(w, w["steps"])
    return f"""
    <div class="t-card t-session{' t-link' if open_attrs else ''}"{open_attrs} style="border-left:3px solid {color}">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <div class="t-kick" style="color:var(--color-accent)">{kick}</div>{status}
      </div>
      <div><div style="font-size:17px;font-weight:500">{_e(w.get("name"))}</div>
        <div class="t-sub">{_session_line(w, planned_prefix=bool(act))}</div></div>
      {desc_row}{act_row}{ftp_row}
    </div>"""


def _session_activity_row(act: dict | None) -> str:
    """The Garmin activity that completed a session, opening its sheet."""
    act_row = ""
    if act:
        icon, tint = _sport_style(act.get("type"))
        facts = " · ".join(p for p in (
            f"{_trim(act['distance_km'], 2)} km" if act.get("distance_km") else None,
            _fmt_session_dur(act.get("duration_min")),
            "from Garmin") if p)
        act_row = f"""
      <div class="t-act actcard-click" onclick="openActivityModal({int(act['id'])})" role="button" tabindex="0"
          onkeydown="if(event.key==='Enter'||event.key===' '){{event.preventDefault();openActivityModal({int(act['id'])})}}">
        <i class="ph" style="font-size:18px;color:{tint}">{icon}</i>
        <div style="flex:1;min-width:0">
          <div style="font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="{_e(act.get("name"))}">{_e(act.get("name"))}</div>
          <div style="font-size:11px;color:var(--color-neutral-500)">{_e(facts)}</div>
        </div>
      </div>"""
    return act_row


def _session_ftp_row(w: dict, ftp_test: dict | None) -> str:
    """On an FTP test session: the prompt to update FTP, or what it was set to."""
    ftp_row = ""
    if ftp_test and ftp_test.get("workout_id") == w.get("id"):
        if ftp_test.get("applied"):
            ftp_row = (f'<div style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--color-neutral-400)">'
                       f'{_ph("check-circle", 14, _DONE_COLOR)}Plan FTP set to {_e(ftp_test["estimate"])} W from this test</div>')
        else:
            ftp_row = (f'<button type="button" class="t-btn" data-ftp-open>{_ph("gauge", 15)}Update FTP from test</button>')
    return ftp_row


def _rest_day_card() -> str:
    return f"""
    <div class="t-card" style="box-shadow:0 0 0 1px var(--color-neutral-700);border-left:3px solid #7c8194;
        display:flex;align-items:center;gap:14px">
      <div class="t-tile" style="background:rgba(124,129,148,.18);color:var(--color-neutral-300)">{_ph("moon", 20)}</div>
      <div style="flex:1">
        <div class="t-kick" style="color:var(--color-accent)">Today</div>
        <div style="font-size:17px;font-weight:500">Rest day</div>
        <div class="t-sub">Nothing planned. Easy walk if you feel like moving.</div>
      </div>
    </div>"""


def _tomorrow_card(workouts: list[dict]) -> str:
    """Tomorrow's first session; tapping it opens that workout's dialog."""
    if workouts:
        w = workouts[0]
        color = _plan_color(w["sport"])
        extra = f" · +{len(workouts) - 1} more" if len(workouts) > 1 else ""
        body = (f'<div style="font-size:14px;font-weight:500">{_e(w.get("name"))}</div>'
                f'<div class="t-sub">{_workout_line(w)}{extra}</div>')
        tag = (f'<span style="font-size:10px;padding:3px 9px;border-radius:6px;'
               f'background:color-mix(in srgb, {color} 16%, transparent);color:{color}">{_e(w["sport"])}</span>')
    else:
        body = '<div style="font-size:14px;font-weight:500">Rest day</div>'
        tag = ""
    inner = f'<div style="flex:1;min-width:0"><div class="t-kick">Tomorrow</div>{body}</div>{tag}'
    if workouts and workouts[0].get("id"):
        return f"""
    <div class="t-card t-link"{_plan_workout_attrs(workouts[0])} style="padding:12px 14px;display:flex;align-items:center;gap:12px">
      {inner}{_ph("caret-right", 16, "var(--color-neutral-600)")}
    </div>"""
    return f"""
    <div class="t-card" style="padding:12px 14px;display:flex;align-items:center;gap:12px">{inner}</div>"""


def _week_card(week: dict) -> str:
    done, total = week.get("done_hours") or 0, week.get("plan_hours") or 0
    pct = min(100, round(done / total * 100)) if total else 0
    days = ""
    for d in week.get("days") or []:
        if d["state"] == "done":
            mark = _ph("check-circle", 16, d["color"])
        elif d["state"] == "skipped":
            mark = _ph("minus-circle", 16, _SKIPPED_COLOR)
        elif d["state"] == "planned":
            mark = _ph("circle", 16, d["color"])
        else:
            mark = _ph("moon", 16, "var(--color-neutral-500)")
        letter_style = "color:var(--color-text);font-weight:600" if d["is_today"] else "color:var(--color-neutral-600)"
        days += (f'<div style="display:flex;flex-direction:column;align-items:center;gap:5px">'
                 f'<span style="font-size:10px;{letter_style}">{d["letter"]}</span>{mark}</div>')
    return f"""
    <div class="t-card" style="display:flex;flex-direction:column;gap:10px">
      <div style="display:flex;justify-content:space-between;align-items:baseline">
        <div class="t-kick">This week</div>
        <div style="font-size:12px;color:var(--color-neutral-300)">{_trim(done, 1)} of {_trim(total, 1)} h</div>
      </div>
      <div style="height:6px;border-radius:999px;background:var(--color-neutral-800);overflow:hidden">
        <div style="width:{pct}%;height:100%;background:var(--color-accent);border-radius:999px"></div></div>
      <div style="display:grid;grid-template-columns:repeat(7,1fr);gap:4px">{days}</div>
    </div>"""


def _no_plan_card(token: str | None) -> str:
    return f"""
    <div class="t-card" style="display:flex;align-items:center;gap:12px">
      <div style="flex:1"><div class="t-kick">Training plan</div>
        <div style="font-size:14px;font-weight:500">No active plan</div>
        <div class="t-sub">Upload one to see today&rsquo;s session and this week here.</div></div>
      <a class="t-btn" style="flex:0 0 auto;padding:6px 10px" href="{_e(_pwa_asset_url('/training-plan/upload', token))}">Upload</a>
    </div>"""


def _focus_card(title: str, body: str, gap: int = 14, href: str | None = None) -> str:
    # A card with an href opens its detail page (tools/recovery.py,
    # tools/training_status_page.py).
    tag, link = ("a", f' href="{_e(href)}"') if href else ("div", "")
    return f"""
      <{tag} class="focus-card{" t-link" if href else ""}"{link} data-title="{_e(title)}" style="gap:{gap}px">
        <div style="display:flex;align-items:center;justify-content:space-between">
          <div style="font-size:15px;font-weight:500">{_e(title)}</div>{_ph("caret-right", 16, "var(--color-neutral-600)")}
        </div>
        {body}
      </{tag}>"""


def _focus_training_status(data: dict, days: int = 7, token: str | None = None) -> str:
    """The Training status card: a week of daily status on a phone, the four
    weeks the history holds on the desktop Today."""
    ts = data.get("training_status") or {}
    history = (data.get("training_status_daily_history") or [])[-days:]
    status_raw = ts.get("status")
    label, color = _training_status_info(status_raw)
    load_focus = _label(ts.get("load_balance")) if ts.get("load_balance") else None
    segs = "".join(
        f'<div class="js-bar" data-date="{_e(_short_date(d.get("date")) or d.get("date"))}" '
        f'data-value="{_e(_training_status_info(d.get("status"))[0])}" '
        f'title="{_e((_short_date(d.get("date")) or str(d.get("date") or "")) + ": " + _training_status_info(d.get("status"))[0])}" style="flex:1;height:16px;border-radius:3px;'
        f'background:{_training_status_info(d.get("status"))[1]}'
        f'{";box-shadow:0 0 0 1px var(--color-text)" if i == len(history) - 1 else ""}"></div>'
        for i, d in enumerate(history)
    )
    strip = ""
    if history:
        strip = f"""
        <div style="display:flex;flex-direction:column;gap:6px">
          <div style="display:flex;gap:3px">{segs}</div>
          <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--color-neutral-600)">
            <span>{_e(_mon_day_short(history[0].get("date")))}</span><span>Today</span></div>
        </div>"""
    acwr = ts.get("acwr")
    ratio = ""
    if acwr is not None:
        pct = _acwr_gauge_pct(acwr)
        acwr_color = "#4fae72" if 26 <= pct <= 66 else "#d9a441"
        ratio = f"""
        <div style="height:1px;background:var(--color-neutral-800)"></div>
        <div style="display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:baseline;gap:8px">
            <div style="flex:1" class="t-kick">Load ratio</div>
            <div style="font-size:22px;font-weight:500;color:{acwr_color}">{acwr:.2f}</div>
            <div style="font-size:12px;color:{acwr_color}">{_label(ts.get("acwr_status"))}</div>
          </div>
          <div style="position:relative;height:22px">
            <div style="position:absolute;left:0;right:0;top:8px;height:6px;border-radius:999px;display:flex;overflow:hidden">
              <div style="width:26%;background:#5b8fd8"></div><div style="width:14%;background:#7fc9b0"></div>
              <div style="width:26%;background:#4fae72"></div><div style="width:14%;background:#d9a441"></div>
              <div style="width:20%;background:#cf5a4e"></div></div>
            <div style="position:absolute;left:{pct:.1f}%;top:1px;width:3px;height:20px;border-radius:2px;
                background:var(--color-text);box-shadow:0 0 0 2px var(--color-surface)"></div>
          </div>
          <div style="display:flex;justify-content:space-between;font-size:10px;color:var(--color-neutral-600)">
            <span>Detraining</span><span>0.8</span><span>Optimal</span><span>1.3</span><span>High risk</span></div>
          <div class="t-ratio-legend" style="font-size:10px;color:var(--color-neutral-600)">Optimal 0.8&ndash;1.3 &middot; below is detraining, above is high risk</div>
        </div>"""
    body = f"""
        <div style="display:flex;align-items:center;gap:12px">
          <div class="t-tile" style="background:color-mix(in srgb, {color} 18%, transparent);color:{color}">{_stroke_icon(_training_status_icon(status_raw), 22)}</div>
          <div style="flex:1;min-width:0">
            <div style="font-size:24px;font-weight:500;color:{color};line-height:1.1">{_e(label)}</div>
            <div class="t-sub" style="color:var(--color-neutral-500)">{f"Load focus · {load_focus}" if load_focus else "&nbsp;"}</div>
          </div>
        </div>{strip}{ratio}"""
    href = _pwa_asset_url("/training-status", token)
    if data.get("today") and data.get("date") != data.get("today"):   # opens the page on the day being viewed
        href += ("&" if "?" in href else "?") + urlencode({"date": data.get("date")})
    return _focus_card("Training status", body, href=href)


def _focus_recovery(data: dict, token: str | None = None) -> str:
    sleep = data.get("sleep") or {}
    readiness = data.get("readiness") or {}
    health = data.get("health") or {}
    total_h, total_m = _fmt_hm_clock(sleep.get("total_sleep_hrs"))
    need_h, need_m = _fmt_hm_clock(sleep.get("sleep_need_hrs"))
    stages = [("Deep", sleep.get("deep_sleep_hrs"), sleep.get("deep_pct"), "#2f4a9e"),
              ("Light", sleep.get("light_sleep_hrs"), sleep.get("light_pct"), "#6f9ce8"),
              ("REM", sleep.get("rem_sleep_hrs"), sleep.get("rem_pct"), "#a07fe0"),
              ("Awake", sleep.get("awake_hrs"), sleep.get("awake_pct"), "#d9a441")]
    bars, legend = "", ""
    for label, hrs, pct, color in stages:
        if hrs is None:
            continue
        h, m = _fmt_hm_clock(hrs)
        bars += (f'<div class="js-bar" data-date="{label}" data-value="{h}h{m:02d}" '
                 f'style="width:{max(pct or 0, 1)}%;background:{color}"></div>')
        if label != "Awake":
            legend += (f'<span style="display:flex;align-items:center;gap:4px"><span style="width:7px;height:7px;'
                       f'border-radius:2px;background:{color}"></span>{label} {h}h{m:02d}</span>')
    total = (f'{total_h}<span style="font-size:13px;color:var(--color-neutral-500)">h</span>{total_m:02d}'
             if total_h is not None else "&mdash;")
    bb = readiness.get("body_battery") or {}
    bb_pct = 0
    if bb.get("current_level") is not None and bb.get("highest"):
        bb_pct = max(2, round(bb["current_level"] / max(bb["highest"], 1) * 100))
    stress = (health or {}).get("stress") or {}
    zones = [(label, stress.get(key), color) for label, key, color in _STRESS_ZONES]
    vmax = max((v or 0) for _, v, _ in zones) or 1
    stress_bars = "".join(
        f'<div class="js-bar" data-date="{label} stress" data-value="{_fmt_dur(v) if v is not None else "No data"}" '
        f'style="flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:5px;height:100%">'
        f'<div style="width:100%;height:{max(round((v or 0) / vmax * 36), 3)}px;border-radius:4px 4px 2px 2px;background:{color}"></div>'
        f'<span style="font-size:10px;color:var(--color-neutral-500)">{label}</span></div>'
        for label, v, color in zones
    )
    body = f"""
        <div style="display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:flex-end;justify-content:space-between">
            <div><div class="t-kick">Last night</div>
              <div style="display:flex;align-items:baseline;gap:6px;margin-top:3px">
                <div style="font-size:24px;font-weight:500;line-height:1">{total}</div>
                <div style="font-size:11px;color:var(--color-neutral-500)">{f"of {need_h}h{need_m:02d}" if need_h is not None else ""}</div>
              </div></div>
            <div style="display:flex;align-items:center;gap:6px"><span style="font-size:11px;color:var(--color-neutral-400)">Score</span>
              <span style="font-size:18px;font-weight:500;color:#6f9ce8">{_num(sleep.get("sleep_score"))}</span></div>
          </div>
          <div style="display:flex;height:18px;gap:2px;border-radius:4px;overflow:hidden">{bars or '<div class="muted" style="font-size:12px">No sleep data.</div>'}</div>
          <div style="display:flex;gap:10px;font-size:10px;color:var(--color-neutral-500)">{legend}</div>
        </div>
        <div style="margin-top:auto;display:flex;flex-direction:column;gap:12px">
        <div style="height:1px;background:var(--color-neutral-800)"></div>
        <div style="display:grid;grid-template-columns:104px minmax(0,1fr);gap:16px;align-items:start">
          <div style="display:flex;flex-direction:column;gap:8px"><div class="t-kick">Body battery</div>
            <div style="display:flex;align-items:flex-end;gap:10px">
              <div style="width:20px;height:56px;border-radius:6px;background:var(--color-neutral-800);display:flex;
                  flex-direction:column;justify-content:flex-end;overflow:hidden">
                <div style="height:{bb_pct}%;background:linear-gradient(#5b8fd8,#3b5bb5)"></div></div>
              <div><div style="font-size:24px;font-weight:500;line-height:1">{_num(bb.get("current_level"))}</div>
                <div style="font-size:10px;color:var(--color-neutral-500)">peak {_num(bb.get("highest"))}</div></div>
            </div></div>
          <div style="display:flex;flex-direction:column;gap:8px"><div class="t-kick">Stress today</div>
            <div style="height:56px;display:flex;align-items:flex-end;gap:8px">{stress_bars}</div></div>
        </div>
        </div>"""
    href = _pwa_asset_url("/recovery", token)
    if data.get("today") and data.get("date") != data.get("today"):   # opens the Recovery page on the day being viewed
        href += ("&" if "?" in href else "?") + urlencode({"date": data.get("date")})
    return _focus_card("Recovery", body, gap=12, href=href)


def _in_focus(data: dict, start: int, token: str | None = None) -> str:
    cards = [_focus_training_status(data, token=token), _focus_recovery(data, token)]
    titles = ["Training status", "Recovery"]
    dots = "".join(f'<button type="button" class="focus-dot{" on" if i == start else ""}" data-focus-dot="{i}" '
                   f'aria-label="{t}"></button>' for i, t in enumerate(titles))
    return f"""
    <div class="focus" data-focus-start="{start}" style="display:flex;flex-direction:column;gap:10px;padding-top:8px">
      <div style="display:flex;justify-content:space-between;align-items:baseline;padding:0 2px">
        <div class="section-title" style="margin:0">In focus</div>
        <div class="focus-title" style="font-size:11px;color:var(--color-neutral-600)">{titles[start]}</div>
      </div>
      <div class="focus-track">{"".join(cards)}</div>
      <div style="display:flex;justify-content:center;gap:6px">{dots}</div>
    </div>"""


_PHASES = {"build": ("Build", "#4fae72"), "taper": ("Taper", "#4aa7d8"),
           "race_day": ("Race day", "#e7e5fe"), "done": ("Done", "#9397ab")}


def _hms(seconds) -> str | None:
    if seconds is None:
        return None
    s = int(round(abs(seconds)))
    h, m, x = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def _dow_mon_day(iso) -> str:
    d = date.fromisoformat(str(iso)[:10])
    return f"{d.strftime('%a %b')} {d.day}"


def _goal_cell(label: str, value: str, sub: str = "", color: str | None = None, value_colored: bool = True) -> str:
    style = f"color:{color}" if color else ""
    return (f'<div><div class="t-kick">{label}</div><div style="font-size:15px;{style if value_colored else ""}">{value}</div>'
            + (f'<div style="font-size:11px;{style or "color:var(--color-neutral-500)"}">{sub}</div>' if sub else "")
            + "</div>")


def _goal_card(g: dict) -> str:
    """Today's goal-race countdown: days left, phase, predicted vs target,
    race-day form (within 6 weeks) and where the taper stands."""
    days = g["days_left"]
    phase, phase_color = _PHASES[g["phase"]]
    ring = ('<span style="font-size:18px;font-weight:500">&#10003;</span>'
            '<span style="font-size:9px;color:var(--color-neutral-500);margin-top:2px">done</span>') if days < 0 else (
        f'<span style="font-size:18px;font-weight:500">{days}</span>'
        f'<span style="font-size:9px;color:var(--color-neutral-500);margin-top:2px">{"day" if days == 1 else "days"}</span>')

    gap = g.get("gap_sec")
    if gap is None:
        gap_text, gap_color = "", None
    elif gap > 0:
        gap_text, gap_color = f"{_hms(gap)} to find", "#d9a441"
    else:
        gap_text, gap_color = f"{_hms(gap)} ahead" if gap else "on target", "#4fae72"

    rf = g.get("race_form")
    if not g.get("show_form"):
        form = _goal_cell("Race-day form", "&mdash;", "Shown 6 weeks out", "var(--color-neutral-500)")
    elif rf is None:
        form = _goal_cell("Race-day form", "&mdash;", "Plan ends before race", "var(--color-neutral-500)")
    else:
        value = f"{'+' if rf['form'] > 0 else ''}{rf['form']}"
        if rf["on_target"]:
            form = _goal_cell("Race-day form", value, "Fresh · on target", "#4aa7d8")
        else:
            why = "Too fresh" if rf["too_fresh"] else rf["zone"]["label"]
            form = _goal_cell("Race-day form", value, f"{why} · target +5 to +15", "#d9a441")

    if days < 0:
        taper = "Race complete. Clear or set a new goal in Settings."
    elif g["days_to_taper"] > 0:
        n = g["days_to_taper"]
        taper = f"Taper starts in {n} day{'' if n == 1 else 's'} ({_dow_mon_day(g['taper_start'])})."
    else:
        taper = "In taper: keep intensity, cut volume."

    return f"""
    <div class="t-card" style="display:flex;flex-direction:column;gap:12px;box-shadow:0 0 0 1px var(--color-accent-700)">
      <div style="display:flex;align-items:center;gap:14px">
        <div class="t-ring" style="display:flex;flex-direction:column;align-items:center;justify-content:center;line-height:1;box-shadow:inset 0 0 0 4px var(--color-accent)">{ring}</div>
        <div style="flex:1;min-width:0">
          <div class="t-kick" style="color:var(--color-accent-400)">Goal race</div>
          <div style="font-size:17px;font-weight:500;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="{_e(g["name"])}">{_e(g["name"])}</div>
          <div class="t-sub" style="color:var(--color-neutral-500)">{_e(_dow_mon_day(g["date"]))} · {_e(g["distance_long"])}</div>
        </div>
        <span style="flex:0 0 auto;font-size:10px;padding:3px 9px;border-radius:6px;
            background:color-mix(in srgb, {phase_color} 16%, transparent);color:{phase_color}">{phase}</span>
      </div>
      <div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding-top:10px;border-top:1px solid var(--color-divider-soft)">
        {_goal_cell("Predicted", _e(_hms(g.get("predicted_sec"))))}
        {_goal_cell("Target", _e(g.get("target")), gap_text, gap_color, value_colored=False)}
        {form}
      </div>
      <div style="font-size:12px;color:var(--color-neutral-400)">{_e(taper)}</div>
    </div>"""


# ── Today on a desktop (≥900px) ──────────────────────────────────────────────
# Its own layout rather than the phone's cards in two columns: today's session
# as a wide hero beside readiness, the week as a seven-day timeline (which
# carries tomorrow), and Training status, Recovery and the goal race side by
# side instead of a swipe. The phone markup is rendered too and the two are
# swapped at 900px, so the phone layout is exactly what it was. Cards sit on a
# six-column grid whose areas depend on the day (session / rest / no plan) and
# on the width (900–1199px or ≥1200px) — see _desk_areas.

_DESK_UP, _DESK_DOWN, _DESK_FLAT = "#4fae72", "#d9a441", "var(--color-neutral-500)"


def _plan_link(token: str | None, workout_id=None) -> str:
    query = {**({"workout": workout_id} if workout_id else {}), **({"token": token} if token else {})}
    return "/training-plan" + ("?" + urlencode(query) if query else "")


def _desk_trend_row(label: str, value, unit: str, series: dict | None, lower_better: bool, stroke: str) -> str:
    """A readiness metric with its last 7 days drawn beside it and today
    against that week's average."""
    vals = [p.get("value") for p in ((series or {}).get("daily") or [])][-7:]
    present = [v for v in vals if v is not None]
    delta = ""
    if value is not None and len(present) >= 3:
        d = value - sum(present) / len(present)
        if round(abs(d)) == 0:
            delta = f'<span class="td-delta" style="color:{_DESK_FLAT}">at 7-day avg</span>'
        else:
            good = d < 0 if lower_better else d > 0
            delta = (f'<span class="td-delta" style="color:{_DESK_UP if good else _DESK_DOWN}">'
                     f'{"+" if d > 0 else "&minus;"}{abs(d):.0f} vs 7-day</span>')
    s = _spark(vals, w=120, h=32, p=3)
    spark = ""
    if s:
        x, y = s["points"][-1]
        spark = (f'<svg viewBox="0 0 120 32" preserveAspectRatio="none" class="td-spark" aria-hidden="true">'
                 f'<line x1="0" x2="120" y1="{s["avgY"]}" y2="{s["avgY"]}" stroke="var(--color-neutral-700)" stroke-width="1" '
                 f'stroke-dasharray="3 4" vector-effect="non-scaling-stroke"></line>'
                 f'<path d="{s["line"]}" fill="none" stroke="{stroke}" stroke-width="1.8" stroke-linejoin="round" '
                 f'vector-effect="non-scaling-stroke"></path>'
                 f'<circle cx="{x}" cy="{y}" r="2.5" fill="{stroke}"></circle></svg>')
    shown = f'{_num(value)}<span class="td-unit"> {unit}</span>' if value is not None else "&mdash;"
    return (f'<div class="td-metric"><div><div class="t-kick">{label}</div>'
            f'<div class="td-metric-v">{shown} {delta}</div></div>{spark}</div>')


def _desk_readiness(data: dict) -> str:
    training = (data.get("training") or {}).get("readiness") or {}
    readiness = data.get("readiness") or {}
    if not training and data.get("training_err"):
        return f'<div class="card err">Training readiness unavailable — {_e(data.get("training_err"))}</div>'
    level, score = training.get("level"), training.get("score")
    color = _readiness_color(level)
    hrv = readiness.get("hrv") or {}
    stats = readiness.get("daily_stats") or {}
    sleep_h, sleep_m = _fmt_hm_clock((data.get("sleep") or {}).get("total_sleep_hrs"))
    sub = " · ".join(p for p in (
        f"HRV {_label(hrv.get('status')).lower()}" if hrv.get("status") else None,
        f"slept {sleep_h}h{sleep_m:02d}" if sleep_h is not None else None) if p)
    title = _label(training.get("feedback_short")) if training.get("feedback_short") else _label(level)
    resting = stats.get("resting_hr")
    if resting is None:
        resting = ((data.get("health") or {}).get("heart_rate") or {}).get("resting_hr")
    metrics = (data.get("trends") or {}).get("metrics") or {}
    pct = max(0, min(100, score)) if isinstance(score, (int, float)) else 0
    bb = readiness.get("body_battery") or {}
    bb_now = bb.get("current_level")
    battery = ""
    if bb_now is not None:
        peak = f' <span class="td-delta" style="color:{_DESK_FLAT}">peak {_num(bb.get("highest"))}</span>' if bb.get("highest") else ""
        battery = (f'<div class="td-metric"><div><div class="t-kick">Body battery</div>'
                   f'<div class="td-metric-v">{_num(bb_now)}<span class="td-unit"> / 100</span>{peak}</div></div>'
                   f'<div class="td-bar" role="img" aria-label="Body battery {_e(bb_now)} of 100">'
                   f'<div style="width:{max(0, min(100, bb_now))}%;background:#5b8fd8"></div></div></div>')
    return f"""
    <section class="t-card td-pad td-ready" aria-label="Readiness">
      <div class="t-kick">Readiness</div>
      <div style="display:flex;align-items:center;gap:18px">
        <div class="td-ring" role="img" aria-label="Training readiness {_e(score)}"
            style="background:conic-gradient({color} 0 {pct}%, var(--color-neutral-800) {pct}% 100%)">
          <div class="td-ring-in"><div><div style="font-size:30px;font-weight:500;line-height:1">{_num(score)}</div>
            <div style="font-size:11px;color:var(--color-neutral-500);margin-top:3px">{_label(level) or ""}</div></div></div>
        </div>
        <div style="min-width:0"><div style="font-size:19px;font-weight:500;line-height:1.25">{title or "&mdash;"}</div>
          <div class="t-sub" style="font-size:13px;margin-top:4px">{sub or "&mdash;"}</div></div>
      </div>
      <div>
        {_desk_trend_row("HRV · overnight", hrv.get("last_night_avg"), "ms", metrics.get("hrv"), False, "#7fc9b0")}
        {_desk_trend_row("Resting HR", resting, "bpm", metrics.get("rhr"), True, "#e0736f")}
        {battery}
      </div>
    </section>"""


_WG_THRESHOLD = {"bike": "FTP", "run": "Threshold", "swim": "CSS"}


def _wg_clock(seconds: float) -> str:
    m = int(round(seconds / 60))
    return f"{m // 60}:{m % 60:02d}" if m >= 60 else f"{m} min"


def _wg_text(bar: dict, i: int, n: int) -> tuple[str, str, str]:
    """(kicker, value, note) shown for a bar in the graph's detail strip."""
    kick = f"Step {i + 1} of {n} · {bar['label']}" + (f" · Rep {bar['rep']}" if bar.get("rep") else "")
    value = " · ".join(p for p in (bar["amount"], bar.get("approx"), bar["target"], bar["extras"]) if p)
    return kick, value, bar["note"]


def _workout_graph(steps: dict, sport: str) -> str:
    """The workout as bars — width is time, height is intensity against the
    sport's threshold — with a detail strip above that shows the step a bar
    (or a step-list row) was clicked for. Nothing is selected to begin with."""
    bars = steps["bars"]
    n = len(bars)
    html = ""
    for i, b in enumerate(bars):
        kick, value, note = _wg_text(b, i, n)
        height = workout_steps.graph_height(b["intensity"])
        ramp = workout_steps.ramp_svg(b, f"wgr-{i}")
        html += (f'<button type="button" class="wg-bar{" ramp" if ramp else ""}" data-wg-i="{i}" '
                 f'aria-pressed="false" aria-label="{_e(kick)}: {_e(value)}" '
                 f'data-r="{_e(b["readout"])}" '
                 f'style="flex-grow:{max(1, round(b["seconds"]))};height:{height}%'
                 f'{"" if ramp else ";background:" + b["color"]}">{ramp}</button>')
    total = steps["total_s"]
    approx = "~" if steps.get("estimated") else ""
    return f"""
        <div class="wg">
          <div class="wro"><div class="wro-line" aria-live="polite" data-wro></div></div>
          <div class="wg-plot">
            <div class="wg-line" style="bottom:{workout_steps.THRESHOLD_AT}%"><span>{_WG_THRESHOLD.get(sport, "Threshold")}</span></div>
            <div class="wg-bars" role="group" aria-label="Workout steps">{html}</div>
          </div>
          <div class="wg-axis"><span>0</span><span>{approx}{_wg_clock(total / 2)}</span><span>{approx}{_wg_clock(total)}</span></div>
        </div>"""


def _step_rows(steps: dict, max_lines: int | None = None) -> str:
    """The step list beside the graph; a row selects its bar. With max_lines,
    longer lists stop there and point to the workout details for the rest."""
    def row(item, indent=False):
        swatch = f'<span class="wg-sw" style="background:{item["fill"]}"></span>'
        sub = " · ".join(p for p in (item["target"], item["extras"]) if p)
        return (f'<li><button type="button" class="wg-row{" in" if indent else ""}" data-wg-i="{item["index"]}">'
                f'{swatch}<span class="wg-row-t"><span>{_e(item["label"])}</span>'
                f'{f"<span class=wg-row-s>{_e(sub)}</span>" if sub else ""}</span>'
                f'<span class="wg-row-a">{_e(item["amount"])}</span></button></li>')
    lines = []
    for g in steps["groups"]:
        if "repeat" in g:
            note = f" · {_e(g['note'])}" if g["note"] else ""
            lines.append((f'<li class="wg-rep">{g["repeat"]} &times;{note}</li>', 0))
            lines += [(row(c, indent=True), 1) for c in g["children"]]
        else:
            lines.append((row(g), 1))
    more = ""
    if max_lines is not None and len(lines) > max_lines:
        hidden = sum(n for _, n in lines[max_lines:])
        lines = lines[:max_lines]
        if hidden:
            more = (f'<li class="wg-more">+{hidden} more step{"" if hidden == 1 else "s"} '
                    f'&middot; see Workout details</li>')
    return f'<ol class="wg-list">{"".join(h for h, _ in lines)}{more}</ol>'


# ── Today: strength, as compact exercise blocks (workout_steps.strength_flow) ──

_TS_MAX = 6   # desktop shows this many exercises, the rest behind "Show all"


def _ts_dom_id(w: dict, where: str) -> str:
    return f"ts-{where}-" + re.sub(r"[^A-Za-z0-9_-]", "", str(w.get("id") or "x"))


def _ts_block(w: dict, b: dict) -> str:
    """One exercise: a row per set group (warm-up / working, sets × reps, the
    load from the data, rest), a timed rest inside it, and its cue. Rests
    between exercises aren't shown here. It opens the workout's details at
    this exercise."""
    rows = ""
    for x in b["items"]:
        if x["kind"] == "rest":
            if x["step"].get("durationS"):
                rows += f'<span class="ts-ir">Rest {workout_steps._fmt_dur(x["step"]["durationS"])}</span>'
            continue
        load = f"@ {x['load']}" if x["load"] else "Bodyweight"
        rest = f"rest {workout_steps._fmt_dur(x['rest'])}" if x["rest"] else ""
        rows += (f'<span class="ts-row{" warm" if x["warmup"] else ""}">'
                 f'<span class="ts-k">{"Warm-up" if x["warmup"] else "Working"}</span>'
                 f'<span class="ts-a">{_e(x["amount"])}</span><span class="ts-l">{_e(load)}</span>'
                 f'<span class="ts-r">{_e(rest)}</span></span>')
        if x["cue"]:
            rows += f'<span class="ts-cue">{_e(x["cue"])}</span>'
    sets = workout_steps.plural(b["work_sets"], "working set") + (f", {b['warm_sets']} warm-up" if b["warm_sets"] else "")
    attrs = ""
    if w.get("id"):
        attrs = (f' data-plan-workout="{_e(w["id"])}" data-plan-ex="{b["n"]}"'
                 f' aria-label="{b["n"]}. {_e(b["name"])}, {_e(sets)}. Open workout details"')
    return (f'<button type="button" class="ts-ex"{attrs}><span class="ts-head"><span class="ts-n">{b["n"]}</span>'
            f'<span class="ts-name">{_e(b["name"])}</span></span>{rows}</button>')


def _ts_grid(w: dict, model: dict) -> str:
    """Desktop: every exercise in a two-column grid, the first six shown."""
    blocks = model["blocks"]
    head = "".join(_ts_block(w, b) for b in blocks[:_TS_MAX])
    more = ""
    if len(blocks) > _TS_MAX:
        box = _ts_dom_id(w, "d")
        more = (f'<div class="ts-more" id="{box}" hidden>{"".join(_ts_block(w, b) for b in blocks[_TS_MAX:])}</div>'
                f'<button type="button" class="t-btn ts-all" data-ts-toggle aria-controls="{box}" aria-expanded="false"'
                f' data-ts-open="Show less" data-ts-closed="Show all {len(blocks)} exercises">Show all {len(blocks)} exercises</button>')
    return f'<div class="ts-grid">{head}{more}</div>'


def _ts_mobile(w: dict, model: dict) -> str:
    """Phone: the summary, with the exercises behind a toggle (closed)."""
    box = _ts_dom_id(w, "m")
    blocks = "".join(_ts_block(w, b) for b in model["blocks"])
    return (f'<div class="ts-mob"><button type="button" class="ts-toggle" data-ts-toggle aria-controls="{box}" aria-expanded="false">'
            f'<span class="ts-sum">{_e(model["summary"])}</span>'
            f'<span class="ts-caret" aria-hidden="true">{_ph("caret-down", 14)}</span></button>'
            f'<div class="ts-list" id="{box}" hidden>{blocks}</div></div>')


def _desk_strength_hero(w: dict, ftp_test: dict | None, kick: str) -> str:
    """A strength session: title, when, one line of intent and the actions in
    the header, then the session's summary and its exercises full width."""
    color = _plan_color(w["sport"])
    act = w.get("activity")
    model = w["steps"]
    done = (f'<span style="display:flex;align-items:center;gap:5px;font-size:12px;color:{_DONE_COLOR}">'
            f'{_ph("check-circle", 15)}Done</span>') if w.get("completed") else ""
    intent = f'<p class="ts-intent" title="{_e(w["description"])}">{_e(w["description"])}</p>' if w.get("description") else ""
    skip = {str(w.get("sport") or "").lower(), str(w.get("type") or "").lower()}
    tags = "".join(f'<span class="td-ptag">{_e(t)}</span>' for t in (w.get("tags") or []) if str(t).lower() not in skip)
    tags = f'<div class="td-ptags">{tags}</div>' if tags else ""
    actions = ""
    if w.get("id"):
        actions = (f'<div class="td-actions-wrap ts-actions"><div class="td-actions">'
                   f'<button type="button" class="t-btn td-btn-primary" data-plan-workout="{_e(w["id"])}">Workout details</button>'
                   f'{_garmin_button(w)}</div><div class="td-send-msg" role="status"></div></div>')
    return f"""
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
        <div class="t-kick" style="color:var(--color-accent-400)">{kick}</div>
        <div style="display:flex;align-items:center;gap:10px">{done}<span class="td-tag"
            style="background:color-mix(in srgb, {color} 16%, transparent);color:{color}">{_e(w["sport"])}</span></div>
      </div>
      <div class="ts-top">
        <div class="ts-id"><h2 class="td-title">{_e(w.get("name"))}</h2>
          <div class="t-sub" style="font-size:13px;margin-top:2px">{_session_line(w, planned_prefix=bool(act))}</div>{intent}</div>
        {actions}
      </div>
      {tags}{_session_activity_row(act)}{_session_ftp_row(w, ftp_test)}
      <div class="ts-body"><div class="ts-summary">{_e(model["summary"])}</div>{_ts_grid(w, model)}</div>"""


def _is_strength_model(steps) -> bool:
    return bool(steps) and not steps.get("graph") and "blocks" in steps


# The Send to Garmin icon: an arrow going into a watch; once sent, a tick on
# the watch face instead. Stroke icons drawn on a 24px grid.
_WATCH = ('<rect x="10" y="6" width="12" height="12" rx="3"></rect>'
          '<path d="M12.5 6l.7-3.5h5.6l.7 3.5M12.5 18l.7 3.5h5.6l.7-3.5"></path>')
# Optically centred: the watch carries most of the weight, so the drawing
# sits left of its geometric centre.
_GSEND_ICON = ('<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" '
               'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><g transform="translate(-1.6 0)">'
               + _WATCH +
               '<path class="gs-arrow" d="M2.5 12h5.5M5.5 9.5 8 12l-2.5 2.5"></path>'
               '<path class="gs-tick" d="M13.2 12.2l2 2 3.6-3.8"></path></g></svg>')


def _garmin_button(w: dict) -> str:
    """Send to Garmin, as an icon: live when the steps can go, greyed out
    (saying why) when not, a tick once it's on Garmin. It creates the workout
    in Garmin Connect and schedules it on the workout's own plan day. Nothing
    for a finished session."""
    if w.get("completed") or not w.get("id"):
        return ""
    if w.get("garmin_workout_id"):
        label = "On Garmin — scheduled on its plan day. Press to take it off your watch"
        return (f'<button type="button" class="td-gsend sent" data-garmin-unsend="{_e(w["id"])}" aria-label="{label}" '
                f'title="{label}">{_GSEND_ICON}</button>')
    blocker = w.get("garmin_blocker")
    if blocker:
        return (f'<button type="button" class="td-gsend" disabled aria-label="Send to Garmin — {_e(blocker)}" '
                f'title="{_e(blocker)}">{_GSEND_ICON}</button>')
    day = ""
    try:
        d = date.fromisoformat(str(w.get("date"))[:10])
        day = f" for {d:%a} {d.day} {d:%b}"
    except ValueError:
        pass
    label = f"Send to Garmin — create and schedule it{day}"
    return (f'<button type="button" class="td-gsend" data-garmin-send="{_e(w["id"])}" aria-label="{label}" '
            f'title="{label}">{_GSEND_ICON}</button>')


def _desk_brief_tiles(w: dict) -> str:
    """Type / time / distance / zone as small tiles under the title."""
    kind = (w.get("type") or w.get("sport") or "")
    items = [("Type", str(kind).replace("_", " ").capitalize() if kind else None),
             ("Time", _fmt_session_dur(w.get("durationMinutes"))),
             ("Distance", _workout_distance(w)),
             ("Zone", None if w.get("is_test") else w.get("primaryZone"))]
    cells = "".join(f'<div class="td-tile"><div class="t-kick">{k}</div><div class="td-tile-v">{_e(v)}</div></div>'
                    for k, v in items if v)
    return f'<div class="td-tiles">{cells}</div>' if cells else ""


_DESK_STEPS_MAX_LINES = 6   # longer step lists are cut here; the rest is in Workout details


def _desk_session_hero(w: dict, ftp_test: dict | None, token: str | None, kick: str) -> str:
    if _is_strength_model(w.get("steps")):
        return _desk_strength_hero(w, ftp_test, kick)
    color = _plan_color(w["sport"])
    act = w.get("activity")
    done = (f'<span style="display:flex;align-items:center;gap:5px;font-size:12px;color:{_DONE_COLOR}">'
            f'{_ph("check-circle", 15)}Done</span>') if w.get("completed") else ""
    desc = f'<p class="td-desc">{_e(w["description"])}</p>' if w.get("description") else ""
    tags = "".join(f'<span class="td-ptag">{_e(t)}</span>' for t in (w.get("tags") or []))
    tags = f'<div class="td-ptags">{tags}</div>' if tags else ""
    tiles = _desk_brief_tiles(w)
    actions = ""
    if w.get("id"):
        blocker = None if w.get("completed") or w.get("garmin_workout_id") else w.get("garmin_blocker")
        actions = (f'<div class="td-actions-wrap"><div class="td-actions">'
                   f'<button type="button" class="t-btn td-btn-primary" data-plan-workout="{_e(w["id"])}">Workout details</button>'
                   f'{_garmin_button(w)}</div>'
                   f'<div class="td-send-msg" role="status">{_e(blocker) if blocker and w["sport"] == "swim" else ""}</div></div>')
    steps = w.get("steps")
    graph = ""
    if steps and steps.get("graph"):
        graph = _workout_graph(steps, w["sport"])
        listing = f'<div class="t-kick">Steps</div>{_step_rows(steps, _DESK_STEPS_MAX_LINES)}'
    elif w.get("details"):
        listing = f'<div class="t-kick">Steps</div><div class="td-steps">{_e(w["details"])}</div>'
    else:
        listing = ""
    side = f'<div class="td-hero-side">{listing}{actions}</div>' if listing else ""
    main_actions = "" if listing else actions
    return f"""
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
        <div class="t-kick" style="color:var(--color-accent-400)">{kick}</div>
        <div style="display:flex;align-items:center;gap:10px">{done}<span class="td-tag"
            style="background:color-mix(in srgb, {color} 16%, transparent);color:{color}">{_e(w["sport"])}</span></div>
      </div>
      <div class="td-hero-body" data-wg>
        <div class="td-hero-main">
          <div><h2 class="td-title">{_e(w.get("name"))}</h2>
            <div class="t-sub" style="font-size:13px;margin-top:2px">{_session_line(w, planned_prefix=bool(act))}</div></div>
          {tiles}{tags}{desc}{graph}{_session_activity_row(act)}{_session_ftp_row(w, ftp_test)}{main_actions}
        </div>
        {side}
      </div>"""


def _desk_other_session(w: dict, label: str) -> str:
    """Another of today's sessions, as a line under the hero."""
    act = w.get("activity")
    mark = _ph("check-circle", 20, _DONE_COLOR) if w.get("completed") else _ph("circle", 20, _plan_color(w["sport"]))
    line = " · ".join(p for p in (_e(w["sport"]).capitalize(), _workout_line(w, planned_prefix=bool(act))) if p)
    chip = ""
    if act:
        facts = " · ".join(p for p in (f"{_trim(act['distance_km'], 2)} km" if act.get("distance_km") else None,
                                       _fmt_session_dur(act.get("duration_min")), "from Garmin") if p)
        chip = (f'<button type="button" class="td-chip" onclick="openActivityModal({int(act["id"])})">'
                f'<span class="td-sess-bar" style="background:{_plan_color(w["sport"])}"></span>'
                f'<span style="text-align:left"><span style="display:block;font-size:13px">{_e(act.get("name"))}</span>'
                f'<span class="td-sess-sub" style="display:block">{_e(facts)}</span></span>'
                f'{_ph("caret-right", 14, "var(--color-neutral-500)")}</button>')
    attrs = "" if act else _plan_workout_attrs(w)
    return f"""
      <div class="td-other{' t-link' if attrs else ''}"{attrs}>
        {mark}
        <div style="flex:1 1 200px;min-width:0"><div class="t-kick">{label}</div>
          <div style="font-size:14px"><span style="font-weight:500">{_e(w.get("name"))}</span>
            <span style="color:var(--color-neutral-400)"> · {line}</span></div></div>
        {chip}
      </div>"""


def _desk_sessions(workouts: list[dict], ftp_test: dict | None, token: str | None) -> str:
    """The next unfinished session as the hero (the last one once all are
    done); the rest of today's sessions as lines beneath it."""
    ordered = [w for _, w in sorted(enumerate(workouts), key=lambda iw: (iw[1].get("startTime") or "99:99", iw[0]))]
    n = len(ordered)
    nxt = next((i for i, w in enumerate(ordered) if not w.get("completed")), n - 1)
    hero_w = ordered[nxt]
    if n == 1:
        kick = "Today&rsquo;s session"
    else:
        kick = f"{'Next up &middot; ' if not hero_w.get('completed') else ''}Session {nxt + 1} of {n}"
    others = "".join(
        _desk_other_session(w, f"{'Earlier today' if i < nxt else 'Later today'} &middot; Session {i + 1}")
        for i, w in enumerate(ordered) if i != nxt)
    return f"""
    <section class="t-card td-pad td-hero" aria-label="Today&rsquo;s session" style="border-left:4px solid {_plan_color(hero_w["sport"])}">
      {_desk_session_hero(hero_w, ftp_test, token, kick)}{others}
    </section>"""


def _desk_rest(tomorrow: list[dict]) -> str:
    """A rest day is a slim strip, with tomorrow's session at its end."""
    chip = ""
    if tomorrow:
        w = tomorrow[0]
        extra = f" · +{len(tomorrow) - 1} more" if len(tomorrow) > 1 else ""
        attrs = _plan_workout_attrs(w)
        chip = (f'<div class="td-chip{" t-link" if attrs else ""}"{attrs}>'
                f'<span class="td-sess-bar" style="background:{_plan_color(w["sport"])}"></span>'
                f'<span><span class="t-kick" style="display:block">Tomorrow</span>'
                f'<span style="display:block;font-size:14px;font-weight:500">{_e(w.get("name"))}</span>'
                f'<span class="td-sess-sub" style="display:block">{_workout_line(w)}{extra}</span></span>'
                f'{_ph("caret-right", 14, "var(--color-neutral-500)") if attrs else ""}</div>')
    else:
        chip = ('<div class="td-chip"><span><span class="t-kick" style="display:block">Tomorrow</span>'
                '<span style="display:block;font-size:14px;font-weight:500">Rest day</span></span></div>')
    return f"""
    <section class="t-card td-rest" aria-label="Today">
      <div class="t-tile" style="background:rgba(124,129,148,.18);color:var(--color-neutral-300)">{_ph("moon", 20)}</div>
      <div style="flex:1 1 280px;min-width:0">
        <div class="t-kick" style="color:var(--color-accent)">Today</div>
        <div style="font-size:20px;font-weight:500;line-height:1.3">Rest day</div>
        <div class="t-sub" style="font-size:13px">Nothing planned. Easy walk if you feel like moving.</div>
      </div>
      {chip}
    </section>"""


def _desk_week(week: dict, token: str | None) -> str:
    """The plan week as seven days, each naming its sessions. Today's
    sessions open their dialog; the others open in the plan."""
    done, total = week.get("done_hours") or 0, week.get("plan_hours") or 0
    pct = min(100, round(done / total * 100)) if total else 0
    days, prev_today = "", False
    for d in week.get("days") or []:
        is_tomorrow, prev_today = prev_today, d.get("is_today")
        try:
            dt = date.fromisoformat(str(d.get("date"))[:10])
            label = f"{dt:%a} {dt.day}"
        except ValueError:
            label = d.get("letter") or ""
        mark = ""
        if d["state"] == "done":
            mark = _ph("check-circle", 15, _DONE_COLOR)
        elif d["state"] == "skipped":
            mark = _ph("minus-circle", 15, _SKIPPED_COLOR)
        if d.get("is_today"):
            head = f'<span style="color:var(--color-accent-300);font-weight:500">{label}</span><span class="td-when">Today</span>'
        elif is_tomorrow:
            head = f'<span>{label}</span><span class="td-when">Tomorrow</span>'
        else:
            head = f"<span>{label}</span>"
        sessions = d.get("sessions")
        body = ""
        if d["state"] == "rest":
            body = f'<div class="td-rest-line">{_ph("moon", 14, "currentColor")}Rest</div>'
        for s in sessions or []:
            status = " · done" if s.get("completed") else " · skipped" if s.get("skipped") else ""
            sub = " · ".join(p for p in (_fmt_session_dur(s.get("durationMinutes")),
                                         None if s.get("completed") else s.get("startTime")) if p) + status
            inner = (f'<span class="td-sess-bar" style="background:{_plan_color(s.get("sport"))}"></span>'
                     f'<span style="min-width:0"><span class="td-sess-name" title="{_e(s.get("name"))}">{_e(s.get("name"))}</span>'
                     f'<span class="td-sess-sub">{_e(sub)}</span></span>')
            faded = " td-faded" if (s.get("completed") or s.get("skipped")) and not d.get("is_today") else ""
            if not s.get("id"):
                body += f'<div class="td-sess{faded}">{inner}</div>'
            elif d.get("is_today"):
                body += f'<div class="td-sess t-link{faded}"{_plan_workout_attrs(s)}>{inner}</div>'
            else:
                # Opens the workout dialog in place (the shared view fetches
                # any plan workout by id); the href is the no-JS fallback.
                body += (f'<a class="td-sess{faded}" href="{_e(_plan_link(token, s["id"]))}"'
                         f'{_plan_workout_attrs(s)}>{inner}</a>')
        days += (f'<div class="td-day{" today" if d.get("is_today") else ""}">'
                 f'<div class="td-day-head">{head}{mark}</div>{body}</div>')
    return f"""
    <section class="t-card td-week" aria-label="This week">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px 24px">
        <h2 style="font-size:16px">This week</h2>
        <div style="flex:1 1 240px;display:flex;align-items:center;gap:12px">
          <div class="td-bar" style="max-width:360px;flex:1" role="img" aria-label="{_trim(done, 1)} of {_trim(total, 1)} hours done">
            <div style="width:{pct}%;background:var(--color-accent)"></div></div>
          <span style="font-size:13px;color:var(--color-neutral-300)">{_trim(done, 1)} of {_trim(total, 1)} h</span>
        </div>
        <a href="{_e(_plan_link(token))}" style="font-size:13px;color:var(--color-accent-400);text-decoration:none">Open plan &rarr;</a>
      </div>
      <div class="td-days">{days}</div>
    </section>"""


def _desk_areas(rows: list[list[str]]) -> str:
    """A grid-template-areas value from rows of six cell names."""
    return " ".join("'" + " ".join(r) + "'" for r in rows)


def _desk_today(data: dict, token: str | None, goal: dict | None) -> str:
    plan = data.get("plan")
    cells = {"ready": _desk_readiness(data), "ts": _focus_training_status(data, days=28, token=token),
             "rec": _focus_recovery(data, token)}
    if goal:
        cells["goal"] = _goal_card(goal)
    in_plan = bool(plan and plan.get("in_plan"))
    sessions = in_plan and bool(plan.get("today"))
    if in_plan and plan.get("today_activities"):
        cells["acts"] = _today_activities_card(plan["today_activities"], not sessions)
    acts = [["acts"] * 6] if "acts" in cells else []
    bottom_wide = [["ts"] * 3 + ["goal"] * 3] if goal else [["ts"] * 6]
    if sessions:
        cells["hero"] = _desk_sessions(plan["today"], plan.get("ftp_test"), token)
        cells["week"] = _desk_week(plan.get("week") or {}, token)
        acts_w = [["acts"] * 4 + ["ready"] * 2] if acts else []
        wide = ([["hero"] * 4 + ["ready"] * 2] + acts_w + [["week"] * 6]
                + [["ts", "ts", "rec", "rec", "goal", "goal"] if goal else ["ts"] * 3 + ["rec"] * 3])
        narrow = ([["hero"] * 6] + acts + [["ready"] * 3 + ["goal"] * 3 if goal else ["ready"] * 6]
                  + [["week"] * 6, ["ts"] * 3 + ["rec"] * 3])
    elif in_plan:
        cells["rest"] = _desk_rest(plan.get("tomorrow") or [])
        cells["week"] = _desk_week(plan.get("week") or {}, token)
        wide = [["rest"] * 6] + acts + [["rec"] * 4 + ["ready"] * 2, ["week"] * 6] + bottom_wide
        narrow = [["rest"] * 6] + acts + [["rec"] * 3 + ["ready"] * 3, ["week"] * 6] + bottom_wide
    else:
        lower = []
        if not plan:
            cells["noplan"] = _no_plan_card(token)
            lower = [["noplan"] * 4 + ["goal"] * 2] if goal else [["noplan"] * 6]
        elif goal:
            lower = [["goal"] * 3 + ["."] * 3]
        wide = [["ready", "ready", "rec", "rec", "ts", "ts"]] + lower
        narrow = ([["ready"] * 3 + ["rec"] * 3]
                  + [["ts"] * 3 + ["goal"] * 3 if goal else ["ts"] * 6]
                  + ([["noplan"] * 6] if not plan else []))
    body = "".join(f'<div class="td-cell" style="grid-area:{k}">{v}</div>' for k, v in cells.items())
    return (f'<div class="today-desk" style="--td-wide:{_desk_areas(wide)};--td-narrow:{_desk_areas(narrow)}">'
            f"{body}</div>")


def _today_summary(plan: dict | None) -> str:
    """The desktop header's line about the day: "2 sessions · 2h planned · 45 min done"."""
    if not plan or not plan.get("in_plan"):
        return ""
    today = plan.get("today") or []
    if not today:
        return "Rest day"
    planned = sum(w.get("durationMinutes") or 0 for w in today)
    done = sum(w.get("durationMinutes") or 0 for w in today if w.get("completed"))
    parts = [f"{len(today)} session{'' if len(today) == 1 else 's'}"]
    if planned:
        parts.append(f"{_fmt_session_dur(planned)} planned")
    if done:
        parts.append(f"{_fmt_session_dur(done)} done")
    return " · ".join(parts)


def _today_goal(data: dict) -> dict | None:
    goal = (data.get("redesign") or {}).get("goal")
    return goal if goal and goal.get("show_on_today") else None


def _panel_today(data: dict, token: str | None = None) -> str:
    """The phone's single column (two on a tablet-width desktop before this
    layout existed) and, swapped in at 900px, the desktop layout."""
    plan = data.get("plan")
    goal = _today_goal(data)
    left = [_goal_card(goal)] if goal else []
    left.append(_readiness_card(data))
    right, templates = [], []
    rest_day = False
    if plan and plan.get("in_plan"):
        ftp_test = plan.get("ftp_test")
        if plan.get("today"):
            right.append(_sessions_card(plan["today"], ftp_test))
        else:
            rest_day = True
            right.append(_rest_day_card())
        if plan.get("today_activities"):
            right.append(_today_activities_card(plan["today_activities"], rest_day))
        tomorrow = plan.get("tomorrow") or []
        right += [_tomorrow_card(tomorrow), _week_card(plan.get("week") or {})]
        templates += [_plan_workout_template(w, "Today", token) for w in plan.get("today") or [] if w.get("id")]
        templates += [_plan_workout_template(w, "Tomorrow", token) for w in tomorrow[:1] if w.get("id")]
    elif not plan:
        right.append(_no_plan_card(token))
    # A rest day opens In Focus on Recovery; a session day on Training status.
    focus = _in_focus(data, 1 if rest_day else 0, token)
    from tools import challenges_page
    ch = challenges_page.render_today_section(data.get("challenges"), data.get("pinned_challenges") or [], token)
    return (
        '<section class="panel tabpanel tp-today" style="flex-direction:column;gap:12px">'
        '<div class="today-mob" style="display:flex;flex-direction:column;gap:12px">'
        f'<div class="today-grid"><div class="today-col">{"".join(left)}</div>'
        f'<div class="today-col">{"".join(right)}</div></div>'
        + focus + ch + "</div>" + "".join(templates) + _desk_today(data, token, goal)
        + (f'<div class="td-challenges">{ch}</div>' if ch else "") + "</section>"
    )


# ── PANEL: TRENDS ────────────────────────────────────────────────────────────

_CHART_SPECS = [
    ("hrv", "HRV", "ms", False, False, "#7fc9b0", "url(#gHrv)"),
    ("rhr", "Resting HR", "bpm", True, False, "#cf5a4e", "url(#gRhr)"),
    ("sleep_score", "Sleep score", "/100", False, False, "#6f9ce8", "url(#gSleep)"),
    ("training_load", "Acute load", "", False, True, "var(--color-accent)", "url(#gArea)"),
    ("stress", "Stress", "avg", True, False, "#d9a441", "url(#gStress)"),
    ("steps", "Steps", "", False, True, "#4fae72", "url(#gSteps)"),
]


def _chart_card_html(c: dict) -> str:
    return f"""
    <div class="card" style="padding:13px;gap:7px">
      <div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px">
        <div class="kicker">{html.escape(c["label"])}</div>
        <div style="font-size:11px;color:{c["deltaColor"]}">{c["delta"]}</div>
      </div>
      <div style="display:flex;align-items:baseline;gap:5px" data-cc>
        <div class="cc-val" style="font-family:var(--font-heading);font-size:26px;line-height:1" data-avg="{c["value"]}">{c["value"]}</div>
        <div style="font-size:11px;color:var(--color-neutral-500)">{html.escape(c["unit"])}</div>
        <div class="cc-tag" style="font-size:11px;color:var(--color-neutral-500);margin-left:auto" data-avg="avg">avg</div>
      </div>
      <div style="position:relative">
      <span class="chart-ymax" style="position:absolute;left:0;top:0;font-size:9px;line-height:1;color:var(--color-neutral-600);pointer-events:none">{c["hi"]}</span>
      <span class="chart-ymin" style="position:absolute;left:0;bottom:0;font-size:9px;line-height:1;color:var(--color-neutral-600);pointer-events:none">{c["lo"]}</span>
      <svg class="js-linechart" id="{c["id"]}" data-points="{c["points_json"]}"
          viewBox="0 0 300 78" preserveAspectRatio="none" style="width:100%;height:66px;display:block">
        <path d="{c["area"]}" fill="{c["fill"]}"></path>
        <line x1="0" x2="300" y1="{c["avgY"]}" y2="{c["avgY"]}" stroke="var(--color-neutral-700)" stroke-width="1" stroke-dasharray="3 5" vector-effect="non-scaling-stroke"></line>
        <path d="{c["line"]}" fill="none" stroke="{c["stroke"]}" stroke-width="1.7" vector-effect="non-scaling-stroke" stroke-linejoin="round"></path>
        <line class="chart-crosshair" x1="0" x2="0" y1="0" y2="78" stroke="var(--color-neutral-400)" stroke-width="1" vector-effect="non-scaling-stroke" style="opacity:0;pointer-events:none"></line>
        <circle class="chart-dot" cx="0" cy="0" r="3" fill="{c["stroke"]}" stroke="var(--color-bg)" stroke-width="1.5" style="opacity:0;pointer-events:none"></circle>
        <rect class="chart-hit" x="0" y="0" width="300" height="78" style="fill:transparent;pointer-events:all;cursor:crosshair"></rect>
      </svg>
      </div>
      <div class="chart-xaxis" style="display:flex;justify-content:space-between;font-size:10px;color:var(--color-neutral-600)">
        <span>{html.escape(c["d0"])}</span><span>today {c["current"]}</span><span>{html.escape(c["d1"])}</span>
      </div>
    </div>"""


def _panel_trends(data: dict) -> str:
    trends = data.get("trends")
    if not trends:
        err = data.get("trends_err") or "no data"
        return f'<section class="panel tabpanel tp-trends"><div class="err">Trends unavailable — {_e(err)}</div></section>'

    metrics = trends.get("metrics") or {}
    available_days = trends.get("days") or 30
    ranges = [r for r in (7, 14, 30, 42, 90) if r <= available_days] or [available_days]
    # 7 days unless the viewer picked another range before (_TRENDS_JS
    # remembers it on this device).
    default_range = 7 if 7 in ranges else min(ranges)
    range_pills = "".join(
        f'<label for="range-{r}">{_RANGE_LABELS.get(r, f"{r}d")}</label>' for r in ranges
    )
    range_inputs = "".join(
        f'<input class="hide" type="radio" name="range" id="range-{r}"{" checked" if r == default_range else ""}>'
        for r in ranges
    )
    from tools import dashboard_trends
    redesign = data.get("redesign") or {}
    range_sets = ""
    for r in ranges:
        # Fitness & Fatigue tab: the load card, nothing to overlay. Metrics tab:
        # desktop gets the master chart (every metric is a line you can switch
        # on, Acute load and Steps included); mobile gets one chart per metric.
        cards = "".join(
            _chart_card_html(chart) for chart in (
                _chart(metrics.get(key), label, unit, lower_better, r, big=big, stroke=stroke, fill=fill,
                       chart_id=f"lc-{key}-{r}")
                for key, label, unit, lower_better, big, stroke, fill in _CHART_SPECS
            ) if chart is not None
        )
        fitness = dashboard_trends.render(redesign.get("fitness"), redesign.get("goal"), r) \
            or '<div class="err">Fitness &amp; fatigue unavailable — no training load yet</div>'
        compare = dashboard_trends.compare(redesign.get("fitness"), trends, r)
        fallback = "" if compare else " tr-cards-fallback"
        range_sets += (
            f'<div class="range-set rs-{r}" style="gap:12px">'
            f'<div class="tr-pane tr-pane-fitness">{fitness}</div>'
            f'<div class="tr-pane tr-pane-metrics">{compare}<div class="tr-cards{fallback}">{cards}</div></div></div>'
        )

    tab_labels = '<label for="trtab-fitness">Fitness &amp; Fatigue</label><label for="trtab-metrics">Metrics</label>'
    return f"""
    <section class="panel tabpanel tp-trends" style="flex-direction:column;gap:16px">
      {range_inputs}
      <input class="hide" type="radio" name="trtab" id="trtab-fitness" checked>
      <input class="hide" type="radio" name="trtab" id="trtab-metrics">
      <div class="rangebar" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
        <div style="font-family:var(--font-heading);font-size:20px">Trends</div>
        <div class="pillbar trtabs">{tab_labels}</div>
        <div class="pillbar trrange">{range_pills}</div>
      </div>
      <div class="range-body">{range_sets}</div>
    </section>"""


# ── PANEL: ACTIVITY ──────────────────────────────────────────────────────────

from tools.dashboard_activity import FILTER_KEYS as _ACTIVITY_FILTERS  # noqa: E402 — the Activity tab's filters


def _activity_week_url(token: str | None, offset: int) -> str:
    from tools.dashboard_activity import week_url
    return week_url(token, offset)


def _panel_activity(data: dict, token: str | None = None) -> str:
    """The Activity tab (tools/dashboard_activity.py) for the week being viewed."""
    from tools.dashboard_activity import render_panel
    week = data.get("activity_week")
    if week is None and not data.get("activity_week_offset"):
        week = data.get("week")
    err = data.get("activity_week_err") or data.get("week_err") or data.get("activities_err")
    today = _local_now().date()
    try:
        today = date.fromisoformat(str(data.get("today") or data.get("date"))[:10])
    except (TypeError, ValueError):
        pass
    return render_panel(week, data.get("activity_prev_week"), data.get("activity_extras"),
                        data.get("activity_week_offset") or 0, today, token, err,
                        _coming_up_templates(data.get("activity_extras"), token))


def _coming_up_templates(extras: dict | None, token: str | None) -> str:
    """The workout dialogs for the Activity tab's Coming up rows — the same
    read-only dialog as Today's plan cards, with Open in plan."""
    out = []
    for s in (extras or {}).get("planned") or []:
        if s.get("status") != "planned" or not s.get("workout_id"):
            continue
        d = date.fromisoformat(s["date"])
        w = {"id": s["workout_id"], "sport": s.get("sport") or "other", "name": s.get("name"),
             "type": s.get("type"), "durationMinutes": s.get("duration_min"),
             "distanceKm": None if s.get("distance_meters") else s.get("distance_km"),
             "distanceMeters": s.get("distance_meters"), "primaryZone": s.get("primary_zone"),
             "description": s.get("description"), "details": s.get("details"), "completed": False}
        out.append(_plan_workout_template(w, f"{d:%a} {d.day} {d:%b}", token))
    return "".join(out)


# ── PANEL: FITNESS ───────────────────────────────────────────────────────────
# VO2max gauge bands (ml/kg/min) and their ratings — issue #96's Nocturne
# redesign of the VO2max/Thresholds section: a 5-band circular gauge per
# sport (rather than the old dual dot-on-a-bar) plus individual threshold
# cards, one of which (FTP) offers a W / W-per-kg unit toggle.
def _vo2_rating(value):
    if value is None:
        return None
    if value >= 55.4:
        return "Superior"
    if value >= 51.1:
        return "Excellent"
    if value >= 45.4:
        return "Good"
    if value >= 41.7:
        return "Fair"
    return "Poor"


_ZONE_COLORS = {"1": "#6c93b0", "2": "#5eb8ad", "3": "#8fb85e", "4": "#d9b35a", "5": "#d9705e",
                "5a": "#d98a5e", "5b": "#d9705e", "5c": "#c9506a"}


def _zone_table(sport: str, rows: list[dict], now: dict) -> str:
    if sport == "bike":
        head = " · ".join(p for p in (f"FTP {now['ftp']} W" if now.get("ftp") else None,
                                      f"LTHR {now['bikeLthr']} bpm" if now.get("bikeLthr") else None) if p)
        cols, keys, cls = ("Watts", "HR"), ("watts", "hr"), "f-zone4"
    elif sport == "run":
        head = " · ".join(p for p in (f"Threshold pace {now['thresholdPace']}" if now.get("thresholdPace") else None,
                                      f"LTHR {now['runLthr']} bpm" if now.get("runLthr") else None) if p)
        cols, keys, cls = ("HR", "Pace /km"), ("hr", "pace"), "f-zone4"
    else:
        head = f"CSS {now['css']}" if now.get("css") else ""
        cols, keys, cls = ("Pace /100m",), ("pace",), "f-zone3"
    header = "".join(f'<span style="text-align:right">{c}</span>' for c in cols)
    divider = ' style="border-bottom:1px solid var(--color-divider-soft)"'
    muted = ";color:var(--color-neutral-400)"
    body = "".join(
        f'<div class="{cls} f-zrow"{"" if i == len(rows) - 1 else divider}>'
        f'<span style="color:{_ZONE_COLORS.get(r["zone"], "#7c8194")};font-weight:500">{_e(r["zone"])}</span>'
        f'<span>{_e(r["name"])}</span>'
        + "".join(f'<span style="text-align:right{muted if j else ""}">{_e(r.get(k)) or "&mdash;"}</span>'
                  for j, k in enumerate(keys))
        + "</div>"
        for i, r in enumerate(rows)
    )
    return f"""
      <div class="card f-zones f-zones-{sport}" style="padding:0;gap:0;box-shadow:var(--shadow-sm);overflow:hidden">
        <div style="padding:10px 12px;font-size:12px;color:var(--color-neutral-400);border-bottom:1px solid var(--color-divider)">{_e(head)}</div>
        <div class="{cls} f-zhead"><span>Z</span><span>Name</span>{header}</div>{body}
      </div>"""


def _plan_zones(plan: dict) -> str:
    zones = plan.get("zones") or {}
    if not zones:
        return ""
    sports = [s for s in ("swim", "bike", "run") if s in zones]
    start = "bike" if "bike" in zones else sports[0]
    radios = "".join(f'<input class="hide" type="radio" name="fz" id="fz-{s}"{" checked" if s == start else ""}>' for s in sports)
    seg = "".join(f'<label for="fz-{s}">{s.capitalize()}</label>' for s in sports)
    tables = "".join(_zone_table(s, zones[s], plan.get("thresholds_now") or {}) for s in sports)
    return f"""
    <div style="display:flex;flex-direction:column;gap:12px">
      {radios}
      <div class="f-seg-row" style="display:flex;justify-content:space-between;align-items:center;padding:8px 2px 0">
        <div class="section-title" style="margin:0">Plan zones</div><div class="f-seg">{seg}</div>
      </div>
      {tables}
    </div>"""


def _ftp_banner(ftp: dict | None) -> str:
    if not ftp or ftp.get("applied"):
        return ""
    when = "today" if ftp.get("is_today") else _short_date(ftp.get("date"))
    return f"""
    <div class="t-card" style="padding:12px 14px;box-shadow:0 0 0 1px var(--color-accent-700);display:flex;gap:12px;align-items:center">
      {_ph("lightning", 20, "var(--color-accent-400)")}
      <div style="flex:1;min-width:0"><div style="font-size:13px;font-weight:500">FTP test done {_e(when)}</div>
        <div class="t-sub">Best 20-min {_e(ftp["best_20min"])} W &rarr; FTP &asymp; {_e(ftp["estimate"])} W</div></div>
      <button type="button" class="t-btn" style="padding:6px 10px;font-weight:400;font-size:12px" data-ftp-open>Review</button>
    </div>"""


def _personal_records_row(records: dict) -> str:
    if not records:
        return ""
    from tools.dashboard_fitness import _open  # same activity-modal link the Fitness records use
    sport_meta = {"running": ("Running", _RUN), "cycling": ("Cycling", _BIKE), "swimming": ("Swimming", _SWIM)}
    count = sum(len(records.get(cat) or []) for cat in sport_meta)
    groups = ""
    for cat, (label, icon) in sport_meta.items():
        items = records.get(cat) or []
        if not items:
            continue
        cards = "".join(
            f'<div class="card{" actcard-click" if p.get("activity_id") else ""}" style="padding:12px;gap:4px;box-shadow:var(--shadow-sm)"{_open(p.get("activity_id"))}>'
            f'<div style="font-size:10px;letter-spacing:.1em;text-transform:uppercase;color:var(--color-neutral-500)">{_e(p.get("label"))}</div>'
            f'<div style="font-family:var(--font-heading);font-size:19px;line-height:1.1">{_e(p.get("value_formatted"))}</div>'
            f'<div style="font-size:10px;color:var(--color-neutral-600)">{_full_date(p.get("date"))}</div></div>'
            for p in items
        )
        groups += f"""
          <div>
            <div style="display:flex;align-items:center;gap:7px;margin-bottom:7px;color:var(--color-accent-300)">
              <i class="ph" style="font-size:15px">{icon}</i>
              <span style="font-size:10px;letter-spacing:.12em;text-transform:uppercase;color:var(--color-neutral-400)">{label}</span></div>
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px">{cards}</div>
          </div>"""
    return f"""
    <details class="f-prs">
      <summary>{_ph("trophy", 18, "var(--color-neutral-500)")}<span style="flex:1;font-size:14px">All personal records</span>
        <span style="font-size:12px;color:var(--color-neutral-500)">{count}</span>
        <span class="f-prs-caret">{_ph("caret-right", 16, "var(--color-neutral-600)")}</span></summary>
      <div style="display:flex;flex-direction:column;gap:14px;padding:4px 0 2px">{groups}</div>
    </details>"""


def _garmin_hr_zones(athlete: dict) -> str:
    """Without a plan: the heart-rate zones from Garmin's LTHR."""
    lthr = athlete.get("lactate_threshold_hr")
    if not lthr:
        return ""
    bounds = [0, 0.80, 0.90, 0.95, 1.00, 1.10]
    widths = [30, 48, 66, 84, 100]
    zone_rows = ""
    for i in range(5):
        lo_bpm = round(lthr * bounds[i]) if i > 0 else None
        hi_bpm = round(lthr * bounds[i + 1]) if i < 4 else None
        rng = f"< {round(lthr * bounds[1])}" if i == 0 else (f"{lo_bpm}+" if i == 4 else f"{lo_bpm}–{hi_bpm}")
        color = ["#9397ab", "#5b8fd8", "#4fae72", "#d9a441", "#cf5a4e"][i]
        zone_rows += (
            f'<div style="display:grid;grid-template-columns:56px 1fr 62px;align-items:center;gap:10px">'
            f'<div style="font-size:11px;color:var(--color-neutral-400)">Z{i+1}</div>'
            f'<div style="height:8px;border-radius:999px;background:var(--color-neutral-800);overflow:hidden">'
            f'<div style="height:100%;width:{widths[i]}%;background:{color};border-radius:999px"></div></div>'
            f'<div style="font-size:11px;text-align:right;color:var(--color-neutral-500)">{rng}</div></div>'
        )
    return f"""
    <div>
      <div class="section-title">Heart-rate zones</div>
      <div class="card" style="padding:14px;gap:8px">{zone_rows}</div>
    </div>"""


def _panel_fitness(data: dict) -> str:
    """Fitness (design 4a): Garmin's VO₂ max, each threshold as Garmin sees it
    next to the value the plan uses (with the plan's Tested / Provisional /
    Unvalidated tag), the plan's zones, and personal records folded away."""
    ts = data.get("training_status") or {}
    athlete = data.get("athlete") or {}
    plan = data.get("plan")
    vo2 = ts.get("vo2max") or {}

    def vo2_card(label, value):
        rating = _vo2_rating(value)
        return (f'<div class="t-card" style="padding:12px 14px"><div class="t-kick">{label} VO&#8322;</div>'
                f'<div style="font-size:24px;font-weight:500;margin-top:2px">{_num(value)}</div>'
                f'<div style="font-size:11px;color:{"#7fb87a" if rating in ("Superior", "Excellent", "Good") else "var(--color-neutral-500)"}">{rating or "&mdash;"}</div></div>')

    from tools import dashboard_fitness
    redesign = data.get("redesign") or {}
    today = _local_now().date()
    try:
        today = date.fromisoformat(str(data.get("today") or data.get("date"))[:10])
    except (TypeError, ValueError):
        pass
    return f"""
    <section class="panel tabpanel tp-you" style="flex-direction:column;gap:12px">
      {_ftp_banner((plan or {}).get("ftp_test"))}
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
        {vo2_card("Running", vo2.get("running"))}{vo2_card("Cycling", vo2.get("cycling"))}
      </div>
      <div class="fit-grid">
        <div class="fit-col">
          {dashboard_fitness.thresholds(plan, athlete, redesign.get("thresholds"))}
          {_plan_zones(plan) if plan else _garmin_hr_zones(athlete)}
        </div>
        <div class="fit-col">
          {dashboard_fitness.predictions(redesign.get("predictions"), redesign.get("goal"))}
          {dashboard_fitness.records(redesign.get("records"), today)}
          {_personal_records_row(data.get("personal_records"))}
        </div>
      </div>
    </section>"""


# ── PANEL: GEAR ──────────────────────────────────────────────────────────────
# Bike component maintenance tracking (issue 53) — Garmin's own gear distance
# joined with the local gear-tracker database (tools/gear_tracker.py). The
# API routes it posts to (/api/gear/maintenance, /api/gear/components) are
# served by that module's Starlette sub-app, mounted alongside /dashboard.

_GEAR_ACTIONS = ("lubed", "replaced", "serviced", "adjusted", "other")


def _status_color(status: str) -> str:
    from tools.gear_tracker import _STATUS_COLOR
    return _STATUS_COLOR.get(status, _STATUS_COLOR["unknown"])


def _dot_style(color: str) -> str:
    return f"display:inline-block;width:8px;height:8px;border-radius:50%;background:{color};flex:0 0 auto"


def _tint(color: str, pct: int = 14) -> str:
    """A status color mixed into the surface color, for a subtle status-tinted background."""
    return f"color-mix(in srgb, {color} {pct}%, var(--color-surface))"


def _border_tint(color: str, pct: int = 40) -> str:
    return f"color-mix(in srgb, {color} {pct}%, transparent)"


_WEAR_LABELS = {"green": "Good", "yellow": "Wearing", "orange": "Wearing", "red": "Replace", "unknown": "N/A"}
_SERVICE_LABELS = {"green": "OK", "yellow": "Due soon", "orange": "Due soon", "red": "Due now", "unknown": "N/A"}


def _gear_wear_status(c: dict) -> str:
    """Wear = distance used against the component's own wear limit (lifespan).
    Independent of service items — see issue #171."""
    status = c.get("lifespan_status")
    if status:
        return status
    from tools.gear_tracker import _component_status
    usage = c.get("component_usage_km") or c.get("distance_since_km")
    return _component_status(usage, c.get("lifespan_km"))


def _gear_service_status(c: dict) -> str:
    """Service = the worst status among the component's maintenance items;
    'unknown' when it has none."""
    from tools.gear_tracker import _worst_status
    return _worst_status([s.get("status") for s in (c.get("services") or [])])


def _gear_indicator(kind: str, status: str, labels: dict, detail: str = "") -> str:
    color = _status_color(status)
    extra = f' <span style="color:var(--color-neutral-500)">{_e(detail)}</span>' if detail else ""
    return (
        f'<span class="gt-ind gt-ind-{kind}" data-status="{_e(status)}" '
        f'style="display:inline-flex;align-items:center;gap:6px;font-size:11px;color:{color}">'
        f'<span style="{_dot_style(color)}"></span>{_e(labels.get(status, "N/A"))}{extra}</span>'
    )


def _gear_legend() -> str:
    def item(status: str, text: str) -> str:
        return (f'<span style="display:inline-flex;align-items:center;gap:6px">'
                f'<span style="{_dot_style(_status_color(status))}"></span>{text}</span>')
    return f"""
      <div class="gt-legend" style="display:flex;flex-wrap:wrap;gap:6px 18px;font-size:12px;color:var(--color-neutral-400)">
        <span><strong>Wear</strong> = distance used vs the part&rsquo;s wear limit:</span>
        {item("green", "Green &le;60% used")}{item("yellow", "Amber 60&ndash;100%")}{item("red", "Red past limit")}
        <span><strong>Service</strong> = maintenance items (lube, checks):</span>
        {item("green", "Green on track")}{item("yellow", "Amber due soon")}{item("red", "Red due / overdue")}
      </div>"""


def _gear_icon(name: str) -> str:
    if name == "logbook":
        return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4h11a2 2 0 0 1 2 2v14H7a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3z"/><path d="M7 4v16"/><path d="M10 8h6"/><path d="M10 12h6"/></svg>'
    if name == "pencil":
        return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4l11-11a2.8 2.8 0 0 0-4-4L4 16v4z"/><path d="M13.5 6.5l4 4"/></svg>'
    if name == "plus":
        return '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14"/><path d="M5 12h14"/></svg>'
    return ""


def _gear_bike_overview_card(g: dict) -> str:
    """A clickable bike card (Bikes overview) that jumps to its entry in the
    Bike Component Tracker section below via a same-page anchor link — no JS
    needed."""
    color = _status_color(g["status_indicator"])
    n = len(g["components"])
    badge = ""
    if g["status_indicator"] == "red":
        badge = (
            f'<span class="gt-badge" style="color:{color};background:{_tint(color)};'
            f'border-color:{_border_tint(color)}"><span style="{_dot_style(color)}"></span>Service due</span>'
        )
    stats = [("Distance", _fmt_km(g.get("distance_km")))]
    if g.get("duration_min"):
        stats.append(("Time", _fmt_dur(g.get("duration_min"))))
    if g.get("total_activities") is not None:
        stats.append(("Rides", str(g["total_activities"])))
    stats_html = "".join(
        f'<div style="font-size:12px;white-space:nowrap"><span style="color:var(--color-text)">{_e(v)}</span> '
        f'<span style="color:var(--color-neutral-500)">{html.escape(k)}</span></div>'
        for k, v in stats
    )
    return f"""
    <a class="card gt-bike-card" href="#bike-{_e(g.get('uuid') or '')}" style="padding:14px;gap:10px">
      <div style="font-size:15px;font-weight:600;font-family:var(--font-heading)">{_e(g.get("name"))}</div>
      <div style="display:flex;gap:14px;flex-wrap:wrap">{stats_html}</div>
      <div style="display:flex;align-items:center;justify-content:space-between;padding-top:10px;border-top:1px solid var(--color-divider)">
        <span style="font-size:12px;color:var(--color-neutral-500)">{n} component{"" if n == 1 else "s"} tracked</span>
        {badge}
      </div>
    </a>"""


def _gear_shoe_card(g: dict) -> str:
    color = _status_color(g["status_indicator"])
    max_km = g.get("max_distance_km") or 750
    pct = min(((g.get("distance_km") or 0) / max_km) * 100, 100) if max_km else 0
    distance_line = _fmt_km(g.get("distance_km"))
    if g.get("max_distance_km"):
        distance_line += f" of {_fmt_km(g['max_distance_km'])}"
    return f"""
    <div class="card" style="padding:14px;gap:10px">
      <div style="display:flex;align-items:center;gap:10px">
        <span style="font-size:19px;line-height:1">\U0001F3C3</span>
        <div style="min-width:0">
          <div style="font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="{_e(g.get("name"))}">{_e(g.get("name"))}</div>
          <div style="font-size:11px;color:var(--color-neutral-500)">{_e(g.get("model") or "Shoes")}</div>
        </div>
      </div>
      <div style="font-size:12px;color:var(--color-neutral-400)">{distance_line}</div>
      <div class="gt-wearbar"><div style="width:{pct:.0f}%;background:{color}"></div></div>
    </div>"""


def _gear_component_row(c: dict) -> str:
    """One row of the Bike Component Tracker table — a CSS-grid `<a>` (not a
    real `<table>` row: browsers foster-parent stray children out of a real
    `<table>`/`<tbody>`, so an anchor can't stand in for a `<tr>` there) that
    opens the component's detail/log-maintenance modal via a same-page
    `#component-<id>` anchor, shown with `:target` (see the .gear-modal CSS)
    — no JS needed. Wear and Service are separate indicators (issue #171)."""
    wear = _gear_wear_status(c)
    wear_color = _status_color(wear)
    lifespan = c.get("lifespan_km")
    usage = c.get("component_usage_km") or c.get("distance_since_km") or 0
    pct = min((usage / lifespan) * 100, 100) if lifespan else 8
    lifespan_txt = _fmt_km(lifespan) if lifespan else "N/A"
    service = _gear_service_status(c)
    return f"""
    <a class="gt-comp-row gt-comp-grid" href="#component-{_e(c['id'])}">
      <div>{_e(c["name"])}</div>
      <div style="color:var(--color-neutral-400)">{_e(c["last_serviced"])}</div>
      <div>{_fmt_km(c.get("component_usage_km") or c.get("distance_since_km"))}</div>
      <div style="color:var(--color-neutral-400)">{lifespan_txt}</div>
      <div style="display:flex;align-items:center;gap:8px">
        <div style="width:52px;height:6px;border-radius:99px;background:var(--color-neutral-800);overflow:hidden;flex:none">
          <div style="height:100%;border-radius:99px;background:{wear_color};width:{pct:.0f}%"></div>
        </div>
        {_gear_indicator("wear", wear, _WEAR_LABELS)}
      </div>
      <div>{_gear_indicator("service", service, _SERVICE_LABELS)}</div>
    </a>"""


def _gear_service_row(component: dict, service: dict) -> str:
    color = _status_color(service["status"])
    km_until = service.get("km_until_next_service")
    if km_until is None:
        until_txt = "N/A"
    elif km_until <= 0:
        until_txt = "Due now"
    else:
        until_txt = _fmt_km(km_until)
    return f"""
      <div class="gt-service-row" style="border-left:3px solid {color};background:{_tint(color)}">
        <div style="font-weight:600">{_e(service.get("service_type"))}</div>
        <div style="color:var(--color-neutral-400)">{_e(service.get("last_serviced"))}</div>
        <div>{until_txt}</div>
        <a href="#service-{_e(component['id'])}-{_e(service['id'])}" class="gt-service-log" title="Log service" aria-label="Log service">{_gear_icon("logbook")}</a>
        <a href="#service-edit-{_e(component['id'])}-{_e(service['id'])}" class="gt-service-log" title="Edit service" aria-label="Edit service">{_gear_icon("pencil")}</a>
      </div>"""


def _gear_service_log_modal(component: dict, service: dict, token: str | None) -> str:
    now_value = local_now().strftime("%Y-%m-%dT%H:%M")
    service_type = service.get("service_type") or component.get("name") or "service"
    return f"""
    <div id="service-{_e(component['id'])}-{_e(service['id'])}" class="gear-modal">
      <a href="#component-{_e(component['id'])}" class="gear-modal-backdrop" aria-label="Close"></a>
      <div class="gear-modal-dialog gear-modal-dialog-small">
        <div>
          <div style="font-size:16px;font-weight:600;font-family:var(--font-heading)">Log {_e(service_type)}</div>
          <div style="font-size:12px;color:var(--color-neutral-500);margin-top:2px">{_e(component.get("name"))}</div>
        </div>
        <form class="gear-form" method="post" action="{_e(_gear_api_url('/api/gear/maintenance', token))}">
          <input type="hidden" name="component_id" value="{_e(component['id'])}">
          <input type="hidden" name="service_id" value="{_e(service['id'])}">
          <input type="hidden" name="action" value="{_e(service_type)}">
          <label>Date/time<input type="datetime-local" name="service_datetime" value="{_e(now_value)}"></label>
          <label style="flex:1 1 100%">Notes<input type="text" name="notes" placeholder="optional"></label>
          <button type="submit">Log</button>
        </form>
        <a href="#component-{_e(component['id'])}" style="align-self:flex-end;font-size:12px;color:var(--color-neutral-500);text-decoration:none">Back</a>
      </div>
    </div>"""


def _gear_service_edit_modal(component: dict, service: dict, token: str | None) -> str:
    interval = service.get("service_interval_km")
    interval_value = "" if interval is None else f"{interval:g}"
    return f"""
    <div id="service-edit-{_e(component['id'])}-{_e(service['id'])}" class="gear-modal">
      <a href="#component-{_e(component['id'])}" class="gear-modal-backdrop" aria-label="Close"></a>
      <div class="gear-modal-dialog gear-modal-dialog-small">
        <div>
          <div style="font-size:16px;font-weight:600;font-family:var(--font-heading)">Edit service</div>
          <div style="font-size:12px;color:var(--color-neutral-500);margin-top:2px">{_e(component.get("name"))}</div>
        </div>
        <form class="gear-form" method="post" action="{_e(_gear_api_url('/api/gear/services', token))}">
          <input type="hidden" name="component_id" value="{_e(component['id'])}">
          <input type="hidden" name="service_id" value="{_e(service['id'])}">
          <label>Service<input type="text" name="service_type" value="{_e(service.get('service_type'))}" required></label>
          <label>Interval (km)<input type="number" step="1" min="0" name="service_interval_km" value="{interval_value}" placeholder="optional"></label>
          <label style="flex:1 1 100%">Notes<input type="text" name="notes" value="{_e(service.get('notes') or '')}" placeholder="optional"></label>
          <button type="submit">Save</button>
        </form>
        <form class="gear-form" method="post" action="{_e(_gear_api_url('/api/gear/services', token))}">
          <input type="hidden" name="component_id" value="{_e(component['id'])}">
          <input type="hidden" name="service_id" value="{_e(service['id'])}">
          <input type="hidden" name="delete" value="1">
          <button type="submit">Delete service</button>
        </form>
        <a href="#component-{_e(component['id'])}" style="align-self:flex-end;font-size:12px;color:var(--color-neutral-500);text-decoration:none">Back</a>
      </div>
    </div>"""


def _gear_add_service_modal(component: dict, token: str | None) -> str:
    return f"""
    <div id="service-add-{_e(component['id'])}" class="gear-modal">
      <a href="#component-{_e(component['id'])}" class="gear-modal-backdrop" aria-label="Close"></a>
      <div class="gear-modal-dialog gear-modal-dialog-small">
        <div>
          <div style="font-size:16px;font-weight:600;font-family:var(--font-heading)">Add service</div>
          <div style="font-size:12px;color:var(--color-neutral-500);margin-top:2px">{_e(component.get("name"))}</div>
        </div>
        <form class="gear-form" method="post" action="{_e(_gear_api_url('/api/gear/services', token))}">
          <input type="hidden" name="component_id" value="{_e(component['id'])}">
          <label>Service<input type="text" name="service_type" placeholder="Lube" required></label>
          <label>Interval (km)<input type="number" step="1" min="0" name="service_interval_km" placeholder="optional"></label>
          <label style="flex:1 1 100%">Notes<input type="text" name="notes" placeholder="optional"></label>
          <button type="submit">Add</button>
        </form>
        <a href="#component-{_e(component['id'])}" style="align-self:flex-end;font-size:12px;color:var(--color-neutral-500);text-decoration:none">Back</a>
      </div>
    </div>"""


def _gear_component_modal(c: dict, bike_name: str | None, history: list[dict], token: str | None) -> str:
    """The CSS-only (`:target`) modal a component row opens: status, wear
    bar, key dates, recent maintenance, a log-maintenance form, and an
    "Edit component" disclosure for renaming/adjusting the interval."""
    wear = _gear_wear_status(c)
    color = _status_color(wear)
    service = _gear_service_status(c)
    lifespan = c.get("lifespan_km")
    usage = c.get("component_usage_km") or c.get("distance_since_km") or 0
    pct = min((usage / lifespan) * 100, 100) if lifespan else 8
    lifespan_value = "" if lifespan is None else f"{lifespan:g}"
    last_serviced = c.get("last_serviced") or "Never"

    linked_note = (
        '<div style="font-size:11px;color:var(--color-neutral-600)">Linked to its own '
        'Garmin-tracked gear item &mdash; distance comes from Garmin, not this bike.</div>'
        if c.get("linked_gear_uuid") else ""
    )

    services = c.get("services") or []
    service_rows = "".join(_gear_service_row(c, service) for service in services)
    services_empty = '<div class="muted" style="font-size:12px">No services yet.</div>' if not services else ""
    service_modals = "".join(
        _gear_service_log_modal(c, service, token) + _gear_service_edit_modal(c, service, token)
        for service in services
    ) + _gear_add_service_modal(c, token)

    component_edit = ""
    if not c.get("linked_gear_uuid"):
        component_edit = f"""
        <details class="gear-actions">
          <summary>Edit component</summary>
          <form class="gear-form" method="post" action="{_e(_gear_api_url('/api/gear/components', token))}">
            <input type="hidden" name="component_id" value="{_e(c['id'])}">
            <input type="hidden" name="bike_uuid" value="{_e(c['bike_uuid'])}">
            <label>Name<input type="text" name="name" value="{_e(c['name'])}" required></label>
            <label>Install date<input type="date" name="install_date" value="{_e(c['install_date'])}"></label>
            <label>Lifespan (km)<input type="number" step="1" min="0" name="maintenance_interval_km"
                value="{lifespan_value}" placeholder="optional"></label>
            <button type="submit">Save</button>
          </form>
        </details>"""

    unlink_form = f"""
      <form method="post" action="{_e(_gear_api_url('/api/gear/components', token))}" style="margin:0">
        <input type="hidden" name="component_id" value="{_e(c['id'])}">
        <input type="hidden" name="bike_uuid" value="{_e(c['bike_uuid'])}">
        <input type="hidden" name="name" value="{_e(c['name'])}">
        <input type="hidden" name="unlink" value="1">
        <button type="submit" style="border:0;background:transparent;padding:0;font:inherit;font-size:12px;color:var(--color-neutral-500);cursor:pointer">Unlink</button>
      </form>"""

    return f"""
    <div id="component-{_e(c['id'])}" class="gear-modal">
      <a href="#gm-modal-close" class="gear-modal-backdrop" aria-label="Close"></a>
      <div class="gear-modal-dialog">
        <div>
          <div style="font-size:16px;font-weight:600;font-family:var(--font-heading)">{_e(c["name"])}</div>
          <div style="font-size:12px;color:var(--color-neutral-500);margin-top:2px">{_e(bike_name)}</div>
        </div>
        <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap">
          <span style="font-size:11px;color:var(--color-neutral-500)">Wear</span>{_gear_indicator("wear", wear, _WEAR_LABELS)}
          <span style="font-size:11px;color:var(--color-neutral-500)">Service</span>{_gear_indicator("service", service, _SERVICE_LABELS)}
        </div>
        <div style="height:6px;border-radius:99px;background:var(--color-neutral-800);overflow:hidden">
          <div style="height:100%;border-radius:99px;background:{color};width:{pct:.0f}%"></div>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;font-size:13px;color:var(--color-neutral-300)">
          <div><div style="color:var(--color-neutral-500);font-size:11px;margin-bottom:2px">Installed</div>{_e(c["install_date"])}</div>
          <div><div style="color:var(--color-neutral-500);font-size:11px;margin-bottom:2px">Last Serviced</div>{_e(last_serviced)}</div>
          <div><div style="color:var(--color-neutral-500);font-size:11px;margin-bottom:2px">KMs used</div>{_fmt_km(c.get("component_usage_km") or c.get("distance_since_km"))}</div>
          <div><div style="color:var(--color-neutral-500);font-size:11px;margin-bottom:2px">KMs left</div>{_fmt_km(c.get("km_until_replacement"))}</div>
        </div>
        {linked_note}
        <div style="border-top:1px solid var(--color-divider)"></div>
        <div>
          <div style="font-size:13px;font-weight:600;font-family:var(--font-heading);margin-bottom:8px">Services</div>
          <div class="gt-service-list">
            <div class="gt-service-head"><div>Service</div><div>Last</div><div>Next</div><div></div><div></div></div>
            {service_rows}
            {services_empty}
          </div>
          <a href="#service-add-{_e(c['id'])}" class="gt-service-log" title="Add service" aria-label="Add service" style="margin-top:7px">{_gear_icon("plus")}</a>
        </div>
        {component_edit}
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px">
          {unlink_form}
          <a href="#gm-modal-close" style="font-size:12px;color:var(--color-neutral-500);text-decoration:none">Close</a>
        </div>
      </div>
    </div>
    {service_modals}"""


def _gear_link_component_form(g: dict, linkable_gear: list[dict], token: str | None) -> str:
    """Replaces the old free-text "Add component" form (issue 63): pick one
    of the athlete's own Garmin-tracked gear items (a chain, cassette, tires,
    ... registered as its own gear — see the gear tool) to link, so status is
    judged against that item's real tracked distance instead of a
    hand-typed/guessed one. "Custom" still creates a plain, bike-distance-based
    component for parts Garmin doesn't track individually.

    A linked component is named after the Garmin gear item it is linked to.
    Custom components use the optional Name field, falling back to Type.

    There's no Install date field either, for the same reason: a linked
    component's install date comes from that Garmin gear item's own
    ``dateBegin`` — also carried in the option's value — falling back to
    today when Garmin doesn't have one (see post_component). A Custom
    component still just defaults to today, same as before.
    """
    from tools.gear_tracker import COMPONENT_TYPES

    opts = ['<option value="">Custom (not tracked in Garmin)</option>']
    for lg in linkable_gear:
        gear_name = lg.get("name") or "Unnamed gear"
        label = gear_name
        if lg.get("distance_km") is not None:
            label += f" — {_fmt_km(lg['distance_km'])}"
        value = f"{lg['uuid']}:{gear_name}:{lg.get('date_begin') or ''}"
        opts.append(f'<option value="{_e(value)}">{_e(label)}</option>')
    options_html = "".join(opts)
    type_options = "".join(f'<option value="{t}">{t}</option>' for t in COMPONENT_TYPES)
    return f"""
    <details class="gear-actions" style="margin-top:4px">
      <summary>+ Link component</summary>
      <form class="gear-form" method="post" action="{_e(_gear_api_url('/api/gear/components', token))}">
        <input type="hidden" name="bike_uuid" value="{_e(g.get('uuid') or '')}">
        <input type="hidden" name="bike_name" value="{_e(g.get('name') or '')}">
        <label>Garmin gear<select name="linked_gear_uuid">{options_html}</select></label>
        <label>Name<input type="text" name="name" placeholder="Custom component"></label>
        <label>Type<select name="component_type">{type_options}</select></label>
        <label>Lifespan (km)<input type="number" step="1" min="0" name="maintenance_interval_km" placeholder="optional"></label>
        <button type="submit">Link</button>
      </form>
    </details>"""


def _gear_bike_block(g: dict, linkable_gear: list[dict], token: str | None, is_first: bool) -> str:
    """One bike's entry in the Bike Component Tracker — an expandable
    `<details>` (open by default for the first bike, or any bike needing
    attention) holding its component rows and the Link-component form."""
    from tools.gear_tracker import list_maintenance_log

    components = g["components"]
    is_open = is_first or g["status_indicator"] == "red"

    if components:
        rows_html = "".join(_gear_component_row(c) for c in components)
        modals_html = "".join(
            _gear_component_modal(
                c, g.get("name"), list_maintenance_log(component_id=c["id"], limit=3), token,
            )
            for c in components
        )
        list_html = f"""
        <div style="overflow-x:auto">
          <div style="min-width:700px">
            <div class="gt-comp-grid" style="padding:4px 10px 8px;font-size:10px;text-transform:uppercase;
                letter-spacing:.05em;color:var(--color-neutral-500)">
              <div>Component</div><div>Last Serviced</div><div>KMs Used</div><div>Lifespan</div><div>Wear</div><div>Service</div>
            </div>
            <div style="display:flex;flex-direction:column;gap:4px">{rows_html}</div>
          </div>
        </div>
        {modals_html}"""
    else:
        list_html = '<div class="muted" style="font-size:12px">No components tracked yet — link one below.</div>'

    return f"""
    <details class="gt-bike" id="bike-{_e(g.get('uuid') or '')}"{" open" if is_open else ""}>
      <summary>
        <span style="display:flex;align-items:center;gap:10px">
          <span style="{_dot_style(_status_color(g["status_indicator"]))}"></span>
          <span style="font-size:15px;font-weight:600;font-family:var(--font-heading)">{_e(g.get("name"))}</span>
        </span>
      </summary>
      <div style="padding:0 14px 14px;display:flex;flex-direction:column;gap:6px">
        {list_html}
        {_gear_link_component_form(g, linkable_gear, token)}
      </div>
    </details>"""


def _gear_history_section(log_entries: list[dict], bike_names: dict) -> str:
    """Maintenance History — a table with a CSS-only (radio-driven, matching
    the tab/range-toggle pattern above) "Show all"/"Show less" beyond the
    first 5 rows, so long histories don't dominate the tab by default."""
    if not log_entries:
        return """
    <div>
      <div class="section-title">Maintenance History</div>
      <div class="muted" style="font-size:13px">No maintenance logged yet.</div>
    </div>"""

    visible_cap = 5
    rows = []
    for i, entry in enumerate(log_entries):
        bike_name = bike_names.get(entry.get("bike_uuid")) or entry.get("bike_name")
        cls = ' class="gt-hist-extra"' if i >= visible_cap else ""
        rows.append(f"""
        <tr{cls}>
          <td style="color:var(--color-neutral-400);white-space:nowrap">{_e(entry["date"])}</td>
          <td>{_e(bike_name)}</td>
          <td>{_e(entry.get("component_name"))}</td>
          <td>{_e((entry.get("action") or "").title())}</td>
          <td style="color:var(--color-neutral-500)">{_e(entry.get("notes") or "—")}</td>
        </tr>""")
    rows_html = "".join(rows)

    toggle_inputs, toggle_labels = "", ""
    if len(log_entries) > visible_cap:
        toggle_inputs = (
            '<input class="hide" type="radio" name="gt-hist" id="gt-hist-lim" checked>'
            '<input class="hide" type="radio" name="gt-hist" id="gt-hist-all">'
        )
        toggle_labels = (
            '<label class="gt-hist-toggle" for="gt-hist-all">Show all</label>'
            '<label class="gt-hist-toggle" for="gt-hist-lim">Show less</label>'
        )

    return f"""
    {toggle_inputs}
    <div class="gt-history">
      <div style="display:flex;align-items:baseline;justify-content:space-between;margin-bottom:8px">
        <div class="section-title" style="margin-bottom:0">Maintenance History</div>
        {toggle_labels}
      </div>
      <div style="overflow-x:auto">
        <table class="gear-table">
          <thead><tr><th>Date</th><th>Bike</th><th>Component</th><th>Action</th><th>Notes</th></tr></thead>
          <tbody>{rows_html}</tbody>
        </table>
      </div>
    </div>"""


def _panel_gear(data: dict, token: str | None = None, error: str | None = None) -> str:
    gear_status = data.get("gear_status")
    if not gear_status:
        err = data.get("gear_status_err") or "no data"
        return f'<section class="panel tabpanel tp-gear"><div class="err">Gear tracker unavailable — {_e(err)}</div></section>'

    gear = gear_status.get("gear") or []
    active_gear = [g for g in gear if (g.get("status") or "active").lower() == "active"]
    bikes = [g for g in active_gear if g["is_bike"]]
    shoes = [g for g in active_gear if g["is_shoe"]]
    linkable_gear = gear_status.get("linkable_gear") or []

    error_html = (
        f'<div style="padding:10px 12px;border-radius:var(--radius-md);font-size:13px;color:#f0b3ab;'
        f'background:color-mix(in srgb, #cf5a4e 16%, var(--color-surface))">{_e(error)}</div>'
        if error else ""
    )

    bike_cards_html = "".join(_gear_bike_overview_card(g) for g in bikes) or \
        '<div class="muted" style="font-size:13px">No bikes registered yet.</div>'
    shoe_cards_html = "".join(_gear_shoe_card(g) for g in shoes) or \
        '<div class="muted" style="font-size:13px">No shoes registered yet.</div>'

    bikes_html = "".join(
        _gear_bike_block(g, linkable_gear, token, is_first=(i == 0)) for i, g in enumerate(bikes)
    ) or '<div class="muted" style="font-size:13px">No bikes registered yet.</div>'

    # The maintenance log comes from gear_status itself (build_gear_status
    # already fetched it) rather than a second gear_tracker call/connection —
    # see issue #58.
    bike_names = {g["uuid"]: g.get("name") for g in gear if g.get("uuid")}
    log_entries = gear_status.get("maintenance_log") or []
    history_html = _gear_history_section(log_entries, bike_names)

    return f"""
    <section class="panel tabpanel tp-gear" style="flex-direction:column;gap:20px">
      <div style="font-family:var(--font-heading);font-size:20px">Gear</div>
      {error_html}
      <span id="gm-modal-close"></span>
      <div>
        <div class="section-title">Bikes</div>
        <div class="gt-grid">{bike_cards_html}</div>
      </div>
      <div>
        <div class="section-title">Shoes</div>
        <div class="gt-grid">{shoe_cards_html}</div>
      </div>
      <div>
        <div class="section-title">Bike Component Tracker</div>
        {_gear_legend()}
        {bikes_html}
      </div>
      {history_html}
    </section>"""


# ── ASSEMBLY ─────────────────────────────────────────────────────────────────

_SVG_DEFS = """
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
  <linearGradient id="gArea" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="var(--color-accent)" stop-opacity="0.34"></stop><stop offset="1" stop-color="var(--color-accent)" stop-opacity="0"></stop></linearGradient>
  <linearGradient id="gRhr" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#cf5a4e" stop-opacity="0.34"></stop><stop offset="1" stop-color="#cf5a4e" stop-opacity="0"></stop></linearGradient>
  <linearGradient id="gHrv" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#7fc9b0" stop-opacity="0.34"></stop><stop offset="1" stop-color="#7fc9b0" stop-opacity="0"></stop></linearGradient>
  <linearGradient id="gSleep" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#6f9ce8" stop-opacity="0.34"></stop><stop offset="1" stop-color="#6f9ce8" stop-opacity="0"></stop></linearGradient>
  <linearGradient id="gStress" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#d9a441" stop-opacity="0.34"></stop><stop offset="1" stop-color="#d9a441" stop-opacity="0"></stop></linearGradient>
  <linearGradient id="gSteps" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#4fae72" stop-opacity="0.34"></stop><stop offset="1" stop-color="#4fae72" stop-opacity="0"></stop></linearGradient>
</defs></svg>"""


def _pwa_asset_url(path: str, token: str | None) -> str:
  return f"{path}?{urlencode({'token': token})}" if token else path


def _gear_api_url(path: str, token: str | None) -> str:
    """A /api/gear/* route URL, carrying the bearer token when one was supplied."""
    return f"{path}?{urlencode({'token': token})}" if token else path


# ── CHART INTERACTIVITY (vanilla JS, no external libraries) ────────────────
# Reads data off the markup emitted above: `data-points` (JSON [{x,y,d,v}, ...]
# in viewBox coordinates) on line/area charts, and `data-date`/`data-value`
# text attributes on tappable bar segments. Drives a single shared tooltip +
# per-chart crosshair overlay; never touches the underlying data.

_CHART_JS = """
(function () {
  var tip = document.getElementById('chart-tooltip');
  if (!tip) return;
  var tipDate = tip.querySelector('.tt-date');
  var tipVal = tip.querySelector('.tt-val');
  var activeBar = null;
  var activeLine = null;

  function pointFromEvent(e) {
    if (e.touches && e.touches.length) return e.touches[0];
    if (e.changedTouches && e.changedTouches.length) return e.changedTouches[0];
    return e;
  }

  function showTip(clientX, clientY, dateText, valueText, above) {
    tipDate.textContent = dateText;
    tipVal.textContent = valueText;
    tip.style.display = 'block';
    var pad = 14;
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    var x = clientX - tw / 2;
    var y = above ? clientY - th - pad : clientY + pad;
    if (above && y < 4) y = clientY + pad;
    if (!above && y + th > window.innerHeight) y = clientY - th - pad;
    if (x + tw > window.innerWidth) x = window.innerWidth - tw - 4;
    if (x < 4) x = 4;
    tip.style.left = x + 'px';
    tip.style.top = Math.max(4, y) + 'px';
  }

  function hideAll() {
    tip.style.display = 'none';
    if (activeLine) {
      activeLine.crosshair.style.opacity = 0;
      activeLine.dot.style.opacity = 0;
      activeLine = null;
    }
    activeBar = null;
  }

  function wireCharts(root) {
    (root || document).querySelectorAll('svg.js-linechart').forEach(function (svg) {
      if (svg.__wired) return;
      svg.__wired = true;
      var pts;
      try { pts = JSON.parse(svg.getAttribute('data-points') || '[]'); } catch (err) { return; }
      if (!pts.length) return;
      var hit = svg.querySelector('.chart-hit');
      var crosshair = svg.querySelector('.chart-crosshair');
      var dot = svg.querySelector('.chart-dot');
      if (!hit || !crosshair || !dot) return;
      var vb = svg.viewBox.baseVal;

      function nearest(clientX) {
        var rect = svg.getBoundingClientRect();
        var vx = rect.width ? (clientX - rect.left) / rect.width * vb.width : pts[0].x;
        var best = pts[0], bestDist = Infinity;
        for (var i = 0; i < pts.length; i++) {
          var d = Math.abs(pts[i].x - vx);
          if (d < bestDist) { bestDist = d; best = pts[i]; }
        }
        return best;
      }

      function update(e) {
        var p = pointFromEvent(e);
        var pt = nearest(p.clientX);
        crosshair.setAttribute('x1', pt.x);
        crosshair.setAttribute('x2', pt.x);
        crosshair.style.opacity = 1;
        dot.setAttribute('cx', pt.x);
        dot.setAttribute('cy', pt.y);
        dot.style.opacity = 1;
        activeBar = null;
        activeLine = { crosshair: crosshair, dot: dot };
        showTip(p.clientX, p.clientY, pt.d, pt.v, true);
        readout(pt);
      }

      // A metric card's big number is the range average until a day is
      // hovered or touched, then that day's value (and its date).
      var big = svg.parentNode && svg.parentNode.querySelector('.cc-val');
      var tag = svg.parentNode && svg.parentNode.querySelector('.cc-tag');
      function readout(pt) {
        if (!big || (pt && pt.n === undefined)) return;
        big.textContent = pt ? pt.n : big.getAttribute('data-avg');
        if (tag) tag.textContent = pt ? pt.d : tag.getAttribute('data-avg');
      }

      hit.addEventListener('mousemove', update);
      hit.addEventListener('mousedown', update);
      hit.addEventListener('mouseleave', function () { hideAll(); readout(null); });
      hit.addEventListener('touchend', function () { readout(null); });
      hit.addEventListener('touchstart', function (e) { e.preventDefault(); update(e); }, { passive: false });
      hit.addEventListener('touchmove', function (e) { e.preventDefault(); update(e); }, { passive: false });
    });

    (root || document).querySelectorAll('.js-bar').forEach(function (bar) {
      if (bar.__wired) return;
      bar.__wired = true;
      function activate(e) {
        if (activeBar === bar) { hideAll(); return; }
        hideAll();
        activeBar = bar;
        var p = pointFromEvent(e);
        showTip(p.clientX, p.clientY, bar.getAttribute('data-date') || '', bar.getAttribute('data-value') || '');
      }
      bar.addEventListener('click', activate);
      bar.addEventListener('touchstart', function (e) { e.preventDefault(); activate(e); }, { passive: false });
    });
  }

  wireCharts(document);
  window.__wireCharts = wireCharts;

  // The activity-detail HR/power charts (issue 74) read inline into the
  // card itself (a big current value, a zone badge, a marker sliding along
  // the zone-bounds bar) rather than the floating #chart-tooltip above —
  // wired separately since it targets a different set of sibling elements.
  function wireAdCharts(root) {
    (root || document).querySelectorAll('svg.js-adchart').forEach(function (svg) {
      if (svg.__wired) return;
      svg.__wired = true;
      var pts;
      try { pts = JSON.parse(svg.getAttribute('data-points') || '[]'); } catch (err) { return; }
      if (!pts.length) return;
      var card = svg.closest('.ad-chart-card');
      var hit = svg.querySelector('.chart-hit');
      var crosshair = svg.querySelector('.chart-crosshair');
      var dot = svg.querySelector('.chart-dot');
      if (!card || !hit || !crosshair || !dot) return;
      var vb = svg.viewBox.baseVal;
      var numEl = card.querySelector('.ad-chart-num');
      var capEl = card.querySelector('.ad-chart-caption');
      var zoneEl = card.querySelector('.ad-chart-zone');
      var markerEl = card.querySelector('.ad-chart-marker');
      var avg = {
        value: card.getAttribute('data-avg-value'),
        caption: card.getAttribute('data-avg-caption'),
        zoneLabel: card.getAttribute('data-avg-zone-label'),
        zoneColor: card.getAttribute('data-avg-zone-color'),
        marker: card.getAttribute('data-avg-marker'),
      };

      function nearest(clientX) {
        var rect = svg.getBoundingClientRect();
        var vx = rect.width ? (clientX - rect.left) / rect.width * vb.width : pts[0].x;
        var best = pts[0], bestDist = Infinity;
        for (var i = 0; i < pts.length; i++) {
          var d = Math.abs(pts[i].x - vx);
          if (d < bestDist) { bestDist = d; best = pts[i]; }
        }
        return best;
      }

      function apply(value, caption, zoneLabel, zoneColor, marker) {
        if (numEl) numEl.textContent = value;
        if (capEl) capEl.textContent = caption;
        if (zoneEl && zoneLabel) { zoneEl.textContent = zoneLabel; zoneEl.style.color = zoneColor; }
        if (markerEl && marker !== '' && marker != null) {
          markerEl.style.left = marker + '%';
          markerEl.style.background = zoneColor;
        }
      }

      function update(e) {
        var p = pointFromEvent(e);
        var pt = nearest(p.clientX);
        crosshair.setAttribute('x1', pt.x);
        crosshair.setAttribute('x2', pt.x);
        crosshair.style.opacity = 1;
        dot.setAttribute('cx', pt.x);
        dot.setAttribute('cy', pt.y);
        dot.style.opacity = 1;
        apply(pt.v, pt.t, pt.zl, pt.zc, pt.mp);
      }

      function reset() {
        crosshair.style.opacity = 0;
        dot.style.opacity = 0;
        apply(avg.value, avg.caption, avg.zoneLabel, avg.zoneColor, avg.marker);
      }

      hit.addEventListener('mousemove', update);
      hit.addEventListener('mousedown', update);
      hit.addEventListener('mouseleave', reset);
      hit.addEventListener('touchstart', function (e) { e.preventDefault(); update(e); }, { passive: false });
      hit.addEventListener('touchmove', function (e) { e.preventDefault(); update(e); }, { passive: false });
      hit.addEventListener('touchend', reset);
    });
  }

  wireAdCharts(document);
  window.__wireAdCharts = wireAdCharts;

  document.addEventListener('click', function (e) {
    if (!e.target.closest('.js-linechart') && !e.target.closest('.js-bar')) hideAll();
  });

  window.addEventListener('scroll', hideAll, { passive: true, capture: true });
})();
"""

# Converts the server-rendered "Last sync" time (offset by the operator's
# configured LOCAL_TIMEZONE) to the viewer's actual local
# timezone, using the UTC instant stashed in the element's data attribute.
_TZ_JS = """
document.querySelectorAll('[data-sync-utc]').forEach(function (el) {
  var d = new Date(el.getAttribute('data-sync-utc'));
  if (!isNaN(d.getTime())) {
    el.textContent = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
});
"""

# A component's modal (tools/dashboard.py's .gear-modal, shown via CSS
# :target — see _gear_component_modal) is a single, persistent DOM node
# toggled purely by visibility, not re-rendered each time it opens. Its
# "Edit component" <details> is native HTML state, so once expanded it stays
# expanded across later opens/closes within the same page load — this resets
# it back closed on every navigation between (or out of) a component modal,
# so "Edit component" is always collapsed on a fresh open.
_GEAR_MODAL_JS = """
window.addEventListener('hashchange', function () {
  document.querySelectorAll('.gear-modal .gear-actions[open]').forEach(function (d) { d.open = false; });
});
"""

# The activity-detail modal (issue 74) — a single persistent bottom-sheet node
# (#activity-modal), fetched-and-injected per open rather than pre-rendered
# per activity, so opening it never pulls chart/lap/gear data for activities
# the viewer hasn't clicked. Route map tiles need Leaflet, loaded lazily from
# a CDN on first use rather than bundled, since most opens never show a map
# (indoor/no-GPS activities hide that section entirely).
_ACTIVITY_MODAL_JS = """
(function () {
  var modal = document.getElementById('activity-modal');
  if (!modal) return;
  var backdrop = modal.querySelector('.activity-modal-backdrop');
  var body = document.getElementById('activity-modal-body');
  var leafletMap = null;
  var leafletLoading = null;
  var returnOnClose = false;   // opened from the plan: closing goes back there

  function token() { return document.body.getAttribute('data-token') || ''; }

  function destroyMap() {
    if (leafletMap) { leafletMap.remove(); leafletMap = null; }
  }

  function loadLeaflet() {
    if (window.L) return Promise.resolve();
    if (leafletLoading) return leafletLoading;
    leafletLoading = new Promise(function (resolve) {
      var link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css';
      document.head.appendChild(link);
      var script = document.createElement('script');
      script.src = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js';
      script.onload = function () { resolve(); };
      script.onerror = function () { resolve(); };
      document.head.appendChild(script);
    });
    return leafletLoading;
  }

  function initMap() {
    var el = document.getElementById('activity-map');
    if (!el || !window.L) return;
    var pts;
    try { pts = JSON.parse(el.getAttribute('data-route') || '[]'); } catch (err) { return; }
    if (!pts.length) return;
    destroyMap();
    var map = L.map(el, { zoomControl: true, attributionControl: true, scrollWheelZoom: false });
    var tileUrl = (window.__DASH && window.__DASH.mapTileUrl) ||
      'https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png';
    L.tileLayer(tileUrl, {
      attribution: '&copy; OpenStreetMap contributors &copy; CARTO', maxZoom: 19,
    }).addTo(map);
    var line = L.polyline(pts, { color: '#9184d9', weight: 3, opacity: 0.9 }).addTo(map);
    map.fitBounds(line.getBounds(), { padding: [16, 16] });
    L.circleMarker(pts[0], { radius: 6, color: '#4fae72', fillColor: '#4fae72', fillOpacity: 1 }).addTo(map);
    L.circleMarker(pts[pts.length - 1], { radius: 6, color: '#cf5a4e', fillColor: '#cf5a4e', fillOpacity: 1 }).addTo(map);
    leafletMap = map;
  }

  var wide = window.matchMedia('(min-width: 900px)');
  var openId = null;
  function panelMode() { var t = document.getElementById('tab-activity'); return wide.matches && !!t && t.checked; }
  function markOpen() {
    document.querySelectorAll('.actcard-click.is-open').forEach(function (el) { el.classList.remove('is-open'); });
    if (openId == null || !modal.classList.contains('as-panel')) return;
    document.querySelectorAll('.tp-activity .actcard-click').forEach(function (el) {
      if ((el.getAttribute('onclick') || '').indexOf('openActivityModal(' + openId + ')') === 0) el.classList.add('is-open');
    });
  }

  window.openActivityModal = function (id) {
    var asPanel = panelMode();
    if (asPanel && modal.classList.contains('open') && modal.classList.contains('as-panel') && String(openId) === String(id)) {
      window.closeActivityModal();
      return;
    }
    openId = id;
    modal.classList.toggle('as-panel', asPanel);
    document.body.classList.toggle('act-panel', asPanel);
    modal.classList.add('open');
    document.body.style.overflow = asPanel ? '' : 'hidden';
    markOpen();
    body.innerHTML = '<div class="muted" style="padding:32px 20px;text-align:center;font-size:13px">Loading…</div>';
    var url = '/api/activity/' + id + (token() ? '?token=' + encodeURIComponent(token()) : '');
    fetch(url).then(function (res) { return res.text(); }).then(function (responseHtml) {
      body.innerHTML = responseHtml;
      window.__wireCharts && window.__wireCharts(body);
      window.__wireAdCharts && window.__wireAdCharts(body);
      if (body.querySelector('#activity-map')) loadLeaflet().then(initMap);
    }).catch(function () {
      body.innerHTML = '<div class="muted" style="padding:32px 20px;text-align:center;font-size:13px">Couldn\\u2019t load this activity.</div>';
    });
  };

  // A plan session from Today / Tomorrow: its dialog (pre-rendered in a
  // <template> on the Today panel) opens in the same sheet, right here.
  // A planned workout opens the shared workout view (tools/workout_detail.py),
  // the same one the plan page shows; a change made there reloads the page on
  // close. Offline, the dialog rendered into the page stands in.
  window.openPlanWorkout = function (id, exercise) {
    if (window.WD) {
      return window.WD.open(id, {
        exercise: exercise || null,      // a strength exercise to show first
        fallback: function (wid) { return openPlanTemplate(wid); },
        onClose: function (changed) { if (changed) window.__reloadKeepingScroll(); }
      });
    }
    openPlanTemplate(id);
  };
  function openPlanTemplate(id) {
    var tpl = document.getElementById('plan-workout-' + id);
    if (!tpl) return false;
    destroyMap();
    openId = null;
    modal.classList.remove('as-panel');
    document.body.classList.remove('act-panel');
    markOpen();
    body.innerHTML = '';
    body.appendChild(tpl.content.cloneNode(true));
    body.scrollTop = 0;
    modal.classList.add('open');
    document.body.style.overflow = 'hidden';
    return true;
  }
  function planWorkoutTarget(e) {
    var t = e.target;
    if (!t.closest) return null;
    var card = t.closest('[data-plan-workout]');
    if (!card) return null;
    // A control inside a card does its own thing — unless it is the
    // control carrying data-plan-workout (Today's "Workout details").
    var inner = t.closest('.t-act, button, a, input');
    return inner && inner !== card ? null : card;
  }
  document.addEventListener('click', function (e) {
    // A strength session's exercises (phone) / "Show all" (desktop): a
    // disclosure inside the card, which must not open the card's dialog.
    var tog = e.target.closest && e.target.closest('[data-ts-toggle]');
    if (tog) {
      var box = document.getElementById(tog.getAttribute('aria-controls'));
      if (!box) return;
      var open = tog.getAttribute('aria-expanded') !== 'true';
      tog.setAttribute('aria-expanded', String(open));
      box.hidden = !open;
      var label = tog.getAttribute(open ? 'data-ts-open' : 'data-ts-closed');
      if (label) tog.textContent = label;
      return;
    }
    var card = planWorkoutTarget(e);
    if (card) {
      if (card.tagName === 'A') e.preventDefault();   // the href is the no-JS fallback
      window.openPlanWorkout(card.getAttribute('data-plan-workout'), card.getAttribute('data-plan-ex'));
    }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    var card = planWorkoutTarget(e);
    if (card && card === e.target) { e.preventDefault(); window.openPlanWorkout(card.getAttribute('data-plan-workout'), card.getAttribute('data-plan-ex')); }
  });

  // ── Today (desktop): the workout graph — a bar or step row shows its
  // step as a one-line readout above the graph; arrow keys walk the bars. ──
  function wgSelect(scope, i, focus, toggle) {
    var bar = scope.querySelector('.wg-bar[data-wg-i="' + i + '"]');
    if (!bar) return;
    var wasOn = bar.classList.contains('on');
    scope.querySelectorAll('.wg-bar.on, .wg-row.on').forEach(function (x) {
      x.classList.remove('on');
      if (x.classList.contains('wg-bar')) x.setAttribute('aria-pressed', 'false');
    });
    var ro = scope.querySelector('[data-wro]');
    if (toggle && wasOn) {      // clicking the selected step again clears it
      if (ro) ro.innerHTML = '';
      return;
    }
    bar.classList.add('on');
    bar.setAttribute('aria-pressed', 'true');
    scope.querySelectorAll('.wg-row[data-wg-i="' + i + '"]').forEach(function (r) { r.classList.add('on'); });
    if (ro) ro.innerHTML = bar.getAttribute('data-r') || '';
    if (focus) bar.focus();
  }
  document.addEventListener('click', function (e) {
    var el = e.target.closest && e.target.closest('[data-wg-i]');
    var scope = el && el.closest('[data-wg]');
    if (scope) wgSelect(scope, el.getAttribute('data-wg-i'), false, true);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    var bar = e.target.closest && e.target.closest('.wg-bar');
    var scope = bar && bar.closest('[data-wg]');
    if (!scope) return;
    e.preventDefault();
    wgSelect(scope, parseInt(bar.getAttribute('data-wg-i'), 10) + (e.key === 'ArrowLeft' ? -1 : 1), true);
  });

  // ── Today (desktop): Send to Garmin — builds the workout from its steps,
  // schedules it on its day and links it to the plan. Pressed again once it's
  // on Garmin, it takes the workout back off the watch. ──
  document.addEventListener('click', function (e) {
    var btn = e.target.closest && e.target.closest('[data-garmin-send], [data-garmin-unsend]');
    if (!btn || btn.disabled) return;
    var removing = btn.hasAttribute('data-garmin-unsend');
    var wid = btn.getAttribute(removing ? 'data-garmin-unsend' : 'data-garmin-send');
    var wrap = btn.closest('.td-actions-wrap');
    var msg = wrap && wrap.querySelector('.td-send-msg');
    var idle = btn.getAttribute('aria-label');
    var sendLabel = removing ? (btn.getAttribute('data-send-label') || 'Send to Garmin — create and schedule it') : idle;
    function says(text) { btn.setAttribute('aria-label', text); btn.title = text; }
    btn.disabled = true;
    btn.classList.add('sending');
    says(removing ? 'Taking it off your watch…' : 'Sending to Garmin…');
    if (msg) { msg.textContent = ''; msg.classList.remove('err'); }
    var t = token();
    fetch('/training-plan/api/garmin/' + (removing ? 'unsend' : 'send') + (t ? '?token=' + encodeURIComponent(t) : ''), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workout_id: wid })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { return { ok: r.ok, j: j }; });
    }).then(function (res) {
      btn.classList.remove('sending');
      btn.disabled = false;
      if (res.ok && removing) {
        btn.classList.remove('sent');
        btn.removeAttribute('data-garmin-unsend');
        btn.setAttribute('data-garmin-send', wid);
        says(sendLabel);
        if (msg) msg.textContent = 'Taken off your watch.';
      } else if (res.ok) {
        btn.classList.add('sent');
        btn.removeAttribute('data-garmin-send');
        btn.setAttribute('data-garmin-unsend', wid);
        btn.setAttribute('data-send-label', idle);
        says('On Garmin — scheduled for ' + (res.j.scheduled_date || 'its plan day') + '. Press to take it off your watch');
        if (msg) msg.textContent = 'Scheduled on Garmin for ' + (res.j.scheduled_date || 'its day') +
          ((res.j.warnings || []).length ? ' — Garmin changed: ' + res.j.warnings.join('; ') : '.');
      } else {
        says(idle);
        if (msg) { msg.textContent = res.j.error || (removing ? 'Couldn’t take it off Garmin.' : 'Couldn’t send it to Garmin.'); msg.classList.add('err'); }
      }
    }).catch(function () {
      btn.classList.remove('sending');
      btn.disabled = false;
      says(idle);
      if (msg) { msg.textContent = 'Couldn’t reach the server.'; msg.classList.add('err'); }
    });
  });

  window.closeActivityModal = function () {
    modal.classList.remove('open', 'as-panel');
    document.body.classList.remove('act-panel');
    openId = null;
    markOpen();
    document.body.style.overflow = '';
    destroyMap();
    if (returnOnClose) { returnOnClose = false; history.back(); }
  };

  // ?activity=<id> opens that activity straight away — the plan's workout
  // dialog links here (with &from=plan, so closing it returns to the plan).
  // The parameters are dropped from the URL so a reload doesn't reopen it.
  (function openFromUrl() {
    var q = new URLSearchParams(location.search);
    var id = q.get('activity');
    if (!id || !/^[0-9]+$/.test(id)) return;
    try {
      var url = new URL(location.href);
      url.searchParams.delete('activity');
      url.searchParams.delete('from');
      history.replaceState(history.state, '', url.toString());
    } catch (e) { /* history unavailable */ }
    returnOnClose = q.get('from') === 'plan' && history.length > 1;
    window.openActivityModal(id);
  })();

  backdrop.addEventListener('click', window.closeActivityModal);
  // The side panel belongs to the Activity tab: leaving it (or shrinking the
  // window to a phone) closes it.
  document.addEventListener('change', function (e) {
    if (e.target && e.target.name === 'tab' && modal.classList.contains('as-panel')) window.closeActivityModal();
  });
  if (wide.addEventListener) wide.addEventListener('change', function () {
    if (modal.classList.contains('as-panel')) window.closeActivityModal();
  });
  var closeBtn = modal.querySelector('.activity-modal-close');
  if (closeBtn) closeBtn.addEventListener('click', window.closeActivityModal);
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && modal.classList.contains('open')) window.closeActivityModal();
  });

  // Swipe the sheet down by the whole (padded) drag area to close it. The
  // handle is hidden when the modal is the desktop side panel, so this never
  // fires there.
  if (window.sheetDrag) window.sheetDrag.bind(modal, '.activity-modal-draghandle', {
    sheet: function () { return modal.querySelector('.activity-modal-sheet'); },
    onDismiss: window.closeActivityModal
  });
})();
"""


def _fmt_sync_time(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            dt = to_local(datetime.fromtimestamp(value / 1000, tz=timezone.utc))
            return dt.strftime("%H:%M")
        except (ValueError, OverflowError, OSError):
            return str(value)
    return str(value).replace("T", " ").split(".")[0][-8:-3] if "T" in str(value) else str(value)


def _sync_time_utc_iso(value):
    """The device's last-upload time as a UTC ISO-8601 string, for the
    browser to convert to the viewer's own local timezone client-side.

    Returns None if `value` can't be parsed — the caller then falls back to
    the server-rendered `_fmt_sync_time` text (offset by
    LOCAL_TIMEZONE rather than the viewer's real timezone).
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    try:
        dt = datetime.fromisoformat(str(value).split(".")[0])
        return dt.replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


# The dashboard's app-like behaviour on a phone:
#  - the open tab, Activity filter and Activity week live in the URL (kept
#    there with replaceState), so a reload lands back where you were;
#  - the Activity tab changes week in place — its panel is fetched from
#    /dashboard/activity-week and swapped in (the neighbouring older week is
#    prefetched), with a spinner if that takes more than a moment, instead of
#    reloading the whole dashboard; a clearly sideways swipe does the same;
#  - coming back to the app once the page is stale refreshes it. With the
#    service worker in control the fresh page is fetched in the background
#    (sw.js) and only then swapped in, so the old one stays on screen while
#    "Updating" shows in the top bar, rather than a blank screen.
_APP_JS = """
(function () {
  var cfg = window.__DASH || {};
  var token = document.body.getAttribute('data-token') || '';
  var TAB_BY_ID = { 'tab-today': 'today', 'tab-trends': 'trends', 'tab-activity': 'activity',
                    'tab-you': 'fitness', 'tab-gear': 'gear' };

  // Enables :active tap feedback on iOS Safari.
  document.addEventListener('touchstart', function () {}, { passive: true });

  // ── state in the URL ──
  function setParams(params) {
    try {
      var url = new URL(location.href);
      Object.keys(params).forEach(function (name) {
        var value = params[name];
        if (value === null || value === '') url.searchParams.delete(name);
        else url.searchParams.set(name, value);
      });
      history.replaceState(history.state, '', url.toString());
    } catch (e) { /* URL / history unavailable — state just isn't kept */ }
  }
  function check(id) { var el = document.getElementById(id); if (el) el.checked = true; }

  // A page served from the service worker's cache was rendered for whatever
  // tab / filter it was fetched with, so re-apply the ones in this URL.
  (function applyUrlState() {
    var q = new URLSearchParams(location.search);
    var tab = q.get('tab') || 'today';
    Object.keys(TAB_BY_ID).forEach(function (id) { if (TAB_BY_ID[id] === tab) check(id); });
    check('activity-filter-' + (q.get('filter') || 'all'));
  })();

  document.addEventListener('change', function (e) {
    var t = e.target;
    if (!t || t.type !== 'radio') return;
    if (t.name === 'tab' && TAB_BY_ID[t.id]) {
      var tab = TAB_BY_ID[t.id];
      setParams({ tab: tab === 'today' ? null : tab, error: null });
    } else if (t.name === 'activity-filter') {
      var f = t.id.replace('activity-filter-', '');
      setParams({ filter: f === 'all' ? null : f });
    }
  });

  // ── Today tab: see another day as if it were today ──
  var dpBtn = document.getElementById('dash-date'), dpCal = document.getElementById('dp-cal');
  if (dpBtn && dpCal) {
    var DP = JSON.parse(dpCal.getAttribute('data-cfg') || '{}');
    var DP_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
                     'October', 'November', 'December'];
    var dpView = { y: +DP.date.slice(0, 4), m: +DP.date.slice(5, 7) - 1 };
    var dpPad = function (n) { return (n < 10 ? '0' : '') + n; };
    var dpIso = function (y, m, d) { return y + '-' + dpPad(m + 1) + '-' + dpPad(d); };
    var dpColor = function (score) {
      if (score == null) return 'transparent';
      return score >= 75 ? '#4fae72' : score >= 50 ? '#d9a441' : '#cf5a4e';
    };
    var dpQ = function (sel) { return dpCal.querySelector(sel); };
    var dpGo = function (day) {
      var url = new URL(location.href);
      if (day === DP.today) url.searchParams.delete('date'); else url.searchParams.set('date', day);
      try { sessionStorage.setItem('dash-scroll', String(window.scrollY)); } catch (e) {}   // land back where you were
      location.href = url.toString();
    };
    var dpRender = function () {
      dpQ('[data-cal-title]').textContent = DP_MONTHS[dpView.m] + ' ' + dpView.y;
      var grid = dpQ('[data-cal-days]');
      grid.textContent = '';
      var lead = (new Date(dpView.y, dpView.m, 1).getDay() + 6) % 7;
      var count = new Date(dpView.y, dpView.m + 1, 0).getDate();
      for (var i = 0; i < lead; i++) grid.appendChild(document.createElement('span'));
      for (var d = 1; d <= count; d++) {
        var day = dpIso(dpView.y, dpView.m, d);
        var b = document.createElement('button');
        b.type = 'button';
        b.className = 'dp-day' + (day === DP.today ? ' today' : '') + (day === DP.date ? ' sel' : '');
        var out = day > DP.today || day < DP.min;
        b.disabled = out;
        var score = DP.scores[day];
        b.setAttribute('aria-label', DP_MONTHS[dpView.m] + ' ' + d + (out ? '' : score != null ? ', readiness ' + score : ', no readiness score'));
        if (day === DP.date) b.setAttribute('aria-current', 'date');
        var n = document.createElement('span');
        n.textContent = d;
        var dot = document.createElement('i');
        dot.style.background = day === DP.date && score != null ? 'currentColor' : dpColor(score);
        b.appendChild(n); b.appendChild(dot);
        if (!out) b.addEventListener('click', (function (target) { return function () { dpGo(target); }; })(day));
        grid.appendChild(b);
      }
      var last = dpIso(dpView.y, dpView.m, count);
      dpQ('[data-cal-step="1"]').disabled = last >= DP.today;
      dpQ('[data-cal-step="-1"]').disabled = dpIso(dpView.y, dpView.m, 1) <= DP.min;
    };
    var dpOpen = function (show) {
      dpCal.hidden = !show;
      dpBtn.setAttribute('aria-expanded', show ? 'true' : 'false');
      if (show) { dpView = { y: +DP.date.slice(0, 4), m: +DP.date.slice(5, 7) - 1 }; dpRender(); }
    };
    dpBtn.addEventListener('click', function () { dpOpen(dpCal.hidden); });
    dpCal.querySelectorAll('[data-cal-step]').forEach(function (b) {
      b.addEventListener('click', function () {
        var t = new Date(dpView.y, dpView.m + +b.getAttribute('data-cal-step'), 1);
        dpView = { y: t.getFullYear(), m: t.getMonth() };
        dpRender();
      });
    });
    dpQ('[data-cal-today]').addEventListener('click', function () { dpGo(DP.today); });
    dpQ('[data-cal-close]').addEventListener('click', function () { dpOpen(false); dpBtn.focus(); });
    document.addEventListener('click', function (e) {
      if (!dpCal.hidden && !dpCal.contains(e.target) && !dpBtn.contains(e.target)) dpOpen(false);
    });
    dpCal.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { dpOpen(false); dpBtn.focus(); }
    });
  }

  // ── Activity tab: change week in place ──
  var weekCache = {};
  var loadingWeek = false;
  function panel() { return document.querySelector('.tp-activity'); }
  function currentWeek() { var p = panel(); return p ? (parseInt(p.getAttribute('data-week'), 10) || 0) : 0; }
  function weekUrl(offset) {
    var q = new URLSearchParams();
    q.set('week', String(offset));
    if (token) q.set('token', token);
    return '/dashboard/activity-week?' + q.toString();
  }
  function fetchWeek(offset) {
    if (!weekCache[offset]) {
      weekCache[offset] = fetch(weekUrl(offset), { credentials: 'same-origin' }).then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.text();
      });
      weekCache[offset].catch(function () { delete weekCache[offset]; });
    }
    return weekCache[offset];
  }
  function prefetch(offset) { if (offset >= 0) fetchWeek(offset).catch(function () {}); }
  function fullPageUrl(offset) {
    var url = new URL(location.href);
    url.searchParams.set('tab', 'activity');
    url.searchParams.set('week', String(offset));
    return url.toString();
  }

  function goToWeek(offset) {
    var old = panel();
    var from = currentWeek();
    if (!old || loadingWeek || offset < 0 || offset === from) return;
    loadingWeek = true;
    // Only show the spinner if the week isn't there almost at once (it's
    // usually prefetched, and a flash of spinner reads as jank).
    var spinTimer = setTimeout(function () { old.classList.add('is-loading'); }, 250);
    fetchWeek(offset).then(function (markup) {
      var tpl = document.createElement('template');
      tpl.innerHTML = markup.trim();
      var fresh = tpl.content.firstElementChild;
      if (!fresh) throw new Error('empty response');
      old.replaceWith(fresh);
      if (window.__wireCharts) window.__wireCharts(fresh);
      // Older weeks come in from the left, newer from the right — the way
      // the content would move under a swipe.
      fresh.classList.add(offset > from ? 'slide-from-left' : 'slide-from-right');
      setParams({ week: offset ? String(offset) : null });
      var bar = document.querySelector('.topbar');
      var top = fresh.getBoundingClientRect().top - (bar ? bar.offsetHeight : 0) - 8;
      if (top < 0) window.scrollBy(0, top);
      prefetch(offset + 1);
    }).catch(function () {
      location.href = fullPageUrl(offset);          // fall back to a full page load
    }).then(function () {
      clearTimeout(spinTimer);
      old.classList.remove('is-loading');
      loadingWeek = false;
    });
  }

  window.__goToWeek = goToWeek;

  if (panel()) {
    weekCache[currentWeek()] = Promise.resolve(panel().outerHTML);
    setTimeout(function () { prefetch(currentWeek() + 1); }, 1500);
  }

  document.addEventListener('click', function (e) {
    var link = e.target.closest && e.target.closest('.tp-activity a[data-week]');
    if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    goToWeek(parseInt(link.getAttribute('data-week'), 10) || 0);
  });

  // ── swipe left / right on the Activity tab ──
  // Only a clearly sideways, reasonably quick swipe counts, so scrolling the
  // list (or a slightly diagonal scroll) never flips the week.
  function inSideScroller(el) {
    for (; el && el !== document.body; el = el.parentElement) {
      var ox = getComputedStyle(el).overflowX;
      if ((ox === 'auto' || ox === 'scroll') && el.scrollWidth > el.clientWidth) return true;
    }
    return false;
  }
  var swipe = null;
  document.addEventListener('touchstart', function (e) {
    swipe = null;
    if (e.touches.length !== 1) return;
    var t = e.touches[0];
    var target = e.target;
    var tab = document.getElementById('tab-activity');
    if (!tab || !tab.checked || !target.closest || !target.closest('.tp-activity')) return;
    if (t.clientX < 24 || t.clientX > window.innerWidth - 24) return;   // leave the screen edges to iOS
    if (target.closest('.js-bar, .js-linechart, input, select, textarea, .activity-modal.open')) return;
    if (inSideScroller(target)) return;
    swipe = { x: t.clientX, y: t.clientY, at: Date.now() };
  }, { passive: true });
  document.addEventListener('touchcancel', function () { swipe = null; }, { passive: true });
  document.addEventListener('touchend', function (e) {
    if (!swipe) return;
    var t = e.changedTouches[0];
    var dx = t.clientX - swipe.x, dy = t.clientY - swipe.y, took = Date.now() - swipe.at;
    swipe = null;
    if (Math.abs(dx) < 60 || Math.abs(dx) < Math.abs(dy) * 2 || took > 700) return;
    var week = currentWeek();
    if (dx < 0) { if (week > 0) goToWeek(week - 1); }   // swipe left → newer week
    else goToWeek(week + 1);                            // swipe right → older week
  }, { passive: true });

  // ── refresh when coming back to a stale page ──
  var LOAD_STALE_MS = 60 * 1000;   // a page this old on load came from the SW cache
  var renderedAt = cfg.renderedAt || Date.now();
  var refreshing = false;
  function age() { return Date.now() - renderedAt; }
  // Anything the reader has open on top of the page: a reload would close it.
  var OVERLAYS = '.activity-modal.open, .gear-modal:target, .ftp-dialog:not([hidden]), .wd-overlay:not([hidden]), '
    + '.thr-modal:not([hidden]), .act-cal:not([hidden]), .dp-cal:not([hidden]), #gm-nav-more:checked';
  function busy() {
    return !!document.querySelector(OVERLAYS)
      || /^(INPUT|SELECT|TEXTAREA)$/.test((document.activeElement || {}).tagName || '');
  }
  function remember(key, value) { try { sessionStorage.setItem(key, value); } catch (e) {} }
  function recall(key) { try { return sessionStorage.getItem(key); } catch (e) { return null; } }

  // Reload, putting the page back at the same scroll position afterwards.
  window.__reloadKeepingScroll = function () {
    remember('dash-scroll', String(window.scrollY));
    location.reload();
  };
  // The fresh copy is already cached; if something is open, wait until it's
  // closed before swapping it in, rather than pulling it out from under the reader.
  var applyTimer = null;
  function applyWhenIdle() {
    if (!busy()) { clearInterval(applyTimer); window.__reloadKeepingScroll(); return; }
    if (!applyTimer) applyTimer = setInterval(applyWhenIdle, 1000);
  }

  function refresh() {
    if (refreshing || busy()) return;
    refreshing = true;
    remember('dash-scroll', String(window.scrollY));
    remember('dash-refreshed-at', String(Date.now()));
    var chip = document.getElementById('dash-updating');
    if (chip) chip.hidden = false;
    var sw = navigator.serviceWorker && navigator.serviceWorker.controller;
    if (!sw) { location.reload(); return; }
    var done = false;
    function finish(ok, same) {
      if (done) return;
      done = true;
      navigator.serviceWorker.removeEventListener('message', onMessage);
      if (ok && same) { renderedAt = Date.now(); refreshing = false; if (chip) chip.hidden = true; return; }   // nothing changed: no reload
      if (ok) {                                     // now served, fresh, from the SW cache
        if (chip) chip.hidden = true;
        applyWhenIdle();
        return;
      }
      refreshing = false;
      if (chip) chip.hidden = true;                 // offline / failed: keep what's shown
    }
    function onMessage(e) { if (e.data && e.data.type === 'dashboard-refreshed') finish(!!e.data.ok, !!e.data.same); }
    navigator.serviceWorker.addEventListener('message', onMessage);
    sw.postMessage({ type: 'refresh-dashboard', url: location.href });
    setTimeout(function () { finish(false); }, 30000);
  }

  function refreshIfStale() {
    if (document.visibilityState === 'visible' && cfg.staleAfterMs && age() > cfg.staleAfterMs) refresh();
  }
  document.addEventListener('visibilitychange', refreshIfStale);
  window.addEventListener('pageshow', function (e) { if (e.persisted) refreshIfStale(); });

  var saved = recall('dash-scroll');
  if (saved !== null) {
    try { sessionStorage.removeItem('dash-scroll'); } catch (e) {}
    window.scrollTo(0, parseInt(saved, 10) || 0);
  }
  // Opened from the cache with an old copy: show it, and fetch a fresh one.
  // The 30s guard stops a loop if the fresh copy can't be had.
  var lastRefresh = parseInt(recall('dash-refreshed-at') || '0', 10);
  if (cfg.staleAfterMs && age() > LOAD_STALE_MS && Date.now() - lastRefresh > 30000) refresh();
})();
"""


# The Today screen's In Focus square (swipe / dots) and the FTP dialog.
_TODAY_JS = """
(function () {
  // ── In Focus: dots and title follow the swipe; a dot scrolls to its card ──
  document.querySelectorAll('.focus').forEach(function (focus) {
    var track = focus.querySelector('.focus-track');
    var cards = track.querySelectorAll('.focus-card');
    var dots = focus.querySelectorAll('[data-focus-dot]');
    var title = focus.querySelector('.focus-title');
    var placed = false;
    function step() { return cards.length > 1 ? cards[1].offsetLeft - cards[0].offsetLeft : 1; }
    function show(i) {
      dots.forEach(function (d, j) { d.classList.toggle('on', j === i); });
      if (title && cards[i]) title.textContent = cards[i].getAttribute('data-title');
    }
    function current() { return Math.max(0, Math.min(cards.length - 1, Math.round(track.scrollLeft / step()))); }
    var ticking = false;
    track.addEventListener('scroll', function () {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(function () { ticking = false; show(current()); });
    }, { passive: true });
    dots.forEach(function (d) {
      d.addEventListener('click', function () {
        track.scrollTo({ left: step() * parseInt(d.getAttribute('data-focus-dot'), 10), behavior: 'smooth' });
      });
    });
    // Open on the card the server picked (Recovery on a rest day) once the
    // Today tab is actually showing — a hidden track has no width.
    function place() {
      if (placed || !track.offsetWidth) return;
      placed = true;
      var start = parseInt(focus.getAttribute('data-focus-start'), 10) || 0;
      track.scrollLeft = step() * start;
      show(start);
    }
    place();
    document.addEventListener('change', function (e) { if (e.target && e.target.id === 'tab-today') place(); });
  });

  // ── Today's sessions: dots follow the swipe; the arrows (desktop) step ──
  document.querySelectorAll('.sessions').forEach(function (box) {
    var track = box.querySelector('.sess-track');
    var slides = track.querySelectorAll('.sess-slide');
    var dots = box.querySelectorAll('[data-sess-dot]');
    function step() { return slides.length > 1 ? slides[1].offsetLeft - slides[0].offsetLeft : 1; }
    function current() { return Math.max(0, Math.min(slides.length - 1, Math.round(track.scrollLeft / step()))); }
    function show(i) { dots.forEach(function (d, j) { d.classList.toggle('on', j === i); }); }
    function go(i) { track.scrollTo({ left: step() * Math.max(0, Math.min(slides.length - 1, i)), behavior: 'smooth' }); }
    var ticking = false;
    track.addEventListener('scroll', function () {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(function () { ticking = false; show(current()); });
    }, { passive: true });
    dots.forEach(function (d) {
      d.addEventListener('click', function () { go(parseInt(d.getAttribute('data-sess-dot'), 10)); });
    });
    box.querySelectorAll('[data-sess-step]').forEach(function (b) {
      b.addEventListener('click', function () { go(current() + parseInt(b.getAttribute('data-sess-step'), 10)); });
    });
    // Open on the session the server picked (the first not yet done) once the
    // Today tab is showing: a hidden track has no width to scroll.
    var placed = false;
    function place() {
      if (placed || !track.offsetWidth) return;
      placed = true;
      var i = parseInt(box.getAttribute('data-sess-start'), 10) || 0;
      track.scrollLeft = step() * i;
      show(i);
    }
    place();
    document.addEventListener('change', function (e) { if (e.target && e.target.id === 'tab-today') place(); });
    track.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowRight') { e.preventDefault(); go(current() + 1); }
      else if (e.key === 'ArrowLeft') { e.preventDefault(); go(current() - 1); }
    });
  });

  // ── Trends: remember the range picked last (per device) ──
  var RANGE_KEY = 'dash-trend-range';
  try {
    var saved = localStorage.getItem(RANGE_KEY);
    var radio = saved && document.getElementById('range-' + saved);
    if (radio) radio.checked = true;
  } catch (e) { /* storage unavailable — the default (7d) stands */ }
  document.addEventListener('change', function (e) {
    var t = e.target;
    if (!t || t.name !== 'range' || !t.checked) return;
    try { localStorage.setItem(RANGE_KEY, t.id.replace('range-', '')); } catch (err) { /* not kept */ }
  });

  // ── Trends: remember the tab (Fitness & Fatigue / Metrics) last opened ──
  var TAB_KEY = 'dash-trend-tab';
  try {
    var savedTab = localStorage.getItem(TAB_KEY);
    var tabRadio = savedTab && document.getElementById('trtab-' + savedTab);
    if (tabRadio) tabRadio.checked = true;
  } catch (e) { /* storage unavailable — Fitness & Fatigue stands */ }
  document.addEventListener('change', function (e) {
    var t = e.target;
    if (!t || t.name !== 'trtab' || !t.checked) return;
    try { localStorage.setItem(TAB_KEY, t.id.replace('trtab-', '')); } catch (err) { /* not kept */ }
  });

  // ── FTP from a test: confirm, then write it back to the plan ──
  var dialog = document.getElementById('ftp-dialog');
  if (!dialog) return;
  var input = dialog.querySelector('input[name=ftp]');
  var validate = dialog.querySelector('input[name=validate]');
  var error = dialog.querySelector('.ftp-error');
  var save = dialog.querySelector('[data-ftp-save]');
  function open() { dialog.hidden = false; error.textContent = ''; input.focus(); }
  function close() { dialog.hidden = true; }
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-ftp-open]')) { e.preventDefault(); open(); }
    else if (e.target.closest('[data-ftp-close]')) close();
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !dialog.hidden) close(); });
  save.addEventListener('click', function () {
    var ftp = parseInt(input.value, 10);
    if (!(ftp > 0)) { error.textContent = 'Enter the new FTP in watts.'; return; }
    var day = dialog.getAttribute('data-date');
    var ops = [{ op: 'set_zones', ftp: ftp }];
    if (validate.checked) ops.push({ op: 'set_zone_validation', sport: 'bike', validated: true, at: day });
    save.disabled = true;
    error.textContent = '';
    fetch(dialog.getAttribute('data-endpoint'), {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ operations: ops, reason: 'FTP test ' + day })
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) throw new Error(data.error || ('Server returned ' + res.status));
        window.__reloadKeepingScroll();
      });
    }).catch(function (err) {
      error.textContent = 'Could not save: ' + err.message;
      save.disabled = false;
    });
  });
})();
"""


_TAB_IDS = {
    "today": "tab-today", "trends": "tab-trends", "activity": "tab-activity",
    "fitness": "tab-you", "gear": "tab-gear",
}
_DEFAULT_TAB = "today"
# The shared site nav (tools/navbar.py) drives these tabs through their radios.
_NAV_TABS = _TAB_IDS


def _ftp_dialog(plan: dict | None, token: str | None) -> str:
    """"Update FTP from test" (Today) / "Review" (Fitness): confirm the FTP a
    matched test implies and write it back to the plan, whose zones and
    power targets then recalculate. Saved through the plan viewer's own
    operations API, so it's a normal, restorable plan revision."""
    ftp = (plan or {}).get("ftp_test")
    if not ftp or ftp.get("applied"):
        return ""
    endpoint = _pwa_asset_url("/training-plan/api/operations", token)
    current = f"the plan uses {ftp['current']} W now" if ftp.get("current") else "the plan has no FTP yet"
    return f"""
  <div id="ftp-dialog" class="ftp-dialog" hidden data-endpoint="{_e(endpoint)}" data-date="{_e(ftp["date"])}">
    <div class="ftp-dialog-backdrop" data-ftp-close></div>
    <div class="ftp-dialog-box" role="dialog" aria-modal="true" aria-labelledby="ftp-dialog-title">
      <div id="ftp-dialog-title" style="font-size:18px;font-weight:500">Update FTP from test</div>
      <div style="font-size:13px;color:var(--color-neutral-400);line-height:1.5">
        Best 20 minutes was <b style="color:var(--color-text);font-weight:500">{_e(ftp["best_20min"])} W</b>.
        At 95% that puts FTP at about {_e(ftp["estimate"])} W; {_e(current)}.</div>
      <label class="ftp-field">New FTP (W)
        <input type="number" name="ftp" min="50" max="600" step="1" value="{_e(ftp["estimate"])}" inputmode="numeric"></label>
      <label style="display:flex;align-items:center;gap:8px;font-size:13px;color:var(--color-neutral-300)">
        <input type="checkbox" name="validate" checked>Mark bike zones as tested</label>
      <div style="font-size:12px;color:var(--color-neutral-500);line-height:1.5">The plan&rsquo;s bike zones and every
        workout&rsquo;s power targets recalculate. Saved as a plan revision, so it can be undone from Settings &rarr; History.</div>
      <div class="ftp-error" role="alert"></div>
      <div style="display:flex;justify-content:flex-end;gap:8px">
        <button type="button" class="ftp-btn" data-ftp-close>Cancel</button>
        <button type="button" class="ftp-btn ftp-btn-primary" data-ftp-save>Update FTP</button>
      </div>
    </div>
  </div>"""


def _activity_css() -> str:
    from tools.dashboard_activity import ACTIVITY_CSS
    from tools.dashboard_fitness import FITNESS_CSS
    from tools.dashboard_trends import TRENDS_CSS
    return ACTIVITY_CSS + TRENDS_CSS + FITNESS_CSS


def _dashboard_head(token: str | None) -> str:
    """Everything up to and including ``<body>`` — no data needed, so the
    streamed response (``stream_dashboard``) can send it, styles and all,
    before the data has been fetched."""
    return (
        "<!doctype html>"
        '<html lang="en"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">'
        '<meta name="mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-capable" content="yes">'
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">'
        f'<link rel="manifest" href="{_e(_pwa_asset_url("/manifest.webmanifest", token))}">'
        f"{THEME_BOOT}{ICON_LINKS}"
        "<title>Ridgeline</title>"
        f"<style>{_STYLE}{_activity_css()}{WD_CSS}</style>"
        f'</head><body data-token="{html.escape(token, quote=True) if token else ""}">'
    )


# Placeholder shapes shown while the data is still being fetched: the top
# bar, a few cards and the bottom nav pill, shimmering. Sent straight after
# the head by ``stream_dashboard`` and hidden by the first line of the real
# body (``#dash-boot{display:none}``) once that arrives — so launching the
# app shows a loading screen immediately instead of a blank one.
_BOOT_HTML = """
<div id="dash-boot" role="status" aria-busy="true" aria-label="Loading dashboard">
  <div class="boot-top"><div class="boot-inner">
    <div class="sk" style="width:26px;height:26px;border-radius:50%"></div>
    <div style="flex:1"><div class="sk" style="width:150px;height:13px"></div>
      <div class="sk" style="width:96px;height:9px;margin-top:7px"></div></div>
  </div></div>
  <div class="boot-inner boot-cards">
    <div class="sk" style="height:168px"></div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
      <div class="sk" style="height:96px"></div><div class="sk" style="height:96px"></div></div>
    <div class="sk" style="height:132px"></div>
  </div>
  <div class="boot-nav"><div class="sk"></div></div>
</div>"""

# Last thing in a complete render. The service worker only caches a
# dashboard page carrying this, so a failed or cut-off load is never
# served back as the "instant" cached copy (see sw.js).
DASHBOARD_COMPLETE_MARKER = "<!--dashboard-complete-->"


def _date_picker(data: dict) -> str:
    """The Today tab's day picker, left of the date title: pick a past day to
    see Today as it was then (/dashboard?date=). The same month calendar as
    the Recovery page's, its days dotted with that day's readiness (_APP_JS)."""
    try:
        viewing = date.fromisoformat(str(data["date"])[:10])
        today = date.fromisoformat(str(data.get("today") or data["date"])[:10])
    except (KeyError, ValueError, TypeError):
        return ""
    past = viewing < today
    scores: dict[str, int] = {}
    try:
        import db
        if db.is_configured():
            scores = db.get_readiness_scores((today - timedelta(days=VIEW_HISTORY_DAYS)).isoformat(),
                                             today.isoformat()) or {}
    except Exception:
        logger.warning("Date picker: readiness scores unavailable", exc_info=True)
    cfg = json.dumps({"date": viewing.isoformat(), "today": today.isoformat(),
                      "min": (today - timedelta(days=VIEW_HISTORY_DAYS)).isoformat(), "scores": scores})
    dot = lambda c, label: f'<span><i style="background:{c}"></i>{label}</span>'
    return f"""<div class="dash-date-wrap">
      <button type="button" id="dash-date" class="dash-date{" past" if past else ""}" aria-haspopup="dialog"
          aria-expanded="false" aria-controls="dp-cal" aria-label="Show Today for another day" title="Choose a day">{_ph("calendar-blank", 18)}</button>
      <div id="dp-cal" class="dp-cal" role="dialog" aria-label="Choose a day" data-cfg="{_e(cfg)}" hidden>
        <div class="dp-sp">
          <button type="button" class="dp-icbtn" data-cal-step="-1" aria-label="Previous month">{_ph("caret-left", 18)}</button>
          <div class="dp-title" data-cal-title></div>
          <button type="button" class="dp-icbtn" data-cal-step="1" aria-label="Next month">{_ph("caret-right", 18)}</button>
        </div>
        <div class="dp-grid dp-wd" aria-hidden="true"><span>M</span><span>T</span><span>W</span><span>T</span><span>F</span><span>S</span><span>S</span></div>
        <div class="dp-grid" data-cal-days></div>
        <div class="dp-sp dp-foot">
          <div class="dp-legend">{dot("#4fae72", "High")}{dot("#d9a441", "Moderate")}{dot("#cf5a4e", "Low")}</div>
          <div style="display:flex;gap:4px"><button type="button" class="dp-textbtn" data-cal-today>Today</button>
            <button type="button" class="dp-textbtn" data-cal-close>Close</button></div>
        </div>
      </div>
    </div>"""


def render_dashboard_body(data: dict, token: str | None = None,
                          initial_tab: str | None = None, error: str | None = None,
                          activity_filter: str | None = None) -> str:
    """The data-dependent rest of the page after ``<body>``: every tab,
    the nav, the scripts, and ``</body></html>``. See
    :func:`render_dashboard_html` for the arguments."""
    weekday_line = data.get("date") or ""
    try:
        weekday_line = date.fromisoformat(data["date"]).strftime("%A %-d %B")
    except (KeyError, ValueError, TypeError):
        pass

    sync = data.get("last_sync") or {}
    sync_time = _fmt_sync_time(sync.get("upload_time"))
    sync_utc_iso = _sync_time_utc_iso(sync.get("upload_time"))
    sync_attr = f' data-sync-utc="{html.escape(sync_utc_iso, quote=True)}"' if sync_utc_iso else ""
    sync_line = (
        f'Last sync <span id="sync-time"{sync_attr}>{_e(sync_time)}</span>'
        if sync_time else "Live from Garmin Connect"
    )

    active_tab_id = _TAB_IDS.get(initial_tab, _TAB_IDS[_DEFAULT_TAB])
    checked_filter = activity_filter if activity_filter in _ACTIVITY_FILTERS else "all"
    activity_filter_inputs = "".join(
      f'<input class="hide" type="radio" name="activity-filter" id="activity-filter-{key}"{" checked" if key == checked_filter else ""}>'
      for key in _ACTIVITY_FILTERS
    )

    plan = data.get("plan")
    panels = (_panel_today(data, token) + _panel_trends(data) + _panel_activity(data, token)
             + _panel_fitness(data) + _panel_gear(data, token, error))

    week_pill = ""
    if plan and plan.get("week_number") and plan.get("in_plan"):
        label = " · ".join(p for p in (f"Wk {plan['week_number']}", plan.get("phase")) if p)
        week_pill = (f'<a class="week-pill" href="{_e(_pwa_asset_url("/training-plan", token))}">'
                     f'<span style="width:7px;height:7px;border-radius:50%;background:{plan["phase_color"]}"></span>'
                     f'{_e(label)}</a>')
    # Desktop Today only (CSS): the day in a line, and the goal-race countdown.
    summary = _today_summary(plan)
    today_summary = f'<span class="tb-today-desk">{_e(summary)} &middot; </span>' if summary else ""
    goal = _today_goal(data)
    goal_pill = ""
    if goal and goal.get("days_left", -1) >= 0:
        n = goal["days_left"]
        when = "Race day:" if n == 0 else f'{"day" if n == 1 else "days"} to'
        goal_pill = (f'<span class="goal-pill">{"" if n == 0 else f"<span class=goal-pill-n>{n}</span>"}'
                     f'<span>{when} <b style="font-weight:500">{_e(goal["name"])}</b></span></span>')
    fitness_sub = f"Garmin + {plan['title']}" if plan else "Garmin"
    nav = render_nav_html(None, token, tabs=_NAV_TABS, title=(plan or {}).get("athlete") or "Ridgeline")

    date_picker = _date_picker(data)
    body = f"""
<div style="min-height:100vh;background:
    radial-gradient(120% 60% at 12% -10%, color-mix(in srgb, var(--color-accent) 13%, transparent), transparent 60%),
    var(--color-bg);color:var(--color-text);font-family:var(--font-body)">
  {_SVG_DEFS}
  <input class="hide" type="radio" name="tab" id="tab-today"{" checked" if active_tab_id == "tab-today" else ""}>
  <input class="hide" type="radio" name="tab" id="tab-trends"{" checked" if active_tab_id == "tab-trends" else ""}>
  <input class="hide" type="radio" name="tab" id="tab-activity"{" checked" if active_tab_id == "tab-activity" else ""}>
  <input class="hide" type="radio" name="tab" id="tab-you"{" checked" if active_tab_id == "tab-you" else ""}>
  <input class="hide" type="radio" name="tab" id="tab-gear"{" checked" if active_tab_id == "tab-gear" else ""}>
  {activity_filter_inputs}

  <div class="topbar" style="position:sticky;top:0;z-index:20;backdrop-filter:blur(14px);
      background:color-mix(in srgb, var(--color-bg) 78%, transparent);border-bottom:1px solid var(--color-divider)">
    <div class="topbar-main topbar-inner">
      {date_picker}
      <div style="flex:1;min-width:0">
        <div class="topbar-title">{_e(weekday_line)}</div>
        <div style="font-size:12px;color:var(--color-neutral-500)">{today_summary}{sync_line}</div>
      </div>
      <span id="dash-updating" class="dash-updating" hidden><span class="dash-spin"></span>Updating</span>
      {goal_pill}{week_pill}
    </div>
    <div class="topbar-fitness topbar-inner">
      <label for="tab-today" class="topbar-back" aria-label="Back to Today">{_ph("caret-left", 20)}</label>
      <div style="flex:1;min-width:0">
        <div class="topbar-title">Fitness</div>
        <div style="font-size:12px;color:var(--color-neutral-500);white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{_e(fitness_sub)}</div>
      </div>
    </div>
  </div>

  {nav}

  <div class="tabpanels">{panels}</div>

  {_ftp_dialog(plan, token)}

  <div id="chart-tooltip" class="chart-tooltip" role="status" aria-live="polite">
    <div class="tt-date"></div><div class="tt-val"></div>
  </div>

  <div id="activity-modal" class="activity-modal" role="dialog" aria-modal="true" aria-label="Activity detail">
    <div class="activity-modal-backdrop"></div>
    <div class="activity-modal-sheet">
      <button type="button" class="activity-modal-close" aria-label="Close">&times;</button>
      <div class="activity-modal-draghandle"><div class="activity-modal-handle"></div></div>
      <div id="activity-modal-body" class="activity-modal-body"></div>
    </div>
  </div>
</div>"""

    # When this page was rendered (epoch ms) and how old it may get before
    # coming back to the app refreshes it — read by _APP_JS.
    app_config = json.dumps({
        "renderedAt": int(time.time() * 1000),
        "staleAfterMs": max(0, REFRESH_SECONDS) * 1000,
        "mapTileUrl": map_tile_url(),
    })
    return (
        "<style>#dash-boot{display:none}</style>"
        f"{body}"
        f"<script>window.__DASH = {app_config};</script>"
        f"<script>{_CHART_JS}</script>"
        f"<script>{_TZ_JS}</script>"
        f"<script>{_GEAR_MODAL_JS}</script>"
        f"<script>{SHEET_DRAG_JS}</script>"
        f"<script>{_ACTIVITY_MODAL_JS}</script>"
        f"<script>{WD_JS}</script>"
        f"<script>{_APP_JS}</script>"
        f"<script>{_activity_js()}</script>"
        f"<script>{_TODAY_JS}</script>"
        f'<script>if ("serviceWorker" in navigator) navigator.serviceWorker.register("{_e(_pwa_asset_url("/sw.js", token))}");</script>'
        f"{DASHBOARD_COMPLETE_MARKER}"
        "</body></html>"
    )


def render_dashboard_html(data: dict, token: str | None = None,
                          initial_tab: str | None = None, error: str | None = None,
                          activity_filter: str | None = None) -> str:
    """Render the dashboard data dict into a complete HTML document.

    ``token`` is threaded into the injected site navigation and every
    gear-tracker form action, so navigating or submitting never drops the
    ``?token=`` bearer auth.

    ``initial_tab`` (one of "today" (default), "trends", "activity",
    "fitness", "gear") selects which tab starts open — used so a gear-tracker
    form submission can redirect back to the Gear tab specifically rather
    than always landing on Today.

    ``error``, when given, is shown as a banner at the top of the Gear tab —
    a gear-tracker form error (see ``_error_redirect_url`` in
    tools/gear_tracker.py) redirects back here with ``?error=...``.

    ``activity_filter`` (one of ``_ACTIVITY_FILTERS``; default "all") picks
    the Activity tab's starting sport filter, so a reload keeps it.
    """
    return _dashboard_head(token) + render_dashboard_body(data, token, initial_tab, error, activity_filter)


async def stream_dashboard(week_offset: int = 0, token: str | None = None,
                           initial_tab: str | None = None, error: str | None = None,
                           activity_filter: str | None = None, day: date | None = None):
    """The dashboard as two chunks: the head plus a loading skeleton right
    away, then the real page once its data has been fetched (in a worker
    thread, so a slow fetch doesn't block other requests).

    The status line has already gone out by the time the data fetch runs,
    so a failure is shown in the page rather than as a 500.
    """
    import anyio
    yield _dashboard_head(token) + _BOOT_HTML
    try:
        fetch = (get_dashboard_data, week_offset) + ((day,) if day else ())
        data = await anyio.to_thread.run_sync(*fetch)
        yield render_dashboard_body(data, token, initial_tab, error, activity_filter)
    except Exception as e:  # noqa: BLE001 — shown in the page, never raised
        logger.exception("Dashboard render failed")
        yield ("<style>#dash-boot{display:none}</style>"
               f'<div class="err" style="padding:calc(24px + env(safe-area-inset-top, 0px)) 16px">'
               f"Dashboard error: {_e(e)}</div></body></html>")


def _activity_js() -> str:
    from tools.dashboard_activity import ACTIVITY_JS
    from tools.dashboard_fitness import FITNESS_JS
    from tools.dashboard_trends import TRENDS_JS
    return ACTIVITY_JS + TRENDS_JS + FITNESS_JS


def render_activity_calendar(month: str | None, filter_key: str | None, viewed_offset: int = 0) -> str:
    """The Activity tab's calendar modal for one month (``YYYY-MM``; default:
    this month) — what /dashboard/activity-calendar returns."""
    from tools import dashboard_activity
    today = _local_now().date()
    try:
        year, mon = (int(x) for x in str(month).split("-")[:2])
        date(year, mon, 1)
    except (TypeError, ValueError):
        year, mon = today.year, today.month
    cal = dashboard_activity.calendar_data(year, mon, today)
    return dashboard_activity.render_calendar(year, mon, today, cal, filter_key or "all", viewed_offset)


def render_activity_panel(data: dict, token: str | None = None) -> str:
    """Just the Activity tab's panel (``<section class="tp-activity">``) for
    one week — what ``/dashboard/activity-week`` returns for the tab's
    in-place week navigation (``_APP_JS``)."""
    return _panel_activity(data, token)
