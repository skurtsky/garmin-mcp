from unittest.mock import MagicMock, patch

from tools.health import add_body_composition, get_body_composition


def _patched(client):
    return patch("tools.health.get_client", return_value=client)


def test_get_passes_date_range_and_returns_data():
    data = {"dateWeightList": [{"weight": 72500}], "totalAverage": {}}
    c = MagicMock()
    c.get_body_composition.return_value = data
    with _patched(c):
        r = get_body_composition("2026-11-01", "2026-11-30")
    c.get_body_composition.assert_called_once_with("2026-11-01", "2026-11-30")
    assert r == data


def test_add_passes_weight_timestamp_and_provided_fields():
    c = MagicMock()
    c.add_body_composition.return_value = {"ok": True}
    with _patched(c):
        r = add_body_composition(
            "2026-10-01T07:30:00", 72.4, percent_fat=18.5, bmi=22.1,
            percent_hydration=55.0, muscle_mass_kg=33.3, bone_mass_kg=3.1,
        )
    c.add_body_composition.assert_called_once_with(
        "2026-10-01T07:30:00", 72.4, percent_fat=18.5, bmi=22.1,
        percent_hydration=55.0, muscle_mass=33.3, bone_mass=3.1,
    )
    assert r == {"ok": True}


def test_add_omits_none_fields():
    c = MagicMock()
    with _patched(c):
        add_body_composition("2026-10-01T07:30:00", 72.4, percent_fat=18.5)
    c.add_body_composition.assert_called_once_with(
        "2026-10-01T07:30:00", 72.4, percent_fat=18.5
    )


def test_add_weight_only_sends_no_optionals():
    c = MagicMock()
    with _patched(c):
        add_body_composition("2026-10-01T07:30:00", 72.4)
    c.add_body_composition.assert_called_once_with("2026-10-01T07:30:00", 72.4)


def test_add_preserves_past_timestamp_unchanged():
    c = MagicMock()
    ts = "2019-03-04T06:15:00"
    with _patched(c):
        add_body_composition(ts, 80.0, bmi=0.0)
    args, kwargs = c.add_body_composition.call_args
    assert args[0] == ts
    assert kwargs == {"bmi": 0.0}  # zero is provided, not None
