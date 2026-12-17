from types import SimpleNamespace
from typing import Any, cast

import pytest
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

from data.access_levels.actions import AuthAction
from data.access_levels.client import Client


@pytest.mark.parametrize(
    ('update', 'delete', 'paired', 'history', 'expected'),
    [
        (True, True, False, False, {'Edit', 'Replace', 'Delete'}),
        (False, False, False, False, set()),
        (False, False, False, True, {'Record'}),
        (True, True, True, False, {'Edit', 'Replace'}),
    ],
)
def test_player_row_actions(update, delete, paired, history, expected):
    player = SimpleNamespace(
        id=1,
        display_title='',
        paired_tournament=object() if paired else None,
        optional_single_tournament_player=SimpleNamespace(
            tournament=SimpleNamespace(id=1)
        ),
    )
    client = SimpleNamespace(
        can_update_player=lambda p: update and p is player,
        can_delete_player=lambda p: delete and p is player,
        can_update_players_history=lambda tournament_id: history,
    )

    def button(*args, **kwargs):
        return Markup(f'[{args[1]}]')

    def menu(*args, caller, **kwargs):
        label = f'[{args[0]}]' if args[0] != 'Actions' else ''
        return Markup(label) + caller()

    components = SimpleNamespace(
        modal_button=button,
        menu_button=menu,
        menu_item=menu,
        icon=lambda *args, **kwargs: '',
    )
    env = Environment(loader=FileSystemLoader('src/web/templates'))
    env.filters['compact_html'] = lambda value: value
    result = env.get_template('admin/players/table/row.html').render(
        player=player,
        client=client,
        components=components,
        admin_event=SimpleNamespace(uniq_id='test'),
        _=lambda value: value,
        url_for=lambda *args, **kwargs: '',
        visible_columns=[],
        index=1,
    )
    for action in ('Edit', 'Replace', 'Delete', 'Record'):
        assert (f'[{action}]' in result) == (action in expected)


@pytest.mark.parametrize(
    ('method', 'action'),
    [
        (Client.can_update_player, AuthAction.UPDATE_PLAYERS),
        (Client.can_delete_player, AuthAction.DELETE_PLAYERS),
    ],
)
def test_player_checks_delegate_to_scoped_authorization(method, action):
    player = object()
    client = SimpleNamespace(
        action_allowed_for_player=lambda a, p: a == action and p is player
    )
    assert method(client, player)
    assert not method(client, object())


def test_scoped_player_permissions_with_real_client():
    from data.account import Account
    from database.sqlite.event.event_store import StoredAccount, StoredPermission

    account = Account(
        StoredAccount(
            id=3,
            active=True,
            first_name='Test',
            last_name='Arbiter',
            stored_permissions=[
                StoredPermission(3, 'DEPUTY_CHIEF_ARBITRATION', [1]),
                StoredPermission(3, 'SECTOR_ARBITRATION', [2]),
            ],
        )
    )
    player_a = SimpleNamespace(
        id=1,
        full_name='Player A',
        display_title='',
        paired_tournament=None,
        optional_single_tournament_player=SimpleNamespace(
            tournament=SimpleNamespace(id=1)
        ),
    )
    player_b = SimpleNamespace(
        id=2,
        full_name='Player B',
        display_title='',
        paired_tournament=None,
        optional_single_tournament_player=SimpleNamespace(
            tournament=SimpleNamespace(id=2)
        ),
    )
    event = SimpleNamespace(
        tournaments_by_id={
            1: SimpleNamespace(tournament_players_by_id={1: player_a}),
            2: SimpleNamespace(tournament_players_by_id={2: player_b}),
        }
    )
    client = Client.__new__(Client)
    client.request = None
    client.host = '192.0.2.1'
    client.event = cast(Any, event)
    client.account = account
    assert client.can_update_players
    assert client.can_update_player(cast(Any, player_a))
    assert client.can_delete_player(cast(Any, player_a))
    assert not client.can_update_player(cast(Any, player_b))
    assert not client.can_delete_player(cast(Any, player_b))
    assert not client.can_update_player(cast(Any, SimpleNamespace(id=3)))

    from unittest.mock import patch

    from litestar.exceptions import PermissionDeniedException
    from web.guards import PlayerTournamentActionGuard

    guard = PlayerTournamentActionGuard(AuthAction.DELETE_PLAYERS)
    with patch('web.guards.RequestUtils.get_player', return_value=player_a):
        guard.authorize_client(client, cast(Any, None))
    with (
        patch('web.guards.RequestUtils.get_player', return_value=player_b),
        pytest.raises(PermissionDeniedException),
    ):
        guard.authorize_client(client, cast(Any, None))

    def button(*args, **kwargs):
        return Markup(f'[{args[1]}]')

    def menu(*args, caller, **kwargs):
        return Markup(f'[{args[0]}]') + caller()

    components = SimpleNamespace(
        modal_button=button,
        menu_button=menu,
        menu_item=menu,
        icon=lambda *args, **kwargs: '',
    )
    env = Environment(loader=FileSystemLoader('src/web/templates'))
    env.filters['compact_html'] = lambda value: value
    template = env.get_template('admin/players/table/row.html')
    for player, allowed in ((player_a, True), (player_b, False)):
        result = template.render(
            player=player,
            client=client,
            components=components,
            admin_event=SimpleNamespace(uniq_id='test'),
            _=lambda value: value,
            url_for=lambda *args, **kwargs: '',
            visible_columns=[],
            index=1,
        )
        for action in ('Edit', 'Replace', 'Delete'):
            assert (f'[{action}]' in result) == allowed


def test_delete_confirmation_uses_delete_player_guard():
    from web.controllers.admin.player_admin_controller import PlayerAdminController
    from web.guards import PlayerTournamentActionGuard

    handler = PlayerAdminController.htmx_admin_player_delete_modal
    assert any(
        isinstance(guard, PlayerTournamentActionGuard)
        and guard.action == AuthAction.DELETE_PLAYERS
        for guard in handler.guards or []
    )
