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

def _run_month_header(plan_weeks, completed, skipped, month_key):
    """Run the viewer's real month helpers under node against a fake plan and
    return {stats, head, grid_hours}, or skip without node."""
    import json, re, shutil, subprocess
    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = _html()

    def fn(name):
        return re.search(r"function %s\(.*?\n}\n" % name, src, re.S).group(0)

    def line(name):
        return re.search(r"function %s\(.*" % name, src).group(0)
    js = "\n".join([
        "const PLAN=%s; const state=%s; const d=k=>new Date(+k.slice(0,4),+k.slice(5,7)-1,+k.slice(8,10));"
        % (json.dumps({"weeks": plan_weeks}),
           json.dumps({"planWeekNumber": 1, "completed": completed, "skipped": skipped})),
        line("pad2"), line("dateKey"), line("addDays"), fn("monthGrid"), fn("dayIndex"),
        line("weekByNumber"), fn("monthRowWeeks"), fn("monthStats"), line("isSkipped"),
        "const rows=monthRowWeeks(%s).filter(Boolean);" % json.dumps(month_key),
        "const gridMins=rows.reduce((s,w)=>s+w.days.flatMap(x=>x.workouts).filter(x=>x.sport!=='rest')"
        ".reduce((a,x)=>a+x.durationMinutes,0),0);",
        "console.log(JSON.stringify({stats:monthStats(%s),gridMins,gridWeeks:rows.map(w=>w.weekNumber)}));"
        % json.dumps(month_key),
    ])
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _fake_weeks():
    """Four Monday-first weeks spanning Oct 26 - Nov 22 2026 plus W5 (Nov 23-29)
    and W6 (Nov 30 - Dec 6): partial weeks at both ends of November."""
    import datetime
    weeks = []
    start = datetime.date(2026, 10, 26)
    for n in range(1, 7):
        days = []
        for i in range(7):
            dt = start + datetime.timedelta(days=7 * (n - 1) + i)
            wos = [{"id": "w%d-%d" % (n, i), "sport": "run", "durationMinutes": 60}] if i < 3 else \
                  [{"id": "w%d-%d-rest" % (n, i), "sport": "rest"}]
            days.append({"date": dt.isoformat(), "workouts": wos})
        weeks.append({"weekNumber": n, "startDate": days[0]["date"], "endDate": days[-1]["date"], "days": days})
    return weeks


def test_month_header_totals_equal_the_sum_of_the_weeks_shown():
    out = _run_month_header(_fake_weeks(), {"w1-0": True, "w2-0": True}, {"w3-1": "manual", "w2-0": "auto"}, "2026-11")
    st = out["stats"]
    # November's grid shows W1 (Oct 26 start) through W6 (Nov 30 start): 6 whole weeks
    assert out["gridWeeks"] == [1, 2, 3, 4, 5, 6] and st["weeks"] == out["gridWeeks"]
    assert st["min"] == out["gridMins"] == 6 * 3 * 60          # not just the days dated in November
    assert st["n"] == 18
    assert st["done"] == 2 and st["skipped"] == 1               # a done workout is never also skipped


def test_month_header_and_progress_carry_scope_labels():
    html = _html()
    head = html.split("const monthHeadHtml = () => {", 1)[1].split("\n  };", 1)[0]
    assert "This month:" in head
    assert "monthStats(state.monthKey)" in head
    assert "'Plan to date: '" in html.split("function planTab() {", 1)[1]


def test_this_week_button_reaches_today_in_another_plan():
    """Outside the viewed plan the today button opens the plan holding today
    (server-supplied SERVER.todayPlan) at today's week or month; it is only
    disabled when no plan holds today (#205)."""
    html = _html()
    elsewhere = html.split("function todayElsewhere() {", 1)[1].split("\n}", 1)[0]
    assert "SERVER.todayPlan" in elsewhere and "!todayWeek()" in elsewhere
    go = html.split("function goToToday() {", 1)[1].split("\n}", 1)[0]
    assert "goToPlan(other, isMonth() ? { month: todayStr().slice(0, 7) } : { week: other.week })" in go
    assert "(atToday() || !(todayWeek() || todayElsewhere()) ? ' disabled' : '')" in html
    assert "'Today is outside this plan'" in html
    assert "if (a === 'go-today') return goToToday();" in html
