"""Connecting an event to Sharly-Chess.com for the owner its tournaments are
uploaded to Chess-Results for, and connecting a tournament to one on
Chess-Results by hand, over HTTP."""

import json
import os
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from litestar.testing import TestClient

from data.tournament import Tournament
from plugins.chess_results.chess_results_account import CRAccount, CRConnection, CROwner
from plugins.chess_results.chess_results_check import CRTournamentState
from plugins.chess_results.chess_results_checks import CRChecks
from plugins.chess_results.utils import CRUtils
from tests.unit.http.events import EventUnderTest
from web.sharly_chess_account import HeldSignIns

EVENT_ID = 'test-chess-results-account-http'
TOURNAMENT_NAME = 'open'

EVENT = EventUnderTest(EVENT_ID, TOURNAMENT_NAME)

CHECKS = 'plugins.chess_results.chess_results_checks'

OWNERS: list[dict[str, Any]] = [
    {
        'type': 'user',
        'id': 'u1',
        'name': 'Ada Arbiter',
        'slug': None,
        'creator_id': None,
    },
    {
        'type': 'organizer',
        'id': 'o1',
        'name': 'Chess Club',
        'slug': 'club',
        'creator_id': 4242,
    },
]


class _Response:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self.ok = status_code < 400
        self.text = json.dumps(payload)
        self._payload = payload

    def json(self) -> Any:
        return self._payload


def _site(method: str, url: str, json: Any = None, **_: Any) -> _Response:
    if url.endswith('/chess-results/owners'):
        return _Response(200, {'data': OWNERS})
    if url.endswith('/chess-results/connections'):
        CONNECTED.append(json)
        owner = next(o for o in OWNERS if o['id'] == json['owner_id'])
        return _Response(
            200,
            {
                'data': {
                    'key': f'crk_{owner["id"]}',
                    'owner': {k: owner[k] for k in ('type', 'id', 'name')},
                    'creator_id': owner['creator_id'],
                }
            },
        )
    if url.endswith('/chess-results/tournaments') and method == 'GET':
        return _Response(200, {'data': TOURNAMENTS})
    if url.endswith('/chess-results/tournaments') and method == 'POST':
        RECORDED.append(json)
        return _Response(200, {'data': {'skippedTnrs': []}})
    return _Response(404, {'error': 'not_found'})


RECORDED: list[Any] = []
CONNECTED: list[Any] = []

TOURNAMENTS = [
    {
        'tnr': 1501491,
        'creator_id': 4242,
        'name': 'Club open',
        'start_date': '2026-11-15',
        'end_date': None,
        'owner': {'type': 'organizer', 'id': 'o1', 'name': 'Chess Club'},
    }
]


@pytest.fixture
def tournament() -> Iterator[Tournament]:
    EVENT.create()
    with patch.dict(
        os.environ,
        {'CHESS_RESULTS_AES_KEY': '00' * 32, 'CHESS_RESULTS_AES_IV': '00' * 16},
    ):
        yield EVENT.tournament()
    HeldSignIns.release(CRUtils.sign_in_name(EVENT.load()))
    CRAccount._tournaments_cache.clear()
    CRAccount._tournaments_asked_at.clear()
    EVENT.delete()


def _sign_in(event_id: str = EVENT_ID) -> None:
    HeldSignIns.hold(f'chess_results:{event_id}', 'access', 3600)


def _connect() -> None:
    CRUtils.store_connection(
        EVENT.load(),
        CRConnection(
            'crk_o1',
            CROwner(type='organizer', id='o1', name='Chess Club', creator_id='4242'),
        ),
    )


def test_connecting_asks_the_site_for_the_chess_results_scope(
    http: TestClient, tournament: Tournament
) -> None:
    response = http.get(f'/chess-results/sign-in/{EVENT_ID}', follow_redirects=False)
    assert response.status_code in (302, 303, 307)
    location = urlparse(response.headers['location'])
    query = parse_qs(location.query)
    assert location.path == '/api/oauth/authorize'
    assert query['scope'][0].split() == ['chess-results:write']
    assert urlparse(query['redirect_uri'][0]).path == '/account/callback'


def test_the_window_opens_again_back_from_signing_in(
    http: TestClient, tournament: Tournament
) -> None:
    modal_url = f'/chess-results/chess-results-upload-modal/{EVENT_ID}'
    event_url = f'/event/{EVENT_ID}'
    # The event page sends the browser on to one of its tabs: the window to
    # open goes with it.
    response = http.get(
        event_url, params={'open_modal': modal_url}, follow_redirects=False
    )
    assert response.status_code in (302, 303, 307)
    location = urlparse(response.headers['location'])
    assert location.path != event_url
    assert parse_qs(location.query)['open_modal'] == [modal_url]


def test_the_window_offers_to_connect_the_event(
    http: TestClient, tournament: Tournament
) -> None:
    response = http.get(f'/chess-results/account-panel/{EVENT_ID}')
    assert response.status_code == 200
    assert f'/chess-results/sign-in/{EVENT_ID}' in response.text


def test_the_event_is_connected_for_the_owner_chosen(
    http: TestClient, tournament: Tournament
) -> None:
    _sign_in()
    CONNECTED.clear()
    with patch('web.sharly_chess_account.requests.request', _site):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
        assert 'Chess Club' in panel.text
        assert 'value="organizer:o1"' in panel.text

        response = http.post(
            f'/chess-results/connect/{EVENT_ID}', data={'owner': 'user:u1'}
        )
    assert response.status_code == 200
    assert CONNECTED[0]['owner_id'] == 'u1'
    event_plugin_data = CRUtils.get_event_plugin_data(EVENT.load())
    assert event_plugin_data.upload_key == 'crk_u1'
    owner = event_plugin_data.owner
    assert owner is not None
    assert (owner.type, owner.id, owner.creator_id) == ('user', 'u1', None)
    assert 'Ada Arbiter' in response.text


def test_an_event_with_tournaments_online_gets_a_new_key_on_signing_in(
    http: TestClient, tournament: Tournament
) -> None:
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = '777'
    plugin_data.creator_id = '4242'
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)
    _connect()
    CRUtils.key_refused(EVENT.load())

    panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
    assert 'This event uploads as Chess Club.' in panel.text

    _sign_in()
    CONNECTED.clear()
    with patch('web.sharly_chess_account.requests.request', _site):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
    assert 'name="owner"' not in panel.text
    assert CONNECTED[0]['owner_id'] == 'o1'
    assert CRUtils.get_event_plugin_data(EVENT.load()).upload_key == 'crk_o1'


def test_a_linked_event_is_connected_through_its_link(
    http: TestClient, tournament: Tournament
) -> None:
    def connect_linked(event: Any) -> CRConnection:
        connection = CRConnection(
            'crk_o1',
            CROwner(type='organizer', id='o1', name='Chess Club', creator_id='4242'),
        )
        CRUtils.store_connection(event, connection)
        return connection

    with (
        patch.object(CRUtils, 'can_connect_linked', return_value=True),
        patch.object(CRUtils, 'connect_linked', side_effect=connect_linked),
    ):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
    assert 'Chess Club' in panel.text
    assert 'name="owner"' not in panel.text
    assert CRUtils.get_event_plugin_data(EVENT.load()).upload_key == 'crk_o1'


def test_a_tournament_is_attached_by_its_number_and_let_go(
    http: TestClient, tournament: Tournament
) -> None:
    url = f'/chess-results/attach-tournament/{EVENT_ID}/{tournament.id}'
    assert (
        http.get(
            f'/chess-results/attach-tournament-modal/{EVENT_ID}/{tournament.id}'
        ).status_code
        == 200
    )

    refused = http.post(url, data={'tnr': 'abc'})
    assert refused.status_code == 200
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr is None

    assert http.post(url, data={'tnr': '123456'}).status_code == 200
    plugin_data = CRUtils.get_tournament_plugin_data(EVENT.tournament())
    assert plugin_data.tnr == '123456'
    assert plugin_data.creator_id

    assert (
        http.post(
            url, data={'tnr': 'https://s3.chess-results.com/tnr654321.aspx?lan=1'}
        ).status_code
        == 200
    )
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr == '654321'
    assert http.post(url, data={'tnr': '123456'}).status_code == 200

    with patch(f'{CHECKS}.check', return_value=CRTournamentState.TAKEN):
        modal = http.get(
            f'/chess-results/delete-tournament-modal/{EVENT_ID}/{tournament.id}'
        )
    assert modal.status_code == 200
    assert 'Chess-Results.com does not know tournament 123456' in modal.text
    assert 'chess-results/forget-tournament' in modal.text

    response = http.post(f'/chess-results/forget-tournament/{EVENT_ID}/{tournament.id}')
    assert response.status_code == 200
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr is None


def test_an_event_with_a_tournament_attached_before_connecting_chooses_its_owner(
    http: TestClient, tournament: Tournament
) -> None:
    with patch('web.sharly_chess_account.requests.request', _site):
        CRUtils.attach_tournament(tournament, '777')
    _sign_in()
    CONNECTED.clear()
    with patch('web.sharly_chess_account.requests.request', _site):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
        assert 'name="owner"' in panel.text

        http.post(f'/chess-results/connect/{EVENT_ID}', data={'owner': 'user:u1'})
    assert CONNECTED[0]['owner_id'] == 'u1'
    assert CRUtils.get_event_plugin_data(EVENT.load()).upload_key == 'crk_u1'


def test_who_the_event_uploads_as_stays_once_a_tournament_is_online(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = '777'
    plugin_data.creator_id = '4242'
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)

    panel = http.post(f'/chess-results/disconnect/{EVENT_ID}').text
    assert 'Chess Club' in panel
    assert 'chess-results/disconnect' not in panel
    event_plugin_data = CRUtils.get_event_plugin_data(EVENT.load())
    assert event_plugin_data.upload_key == 'crk_o1'
    assert event_plugin_data.owner is not None


def test_who_the_event_uploads_as_is_chosen_again_before_any_tournament_is_online(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    http.post(f'/chess-results/disconnect/{EVENT_ID}')
    event_plugin_data = CRUtils.get_event_plugin_data(EVENT.load())
    assert event_plugin_data.upload_key is None
    assert event_plugin_data.owner is None


def test_the_tournaments_of_the_owner_are_offered_to_attach(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    with patch('web.sharly_chess_account.requests.request', _site):
        modal = http.get(
            f'/chess-results/attach-tournament-modal/{EVENT_ID}/{tournament.id}'
        )
    assert 'value="1501491"' in modal.text
    assert 'Club open' in modal.text


def test_old_tournaments_of_other_events_are_added_event_by_event(
    http: TestClient, tournament: Tournament
) -> None:
    other_id = 'test-chess-results-adopted-event'
    other = EventUnderTest(other_id, 'other')
    other.create()
    try:
        plugin_data = CRUtils.get_tournament_plugin_data(other.tournament())
        plugin_data.tnr = '777'
        plugin_data.creator_id = '23456'
        CRUtils.update_tournament_plugin_data(other.tournament(), plugin_data)
        _sign_in()
        RECORDED.clear()
        CONNECTED.clear()
        with patch('web.sharly_chess_account.requests.request', _site):
            panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
            assert f'name="owner_{other_id}"' in panel.text
            assert f'name="owner_{EVENT_ID}"' not in panel.text
            http.post(
                f'/chess-results/adopt/{EVENT_ID}',
                data={f'owner_{other_id}': 'organizer:o1'},
            )
        assert CONNECTED[0]['owner_id'] == 'o1'
        assert len(RECORDED) == 1
        assert RECORDED[0]['tournaments'][0]['creator_id'] == 23456
        assert CRUtils.get_event_plugin_data(other.load()).upload_key == 'crk_o1'
        assert CRUtils.get_tournament_plugin_data(other.tournament()).account_recorded
    finally:
        other.delete()


def test_a_tournament_attached_to_another_event_is_offered_with_a_warning(
    http: TestClient, tournament: Tournament
) -> None:
    other = EventUnderTest('test-chess-results-other-event', 'other')
    other.create()
    try:
        plugin_data = CRUtils.get_tournament_plugin_data(other.tournament())
        plugin_data.tnr = '1501491'
        plugin_data.creator_id = '4242'
        CRUtils.update_tournament_plugin_data(other.tournament(), plugin_data)
        _connect()
        with patch('web.sharly_chess_account.requests.request', _site):
            modal = http.get(
                f'/chess-results/attach-tournament-modal/{EVENT_ID}/{tournament.id}'
            )
        assert 'value="1501491"' in modal.text
        assert 'Already attached to the event' in modal.text
    finally:
        other.delete()


def _upload_button(page: str) -> str:
    """The Upload button of the only tournament in the Chess-Results window,
    which leaves out its request when it is disabled."""
    start = page.rindex('<button', 0, page.index('aria-label="Upload"'))
    return page[start : page.index('>', start)]


def test_a_new_tournament_is_not_uploaded_before_connecting(
    http: TestClient, tournament: Tournament
) -> None:
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' in _upload_button(page)
    assert 'Sign in to Sharly-Chess.com and set the creator' in page

    with patch(
        'plugins.chess_results.chess_results_controller.CRBackgroundUploader.schedule_upload'
    ) as schedule_upload:
        response = http.post(
            f'/chess-results/chess-results-upload-tournament/{EVENT_ID}/{tournament.id}'
        )
    assert response.status_code == 200
    schedule_upload.assert_not_called()


def test_a_new_tournament_is_uploaded_once_the_event_is_connected(
    http: TestClient, tournament: Tournament
) -> None:
    _sign_in()
    with patch('web.sharly_chess_account.requests.request', _site):
        http.post(f'/chess-results/connect/{EVENT_ID}', data={'owner': 'user:u1'})
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' not in _upload_button(page)


def test_a_tournament_on_chess_results_is_uploaded_without_connecting(
    http: TestClient, tournament: Tournament
) -> None:
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = '777'
    plugin_data.creator_id = '23456'
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' not in _upload_button(page)


def test_a_failed_upload_from_the_card_is_reported(
    http: TestClient, tournament: Tournament
) -> None:
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = '777'
    plugin_data.creator_id = '23456'
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)

    def fail(event_uniq_id: str, tournament_id: int) -> None:
        failed = EVENT.load().tournaments_by_id[tournament_id]
        failed_data = CRUtils.get_tournament_plugin_data(failed)
        failed_data.upload_failure_id = 'UNEXPECTED_FAILURE'
        CRUtils.update_tournament_plugin_data(failed, failed_data)

    with patch(
        'plugins.chess_results.chess_results_controller.CRBackgroundUploader.upload_tournament',
        fail,
    ):
        response = http.post(
            f'/chess-results/upload-tournament-from-card/{EVENT_ID}/{tournament.id}'
        )
    assert response.status_code == 200
    assert 'Tournament upload failed' in response.text
    assert 'Tournament successfully uploaded.' not in response.text


def _uploaded(tournament: Tournament, tnr: str = '1566767') -> None:
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = tnr
    plugin_data.creator_id = '46706'
    plugin_data.last_upload_at = datetime.now()
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)


@pytest.mark.parametrize('state', [CRTournamentState.DELETED, CRTournamentState.TAKEN])
def test_a_tournament_gone_from_chess_results_is_forgotten(
    http: TestClient, tournament: Tournament, state: CRTournamentState
) -> None:
    _uploaded(tournament)
    with patch(f'{CHECKS}.check', return_value=state):
        assert CRChecks.check(EVENT.tournament()) == state
    plugin_data = CRUtils.get_tournament_plugin_data(EVENT.tournament())
    assert plugin_data.tnr is None
    assert plugin_data.deleted_tnr == '1566767'
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert 'No. 1566767 was deleted on Chess-Results.com' in page


def test_a_finished_tournament_is_kept_and_shown_finished(
    http: TestClient, tournament: Tournament
) -> None:
    _uploaded(tournament)
    with patch(f'{CHECKS}.check', return_value=CRTournamentState.FINISHED):
        CRChecks.check(EVENT.tournament())
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr == '1566767'
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert 'Finished: it can no longer be changed' in page


def test_a_tournament_attached_by_hand_is_not_forgotten_before_its_upload(
    tournament: Tournament,
) -> None:
    _uploaded(tournament)
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.attached_unconfirmed = True
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)
    with patch(f'{CHECKS}.check', return_value=CRTournamentState.TAKEN):
        CRChecks.check(EVENT.tournament())
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr == '1566767'


def test_the_tournaments_are_checked_when_the_window_opens(
    http: TestClient, tournament: Tournament
) -> None:
    _uploaded(tournament)
    with patch(f'{CHECKS}.CRChecks.check_event_in_background') as check_event:
        http.get(f'/chess-results/chess-results-upload-modal/{EVENT_ID}')
    check_event.assert_called_once()


DELETE_MODAL = '/chess-results/delete-tournament-modal/{event}/{tournament}'
DELETE = '/chess-results/delete-tournament/{event}/{tournament}'
CONTROLLER = 'plugins.chess_results.chess_results_controller'


@pytest.mark.parametrize(
    ('state', 'text', 'action'),
    [
        (
            CRTournamentState.DELETABLE,
            'Delete tournament 1566767',
            'delete-tournament/',
        ),
        (
            CRTournamentState.FINISHED,
            'Tournament 1566767 is finished',
            'forget-tournament/',
        ),
        (
            CRTournamentState.UNKNOWN,
            'could not tell whether tournament 1566767',
            'forget-tournament/',
        ),
        (
            CRTournamentState.DELETED,
            'Tournament 1566767 is no longer on Chess-Results.com',
            None,
        ),
    ],
)
def test_the_delete_modal_follows_what_chess_results_says(
    http: TestClient,
    tournament: Tournament,
    state: CRTournamentState,
    text: str,
    action: str | None,
) -> None:
    _uploaded(tournament)
    with patch(f'{CHECKS}.check', return_value=state):
        page = http.get(
            DELETE_MODAL.format(event=EVENT_ID, tournament=tournament.id)
        ).text
    assert text in page
    if action:
        assert f'chess-results/{action}' in page
    else:
        assert 'hx-post' not in page


def test_a_tournament_is_deleted_from_chess_results_and_forgotten(
    http: TestClient, tournament: Tournament
) -> None:
    _uploaded(tournament)
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.auto_upload = True
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)
    with patch(
        f'{CONTROLLER}.delete', return_value=CRTournamentState.DELETED
    ) as delete:
        response = http.post(DELETE.format(event=EVENT_ID, tournament=tournament.id))
    assert response.status_code == 200
    delete.assert_called_once_with('1566767', '46706')
    plugin_data = CRUtils.get_tournament_plugin_data(EVENT.tournament())
    assert plugin_data.tnr is None
    assert plugin_data.deleted_tnr is None
    assert not plugin_data.auto_upload


def test_a_tournament_that_could_not_be_deleted_is_kept(
    http: TestClient, tournament: Tournament
) -> None:
    _uploaded(tournament)
    with patch(f'{CONTROLLER}.delete', return_value=CRTournamentState.UNKNOWN):
        http.post(DELETE.format(event=EVENT_ID, tournament=tournament.id))
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr == '1566767'


CHANGE = '/chess-results/change-owner/{event}'


def test_who_a_locked_event_uploads_as_is_changed_after_deleting_its_tournaments(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    _uploaded(tournament)
    with patch(f'{CHECKS}.check', return_value=CRTournamentState.DELETABLE):
        panel = http.get(CHANGE.format(event=EVENT_ID)).text
        assert 'deleted from Chess-Results.com' in panel
        assert 'Delete and choose again' in panel
        with patch(
            f'{CONTROLLER}.delete', return_value=CRTournamentState.DELETED
        ) as delete:
            http.post(CHANGE.format(event=EVENT_ID))
    delete.assert_called_once_with('1566767', '46706')
    event_plugin_data = CRUtils.get_event_plugin_data(EVENT.load())
    assert event_plugin_data.upload_key is None
    assert event_plugin_data.owner is None
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr is None


def test_a_finished_tournament_is_left_online_only_when_agreed(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    _uploaded(tournament)
    with patch(f'{CHECKS}.check', return_value=CRTournamentState.FINISHED):
        panel = http.post(CHANGE.format(event=EVENT_ID)).text
        assert 'Some tournaments are still on Chess-Results.com' in panel
        assert CRUtils.get_event_plugin_data(EVENT.load()).upload_key == 'crk_o1'

        http.post(CHANGE.format(event=EVENT_ID), data={'keep_finished': 'on'})
    assert CRUtils.get_event_plugin_data(EVENT.load()).upload_key is None
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr is None


def test_who_the_event_uploads_as_is_not_changed_when_chess_results_cannot_tell(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    _uploaded(tournament)
    with patch(f'{CHECKS}.check', return_value=CRTournamentState.UNKNOWN):
        http.post(CHANGE.format(event=EVENT_ID), data={'keep_finished': 'on'})
    assert CRUtils.get_event_plugin_data(EVENT.load()).upload_key == 'crk_o1'
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr == '1566767'


def test_a_locked_event_offers_to_change(
    http: TestClient, tournament: Tournament
) -> None:
    _connect()
    _uploaded(tournament)
    panel = http.get(f'/chess-results/account-panel/{EVENT_ID}').text
    assert 'chess-results/change-owner' in panel
