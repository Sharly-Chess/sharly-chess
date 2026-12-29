import copy
import re
from collections import Counter, defaultdict
from types import ModuleType
from typing import Any, TYPE_CHECKING, cast
from collections.abc import Iterable

from packaging.version import Version

from common import TEST_ENV, DEVEL_ENV
from common.i18n import _, ngettext, pgettext
from data.account import Account
from data.columns import player_table, player_datasheet
from data.columns.player_datasheet import DatasheetColumn
from data.columns.player_table import TournamentPlayerTableColumn
from data.columns.column import ColumnUsage
from data.columns.players_tab import (
    PlayersTabColumn,
    ClubPlayersTabColumn,
    FideIdPlayersTabColumn,
)
from data.criteria.player_filter_options import PlayerFilterOption, ClubsFilterOption
from data.criteria.player_filters import PlayerFilter, ClubPlayerFilter
from data.criteria.tournament_criteria import (
    TournamentCriterion,
    GenderTournamentCriterion,
)
from data.input_output import (
    DataSource,
    DataSourceManager,
    TournamentExporter,
    TournamentImporter,
)
from data.input_output.data_source import FideDataSource
from data.input_output.trf.trf_data import TrfNationalPlayer
from data.pairings.managers import PairingSystemManager, PairingVariationManager
from data.pairings.variations import SwissVariation
from data.player import Player, TournamentPlayer
from utils.types import PlayerRating
from data.rating_sequences import (
    PrescribedRatingRule,
    RatingEntry,
    RatingListFamily,
    RatingSequence,
    with_copies,
)
from data.player_categories import PlayerCategory, JuniorCategory
from data.print_documents import (
    PlayerSplitter,
    PrintDocument,
    PrintOption,
    IndividualTeamType,
)
from data.print_documents.documents import StatisticsPrintDocument
from data.print_documents.place_cards.data import PlaceCardPlayer
from data.print_documents.player_splitters import ClubPlayerSplitter
from data.print_documents.qrcode_types import QRCodeType
from data.print_documents.individual_teams import ClubIndividualTeamType
from data.tie_breaks import TieBreak, TieBreakOption
from data.tie_breaks.system_sets import SystemTieBreakSet
from data.tie_breaks.tie_breaks import ProgressiveScoresTieBreak
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredPlayer
from database.sqlite.fide.fide_database import FideDatabase
from database.sqlite.local_source_database import LocalSourceDatabase
from plugins.ffe import (
    migrations,
    PLUGIN_NAME,
    NATIONAL_SOURCE_ID,
    ffe_tie_breaks,
)
from plugins.ffe.ffe_background_uploader import FfeBackgroundUploader
from data.loader import EventLoader
from plugins.ffe.ffe_data_sources import FfeLocalDataSource, FfeOnlineDataSource
from plugins.ffe.ffe_database import FfeDatabase
from plugins.ffe.ffe_entity import (
    FFESiteQRCodeType,
    LeaguePlayerSplitter,
    NicoisSwissVariation,
    FfeLeaguePlayerFilter,
    FfeLeaguesFilterOption,
    FfeLeagueTableColumn,
    FfeLicenceDatasheetColumn,
    FfeLicenceNumberDatasheetColumn,
    FfeLeagueDatasheetColumn,
    FfeLicenceTypeTableColumn,
    FfeLeaguePlayersTabColumn,
    FfeLicencePlayersTabColumn,
    FfeLicenceTournamentCriterion,
    FfeLeagueTournamentCriterion,
    FfeLeagueIndividualTeamType,
)
from plugins.ffe.ffe_rule_sets import (
    ChampionnatFemininN1N2RuleSet,
    CoupeDeLaPariteRuleSet,
    CoupeJeanClaudeLoubatiereRuleSet,
)
from plugins.ffe.ffe_sql_server import FFESqlServer
from plugins.ffe.ffe_tie_breaks import (
    BasePapiTieBreak,
    PapiBuchholzTypeOption,
    PapiBuchholzTypeManager,
    PapiBuchholzTieBreak,
)
from plugins.ffe.ffe_tournament_controller import FfeTournamentController
from plugins.ffe.ffe_tournament_exporters import PapiTournamentExporter
from plugins.ffe.ffe_tournament_importers import (
    PapiJsonTournamentImporter,
    PapiTournamentImporter,
    OnlineTournamentImporter,
)
from plugins.ffe.ffe_upload_controller import (
    FfeUploadController,
)
from plugins.ffe.papi_converter import PapiConverter, PapiPlayer
from plugins.ffe.print_documents.ffe_documents import FFEPrintDocument
from plugins.ffe.print_documents.ffe_pairing_sheet_document import (
    FfePairingSheetDocument,
)
from plugins.ffe.print_documents.ffe_options import (
    FFEDocumentTypePrintOption,
    FFET3NoLicencePlayersPrintOption,
    FFET4NoLicencePlayersPrintOption,
    FFEWriterPrintOption,
    FFETraineePrintOption,
    FFEChiefArbiterPrintOption,
    FFEArbiterPrintOption,
)
from plugins.ffe.utils import (
    FFEUtils,
    PlayerFFELicence,
    FfeAccountPluginData,
    FFEArbiterTitle,
    FFE_LEAGUES,
    regional_league,
)
from plugins.ffe.utils import (
    FfeEventPluginData,
    FfePlayerPluginData,
    FfeTournamentPluginData,
)
from data.tie_breaks import tie_breaks as tie_breaks_module
from plugins.hookspec import hookimpl, hookspec
from plugins.migration import PluginMigrationManager
from plugins.sce.sce_data import SCEPlayerSyncData
from plugins.sce.sce_tournament_results_builder import SCEUploadColumn
from plugins.utils import (
    ExtraStatisticsSection,
    NavDataTransferItem,
    PlayerDataCheck,
    Plugin,
    PluginUtils,
    PluginData,
    AccountPluginData,
    TournamentConnectionField,
)
from utils.enum import (
    PlayerRatingType,
    ProhibitedPairingConstraint,
    RatingPreference,
    Result,
    Cadence,
)
from web.admin.collection import ListColumn
from web.controllers.admin.player_admin_controller import PlayerAdminWebContext
from web.controllers.base_controller import BaseController, WebContext
import contextlib

if TYPE_CHECKING:
    from data.event import Event
    from database.sqlite.event.event_store import StoredEvent
    from data.pairing_dimensions import PairingDimension
    from data.prohibited_pairings import RoundProhibitedPairingGroup
    from data.teams.team_affiliation import TeamAffiliationSource
    from data.rule_sets import RuleSet
    from data.tournament import Tournament
    from database.sqlite.event.event_store import StoredTournament
    from web.admin.collection import AdminCollectionSpec


class FfePluginHooks:
    @hookspec
    def update_papi_player(
        self,
        papi_player: PapiPlayer,
        tournament_player: TournamentPlayer,
        is_ffe_upload: bool,
    ) -> None:
        """Called when a player is converted to Papi format"""

    @hookspec
    def augment_stored_player_on_papi_import(
        self,
        event: Event,
        importer: TournamentImporter,
        stored_player: StoredPlayer,
    ) -> None:
        """Augment player data when fetched from Papi."""


class FfePlugin(Plugin):
    @staticmethod
    def static_id() -> str:
        return PLUGIN_NAME

    @staticmethod
    def static_name() -> str:
        return _('Fédération Française des Échecs')

    @property
    def dependencies(self) -> list[type[Plugin]]:
        return []

    @property
    def description(self) -> str:
        return _(
            'French Federation specific features (player search, results uploading, leagues, Papi import/export...)'
        )

    @property
    def keywords(self) -> list[str]:
        return ['fide', 'france', 'ffe', 'papi', 'licence', 'league']

    @property
    def doc_markdown(self) -> str:
        return '\n\n'.join(
            [
                _(
                    'Everything specific to the French Chess Federation, for the '
                    'events it rates.'
                ),
                _(
                    '- the players searched in the federation database, with their '
                    'licence, their club and their league;\n'
                    '- the tournaments imported from and exported to the Papi format;\n'
                    '- the results uploaded to the website of the federation;\n'
                    '- the tie-breaks and the pairing variations used in France;\n'
                    '- the clubs and the leagues available as columns, filters and '
                    'groupings on the players, the documents and the screens.'
                ),
            ]
        )

    @property
    def version(self) -> Version:
        return Version('0.1.1')

    @property
    def hookspecs(self) -> type | None:
        return FfePluginHooks

    @property
    def default_is_enabled(self) -> bool:
        return True

    @property
    def default_event_is_enabled(self) -> bool:
        return True

    @property
    def federation(self) -> str | None:
        return 'FRA'

    @property
    def base_migration_module(self) -> ModuleType:
        return migrations

    @property
    def event_form_script_template(self) -> str:
        return '/ffe_event_form_script.js'

    @property
    def event_form_fields_template(self) -> str:
        return '/ffe_event_form_fields.html'

    def used_by_stored_tournament(
        self, stored_event: StoredEvent, stored_tournament: StoredTournament
    ) -> bool:
        ffe_data = stored_tournament.plugin_data.get(PLUGIN_NAME, {})
        if ffe_data.get('ffe_id', None):
            return True
        for stored_tie_break in stored_tournament.stored_tie_breaks:
            if any(
                stored_tie_break.type == tie_break_type.static_id()
                for tie_break_type in self._tie_break_types
            ):
                return True
        return stored_tournament.pairing == NicoisSwissVariation.static_id()

    # ---------------------------------------------------------------------------------
    # Initialisation and configuration
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_event_migration_manager(
        self, event_database: EventDatabase
    ) -> PluginMigrationManager:
        return self.get_migration_manager(event_database)

    @property
    def controllers(self) -> list[type[BaseController]]:
        return [
            FfeUploadController,
            FfeTournamentController,
        ]

    @hookimpl
    def get_base_admin_template_context(self) -> dict[str, Any]:
        return {
            'ffe_auth_valid': '',
            'ffe_utils': FFEUtils,
        }

    # ---------------------------------------------------------------------------------
    # Input-Output
    # ---------------------------------------------------------------------------------

    @hookimpl
    def insert_data_sources(self, data_sources: list[type[DataSource]]) -> None:
        local: type[DataSource] = FfeLocalDataSource
        online: type[DataSource] = FfeOnlineDataSource
        fide: type[DataSource] = FideDataSource
        PluginUtils.insert_on_equals(data_sources, online, fide, False)
        PluginUtils.insert_on_equals(data_sources, local, fide, False)

    @hookimpl
    def insert_local_source_databases(
        self, databases: list[type[LocalSourceDatabase]]
    ) -> None:
        ffe: type[LocalSourceDatabase] = FfeDatabase
        fide: type[LocalSourceDatabase] = FideDatabase
        PluginUtils.insert_on_equals(databases, ffe, fide, False)

    @hookimpl
    def insert_tournament_exporters(
        self, exporters: list[type[TournamentExporter]]
    ) -> None:
        exporters.append(PapiTournamentExporter)

    @hookimpl
    def insert_tournament_importers(
        self, importers: list[type[TournamentImporter]]
    ) -> None:
        importers.append(PapiTournamentImporter)
        if TEST_ENV or DEVEL_ENV:
            importers.append(PapiJsonTournamentImporter)
            importers.append(OnlineTournamentImporter)

    # ---------------------------------------------------------------------------------
    # Players
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_player_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, FfePlayerPluginData

    @hookimpl
    def get_prohibited_pairing_dimensions(self) -> list[PairingDimension]:
        from data.pairing_dimensions import PairingDimension

        return [
            PairingDimension(
                id='ffe-league',
                label=_('League'),
                is_team=False,
                group_key=lambda player: (
                    FFEUtils.get_player_plugin_data(player).league or None
                ),
            )
        ]

    @hookimpl
    def get_team_affiliation_sources(self) -> list[TeamAffiliationSource]:
        from data.teams.team_affiliation import (
            TeamAffiliationSource,
            team_shared_player_value,
        )

        return [
            TeamAffiliationSource(
                id='ffe-league',
                label=_('League'),
                resolve=lambda team: team_shared_player_value(
                    team,
                    lambda player: (
                        FFEUtils.get_player_plugin_data(player).league or None
                    ),
                ),
            )
        ]

    @hookimpl
    def get_round_prohibited_pairing_groups(
        self, tournament: Tournament, round_: int
    ) -> list[RoundProhibitedPairingGroup]:
        # FFE cups: two teams that have won both of their first two matches
        # are not paired together in round 3 (hard). The no-protection cup
        # variants opt out. The exception (a single qualifying place for the
        # N1F) is handled by picking the no-protection variant, not here.
        from data.prohibited_pairings import RoundProhibitedPairingGroup

        if round_ != 3:
            return []
        rule_set = tournament.rule_set
        if rule_set is None or not getattr(rule_set, 'round3_winner_protection', False):
            return []
        winners = [
            row.team.id
            for row in tournament.team_standings(after_round=2)
            if row.played == 2 and row.wins == 2
        ]
        if len(winners) < 2:
            return []
        return [
            RoundProhibitedPairingGroup(
                name=_('Won both of the first two matches'),
                constraint=ProhibitedPairingConstraint.HARD,
                member_ids=winners,
            )
        ]

    @hookimpl
    def get_player_form_template_context(
        self, web_context: PlayerAdminWebContext
    ) -> dict[str, Any]:
        return {
            'licence_options': {
                str(licence.value): licence.compact_name for licence in PlayerFFELicence
            },
            'ffe_league_options': {'': '-'}
            | {code: f'{code} - {name}' for code, name in FFE_LEAGUES.items()},
        }

    @hookimpl
    def insert_player_form_fields_template(
        self, templates_by_section: defaultdict[str, list[str]]
    ) -> None:
        templates_by_section['identity'].insert(
            0, '/ffe_player_form_identity_fields.html'
        )
        templates_by_section['national'].append('/ffe_player_form_fields.html')

    @hookimpl
    def validate_player_form_fields(
        self,
        data: dict[str, str],
        errors: dict[str, str],
    ) -> None:
        league: str | None = WebContext.form_data_to_str(data, field := 'ffe_league')
        if league and league not in FFE_LEAGUES:
            # should never happen, not translated.
            errors[field] = f'Invalid league value [{data[field]}].'
            data[field] = ''
        try:
            if value := WebContext.form_data_to_str(data, field := 'ffe_licence'):
                PlayerFFELicence(value)
        except ValueError:
            errors[field] = f'Invalid FFE licence [{data[field]}].'

        # The national identifier of a player taken from another federation's
        # list is that federation's, and nothing here can tell whether it is
        # well formed.
        if WebContext.form_data_to_str(data, 'national_source') not in (
            None,
            NATIONAL_SOURCE_ID,
        ):
            return
        ffe_licence_number = WebContext.form_data_to_str(data, field := 'national_id')
        if ffe_licence_number and not PlayerFFELicence.validate(ffe_licence_number):
            errors[field] = _(
                'Invalid FFE licence number [{ffe_licence_number}].'
            ).format(ffe_licence_number=ffe_licence_number)

    @hookimpl
    async def augment_player_after_search(
        self,
        stored_player: StoredPlayer,
        data_source: DataSource,
        with_arbiter_title: bool,
    ) -> None:
        fide_id = stored_player.fide_id
        if not fide_id:
            return
        if data_source.id == FfeLocalDataSource.static_id():
            # A search of the FFE database brings what it holds already
            return
        ffe_data_source = cast(
            FfeLocalDataSource,
            DataSourceManager().get_object(FfeLocalDataSource.static_id()),
        )

        async def read_installed() -> StoredPlayer | None:
            if not ffe_data_source.is_installed:
                return None
            with FfeDatabase() as ffe_database:
                return ffe_database.get_stored_player_by_fide_id(player_fide_id=fide_id)

        async def read_online(__: DataSource) -> StoredPlayer | None:
            async with FFESqlServer() as ffe_sql_server:
                return await ffe_sql_server.get_stored_player_by_fide_id(
                    player_fide_id=fide_id
                )

        if data_source.id == FfeOnlineDataSource.static_id():
            # The installed copy completes what the online search gave
            ffe_stored_player = await read_installed()
        else:
            ffe_stored_player = await ffe_data_source.first_answer(
                read_installed, read_online
            )
            if with_arbiter_title:
                # Only the installed copy holds the arbiter titles
                ffe_stored_player = await read_installed() or ffe_stored_player
        if ffe_stored_player:
            for rating_type in Cadence:
                stored_rating = stored_player.ratings.get(rating_type.value, None)
                rating = (
                    PlayerRating.from_stored_value(stored_rating)
                    if stored_rating
                    else None
                )
                ffe_stored_rating = ffe_stored_player.ratings.get(
                    rating_type.value, None
                )
                if ffe_stored_rating:
                    ffe_rating = PlayerRating.from_stored_value(ffe_stored_rating)
                    augmented_rating = rating or PlayerRating()
                    for kind in (PlayerRatingType.FIDE, PlayerRatingType.NATIONAL):
                        if augmented_rating.get_type_value(kind) is None:
                            augmented_rating.set_value_from_type(
                                ffe_rating.get_type_value(kind),
                                kind,
                                ffe_rating.origins.get(kind),
                            )
                    stored_player.ratings[rating_type.value] = (
                        augmented_rating.stored_value
                    )
            if not stored_player.date_of_birth or (
                ffe_stored_player.date_of_birth
                and (
                    not stored_player.year_of_birth
                    or stored_player.year_of_birth
                    == ffe_stored_player.date_of_birth.year
                )
            ):
                stored_player.date_of_birth = ffe_stored_player.date_of_birth
                stored_player.year_of_birth = None
            if not stored_player.comment:
                stored_player.comment = ffe_stored_player.comment
            if not stored_player.club:
                stored_player.club = ffe_stored_player.club
            if not stored_player.national_id:
                stored_player.national_id = ffe_stored_player.national_id
                stored_player.national_source = ffe_stored_player.national_source
            stored_player.plugin_data[self.id] = copy.copy(
                ffe_stored_player.plugin_data.get(self.id, {})
            )
            ffe_arbiter_titles = ffe_stored_player.transient_arbiter_titles
            if 'ffe' in ffe_arbiter_titles:
                stored_player.transient_arbiter_titles['ffe'] = ffe_arbiter_titles[
                    'ffe'
                ]
            if not stored_player.transient_arbiter_titles.get('fide'):
                stored_player.transient_arbiter_titles['fide'] = ffe_arbiter_titles.get(
                    'fide', ''
                )

    @hookimpl
    def augment_place_card_player(
        self,
        tournament_player: TournamentPlayer,
        place_card_player: PlaceCardPlayer,
    ) -> None:
        plugin_data = FFEUtils.get_player_plugin_data(tournament_player)
        # Fields this plugin adds to a core place-card player, which the core
        # does not and should not declare.
        setattr(place_card_player, 'ffe_league', plugin_data.league)  # noqa: B010
        setattr(  # noqa: B010
            place_card_player,
            'ffe_licence',
            plugin_data.ffe_licence.compact_name if plugin_data.ffe_licence else '',
        )

    @hookimpl
    def place_card_field_tokens(self) -> list[dict[str, str]]:
        return [
            {'group': 'FFE', 'label': _('League'), 'expr': '{{ player.ffe_league }}'},
            {'group': 'FFE', 'label': _('Licence'), 'expr': '{{ player.ffe_licence }}'},
        ]

    @hookimpl
    def get_forced_rating_preference(self, event: Event) -> RatingPreference:
        # In France the FIDE rating is used if available, falling back to
        # the national rating
        return RatingPreference.FIDE_THEN_NATIONAL

    @hookimpl
    def get_forced_rating_sequence(
        self, event: Event, cadence: Cadence
    ) -> RatingSequence:
        cadences = (
            (cadence,) if cadence == Cadence.STANDARD else (cadence, Cadence.STANDARD)
        )
        fide = tuple(
            RatingEntry(RatingListFamily.FIDE, PlayerRatingType.FIDE, fide_cadence)
            for fide_cadence in cadences
        )
        return (
            *with_copies(fide, event.national_fide_cadences),
            RatingEntry(RatingListFamily.NATIONAL, PlayerRatingType.NATIONAL, cadence),
        )

    @property
    def prescribed_rating_rule(self) -> PrescribedRatingRule:
        return PrescribedRatingRule(
            label=_('FFE estimate'),
            description=_(
                'FFE estimate by age: 1399 (1299 for juniors) in standard; '
                '1199, 999 up to U14 and 799 up to U10 in rapid and blitz. '
                'A player the FFE list gives another estimate keeps it: one '
                'their club asked for, or 1399 after losing a FIDE rating'
            ),
        )

    @hookimpl
    def get_prescribed_rating_rule(self, event: Event) -> PrescribedRatingRule:
        return self.prescribed_rating_rule

    @hookimpl
    def get_prescribed_rating(
        self,
        tournament_rating: Cadence,
        player: Player,
        category: PlayerCategory,
    ) -> int:
        """The FFE estimate by age. It is computed whenever a rating is read,
        never stored, so a change of these values would re-rank the players
        of every past event once opened: a new rule must apply from the date
        the FFE adopted it, keyed on the tournament's start date, the
        current one staying in force before. The migration that clears the
        stored estimates also relies on them ending in 99 below 1400, and
        the list readers on the estimates of the younger categories
        (`FFE_OUTGROWN_ESTIMATES`)."""
        if tournament_rating == Cadence.STANDARD:
            return 1299 if isinstance(category, JuniorCategory) else 1399
        if isinstance(category, JuniorCategory):
            if category.age_limit <= 10:
                return 799
            if category.age_limit <= 14:
                return 999
        return 1199

    @hookimpl
    def augment_trf_national_player(
        self, player: Player, trf_national_player: TrfNationalPlayer
    ) -> None:
        plugin_data = FFEUtils.get_player_plugin_data(player)
        trf_national_player.classification = plugin_data.ffe_licence.value
        trf_national_player.origin = plugin_data.league or ''

    @hookimpl
    def augment_stored_player_from_trf_national_player(
        self,
        stored_player: StoredPlayer,
        trf_national_player: TrfNationalPlayer,
    ) -> None:
        tnp = trf_national_player
        plugin_data = FfePlayerPluginData.from_stored_value(
            stored_player.plugin_data.get(PLUGIN_NAME, {})
        )
        with contextlib.suppress(ValueError):
            plugin_data.ffe_licence = PlayerFFELicence(tnp.classification)
        if tnp.origin in FFE_LEAGUES:
            plugin_data.league = tnp.origin
        stored_player.plugin_data[PLUGIN_NAME] = plugin_data.to_stored_value()

    @staticmethod
    def _get_ffe_club_sort_key(player: Player) -> tuple:
        return (
            not player.club.name,
            player.federation,
            FFEUtils.get_player_plugin_data(player).league or '',
            player.club,
        )

    @hookimpl
    def alter_players_tab_columns(self, columns: list[PlayersTabColumn]) -> None:
        for column in columns:
            if isinstance(column, ClubPlayersTabColumn):
                column.sort_key_function = self._get_ffe_club_sort_key
                break
        PluginUtils.insert_on_isinstance(
            columns,
            FfeLeaguePlayersTabColumn(),
            ClubPlayersTabColumn,
            after=False,
        )
        PluginUtils.insert_on_isinstance(
            columns,
            FfeLicencePlayersTabColumn(),
            FideIdPlayersTabColumn,
        )

    @hookimpl
    def insert_player_datasheet_columns(
        self, datasheet_columns: list[DatasheetColumn]
    ) -> None:
        tournament: type[DatasheetColumn] = player_datasheet.TournamentColumn
        ffe_columns: list[DatasheetColumn] = [
            FfeLicenceDatasheetColumn(),
            FfeLicenceNumberDatasheetColumn(),
        ]
        for column in ffe_columns:
            PluginUtils.insert_on_isinstance(
                datasheet_columns, column, tournament, after=False
            )
        federation: type[DatasheetColumn] = player_datasheet.FederationColumn
        PluginUtils.insert_on_isinstance(
            datasheet_columns, FfeLeagueDatasheetColumn(), federation
        )

    @hookimpl
    def insert_search_filter_types(self, filters: dict[str, Any]) -> None:
        licences = {
            '': '-',
            'B': _('A or B'),
            'A': _('A only'),
        }
        leagues = {'': '-'} | {
            code: f'{code} - {name}' for code, name in FFE_LEAGUES.items()
        }

        filters['licence'] = {
            'template_name': '/ffe_search_filter_licence.html',
            'options': licences,
            # Picking several players, the players no longer licensed are
            # of no use
            'bulk_defaults': {'ffe_licence_filter': 'B'},
        }
        filters['league'] = {
            'template_name': '/ffe_search_filter_league.html',
            'options': leagues,
        }

    @hookimpl
    def insert_search_filter_for_datasource(
        self, datasource_mapping: dict[str, Any]
    ) -> None:
        datasource_mapping['ffe-online'] = [
            'federation_filter',
            'gender_filter',
            'category_filter',
            'club_filter',
            'ffe_licence_filter',
            'ffe_league_filter',
        ]
        datasource_mapping['ffe-local'] = [
            'federation_filter',
            'gender_filter',
            'category_filter',
            'club_filter',
            'ffe_licence_filter',
            'ffe_league_filter',
        ]

    @hookimpl
    def map_filter_to_tournament_criteria(
        self, filter_list: list, criterion: Any
    ) -> None:
        if isinstance(criterion, FfeLicenceTournamentCriterion):
            if criterion.licence in (PlayerFFELicence.B, PlayerFFELicence.A):
                filter_list.append(('ffe_licence_filter', criterion.value))

        elif isinstance(criterion, FfeLeagueTournamentCriterion):
            filter_list.append(('ffe_league_filter', criterion.value))

    # ---------------------------------------------------------------------------------
    # Events
    # ---------------------------------------------------------------------------------

    @hookimpl
    def on_event_duplicated(self, event_database: EventDatabase) -> None:
        stored_tournaments = event_database.load_stored_tournaments()
        for stored_tournament in stored_tournaments:
            old_plugin_data = FfeTournamentPluginData.from_stored_value(
                stored_tournament.plugin_data.get(PLUGIN_NAME, {})
            )

            # Only retain the auto_upload setting
            new_plugin_data = FfeTournamentPluginData(
                auto_upload=old_plugin_data.auto_upload
            )
            stored_tournament.plugin_data[PLUGIN_NAME] = (
                new_plugin_data.to_stored_value()
            )
            event_database.update_stored_tournament(stored_tournament)

            # Each period has a registration of its own.
            for stored_period in stored_tournament.stored_tournament_periods:
                assert stored_period.id is not None
                event_database.set_tournament_period_plugin_data(
                    stored_period.id, stored_period.plugin_data | {PLUGIN_NAME: {}}
                )

    @hookimpl
    def get_event_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, FfeEventPluginData

    @hookimpl
    def leave_fixed_board_holes(self, tournament: Tournament) -> bool:
        return FFEUtils.get_event_plugin_data(tournament.event).leave_fixed_board_holes

    @hookimpl
    def get_default_prize_currency(self) -> str:
        return 'EUR'

    # ---------------------------------------------------------------------------------
    # Tournaments
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_tournament_plugin_data_class(self) -> tuple[str, type[PluginData]]:
        return self.id, FfeTournamentPluginData

    @hookimpl
    def is_tournament_uploaded(self, tournament: Tournament) -> bool:
        return tournament.event.federation == 'FRA' and FFEUtils.is_configured(
            tournament
        )

    @hookimpl
    def on_tournament_data_updated(
        self, stored_event: StoredEvent, stored_tournament: StoredTournament
    ) -> None:
        # Defer the event reload so result entry does not wait for it.
        if not FfeBackgroundUploader.should_schedule_tournament_upload(
            stored_event, stored_tournament
        ):
            return

        from threading import Thread

        from common.logger import get_logger

        uniq_id = stored_event.uniq_id
        tournament_id = stored_tournament.id
        assert tournament_id is not None

        def _reload_and_schedule() -> None:
            try:
                event = EventLoader().load_event(uniq_id)
                tournament = event.tournaments_by_id[tournament_id]
                FfeBackgroundUploader.schedule_upload(tournament)
            except Exception:
                get_logger().exception(
                    'FFE auto-upload scheduling failed for event [%s]', uniq_id
                )

        Thread(target=_reload_and_schedule, daemon=True).start()

    @hookimpl
    def get_tournament_form_fields_template_and_data(
        self, event: Event, tournament: Tournament | None
    ) -> tuple[str, dict[str, Any]] | None:
        from data.rule_sets import RuleSetManager

        # The connection fields follow the event: the team module for a
        # team event, the Papi fields for the individual systems listed
        # here. A rule set that names its competition fixes the choice,
        # and its phase names the division to offer first.
        rule_set_competitions: dict[str, str] = {}
        division_hints: dict[str, dict[str, str]] = {}
        if event.is_team_event:
            for rule_set_type in RuleSetManager(event).entity_types():
                rule_set = rule_set_type({})
                competition_id = FFEUtils.rule_set_team_competition_id(rule_set)
                if competition_id is None:
                    continue
                rule_set_competitions[rule_set.id] = str(competition_id)
                division_hints[rule_set.id] = self._division_hints(rule_set_type)
        return '/ffe_tournament_form_fields.html', {
            'ffe_transfer_system_ids': [
                system.id
                for system in PairingSystemManager(event).objects()
                if FFEUtils.system_supports_ffe_transfer(event, system)
            ],
            'ffe_team_event': event.is_team_event,
            'ffe_team_rule_set_competitions': rule_set_competitions,
            'ffe_team_division_hints': division_hints,
            'ffe_team_auth_valid': (
                FFEUtils.team_transfer_configured(tournament) if tournament else False
            ),
        }

    @staticmethod
    def _division_hints(rule_set_type: type[RuleSet]) -> dict[str, str]:
        """Site division name per value of the rule set's phase field,
        keyed by the form value, for the form to pre-select the division
        the phase implies."""
        from plugins.ffe.ffe_rule_sets import FfeTeamCompetitionRuleSet

        assert issubclass(rule_set_type, FfeTeamCompetitionRuleSet)
        hints: dict[str, str] = {}
        for config_field in rule_set_type({}).config_fields:
            if config_field.kind != 'select':
                continue
            for value in config_field.values():
                rule_set = rule_set_type({config_field.id: value})
                if name := rule_set.ffe_division_name:
                    hints[f'{config_field.form_field_name(rule_set.id)}={value}'] = name
        return hints

    @hookimpl
    def get_tournament_period_form_fields_template_and_data(
        self, event: Event, tournament: Tournament
    ) -> tuple[str, dict[str, Any]] | None:
        # Each period of a tournament reported in periods is submitted
        # under its own homologation number; the first period's is the
        # tournament's own, which is also where the whole tournament is
        # published for the players.
        if not FFEUtils.supports_ffe_transfer(tournament):
            return None
        return '/ffe_tournament_ffe_auth_fields.html', {}

    @hookimpl
    def validate_tournament_form_fields(
        self, data: dict[str, str], errors: dict[str, str]
    ) -> None:
        try:
            WebContext.form_data_to_int(data, 'ffe_id')
        except ValueError:
            errors['ffe_id'] = _('The FFE ID is a positive integer.')
        ffe_password = WebContext.form_data_to_str(data, 'ffe_password')
        if ffe_password and not re.match('^[A-Z]{10}$', ffe_password):
            errors['ffe_password'] = _(
                'The password of the tournament on the FFE website is made of 10 uppercase letters.'
            )

    @hookimpl
    def get_tournament_page_template_context(self) -> dict[str, Any]:
        return {'ffe_utils': FFEUtils}

    @hookimpl
    def get_tournament_connection_field(
        self, tournament: Tournament
    ) -> TournamentConnectionField | None:
        if not FFEUtils.supports_ffe_transfer(tournament):
            return None
        if not FFEUtils.is_configured(tournament):
            return None
        return TournamentConnectionField(
            label=_('FFE'),
            template='/ffe_tournament_connection_value.html',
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
        return '/ffe_tournament_card_action_menu_items.html'

    @hookimpl
    def get_tournament_tie_breaks_warning_message(
        self, tournament: Tournament
    ) -> str | None:
        if not FFEUtils.get_tournament_plugin_data(tournament).ffe_id:
            return None
        if FFEUtils.supports_team_transfer(tournament):
            return None
        return PapiConverter.check_tiebreaks_warning(
            tournament.tie_breaks, three_points_for_a_win=tournament.win_points == 3.0
        )

    @hookimpl
    def get_tournament_pairing_warning_message(
        self, tournament: Tournament
    ) -> str | None:
        if not FFEUtils.get_tournament_plugin_data(tournament).ffe_id:
            return None
        if FFEUtils.supports_team_transfer(tournament):
            return None
        return PapiConverter.check_pairing_warning(tournament)

    @hookimpl
    def signal_tournament_set(
        self, event: Event, stored_tournament: StoredTournament
    ) -> str | None:
        if blocker := PapiConverter.check_rounds(stored_tournament.rounds):
            return blocker
        pairing_variation = PairingVariationManager(event).get_object(
            stored_tournament.pairing
        )
        if warning := PapiConverter.check_pairing_variation_warning(pairing_variation):
            return warning
        return None

    @hookimpl
    def signal_special_result_set(
        self, tournament: Tournament, result: Result
    ) -> str | None:
        if FFEUtils.supports_team_transfer(tournament):
            return None
        return PapiConverter.check_result(result, tournament)

    @hookimpl
    def insert_tournament_criteria_types(
        self, criteria_types: list[type[TournamentCriterion]]
    ) -> None:
        licence: type[TournamentCriterion] = FfeLicenceTournamentCriterion
        league: type[TournamentCriterion] = FfeLeagueTournamentCriterion
        gender: type[TournamentCriterion] = GenderTournamentCriterion
        PluginUtils.insert_on_equals(criteria_types, licence, gender)
        PluginUtils.insert_on_equals(criteria_types, league, licence)

    # ---------------------------------------------------------------------------------
    # Upload
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_player_data_checks(self, event: Event) -> Iterable[PlayerDataCheck]:
        if not FFEUtils.event_supports_ffe_transfer(event):
            return []
        count = FFEUtils.count_licensed_players_without_date_of_birth(event.players)
        if not count:
            return []
        manager = DataSourceManager()
        online = manager.get_object(FfeOnlineDataSource.static_id())
        local = manager.get_object(FfeLocalDataSource.static_id())
        # The installed copy misses some players the online database holds. The
        # update window tries the online database whatever its last known
        # status, which may be out of date, and says when it falls back
        data_source_id = online.id
        fallback_data_source_id = local.id if local.is_available else None
        if fallback_data_source_id and not online.is_active:
            data_source_id, fallback_data_source_id = local.id, None
        return [
            PlayerDataCheck(
                ngettext(
                    'The date of birth of {count} licensed player is unknown: '
                    'the FFE rejects the files with wrong dates of birth.',
                    'The dates of birth of {count} licensed players are unknown: '
                    'the FFE rejects the files with wrong dates of birth.',
                    count,
                ).format(count=count),
                data_source_id,
                fallback_data_source_id,
            )
        ]

    @hookimpl
    def get_nav_data_transfer_items(
        self, event: Event
    ) -> Iterable[NavDataTransferItem]:
        if not FFEUtils.event_supports_ffe_transfer(event):
            return []
        return [
            NavDataTransferItem(
                key='ffe_upload',
                title=_('FFE'),
                icon_path='/images/ffe.png',
                modal_route_name='ffe-upload-modal',
                has_upload_error=any(
                    FFEUtils.get_tournament_plugin_data(tournament).upload_failure_id
                    # Set up to be sent, but nothing can be
                    or (
                        FFEUtils.supports_ffe_transfer(tournament)
                        and FFEUtils.is_configured(tournament)
                        and FFEUtils.upload_unavailable_message(tournament)
                    )
                    for tournament in event.tournaments
                ),
            )
        ]

    # ---------------------------------------------------------------------------------
    # Printing
    # ---------------------------------------------------------------------------------

    @hookimpl
    def insert_print_document(self, print_documents: list[type[PrintDocument]]) -> None:
        from data.print_documents.documents import MatchSheetsPrintDocument

        print_documents.append(FFEPrintDocument)
        # Place the FFE fiche right after the match sheets document.
        try:
            index = print_documents.index(MatchSheetsPrintDocument)
            print_documents.insert(index + 1, FfePairingSheetDocument)
        except ValueError:
            print_documents.append(FfePairingSheetDocument)

    @hookimpl
    def insert_print_option(self, print_options: list[type[PrintOption]]) -> None:
        print_options.insert(0, FFEArbiterPrintOption)
        print_options.insert(0, FFEChiefArbiterPrintOption)
        print_options.insert(0, FFEWriterPrintOption)
        print_options.insert(0, FFEDocumentTypePrintOption)
        print_options.append(FFET3NoLicencePlayersPrintOption)
        print_options.append(FFET4NoLicencePlayersPrintOption)
        print_options.append(FFETraineePrintOption)

    @hookimpl
    def alter_print_and_screen_player_columns(
        self,
        usage: ColumnUsage,
        player_columns: list[TournamentPlayerTableColumn],
    ) -> None:
        league_column = FfeLeagueTableColumn(usage)
        # Sits before the club, after any identity columns between the two;
        # tables without a club column keep it beside the federation.
        if any(
            isinstance(column, player_table.ClubColumn) for column in player_columns
        ):
            PluginUtils.insert_on_isinstance(
                player_columns,
                league_column,
                player_table.ClubColumn,
                after=False,
            )
        else:
            PluginUtils.insert_on_isinstance(
                player_columns,
                league_column,
                player_table.FederationColumn,
            )
        PluginUtils.insert_on_isinstance(
            player_columns,
            FfeLicenceTypeTableColumn(usage),
            player_table.PaidColumn,
            after=False,
        )

    @hookimpl
    def insert_print_player_splitter_types(
        self, player_splitter_types: list[type[PlayerSplitter]]
    ) -> None:
        lps: type[PlayerSplitter] = LeaguePlayerSplitter
        cps: type[PlayerSplitter] = ClubPlayerSplitter
        PluginUtils.insert_on_equals(player_splitter_types, lps, cps)

    @hookimpl
    def insert_print_qrcode_types(self, qrcode_types: list[type[QRCodeType]]) -> None:
        qrcode_types.append(FFESiteQRCodeType)

    @hookimpl
    def insert_print_individual_team_types(
        self, individual_team_types: list[type[IndividualTeamType]]
    ) -> None:
        ltt: type[IndividualTeamType] = FfeLeagueIndividualTeamType
        ctt: type[IndividualTeamType] = ClubIndividualTeamType
        PluginUtils.insert_on_equals(individual_team_types, ltt, ctt)

    @hookimpl
    def get_extra_statistics_sections(
        self, document: PrintDocument, tournaments: list[Tournament]
    ) -> Iterable[ExtraStatisticsSection]:
        if isinstance(document, StatisticsPrintDocument):
            counter = Counter[str](
                league
                for tournament in tournaments
                for p in tournament.tournament_players
                if (league := FFEUtils.get_player_plugin_data(p).league) is not None
            )

            if not counter:
                return []

            items: list[tuple[str, int]] = list(counter.items())
            items = sorted(items, key=lambda item: (-item[1], item[0]))
            rows = dict(items)

            return [
                ExtraStatisticsSection(
                    at='club',
                    title=_('Leagues'),
                    rows=rows,
                    subtitle=ngettext(
                        '{count} league represented',
                        '{count} leagues represented',
                        len(rows),
                    ).format(count=len(rows)),
                )
            ]
        return []

    # ---------------------------------------------------------------------------------
    # Tie breaks
    # ---------------------------------------------------------------------------------

    @property
    def _tie_break_types(self) -> list[type[BasePapiTieBreak]]:
        return [
            ffe_tie_breaks.PapiBuchholzTieBreak,
            ffe_tie_breaks.PapiPerformanceTieBreak,
            ffe_tie_breaks.PapiSumOfBuchholzTieBreak,
            ffe_tie_breaks.PapiKashdanTieBreak,
        ]

    @hookimpl
    def insert_tie_break_types(self, tie_break_types: list[type[TieBreak]]) -> None:
        for tie_break_type in self._tie_break_types:
            PluginUtils.insert_on_equals(
                tie_break_types, tie_break_type, tie_break_type.base_tie_break_type()
            )
        tie_break_types.append(ffe_tie_breaks.BerlinTieBreak)
        tie_break_types.append(ffe_tie_breaks.GamePointsDifferentialTieBreak)
        tie_break_types.append(ffe_tie_breaks.GamePointsForTieBreak)
        tie_break_types.append(ffe_tie_breaks.BoardDifferentialTieBreak)
        tie_break_types.append(ffe_tie_breaks.LowestOwnAverageRatingTieBreak)

    @hookimpl
    def insert_tie_break_option_types(
        self, tie_break_option_types: list[type[TieBreakOption]]
    ) -> None:
        tie_break_option_types.append(PapiBuchholzTypeOption)

    @hookimpl
    def insert_rule_sets(self, rule_sets: list[type[RuleSet]]) -> None:
        rule_sets.append(CoupeJeanClaudeLoubatiereRuleSet)
        rule_sets.append(CoupeDeLaPariteRuleSet)
        rule_sets.append(ChampionnatFemininN1N2RuleSet)

    @hookimpl
    def insert_swiss_system_tie_break_sets(
        self, system_sets: list[SystemTieBreakSet]
    ) -> None:
        from plugins.ffe import ffe_tie_breaks
        from plugins.ffe.ffe_tie_breaks import (
            PapiBuchholzTypeOption,
            StandardPapiBuchholzType,
            CutPapiBuchholzType,
        )

        system_sets.append(
            SystemTieBreakSet(
                key=f'{PLUGIN_NAME}:youth-championship-swiss',
                name=_('"France jeunes" and qualifiers'),
                tie_breaks=[
                    tie_breaks_module.PointsTieBreak(),
                    ffe_tie_breaks.PapiBuchholzTieBreak(
                        [PapiBuchholzTypeOption(CutPapiBuchholzType().id)]
                    ),
                    ffe_tie_breaks.PapiBuchholzTieBreak(
                        [PapiBuchholzTypeOption(StandardPapiBuchholzType().id)]
                    ),
                    ffe_tie_breaks.PapiPerformanceTieBreak(),
                ],
            )
        )
        system_sets.append(
            SystemTieBreakSet(
                key=f'{PLUGIN_NAME}:youth-championship-swiss-unrated',
                name=_('"France jeunes" and qualifiers - Unrated'),
                tie_breaks=[
                    tie_breaks_module.PointsTieBreak(),
                    ffe_tie_breaks.PapiBuchholzTieBreak(
                        [PapiBuchholzTypeOption(CutPapiBuchholzType().id)]
                    ),
                    ffe_tie_breaks.PapiBuchholzTieBreak(
                        [PapiBuchholzTypeOption(StandardPapiBuchholzType().id)]
                    ),
                    ProgressiveScoresTieBreak(),
                ],
            )
        )

    @hookimpl
    def insert_team_swiss_system_tie_break_sets(
        self, system_sets: list[SystemTieBreakSet]
    ) -> None:
        # TODO add the FFE-specific tie-breaks needed
        pass

    @hookimpl
    def insert_team_round_robin_system_tie_break_sets(
        self, system_sets: list[SystemTieBreakSet]
    ) -> None:
        # TODO add the FFE-specific tie-breaks needed
        pass

    @hookimpl
    def add_tie_breaks_to_trf_acronym_mapping(
        self, tie_break_by_acronym: dict[str, TieBreak]
    ) -> None:
        for buchholz_type in PapiBuchholzTypeManager().objects():
            tie_break = PapiBuchholzTieBreak([PapiBuchholzTypeOption(buchholz_type.id)])
            tie_break_by_acronym[tie_break.trf_acronym] = tie_break
        tie_break_by_acronym |= {
            tie_break.trf_acronym: tie_break
            for tie_break in [
                ffe_tie_breaks.PapiPerformanceTieBreak(),
                ffe_tie_breaks.PapiSumOfBuchholzTieBreak(),
                ffe_tie_breaks.PapiKashdanTieBreak(),
                ffe_tie_breaks.BerlinTieBreak(),
                ffe_tie_breaks.GamePointsDifferentialTieBreak(),
                ffe_tie_breaks.GamePointsForTieBreak(),
                ffe_tie_breaks.LowestOwnAverageRatingTieBreak(),
            ]
        }

    # ---------------------------------------------------------------------------------
    # Pairings
    # ---------------------------------------------------------------------------------

    @hookimpl
    def insert_swiss_pairing_variation_types(
        self, variation_types: list[type[SwissVariation]]
    ) -> None:
        variation_types.append(NicoisSwissVariation)

    # ---------------------------------------------------------------------------------
    # Prizes
    # ---------------------------------------------------------------------------------

    @hookimpl
    def insert_player_filter_types(
        self, player_filter_types: list[type[PlayerFilter]]
    ) -> None:
        league: type[PlayerFilter] = FfeLeaguePlayerFilter
        club: type[PlayerFilter] = ClubPlayerFilter
        PluginUtils.insert_on_equals(player_filter_types, league, club)

    @hookimpl
    def insert_player_filter_option_types(
        self, player_filter_option_types: list[type[PlayerFilterOption]]
    ) -> None:
        league: type[PlayerFilterOption] = FfeLeaguesFilterOption
        club: type[PlayerFilterOption] = ClubsFilterOption
        PluginUtils.insert_on_equals(player_filter_option_types, league, club)

    # ---------------------------------------------------------------------------------
    # Accounts
    # ---------------------------------------------------------------------------------

    @hookimpl
    def get_account_plugin_data_class(self) -> tuple[str, type[AccountPluginData]]:
        return self.id, FfeAccountPluginData

    @hookimpl
    def get_account_form_fields_template_and_data(self) -> tuple[str, dict[str, Any]]:
        return (
            '/ffe_account_form_fields.html',
            {
                'ffe_arbiter_title_options': {
                    WebContext.value_to_form_data(
                        ffe_arbiter_title.value
                    ): ffe_arbiter_title.name
                    for ffe_arbiter_title in FFEArbiterTitle
                },
            },
        )

    @hookimpl
    def validate_account_form_fields(
        self,
        data: dict[str, str],
        errors: dict[str, str],
    ) -> None:
        field: str = 'ffe_arbiter_title'
        try:
            if value := WebContext.form_data_to_str(data, field):
                FFEArbiterTitle(value)
        except ValueError:
            errors[field] = f'Invalid FFE arbiter title [{data[field]}].'

        ffe_licence_number: str | None = WebContext.form_data_to_str(
            data, field := 'ffe_licence_number'
        )
        if ffe_licence_number and not PlayerFFELicence.validate(ffe_licence_number):
            errors[field] = _(
                'Invalid FFE licence number [{ffe_licence_number}].'
            ).format(ffe_licence_number=data[field])

    @hookimpl
    def get_account_card_title_suffix(self, account: Account) -> str | None:
        title = FFEUtils.get_account_plugin_data(account).ffe_arbiter_title
        if title != FFEArbiterTitle.NONE:
            return title.short_name
        return None

    # ---------------------------------------------------------------------------------
    # Plugin hooks
    # ---------------------------------------------------------------------------------

    @hookimpl
    def augment_sce_player_sync_data_from_player(
        self,
        player: TournamentPlayer,
        sync_data: SCEPlayerSyncData,
    ) -> None:
        plugin_data = FFEUtils.get_player_plugin_data(player)
        sync_data.ffe_licence = plugin_data.ffe_licence
        sync_data.ffe_league = regional_league(plugin_data.league)

    @hookimpl
    def augment_sce_player_sync_data_from_sce_data(
        self,
        sce_data: dict[str, Any],
        sync_data: SCEPlayerSyncData,
    ) -> None:
        sync_data.national_id = sce_data['national_id']
        sync_data.ffe_licence = PlayerFFELicence(
            sce_data['ffe_licence_type'] or PlayerFFELicence.NONE
        )
        sync_data.ffe_league = regional_league(sce_data['ffe_league'])

    @hookimpl
    def augment_stored_player_from_sce_player_sync_data(
        self,
        event: Event,
        stored_player: StoredPlayer,
        sync_data: SCEPlayerSyncData,
        database: EventDatabase | None,
    ) -> None:
        plugin_data = FfePlayerPluginData.from_stored_value(
            stored_player.plugin_data.get(PLUGIN_NAME, {})
        )
        plugin_data.ffe_licence = sync_data.ffe_licence
        # A league Sharly-Chess.com does not know is kept rather than cleared.
        if sync_data.ffe_league or regional_league(plugin_data.league):
            plugin_data.league = sync_data.ffe_league
        stored_player.plugin_data[PLUGIN_NAME] = plugin_data.to_stored_value()

    @hookimpl
    def update_sce_player_diff_field_labels(
        self, diff_fields: dict[str, str | None]
    ) -> None:
        diff_fields['national_id'] = pgettext('licence number', 'FFE Licence no.')
        diff_fields['ffe_licence_str'] = _('FFE Licence')
        diff_fields['ffe_league'] = _('League')

    @hookimpl
    def add_sce_upload_player_custom_fields(
        self, custom_fields: dict[str, Any], player: TournamentPlayer
    ) -> None:
        plugin_data = FFEUtils.get_player_plugin_data(player)
        if plugin_data.league:
            custom_fields['ffe_league'] = plugin_data.league

    @hookimpl
    def alter_sce_upload_player_columns(self, columns: list[SCEUploadColumn]) -> None:
        league = SCEUploadColumn('ffe_league', _('League'), is_custom=True)
        PluginUtils.insert_on_attr_equals(columns, league, 'id', 'federation')

    @hookimpl
    def alter_sce_upload_ranking_columns(self, columns: list[SCEUploadColumn]) -> None:
        league = SCEUploadColumn('ffe_league', _('League'), is_custom=True)
        PluginUtils.insert_on_attr_equals(columns, league, 'id', 'federation')
