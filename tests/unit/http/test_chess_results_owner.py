"""Signing in to Sharly-Chess.com, choosing who an event's tournaments are
uploaded to Chess-Results for, and connecting a tournament to one on
Chess-Results by hand, over HTTP."""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from litestar.testing import TestClient

from data.tournament import Tournament
from plugins.chess_results.utils import CRUtils
from tests.unit.http.events import EventUnderTest
from web.sharly_chess_account import AccountTokens, sign_out, store_tokens

EVENT_ID = 'test-chess-results-account-http'
TOURNAMENT_NAME = 'open'

EVENT = EventUnderTest(EVENT_ID, TOURNAMENT_NAME)

OWNERS = [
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
    if url.endswith('/chess-results/tournaments') and method == 'GET':
        return _Response(200, {'data': TOURNAMENTS})
    if url.endswith('/chess-results/tournaments') and method == 'POST':
        RECORDED.append(json)
        return _Response(200, {'data': {'skippedTnrs': []}})
    return _Response(404, {'error': 'not_found'})


RECORDED: list[Any] = []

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
    yield EVENT.tournament()
    sign_out()
    EVENT.delete()


def _sign_in() -> None:
    store_tokens(
        AccountTokens(
            access_token='access',
            refresh_token='refresh',
            expires_at=datetime.now() + timedelta(hours=1),
        )
    )


def test_signing_in_asks_the_site_for_the_chess_results_scope(http: TestClient) -> None:
    response = http.get(
        '/account/sign-in', params={'next': '/event/x'}, follow_redirects=False
    )
    assert response.status_code in (302, 303, 307)
    location = urlparse(response.headers['location'])
    query = parse_qs(location.query)
    assert location.path == '/api/oauth/authorize'
    assert 'chess-results:write' in query['scope'][0].split()
    assert urlparse(query['redirect_uri'][0]).path == '/account/callback'


def test_the_window_offers_to_sign_in(http: TestClient, tournament: Tournament) -> None:
    response = http.get(f'/chess-results/account-panel/{EVENT_ID}')
    assert response.status_code == 200
    assert '/account/sign-in?next=' in response.text
    # Back from Sharly-Chess.com, the Chess-Results window opens again.
    assert 'open_modal%3D%252Fchess-results%252Fchess-results-upload-modal' in (
        response.text
    )


def test_the_owner_chosen_is_kept_on_the_event(
    http: TestClient, tournament: Tournament
) -> None:
    _sign_in()
    with patch('web.sharly_chess_account.requests.request', _site):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
        assert 'Chess Club' in panel.text
        assert 'value="organizer:o1"' in panel.text

        response = http.post(
            f'/chess-results/owner/{EVENT_ID}', data={'owner': 'user:u1'}
        )
    assert response.status_code == 200
    owner = CRUtils.get_event_plugin_data(EVENT.load()).owner
    assert owner is not None
    assert (owner.type, owner.id, owner.creator_id) == ('user', 'u1', None)
    assert 'Ada Arbiter' in response.text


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

    response = http.post(f'/chess-results/forget-tournament/{EVENT_ID}/{tournament.id}')
    assert response.status_code == 200
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).tnr is None


def test_the_tournaments_of_the_account_are_offered_to_attach(
    http: TestClient, tournament: Tournament
) -> None:
    _sign_in()
    with patch('web.sharly_chess_account.requests.request', _site):
        modal = http.get(
            f'/chess-results/attach-tournament-modal/{EVENT_ID}/{tournament.id}'
        )
    assert 'value="1501491"' in modal.text
    assert 'Club open' in modal.text


def test_a_linked_event_is_uploaded_for_its_organiser(
    http: TestClient, tournament: Tournament
) -> None:
    _sign_in()
    with (
        patch('web.sharly_chess_account.requests.request', _site),
        patch.object(CRUtils, 'linked_organiser_slug', return_value='club'),
    ):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
    assert 'Chess Club' in panel.text
    assert 'name="owner"' not in panel.text
    owner = CRUtils.get_event_plugin_data(EVENT.load()).owner
    assert owner is not None
    assert (owner.type, owner.id) == ('organizer', 'o1')


def test_old_tournaments_are_added_event_by_event(
    http: TestClient, tournament: Tournament
) -> None:
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = '777'
    plugin_data.creator_id = '23456'
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)
    _sign_in()
    RECORDED.clear()
    with patch('web.sharly_chess_account.requests.request', _site):
        panel = http.get(f'/chess-results/account-panel/{EVENT_ID}')
        assert f'name="owner_{EVENT_ID}"' in panel.text
        http.post(
            f'/chess-results/adopt/{EVENT_ID}',
            data={f'owner_{EVENT_ID}': 'organizer:o1'},
        )
    assert len(RECORDED) == 1
    assert (RECORDED[0]['owner_type'], RECORDED[0]['owner_id']) == ('organizer', 'o1')
    assert RECORDED[0]['tournaments'][0]['creator_id'] == 23456
    assert CRUtils.get_tournament_plugin_data(EVENT.tournament()).account_recorded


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
        _sign_in()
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


def test_a_new_tournament_is_not_uploaded_before_signing_in(
    http: TestClient, tournament: Tournament
) -> None:
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' in _upload_button(page)
    assert 'Sign in to Sharly-Chess.com to upload a new tournament.' in page

    with patch(
        'plugins.chess_results.chess_results_controller.CRBackgroundUploader.schedule_upload'
    ) as schedule_upload:
        response = http.post(
            f'/chess-results/chess-results-upload-tournament/{EVENT_ID}/{tournament.id}'
        )
    assert response.status_code == 200
    schedule_upload.assert_not_called()


def test_a_new_tournament_is_uploaded_once_its_owner_is_chosen(
    http: TestClient, tournament: Tournament
) -> None:
    _sign_in()
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' in _upload_button(page)
    assert 'before uploading a new tournament.' in page

    with patch('web.sharly_chess_account.requests.request', _site):
        http.post(f'/chess-results/owner/{EVENT_ID}', data={'owner': 'user:u1'})
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' not in _upload_button(page)


def test_a_tournament_on_chess_results_is_uploaded_without_signing_in(
    http: TestClient, tournament: Tournament
) -> None:
    plugin_data = CRUtils.get_tournament_plugin_data(tournament)
    plugin_data.tnr = '777'
    plugin_data.creator_id = '23456'
    CRUtils.update_tournament_plugin_data(tournament, plugin_data)
    page = http.get(f'/chess-results/chess-results-upload-results/{EVENT_ID}').text
    assert ' disabled' not in _upload_button(page)
