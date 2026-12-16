from types import SimpleNamespace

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
        id=1, display_title='', paired_tournament=object() if paired else None,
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
        modal_button=button, menu_button=menu, menu_item=menu,
        icon=lambda *args, **kwargs: '',
    )
    env = Environment(loader=FileSystemLoader('src/web/templates'))
    env.filters['compact_html'] = lambda value: value
    result = env.get_template('admin/players/table/row.html').render(
        player=player, client=client, components=components,
        admin_event=SimpleNamespace(uniq_id='test'),
        _=lambda value: value, url_for=lambda *args, **kwargs: '',
        visible_columns=[], index=1,
    )
    for action in ('Edit', 'Replace', 'Delete', 'Record'):
        assert (f'[{action}]' in result) == (action in expected)


@pytest.mark.parametrize(
    ('method', 'action'),
    [(Client.can_update_player, AuthAction.UPDATE_PLAYERS),
     (Client.can_delete_player, AuthAction.DELETE_PLAYERS)],
)
def test_player_checks_delegate_to_scoped_authorization(method, action):
    player = object()
    client = SimpleNamespace(action_allowed_for_player=lambda a, p: a == action and p is player)
    assert method(client, player)
    assert not method(client, object())
