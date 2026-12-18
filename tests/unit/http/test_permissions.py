"""The actions an account may not perform, whatever the page offers."""

from datetime import datetime, timedelta

import pytest
from litestar.testing import TestClient

from common.exception import SharlyChessException
from data.access_levels.access_levels import (
    DeputyChiefArbitrationAccessLevel,
    SectorArbitrationAccessLevel,
)
from plugins.sce.sce_admin_controller import PendingOAuth, SCEAdminController
from plugins.sce.sce_session import SCESession
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import first_board_and_players, sign_in


URLENCODED = {'Content-Type': 'application/x-www-form-urlencoded'}


def forbidden(response) -> None:
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/403')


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
