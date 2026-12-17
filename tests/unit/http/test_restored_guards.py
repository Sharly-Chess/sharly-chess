"""Authorization of the routes whose endpoint guards were restored."""

import pytest
from litestar.testing import TestClient

from data.access_levels.access_levels import (
    DeputyChiefArbitrationAccessLevel,
    PairingAccessLevel,
    SectorArbitrationAccessLevel,
)
from database.sqlite.event.event_database import EventDatabase
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID, PASSWORD


def sign_in_scoped(
    http: TestClient,
    lan: TestClient,
    level,
    tournament_id: int,
    event_id: str = PUBLIC_EVENT_ID,
) -> None:
    name = 'guard-' + level.static_id()
    response = http.post(
        f'/account-create/{event_id}',
        data={
            'first_name': 'Test',
            'last_name': name,
            'password': PASSWORD,
            'active': 'on',
        },
    )
    assert response.status_code == 200
    with EventDatabase(event_id) as database:
        account = next(
            a for a in database.load_stored_accounts() if a.last_name == name
        )
    with EventDatabase(event_id, write=True) as database:
        for permission in account.stored_permissions:
            database.delete_stored_permission(permission)
    response = http.post(
        f'/account-permission-create/{event_id}/{account.id}',
        data={
            'access_level': level.static_id(),
            'tournament_ids': str(tournament_id),
        },
    )
    assert response.status_code == 200
    response = lan.post(
        f'/profile-login/{event_id}',
        data={
            'account_id': str(account.id),
            'password': PASSWORD,
        },
    )
    assert response.is_success


def forbidden(response):
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/403')


@pytest.mark.unit
def test_scoped_checkin_reset_modal(http, lan, events):
    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    assert (
        lan.get(
            f'/check-in/tournament-reset-modal/{PUBLIC_EVENT_ID}/{events.tournament_id}'
        ).status_code
        == 200
    )
    forbidden(
        lan.get(
            f'/check-in/tournament-reset-modal/{PUBLIC_EVENT_ID}/{events.unpaired_tournament_id}',
            follow_redirects=False,
        )
    )
    assert (
        http.get(
            f'/check-in/tournament-reset-modal/{PUBLIC_EVENT_ID}/{events.unpaired_tournament_id}'
        ).status_code
        == 200
    )


@pytest.mark.unit
def test_pairing_arbiter_bye_permission_follows_query_result(http, lan, events):
    from data.loader import EventLoader
    from utils.enum import Result

    sign_in_scoped(http, lan, PairingAccessLevel, events.unpaired_tournament_id)
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    player = next(
        p
        for p in event.tournaments_by_id[
            events.unpaired_tournament_id
        ].tournament_players
        if p.byes_allowed
    )
    path = f'/player-set-bye/{PUBLIC_EVENT_ID}/{player.id}/1'
    forbidden(
        lan.patch(
            path, params={'result': Result.FULL_POINT_BYE.value}, follow_redirects=False
        )
    )
    assert (
        lan.patch(path, params={'result': Result.HALF_POINT_BYE.value}).status_code
        == 200
    )


@pytest.mark.unit
def test_sector_arbiter_cannot_toggle_checkin(http, lan, events):
    sign_in_scoped(http, lan, SectorArbitrationAccessLevel, events.tournament_id)
    response = lan.post(
        f'/check-in/tournament-toggle-open/{PUBLIC_EVENT_ID}/{events.tournament_id}',
        data={},
        follow_redirects=False,
    )
    forbidden(response)


@pytest.mark.unit
def test_scoped_reset_does_not_change_other_tournament(http, lan, events):
    from data.loader import EventLoader

    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)

    def statuses(tournament_id):
        EventLoader.unload_event(PUBLIC_EVENT_ID)
        event = EventLoader().load_event(PUBLIC_EVENT_ID)
        tournament = event.tournaments_by_id[tournament_id]
        return {p.id: p.check_in for p in tournament.tournament_players}

    target = events.unpaired_tournament_id
    before = statuses(target)
    assert before
    response = lan.post(
        f'/check-in/reset-tournament/{PUBLIC_EVENT_ID}/{target}',
        data={'status': 'present'},
        follow_redirects=False,
    )
    forbidden(response)
    assert statuses(target) == before
    response = lan.post(
        f'/check-in/reset-tournament/{PUBLIC_EVENT_ID}/{events.tournament_id}',
        data={'status': 'present'},
        follow_redirects=False,
    )
    assert response.status_code == 200


@pytest.mark.unit
def test_scoped_player_creation_rejects_other_tournament(http, lan, events):
    from data.loader import EventLoader

    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    data = {
        'last_name': 'GuardTest',
        'federation': 'FRA',
        'gender': '',
        'title': '',
        'tournament_id': str(events.unpaired_tournament_id),
    }
    response = lan.post(
        f'/player-create/{PUBLIC_EVENT_ID}', data=data, follow_redirects=False
    )
    forbidden(response)
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    assert all(p.last_name != 'GuardTest' for p in event.players_by_id.values())
    data['tournament_id'] = str(events.tournament_id)
    response = lan.post(
        f'/player-create/{PUBLIC_EVENT_ID}', data=data, follow_redirects=False
    )
    assert response.status_code == 200


@pytest.mark.unit
def test_scoped_withdraw_and_return_refuse_other_tournament(http, lan, events):
    from data.loader import EventLoader

    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    player = next(
        iter(event.tournaments_by_id[events.unpaired_tournament_id].tournament_players)
    )
    for action in ('withdraw-player', 'return-player'):
        response = lan.patch(
            f'/records/{action}/{PUBLIC_EVENT_ID}/{player.id}',
            follow_redirects=False,
        )
        forbidden(response)


@pytest.mark.unit
def test_sector_arbiter_cannot_import_players(http, lan, events):
    sign_in_scoped(http, lan, SectorArbitrationAccessLevel, events.tournament_id)
    response = lan.post(
        f'/import-players/{PUBLIC_EVENT_ID}/{events.tournament_id}',
        data={'file_path': 'unused.csv'},
        follow_redirects=False,
    )
    forbidden(response)
    response = lan.post(
        f'/players-import-diff-modal/{PUBLIC_EVENT_ID}',
        data={'tournament_id': str(events.tournament_id)},
        files={'file': ('players.csv', b'last_name\nTest\n', 'text/csv')},
        follow_redirects=False,
    )
    forbidden(response)


@pytest.mark.unit
def test_scoped_player_mutations_refuse_other_tournament(http, lan, events):
    from data.loader import EventLoader
    from utils.enum import Result

    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    player = next(
        iter(event.tournaments_by_id[events.unpaired_tournament_id].tournament_players)
    )
    forbidden(
        lan.patch(
            f'/player-update/{PUBLIC_EVENT_ID}/{player.id}',
            data={},
            follow_redirects=False,
        )
    )
    forbidden(
        lan.delete(
            f'/player-delete/{PUBLIC_EVENT_ID}/{player.id}', follow_redirects=False
        )
    )
    forbidden(
        lan.patch(
            f'/player-move/{PUBLIC_EVENT_ID}/{player.id}/{events.tournament_id}',
            follow_redirects=False,
        )
    )
    forbidden(
        lan.patch(
            f'/player-set-bye/{PUBLIC_EVENT_ID}/{player.id}/1',
            params={'result': Result.ZERO_POINT_BYE.value},
            follow_redirects=False,
        )
    )


@pytest.mark.unit
def test_player_forms_exclude_tournaments_without_player_rights(http, lan, events):
    from AdvancedHTMLParser import AdvancedHTMLParser
    from data.loader import EventLoader

    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    with EventDatabase(PUBLIC_EVENT_ID) as database:
        account = next(
            a
            for a in database.load_stored_accounts()
            if a.last_name == 'guard-DEPUTY_CHIEF_ARBITRATION'
        )
    response = http.post(
        f'/account-permission-create/{PUBLIC_EVENT_ID}/{account.id}',
        data={
            'access_level': SectorArbitrationAccessLevel.static_id(),
            'tournament_ids': str(events.unpaired_tournament_id),
        },
    )
    assert response.status_code == 200
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    player = next(
        iter(event.tournaments_by_id[events.tournament_id].tournament_players)
    )
    for path in (
        f'/player-modal/create/{PUBLIC_EVENT_ID}',
        f'/player-modal/update/{PUBLIC_EVENT_ID}/{player.id}',
    ):
        response = lan.get(path)
        assert response.status_code == 200
        parser = AdvancedHTMLParser()
        parser.parseStr(response.text)
        selects = [
            element
            for element in parser.getElementsByAttr('name', 'tournament_id')
            if element.tagName == 'select'
        ]
        assert len(selects) == 1
        options = AdvancedHTMLParser()
        options.parseStr(selects[0].innerHTML)
        values = {
            option.getAttribute('value')
            for option in options.getElementsByTagName('option')
        }
        assert str(events.unpaired_tournament_id) not in values


@pytest.mark.unit
def test_bulk_updates_only_use_players_with_update_permission(
    http, lan, events, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from data.loader import EventLoader
    from data.input_output.managers import DataSourceManager

    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    with EventDatabase(PUBLIC_EVENT_ID) as database:
        account = next(
            a
            for a in database.load_stored_accounts()
            if a.last_name == 'guard-DEPUTY_CHIEF_ARBITRATION'
        )
    assert (
        http.post(
            f'/account-permission-create/{PUBLIC_EVENT_ID}/{account.id}',
            data={
                'access_level': SectorArbitrationAccessLevel.static_id(),
                'tournament_ids': str(events.unpaired_tournament_id),
            },
        ).status_code
        == 200
    )
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    allowed = next(
        iter(event.tournaments_by_id[events.tournament_id].tournament_players)
    )
    denied = next(
        iter(event.tournaments_by_id[events.unpaired_tournament_id].tournament_players)
    )
    ids = f'{allowed.id};{denied.id}'

    rating_check = AsyncMock(return_value=SimpleNamespace(apply=lambda selected: []))
    monkeypatch.setattr(
        'web.controllers.admin.player_admin_controller.check_ratings', rating_check
    )
    response = lan.patch(
        f'/event-ratings-update/{PUBLIC_EVENT_ID}/players',
        data={'player_ids': ids},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert rating_check.await_args is not None
    checked_ids = {p.id for p in rating_check.await_args.args[1]}
    assert allowed.id in checked_ids
    assert denied.id not in checked_ids

    source = SimpleNamespace(
        player_updater_fields=[],
        name='Test',
        get_player_comparators=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(DataSourceManager, 'get_object', lambda self, source_id: source)
    response = lan.patch(
        f'/players-update/{PUBLIC_EVENT_ID}/test/players',
        data={'player_ids': ids, 'field_ids': ''},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert source.get_player_comparators.await_args is not None
    assert {p.id for p in source.get_player_comparators.await_args.args[0]} == {
        allowed.id
    }


@pytest.mark.unit
def test_team_bye_permission_follows_query_result(http, lan, team_round_robin):
    from data.loader import EventLoader
    from database.sqlite.event.event_store import StoredTeam
    from tests.test_config import TestUtils
    from tests.unit.http.conftest import TEAM_EVENT_ID
    from utils.enum import Result

    other = TestUtils.create_tournament(
        TEAM_EVENT_ID,
        'Other team Swiss',
        overrides={'team_player_count': 2, 'pairing': 'TEAM_SWISS_STANDARD'},
    )
    with EventDatabase(TEAM_EVENT_ID, write=True) as db:
        team_id = db.add_stored_team(
            StoredTeam(id=None, name='Other team', tournament_id=other.id)
        )
    sign_in_scoped(
        http, lan, DeputyChiefArbitrationAccessLevel, team_round_robin, TEAM_EVENT_ID
    )
    with EventDatabase(TEAM_EVENT_ID) as db:
        account = next(
            a
            for a in db.load_stored_accounts()
            if a.last_name == 'guard-DEPUTY_CHIEF_ARBITRATION'
        )
    assert (
        http.post(
            f'/account-permission-create/{TEAM_EVENT_ID}/{account.id}',
            data={
                'access_level': PairingAccessLevel.static_id(),
                'tournament_ids': str(other.id),
            },
        ).status_code
        == 200
    )
    EventLoader.unload_event(TEAM_EVENT_ID)
    path = f'/team-set-bye/{TEAM_EVENT_ID}/{team_id}/1'
    forbidden(
        lan.patch(
            path, params={'result': Result.FULL_POINT_BYE.value}, follow_redirects=False
        )
    )
    assert (
        lan.patch(path, params={'result': Result.HALF_POINT_BYE.value}).status_code
        == 200
    )


@pytest.mark.unit
def test_team_actions_follow_team_tournament(http, lan, team_round_robin):
    from data.loader import EventLoader
    from database.sqlite.event.event_store import StoredTeam
    from tests.test_config import TestUtils
    from tests.unit.http.conftest import TEAM_EVENT_ID
    from utils.enum import Result

    other = TestUtils.create_tournament(
        TEAM_EVENT_ID,
        'Other teams',
        overrides={'team_player_count': 2, 'pairing': 'TEAM_ROUND_ROBIN_BERGER'},
    )
    with EventDatabase(TEAM_EVENT_ID, write=True) as db:
        other_team = db.add_stored_team(
            StoredTeam(id=None, name='Other team', tournament_id=other.id)
        )
        unassigned = db.add_stored_team(
            StoredTeam(id=None, name='Unassigned', tournament_id=None)
        )
    EventLoader.unload_event(TEAM_EVENT_ID)
    event = EventLoader().load_event(TEAM_EVENT_ID)
    allowed_team = next(
        team for team in event.teams if team.tournament_id == team_round_robin
    )
    sign_in_scoped(
        http, lan, DeputyChiefArbitrationAccessLevel, team_round_robin, TEAM_EVENT_ID
    )
    response = lan.get(f'/team-check-in-modal/{TEAM_EVENT_ID}')
    assert response.status_code == 200
    assert f'/team-check-in-reset/{TEAM_EVENT_ID}/{other.id}/' not in response.text
    assert f'/team-check-in-reset/{TEAM_EVENT_ID}/{team_round_robin}/' in response.text
    forbidden(
        lan.post(
            f'/team-check-in-reset/{TEAM_EVENT_ID}/{other.id}/1',
            follow_redirects=False,
        )
    )
    assert (
        lan.post(
            f'/team-check-in-reset/{TEAM_EVENT_ID}/{team_round_robin}/1'
        ).status_code
        == 200
    )
    for team_id in (other_team, unassigned):
        for path, params in (
            (f'/records/check-in-team/{TEAM_EVENT_ID}/{team_id}', {}),
            (f'/team-toggle-check-in/{TEAM_EVENT_ID}/{team_id}', {}),
            (
                f'/team-set-bye/{TEAM_EVENT_ID}/{team_id}/1',
                {'result': Result.ZERO_POINT_BYE.value},
            ),
        ):
            response = lan.patch(path, params=params, follow_redirects=False)
            if team_id == other_team:
                forbidden(response)
            else:
                assert response.status_code == 404 or response.headers.get(
                    'location', ''
                ).endswith('/error/404')
    response = lan.patch(
        f'/team-toggle-check-in/{TEAM_EVENT_ID}/{allowed_team.id}',
        follow_redirects=False,
    )
    assert response.status_code == 200
    with EventDatabase(TEAM_EVENT_ID) as db:
        account = next(
            a
            for a in db.load_stored_accounts()
            if a.last_name == 'guard-DEPUTY_CHIEF_ARBITRATION'
        )
    response = http.post(
        f'/account-permission-create/{TEAM_EVENT_ID}/{account.id}',
        data={
            'access_level': SectorArbitrationAccessLevel.static_id(),
            'tournament_ids': str(other.id),
        },
    )
    assert response.status_code == 200
    EventLoader.unload_event(TEAM_EVENT_ID)
    event = EventLoader().load_event(TEAM_EVENT_ID)
    player = next(iter(event.tournaments_by_id[team_round_robin].tournament_players))
    from AdvancedHTMLParser import AdvancedHTMLParser

    response = lan.get(f'/event/{TEAM_EVENT_ID}/players')
    assert response.status_code == 200
    parser = AdvancedHTMLParser()
    parser.parseStr(response.text)
    import_buttons = parser.getElementsByAttr('data-testid', 'import-player-button')
    assert len(import_buttons) == 1
    assert import_buttons[0].hasAttribute('disabled')

    for path in (
        f'/player-modal/create/{TEAM_EVENT_ID}',
        f'/player-modal/update/{TEAM_EVENT_ID}/{player.id}',
    ):
        response = lan.get(path)
        assert response.status_code == 200
        parser = AdvancedHTMLParser()
        parser.parseStr(response.text)
        selects = [
            element
            for element in parser.getElementsByAttr('name', 'team_id')
            if element.tagName == 'select'
        ]
        assert len(selects) == 1
        options = AdvancedHTMLParser()
        options.parseStr(selects[0].innerHTML)
        values = {
            option.getAttribute('value')
            for option in options.getElementsByTagName('option')
        }
        assert str(allowed_team.id) in values
        assert str(other_team) not in values
        assert str(unassigned) not in values

    for overwrite in ('', 'on'):
        forbidden(
            lan.post(
                f'/players-import-diff-modal/{TEAM_EVENT_ID}',
                data={'overwrite_players': overwrite},
                files={'file': ('players.csv', b'last_name\nTest\n', 'text/csv')},
                follow_redirects=False,
            )
        )
        forbidden(
            lan.post(
                f'/import-players/{TEAM_EVENT_ID}',
                data={'file_path': 'unused.csv', 'overwrite_players': overwrite},
                follow_redirects=False,
            )
        )
