# tests/test_activity_reviews.py
"""The activity review gate (tools/activity_reviews.py): the lightweight
activity_for_workout check and the pending reviews queued on sync. The
in-memory FakePlanDB stands in for PostgreSQL.
"""
import pytest
from fastmcp.exceptions import ToolError

import db
import sync_garmin
from tests.plan_fakes import fake_db, sample_plan  # noqa: F401 — fixture
from tools import activity_reviews, plan_doc, plan_service, plan_tools

PLAN_ID = "test-block-2026"
TINY = {"found", "activity_id", "plan_completed"}


@pytest.fixture
def plan(fake_db):
    fake_db.save_uploaded_training_plan(PLAN_ID, plan_doc.normalize_plan(sample_plan()), "Uploaded")
    return fake_db


def _sync(monkeypatch, plan, rows, already_synced=()):
    """Run sync_activities over ``rows`` (Garmin's answer), storing each
    activity in the fake; ids in ``already_synced`` count as not new."""
    monkeypatch.setattr("tools.activities.get_activities", lambda **kw: rows)
    monkeypatch.setattr(db, "update_sync_state", lambda *a, **k: None)

    def upsert(garmin_id, **kw):
        new = garmin_id not in plan.activities and garmin_id not in already_synced
        if garmin_id not in plan.activities:
            plan.add_activity(garmin_id, kw["activity_date"][:10], kw["activity_type"], kw.get("name") or "A",
                              kw.get("duration_min") or 60)
        return new
    monkeypatch.setattr(db, "upsert_activity", upsert)
    sync_garmin.sync_activities()


def _pending():
    return [(r["workout_id"], r["activity_id"]) for r in plan_tools.list_pending_activity_reviews()]


# ── match-on-sync ─────────────────────────────────────────────────────────────

def test_matching_new_activity_on_sync_creates_a_pending_review(monkeypatch, plan):
    _sync(monkeypatch, plan, [{"id": 1, "date": "2026-09-17T07:00:00", "type": "virtual_ride", "name": "Zwift"}])

    [review] = plan_tools.list_pending_activity_reviews()
    assert review["workout_id"] == "w1-thu-bike" and review["activity_id"] == 1
    assert review["plan_id"] == PLAN_ID and review["date"] == "2026-09-17"
    assert "acknowledged_at" not in review
    # The plan's own matching still ticks the workout afterwards — untouched.
    assert plan.states[(PLAN_ID, "w1-thu-bike")]["completed"]


def test_non_matching_activity_creates_no_review(monkeypatch, plan):
    _sync(monkeypatch, plan, [
        {"id": 1, "date": "2026-09-17T07:00:00", "type": "running", "name": "Run on a bike day"},
        {"id": 2, "date": "2026-09-16T07:00:00", "type": "road_biking", "name": "Ride on a rest day"},
        {"id": 3, "date": "2026-09-17T08:00:00", "type": "walking", "name": "Walk"},
    ])

    assert _pending() == []


def test_completed_or_linked_workout_creates_no_review(monkeypatch, plan):
    plan.upsert_workout_state(PLAN_ID, "w1-thu-bike", completed=True)        # ticked by hand
    plan.add_activity(5, "2026-09-14", "lap_swimming", "Earlier swim")
    plan.upsert_workout_state(PLAN_ID, "w1-mon-swim", activity_id=5)         # linked, not ticked

    _sync(monkeypatch, plan, [
        {"id": 1, "date": "2026-09-17T07:00:00", "type": "road_biking", "name": "Ride"},
        {"id": 2, "date": "2026-09-14T18:00:00", "type": "open_water_swimming", "name": "Lake"},
    ])

    assert _pending() == []


def test_resync_and_duplicate_insert_never_duplicate_a_review(monkeypatch, plan):
    rows = [{"id": 1, "date": "2026-09-15T07:00:00", "type": "trail_running", "name": "Trail"}]
    _sync(monkeypatch, plan, rows)
    _sync(monkeypatch, plan, rows)                                  # same sync again
    activity_reviews.record_pending_reviews([1])                    # forced re-insert of a "new" id
    plan.add_pending_activity_reviews([{"plan_id": PLAN_ID, "workout_id": "w1-tue-run",
                                        "activity_id": 1, "date": "2026-09-15"}])

    assert _pending() == [("w1-tue-run", 1)]


def test_duplicate_pair_stays_single_after_acknowledgement(monkeypatch, plan):
    plan.add_activity(1, "2026-09-17", "cycling", "Ride")
    activity_reviews.record_pending_reviews([1])
    plan_tools.ack_activity_review("w1-thu-bike", 1)

    assert activity_reviews.record_pending_reviews([1]) == []
    assert _pending() == [] and len(plan.reviews) == 1


def test_two_activities_same_day_claim_different_workouts(plan):
    plan.add_activity(1, "2026-09-15", "running", "Run", 50)
    plan.add_activity(2, "2026-09-15", "strength_training", "Gym", 45)

    activity_reviews.record_pending_reviews([1, 2])

    assert sorted(_pending()) == [("w1-tue-run", 1), ("w1-tue-strength", 2)]


def test_review_queue_ignores_inactive_plans_and_no_database(monkeypatch, plan):
    plan.add_activity(1, "2026-09-17", "road_biking", "Ride")
    plan.plans[PLAN_ID]["status"] = "archived"
    assert activity_reviews.record_pending_reviews([1]) == []
    monkeypatch.setattr(db, "is_configured", lambda: False)
    assert activity_reviews.record_pending_reviews([1]) == []


def test_sync_survives_review_queue_errors(monkeypatch, plan):
    monkeypatch.setattr(activity_reviews, "record_pending_reviews", lambda ids: 1 / 0)
    plan.add_activity(1, "2026-09-17", "road_biking", "Ride")

    sync_garmin.sync_plan_matches([1])   # logged, not raised

    assert plan.states[(PLAN_ID, "w1-thu-bike")]["activity_id"] == 1   # plan matching still ran


def test_ack_activity_review(plan):
    plan.add_activity(1, "2026-09-17", "road_biking", "Ride")
    activity_reviews.record_pending_reviews([1])

    result = plan_tools.ack_activity_review("w1-thu-bike", 1)

    assert result["acknowledged"] and result["acknowledged_at"]
    assert _pending() == []
    assert plan_tools.ack_activity_review("w1-thu-bike", 1)["acknowledged_at"] == result["acknowledged_at"]
    with pytest.raises(ToolError, match="No pending review"):
        plan_tools.ack_activity_review("w1-thu-bike", 999)


# ── activity_for_workout ──────────────────────────────────────────────────────

def test_activity_for_workout_found_when_linked(plan):
    plan.add_activity(7, "2026-09-17", "road_biking", "Ride")
    plan_service.match_new_activities([7])

    result = plan_tools.activity_for_workout("2026-09-17", "w1-thu-bike")

    assert result == {"found": True, "activity_id": 7, "plan_completed": True}


def test_activity_for_workout_found_by_sport_fallback(plan):
    plan.add_activity(3, "2026-09-15", "strength_training", "Gym", 45)
    plan.add_activity(4, "2026-09-15", "running", "Short jog", 20)
    plan.add_activity(5, "2026-09-15", "trail_running", "Tempo", 52)

    result = plan_tools.activity_for_workout("2026-09-15", "w1-tue-run")

    assert result == {"found": True, "activity_id": 5, "plan_completed": False}   # closest to 50 min
    assert set(result) == TINY


def test_activity_for_workout_fallback_skips_activity_claimed_elsewhere(plan):
    plan.add_activity(3, "2026-09-15", "running", "Run")
    plan.upsert_workout_state(PLAN_ID, "w1-tue-strength", activity_id=3)   # odd, but claimed

    assert plan_tools.activity_for_workout("2026-09-15", "w1-tue-run")["found"] is False


def test_activity_for_workout_not_found(plan):
    plan.add_activity(1, "2026-09-17", "running", "Wrong sport")
    plan.add_activity(2, "2026-09-18", "road_biking", "Wrong day")

    assert plan_tools.activity_for_workout("2026-09-17", "w1-thu-bike") == {
        "found": False, "activity_id": None, "plan_completed": False}
    assert plan_tools.activity_for_workout("2026-09-17", "no-such-workout") == {
        "found": False, "activity_id": None, "plan_completed": False}


def test_activity_for_workout_ticked_by_hand_without_activity(plan):
    plan.upsert_workout_state(PLAN_ID, "w1-mon-swim", completed=True)

    assert plan_tools.activity_for_workout("2026-09-14", "w1-mon-swim") == {
        "found": False, "activity_id": None, "plan_completed": True}


def test_activity_for_workout_rejects_bad_date(plan):
    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        plan_tools.activity_for_workout("next tuesday", "w1-thu-bike")


def test_mcp_tools_are_registered():
    import asyncio
    import server

    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"activity_for_workout", "list_pending_activity_reviews", "ack_activity_review"} <= names
