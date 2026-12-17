"""What a device of the network, or a file it sends, may not do."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from litestar.testing import TestClient

from common.exception import InvalidFileNameException, SharlyChessException
from database.sqlite.event.event_database import EventDatabase
from data.access_levels.access_levels import (
    AdministrationAccessLevel,
    CheckInAccessLevel,
    ChiefArbitrationAccessLevel,
    DeputyChiefArbitrationAccessLevel,
    ResultsEntryAccessLevel,
    SectorArbitrationAccessLevel,
)
from plugins.sce.sce_admin_controller import PendingOAuth, SCEAdminController
from plugins.sce.sce_session import SCESession
from tests.unit.http.access_level_fixtures import PRIVATE_EVENT_ID, PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import (
    first_board_and_players,
    set_result_as_admin,
    sign_in,
)
from utils.enum import Result


URLENCODED = {'Content-Type': 'application/x-www-form-urlencoded'}


def forbidden(response) -> None:
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/403')


@pytest.mark.unit
@pytest.mark.parametrize('event_id', [PUBLIC_EVENT_ID, PRIVATE_EVENT_ID])
def test_a_visitor_cannot_export_an_event(lan: TestClient, events, event_id: str):
    forbidden(lan.get(f'/event-export/{event_id}', follow_redirects=False))


@pytest.mark.unit
def test_the_administrator_exports_an_event(http: TestClient, events):
    response = http.get(f'/event-export/{PUBLIC_EVENT_ID}')
    assert response.status_code == 200
    assert response.content.startswith(b'SQLite format 3')


@pytest.mark.unit
def test_a_form_cannot_name_a_file_of_the_computer(
    http: TestClient, events, tmp_path: Path
):
    file = tmp_path / 'document.txt'
    file.write_text('kept')
    http.post(
        f'/ffe/upload-modal/upload-rules/{PUBLIC_EVENT_ID}',
        data={'rules_file': str(file)},
        files={'other': ('other.txt', b'', 'text/plain')},
    )
    assert file.read_text() == 'kept'


@pytest.mark.unit
@pytest.mark.parametrize(
    'event_id', ['../events/x', r'..\events\x', r'\\host\share\x', 'C:x']
)
def test_an_event_is_not_looked_for_in_another_folder(http: TestClient, event_id: str):
    with pytest.raises(InvalidFileNameException):
        EventDatabase.event_database_path(event_id)
    response = http.get(
        '/profile-modal', params={'event_uniq_id': event_id}, follow_redirects=False
    )
    assert response.headers['location'].endswith('/error/404')
    assert http.get('/').status_code == 200


@pytest.mark.unit
def test_an_archive_is_not_looked_for_in_another_folder(http: TestClient):
    response = http.delete(r'/delete-archive/..%5Cevents%5Cx', follow_redirects=False)
    assert response.headers['location'].endswith('/error/404')


@pytest.mark.unit
def test_an_administration_permission_grants_nothing_to_another_account(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [CheckInAccessLevel])
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        database.execute(
            'UPDATE `account_permission` SET `access_level` = ? WHERE `access_level` = ?'
            ' AND `account_id` > 2',
            (AdministrationAccessLevel.static_id(), CheckInAccessLevel.static_id()),
        )
    forbidden(lan.get(f'/event-export/{PUBLIC_EVENT_ID}', follow_redirects=False))


@pytest.mark.unit
@pytest.mark.parametrize('shown', ['{value}', '+{value}', '0{value}', '%20{value}'])
def test_a_recorded_result_is_not_changed_by_who_may_only_enter_one(
    http: TestClient, lan: TestClient, events, shown: str
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    board_id, _white = first_board_and_players(PUBLIC_EVENT_ID, events.tournament_id)
    set_result_as_admin(http, events, board_id, Result.WIN)
    forbidden(
        lan.put(
            f'/view/update-result/1/{PUBLIC_EVENT_ID}/{events.public_screen.uniq_id}'
            f'/{events.tournament_id}/1/{board_id}/{Result.LOSS.value}'
            f'?shown={shown.format(value=Result.WIN.value)}',
            follow_redirects=False,
        )
    )


@pytest.mark.unit
def test_the_result_a_screen_showed_does_not_count_on_the_pairings_page(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [ResultsEntryAccessLevel])
    board_id, _white = first_board_and_players(PUBLIC_EVENT_ID, events.tournament_id)
    set_result_as_admin(http, events, board_id, Result.WIN)
    forbidden(
        lan.put(
            f'/pairing/set-result/{PUBLIC_EVENT_ID}/{events.tournament_id}/1'
            f'/{board_id}/{Result.LOSS.value}?shown={Result.NO_RESULT.value}',
            follow_redirects=False,
        )
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ('method', 'path'),
    [
        ('PATCH', '/locale-update/fr'),
        ('GET', '/fra-schools/search/{event}?fra_schools_search=x'),
        ('DELETE', '/fra-schools/delete-school/{event}/1'),
        ('GET', '/display-controller-modal/create/{event}'),
        ('POST', '/display-controller-create/{event}'),
        ('POST', '/screen-live/{event}/screen/{private_screen}/update'),
        ('POST', '/screen-live/{event}/screen/{private_screen}/save'),
        ('DELETE', '/delete-unpaired-players/{event}/{tournament}'),
        ('POST', '/distribute-players/{event}'),
    ],
)
def test_what_a_visitor_may_not_do(lan: TestClient, events, method: str, path: str):
    url = path.format(
        event=PUBLIC_EVENT_ID,
        tournament=events.tournament_id,
        private_screen=events.private_screen.uniq_id,
    )
    forbidden(lan.request(method, url, headers=URLENCODED, follow_redirects=False))


@pytest.mark.unit
def test_a_deputy_arbiter_does_not_distribute_the_players(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [DeputyChiefArbitrationAccessLevel])
    forbidden(
        lan.post(
            f'/distribute-players/{PUBLIC_EVENT_ID}',
            data={'distribution_type': 'criteria'},
            follow_redirects=False,
        )
    )


def oauth_callback(client: TestClient, path: str, state: str):
    return client.get(
        f'/sce/oauth/callback/{path}',
        params={'code': 'code', 'state': state, 'event_id': 'event'},
        follow_redirects=False,
    )


@pytest.mark.unit
@pytest.mark.parametrize('path', ['import-event', f'connect-event/{PUBLIC_EVENT_ID}'])
def test_a_visitor_does_not_complete_an_authorization(
    lan: TestClient, events, path: str
):
    forbidden(oauth_callback(lan, path, 'state'))


@pytest.mark.unit
def test_an_authorization_completes_once_what_it_was_asked_for(
    http: TestClient, events, monkeypatch: pytest.MonkeyPatch
):
    codes: list[str] = []

    def refuse(code: str, code_verifier: str, redirect_uri: str) -> None:
        codes.append(code_verifier)
        raise SharlyChessException('refused')

    monkeypatch.setattr(SCESession, 'get_tokens_from_code', refuse)
    monkeypatch.setattr(
        SCEAdminController,
        'PENDING_OAUTH_BY_STATE',
        {
            state: PendingOAuth(
                state, datetime.now() + timedelta(minutes=delay), 'import-event', None
            )
            for state, delay in (('asked', 5), ('other', 5), ('expired', -5))
        },
    )
    oauth_callback(http, f'connect-event/{PUBLIC_EVENT_ID}', 'other')
    oauth_callback(http, 'import-event', 'expired')
    assert codes == []
    oauth_callback(http, 'import-event', 'asked')
    oauth_callback(http, 'import-event', 'asked')
    assert codes == ['asked']


@pytest.mark.unit
def test_a_deputy_arbiter_does_not_read_the_connection_of_the_uploads(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [DeputyChiefArbitrationAccessLevel])
    assert lan.get(f'/custom-upload/modal/{PUBLIC_EVENT_ID}').status_code == 200
    forbidden(
        lan.get(
            f'/custom-upload/configuration-modal/{PUBLIC_EVENT_ID}',
            follow_redirects=False,
        )
    )


@pytest.mark.unit
def test_a_sector_arbiter_does_not_adjourn_a_game_with_the_keyboard(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [SectorArbitrationAccessLevel])
    board_id, _white = first_board_and_players(PUBLIC_EVENT_ID, events.tournament_id)
    forbidden(
        lan.put(
            f'/pairing/set-result-hotkey/{PUBLIC_EVENT_ID}/{events.tournament_id}/1',
            data={'board_id': board_id, 'key': 'KeyA', 'validate_result': 'false'},
            follow_redirects=False,
        )
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    'access_level, shown',
    [
        (DeputyChiefArbitrationAccessLevel, False),
        (ChiefArbitrationAccessLevel, True),
    ],
)
def test_the_chessevent_password_is_shown_to_those_who_can_change_it(
    http: TestClient, lan: TestClient, events, access_level, shown: bool
):
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        stored_event = database.load_stored_event()
        stored_event.federation = 'FRA'
        stored_event.enabled_plugins = [*{*stored_event.enabled_plugins, 'chessevent'}]
        stored_event.plugin_data['chessevent'] = {
            'user_id': 'Z00000',
            'password': 'the-chessevent-password',
        }
        database.update_stored_event(stored_event)
    sign_in(http, lan, [access_level])
    modal = lan.get(f'/event-modal/update/{PUBLIC_EVENT_ID}')
    assert 'chessevent_password' in modal.text
    assert ('the-chessevent-password' in modal.text) == shown
