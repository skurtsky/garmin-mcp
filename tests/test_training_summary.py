# tests/test_training_summary.py
"""The aggregate training views (tools/training_summary.py):
weekly_training_summary and brief_context. The in-memory FakePlanDB stands in
for PostgreSQL.
"""
from datetime import date

import pytest
from fastmcp.exceptions import ToolError

from tests.plan_fakes import fake_db, sample_plan  # noqa: F401 — fixture
from tools import plan_doc, plan_tools, training_summary

PLAN_ID = "test-block-2026"
WEEK1 = "2026-09-14"   # Monday of the sample plan's first week
GROUPS = {"bike", "run", "swim", "strength", "other"}


def _today(monkeypatch, day):
    monkeypatch.setattr(training_summary, "local_today", lambda: day)


@pytest.fixture
def plan(fake_db, monkeypatch):
    p = sample_plan()
    thu = next(d for d in p["weeks"][0]["days"] if d["date"] == "2026-09-17")
    thu["workouts"][0].update(startTime="06:30", targetPower="180-200W", targetHrZone=2,
                              targetSteps={"nested": True})
    fake_db.save_uploaded_training_plan(PLAN_ID, plan_doc.normalize_plan(p), "Uploaded")
    _today(monkeypatch, date(2026, 10, 1))   # the whole plan is in the past
    return fake_db


# ── weekly_training_summary ──────────────────────────────────────────────────

def test_weekly_summary_planned_vs_completed(plan):
    plan.add_activity(1, "2026-09-17", "road_biking", "Ride", duration_min=100, distance_km=50.123)
    plan.upsert_workout_state(PLAN_ID, "w1-thu-bike", completed=True, activity_id=1)
    plan.upsert_workout_state(PLAN_ID, "w1-tue-strength", completed=True)            # ticked by hand
    plan.add_activity(2, "2026-09-19", "running", "Extra run", duration_min=30, distance_km=6)  # unplanned

    s = plan_tools.weekly_training_summary(WEEK1)

    assert s["week_start"] == WEEK1 and s["week_end"] == "2026-09-20"
    assert set(s["by_sport"]) == GROUPS
    assert s["planned_sessions"] == 4 and s["completed_sessions"] == 2
    assert s["planned_minutes"] == 45 + 50 + 45 + 90
    assert s["actual_minutes"] == 130
    bike, run, strength = s["by_sport"]["bike"], s["by_sport"]["run"], s["by_sport"]["strength"]
    assert bike == {"planned_sessions": 1, "completed_sessions": 1, "planned_minutes": 90,
                    "completed_minutes": 100, "activity_minutes": 100, "distance_km": 50.12}
    assert strength["completed_sessions"] == 1 and strength["completed_minutes"] == 45
    assert strength["activity_minutes"] == 0
    assert run["completed_sessions"] == 0 and run["activity_minutes"] == 30 and run["distance_km"] == 6
    assert s["distance_km"] == {"bike": 50.12, "run": 6, "swim": 0, "strength": 0, "other": 0, "total": 56.12}
    assert s["longest_ride"] == {"minutes": 100, "distance_km": 50.12}
    assert s["longest_run"] == {"minutes": 30, "distance_km": 6}
    assert [(m["date"], m["sport"]) for m in s["missed"]] == [("2026-09-14", "swim"), ("2026-09-15", "run")]


def test_linked_but_not_completed_workout_does_not_count(plan):
    plan.add_activity(1, "2026-09-17", "road_biking", duration_min=100)
    plan.upsert_workout_state(PLAN_ID, "w1-thu-bike", activity_id=1)

    bike = plan_tools.weekly_training_summary(WEEK1)["by_sport"]["bike"]

    assert bike["completed_sessions"] == 0 and bike["completed_minutes"] == 0
    assert bike["activity_minutes"] == 100


def test_brick_and_unknown_activities_go_to_other(plan):
    plan.add_activity(1, "2026-09-16", "multi_sport", duration_min=80, distance_km=30)
    plan.add_activity(2, "2026-09-16", "walking", duration_min=40, distance_km=3)

    s = plan_tools.weekly_training_summary(WEEK1)

    assert s["by_sport"]["other"]["activity_minutes"] == 120
    assert s["distance_km"]["other"] == 33 and s["longest_ride"] is None


def test_empty_week_without_a_plan(fake_db, monkeypatch):
    _today(monkeypatch, date(2026, 10, 1))

    s = plan_tools.weekly_training_summary(WEEK1)

    assert s["planned_sessions"] == s["completed_sessions"] == 0
    assert s["planned_minutes"] == s["actual_minutes"] == 0
    assert all(set(v.values()) == {0} for v in s["by_sport"].values())
    assert s["longest_ride"] is None and s["longest_run"] is None and s["missed"] == []
    assert s["deltas"] == {"total_minutes": 0, "by_sport_minutes": {g: 0 for g in GROUPS}}


def test_week_outside_the_plan_counts_activities_only(plan):
    plan.add_activity(1, "2026-10-06", "running", duration_min=40, distance_km=8)

    s = plan_tools.weekly_training_summary("2026-10-05")

    assert s["planned_sessions"] == 0 and s["missed"] == []
    assert s["actual_minutes"] == 40 and s["by_sport"]["run"]["activity_minutes"] == 40
    assert s["longest_run"] == {"minutes": 40, "distance_km": 8}


def test_missed_only_lists_past_unskipped_workouts(plan, monkeypatch):
    p = plan.plans[PLAN_ID]["plan"]
    days = p["weeks"][0]["days"]
    days.append({"date": "2026-09-18", "dayOfWeek": "Friday", "workouts": [
        {"id": "w1-fri-run", "sport": "run", "name": "Easy run", "durationMinutes": 30}]})
    _today(monkeypatch, date(2026, 9, 17))   # Thursday: bike today, run tomorrow
    plan.upsert_workout_state(PLAN_ID, "w1-mon-swim", skipped=True)

    s = plan_tools.weekly_training_summary(WEEK1)

    assert s["missed"] == [{"date": "2026-09-15", "name": "Tempo run", "sport": "run"},
                           {"date": "2026-09-15", "name": "Strength A", "sport": "strength"}]


def test_deltas_against_the_previous_week(plan):
    plan.add_activity(1, "2026-09-08", "running", duration_min=60)       # previous week
    plan.add_activity(2, "2026-09-10", "lap_swimming", duration_min=30)  # previous week
    plan.add_activity(3, "2026-09-15", "running", duration_min=45)
    plan.add_activity(4, "2026-09-17", "road_biking", duration_min=90)
    plan.add_activity(5, "2026-09-21", "road_biking", duration_min=500)  # next week — ignored

    d = plan_tools.weekly_training_summary(WEEK1)["deltas"]

    assert d["total_minutes"] == (45 + 90) - (60 + 30)
    assert d["by_sport_minutes"] == {"bike": 90, "run": -15, "swim": -30, "strength": 0, "other": 0}


def test_week_start_must_be_a_monday(plan):
    with pytest.raises(ToolError, match="week_start must be a Monday"):
        plan_tools.weekly_training_summary("2026-09-15")
    with pytest.raises(ToolError, match="Invalid week_start"):
        plan_tools.weekly_training_summary("not-a-date")


def test_weekly_summary_never_writes_plan_state(plan):
    before = {k: dict(v) for k, v in plan.states.items()}
    version = plan.plans[PLAN_ID]["version"]

    plan_tools.weekly_training_summary(WEEK1)
    plan_tools.brief_context("2026-09-17")

    assert plan.states == before and plan.plans[PLAN_ID]["version"] == version


# ── brief_context ────────────────────────────────────────────────────────────

SLEEP = {"sleep_score": 77, "total_sleep_hrs": 7.4, "sleep_end_local": "2026-09-17T06:05:00",
         "deep_sleep_hrs": 1.2}


def test_brief_context_planned_workouts_and_sleep(plan):
    plan.upsert_workout_state(PLAN_ID, "w1-thu-bike", completed=True)
    plan.add_metrics("2026-09-17", sleep_score=81, sleep_data=SLEEP)

    b = plan_tools.brief_context("2026-09-17")

    assert b["date"] == "2026-09-17"
    [w] = b["planned_workouts"]
    assert w == {"id": "w1-thu-bike", "name": "Endurance ride", "sport": "bike", "startTime": "06:30",
                 "durationMinutes": 90, "completed": True, "distanceKm": 45,
                 "targetPower": "180-200W", "targetHrZone": 2}
    assert b["sleep"] == {"score": 81, "duration_minutes": 444, "end": "2026-09-17T06:05:00"}


def test_brief_context_workouts_without_start_time_and_uncompleted(plan):
    b = plan_tools.brief_context("2026-09-15")

    assert [(w["id"], w["startTime"], w["completed"]) for w in b["planned_workouts"]] == [
        ("w1-tue-run", None, False), ("w1-tue-strength", None, False)]
    assert b["planned_workouts"][0]["distanceKm"] == 10
    assert "distanceKm" not in b["planned_workouts"][1]


def test_brief_context_sleep_score_falls_back_to_sleep_data(plan):
    plan.add_metrics("2026-09-17", sleep_score=None, sleep_data=SLEEP)

    assert plan_tools.brief_context("2026-09-17")["sleep"]["score"] == 77


def test_brief_context_sleep_absent(plan):
    assert plan_tools.brief_context("2026-09-17")["sleep"] is None
    plan.add_metrics("2026-09-17", sleep_score=70, sleep_data=None)
    assert plan_tools.brief_context("2026-09-17")["sleep"] is None


def test_brief_context_trailing_seven_days(plan):
    # Window for 2026-09-21 is 09-14 .. 09-20.
    plan.add_activity(1, "2026-09-13", "running", duration_min=999)   # before the window
    plan.add_activity(2, "2026-09-14", "lap_swimming", duration_min=40)
    plan.add_activity(3, "2026-09-17", "road_biking", duration_min=95)
    plan.add_activity(4, "2026-09-20", "running", duration_min=35)
    plan.add_activity(5, "2026-09-21", "running", duration_min=888)   # on the date itself
    plan.upsert_workout_state(PLAN_ID, "w1-mon-swim", completed=True, activity_id=2)
    plan.upsert_workout_state(PLAN_ID, "w1-thu-bike", completed=True, activity_id=3)
    plan.upsert_workout_state(PLAN_ID, "w2-tue-run", completed=True)  # outside the window

    t = plan_tools.brief_context("2026-09-21")["trailing_7_days"]

    assert t == {"from": "2026-09-14", "to": "2026-09-20",
                 "activity_minutes_by_sport": {"bike": 95, "run": 35, "swim": 40, "strength": 0, "other": 0},
                 "total_minutes": 170, "sessions": 3, "planned_sessions": 4, "completed_sessions": 2}


def test_brief_context_without_a_plan(fake_db):
    b = plan_tools.brief_context("2026-09-17")

    assert b["planned_workouts"] == [] and b["sleep"] is None
    assert b["trailing_7_days"]["planned_sessions"] == 0


def test_brief_context_bad_date(plan):
    with pytest.raises(ToolError, match="Invalid date"):
        plan_tools.brief_context("17/09/2026")
