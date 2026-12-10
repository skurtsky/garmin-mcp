# tests/test_strength_ux.py
"""Issue 219: strength as one grouped model everywhere — the detail view, the
editor's preview (with quick edits), Today (compact blocks) and Garmin — and
the editor's preview-first strength tools. The editor's logic is run under
node from tools/assets/plan-viewer.html itself."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tests.plan_fakes import fake_db, sample_plan  # noqa: F401 — fixture
from tools import dashboard, plan_doc, plan_service, training_plan, workout_detail, workout_steps

PLAN = sample_plan()
VIEWER = Path(training_plan.__file__).parent / "assets" / "plan-viewer.html"


def ex(name, sets, reps=None, **kw):
    out = {"kind": "exercise", "exercise": name, "sets": sets, **kw}
    if reps is not None:
        out["reps"] = reps
    return out


def rest(s=None, **kw):
    return {"kind": "rest", **({"durationS": s} if s else {}), **kw}


# Shaped like the live Dec 10 Strength B: warm-ups, rests between exercises,
# and notes that restate the loads (one with a real cue after them).
STRENGTH_B = [
    ex("BARBELL_BACK_SQUAT", 2, 5, setWeightsLb=[45, 95], warmup=True, note="Bar, 95 lb"),            # 0
    rest(),                                                                                            # 1 internal (lap)
    ex("BARBELL_BACK_SQUAT", 3, 5, setWeightsLb=[105, 110, 115], restS=120, note="105 / 110 / 115 lb"),  # 2
    rest(120),                                                                                         # 3 transition
    ex("ROMANIAN_DEADLIFT", 1, 8, weightLb=65, warmup=True),                                           # 4
    ex("ROMANIAN_DEADLIFT", 4, 12, setWeightsLb=[120, 120, 120, 120], restS=90,
       note="120 lb — 2 reps in reserve"),                                                             # 5
    rest(90),                                                                                          # 6 transition
    ex("DUMBBELL_ROW", 3, 10, weightLb=40, restS=60, note="Slow and controlled"),                     # 7
    rest(60),                                                                                          # 8
    ex("WALKING_LUNGE", 2, 10, warmup=True),                                                           # 9
    ex("WALKING_LUNGE", 3, 12, weightLb=25, restS=60, note="25 lb"),                                   # 10
    rest(60),                                                                                          # 11
    ex("PLANK", 3, durationS=45, restS=30),                                                            # 12
    ex("CALF_RAISE", 2, 15, warmup=True),                                                              # 13
    ex("CALF_RAISE", 3, 15, setWeightsLb=[50, 50, 60], restS=45, note="Bar/65/90"),                    # 14
]


def _clean(steps):
    return workout_steps.clean_steps("strength", steps)


# ── the shared model ─────────────────────────────────────────────────────────

def test_flow_groups_an_exercise_and_keeps_every_step_index():
    flow = workout_steps.strength_flow(_clean(STRENGTH_B))
    kinds = [(f["kind"], f.get("name") or f["index"]) for f in flow]
    assert kinds == [("block", "Barbell Back Squat"), ("rest", 3), ("block", "Romanian Deadlift"), ("rest", 6),
                     ("block", "Dumbbell Row"), ("rest", 8), ("block", "Walking Lunge"), ("rest", 11),
                     ("block", "Plank"), ("block", "Calf Raise")]
    squat = flow[0]
    # warm-up, the lap rest between, working sets: one block, original indexes kept
    assert squat["indexes"] == [0, 1, 2] and [x["kind"] for x in squat["items"]] == ["sets", "rest", "sets"]
    assert [x["index"] for x in squat["items"]] == [0, 1, 2]
    assert squat["warm_sets"] == 2 and squat["work_sets"] == 3 and squat["n"] == 1
    assert squat["load"] == "105 – 115 lb"
    assert [b["n"] for b in flow if b["kind"] == "block"] == [1, 2, 3, 4, 5, 6]
    assert flow[-1]["indexes"] == [13, 14]


def test_summary_counts_and_plurals():
    model = workout_steps.strength_model(_clean(STRENGTH_B))
    assert model["summary"] == "6 exercises · 19 working sets · 7 warm-up sets"
    one = workout_steps.strength_model(_clean([ex("PUSH_UP", 1, 10, warmup=True), ex("PUSH_UP", 1, 12)]))
    assert one["summary"] == "1 exercise · 1 working set · 1 warm-up set"
    assert workout_steps.strength_model(_clean([ex("PLANK", 2, durationS=30)]))["summary"] == "1 exercise · 2 working sets"


def test_loads_come_from_the_data_and_equal_ones_collapse():
    assert workout_steps.load_text(ex("X", 4, 12, setWeightsLb=[120] * 4)) == "120 lb"
    assert workout_steps.load_text(ex("X", 3, 5, setWeightsKg=[60, 62.5, 65])) == "60 / 62.5 / 65 kg"
    assert workout_steps.load_text(ex("X", 3, 5)) == ""
    assert workout_steps.load_range([ex("X", 3, 5)]) == "Bodyweight"


@pytest.mark.parametrize("note, cue", [
    ("105 / 110 / 115 lb", ""),
    ("105–110–115 lb", ""),
    ("105, 110, 115", ""),
    ("Bar, 65, 90 lb", ""),
    ("Bar/65/90", ""),
    ("@ 120 lb", ""),
    ("120 lbs", ""),
    ("Loads: 60-65-70 kg", ""),
    ("2 reps in reserve", "2 reps in reserve"),
    ("Slow and controlled", "Slow and controlled"),
    ("105 / 110 / 115 lb — 2 reps in reserve", "2 reps in reserve"),
    ("120 lb. Slow and controlled", "Slow and controlled"),
    ("Pause at the bottom (105 / 110 / 115 lb)", "Pause at the bottom"),
    ("3 x 10 then hold", "3 x 10 then hold"),
])
def test_a_note_that_restates_loads_is_not_a_cue(note, cue):
    assert workout_steps.strength_cue(ex("X", 3, 5, setWeightsLb=[105, 110, 115], note=note)) == cue


def test_without_loads_in_the_data_the_note_is_the_load():
    assert workout_steps.strength_cue(ex("X", 3, 5, note="Bar/65/90")) == "Bar/65/90"


def test_canonical_text_version():
    text = workout_steps.strength_text(_clean(STRENGTH_B))
    lines = text.split("\n")
    assert lines[0] == "1. Barbell Back Squat — Warm-up 2 × 5 @ 45 / 95 lb; rest until lap; 3 × 5 @ 105 / 110 / 115 lb, rest 2:00"
    assert lines[1] == "Rest 2:00"
    assert lines[2] == "2. Romanian Deadlift — Warm-up 1 × 8 @ 65 lb; 4 × 12 @ 120 lb, rest 1:30 (2 reps in reserve)"
    assert "5. Plank — 3 × 0:45 hold, rest 0:30" in lines
    assert lines[-1] == "6. Calf Raise — Warm-up 2 × 15; 3 × 15 @ 50 / 50 / 60 lb, rest 0:45"
    assert workout_steps.strength_text(None) == ""
    assert "lb lb" not in text and "120 lb (120" not in text


def test_garmin_gets_loads_from_the_data_and_the_cue():
    _, out = workout_steps.to_garmin(PLAN, "strength", _clean(STRENGTH_B))
    squat = out[2]
    assert squat["set_weights_lb"] == [105, 110, 115] and squat["description"] == "105 / 110 / 115 lb"
    rdl = out[5]      # equal per-set loads: one weight, and only the cue in the description
    assert rdl["weight_lb"] == 120 and "set_weights_lb" not in rdl and rdl["description"] == "2 reps in reserve"
    assert out[7]["description"] == "Slow and controlled" and out[7]["weight_lb"] == 40
    assert "description" not in out[10]       # a note of "25 lb" on a 25 lb exercise says nothing new
    assert out[14]["description"] == "50 / 50 / 60 lb"
    from tools.workout import build_workout_payload
    build_workout_payload("Strength B", "strength_training", out)


def test_resolve_strength_is_the_grouped_model():
    r = workout_steps.resolve(PLAN, "strength", _clean(STRENGTH_B))
    assert r["graph"] is False and len(r["blocks"]) == 6 and r["summary"].startswith("6 exercises")
    assert workout_steps.resolve(PLAN, "strength", [{"kind": "exercise"}]) is not None   # unknown shapes don't crash
    assert workout_steps.resolve(PLAN, "strength", [{"kind": "exercise", "sets": "x"}]) is None


# ── detail view and editor preview ───────────────────────────────────────────

def test_detail_shows_cues_not_restated_loads():
    html = workout_detail._strength(_clean(STRENGTH_B))
    assert "6 exercises · 19 working sets · 7 warm-up sets" in html
    assert html.count('class="wd-cue"') == 2 and ">2 reps in reserve<" in html and ">Slow and controlled<" in html
    for stale in ("105 / 110 / 115 lb<", "Bar, 95 lb", "Bar/65/90", "120 lb —"):
        assert stale not in html
    assert html.count("Rest 2:00") == 1 and "Rest until lap" in html     # rests between exercises stay in the detail
    assert 'data-wd-ex="1"' in html and 'data-wd-ex="6"' in html
    assert "data-qe" not in html and "wd-extools" not in html            # read-only: no edit hooks


def test_preview_carries_edit_hooks_and_the_text(fake_db):
    r = workout_detail.preview(PLAN, "strength", STRENGTH_B)
    html = r["html"]
    assert r["text"] == workout_steps.strength_text(_clean(STRENGTH_B))
    assert 'data-qe-group="0,1,2"' in html and 'data-qe-group="13,14"' in html
    assert 'data-qe="load" data-qe-i="2" data-qe-set="2">115 lb<' in html
    assert 'data-qe="sets" data-qe-i="5">4 sets<' in html
    assert 'data-qe="reps" data-qe-i="5">12 reps<' in html and 'data-qe="hold" data-qe-i="12">0:45 hold<' in html
    assert 'data-qe="rest" data-qe-i="5">rest 1:30<' in html
    assert 'data-qe="restStep" data-qe-i="3">2:00<' in html and 'data-qe="restStep" data-qe-i="1">until lap<' in html
    assert html.count('data-qe-act="dup"') == 6 and html.count('data-qe-act="del"') == 6
    assert 'aria-label="Delete Romanian Deadlift"' in html


def test_detail_can_open_at_an_exercise():
    js = workout_detail.WD_JS
    assert "opts.exercise" in js and "classList.add('wd-hl')" in js and "opts.exercise = null;" in js
    assert ".wd-ex.wd-hl" in workout_detail.WD_CSS


# ── Today ─────────────────────────────────────────────────────────────────────

def _today_w(steps=STRENGTH_B, **kw):
    return {"id": "w-str", "sport": "strength", "type": "strength", "name": "Strength B", "durationMinutes": 60,
            "startTime": "17:30", "description": "Heavy lower, controlled tempo.", "tags": ["Strength", "Lower"],
            "completed": False, "garmin_blocker": None,
            "steps": workout_steps.resolve(PLAN, "strength", _clean(steps)), **kw}


def test_today_desktop_strength_is_compact_grouped_blocks():
    html = dashboard._desk_session_hero(_today_w(), None, None, "Today")
    assert "wg-bar" not in html and "td-hero-side" not in html and "td-tiles" not in html   # no graph column, no Type/Time tiles
    assert ">Strength B<" in html and "17:30 · 1h" in html and 'class="ts-intent"' in html
    assert 'data-plan-workout="w-str">Workout details<' in html and 'data-garmin-send="w-str"' in html
    assert html.index("Workout details") < html.index('class="ts-grid"')                 # actions sit in the header
    assert '<span class="td-ptag">Lower</span>' in html and ">Strength</span></div>" not in html   # tag repeating the sport goes
    assert '<div class="ts-summary">6 exercises · 19 working sets · 7 warm-up sets</div>' in html
    assert html.count('class="ts-ex"') == 6                                              # one block per exercise
    assert "ts-more" not in html                                                         # six fit: no Show all
    for stale in ("Bar, 95", "Bar/65/90", "120 lb —", ">25 lb<"):
        assert stale not in html
    assert html.count("105 / 110 / 115") == 1 and html.count("120 lb") == 1     # each load once, from the data
    assert "Rest 2:00" not in html and "Rest 1:30" not in html                           # no transition rests
    assert '<span class="ts-a">4 × 12</span><span class="ts-l">@ 120 lb</span>' in html  # equal loads collapsed
    assert "@ 105 / 110 / 115 lb" in html and ">2 reps in reserve<" in html and ">Slow and controlled<" in html
    assert '<span class="ts-a">2 × 10</span><span class="ts-l">Bodyweight</span>' in html
    assert 'data-plan-ex="3"' in html and 'aria-label="3. Dumbbell Row, 3 working sets. Open workout details"' in html


def test_today_desktop_bounds_more_than_six_exercises():
    steps = [ex(n, 3, 10) for n in ("PUSH_UP", "PLANK", "DEAD_BUG", "GLUTE_BRIDGE", "CALF_RAISE", "SIDE_PLANK", "WALKING_LUNGE", "DUMBBELL_ROW")]
    steps[1] = ex("PLANK", 3, durationS=30)
    steps[5] = ex("SIDE_PLANK", 3, durationS=30)
    html = dashboard._desk_session_hero(_today_w(steps), None, None, "Today")
    head, more = html.split('<div class="ts-more"')
    assert head.count('class="ts-ex"') == 6 and more.count('class="ts-ex"') == 2
    assert 'id="ts-d-w-str" hidden>' in more
    assert ('data-ts-toggle aria-controls="ts-d-w-str" aria-expanded="false" data-ts-open="Show less"'
            ' data-ts-closed="Show all 8 exercises">Show all 8 exercises</button>') in html


def test_today_mobile_card_summary_first_exercises_behind_a_toggle():
    html = dashboard._session_card(_today_w(), None)
    assert 'data-plan-workout="w-str" role="button"' in html                     # the card still opens the dialog
    assert ('<button type="button" class="ts-toggle" data-ts-toggle aria-controls="ts-m-w-str" aria-expanded="false">'
            '<span class="ts-sum">6 exercises · 19 working sets · 7 warm-up sets</span>') in html
    assert 'class="ts-list" id="ts-m-w-str" hidden>' in html and html.count('class="ts-ex"') == 6
    assert "Rest 2:00" not in html and "Bar/65/90" not in html


def test_today_toggles_dont_open_the_dialog_and_exercises_open_it_at_themselves():
    js = dashboard._ACTIVITY_MODAL_JS
    toggle, opener = js.index("closest('[data-ts-toggle]')"), js.index("var card = planWorkoutTarget(e);")
    assert toggle < opener                                   # handled (and returned) before the card's own click
    assert "box.hidden = !open;" in js and "tog.setAttribute('aria-expanded', String(open));" in js
    assert "window.openPlanWorkout(card.getAttribute('data-plan-workout'), card.getAttribute('data-plan-ex'));" in js
    assert "exercise: exercise || null," in js
    assert js.count("card.getAttribute('data-plan-ex')") == 2          # by click and by keyboard
    page = dashboard._CSS if hasattr(dashboard, "_CSS") else ""
    css = page or dashboard.render_dashboard_html({"date": "2026-09-17", "plan": None})
    assert ".ts-more[hidden], .ts-list[hidden] { display:none; }" in css and "@container (max-width: 620px)" in css


def test_today_endurance_hero_is_unchanged():
    bike = [{"kind": "warmup", "durationS": 600, "target": {"zone": "1-2"}},
            {"kind": "work", "durationS": 1200, "target": {"zone": "3"}}]
    w = {"id": "w1", "sport": "bike", "name": "Ride", "durationMinutes": 30, "completed": False, "garmin_blocker": None,
         "type": "endurance", "steps": workout_steps.resolve(PLAN, "bike", workout_steps.clean_steps("bike", bike))}
    html = dashboard._desk_session_hero(w, None, None, "Today")
    assert "wg-bar" in html and "td-hero-side" in html and "td-tiles" in html and "ts-ex" not in html
    assert "ts-mob" not in dashboard._session_card(w, None)


def test_today_from_the_plan_uses_the_grouped_model(fake_db):
    from tools import plan_today
    plan = {**PLAN}
    view = {"sport": "strength", "id": "x"}
    out = plan_today._with_details(plan, view, {"steps": _clean(STRENGTH_B), "humanReadable": "old"})
    assert out["steps"]["summary"].startswith("6 exercises") and out["garmin_blocker"] is None


# ── the editor, run under node ───────────────────────────────────────────────

_NODE = shutil.which("node")
_EDITOR_FUNCS = ["clockText", "clockSeconds", "stepToUI", "endsWithRest", "stepFromUI", "isRange", "stepsFromDraft",
                 "stepsKey", "loadNumbers", "fitLoads", "loadText", "resizeLoads", "setLoadAt", "newStep", "qeRaw",
                 "qeApply", "qeGroup", "previewFresh", "qeSelector", "qeOpen", "textSync", "textStale", "regenText",
                 "builderOpen", "openBuilderFor", "strengthRow", "stepBtns", "opts", "stepsBuilder", "editorAction",
                 "draftBase", "draftFor", "rouvyDraft", "workoutDistance", "noteHtml", "totalHtml", "qeGroupAction",
                 "newBlockId", "editStepField", "stepSlot", "stepAt"]
_STUBS = """
const STEP_SPORTS = ['run', 'bike', 'swim', 'strength'];
const FORM_FIELDS = [];
const QE_WORDS = { sets: 'sets', reps: 'reps', hold: 'hold', load: 'load', rest: 'rest', restStep: 'rest' };
const esc = s => String(s == null ? '' : s).replace(/"/g, '&quot;');
const icon = n => '<i ' + n + '>';
const state = { editDraft: null };
const calls = { render: 0, preview: 0, builder: 0, text: 0, note: 0 };
function render() { calls.render++; }
function schedulePreview() { calls.preview++; }
function paintBuilder() { calls.builder++; }
function paintText() { calls.text++; }
function paintNote() { calls.note++; }
function paintPreview() {}
function afterQuickEdit() { paintBuilder(); schedulePreview(true); }
function qeLabel() { return 'Edit'; }
function qeNote(text) { if (state.editDraft) state.editDraft.qeMsg = text ? { text } : null; }
const document = { querySelectorAll: () => [], querySelector: () => null, activeElement: null };
const out = {};
"""


def _viewer_fn(src, name):
    """A top-level function's source: its one line, or up to its closing brace."""
    m = re.search(r"^function %s\(.*$" % name, src, re.M)
    assert m, name
    line = m.group(0)
    if line.rstrip().endswith("}") and line.count("{") == line.count("}"):
        return line + "\n"
    return re.compile(r"^function %s\(.*?\n}\n" % name, re.S | re.M).search(src).group(0)


def _run_editor(script):
    if not _NODE:
        pytest.skip("node not installed")
    src = VIEWER.read_text()
    js = _STUBS + "\n".join(_viewer_fn(src, n) for n in _EDITOR_FUNCS) + "\n" + script + "\nconsole.log(JSON.stringify(out));"
    res = subprocess.run([_NODE, "-e", js], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


_B = json.dumps(STRENGTH_B)


def test_editor_single_load_becomes_per_set_and_back():
    out = _run_editor("""
      const u = stepToUI({kind:'exercise', exercise:'GOBLET_SQUAT', sets:4, reps:10, weightLb:120}, 'strength');
      const d = { sport:'strength', steps:[u] };
      out.r1 = qeApply(d, 'load', 0, 1, '125');
      out.load1 = u.load; out.step1 = stepFromUI(u, 'strength');
      out.r2 = qeApply(d, 'load', 0, 1, '120');           // back to the same as the others: one load again
      out.load2 = u.load; out.step2 = stepFromUI(u, 'strength');
      out.unit = qeApply(d, 'load', 0, 0, '50 kg');
      out.bad = qeApply(d, 'load', 0, 0, 'heavy'); out.neg = qeApply(d, 'load', 0, 0, '-5'); out.big = qeApply(d, 'load', 0, 0, '1001');
      out.empty = qeApply(d, 'load', 0, 0, '  ');
      out.after = u.load;
      const bw = stepToUI({kind:'exercise', exercise:'PUSH_UP', sets:3, reps:10}, 'strength');
      out.bwRaw = qeRaw({steps:[bw]}, 'load', 0, 1);
      out.bw = qeApply({steps:[bw]}, 'load', 0, 1, '20'); out.bwLoad = bw.load;
      out.lbs = qeApply(d, 'load', 0, 2, '130 lbs'); out.lbsLoad = u.load;
    """)
    assert out["r1"] == {"changed": True, "text": "125 lb"} and out["load1"] == "120, 125, 120, 120"
    assert out["step1"]["setWeightsLb"] == [120, 125, 120, 120] and "weightLb" not in out["step1"]
    assert out["load2"] == "120" and out["step2"]["weightLb"] == 120 and "setWeightsLb" not in out["step2"]
    assert out["unit"]["error"].startswith("This exercise is in lb")
    for k in ("bad", "neg", "big"):
        assert out[k]["error"].startswith("Load:")
    assert out["empty"] == {"changed": False} and out["after"] == "120"        # nothing invalid reached the draft
    assert out["bwRaw"] == "" and out["bw"]["changed"] and out["bwLoad"] == "20"   # bodyweight: every set takes it
    assert out["lbsLoad"] == "120, 120, 130, 120"


def test_editor_set_count_resizes_per_set_loads():
    out = _run_editor("""
      const u = stepToUI({kind:'exercise', exercise:'BARBELL_BACK_SQUAT', sets:3, reps:5, setWeightsLb:[105,110,115]}, 'strength');
      const d = { sport:'strength', steps:[u] };
      out.grow = qeApply(d, 'sets', 0, 0, '5'); out.grown = u.load;
      out.shrink = qeApply(d, 'sets', 0, 0, '2'); out.shrunk = u.load;
      out.bad = [qeApply(d, 'sets', 0, 0, '0'), qeApply(d, 'sets', 0, 0, '21'), qeApply(d, 'sets', 0, 0, '2.5')];
      out.sets = u.sets;
      const eq = stepToUI({kind:'exercise', exercise:'X', sets:2, reps:5, setWeightsLb:[100,110]}, 'strength');
      qeApply({steps:[eq]}, 'sets', 0, 0, '1'); out.one = eq.load;
      // the builder's own text: a list that doesn't match the sets is fitted when it's read
      out.fitted = stepFromUI({kind:'exercise', exercise:'X', sets:'4', mode:'reps', reps:'5', time:'', unit:'kg', load:'60, 65', rest:'', warmup:false, note:''}, 'strength');
      out.cut = stepFromUI({kind:'exercise', exercise:'X', sets:'2', mode:'reps', reps:'5', time:'', unit:'kg', load:'60, 65, 70', rest:'', warmup:false, note:''}, 'strength');
      out.same = stepFromUI({kind:'exercise', exercise:'X', sets:'3', mode:'reps', reps:'5', time:'', unit:'kg', load:'60, 60, 60', rest:'', warmup:false, note:''}, 'strength');
      out.typo = stepFromUI({kind:'exercise', exercise:'X', sets:'2', mode:'reps', reps:'5', time:'', unit:'kg', load:'60, x', rest:'', warmup:false, note:''}, 'strength');
      out.restNote = stepFromUI({kind:'rest', time:'2:00', note:'Walk it off'}, 'strength');
    """)
    assert out["grow"]["text"] == "5 sets" and out["grown"] == "105, 110, 115, 115, 115"
    assert out["shrunk"] == "105, 110" and out["sets"] == "2"
    assert all(r["error"].startswith("Sets:") for r in out["bad"])
    assert out["one"] == "100"
    assert out["fitted"]["setWeightsKg"] == [60, 65, 65, 65]
    assert out["cut"]["setWeightsKg"] == [60, 65]
    assert out["same"]["weightKg"] == 60 and "setWeightsKg" not in out["same"]
    assert out["typo"]["setWeightsKg"][1] is None          # still sent as typed, so the preview names it
    assert out["restNote"] == {"kind": "rest", "durationS": 120, "note": "Walk it off"}


def test_editor_reps_hold_and_rest_quick_edits_validate():
    out = _run_editor("""
      const d = { sport:'strength', steps:%s.map(s => stepToUI(s, 'strength')) };
      out.reps = qeApply(d, 'reps', 5, 0, '10'); out.badReps = qeApply(d, 'reps', 5, 0, '0');
      out.hold = qeApply(d, 'hold', 12, 0, '1:00'); out.holdS = qeApply(d, 'hold', 12, 0, '50');
      out.badHold = qeApply(d, 'hold', 12, 0, 'soon');
      out.rest = qeApply(d, 'rest', 5, 0, '2:30'); out.noRest = qeApply(d, 'rest', 7, 0, '0');
      out.restStep = qeApply(d, 'restStep', 3, 0, '3:00'); out.zeroStep = qeApply(d, 'restStep', 3, 0, '0');
      out.wrongKind = qeApply(d, 'reps', 3, 0, '5'); out.gone = qeApply(d, 'sets', 99, 0, '3');
      out.steps = stepsFromDraft(d);
    """ % _B)
    assert out["reps"] == {"changed": True, "text": "10 reps"} and out["badReps"]["error"].startswith("Reps:")
    assert out["hold"]["text"] == "1:00 hold" and out["holdS"]["text"] == "0:50 hold" and "error" in out["badHold"]
    assert out["rest"]["text"] == "rest 2:30" and out["noRest"]["text"] == "no rest"
    assert out["restStep"]["text"] == "3:00" and out["zeroStep"]["error"].startswith("Rest:")
    assert "changed" in out["wrongKind"]["error"] and "changed" in out["gone"]["error"]
    s = out["steps"]
    assert s[5]["reps"] == 10 and s[5]["restS"] == 150 and s[12]["durationS"] == 50 and s[7]["restS"] == 0
    assert s[3] == {"kind": "rest", "durationS": 180}


def test_editor_duplicate_and_delete_an_exercise():
    out = _run_editor("""
      const mk = () => ({ sport:'strength', steps:%s.map(s => stepToUI(s, 'strength')) });
      const names = d => d.steps.map(u => u.kind === 'rest' ? 'r' + (u.time || 'lap') : u.exercise.split(' ')[0] + (u.warmup ? 'W' : ''));
      let d = mk(); out.delMid = qeGroup(d, 'del', [4, 5]); out.afterDelMid = names(d);
      d = mk(); qeGroup(d, 'del', [0, 1, 2]); out.afterDelFirst = names(d);
      d = mk(); qeGroup(d, 'del', [13, 14]); out.afterDelLast = names(d);
      d = mk(); qeGroup(d, 'del', [12]); out.afterDelPlank = names(d);
      d = mk(); qeGroup(d, 'dup', [4, 5]); out.afterDup = names(d);
      d = mk(); qeGroup(d, 'dup', [13, 14]); out.afterDupLast = names(d);
      d = mk(); out.stale = qeGroup(d, 'del', [5, 6]); out.gap = qeGroup(d, 'del', [0, 2]);
      out.unchanged = names(d).length;
    """ % _B)
    assert out["delMid"]["done"] == "Deleted Romanian Deadlift."
    # [.., squat, r2:00, (rdl W, rdl), r1:30, row ..]: the rest that followed it goes, so two rests don't meet
    assert out["afterDelMid"][:5] == ["BarbellW", "rlap", "Barbell", "r2:00", "Dumbbell"]
    assert out["afterDelFirst"][:2] == ["RomanianW", "Romanian"]              # no workout that starts on a rest
    assert out["afterDelLast"][-2:] == ["r1:00", "Plank"]                    # a rest before it stays: an exercise follows it
    # between a rest and the next exercise: only its own step goes
    assert out["afterDelPlank"][-4:] == ["Walking", "r1:00", "CalfW", "Calf"] and len(out["afterDelPlank"]) == 14
    # duplicate goes after the rest that follows it, with a copy of that rest (or straight after the last one)
    assert out["afterDup"][4:10] == ["RomanianW", "Romanian", "r1:30", "RomanianW", "Romanian", "r1:30"]
    assert out["afterDupLast"][-4:] == ["CalfW", "Calf", "CalfW", "Calf"]
    assert "changed" in out["stale"]["error"] and "changed" in out["gap"]["error"] and out["unchanged"] == 15


def _dup_saved(steps, idxs):
    """Duplicate the exercise at idxs in the editor's draft, then take the
    steps it would save (stepFromUI) — the shape the plan stores."""
    out = _run_editor("""
      const d = { sport:'strength', steps:%s.map(s => stepToUI(s, 'strength')) };
      out.res = qeGroup(d, 'dup', %s);
      out.saved = stepsFromDraft(d);
    """ % (json.dumps(steps), json.dumps(idxs)))
    assert out["res"]["done"].startswith("Duplicated")
    return out["saved"]


def _blocks_after_reload(saved):
    """Through clean_steps (save), then the grouped model (detail / Today / text)."""
    return [(b["name"], b["indexes"]) for b in workout_steps.strength_model(_clean(saved))["blocks"]]


def test_a_duplicate_stays_its_own_block_with_a_rest_after_it():
    saved = _dup_saved(STRENGTH_B, [4, 5])          # RDL warm-up + working, a 1:30 rest after
    blocks = _blocks_after_reload(saved)
    assert blocks[1:4] == [("Romanian Deadlift", [4, 5]), ("Romanian Deadlift", [7, 8]), ("Dumbbell Row", [10])]
    assert saved[4]["block"] == saved[5]["block"] and saved[7]["block"] == saved[8]["block"]
    assert saved[4]["block"] != saved[7]["block"] and "block" not in saved[6]    # rests carry no id
    text = workout_steps.strength_text(_clean(saved))
    assert "2. Romanian Deadlift" in text and "3. Romanian Deadlift" in text


def test_a_duplicate_stays_its_own_block_without_a_rest_or_warm_up():
    steps = [ex("GOBLET_SQUAT", 3, 10, weightKg=16, restS=60), ex("PUSH_UP", 3, 12)]
    saved = _dup_saved(steps, [0])                  # working sets only, no rest after
    assert [x["exercise"] for x in saved] == ["GOBLET_SQUAT", "GOBLET_SQUAT", "PUSH_UP"]
    assert _blocks_after_reload(saved) == [("Goblet Squat", [0]), ("Goblet Squat", [1]), ("Push Up", [2])]
    w = {"id": "w", "sport": "strength", "name": "S", "completed": False, "garmin_blocker": None,
         "steps": workout_steps.resolve(PLAN, "strength", _clean(saved))}
    assert dashboard._desk_session_hero(w, None, None, "Today").count('class="ts-ex"') == 3
    assert workout_detail._strength(_clean(saved)).count('class="wd-ex"') == 3


def test_a_duplicate_of_the_last_exercise_stays_its_own_block():
    saved = _dup_saved(STRENGTH_B, [13, 14])
    blocks = _blocks_after_reload(saved)
    assert blocks[-2:] == [("Calf Raise", [13, 14]), ("Calf Raise", [15, 16])] and len(blocks) == 7
    # duplicating the copy again gives a third block, not a merge
    again = _dup_saved(saved, [15, 16])
    assert [n for n, _ in _blocks_after_reload(again)][-3:] == ["Calf Raise"] * 3


def test_block_ids_only_split_what_they_say_and_garmin_ignores_them():
    legacy = _clean(STRENGTH_B)
    assert all("block" not in x for x in legacy)
    assert len(workout_steps.strength_model(legacy)["blocks"]) == 6          # grouping without ids is unchanged
    # a step without an id still joins its neighbour (a row added in the builder)
    mixed = _clean([ex("GOBLET_SQUAT", 1, 8, warmup=True), rest(60), ex("GOBLET_SQUAT", 3, 8, block="a1"),
                    ex("GOBLET_SQUAT", 3, 8, block="b2")])
    assert [b["indexes"] for b in workout_steps.strength_model(mixed)["blocks"]] == [[0, 1, 2], [3]]
    _, out = workout_steps.to_garmin(PLAN, "strength", mixed)
    assert all("block" not in g for g in out)
    for bad in ("", "has space", "x" * 33, 7):
        with pytest.raises(plan_doc.PlanError, match="block must be"):
            _clean([ex("GOBLET_SQUAT", 1, 8, block=bad)])
    with pytest.raises(plan_doc.PlanError):
        _clean([{"kind": "rest", "durationS": 60, "block": "a1"}])           # only exercises take one


def test_renaming_a_row_in_the_builder_drops_its_block_id():
    out = _run_editor("""
      state.editDraft = { sport:'strength', steps:[stepToUI({kind:'exercise', exercise:'GOBLET_SQUAT', sets:3, reps:10, block:'b1'}, 'strength')] };
      out.loaded = state.editDraft.steps[0].block;
      editStepField({ getAttribute: k => ({ 'data-step':'0', 'data-sk':'sets' })[k], value:'4' }, false);
      out.kept = state.editDraft.steps[0].block;
      editStepField({ getAttribute: k => ({ 'data-step':'0', 'data-sk':'exercise' })[k], value:'Push Up' }, false);
      out.renamed = state.editDraft.steps[0].block; out.saved = stepFromUI(state.editDraft.steps[0], 'strength');
    """)
    assert out["loaded"] == "b1" and out["kept"] == "b1" and out["renamed"] == "" and "block" not in out["saved"]


def test_editor_new_exercise_inherits_the_unit_and_opens_the_builder():
    out = _run_editor("""
      state.editDraft = { sport:'strength', steps:[stepToUI({kind:'exercise', exercise:'GOBLET_SQUAT', sets:3, reps:10, weightLb:50}, 'strength'),
                                                    stepToUI({kind:'rest', durationS:60}, 'strength')], builderOpen:false };
      editorAction('add-exercise');
      out.unit = state.editDraft.steps[2].unit; out.open = state.editDraft.builderOpen;
      state.editDraft = { sport:'strength', steps:[], builderOpen:false };
      editorAction('add-exercise'); out.firstUnit = state.editDraft.steps[0].unit;
    """)
    assert out == {"unit": "lb", "open": True, "firstUnit": "kg"}


def test_editor_builder_is_closed_once_there_are_steps():
    out = _run_editor("""
      const withSteps = draftFor({ sport:'strength', name:'S', steps:%s }, '2026-12-10', 'edit');
      const empty = draftFor({ sport:'strength', name:'S' }, '2026-12-10', 'add');
      const run = draftFor({ sport:'run', name:'R', steps:[{kind:'work', durationS:60}] }, '2026-12-10', 'edit');
      out.closed = builderOpen(withSteps); out.empty = builderOpen(empty); out.run = builderOpen(run);
      const html = stepsBuilder(withSteps);
      out.hidden = /data-we-builder hidden><\\/div>/.test(html);
      out.addOutside = html.indexOf('data-we-act="add-exercise"') < html.indexOf('data-we-builder');
      out.toggle = /data-we-act="toggle-builder" aria-controls="we-builder" aria-expanded="false"/.test(html);
      out.emptyHtml = /data-we-builder><div class="we-steps"><\\/div>/.test(stepsBuilder(empty)) && !/toggle-builder/.test(stepsBuilder(empty));
      // an error that names a row opens it; any other error doesn't
      out.other = openBuilderFor(withSteps, 'Could not reach the server');
      out.named = openBuilderFor(withSteps, 'steps[4].exercise: Unknown exercise'); out.nowOpen = builderOpen(withSteps);
      out.openHtml = /data-we-builder><div class="we-steps">/.test(stepsBuilder(withSteps));
      out.twice = openBuilderFor(withSteps, 'steps[1].sets must be');
    """ % _B)
    assert out["closed"] is False and out["empty"] is True and out["run"] is True
    assert out["hidden"] and out["addOutside"] and out["toggle"] and out["emptyHtml"]
    assert out["other"] is False and out["named"] is True and out["nowOpen"] is True and out["openHtml"]
    assert out["twice"] is False      # already open: nothing to do (so no re-render)


def test_editor_text_follows_canonical_text_and_flags_hand_written():
    canon0 = workout_steps.strength_text(_clean(STRENGTH_B))
    out = _run_editor("""
      const C0 = %s;
      // 1. text that is the canonical text of the steps it came with follows the steps
      let d = draftFor({ sport:'strength', name:'S', steps:%s, humanReadable:C0 }, '2026-12-10', 'edit');
      const k0 = stepsKey(d);
      textSync(d, k0, C0); out.mode = d.textMode;
      qeApply(d, 'reps', 5, 0, '10'); const k1 = stepsKey(d);
      textSync(d, k1, 'NEW CANON'); out.auto = d.humanReadable; out.autoStale = textStale(d);
      // 2. hand-written text is left alone and flagged once the steps move on
      d = draftFor({ sport:'strength', name:'S', steps:%s, humanReadable:'Squats then RDLs, my way' }, '2026-12-10', 'edit');
      textSync(d, stepsKey(d), C0); out.manualMode = d.textMode; out.freshStale = textStale(d);
      qeApply(d, 'sets', 2, 0, '4');
      out.beforePreview = textStale(d);                                // nothing known about the new steps yet
      textSync(d, stepsKey(d), 'CANON 2'); out.kept = d.humanReadable; out.stale = textStale(d);
      out.total = totalHtml(d).includes('data-we-act="regen-text"');
      regenText(d); out.regen = d.humanReadable; out.regenMode = d.textMode; out.afterRegen = textStale(d);
      // 3. empty text fills in, but only once the steps change
      d = draftFor({ sport:'strength', name:'S', steps:%s }, '2026-12-10', 'edit');
      textSync(d, stepsKey(d), C0); out.emptyUntouched = d.humanReadable;
      qeApply(d, 'reps', 2, 0, '6'); textSync(d, stepsKey(d), 'CANON 3'); out.emptyFilled = d.humanReadable;
      // 4. edits made before the first check: a written text is never overwritten
      d = draftFor({ sport:'strength', name:'S', steps:%s, humanReadable:C0 }, '2026-12-10', 'edit');
      const firstKey = stepsKey(d); qeApply(d, 'reps', 2, 0, '6');
      textSync(d, stepsKey(d), 'CANON 4'); out.raceKept = d.humanReadable === C0; out.raceStale = textStale(d);
      textSync(d, firstKey, C0); out.raceMode = d.textMode;
      // 5. endurance has no canonical text
      d = draftFor({ sport:'run', name:'R', steps:[{kind:'work', durationS:60}], humanReadable:'x' }, '2026-12-10', 'edit');
      textSync(d, stepsKey(d), 'nope'); out.run = [d.humanReadable, d.textMode, textStale(d)];
    """ % (json.dumps(canon0), _B, _B, _B, _B))
    assert out["mode"] == "auto" and out["auto"] == "NEW CANON" and out["autoStale"] is False
    assert out["manualMode"] == "manual" and out["freshStale"] is False and out["beforePreview"] is False
    assert out["kept"] == "Squats then RDLs, my way" and out["stale"] is True and out["total"] is True
    assert out["regen"] == "CANON 2" and out["regenMode"] == "auto" and out["afterRegen"] is False
    assert out["emptyUntouched"] == "" and out["emptyFilled"] == "CANON 3"
    assert out["raceKept"] and out["raceStale"] is True and out["raceMode"] == "auto"
    assert out["run"] == ["x", None, False]


def test_editor_quick_edit_input_enter_escape_blur_and_invalid():
    """qeOpen against a tiny fake element: Enter / blur commit once, Escape
    cancels without closing the editor, an invalid value leaves the draft."""
    out = _run_editor("""
      function fakeEl(attrs, text) {
        const el = { attrs, html: text, classList: { add(){}, remove(){} }, focused: 0, input: null,
          getAttribute: k => attrs[k] == null ? null : String(attrs[k]), hasAttribute: k => k in attrs,
          querySelector: s => (s === 'input' ? el.input : null), focus() { el.focused++; } };
        Object.defineProperty(el, 'innerHTML', { get: () => el.html, set: v => {
          el.html = v;
          el.input = /we-qi/.test(v) ? { value: /value="([^"]*)"/.exec(v)[1], on: {}, addEventListener(t, f) { this.on[t] = f; }, focus() {}, select() {} } : null;
        } });
        Object.defineProperty(el, 'textContent', { get: () => el.html, set: v => { el.html = v; el.input = null; } });
        return el;
      }
      const key = e => Object.assign({ prevented: 0, stopped: 0, preventDefault() { this.prevented++; }, stopPropagation() { this.stopped++; } }, e);
      const d = state.editDraft = { sport:'strength', qe:true, steps:%s.map(s => stepToUI(s, 'strength')) };
      d.preview = { html:'x', error:'', key: stepsKey(d) };
      // Enter commits
      let el = fakeEl({ 'data-qe':'load', 'data-qe-i':2, 'data-qe-set':1 }, '110 lb');
      qeOpen(el); out.opened = el.input.value; const inp = el.input;
      el.input.value = '112.5'; const enter = key({ key:'Enter' }); el.input.on.keydown(enter);
      out.after = el.html; out.load = d.steps[2].load; out.enter = enter.prevented;
      out.builder = calls.builder; out.preview = calls.preview;
      // the blur that follows removing the input doesn't commit twice
      inp.on.blur(); out.builderAfterBlur = calls.builder;
      out.focused = el.focused;
      // Escape cancels and doesn't reach the editor's own Escape (which closes it)
      d.preview.key = stepsKey(d);
      el = fakeEl({ 'data-qe':'reps', 'data-qe-i':5 }, '12 reps');
      qeOpen(el); el.input.value = '99'; const escK = key({ key:"Escape" }); el.input.on.keydown(escK);
      out.escaped = [el.html, d.steps[5].reps, escK.stopped, escK.prevented];
      // blur commits; invalid leaves the draft and says why
      el = fakeEl({ 'data-qe':'sets', 'data-qe-i':5 }, '4 sets');
      qeOpen(el); el.input.value = '40'; el.input.on.blur();
      out.invalid = [el.html, d.steps[5].sets, d.qeMsg && d.qeMsg.text];
      // a preview that's behind the draft refuses edits (its indexes may be out of date)
      d.preview.key = 'old';
      el = fakeEl({ 'data-qe':'sets', 'data-qe-i':5 }, '4 sets'); qeOpen(el);
      out.stale = [el.input === null, d.qeMsg && d.qeMsg.text];
      out.calls = calls.builder;
    """ % _B)
    assert out["opened"] == "110"
    assert out["after"] == "112.5 lb" and out["load"] == "105, 112.5, 115" and out["enter"] == 1
    assert out["builder"] == 1 and out["preview"] == 1 and out["focused"] == 1 and out["builderAfterBlur"] == 1
    assert out["escaped"] == ["12 reps", "12", 1, 1]
    assert out["invalid"] == ["4 sets", "4", "Sets: a whole number from 1 to 20."]
    assert out["stale"][0] and out["stale"][1].startswith("Updating the preview")
    assert out["calls"] == 1                        # only the one good edit redrew the builder


def test_editor_wiring_and_header_name():
    src = VIEWER.read_text()
    # quick edit: toggle, double-click, keyboard, group buttons, Escape kept inside
    assert 'data-we-act="toggle-qe" aria-pressed="' in src and "addEventListener('dblclick'" in src
    assert "e.target.matches('[data-we-preview] [data-qe][tabindex]')" in src
    assert "closest('[data-we-preview] [data-qe-act]')" in src and "if (qv && state.editDraft.qe) return qeOpen(qv);" in src
    assert "el.tabIndex = 0; el.setAttribute('role', 'button');" in src
    # the name is edited in the header; the side form no longer repeats it
    assert ('<h2 class="wd-title" id="we-title"><input class="we-name" id="we-name" data-edit-field="name"' in src)
    assert "field('Name', 'name'" not in src and "t.textContent = e.target.value || 'New workout'" not in src
    # the preview redraw keeps scroll and an open quick edit
    assert "if (box.querySelector('.we-qi')) { d.previewDirty = true; return; }" in src
    # save: text caught up first; a step error opens the builder rather than an alert
    assert "return syncTextNow(d).then(() => {" in src and "openBuilderFor(d, String(err.message).slice(at))" in src
    # hand edits of the text mark it as written by hand
    assert "state.editDraft.textMode = 'manual';" in src


def test_preview_endpoint_returns_the_text(fake_db):
    fake_db.save_uploaded_training_plan("test-block-2026", plan_doc.normalize_plan(sample_plan()), "Uploaded")
    r = TestClient(training_plan.create_app()).post("/training-plan/api/steps/preview",
                                                     json={"sport": "strength", "steps": STRENGTH_B})
    assert r.status_code == 200 and r.json()["text"].startswith("1. Barbell Back Squat — Warm-up 2 × 5")
    assert 'data-qe-group="0,1,2"' in r.json()["html"]


def test_viewer_script_parses():
    if not _NODE:
        pytest.skip("node not installed")
    src = VIEWER.read_text()
    script = max(re.findall(r"<script(?![^>]*src)[^>]*>(.*?)</script>", src, re.S), key=len)
    res = subprocess.run([_NODE, "--check", "-"], input=script, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr


def _css_rules(css, selectors):
    out = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        for one in (x.strip() for x in sel.split(",")):
            if one in selectors:
                out[one] = out.get(one, "") + body
    return out


def test_today_strength_loads_cues_and_intent_are_never_truncated():
    css = dashboard.render_dashboard_html({"date": "2026-09-17", "plan": None})
    rules = _css_rules(css, {".ts-row", ".ts-k", ".ts-a", ".ts-l", ".ts-r", ".ts-cue", ".ts-intent", ".ts-ir"})
    assert {".ts-l", ".ts-cue", ".ts-intent", ".ts-row"} <= set(rules)
    for sel in (".ts-l", ".ts-cue", ".ts-intent", ".ts-row"):
        for bad in ("text-overflow", "overflow:hidden", "white-space:nowrap", "line-clamp"):
            assert bad not in rules[sel].replace(" ", ""), (sel, bad)
    assert "flex-wrap:wrap" in rules[".ts-row"].replace(" ", "")      # a long load list wraps, it isn't cut
    # The short kind label is the exception: WARM-UP stays intact rather than
    # breaking at its hyphen, while the flexible load beside it can still wrap.
    assert "white-space:nowrap" in rules[".ts-k"].replace(" ", "")
    basis = re.search(r"flex:\s*0\s+0\s+(\d+)px", rules[".ts-k"])
    assert basis and int(basis.group(1)) >= 62


def test_today_strength_renders_full_loads_cue_and_hold():
    many = ex("BARBELL_BACK_SQUAT", 8, 5, setWeightsLb=[45, 65, 85, 105, 125, 135, 145, 155])
    hold = ex("PLANK", 3, durationS=90)
    html = dashboard._desk_session_hero(_today_w([many, hold]), None, None, "Today")
    assert "@ 45 / 65 / 85 / 105 / 125 / 135 / 145 / 155" in html
    assert "3 \u00d7 1:30" in html and 'class="ts-intent"' in html and "Heavy lower, controlled tempo." in html
    full = dashboard._desk_session_hero(_today_w(), None, None, "Today")
    assert "@ 105 / 110 / 115 lb" in full and ">Slow and controlled<" in full
