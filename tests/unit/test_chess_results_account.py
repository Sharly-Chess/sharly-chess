"""New tournaments are uploaded to Chess-Results for the owner an event was
connected for, with the key Sharly-Chess.com gave the event; tournaments
already uploaded keep uploading as they are."""

import contextlib
import json
import os
from datetime import datetime, timedelta
from threading import Event
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

import pytest
import requests

from data.loader import EventLoader
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from plugins.chess_results.chess_results import ChessResultsPlugin
from plugins.chess_results.chess_results_background_uploader import (
    CRBackgroundUploader,
)
from plugins.chess_results.chess_results_session import ChessResultsSession
from plugins.chess_results.chess_results_upload_status import (
    AccountRequiredFailureCRUploadStatus,
    AttachMismatchFailureCRUploadStatus,
    ClaimConflictFailureCRUploadStatus,
    DeletedFailureCRUploadStatus,
    NotAllowedFailureCRUploadStatus,
)
from plugins.chess_results.chess_results_account import (
    CRAccount,
    CRConnection,
    CROwner,
)
from plugins.chess_results.utils import ChessResultsEventPluginData, CRUtils
from tests.test_config import TestUtils

EVENT_ID = 'test-chess-results-account'
TOURNAMENT_NAME = 'open'
OWNER = CROwner(type='organizer', id='org1', name='Club', creator_id='4242')
KEY = 'crk_test'

CREDENTIALS = {
    'CHESS_RESULTS_AES_KEY': '00' * 32,
    'CHESS_RESULTS_AES_IV': '00' * 16,
}


class _Response:
    def __init__(self, status_code: int, text: str = '', payload: Any = None):
        self.status_code = status_code
        self.text = text if payload is None else json.dumps(payload)
        self._payload = payload
        self.ok = status_code < 400

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(str(self.status_code))

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError('no JSON')
        return self._payload


class _ChessResults:
    """Chess-Results.com, as far as the upload talks to it."""

    def __init__(self, upload_answer: str | None = None) -> None:
        self.getkey_calls = 0
        self.uploaded_keys: list[str] = []
        self.upload_answer = upload_answer

    def get(self, url: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return _Response(
            200, '<chessresults><result sid="123" status="OK"/></chessresults>'
        )

    def post(
        self,
        url: str,
        data: Any = None,
        params: dict[str, Any] | None = None,
        **_: Any,
    ) -> Any:
        if 'GETKEY' in url or (params or {}).get('key1') == 'GETKEY':
            self.getkey_calls += 1
            return _Response(
                200,
                '<chessresults><result key="777" status="OK"/></chessresults>',
            )
        xml = data['xml'].replace('{', '<').replace('}', '>')
        self.uploaded_keys.append(xml.split(' key="', 1)[1].split('"', 1)[0])
        if self.upload_answer:
            return _Response(200, self.upload_answer)
        return _Response(200, '<chessresults><result status="OK"/></chessresults>')


class _Site:
    """Sharly-Chess.com, as far as the upload talks to it."""

    def __init__(
        self,
        claim: tuple[int, dict[str, Any]],
        record_status: int = 200,
        skipped_tnrs: list[int] | None = None,
        known_creator_ids: dict[int, int] | None = None,
        listed: list[dict[str, Any]] | None = None,
    ) -> None:
        self.listed = listed
        self.claim = claim
        self.record_status = record_status
        self.skipped_tnrs = skipped_tnrs or []
        self.known_creator_ids = known_creator_ids or {}
        self.recorded: list[dict[str, Any]] = []
        self.deleted: list[int] = []
        self.revoked = False
        self.bearers: set[str] = set()

    def request(
        self,
        method: str,
        url: str,
        json: Any = None,
        headers: dict[str, str] | None = None,
        **_: Any,
    ) -> Any:
        self.bearers.add((headers or {}).get('Authorization', ''))
        if self.revoked:
            return _Response(401, payload={'error': 'invalid_key'})
        if url.endswith('/chess-results/tournaments') and method == 'GET':
            if self.listed is None:
                return _Response(404, payload={'error': 'not_found'})
            return _Response(200, payload={'data': self.listed})
        if url.endswith('/api/chess-results/claim'):
            status, payload = self.claim
            return _Response(status, payload=payload)
        if url.endswith('/chess-results/tournaments'):
            if self.record_status >= 500:
                return _Response(self.record_status, payload={})
            self.recorded.append(json)
            return _Response(200, payload={'data': {'skippedTnrs': self.skipped_tnrs}})
        if url.endswith('/chess-results/tournaments/lookup'):
            creator_id = self.known_creator_ids.get(json['tnr'])
            data = (
                {
                    'tnr': json['tnr'],
                    'creator_id': creator_id,
                    'name': 'Open',
                    'owner': {'type': 'organizer', 'id': 'org1', 'name': 'Club'},
                }
                if creator_id
                else None
            )
            return _Response(200, payload={'data': data})
        if url.endswith('/chess-results/tournaments/deleted'):
            self.deleted.append(json['tnr'])
            return _Response(200, payload={'data': {}})
        return _Response(404, payload={'error': 'not_found'})


@pytest.mark.unit
class ChessResultsAccountTestCase(TestCase):
    def setUp(self) -> None:
        TestUtils.create_event(EVENT_ID)
        TestUtils.create_tournament(EVENT_ID, TOURNAMENT_NAME)

    def tearDown(self) -> None:
        CRAccount._tournaments_cache.clear()
        CRAccount._tournaments_asked_at.clear()
        TestUtils.delete_event(EVENT_ID)

    def _load(self) -> Tournament:
        with contextlib.suppress(KeyError):
            EventLoader.unload_event(EVENT_ID)
        # Tournaments hold their event weakly.
        self._event = EventLoader().load_event(EVENT_ID)
        return self._event.tournaments_by_name[TOURNAMENT_NAME]

    def _connect(self) -> None:
        tournament = self._load()
        CRUtils.store_connection(tournament.event, CRConnection(KEY, OWNER))

    def _set_tnr(self, tnr: str, creator_id: str) -> None:
        tournament = self._load()
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        plugin_data.tnr = tnr
        plugin_data.creator_id = creator_id
        CRUtils.update_tournament_plugin_data(tournament, plugin_data)

    @staticmethod
    def _upload(
        tournament: Tournament, chess_results: _ChessResults, site: _Site | None = None
    ) -> Any:
        site = site or _Site(claim=(500, {}))
        with (
            patch.dict(os.environ, CREDENTIALS),
            patch(
                'plugins.chess_results.chess_results_session.requests', chess_results
            ),
            patch('web.sharly_chess_account.requests.request', site.request),
        ):
            return ChessResultsSession(tournament).upload()

    def test_a_new_tournament_needs_the_event_connected(self) -> None:
        chess_results = _ChessResults()
        status = self._upload(self._load(), chess_results)
        self.assertIsInstance(status, AccountRequiredFailureCRUploadStatus)
        self.assertEqual(chess_results.getkey_calls, 0)

    def test_a_revoked_key_asks_for_the_event_to_be_connected_again(self) -> None:
        self._connect()
        chess_results = _ChessResults()
        site = _Site(claim=(200, {}))
        site.revoked = True
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, AccountRequiredFailureCRUploadStatus)
        self.assertEqual(chess_results.getkey_calls, 0)
        event_plugin_data = CRUtils.get_event_plugin_data(self._load().event)
        self.assertIsNone(event_plugin_data.upload_key)
        self.assertEqual(event_plugin_data.owner, OWNER)

    def test_a_tournament_already_uploaded_needs_no_connection(self) -> None:
        self._set_tnr('555', '31337')
        chess_results = _ChessResults()
        status = self._upload(self._load(), chess_results)
        self.assertIsNone(status)
        self.assertEqual(chess_results.uploaded_keys, ['555'])
        self.assertEqual(chess_results.getkey_calls, 0)

    def test_a_tournament_uploaded_from_another_computer_is_reused(self) -> None:
        self._connect()
        chess_results = _ChessResults()
        site = _Site(claim=(200, {'data': {'tnr': 888, 'creator_id': 4242}}))
        status = self._upload(self._load(), chess_results, site)
        self.assertIsNone(status)
        self.assertEqual(chess_results.getkey_calls, 0)
        self.assertEqual(chess_results.uploaded_keys, ['888'])
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertEqual((plugin_data.tnr, plugin_data.creator_id), ('888', '4242'))

    def test_a_new_tournament_is_created_under_the_owner_and_recorded(self) -> None:
        self._connect()
        chess_results = _ChessResults()
        site = _Site(claim=(200, {'data': {'reservation': 'r1', 'creator_id': 4242}}))
        status = self._upload(self._load(), chess_results, site)
        self.assertIsNone(status)
        self.assertEqual(site.bearers, {f'Bearer {KEY}'})
        self.assertEqual(chess_results.getkey_calls, 1)
        self.assertEqual(chess_results.uploaded_keys, ['777'])
        self.assertEqual(len(site.recorded), 1)
        self.assertEqual(site.recorded[0]['reservation'], 'r1')
        self.assertEqual(site.recorded[0]['tournaments'][0]['tnr'], 777)
        self.assertEqual(site.recorded[0]['tournaments'][0]['creator_id'], 4242)
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertTrue(plugin_data.account_recorded)

    def test_the_number_is_kept_when_the_site_cannot_record_it(self) -> None:
        self._connect()
        chess_results = _ChessResults()
        site = _Site(
            claim=(200, {'data': {'reservation': 'r1', 'creator_id': 4242}}),
            record_status=503,
        )
        self.assertIsNone(self._upload(self._load(), chess_results, site))
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertEqual(plugin_data.tnr, '777')
        self.assertFalse(plugin_data.account_recorded)

        site.record_status = 200
        self.assertIsNone(self._upload(self._load(), chess_results, site))
        self.assertEqual(chess_results.getkey_calls, 1)
        self.assertEqual(len(site.recorded), 1)
        self.assertTrue(
            CRUtils.get_tournament_plugin_data(self._load()).account_recorded
        )

    def test_a_tournament_being_created_elsewhere_is_not_created_twice(self) -> None:
        self._connect()
        chess_results = _ChessResults()
        site = _Site(claim=(409, {'error': 'conflict'}))
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, ClaimConflictFailureCRUploadStatus)
        self.assertEqual(chess_results.getkey_calls, 0)

    def test_a_tournament_deleted_on_chess_results_waits_for_an_upload_by_hand(
        self,
    ) -> None:
        self._connect()
        self._set_tnr('555', '4242')
        tournament = self._load()
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        plugin_data.auto_upload = True
        CRUtils.update_tournament_plugin_data(tournament, plugin_data)
        deleted_answer = (
            '<chessresults><result status="ERROR"/><messages>'
            '<message Text="Source-ID (Swiss-Manager Tournaments) not valid"/>'
            '</messages></chessresults>'
        )
        chess_results = _ChessResults(upload_answer=deleted_answer)
        site = _Site(claim=(200, {'data': {'reservation': 'r1', 'creator_id': 4242}}))
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, DeletedFailureCRUploadStatus)
        self.assertEqual(chess_results.uploaded_keys, ['555'])
        self.assertEqual(site.deleted, [555])
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertEqual((plugin_data.tnr, plugin_data.deleted_tnr), (None, '555'))

        chess_results.upload_answer = None
        uploader = 'plugins.chess_results.chess_results_background_uploader'
        with (
            patch(f'{uploader}.NetworkMonitor.connected', return_value=True),
            patch(f'{uploader}.ChessResultsSession') as session,
            patch.object(CRBackgroundUploader, 'publish_upload_event'),
            patch(f'{uploader}.time.sleep'),
        ):
            CRBackgroundUploader.upload_tournament(EVENT_ID, self._load().id, True)
        session.assert_not_called()
        with EventDatabase(EVENT_ID) as database:
            stored_event = database.load_stored_event()
            stored_tournament = database.get_stored_tournament(self._load().id)
        assert stored_tournament is not None
        self.assertFalse(
            CRBackgroundUploader.should_schedule_tournament_upload(
                stored_event, stored_tournament
            )
        )

        self.assertIsNone(self._upload(self._load(), chess_results, site))
        self.assertEqual(chess_results.uploaded_keys, ['555', '777'])
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertEqual((plugin_data.tnr, plugin_data.deleted_tnr), ('777', None))

    def test_a_tournament_whose_number_was_given_again_waits_for_an_upload_by_hand(
        self,
    ) -> None:
        self._connect()
        self._set_tnr('555', '4242')
        given_again_answer = (
            '<chessresults><result status="ERROR"/><messages>'
            '<message Text="Source-ID Tournament (15) different from '
            'Upload-Parameter (13) "/>'
            '</messages></chessresults>'
        )
        chess_results = _ChessResults(upload_answer=given_again_answer)
        site = _Site(claim=(200, {'data': {'reservation': 'r1', 'creator_id': 4242}}))
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, DeletedFailureCRUploadStatus)
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertEqual((plugin_data.tnr, plugin_data.deleted_tnr), (None, '555'))

    def test_a_tournament_attached_under_the_wrong_creator_is_not_recreated(
        self,
    ) -> None:
        self._connect()
        refused = (
            '<chessresults><result status="ERROR"/><messages>'
            '<message Text="Source-ID (Swiss-Manager Tournaments) not valid"/>'
            '</messages></chessresults>'
        )
        chess_results = _ChessResults(upload_answer=refused)
        site = _Site(claim=(500, {}))
        with patch('web.sharly_chess_account.requests.request', site.request):
            CRUtils.attach_tournament(self._load(), '555')
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, AttachMismatchFailureCRUploadStatus)
        self.assertEqual(chess_results.getkey_calls, 0)
        self.assertEqual(CRUtils.get_tournament_plugin_data(self._load()).tnr, '555')

    def test_a_tournament_attached_under_an_unknown_creator_is_not_recreated(
        self,
    ) -> None:
        self._connect()
        refused = (
            '<chessresults><result status="ERROR"/><messages>'
            '<message Text="CreatorID 41191 for source 13 not found"/>'
            '</messages></chessresults>'
        )
        chess_results = _ChessResults(upload_answer=refused)
        site = _Site(claim=(500, {}))
        with patch('web.sharly_chess_account.requests.request', site.request):
            CRUtils.attach_tournament(self._load(), '555')
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, AttachMismatchFailureCRUploadStatus)
        self.assertEqual(chess_results.getkey_calls, 0)
        self.assertEqual(CRUtils.get_tournament_plugin_data(self._load()).tnr, '555')

    def test_attaching_takes_the_creator_id_the_site_recorded(self) -> None:
        self._connect()
        site = _Site(claim=(500, {}), known_creator_ids={555: 1234})
        with patch('web.sharly_chess_account.requests.request', site.request):
            CRUtils.attach_tournament(self._load(), '555')
        plugin_data = CRUtils.get_tournament_plugin_data(self._load())
        self.assertEqual((plugin_data.tnr, plugin_data.creator_id), ('555', '1234'))

    def test_a_tournament_the_site_leaves_out_is_not_taken_for_recorded(
        self,
    ) -> None:
        self._connect()
        self._set_tnr('555', '31337')
        site = _Site(claim=(500, {}), skipped_tnrs=[555])
        self.assertIsNone(self._upload(self._load(), _ChessResults(), site))
        self.assertFalse(
            CRUtils.get_tournament_plugin_data(self._load()).account_recorded
        )

    def test_a_tournament_of_another_owner_is_reported(self) -> None:
        self._connect()
        chess_results = _ChessResults()
        site = _Site(claim=(403, {'error': 'not_allowed'}))
        status = self._upload(self._load(), chess_results, site)
        self.assertIsInstance(status, NotAllowedFailureCRUploadStatus)
        self.assertEqual(chess_results.getkey_calls, 0)

    def test_the_owner_of_a_new_tournament_is_shown_at_once(self) -> None:
        self._connect()
        listed = [
            {
                'tnr': 777,
                'creator_id': 4242,
                'name': 'Open',
                'owner': {'type': 'organizer', 'id': 'org1', 'name': 'Club'},
            }
        ]
        site = _Site(
            claim=(200, {'data': {'reservation': 'r1', 'creator_id': 4242}}),
            listed=listed,
        )
        self.assertIsNone(self._upload(self._load(), _ChessResults(), site))
        self.assertEqual(CRUtils.tournament_owner(self._load()), ('Club', '4242', True))

    def test_nothing_is_said_of_the_owner_when_the_site_cannot_be_read(
        self,
    ) -> None:
        self._connect()
        site = _Site(claim=(200, {'data': {'reservation': 'r1', 'creator_id': 4242}}))
        self.assertIsNone(self._upload(self._load(), _ChessResults(), site))
        self.assertEqual(CRUtils.tournament_owner(self._load()), (None, '4242', False))

    def test_a_duplicated_event_chooses_again_who_it_uploads_as(self) -> None:
        self._connect()
        self._set_tnr('555', '4242')
        with EventDatabase(EVENT_ID, write=True) as database:
            ChessResultsPlugin.on_event_duplicated(
                cast(ChessResultsPlugin, None), database
            )
        tournament = self._load()
        event_plugin_data = CRUtils.get_event_plugin_data(tournament.event)
        self.assertIsNone(event_plugin_data.upload_key)
        self.assertIsNone(event_plugin_data.owner)
        self.assertIsNone(event_plugin_data.source_uniq_id)
        self.assertIsNone(CRUtils.get_tournament_plugin_data(tournament).tnr)

    def test_the_connection_survives_saving_the_event_form(self) -> None:
        previous = ChessResultsEventPluginData(source_uniq_id='abc', upload_key=KEY)
        previous.set_owner(OWNER)
        saved = ChessResultsEventPluginData.from_form_data(
            {'chess_results_remark': 'r'}, previous_object=previous, action='update'
        )
        self.assertEqual(saved.owner, OWNER)
        self.assertEqual(saved.upload_key, KEY)
        self.assertEqual(saved.source_uniq_id, 'abc')
        cloned = ChessResultsEventPluginData.from_form_data(
            {}, previous_object=previous, action='clone'
        )
        self.assertIsNone(cloned.owner)
        self.assertIsNone(cloned.upload_key)
        self.assertIsNone(cloned.source_uniq_id)


@pytest.mark.unit
class ChessResultsOwnersRefreshTestCase(TestCase):
    def tearDown(self) -> None:
        CRAccount._tournaments_cache.clear()
        CRAccount._tournaments_asked_at.clear()

    def test_a_stale_list_is_read_again_in_the_background(self) -> None:
        listed = [
            {
                'tnr': 888,
                'creator_id': 4242,
                'name': 'Open',
                'owner': {'type': 'organizer', 'id': 'org1', 'name': 'Club'},
            }
        ]
        site = _Site(claim=(500, {}), listed=listed)
        refreshed = Event()
        CRAccount._tournaments_asked_at[KEY] = datetime.now() - timedelta(minutes=5)
        with patch('web.sharly_chess_account.requests.request', site.request):
            CRAccount.refresh_tournaments_if_stale(KEY, refreshed.set)
            self.assertTrue(refreshed.wait(5))
        by_tnr = CRAccount.cached_tournaments_by_tnr(KEY)
        assert by_tnr is not None
        self.assertEqual(by_tnr['888'].owner_name, 'Club')

    def test_a_fresh_list_is_not_read_again(self) -> None:
        refreshed = Event()
        CRAccount._tournaments_asked_at[KEY] = datetime.now()
        CRAccount.refresh_tournaments_if_stale(KEY, refreshed.set)
        self.assertFalse(refreshed.wait(0.5))
