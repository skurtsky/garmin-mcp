# tests/test_training_status_page.py
"""Offline tests for the Training Status page (tools/training_status_page.py,
issue 197): the rendered sections, the day picker, the data fallbacks, the
/training-status route and the In Focus card link."""
from datetime import date, datetime, timedelta, timezone

import pytest

from tools import training_status_page as tsp

END = date(2026, 10, 15)


def _ts(**over):
    base = {"status": "MAINTAINING_1", "sport": "RUNNING", "acwr": 1.05, "acwr_status": "OPTIMAL",
            "load_balance": "AEROBIC_HIGH_SHORTAGE", "vo2max": {"running": 52.4, "cycling": 48},
            "acute_load": 640, "chronic_load": 600, "chronic_load_min": 480, "chronic_load_max": 780,
            "load_focus": {"anaerobic": {"load": 120, "min": 80, "max": 200},
                           "aerobic_high": {"load": 150, "min": 300, "max": 600},
                           "aerobic_low": {"load": 700, "min": 400, "max": 650}}}
    base.update(over)
    return base


def _day(i=0, ts=None):
    return {"ts": ts if ts is not None else {},
            "readiness": {"hrv": {"last_night_avg": 50 + i, "weekly_avg": 54, "status": "BALANCED",
                                  "baseline_low": 48, "baseline_high": 62}},
            "training": {"readiness": {"score": 74, "level": "MODERATE", "feedback_short": "RECOVERED_AND_READY",
                                       "acute_load": 500 + i * 5,
                                       "hrv_factor_percent": 92, "hrv_factor_feedback": "GOOD",
                                       "acwr_factor_percent": 80, "acwr_factor_feedback": "GOOD",
                                       "stress_history_factor_percent": 70, "stress_history_factor_feedback": "MODERATE",
                                       "recovery_time_factor_percent": 88, "recovery_time_factor_feedback": "GOOD",
                                       "sleep_history_factor_percent": 75, "sleep_history_factor_feedback": "GOOD",
                                       "sleep_score_factor_percent": 84, "sleep_score_factor_feedback": "GOOD"}}}


def _data(day="2026-10-15", ts=None):
    days = {(END - timedelta(days=i)).isoformat(): _day(27 - i) for i in range(28)}
    days[day] = _day(0, ts if ts is not None else _ts())
    return {"date": day, "today": "2026-10-15", "days": days, "athlete": {"vo2max_running": 50}}


def test_page_has_every_section_heading():
    page = tsp.render_training_status_html(_data(), token="abc")
    for heading in ("TRAINING STATUS", "Maintaining", "About training statuses", "Acute : chronic load",
                    "Acute training load", "Load focus", "What's driving readiness", ">HRV<", ">VO2max<"):
        assert heading in page, heading
    assert "<title>Training status · Ridgeline</title>" in page
    assert 'href="/dashboard?token=abc"' in page and "Back to Today" in page


def test_acwr_gauge_load_chart_and_focus_bars():
    page = tsp.render_training_status_html(_data())
    assert "1.05" in page and "Optimal 0.8&ndash;1.3" in page and 'class="ts-marker" style="left:52.5%"' in page
    assert page.count('class="ts-hit"') == 56                              # 28 days x (load, HRV)
    assert "Chronic (28-day average)" in page and "Optimal range" in page
    assert "High aerobic shortage" in page
    focus = page.split('data-sec="focus"', 1)[1].split("</section>", 1)[0]
    assert (focus.index('data-focus-bar="anaerobic"') < focus.index('data-focus-bar="aerobic_high"')
            < focus.index('data-focus-bar="aerobic_low"'))
    assert "In range" in focus and "Below range" in focus and "Above range" in focus


def test_readiness_contributors_hrv_and_vo2():
    page = tsp.render_training_status_html(_data())
    ready = page.split('data-sec="readiness"', 1)[1].split("</section>", 1)[0]
    for name in ("HRV", "Load ratio", "Stress history", "Recovery time", "Sleep history", "Last night"):
        assert name in ready
    assert "92%" in ready and "84%" in ready and ">74<" in ready
    assert 'data-vo2="running">52.4' in page and 'data-vo2="cycling">48' in page
    assert 'data-hrv-weekly>54' in page


def test_missing_new_fields_degrade_with_a_note():
    old = {"status": "PRODUCTIVE_2", "acwr": 1.4, "acwr_status": "HIGH", "load_balance": "BALANCED",
           "vo2max": {}, "sport": "RUNNING"}
    page = tsp.render_training_status_html(_data(ts=old))
    assert "weren't stored for this day" in page and "0.8&ndash;1.3&times; your 28-day average" in page
    assert 'data-vo2="running">50' in page                                   # athlete profile fallback


def test_day_picker_and_past_day_links():
    page = tsp.render_training_status_html(_data(day="2026-10-12"), token="abc")
    assert 'value="2026-10-12"' in page and 'max="2026-10-15"' in page
    assert "/training-status?token=abc&amp;date=2026-10-11" in page and "date=2026-10-13" in page
    assert "/dashboard?token=abc&amp;date=2026-10-12" in page              # Back to Today keeps the day
    today = tsp.render_training_status_html(_data())
    assert 'aria-label="Next day"' not in today


def test_day_parameter_is_clamped():
    t = date(2026, 10, 15)
    assert tsp._parse_day("2026-10-12", t) == date(2026, 10, 12)
    assert tsp._parse_day("2099-01-01", t) == t and tsp._parse_day("junk", t) == t
    assert tsp._parse_day("1999-01-01", t) == t - timedelta(days=365)


def test_build_honours_day_and_falls_back_to_live(monkeypatch):
    import db
    monkeypatch.setattr(db, "is_configured", lambda: False)
    monkeypatch.setattr(tsp, "_local_now", lambda: datetime(2026, 10, 15, 9, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(tsp, "_live_day", lambda iso: {"ts": {"status": "PEAKING", "acwr": 1.0}, "training": {}, "readiness": {}})
    data = tsp.build_training_status_data("2026-10-13")
    assert data["date"] == "2026-10-13" and data["days"]["2026-10-13"]["ts"]["status"] == "PEAKING"


def test_stored_days_come_from_the_database(monkeypatch):
    import db
    rows = [{"metric_date": END, "training_status_data": _ts(), "readiness_data": None, "training_data": {}}]
    monkeypatch.setattr(db, "is_configured", lambda: True)
    monkeypatch.setattr(db, "get_training_status_days", lambda s, e: rows)
    monkeypatch.setattr(db, "get_athlete_profile_from_db", lambda: {"vo2max_running": 50})
    monkeypatch.setattr(tsp, "_local_now", lambda: datetime(2026, 10, 15, 9, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(tsp, "_live_day", lambda iso: pytest.fail("stored day fetched live"))
    data = tsp.build_training_status_data(None)
    assert data["days"]["2026-10-15"]["ts"]["acute_load"] == 640 and data["athlete"]["vo2max_running"] == 50


def test_route_renders_200_with_day(monkeypatch):
    import db
    import server
    from starlette.testclient import TestClient
    monkeypatch.delenv("BEARER_TOKEN", raising=False)
    monkeypatch.setattr(server, "BEARER_TOKEN", None, raising=False)
    monkeypatch.setattr(db, "is_configured", lambda: False)
    monkeypatch.setattr(tsp, "_local_now", lambda: datetime(2026, 10, 15, 9, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(tsp, "_live_day", lambda iso: {"ts": _ts(), **{k: v for k, v in _day().items() if k != "ts"}})
    response = TestClient(server.build_asgi_app()).get("/training-status?date=2026-10-12")
    assert response.status_code == 200
    for heading in ("Acute : chronic load", "Acute training load", "Load focus", "What's driving readiness", "VO2max"):
        assert heading in response.text
    assert 'value="2026-10-12"' in response.text


def test_today_card_links_to_the_page():
    from tools import dashboard
    from tests.test_dashboard import SAMPLE
    page = dashboard.render_dashboard_html(SAMPLE, token="abc")
    assert '<a class="focus-card t-link" href="/training-status?token=abc" data-title="Training status"' in page
    past = dashboard.render_dashboard_html({**SAMPLE, "today": "2026-07-18", "date": "2026-07-12"}, token="abc")
    assert "/training-status?token=abc&amp;date=2026-07-12" in past


def _old_parser_ts():
    """A training_status_data row written by get_training_status before #197
    added the detail fields (what the un-updated sync job stores, #204)."""
    return {"date": "2026-10-15", "status": "PRODUCTIVE_2", "sport": "RUNNING", "acwr": 1.1,
            "acwr_status": "OPTIMAL", "load_balance": "AEROBIC_HIGH_SHORTAGE",
            "vo2max": {"running": 52.4, "cycling": None}}


def _stored(monkeypatch, ts):
    import db
    rows = [{"metric_date": END, "training_status_data": ts, "readiness_data": None, "training_data": {}}]
    monkeypatch.setattr(db, "is_configured", lambda: True)
    monkeypatch.setattr(db, "get_training_status_days", lambda s, e: rows)
    monkeypatch.setattr(db, "get_athlete_profile_from_db", lambda: {})
    monkeypatch.setattr(tsp, "_local_now", lambda: datetime(2026, 10, 15, 9, 0, tzinfo=timezone.utc))


def test_stored_row_without_load_focus_falls_back_to_live(monkeypatch):
    """#204: a stored row lacking load_focus must not blank the Load Focus bars."""
    _stored(monkeypatch, _old_parser_ts())
    monkeypatch.setattr(tsp, "_live_day", lambda iso: {"ts": _ts(), "training": {}, "readiness": {}})
    data = tsp.build_training_status_data(None)
    assert data["days"]["2026-10-15"]["ts"]["load_focus"]["aerobic_low"] == {"load": 700, "min": 400, "max": 650}
    page = tsp.render_training_status_html(data)
    assert 'data-focus-bar="anaerobic"' in page and "optimal 400&ndash;650" in page
    assert "weren't stored for this day" not in page


def test_stored_row_kept_when_live_fallback_fails(monkeypatch):
    _stored(monkeypatch, _old_parser_ts())
    monkeypatch.setattr(tsp, "_live_day", lambda iso: {"ts": {}, "training": {}, "readiness": {}})
    data = tsp.build_training_status_data(None)
    assert data["days"]["2026-10-15"]["ts"]["status"] == "PRODUCTIVE_2"


def test_load_focus_parsed_from_realistic_garmin_payload(monkeypatch):
    """get_training_status maps metricsTrainingLoadBalanceDTOMap[device] to
    load_focus with ranges (values from the live Dec 4, 2026 check)."""
    from tools import health
    raw = {"mostRecentTrainingStatus": {"latestTrainingStatusData": {"3442975663": {
               "trainingStatusFeedbackPhrase": "PRODUCTIVE_2", "sport": "RUNNING",
               "acuteTrainingLoadDTO": {"dailyAcuteChronicWorkloadRatio": 1.1}}}},
           "mostRecentTrainingLoadBalance": {"metricsTrainingLoadBalanceDTOMap": {"3442975663": {
               "trainingBalanceFeedbackPhrase": "AEROBIC_HIGH_SHORTAGE",
               "monthlyLoadAnaerobic": 170.55, "monthlyLoadAnaerobicTargetMin": 66, "monthlyLoadAnaerobicTargetMax": 267,
               "monthlyLoadAerobicHigh": 0.0, "monthlyLoadAerobicHighTargetMin": 400, "monthlyLoadAerobicHighTargetMax": 868,
               "monthlyLoadAerobicLow": 708.01, "monthlyLoadAerobicLowTargetMin": 400, "monthlyLoadAerobicLowTargetMax": 801}}}}

    class _Client:
        def get_training_status(self, d):
            return raw
    monkeypatch.setattr(health, "get_client", lambda: _Client())
    out = health.get_training_status("2026-12-04")
    assert out["load_balance"] == "AEROBIC_HIGH_SHORTAGE"
    assert out["load_focus"] == {"anaerobic": {"load": 170.55, "min": 66, "max": 267},
                                 "aerobic_high": {"load": 0.0, "min": 400, "max": 868},
                                 "aerobic_low": {"load": 708.01, "min": 400, "max": 801}}
