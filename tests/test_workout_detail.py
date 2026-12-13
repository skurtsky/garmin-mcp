# tests/test_workout_detail.py
"""The shared workout detail view (tools/workout_detail.py): what it renders
for a planned, a completed, a skipped and a strength workout, its endpoint,
and that both the plan viewer and the dashboard load it. FakePlanDB stands in
for PostgreSQL."""
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tests.plan_fakes import fake_db, sample_plan  # noqa: F401 — fixture
from tools import dashboard, plan_doc, plan_service, training_plan, workout_detail, workout_steps

PLAN_ID = "test-block-2026"
# sample_plan: FTP 250, run threshold pace 4:17/km, run LTHR 170, CSS 2:05.
BIKE = [{"kind": "warmup", "durationS": 900, "target": {"zone": "1-2"}},
        {"kind": "repeat", "count": 3, "steps": [
            {"kind": "work", "durationS": 480, "target": {"pctFtp": [88, 92]}, "note": "Seated"},
            {"kind": "recovery", "durationS": 240, "target": {"zone": "1"}}]},
        {"kind": "cooldown", "durationS": 600}]
STRENGTH = [{"kind": "exercise", "exercise": "GOBLET_SQUAT", "sets": 2, "reps": 10, "weightKg": 16, "warmup": True},
            {"kind": "exercise", "exercise": "BARBELL_BACK_SQUAT", "sets": 3, "reps": 8,
             "setWeightsKg": [60, 65, 70], "restS": 90, "note": "Brace"},
            {"kind": "exercise", "exercise": "PLANK", "sets": 2, "durationS": 45}]


@pytest.fixture
def plan(fake_db):
    fake_db.save_uploaded_training_plan(PLAN_ID, plan_doc.normalize_plan(sample_plan()), "Uploaded")
    plan_service.apply_operations(PLAN_ID, [
        {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {
            "steps": BIKE, "description": "Sweet spot blocks.", "keyTargets": "3 x 8 min; 85-95 rpm",
            "humanReadable": "3 x 8 min {{bike-ftp:88-92}}", "difficulty": "moderate"}},
        {"op": "update_workout", "workout_id": "w1-tue-strength", "fields": {"steps": STRENGTH}},
    ], "test", "steps")
    return fake_db


def _view(workout_id, token=None):
    return workout_detail.render(plan_service.require_plan(PLAN_ID), workout_id, token)


def test_a_planned_workout_with_steps(plan):
    v = _view("w1-thu-bike")
    html = v["html"]
    assert 'data-id="w1-thu-bike"' in html and "Thu 17 Sep · Week 1 · Base" in html
    # No step is selected to begin with; every rep is a bar carrying its details.
    assert html.count('<button type="button" class="wd-bar') == 8 and 'wd-bar on' not in html and 'wd-row on' not in html
    # The one-line readout is empty until a step is selected, and each bar carries it.
    assert 'class="wro-line" aria-live="polite" data-wro></div>' in html and "Select a step" not in html
    assert html.count('data-r="') == 8 and "wro-z" in html
    assert "Step 2 of 8 · Work · Rep 1 of 3" in html and "8:00 · 220–230 W · 88–92% FTP" in html
    assert "FTP 250 W" in html and "0:15" in html
    # The step table keeps the repeat together.
    assert html.count('class="wd-block"') == 1 and "Repeat 3 times" in html and html.count('class="wd-row"') == 4
    assert "12:00 per round · 36:00 total" in html and ">2.1<" in html and ">2.2<" in html
    assert "Skipping last rest" not in html and "wd-skipchip" not in html.split("</style>")[-1]
    # Coach notes split key targets; the original text is kept, resolved.
    assert "<li>3 x 8 min</li><li>85-95 rpm</li>" in html
    assert "Coach&rsquo;s original text" in html and "220–230 W" in html
    # Zones: the bike scale, with the zones this workout uses lit.
    assert "Your bike zones" in html and "this workout uses Z1, Z2, Z3, Z4" in html
    # Actions: send, skip, complete, the menu, prev/next.
    assert "data-wd-send" in html and 'data-wd-skip="on"' in html and 'data-wd-complete="on"' in html
    assert 'data-wd-act="edit"' in html and 'data-wd-act="delete"' in html
    assert v["prev"] == "w1-tue-strength" and v["next"] == "w2-tue-run"
    assert "Open in plan" in html and "/training-plan?workout=w1-thu-bike" in html


def test_a_repeat_that_skips_its_last_rest_says_so(plan):
    skipping = [BIKE[0], {**BIKE[1], "skipLastRest": True}, BIKE[2]]
    plan_service.apply_operations(PLAN_ID, [
        {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"steps": skipping}}], "test", "skip")
    html = _view("w1-thu-bike")["html"]
    assert html.count('<button type="button" class="wd-bar') == 7          # the final recovery has no bar
    assert "Skipping last rest" in html and "Skipped in round 3" in html and "2 of 3 rounds" in html
    assert "12:00 per round · 32:00 total" in html
    assert 'type="checkbox"' not in html                                   # editing happens in the plan editor


def test_repeat_bars_and_rows_are_tied_by_repeat_and_step_not_by_look(plan):
    twin = {"kind": "repeat", "count": 2, "steps": [{"kind": "work", "durationS": 300, "target": {"zone": "3"}},
                                                    {"kind": "recovery", "durationS": 60}]}
    plan_service.apply_operations(PLAN_ID, [
        {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"steps": [twin, twin, BIKE[2]]}}], "test", "twins")
    html = _view("w1-thu-bike")["html"]
    # two look-alike repeats: bars carry "repeat.step", and so does each row, once per repeat
    assert html.count('data-gj="0.0"') == 3 and html.count('data-gj="1.1"') == 3      # 2 bars + 1 row each
    assert html.count('class="wd-row" data-wg-i="0" data-gj="0.0"') == 1
    # ticks and brackets say what they mark, so the page can line them up with the bars
    assert 'class="wd-brk" data-a="0" data-b="3"' in html and 'class="wd-brk" data-a="4" data-b="7"' in html
    assert 'data-t="0"' in html and 'data-s="300.00"' in html


def test_a_completed_workout_compares_plan_and_activity(plan):
    plan.add_activity(77, "2026-09-15", "running", "Orléans Running", 50.2, 9.1, avg_hr=148)
    plan_service.complete_from_activity(PLAN_ID, 77)
    html = _view("w1-tue-run", token="t0k")["html"]
    assert ">Done</span>" in html and 'data-wd-complete="off"' in html and "Mark incomplete" in html
    assert "Done with" in html and "Orléans Running" in html
    assert "text-transform:none\">Done with" in html
    assert "50:12" in html and "9.1 km" in html and "5:31 /km" in html and "148 bpm" in html
    assert "tab=activity&amp;activity=77&amp;from=plan&amp;token=t0k" in html
    assert "data-wd-send " not in html and "data-wd-skip" not in html     # done: neither applies


def test_a_skipped_workout_shows_why_and_offers_unskip(plan):
    plan_service.set_skip(PLAN_ID, "w1-mon-swim", True, "Pool closed")
    html = _view("w1-mon-swim")["html"]
    assert "Skipped" in html and "“Pool closed”" in html and "Edit reason" in html
    assert 'data-wd-skip="off"' in html and ">Unskip<" in html
    assert "data-wd-skipform" in html and 'value="Pool closed"' in html
    # Swim can't go to Garmin yet; without steps it says so via the greyed icon.
    assert "data-wd-send " not in html and "Send to Garmin — Swim workouts" in html


def test_strength_is_exercise_blocks_not_a_graph(plan):
    html = _view("w1-tue-strength")["html"]
    assert 'wd-bars' not in html and ">Exercises<" in html and "3 exercises · 5 working sets · 2 warm-up" in html
    assert "Barbell Back Squat" in html and "60 – 70 kg" in html and ">65 kg<" in html
    assert "Bodyweight" in html and "0:45 hold" in html and ">Brace<" in html


def _strength_html(steps):
    return workout_detail._strength(workout_steps.clean_steps("strength", steps))


def test_strength_follows_the_order_of_the_steps():
    html = _strength_html([
        {"kind": "exercise", "exercise": "BARBELL_BACK_SQUAT", "sets": 2, "reps": 8, "weightLb": 95, "warmup": True},
        {"kind": "exercise", "exercise": "BARBELL_BACK_SQUAT", "sets": 3, "reps": 5, "setWeightsLb": [135, 145, 155],
         "restS": 90},
        {"kind": "exercise", "exercise": "ROMANIAN_DEADLIFT", "sets": 3, "reps": 8, "weightLb": 115, "restS": 90}])
    # One block per exercise: the squat's warm-ups come right before its working sets, then the deadlift.
    assert html.count('class="wd-ex"') == 2 and html.count("Barbell Back Squat") == 2   # block + glance strip
    order = [html.index(x) for x in (">W1<", ">W2<", "Working sets", ">155 lb<", "Romanian Deadlift</div>")]
    assert order == sorted(order)
    assert "135 – 155 lb" in html and "rest 1:30" in html and "2 warm-up" in html and "6 working sets" in html


def test_strength_rests_show_timed_or_until_lap():
    html = _strength_html([
        {"kind": "exercise", "exercise": "GOBLET_SQUAT", "sets": 1, "reps": 8, "weightLb": 45, "warmup": True},
        {"kind": "rest"},                                                   # between warm-up and working: lap button
        {"kind": "exercise", "exercise": "GOBLET_SQUAT", "sets": 2, "reps": 8, "weightLb": 70, "restS": 60},
        {"kind": "rest", "durationS": 120},                                 # between exercises: timed
        {"kind": "exercise", "exercise": "PLANK", "sets": 2, "durationS": 45}])
    assert html.count("Rest until lap") == 1 and "Rest 2:00" in html
    assert html.index("Rest until lap") < html.index("Working sets") < html.index("Rest 2:00") < html.index("Plank</div>")
    # A set with no rest given is followed by the lap button on the watch, so it says so.
    assert html.count("rest · lap") == 3 and "rest 1:00" in html


def test_without_steps_the_text_is_the_workout(plan):
    plan_service.apply_operations(PLAN_ID, [{"op": "update_workout", "workout_id": "w2-tue-run",
                                             "fields": {"humanReadable": "6 x 3 min {{run-pace:5a}}"}}], "test", "text")
    html = _view("w2-tue-run")["html"]
    assert "6 x 3 min 4:15-4:19/km" in html
    assert 'wd-bars' not in html and ">Workout</h3>" in html
    assert "Add steps to this workout" in html      # the send icon says why it's greyed


def test_an_archived_plan_is_read_only(plan):
    plan.plans[PLAN_ID]["status"] = "archived"
    v = _view("w1-thu-bike")
    assert v["readOnly"] and "data-wd-complete" not in v["html"] and "data-wd-skip" not in v["html"]
    assert 'data-wd-act="edit"' not in v["html"] and "Open in plan" in v["html"]


def test_unknown_workout(plan):
    with pytest.raises(LookupError):
        _view("nope")


def test_the_endpoint(plan):
    client = TestClient(training_plan.create_app())
    r = client.get("/training-plan/api/workout", params={"workout_id": "w1-thu-bike", "token": "t0k"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json()["id"] == "w1-thu-bike" and 'data-wd' in r.json()["html"]
    assert client.get("/training-plan/api/workout", params={"workout_id": "nope"}).status_code == 404
    assert client.get("/training-plan/api/workout").status_code == 400


def test_both_pages_load_the_shared_view(plan):
    viewer = TestClient(training_plan.create_app()).get("/training-plan").text
    assert "window.WD = {" in viewer and ".wd-overlay {" in viewer and "openWorkout(open.getAttribute('data-open'))" in viewer
    page = dashboard.render_dashboard_html({"date": "2026-09-17", "plan": None})
    assert "window.WD = {" in page and ".wd-overlay {" in page
    # Today's plan cards open it, the dialog in the page standing in offline.
    assert "return window.WD.open(id, {" in dashboard._ACTIVITY_MODAL_JS
    assert "fallback: function (wid) { return openPlanTemplate(wid); }" in dashboard._ACTIVITY_MODAL_JS


# ── the editor ────────────────────────────────────────────────────────────────

def test_steps_preview_draws_what_the_view_will(plan):
    client = TestClient(training_plan.create_app())
    r = client.post("/training-plan/api/steps/preview", json={"sport": "bike", "steps": BIKE})
    assert r.status_code == 200
    body = r.json()
    assert body["totalMinutes"] == 15 + 36 + 10 and body["count"] == 8
    assert 'class="wd-bars"' in body["html"] and "FTP 250 W" in body["html"]
    strength = client.post("/training-plan/api/steps/preview", json={"sport": "strength", "steps": STRENGTH}).json()
    assert "Barbell Back Squat" in strength["html"] and strength["totalMinutes"] is None
    assert client.post("/training-plan/api/steps/preview", json={"sport": "run", "steps": []}).json()["count"] == 0


def test_steps_preview_names_a_bad_step(plan):
    r = TestClient(training_plan.create_app()).post("/training-plan/api/steps/preview", json={
        "sport": "bike", "steps": [{"kind": "repeat", "count": 2, "steps": [{"kind": "work", "target": {"pctFtp": 300}}]}]})
    assert r.status_code == 400 and r.json()["error"].startswith("steps[0].steps[0].target.pctFtp must be")


def test_the_editor_builds_steps(plan):
    viewer = TestClient(training_plan.create_app()).get("/training-plan").text
    # Same shell as the workout view, a step builder and the live preview.
    assert "'<div class=\"wd-overlay we-overlay\">" in viewer and "function stepsBuilder(d)" in viewer
    assert "api('steps/preview', { sport: d.sport, steps })" in viewer
    assert "fields.steps = steps.length ? steps : null;" in viewer
    assert "'steps'," in viewer        # FORM_FIELDS: a duplicate copies them through the form
    # Tags, purpose and cues are edited here; "Add tag" exists only in the editor.
    assert "function tagEditor(d)" in viewer and 'data-act="add-tag"' in viewer and "function weekBriefHtml" in viewer


def test_coloured_text_has_a_light_mode_shade(plan):
    html = _view("w1-thu-bike")["html"]
    assert 'class="wd-chip wd-ink" style="background:color-mix(in srgb, #7fb87a 16%, transparent);--ink:#7fb87a;--ink-l:#3f7a3a' in html
    assert "html[data-theme=light] .wd-ink { color:var(--ink-l); }" in workout_detail.WD_CSS
    # Body text is the page's text colour, never a light grey.
    assert "neutral-200" not in workout_detail.WD_CSS and "neutral-100" not in workout_detail.WD_CSS


def test_ramps_in_the_view_and_the_editor(plan):
    plan_service.apply_operations(PLAN_ID, [{"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {"steps": [
        {"kind": "warmup", "durationS": 120, "target": {"pctFtp": [66, 75]}, "ramp": "build"},
        {"kind": "work", "durationS": 600, "target": {"pctFtp": 90}},
        {"kind": "cooldown", "durationS": 300, "target": {"pctFtp": [45, 55]}, "ramp": "recover"}]}}], "test", "ramps")
    html = _view("w1-thu-bike")["html"]
    # A ramp is one sloped shape with a fade; its row swatch and strip colour fade too.
    assert html.count('class="wd-bar ramp') == 2 and html.count("<polygon") == 2
    assert 'data-c="linear-gradient(180deg, #4a90dd, #4a90dd)"' in html
    assert "165 → 188 W · 66 → 75% FTP" in html and "138 → 113 W · 55 → 45% FTP" in html
    assert ".wd-bar.ramp.on { box-shadow:none; filter:drop-shadow(" in workout_detail.WD_CSS
    # The editor: a shape dropdown for % FTP ranges, and bars and rows that select each other.
    viewer = TestClient(training_plan.create_app()).get("/training-plan").text
    assert "function shapePicker(u, path, last)" in viewer and "data-we-ramp" in viewer
    assert "if (isRange(u) && (u.ramp === 'build' || u.ramp === 'recover')) out.ramp = u.ramp;" in viewer
    assert "function weDecorate()" in viewer and "function weSelect(path, fromBar)" in viewer


NOTES_FIELDS = {"description": "Hold form.", "keyTargets": "3 x 8 min; 85-95 rpm", "cues": "Smooth pedal stroke",
                "purpose": "Raise sustained power.", "tags": ["Trainer", "AE3"]}


def test_coach_cards_tags_and_purpose_badge(plan):
    plan_service.apply_operations(PLAN_ID, [
        {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": NOTES_FIELDS}], "test", "notes")
    html = _view("w1-thu-bike")["html"]
    assert 'class="wd-chip wd-tag">Trainer</span>' in html and 'wd-tag">AE3</span>' in html
    assert "Coach notes" in html and "Smooth pedal stroke" in html and "<li>85-95 rpm</li>" in html
    # No verdict yet: amber Pending; no review card without a review.
    assert 'data-met="pending"' in html and ">Pending</span>" in html.replace("</svg>", "") or "Pending" in html
    assert "has not been matched to a completed activity" in html and "not yet matched" in html.lower()
    assert "Coach review" not in html


@pytest.mark.parametrize("met, attr, text", [(True, "yes", "Purpose met"), (False, "no", "Not met")])
def test_purpose_verdict_and_coach_review(plan, met, attr, text):
    plan_service.apply_operations(PLAN_ID, [
        {"op": "update_workout", "workout_id": "w1-thu-bike", "fields": NOTES_FIELDS},
        {"op": "add_coach_review", "workout_id": "w1-thu-bike", "text": "Even power <b>throughout</b>.",
         "purpose_met": met}], "test", "review")
    html = _view("w1-thu-bike")["html"]
    assert f'data-met="{attr}"' in html and text in html
    assert "Coach review" in html and "Added via MCP" in html
    assert "Even power &lt;b&gt;throughout&lt;/b&gt;." in html      # escaped, never raw markup


def test_workout_without_notes_has_no_coach_cards(plan):
    html = _view("w1-mon-swim")["html"]
    assert "Coach notes" not in html and "Purpose" not in html.replace("Purposeful", "") and "Coach review" not in html


# ── Rouvy links ───────────────────────────────────────────────────────────────

ROUVY = {"workout": {"name": "Climbing Tempo", "url": "https://rouvy.com/workouts/2"},
         "routes": [{"name": "Grand Alpine Loop", "url": "https://rouvy.com/virtual-routes/1",
                     "distanceKm": 109.5, "elevationM": 2979, "eta": "05:20:53"}]}


def _link(plan, wid, rouvy):
    plan_service.apply_operations(PLAN_ID, [{"op": "update_workout", "workout_id": wid, "fields": {"rouvy": rouvy}}],
                                  "test", "rouvy")


def test_rouvy_card_lists_workout_and_route_with_stats_on_one_line(plan):
    _link(plan, "w1-thu-bike", ROUVY)
    html = _view("w1-thu-bike")["html"]
    assert 'aria-label="Rouvy"' in html and html.count('class="wd-rlink"') == 2
    assert 'href="https://rouvy.com/workouts/2" target="_blank" rel="noopener noreferrer"' in html
    assert "Climbing Tempo" in html and "Grand Alpine Loop" in html
    # Distance, elevation gain and ETA share one strip, and only on the route.
    assert html.count('class="wd-rstats"') == 1
    assert "109.5 km" in html and "2,979 m" in html and "05:20:53" in html
    # The side column order: purpose and coach notes, then the Rouvy card.
    assert html.index("Coach notes") < html.index('aria-label="Rouvy"')


def test_rouvy_stats_are_optional(plan):
    _link(plan, "w1-thu-bike", {"routes": [{"name": "Hills", "url": "https://rouvy.com/r/9", "distanceKm": 62.3}]})
    html = _view("w1-thu-bike")["html"]
    assert "62.3 km" in html and "ETA" not in html.split("</style>")[-1] and "Elevation gain" not in html.split("</style>")[-1]


def test_ride_with_no_steps_says_to_ride_the_route(plan):
    plan_service.apply_operations(PLAN_ID, [{"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {
        "steps": None, "humanReadable": "Easy spin.", "rouvy": {"routes": ROUVY["routes"]}}}], "test", "no steps")
    html = _view("w1-thu-bike")["html"]
    assert 'aria-label="Plan"' in html and "Ride Grand Alpine Loop" in html
    # The stats show in the plan card as well as in the Rouvy card.
    assert html.count("109.5 km") == 2 and html.count("05:20:53") == 2
    assert "Easy spin." in html and "wd-plan-empty" not in html.split("</style>")[-1]


def test_ride_with_no_steps_and_no_route_asks_for_one(plan):
    plan_service.apply_operations(PLAN_ID, [{"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {
        "steps": None, "humanReadable": "Easy spin."}}], "test", "no steps")
    html = _view("w1-thu-bike")["html"]
    assert "No route linked yet." in html and 'data-wd-act="edit">Link a route</button>' in html
    assert 'aria-label="Rouvy"' not in html


def test_ride_with_steps_has_no_plan_card_and_other_sports_have_no_rouvy_ui(plan):
    html = _view("w1-thu-bike")["html"]
    assert 'aria-label="Plan"' not in html.split("</style>")[-1]
    for wid in ("w1-mon-swim", "w1-tue-run", "w1-tue-strength"):
        out = _view(wid)["html"].split("</style>")[-1]
        assert 'aria-label="Plan"' not in out and 'aria-label="Rouvy"' not in out and "Link a route" not in out


def test_rouvy_links_in_stored_non_bike_workouts_are_not_shown(plan):
    # A hand-edited plan document can hold them; the view still ignores them.
    row = plan_service.require_plan(PLAN_ID)
    plan_doc.find_workout(row["plan"], "w1-tue-run")[2]["rouvy"] = ROUVY
    assert 'aria-label="Rouvy"' not in workout_detail.render(row, "w1-tue-run")["html"].split("</style>")[-1]


def test_one_column_order_and_rouvy_css():
    css = workout_detail.WD_CSS
    assert ".wd-main, .wd-side { display:contents; }" in css
    assert ".wd-purpose { order:1; } .wd-notes { order:2; }" in css and ".wd-rouvy { order:5; }" in css
    assert ".wd-rstats { flex:1 1 100%; display:flex; flex-wrap:nowrap;" in css


def test_plan_viewer_edit_form_has_the_rouvy_editor(plan):
    viewer = TestClient(training_plan.create_app()).get("/training-plan").text
    assert "function rouvyEditor(d)" in viewer and "(d.sport === 'bike' ? rouvyEditor(d) : '')" in viewer
    assert "rouvy: rvFields(d)" in viewer and "const RV_MAX_ROUTES = 2;" in viewer
    assert 'data-act="rv-open"' in viewer and 'data-act="rv-save"' in viewer and "data-rv-field" in viewer


# ── swipe-down-to-dismiss (issue 194) ──

def _run_sheet_drag(script):
    """Run SHEET_DRAG_JS under node against a tiny fake DOM; returns the printed JSON."""
    import json, shutil, subprocess
    if not shutil.which("node"):
        pytest.skip("node not available")
    prelude = (
        "const window = {}; const listeners = {};\n"
        "const root = { addEventListener: (t, f) => { listeners[t] = f; } };\n"
        "const handle = { closest: s => (s === '.h' ? handle : null), setPointerCapture(){}, releasePointerCapture(){} };\n"
        "const sheet = { style: {} }; let dismissed = 0;\n"
    )
    code = prelude + workout_detail.SHEET_DRAG_JS + (
        "\nwindow.sheetDrag.bind(root, '.h', { sheet: () => sheet, onDismiss: () => { dismissed++; } });\n"
        "function drag(dy, ms) {\n"
        "  listeners.pointerdown({ target: handle, pointerId: 1, pointerType: 'touch', clientY: 100, timeStamp: 0 });\n"
        "  listeners.pointermove({ pointerId: 1, clientY: 100 + dy, timeStamp: ms });\n"
        "  const during = sheet.style.transform;\n"
        "  listeners.pointerup({ pointerId: 1, clientY: 100 + dy, timeStamp: ms });\n"
        "  return during;\n"
        "}\n" + script
    )
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_sheet_drag_follows_finger_and_dismisses_past_threshold():
    r = _run_sheet_drag(
        "const a = drag(120, 1000); const b = drag(40, 1000);\n"
        "const c = drag(40, 40);            // short but a fast flick\n"
        "const up = drag(-60, 1000);        // upward never lifts the sheet above 0\n"
        "console.log(JSON.stringify({ a, b, c, up, dismissed, transform: sheet.style.transform }));"
    )
    assert r["a"] == "translateY(120px)"
    assert r["up"] == "translateY(0px)"
    assert r["dismissed"] == 2          # the 120px drag and the 40px flick, not the slow 40px or the upward one
    assert r["transform"] == ""         # always handed back to CSS


def test_sheet_drag_short_slow_drag_snaps_back():
    r = _run_sheet_drag(
        "drag(60, 1000);\n"
        "console.log(JSON.stringify({ dismissed, transition: sheet.style.transition, transform: sheet.style.transform,"
        " fn: [window.sheetDrag.shouldDismiss(91, 0), window.sheetDrag.shouldDismiss(89, 0), window.sheetDrag.shouldDismiss(30, 1)] }));"
    )
    assert r["dismissed"] == 0 and r["transform"] == "" and "transform" in r["transition"]
    assert r["fn"] == [True, False, True]


def test_swipe_handlers_are_bound_to_the_right_targets(plan):
    modal = dashboard._ACTIVITY_MODAL_JS
    assert "window.sheetDrag.bind(modal, '.activity-modal-draghandle'" in modal
    assert "onDismiss: window.closeActivityModal" in modal
    assert "querySelector('.activity-modal-handle')" not in modal and "touchstart" not in modal
    # The detail panel binds the grabber to its existing close; the editor to its cancel.
    assert "window.sheetDrag.bind(overlay, '.wd-grab'" in workout_detail.WD_JS and "onDismiss: close }" in workout_detail.WD_JS
    viewer = (Path(training_plan.__file__).parent / "assets" / "plan-viewer.html").read_text()
    assert "'.we-overlay .wd-grab'" in viewer and "onDismiss: cancelEdit" in viewer
    assert "if (a === 'cancel-edit') return cancelEdit();" in viewer
    # The helper is on both pages, ahead of the code that binds to it.
    page = dashboard.render_dashboard_html({"date": "2026-09-17", "plan": None})
    assert page.index("window.sheetDrag = {") < page.index("window.sheetDrag.bind(modal")
    assert "window.sheetDrag = {" in TestClient(training_plan.create_app()).get("/training-plan").text


# ── shoe ──────────────────────────────────────────────────────────────────────

def test_shoe_persists_through_amend_and_shows_above_purpose(plan):
    plan_service.apply_operations(PLAN_ID, [{"op": "update_workout", "workout_id": "w1-thu-bike", "fields": {
        **NOTES_FIELDS, "shoe": "Novablast 5 (alt: EVO <SL>)"}}], "test", "shoe")
    stored = plan_doc.find_workout(plan_service.require_plan(PLAN_ID)["plan"], "w1-thu-bike")[2]
    assert stored["shoe"] == "Novablast 5 (alt: EVO <SL>)"
    html = _view("w1-thu-bike")["html"]
    assert 'aria-label="Shoe"' in html and "Novablast 5 (alt: EVO &lt;SL&gt;)" in html
    assert html.index('aria-label="Shoe"') < html.index('aria-label="Purpose"') < html.index('aria-label="Coach notes"')
    view = plan_service._workout_view(stored, {"date": "2026-09-17"}, {}, False)
    assert view["shoe"] == "Novablast 5 (alt: EVO <SL>)"


def test_workout_without_shoe_is_unchanged(plan):
    stored = plan_doc.find_workout(plan_service.require_plan(PLAN_ID)["plan"], "w1-thu-bike")[2]
    assert "shoe" not in stored
    assert "Shoe" not in _view("w1-thu-bike")["html"].replace("Shoe-", "")
    assert "shoe" not in plan_service._workout_view(stored, {"date": "2026-09-17"}, {}, True)
