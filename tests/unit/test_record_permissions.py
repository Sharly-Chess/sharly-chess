from types import SimpleNamespace
from typing import Any, cast

import pytest
from jinja2 import Environment, FileSystemLoader

from utils.enum import Result
from web.controllers.admin.player_admin_controller import PlayerAdminController


@pytest.mark.parametrize('allowed', [True, False])
def test_zero_bye_and_removal_options_follow_tournament_permission(
    allowed, monkeypatch
):
    monkeypatch.setattr(
        'web.controllers.admin.player_admin_controller._', lambda text: text
    )
    tournament = SimpleNamespace(id=42, max_byes=4, rounds=5, last_rounds_no_byes=0)
    player = SimpleNamespace(tournament=tournament, byes_count=0, byes_allowed=True)
    client = SimpleNamespace(
        can_set_zero_point_bye=lambda tournament_id: allowed and tournament_id == 42,
        can_set_half_point_bye=lambda tournament_id: True,
        can_set_full_point_bye=lambda tournament_id: True,
    )
    options = PlayerAdminController._get_bye_options(
        cast(Any, client), cast(Any, player), 1
    )
    assert options[str(Result.NO_RESULT.value)].disabled is not allowed
    assert options[str(Result.ZERO_POINT_BYE.value)].disabled is not allowed
    assert not options[str(Result.HALF_POINT_BYE.value)].disabled


@pytest.mark.parametrize('allowed', [True, False])
def test_record_status_only_offers_check_in_when_allowed(allowed):
    env = Environment(loader=FileSystemLoader('src/web/templates'))
    template = env.get_template('admin/players/record_modal.html')
    tournament = SimpleNamespace(id=42)
    player = SimpleNamespace(
        id=2,
        has_withdrawn=False,
        check_in_status_no_bye=SimpleNamespace(icon_classes='status', name='Present'),
    )
    context = template.new_context(
        {
            'tournament': tournament,
            'tournament_player': player,
            'admin_player': SimpleNamespace(display_title='', full_name='Player'),
            'admin_event': SimpleNamespace(uniq_id='test', is_team_event=False),
            'client': SimpleNamespace(
                can_check_in_players=lambda tid: allowed and tid == 42
            ),
            'macros': SimpleNamespace(tooltip_attributes=lambda *args: ''),
            '_': lambda text, **kwargs: text,
            'url_for': lambda *args, **kwargs: '/check-in',
        }
    )
    assert ('hx-patch=' in ''.join(template.blocks['title'](context))) is allowed


@pytest.mark.parametrize('allowed', [True, False])
def test_tournament_move_menu_follows_player_permission(allowed):
    from data.access_levels.actions import AuthAction

    env = Environment(loader=FileSystemLoader('src/web/templates'))
    template = env.get_template('admin/players/table/cells/tournament.html')
    player = SimpleNamespace(id=1)
    tournament = SimpleNamespace(id=1, name='First')
    other = SimpleNamespace(id=2, name='Second')
    client = SimpleNamespace(
        action_allowed_for_player=lambda action, candidate: (
            allowed and action == AuthAction.UPDATE_PLAYERS and candidate is player
        )
    )
    components = SimpleNamespace(
        menu_button=lambda *args, caller, **kwargs: 'MENU' + caller(),
        menu_item=lambda *args, **kwargs: 'ITEM',
    )
    rendered = template.render(
        tournament_player=SimpleNamespace(has_real_pairings=False, id=1),
        tournament=tournament,
        player=player,
        player_updateable_tournaments=[tournament, other],
        update_players_action=AuthAction.UPDATE_PLAYERS,
        client=client,
        components=components,
        admin_event=SimpleNamespace(uniq_id='test'),
        url_for=lambda *args, **kwargs: '',
        _=lambda text: text,
    )
    assert ('MENU' in rendered) is allowed
