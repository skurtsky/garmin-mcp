# tools/activity_reviews.py
"""The activity review gate: a cheap "has this planned workout been done?"
check, and the queue of new activities waiting to be reviewed.

activity_for_workout answers from the synced database in one read and returns
three fields only, so an assistant can check before pulling a full activity.

record_pending_reviews runs during the Garmin sync, before the plan ticks off
the workouts new activities completed: each new activity that matches a
planned workout (same date, same sport group, workout not completed or linked
yet) queues one pending_activity_reviews row. It uses the plan's own matching
rules (tools/plan_service.py) and only reads the plan.
"""
from datetime import datetime

import db
from tools import plan_doc, plan_service
from tools.plan_doc import PlanError


def _not_found(plan_completed: bool = False) -> dict:
    return {"found": False, "activity_id": None, "plan_completed": plan_completed}


def activity_for_workout(day: str, workout_id: str, plan_id: str | None = None) -> dict:
    """{found, activity_id, plan_completed} for a planned workout.

    found is True when the workout is already linked to an activity, or —
    failing that — when an unclaimed activity of the same sport group was
    synced on ``day`` (the closest in duration if several)."""
    if not workout_id:
        raise PlanError("Give the workout_id (from get_training_plan).")
    day = plan_doc.parse_date(day).isoformat()
    plan_service._require_db()
    row = db.get_workout_activity_check(workout_id, day, plan_id)
    if row is None:
        return _not_found()
    completed = bool(row.get("completed"))
    if row.get("activity_id"):
        return {"found": True, "activity_id": int(row["activity_id"]), "plan_completed": completed}
    sport = row.get("sport")
    candidates = [
        a for a in row.get("activities") or []
        if plan_service._sport_fits(plan_service.sport_for_activity_type(a.get("activity_type")), sport)
    ]
    if not candidates:
        return _not_found(completed)
    planned = row.get("planned_minutes") if isinstance(row.get("planned_minutes"), (int, float)) else 0
    act = min(candidates, key=lambda a: abs((a.get("duration_min") or 0) - planned))
    return {"found": True, "activity_id": int(act["garmin_id"]), "plan_completed": completed}


def match_pending_reviews(row: dict, states: dict, activities: list[dict]) -> list[dict]:
    """The (workout, activity) pairs new ``activities`` would complete in the
    plan ``row`` — the same choice match_new_activities makes: the
    uncompleted workout on the activity's date with the same sport, closest in
    duration; one activity per workout, skipping activities already linked."""
    linked = {s.get("activity_id") for s in states.values() if s.get("activity_id")}
    claimed: set[str] = set()
    matches = []
    for act in sorted(activities, key=plan_service.activity_day):
        sport = plan_service.sport_for_activity_type(act.get("activity_type"))
        if act["garmin_id"] in linked or sport is None:
            continue
        try:
            day = plan_doc.parse_date(plan_service.activity_day(act))
        except PlanError:
            continue
        hits = [
            h for h in plan_service.match_activity(row["plan"], states, day, sport)
            if h[2]["id"] not in claimed
            and not (states.get(h[2]["id"]) or {}).get("completed")
            and not (states.get(h[2]["id"]) or {}).get("activity_id")
        ]
        if not hits:
            continue
        workout = plan_service._closest(hits, act)[2]
        claimed.add(workout["id"])
        linked.add(act["garmin_id"])
        matches.append({"plan_id": row["id"], "workout_id": workout["id"],
                        "activity_id": act["garmin_id"], "date": day.isoformat()})
    return matches


def record_pending_reviews(activity_ids: list[int], plan_id: str | None = None) -> list[dict]:
    """Queue a review for each newly synced activity that matches a planned
    workout of the active plan. Returns the rows added (none for a pair that
    was queued before)."""
    if not activity_ids or not db.is_configured():
        return []
    row = db.get_training_plan(plan_id)
    if row is None or row["status"] != "active":
        return []
    states = db.get_workout_states(row["id"])
    activities = list(db.get_activities_by_ids(list(activity_ids)).values())
    return db.add_pending_activity_reviews(match_pending_reviews(row, states, activities))


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def list_pending() -> list[dict]:
    plan_service._require_db()
    return [{k: _iso(v) for k, v in r.items() if k != "acknowledged_at"}
            for r in db.list_pending_activity_reviews()]


def acknowledge(workout_id: str, activity_id: int) -> dict:
    plan_service._require_db()
    row = db.ack_activity_review(workout_id, int(activity_id))
    if row is None:
        raise PlanError(f"No pending review for workout {workout_id!r} and activity {activity_id}.")
    return {"acknowledged": True, "workout_id": row["workout_id"], "activity_id": row["activity_id"],
            "acknowledged_at": _iso(row["acknowledged_at"])}
