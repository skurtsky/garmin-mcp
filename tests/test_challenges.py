import pytest
from unittest.mock import MagicMock

import tools.challenges as challenges_mod

from tools.challenges import (
    get_active_goals,
    get_earned_badges,
    get_adhoc_challenges,
    get_historical_adhoc_challenges,
)


# ── GOALS ─────────────────────────────────────────────────────────────────────

def test_get_active_goals_returns_list():
    result = get_active_goals()
    assert isinstance(result, list)


def test_get_active_goals_rejects_invalid_type():
    with pytest.raises(ValueError):
        get_active_goals('bogus')


@pytest.mark.parametrize('goal_type', ['active', 'future', 'past'])
def test_get_active_goals_accepts_valid_types(goal_type):
    result = get_active_goals(goal_type)
    assert isinstance(result, list)


def test_get_active_goals_entries_have_required_keys():
    result = get_active_goals('past')  # past is most likely to be populated
    expected = ('id', 'goal_category', 'goal_type', 'goal_type_name',
                'target_value', 'current_value', 'progress_pct',
                'start_date', 'end_date', 'create_date')
    for goal in result:
        for key in expected:
            assert key in goal, f"Missing key: {key}"


def test_get_active_goals_progress_pct_non_negative():
    for goal_type in ('active', 'future', 'past'):
        for goal in get_active_goals(goal_type):
            if goal['progress_pct'] is not None:
                assert goal['progress_pct'] >= 0


# ── BADGES ────────────────────────────────────────────────────────────────────

def test_get_earned_badges_returns_list():
    result = get_earned_badges()
    assert isinstance(result, list)


def test_get_earned_badges_entries_have_required_keys():
    result = get_earned_badges()
    expected = ('id', 'name', 'key', 'category_id', 'difficulty_id',
                'points', 'earned_date', 'times_earned')
    for badge in result:
        for key in expected:
            assert key in badge, f"Missing key: {key}"


def test_get_earned_badges_points_non_negative():
    for badge in get_earned_badges():
        if badge['points'] is not None:
            assert badge['points'] >= 0


# ── ACTIVE (BADGE / VIRTUAL) CHALLENGES — mocked client ───────────────────────

BADGE = {
    'badgeChallengeName': 'July Gains', 'badgeKey': 'challenge_2026_07',
    'startDate': '2026-07-01', 'endDate': '2026-07-31',
    'badgeProgressValue': 25.0, 'badgeTargetValue': 100.0, 'badgePoints': 5,
    'userJoined': True, 'joinable': False,
}


def _client(badges=None, virtual=None):
    c = MagicMock()
    c.get_non_completed_badge_challenges.return_value = [] if badges is None else badges
    c.get_inprogress_virtual_challenges.return_value = [] if virtual is None else virtual
    return c


def test_adhoc_challenges_normalises_badge_challenges(monkeypatch):
    client = _client(badges=[BADGE])
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    result = get_adhoc_challenges(limit=50)
    client.get_non_completed_badge_challenges.assert_called_once_with(1, 50)
    assert result == [{
        'kind': 'badge', 'id': None, 'uuid': None, 'name': 'July Gains',
        'key': 'challenge_2026_07', 'start_date': '2026-07-01',
        'end_date': '2026-07-31', 'current_value': 25.0, 'target_value': 100.0,
        'progress_pct': 25.0, 'points': 5, 'user_joined': True, 'joinable': False,
    }]


def test_adhoc_challenges_includes_virtual(monkeypatch):
    client = _client(badges=[BADGE], virtual=[
        {'challengeName': 'Virtual Everest', 'startDate': 'a', 'endDate': 'b'}])
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    result = get_adhoc_challenges()
    assert [c['kind'] for c in result] == ['badge', 'virtual']
    assert result[1]['name'] == 'Virtual Everest'
    assert result[1]['progress_pct'] is None


def test_adhoc_challenges_accepts_dict_wrapper(monkeypatch):
    client = _client(badges={'badgeChallenges': [BADGE]})
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    assert get_adhoc_challenges()[0]['name'] == 'July Gains'


def test_adhoc_challenges_empty_is_empty_list(monkeypatch):
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: _client())
    assert get_adhoc_challenges() == []


def test_adhoc_challenges_none_response_is_empty_list(monkeypatch):
    client = _client()
    client.get_non_completed_badge_challenges.return_value = None
    client.get_inprogress_virtual_challenges.return_value = None
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    assert get_adhoc_challenges() == []


def test_adhoc_challenges_respects_limit(monkeypatch):
    client = _client(badges=[BADGE] * 3, virtual=[{'challengeName': 'v'}] * 3)
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    assert len(get_adhoc_challenges(limit=4)) == 4


def test_adhoc_challenges_propagates_client_errors(monkeypatch):
    client = _client()
    client.get_non_completed_badge_challenges.side_effect = RuntimeError('boom')
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    with pytest.raises(RuntimeError):
        get_adhoc_challenges()


# ── HISTORICAL AD-HOC (community) CHALLENGES ──────────────────────────────────

def test_historical_adhoc_challenges_still_normalises(monkeypatch):
    client = MagicMock()
    client.get_adhoc_challenges.return_value = {'adHocChallenges': [
        {'uuid': 'u1', 'adHocChallengeName': 'Club', 'players': [1, 2]}]}
    monkeypatch.setattr(challenges_mod, 'get_client', lambda: client)
    result = get_historical_adhoc_challenges(limit=7)
    client.get_adhoc_challenges.assert_called_once_with(0, 7)
    assert result[0]['name'] == 'Club' and result[0]['num_players'] == 2
