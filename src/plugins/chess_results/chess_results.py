from types import ModuleType
from typing import Any, TYPE_CHECKING
from collections.abc import Iterable

from packaging.version import Version

from common.i18n import _
from data.print_documents import QRCodeType
from database.sqlite.event.event_database import EventDatabase
from plugins.chess_results import migrations, MAX_TIE_BREAKS, PLUGIN_NAME
from plugins.chess_results.chess_results_background_uploader import CRBackgroundUploader
from data.loader import EventLoader
from plugins.chess_results.chess_results_controller import (
    ChessResultsController,
)
from plugins.chess_results.chess_results_qrcode import ChessResultsQRCodeType
from plugins.chess_results.utils import (
    CHESS_RESULTS_UPLOAD_DELAY,
    ChessResultsConfigPluginData,
    ChessResultsEventPluginData,
    ChessResultsTournamentPluginData,
    CRUtils,
)
from plugins.hookspec import hookimpl, hookspec
from plugins.migration import PluginMigrationManager
from plugins.utils import (
    NavDataTransferItem,
    Plugin,
    PluginData,
    TournamentConnectionField,
)
from web.admin.collection import ListColumn
from web.controllers.base_controller import BaseController

if TYPE_CHECKING:
    from data.event import Event
    from database.sqlite.event.event_store import StoredEvent
    from data.tournament import Tournament
    from database.sqlite.event.event_store import StoredTournament
    from web.admin.collection import AdminCollectionSpec
    from data.player import Player


class ChessResultsPluginHooks:
    @hookspec(firstresult=True)
    def get_chess_results_club_name(self, player: Player) -> str | None:
        """The name uploaded to Chess-Results.com as the club of a player,
        in place of the name of their club."""


class ChessResultsPlugin(Plugin[ChessResultsConfigPluginData]):
    data_class = ChessResultsConfigPluginData

    @staticmethod
    def static_id() -> str:
        return PLUGIN_NAME

    @staticmethod
    def static_name() -> str:
        return _('Chess-Results.com')

    @property
    def description(self) -> str:
        return _('Uploading of tournaments to Chess-Results.com.')

    @property
    def hookspecs(self) -> type | None:
        return ChessResultsPluginHooks

    @property
    def keywords(self) -> list[str]:
        return ['chess-results', 'chessresults', 'upload', 'results']

    @property
    def doc_markdown(self) -> str:
        return '\n\n'.join(
            [
                _(
                    'Chess-Results.com publishes the pairings and the standings of '
                    'tournaments all over the world.'
                ),
                _(
                    '- the tournament uploaded on demand from its card, or '
                    'automatically as soon as its data changes;\n'
                    '- new tournaments uploaded for you or one of your organisers, '
                    'once signed in to Sharly-Chess.com, which keeps the list of '
                    'them;\n'
                    '- a link to the page of the tournament on Chess-Results.com.'
                ),
            ]
        )

    @property
    def version(self) -> Version:
        return Version('1.0.0')

    @property
    def base_migration_module(self) -> ModuleType:
        return migrations

    @hookimpl
    def get_event_migration_manager(
        self, event_database: EventDatabase
    ) -> PluginMigrationManager:
        return self.get_migration_manager(event_database)

    @property
    def event_form_fields_template(self) -> str:
        return '/chess_results_event_form_fields.html'

    def used_by_stored_tournament(
        self, stored_event: StoredEvent, stored_tournament: StoredTournament
    ) -> bool:
        cr_data = stored_tournament.plugin_data.get(PLUGIN_NAME, {})
        return cr_data.get('tnr', None) is not None

    # ---------------------------------------------------------------------------------
    # Initialisation and configuration
    # ---------------------------------------------------------------------------------

    @property
    def controllers(self) -> list[type[BaseController]]:
        return [ChessResultsController]

    @hookimpl
    def get_base_admin_template_context(self) -> dict[str, Any]:
        return {
            'CHESS_RESULTS_UPLOAD_DELAY': CHESS_RESULTS_UPLOAD_DELAY,
        }

    # ---------------------------------------------------------------------------------
    # Events
    # ---------------------------------------------------------------------------------

    @hookimpl
    def on_event_duplicated(self, event_database: EventDatabase) -> None:
        stored_tournaments = event_database.load_stored_tournaments()
        for stored_tournament in stored_tournaments:
            old_plugin_data = ChessResultsTournamentPluginData.from_stored_value(
                stored_tournament.plugin_data.get(PLUGIN_NAME, {})
            )

            # Only retain the remark setting
            # We don't retain the auto_upload setting since that would cause an immediate upload of the tournament since
            # we don't need an other fields to be set in order to do an upload.
            new_plugin_data = ChessResultsTournamentPluginData(
                remark=old_plugin_data.remark,
                remark_default=old_plugin_data.remark_default,
            )
            stored_tournament.plugin_data[PLUGIN_NAME] = (
                new_plugin_data.to_stored_value()
            )
            event_database.update_stored_tournament(stored_tournament)
        # The copy is a new event: its tournaments are not those of the
        # original on Sharly-Chess.com, and who it uploads as is chosen
        # again, with a key of its own.
        paths = ', '.join(
            f"'$.{PLUGIN_NAME}.{name}'"
            for name in (
                'source_uniq_id',
                'upload_key',
                'owner_type',
                'owner_id',
                'owner_name',
                'owner_creator_id',
            )
        )
        event_database.execute(
            f'UPDATE info SET plugin_data = json_remove(plugin_data, {paths})'
        )

    @hookimpl
    def on_event_restored(
        self,
        event_database: EventDatabase,
        previous_stored_event: StoredEvent | None,
    ) -> None:
        """Gives the restored tournaments back the Chess-Results tournament
        they were uploaded to.

        A backup taken before the first upload holds no tournament number, and
        uploading again would open a second tournament on Chess-Results while
        the one whose address has been published stopped being updated.
        """
        if previous_stored_event is None:
            return
        previous_by_id = {
            stored_tournament.id: stored_tournament
            for stored_tournament in previous_stored_event.stored_tournaments
        }
        for stored_tournament in event_database.load_stored_tournaments():
            previous = previous_by_id.get(stored_tournament.id)
            if previous is None:
                continue
            previous_plugin_data = ChessResultsTournamentPluginData.from_stored_value(
                previous.plugin_data.get(PLUGIN_NAME, {})
            )
            plugin_data = ChessResultsTournamentPluginData.from_stored_value(
                stored_tournament.plugin_data.get(PLUGIN_NAME, {})
            )
            if plugin_data.tnr or not previous_plugin_data.tnr:
                continue
            plugin_data.tnr = previous_plugin_data.tnr
            plugin_data.creator_id = previous_plugin_data.creator_id
            plugin_data.account_recorded = previous_plugin_data.account_recorded
            stored_tournament.plugin_data[PLUGIN_NAME] = plugin_data.to_stored_value()
            event_database.update_stored_tournament(stored_tournament)

    @hookimpl
    def get_event_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, ChessResultsEventPluginData

    # ---------------------------------------------------------------------------------
    # Tournaments
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_tournament_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, ChessResultsTournamentPluginData

    @hookimpl
    def is_tournament_uploaded(self, tournament: Tournament) -> bool:
        return self.used_by_stored_tournament(
            tournament.event.stored_event, tournament.stored_tournament
        )

    @hookimpl
    def on_tournament_data_updated(
        self, stored_event: StoredEvent, stored_tournament: StoredTournament
    ) -> None:
        # This hook being called for most database writes, it needs to be optimized
        if not CRBackgroundUploader.should_schedule_tournament_upload(
            stored_event, stored_tournament
        ):
            return
        event = EventLoader().load_event(stored_event.uniq_id)
        tournament_id = stored_tournament.id
        assert tournament_id is not None
        tournament = event.tournaments_by_id[tournament_id]
        CRBackgroundUploader.schedule_upload(tournament)

    @hookimpl
    def get_tournament_form_fields_template_and_data(
        self, event: Event, tournament: Tournament | None
    ) -> tuple[str, dict[str, Any]]:
        return '/chess_results_tournament_form_fields.html', {}

    @hookimpl
    def get_tournament_page_template_context(self) -> dict[str, Any]:
        return {'cr_utils': CRUtils}

    @hookimpl
    def get_tournament_connection_field(
        self, tournament: Tournament
    ) -> TournamentConnectionField | None:
        if not CRUtils.get_tournament_plugin_data(tournament).tnr:
            return None
        return TournamentConnectionField(
            label=_('Chess-Results'),
            template='/chess_results_tournament_connection_value.html',
        )

    @hookimpl
    def extend_admin_collection(
        self,
        collection_key: str,
        collection_spec: AdminCollectionSpec,
        event: Event | None,
    ) -> None:
        if collection_key != 'tournaments':
            return
        collection_spec.ensure_list_column(
            ListColumn('transfer', label=_('Transfer')),
            before='actions',
        )

    @hookimpl
    def get_tournament_card_action_menu_items_template(self) -> str:
        return '/chess_results_tournament_card_action_menu_items.html'

    @hookimpl
    def get_tournament_tie_breaks_warning_message(
        self, tournament: Tournament
    ) -> str | None:
        if not CRUtils.get_tournament_plugin_data(tournament).tnr:
            return None
        if len(tournament.tie_breaks) > MAX_TIE_BREAKS:
            return _(
                'Chess-Results.com only displays {max} tie-breaks. '
                'However, the rankings remain the same as in Sharly Chess.'
            ).format(max=MAX_TIE_BREAKS)
        return None

    # ---------------------------------------------------------------------------------
    # Upload
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_nav_data_transfer_items(
        self, event: Event
    ) -> Iterable[NavDataTransferItem]:
        return [
            NavDataTransferItem(
                key='chess_results_upload',
                title=_('Chess-Results.com'),
                icon_path='/images/chess-results.png',
                modal_route_name='chess-results-upload-modal',
                has_upload_error=any(
                    plugin_data.tnr and plugin_data.upload_failure_id
                    for tournament in event.tournaments
                    if (plugin_data := CRUtils.get_tournament_plugin_data(tournament))
                ),
            )
        ]

    # ---------------------------------------------------------------------------------
    # QR code
    # ---------------------------------------------------------------------------------

    @hookimpl
    def insert_print_qrcode_types(self, qrcode_types: list[type[QRCodeType]]) -> None:
        qrcode_types.append(ChessResultsQRCodeType)
