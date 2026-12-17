import copy
from dataclasses import replace
import json
from datetime import datetime, timedelta
from functools import partial
from json import JSONDecodeError
from logging import Logger
from threading import Lock
from typing import Any, cast
from collections import defaultdict
from collections.abc import Callable
from weakref import WeakValueDictionary

import requests
from litestar.status_codes import (
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_200_OK,
    HTTP_404_NOT_FOUND,
    HTTP_412_PRECONDITION_FAILED,
)
from requests import Session, HTTPError, Response

from common.computer_identity import computer_identity
from common.exception import SharlyChessException
from common.logger import get_logger
from common.network import HOST_RESOLUTION_TIMEOUT, host_resolves
from common.sharly_chess_config import SharlyChessConfig
from data import journal
from data.event import Event
from data.journal import JournalAction, Source, coming_from
from data.loader import EventLoader
from data.player import Player, TournamentPlayer
from data.player_categories import PlayerCategory
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredTournament,
    StoredPlayer,
    StoredTournamentPlayer,
)
from plugins.fra_schools.fra_schools import FRASchoolsPlugin
from plugins.fra_schools.utils import FRASchoolsUtils
from plugins.manager import plugin_manager
from plugins.sce import PLUGIN_NAME, SCE_BASE_URL, SCE_CLIENT_ID
from plugins.sce.sce_batch import SCEBatchBuilder, is_stale_result
from plugins.sce.sce_event_status import (
    NotFoundSCEEventStatus,
    UnexpectedHttpSCEEventStatus,
    NotReachableSCEEventStatus,
)
from plugins.sce.sce_mappers import SCEAgeCategory
from plugins.sce.sce_sync_status import (
    SCESyncStatus,
    TournamentConflictsSCESyncStatus,
    OperationFailuresSCESyncStatus,
    PlayerConflictsSCESyncStatus,
    SuccessSCESyncStatus,
    PlayerDuplicatesAndConflictsSCESyncStatus,
    PlayerDuplicatesSCESyncStatus,
)
from plugins.sce.sce_data import (
    SCETokens,
    SCETournamentPluginData,
    SCEPlayerPluginData,
    SCEEventPluginData,
    SCEPlayerSyncData,
    SCETournamentSyncData,
    SCEDuplicatedPlayer,
)
from plugins.sce.utils import SCEUtils
from plugins.utils import Plugin
from utils import Utils
from utils.enum import Result
from web.channels import channels_plugin, run_on_server_loop
from web.controllers.admin.player_admin_controller import PlayerAdminController
from web.urls import build_get_url
import contextlib

logger: Logger = get_logger()

# Per-event lock to serialise token refreshes and avoid rotation race conditions
_refresh_locks: WeakValueDictionary[str, Lock] = WeakValueDictionary()
_refresh_locks_mutex = Lock()
SCE_TIMEOUT = 15


def _get_refresh_lock(event_uniq_id: str) -> Lock:
    with _refresh_locks_mutex:
        lock = _refresh_locks.get(event_uniq_id)
        if lock is None:
            lock = Lock()
            _refresh_locks[event_uniq_id] = lock
        return lock


# Only one token is handled at a time per event
# These scopes should therefore provide for all the app's features
REQUIRED_SCOPES = [
    'event:read',
    'tournaments:read',
    'tournaments:write',
    'registrations:read',
    'registrations:write',
]


class SCEStaleRegistrationException(SharlyChessException):
    """Raised when a write is refused because the registration changed on
    Sharly-Chess.com since it was read."""


class _BatchSyncCounters:
    """Mutable counter object updated by batch-op result callbacks.

    `_plan_player_sync` registers callbacks against the builder; those
    callbacks fire later when the batch response comes back and need
    somewhere to record conflict / duplicate outcomes.
    """

    def __init__(self) -> None:
        self.conflict_count: int = 0
        self.duplicate_count: int = 0
        self.failure_count: int = 0
        self.stale_count: int = 0


class SCESession(Session):
    """A requests session specialized for communication with Sharly-Chess.com."""

    def __init__(self, event: Event):
        super().__init__()
        self.event = event
        # The players whose check-in a sync brought in, by tournament
        self.new_check_in_player_ids_by_tournament_sce_id: defaultdict[
            str, set[int]
        ] = defaultdict(set)
        # The tournaments a sync added players to or took players from: their
        # pages are drawn again as a whole, as a page only puts in place the
        # rows it already shows.
        self.tournament_sce_ids_with_players_changed: set[str] = set()
        # Ops of the last sync refused because another computer changed the
        # registration first
        self.stale_count: int = 0
        # The plugins enabled in the application to create the event
        self.newly_enabled_plugins: list[Plugin] = []

    @property
    def tokens(self) -> SCETokens:
        tokens = SCEUtils.get_event_plugin_data(self.event).tokens
        assert tokens is not None
        return tokens

    @property
    def sce_event_id(self) -> str:
        event_id = SCEUtils.get_event_plugin_data(self.event).id
        assert event_id is not None
        return event_id

    @property
    def api_headers(self) -> dict[str, str]:
        return {
            'Authorization': f'Bearer {self.tokens.access_token}',
            'Content-Type': 'application/json',
        }

    @property
    def base_event_url(self) -> str:
        return SCE_BASE_URL + '/api/v1/events/' + self.sce_event_id

    def tournament_url(self, tournament_id: str) -> str:
        return self.base_event_url + '/tournaments/' + tournament_id

    def registration_url(self, tournament_id: str, registration_id: str) -> str:
        return self.tournament_url(tournament_id) + '/registrations/' + registration_id

    @property
    def registrations_batch_url(self) -> str:
        return self.base_event_url + '/registrations/batch'

    def _log_sync_operation(self, message: str, is_info: bool = False) -> None:
        full_message = (
            f'Sharly-Chess.com sync - Event [{self.event.uniq_id}] - {message}'
        )
        if is_info:
            logger.info(full_message)
        else:
            logger.debug(full_message)

    def _log_player_sync_operation(
        self, player: TournamentPlayer, message: str
    ) -> None:
        log_name = player.last_name
        if player.first_name:
            log_name += f' {player.first_name}'
        self._log_sync_operation(f'Player [{log_name}] - {message}')

    # -------------------------------------------------------------------------
    # Auth
    # -------------------------------------------------------------------------

    def _update_event_tokens(self, tokens: SCETokens | None) -> None:
        plugin_data = SCEUtils.get_event_plugin_data(self.event)
        plugin_data.tokens = tokens
        SCEUtils.update_event_plugin_data(self.event, plugin_data)

    @classmethod
    def build_oauth_url(
        cls,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        code_challenge_method: str = 'S256',
        response_type: str = 'code',
        event_id: str | None = None,
    ) -> str:
        params: dict[str, Any] = {
            'client_id': SCE_CLIENT_ID,
            'redirect_uri': redirect_uri,
            'scope': ' '.join(REQUIRED_SCOPES),
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': code_challenge_method,
            'response_type': response_type,
        }
        if event_id:
            params['event_id'] = event_id
        return build_get_url(SCE_BASE_URL, '/api/oauth/authorize', params)

    @staticmethod
    def validate_api_response(response: Response) -> None:
        """Validate a response, raising a SharlyChessException if invalid and logging the error."""
        request_log = f'{response.request.method} {response.url} {response.status_code}'
        try:
            response.raise_for_status()
            logger.debug(request_log)
        except HTTPError as e:
            logger.exception(request_log)
            with contextlib.suppress(JSONDecodeError):
                logger.exception(response.json())
            raise SharlyChessException(str(e)) from e

    @staticmethod
    def _check_reachable() -> None:
        if not host_resolves(SCE_BASE_URL):
            raise requests.ConnectionError(
                f'[{SCE_BASE_URL}] could not be resolved within '
                f'{HOST_RESOLUTION_TIMEOUT} seconds.'
            )

    @classmethod
    def get_tokens_from_code(
        cls, code: str, code_verifier: str, redirect_uri: str
    ) -> SCETokens:
        try:
            cls._check_reachable()
        except requests.ConnectionError as e:
            raise SharlyChessException(str(e)) from e
        response = requests.post(
            SCE_BASE_URL + '/api/oauth/token',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data={
                'grant_type': 'authorization_code',
                'code': code,
                'code_verifier': code_verifier,
                'client_id': SCE_CLIENT_ID,
                'redirect_uri': redirect_uri,
            },
            timeout=SCE_TIMEOUT,
        )
        cls.validate_api_response(response)
        data = response.json()
        return SCETokens(
            access_token=data['access_token'],
            refresh_token=data['refresh_token'],
            expires_at=datetime.now() + timedelta(seconds=data['expires_in']),
            device_id=computer_identity().device_id,
        )

    def refresh_tokens(self, force: bool = False) -> None:
        lock = _get_refresh_lock(self.event.uniq_id)
        with lock:
            # Re-read from DB: another thread may have already refreshed while we waited.
            # Skip only on proactive expiry refresh (not force) — if the API returned 401,
            # the token may have been externally revoked despite a future expires_at.
            fresh_event = EventLoader().load_event(self.event.uniq_id)
            fresh_tokens = SCEUtils.get_event_plugin_data(fresh_event).tokens
            if not force and fresh_tokens and fresh_tokens.expires_at > datetime.now():
                logger.debug(
                    'SCE token refresh skipped for [%s] — already refreshed by another thread.',
                    self.event.uniq_id,
                )
                # Already refreshed by another thread — adopt the new tokens
                self._update_event_tokens(fresh_tokens)
                return

            logger.debug(
                'SCE refreshing access token for [%s] (expired at %s).',
                self.event.uniq_id,
                self.tokens.expires_at,
            )
            response = requests.post(
                SCE_BASE_URL + '/api/oauth/token',
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                data={
                    'grant_type': 'refresh_token',
                    'refresh_token': self.tokens.refresh_token,
                    'client_id': SCE_CLIENT_ID,
                },
                timeout=SCE_TIMEOUT,
            )
            if response.status_code in [HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN]:
                logger.warning(
                    'SCE refresh token revoked for [%s] — re-auth required.',
                    self.event.uniq_id,
                )
                # Refresh token no longer valid, needs to be regenerated via OAuth
                self._update_event_tokens(None)
                return

            self.validate_api_response(response)
            data = response.json()
            tokens = SCETokens(
                access_token=data['access_token'],
                refresh_token=data['refresh_token'],
                expires_at=datetime.now() + timedelta(seconds=data['expires_in']),
                device_id=computer_identity().device_id,
            )
            self._update_event_tokens(tokens)
            logger.debug(
                'SCE access token refreshed for [%s], new expiry %s.',
                self.event.uniq_id,
                tokens.expires_at,
            )

    def _discard_tokens_of_other_device(self) -> None:
        """Drops the tokens when they were issued to another computer.

        A copied event file carries the refresh token of the computer it
        comes from. Refreshing it from here would have Sharly-Chess.com see
        the same token used twice and revoke it on both computers, so this
        one asks to be connected on its own instead. Tokens issued before
        computers were told apart are adopted by the first one to use them.
        """
        tokens = SCEUtils.get_event_plugin_data(self.event).tokens
        if not tokens:
            return
        device_id = computer_identity().device_id
        if tokens.device_id == device_id:
            return
        if tokens.device_id is None:
            tokens.device_id = device_id
            self._update_event_tokens(tokens)
            return
        logger.warning(
            'SCE tokens of [%s] were issued to another computer — re-auth required.',
            self.event.uniq_id,
        )
        self._update_event_tokens(None)

    def _run_with_token_validation(
        self,
        request_function: Callable[[], Response],
        skip_validation: bool = False,
    ) -> Response:
        """Wrapper on a request function which regenerates the token if they are outdated."""
        self._discard_tokens_of_other_device()
        if not SCEUtils.get_event_plugin_data(self.event).tokens:
            raise SharlyChessException(
                f'Event [{self.event.uniq_id}] - Sharly-Chess.com tokens not set'
            )
        try:
            self._check_reachable()
            if self.tokens.expires_at < datetime.now():
                logger.debug(
                    'SCE access token expired for [%s] (expired at %s) — refreshing.',
                    self.event.uniq_id,
                    self.tokens.expires_at,
                )
                self.refresh_tokens()
            if not SCEUtils.get_event_plugin_data(self.event).tokens:
                raise SharlyChessException(
                    f'Event [{self.event.uniq_id}] - refresh token revoked, re-auth required'
                )
            response = request_function()
            if response.status_code in [HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN]:
                self.refresh_tokens(force=True)
                if not SCEUtils.get_event_plugin_data(self.event).tokens:
                    raise SharlyChessException(
                        f'Event [{self.event.uniq_id}] - refresh token revoked, re-auth required'
                    )
                response = request_function()
            if not skip_validation:
                self.validate_api_response(response)
        except requests.ConnectionError as e:
            plugin_data = SCEUtils.get_event_plugin_data(self.event)
            plugin_data.status = NotReachableSCEEventStatus().id
            SCEUtils.update_event_plugin_data(self.event, plugin_data)
            raise SharlyChessException(str(e)) from e
        return response

    # -------------------------------------------------------------------------
    # Player
    # -------------------------------------------------------------------------

    def _update_registration_request(
        self,
        data: SCEPlayerSyncData,
        sce_tournament_id: str,
        sce_player_id: str,
        expected_updated_at: str | None,
    ) -> requests.Response:
        json_data = data.to_sce_data()
        if expected_updated_at:
            json_data['expected_updated_at'] = expected_updated_at
        return requests.patch(
            self.registration_url(sce_tournament_id, sce_player_id),
            headers=self.api_headers,
            json=json_data,
            timeout=SCE_TIMEOUT,
        )

    def update_sce_player(
        self,
        data: SCEPlayerSyncData,
        sce_tournament_id: str,
        sce_player_id: str,
        expected_updated_at: str | None = None,
    ) -> None:
        """Raises SCEStaleRegistrationException if the registration no
        longer has `expected_updated_at` on Sharly-Chess.com."""
        response = self._run_with_token_validation(
            partial(
                self._update_registration_request,
                data=data,
                sce_tournament_id=sce_tournament_id,
                sce_player_id=sce_player_id,
                expected_updated_at=expected_updated_at,
            ),
            skip_validation=True,
        )
        if response.status_code == HTTP_412_PRECONDITION_FAILED:
            raise SCEStaleRegistrationException(
                f'Registration [{sce_player_id}] changed on SC.com since read'
            )
        self.validate_api_response(response)

    def _delete_registration_request(
        self, sce_tournament_id: str, sce_player_id: str
    ) -> requests.Response:
        return requests.delete(
            self.registration_url(sce_tournament_id, sce_player_id),
            headers=self.api_headers,
            timeout=SCE_TIMEOUT,
        )

    def delete_sce_player(
        self,
        sce_tournament_id: str,
        sce_player_id: str,
    ) -> None:
        self._run_with_token_validation(
            partial(
                self._delete_registration_request,
                sce_tournament_id=sce_tournament_id,
                sce_player_id=sce_player_id,
            )
        )

    def _delete_local_player(self, player: TournamentPlayer) -> None:
        """Removes locally a player whose registration left the tournaments
        of this computer.

        A player who has played stays in the tournament until the arbiter
        decides to withdraw them or to register them again, because the
        removal may have been made on a computer that does not hold the
        pairings. Neither case is a deletion made here, so none is sent back
        to Sharly-Chess.com.
        """
        plugin_data = SCEUtils.get_player_plugin_data(player)
        sce_id = plugin_data.id
        plugin_data.id = None
        if player.paired_tournament is not None:
            plugin_data.deleted_id = sce_id
            plugin_data.removal_pending = True
            SCEUtils.update_player_plugin_data(player, plugin_data)
            self._log_player_sync_operation(player, 'Soft-deletion (local)')
        else:
            SCEUtils.update_player_plugin_data(player, plugin_data, write=False)
            self.event.delete_player(player)
            if sce_tournament_id := SCEUtils.get_tournament_plugin_data(
                player.tournament
            ).id:
                self.tournament_sce_ids_with_players_changed.add(sce_tournament_id)
            self._log_player_sync_operation(player, 'Deletion (local)')

    @staticmethod
    def withdraw_removed_player(player: TournamentPlayer) -> None:
        """Withdraws a player removed on Sharly-Chess.com after they played,
        with a Zero-Point Bye in every round that holds nothing for them yet."""
        plugin_data = SCEUtils.get_player_plugin_data(player)
        if not plugin_data.removal_pending:
            return
        tournament = player.tournament
        new_byes = {
            round_: Result.ZERO_POINT_BYE
            for round_ in range(tournament.current_round or 1, tournament.rounds + 1)
            if player.pairings[round_].needs_pairing
        }
        tournament.set_player_byes(player.single_tournament_player, new_byes)
        plugin_data.removal_pending = False
        SCEUtils.update_player_plugin_data(player, plugin_data)

    @staticmethod
    def register_removed_player_again(player: TournamentPlayer) -> None:
        """Keeps a player removed on Sharly-Chess.com after they played; the
        next synchronisation registers them there again."""
        plugin_data = SCEUtils.get_player_plugin_data(player)
        if not plugin_data.removal_pending:
            return
        plugin_data.deleted_id = None
        plugin_data.removal_pending = False
        plugin_data.last_sync_data = None
        plugin_data.conflict_sync_data = None
        plugin_data.conflict_updated_at = None
        SCEUtils.update_player_plugin_data(player, plugin_data)

    # -------------------------------------------------------------------------
    # Batch
    # -------------------------------------------------------------------------

    def _send_batch_request(self, ops: list[dict[str, Any]]) -> Response:
        return requests.post(
            self.registrations_batch_url,
            headers=self.api_headers,
            json={'mode': 'best_effort', 'ops': ops},
        )

    def send_batch(self, builder: SCEBatchBuilder) -> None:
        """Flush a batch builder to SC.com in chunks, invoking each op's
        on_success / on_error callback with its server result.

        Uses best_effort mode so that one bad row (e.g., duplicate FIDE ID)
        does not roll back the rest of the sync.
        """
        for chunk in builder.chunks():
            ops_payload = [op.op_dict for op in chunk]
            response = self._run_with_token_validation(
                partial(self._send_batch_request, ops=ops_payload),
                skip_validation=True,
            )
            # 200 = all ok; 207 = mixed. Anything else is a server-level error.
            if response.status_code not in (HTTP_200_OK, 207):
                self.validate_api_response(response)
            try:
                results = response.json().get('results', [])
            except JSONDecodeError:
                self.validate_api_response(response)
                return
            builder.apply_results(chunk, results)

    def _create_local_player(
        self,
        sce_id: str,
        sync_data: SCEPlayerSyncData,
        tournament: Tournament,
        database: EventDatabase,
    ) -> bool:
        """Create a local player from SC.com data.
        Return False if it already exists, True if it succeeds."""

        def log_operation(message: str) -> None:
            self._log_player_data_operation(sync_data, message)

        sce_tournament_id = SCEUtils.get_tournament_plugin_data(tournament).id
        assert sce_tournament_id is not None
        stored_player = StoredPlayer(
            id=None,
            federation=self.event.federation,
            mail=sync_data.mail,
            plugin_data={
                PLUGIN_NAME: SCEPlayerPluginData(id=sce_id).to_stored_value(),
            },
        )
        sync_data.augment_stored_player(stored_player, tournament, database=database)
        sync_data.augment_stored_player_payment(stored_player)
        duplicate_player = self.event.get_player_duplicate(stored_player, tournament)
        if not duplicate_player:
            stored_player.id = database.add_stored_player(stored_player)
            database.add_stored_tournament_player(
                StoredTournamentPlayer(
                    player_id=stored_player.id,
                    tournament_id=tournament.id,
                )
            )
            journal.record(
                self.event.uniq_id,
                JournalAction.PLAYER_ADDED,
                tournament=tournament,
                player_id=stored_player.id,
                data={
                    'player': Player.player_full_name(
                        stored_player.first_name, stored_player.last_name
                    )
                },
            )
            self.tournament_sce_ids_with_players_changed.add(sce_tournament_id)
            log_operation('Creation (local)')
            return True
        duplicate_tournament_player = duplicate_player.single_tournament_player
        local_sync_data = SCEPlayerSyncData.from_player(duplicate_tournament_player)
        sce_sync_data = copy.copy(sync_data)
        sce_sync_data.mail = None
        p_plugin_data = SCEUtils.get_player_plugin_data(duplicate_tournament_player)
        if not p_plugin_data.id and local_sync_data == sce_sync_data:
            # Match players if they are the same (handles same creation on both sides)
            p_plugin_data.id = sce_id
            p_plugin_data.deleted_id = None
            p_plugin_data.last_sync_data = sce_sync_data
            if sce_sync_data.owed is not None:
                sce_sync_data.augment_stored_player_payment(
                    duplicate_tournament_player.stored_player
                )
                database.update_stored_player(duplicate_tournament_player.stored_player)
            SCEUtils.update_player_plugin_data_from_database(
                duplicate_tournament_player, p_plugin_data, database
            )
            log_operation('Already existed on both ends, connection created')
            return True
        t_plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
        t_plugin_data.duplicated_players_by_id[sce_id] = SCEDuplicatedPlayer(
            last_name=stored_player.last_name,
            first_name=stored_player.first_name,
            duplicate_player_id=duplicate_player.id,
        )
        SCEUtils.update_tournament_plugin_data_from_database(
            tournament, t_plugin_data, database
        )
        log_operation('Local creation failed, already exists locally')
        return False

    def update_local_player(
        self, player: TournamentPlayer, data: SCEPlayerSyncData
    ) -> None:
        stored_player = player.stored_player
        before = copy.copy(stored_player)
        data.augment_stored_player(
            stored_player,
            player.tournament,
            player.rating,
            player.rating_type,
        )
        self._record_local_player_changes(player, before)
        sce_tournament_id = SCEUtils.get_tournament_plugin_data(player.tournament).id
        if sce_tournament_id != data.tournament_id:
            # Player changed tournament
            self.tournament_sce_ids_with_players_changed.update(
                filter(None, (sce_tournament_id, data.tournament_id))
            )
            new_tournament = SCEUtils.get_tournament_by_sce_id(
                self.event, data.tournament_id
            )
            self.event.move_player_to_tournament(player, new_tournament)

    def _record_local_player_changes(
        self, player: TournamentPlayer, before: StoredPlayer
    ) -> None:
        """Journal what Sharly-Chess.com changed in *player*: a check-in, a
        new name, or anything else."""
        after = player.stored_player
        old_name = Player.player_full_name(before.first_name, before.last_name)
        new_name = Player.player_full_name(after.first_name, after.last_name)
        if after.check_in != before.check_in:
            journal.record(
                self.event.uniq_id,
                JournalAction.PLAYER_CHECKED_IN
                if after.check_in
                else JournalAction.PLAYER_CHECKED_OUT,
                tournament=player.tournament,
                player_id=player.id,
                data={'player': new_name},
            )
        if new_name != old_name:
            journal.record(
                self.event.uniq_id,
                JournalAction.PLAYER_RENAMED,
                tournament=player.tournament,
                player_id=player.id,
                data={'old': old_name, 'new': new_name},
            )
        elif replace(before, check_in=after.check_in) != after:
            journal.record(
                self.event.uniq_id,
                JournalAction.PLAYER_EDITED,
                tournament=player.tournament,
                player_id=player.id,
                data={'player': new_name},
            )

    def _import_sce_payment(
        self,
        player: TournamentPlayer,
        plugin_data: SCEPlayerPluginData,
        sce_sync_data: SCEPlayerSyncData,
    ) -> None:
        """Import the fees of SC.com when they changed since the last sync,
        keeping the payments recorded locally otherwise."""
        last_sync_data = plugin_data.last_sync_data
        if sce_sync_data.owed is None or (
            last_sync_data and last_sync_data.payment == sce_sync_data.payment
        ):
            return
        sce_sync_data.augment_stored_player_payment(player.stored_player)
        if last_sync_data:
            plugin_data.last_sync_data = last_sync_data.with_payment_of(sce_sync_data)
        SCEUtils.update_player_plugin_data(
            player, plugin_data, write_stored_object=True
        )
        self._log_player_sync_operation(player, 'SC.com fees imported (local)')

    def _plan_player_sync(
        self,
        player: TournamentPlayer,
        sce_sync_data: SCEPlayerSyncData | None,
        builder: SCEBatchBuilder,
        counters: _BatchSyncCounters,
        sce_updated_at: str | None = None,
    ) -> None:
        """Emits create/update/delete ops into `builder` and registers
        callbacks that mutate plugin_data + counters after the server
        response arrives. Local-only effects (soft-delete, hard-delete,
        update_local_player) run inline since they don't touch SC.com.

        `sce_updated_at` is the `updated_at` of the registration read as
        `sce_sync_data`: updates apply only if nobody changed it since."""

        def log_operation(message: str) -> None:
            self._log_player_sync_operation(player, message)

        def count_failure(result: dict[str, Any], message: str) -> None:
            if is_stale_result(result):
                counters.stale_count += 1
                log_operation('Changed on SC.com meanwhile, merging again')
                return
            err = result.get('error') or {}
            counters.failure_count += 1
            log_operation(f'{message}: {err.get("message", "unknown error")}')

        log_name = player.last_name + (
            f' {player.first_name}' if player.first_name else ''
        )

        plugin_data = SCEUtils.get_player_plugin_data(player)
        sce_id = plugin_data.id

        # Branch A: no sce_id → either create or stay idle for soft-deleted.
        if not sce_id:
            if plugin_data.deleted_id:
                return
            sync_data = SCEPlayerSyncData.from_player(player)

            def on_create_success(result: dict[str, Any]) -> None:
                pd = SCEUtils.get_player_plugin_data(player)
                pd.id = result.get('registration_id')
                pd.last_sync_data = sync_data
                pd.duplicated_registration_id = None
                SCEUtils.update_player_plugin_data(player, pd, write_stored_object=True)
                log_operation('Creation (SC.com)')

            def on_create_error(result: dict[str, Any]) -> None:
                err = result.get('error') or {}
                if err.get('code') == 'conflict':
                    pd = SCEUtils.get_player_plugin_data(player)
                    pd.duplicated_registration_id = (
                        err.get('existing_registration_id') or 'missing_id'
                    )
                    SCEUtils.update_player_plugin_data(player, pd)
                    counters.duplicate_count += 1
                    log_operation('SC.com creation failed, already exists in SC.com')
                else:
                    counters.failure_count += 1
                    log_operation(
                        f'SC.com creation failed: {err.get("message", "unknown error")}'
                    )

            builder.add_create(
                tournament_id=sync_data.tournament_id,
                data=sync_data.to_sce_data(),
                on_success=on_create_success,
                on_error=on_create_error,
                log_label=log_name,
            )
            return

        # Branch B: remote-gone → local-only soft- or hard-delete.
        if not sce_sync_data:
            self._delete_local_player(player)
            return

        # Branch C: both ends present → tournament force + 3-way merge.
        local_sync_data = SCEPlayerSyncData.from_player(player)

        # A player who has played stays in their tournament. An update sent
        # below carries the tournament and moves them back; otherwise
        # force_tournament() sends the move alone, as a second op on the same
        # registration would be refused once the first has changed it.
        tournament_forced = (
            local_sync_data.tournament_id != sce_sync_data.tournament_id
            and player.has_real_pairings
        )
        if tournament_forced:
            sce_sync_data.tournament_id = local_sync_data.tournament_id

        def force_tournament() -> None:
            if not tournament_forced:
                return

            def on_force_success(result: dict[str, Any]) -> None:
                log_operation(
                    f'Tournament forced to [{local_sync_data.tournament_id}] (SC.com)'
                )

            def on_force_error(result: dict[str, Any]) -> None:
                count_failure(result, 'Tournament force failed')

            builder.add_update(
                registration_id=sce_id,
                tournament_id=local_sync_data.tournament_id,
                data={},
                on_success=on_force_success,
                on_error=on_force_error,
                log_label=log_name,
                expected_updated_at=sce_updated_at,
            )

        self._import_sce_payment(player, plugin_data, sce_sync_data)
        last_sync_data = plugin_data.last_sync_data
        local_check_in_updated = (
            last_sync_data
            and local_sync_data.check_in != sce_sync_data.check_in
            and local_sync_data.check_in == last_sync_data.check_in
        )

        def finalise_save(new_last_sync_data: SCEPlayerSyncData) -> None:
            pd = SCEUtils.get_player_plugin_data(player)
            pd.last_sync_data = new_last_sync_data.with_payment_of(sce_sync_data)
            SCEUtils.update_player_plugin_data(player, pd, write_stored_object=True)
            if local_check_in_updated:
                tid = getattr(pd.last_sync_data, 'tournament_id', None)
                if tid:
                    self.new_check_in_player_ids_by_tournament_sce_id[tid].add(
                        player.id
                    )

        if local_sync_data == sce_sync_data:
            force_tournament()
            if local_sync_data != last_sync_data:
                finalise_save(local_sync_data)
            return

        if sce_sync_data == last_sync_data:
            # Modified locally → push local to SC.com
            def on_local_push_success(result: dict[str, Any]) -> None:
                finalise_save(local_sync_data)
                log_operation('Local changes uploaded (SC.com)')

            def on_local_push_error(result: dict[str, Any]) -> None:
                count_failure(result, 'SC.com update failed')

            builder.add_update(
                registration_id=sce_id,
                tournament_id=local_sync_data.tournament_id,
                data=local_sync_data.changed_sce_data(sce_sync_data),
                on_success=on_local_push_success,
                on_error=on_local_push_error,
                log_label=log_name,
                expected_updated_at=sce_updated_at,
            )
            return

        if local_sync_data == last_sync_data:
            # Modified on SC.com → pull to local (no HTTP needed)
            force_tournament()
            self.update_local_player(player, sce_sync_data)
            finalise_save(sce_sync_data)
            log_operation('SC.com changes imported (local)')
            return

        # Modified on both ends.
        try:
            assert last_sync_data is not None
            merged_sync_data = local_sync_data.merge_with_other_sync_data(
                sce_sync_data, last_sync_data
            )

            def on_merge_success(result: dict[str, Any]) -> None:
                self.update_local_player(player, merged_sync_data)
                finalise_save(merged_sync_data)
                if merged_sync_data.check_in != local_sync_data.check_in:
                    self.new_check_in_player_ids_by_tournament_sce_id[
                        merged_sync_data.tournament_id
                    ].add(player.id)
                log_operation('Dual changes merged (SC.com + local)')

            def on_merge_error(result: dict[str, Any]) -> None:
                count_failure(result, 'Dual-change merge update failed')

            builder.add_update(
                registration_id=sce_id,
                tournament_id=merged_sync_data.tournament_id,
                data=merged_sync_data.changed_sce_data(sce_sync_data),
                on_success=on_merge_success,
                on_error=on_merge_error,
                log_label=log_name,
                expected_updated_at=sce_updated_at,
            )
        except SharlyChessException as e:
            force_tournament()
            plugin_data.conflict_sync_data = sce_sync_data
            plugin_data.conflict_updated_at = sce_updated_at
            SCEUtils.update_player_plugin_data(
                player, plugin_data, write_stored_object=True
            )
            counters.conflict_count += 1
            log_operation(
                f'Not mergeable dual changes, conflict created (details: {e})'
            )

    # -------------------------------------------------------------------------
    # Tournament
    # -------------------------------------------------------------------------

    def import_tournaments(self, sce_tournament_ids: list[str]) -> None:
        data = self._get_event_data(with_active_registrations=True)
        with EventDatabase(self.event.uniq_id, True) as database:
            for tournament_data in data['tournaments']:
                if tournament_data['id'] in sce_tournament_ids:
                    self._create_local_tournament(tournament_data, database)

    def _create_local_tournament(
        self, raw_data: dict[str, Any], database: EventDatabase
    ) -> None:
        sce_id = raw_data['id']
        stored_tournament = StoredTournament(
            id=None,
            name='',
            index=(
                max(tournament.index for tournament in self.event.tournaments) + 1
                if self.event.tournaments
                else 0
            ),
            plugin_data={
                PLUGIN_NAME: SCETournamentPluginData(id=sce_id).to_stored_value()
            },
        )
        sync_data = SCETournamentSyncData.from_sce_data(raw_data)
        sync_data.augment_stored_tournament(stored_tournament, self.event)
        location = raw_data.get('location')
        if location:
            # The event holds one address per tournament: give the tournament
            # its own. With one address for the whole event the field is null
            # and the tournament falls back to the event's location.
            stored_tournament.location = location['city']
        stored_tournament.id = database.add_stored_tournament(stored_tournament)
        tournament = Tournament(self.event, stored_tournament)
        self.event.tournaments_by_id[tournament.id] = tournament
        with journal.not_journaled('the players of the tournament imported'):
            for registration_data in raw_data['registrations']:
                self._create_local_player(
                    registration_data['id'],
                    SCEPlayerSyncData.from_sce_data(
                        self.event, registration_data, sce_id, with_mail=True
                    ),
                    tournament,
                    database,
                )
        tournament.record(
            JournalAction.TOURNAMENT_IMPORTED, data={'source': 'Sharly-Chess.com'}
        )

    def _create_tournament_request(
        self, data: SCETournamentSyncData
    ) -> requests.Response:
        return requests.post(
            self.base_event_url + '/tournaments',
            headers=self.api_headers,
            json=data.to_sce_data(),
            timeout=SCE_TIMEOUT,
        )

    def create_sce_tournament(self, tournament: Tournament) -> int:
        log_prefix = f'Sharly-Chess.com - Tournament [{tournament.name}] creation - '
        sync_data = SCETournamentSyncData.from_tournament(tournament)
        response = self._run_with_token_validation(
            partial(self._create_tournament_request, data=sync_data)
        )
        logger.debug(log_prefix + 'Empty tournament created')
        sce_id = response.json()['data']['id']
        plugin_data = SCETournamentPluginData(
            id=sce_id,
            last_sync_data=sync_data,
        )
        SCEUtils.update_tournament_plugin_data(tournament, plugin_data)
        event = tournament.event
        event_plugin_data = SCEUtils.get_event_plugin_data(event)
        event_plugin_data.tournament_names_by_id[sce_id] = tournament.name
        SCEUtils.update_event_plugin_data(event, event_plugin_data)
        builder = SCEBatchBuilder()
        counters = _BatchSyncCounters()
        for player in tournament.tournament_players:
            # A registration the player may hold from an earlier connection of
            # the tournament is gone with it: the player is registered anew.
            p_plugin_data = SCEUtils.get_player_plugin_data(player)
            if p_plugin_data.id or p_plugin_data.deleted_id:
                p_plugin_data.id = None
                p_plugin_data.deleted_id = None
                p_plugin_data.removal_pending = False
                p_plugin_data.last_sync_data = None
                p_plugin_data.conflict_sync_data = None
                p_plugin_data.conflict_updated_at = None
                SCEUtils.update_player_plugin_data(player, p_plugin_data)
            self._plan_player_sync(
                player,
                sce_sync_data=None,
                builder=builder,
                counters=counters,
            )
        if not builder.is_empty():
            self.send_batch(builder)
        return counters.duplicate_count

    def _update_tournament_request(
        self, data: SCETournamentSyncData, sce_tournament_id: str
    ) -> requests.Response:
        return requests.patch(
            self.tournament_url(sce_tournament_id),
            headers=self.api_headers,
            json=data.to_sce_data(),
            timeout=SCE_TIMEOUT,
        )

    def update_sce_tournament(
        self, data: SCETournamentSyncData, sce_tournament_id: str
    ) -> None:
        self._run_with_token_validation(
            partial(
                self._update_tournament_request,
                data=data,
                sce_tournament_id=sce_tournament_id,
            )
        )

    def resolve_tournament_conflict(
        self, tournament: Tournament, accept_local: bool
    ) -> None:
        plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
        if not plugin_data.id or not plugin_data.conflict_sync_data:
            return
        if accept_local:
            local_sync_data = SCETournamentSyncData.from_tournament(tournament)
            self.update_sce_tournament(local_sync_data, plugin_data.id)
            plugin_data.conflict_sync_data = local_sync_data
        else:
            plugin_data.conflict_sync_data.augment_stored_tournament(
                tournament.stored_tournament, self.event
            )
            plugin_data.last_sync_data = plugin_data.conflict_sync_data
        SCEUtils.update_tournament_plugin_data(tournament, plugin_data)

    def _sync_tournament(
        self, tournament: Tournament, tournament_data_by_id: dict[str, dict[str, Any]]
    ) -> bool:
        """Synchronize a tournament with its SC.com equivalent.
        Returns a status boolean indicating False if it has conflicts."""

        def log_operation(message: str) -> None:
            self._log_sync_operation(f'Tournament [{tournament.name}] - {message}')

        plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
        sce_tournament_id = plugin_data.id
        if not sce_tournament_id:
            return True
        plugin_data.conflict_sync_data = None
        if plugin_data.id not in tournament_data_by_id:
            plugin_data.id = None
            SCEUtils.update_tournament_plugin_data(tournament, plugin_data)
            log_operation('SC.com tournament was deleted, connection removed (local)')
            return True
        has_conflicts = False
        sce_sync_data = SCETournamentSyncData.from_sce_data(
            tournament_data_by_id[sce_tournament_id]
        )
        local_sync_data = SCETournamentSyncData.from_tournament(tournament)
        needs_saving = True
        stored_object_modified = False
        if sce_sync_data.rounds < tournament.last_paired_round:
            sce_sync_data.rounds = tournament.rounds
            self.update_sce_tournament(sce_sync_data, sce_tournament_id)
            log_operation(
                'Number of round inferior to the last paired round, '
                f'forced to {tournament.rounds} (SC.com)'
            )

        if local_sync_data == sce_sync_data:
            # Already synced
            if local_sync_data == plugin_data.last_sync_data:
                needs_saving = False
            else:
                plugin_data.last_sync_data = local_sync_data
        elif sce_sync_data == plugin_data.last_sync_data:
            # Modified locally --> update SC.com value
            self.update_sce_tournament(local_sync_data, sce_tournament_id)
            plugin_data.last_sync_data = local_sync_data
            log_operation('Local changes uploaded (SC.com)')
        elif local_sync_data == plugin_data.last_sync_data:
            # Modified on SC.com --> update locally
            plugin_data.last_sync_data = sce_sync_data
            sce_sync_data.augment_stored_tournament(
                tournament.stored_tournament, self.event
            )
            stored_object_modified = True
            log_operation('SC.com changes imported (local)')
        else:
            # Modified on both ends
            try:
                assert plugin_data.last_sync_data is not None
                merged_sync_data = local_sync_data.merge_with_other_sync_data(
                    sce_sync_data, plugin_data.last_sync_data
                )
                # Mergeable --> Update locally and on SC.com
                self.update_sce_tournament(merged_sync_data, sce_tournament_id)
                merged_sync_data.augment_stored_tournament(
                    tournament.stored_tournament, self.event
                )
                plugin_data.last_sync_data = merged_sync_data
                stored_object_modified = True
                log_operation('Dual changes merged (SC.com + local)')
            except SharlyChessException as e:
                # Not mergeable --> Create a conflict
                logger.debug(e)
                plugin_data.conflict_sync_data = sce_sync_data
                has_conflicts = True
                log_operation(
                    f'Not mergeable dual changes, conflict created (details: {e})'
                )
        # The address is the site's to give; the desktop never edits it, so it
        # is taken straight from the site rather than merged. None where the
        # event holds a single address: the tournament falls back to it.
        sce_location = tournament_data_by_id[sce_tournament_id].get('location')
        new_location = sce_location['city'] if sce_location else None
        if new_location != tournament.stored_tournament.location:
            tournament.stored_tournament.location = new_location
            stored_object_modified = True
            needs_saving = True
            log_operation('Address imported (local)')
        check_in_open = tournament_data_by_id[sce_tournament_id]['check_in_open']
        if check_in_open != plugin_data.check_in_open:
            plugin_data.check_in_open = check_in_open
            needs_saving = True
        if needs_saving:
            SCEUtils.update_tournament_plugin_data(
                tournament, plugin_data, write_stored_object=stored_object_modified
            )
        return not has_conflicts

    # -------------------------------------------------------------------------
    # Event
    # -------------------------------------------------------------------------

    def _get_event_request(self, with_active_registrations: bool = False) -> Response:
        params = {}
        if with_active_registrations:
            params['with_active_registrations'] = 'true'
        return requests.get(
            build_get_url(SCE_BASE_URL, '/api/v1/events/' + self.sce_event_id, params),
            headers=self.api_headers,
            timeout=SCE_TIMEOUT,
        )

    def _get_event_data(
        self, with_active_registrations: bool = False
    ) -> dict[str, Any]:
        response = self._run_with_token_validation(
            partial(
                self._get_event_request,
                with_active_registrations=with_active_registrations,
            ),
            skip_validation=True,
        )
        if response.status_code != HTTP_200_OK:
            stored_event = self.event.stored_event
            plugin_data = SCEEventPluginData.from_stored_value(
                stored_event.plugin_data.get(PLUGIN_NAME, {})
            )
            plugin_data.status = (
                NotFoundSCEEventStatus.static_id()
                if response.status_code == HTTP_404_NOT_FOUND
                else UnexpectedHttpSCEEventStatus.static_id()
            )
            SCEUtils.update_event_plugin_data(self.event, plugin_data)
            self.validate_api_response(response)
        return cast(dict[str, Any], response.json()['data'])

    def update_event_from_sce_event(
        self,
        is_create: bool = False,
        update_tournament_conflicts: bool = False,
        update_player_conflicts: bool = False,
    ) -> None:
        from plugins.ffe.ffe import FfePlugin
        from plugins.sce.sce import SCEPlugin

        data = self._get_event_data(
            with_active_registrations=is_create or update_player_conflicts
        )
        stored_event = self.event.stored_event
        plugin_data = SCEEventPluginData.from_stored_value(
            stored_event.plugin_data.get(PLUGIN_NAME, {})
        )
        if is_create:
            stored_event.name = EventLoader().get_unused_event_name(data['name'])
            stored_event.federation = (
                Utils.get_federation_from_alpha_2_country_code(data['country']) or 'FID'
            )
            plugins: list[Plugin] = [SCEPlugin()]
            if stored_event.federation == 'FRA':
                plugins.append(FfePlugin())
                if any(
                    'FRA_SCHOOL' in tournament_data['supplementary_fields']
                    for tournament_data in data['tournaments']
                ):
                    plugins.append(FRASchoolsPlugin())
            stored_event.enabled_plugins = [
                plugin.id
                for plugin in plugin_manager.get_plugins_with_dependencies(plugins)
            ]
            # Enabled before the players are created: the plugins read their own
            # fields of the registrations, such as the school. The plugin data of
            # the event is loaded again with the one of these plugins.
            self.newly_enabled_plugins = plugin_manager.enable_missing_plugins(
                stored_event.enabled_plugins
            )
            self.event.__dict__.pop('plugin_data', None)
            stored_event.organiser_name = data['organizer']['name']
            stored_event.prize_currency = data['currency']
            stored_event.timer_delays = SharlyChessConfig.default_timer_delays  # type: ignore[assignment]
            stored_event.timer_colors = SharlyChessConfig.timer_colors  # type: ignore[assignment]

        plugin_data.slug = data['slug']
        plugin_data.organiser_slug = data['organizer']['slug']
        plugin_data.status = data['status']
        plugin_data.tournament_names_by_id = {
            tournament_data['id']: tournament_data['name']
            for tournament_data in data['tournaments']
        }
        # None until the organiser chooses on the site: the event keeps its own
        # value, which stays editable
        school_competition: bool | None = data.get('school_competition')
        plugin_data.school_competition_from_site = school_competition is not None
        if school_competition is not None:
            FRASchoolsUtils.set_school_competition(self.event, school_competition)
        SCEUtils.update_event_plugin_data(self.event, plugin_data, write=False)

        if (
            not stored_event.organiser_home_page
            or not stored_event.organiser_home_page.startswith(SCE_BASE_URL)
        ):
            stored_event.organiser_home_page = build_get_url(
                SCE_BASE_URL, f'/o/{plugin_data.organiser_slug}'
            )
        age_categories = [
            PlayerCategory.from_id(SCEAgeCategory.core_id_from_sce_id(sce_category))
            for sce_category in data['age_categories']
        ]
        stored_event.age_categories = [
            category.id for category in sorted(age_categories)
        ]
        stored_event.age_category_base_date = (
            datetime.fromisoformat(data['age_category_base_date']).date()
            if data['age_category_base_date']
            else None
        )
        stored_event.age_category_change_month = data['age_category_change_month']
        stored_event.allow_multi_tournament_players = data[
            'allow_multiple_tournament_registrations'
        ]
        # The event's address is its own, kept in step with the site. With one
        # address per tournament the site clears it and each tournament carries
        # its own.
        stored_event.location = data['city']
        with EventDatabase(stored_event.uniq_id, True) as database:
            with journal.not_journaled(
                'the event settings kept in step with Sharly-Chess.com'
            ):
                database.update_stored_event(stored_event)
            if is_create:
                for tournament_data in data['tournaments']:
                    self._create_local_tournament(tournament_data, database)
        if is_create:
            new_uniq_id = EventLoader().get_unused_event_uniq_id(data['slug'])
            EventDatabase(self.event.uniq_id).rename(new_uniq_id)
            stored_event.uniq_id = new_uniq_id
        elif update_tournament_conflicts or update_player_conflicts:
            tournament_data_by_id = {
                tournament_data['id']: tournament_data
                for tournament_data in data['tournaments']
            }
            self._update_conflicts(
                tournament_data_by_id,
                update_tournament_conflicts,
                update_player_conflicts,
            )

    def _update_conflicts(
        self,
        tournament_data_by_id: dict[str, dict[str, Any]],
        update_tournament_conflicts: bool,
        update_player_conflicts: bool,
    ) -> None:
        sce_player_sync_data_by_id: dict[str, SCEPlayerSyncData] = {}
        sce_updated_at_by_id: dict[str, str | None] = {}
        if update_player_conflicts:
            sce_tournament_ids = {
                SCEUtils.get_tournament_plugin_data(tournament).id
                for tournament in self.event.tournaments
            }
            for sce_tournament_id, tournament_data in tournament_data_by_id.items():
                if sce_tournament_id not in sce_tournament_ids:
                    continue
                for registration_data in tournament_data['registrations']:
                    sce_player_sync_data_by_id[registration_data['id']] = (
                        SCEPlayerSyncData.from_sce_data(
                            self.event, registration_data, sce_tournament_id
                        )
                    )
                    sce_updated_at_by_id[registration_data['id']] = (
                        registration_data.get('updated_at')
                    )

        for tournament in self.event.tournaments:
            plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
            if not plugin_data.id:
                continue
            if plugin_data.id not in tournament_data_by_id:
                plugin_data.id = None
                plugin_data.conflict_sync_data = None
                SCEUtils.update_tournament_plugin_data(tournament, plugin_data)
                continue
            if update_tournament_conflicts and plugin_data.conflict_sync_data:
                sce_sync_data = SCETournamentSyncData.from_sce_data(
                    tournament_data_by_id[plugin_data.id]
                )
                if sce_sync_data != plugin_data.conflict_sync_data:
                    plugin_data.conflict_sync_data = sce_sync_data
                    SCEUtils.update_tournament_plugin_data(tournament, plugin_data)
            if not update_player_conflicts:
                continue
            for player in tournament.tournament_players:
                player_plugin_data = SCEUtils.get_player_plugin_data(player)
                if (
                    not player_plugin_data.id
                    or not player_plugin_data.conflict_sync_data
                ):
                    continue
                sce_player_sync_data = sce_player_sync_data_by_id.get(
                    player_plugin_data.id
                )
                sce_updated_at = sce_updated_at_by_id.get(player_plugin_data.id)
                if sce_player_sync_data and (
                    sce_player_sync_data != player_plugin_data.conflict_sync_data
                    or sce_updated_at != player_plugin_data.conflict_updated_at
                ):
                    player_plugin_data.conflict_sync_data = sce_player_sync_data
                    player_plugin_data.conflict_updated_at = sce_updated_at
                    SCEUtils.update_player_plugin_data(player, player_plugin_data)

    def _log_player_data_operation(self, data: SCEPlayerSyncData, message: str) -> None:
        log_name = data.last_name
        if data.first_name:
            log_name += f' {data.first_name}'
        self._log_sync_operation(f'Player [{log_name}] - {message}')

    def sync_event(self) -> SCESyncStatus:
        """Synchronize the event with its SC.com equivalent.
        Raises a SharlyChessException if it fails."""
        # What the synchronisation changes comes from Sharly-Chess.com, on
        # behalf of whoever started it, if anybody.
        with coming_from(Source.plugin('Sharly-Chess.com')):
            return self._sync_event()

    def _sync_event(self) -> SCESyncStatus:
        self._log_sync_operation('Sync started', is_info=True)
        builder = SCEBatchBuilder()
        batch_counters = _BatchSyncCounters()
        data = self._get_event_data(with_active_registrations=True)
        tournament_data_by_id = {
            tournament_data['id']: tournament_data
            for tournament_data in data['tournaments']
        }
        tournament_conflict_count = 0
        sce_tournaments = SCEUtils.get_event_sce_tournaments(self.event)
        for tournament in sce_tournaments:
            if not self._sync_tournament(tournament, tournament_data_by_id):
                tournament_conflict_count += 1
        if tournament_conflict_count:
            self._log_sync_operation(
                f'{tournament_conflict_count} tournament(s) have conflicts',
                is_info=True,
            )

        sce_tournaments = SCEUtils.get_event_sce_tournaments(self.event)
        sce_tournament_ids = {
            SCEUtils.get_tournament_plugin_data(tournament).id
            for tournament in sce_tournaments
        }
        # Registrations of the whole event: a player moved to a tournament
        # this computer does not hold is told apart from a deleted one.
        sce_player_sync_data_by_id: dict[str, SCEPlayerSyncData] = {}
        # Sent back with each write, so that it is refused if the registration
        # changed since this download
        sce_updated_at_by_id: dict[str, str | None] = {}
        for tournament_data in data['tournaments']:
            sce_id = tournament_data['id']
            for registration_data in tournament_data['registrations']:
                sce_player_sync_data_by_id[registration_data['id']] = (
                    SCEPlayerSyncData.from_sce_data(
                        self.event, registration_data, sce_id, with_mail=True
                    )
                )
                sce_updated_at_by_id[registration_data['id']] = registration_data.get(
                    'updated_at'
                )

        local_sce_player_ids: list[str] = []
        soft_deleted_players_by_id: dict[str, TournamentPlayer] = {}
        duplicate_count = 0

        # Deleted on SC.com, or moved to a tournament not held here --> delete
        # locally. A player who has played and was moved stays: planning forces
        # them back into their tournament.
        # Execute first to avoid duplicates on SC.com creations
        for tournament in sce_tournaments:
            for player in list(tournament.tournament_players):
                p_sce_id = SCEUtils.get_player_plugin_data(player).id
                if not p_sce_id:
                    continue
                p_sce_sync_data = sce_player_sync_data_by_id.get(p_sce_id)
                moved_away = (
                    p_sce_sync_data is not None
                    and p_sce_sync_data.tournament_id not in sce_tournament_ids
                    and not player.has_real_pairings
                )
                if p_sce_sync_data is None or moved_away:
                    self._delete_local_player(player)

        for tournament in sce_tournaments:
            t_plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
            if t_plugin_data.duplicated_players_by_id:
                t_plugin_data.duplicated_players_by_id = {}
                SCEUtils.update_tournament_plugin_data(tournament, t_plugin_data)
            for player in tournament.tournament_players:
                plugin_data = SCEUtils.get_player_plugin_data(player)
                if plugin_data.id:
                    local_sce_player_ids.append(plugin_data.id)
                elif plugin_data.deleted_id:
                    soft_deleted_players_by_id[plugin_data.deleted_id] = player

        event_plugin_data = SCEUtils.get_event_plugin_data(self.event)
        # Track SC.com deletes that succeeded so failed ones stay queued for retry.
        succeeded_delete_ids: set[str] = set()
        for sce_player_id, sce_sync_data in sce_player_sync_data_by_id.items():
            if sce_player_id in local_sce_player_ids:
                continue
            if sce_player_id in soft_deleted_players_by_id:
                player = soft_deleted_players_by_id[sce_player_id]
                plugin_data = SCEUtils.get_player_plugin_data(player)
                plugin_data.id = plugin_data.deleted_id
                plugin_data.deleted_id = None
                plugin_data.removal_pending = False
                SCEUtils.update_player_plugin_data(
                    player, plugin_data, write_stored_object=True
                )
                self._log_player_data_operation(
                    sce_sync_data, 'Restored after soft-deletion (local)'
                )
                continue
            if sce_sync_data.tournament_id not in sce_tournament_ids:
                if sce_player_id in event_plugin_data.deleted_player_ids:
                    # Moved since to a tournament not held here: the move
                    # supersedes the deletion.
                    succeeded_delete_ids.add(sce_player_id)
                    self._log_player_data_operation(
                        sce_sync_data,
                        'Deletion dropped, moved to a tournament not held here',
                    )
                continue
            if sce_player_id in event_plugin_data.deleted_player_ids:
                # Deleted locally --> delete on SC.com
                label = sce_sync_data.last_name + (
                    f' {sce_sync_data.first_name}' if sce_sync_data.first_name else ''
                )

                def on_delete_success(
                    _r: dict[str, Any], pid: str = sce_player_id
                ) -> None:
                    succeeded_delete_ids.add(pid)

                def on_delete_error(
                    r: dict[str, Any],
                    pid: str = sce_player_id,
                    lbl: str = label,
                ) -> None:
                    err = r.get('error') or {}
                    # 404 = already gone on SC.com → treat as success so we
                    # don't keep retrying forever.
                    if err.get('code') == 'not_found':
                        succeeded_delete_ids.add(pid)
                        self._log_sync_operation(
                            f'Player [{lbl}] - Already deleted on SC.com (treated as success)'
                        )
                    elif is_stale_result(r):
                        batch_counters.stale_count += 1
                        self._log_sync_operation(
                            f'Player [{lbl}] - Changed on SC.com meanwhile, merging again'
                        )
                    else:
                        batch_counters.failure_count += 1
                        self._log_sync_operation(
                            f'Player [{lbl}] - SC.com delete failed: '
                            f'{err.get("message", "unknown error")} (will retry next sync)'
                        )

                builder.add_delete(
                    registration_id=sce_player_id,
                    on_success=on_delete_success,
                    on_error=on_delete_error,
                    log_label=label,
                    expected_updated_at=sce_updated_at_by_id[sce_player_id],
                )
                self._log_player_data_operation(sce_sync_data, 'Deletion (SC.com)')
            else:
                # New player --> create locally
                tournament = SCEUtils.get_tournament_by_sce_id(
                    self.event, sce_sync_data.tournament_id
                )
                with EventDatabase(self.event.uniq_id, True) as database:
                    if not self._create_local_player(
                        sce_player_id,
                        sce_sync_data,
                        tournament,
                        database,
                    ):
                        duplicate_count += 1

        for sce_sync_data in sce_player_sync_data_by_id.values():
            # Reset to allow object comparison
            sce_sync_data.mail = None

        for tournament in sce_tournaments:
            # Snapshot the view: planning may move/delete players in the
            # underlying tournament_players_by_id dict.
            players = list(tournament.tournament_players)
            for player in players:
                player_sce_id = SCEUtils.get_player_plugin_data(player).id or ''
                self._plan_player_sync(
                    player,
                    sce_player_sync_data_by_id.get(player_sce_id),
                    builder,
                    batch_counters,
                    sce_updated_at_by_id.get(player_sce_id),
                )
        if not builder.is_empty():
            self.send_batch(builder)
        self.stale_count = batch_counters.stale_count
        conflict_count = batch_counters.conflict_count
        duplicate_count += batch_counters.duplicate_count
        self._publish_new_checkins()

        event_plugin_data.deleted_player_ids = [
            pid
            for pid in event_plugin_data.deleted_player_ids
            if pid not in succeeded_delete_ids
        ]
        event_plugin_data.last_sync_at = datetime.now()
        SCEUtils.update_event_plugin_data(self.event, event_plugin_data)
        message = 'Sync completed'
        if tournament_conflict_count:
            message += f', {tournament_conflict_count} tournament conflicts'
        if conflict_count:
            message += f', {conflict_count} player conflicts'
        if duplicate_count:
            message += f', {duplicate_count} duplicated players'
        if batch_counters.failure_count:
            message += f', {batch_counters.failure_count} changes not sent'
        if batch_counters.stale_count:
            message += (
                f', {batch_counters.stale_count} changes to merge again'
                ' (changed on SC.com meanwhile)'
            )
        self._log_sync_operation(message, is_info=True)
        if batch_counters.failure_count:
            return OperationFailuresSCESyncStatus()
        if tournament_conflict_count:
            return TournamentConflictsSCESyncStatus()
        if conflict_count and duplicate_count:
            return PlayerDuplicatesAndConflictsSCESyncStatus()
        if conflict_count:
            return PlayerConflictsSCESyncStatus()
        if duplicate_count:
            return PlayerDuplicatesSCESyncStatus()
        return SuccessSCESyncStatus()

    def _publish_new_checkins(self) -> None:
        """Tells the pages of the tournaments what the sync changed in their
        check-ins: the players whose check-in changed, or any player of the
        tournaments the sync added players to or took players from."""
        checked_in = self.new_check_in_player_ids_by_tournament_sce_id
        whole = self.tournament_sce_ids_with_players_changed
        for sce_id in checked_in.keys() | whole:
            run_on_server_loop(
                partial(
                    PlayerAdminController.publish_new_checkin,
                    channels_plugin,
                    SCEUtils.get_tournament_by_sce_id(self.event, sce_id),
                    None if sce_id in whole else set(checked_in[sce_id]),
                )
            )
        checked_in.clear()
        whole.clear()

    def _upload_tournament_results_request(
        self, sce_tournament_id: str, payload: dict
    ) -> Response:
        return requests.put(
            self.base_event_url + f'/tournaments/{sce_tournament_id}/results',
            headers=self.api_headers,
            data=json.dumps(payload),
            timeout=SCE_TIMEOUT,
        )

    def upload_tournament_results(
        self, sce_tournament_id: str, payload: dict
    ) -> tuple[int, dict]:
        """Upload tournament results to SCE. Returns (status_code, response_body)."""
        response = self._run_with_token_validation(
            partial(
                self._upload_tournament_results_request, sce_tournament_id, payload
            ),
            skip_validation=True,
        )
        try:
            body = response.json()
        except Exception:
            body = {}
        return response.status_code, body

    def _get_event_check_in_schedules_request(self) -> Response:
        return requests.get(
            self.base_event_url + '/check-in',
            headers=self.api_headers,
            timeout=SCE_TIMEOUT,
        )

    def update_event_check_in_schedules(self) -> None:
        response = self._run_with_token_validation(
            self._get_event_check_in_schedules_request
        )
        data = response.json()['data']
        schedule_data_by_id = {
            schedule_data['id']: schedule_data for schedule_data in data['schedules']
        }
        for tournament_data in data['tournaments']:
            tournament = SCEUtils.get_optional_tournament_by_sce_id(
                self.event, tournament_data['id']
            )
            if not tournament:
                continue
            plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
            old_plugin_data = copy.copy(plugin_data)
            plugin_data.check_in_open = tournament_data['check_in_open']
            if schedule_id := tournament_data['schedule_id']:
                schedule_data = schedule_data_by_id[schedule_id]
                date_str = schedule_data['opens_at_date']
                time_str = schedule_data['opens_at_time']
                plugin_data.check_in_opens_at = (
                    datetime.fromisoformat(date_str + ' ' + time_str)
                    if date_str and time_str
                    else None
                )
                date_str = schedule_data['closes_at_date']
                time_str = schedule_data['closes_at_time']
                plugin_data.check_in_closes_at = (
                    datetime.fromisoformat(date_str + ' ' + time_str)
                    if date_str and time_str
                    else None
                )
            else:
                plugin_data.check_in_opens_at = None
                plugin_data.check_in_closes_at = None

            if plugin_data != old_plugin_data:
                SCEUtils.update_tournament_plugin_data(tournament, plugin_data)

    def _open_tournament_check_in_request(self, tournament_id: str) -> Response:
        return requests.post(
            self.tournament_url(tournament_id) + '/check-in',
            headers=self.api_headers,
            timeout=SCE_TIMEOUT,
        )

    def _close_tournament_check_in_request(self, tournament_id: str) -> Response:
        return requests.delete(
            self.tournament_url(tournament_id) + '/check-in',
            headers=self.api_headers,
            timeout=SCE_TIMEOUT,
        )

    def toggle_tournament_check_in(self, tournament: Tournament) -> None:
        plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
        sce_id = plugin_data.id
        if not sce_id:
            raise ValueError('Tournament not linked to Sharly-Chess.com')
        check_in_open = plugin_data.check_in_open
        request_function = (
            self._close_tournament_check_in_request
            if check_in_open
            else self._open_tournament_check_in_request
        )
        self._run_with_token_validation(partial(request_function, tournament_id=sce_id))
        plugin_data.check_in_open = not check_in_open
        SCEUtils.update_tournament_plugin_data(tournament, plugin_data)
        tournament.record(
            JournalAction.CHECK_IN_CLOSED
            if check_in_open
            else JournalAction.CHECK_IN_OPENED,
            data={'source': 'Sharly-Chess.com'},
        )
