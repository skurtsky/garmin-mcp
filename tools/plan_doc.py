# tools/plan_doc.py
"""Pure operations on a Claude Coach training-plan document (no I/O).

The plan JSON produced by the coach skill is stored verbatim as one document
(see ``reference/plan-schema.md`` in the skill) — ``meta``, ``zones``,
``phases`` and ``weeks[].days[].workouts[]``. Everything that changes it goes
through this module so the web viewer and the MCP tools share one set of
rules:

* ``validate_plan`` — what an upload must satisfy (errors) and should satisfy
  (warnings).
* ``normalize_plan`` — recomputes every week's ``summary`` from the workouts it
  actually contains, so the totals can't drift from the sessions after an edit.
* ``apply_operations`` — the edit vocabulary shared by the viewer and the
  ``amend_training_plan`` MCP tool (add/update/move/remove a workout, edit a
  week, zones, units, and ``set_field``/``append_to_list`` for any other part
  of the document — meta, preferences, assessment, zones, phases,
  raceStrategy).

Viewer settings live in the document as top-level keys the renderers already
understand: ``unit``, ``overrides`` (live FTP/LTHR/threshold-pace/CSS values)
and ``zonesValidated`` — the same keys the viewer's export and the PDF builder
use.
"""
import copy
import re
from datetime import date, datetime, timedelta, timezone
from tools.local_time import local_today

# Plan ids end up in URLs and as a primary key — keep them to safe characters.
PLAN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")

REQUIRED_META = ("id", "event", "planStartDate", "planEndDate", "totalWeeks")

SPORTS = ("swim", "bike", "run", "brick", "strength", "race", "rest", "other")

# Length budgets (warnings, not errors). description is the coach-notes summary
# and keyTargets a ";"-separated bullet list; cues and purpose are short lines.
FIELD_BUDGETS = {"description": 400, "keyTargets": 240, "cues": 200, "purpose": 240}

# Workout tags (athlete-facing chips such as "25m", "AE2", a coach's name),
# the coach's review comments, and the week brief fields.
MAX_TAGS = 8
MAX_TAG_LENGTH = 40
MAX_REVIEWS = 30
# Rouvy links on a bike workout: at most one Rouvy workout, and routes — one
# when a workout is linked, otherwise up to two (a session that plans for two).
ROUVY_SPORTS = ("bike",)
MAX_ROUVY_NAME_LENGTH = 80
MAX_ROUVY_ROUTES = 2
MAX_REVIEW_LENGTH = 800
MAX_KEY_SESSIONS = 6
MAX_KEY_SESSION_LENGTH = 140
MAX_THEME_LENGTH = 240

# Override keys the viewer and build_pdf.py read (plan["overrides"]).
THRESHOLD_KEYS = ("ftp", "bikeLthr", "runLthr", "thresholdPace", "cssLabel", "cssSeconds")
ZONE_SPORTS = ("swim", "bike", "run")
UNITS = ("metric", "imperial")

# Week fields with a known type; update_week takes any other field as-is.
# theme is the week brief's one-liner (the viewer falls back to focus) and
# keySessions its short list: workout ids (shown as "Wed · name") or free text.
WEEK_FIELDS = {"focus": str, "targetHours": (int, float), "targetRunKm": (int, float),
               "isRecoveryWeek": bool, "phase": str, "theme": str, "keySessions": list,
               "sportTargets": dict}
# A week's per-sport targets (what a skeleton week's Volume by sport shows):
# {sport: {"sessions": n, "hours": h, "km": k}}, every number optional.
SPORT_TARGET_KEYS = ("sessions", "hours", "km")
# Week fields update_week can't change: identity, dates (the days hang off
# them), the workouts (workout ops) and the recomputed summary.
WEEK_LOCKED = ("weekNumber", "startDate", "endDate", "days", "summary")

# Paths set_field/append_to_list refuse, each with the op to use instead.
# A path is refused when it is one of these, lies under one, or contains one
# (replacing "meta" wholesale would change meta.id too).
LOCKED_PATHS = {
    ("meta", "id"): "the plan id is its storage key — upload a new plan instead",
    ("meta", "updatedAt"): "it's stamped on every edit",
    ("weeks",): "use update_week for a week and the workout ops for its sessions",
    ("overrides",): "use set_zones",
    ("zonesValidated",): "use set_zone_validation",
    ("unit",): "use set_unit",
}
_PATH_PART_RE = re.compile(r"[^.\[\]]+|\[(-?\d+)\]")

_DOW = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MMSS_RE = re.compile(r"(\d+):(\d{1,2})")
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class PlanError(ValueError):
    """A plan or an edit that can't be applied. The message is user-facing."""


# ── HELPERS ───────────────────────────────────────────────────────────────────

def parse_clock(value, what="time") -> str:
    """A 24-hour "H:MM"/"HH:MM" time, normalised to "HH:MM"."""
    match = _HHMM_RE.match(str(value).strip()) if isinstance(value, str) else None
    if not match:
        raise PlanError(f"Invalid {what} {value!r} — use 24-hour HH:MM, e.g. 06:30.")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def parse_date(value, what="date") -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        raise PlanError(f"Invalid {what} {value!r} — use YYYY-MM-DD.") from None


def iter_workouts(plan: dict):
    """Yield (week, day, workout) for every workout in the plan."""
    for week in plan.get("weeks") or []:
        for day in week.get("days") or []:
            for workout in day.get("workouts") or []:
                yield week, day, workout


def find_workout(plan: dict, workout_id: str):
    """(week, day, workout) for an id, or None."""
    for week, day, workout in iter_workouts(plan):
        if workout.get("id") == workout_id:
            return week, day, workout
    return None


def _require_workout(plan: dict, workout_id) -> tuple:
    hit = find_workout(plan, workout_id) if workout_id else None
    if not hit:
        raise PlanError(f"No workout with id {workout_id!r} in this plan.")
    return hit


def week_for_date(plan: dict, day: date) -> dict | None:
    for week in plan.get("weeks") or []:
        try:
            start = parse_date(week.get("startDate"))
            end = parse_date(week.get("endDate"))
        except PlanError:
            continue
        if start <= day <= end:
            return week
    return None


def week_workouts(week: dict) -> list:
    return [w for d in week.get("days") or [] if isinstance(d, dict)
            for w in d.get("workouts") or [] if isinstance(w, dict)]


def is_skeleton_week(plan: dict, week: dict) -> bool:
    """A week the coach flagged as intentionally unfilled: ``"status":
    "skeleton"`` on the week, or ``"skeleton": true`` on the plan."""
    return week.get("status") == "skeleton" or plan.get("skeleton") is True


def _day_entry(plan: dict, day: date) -> dict:
    """The ``days[]`` entry for a date, created inside its week if missing."""
    week = week_for_date(plan, day)
    if week is None:
        raise PlanError(f"{day.isoformat()} is outside every week of this plan.")
    days = week.setdefault("days", [])
    for entry in days:
        if str(entry.get("date"))[:10] == day.isoformat():
            entry.setdefault("workouts", [])
            return entry
    entry = {"date": day.isoformat(), "dayOfWeek": _DOW[day.weekday()], "workouts": []}
    days.append(entry)
    days.sort(key=lambda d: str(d.get("date")))
    return entry


def _describe(workout: dict) -> str:
    return f"'{workout.get('name') or workout.get('id')}'"


def _short(day) -> str:
    d = parse_date(day) if not isinstance(day, date) else day
    return d.strftime("%a %b ") + str(d.day)


def new_workout_id(plan: dict, day: date, sport: str) -> str:
    """``w{week}-{dow}-{sport}`` like the coach skill's ids, suffixed until unique."""
    week = week_for_date(plan, day) or {}
    base = f"w{week.get('weekNumber', 0)}-{day.strftime('%a').lower()}-{sport or 'workout'}"
    taken = {w.get("id") for _, _, w in iter_workouts(plan)}
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _parse_mmss(value) -> int | None:
    m = _MMSS_RE.search(str(value or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


# ── VALIDATION ────────────────────────────────────────────────────────────────

def validate_plan(plan) -> tuple[list[str], list[str]]:
    """(errors, warnings) for an uploaded plan document.

    Errors make the upload unusable (no id, duplicate workout ids — completion
    ticks would collide); warnings are the same niceties the skill's
    render_plan.py warns about, plus the plan-schema.md field budgets.
    """
    errors, warnings = [], []
    if not isinstance(plan, dict):
        return ["The file must contain a JSON object (the plan)."], warnings

    meta = plan.get("meta")
    if not isinstance(meta, dict):
        errors.append("Missing 'meta' object.")
        meta = {}
    plan_id = meta.get("id")
    if not plan_id:
        errors.append("Missing meta.id — every plan needs an id.")
    elif not isinstance(plan_id, str) or not PLAN_ID_RE.match(plan_id):
        errors.append(f"meta.id {plan_id!r} must be 1–120 letters, digits, '.', '_' or '-'.")
    for key in REQUIRED_META:
        if key != "id" and key not in meta:
            warnings.append(f"Missing meta.{key}.")

    weeks = plan.get("weeks")
    if not isinstance(weeks, list):
        errors.append("Missing 'weeks' list.")
        return errors, warnings
    if not plan.get("phases"):
        warnings.append("No phases — the phase selector and badges will be empty.")

    seen = set()
    for week in weeks:
        if not isinstance(week, dict):
            errors.append("Every entry in 'weeks' must be an object.")
            continue
        label = f"Week {week.get('weekNumber', '?')}"
        if not isinstance(week.get("weekNumber"), int):
            errors.append(f"{label} has no integer weekNumber.")
        try:
            start = parse_date(week.get("startDate"), "startDate")
            end = parse_date(week.get("endDate"), "endDate")
        except PlanError as e:
            errors.append(f"{label}: {e}")
            start = end = None
        for day in week.get("days") or []:
            try:
                day_date = parse_date(day.get("date"))
            except PlanError as e:
                errors.append(f"{label}: {e}")
                continue
            if start and end and not start <= day_date <= end:
                warnings.append(f"{label}: {day_date} is outside the week's dates.")
            for w in day.get("workouts") or []:
                wid = w.get("id")
                if not wid:
                    errors.append(f"{label} has a workout with no id.")
                    continue
                if wid in seen:
                    errors.append(f"Duplicate workout id '{wid}' — completion ticks would collide.")
                seen.add(wid)
                for field, budget in FIELD_BUDGETS.items():
                    text = w.get(field)
                    if isinstance(text, str) and len(text) > budget:
                        warnings.append(f"{wid}: {field} is {len(text)} characters (budget {budget}).")
                if "tags" in w:
                    try:
                        clean_tags(w["tags"])
                    except PlanError as e:
                        errors.append(f"{wid}: {e}")
                if w.get("rouvy") not in (None, {}):
                    try:
                        clean_rouvy(w["rouvy"], w.get("sport"))
                    except PlanError as e:
                        errors.append(f"{wid}: {e}")
                if w.get("purposeMet") is not None and not isinstance(w["purposeMet"], bool):
                    errors.append(f"{wid}: purposeMet must be true, false or omitted.")
                if "coachReview" in w and not isinstance(w["coachReview"], list):
                    errors.append(f"{wid}: coachReview must be a list of {{text, at, by}} entries.")
                if w.get("steps") not in (None, []):
                    from tools import workout_steps
                    try:
                        workout_steps.clean_steps(w.get("sport"), w["steps"])
                    except PlanError as e:
                        warnings.append(f"{wid}: steps ignored — {e}")
                if w.get("startTime") not in (None, ""):
                    try:
                        parse_clock(w["startTime"])
                    except PlanError:
                        warnings.append(f"{wid}: startTime {w['startTime']!r} isn't HH:MM — "
                                        "the calendar feed uses the weekly schedule instead.")
    return errors, warnings


# ── WEEKLY TOTALS ─────────────────────────────────────────────────────────────

def _workout_km(w: dict) -> float:
    if isinstance(w.get("distanceKm"), (int, float)):
        return float(w["distanceKm"])
    rng = w.get("distanceKmRange")
    if isinstance(rng, dict) and isinstance(rng.get("low"), (int, float)) and isinstance(rng.get("high"), (int, float)):
        return (rng["low"] + rng["high"]) / 2
    if isinstance(w.get("distanceMeters"), (int, float)):
        return w["distanceMeters"] / 1000
    return 0.0


def _tidy(value: float, places: int):
    value = round(value, places)
    return int(value) if value == int(value) else value


def week_summary(week: dict) -> dict:
    """``{"totalHours", "bySport": {sport: {sessions, hours[, km]}}}`` from the
    week's workouts — the shape the viewer and the PDF read."""
    by_sport, total_min = {}, 0.0
    for day in week.get("days") or []:
        for w in day.get("workouts") or []:
            sport = w.get("sport") or "other"
            if sport == "rest":
                continue
            minutes = w.get("durationMinutes") if isinstance(w.get("durationMinutes"), (int, float)) else 0
            row = by_sport.setdefault(sport, {"sessions": 0, "minutes": 0.0, "km": 0.0})
            row["sessions"] += 1
            row["minutes"] += minutes
            row["km"] += _workout_km(w)
            total_min += minutes
    out = {}
    for sport, row in by_sport.items():
        entry = {"sessions": row["sessions"], "hours": _tidy(row["minutes"] / 60, 2)}
        if row["km"]:
            entry["km"] = _tidy(row["km"], 1)
        out[sport] = entry
    return {"totalHours": _tidy(total_min / 60, 2), "bySport": out}


def with_full_weeks(plan: dict) -> dict:
    """A read view of the plan in which every week lists all its dates,
    startDate..endDate inclusive, sorted. Stored weeks only carry ``days[]``
    entries for dates that have workouts; the missing ones come back as empty
    days. Returns a copy — the stored document is never changed."""
    weeks = []
    for week in plan.get("weeks") or []:
        try:
            start, end = parse_date(week.get("startDate")), parse_date(week.get("endDate"))
        except PlanError:
            weeks.append(week)
            continue
        have = {str(d.get("date"))[:10] for d in week.get("days") or [] if isinstance(d, dict)}
        extra = []
        day = start
        while day <= end:
            if day.isoformat() not in have:
                extra.append({"date": day.isoformat(), "dayOfWeek": _DOW[day.weekday()], "workouts": []})
            day += timedelta(days=1)
        if not extra:
            weeks.append(week)
            continue
        days = [d for d in week.get("days") or [] if isinstance(d, dict)] + extra
        weeks.append({**week, "days": sorted(days, key=lambda d: str(d.get("date")))})
    return {**plan, "weeks": weeks}


def normalize_plan(plan: dict) -> dict:
    """Recompute every week's summary in place; returns the plan. An empty
    skeleton week has no summary — there is nothing to total yet."""
    for week in plan.get("weeks") or []:
        if is_skeleton_week(plan, week) and not week_workouts(week):
            week.pop("summary", None)
        else:
            week["summary"] = week_summary(week)
    return plan


# ── EDIT OPERATIONS ───────────────────────────────────────────────────────────

_ETA_RE = re.compile(r"^(\d{1,3}):([0-5]\d):([0-5]\d)$")


def _rouvy_url(value, what: str) -> str:
    from urllib.parse import urlparse
    url = str(value or "").strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not (host == "rouvy.com" or host.endswith(".rouvy.com")):
        raise PlanError(f"The {what} link must be a rouvy.com address (https://…).")
    return url


def _rouvy_number(value, key: str, what: str, places: int):
    if isinstance(value, str) and value.strip():
        try:
            value = float(value)
        except ValueError:
            raise PlanError(f"The {what}'s {key} must be a number.") from None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise PlanError(f"The {what}'s {key} must be a non-negative number.")
    return _tidy(value, places)


def _rouvy_item(value, what: str, route: bool) -> dict:
    if not isinstance(value, dict):
        raise PlanError(f"The Rouvy {what} must be an object with a name and a link, "
                        '{"name": "…", "url": "https://rouvy.com/…"}.')
    allowed = {"name", "url"} | ({"distanceKm", "elevationM", "eta"} if route else set())
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise PlanError(f"The Rouvy {what} doesn't take {', '.join(unknown)} (it takes {', '.join(sorted(allowed))}).")
    name = " ".join(str(value.get("name") or "").split())
    if not name:
        raise PlanError(f"The Rouvy {what} needs a name.")
    if len(name) > MAX_ROUVY_NAME_LENGTH:
        raise PlanError(f"The Rouvy {what}'s name is {len(name)} characters (max {MAX_ROUVY_NAME_LENGTH}).")
    out = {"name": name, "url": _rouvy_url(value.get("url"), what)}
    if route:
        for key, places in (("distanceKm", 1), ("elevationM", 0)):
            if value.get(key) not in (None, ""):
                out[key] = _rouvy_number(value[key], key, what, places)
        if value.get("eta") not in (None, ""):
            m = _ETA_RE.match(str(value["eta"]).strip())
            if not m:
                raise PlanError(f"The {what}'s eta must be hh:mm:ss, for example 05:20:53.")
            out["eta"] = f"{int(m.group(1)):02d}:{m.group(2)}:{m.group(3)}"
    return out


def clean_rouvy(value, sport) -> dict | None:
    """A bike workout's Rouvy links as ``{"workout": {name, url}, "routes":
    [{name, url, distanceKm?, elevationM?, eta?}]}``, validated and tidied.
    One workout at most; routes: one when a workout is linked, otherwise up to
    two. Only bike workouts take them. None/{} (or nothing linked) → None (the
    field is removed)."""
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise PlanError('rouvy must be an object like {"workout": {"name": "…", "url": "…"}, "routes": [{…}]}.')
    unknown = sorted(set(value) - {"workout", "routes"})
    if unknown:
        raise PlanError(f"rouvy doesn't take {', '.join(unknown)} (it takes workout and routes).")
    workout = value.get("workout")
    routes = value.get("routes")
    if workout in (None, {}, ""):
        workout = None
    if routes is None:
        routes = []
    if not isinstance(routes, list):
        raise PlanError("rouvy.routes must be a list of routes.")
    if not workout and not routes:
        return None
    if sport not in ROUVY_SPORTS:
        raise PlanError(f"Rouvy links only go on bike workouts (this one is {sport or 'not set'}).")
    limit = 1 if workout else MAX_ROUVY_ROUTES
    if len(routes) > limit:
        raise PlanError("A workout with a linked Rouvy workout takes one route — remove the workout link or a route."
                        if workout else f"A session takes at most {MAX_ROUVY_ROUTES} Rouvy routes.")
    out = {}
    if workout:
        out["workout"] = _rouvy_item(workout, "workout", route=False)
    if routes:
        out["routes"] = [_rouvy_item(r_, "route", route=True) for r_ in routes]
    return out


def clean_tags(value, what="tags") -> list[str] | None:
    """A workout's tags as a tidy list: trimmed, whitespace collapsed, no
    case-insensitive duplicates (the first spelling wins). None/[] → None
    (the field is removed)."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise PlanError(f"{what} must be a list of short text labels, e.g. [\"25m\", \"AE2\"].")
    out, seen = [], set()
    for item in value:
        if not isinstance(item, str):
            raise PlanError(f"Every entry in {what} must be text.")
        tag = " ".join(item.split())
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise PlanError(f"Tag {tag[:20]!r}… is {len(tag)} characters (max {MAX_TAG_LENGTH}).")
        if tag.casefold() in seen:
            continue
        seen.add(tag.casefold())
        out.append(tag)
    if len(out) > MAX_TAGS:
        raise PlanError(f"A workout takes at most {MAX_TAGS} tags (got {len(out)}).")
    return out or None


def clean_sport_targets(value, what="sportTargets") -> dict:
    """``value`` as {sport: {sessions?, hours?, km?}}, or PlanError."""
    if not isinstance(value, dict):
        raise PlanError(f"{what} must be an object of sport -> {{sessions, hours, km}}.")
    out = {}
    for sport, t in value.items():
        if sport not in SPORTS:
            raise PlanError(f"{what}: {sport!r} isn't a sport — use one of {', '.join(SPORTS)}.")
        if not isinstance(t, dict) or not t:
            raise PlanError(f"{what}.{sport} must be an object with sessions, hours and/or km.")
        for k, n in t.items():
            if k not in SPORT_TARGET_KEYS:
                raise PlanError(f"{what}.{sport}: {k!r} isn't a target — use {', '.join(SPORT_TARGET_KEYS)}.")
            if isinstance(n, bool) or not isinstance(n, (int, float)) or n < 0:
                raise PlanError(f"{what}.{sport}.{k} must be a non-negative number.")
        out[sport] = dict(t)
    return out


def clean_key_sessions(value, what="keySessions") -> list[str]:
    """A week's key sessions: workout ids or short free text, in order."""
    if not isinstance(value, list):
        raise PlanError(f"{what} must be a list of workout ids or short text lines.")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PlanError(f"Every entry in {what} must be non-empty text (a workout id or a short line).")
        text = " ".join(item.split())
        if len(text) > MAX_KEY_SESSION_LENGTH:
            raise PlanError(f"A key session is {len(text)} characters (max {MAX_KEY_SESSION_LENGTH}).")
        out.append(text)
    if len(out) > MAX_KEY_SESSIONS:
        raise PlanError(f"A week takes at most {MAX_KEY_SESSIONS} key sessions (got {len(out)}).")
    return out


def _review_entry(text, by="coach", at=None) -> dict:
    text = str(text or "").strip()
    if not text:
        raise PlanError("A coach review needs text.")
    if len(text) > MAX_REVIEW_LENGTH:
        raise PlanError(f"A coach review is {len(text)} characters (max {MAX_REVIEW_LENGTH}) — "
                        "keep it to a few sentences.")
    return {"text": text, "by": by, "at": at or datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _clean_workout_fields(fields: dict, *, adding: bool, sport: str | None = None) -> dict:
    """``sport`` is the workout's current sport (an edit), for its steps."""
    if not isinstance(fields, dict):
        raise PlanError("Workout fields must be an object.")
    fields = dict(fields)
    fields.pop("id", None)
    fields.pop("completed", None)  # completion is tracked separately
    if "coachReview" in fields:
        raise PlanError("coachReview can't be set directly — use add_coach_review / remove_coach_review.")
    if "tags" in fields:
        fields["tags"] = clean_tags(fields["tags"])
    if fields.get("purposeMet") is not None and not isinstance(fields["purposeMet"], bool):
        raise PlanError("purposeMet must be true (met), false (not met) or null (not reviewed yet).")
    if "sport" in fields or adding:
        sport = fields.get("sport")
        if sport not in SPORTS:
            raise PlanError(f"sport must be one of {', '.join(SPORTS)}.")
    if adding and not str(fields.get("name") or "").strip():
        raise PlanError("A new workout needs a name.")
    for key in ("durationMinutes", "distanceMeters", "distanceKm"):
        if fields.get(key) is not None:
            value = fields[key]
            if isinstance(value, str) and value.strip():
                try:
                    value = float(value)
                except ValueError:
                    raise PlanError(f"{key} must be a number.") from None
            if value == "":
                value = None
            if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0):
                raise PlanError(f"{key} must be a non-negative number.")
            fields[key] = _tidy(value, 2) if value is not None else None
    for key in ("name", "type", "description", "keyTargets", "humanReadable", "primaryZone", "purpose", "cues", "shoe"):
        if key in fields and fields[key] is not None and not isinstance(fields[key], str):
            raise PlanError(f"{key} must be text.")
    if "rouvy" in fields:
        fields["rouvy"] = clean_rouvy(fields["rouvy"], fields.get("sport") or sport)
    check_ftp_tokens(fields.get("humanReadable"), "humanReadable")
    if "steps" in fields:
        # Structured steps (tools/workout_steps.py); null/[] removes them.
        from tools import workout_steps
        fields["steps"] = workout_steps.clean_steps(fields.get("sport") or sport, fields["steps"])
    # The calendar feed's start time for this one workout; blank falls back
    # to the weekly schedule in Settings.
    if fields.get("startTime") not in (None, ""):
        fields["startTime"] = parse_clock(fields["startTime"], "startTime")
    return fields


def _budget_warnings(workout: dict) -> list[dict]:
    """Soft-limit warnings for the coach-notes fields of one workout."""
    out = []
    for field, budget in FIELD_BUDGETS.items():
        text = workout.get(field)
        if isinstance(text, str) and len(text) > budget:
            out.append({"path": f"{workout.get('id')}.{field}",
                        "message": f"{len(text)} characters (budget {budget}) — saved, but trim it if it can be shorter."})
    return out


def _apply_fields(workout: dict, fields: dict) -> None:
    for key, value in fields.items():
        if value is None or value == "":
            workout.pop(key, None)
        else:
            workout[key] = value


def _op_add_workout(plan, op):
    day = parse_date(op.get("date"))
    fields = _clean_workout_fields(op.get("workout") or {}, adding=True)
    entry = _day_entry(plan, day)
    workout = {"id": new_workout_id(plan, day, fields["sport"])}
    _apply_fields(workout, fields)
    workout["completed"] = False
    entry["workouts"].append(workout)
    return f"Added {_describe(workout)} on {_short(day)}", workout["id"], _budget_warnings(workout)


def _op_update_workout(plan, op):
    _, _, workout = _require_workout(plan, op.get("workout_id"))
    fields = _clean_workout_fields(op.get("fields") or {}, adding=False, sport=workout.get("sport"))
    if "sport" in fields and "steps" not in fields and workout.get("steps"):
        from tools import workout_steps
        try:
            workout_steps.clean_steps(fields["sport"], workout["steps"])
        except PlanError as e:
            raise PlanError(f"Its steps don't fit a {fields['sport']} workout ({e}) — "
                            "send new steps (or null to remove them) with the sport change.") from None
    if ("sport" in fields and fields["sport"] not in ROUVY_SPORTS and workout.get("rouvy")
            and "rouvy" not in fields):
        raise PlanError(f"It has Rouvy links, which only go on bike workouts — send rouvy: null with the "
                        f"change to {fields['sport']} to remove them.")
    new_date = fields.pop("date", None)
    _apply_fields(workout, fields)
    if not str(workout.get("name") or "").strip():
        raise PlanError("A workout needs a name.")
    message = f"Edited {_describe(workout)}"
    if new_date:
        moved = _op_move_workout(plan, {"workout_id": workout["id"], "date": new_date})
        if moved:
            message += " and " + moved[0][0].lower() + moved[0][1:]
    return message, workout["id"], _budget_warnings(workout)


def _op_add_coach_review(plan, op):
    """Append a dated coach comment to a workout (shown under "Coach review").
    ``purpose_met`` true/false records whether the workout's purpose was met."""
    _, _, workout = _require_workout(plan, op.get("workout_id"))
    entry = _review_entry(op.get("text"))
    reviews = workout.setdefault("coachReview", [])
    if len(reviews) >= MAX_REVIEWS:
        raise PlanError(f"{workout['id']} already has {MAX_REVIEWS} reviews — remove an old one first.")
    reviews.append(entry)
    message = f"Added a coach review to {_describe(workout)}"
    met = op.get("purpose_met")
    if met is not None:
        if not isinstance(met, bool):
            raise PlanError("purpose_met must be true or false.")
        if not str(workout.get("purpose") or "").strip():
            raise PlanError(f"{workout['id']} has no purpose yet — set one (update_workout, field "
                            "'purpose') before marking it met or not met.")
        workout["purposeMet"] = met
        message += " (purpose met)" if met else " (purpose not met)"
    return message, workout["id"]


def _op_remove_coach_review(plan, op):
    _, _, workout = _require_workout(plan, op.get("workout_id"))
    reviews = workout.get("coachReview") or []
    index = op.get("index", -1)
    if not isinstance(index, int) or isinstance(index, bool) or not -len(reviews) <= index < len(reviews):
        raise PlanError(f"index must point at one of the {len(reviews)} review(s) "
                        "(0 is the oldest, -1 the latest).")
    reviews.pop(index)
    if not reviews:
        workout.pop("coachReview", None)
    return f"Removed a coach review from {_describe(workout)}", workout["id"]


def _op_move_workout(plan, op):
    week, day, workout = _require_workout(plan, op.get("workout_id"))
    target = parse_date(op.get("date"))
    if str(day.get("date"))[:10] == target.isoformat():
        return None
    entry = _day_entry(plan, target)
    day["workouts"].remove(workout)
    entry["workouts"].append(workout)
    return f"Moved {_describe(workout)} {_short(day.get('date'))} → {_short(target)}", workout["id"]


def _op_remove_workout(plan, op):
    _, day, workout = _require_workout(plan, op.get("workout_id"))
    day["workouts"].remove(workout)
    return f"Removed {_describe(workout)} from {_short(day.get('date'))}", workout["id"]


def _op_update_week(plan, op):
    number = op.get("week_number")
    week = next((w for w in plan.get("weeks") or [] if w.get("weekNumber") == number), None)
    if week is None:
        raise PlanError(f"No week {number!r} in this plan.")
    fields = op.get("fields") or {}
    if not isinstance(fields, dict) or not fields:
        raise PlanError("update_week needs fields to change.")
    for key, value in fields.items():
        if key in WEEK_LOCKED:
            raise PlanError(f"Week field {key!r} can't be edited (locked: {', '.join(WEEK_LOCKED)}).")
        if value is None:
            week.pop(key, None)
            continue
        kind = WEEK_FIELDS.get(key)
        if kind and (not isinstance(value, kind) or (kind != bool and isinstance(value, bool))):
            raise PlanError(f"Week field {key!r} has the wrong type.")
        if key == "keySessions":
            value = clean_key_sessions(value) or None
        elif key == "sportTargets":
            value = clean_sport_targets(value) or None
        elif key == "theme":
            value = " ".join(value.split())
            if len(value) > MAX_THEME_LENGTH:
                raise PlanError(f"theme is {len(value)} characters (max {MAX_THEME_LENGTH}).")
        if value in (None, ""):
            week.pop(key, None)
        else:
            week[key] = value
    return f"Updated week {number} ({', '.join(fields)})", None


def _op_replace_week(plan, op):
    """Swap in a whole week — the way a skeleton week is filled. The week keeps
    its slot: dates default to (and must equal) the ones it has, ids are
    generated for workouts without one, and the phase comes from the phases
    block. The week is validated alone, against the plan around it."""
    from tools import plan_validation
    number = op.get("week_number")
    weeks = plan.get("weeks") or []
    index = next((i for i, w in enumerate(weeks) if w.get("weekNumber") == number), None)
    if index is None:
        raise PlanError(f"No week {number!r} in this plan.")
    week = copy.deepcopy(op.get("week"))
    if not isinstance(week, dict):
        raise PlanError("replace_week needs a 'week' object.")
    old = weeks[index]
    if week.setdefault("weekNumber", number) != number:
        raise PlanError(f"week.weekNumber {week['weekNumber']!r} isn't {number} — weeks can't be renumbered.")
    for key in ("startDate", "endDate"):
        if week.setdefault(key, old.get(key)) != old.get(key):
            raise PlanError(f"week.{key} {week[key]!r} isn't week {number}'s {old.get(key)} — "
                            "weeks can't be moved this way.")
    phase = plan_validation.phase_map(plan).get(number)
    if phase and week.get("phase") is None:
        week["phase"] = phase
    if week.get("days") is not None and not isinstance(week["days"], list):
        raise PlanError("week.days must be a list.")
    week["days"] = [d for d in week.get("days") or []]
    others = {w.get("id") for i, wk in enumerate(weeks) if i != index for w in week_workouts(wk)}
    taken = set(others) | {w["id"] for w in week_workouts(week) if isinstance(w.get("id"), str)}
    for day in week["days"]:
        if not isinstance(day, dict):
            continue
        when = day.get("date")
        for w in day.get("workouts") or []:
            if not isinstance(w, dict):
                continue
            w.setdefault("completed", False)
            if not w.get("id") and isinstance(when, str) and isinstance(w.get("sport"), str):
                try:
                    base = f"w{number}-{date.fromisoformat(when).strftime('%a').lower()}-{w['sport']}"
                except ValueError:
                    continue
                candidate, n = base, 2
                while candidate in taken:
                    candidate, n = f"{base}-{n}", n + 1
                w["id"] = candidate
                taken.add(candidate)
    week["days"].sort(key=lambda d: str(d.get("date")) if isinstance(d, dict) else "")
    if week.get("status") == "skeleton" and week_workouts(week):
        week["status"] = "planned"

    errors, warnings = plan_validation.validate_week(plan, week, index)
    if errors:
        raise PlanError("; ".join(f"{e['path']}: {e['message']}" for e in errors))
    week.pop("summary", None)   # recomputed from the workouts
    weeks[index] = week
    ids = [w["id"] for w in week_workouts(week)]
    message = f"Replaced week {number} ({len(ids)} workouts)"
    if plan.get("skeleton") is True and all(week_workouts(w) for w in weeks):
        plan["skeleton"] = False
        message += "; every week is filled, so the plan is no longer a skeleton"
    return message, ids, warnings


def parse_path(path) -> list:
    """``"raceStrategy.pacing.bike.bySection[0].power"`` (or ``...bySection.0...``)
    as a list of keys and list indexes."""
    if not isinstance(path, str) or not path.strip():
        raise PlanError("path must be a dotted path like 'raceStrategy.pacing.bike.targetPower'.")
    parts = []
    for m in _PATH_PART_RE.finditer(path.strip()):
        token = m.group(1) if m.group(1) is not None else m.group(0)
        parts.append(int(token) if re.fullmatch(r"-?\d+", token) else token)
    if not parts:
        raise PlanError(f"Invalid path {path!r}.")
    return parts


def _check_path(parts: list) -> None:
    keys = tuple(parts)
    for locked, why in LOCKED_PATHS.items():
        n = min(len(keys), len(locked))
        if keys[:n] == locked[:n]:
            raise PlanError(f"{'.'.join(map(str, locked))} can't be changed this way — {why}.")


def _walk(plan: dict, parts: list, create: bool):
    """The container holding the last part of the path. Missing objects are
    created along the way when ``create``; list indexes must exist."""
    node = plan
    for i, part in enumerate(parts[:-1]):
        where = ".".join(map(str, parts[:i + 1]))
        if isinstance(node, list):
            if not isinstance(part, int) or not -len(node) <= part < len(node):
                raise PlanError(f"{where}: no such list item.")
            node = node[part]
        elif isinstance(node, dict):
            key = str(part)
            if key not in node or node[key] is None:
                if not create or isinstance(parts[i + 1], int):
                    raise PlanError(f"{where} doesn't exist.")
                node[key] = {}
            node = node[key]
        else:
            raise PlanError(f"{where} isn't an object or a list.")
    if not isinstance(node, (dict, list)):
        raise PlanError(f"{'.'.join(map(str, parts[:-1]))} isn't an object or a list.")
    return node


def _check_value(parts: list, value) -> None:
    """Light checks on what the renderers parse: dates and the phases list."""
    last = parts[-1]
    if isinstance(last, str) and last.endswith("Date") and isinstance(value, str):
        parse_date(value, last)
    if parts[0] == "phases":
        items = value if len(parts) == 1 else [value] if len(parts) == 2 else []
        if not isinstance(items, list) or not all(isinstance(p, dict) for p in items):
            raise PlanError("phases must be a list of objects.")


def _op_set_field(plan, op):
    if "value" not in op:
        raise PlanError("set_field needs a value (null removes the field).")
    parts = parse_path(op.get("path"))
    _check_path(parts)
    value = op["value"]
    path = ".".join(map(str, parts))
    if value is None:
        try:
            container = _walk(plan, parts, create=False)
        except PlanError:
            return None   # already absent
        last = parts[-1]
        if isinstance(container, list):
            if not isinstance(last, int) or not -len(container) <= last < len(container):
                return None
            container.pop(last)
        elif str(last) in container:
            del container[str(last)]
        else:
            return None
        return f"Removed {path}", None
    _check_value(parts, value)
    container = _walk(plan, parts, create=True)
    last = parts[-1]
    if isinstance(container, list):
        if not isinstance(last, int) or not -len(container) <= last < len(container):
            raise PlanError(f"{path}: no such list item (use append_to_list to add one).")
        container[last] = value
    else:
        container[str(last)] = value
    return f"Set {path}", None


def _op_append_to_list(plan, op):
    if op.get("value") is None:
        raise PlanError("append_to_list needs a value.")
    parts = parse_path(op.get("path"))
    _check_path(parts)
    path = ".".join(map(str, parts))
    value = op["value"]
    _check_value(parts + [0], value)
    parent = _walk(plan, parts, create=True)
    last = parts[-1]
    if isinstance(parent, list):
        if not isinstance(last, int) or not -len(parent) <= last < len(parent):
            raise PlanError(f"{path}: no such list item.")
        container = parent[last]
    else:
        container = parent.setdefault(str(last), [])
        if container is None:
            container = parent[str(last)] = []
    if not isinstance(container, list):
        raise PlanError(f"{path} isn't a list.")
    index = op.get("index")
    if index is None:
        container.append(value)
    elif isinstance(index, int) and not isinstance(index, bool):
        container.insert(index, value)
    else:
        raise PlanError("index must be a whole number.")
    return f"Added to {path}", None


def _op_set_zones(plan, op):
    overrides = dict(plan.get("overrides") or {})
    changed = []
    for key in THRESHOLD_KEYS:
        if key not in op:
            continue
        value = op[key]
        if key in ("thresholdPace", "cssLabel"):
            if value in (None, ""):
                overrides.pop(key, None)
                if key == "cssLabel":
                    overrides.pop("cssSeconds", None)
            else:
                if _parse_mmss(value) is None:
                    raise PlanError(f"{key} must look like m:ss (e.g. 4:17).")
                value = str(value).strip()
                if key == "cssLabel":
                    if "/" not in value:
                        value += "/100m"
                    overrides["cssSeconds"] = _parse_mmss(value)
                overrides[key] = value
        else:
            if value in (None, ""):
                overrides.pop(key, None)
            else:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise PlanError(f"{key} must be a whole number.") from None
                if value <= 0:
                    raise PlanError(f"{key} must be positive.")
                overrides[key] = value
        changed.append(key)
    if not changed:
        raise PlanError(f"set_zones needs at least one of {', '.join(THRESHOLD_KEYS)}.")
    plan["overrides"] = overrides
    return "Updated zones (" + ", ".join(f"{k} {overrides.get(k, 'reset')}" for k in changed) + ")", None


def _op_set_zone_validation(plan, op):
    sport = op.get("sport")
    if sport not in ZONE_SPORTS:
        raise PlanError(f"sport must be one of {', '.join(ZONE_SPORTS)}.")
    validated = bool(op.get("validated", True))
    zv = dict(plan.get("zonesValidated") or {})
    zv[sport] = {"validated": validated, "at": op.get("at") or local_today().isoformat()}
    plan["zonesValidated"] = zv
    return f"Marked {sport} zones {'validated' if validated else 'for retest'}", None


def _op_set_unit(plan, op):
    unit = op.get("unit")
    if unit not in UNITS:
        raise PlanError(f"unit must be one of {', '.join(UNITS)}.")
    plan["unit"] = unit
    return f"Units set to {unit}", None


OPERATIONS = {
    "add_workout": _op_add_workout,
    "update_workout": _op_update_workout,
    "move_workout": _op_move_workout,
    "remove_workout": _op_remove_workout,
    "add_coach_review": _op_add_coach_review,
    "remove_coach_review": _op_remove_coach_review,
    "update_week": _op_update_week,
    "replace_week": _op_replace_week,
    "set_zones": _op_set_zones,
    "set_zone_validation": _op_set_zone_validation,
    "set_unit": _op_set_unit,
    "set_field": _op_set_field,
    "append_to_list": _op_append_to_list,
}


def apply_operations(plan: dict, operations: list,
                     warnings: list | None = None) -> tuple[dict, list[str], list[str]]:
    """Apply edits to a copy of ``plan``, all-or-nothing.

    Returns (new_plan, change_messages, touched_workout_ids). Raises PlanError
    naming the failing operation; the input plan is never modified. Non-fatal
    findings ({"path", "message"}) are appended to ``warnings`` when given.
    """
    if not isinstance(operations, list) or not operations:
        raise PlanError("operations must be a non-empty list.")
    plan = copy.deepcopy(plan)
    messages, touched = [], []
    for i, op in enumerate(operations, 1):
        if not isinstance(op, dict):
            raise PlanError(f"Operation {i} must be an object.")
        handler = OPERATIONS.get(op.get("op"))
        if handler is None:
            raise PlanError(f"Operation {i}: unknown op {op.get('op')!r} (allowed: {', '.join(OPERATIONS)}).")
        try:
            result = handler(plan, op)
        except PlanError as e:
            raise PlanError(f"Operation {i} ({op.get('op')}): {e}") from None
        if result:
            messages.append(result[0])
            if isinstance(result[1], list):
                touched.extend(result[1])
            elif result[1]:
                touched.append(result[1])
            if warnings is not None and len(result) > 2:
                warnings.extend(result[2])
    normalize_plan(plan)
    meta = plan.setdefault("meta", {})
    meta["updatedAt"] = local_today().isoformat() + "T00:00:00Z"
    return plan, messages, touched


# ── READ HELPERS ──────────────────────────────────────────────────────────────

def effective_thresholds(plan: dict) -> dict:
    """The thresholds the viewer and PDF currently use: overrides over plan zones."""
    z = plan.get("zones") or {}
    ov = plan.get("overrides") or {}
    bike, run, swim = z.get("bike") or {}, z.get("run") or {}, z.get("swim") or {}
    out = {
        "ftp": ov.get("ftp", (bike.get("power") or {}).get("ftp")),
        "bikeLthr": ov.get("bikeLthr", (bike.get("hr") or {}).get("lthr")),
        "runLthr": ov.get("runLthr", (run.get("hr") or {}).get("lthr")),
        "thresholdPace": ov.get("thresholdPace") or (run.get("pace") or {}).get("thresholdPace"),
        "css": ov.get("cssLabel") or swim.get("css"),
        "zonesValidated": plan.get("zonesValidated") or {},
    }
    return {k: v for k, v in out.items() if v not in (None, "", {})}


# ── ZONES ─────────────────────────────────────────────────────────────────────
# The viewer's zone tables (tools/assets/plan-viewer.html — Friel 7-zone
# system, reference/zones.md), so the dashboard's Fitness page and the plan's
# own workout targets always agree: (zone, name, low %, high %).
HR_PCT_TABLE = (
    ("1", "Recovery", 0, 81), ("2", "Aerobic", 81, 89), ("3", "Tempo", 90, 93),
    ("4", "Sub-threshold", 94, 99), ("5a", "Threshold", 100, 102),
    ("5b", "VO2max", 103, 106), ("5c", "Anaerobic", 106, 120),
)
BIKE_POWER_PCT_TABLE = (
    ("1", "Recovery", 0, 55), ("2", "Aerobic", 56, 75), ("3", "Tempo", 76, 90),
    ("4", "Sub-threshold", 91, 99), ("5a", "Threshold", 100, 105),
    ("5b", "VO2max", 106, 120), ("5c", "Anaerobic", 120, 150),
)
# Seconds per km from threshold pace (positive = slower).
RUN_PACE_OFFSET_TABLE = (
    ("1", "Recovery", 70, 150), ("2", "Aerobic", 50, 70), ("3", "Tempo", 15, 25),
    ("4", "Sub-threshold", 5, 15), ("5a", "Threshold", -2, 2),
    ("5b", "VO2max", -20, -15), ("5c", "Anaerobic", -35, -25),
)
# Seconds per 100m from CSS.
SWIM_PACE_OFFSET_TABLE = (
    ("1", "Recovery", 15, 20), ("2", "Aerobic", 8, 12), ("3", "Tempo", 3, 6),
    ("4", "Threshold", 0, 0), ("5", "VO2max", -5, -3),
)

# Token-only bands that aren't rows of the zone tables above. The viewer
# (tools/assets/plan-viewer.html) carries the same two constants.
# {{bike-watts:ss}} — sweet spot, as a % of FTP.
BIKE_SWEET_SPOT_PCT = (88, 94)
# {{run-pace:strides}} — stride pace as a fixed offset in seconds/km from the
# threshold pace (negative = faster), so the range follows the threshold pace.
STRIDE_PACE_OFFSET = (-25, -10)


def _pct(base: int, p: int) -> int:
    return int(base * p / 100 + 0.5)   # half up, like the viewer's Math.round


def fmt_mmss(seconds: float) -> str:
    s = int(seconds + 0.5)
    return f"{s // 60}:{s % 60:02d}"


def single_pace_seconds(value) -> int | None:
    """A pace written as one value ("4:10/km") or a tested range
    ("4:06-4:20/km"), as seconds — a range averages, like the viewer."""
    secs = [int(m) * 60 + int(s) for m, s in _MMSS_RE.findall(str(value or ""))]
    return round(sum(secs) / len(secs)) if secs else None


def _range(lo, hi, fmt=str) -> str:
    lo, hi = sorted((lo, hi))
    a, b = fmt(lo), fmt(hi)
    return a if a == b else f"{a}–{b}"


def _contiguous_bounds(base: int, table) -> list[tuple[int, int | None]]:
    """(low, high) integer bounds per zone: each high is the rounded % high,
    each low is the previous zone's high + 1 (the first keeps its own low), so
    no integer watt/bpm falls in a gap or in two zones. The top zone's high is
    None (open-ended)."""
    out = []
    for i, (_, _, lo, hi) in enumerate(table):
        low = _pct(base, lo) if i == 0 else out[-1][1] + 1
        out.append((low, _pct(base, hi) if i < len(table) - 1 else None))
    return out


def _bounds_label(bounds, i: int) -> str:
    low, high = bounds[i]
    return f"{low}+" if high is None else _range(low, high)


def _pace_low(table, i: int) -> int:
    """Zone i's slower offset; when it equals the faster neighbour's slow-edge
    (a shared second) it moves one second slower so no second is in two zones.
    Other gaps between bands are by design and stay."""
    lo = table[i][2]
    return lo + 1 if any(j != i and table[j][3] == lo and table[j][2] < lo for j in range(len(table))) else lo


def zone_rows(plan: dict, sport: str) -> list[dict]:
    """One sport's zones computed from the current thresholds (overrides over
    the plan's own values), the way the viewer computes them.

    bike: {zone, name, watts, hr}; run: {zone, name, hr, pace}; swim:
    {zone, name, pace}. A value is None when its threshold isn't set; the top
    zone has no ceiling ("302+").
    """
    t = effective_thresholds(plan)
    rows = []
    if sport == "bike":
        ftp, lthr = t.get("ftp"), t.get("bikeLthr")
        watts = _contiguous_bounds(ftp, BIKE_POWER_PCT_TABLE) if ftp else None
        hrs = _contiguous_bounds(lthr, HR_PCT_TABLE) if lthr else None
        for i, (zone, name, _, _) in enumerate(BIKE_POWER_PCT_TABLE):
            rows.append({"zone": zone, "name": name,
                         "watts": _bounds_label(watts, i) if watts else None,
                         "hr": _bounds_label(hrs, i) if hrs else None})
    elif sport == "run":
        lthr = t.get("runLthr")
        pace = single_pace_seconds(t.get("thresholdPace"))
        hrs = _contiguous_bounds(lthr, HR_PCT_TABLE) if lthr else None
        for i, (zone, name, _, _) in enumerate(HR_PCT_TABLE):
            plo, phi = _pace_low(RUN_PACE_OFFSET_TABLE, i), RUN_PACE_OFFSET_TABLE[i][3]
            rows.append({"zone": zone, "name": name,
                         "hr": _bounds_label(hrs, i) if hrs else None,
                         "pace": _range(pace + plo, pace + phi, fmt_mmss) if pace is not None else None})
    elif sport == "swim":
        css = single_pace_seconds(t.get("css"))
        for i, (zone, name, _, hi) in enumerate(SWIM_PACE_OFFSET_TABLE):
            lo = _pace_low(SWIM_PACE_OFFSET_TABLE, i)
            rows.append({"zone": zone, "name": name,
                         "pace": _range(css + lo, css + hi, fmt_mmss) if css is not None else None})
    return rows


_TOKEN_RE = re.compile(r"\{\{\s*(run-pace|run-hr|bike-watts|bike-hr|swim-pace)\s*:\s*([1-5][abc]?|ss|strides)\s*\}\}",
                       re.IGNORECASE)


# {{bike-ftp:75-77}} / {{bike-ftp:75}} — a % of FTP, written as watts from the
# plan's current FTP; ":w" keeps only the watts, ":pct" only the percent. The
# viewer (tools/assets/plan-viewer.html) carries the same grammar and bounds.
FTP_PCT_BOUNDS = (30, 200)
FTP_TOKEN_SYNTAX = "{{bike-ftp:75-77}}, {{bike-ftp:75}}, with an optional :w or :pct suffix"
_FTP_TOKEN_RE = re.compile(r"\{\{\s*bike-ftp\s*:\s*(\d+)(?:\s*-\s*(\d+))?(?:\s*:\s*(w|pct))?\s*\}\}", re.IGNORECASE)
# Anything that starts like the token, valid or not — for validation.
_FTP_TOKEN_ANY_RE = re.compile(r"\{\{\s*bike-ftp\b[^{}]*(?:\}\})?", re.IGNORECASE)


def _parse_ftp_token(m) -> tuple[int, int, str | None]:
    """(low %, high %, mode) of a matched bike-ftp token; ValueError says why not."""
    lo = int(m.group(1))
    hi = int(m.group(2)) if m.group(2) is not None else lo
    low, high = FTP_PCT_BOUNDS
    if not (low <= lo <= high and low <= hi <= high):
        raise ValueError(f"percent of FTP must be a whole number from {low} to {high}")
    if lo > hi:
        raise ValueError("the range runs backwards — write the lower percent first")
    return lo, hi, (m.group(3) or "").lower() or None


def format_ftp_token(lo: int, hi: int, mode: str | None, ftp) -> str:
    """"75–77% FTP (186–191 W)"; ``mode`` "w" is the watts only, "pct" the
    percent only. Without an FTP there are no watts, so it falls back to the
    percent form."""
    pct = _range(lo, hi) + "% FTP"
    try:
        watts = _range(_pct(ftp, lo), _pct(ftp, hi)) + " W" if ftp and mode != "pct" else None
    except (TypeError, ValueError):   # an FTP stored in an odd shape
        watts = None
    if watts is None:
        return pct
    return watts if mode == "w" else f"{pct} ({watts})"


def check_ftp_tokens(text, field: str) -> None:
    """Raise PlanError for a {{bike-ftp…}} token that wouldn't render — saved
    plan text would otherwise show it literally and nobody would notice."""
    for m in _FTP_TOKEN_ANY_RE.finditer(str(text or "")):
        good = _FTP_TOKEN_RE.fullmatch(m.group(0))
        try:
            if good is None:
                raise ValueError(f"expected {FTP_TOKEN_SYNTAX}")
            _parse_ftp_token(good)
        except ValueError as e:
            raise PlanError(f"{field}: {m.group(0).strip()} — {e}.") from None


def resolve_tokens(plan: dict, text) -> str:
    """A workout's humanReadable with its zone tokens ("{{run-pace:5a}}",
    "{{bike-watts:2}}", plus "{{bike-watts:ss}}" and "{{run-pace:strides}}",
    and "{{bike-ftp:75-77}}") written out from the current thresholds — the
    viewer's resolveTokens, so a workout reads the same on Today as in the
    plan."""
    t = effective_thresholds(plan)
    pace = single_pace_seconds(t.get("thresholdPace"))
    css = single_pace_seconds(t.get("css"))

    def span(lo, hi, fmt, suffix):
        a, b = (fmt(v) for v in sorted((lo, hi)))
        return (a if a == b else f"{a}-{b}") + suffix

    def row(table, code):
        return next((r for r in table if r[0] == code), None)

    def sub(m):
        kind, code = m.group(1).lower(), m.group(2).lower()
        if kind == "run-pace" and code == "strides":
            lo, hi = STRIDE_PACE_OFFSET
            return span(pace + lo, pace + hi, fmt_mmss, "/km") if pace is not None else "Stride pace"
        if kind == "bike-watts" and code == "ss":
            ftp = t.get("ftp")
            lo, hi = BIKE_SWEET_SPOT_PCT
            return span(_pct(ftp, lo), _pct(ftp, hi), str, "W") if ftp else "Sweet spot"
        if kind == "run-pace":
            z = row(RUN_PACE_OFFSET_TABLE, code)
            return span(pace + z[2], pace + z[3], fmt_mmss, "/km") if z and pace is not None else f"Zone {code} pace"
        if kind in ("run-hr", "bike-hr"):
            z = row(HR_PCT_TABLE, code)
            lthr = t.get("runLthr" if kind == "run-hr" else "bikeLthr")
            return span(_pct(lthr, z[2]), _pct(lthr, z[3]), str, "bpm") if z and lthr else f"Zone {code} HR"
        if kind == "bike-watts":
            z = row(BIKE_POWER_PCT_TABLE, code)
            ftp = t.get("ftp")
            return span(_pct(ftp, z[2]), _pct(ftp, z[3]), str, "W") if z and ftp else f"Zone {code}"
        z = row(SWIM_PACE_OFFSET_TABLE, code)
        return span(css + z[2], css + z[3], fmt_mmss, "/100m") if z and css is not None else f"Zone {code} pace"

    def safe_sub(m):
        try:
            return sub(m)
        except (TypeError, ValueError):   # a threshold stored in an odd shape
            return f"Zone {m.group(2).lower()}"

    def ftp_sub(m):
        try:
            return format_ftp_token(*_parse_ftp_token(m), t.get("ftp"))
        except ValueError:   # out of range or reversed: left as written
            return m.group(0)

    return _TOKEN_RE.sub(safe_sub, _FTP_TOKEN_RE.sub(ftp_sub, str(text or "")))


# Each threshold's sport (for zone validation) and the coach's source note.
_THRESHOLD_SOURCES = {
    "ftp": ("bike", ("bike", "power", "ftpSource")),
    "bikeLthr": ("bike", ("bike", "hr", "lthrSource")),
    "runLthr": ("run", ("run", "hr", "lthrSource")),
    "thresholdPace": ("run", ("run", "pace", "paceSource")),
    "css": ("swim", ("swim", "cssSource")),
}
_SOURCE_RE = re.compile(r"^\s*(TESTED|VALIDATED|PROVISIONAL|ESTIMATED)\b[\s—–:.-]*(.*)$", re.IGNORECASE | re.DOTALL)


def threshold_status(plan: dict, key: str) -> tuple[str, str]:
    """(status, note) for one threshold; status is "Tested", "Provisional"
    or "Unvalidated".

    Validating a sport's zones (Settings, or after a field test) makes its
    thresholds Tested. Otherwise the coach's source note decides — it starts
    "TESTED — …" or "PROVISIONAL — …" (swim: ``cssStatus``) — and a threshold
    with neither is Unvalidated. ``note`` is the source note minus that word.
    """
    sport, path = _THRESHOLD_SOURCES[key]
    node = plan.get("zones") or {}
    for part in path:
        node = node.get(part) if isinstance(node, dict) else None
    note = str(node or "").strip()
    m = _SOURCE_RE.match(note)
    word = m.group(1).upper() if m else ""
    if m:
        note = m.group(2).strip()
    if key == "css" and not word:
        word = str(((plan.get("zones") or {}).get("swim") or {}).get("cssStatus") or "").upper()
    if ((plan.get("zonesValidated") or {}).get(sport) or {}).get("validated") or word.startswith(("TESTED", "VALIDATED")):
        return "Tested", note
    if word.startswith(("PROVISIONAL", "ESTIMATED")):
        return "Provisional", note
    return "Unvalidated", note


def is_test_workout(workout: dict) -> bool:
    """A field test (FTP, CSS, LT…) — the coach gives them type "test"."""
    return (str(workout.get("type") or "").lower() == "test"
            or re.search(r"\btest\b", str(workout.get("name") or ""), re.IGNORECASE) is not None)


def current_week_number(plan: dict, today: date | None = None) -> int | None:
    today = today or local_today()
    week = week_for_date(plan, today)
    if week:
        return week.get("weekNumber")
    weeks = plan.get("weeks") or []
    if weeks and today < parse_date(weeks[0].get("startDate")):
        return weeks[0].get("weekNumber")
    return None


def plan_title(plan: dict) -> str:
    meta = plan.get("meta") or {}
    return " — ".join(p for p in (meta.get("event") or "Training plan", meta.get("athlete") or "") if p)
