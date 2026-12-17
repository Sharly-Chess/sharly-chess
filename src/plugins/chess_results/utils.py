import base64
import json
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import os
import random
from io import StringIO
from logging import Logger
from pathlib import Path
from typing import Any, Self, TYPE_CHECKING
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import padding
from dotenv import load_dotenv

from common import DEVEL_ENV
from common.exception import SharlyChessException
from common.i18n import _
from common.logger import get_logger
from data.event import Event
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.sqlite_database import SQLiteDatabase
from plugins.chess_results import PLUGIN_NAME, PLUGIN_DIR
from plugins.chess_results.chess_results_upload_status import (
    CRUploadStatus,
    FailureCRUploadStatus,
    NetworkFailureCRUploadStatus,
    UnexpectedFailureCRUploadStatus,
    NeverUploadedCRUploadStatus,
    ModifiedCRUploadStatus,
    UpToDateCRUploadStatus,
    OngoingCRUploadStatus,
    PendingCRUploadStatus,
    AccountRequiredFailureCRUploadStatus,
    AccountFailureCRUploadStatus,
    ClaimConflictFailureCRUploadStatus,
    DeletedFailureCRUploadStatus,
    NotAllowedFailureCRUploadStatus,
    AttachMismatchFailureCRUploadStatus,
    FinishedFailureCRUploadStatus,
)
from plugins.utils import PluginData, PluginUtils
from utils.date_time import format_datetime
from utils.entity import EntityManager
from web.controllers.base_controller import WebContext


if TYPE_CHECKING:
    from plugins.chess_results.chess_results_account import (
        CRConnection,
        CROwner,
        CRTournamentRecord,
    )

logger: Logger = get_logger()

get_data = partial(PluginUtils.get_plugin_data, PLUGIN_NAME)

CHESS_RESULTS_UPLOAD_DELAY = 3
#: Published when an event's key is refused, for the window to draw its panel again.
ACCOUNT_CHANGED_WS_EVENT = 'chess-results-account-changed'
CHESS_RESULTS_EPOCH = datetime(2000, 1, 1)


class ChessResultsCredentials:
    def __init__(
        self,
        key: str,
        iv: str,
    ):
        self.key: str = key
        self.iv: str = iv

    @classmethod
    def load(
        cls,
        file: Path,
    ) -> Self | None:
        """Reads credentials from the given file, raises SharlyChessException
        on error (logs a warning and returns None on DEVEL_ENV)."""
        try:
            with open(file) as f:
                (key, iv) = json.loads(
                    base64.b64decode(f.read().encode('ascii')).decode('ascii')
                )
            return cls(key, iv)
        except FileNotFoundError as e:
            if DEVEL_ENV:
                logger.warning(
                    f'Could not read Chess-Results credentials ({e}), '
                    'please run generate_chess_results_credentials.py.'
                )
                return None
            raise SharlyChessException(
                'Could not read Chess-Results credentials.'
            ) from None

    @staticmethod
    def dump(
        credentials_file: Path,
        key: str,
        iv: str,
    ) -> None:
        """Dumps credentials to the given file."""
        credentials_file.parent.mkdir(exist_ok=True, parents=True)
        with open(credentials_file, 'w') as f:
            f.write(
                base64.b64encode(
                    json.dumps(
                        (
                            key,
                            iv,
                        )
                    ).encode('ascii')
                ).decode('ascii')
            )


class CRUtils:
    @classmethod
    def resolve_remark(cls, tournament: Tournament) -> str | None:
        tournament_plugin_data = cls.get_tournament_plugin_data(tournament)
        if not tournament_plugin_data.remark_default:
            return tournament_plugin_data.remark or ''
        event_plugin_data = cls.get_event_plugin_data(tournament.event)
        return event_plugin_data.remark or ''

    @staticmethod
    def get_event_plugin_data(event: Event) -> ChessResultsEventPluginData:
        plugin_data = event.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, ChessResultsEventPluginData)
        return plugin_data

    @staticmethod
    def get_tournament_plugin_data(
        tournament: Tournament,
    ) -> ChessResultsTournamentPluginData:
        plugin_data = tournament.plugin_data[PLUGIN_NAME]
        assert isinstance(plugin_data, ChessResultsTournamentPluginData)
        return plugin_data

    @staticmethod
    def get_bytes_from_env(var_name: str) -> bytes:
        value = os.getenv(var_name)
        if not value:
            raise ValueError(f'Missing environment variable: {var_name}')
        return bytes.fromhex(value)

    @classmethod
    def encrypt(cls, decrypted_string: str) -> str:
        """
        Returns a HEX-encoded encrypted string (uppercase).
        """
        key = cls.get_bytes_from_env('CHESS_RESULTS_AES_KEY')
        iv = cls.get_bytes_from_env('CHESS_RESULTS_AES_IV')

        data = decrypted_string.encode('utf-8')

        padder = padding.PKCS7(128).padder()
        padded_data = padder.update(data) + padder.finalize()
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        encryptor = cipher.encryptor()

        encrypted_bytes = encryptor.update(padded_data) + encryptor.finalize()
        return encrypted_bytes.hex().upper()

    CREDENTIALS_FILE: Path = PLUGIN_DIR / '.credentials'

    @classmethod
    def dump_credentials(
        cls,
        key: str,
        iv: str,
    ) -> None:
        """Dumps the credentials to the module base64-encoded file."""
        ChessResultsCredentials.dump(cls.CREDENTIALS_FILE, key, iv)

    @classmethod
    def load_credentials(
        cls,
    ) -> None:
        """Dumps the credentials from the module base64-encoded file."""
        if credentials := ChessResultsCredentials.load(cls.CREDENTIALS_FILE):
            load_dotenv(
                stream=StringIO(
                    f'CHESS_RESULTS_AES_KEY={credentials.key}\nCHESS_RESULTS_AES_IV={credentials.iv}'
                )
            )

    @classmethod
    def tournament_public_url(cls, tournament: Tournament) -> str:
        tnr = cls.get_tournament_plugin_data(tournament).tnr
        return f'https://chess-results.com/tnr{tnr}.aspx'

    @classmethod
    def tournament_private_url(cls, tournament: Tournament) -> str:
        from plugins.chess_results.chess_results_check import settings_url

        plugin_data = cls.get_tournament_plugin_data(tournament)
        return settings_url(str(plugin_data.tnr), plugin_data.creator_id or '')

    @staticmethod
    def update_tournament_plugin_data(
        tournament: Tournament,
        plugin_data: ChessResultsTournamentPluginData,
    ) -> None:
        tournament.stored_tournament.plugin_data[PLUGIN_NAME] = (
            plugin_data.to_stored_value()
        )
        tournament.plugin_data[PLUGIN_NAME] = plugin_data
        with EventDatabase(tournament.event.uniq_id, write=True) as database:
            database.execute(
                'UPDATE tournament SET plugin_data = '
                f"json_set(plugin_data,'$.{PLUGIN_NAME}', json(?)) WHERE id = ?",
                (json.dumps(plugin_data.to_stored_value()), tournament.id),
            )

    @staticmethod
    def update_event_plugin_data(
        event: Event,
        plugin_data: ChessResultsEventPluginData,
    ) -> None:
        event.stored_event.plugin_data[PLUGIN_NAME] = plugin_data.to_stored_value()
        event.plugin_data[PLUGIN_NAME] = plugin_data
        with EventDatabase(event.uniq_id, True) as database:
            database.execute(
                'UPDATE info SET plugin_data = '
                f"json_set(plugin_data,'$.{PLUGIN_NAME}', json(?))",
                (json.dumps(plugin_data.to_stored_value()),),
            )

    @classmethod
    def resolve_tournament_upload_statuses(
        cls, tournament: Tournament
    ) -> list[CRUploadStatus]:
        from plugins.chess_results.chess_results_background_uploader import (
            CRBackgroundUploader,
        )

        plugin_data = cls.get_tournament_plugin_data(tournament)
        statuses: list[CRUploadStatus] = []

        # Last upload failure
        if plugin_data.upload_failure_id:
            status = CRUploadFailureStatusManager().get_object(
                plugin_data.upload_failure_id
            )
            statuses.append(status)

        is_modified = CRBackgroundUploader.chess_results_upload_needed(tournament)
        # Current data status
        if not plugin_data.last_upload_at:
            statuses.append(NeverUploadedCRUploadStatus())
        elif is_modified:
            statuses.append(ModifiedCRUploadStatus())
        else:
            statuses.append(UpToDateCRUploadStatus())

        # Next upload status
        if CRBackgroundUploader.is_upload_ongoing(tournament):
            statuses.append(OngoingCRUploadStatus())
        elif CRBackgroundUploader.is_upload_queued(tournament) or (
            CRBackgroundUploader.is_upload_scheduled(tournament) and is_modified
        ):
            statuses.append(PendingCRUploadStatus())
        return statuses

    @staticmethod
    def linked_organiser_slug(event: Event) -> str | None:
        """The organiser of the event on Sharly-Chess.com, when the event is
        linked to it."""
        sce_plugin_data = event.plugin_data.get('sce')
        if not getattr(sce_plugin_data, 'id', None):
            return None
        slug = getattr(sce_plugin_data, 'organiser_slug', None)
        return slug if isinstance(slug, str) else None

    @classmethod
    def owner_locked(cls, event: Event) -> bool:
        """Whether the owner of the event can no longer change: once one of
        its tournaments is on Chess-Results.com, under the owner's creator ID
        for good.

        An event no owner was chosen for, whose tournaments were uploaded or
        attached under the creator ID of this computer, has an owner chosen
        like any other.
        """
        return cls.get_event_plugin_data(event).owner is not None and any(
            cls.get_tournament_plugin_data(tournament).tnr
            for tournament in event.tournaments
        )

    @classmethod
    def tournament_owner(
        cls, tournament: Tournament
    ) -> tuple[str | None, str | None, bool]:
        """Who the tournament belongs to on Sharly-Chess.com, its creator ID,
        and whether the list the owner is read from is known.

        The owner is read from the list last fetched from the site, without
        waiting for it: a list a couple of minutes old is read again in the
        background, and the page drawn again once it has been. When there is
        no list, nothing is said of the owner rather than that there is none.
        """
        from plugins.chess_results.chess_results_account import CRAccount

        from plugins.chess_results.chess_results_background_uploader import (
            CRBackgroundUploader,
        )

        plugin_data = cls.get_tournament_plugin_data(tournament)
        if not plugin_data.tnr:
            return None, None, False
        key = cls.get_event_plugin_data(tournament.event).upload_key
        if not key:
            return None, plugin_data.creator_id, False
        CRAccount.refresh_tournaments_if_stale(
            key, CRBackgroundUploader.publish_upload_event
        )
        by_tnr = CRAccount.cached_tournaments_by_tnr(key)
        recorded = by_tnr.get(plugin_data.tnr) if by_tnr is not None else None
        if recorded:
            return recorded.owner_name, recorded.creator_id, True
        return None, plugin_data.creator_id, by_tnr is not None

    @staticmethod
    def is_linked(tournament: Tournament) -> bool:
        """Whether the tournament is one of an event on Sharly-Chess.com, and so
        belongs to the event's organiser."""
        return bool(getattr(tournament.plugin_data.get('sce'), 'id', None))

    @classmethod
    def upload_unavailable_message(cls, tournament: Tournament) -> str | None:
        """Why the tournament cannot be uploaded now, if it cannot.

        A tournament already on Chess-Results.com is uploaded as it is; a new
        one is created there only once its event is connected to
        Sharly-Chess.com, which an event linked to it is on demand.
        """
        if cls.get_tournament_plugin_data(tournament).tnr:
            return None
        event = tournament.event
        if cls.get_event_plugin_data(event).upload_key or cls.can_connect_linked(event):
            return None
        return _(
            'Sign in to Sharly-Chess.com and set the creator to upload this tournament.'
        )

    # -----------------------------------------------------------------------------
    # The event's connection to Sharly-Chess.com
    # -----------------------------------------------------------------------------

    @staticmethod
    def sign_in_name(event: Event) -> str:
        """The name a sign-in to connect the event is held under."""
        return f'{PLUGIN_NAME}:{event.uniq_id}'

    @staticmethod
    def can_connect_linked(event: Event) -> bool:
        """Whether the event is linked to an event of Sharly-Chess.com, through
        which it can be connected without anyone signing in."""
        sce_plugin_data = event.plugin_data.get('sce')
        return bool(
            getattr(sce_plugin_data, 'id', None)
            and getattr(sce_plugin_data, 'tokens', None)
        )

    @classmethod
    def store_connection(cls, event: Event, connection: CRConnection) -> None:
        event_plugin_data = cls.get_event_plugin_data(event)
        event_plugin_data.upload_key = connection.key
        event_plugin_data.set_owner(connection.owner)
        cls.update_event_plugin_data(event, event_plugin_data)

    @classmethod
    def disconnect(cls, event: Event) -> None:
        """Lets go of the event's key and of who it uploads as, to choose
        again; only before any of its tournaments is on Chess-Results.com."""
        event_plugin_data = cls.get_event_plugin_data(event)
        event_plugin_data.upload_key = None
        event_plugin_data.set_owner(None)
        cls.update_event_plugin_data(event, event_plugin_data)

    @classmethod
    def connect_linked(cls, event: Event) -> CRConnection:
        """Connects an event linked to Sharly-Chess.com through that link, for
        the organiser of the event there.

        Raises `SharlyChessException` when the site refuses or cannot be
        reached.
        """
        import requests

        from plugins.chess_results.chess_results_account import CRConnection
        from plugins.sce.sce_session import SCE_TIMEOUT, SCESession

        session = SCESession(event)
        response = session._run_with_token_validation(
            lambda: requests.post(
                session.base_event_url + '/chess-results-connection',
                headers=session.api_headers,
                timeout=SCE_TIMEOUT,
            )
        )
        connection = CRConnection.from_api(response.json()['data'])
        cls.store_connection(event, connection)
        return connection

    @classmethod
    def upload_key(cls, event: Event) -> str | None:
        """The key the event uploads with, connecting an event linked to
        Sharly-Chess.com through its link when it has none yet."""
        key = cls.get_event_plugin_data(event).upload_key
        if key or not cls.can_connect_linked(event):
            return key
        try:
            return cls.connect_linked(event).key
        except SharlyChessException as e:
            logger.warning('The event could not be connected: %s', e)
            return None

    @classmethod
    def key_refused(cls, event: Event) -> None:
        """The site no longer knows the event's key (it was revoked): the event
        has to be connected again."""
        logger.warning(
            'Event [%s]: Sharly-Chess.com refused its key, it has to be connected again.',
            event.uniq_id,
        )
        event_plugin_data = cls.get_event_plugin_data(event)
        event_plugin_data.upload_key = None
        cls.update_event_plugin_data(event, event_plugin_data)
        cls.account_changed()

    @staticmethod
    def account_changed() -> None:
        """Redraws the account panel of the Chess-Results.com window, if
        open: after the event's key is refused, or once whether one of its
        tournaments is on Chess-Results.com, which locks who it uploads as,
        may have changed."""
        from web.channels import channels_plugin

        if channels_plugin and channels_plugin._pub_queue is not None:
            channels_plugin.publish(
                {'event': ACCOUNT_CHANGED_WS_EVENT, 'data': ''}, ['ws']
            )

    @classmethod
    def source_key(cls, tournament: Tournament) -> str:
        """What the site knows this tournament by, the same on every computer
        that holds it.

        A tournament connected to Sharly-Chess.com is known by its id there,
        which every computer connected to the event shares. Any other is known
        by an identifier its event carries, which a copy of the event file
        keeps.
        """
        sce_plugin_data = tournament.plugin_data.get('sce')
        if sce_id := getattr(sce_plugin_data, 'id', None):
            return f'sce:{sce_id}'
        event_plugin_data = cls.get_event_plugin_data(tournament.event)
        if not event_plugin_data.source_uniq_id:
            event_plugin_data.source_uniq_id = uuid4().hex
            cls.update_event_plugin_data(tournament.event, event_plugin_data)
        return f'event:{event_plugin_data.source_uniq_id}:{tournament.id}'

    @classmethod
    def tournament_record(cls, tournament: Tournament) -> CRTournamentRecord:
        from plugins.chess_results.chess_results_account import CRTournamentRecord

        plugin_data = cls.get_tournament_plugin_data(tournament)
        assert plugin_data.tnr and plugin_data.creator_id
        return CRTournamentRecord(
            tnr=plugin_data.tnr,
            creator_id=plugin_data.creator_id,
            name=tournament.full_name,
            start_date=tournament.start_date,
            end_date=tournament.stop_date,
            source_key=cls.source_key(tournament),
        )

    @classmethod
    def forget_tournament(cls, tournament: Tournament, deleted: bool = False) -> None:
        """Lets go of the tournament on Chess-Results.com, so that the next
        upload creates a new one; `deleted` when it was found deleted there,
        which the window says until then.

        The site is told the old one is gone, so that it leaves the owner's
        list rather than being offered again to the other computers holding
        the tournament.
        """
        from plugins.chess_results.chess_results_account import CRAccount
        from web.sharly_chess_account import (
            AccountRefusedError,
            AccountSiteUnreachableError,
        )

        plugin_data = cls.get_tournament_plugin_data(tournament)
        key = cls.get_event_plugin_data(tournament.event).upload_key
        if plugin_data.tnr and key:
            try:
                CRAccount.mark_deleted(key, plugin_data.tnr)
            except (AccountSiteUnreachableError, AccountRefusedError) as e:
                logger.info('The site could not be told of the deletion: %s', e)
        plugin_data.deleted_tnr = plugin_data.tnr if deleted else None
        plugin_data.tnr = None
        plugin_data.creator_id = None
        plugin_data.account_recorded = False
        plugin_data.attached_unconfirmed = False
        plugin_data.last_upload_at = None
        plugin_data.upload_failure_id = None
        cls.update_tournament_plugin_data(tournament, plugin_data)
        cls.account_changed()

    @classmethod
    def attach_tournament(cls, tournament: Tournament, tnr: str) -> None:
        """Connects the tournament to one already on Chess-Results.com.

        Chess-Results does not say who created a tournament. The site is asked
        first when the event is connected, since it knows the creator ID of
        every tournament uploaded for the event's owner; otherwise the tournament is attached under the ID it was most
        likely created with: the owner's when the event has one, this
        computer's otherwise. Until it has been uploaded once, a refusal from
        Chess-Results is reported rather than taken for a deletion.
        """
        from plugins.chess_results.chess_results_account import CRAccount
        from web.sharly_chess_account import (
            AccountRefusedError,
            AccountSiteUnreachableError,
        )

        creator_id: str | None = None
        recorded = False
        if key := cls.get_event_plugin_data(tournament.event).upload_key:
            try:
                found = CRAccount.lookup(key, tnr)
                creator_id = found.creator_id if found else None
                recorded = found is not None
            except (AccountSiteUnreachableError, AccountRefusedError) as e:
                logger.info('The site could not be asked about %s: %s', tnr, e)
        if creator_id is None:
            owner = cls.get_event_plugin_data(tournament.event).owner
            creator_id = (
                owner.creator_id if owner else None
            ) or cls.install_creator_id(create=True)
        plugin_data = cls.get_tournament_plugin_data(tournament)
        plugin_data.tnr = tnr
        plugin_data.deleted_tnr = None
        plugin_data.creator_id = creator_id
        plugin_data.account_recorded = recorded
        plugin_data.attached_unconfirmed = True
        plugin_data.last_upload_at = None
        plugin_data.upload_failure_id = None
        cls.update_tournament_plugin_data(tournament, plugin_data)
        cls.account_changed()

    @staticmethod
    def events_attached_by_tnr(except_event_uniq_id: str) -> dict[str, str]:
        """The names of the other events of this computer, by the numbers on
        Chess-Results.com their tournaments upload to."""
        from data.loader import EventLoader

        events: dict[str, str] = {}
        for event_uniq_id in EventLoader().event_uniq_ids:
            if event_uniq_id == except_event_uniq_id:
                continue
            try:
                with EventDatabase(event_uniq_id) as database:
                    stored_event = database.load_stored_event()
            except Exception as e:
                logger.warning('Event [%s] could not be read: %s', event_uniq_id, e)
                continue
            for stored_tournament in stored_event.stored_tournaments:
                tnr = ChessResultsTournamentPluginData.from_stored_value(
                    stored_tournament.plugin_data.get(PLUGIN_NAME, {})
                ).tnr
                if tnr:
                    events.setdefault(tnr, stored_event.name)
        return events

    @staticmethod
    def install_creator_id(create: bool = False) -> str | None:
        """The creator ID this computer drew at random before uploads were tied
        to an account, drawn now if asked and there is none yet."""
        from plugins.manager import plugin_manager

        plugin = plugin_manager.plugins_by_id[PLUGIN_NAME]
        plugin_data = plugin.get_plugin_data()
        assert isinstance(plugin_data, ChessResultsConfigPluginData)
        if plugin_data.creator_id or not create:
            return plugin_data.creator_id
        plugin_data.creator_id = str(random.randint(1, 2**16 - 1))
        CRUtils.update_config_plugin_data(plugin_data)
        return plugin_data.creator_id

    @classmethod
    def last_owner_key(cls) -> str | None:
        from plugins.manager import plugin_manager

        plugin_data = plugin_manager.plugins_by_id[PLUGIN_NAME].get_plugin_data()
        assert isinstance(plugin_data, ChessResultsConfigPluginData)
        return plugin_data.last_owner_key

    @classmethod
    def set_last_owner_key(cls, owner_key: str) -> None:
        from plugins.manager import plugin_manager

        plugin_data = plugin_manager.plugins_by_id[PLUGIN_NAME].get_plugin_data()
        assert isinstance(plugin_data, ChessResultsConfigPluginData)
        plugin_data.last_owner_key = owner_key
        cls.update_config_plugin_data(plugin_data)

    @staticmethod
    def update_config_plugin_data(plugin_data: ChessResultsConfigPluginData) -> None:
        from database.sqlite.config.config_database import ConfigDatabase
        from plugins.manager import plugin_manager

        plugin = plugin_manager.plugins_by_id[PLUGIN_NAME]
        with ConfigDatabase(write=True) as config_database:
            stored_plugin = plugin.context.stored_plugin
            stored_plugin.plugin_data = plugin_data.to_stored_value()
            config_database.update_stored_plugin(stored_plugin)


CRUtils.load_credentials()


class CRUploadFailureStatusManager(EntityManager[FailureCRUploadStatus]):
    def entity_types(self) -> list[type[FailureCRUploadStatus]]:
        return [
            NetworkFailureCRUploadStatus,
            UnexpectedFailureCRUploadStatus,
            FinishedFailureCRUploadStatus,
            AccountRequiredFailureCRUploadStatus,
            AccountFailureCRUploadStatus,
            ClaimConflictFailureCRUploadStatus,
            NotAllowedFailureCRUploadStatus,
            AttachMismatchFailureCRUploadStatus,
            DeletedFailureCRUploadStatus,
        ]


@dataclass
class ChessResultsConfigPluginData(PluginData):
    #: The creator ID this computer drew at random before uploads were tied to
    #: a Sharly-Chess.com account, kept for the tournaments uploaded under it.
    creator_id: str | None = None
    #: The offer to add the tournaments uploaded from this computer to an
    #: account has been turned down.
    adoption_dismissed: bool = False
    #: The owner chosen last, suggested for the next event.
    last_owner_key: str | None = None

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            creator_id=stored_value.get('creator_id'),
            adoption_dismissed=stored_value.get('adoption_dismissed', False),
            last_owner_key=stored_value.get('last_owner_key'),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'creator_id': self.creator_id,
            'adoption_dismissed': self.adoption_dismissed,
            'last_owner_key': self.last_owner_key,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        return cls(
            creator_id=WebContext.form_data_to_str(data, 'creator_id'),
            adoption_dismissed=(
                previous_object.adoption_dismissed if previous_object else False
            ),
            last_owner_key=previous_object.last_owner_key if previous_object else None,
        )

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        return WebContext.values_dict_to_form_data(
            {
                'creator_id': self.creator_id,
            }
        )


@dataclass
class ChessResultsEventPluginData(PluginData):
    remark: str | None = None
    state: int | None = None
    #: The key the event uploads with, given by Sharly-Chess.com when the
    #: event was connected. It acts for the owner below only.
    upload_key: str | None = None
    #: Who the new tournaments of the event are uploaded for on
    #: Sharly-Chess.com (a person or an organiser), and its creator ID.
    owner_type: str | None = None
    owner_id: str | None = None
    owner_name: str | None = None
    owner_creator_id: str | None = None
    #: Tells this event's tournaments from those of other events on the site,
    #: so that two computers holding a copy of the event upload to the same
    #: Chess-Results tournaments. It travels with the event file.
    source_uniq_id: str | None = None

    @property
    def owner(self) -> CROwner | None:
        from plugins.chess_results.chess_results_account import CROwner

        if not self.owner_type or not self.owner_id:
            return None
        return CROwner(
            type=self.owner_type,
            id=self.owner_id,
            name=self.owner_name or '',
            creator_id=self.owner_creator_id,
        )

    def set_owner(self, owner: CROwner | None) -> None:
        self.owner_type = owner.type if owner else None
        self.owner_id = owner.id if owner else None
        self.owner_name = owner.name if owner else None
        self.owner_creator_id = owner.creator_id if owner else None

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            remark=stored_value.get('remark'),
            state=stored_value.get('state'),
            upload_key=stored_value.get('upload_key'),
            owner_type=stored_value.get('owner_type'),
            owner_id=stored_value.get('owner_id'),
            owner_name=stored_value.get('owner_name'),
            owner_creator_id=stored_value.get('owner_creator_id'),
            source_uniq_id=stored_value.get('source_uniq_id'),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'remark': self.remark,
            'state': self.state,
            'upload_key': self.upload_key,
            'owner_type': self.owner_type,
            'owner_id': self.owner_id,
            'owner_name': self.owner_name,
            'owner_creator_id': self.owner_creator_id,
            'source_uniq_id': self.source_uniq_id,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        plugin_data = cls(
            remark=WebContext.form_data_to_str(data, 'chess_results_remark'),
            state=WebContext.form_data_to_int(data, 'chess_results_state'),
        )
        if previous_object and action != 'clone':
            plugin_data.upload_key = previous_object.upload_key
            plugin_data.set_owner(previous_object.owner)
            plugin_data.source_uniq_id = previous_object.source_uniq_id
        return plugin_data

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        return WebContext.values_dict_to_form_data(
            {
                'chess_results_remark': self.remark,
                'chess_results_state': self.state,
            }
        )


@dataclass
class ChessResultsTournamentPluginData(PluginData):
    auto_upload: bool = False
    tnr: str | None = None
    creator_id: str | None = None
    last_upload_at: datetime | None = None
    last_upload_attempt_at: datetime | None = None
    upload_failure_id: str | None = None
    remark: str | None = None
    remark_default: bool = True
    #: The tournament is in the list of its owner on Sharly-Chess.com.
    account_recorded: bool = False
    #: Attached by hand to a tournament already on Chess-Results.com, and not
    #: uploaded since: a refusal then means a wrong creator ID, not a deletion.
    attached_unconfirmed: bool = False
    #: The number of the tournament before it was found deleted on
    #: Chess-Results.com, until a new one is created.
    deleted_tnr: str | None = None

    @property
    def last_upload_at_str(self) -> str:
        if not self.last_upload_at:
            return '-'
        return format_datetime(self.last_upload_at)

    @classmethod
    def from_stored_value(cls, stored_value: dict[str, Any]) -> Self:
        return cls(
            tnr=stored_value.get('tnr'),
            creator_id=stored_value.get('creator_id'),
            auto_upload=stored_value.get('auto_upload', False),
            remark=stored_value.get('remark'),
            remark_default=stored_value.get('remark_default', True),
            last_upload_at=SQLiteDatabase.load_optional_timestamp_from_database_field(
                stored_value.get('last_upload')
            ),
            last_upload_attempt_at=SQLiteDatabase.load_optional_timestamp_from_database_field(
                stored_value.get('last_upload_attempt_at')
            ),
            upload_failure_id=stored_value.get('upload_failure_id'),
            account_recorded=stored_value.get('account_recorded', False),
            attached_unconfirmed=stored_value.get('attached_unconfirmed', False),
            deleted_tnr=stored_value.get('deleted_tnr'),
        )

    def to_stored_value(self) -> dict[str, Any]:
        return {
            'tnr': self.tnr,
            'creator_id': self.creator_id,
            'auto_upload': self.auto_upload,
            'remark': self.remark,
            'remark_default': self.remark_default,
            'last_upload': SQLiteDatabase.dump_optional_datetime_to_timestamp_field(
                self.last_upload_at
            ),
            'last_upload_attempt_at': SQLiteDatabase.dump_optional_datetime_to_timestamp_field(
                self.last_upload_attempt_at
            ),
            'upload_failure_id': self.upload_failure_id,
            'account_recorded': self.account_recorded,
            'attached_unconfirmed': self.attached_unconfirmed,
            'deleted_tnr': self.deleted_tnr,
        }

    @classmethod
    def from_form_data(
        cls,
        data: dict[str, str],
        previous_object: Self | None = None,
        action: str | None = None,
    ) -> Self:
        plugin_data = cls(
            remark=WebContext.form_data_to_str(data, 'chess_results_remark'),
            remark_default=WebContext.form_data_to_bool(
                data, 'chess_results_remark_checkbox'
            ),
        )
        if previous_object:
            if action != 'clone':
                plugin_data.tnr = previous_object.tnr
                plugin_data.creator_id = previous_object.creator_id
                plugin_data.last_upload_at = previous_object.last_upload_at
                plugin_data.last_upload_attempt_at = (
                    previous_object.last_upload_attempt_at
                )
                plugin_data.upload_failure_id = previous_object.upload_failure_id
                plugin_data.account_recorded = previous_object.account_recorded
                plugin_data.attached_unconfirmed = previous_object.attached_unconfirmed
                plugin_data.deleted_tnr = previous_object.deleted_tnr
            plugin_data.auto_upload = previous_object.auto_upload
        return plugin_data

    def to_form_data(self, action: str | None = None) -> dict[str, str]:
        return WebContext.values_dict_to_form_data(
            {
                'chess_results_remark': self.remark,
                'chess_results_remark_checkbox': self.remark_default,
            }
        )
