from types import ModuleType
from typing import TYPE_CHECKING, Any
from collections.abc import Callable, Iterable

from packaging.version import Version

from common.exception import SharlyChessException
from common.i18n import _
from common.logger import get_logger
from common.network import NetworkMonitor
from data.columns.column import Column
from data.event import Event
from data.loader import EventLoader
from data.print_documents import QRCodeType
from database.sqlite.event.event_database import EventDatabase
from plugins.hookspec import hookimpl, hookspec
from plugins.migration import PluginMigrationManager
from plugins.sce import migrations, PLUGIN_NAME
from plugins.sce.sce_admin_controller import SCEAdminController
from plugins.sce.sce_background_uploader import (
    should_schedule_auto_upload,
    schedule_upload,
)
from plugins.sce.sce_entity import SCECheckInColumn
from plugins.sce.sce_qr_codes import SCETournamentQRCodeType, SCEEventQRCodeType
from plugins.sce.sce_session import SCESession
from plugins.sce.sce_tournament_results_builder import SCEUploadColumn
from plugins.sce.sce_data import (
    SCETournamentPluginData,
    SCEEventPluginData,
    SCEPlayerPluginData,
    SCEPlayerSyncData,
)
from plugins.sce.utils import SCEUtils
from plugins.utils import (
    PluginData,
    NavDataTransferItem,
    Plugin,
    TournamentConnectionField,
)
from web.admin.collection import ListColumn
from web.controllers.base_controller import BaseController
from utils.enum import EventType

if TYPE_CHECKING:
    from data.event import Event
    from data.player import TournamentPlayer, Player
    from data.tournament import Tournament
    from database.sqlite.event.event_store import (
        StoredEvent,
        StoredTournament,
        StoredPlayer,
    )
    from web.admin.collection import AdminCollectionSpec

logger = get_logger()


class SCEPluginHooks:
    @hookspec
    def augment_sce_player_sync_data_from_player(
        self,
        player: TournamentPlayer,
        sync_data: SCEPlayerSyncData,
    ) -> None:
        """Augment SCE player shared data from a player."""

    @hookspec
    def augment_sce_player_sync_data_from_sce_data(
        self,
        sce_data: dict[str, Any],
        sync_data: SCEPlayerSyncData,
    ) -> None:
        """Augment SCE player shared data from SCE API data."""

    @hookspec
    def augment_stored_player_from_sce_player_sync_data(
        self,
        event: Event,
        stored_player: StoredPlayer,
        sync_data: SCEPlayerSyncData,
        database: EventDatabase | None,
    ) -> None:
        """Augment a stored player from SCE player shared data."""

    @hookspec
    def update_sce_player_diff_field_labels(
        self, diff_fields: dict[str, str | None]
    ) -> None:
        """Update the labels of the fields used for the conflict modal."""

    @hookspec
    def add_sce_upload_player_custom_fields(
        self, custom_fields: dict[str, Any], player: TournamentPlayer
    ) -> None:
        """Add custom fields to the SCE uploaded players."""

    @hookspec
    def alter_sce_upload_player_columns(
        self, event: Event, columns: list[SCEUploadColumn]
    ) -> None:
        """Alter the player columns of the SCE results upload."""

    @hookspec
    def alter_sce_upload_ranking_columns(
        self, event: Event, columns: list[SCEUploadColumn]
    ) -> None:
        """Alter the ranking columns of the SCE results upload."""


class SCEPlugin(Plugin):
    @staticmethod
    def static_id() -> str:
        return PLUGIN_NAME

    @property
    def supported_event_types(self) -> list[EventType]:
        return [EventType.INDIVIDUAL]

    @staticmethod
    def static_name() -> str:
        return 'Sharly-Chess.com'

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
    def description(self) -> str:
        return _(
            'Integration with the Sharly-Chess.com platform '
            '(online check-in, results upload, etc.).'
        )

    @property
    def keywords(self) -> list[str]:
        return ['sharly', 'online', 'registration', 'check-in', 'platform']

    @property
    def doc_markdown(self) -> str:
        return '\n\n'.join(
            [
                _(
                    'Sharly-Chess.com is the online platform of Sharly Chess, where '
                    'the players register to your events and follow them live.'
                ),
                _(
                    '- an event of the platform linked to your event, and its players '
                    'synchronised in both directions;\n'
                    '- the check-in of the players done online by the players '
                    'themselves;\n'
                    '- the pairings and the standings published live on the platform.'
                ),
            ]
        )

    @property
    def hookspecs(self) -> type | None:
        return SCEPluginHooks

    @property
    def default_is_enabled(self) -> bool:
        return True

    @property
    def default_event_is_enabled(self) -> bool:
        return False

    @property
    def event_form_script_template(self) -> str:
        return '/sce_event_form_script.js'

    @property
    def controllers(self) -> list[type[BaseController]]:
        return [SCEAdminController]

    def used_by_stored_tournament(
        self, stored_event: StoredEvent, stored_tournament: StoredTournament
    ) -> bool:
        return bool(stored_tournament.plugin_data.get(PLUGIN_NAME, {}).get('id'))

    # ---------------------------------------------------------------------------------
    # Events
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_event_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, SCEEventPluginData

    @hookimpl
    def create_event_button_template(self) -> str:
        return '/sce_event_create_button.html'

    @hookimpl
    def on_event_duplicated(self, event_database: EventDatabase) -> None:
        # Erase all SCE plugin data
        stored_event = event_database.load_stored_event()
        if PLUGIN_NAME not in stored_event.enabled_plugins:
            return
        stored_event.plugin_data[PLUGIN_NAME] = {}
        # The plugin is only ever enabled by importing an event from
        # Sharly-Chess.com, so an enabled plugin means "this event is linked".
        # The duplicate is not, so disable it: otherwise the copy keeps
        # advertising itself as linked and the fields controlled from
        # Sharly-Chess.com stay locked for good.
        stored_event.enabled_plugins = [
            plugin_id
            for plugin_id in stored_event.enabled_plugins
            if plugin_id != PLUGIN_NAME
        ]
        event_database.update_stored_event(stored_event)
        for stored_tournament in stored_event.stored_tournaments:
            stored_tournament.plugin_data[PLUGIN_NAME] = {}
            event_database.update_stored_tournament(stored_tournament)
        for stored_player in stored_event.stored_players:
            stored_player.plugin_data[PLUGIN_NAME] = {}
            event_database.update_stored_player(stored_player)

    @hookimpl
    def on_event_restored(
        self,
        event_database: EventDatabase,
        previous_stored_event: StoredEvent | None,
    ) -> None:
        """Carries what Sharly-Chess.com knows of the event onto the backup
        put in its place.

        A backup holds what had been exchanged when it was taken. What the
        site was told since is not in it: the identifier of a tournament
        created there, the deletions it has not confirmed yet, the session
        opened with it. Restoring the backup without them would have the event
        open a second tournament on the site, forget what it still owes it,
        and ask the user to sign in again.
        """
        if previous_stored_event is None:
            return
        previous_event_data = SCEEventPluginData.from_stored_value(
            previous_stored_event.plugin_data.get(PLUGIN_NAME, {})
        )
        if not previous_event_data.id:
            return
        stored_event = event_database.load_stored_event()
        event_data = SCEEventPluginData.from_stored_value(
            stored_event.plugin_data.get(PLUGIN_NAME, {})
        )
        event_data.id = previous_event_data.id
        event_data.slug = previous_event_data.slug
        event_data.organiser_slug = previous_event_data.organiser_slug
        event_data.tokens = previous_event_data.tokens
        event_data.tournament_names_by_id = (
            previous_event_data.tournament_names_by_id
            | event_data.tournament_names_by_id
        )
        # A deletion the site has not confirmed is still owed to it, whichever
        # state the event is in.
        event_data.deleted_player_ids = sorted(
            set(previous_event_data.deleted_player_ids)
            | set(event_data.deleted_player_ids)
        )
        stored_event.plugin_data[PLUGIN_NAME] = event_data.to_stored_value()
        if PLUGIN_NAME not in stored_event.enabled_plugins:
            stored_event.enabled_plugins = [*stored_event.enabled_plugins, PLUGIN_NAME]
        event_database.update_stored_event(stored_event)
        self._carry_over_ids(
            event_database,
            stored_event.stored_tournaments,
            previous_stored_event.stored_tournaments,
            SCETournamentPluginData,
            event_database.update_stored_tournament,
        )
        self._carry_over_ids(
            event_database,
            stored_event.stored_players,
            previous_stored_event.stored_players,
            SCEPlayerPluginData,
            event_database.update_stored_player,
        )

    @staticmethod
    def _carry_over_ids(
        event_database: EventDatabase,
        stored_objects: Iterable[Any],
        previous_stored_objects: Iterable[Any],
        data_class: type[PluginData],
        update: Callable[[Any], Any],
    ) -> None:
        """Gives back to the restored records the identifiers Sharly-Chess.com
        gave them after the backup was taken.

        Matched on the identifier the event gives them itself, which a backup
        of that event holds as it was: a record the backup does not have is
        brought back from the site at the next synchronisation instead.
        """
        previous_by_id = {previous.id: previous for previous in previous_stored_objects}
        for stored_object in stored_objects:
            previous = previous_by_id.get(stored_object.id)
            if previous is None:
                continue
            data = data_class.from_stored_value(
                stored_object.plugin_data.get(PLUGIN_NAME, {})
            )
            previous_data = data_class.from_stored_value(
                previous.plugin_data.get(PLUGIN_NAME, {})
            )
            if data.id or not previous_data.id:  # type: ignore[attr-defined]
                continue
            data.id = previous_data.id  # type: ignore[attr-defined]
            stored_object.plugin_data[PLUGIN_NAME] = data.to_stored_value()
            update(stored_object)

    @hookimpl
    def get_event_restore_warning(self, stored_event: StoredEvent) -> str | None:
        event_data = SCEEventPluginData.from_stored_value(
            stored_event.plugin_data.get(PLUGIN_NAME, {})
        )
        if not event_data.id:
            return None
        return _(
            'This event is linked to Sharly-Chess.com. Restoring rolls back '
            'the rounds and the results, and the next upload sends them to '
            'the site. It does not roll back the players: Sharly-Chess.com '
            'holds that list, and the next synchronisation brings back the '
            'registrations, check-ins and player details as they stand on '
            'the site — including any added, changed or deleted since this '
            'backup. Make those corrections again after restoring, or make '
            'them on the site.'
        )

    @hookimpl
    def get_event_copy_warning(self, stored_event: StoredEvent) -> str | None:
        event_data = SCEEventPluginData.from_stored_value(
            stored_event.plugin_data.get(PLUGIN_NAME, {})
        )
        if not event_data.id:
            return None
        return _(
            'The new event is not linked to Sharly-Chess.com: it is a copy to '
            'look at, and nothing of it is uploaded or synchronised. The event '
            'it was taken from keeps the link.'
        )

    # ---------------------------------------------------------------------------------
    # Tournaments
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_tournament_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, SCETournamentPluginData

    @hookimpl
    def get_tournament_page_template_context(self) -> dict[str, Any]:
        return {'sce_utils': SCEUtils}

    @hookimpl
    def get_tournament_connection_field(
        self, tournament: Tournament
    ) -> TournamentConnectionField | None:
        if not SCEUtils.get_tournament_plugin_data(tournament).id:
            return None
        return TournamentConnectionField(
            label=_('Sharly-Chess.com'),
            template='/sce_tournament_connection_value.html',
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
    def is_tournament_uploaded(self, tournament: Tournament) -> bool:
        return self.used_by_stored_tournament(
            tournament.event.stored_event, tournament.stored_tournament
        )

    @hookimpl
    def on_tournament_data_updated(
        self, stored_event: StoredEvent, stored_tournament: StoredTournament
    ) -> None:
        # This hook being called for most database writes, it needs to be optimized
        if not should_schedule_auto_upload(stored_event, stored_tournament):
            return
        event = EventLoader().load_event(stored_event.uniq_id)
        tournament_id = stored_tournament.id
        assert tournament_id is not None
        tournament = event.tournaments_by_id[tournament_id]
        schedule_upload(tournament)

    @hookimpl
    def load_tournament_check_in_data(self, tournament: Tournament) -> None:
        event = tournament.event
        epd = SCEUtils.get_event_plugin_data(event)
        tpd = SCEUtils.get_tournament_plugin_data(tournament)
        if tpd.id and tpd.check_in_open and epd.auto_player_sync:
            try:
                SCESession(event).sync_event()
            except SharlyChessException as e:
                logger.exception(e)

    # ---------------------------------------------------------------------------------
    # Player
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_player_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, SCEPlayerPluginData

    @hookimpl
    def on_player_deleted(self, player: Player) -> None:
        for tournament in player.event.tournaments:
            t_plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
            if not t_plugin_data.id:
                continue
            old_duplicates = t_plugin_data.duplicated_players_by_id
            new_duplicates = {
                sce_id: dup_player
                for sce_id, dup_player in old_duplicates.items()
                if dup_player.duplicate_player_id != player.id
            }
            if len(old_duplicates) != len(new_duplicates):
                t_plugin_data.duplicated_players_by_id = new_duplicates
                SCEUtils.update_tournament_plugin_data(tournament, t_plugin_data)
        sce_player_id = SCEUtils.get_player_plugin_data(player).id
        if not sce_player_id:
            return
        event = player.event
        plugin_data = SCEUtils.get_event_plugin_data(event)
        plugin_data.deleted_player_ids.append(sce_player_id)
        SCEUtils.update_event_plugin_data(event, plugin_data)

    @hookimpl
    def get_check_in_table_column(self) -> Column[Tournament]:
        return SCECheckInColumn()

    @hookimpl
    def on_before_load_tournaments_check_in_modal(self, event: Event) -> None:
        if SCEUtils.get_event_plugin_data(event).id and NetworkMonitor.connected():
            try:
                SCESession(event).update_event_check_in_schedules()
            except SharlyChessException as e:
                logger.exception(e)

    @hookimpl
    def validate_player_tournament_move(
        self, tournament: Tournament, player: TournamentPlayer
    ) -> None:
        src_id = SCEUtils.get_tournament_plugin_data(player.tournament).id
        dst_id = SCEUtils.get_tournament_plugin_data(tournament).id
        if src_id and not dst_id:
            message = _(
                'Moving a player from a tournament synchronized with '
                'Sharly-Chess.com to non-synchronized tournament is not allowed.'
            )
            raise ValueError(message)

    @hookimpl
    def player_distribution_error_message(self, event: Event) -> str | None:
        sce_ids = [
            SCEUtils.get_tournament_plugin_data(tournament).id
            for tournament in event.tournaments
        ]
        if any(sce_ids) and not all(sce_ids):
            return _(
                'Distributing the players is allowed only if all the '
                'tournaments are synchronized with Sharly-Chess.com.'
            )
        return None

    # ---------------------------------------------------------------------------------
    # Nav
    # ---------------------------------------------------------------------------------

    @staticmethod
    def _event_has_sce_error_badge(event: Event) -> bool:
        if SCEUtils.resolve_event_status(event).notify_error_status:
            return True
        if SCEUtils.resolve_last_sync_status(event).notify_error_status:
            return True
        if SCEUtils.get_players_removal_pending(event):
            return True
        for tournament in event.tournaments:
            plugin_data = SCEUtils.get_tournament_plugin_data(tournament)
            if plugin_data.id and plugin_data.upload_failure_id:
                return True
        return False

    @hookimpl(tryfirst=True)
    def get_nav_data_transfer_items(
        self, event: Event
    ) -> Iterable[NavDataTransferItem]:
        return [
            NavDataTransferItem(
                key='sce_data_transfer',
                title='Sharly-Chess.com',
                icon_path='/images/sce.ico',
                modal_route_name='sce-sync-modal',
                has_upload_error=self._event_has_sce_error_badge(event),
            )
        ]

    # ---------------------------------------------------------------------------------
    # Documents
    # ---------------------------------------------------------------------------------

    @hookimpl(trylast=True)
    def insert_print_qrcode_types(self, qrcode_types: list[type[QRCodeType]]) -> None:
        qrcode_types.insert(1, SCETournamentQRCodeType)
        qrcode_types.insert(1, SCEEventQRCodeType)
