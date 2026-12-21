# tests/test_plan_doc.py
"""Tests for the pure training-plan document operations (tools/plan_doc.py)."""
import copy
from datetime import date

import pytest

from tests.plan_fakes import sample_plan
from tools import plan_doc
from tools.plan_doc import PlanError


def _ids(plan, day):
    return [w["id"] for _, d, w in plan_doc.iter_workouts(plan) if d["date"] == day]


# ── VALIDATION ────────────────────────────────────────────────────────────────

def test_valid_plan_has_no_errors():
    errors, warnings = plan_doc.validate_plan(sample_plan())
    assert errors == []
    assert warnings == []


@pytest.mark.parametrize("mutate, message", [
    (lambda p: p.pop("meta"), "meta"),
    (lambda p: p["meta"].pop("id"), "meta.id"),
    (lambda p: p["meta"].update(id="has spaces/slash"), "meta.id"),
    (lambda p: p.pop("weeks"), "weeks"),
    (lambda p: p["weeks"][1]["days"][0]["workouts"][0].update(id="w1-mon-swim"), "Duplicate"),
    (lambda p: p["weeks"][0]["days"][0]["workouts"][0].pop("id"), "no id"),
    (lambda p: p["weeks"][0].update(startDate="soon"), "startDate"),
])
def test_invalid_plans_are_rejected(mutate, message):
    plan = sample_plan()
    mutate(plan)
    errors, _ = plan_doc.validate_plan(plan)
    assert any(message in e for e in errors), errors


def test_non_object_is_rejected():
    assert plan_doc.validate_plan([1, 2])[0]


def test_warnings_for_budgets_phases_and_dates():
    plan = sample_plan()
    plan["phases"] = []
    plan["meta"].pop("totalWeeks")
    plan["weeks"][0]["days"][0]["workouts"][0]["keyTargets"] = "x" * 241
    plan["weeks"][0]["days"][0]["date"] = "2026-09-30"
    errors, warnings = plan_doc.validate_plan(plan)
    assert errors == []
    text = " ".join(warnings)
    assert "phases" in text and "meta.totalWeeks" in text
    assert "keyTargets is 241 characters" in text
    assert "outside the week" in text


# ── WEEKLY TOTALS ─────────────────────────────────────────────────────────────

def test_week_summary_is_computed_from_workouts():
    plan = plan_doc.normalize_plan(sample_plan())
    summary = plan["weeks"][0]["summary"]
    assert summary["totalHours"] == 3.83
    assert summary["bySport"] == {
        "swim": {"sessions": 1, "hours": 0.75, "km": 2},
        "run": {"sessions": 1, "hours": 0.83, "km": 10},
        "strength": {"sessions": 1, "hours": 0.75},
        "bike": {"sessions": 1, "hours": 1.5, "km": 45},
    }


def test_week_summary_ignores_rest_and_uses_range_midpoint():
    week = {"days": [{"date": "2026-09-14", "workouts": [
        {"id": "a", "sport": "rest", "name": "Rest", "durationMinutes": 0},
        {"id": "b", "sport": "bike", "name": "Rouvy", "durationMinutes": 60,
         "distanceKmRange": {"low": 40, "high": 50}},
    ]}]}
    assert plan_doc.week_summary(week) == {"totalHours": 1, "bySport": {"bike": {"sessions": 1, "hours": 1, "km": 45}}}


# ── OPERATIONS ────────────────────────────────────────────────────────────────

def test_apply_operations_never_mutates_the_input():
    plan = sample_plan()
    before = copy.deepcopy(plan)
    plan_doc.apply_operations(plan, [{"op": "remove_workout", "workout_id": "w1-tue-run"}])
    assert plan == before


def test_add_workout_generates_an_id_and_updates_the_summary():
    new, messages, touched = plan_doc.apply_operations(sample_plan(), [{
        "op": "add_workout", "date": "2026-09-15",
        "workout": {"sport": "run", "name": "Strides", "durationMinutes": 20, "distanceKm": "4"},
    }])
    assert touched == ["w1-tue-run-2"]  # w1-tue-run is taken
    assert _ids(new, "2026-09-15") == ["w1-tue-run", "w1-tue-strength", "w1-tue-run-2"]
    added = plan_doc.find_workout(new, "w1-tue-run-2")[2]
    assert added["distanceKm"] == 4 and added["completed"] is False
    assert new["weeks"][0]["summary"]["bySport"]["run"] == {"sessions": 2, "hours": 1.17, "km": 14}
    assert messages == ["Added 'Strides' on Tue Sep 15"]


def test_add_workout_creates_a_missing_day_entry_in_order():
    new, _, touched = plan_doc.apply_operations(sample_plan(), [{
        "op": "add_workout", "date": "2026-09-16", "workout": {"sport": "swim", "name": "Drills"},
    }])
    days = [d["date"] for d in new["weeks"][0]["days"]]
    assert days == sorted(days) and "2026-09-16" in days
    assert touched == ["w1-wed-swim"]
    assert next(d for d in new["weeks"][0]["days"] if d["date"] == "2026-09-16")["dayOfWeek"] == "Wednesday"


@pytest.mark.parametrize("op, message", [
    ({"op": "add_workout", "date": "2027-01-01", "workout": {"sport": "run", "name": "x"}}, "outside every week"),
    ({"op": "add_workout", "date": "2026-09-15", "workout": {"sport": "yoga", "name": "x"}}, "sport must be"),
    ({"op": "add_workout", "date": "2026-09-15", "workout": {"sport": "run"}}, "needs a name"),
    ({"op": "add_workout", "date": "15/09", "workout": {"sport": "run", "name": "x"}}, "YYYY-MM-DD"),
    ({"op": "update_workout", "workout_id": "w1-tue-run", "fields": {"durationMinutes": -5}}, "non-negative"),
    ({"op": "update_workout", "workout_id": "w1-tue-run", "fields": {"name": ""}}, "needs a name"),
    ({"op": "move_workout", "workout_id": "nope", "date": "2026-09-16"}, "No workout"),
    ({"op": "update_week", "week_number": 9, "fields": {"focus": "x"}}, "No week 9"),
    ({"op": "update_week", "week_number": 1, "fields": {"days": []}}, "can't be edited"),
    ({"op": "update_week", "week_number": 1, "fields": {"targetHours": True}}, "wrong type"),
    ({"op": "set_zones", "ftp": "fast"}, "whole number"),
    ({"op": "set_zones", "thresholdPace": "quick"}, "m:ss"),
    ({"op": "set_zones"}, "at least one"),
    ({"op": "set_unit", "unit": "furlongs"}, "unit must be"),
    ({"op": "update_week", "week_number": 1, "fields": {"startDate": "2026-09-15"}}, "can't be edited"),
    ({"op": "set_field", "path": "meta.id", "value": "other"}, "plan id is its storage key"),
    ({"op": "set_field", "path": "meta", "value": {}}, "meta.id can't be changed"),
    ({"op": "set_field", "path": "weeks[0].focus", "value": "x"}, "use update_week"),
    ({"op": "set_field", "path": "overrides.ftp", "value": 300}, "use set_zones"),
    ({"op": "set_field", "path": "phases.5.focus", "value": "x"}, "no such list item"),
    ({"op": "set_field", "path": "phases.0.name.x", "value": "x"}, "isn't an object or a list"),
    ({"op": "set_field", "path": "meta.eventDate", "value": "next spring"}, "YYYY-MM-DD"),
    ({"op": "set_field", "path": "phases", "value": ["Base"]}, "list of objects"),
    ({"op": "set_field", "path": "raceStrategy.x"}, "needs a value"),
    ({"op": "set_field", "path": "raceStrategy.keyRisks.0", "value": "x"}, "doesn't exist"),
    ({"op": "set_field", "path": " ", "value": 1}, "dotted path"),
    ({"op": "append_to_list", "path": "meta.event", "value": "x"}, "isn't a list"),
    ({"op": "append_to_list", "path": "phases", "value": "Peak"}, "list of objects"),
    ({"op": "explode"}, "unknown op"),
])
def test_bad_operations_raise_with_the_operation_named(op, message):
    with pytest.raises(PlanError) as exc:
        plan_doc.apply_operations(sample_plan(), [{"op": "set_unit", "unit": "metric"}, op])
    assert "Operation 2" in str(exc.value) and message in str(exc.value)


def test_operations_are_all_or_nothing():
    plan = sample_plan()
    with pytest.raises(PlanError):
        plan_doc.apply_operations(plan, [
            {"op": "remove_workout", "workout_id": "w1-tue-run"},
            {"op": "remove_workout", "workout_id": "missing"},
        ])
    assert plan_doc.find_workout(plan, "w1-tue-run")


def test_move_workout_across_weeks():
    new, messages, _ = plan_doc.apply_operations(sample_plan(), [
        {"op": "move_workout", "workout_id": "w1-thu-bike", "date": "2026-09-24"},
    ])
    week, day, _ = plan_doc.find_workout(new, "w1-thu-bike")
    assert week["weekNumber"] == 2 and day["date"] == "2026-09-24"
    assert "bike" not in new["weeks"][0]["summary"]["bySport"]
    assert new["weeks"][1]["summary"]["bySport"]["bike"]["sessions"] == 1
    assert messages == ["Moved 'Endurance ride' Thu Sep 17 → Thu Sep 24"]


def test_move_to_the_same_day_is_a_no_op():
    _, messages, touched = plan_doc.apply_operations(sample_plan(), [
        {"op": "move_workout", "workout_id": "w1-thu-bike", "date": "2026-09-17"},
    ])
    assert messages == [] and touched == []


def test_update_workout_edits_removes_and_moves():
    new, messages, _ = plan_doc.apply_operations(sample_plan(), [{
        "op": "update_workout", "workout_id": "w1-tue-run",
        "fields": {"name": "Hill reps", "distanceKm": None, "keyTargets": "6x90s", "date": "2026-09-16",
                   "id": "hijack", "completed": True},
    }])
    _, day, w = plan_doc.find_workout(new, "w1-tue-run")
    assert w["name"] == "Hill reps" and "distanceKm" not in w and w["keyTargets"] == "6x90s"
    assert day["date"] == "2026-09-16"
    assert "completed" not in w  # completion is tracked outside the document
    assert messages == ["Edited 'Hill reps' and moved 'Hill reps' Tue Sep 15 → Wed Sep 16"]


def test_remove_and_update_week():
    new, messages, _ = plan_doc.apply_operations(sample_plan(), [
        {"op": "remove_workout", "workout_id": "w1-mon-swim"},
        {"op": "update_week", "week_number": 1, "fields": {"focus": "Travel", "isRecoveryWeek": True}},
    ])
    assert plan_doc.find_workout(new, "w1-mon-swim") is None
    assert new["weeks"][0]["focus"] == "Travel" and new["weeks"][0]["isRecoveryWeek"] is True
    assert messages[1] == "Updated week 1 (focus, isRecoveryWeek)"


def test_update_week_takes_any_other_field_and_null_removes():
    new, _, _ = plan_doc.apply_operations(sample_plan(), [
        {"op": "update_week", "week_number": 2, "fields": {"notes": "Taper starts", "focus": None}},
    ])
    assert new["weeks"][1]["notes"] == "Taper starts" and "focus" not in new["weeks"][1]


def test_set_field_edits_any_part_of_the_document():
    new, messages, touched = plan_doc.apply_operations(sample_plan(), [
        {"op": "set_field", "path": "meta.eventDate", "value": "2026-09-27"},
        {"op": "set_field", "path": "preferences.run", "value": "miles"},
        {"op": "set_field", "path": "phases[0].focus", "value": "Aerobic durability"},
        {"op": "set_field", "path": "zones.run.pace.paceSource", "value": "TESTED — 30min TT"},
        {"op": "set_field", "path": "raceStrategy.pacing.bike.targetPower", "value": "NP 205W"},
        {"op": "set_field", "path": "raceStrategy.taper", "value": {"startDate": "2026-09-20", "notes": "x"}},
        {"op": "set_field", "path": "zones.swim.cssSeconds", "value": None},
    ])
    assert new["meta"]["eventDate"] == "2026-09-27" and new["meta"]["id"] == "test-block-2026"
    assert new["preferences"]["run"] == "miles"
    assert new["phases"][0]["focus"] == "Aerobic durability"
    assert new["zones"]["run"]["pace"]["paceSource"] == "TESTED — 30min TT"
    assert new["raceStrategy"] == {"pacing": {"bike": {"targetPower": "NP 205W"}},
                                   "taper": {"startDate": "2026-09-20", "notes": "x"}}
    assert "cssSeconds" not in new["zones"]["swim"]
    assert messages[0] == "Set meta.eventDate" and messages[-1] == "Removed zones.swim.cssSeconds"
    assert touched == []


def test_lists_can_be_appended_inserted_and_trimmed():
    new, messages, _ = plan_doc.apply_operations(sample_plan(), [
        {"op": "append_to_list", "path": "raceStrategy.keyRisks", "value": "Heat"},
        {"op": "append_to_list", "path": "raceStrategy.keyRisks", "value": "Run durability", "index": 0},
        {"op": "append_to_list", "path": "phases", "value": {"name": "Peak", "startWeek": 3, "endWeek": 4}},
        {"op": "set_field", "path": "phases.0", "value": None},
        {"op": "set_field", "path": "phases.-1.endWeek", "value": 5},
        {"op": "set_field", "path": "raceStrategy.missing", "value": None},   # already absent: no-op
    ])
    assert new["raceStrategy"]["keyRisks"] == ["Run durability", "Heat"]
    assert new["phases"] == [{"name": "Peak", "startWeek": 3, "endWeek": 5}]
    assert messages == ["Added to raceStrategy.keyRisks", "Added to raceStrategy.keyRisks", "Added to phases",
                        "Removed phases.0", "Set phases.-1.endWeek"]


def test_zone_overrides_validation_and_units():
    new, messages, _ = plan_doc.apply_operations(sample_plan(), [
        {"op": "set_zones", "ftp": "262", "thresholdPace": "4:10", "cssLabel": "2:00"},
        {"op": "set_zone_validation", "sport": "bike", "validated": True, "at": "2026-09-24"},
        {"op": "set_unit", "unit": "imperial"},
    ])
    assert new["overrides"] == {"ftp": 262, "thresholdPace": "4:10", "cssLabel": "2:00/100m", "cssSeconds": 120}
    assert new["zonesValidated"] == {"bike": {"validated": True, "at": "2026-09-24"}}
    assert new["unit"] == "imperial"
    thresholds = plan_doc.effective_thresholds(new)
    assert thresholds["ftp"] == 262 and thresholds["bikeLthr"] == 160 and thresholds["css"] == "2:00/100m"

    reset, _, _ = plan_doc.apply_operations(new, [{"op": "set_zones", "ftp": None, "cssLabel": ""}])
    assert reset["overrides"] == {"thresholdPace": "4:10"}
    assert plan_doc.effective_thresholds(reset)["ftp"] == 250


def test_current_week_number():
    plan = sample_plan()
    assert plan_doc.current_week_number(plan, date(2026, 9, 23)) == 2
    assert plan_doc.current_week_number(plan, date(2026, 9, 1)) == 1
    assert plan_doc.current_week_number(plan, date(2027, 1, 1)) is None


# ── TAGS, PURPOSE, COACH REVIEW, WEEK BRIEF ───────────────────────────────────

def _apply(plan, *ops):
    return plan_doc.apply_operations(plan, list(ops))


def test_tags_are_trimmed_deduped_and_removable():
    plan, _, _ = _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim",
                                          "fields": {"tags": ["  25m ", "AE2", "ae2", "Bob   MacQuarrie", ""]}})
    assert plan_doc.find_workout(plan, "w1-mon-swim")[2]["tags"] == ["25m", "AE2", "Bob MacQuarrie"]
    plan, _, _ = _apply(plan, {"op": "update_workout", "workout_id": "w1-mon-swim", "fields": {"tags": []}})
    assert "tags" not in plan_doc.find_workout(plan, "w1-mon-swim")[2]


@pytest.mark.parametrize("tags, message", [
    ("AE2", "list"),
    ([1], "text"),
    (["x" * 41], "max 40"),
    ([f"t{i}" for i in range(9)], "at most 8"),
])
def test_bad_tags_are_rejected(tags, message):
    with pytest.raises(PlanError, match=message):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim", "fields": {"tags": tags}})


def test_add_workout_takes_purpose_cues_and_tags():
    plan, _, _ = _apply(sample_plan(), {"op": "add_workout", "date": "2026-09-16", "workout": {
        "sport": "swim", "name": "Aerobic", "purpose": "Build base", "cues": "Long reach",
        "tags": ["25m"], "purposeMet": None}})
    w = plan_doc.find_workout(plan, "w1-wed-swim")[2]
    assert (w["purpose"], w["cues"], w["tags"]) == ("Build base", "Long reach", ["25m"])
    assert "purposeMet" not in w


def test_purpose_met_must_be_a_boolean_and_false_is_kept():
    with pytest.raises(PlanError, match="purposeMet"):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim",
                               "fields": {"purposeMet": "yes"}})
    plan, _, _ = _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim",
                                          "fields": {"purpose": "Base", "purposeMet": False}})
    assert plan_doc.find_workout(plan, "w1-mon-swim")[2]["purposeMet"] is False
    plan, _, _ = _apply(plan, {"op": "update_workout", "workout_id": "w1-mon-swim", "fields": {"purposeMet": None}})
    assert "purposeMet" not in plan_doc.find_workout(plan, "w1-mon-swim")[2]


def test_add_coach_review_stamps_time_and_records_purpose_met():
    plan, messages, touched = _apply(
        sample_plan(),
        {"op": "update_workout", "workout_id": "w1-mon-swim", "fields": {"purpose": "Base"}},
        {"op": "add_coach_review", "workout_id": "w1-mon-swim", "text": "  Even splits.  ", "purpose_met": True})
    w = plan_doc.find_workout(plan, "w1-mon-swim")[2]
    assert w["purposeMet"] is True
    (entry,) = w["coachReview"]
    assert entry["text"] == "Even splits." and entry["by"] == "coach" and entry["at"].endswith("+00:00")
    assert "purpose met" in messages[-1] and touched[-1] == "w1-mon-swim"


def test_purpose_met_needs_a_purpose_and_reviews_have_limits():
    with pytest.raises(PlanError, match="no purpose"):
        _apply(sample_plan(), {"op": "add_coach_review", "workout_id": "w1-mon-swim", "text": "ok", "purpose_met": True})
    with pytest.raises(PlanError, match="needs text"):
        _apply(sample_plan(), {"op": "add_coach_review", "workout_id": "w1-mon-swim", "text": "  "})
    with pytest.raises(PlanError, match="max 800"):
        _apply(sample_plan(), {"op": "add_coach_review", "workout_id": "w1-mon-swim", "text": "x" * 801})
    with pytest.raises(PlanError, match="add_coach_review"):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim",
                               "fields": {"coachReview": [{"text": "sneaky"}]}})


def test_remove_coach_review_by_index():
    ops = [{"op": "add_coach_review", "workout_id": "w1-mon-swim", "text": t} for t in ("one", "two")]
    plan, _, _ = _apply(sample_plan(), *ops)
    plan, _, _ = _apply(plan, {"op": "remove_coach_review", "workout_id": "w1-mon-swim", "index": 0})
    assert [r["text"] for r in plan_doc.find_workout(plan, "w1-mon-swim")[2]["coachReview"]] == ["two"]
    plan, _, _ = _apply(plan, {"op": "remove_coach_review", "workout_id": "w1-mon-swim"})
    assert "coachReview" not in plan_doc.find_workout(plan, "w1-mon-swim")[2]
    with pytest.raises(PlanError, match="index"):
        _apply(plan, {"op": "remove_coach_review", "workout_id": "w1-mon-swim", "index": 0})


def test_update_week_theme_and_key_sessions():
    plan, _, _ = _apply(sample_plan(), {"op": "update_week", "week_number": 1, "fields": {
        "theme": "  Raise bike power ", "keySessions": ["w1-thu-bike", "Sat long ride"]}})
    week = plan["weeks"][0]
    assert week["theme"] == "Raise bike power" and week["keySessions"] == ["w1-thu-bike", "Sat long ride"]
    plan, _, _ = _apply(plan, {"op": "update_week", "week_number": 1, "fields": {"keySessions": [], "theme": None}})
    assert "keySessions" not in plan["weeks"][0] and "theme" not in plan["weeks"][0]
    with pytest.raises(PlanError, match="at most 6"):
        _apply(plan, {"op": "update_week", "week_number": 1, "fields": {"keySessions": ["a"] * 7}})
    with pytest.raises(PlanError, match="wrong type"):
        _apply(plan, {"op": "update_week", "week_number": 1, "fields": {"keySessions": "Sat"}})


def test_over_budget_coach_notes_come_back_as_warnings():
    warnings = []
    plan_doc.apply_operations(sample_plan(), [{"op": "update_workout", "workout_id": "w1-mon-swim",
                                               "fields": {"purpose": "x" * 241}}], warnings)
    assert warnings and "budget 240" in warnings[0]["message"]


@pytest.mark.parametrize("mutate, message", [
    (lambda w: w.update(tags="AE2"), "tags"),
    (lambda w: w.update(tags=["x" * 41]), "Tag"),
    (lambda w: w.update(purposeMet="yes"), "purposeMet"),
    (lambda w: w.update(coachReview="nice"), "coachReview"),
])
def test_uploaded_plan_rejects_bad_new_fields(mutate, message):
    plan = sample_plan()
    mutate(plan["weeks"][0]["days"][0]["workouts"][0])
    errors, _ = plan_doc.validate_plan(plan)
    assert any(message in e for e in errors), errors


def test_valid_new_fields_pass_and_reach_the_read_view():
    from tools import plan_service
    plan = sample_plan()
    w = plan["weeks"][0]["days"][0]["workouts"][0]
    w.update(tags=["25m", "AE2"], purpose="Aerobic base.", purposeMet=True, cues="Relax",
             coachReview=[{"text": "Good.", "by": "coach", "at": "2026-01-01T00:00:00+00:00"}])
    plan["weeks"][0].update(theme="Build volume", keySessions=[w["id"]])
    errors, _ = plan_doc.validate_plan(plan)
    assert errors == []
    view = plan_service._workout_view(w, {"date": "2026-01-05"}, {}, True)
    assert view["tags"] == ["25m", "AE2"] and view["purpose"] == "Aerobic base." and view["purposeMet"] is True
    assert view["cues"] == "Relax" and view["coachReview"][0]["text"] == "Good."


def test_update_week_sport_targets():
    plan, _, _ = _apply(sample_plan(), {"op": "update_week", "week_number": 1, "fields": {
        "sportTargets": {"run": {"sessions": 4, "hours": 3.5, "km": 40}}}})
    assert plan["weeks"][0]["sportTargets"] == {"run": {"sessions": 4, "hours": 3.5, "km": 40}}
    for bad in ({"golf": {"hours": 1}}, {"run": {"miles": 3}}, {"run": {"hours": -1}}, {"run": {}}):
        with pytest.raises(plan_doc.PlanError):
            _apply(plan, {"op": "update_week", "week_number": 1, "fields": {"sportTargets": bad}})


def test_run_z1_pace_has_no_tight_upper_limit():
    assert plan_doc.RUN_PACE_OFFSET_TABLE[0] == ("1", "Recovery", 70, 150)   # 4:15 threshold -> 5:25-6:45


# ── ROUVY LINKS (bike workouts) ───────────────────────────────────────────────

ROUTE = {"name": "Grand Alpine Loop", "url": "https://rouvy.com/virtual-routes/1"}
RWORKOUT = {"name": "Climbing Tempo", "url": "https://rouvy.com/workouts/2"}


def _rouvy(plan, wid="w1-thu-bike"):
    return plan_doc.find_workout(plan, wid)[2].get("rouvy")


def test_rouvy_links_are_tidied_and_removable():
    plan, _, _ = _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"rouvy": {
        "routes": [{"name": "  Grand   Alpine Loop ", "url": " https://www.rouvy.com/r/1 ",
                    "distanceKm": "109.54", "elevationM": 2979.4, "eta": "5:20:53"}]}}})
    assert _rouvy(plan) == {"routes": [{"name": "Grand Alpine Loop", "url": "https://www.rouvy.com/r/1",
                                        "distanceKm": 109.5, "elevationM": 2979, "eta": "05:20:53"}]}
    plan, _, _ = _apply(plan, {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"rouvy": None}})
    assert "rouvy" not in plan_doc.find_workout(plan, "w1-thu-bike")[2]


def test_rouvy_workout_and_route_limits():
    ok = {"workout": RWORKOUT, "routes": [ROUTE]}
    plan, _, _ = _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"rouvy": ok}})
    assert _rouvy(plan) == ok
    # Two routes only when no workout is linked.
    two = {"routes": [ROUTE, dict(ROUTE, name="Coastal Hills")]}
    plan, _, _ = _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"rouvy": two}})
    assert len(_rouvy(plan)["routes"]) == 2
    with pytest.raises(PlanError, match="takes one route"):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-thu-bike",
                               "fields": {"rouvy": {"workout": RWORKOUT, **two}}})
    with pytest.raises(PlanError, match="at most 2"):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-thu-bike",
                               "fields": {"rouvy": {"routes": two["routes"] + [ROUTE]}}})


@pytest.mark.parametrize("rouvy, message", [
    ({"routes": [{"name": "A", "url": "https://example.com/r"}]}, "rouvy.com"),
    ({"routes": [{"name": "A", "url": "ftp://rouvy.com/r"}]}, "rouvy.com"),
    ({"routes": [{"name": "", "url": "https://rouvy.com/r"}]}, "needs a name"),
    ({"routes": [{"name": "A", "url": "https://rouvy.com/r", "eta": "5:61"}]}, "hh:mm:ss"),
    ({"routes": [{"name": "A", "url": "https://rouvy.com/r", "distanceKm": -1}]}, "non-negative"),
    ({"routes": [{"name": "A", "url": "https://rouvy.com/r", "speed": 3}]}, "doesn't take speed"),
    ({"workout": {"name": "W", "url": "https://rouvy.com/w", "eta": "01:00:00"}}, "doesn't take eta"),
    ({"workout": "https://rouvy.com/w"}, "must be an object"),
    ({"routes": "r"}, "list"),
    ({"bogus": 1}, "doesn't take bogus"),
    ("link", "object"),
])
def test_bad_rouvy_links_are_rejected(rouvy, message):
    with pytest.raises(PlanError, match=message):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"rouvy": rouvy}})


@pytest.mark.parametrize("wid", ["w1-mon-swim", "w1-tue-run", "w1-tue-strength"])
def test_rouvy_links_only_go_on_bike_workouts(wid):
    with pytest.raises(PlanError, match="only go on bike"):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": wid, "fields": {"rouvy": {"routes": [ROUTE]}}})
    with pytest.raises(PlanError, match="only go on bike"):
        _apply(sample_plan(), {"op": "add_workout", "date": "2026-09-16", "workout": {
            "sport": "run", "name": "Easy", "rouvy": {"workout": RWORKOUT}}})
    # An empty value is fine anywhere: there is nothing to link.
    _apply(sample_plan(), {"op": "update_workout", "workout_id": wid, "fields": {"rouvy": None}})


def test_add_bike_workout_takes_rouvy_and_sport_change_needs_them_removed():
    plan, _, _ = _apply(sample_plan(), {"op": "add_workout", "date": "2026-09-16", "workout": {
        "sport": "bike", "name": "Spin", "rouvy": {"routes": [ROUTE]}}})
    assert _rouvy(plan, "w1-wed-bike")["routes"][0]["name"] == "Grand Alpine Loop"
    with pytest.raises(PlanError, match="rouvy: null"):
        _apply(plan, {"op": "update_workout", "workout_id": "w1-wed-bike", "fields": {"sport": "run"}})
    plan, _, _ = _apply(plan, {"op": "update_workout", "workout_id": "w1-wed-bike",
                               "fields": {"sport": "run", "rouvy": None}})
    assert _rouvy(plan, "w1-wed-bike") is None


@pytest.mark.parametrize("wid, rouvy, message", [
    ("w1-thu-bike", {"routes": [{"name": "A", "url": "https://example.com"}]}, "rouvy.com"),
    ("w1-mon-swim", {"routes": [ROUTE]}, "only go on bike"),
])
def test_uploaded_plan_validates_rouvy_links(wid, rouvy, message):
    plan = sample_plan()
    plan_doc.find_workout(plan, wid)[2]["rouvy"] = rouvy
    errors, _ = plan_doc.validate_plan(plan)
    assert any(message in e for e in errors), errors


def test_rouvy_links_reach_the_read_view():
    from tools import plan_service
    plan = sample_plan()
    w = plan_doc.find_workout(plan, "w1-thu-bike")[2]
    w["rouvy"] = {"workout": RWORKOUT, "routes": [ROUTE]}
    assert plan_doc.validate_plan(plan)[0] == []
    assert plan_service._workout_view(w, {"date": "2026-09-17"}, {}, False)["rouvy"] == w["rouvy"]


def test_create_plan_validation_flags_bad_rouvy_links():
    from tools import plan_validation
    plan = sample_plan()
    plan_doc.find_workout(plan, "w1-mon-swim")[2]["rouvy"] = {"routes": [ROUTE]}
    plan_doc.find_workout(plan, "w1-thu-bike")[2]["rouvy"] = {"routes": [{"name": "A", "url": "https://example.com"}]}
    errors, _ = plan_validation.validate_document(plan)
    paths = {e["path"]: e["message"] for e in errors if str(e["path"]).endswith(".rouvy")}
    assert len(paths) == 2, errors
    assert any("only go on bike" in m for m in paths.values()) and any("rouvy.com" in m for m in paths.values())


def _span(label):
    lo, _, hi = label.replace("–", "-").partition("-") if not label.endswith("+") else (label[:-1], "", None)
    return int(lo), (int(hi) if hi else None)


def _pace_secs(label):
    def sec(x):
        m, s = x.split(":")
        return int(m) * 60 + int(s)
    parts = label.split("–")
    return sec(parts[0]), sec(parts[-1])


def test_zone_ranges_are_contiguous_and_paces_do_not_overlap():
    plan = sample_plan()
    plan["overrides"] = {"ftp": 248, "bikeLthr": 158, "runLthr": 171}
    for sport, key, ceiling in (("bike", "watts", 248 * 2), ("bike", "hr", 200), ("run", "hr", 220)):
        rows = plan_doc.zone_rows(plan, sport)
        spans = [_span(r[key]) for r in rows]
        assert spans[-1][1] is None                      # top zone open-ended
        for n in range(spans[0][0], ceiling):
            owners = [i for i, (lo, hi) in enumerate(spans) if n >= lo and (hi is None or n <= hi)]
            assert len(owners) == 1, (sport, key, n, owners)
    watts = [r["watts"] for r in plan_doc.zone_rows(plan, "bike")]
    assert watts[0] == "0–136" and watts[1].startswith("137–")
    for sport in ("run", "swim"):
        spans = sorted(_pace_secs(r["pace"]) for r in plan_doc.zone_rows(plan, sport))
        for (_, hi), (lo, _) in zip(spans, spans[1:]):
            assert hi < lo, (sport, spans)


# ── shoe (optional free text on a workout) ───────────────────────────────────

SHOE = "Novablast 5 (alt: EVO SL)"


def test_shoe_round_trips_through_add_and_update_workout():
    plan, _, _ = _apply(sample_plan(), {"op": "add_workout", "date": "2026-09-16", "workout": {
        "sport": "run", "name": "Easy", "shoe": SHOE}})
    assert plan_doc.find_workout(plan, "w1-wed-run")[2]["shoe"] == SHOE
    plan, _, _ = _apply(plan, {"op": "update_workout", "workout_id": "w1-wed-run", "fields": {"shoe": "EVO SL"}})
    assert plan_doc.find_workout(plan, "w1-wed-run")[2]["shoe"] == "EVO SL"
    plan, _, _ = _apply(plan, {"op": "update_workout", "workout_id": "w1-wed-run", "fields": {"shoe": None}})
    assert "shoe" not in plan_doc.find_workout(plan, "w1-wed-run")[2]


def test_shoe_must_be_text_and_absent_workouts_are_untouched():
    with pytest.raises(PlanError, match="shoe"):
        _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim", "fields": {"shoe": 5}})
    plan, _, _ = _apply(sample_plan(), {"op": "update_workout", "workout_id": "w1-mon-swim", "fields": {"name": "X"}})
    assert "shoe" not in plan_doc.find_workout(plan, "w1-mon-swim")[2]
    assert "shoe" not in plan_doc.find_workout(plan_doc.normalize_plan(sample_plan()), "w1-mon-swim")[2]


def test_with_full_weeks_synthesizes_missing_days():
    plan = sample_plan()
    week = plan["weeks"][0]
    week["days"] = [d for d in week["days"] if d["date"] != "2026-09-17"]   # Thursday has no entry
    assert len(week["days"]) < 7

    full = plan_doc.with_full_weeks(plan)

    days = full["weeks"][0]["days"]
    assert [d["date"] for d in days] == [f"2026-09-{n}" for n in range(14, 21)]
    assert days[3] == {"date": "2026-09-17", "dayOfWeek": "Thursday", "workouts": []}
    assert all(len(w["days"]) == 7 for w in full["weeks"][:1])
    assert len(plan["weeks"][0]["days"]) < 7     # the stored document is not modified
