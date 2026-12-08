from unittest.mock import MagicMock, patch

import pytest

from tools.activities import rename_activity


def _patched(client):
    return patch("tools.activities.get_client", return_value=client)


def test_rename_success():
    c = MagicMock()
    with _patched(c):
        r = rename_activity(123, "Morning Run")
    assert r == {"activity_id": 123, "name": "Morning Run", "renamed": True}
    c.set_activity_name.assert_called_once_with("123", "Morning Run")


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_rename_blank_name(blank):
    c = MagicMock()
    with _patched(c):
        with pytest.raises(ValueError, match="name is empty"):
            rename_activity(123, blank)
    c.set_activity_name.assert_not_called()


def test_rename_404_maps_to_not_found():
    c = MagicMock()
    c.set_activity_name.side_effect = Exception("HTTP 404 error")
    with _patched(c):
        with pytest.raises(ValueError, match="No activity found"):
            rename_activity(123, "x")


def test_rename_generic_error():
    c = MagicMock()
    c.set_activity_name.side_effect = Exception("boom")
    with _patched(c):
        with pytest.raises(ValueError, match="^Failed to rename activity"):
            rename_activity(123, "x")
