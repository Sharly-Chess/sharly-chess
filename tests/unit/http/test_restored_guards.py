"""Authorization of the routes whose endpoint guards were restored."""

import pytest
from litestar.testing import TestClient

from data.access_levels.access_levels import DeputyChiefArbitrationAccessLevel, SectorArbitrationAccessLevel
from database.sqlite.event.event_database import EventDatabase
from tests.unit.http.test_access_levels import events, PUBLIC_EVENT_ID, PASSWORD


def sign_in_scoped(http: TestClient, lan: TestClient, level, tournament_id: int) -> None:
    name = 'guard-' + level.static_id()
    response = http.post(f'/account-create/{PUBLIC_EVENT_ID}', data={
        'first_name': 'Test', 'last_name': name, 'password': PASSWORD, 'active': 'on',
    })
    assert response.status_code == 200
    with EventDatabase(PUBLIC_EVENT_ID) as database:
        account = next(a for a in database.load_stored_accounts() if a.last_name == name)
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        for permission in account.stored_permissions:
            database.delete_stored_permission(permission)
    response = http.post(f'/account-permission-create/{PUBLIC_EVENT_ID}/{account.id}', data={
        'access_level': level.static_id(), 'tournament_ids': str(tournament_id),
    })
    assert response.status_code == 200
    response = lan.post(f'/profile-login/{PUBLIC_EVENT_ID}', data={
        'account_id': str(account.id), 'password': PASSWORD,
    })
    assert response.is_success


def forbidden(response):
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/403')


@pytest.mark.unit
def test_scoped_checkin_reset_modal(http, lan, events):
    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    assert lan.get(f'/check-in/tournament-reset-modal/{PUBLIC_EVENT_ID}/{events.tournament_id}').status_code == 200
    forbidden(lan.get(f'/check-in/tournament-reset-modal/{PUBLIC_EVENT_ID}/{events.unpaired_tournament_id}', follow_redirects=False))
    assert http.get(f'/check-in/tournament-reset-modal/{PUBLIC_EVENT_ID}/{events.unpaired_tournament_id}').status_code == 200


@pytest.mark.unit
def test_sector_arbiter_cannot_toggle_checkin(http, lan, events):
    sign_in_scoped(http, lan, SectorArbitrationAccessLevel, events.tournament_id)
    response = lan.post(f'/check-in/tournament-toggle-open/{PUBLIC_EVENT_ID}/{events.tournament_id}', data={}, follow_redirects=False)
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
    response = lan.post(f'/check-in/reset-tournament/{PUBLIC_EVENT_ID}/{target}', data={'status': 'present'}, follow_redirects=False)
    forbidden(response)
    assert statuses(target) == before
    response = lan.post(f'/check-in/reset-tournament/{PUBLIC_EVENT_ID}/{events.tournament_id}', data={'status': 'present'}, follow_redirects=False)
    assert response.status_code == 200


@pytest.mark.unit
def test_scoped_player_creation_rejects_other_tournament(http, lan, events):
    from data.loader import EventLoader
    sign_in_scoped(http, lan, DeputyChiefArbitrationAccessLevel, events.tournament_id)
    data = {'last_name': 'GuardTest', 'federation': 'FRA', 'gender': '', 'title': '', 'tournament_id': str(events.unpaired_tournament_id)}
    response = lan.post(f'/player-create/{PUBLIC_EVENT_ID}', data=data, follow_redirects=False)
    forbidden(response)
    EventLoader.unload_event(PUBLIC_EVENT_ID)
    event = EventLoader().load_event(PUBLIC_EVENT_ID)
    assert all(p.last_name != 'GuardTest' for p in event.players_by_id.values())
    data['tournament_id'] = str(events.tournament_id)
    response = lan.post(f'/player-create/{PUBLIC_EVENT_ID}', data=data, follow_redirects=False)
    assert response.status_code == 200
