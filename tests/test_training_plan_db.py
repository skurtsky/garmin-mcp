# tests/test_training_plan_db.py
"""The training-plan SQL in db.py against a real PostgreSQL.

Skipped unless TEST_DATABASE_URL points at a disposable database — every
test drops the training-plan tables first:

    TEST_DATABASE_URL=postgresql://postgres@localhost/garmin_test pytest tests/test_training_plan_db.py
"""
import os

import pytest

import db
from tests.plan_fakes import sample_plan
from tools import plan_calendar, plan_service

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture(autouse=True)
def database(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setattr(db, "_pool", None)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS training_plan_idempotency, training_plan_workout_state, training_plan_revisions, training_plans, "
                    "calendar_settings, pending_activity_reviews")
    db.ensure_schema()
    yield
    db._pool.close()


def test_upload_replace_and_archive():
    row = plan_service.save_upload(sample_plan())
    assert (row["status"], row["version"]) == ("active", 1)

    again = plan_service.save_upload(sample_plan())
    assert again["version"] == 2

    plan_service.save_upload(sample_plan(id="next-block"))
    plans = {p["id"]: p for p in plan_service.list_plans()}
    assert plans["test-block-2026"]["status"] == "archived"
    assert plans["next-block"]["status"] == "active"
    assert plans["next-block"]["event"] == "Test Block"
    assert db.last_upload_version("test-block-2026") == 2


def test_only_one_active_plan_is_possible():
    plan_service.save_upload(sample_plan())
    plan_service.save_upload(sample_plan(id="b"))
    plan_service.set_status("test-block-2026", "active")

    active = [p["id"] for p in plan_service.list_plans() if p["status"] == "active"]
    assert active == ["test-block-2026"]
    assert db.set_training_plan_status("nope", "active") is False
    assert [p["id"] for p in plan_service.list_plans() if p["status"] == "active"] == ["test-block-2026"]


def test_update_writes_a_revision_and_rolls_back_on_error():
    plan_service.save_upload(sample_plan())
    result = plan_service.apply_operations(None, [{"op": "remove_workout", "workout_id": "w1-tue-run"}], "web")
    assert result["row"]["version"] == 2

    with pytest.raises(Exception):
        plan_service.apply_operations(None, [{"op": "remove_workout", "workout_id": "nope"}], "web")

    revisions = plan_service.revisions(None)
    assert [(r["version"], r["source"]) for r in revisions] == [(2, "web"), (1, "upload")]
    assert db.get_training_plan("test-block-2026")["version"] == 2

    restored = plan_service.restore_revision(None, 1, "web")
    assert restored["version"] == 3
    assert db.get_training_plan_revision("test-block-2026", 3)["summary"] == "Restored revision 1"


def test_workout_state_upserts_partially():
    plan_service.save_upload(sample_plan())
    plan_service.set_completion(None, "w1-tue-run", True, activity_id=123, notes="ok")
    plan_service.link_garmin_workout(None, "w1-tue-run", 987)

    state = db.get_workout_states("test-block-2026")["w1-tue-run"]
    assert state["completed"] is True and state["activity_id"] == 123 and state["notes"] == "ok"
    assert state["garmin_workout_id"] == 987 and str(state["garmin_scheduled_date"]) == "2026-09-15"

    plan_service.set_completion(None, "w1-tue-run", False)
    state = db.get_workout_states("test-block-2026")["w1-tue-run"]
    assert state["completed"] is False and state["activity_id"] is None
    assert state["garmin_workout_id"] == 987  # untouched


def test_deleting_a_plan_cascades():
    plan_service.save_upload(sample_plan())
    plan_service.set_completion(None, "w1-tue-run", True)
    plan_service.save_upload(sample_plan(id="b"))
    plan_service.delete_plan("test-block-2026")

    assert db.get_training_plan("test-block-2026") is None
    assert db.get_workout_states("test-block-2026") == {}
    assert db.list_training_plan_revisions("test-block-2026") == []


def test_activity_brief():
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO activities (garmin_id, activity_date, activity_type, name)
                       VALUES (5, '2026-09-15 07:00+00', 'running', 'Run') ON CONFLICT (garmin_id) DO NOTHING""")
    brief = db.get_activity_brief(5)
    assert brief["activity_type"] == "running"
    assert db.get_activity_brief(6) is None


def test_activity_review_gate_sql():
    plan_service.save_upload(sample_plan())
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM activities WHERE activity_date >= '2026-09-14' AND activity_date < '2026-09-18'")
        cur.execute("""INSERT INTO activities (garmin_id, activity_date, activity_type, name, duration_min, summary)
                       VALUES (21, '2026-09-15 07:00+00', 'running', 'Run', 48, '{"date": "2026-09-15T07:00:00"}'),
                              (22, '2026-09-15 08:00+00', 'strength_training', 'Gym', 45, '{"date": "2026-09-15T08:00:00"}'),
                              (23, '2026-09-16 01:00+00', 'running', 'Late run', 30, '{"date": "2026-09-15T21:00:00"}')""")

    check = db.get_workout_activity_check("w1-tue-run", "2026-09-15")
    assert (check["plan_id"], check["sport"], check["planned_minutes"], check["completed"]) == \
        ("test-block-2026", "run", 50, False)
    assert sorted(a["garmin_id"] for a in check["activities"]) == [21, 22, 23]   # local date, not UTC
    assert db.get_workout_activity_check("nope", "2026-09-15") is None
    from tools import activity_reviews
    assert activity_reviews.activity_for_workout("2026-09-15", "w1-tue-run") == {
        "found": True, "activity_id": 21, "plan_completed": False}

    db.upsert_workout_state("test-block-2026", "w1-tue-strength", activity_id=22)
    check = db.get_workout_activity_check("w1-tue-run", "2026-09-15", "test-block-2026")
    assert sorted(a["garmin_id"] for a in check["activities"]) == [21, 23]       # 22 is claimed

    row = {"plan_id": "test-block-2026", "workout_id": "w1-tue-run", "activity_id": 21, "date": "2026-09-15"}
    [added] = db.add_pending_activity_reviews([row])
    assert added["date"] == "2026-09-15" and added["acknowledged_at"] is None
    assert db.add_pending_activity_reviews([row, row]) == []                     # unique pair
    assert [r["activity_id"] for r in db.list_pending_activity_reviews()] == [21]
    acked = db.ack_activity_review("w1-tue-run", 21)
    assert acked["acknowledged_at"] is not None
    assert db.ack_activity_review("w1-tue-run", 21)["acknowledged_at"] == acked["acknowledged_at"]
    assert db.ack_activity_review("w1-tue-run", 99) is None
    assert db.list_pending_activity_reviews() == []
    assert db.add_pending_activity_reviews([row]) == []                          # never re-queued


def test_calendar_settings_round_trip():
    assert db.get_calendar_settings() is None
    assert plan_calendar.get_settings()["published"] is False

    plan_calendar.save_schedule("5:45", [{"day": "Sunday", "sport": "bike", "time": "07:00"}])
    published = plan_calendar.publish()
    key = published["feedPath"].split("key=")[1]
    assert plan_calendar.key_is_valid(key)

    # Saving the schedule keeps the token; publishing keeps the schedule.
    plan_calendar.save_schedule("06:00", [])
    assert plan_calendar.key_is_valid(key)
    again = plan_calendar.save_schedule("5:45", [{"day": "Sunday", "sport": "bike", "time": "07:00"}])
    assert again["slots"] == [{"day": "Sunday", "sport": "bike", "time": "07:00"}]

    revoked = plan_calendar.revoke()
    assert revoked["published"] is False and revoked["publishedAt"] is None
    assert revoked["defaultTime"] == "05:45"
    assert not plan_calendar.key_is_valid(key)


def test_future_plans():
    plan_service.save_upload(sample_plan())
    row = plan_service.save_upload(sample_plan(id="later", planStartDate="2027-03-01"), activate=False)
    assert row["status"] == "future"
    plan_service.save_upload(sample_plan(id="sooner", planStartDate="2026-11-01"), activate=False)

    # re-uploading without activating keeps each plan's status
    assert plan_service.save_upload(sample_plan(), activate=False)["status"] == "active"
    assert plan_service.save_upload(sample_plan(id="later", planStartDate="2027-03-01"), activate=False)["status"] == "future"
    assert [(p["id"], p["status"]) for p in plan_service.list_plans()] == [
        ("test-block-2026", "active"), ("sooner", "future"), ("later", "future")]

    # an archived plan comes back as a future one
    plan_service.set_status("sooner", "archived")
    assert plan_service.save_upload(sample_plan(id="sooner"), activate=False)["status"] == "future"

    plan_service.set_status("test-block-2026", "future")
    assert db.get_training_plan() is None
    plan_service.set_status("later", "active")
    assert plan_service.get_plan()["id"] == "later"
    assert {p["id"]: p["status"] for p in plan_service.list_plans()}["test-block-2026"] == "future"


def test_auto_switch_and_carry_over(monkeypatch):
    from datetime import date
    plan_service.save_upload(sample_plan())
    plan_service.apply_operations("test-block-2026", [{"op": "set_zones", "ftp": 270}], "web")
    plan_service.save_upload(sample_plan(id="next", planStartDate="2026-10-05"), activate=False)
    for key in (plan_service.AUTOSWITCH_KEY, plan_service.CARRYOVER_KEY):
        db.set_setting(key, None)
    monkeypatch.setattr(plan_service, "_checked_day", None)

    plan_service.advance_plans(date(2026, 10, 1))
    monkeypatch.setattr(plan_service, "_checked_day", None)
    assert plan_service.advance_plans(date(2026, 10, 5))["id"] == "next"

    row = plan_service.get_plan()
    assert row["id"] == "next"
    assert plan_service.pending_carryover(row)["items"][0]["from"] == 270
    assert plan_service.apply_carryover(["ftp"], "web")["plan"]["overrides"]["ftp"] == 270
    assert db.get_setting(plan_service.CARRYOVER_KEY) is None


def test_season_timeline_reads_the_given_plans_and_completions_together():
    plan_service.save_upload(sample_plan())
    plan_service.save_upload(sample_plan(id="old"), activate=False)
    plan_service.save_upload(sample_plan(id="other"), activate=False)
    plan_service.set_completion("old", "w1-tue-run", True)
    plan_service.set_completion("other", "w1-mon-swim", True)

    rows, done = db.get_plans_with_completion(["test-block-2026", "old"])

    assert sorted(r["id"] for r in rows) == ["old", "test-block-2026"]
    assert done == {"old": {"w1-tue-run"}}
    assert db.get_plans_with_completion([]) == ([], {})


def test_auto_skip_leaves_decided_and_completed_workouts_alone():
    row = plan_service.save_upload(sample_plan())
    db.upsert_workout_state(row["id"], "w1-mon-swim", completed=True)
    db.upsert_workout_state(row["id"], "w1-tue-run", skipped=False)

    skipped = db.auto_skip_workouts(row["id"], ["w1-mon-swim", "w1-tue-run", "w1-tue-strength", "w1-thu-bike"])

    assert sorted(skipped) == ["w1-thu-bike", "w1-tue-strength"]
    states = db.get_workout_states(row["id"])
    assert states["w1-tue-strength"]["skipped"] is True and states["w1-tue-strength"]["skipped_auto"] is True
    assert states["w1-tue-strength"]["skipped_at"] is not None
    assert states["w1-mon-swim"]["skipped"] is None and states["w1-tue-run"]["skipped"] is False
    assert db.auto_skip_workouts(row["id"], ["w1-thu-bike"]) == []   # already decided


def test_skip_columns_are_added_to_an_existing_state_table():
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE training_plan_workout_state DROP COLUMN skipped, DROP COLUMN skipped_at, "
                    "DROP COLUMN skipped_auto, DROP COLUMN skip_reason")
    db.ensure_schema()
    row = plan_service.save_upload(sample_plan())
    assert db.upsert_workout_state(row["id"], "w1-mon-swim", skipped=True)["skipped"] is True


def test_skip_reason_round_trips():
    row = plan_service.save_upload(sample_plan())
    plan_service.set_skip(row["id"], "w1-tue-run", True, "Sick")
    assert db.get_workout_states(row["id"])["w1-tue-run"]["skip_reason"] == "Sick"
    plan_service.set_completion(row["id"], "w1-tue-run", True)
    assert db.get_workout_states(row["id"])["w1-tue-run"]["skip_reason"] is None


# ── create_training_plan (real SQL) ───────────────────────────────────────────

def _create(plan=None, **kwargs):
    from tests.test_plan_create import good_plan
    return plan_service.create_plan(plan if plan is not None else good_plan(), **kwargs)


def test_create_writes_revision_one_and_leaves_the_active_plan_alone():
    plan_service.save_upload(sample_plan())

    result = _create()

    assert (result["revision"], result["status"], result["outcome"]) == (1, "future", "created")
    assert plan_service.require_plan("next-block-2027")["status"] == "future"
    assert plan_service.require_plan("test-block-2026")["status"] == "active"
    assert [(r["version"], r["source"]) for r in db.list_training_plan_revisions("next-block-2027")] == [(1, "upload")]
    assert "summary" not in db.get_training_plan("next-block-2027")["plan"]["weeks"][2]


def test_create_conflicts_and_replace_in_one_transaction():
    from tools.plan_doc import PlanError
    _create()
    with pytest.raises(PlanError, match="already exists"):
        _create()
    assert db.get_training_plan("next-block-2027")["version"] == 1

    result = _create(on_conflict="replace")
    assert (result["outcome"], result["revision"]) == ("replaced", 2)
    assert [r["version"] for r in db.list_training_plan_revisions("next-block-2027")] == [2, 1]

    plan_service.save_upload(sample_plan())
    with pytest.raises(PlanError, match="active plan"):
        _create(sample_plan(), on_conflict="replace")


def test_a_stale_pre_check_still_ends_in_a_conflict_error(monkeypatch):
    """The service's own lookup says the id is free; the transaction knows better."""
    from tools.plan_doc import PlanError
    from tests.test_plan_create import good_plan
    plan_service.save_upload(good_plan(), activate=False)
    monkeypatch.setattr(db, "get_training_plan", lambda *a, **k: None)
    with pytest.raises(PlanError, match="already exists"):
        _create()


def test_idempotency_key_replays_across_calls_and_dies_with_the_plan():
    from tools.plan_doc import PlanError
    first = _create(idempotency_key="k")
    again = _create(idempotency_key="k")
    assert again["idempotent_replay"] is True and again["revision"] == first["revision"] == 1
    assert db.get_training_plan("next-block-2027")["version"] == 1

    from tests.test_plan_create import good_plan
    other = good_plan()
    other["weeks"][0]["focus"] = "x"
    with pytest.raises(PlanError, match="different request"):
        _create(other, idempotency_key="k", on_conflict="replace")

    plan_service.delete_plan("next-block-2027")
    assert db.get_idempotent_result("k") is None


def test_validation_failure_writes_nothing():
    from tools.plan_doc import PlanError
    from tests.test_plan_create import good_plan
    plan = good_plan()
    plan["meta"]["totalWeeks"] = 9
    with pytest.raises(PlanError, match=r"meta\.totalWeeks"):
        _create(plan, idempotency_key="bad")
    assert db.list_training_plans() == [] and db.get_idempotent_result("bad") is None


def test_replace_week_through_the_real_update_path():
    from tests.test_plan_create import filled_week
    _create()
    result = plan_service.apply_operations(
        "next-block-2027", [{"op": "replace_week", "week_number": 3, "week": filled_week()}], "mcp", "Fill")
    assert result["row"]["version"] == 2
    assert result["row"]["plan"]["weeks"][2]["summary"]["totalHours"] == 6
