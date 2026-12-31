# tools/training_summary.py
"""Aggregate training views for an assistant: a week's plan-vs-actual
summary and the context for a daily brief.

weekly_training_summary rolls a Monday–Sunday week up into totals per sport
group (bike / run / swim / strength / other): planned vs completed sessions
and minutes, activity minutes and distance, the longest ride and run, the
workouts missed so far and the change in activity minutes from the week
before. brief_context gives one date's planned workouts (with their targets),
the night's sleep and the trailing seven days of training.

Both answer from the synced database in a handful of reads and return
aggregates only — no per-activity summaries, laps or splits — so an
assistant can reason about a week or a day without pulling every activity.
They only read the plan: states come from db.get_workout_states and the plan
row from db.get_training_plan, never through plan_service's reads that can
auto-skip workouts or switch the active plan.
"""
import json
from datetime import date, timedelta

import db
from tools import plan_doc, plan_service
from tools.local_time import local_today
from tools.plan_doc import PlanError

SPORT_GROUPS = ("bike", "run", "swim", "strength", "other")


def _group(sport: str | None) -> str:
    return sport if sport in SPORT_GROUPS else "other"


def _num(value) -> float | int:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _zeros() -> dict:
    return {g: 0 for g in SPORT_GROUPS}


def _plan_and_states(plan_id: str | None):
    """The plan row (or None) and its workout states — read-only."""
    row = db.get_training_plan(plan_id)
    if row is None:
        return None, {}
    return row, db.get_workout_states(row["id"])


def _planned(row: dict | None, start: date, end: date) -> list[tuple[str, dict]]:
    """(date, workout) for the plan's non-rest workouts from start to end
    inclusive, in date order."""
    if row is None:
        return []
    lo, hi = start.isoformat(), end.isoformat()
    found = []
    for _, day, workout in plan_doc.iter_workouts(row["plan"]):
        d = str(day.get("date"))[:10]
        if lo <= d <= hi and workout.get("sport") != "rest":
            found.append((d, workout))
    return sorted(found, key=lambda dw: dw[0])


def _activities(start: date, end: date) -> list[dict]:
    """Activities whose local day falls from start to end inclusive.

    The range query runs on activity_date, which can sit on the other side of
    midnight from the local day, so query a day wider and filter locally."""
    rows = db.get_activities_in_range((start - timedelta(days=1)).isoformat(),
                                      (end + timedelta(days=2)).isoformat())
    lo, hi = start.isoformat(), end.isoformat()
    return [a for a in rows if lo <= plan_service.activity_day(a) <= hi]


def _activity_group(activity: dict) -> str:
    return _group(plan_service.sport_for_activity_type(activity.get("activity_type")))


def _minutes_by_group(activities: list[dict]) -> dict:
    totals = _zeros()
    for a in activities:
        totals[_activity_group(a)] += _num(a.get("duration_min"))
    return totals


def _longest(activities: list[dict], group: str) -> dict | None:
    hits = [a for a in activities if _activity_group(a) == group]
    if not hits:
        return None
    a = max(hits, key=lambda a: _num(a.get("duration_min")))
    return {"minutes": _num(a.get("duration_min")), "distance_km": round(_num(a.get("distance_km")), 2)}


def weekly_training_summary(week_start: str, plan_id: str | None = None) -> dict:
    """Plan-vs-actual totals for the Monday–Sunday week from ``week_start``."""
    start = plan_doc.parse_date(week_start, "week_start")
    if start.weekday() != 0:
        raise PlanError("week_start must be a Monday (YYYY-MM-DD).")
    plan_service._require_db()
    end = start + timedelta(days=6)

    row, states = _plan_and_states(plan_id)
    planned = _planned(row, start, end)
    activities = _activities(start, end)
    previous = _activities(start - timedelta(days=7), start - timedelta(days=1))

    linked_ids = [int(s["activity_id"]) for d, w in planned
                  if (s := states.get(w.get("id")) or {}).get("completed") and s.get("activity_id")]
    linked = db.get_activities_by_ids(linked_ids) if linked_ids else {}

    by_sport = {g: {"planned_sessions": 0, "completed_sessions": 0, "planned_minutes": 0,
                    "completed_minutes": 0, "activity_minutes": 0, "distance_km": 0}
                for g in SPORT_GROUPS}
    today = local_today().isoformat()
    missed = []
    for d, w in planned:
        g = by_sport[_group(w.get("sport"))]
        state = states.get(w.get("id")) or {}
        g["planned_sessions"] += 1
        g["planned_minutes"] += _num(w.get("durationMinutes"))
        if state.get("completed"):
            g["completed_sessions"] += 1
            act = linked.get(int(state["activity_id"])) if state.get("activity_id") else None
            g["completed_minutes"] += _num(act.get("duration_min")) if act else _num(w.get("durationMinutes"))
        elif d < today and not state.get("skipped"):
            missed.append({"date": d, "name": w.get("name"), "sport": w.get("sport")})

    for a in activities:
        g = by_sport[_activity_group(a)]
        g["activity_minutes"] += _num(a.get("duration_min"))
        g["distance_km"] += _num(a.get("distance_km"))
    for g in by_sport.values():
        g["distance_km"] = round(g["distance_km"], 2)

    distance = {k: by_sport[k]["distance_km"] for k in SPORT_GROUPS}
    distance["total"] = round(sum(_num(a.get("distance_km")) for a in activities), 2)
    this_minutes = {k: by_sport[k]["activity_minutes"] for k in SPORT_GROUPS}
    prev_minutes = _minutes_by_group(previous)

    return {
        "week_start": start.isoformat(), "week_end": end.isoformat(),
        "planned_sessions": sum(g["planned_sessions"] for g in by_sport.values()),
        "completed_sessions": sum(g["completed_sessions"] for g in by_sport.values()),
        "planned_minutes": sum(g["planned_minutes"] for g in by_sport.values()),
        "actual_minutes": sum(this_minutes.values()),
        "by_sport": by_sport,
        "distance_km": distance,
        "longest_ride": _longest(activities, "bike"),
        "longest_run": _longest(activities, "run"),
        "missed": missed,
        "deltas": {
            "total_minutes": sum(this_minutes.values()) - sum(prev_minutes.values()),
            "by_sport_minutes": {k: this_minutes[k] - prev_minutes[k] for k in SPORT_GROUPS},
        },
    }


def _is_scalar(value) -> bool:
    return isinstance(value, (str, int, float, bool))


def _brief_workout(workout: dict, state: dict) -> dict:
    out = {"id": workout.get("id"), "name": workout.get("name"), "sport": workout.get("sport"),
           "startTime": workout.get("startTime"), "durationMinutes": workout.get("durationMinutes"),
           "completed": bool(state.get("completed"))}
    for key, value in workout.items():
        if key in ("distanceKm", "distanceMeters") or (key.startswith("target") and _is_scalar(value)):
            out[key] = value
    return out


def _sleep(day: str) -> dict | None:
    row = db.get_today_metrics(day)
    if not row:
        return None
    data = row.get("sleep_data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    if not data or not isinstance(data, dict):
        return None
    score = row.get("sleep_score")
    if score is None:
        score = data.get("sleep_score")
    hours = data.get("total_sleep_hrs")
    return {
        "score": int(score) if isinstance(score, (int, float)) else None,
        "duration_minutes": round(hours * 60) if isinstance(hours, (int, float)) else None,
        "end": data.get("sleep_end_local"),
    }


def brief_context(day: str, plan_id: str | None = None) -> dict:
    """One date's planned workouts, the night's sleep and the trailing week."""
    when = plan_doc.parse_date(day)
    plan_service._require_db()
    iso = when.isoformat()
    row, states = _plan_and_states(plan_id)

    workouts = [_brief_workout(w, states.get(w.get("id")) or {}) for _, w in _planned(row, when, when)]

    frm, to = when - timedelta(days=7), when - timedelta(days=1)
    activities = _activities(frm, to)
    window = _planned(row, frm, to)
    by_sport = _minutes_by_group(activities)
    return {
        "date": iso,
        "planned_workouts": workouts,
        "sleep": _sleep(iso),
        "trailing_7_days": {
            "from": frm.isoformat(), "to": to.isoformat(),
            "activity_minutes_by_sport": by_sport,
            "total_minutes": sum(by_sport.values()),
            "sessions": len(activities),
            "planned_sessions": len(window),
            "completed_sessions": sum(1 for _, w in window if (states.get(w.get("id")) or {}).get("completed")),
        },
    }
