# tests/test_profile.py
from tools.profile import (
    get_athlete_profile,
    get_gear,
    get_activity_gear,
    _activity_gear_item,
)

def test_get_athlete_profile_returns_dict():
    """Profile should return a dict with expected keys."""
    profile = get_athlete_profile()
    assert isinstance(profile, dict)

def test_get_athlete_profile_has_required_keys():
    """Profile should contain all expected fields."""
    profile = get_athlete_profile()
    expected_keys = [
        'weight_kg', 'height_cm', 'vo2max_running', 'vo2max_cycling',
        'lactate_threshold_hr', 'lactate_threshold_pace', 'ftp',
        'resting_hr_7day_avg',
    ]
    for key in expected_keys:
        assert key in profile, f"Missing key: {key}"

def test_get_athlete_profile_weight_is_reasonable():
    """Weight should be a plausible value in kg."""
    profile = get_athlete_profile()
    assert profile['weight_kg'] is not None
    assert 30 < profile['weight_kg'] < 200

def test_get_athlete_profile_vo2max_is_reasonable():
    """VO2max keys must be present; values may be None (no recent activity) but must be plausible if set."""
    profile = get_athlete_profile()
    for key in ('vo2max_running', 'vo2max_cycling'):
        assert key in profile, f"Missing key: {key}"
        value = profile[key]
        if value is not None:
            assert 20 < value < 90, f"{key} out of range: {value}"

def test_get_athlete_profile_lt_pace_is_reasonable():
    """LT pace should be a plausible min/km value."""
    profile = get_athlete_profile()
    assert profile['lactate_threshold_pace'] is not None
    assert 3.0 < profile['lactate_threshold_pace'] < 8.0

def test_get_gear_returns_list():
    """Gear should return a list."""
    gear = get_gear()
    assert isinstance(gear, list)

def test_get_gear_items_have_required_keys():
    """Each gear item should have the expected fields."""
    gear = get_gear()
    if not gear:
        return  # account may have no registered gear
    expected = ['name', 'model', 'activity_type', 'status',
                'distance_km', 'total_activities', 'max_distance_km']
    for item in gear:
        for key in expected:
            assert key in item, f"Missing key: {key}"

def test_get_gear_distance_is_non_negative():
    """Reported distance should not be negative."""
    gear = get_gear()
    for item in gear:
        if item['distance_km'] is not None:
            assert item['distance_km'] >= 0


def test_activity_gear_item_shape():
    """Raw gear DTO should map to name/uuid/type/distance_km/lifespan_km."""
    item = _activity_gear_item(
        {
            'displayName': 'Nike Vaporfly 3', 'uuid': 'abc-123',
            'gearTypeName': 'Shoes', 'maximumMeters': 500000.0,
        },
        {'totalDistance': 423512.0},
    )
    assert item == {
        'name': 'Nike Vaporfly 3',
        'uuid': 'abc-123',
        'type': 'Shoes',
        'distance_km': 423.51,
        'lifespan_km': 500.0,
    }

def test_activity_gear_item_falls_back_to_make_model():
    """Gear without a custom display name should fall back to make/model."""
    item = _activity_gear_item({'customMakeModel': 'Canyon Ultimate'}, {})
    assert item['name'] == 'Canyon Ultimate'
    assert item['distance_km'] == 0

def test_get_activity_gear_returns_list(run_activity_id):
    """Activity gear should be a list, empty when nothing is assigned."""
    gear = get_activity_gear(run_activity_id)
    assert isinstance(gear, list)

def test_get_activity_gear_items_have_required_keys(run_activity_id):
    """Each activity gear item should carry the expected fields."""
    gear = get_activity_gear(run_activity_id)
    if not gear:
        return  # activity may have no gear assigned
    for item in gear:
        for key in ['name', 'uuid', 'type', 'distance_km']:
            assert key in item, f"Missing key: {key}"
        assert item['distance_km'] >= 0


def test_get_athlete_profile_ftp_is_populated():
    """FTP should be fetched from the cycling FTP endpoint (not null)."""
    profile = get_athlete_profile()
    assert profile['ftp'] is not None
    assert 50 < profile['ftp'] < 600, f"FTP {profile['ftp']} outside expected range"


def test_get_athlete_profile_resting_hr_7day_avg_is_reasonable():
    """7-day average resting HR should be a plausible value."""
    profile = get_athlete_profile()
    assert profile['resting_hr_7day_avg'] is not None
    assert 30 < profile['resting_hr_7day_avg'] < 100, (
        f"Resting HR 7-day avg {profile['resting_hr_7day_avg']} outside expected range"
    )


def test_resting_hr_falls_back_to_yesterday_when_today_has_none(monkeypatch):
    """Before the watch has a resting HR for today (early morning, or the
    server's date is ahead of the watch's) the profile uses yesterday's."""
    from datetime import date
    import tools.profile as profile_mod

    class _Client:
        def get_user_profile(self):
            return {"userData": {}}

        def get_cycling_ftp(self):
            return {}

        def get_user_summary(self, day):
            return {"lastSevenDaysAvgRestingHeartRate": 48 if day == "2026-09-27" else None}

    monkeypatch.setattr(profile_mod, "get_client", lambda: _Client())
    monkeypatch.setattr(profile_mod, "local_today", lambda: date(2026, 9, 28))
    assert profile_mod.get_athlete_profile()["resting_hr_7day_avg"] == 48


class _FakeGearClient:
    def __init__(self):
        self.calls = []

    def add_gear_to_activity(self, gear_uuid, activity_id):
        self.calls.append(('add', gear_uuid, activity_id))
        return {}

    def remove_gear_from_activity(self, gear_uuid, activity_id):
        self.calls.append(('remove', gear_uuid, activity_id))
        return {}


def test_set_activity_gear_calls_client(monkeypatch):
    from tools import profile
    fake = _FakeGearClient()
    monkeypatch.setattr(profile, 'get_client', lambda: fake)
    out = profile.set_activity_gear(123, 'uuid-1')
    assert fake.calls == [('add', 'uuid-1', 123)]
    assert out == {'activity_id': 123, 'gear_uuid': 'uuid-1', 'action': 'added'}


def test_remove_activity_gear_calls_client(monkeypatch):
    from tools import profile
    fake = _FakeGearClient()
    monkeypatch.setattr(profile, 'get_client', lambda: fake)
    out = profile.remove_activity_gear(123, 'uuid-1')
    assert fake.calls == [('remove', 'uuid-1', 123)]
    assert out['action'] == 'removed'
