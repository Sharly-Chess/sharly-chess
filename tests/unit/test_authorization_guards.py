import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from typing import cast

from data.access_levels.client import Client

import pytest
from litestar.exceptions import PermissionDeniedException

from data.access_levels.actions import AuthAction
from utils.enum import Result
from web.guards import PlayerSetByeGuard, TeamSetByeGuard, TournamentActionGuard


@pytest.mark.unit
def test_route_decorators_do_not_use_guard_keyword():
    root = Path(__file__).resolve().parents[2] / 'src'
    for path in root.rglob('*.py'):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    if isinstance(decorator, ast.Call):
                        assert all(arg.arg != 'guard' for arg in decorator.keywords), (
                            str(path)
                        )


@pytest.mark.unit
@pytest.mark.parametrize('allowed', [True, False])
def test_player_bye_checks_the_players_tournament(allowed):
    player = SimpleNamespace(single_tournament=SimpleNamespace(id=42, name='B'))
    client = SimpleNamespace(
        action_allowed_for_tournament=Mock(return_value=allowed),
        account=SimpleNamespace(full_name='Test'),
    )
    with (
        patch('web.guards.RequestUtils.get_player', return_value=player),
    ):
        request = Mock(query_params={'result': str(Result.HALF_POINT_BYE.value)})
        if allowed:
            PlayerSetByeGuard().authorize_client(cast(Client, client), request)
        else:
            with pytest.raises(PermissionDeniedException):
                PlayerSetByeGuard().authorize_client(cast(Client, client), request)
    client.action_allowed_for_tournament.assert_called_once_with(AuthAction.SET_HPB, 42)


@pytest.mark.unit
@pytest.mark.parametrize('allowed', [True, False])
def test_tournament_check_in_guard_uses_requested_tournament(allowed):
    tournament = SimpleNamespace(id=42, name='B')
    client = SimpleNamespace(
        action_allowed_for_tournament=Mock(return_value=allowed),
        account=SimpleNamespace(full_name='Test'),
    )
    with (
        patch(
            'web.guards.RequestUtils.get_optional_tournament', return_value=tournament
        ),
        patch('web.guards.RequestUtils.get_tournament', return_value=tournament),
    ):
        if allowed:
            TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS).authorize_client(
                cast(Client, client), Mock()
            )
        else:
            with pytest.raises(PermissionDeniedException):
                TournamentActionGuard(AuthAction.CHECK_IN_PLAYERS).authorize_client(
                    cast(Client, client), Mock()
                )
    client.action_allowed_for_tournament.assert_called_once_with(
        AuthAction.CHECK_IN_PLAYERS, 42
    )


@pytest.mark.unit
def test_import_overwrite_requires_delete_permission():
    from web.controllers.admin.player_admin_controller import PlayerAdminController

    client = Mock()
    client.action_allowed_for_tournament.side_effect = lambda action, tournament_id: (
        action == AuthAction.ADD_PLAYERS and tournament_id == 42
    )
    PlayerAdminController._authorize_player_import(client, 42, False)
    with pytest.raises(PermissionDeniedException):
        PlayerAdminController._authorize_player_import(client, 42, True)
    with pytest.raises(PermissionDeniedException):
        PlayerAdminController._authorize_player_import(client, 43, False)


@pytest.mark.unit
@pytest.mark.parametrize(
    'add_global,delete_global,overwrite,allowed',
    [
        (False, False, False, False),
        (True, False, False, True),
        (True, False, True, False),
        (True, True, True, True),
        (False, True, True, False),
    ],
)
def test_event_wide_import_requires_unrestricted_rights(
    add_global, delete_global, overwrite, allowed
):
    from web.controllers.admin.player_admin_controller import PlayerAdminController

    add_level, delete_level = object(), object()
    client = Mock()
    client.access_levels_by_action.return_value = {
        AuthAction.ADD_PLAYERS: [add_level],
        AuthAction.DELETE_PLAYERS: [delete_level],
    }
    client.permissions_by_access_level = {
        add_level: SimpleNamespace(tournament_ids=None if add_global else [42]),
        delete_level: SimpleNamespace(tournament_ids=None if delete_global else [42]),
    }
    client.action_allowed_without_tournament.side_effect = lambda action: (
        Client.action_allowed_without_tournament(client, action)
    )
    if allowed:
        PlayerAdminController._authorize_player_import(client, None, overwrite)
    else:
        with pytest.raises(PermissionDeniedException):
            PlayerAdminController._authorize_player_import(client, None, overwrite)


@pytest.mark.unit
@pytest.mark.parametrize('allowed', [True, False])
@pytest.mark.parametrize(
    'result,action',
    [
        (Result.ZERO_POINT_BYE, AuthAction.SET_ZPB),
        (Result.HALF_POINT_BYE, AuthAction.SET_HPB),
        (Result.FULL_POINT_BYE, AuthAction.SET_FPB),
        (Result.NO_RESULT, AuthAction.SET_ZPB),
    ],
)
def test_team_bye_checks_team_tournament(allowed, result, action):
    team = SimpleNamespace(tournament=SimpleNamespace(id=42, name='B'))
    client = SimpleNamespace(
        action_allowed_for_tournament=Mock(return_value=allowed),
        account=SimpleNamespace(full_name='Test'),
    )
    with (
        patch('web.guards.RequestUtils.get_team', return_value=team),
    ):
        request = Mock(query_params={'result': str(result.value)})
        if allowed:
            TeamSetByeGuard().authorize_client(cast(Client, client), request)
        else:
            with pytest.raises(PermissionDeniedException):
                TeamSetByeGuard().authorize_client(cast(Client, client), request)
    client.action_allowed_for_tournament.assert_called_once_with(action, 42)
