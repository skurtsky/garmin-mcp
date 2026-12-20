from unittest.mock import MagicMock, patch

import pytest

from tools.activities import set_activity_type

TYPES = [
    {"typeId": 17, "typeKey": "running", "parentTypeId": 1},
    {"typeId": 99, "typeKey": "bouldering", "parentTypeId": 42},
]


def _patched(client):
    return patch("tools.activities.get_client", return_value=client)


def _client():
    c = MagicMock()
    c.get_activity_types.return_value = TYPES
    c.get_activity.return_value = {
        "activityType": {"typeId": 99, "typeKey": "bouldering", "parentTypeId": 42}
    }
    return c


def test_set_type_success():
    c = _client()
    with _patched(c):
        r = set_activity_type(123, "bouldering")
    assert r == {
        "activity_id": 123,
        "type_key": "bouldering",
        "type_id": 99,
        "parent_type_id": 42,
        "updated": True,
    }
    c.set_activity_type.assert_called_once_with("123", 99, "bouldering", 42)


def test_set_type_case_insensitive_match():
    c = _client()
    with _patched(c):
        set_activity_type(123, "Bouldering")
    c.set_activity_type.assert_called_once_with("123", 99, "bouldering", 42)


def test_set_type_unknown_key():
    c = _client()
    with _patched(c):
        with pytest.raises(ValueError, match="Unknown activity type"):
            set_activity_type(123, "nonsense")
    c.set_activity_type.assert_not_called()


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_set_type_blank_key(blank):
    c = _client()
    with _patched(c):
        with pytest.raises(ValueError, match="type_key is empty"):
            set_activity_type(123, blank)
    c.get_activity_types.assert_not_called()
    c.set_activity_type.assert_not_called()


def test_set_type_404_maps_to_not_found():
    c = _client()
    c.set_activity_type.side_effect = Exception("HTTP 404 error")
    with _patched(c):
        with pytest.raises(ValueError, match="No activity found"):
            set_activity_type(123, "bouldering")


def test_set_type_generic_error():
    c = _client()
    c.set_activity_type.side_effect = Exception("boom")
    with _patched(c):
        with pytest.raises(ValueError, match="^Failed to set activity type"):
            set_activity_type(123, "bouldering")
