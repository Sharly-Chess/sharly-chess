import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from litestar.exceptions import PermissionDeniedException

from data.access_levels.actions import AuthAction
from utils.enum import Result
from web.guards import PlayerSetByeGuard, TournamentActionGuard


@pytest.mark.unit
def test_route_decorators_do_not_use_guard_keyword():
    root = Path(__file__).resolve().parents[2] / 'src'
    for path in root.rglob('*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call):
                        assert all(arg.arg != 'guard' for arg in decorator.keywords), str(path)


@pytest.mark.unit
@pytest.mark.parametrize('allowed', [True, False])
def test_player_bye_checks_the_players_tournament(allowed):
    player = SimpleNamespace(single_tournament=SimpleNamespace(id=42, name='B'))
    client = SimpleNamespace(
        action_allowed_for_tournament=Mock(return_value=allowed),
        account=SimpleNamespace(full_name='Test'),
    )
    with patch('web.guards.RequestUtils.get_player', return_value=player), patch(
        'web.guards.RequestUtils.get_result', return_value=Result.HALF_POINT_BYE
    ):
        if allowed:
            PlayerSetByeGuard().authorize_client(client, Mock())
        else:
            with pytest.raises(PermissionDeniedException):
                PlayerSetByeGuard().authorize_client(client, Mock())
    client.action_allowed_for_tournament.assert_called_once_with(AuthAction.SET_HPB, 42)


@pytest.mark.unit
@pytest.mark.parametrize('allowed', [True, False])
def test_tournament_check_in_guard_uses_requested_tournament(allowed):
    tournament = SimpleNamespace(id=42, name='B')
    client = SimpleNamespace(
        action_allowed_for_tournament=Mock(return_value=allowed),
        account=SimpleNamespace(full_name='Test'),
    )
    with patch('web.guards.RequestUtils.get_optional_tournament', return_value=tournament), patch(
        'web.guards.RequestUtils.get_tournament', return_value=tournament
    ):
        if allowed:
            TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS).authorize_client(client, Mock())
        else:
            with pytest.raises(PermissionDeniedException):
                TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS).authorize_client(client, Mock())
    client.action_allowed_for_tournament.assert_called_once_with(AuthAction.CHECK_IN_PLAYERS, 42)
