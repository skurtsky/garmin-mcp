"""The plan viewer is static HTML, so the month view is guarded by checking
the template: its hooks, its CSS and the click-handler order."""

from pathlib import Path

VIEWER = Path(__file__).resolve().parent.parent / "tools" / "assets" / "plan-viewer.html"


def _html():
    return VIEWER.read_text(encoding="utf-8")


def test_month_view_hooks_present():
    html = _html()
    assert 'data-act="view-month"' in html
    assert 'data-act="view-week"' in html
    assert 'data-act="open-week"' in html
    assert ".month-chip" in html
    assert "pv-plan-view" in html


def test_chip_click_opens_workout_before_week():
    """A chip sits inside a day cell that has data-act, so [data-open] must be
    checked first or a chip would open the week instead of the workout."""
    html = _html()
    assert html.index("closest('[data-open]')") < html.index("closest('[data-act]')")


def test_open_week_works_on_archived_plans():
    html = _html()
    assert html.index("a === 'open-week'") < html.index("if (READ_ONLY) return;\n  if (a === 'validate')")


def test_month_toggle_hidden_below_desktop_width():
    assert "@media (max-width: 899px) { .view-seg { display:none; } }" in _html()


def test_viewer_has_appearance_card_and_light_tokens():
    html = _html()
    assert "data-theme-pick" in html
    assert "html[data-theme=light]" in html
    assert html.index("data-theme-pick'") < html.index("if (READ_ONLY) return;\n  if (a === 'validate')")


def test_settings_are_grouped_into_categories_with_a_phone_drill_down():
    html = _html()
    for cat in ("'general'", "'training'", "'plan'", "'calendar'", "'about'"):
        assert cat in html.split("const SETTINGS_CATS", 1)[1].split("];", 1)[0]
    assert 'data-act="settings-cat"' in html and 'data-act="settings-back"' in html
    assert ".set-root .set-pane" in html          # phone: the list, then a page with a back arrow
    assert html.index("a === 'settings-cat'") < html.index("if (READ_ONLY) return;\n  if (a === 'validate')")


def test_paging_carries_on_into_the_neighboring_plans():
    """Past either end of a plan the week view opens the plan before / after
    it (server-supplied neighbors), and the month view shows their days."""
    html = _html()
    assert "const NEIGHBORS = SERVER.neighbors || {};" in html
    step = html.split("function stepWeek(delta) {", 1)[1].split("\n}", 1)[0]
    assert "NEIGHBORS.next" in step and "NEIGHBORS.prev" in step
    assert 'data-act="open-plan"' in html and "a === 'open-plan'" in html
    assert ".month-day.ghost" in html
    assert "get('week')" in html and "get('month')" in html


def test_future_plans_get_their_own_banner_and_stay_editable():
    html = _html()
    assert "const FUTURE = SERVER.status === 'future';" in html
    assert "const READ_ONLY = !!SERVER.readOnly;" in html   # the server says archived only
    assert "/activate" in html.split("function readOnlyBanner()", 1)[1].split("\n}", 1)[0]


def test_viewer_offers_the_threshold_carry_over_and_links_the_season():
    html = _html()
    assert "carryoverBanner() + '<div class=\"plan-head\">'" in html
    assert "a === 'carry-apply' || a === 'carry-dismiss'" in html
    assert "carryover: data.carryover || null" in html     # applyServer keeps it current
    assert "appLink('/training-plan/season')" in html


def test_a_week_link_opens_the_week_view_and_mode_picks_the_view():
    html = _html()
    assert "planView: initialView()," in html
    body = html.split("function initialView() {", 1)[1].split("\n}", 1)[0]
    assert "q.get('week') ? 'week' : storedPlanView()" in body
    assert "mode === 'week' || mode === 'month'" in body


def test_viewer_preloads_the_season_page_and_pdf_links_show_progress():
    html = _html()
    assert "rules.type = 'speculationrules'" in html and "appLink('/training-plan/season')" in html
    assert "'down', 'Download', true);" in html                # the Plan PDF card is a data-pdf link
    assert "document.prerendering" in html                     # a preloaded page leaves the stored view alone


def _run_viewer(call_js):
    """Run the week-brief / volume functions from the template under node."""
    import json, re, shutil, subprocess
    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = _html()
    grab = lambda pat: re.search(pat, src, re.S).group(0)
    js = "\n".join([
        grab(r"const KEY_ONLY_RATIO = .*?;"), grab(r"const KEY_ONLY_LABEL = .*?;"),
        grab(r"function keyOnlyTarget\(.*?\n}\n"),
        grab(r"function weekBriefHtml\(.*?\n}\n"), grab(r"function weekVolumeHtml\(.*?\n}\n"),
        "const esc=s=>String(s),workoutById=()=>null,phaseForWeek=()=>null,capitalize=s=>s;",
        "const SPORT_COLORS={rest:'#000'};",
        "const fmtDuration=m=>(Math.floor(m/60))+'h'+String(Math.round(m%60)).padStart(2,'0');",
        call_js,
    ])
    return json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout)


_WEEK4 = ("{weekNumber:4,targetHours:12.8,theme:'Build',keySessions:['Muscular Endurance Ride','Long Ride + Brick Run','12K Long Run'],"
          "sportTargets:{bike:{hours:7.05,sessions:4},run:{hours:2.3,sessions:4},swim:{hours:2.7,sessions:3}}}")


def test_key_workouts_only_week_shows_the_outline():
    out = _run_viewer(
        "const wk=%s; const wos=[{sport:'bike',durationMinutes:65}];"
        "const t=keyOnlyTarget(wk,65);"
        "console.log(JSON.stringify({t,brief:weekBriefHtml(wk,'',t),vol:weekVolumeHtml(wos,wk,t)}));" % _WEEK4)
    assert out["t"] == 12.8
    assert "12h48" in out["brief"] and "Key workouts only" in out["brief"]
    for k in ("Muscular Endurance Ride", "Long Ride + Brick Run", "12K Long Run"):
        assert k in out["brief"]
    assert "Target" in out["vol"] and "Swim" not in out["vol"] and "swim" in out["vol"].lower()
    assert "1h05" not in out["vol"]


def test_fully_planned_and_skeleton_weeks_are_unchanged():
    out = _run_viewer(
        "const wk=%s; const full=keyOnlyTarget(wk,12*60), skel=keyOnlyTarget(wk,0), none=keyOnlyTarget({weekNumber:1},60);"
        "const t=keyOnlyTarget(wk,12*60);"
        "console.log(JSON.stringify({full,skel,none,brief:weekBriefHtml(wk,'',t),"
        "vol:weekVolumeHtml([{sport:'run',durationMinutes:120}],wk,t)}));" % _WEEK4)
    assert out["full"] == 0 and out["skel"] == 0 and out["none"] == 0
    assert "Key workouts only" not in out["brief"] and "Target" not in out["brief"]
    assert "Target" not in out["vol"] and "run</td>" in out["vol"]
