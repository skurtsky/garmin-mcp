# tests/test_health.py
import pytest

import tools.health as health
from tools.health import (
    get_sleep,
    get_daily_readiness,
    get_daily_health,
    get_training_status,
    get_training_readiness,
)


def test_get_sleep_awake_pct_matches_awake_time(monkeypatch):
    """issue #83: Awake always showed 0% because awake_pct was never computed.

    Percentages are of total time in bed (asleep + awake) so Deep/Light/REM/
    Awake all share the same base and their hours add up to what's shown.
    """
    class FakeClient:
        def get_sleep_data(self, date):
            return {
                "dailySleepDTO": {
                    "calendarDate": date,
                    "sleepTimeSeconds": 5 * 3600,       # 5h asleep
                    "deepSleepSeconds": 1 * 3600,
                    "lightSleepSeconds": 3 * 3600,
                    "remSleepSeconds": 1 * 3600,
                    "awakeSleepSeconds": 1 * 3600,       # 1h awake, per the issue
                    "sleepScores": {}, "sleepNeed": {},
                },
                "restingHeartRate": None,
            }

    monkeypatch.setattr(health, "get_client", lambda: FakeClient())
    result = health.get_sleep("2026-08-01")

    assert result["awake_hrs"] == 1.0
    assert result["awake_pct"] > 0
    # 1h awake out of 6h total time in bed
    assert result["awake_pct"] == pytest.approx(100 / 6, abs=0.1)
    assert result["deep_pct"] + result["light_pct"] + result["rem_pct"] + result["awake_pct"] == pytest.approx(100, abs=0.2)

def test_get_daily_health_falls_back_to_user_summary_for_heart_rate(monkeypatch):
    """The dailyHeartRate feed can omit min/max HR for a day while the daily
    user summary still has them — get_daily_health must not return None."""
    class FakeClient:
        def get_heart_rates(self, date):
            return {"restingHeartRate": 48, "maxHeartRate": None,
                    "lastSevenDaysAvgRestingHeartRate": 49}

        def get_user_summary(self, date):
            return {"restingHeartRate": 50, "minHeartRate": 44, "maxHeartRate": 171}

        def get_all_day_stress(self, date):
            return {}

        def get_body_battery(self, date):
            return []

        def get_respiration_data(self, date):
            return {}

    monkeypatch.setattr(health, "get_client", lambda: FakeClient())
    hr = health.get_daily_health("2026-04-16")["heart_rate"]

    assert hr == {"resting_hr": 48, "max_hr": 171, "min_hr": 44,
                  "seven_day_avg_resting_hr": 49}


def test_get_sleep_returns_dict(test_date):
    result = get_sleep(test_date)
    assert isinstance(result, dict)

def test_get_sleep_has_required_keys(test_date):
    result = get_sleep(test_date)
    expected = [
        'date', 'sleep_score', 'total_sleep_hrs', 'deep_sleep_hrs',
        'rem_sleep_hrs', 'awake_count', 'avg_hr', 'resting_hr',
        'avg_hrv', 'hrv_status', 'body_battery_change'
    ]
    for key in expected:
        assert key in result, f"Missing key: {key}"

def test_get_sleep_values_are_reasonable(test_date):
    result = get_sleep(test_date)
    assert 0 < result['total_sleep_hrs'] < 14
    assert 0 <= result['deep_pct'] <= 100
    assert 0 <= result['rem_pct'] <= 100
    assert 0 <= result['light_pct'] <= 100
    assert 30 < result['avg_hr'] < 100

def test_get_daily_readiness_returns_dict(test_date):
    result = get_daily_readiness(test_date)
    assert isinstance(result, dict)

def test_get_daily_readiness_has_required_keys(test_date):
    result = get_daily_readiness(test_date)
    assert 'date' in result
    assert 'hrv' in result
    assert 'body_battery' in result
    assert 'daily_stats' in result

def test_get_daily_readiness_hrv_is_reasonable(test_date):
    result = get_daily_readiness(test_date)
    hrv = result['hrv']
    assert hrv['last_night_avg'] is not None
    assert 20 < hrv['last_night_avg'] < 120
    assert hrv['status'] in ('BALANCED', 'UNBALANCED', 'LOW', 'POOR')


def test_get_daily_readiness_body_battery_has_start_level_key(test_date):
    result = get_daily_readiness(test_date)
    bb = result['body_battery']
    # keys must exist; values may be None if Garmin doesn't provide them
    assert 'start_level' in bb
    assert 'current_level' in bb
    assert 'highest' in bb

def test_get_daily_readiness_has_daily_stats(test_date):
    result = get_daily_readiness(test_date)
    assert 'daily_stats' in result
    stats = result['daily_stats']
    assert 'resting_hr' in stats
    assert 'avg_stress' in stats

def test_get_training_readiness_returns_dict(test_date):
    result = get_training_readiness(test_date)
    assert isinstance(result, dict)

def test_get_training_readiness_has_required_keys(test_date):
    result = get_training_readiness(test_date)
    assert 'date' in result
    assert 'readiness' in result
    assert 'morning' in result
    readiness = result['readiness']
    for key in ('score', 'level', 'feedback_long', 'feedback_short'):
        assert key in readiness, f"Missing readiness key: {key}"

def test_get_training_readiness_score_in_range(test_date):
    result = get_training_readiness(test_date)
    score = result['readiness'].get('score')
    if score is not None:
        assert 0 <= score <= 100

def test_get_training_status_returns_dict(test_date):
    result = get_training_status(test_date)
    assert isinstance(result, dict)

def test_get_training_status_has_required_keys(test_date):
    result = get_training_status(test_date)
    for key in ('acwr', 'load_balance', 'status', 'vo2max'):
        assert key in result, f"Missing key: {key}"

def test_get_training_status_acwr_is_reasonable(test_date):
    result = get_training_status(test_date)
    assert result['acwr'] is not None
    assert 0 < result['acwr'] < 3

def test_get_daily_health_returns_dict(test_date):
    result = get_daily_health(test_date)
    assert isinstance(result, dict)

def test_get_daily_health_has_required_keys(test_date):
    result = get_daily_health(test_date)
    for key in ('date', 'heart_rate', 'stress', 'body_battery', 'respiration'):
        assert key in result, f"Missing key: {key}"

def test_get_daily_health_heart_rate_is_reasonable(test_date):
    result = get_daily_health(test_date)
    hr = result['heart_rate']
    for key in ('resting_hr', 'max_hr', 'min_hr', 'seven_day_avg_resting_hr'):
        assert key in hr, f"Missing heart_rate key: {key}"
    assert 30 < hr['resting_hr'] < 100
    assert hr['min_hr'] <= hr['resting_hr'] <= hr['max_hr']

def test_get_daily_health_stress_is_reasonable(test_date):
    result = get_daily_health(test_date)
    stress = result['stress']
    for key in ('avg_stress', 'max_stress', 'rest_stress_mins',
                'low_stress_mins', 'medium_stress_mins', 'high_stress_mins'):
        assert key in stress, f"Missing stress key: {key}"
    assert 0 <= stress['avg_stress'] <= 100
    assert 0 <= stress['max_stress'] <= 100

def test_get_daily_health_body_battery_has_keys(test_date):
    result = get_daily_health(test_date)
    bb = result['body_battery']
    assert 'charged' in bb
    assert 'drained' in bb

def test_get_daily_health_respiration_is_reasonable(test_date):
    result = get_daily_health(test_date)
    resp = result['respiration']
    for key in ('avg_waking', 'avg_sleep', 'highest', 'lowest'):
        assert key in resp, f"Missing respiration key: {key}"
    assert 5 < resp['avg_waking'] < 30


def _fake_sleep_client(dto_extra):
    class FakeClient:
        def get_sleep_data(self, date):
            return {"dailySleepDTO": {"calendarDate": date, **dto_extra}}
    return FakeClient()


def test_get_sleep_timestamps_parse(monkeypatch):
    # 2026-12-10T05:09:00 and 12:30:00 as epoch ms (local wall-clock encoded as UTC)
    dt = health.datetime(2026, 12, 10, 5, 9, tzinfo=health.timezone.utc)
    start_ms = int(dt.timestamp() * 1000)
    monkeypatch.setattr(health, "get_client", lambda: _fake_sleep_client({
        "sleepStartTimestampLocal": start_ms - 8 * 3600 * 1000,
        "sleepEndTimestampLocal": start_ms,
        "sleepStartTimestampGMT": start_ms,
        "sleepEndTimestampGMT": start_ms + 1000,
    }))
    r = health.get_sleep("2026-12-10")
    assert r["sleep_end_local"] == "2026-12-10T05:09:00"
    assert r["sleep_start_local"] == "2026-12-09T21:09:00"
    assert r["sleep_start_gmt"] == "2026-12-10T05:09:00Z"
    assert r["sleep_end_gmt"] == "2026-12-10T05:09:01Z"


def test_get_sleep_missing_or_invalid_timestamps_are_none(monkeypatch):
    monkeypatch.setattr(health, "get_client", lambda: _fake_sleep_client({
        "sleepStartTimestampLocal": "garbage",
    }))
    r = health.get_sleep("2026-12-10")
    for k in ("sleep_start_local", "sleep_end_local", "sleep_start_gmt", "sleep_end_gmt"):
        assert r[k] is None
