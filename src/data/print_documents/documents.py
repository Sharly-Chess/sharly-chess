import itertools
import logging
import math
from datetime import date, datetime
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property, partial
from typing import Any, TYPE_CHECKING, override, cast
from collections.abc import Callable

from markupsafe import Markup

from common.exception import SharlyChessException, OptionError
from common.i18n import DEFAULT_LOCALE, _, locale_set_to, ngettext, pgettext
from common.i18n.utils import ordinal_integer, unicode_normalize
from common.logger import get_logger
from data.access_levels.actions import AuthAction
from data.account import Account
from data.access_levels.client import Client
from data.board import Board, compute_round_board_numbers
from data.pairings.fixed_table import FixedPairingTable
from data.pairings.round_robin_grid import team_grid, team_player_grid
from data.teams.team_board import TeamBoard
from data.columns import player_table as columns
from data.columns.board_table import (
    BoardColumn,
    PairingResultColumn,
    ResultColumn,
    WrittenResultColumn,
)
from data.columns.handlers import PlayerColumnHandler, BoardColumnHandler
from data.columns.player_table import TournamentPlayerTableColumn
from data.columns.column import ColumnUsage
from data.event import Event
from data.norms import ForecastRequirement
from data.pairings.engines import (
    RoundRobinPairingEngine,
    TeamRoundRobinPairingEngine,
)
from data.pairings.acceleration import AcceleratedSwissVariation
from data.pairings.fixed_table import PairingTableProvider
from data.pairings.molter import MolterPairingSystem
from data.pairings.scheveningen import ScheveningenPairingSystem
from data.pairings.settings import AccelerationRule
from data.pairings.systems import (
    RoundRobinPairingSystem,
    SwissPairingSystem,
    TeamRoundRobinPairingSystem,
)
from data.pairing import Pairing, RatingChange
from data.player import TournamentPlayer
from utils.enum import Cadence
from data.print_documents.options import (
    PairingStylePrintOption,
    MandatoryPlayerPrintOption,
    NormChoicePrintOption,
    NormsForecastSortPrintOption,
    OptionalPlayerPrintOption,
    Rule143ExemptionPrintOption,
    PlayerSplitPrintOption,
    PrintOption,
    QRCodeNetworkPrintOption,
    QRCodePrintOption,
    RoundPrintOption,
    MatchSheetSelectionPrintOption,
    MatchSheetArbiterPrintOption,
    ChiefArbiterPrintOption,
    ArbiterNormCandidatePrintOption,
    ArbiterNormForm,
    ArbiterNormFormPrintOption,
    ArbiterNormSigneePrintOption,
    TeamRoundRobinGridPlayersPrintOption,
    GridPlayerSortPrintOption,
    TeamGridSortPrintOption,
    ListPlayerSortPrintOption,
    ShowWarningsPrintOption,
    ShowTiedPlayersPrintOption,
    KnockoutSchedulePrintOption,
    NonMonetaryPrintOption,
    FederationPrintOption,
    ResultSpacePrintOption,
    ClubThresholdPrintOption,
    TournamentPrintOption,
    TournamentsPrintOption,
    PlaceCardPrintOption,
    PlaceCardTemplatePrintOption,
    PlaceCardMirrorPrintOption,
    PlaceCardCropMarksPrintOption,
    PlaceCardBoardNumbersPrintOption,
    OptionalPlayersPrintOption,
    PlayerHistoryOption,
    PlaceCardPrizeCategoryPrintOption,
    PlaceCardPrizeWinnersPrintOption,
    IndividualTeamTypePrintOption,
    IndividualTeamSizePrintOption,
    IndividualTeamMinGenderCountPrintOption,
    IndividualTeamMaxPerEntityPrintOption,
    IndividualTeamDisplayIncompletePrintOption,
    FixedBoardOrderPrintOption,
    ColumnSelectionPrintOption,
    PlayerListColumnsPrintOption,
    PlayerCheckinListColumnsPrintOption,
)
from data.print_documents.fonts import print_font_faces
from data.print_documents.page_layout import page_footer_rule
from data.print_documents.place_cards.crop_marks import PlaceCardCropMarks
from data.print_documents.place_cards.template import (
    PlaceCardTemplate,
)
from data.print_documents.place_cards.types import (
    PlaceCardType,
    PrizeCardSelection,
    PrizeCategoryCardType,
)
from data.print_documents.individual_teams import IndividualTeamType, IndividualTeam
from data.tournament import Tournament
from plugins.manager import plugin_manager
from utils import Utils
from utils.date_time import format_datetime
from utils.enum import (
    Result,
    TitleNorm,
    PlayerGender,
    PlayerRatingType,
    RoleType,
    ScoreType,
)
from utils.option import Option, OptionHandler
from utils.enum import PlayerTitle

if TYPE_CHECKING:
    from data.pairings.knockout_helpers.layout import BracketLayout

logger: logging.Logger = get_logger()


def provisional_title(title: str, tournament: Tournament, round_: int) -> str:
    """*title*, said to be provisional when the standings after *round_*
    count adjourned games as draws."""
    if tournament.adjourned_boards(before_round=round_ + 1):
        return _('{title} (provisional)').format(title=title)
    return title


def round_start_str(tournament: Tournament, round_: int) -> str | None:
    """When the round starts, if it is scheduled."""
    start = tournament.round_datetimes.get(round_)
    if start is None:
        return None
    return _('Round #{round} starts {datetime}').format(
        round=round_, datetime=format_datetime(start)
    )


class PrintDocument(OptionHandler[PrintOption], ABC):
    def __init__(
        self,
        client: Client | None = None,
        options: list[PrintOption] | None = None,
    ):
        self.client: Client | None = client
        self.event: Event | None = None if self.client is None else self.client.event
        super().__init__(options)

    def get_client(self) -> Client:
        assert self.client is not None
        return self.client

    def get_event(self) -> Event:
        assert self.event is not None
        return self.event

    def get_allowed_tournaments(self) -> list[Tournament]:
        return self.get_client().allowed_tournaments_for_action(
            AuthAction.GENERATE_DOCUMENTS
        )

    hide_for_team_events: bool = False
    hide_for_individual_events: bool = False

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not allowed_tournaments and (
            TournamentPrintOption in cls.available_options()
            or TournamentsPrintOption in cls.available_options()
        ):
            return False
        if (
            cls.hide_for_team_events
            and allowed_tournaments
            and any(t.event.is_team_event for t in allowed_tournaments)
        ):
            return False
        return not (
            cls.hide_for_individual_events
            and allowed_tournaments
            and any(not t.event.is_team_event for t in allowed_tournaments)
        )

    @classmethod
    def picker_name(cls, allowed_tournaments: list[Tournament]) -> str:
        """The name the picker lists the document under, for an event of
        the given tournaments."""
        return cls.static_name()

    @classmethod
    def option_types_for_tournament(
        cls, tournament: Tournament
    ) -> list[type[PrintOption]]:
        """The options that apply when the document is printed for
        ``tournament``; the picker shows only these. Defaults to every
        available option."""
        return cls.available_options()

    @override
    def default_options(self) -> list[PrintOption]:
        return [option_type(self.event) for option_type in self.available_options()]

    @override
    def _get_option[V: Option](self, option_type: type[V]) -> V:
        return next(
            (option for option in self.options if isinstance(option, option_type)),
            option_type(self.get_event()),
        )

    @property
    def tournament(self) -> Tournament:
        """The tournament for which the document is printed."""
        tournament_id = self._get_option(TournamentPrintOption).value
        if tournament_id:
            return self.get_event().tournaments_by_id[tournament_id]
        return self.tournaments[0]

    @property
    def tournaments(self) -> list[Tournament]:
        """The tournaments for which the document is printed."""
        tournament_ids = self._get_option(TournamentsPrintOption).value
        if not tournament_ids:
            return self.get_allowed_tournaments()
        return [
            self.get_event().tournaments_by_id[int(tournament_id)]
            for tournament_id in tournament_ids.split(';')
        ]

    @cached_property
    def mandatory_player(self) -> TournamentPlayer:
        player_id = self._get_option(MandatoryPlayerPrintOption).value
        # A mandatory player option with nobody chosen fails validation.
        assert player_id is not None
        return self.tournament.tournament_players_by_id[player_id]

    @cached_property
    def optional_player(self) -> TournamentPlayer | None:
        if player_id := self._get_option(OptionalPlayerPrintOption).value:
            return self.tournament.tournament_players_by_id[player_id]
        return None

    @cached_property
    def optional_players(self) -> list[TournamentPlayer]:
        return [
            self.tournament.tournament_players_by_id[player_id]
            for player_id in self._get_option(OptionalPlayersPrintOption).value
        ]

    @property
    def subtitle(self) -> str:
        """Subtitle of the print document."""
        return (
            self.get_event().name
            if len(self.tournaments) == len(list(self.get_event().tournaments))
            else ', '.join(tournament.name for tournament in self.tournaments)
        )

    @property
    def header_meta(self) -> str | None:
        """A line under the subtitle, such as when the round starts."""
        return None

    @property
    def font_faces(self) -> Markup:
        return print_font_faces()

    @property
    def page_footer_css(self) -> Markup | None:
        """The footer of the pages: the event, when the document was
        printed, and the page number."""
        event_name = '' if self.event is None else self.event.name
        printed_at = _('Printed {datetime}').format(
            datetime=format_datetime(datetime.now())
        )
        return page_footer_rule(event_name, printed_at)

    @property
    @abstractmethod
    def title(self) -> str:
        """Header of the print document."""

    @property
    def tab_title(self) -> str:
        title = self.name
        if TournamentPrintOption in self.available_options():
            title += f' - {self.tournament.name}'
        return title

    @property
    @abstractmethod
    def template_name(self) -> str:
        """Name of the template representing the printed document.
        Template is intended to be used with a context where
        "document" refers to the PrintDocument object
        """

    @property
    @abstractmethod
    def template_context(self) -> dict[str, Any]:
        """Context to pass to the template *template_name*.
        If multiple classes use the same template, an abstract class per
        template should be defined with the required context, with each
        context variable being a property of this class."""


class PlayerPrintDocument(PrintDocument, ABC):
    @property
    def template_name(self) -> str:
        return '/admin/print/players.html'

    @property
    @abstractmethod
    def ordered_tournament_players(self) -> list[TournamentPlayer]:
        """List of players in the order they should appear in the document."""

    @property
    def ordered_split_players(self) -> dict[str, list[TournamentPlayer]]:
        splitter = self._get_option(PlayerSplitPrintOption).player_splitter
        return splitter.split_players(self.get_event(), self.ordered_tournament_players)

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentsPrintOption, PlayerSplitPrintOption]

    @property
    def column_handler(self) -> PlayerColumnHandler:
        return PlayerColumnHandler(self.get_event(), ColumnUsage.PRINT)

    @property
    def multiple_tournaments(self) -> bool:
        return True

    @override
    @property
    def subtitle(self) -> str:
        """Subtitle of the print document."""
        return (
            self.tournament.name if not self.multiple_tournaments else super().subtitle
        )

    @property
    @abstractmethod
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        """List of all the columns to display in the tables of the document."""

    def _selected_columns(
        self,
        columns: list[TournamentPlayerTableColumn],
        option_type: type[ColumnSelectionPrintOption],
    ) -> list[TournamentPlayerTableColumn]:
        """*columns* with the optional ones left out when their checkbox is
        not ticked. A column with no toggle id is always kept."""
        shown = set(self._get_option(option_type).value)
        return [
            column
            for column in columns
            if column.toggle_id is None or column.toggle_id in shown
        ]

    def heading_before(
        self, player: TournamentPlayer, previous: TournamentPlayer | None
    ) -> str | None:
        """The heading of a group of rows starting with *player*, the row
        before being *previous*'s."""
        return None

    @property
    def template_context(self) -> dict[str, Any]:
        return {
            'tournament': self.tournament,
            'tournaments': self.tournaments,
            'subtitle': self.subtitle,
            'ordered_split_players': self.ordered_split_players,
            'player_columns': self.player_columns,
            'row_count': [1],
        }


class PlayerListPrintDocument(PlayerPrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'player-list'

    @staticmethod
    def static_name() -> str:
        return _('List of players')

    @property
    def title(self) -> str:
        return _('List of players')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            *PlayerPrintDocument.available_options(),
            ListPlayerSortPrintOption,
            PlayerListColumnsPrintOption,
        ]

    @property
    def ordered_tournament_players(self) -> list[TournamentPlayer]:
        tournament_ids = [tournament.id for tournament in self.tournaments]
        tournament_players: list[TournamentPlayer] = [
            player.single_tournament_player
            for player in self.get_event().tournament_players
            if player.single_tournament.id in tournament_ids
        ]
        list_player_sorter = self._get_option(
            ListPlayerSortPrintOption
        ).list_player_sorter
        return list_player_sorter.sort_tournament_players(tournament_players)

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        columns = self.column_handler.get_player_list_columns(len(self.tournaments) > 1)
        return self._selected_columns(columns, PlayerListColumnsPrintOption)


class PlayerCheckinListPrintDocument(PlayerPrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'player-checkin-list'

    @staticmethod
    def static_name() -> str:
        return _('Players check-in list')

    @property
    def title(self) -> str:
        return _('Players check-in list')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            *PlayerPrintDocument.available_options(),
            PlayerCheckinListColumnsPrintOption,
        ]

    @property
    def ordered_tournament_players(self) -> list[TournamentPlayer]:
        tournament_ids = [tournament.id for tournament in self.tournaments]
        return [
            player.single_tournament_player
            for player in self.get_event().sorted_players
            if player.single_tournament.id in tournament_ids
        ]

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        columns = self.column_handler.get_player_checkin_list_columns(
            len(self.tournaments) > 1
        )
        return self._selected_columns(columns, PlayerCheckinListColumnsPrintOption)


class AbstractPlayerRankingPrintDocument(PlayerPrintDocument, ABC):
    @property
    def ranking_round(self) -> int:
        return (
            self._get_option(RoundPrintOption).value
            or self.tournament.max_ranking_round
        )

    @property
    def ordered_tournament_players(self) -> list[TournamentPlayer]:
        return list(
            self.tournament.compute_tournament_player_ranks(
                after_round=self.ranking_round
            ).values()
        )

    @override
    def heading_before(
        self, player: TournamentPlayer, previous: TournamentPlayer | None
    ) -> str | None:
        if player.is_excluded_from_standings and (
            previous is None or not previous.is_excluded_from_standings
        ):
            return _('Not ranked')
        return None

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, PlayerSplitPrintOption, RoundPrintOption]

    @override
    @property
    def multiple_tournaments(self) -> bool:
        return False

    @override
    def validate_options(self) -> None:
        super().validate_options()
        ranking_round = self._get_option(RoundPrintOption)
        if ranking_round.value is None:
            return
        if ranking_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                ranking_round,
            )
        if ranking_round.value > self.tournament.max_ranking_round:
            raise OptionError(
                _('This round is not finished (last finished: #{round}).').format(
                    round=self.tournament.max_ranking_round
                ),
                ranking_round,
            )


class PlayerRankingPrintDocument(AbstractPlayerRankingPrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'individual-ranking'

    @staticmethod
    def static_name() -> str:
        return _('Individual ranking')

    @property
    def title(self) -> str:
        if self.ranking_round == 0:
            return _('Ranking before the first round')
        return provisional_title(
            _('Ranking after round #{round}').format(round=self.ranking_round),
            self.tournament,
            self.ranking_round,
        )

    @property
    def ordered_tournament_players(self) -> list[TournamentPlayer]:
        return [
            player
            for player in super().ordered_tournament_players
            if not player.is_excluded_from_standings
        ]

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.column_handler.get_player_ranking_columns(self.tournament)


class PlayerCrosstablePrintDocument(AbstractPlayerRankingPrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'crosstable'

    @staticmethod
    def static_name() -> str:
        return _('Crosstable')

    @property
    def title(self) -> str:
        if self.ranking_round == 0:
            return _('Crosstable before the first round')
        return provisional_title(
            _('Crosstable after round #{round}').format(round=self.ranking_round),
            self.tournament,
            self.ranking_round,
        )

    @property
    def include_player_history(self) -> bool:
        return self._get_option(PlayerHistoryOption).value

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.column_handler.get_player_crosstable_columns(
            self.tournament, self.ranking_round
        )

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            *AbstractPlayerRankingPrintDocument.available_options(),
            PlayerHistoryOption,
        ]

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'include_player_history': self.include_player_history,
            'max_round': self.ranking_round,
        }


class KnockoutBracketPrintDocument(PrintDocument):
    """A bracket diagram for a knock-out — the upper/lower brackets and the
    grand final (single elimination is just the one bracket, plus a
    third-place match when played). Offered only for knock-out tournaments."""

    @staticmethod
    def static_id() -> str:
        return 'knockout-bracket'

    @staticmethod
    def static_name() -> str:
        return _('Knock-out Bracket')

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            tournament.pairing_system.eliminates_participants
            for tournament in allowed_tournaments
        )

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, KnockoutSchedulePrintOption]

    @property
    def show_schedule(self) -> bool:
        return self._get_option(KnockoutSchedulePrintOption).value

    @property
    def title(self) -> str:
        return _('Knock-out Schedule') if self.show_schedule else _('Knock-out Bracket')

    @property
    def template_name(self) -> str:
        return '/admin/print/knockout_bracket.html'

    @property
    def template_context(self) -> dict[str, Any]:
        from data.pairings.knockout_helpers.bracket_svg import build_svg

        layout = self.tournament.knockout.layout()
        context: dict[str, Any] = {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'show_schedule': self.show_schedule,
        }
        if self.show_schedule:
            context['schedule'] = self._schedule_rounds(layout)
        else:
            context['svg'] = build_svg(layout) if layout is not None else None
        return context

    def _schedule_rounds(self, layout: BracketLayout | None) -> list[dict[str, Any]]:
        """The bracket as a chronological list: one entry per app round, each
        grouping its matches by bracket round (a round can hold both a
        winners' and a losers' game), with the round's scheduled date/time when
        one has been set."""
        if layout is None:
            return []
        round_datetimes = self.tournament.round_datetimes
        by_round: dict[int, list[dict[str, Any]]] = {}
        for section in layout.sections:
            for column in section.columns:
                for app_round in column.app_rounds or (column.app_round,):
                    by_round.setdefault(app_round, []).append(
                        {'name': column.name, 'matches': list(column.matches)}
                    )
        return [
            {
                'app_round': app_round,
                'groups': by_round[app_round],
                'datetime': (
                    format_datetime(dt)
                    if (dt := round_datetimes.get(app_round))
                    else ''
                ),
            }
            for app_round in sorted(by_round)
        ]


class PlayerRoundPerformanceIndicatorPrintDocument(PrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'round-performance-indicators'

    @staticmethod
    def static_name() -> str:
        return _('Round performance indicators')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, RoundPrintOption]

    @property
    def title(self) -> str:
        return _('Performance indicators for round #{round}').format(
            round=self.ranking_round
        )

    @property
    def ranking_round(self) -> int:
        return (
            self._get_option(RoundPrintOption).value
            or self.tournament.max_ranking_round
        )

    @property
    def template_name(self) -> str:
        return '/admin/print/round_performance.html'

    @property
    def ordered_players(
        self,
    ) -> list[tuple[TournamentPlayer, TournamentPlayer, Result, float]]:
        ranking_round = self.ranking_round
        if not ranking_round:
            return []
        results: list[tuple[TournamentPlayer, TournamentPlayer, Result, float]] = []
        for tournament_player in self.tournament.tournament_players:
            pairing = tournament_player.pairings[ranking_round]
            rating_change = tournament_player.round_performance(ranking_round)
            if pairing.opponent_id and pairing.played and rating_change is not None:
                opponent = self.tournament.tournament_players_by_id[pairing.opponent_id]
                results.append(
                    (tournament_player, opponent, pairing.result, rating_change)
                )
        return sorted(results, key=lambda p: -p[3])

    @override
    def validate_options(self) -> None:
        super().validate_options()
        ranking_round = self._get_option(RoundPrintOption)
        if ranking_round.value is None:
            if self.tournament.max_ranking_round < 1:
                raise OptionError(
                    _('The tournament has not yet started.'),
                    ranking_round,
                )
            return
        if ranking_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                ranking_round,
            )
        if ranking_round.value > self.tournament.max_ranking_round:
            raise OptionError(
                _('This round is not finished (last finished: #{round}).').format(
                    round=self.tournament.max_ranking_round
                ),
                ranking_round,
            )

    @property
    def template_context(self) -> dict[str, Any]:
        return {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'scores': self.ordered_players,
            'ranking_round': self.ranking_round,
        }


class BoardPrintDocument(PrintDocument, ABC):
    @property
    def template_name(self) -> str:
        return '/admin/print/boards.html'

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, RoundPrintOption]

    @property
    @abstractmethod
    def result_column_type(self) -> type[BoardColumn]:
        """The column between the two players."""

    @property
    def show_federation(self) -> bool:
        return False

    @property
    def table_classes(self) -> str:
        """The classes of the table, setting how roomy its rows are."""
        return ''

    @property
    def board_columns(self) -> list[BoardColumn]:
        columns = BoardColumnHandler(ColumnUsage.PRINT).get_print_pairings_columns(
            self.tournament,
            self.at_round,
            self.result_column_type,
            show_federation=self.show_federation,
        )
        boards = self.boards
        return [
            column
            for column in columns
            if column.print_role != 'title'
            or any(column.get_cell_content(board) for board in boards)
        ]

    @property
    def boards(self) -> list[Board]:
        self.tournament.set_for_round(self.at_round)
        return self.tournament.get_round_boards(self.at_round)

    @property
    def header_meta(self) -> str | None:
        return round_start_str(self.tournament, self.at_round)

    @property
    def template_context(self) -> dict[str, Any]:
        return {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'boards': self.boards,
            'board_columns': self.board_columns,
            'table_classes': self.table_classes,
        }

    @property
    def at_round(self) -> int:
        return self._get_option(RoundPrintOption).value or self.tournament.current_round

    @override
    def validate_options(self) -> None:
        super().validate_options()
        at_round = self._get_option(RoundPrintOption)
        if at_round.value is None:
            return
        if at_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                at_round,
            )
        if at_round.value > self.tournament.last_shown_round:
            if self.tournament.pairing_system == SwissPairingSystem():
                raise OptionError(
                    _(
                        'There are no pairings for this round (last round with pairings: #{round}).'
                    ).format(round=self.tournament.last_shown_round)
                    if self.tournament.last_shown_round
                    else _('There are no pairings for this round (no round paired).'),
                    at_round,
                )
            raise OptionError(
                _("This round hasn't started (current round: #{round}).").format(
                    round=self.tournament.current_round
                ),
                at_round,
            )


class PairingPrintDocument(PrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'pairings'

    @staticmethod
    def static_name() -> str:
        return _('Pairings by round')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            PairingStylePrintOption,
            RoundPrintOption,
            FixedBoardOrderPrintOption,
            FederationPrintOption,
            ResultSpacePrintOption,
        ]

    @cached_property
    def sub_document(self) -> PrintDocument:
        return self._get_option(
            PairingStylePrintOption
        ).pairing_style.print_document_type(self.client, options=self.options)

    @property
    def title(self) -> str:
        return self.sub_document.title

    @property
    def template_name(self) -> str:
        return self.sub_document.template_name

    @property
    def template_context(self) -> dict[str, Any]:
        return self.sub_document.template_context


class BoardPairingPrintDocument(BoardPrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'board-pairings'

    @staticmethod
    def static_name() -> str:
        return _('Board Pairings')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            *BoardPrintDocument.available_options(),
            FixedBoardOrderPrintOption,
            FederationPrintOption,
            ResultSpacePrintOption,
        ]

    @property
    def show_federation(self) -> bool:
        return bool(self._get_option(FederationPrintOption).value)

    @property
    def result_space(self) -> bool:
        return bool(self._get_option(ResultSpacePrintOption).value)

    @property
    def result_column_type(self) -> type[BoardColumn]:
        return WrittenResultColumn if self.result_space else PairingResultColumn

    @property
    def table_classes(self) -> str:
        return 'result-space' if self.result_space else ''

    @property
    def title(self) -> str:
        return _('Pairings for round #{round}').format(round=self.at_round)

    @property
    def boards(self) -> list[Board]:
        boards = super().boards
        if self.tournament.leave_fixed_board_holes:
            return boards
        if (
            self._get_option(FixedBoardOrderPrintOption).value
            == FixedBoardOrderPrintOption.NATURAL
        ):
            return boards
        return sorted(boards, key=lambda board: board.number)


class PlayerPairingPrintDocument(PlayerPrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'player-pairings'

    @staticmethod
    def static_name() -> str:
        return _('Player pairings')

    @property
    def title(self) -> str:
        return _('Pairings for round #{round}').format(round=self.at_round)

    @property
    def at_round(self) -> int:
        return self._get_option(RoundPrintOption).value or self.tournament.current_round

    @override
    @property
    def multiple_tournaments(self) -> bool:
        return False

    @override
    @property
    def ordered_tournament_players(self) -> list[TournamentPlayer]:
        self.tournament.set_for_round(self.at_round)
        return self.tournament.sorted_tournament_players

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.column_handler.get_alpha_board_player_columns()

    @property
    def opponent_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.column_handler.get_alpha_board_opponent_columns()

    @property
    def template_name(self) -> str:
        return '/admin/print/pairings_by_player.html'

    @property
    def template_context(self) -> dict[str, Any]:
        return super().template_context | {
            'pairings_round': self.at_round,
            'opponent_columns': self.opponent_columns,
        }


class ResultPrintDocument(BoardPrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'results'

    @staticmethod
    def static_name() -> str:
        return _('Results')

    @property
    def title(self) -> str:
        return _('Results for round #{round}').format(round=self.at_round)

    @property
    def result_column_type(self) -> type[BoardColumn]:
        return ResultColumn


LANDSCAPE_MAX_BOARDS = 8
"""The most boards a match sheet holds on a landscape page."""


class MatchSheetsPrintDocument(PairingPrintDocument):
    """The pairings document of team events. Systems that pair whole teams
    print one signature-ready table per team match in the round, used by
    arbiters to capture each match's individual results + captains'
    signatures; the selection option lets the arbiter print only a subset
    of matches. Systems that pair flat boards (fixed tables) have no
    matches to sheet: they print the plain pairings, with its options."""

    hide_for_team_events = False
    hide_for_individual_events = True

    @staticmethod
    def static_id() -> str:
        return 'match-sheets'

    @staticmethod
    def static_name() -> str:
        return _('Match sheets')

    @classmethod
    @override
    def picker_name(cls, allowed_tournaments: list[Tournament]) -> str:
        if any(t.pairing_system.paired_by_team for t in allowed_tournaments):
            return cls.static_name()
        return PairingPrintDocument.static_name()

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            *PairingPrintDocument.available_options(),
            MatchSheetSelectionPrintOption,
            MatchSheetArbiterPrintOption,
        ]

    @classmethod
    @override
    def option_types_for_tournament(
        cls, tournament: Tournament
    ) -> list[type[PrintOption]]:
        if not tournament.pairing_system.paired_by_team:
            return PairingPrintDocument.available_options()
        return [
            TournamentPrintOption,
            RoundPrintOption,
            MatchSheetSelectionPrintOption,
            MatchSheetArbiterPrintOption,
        ]

    @property
    def sheets_mode(self) -> bool:
        return self.tournament.pairing_system.paired_by_team

    @property
    def template_name(self) -> str:
        if not self.sheets_mode:
            return super().template_name
        return '/admin/print/match_sheets.html'

    @property
    def at_round(self) -> int:
        return self._get_option(RoundPrintOption).value or self.tournament.current_round

    @property
    def title(self) -> str:
        if not self.sheets_mode:
            return super().title
        return _('Match sheets for round #{round}').format(round=self.at_round)

    @property
    def tab_title(self) -> str:
        if not self.sheets_mode:
            return f'{PairingPrintDocument.static_name()} - {self.tournament.name}'
        return super().tab_title

    @property
    def page_break(self) -> bool:
        # Match sheets always start on a fresh page (one match per page).
        return True

    @property
    def landscape(self) -> bool:
        """Sheets are printed across the width of the page, larger, when
        every match fits on a landscape page."""
        return all(
            len(team_board.boards) + len(team_board.extra_games) <= LANDSCAPE_MAX_BOARDS
            for team_board in self.team_boards
        )

    @property
    def team_boards(self) -> list[TeamBoard]:
        self.tournament.set_for_round(self.at_round)
        all_boards = [
            tb
            for tb in self.tournament.get_round_team_boards(self.at_round)
            if tb.stored_team_board.team_b_id is not None
        ]
        selected_ids = set(self._get_option(MatchSheetSelectionPrintOption).value or [])
        if not selected_ids:
            return all_boards
        return [tb for tb in all_boards if tb.id in selected_ids]

    @override
    def validate_options(self) -> None:
        super().validate_options()
        at_round = self._get_option(RoundPrintOption)
        if at_round.value is None:
            return
        if at_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                at_round,
            )
        if at_round.value > self.tournament.last_shown_round:
            raise OptionError(
                _(
                    'There are no pairings for this round (last round '
                    'with pairings: #{round}).'
                ).format(round=self.tournament.last_shown_round),
                at_round,
            )

    def player_national_id(self, tournament_player: TournamentPlayer) -> str:
        """The player's national id, when a plugin provides one (via the
        same hook that fills the TRF national records)."""
        from data.input_output.trf.trf_data import TrfNationalPlayer

        national_player = TrfNationalPlayer(player_id=0)
        plugin_manager.hook_for_event(
            self.tournament.event, 'augment_trf_national_player'
        )(player=tournament_player, trf_national_player=national_player)
        return national_player.national_id

    @property
    def arbiter_name(self) -> str | None:
        account_id = self._get_option(MatchSheetArbiterPrintOption).value
        if account_id is None:
            return None
        account = self.tournament.event.accounts_by_id.get(account_id)
        return account.full_name if account is not None else None

    @property
    def template_context(self) -> dict[str, Any]:
        if not self.sheets_mode:
            return super().template_context
        return {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'team_boards': self.team_boards,
            'page_break': self.page_break,
            'arbiter_name': self.arbiter_name,
            'player_national_id': self.player_national_id,
            'landscape': self.landscape,
        }


class TeamPairingsPrintDocument(PrintDocument):
    """The team matches of a round on a single list, without the players of
    their boards, for team captains. Offered for systems that pair whole
    teams."""

    hide_for_individual_events = True

    @staticmethod
    def static_id() -> str:
        return 'team-pairings'

    @staticmethod
    def static_name() -> str:
        return _('Team pairings')

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(t.pairing_system.paired_by_team for t in allowed_tournaments)

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, RoundPrintOption]

    @property
    def at_round(self) -> int:
        return self._get_option(RoundPrintOption).value or self.tournament.current_round

    @property
    def title(self) -> str:
        return _('Team pairings for round #{round}').format(round=self.at_round)

    @property
    def template_name(self) -> str:
        return '/admin/print/team_pairings.html'

    @property
    def team_boards(self) -> list[TeamBoard]:
        """The matches of the round and its allocated bye, without the byes
        of the absent teams, which have no table."""
        self.tournament.set_for_round(self.at_round)
        return [
            team_board
            for team_board in self.tournament.get_round_team_boards(self.at_round)
            if not team_board.is_manual_bye
        ]

    @override
    def validate_options(self) -> None:
        super().validate_options()
        if not self.tournament.pairing_system.paired_by_team:
            raise OptionError(
                _('The teams of this tournament are not paired against each other.'),
                self._get_option(TournamentPrintOption),
            )
        at_round = self._get_option(RoundPrintOption)
        if at_round.value is None:
            return
        if at_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                at_round,
            )
        if at_round.value > self.tournament.last_shown_round:
            raise OptionError(
                _(
                    'There are no pairings for this round (last round '
                    'with pairings: #{round}).'
                ).format(round=self.tournament.last_shown_round)
                if self.tournament.last_shown_round
                else _('There are no pairings for this round (no round paired).'),
                at_round,
            )

    @property
    def template_context(self) -> dict[str, Any]:
        return {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'team_boards': self.team_boards,
            'show_points': not self.tournament.hide_team_block_points,
        }


class TeamRankingPrintDocument(PrintDocument):
    """Team-tournament equivalent of :class:`PlayerRankingPrintDocument`.
    Renders the team standings table (rank, team, played, W/D/L, MP/GP,
    team tie-breaks) for the team event."""

    hide_for_individual_events = True

    @staticmethod
    def static_id() -> str:
        return 'team-ranking'

    @staticmethod
    def static_name() -> str:
        return _('Team ranking')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, RoundPrintOption]

    @property
    def template_name(self) -> str:
        return '/admin/print/team_ranking.html'

    @property
    def ranking_round(self) -> int:
        return (
            self._get_option(RoundPrintOption).value
            or self.tournament.max_ranking_round
        )

    @property
    def title(self) -> str:
        if self.ranking_round == 0:
            return _('Team ranking before the first round')
        return provisional_title(
            _('Team ranking after round #{round}').format(round=self.ranking_round),
            self.tournament,
            self.ranking_round,
        )

    @override
    def validate_options(self) -> None:
        super().validate_options()
        ranking_round = self._get_option(RoundPrintOption)
        if ranking_round.value is None:
            return
        if ranking_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                ranking_round,
            )
        if ranking_round.value > self.tournament.max_ranking_round:
            raise OptionError(
                _('This round is not finished (last finished: #{round}).').format(
                    round=self.tournament.max_ranking_round
                ),
                ranking_round,
            )

    @property
    def template_context(self) -> dict[str, Any]:
        primary_is_mp = (
            self.tournament.pairing_system.paired_by_team
            and self.tournament.primary_score == ScoreType.MATCH_POINTS
        )
        team_tie_breaks = self.tournament.team_tie_breaks
        standings = [
            row
            for row in self.tournament.team_standings(after_round=self.ranking_round)
            if not row.team.is_excluded_from_standings
        ]
        # A knock-out ranks by the round reached, shown as a plain-language
        # result, not match/game points or standings tie-breaks.
        eliminates = self.tournament.pairing_system.eliminates_participants
        return {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'standings': standings,
            'primary_is_mp': primary_is_mp,
            'team_tie_breaks': team_tie_breaks,
            'eliminates': eliminates,
            'knockout_standings': (
                self.tournament.knockout.team_standing_labels(
                    after_round=self.ranking_round
                )
                if eliminates
                else {}
            ),
        }


class RoundRobinGridPrintDocument(PrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'berger-grid'

    @staticmethod
    def static_name() -> str:
        return _('Round-robin grid')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption, GridPlayerSortPrintOption]

    @property
    def title(self) -> str:
        return provisional_title(self.name, self.tournament, self.tournament.rounds)

    @property
    def template_name(self) -> str:
        return '/admin/print/round_robin_grid.html'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            tournament.pairing_system == RoundRobinPairingSystem()
            for tournament in allowed_tournaments
        )

    def validate_options(self) -> None:
        super().validate_options()
        option = self._get_option(TournamentPrintOption)
        tournament = self.tournament
        if tournament.pairing_system != RoundRobinPairingSystem():
            raise OptionError(
                _('This document is only available for Round-Robin tournaments.'),
                option,
                field_id='document',
            )
        if not tournament.is_fully_paired:
            raise OptionError(
                _('This document is not available for unpaired tournaments.'),
                option,
                field_id='document',
            )

    @cached_property
    def grid_id_by_seat(self) -> dict[int, int]:
        """The grid number of each seat: a player and their replacements
        share a line, placed where the first of them is sorted."""
        grid_player_sorter = self._get_option(
            GridPlayerSortPrintOption
        ).grid_player_sorter
        tournament = self.tournament
        seats: list[int] = []
        for tournament_player in grid_player_sorter.sorted_tournament_players(
            tournament
        ):
            if (seat := tournament_player.seat_id) not in seats:
                seats.append(seat)
        return {seat: index + 1 for index, seat in enumerate(seats)}

    def _seat_dropped(self, seat: int) -> bool:
        return any(
            player.is_excluded_from_standings
            for player in self.tournament.seat_players(seat)
        )

    @cached_property
    def excluded_grid_ids(self) -> set[int]:
        """Grid numbers of the participants dropped from the standings
        (FIDE 6.6): every cell of their row and of their column holds an
        annulled game, shown crossed out."""
        return {
            grid_id
            for seat, grid_id in self.grid_id_by_seat.items()
            if self._seat_dropped(seat)
        }

    def grid_results_points(self, results: list[list[Result | None]]) -> str:
        return Utils.points_str(
            sum(
                result.points(self.tournament.point_values)
                for result in itertools.chain.from_iterable(results)
                if result is not None
            )
        )

    def build_result_grid(self) -> dict[int, list[list[Result | None]]]:
        """Build the results of each seat in a grid format ordered by the
        grid numbers. Such a grid is returned per encounter."""
        tournament = self.tournament
        pairing_engine = tournament.pairing_variation.engine
        assert isinstance(pairing_engine, RoundRobinPairingEngine)
        result_grid: dict[int, list[list[Result | None]]] = {
            seat: [
                [None] * pairing_engine.player_encounters
                for __ in range(tournament.seat_count)
            ]
            for seat in self.grid_id_by_seat
        }
        for tournament_player in tournament.tournament_players:
            for pairing in tournament_player.pairings.values():
                if not pairing.opponent_id:
                    continue
                opponent_grid_id = self.grid_id_by_seat[
                    tournament.seat_of(pairing.opponent_id)
                ]
                if not self._set_encounter_result(
                    tournament_player.seat_id,
                    opponent_grid_id,
                    pairing.result,
                    result_grid,
                ):
                    opponent = tournament.tournament_players_by_id[pairing.opponent_id]
                    raise SharlyChessException(
                        f'More than {len(result_grid[tournament_player.seat_id][opponent_grid_id - 1])} encounters between '
                        f'players {tournament_player.full_name} and {opponent.full_name}.'
                    )
        return result_grid

    @staticmethod
    def _set_encounter_result(
        seat: int,
        opponent_grid_id: int,
        result: Result,
        result_grid: dict[int, list[list[Result | None]]],
    ) -> bool:
        for round_, round_result in enumerate(result_grid[seat][opponent_grid_id - 1]):
            if round_result is None:
                result_grid[seat][opponent_grid_id - 1][round_] = result
                return True
        return False

    @property
    def template_context(self) -> dict[str, Any]:
        tournament = self.tournament
        tournament.compute_tournament_player_ranks()
        return {
            'document': self,
            'tournament': tournament,
            'subtitle': tournament.name,
            'rows': [
                {
                    'grid_id': self.grid_id_by_seat[seat],
                    'players': tournament.seat_players(seat),
                    'results': results,
                    'dropped': self._seat_dropped(seat),
                }
                for seat, results in self.build_result_grid().items()
            ],
            'excluded_grid_ids': self.excluded_grid_ids,
        }


class TeamRoundRobinGridPrintDocument(PrintDocument):
    """Berger crosstable for team round-robins. Unlike the individual
    grid, team round-robins are paired round by round (lineups change
    between rounds), so the encounter schedule is computed from the
    Berger tables: played encounters show the match score, future ones
    the round in which they will take place."""

    hide_for_individual_events = True

    @staticmethod
    def static_id() -> str:
        return 'team-berger-grid'

    @staticmethod
    def static_name() -> str:
        return _('Round-robin grid')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            RoundPrintOption,
            TeamGridSortPrintOption,
            TeamRoundRobinGridPlayersPrintOption,
        ]

    @property
    def title(self) -> str:
        return provisional_title(self.name, self.tournament, self.ranking_round)

    @property
    def ranking_round(self) -> int:
        """Round the grid is tallied up to — the chosen round, else the
        last finished one (same default as the team-ranking document, so
        the points and tie-breaks match it)."""
        return (
            self._get_option(RoundPrintOption).value
            or self.tournament.max_ranking_round
        )

    @property
    def template_name(self) -> str:
        return '/admin/print/team_round_robin_grid.html'

    @property
    def by_player(self) -> bool:
        return bool(self._get_option(TeamRoundRobinGridPlayersPrintOption).value)

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            isinstance(tournament.pairing_system, TeamRoundRobinPairingSystem)
            for tournament in allowed_tournaments
        )

    def validate_options(self) -> None:
        super().validate_options()
        option = self._get_option(TournamentPrintOption)
        if not isinstance(self.tournament.pairing_system, TeamRoundRobinPairingSystem):
            raise OptionError(
                _('This document is only available for Round-Robin tournaments.'),
                option,
                field_id='document',
            )
        if not self.tournament.has_pairings:
            raise OptionError(
                _('This document is not available for unpaired tournaments.'),
                option,
                field_id='document',
            )
        round_option = self._get_option(RoundPrintOption)
        if round_option.value is not None:
            if round_option.value > self.tournament.rounds:
                raise OptionError(
                    _(
                        'This round is not valid (the tournament has {rounds} rounds).'
                    ).format(rounds=self.tournament.rounds),
                    round_option,
                )
            if round_option.value > self.tournament.max_ranking_round:
                raise OptionError(
                    _('This round is not finished (last finished: #{round}).').format(
                        round=self.tournament.max_ranking_round
                    ),
                    round_option,
                )

    @property
    def template_context(self) -> dict[str, Any]:
        tournament = self.tournament
        # Tally only up to the displayed round (the entire stored schedule
        # would over-count rounds that aren't finished yet, so the points
        # and tie-breaks wouldn't match the team-ranking document).
        bound_round = self.ranking_round
        subtitle = (
            _('Before the first round')
            if bound_round == 0
            else _('After round #{round}').format(round=bound_round)
        )
        teams = self._get_option(TeamGridSortPrintOption).team_grid_sorter.sorted_teams(
            tournament
        )
        grid_id_by_team_id = {team.id: i + 1 for i, team in enumerate(teams)}

        cells = team_grid(tournament, lambda round_: round_ <= bound_round)

        standings_by_team_id = {
            entry.team.id: entry
            for entry in tournament.team_standings(after_round=bound_round)
        }

        if self.by_player:
            player_rows, player_cells = team_player_grid(
                tournament, teams, lambda round_: round_ <= bound_round
            )
            return {
                'tournament': self.tournament,
                'subtitle': subtitle,
                'by_player': True,
                'player_rows': player_rows,
                'player_cells': player_cells,
            }

        return {
            'tournament': self.tournament,
            'subtitle': subtitle,
            'by_player': False,
            'teams': teams,
            'grid_id_by_team_id': grid_id_by_team_id,
            'cells': cells,
            'standings_by_team_id': standings_by_team_id,
            # Mirror the team-ranking document so the Pts column and the
            # tie-break columns match it exactly.
            'primary_is_mp': (
                tournament.pairing_system.paired_by_team
                and tournament.primary_score == ScoreType.MATCH_POINTS
            ),
            'team_tie_breaks': tournament.team_tie_breaks,
        }


class FixedPairingTablePrintDocument(PrintDocument, ABC):
    """The fixed pairing schedule of a table-driven team system: one row
    per board, one column per round. Cells show ``<team letter><board> –
    <team letter><board>``; a legend maps each letter to its team.

    The whole schedule is known before a move is played, so this prints
    as soon as the teams are entered."""

    hide_for_individual_events = True

    @staticmethod
    @abstractmethod
    def system_type() -> type:
        """The pairing system this document belongs to."""

    @property
    @abstractmethod
    def wrong_system_message(self) -> str:
        """Shown when the chosen tournament uses another system."""

    @property
    @abstractmethod
    def no_table_message(self) -> str:
        """Shown when the tournament's shape has no table."""

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption]

    @property
    def title(self) -> str:
        return self.name

    @property
    def template_name(self) -> str:
        return '/admin/print/fixed_pairing_table.html'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            isinstance(tournament.pairing_system, cls.system_type())
            for tournament in allowed_tournaments
        )

    def validate_options(self) -> None:
        super().validate_options()
        option = self._get_option(TournamentPrintOption)
        tournament = self.tournament
        if not isinstance(tournament.pairing_system, self.system_type()):
            raise OptionError(self.wrong_system_message, option)
        if self._table() is None:
            raise OptionError(self.no_table_message, option)

    def _ordered_teams(self) -> list:
        # Canonical order = pairing order; letter A = first team, B = second…
        return sorted(
            self.tournament.teams,
            key=lambda t: (
                t.pairing_number if t.pairing_number is not None else float('inf'),
                t.name.lower(),
            ),
        )

    def _table(self) -> FixedPairingTable | None:
        tournament = self.tournament
        teams = self._ordered_teams()
        players_per_team = tournament.team_player_count or 0
        system = tournament.pairing_system
        assert isinstance(system, PairingTableProvider)
        return system.get_table(len(teams), players_per_team, tournament)

    @property
    def template_context(self) -> dict[str, Any]:
        tournament = self.tournament
        teams = self._ordered_teams()
        team_by_letter = {chr(ord('A') + i): team for i, team in enumerate(teams)}
        table = self._table()
        assert table is not None  # guarded by validate_options

        all_rounds = list(table.rounds)
        round_names = [f'{_("R")}{i + 1}' for i in range(table.regular_round_count)]

        def cell(p: Any) -> str:
            return f'{p.white_team}{p.white_index} – {p.black_team}{p.black_index}'

        board_count = len(all_rounds[0]) if all_rounds else 0
        board_rows = [
            [cell(round_[board]) for round_ in all_rounds]
            for board in range(board_count)
        ]
        legend = [
            {'letter': letter, 'team': team_by_letter[letter]}
            for letter in sorted(team_by_letter)
        ]
        return {
            'tournament': tournament,
            'round_names': round_names,
            'board_rows': board_rows,
            'legend': legend,
        }


class MolterTablePrintDocument(FixedPairingTablePrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'molter-table'

    @staticmethod
    def static_name() -> str:
        return _('Molter table')

    @staticmethod
    def system_type() -> type:
        return MolterPairingSystem

    @property
    def wrong_system_message(self) -> str:
        return _('This document is only available for Molter tournaments.')

    @property
    def no_table_message(self) -> str:
        return _('No Molter table is available for this tournament size.')


class ScheveningenTablePrintDocument(FixedPairingTablePrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'scheveningen-table'

    @staticmethod
    def static_name() -> str:
        return _('Scheveningen table')

    @staticmethod
    def system_type() -> type:
        return ScheveningenPairingSystem

    @property
    def wrong_system_message(self) -> str:
        return _('This document is only available for Scheveningen tournaments.')

    @property
    def no_table_message(self) -> str:
        return _('No Scheveningen table is available for this tournament size.')


class AccelerationRulesPrintDocument(PrintDocument):
    """The acceleration a Swiss tournament is paired with: the rules of
    the system, then how they apply to the tournament — the groups, the
    virtual points granted (the rules exported as TRF 250 records) and
    the players with their group."""

    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'acceleration-rules'

    @staticmethod
    def static_name() -> str:
        return _('Acceleration rules')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption]

    @property
    def title(self) -> str:
        return self.name

    @property
    def template_name(self) -> str:
        return '/admin/print/acceleration_rules.html'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            isinstance(tournament.pairing_variation, AcceleratedSwissVariation)
            for tournament in allowed_tournaments
        )

    def validate_options(self) -> None:
        super().validate_options()
        if not isinstance(self.tournament.pairing_variation, AcceleratedSwissVariation):
            raise OptionError(
                _(
                    'This document is only available for tournaments paired '
                    'with an accelerated system.'
                ),
                self._get_option(TournamentPrintOption),
            )

    @staticmethod
    def _rounds_str(first_round: int, last_round: int) -> str:
        if first_round == last_round:
            return _('Round {round}').format(round=first_round)
        return _('Rounds {min_round}-{max_round}').format(
            min_round=first_round, max_round=last_round
        )

    @property
    def template_context(self) -> dict[str, Any]:
        tournament = self.tournament
        variation = tournament.pairing_variation
        assert isinstance(variation, AcceleratedSwissVariation)
        players = sorted(
            tournament.tournament_players,
            key=lambda player: (
                player.pairing_number
                if player.pairing_number is not None
                else float('inf'),
                player.full_name.lower(),
            ),
        )
        players_by_number = {
            player.pairing_number: player
            for player in players
            if player.pairing_number is not None
        }
        number_ranges_by_group = variation.get_acceleration_number_range_by_group(
            tournament
        )

        def group_of(player: TournamentPlayer) -> str:
            number = player.pairing_number
            if number is None:
                return ''
            return next(
                (
                    str(group)
                    for group, (first, last) in number_ranges_by_group.items()
                    if first <= number <= last
                ),
                '',
            )

        def rule_players(rule: AccelerationRule) -> str:
            if rule.group is not None:
                return _('Group {group}').format(group=rule.group)
            number_range = rule.resolved_number_range(tournament)
            assert number_range is not None
            first, last = number_range
            if first != last:
                return _('Nos. {first}–{last}').format(first=first, last=last)
            player = players_by_number.get(first)
            if player is None:
                return _('No. {number}').format(number=first)
            return _('No. {number} ({name})').format(
                number=first, name=player.full_name
            )

        rules = variation.get_tournament_accelerated_rules(tournament)
        return {
            'tournament': tournament,
            'variation': variation,
            'description': variation.rules_description(tournament),
            'rounds': _('Rounds: {rounds}.').format(
                rounds=tournament.rounds,
            ),
            'scoring': _('Points for a win: {win}, for a draw: {draw}.').format(
                win=Utils.points_str(tournament.win_points),
                draw=Utils.points_str(tournament.draw_points),
            ),
            'groups': [
                {
                    'group': str(group),
                    'first': first,
                    'last': last,
                    'count': last - first + 1,
                    'r1_count': len(
                        [
                            player
                            for player in tournament.players
                            if first <= (player.pairing_number or 0) <= last
                            and not player.pairings_by_round[1].next_round_bye
                        ]
                    ),
                }
                for group, (first, last) in number_ranges_by_group.items()
            ],
            'show_thresholds': any(rule.points_threshold for rule in rules),
            'rules': [
                {
                    'rounds': self._rounds_str(*rule.resolved_round_range(tournament)),
                    'players': rule_players(rule),
                    'threshold': Utils.points_str(rule.points_threshold),
                    'vpoints': Utils.points_str(rule.vpoints),
                }
                for rule in rules
            ],
            'players': [
                {
                    'number': player.pairing_number,
                    'name': player.full_name,
                    'rating': player.rating,
                    'group': group_of(player),
                }
                for player in players
            ],
        }


class RoundRobinSchedulePrintDocument(PrintDocument):
    """Every round of a round-robin tournament (individual or team) as one
    pairing table per round, in the style of the per-round pairings: the
    table number, the two opponents and the result once it is known. The
    rounds are read from the saved schedule, so the rounds not paired yet
    are listed too."""

    @staticmethod
    def static_id() -> str:
        return 'round-robin-schedule'

    @staticmethod
    def static_name() -> str:
        return _('Round-robin pairings')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentPrintOption]

    @property
    def title(self) -> str:
        return self.name

    @property
    def template_name(self) -> str:
        return '/admin/print/round_robin_schedule.html'

    @staticmethod
    def _is_round_robin(tournament: Tournament) -> bool:
        return isinstance(
            tournament.pairing_system,
            (RoundRobinPairingSystem, TeamRoundRobinPairingSystem),
        )

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(cls._is_round_robin(t) for t in allowed_tournaments)

    def validate_options(self) -> None:
        super().validate_options()
        option = self._get_option(TournamentPrintOption)
        if not self._is_round_robin(self.tournament):
            raise OptionError(
                _('This document is only available for round-robin tournaments.'),
                option,
                field_id='document',
            )
        if not self.tournament.has_pairings:
            raise OptionError(
                _('This document is not available for unpaired tournaments.'),
                option,
                field_id='document',
            )

    @property
    def template_context(self) -> dict[str, Any]:
        tournament = self.tournament
        rounds = tournament.rounds
        engine = tournament.pairing_variation.engine
        is_team = isinstance(tournament.pairing_system, TeamRoundRobinPairingSystem)
        if is_team:
            rounds_data = self._team_rounds_data(tournament, engine, rounds)
            show_titles = False
        else:
            rounds_data = self._individual_rounds_data(tournament, engine, rounds)
            show_titles = any(
                match['left'].display_title or match['right'].display_title
                for round_data in rounds_data
                for match in round_data['matches']
            )
        return {
            'tournament': tournament,
            'rounds_data': rounds_data,
            'is_team': is_team,
            'show_titles': show_titles,
        }

    @staticmethod
    def _team_rounds_data(
        tournament: Tournament, engine: Any, rounds: int
    ) -> list[dict[str, Any]]:
        assert isinstance(engine, TeamRoundRobinPairingEngine)
        name_by_id = {team.id: team.name for team in tournament.teams}
        # The played match for each (round, team pair), to fill in the score.
        match_by_round_pair: dict[tuple[int, frozenset], Any] = {}
        for round_ in range(1, rounds + 1):
            for team_board in tournament.get_round_team_boards(round_):
                stb = team_board.stored_team_board
                if stb.team_b_id is None:
                    continue
                match_by_round_pair[
                    (round_, frozenset({stb.team_a_id, stb.team_b_id}))
                ] = team_board
        schedule = engine.full_schedule(tournament)
        rounds_data: list[dict[str, Any]] = []
        for round_ in range(1, rounds + 1):
            matches: list[dict[str, Any]] = []
            exempt: str | None = None
            real_pairs = [
                (a_id, b_id)
                for a_id, b_id in schedule.get(round_, [])
                if a_id is not None and b_id is not None
            ]
            for a_id, b_id in schedule.get(round_, []):
                if a_id is None or b_id is None:
                    real = a_id if a_id is not None else b_id
                    exempt = name_by_id.get(real) if real is not None else None
            # Table numbers a round not yet paired would get: a fixed team
            # takes its table, the rest fill the gaps compactly, exactly as
            # the pairing will freeze them. A paired round keeps the numbers
            # it was frozen with (the team board's display number), which a
            # later change to a fixed table must not disturb.
            live_numbers = compute_round_board_numbers(
                [
                    (
                        position,
                        engine._match_fixed_table(tournament, pair),
                        position + 1,
                    )
                    for position, pair in enumerate(real_pairs)
                ],
                first_board_number=1,
                leave_holes=False,
            )
            for position, (a_id, b_id) in enumerate(real_pairs):
                left_name = name_by_id.get(a_id, '')
                right_name = name_by_id.get(b_id, '')
                number = str(live_numbers[position])
                result = None
                played = match_by_round_pair.get((round_, frozenset({a_id, b_id})))
                if played is not None:
                    # Orient the displayed match to the stored team_a/team_b.
                    stb = played.stored_team_board
                    left_name = name_by_id.get(stb.team_a_id, '')
                    if stb.team_b_id is not None:
                        right_name = name_by_id.get(stb.team_b_id, '')
                    if played.display_number:
                        number = str(played.display_number)
                    if played.match_score_pair is not None:
                        result = played.game_score_display
                matches.append(
                    {
                        'number': number,
                        'left': left_name,
                        'right': right_name,
                        'result': result,
                    }
                )
            rounds_data.append({'number': round_, 'matches': matches, 'exempt': exempt})
        return rounds_data

    @staticmethod
    def _individual_rounds_data(
        tournament: Tournament, engine: Any, rounds: int
    ) -> list[dict[str, Any]]:
        assert isinstance(engine, RoundRobinPairingEngine)
        players = tournament.tournament_players_by_id
        schedule = engine.schedule(tournament)
        board_by_round_pair: dict[tuple[int, frozenset], Any] = {}
        for round_ in range(1, rounds + 1):
            for board in tournament.get_round_boards(round_):
                white = board.optional_white_tournament_player
                black = board.black_tournament_player
                if white is None or black is None:
                    continue
                board_by_round_pair[(round_, frozenset({white.id, black.id}))] = board
        rounds_data: list[dict[str, Any]] = []
        for round_ in range(1, rounds + 1):
            matches: list[dict[str, Any]] = []
            exempt: str | None = None
            schedule_round = (
                schedule.rounds.get(round_) if schedule is not None else None
            )
            if schedule_round is None:
                rounds_data.append({'number': round_, 'matches': [], 'exempt': None})
                continue

            def holder(seat: int | None, round_: int = round_) -> Any:
                if seat is None:
                    return None
                return players.get(tournament.seat_holder(seat, round_))

            if (resting := holder(schedule_round.rest)) is not None:
                exempt = resting.full_name
            for table_index, (left_seat, right_seat) in enumerate(
                schedule_round.tables, start=1
            ):
                left_player = holder(left_seat)
                right_player = holder(right_seat)
                if left_player is None or right_player is None:
                    continue
                number = str(table_index)
                result = None
                played_board = board_by_round_pair.get(
                    (round_, frozenset({left_player.id, right_player.id}))
                )
                if played_board is not None:
                    # Orient the displayed game to the played colours.
                    white = played_board.optional_white_tournament_player
                    if white is not None:
                        left_player = white
                        right_player = played_board.black_tournament_player
                    if played_board.number_str:
                        number = played_board.number_str
                    if played_board.result != Result.NO_RESULT:
                        result = played_board.result_str
                matches.append(
                    {
                        'number': number,
                        'left': left_player,
                        'right': right_player,
                        'result': result,
                    }
                )
            rounds_data.append({'number': round_, 'matches': matches, 'exempt': exempt})
        return rounds_data


class PrizeListPrintDocument(PrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'prize-list'

    @staticmethod
    def static_name() -> str:
        return _('Prize list')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentsPrintOption]

    @property
    def title(self) -> str:
        return self.name

    @property
    def template_name(self) -> str:
        return '/admin/print/prize_list.html'

    @property
    def template_context(self) -> dict[str, Any]:
        prize_currency = self.get_event().prize_currency
        return {
            'tournaments': self.tournaments,
            'ordinal_integer': ordinal_integer,
            'prize_currency': prize_currency,
            'format_prize_value': partial(
                Utils.currency_value_str,
                currency=prize_currency,
            ),
        }


class PrizeAssignmentPrintDocument(PrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'prize-assignment'

    @staticmethod
    def static_name() -> str:
        return _('Prize assignment')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentsPrintOption,
            ShowWarningsPrintOption,
            ShowTiedPlayersPrintOption,
        ]

    @property
    def title(self) -> str:
        return _('Prize assignment')

    @property
    def template_name(self) -> str:
        return '/admin/print/prize_assignment.html'

    @property
    def template_context(self) -> dict[str, Any]:
        prize_currency = self.get_event().prize_currency
        return {
            'tournaments': self.tournaments,
            'show_warnings': self._get_option(ShowWarningsPrintOption).value,
            'show_tied_players': self._get_option(ShowTiedPlayersPrintOption).value,
            'ordinal_integer': ordinal_integer,
            'prize_currency': prize_currency,
            'format_prize_value': partial(
                Utils.currency_value_str,
                currency=prize_currency,
            ),
            'player_columns': self.player_columns,
        }

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        return PlayerColumnHandler(
            self.get_event(), ColumnUsage.PRINT
        ).get_prize_assignment_columns()


class PrizeReceiptsPrintDocument(PrintDocument):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'prize-receipts'

    @staticmethod
    def static_name() -> str:
        return _('Prize receipts')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentsPrintOption,
            NonMonetaryPrintOption,
        ]

    @property
    def title(self) -> str:
        return _('Prize receipts')

    @property
    def template_name(self) -> str:
        return '/admin/print/prize_receipts.html'

    @property
    def template_context(self) -> dict[str, Any]:
        prize_currency = self.get_event().prize_currency
        return {
            'tournaments': self.tournaments,
            'monetary_only': not self._get_option(NonMonetaryPrintOption).value,
            'ordinal_integer': ordinal_integer,
            'prize_currency': prize_currency,
            'format_prize_value': partial(
                Utils.currency_value_str,
                currency=prize_currency,
            ),
        }


@dataclass
class StatisticsSection:
    title: str
    rows: dict[str, int]
    subtitle: str | None = None


class StatisticsPrintDocument(PrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'statistics'

    @staticmethod
    def static_name() -> str:
        return _('Statistics')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [TournamentsPrintOption, ClubThresholdPrintOption]

    @property
    def title(self) -> str:
        return _('Participation Statistics')

    @property
    def template_name(self) -> str:
        return '/admin/print/statistics.html'

    def stat_section(
        self,
        attr_name: str,
        title: str,
        *,
        sort_key: Callable[[tuple[Any, int]], Any] | None = None,
        label_getter: Callable[[Any], Any] = lambda x: (
            x.name if hasattr(x, 'name') else x
        ),
        min_count: int | None = None,
        filter_func: Callable[[Any], bool] | None = None,
        subtitle_fn: Callable[[int], str] | None = None,
    ) -> StatisticsSection | None:
        values = [
            value
            for tournament in self.tournaments
            for p in tournament.tournament_players
            if (value := getattr(p, attr_name)) is not None
            and (filter_func(value) if filter_func else True)
        ]

        full_counter = Counter(values)

        if not full_counter:
            return None

        items: list[tuple[Any, int]] = list(full_counter.items())
        if min_count is not None:
            items = [(k, v) for k, v in items if v >= min_count]

        if sort_key:
            items = sorted(items, key=sort_key)

        subtitle = subtitle_fn(len(full_counter)) if subtitle_fn else None

        return StatisticsSection(
            title=title,
            rows={label_getter(k): v for k, v in items},
            subtitle=subtitle,
        )

    def rating_range_section(self) -> StatisticsSection | None:
        all_players = [p for t in self.tournaments for p in t.tournament_players]

        ratings = [p.rating for p in all_players if not p.estimated]
        estimated_count = sum(1 for p in all_players if p.estimated)

        if not ratings and not estimated_count:
            return None

        max_rating = max(ratings, default=0)
        buckets = [(0, 999)]
        r = 1000
        while r <= max_rating:
            buckets.append((r, r + 199))
            r += 200

        # Count players per bucket
        counter: Counter[tuple[int, int]] = Counter()
        for p in all_players:
            if p.estimated:
                continue
            for start, end in buckets:
                if start <= p.rating <= end:
                    counter[(start, end)] += 1
                    break

        rows: dict[str, int] = {
            _('{start} → {end}').format(start=start, end=end): counter[(start, end)]
            for (start, end) in reversed(buckets)
            if counter[(start, end)] > 0
        }

        if estimated_count:
            rows[pgettext('plural for unrated players', 'Unrated')] = estimated_count

        non_estimated_players = [
            player
            for tournament in self.tournaments
            for player in tournament.tournament_players
            if not player.estimated
        ]
        average_rating = (
            round(
                sum(player.rating for player in non_estimated_players)
                / len(non_estimated_players)
            )
            if non_estimated_players
            else None
        )

        return StatisticsSection(
            title=_('Rating ranges'),
            rows=rows,
            subtitle=_('Average rating: {rating}').format(rating=average_rating),
        )

    @property
    def template_context(self) -> dict[str, Any]:
        club_threshold = self._get_option(ClubThresholdPrintOption).value or 0

        statistics: list[StatisticsSection] = []

        per_plugin_sections = plugin_manager.hook_for_event(
            self.get_event(), 'get_extra_statistics_sections'
        )(document=self, tournaments=self.tournaments)

        for attr_name, title, sort_key, min_count, filter_func, subtitle_fn in [
            (
                'tournament',
                _('Tournaments'),
                lambda item: item[0].index,
                None,
                lambda x: x is not None,
                None,
            ),
            (
                'title',
                _('Titled players'),
                lambda item: -item[0].sort_index,
                None,
                lambda x: x != PlayerTitle.NONE,
                None,
            ),
            (
                'rating_type',
                _('Rating types'),
                lambda item: -item[0].value,
                None,
                None,
                None,
            ),
            (
                'category',
                _('Age categories'),
                lambda item: item[0],
                None,
                None,
                None,
            ),
            (
                'gender',
                _('Genders'),
                lambda item: item[0].value,
                None,
                None,
                None,
            ),
            (
                'federation',
                _('Federations'),
                lambda item: (-item[1], item[0].name),
                None,
                None,
                lambda count: ngettext(
                    '{count} federation represented',
                    '{count} federations represented',
                    count,
                ).format(count=count),
            ),
            (
                'club',
                _('Clubs'),
                lambda item: (
                    -item[1],
                    unicode_normalize(
                        item[0].name.lower().translate(str.maketrans('', '', '"\''))
                    ),
                ),
                club_threshold,
                lambda item: item.name != '',
                lambda count: ngettext(
                    '{count} club represented', '{count} clubs represented', count
                ).format(count=count),
            ),
        ]:
            if attr_name == 'tournament' and len(self.tournaments) <= 1:
                continue  # Skip if there's only one tournament

            statistics.extend(
                section
                for sections in per_plugin_sections
                for section in sections
                if section.at == attr_name
            )

            section = self.stat_section(
                attr_name,
                title,
                sort_key=sort_key,
                min_count=min_count,
                filter_func=filter_func,
                subtitle_fn=subtitle_fn,
            )

            if section:
                statistics.append(section)

            if attr_name == 'rating_type':
                section = self.rating_range_section()
                if section:
                    statistics.append(section)

        return {
            'tournaments': self.tournaments,
            'subtitle': self.subtitle,
            'statistics': statistics,
        }


class NormReportPrintDocument(PrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'norm-report'

    @staticmethod
    def static_name() -> str:
        return _('Norm Report')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            MandatoryPlayerPrintOption,
            Rule143ExemptionPrintOption,
        ]

    @property
    def title(self) -> str:
        return 'Certificate of Title Results'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            tournament.cadence == Cadence.STANDARD
            and tournament.has_norm_eligible_titled_players
            for tournament in allowed_tournaments
        )

    def validate_options(self) -> None:
        super().validate_options()
        tournament = self.tournament
        if tournament.cadence != Cadence.STANDARD:
            raise OptionError(
                _(
                    'This document is only available for standard time control tournaments.'
                ),
                self._get_option(TournamentPrintOption),
            )
        if not tournament.has_norm_eligible_titled_players:
            raise OptionError(
                _('This tournament has no norm-eligible titled players.'),
                self._get_option(TournamentPrintOption),
            )

    @property
    def template_name(self) -> str:
        return '/admin/print/norm_report.html'

    @property
    def template_context(self) -> dict[str, Any]:
        from data.norms import apply_143abc_exemption
        from utils.types import Federation

        player_id = self._get_option(MandatoryPlayerPrintOption).value
        # A mandatory player option with nobody chosen fails validation.
        assert player_id is not None
        exemption_code = self._get_option(Rule143ExemptionPrintOption).value
        tournament_player = self.tournament.tournament_players_by_id[player_id]
        norms = {
            norm_title: norm
            for norm_title, norm in tournament_player.achieves_any_title_norm(
                rule_143_exemption=exemption_code
            ).items()
            if norm.meets_gender
            and tournament_player.title_on_norm_ladder(norm_title).sort_index
            < norm_title.player_title.sort_index
        }
        apply_143abc_exemption(
            norms,
            exemption_code,
            tournament_player.federation,
            Federation(self.get_event().federation),
        )
        return {
            'event': self.get_event(),
            'tournament': self.tournament,
            'is_swiss': self.tournament.pairing_system == SwissPairingSystem(),
            'start': self.tournament.start_date.strftime('%Y.%m.%d'),
            'end': self.tournament.stop_date.strftime('%Y.%m.%d'),
            'norms': norms,
            'tournament_player': tournament_player,
            'PlayerTitle': PlayerTitle,
            'rule_143_exemption_code': exemption_code,
        }


class NormCalculationDetailsPrintDocument(PrintDocument):
    """Per-norm calculation audit view — hidden from the document picker
    and only reachable via the "View calculation details" deep-link on
    the IT1 (NormReportPrintDocument).

    `is_available()` returns False so the picker never shows this doc.
    The route handler at `/document-view/{event}/{document}` doesn't
    consult `is_available`, so the deep-link continues to work. This
    keeps the picker clean for arbiters while exposing the full
    calculation audit at a stable URL."""

    @staticmethod
    def static_id() -> str:
        return 'norm-calculation-details'

    @staticmethod
    def static_name() -> str:
        return _('Norm Calculation Details')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            MandatoryPlayerPrintOption,
            NormChoicePrintOption,
            Rule143ExemptionPrintOption,
        ]

    @property
    def title(self) -> str:
        return 'Norm Calculation Details'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        # Hidden from the picker. Reach this doc via the IT1's
        # "View calculation details" deep-link instead.
        return False

    @property
    def template_name(self) -> str:
        return '/admin/print/norm_calculation_details.html'

    @property
    def template_context(self) -> dict[str, Any]:
        from data.norms import (
            apply_143abc_exemption,
            compute_big_tournament_exemption_trail,
            compute_high_level_tournament_trail,
        )
        from utils.enum import TitleNorm as _TitleNorm
        from utils.types import Federation

        player_id = self._get_option(MandatoryPlayerPrintOption).value
        # A mandatory player option with nobody chosen fails validation.
        assert player_id is not None
        exemption_code = self._get_option(Rule143ExemptionPrintOption).value
        tournament_player = self.tournament.tournament_players_by_id[player_id]
        norms = {
            norm_title: norm
            for norm_title, norm in tournament_player.achieves_any_title_norm(
                rule_143_exemption=exemption_code
            ).items()
            if norm.meets_gender
            and tournament_player.title_on_norm_ladder(norm_title).sort_index
            < norm_title.player_title.sort_index
        }
        apply_143abc_exemption(
            norms,
            exemption_code,
            tournament_player.federation,
            Federation(self.get_event().federation),
        )
        norm_choice_value = self._get_option(NormChoicePrintOption).value
        # Resolve the chosen norm name to the TitleNorm enum, scoped to
        # the norms this player can claim. Falls back to the first
        # available if the picked one isn't in the player's list.
        chosen_norm = next(
            (tn for tn in norms if tn.name == norm_choice_value),
            next(iter(norms.keys()), None),
        )
        chosen_norm_result = norms.get(chosen_norm) if chosen_norm else None
        # Threshold the template displays for 1.4.1 — comes straight
        # from the TitleNorm enum (9 for Swiss, 10 for DRR).
        min_games_threshold = (
            _TitleNorm.minimum_rounds(self.tournament) if chosen_norm else 9
        )
        # Two score proofs sharing the same shape — used by section 3 to
        # show the rounding + 1.4.9 dp lookup explicitly.
        # `actual_score_proof`: the player's actual score (upper table).
        # `score_required_proof`: the tipping score that just clears Rp
        # (lower table, the "minimum score to clear the Rp threshold").
        actual_score_proof = self._build_score_proof_for(
            chosen_norm_result,
            chosen_norm_result.score if chosen_norm_result else None,
        )
        tipping_score = (
            chosen_norm_result.score - chosen_norm_result.performance_diff
            if chosen_norm_result and chosen_norm_result.performance_diff is not None
            else None
        )
        score_required_proof = self._build_score_proof_for(
            chosen_norm_result, tipping_score
        )
        return {
            'event': self.get_event(),
            'tournament': self.tournament,
            'is_swiss': self.tournament.pairing_system == SwissPairingSystem(),
            'start': self.tournament.start_date.strftime('%Y.%m.%d'),
            'end': self.tournament.stop_date.strftime('%Y.%m.%d'),
            'norms': norms,
            'chosen_norm': chosen_norm,
            'chosen_norm_result': chosen_norm_result,
            'tournament_player': tournament_player,
            'min_games_threshold': min_games_threshold,
            'rule_143_exemption_code': exemption_code,
            'actual_score_proof': actual_score_proof,
            'score_required_proof': score_required_proof,
            'exemption_trail': compute_big_tournament_exemption_trail(self.tournament),
            'high_level_trail': compute_high_level_tournament_trail(self.tournament),
        }

    @staticmethod
    def _build_score_proof_for(
        norm_result: Any, score: float | None
    ) -> dict[str, Any] | None:
        """Spell out the Rp computation for a given score on this norm.

        Returns None when there's nothing to show (no result, no score,
        or zero played games). Otherwise returns the rounding + lookup
        chain that produces Rp:
        - `score`: the score being explained (as-is).
        - `raw_percent`: 100 × score / played, unrounded.
        - `rounded_percent`: FIDE-rounded (half up) to integer.
        - `dp`: bonus looked up from the 1.4.9 table at the rounded
          fractional. Negative for sub-50% scores.
        - `rp`: Ra + dp.
        Used for both the actual-score row in section 3 and the
        tipping-score proof below it.
        """
        if norm_result is None or score is None or not norm_result.played_games:
            return None
        raw_percent = 100 * score / norm_result.played_games
        rounded_percent = Utils.round_ranking(raw_percent)
        dp = Utils.performance_bonus(rounded_percent / 100)
        return {
            'score': score,
            'raw_percent': raw_percent,
            'rounded_percent': rounded_percent,
            'dp': dp,
            'rp': norm_result.average_rating + dp,
        }


class RatingAchievementCertificatePrintDocument(PrintDocument):
    """Certificate of the highest intermediate FIDE rating a player reached
    during the tournament."""

    @staticmethod
    def static_id() -> str:
        return 'rating-achievement-certificate'

    @staticmethod
    def static_name() -> str:
        return _('Rating Achievement Certificate')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            MandatoryPlayerPrintOption,
            ChiefArbiterPrintOption,
        ]

    @property
    def title(self) -> str:
        return 'Certificate of FIDE Rating Achievement'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            cls._has_fide_rated_players(tournament)
            for tournament in allowed_tournaments
        )

    @staticmethod
    def _has_fide_rated_players(tournament: Tournament) -> bool:
        return tournament.uses_fide_ratings and any(
            tournament_player.rating_used_by_fide.type == PlayerRatingType.FIDE
            for tournament_player in tournament.tournament_players
        )

    @staticmethod
    def _rating_gain(k_factor: int, performance_diff: float) -> int:
        return math.floor(round(k_factor * performance_diff, 2) + 0.5)

    def _games_to_peak(
        self, tournament_player: TournamentPlayer, k_factor: int
    ) -> list[tuple[int, Pairing, RatingChange]]:
        """The games with a final result, including those of a round still
        in play, up to the earliest round after which the intermediate rating
        is at its highest. Empty when no game counts for the rating."""
        games = [
            (round_, pairing, pairing.fide_rating_change(k_factor))
            for round_, pairing in tournament_player.pairings_by_round.items()
            if pairing.played
            and not pairing.result.is_adjourned
            and pairing.opponent is not None
        ]
        peak_count = 0
        peak_gain: int | None = None
        performance_diff = 0.0
        for count, (_round, pairing, rating_change) in enumerate(games, start=1):
            if rating_change.delta is None:
                continue
            performance_diff += pairing.result.point_value - rating_change.expected
            gain = self._rating_gain(k_factor, performance_diff)
            if peak_gain is None or gain > peak_gain:
                peak_count, peak_gain = count, gain
        return games[:peak_count]

    @override
    def validate_options(self) -> None:
        super().validate_options()
        if not self._has_fide_rated_players(self.tournament):
            raise OptionError(
                _('This tournament has no FIDE-rated players.'),
                self._get_option(TournamentPrintOption),
            )
        player_option = self._get_option(MandatoryPlayerPrintOption)
        tournament_player = self.tournament.tournament_players_by_id.get(
            cast(int, player_option.value)
        )
        if (
            tournament_player is None
            or tournament_player.rating_used_by_fide.type != PlayerRatingType.FIDE
        ):
            raise OptionError(_('This player has no FIDE rating.'), player_option)
        k_factor, _is_estimated = tournament_player.fide_rating_coefficient
        if not self._games_to_peak(tournament_player, k_factor):
            raise OptionError(
                _('This player has not played any rated game yet.'), player_option
            )

    @property
    def template_name(self) -> str:
        return '/admin/print/rating_achievement_certificate.html'

    @property
    def template_context(self) -> dict[str, Any]:
        player_id = self._get_option(MandatoryPlayerPrintOption).value
        assert player_id is not None
        tournament_player = self.tournament.tournament_players_by_id[player_id]
        k_factor, k_factor_is_estimated = tournament_player.fide_rating_coefficient
        games = self._games_to_peak(tournament_player, k_factor)
        rated_games = [
            (pairing, rating_change)
            for _round, pairing, rating_change in games
            if rating_change.delta is not None
        ]
        score = sum(pairing.result.point_value for pairing, _change in rated_games)
        expected_score = sum(
            rating_change.expected for _p, rating_change in rated_games
        )
        performance_diff = score - expected_score
        rating_gain = self._rating_gain(k_factor, performance_diff)
        starting_rating = tournament_player.rating_used_by_fide.value
        return {
            'event': self.get_event(),
            'tournament': self.tournament,
            'tournament_player': tournament_player,
            'at_round': games[-1][0],
            'games': games,
            'rated_games_count': len(rated_games),
            'k_factor': k_factor,
            'k_factor_is_estimated': k_factor_is_estimated,
            'score': score,
            'expected_score': expected_score,
            'performance_diff': performance_diff,
            'rating_gain': rating_gain,
            'starting_rating': starting_rating,
            'intermediate_rating': starting_rating + rating_gain,
            'chief_arbiter': self.chief_arbiter,
            'issued_on': date.today(),
        }

    @property
    def chief_arbiter(self) -> Account | None:
        account_id = self._get_option(ChiefArbiterPrintOption).value
        if account_id is not None:
            account = self.tournament.event.accounts_by_id.get(account_id)
            if account is not None:
                return account
        return self.tournament.chief_arbiter


class ArbiterNormReportPrintDocument(PrintDocument):
    """FIDE arbiter norm report (FIDE Handbook B.06.1), FA1 or IA1, filled in
    with the candidate, the tournaments and the signee."""

    @staticmethod
    def static_id() -> str:
        return 'arbiter-norm-report'

    @staticmethod
    def static_name() -> str:
        return _('Arbiter Norm Report')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentsPrintOption,
            ArbiterNormFormPrintOption,
            ArbiterNormCandidatePrintOption,
            ArbiterNormSigneePrintOption,
        ]

    @property
    def form(self) -> ArbiterNormForm:
        return ArbiterNormForm(self._get_option(ArbiterNormFormPrintOption).value)

    @property
    def title(self) -> str:
        return self.form.heading

    @property
    def template_name(self) -> str:
        return '/admin/print/arbiter_norm_report.html'

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments) or not allowed_tournaments:
            return False
        return bool(allowed_tournaments[0].event.sorted_active_user_accounts)

    @override
    def validate_options(self) -> None:
        super().validate_options()
        candidate_option = self._get_option(ArbiterNormCandidatePrintOption)
        if (
            self.get_event().accounts_by_id.get(cast(int, candidate_option.value))
            is None
        ):
            raise OptionError(_('Please choose the candidate.'), candidate_option)

    @property
    def candidate(self) -> Account:
        account_id = self._get_option(ArbiterNormCandidatePrintOption).value
        assert account_id is not None
        return self.get_event().accounts_by_id[account_id]

    @property
    def signee(self) -> Account | None:
        account_id = self._get_option(ArbiterNormSigneePrintOption).value
        if account_id is None:
            return None
        return self.get_event().accounts_by_id.get(account_id)

    def _signee_position(self, signee: Account) -> str:
        """The highest role the signee holds in the tournaments."""
        for role_type, position in (
            (RoleType.CHIEF_ARBITER, 'Chief Arbiter'),
            (RoleType.DEPUTY_ARBITER, 'Deputy Chief Arbiter'),
            (RoleType.ARBITER, 'Arbiter'),
        ):
            role = signee.get_role(role_type)
            if (
                role
                and role.tournament_ids
                and any(
                    tournament.id in role.tournament_ids
                    for tournament in self.tournaments
                )
            ):
                return position
        if signee.get_role(RoleType.ORGANISER):
            return 'Organiser'
        return ''

    @property
    def event_name(self) -> str:
        """The name of the event, followed by the names of the tournaments
        when only some of its tournaments are reported."""
        event = self.get_event()
        if len(self.tournaments) == len(event.tournaments_by_id):
            return event.name
        return f'{event.name} – {self._joined([t.name for t in self.tournaments])}'

    @staticmethod
    def _fide_federations(accounts: list[Account]) -> dict[int, str]:
        """The federations the FIDE database gives the accounts, by account
        id."""
        from database.sqlite.fide.fide_database import FideDatabase

        fide_ids = {account.id: account.fide_id for account in accounts}
        database = FideDatabase()
        if not any(fide_ids.values()) or not database.exists():
            return {}
        federations: dict[int, str] = {}
        with database:
            for account_id, fide_id in fide_ids.items():
                if fide_id and (
                    stored_player := database.get_stored_player_by_fide_id(fide_id)
                ):
                    federations[account_id] = stored_player.federation
        return federations

    @staticmethod
    def _joined(values: list[str]) -> str:
        """The distinct non-empty values, in order, separated by commas."""
        return ', '.join(dict.fromkeys(value for value in values if value))

    @staticmethod
    def _first_round_date(tournament: Tournament) -> date:
        first_round = tournament.round_datetimes.get(1)
        return first_round.date() if first_round else tournament.start_date

    @staticmethod
    def _last_round_date(tournament: Tournament) -> date:
        last_round = tournament.round_datetimes.get(tournament.rounds)
        return last_round.date() if last_round else tournament.stop_date

    @property
    def template_context(self) -> dict[str, Any]:
        tournaments = self.tournaments
        candidate = self.candidate
        signee = self.signee
        federations = self._fide_federations(
            [candidate] if signee is None else [candidate, signee]
        )
        tournament_players = list(
            {
                tournament_player.id: tournament_player
                for tournament in tournaments
                for tournament_player in tournament.tournament_players
            }.values()
        )
        not_titles = {PlayerTitle.CANDIDATE_MASTER, PlayerTitle.WOMAN_CANDIDATE_MASTER}
        with locale_set_to(DEFAULT_LOCALE):
            systems = self._joined(
                [tournament.pairing_system.static_name() for tournament in tournaments]
            )
        return {
            'event': self.get_event(),
            'form': self.form,
            'candidate': candidate,
            'candidate_federation': federations.get(candidate.id, ''),
            'event_name': self.event_name,
            'event_federation': self.get_event().federation,
            'venue': self._joined(
                [tournament.location or '' for tournament in tournaments]
            ),
            'first_round': min(
                self._first_round_date(tournament) for tournament in tournaments
            ).strftime('%Y.%m.%d'),
            'last_round': max(
                self._last_round_date(tournament) for tournament in tournaments
            ).strftime('%Y.%m.%d'),
            'system': systems,
            'rounds': self._joined(
                [str(tournament.rounds) for tournament in tournaments]
            ),
            'players_count': len(tournament_players),
            'fide_rated_players_count': sum(
                1
                for tournament_player in tournament_players
                if tournament_player.rating_used_by_fide.type == PlayerRatingType.FIDE
            ),
            'federations_count': len(
                {
                    str(tournament_player.federation)
                    for tournament_player in tournament_players
                    if str(tournament_player.federation)
                }
            ),
            'titled_players_count': sum(
                1
                for tournament_player in tournament_players
                if tournament_player.held_titles - not_titles
            ),
            'time_control': self._joined(
                [tournament.time_control_trf25 for tournament in tournaments]
            ),
            'signee': signee,
            'signee_position': self._signee_position(signee) if signee else '',
            'signee_federation': federations.get(signee.id, '') if signee else '',
            'signed_on': date.today().strftime('%Y.%m.%d'),
        }


class TournamentNormsSummaryPrintDocument(PrintDocument):
    """Tournament-wide summary of all title norms achieved.

    Lists every player who picked up at least one norm above their current
    title, with the per-norm performance figures. Companion to the per-player
    IT1 form (NormReportPrintDocument).
    """

    @staticmethod
    def static_id() -> str:
        return 'tournament-norms-summary'

    @staticmethod
    def static_name() -> str:
        return _('Tournament Norms Summary')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            Rule143ExemptionPrintOption,
            NormsForecastSortPrintOption,
        ]

    @property
    def title(self) -> str:
        return _('Title Norms Achieved')

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        if not super().is_available(allowed_tournaments):
            return False
        return any(
            tournament.cadence == Cadence.STANDARD
            and tournament.has_norm_eligible_titled_players
            for tournament in allowed_tournaments
        )

    def validate_options(self) -> None:
        super().validate_options()
        tournament = self.tournament
        if tournament.cadence != Cadence.STANDARD:
            raise OptionError(
                _(
                    'This document is only available for standard time control tournaments.'
                ),
                self._get_option(TournamentPrintOption),
            )
        if not tournament.has_norm_eligible_titled_players:
            raise OptionError(
                _('This tournament has no norm-eligible titled players.'),
                self._get_option(TournamentPrintOption),
            )

    @property
    def template_name(self) -> str:
        return '/admin/print/tournament_norms_summary.html'

    @property
    def template_context(self) -> dict[str, Any]:
        tournament = self.tournament
        common = {
            'event': self.get_event(),
            'tournament': tournament,
            'start': tournament.start_date.strftime('%Y.%m.%d'),
            'end': tournament.stop_date.strftime('%Y.%m.%d'),
            'PlayerTitle': PlayerTitle,
            'TitleNorm': TitleNorm,
            'Result': Result,
            # Forwarded to the per-row deep-links so the clicked-through
            # IT1 / details doc keeps the arbiter's event-type selection
            # (1.4.3a/b/c).
            'rule_143_exemption_code': self._get_option(
                Rule143ExemptionPrintOption
            ).value,
        }
        if tournament.finished:
            return common | {'mode': 'achieved'} | self._achieved_context()
        forecast_round = self._find_forecastable_round()
        if forecast_round is not None:
            return (
                common | {'mode': 'forecast'} | self._forecast_context(forecast_round)
            )
        return common | {'mode': 'pending'}

    def _achieved_context(self) -> dict[str, Any]:
        from data.norms import apply_143abc_exemption
        from utils.types import Federation

        exemption_code = self._get_option(Rule143ExemptionPrintOption).value
        event_federation = Federation(self.get_event().federation)
        achievers: list[dict[str, Any]] = []
        for tournament_player in self.tournament.tournament_players_by_id.values():
            all_norms = tournament_player.achieves_any_title_norm(
                rule_143_exemption=exemption_code
            )
            # Apply 1.4.3a/b/c exemption before is_met filtering — the
            # exemption can flip a is_met=False norm to is_met=True for
            # players from the event's federation (or all players for c).
            apply_143abc_exemption(
                all_norms,
                exemption_code,
                tournament_player.federation,
                event_federation,
            )
            achieved = {
                tn: result
                for tn, result in all_norms.items()
                if result.is_met
                and tournament_player.title_on_norm_ladder(tn).sort_index
                < tn.player_title.sort_index
            }
            if achieved:
                achievers.append({'player': tournament_player, 'norms': achieved})

        # Stable ordering: highest norm first (GM > IM > WGM > WIM), then by
        # the player's tie-break-aware name key.
        def _sort_key(entry: dict[str, Any]) -> tuple:
            top_norm = max(
                entry['norms'].keys(), key=lambda tn: tn.player_title.sort_index
            )
            return (-top_norm.player_title.sort_index, entry['player'].name_sort_key)

        achievers.sort(key=_sort_key)
        return {'achievers': achievers}

    def _find_forecastable_round(self) -> int | None:
        """The highest round that is paired AND has at least one unentered
        result across all players. None if no such round exists.

        Forecast meaning: this is the next round about to be played. In an
        11-round event with R10/R11 not yet paired, this is the most recent
        paired round; once R11 is paired, this jumps to R11.
        """
        best: int | None = None
        for p in self.tournament.tournament_players_by_id.values():
            for rnd, pairing in p.pairings_by_round.items():
                if (
                    pairing.opponent is not None
                    and pairing.result == Result.NO_RESULT
                    and (best is None or rnd > best)
                ):
                    best = rnd
        return best

    @staticmethod
    def _played_games_before(player: TournamentPlayer, round_: int) -> int:
        """Count of the player's played games in rounds strictly < round_.
        Used to gate forecast eligibility on the 1.4.1 games threshold."""
        return sum(
            1
            for r, pairing in player.pairings_by_round.items()
            if r < round_ and pairing.played
        )

    def _forecast_context(self, forecast_round: int) -> dict[str, Any]:
        from data.norms import TitleNormForecaster

        exemption_code = self._get_option(Rule143ExemptionPrintOption).value
        sort_mode = self._get_option(NormsForecastSortPrintOption).value
        self.tournament.ensure_tournament_player_ranks_computed()
        candidates: list[dict[str, Any]] = []
        for tournament_player in self.tournament.tournament_players_by_id.values():
            forecaster = TitleNormForecaster(
                tournament_player,
                rule_143_exemption=exemption_code,
            )
            forecastable = forecaster.can_forecast_round(forecast_round)
            decided = forecaster.round_result_decided(forecast_round)
            if not forecastable and not decided:
                continue
            # 1.4.1 eligibility — player must be one played-game short of
            # the minimum so this round can plausibly bring them to it.
            # Use the lowest min_games across norms (DRR sits at 10, Swiss
            # at 9) so we don't filter someone who qualifies for a lower
            # norm but not yet for GM.
            min_needed = min(
                tn.minimum_rounds(tournament_player.tournament)
                for tn in TitleNorm.values()
            )
            if (
                self._played_games_before(tournament_player, forecast_round)
                < min_needed - 1
            ):
                continue
            requirements: dict[TitleNorm, ForecastRequirement | None]
            if forecastable:
                requirements = dict(forecaster.chaseable_norms(forecast_round).items())
                achieved = False
            else:
                # Her game is in even though the round is still open for
                # others — show the norms she actually clinched rather
                # than dropping her from the forecast.
                requirements = dict.fromkeys(forecaster.decided_norms())
                achieved = True
            if not requirements:
                continue
            pairing = tournament_player.pairings_by_round[forecast_round]
            board = pairing.board
            candidates.append(
                {
                    'player': tournament_player,
                    'opponent': pairing.opponent,
                    'requirements': requirements,  # dict[TitleNorm, ForecastRequirement | None]
                    'achieved': achieved,
                    'rank': tournament_player.rank,
                    'board_number': board.number if board is not None else None,
                }
            )

        self._sort_candidates(candidates, sort_mode)
        return {
            'candidates': candidates,
            'forecast_round': forecast_round,
            'sort_mode': sort_mode,
        }

    @staticmethod
    def _sort_candidates(candidates: list[dict[str, Any]], sort_mode: str) -> None:
        """Order forecast rows per the arbiter's sort choice. Unpaired
        (board-less) players sink to the bottom of a table-number sort."""

        def _highest_norm_key(entry: dict[str, Any]) -> tuple:
            highest_norm = max(
                entry['requirements'].keys(),
                key=lambda tn: tn.player_title.sort_index,
            )
            return cast(tuple[Any, ...], -highest_norm.player_title.sort_index)

        if sort_mode == 'name':
            candidates.sort(key=lambda e: e['player'].name_sort_key)
        elif sort_mode == 'table':
            candidates.sort(
                key=lambda e: (
                    e['board_number'] is None,
                    e['board_number'] or 0,
                )
            )
        else:  # 'rank'
            candidates.sort(key=lambda e: e['rank'])


class QRCodePrintDocument(PrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'qrcode'

    @staticmethod
    def static_name() -> str:
        return _('QR Code')

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [QRCodePrintOption, TournamentPrintOption, QRCodeNetworkPrintOption]

    @classmethod
    def is_available(cls, allowed_tournaments: list[Tournament]) -> bool:
        return True

    @override
    def validate_options(self) -> None:
        qrcode_option = self._get_option(QRCodePrintOption)
        qrcode_option.validate()
        valid_option_types = qrcode_option.qrcode_type.get_valid_option_types()
        for option in self.options:
            if type(option) in valid_option_types:
                option.validate()

    @property
    def tab_title(self) -> str:
        qrcode_type = self._get_option(QRCodePrintOption).qrcode_type
        if TournamentPrintOption in qrcode_type.get_valid_option_types():
            return f'{self.name} - {self.tournament.name}'
        return self.name

    @property
    def title(self) -> str:
        qrcode_type = self._get_option(QRCodePrintOption).qrcode_type
        return qrcode_type.title(self)

    @property
    @override
    def page_footer_css(self) -> Markup | None:
        return None

    @property
    def template_name(self) -> str:
        return '/admin/print/qrcode.html'

    @property
    def template_context(self) -> dict[str, Any]:
        qrcode_type = self._get_option(QRCodePrintOption).qrcode_type

        success, result = qrcode_type.url(self)
        qrcode_base64 = qrcode_type.get_qr_code(result) if success else None

        return {
            'qrcode_type': qrcode_type,
            'subtitle': qrcode_type.subtitle(self),
            'info': qrcode_type.info(self),
            'error_message': result if not success else None,
            'qrcode_url': result if success else None,
            'qrcode_base64': qrcode_base64,
        }


class PlaceCardPrintDocument(PrintDocument):
    @staticmethod
    def static_id() -> str:
        return 'place-card'

    @staticmethod
    def static_name() -> str:
        return _('Place Cards and Certificates')

    @property
    def title(self) -> str:
        return ''

    @property
    @override
    def page_footer_css(self) -> Markup | None:
        return None

    @property
    def place_card_type(self) -> PlaceCardType:
        return self._get_option(PlaceCardPrintOption).place_card_type

    @property
    def place_card_template(self) -> PlaceCardTemplate:
        return self._get_option(PlaceCardTemplatePrintOption).place_card_template

    @property
    def player_ids(self) -> list[int]:
        return self._get_option(OptionalPlayersPrintOption).value

    @property
    def at_round(self) -> int:
        return self._get_option(RoundPrintOption).value or self.tournament.current_round

    @property
    def mirror(self) -> bool:
        return self._get_option(PlaceCardMirrorPrintOption).value

    @property
    def board_numbers(self) -> set[int]:
        return self._get_option(PlaceCardBoardNumbersPrintOption).board_numbers

    @property
    def crop_marks(self) -> PlaceCardCropMarks:
        return self._get_option(PlaceCardCropMarksPrintOption).place_card_crop_marks

    @property
    def prize_selection(self) -> PrizeCardSelection | None:
        if not isinstance(self.place_card_type, PrizeCategoryCardType):
            return None
        category_option = self._get_option(PlaceCardPrizeCategoryPrintOption)
        prize_group, prize_category = category_option.prize_group_and_category(
            self.tournament
        )
        winners_only = self._get_option(PlaceCardPrizeWinnersPrintOption).value
        if prize_category is None and not winners_only:
            # A player would get a card for each category they belong to.
            raise OptionError(
                _('All the categories can only be printed for the prize winners.'),
                category_option,
            )
        return PrizeCardSelection(
            prize_group=prize_group,
            prize_category=prize_category,
            winners_only=winners_only,
        )

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            PlaceCardPrintOption,
            PlaceCardTemplatePrintOption,
            TournamentPrintOption,
            PlaceCardPrizeCategoryPrintOption,
            PlaceCardPrizeWinnersPrintOption,
            OptionalPlayersPrintOption,
            RoundPrintOption,
            PlaceCardMirrorPrintOption,
            PlaceCardCropMarksPrintOption,
            PlaceCardBoardNumbersPrintOption,
        ]

    @property
    def template_context(self) -> dict[str, Any]:
        return self.place_card_template.template_context(
            event=self.get_event(),
            tournament=self.tournament,
            round_=self.at_round,
            mirror=self.mirror,
            place_card_crop_marks=self.crop_marks,
            board_numbers=self.board_numbers,
            player_ids=self.player_ids,
            prize_selection=self.prize_selection,
        )

    @property
    def template_name(self) -> str:
        template_id = self._get_option(PlaceCardTemplatePrintOption).value
        # A template option with nothing chosen fails validation.
        assert template_id is not None
        return str(PlaceCardTemplate.load(template_id).template_name)

    def validate_options(self) -> None:
        super().validate_options()
        template_option = self._get_option(PlaceCardTemplatePrintOption)
        # super() validated each option, which rejects one with nothing chosen.
        assert template_option.value is not None
        try:
            PlaceCardTemplate.load(template_option.value)
        except KeyError:
            raise OptionError(
                f'Unknown template [{template_option.value}]', template_option
            ) from None
        _prize_selection = self.prize_selection


class IndividuelTeamRankingPrintDocument(PrintDocument, ABC):
    hide_for_team_events = True

    @staticmethod
    def static_id() -> str:
        return 'individual-team-ranking'

    @staticmethod
    def static_name() -> str:
        return _('Individual team ranking')

    @property
    def template_name(self) -> str:
        return '/admin/print/individual_team_ranking.html'

    @staticmethod
    def available_options() -> list[type[PrintOption]]:
        return [
            TournamentPrintOption,
            RoundPrintOption,
            IndividualTeamTypePrintOption,
            IndividualTeamSizePrintOption,
            IndividualTeamMinGenderCountPrintOption,
            IndividualTeamMaxPerEntityPrintOption,
            IndividualTeamDisplayIncompletePrintOption,
        ]

    @property
    def team_type(self) -> IndividualTeamType:
        return self._get_option(IndividualTeamTypePrintOption).team_type

    @property
    def ranking_round(self) -> int:
        return (
            self._get_option(RoundPrintOption).value
            or self.tournament.max_ranking_round
        )

    @cached_property
    def display_incomplete_teams(self) -> bool:
        """Returns True if incomplete teams must be displayed."""
        return self._get_option(IndividualTeamDisplayIncompletePrintOption).value

    @property
    def team_size(self) -> int:
        """Returns the minimum number of players to form a team."""
        return self._get_option(IndividualTeamSizePrintOption).value

    @property
    def title(self) -> str:
        return self.team_type.document_title(self.ranking_round)

    @property
    def max_teams_per_entity(self) -> int | None:
        return self._get_option(IndividualTeamMaxPerEntityPrintOption).value

    @property
    def min_gender_count(self) -> int:
        return self._get_option(IndividualTeamMinGenderCountPrintOption).value or 0

    @property
    def youngest_team_last_tie_break(self) -> bool:
        """Returns True to use the age as the last tie-break (youngest wins)."""
        return False

    @property
    def team_type_table_header(self) -> str:
        return self.team_type.overall_table_header

    def _extract_team_from_pool(
        self,
        pool_in_order: list[TournamentPlayer],
    ) -> list[TournamentPlayer]:
        """
        Build one team (up to *team_size* contributors) from a club's pool.
        Returns (selected_players, meta)."""
        selected: list[TournamentPlayer] = []
        if self.min_gender_count:
            women = [p for p in pool_in_order if p.gender == PlayerGender.WOMAN]
            chosen_women = women[: self.min_gender_count]
            selected.extend(chosen_women)
            men = [p for p in pool_in_order if p.gender == PlayerGender.MAN]
            chosen_men = [p for p in men if p not in selected][: self.min_gender_count]
            selected.extend(chosen_men)
        # Fill ANY slots (do NOT compensate missing girl/boy with extra ANY)
        already = {p.id for p in selected}
        remainder = [p for p in pool_in_order if p.id not in already]
        if self.team_size > 2 * self.min_gender_count:
            any_fillers = remainder[: self.team_size - 2 * self.min_gender_count]
            selected.extend(any_fillers)
        selected.sort(key=lambda p: p.rank)
        return selected

    def _get_team_sort_key(self, t: IndividualTeam) -> tuple:
        """Returns the key used to sort the teams."""
        base: list[float] = [
            0 if t.is_complete else 1,
            -t.total_points,
        ] + [-x for x in getattr(t, 'tie_break_sums', [])]
        if self.youngest_team_last_tie_break:
            base.append(-(t.avg_age_years or 0.0))
        return tuple(base)

    def _sort_teams(self, teams: list[IndividualTeam]) -> list[IndividualTeam]:
        """Remove useless team labels and sort the teams."""
        teams_by_entity: dict[str, list[IndividualTeam]] = defaultdict(list)
        for team in teams:
            teams_by_entity[team.entity].append(team)

        # Remove labels when there's only one team for that entity
        for team_list in teams_by_entity.values():
            if len(team_list) == 1:
                team_list[0].label = ''

        teams.sort(key=self._get_team_sort_key)
        return teams

    @property
    def ordered_teams(self) -> list[IndividualTeam]:
        """
        Produce ranked teams (A, B, ...).
        Uses tournament-wide ordering and points/tiebreaks already computed by compute_player_ranks().
        """

        assert self.event is not None
        ordered_players: list[TournamentPlayer] = [
            tournament_player
            for tournament_player in self.tournament.compute_tournament_player_ranks(
                after_round=self.ranking_round
            ).values()
            if (not self.tournament.started or tournament_player.has_played_games)
            and not tournament_player.is_excluded_from_standings
        ]

        # Group by entity
        players_by_entity: dict[Any, list[TournamentPlayer]] = {}
        for player in ordered_players:
            if entity := self.team_type.get_player_entity(player):
                players_by_entity.setdefault(entity, []).append(player)

        teams: list[IndividualTeam] = []
        for entity, pool in players_by_entity.items():
            remaining = list(pool)
            team_idx = 0
            while remaining and (
                self.max_teams_per_entity is None
                or team_idx < self.max_teams_per_entity
            ):
                team_idx += 1
                label = chr(ord('A') + (team_idx - 1))  # "A", "B", ...
                selected_players = self._extract_team_from_pool(remaining)
                if not selected_players:
                    break
                team = IndividualTeam(
                    tournament=self.tournament,
                    team_size=self.team_size,
                    min_gender_count=self.min_gender_count,
                    entity=entity,
                    label=label,
                    players=selected_players,
                    type=self.team_type,
                )
                if self.display_incomplete_teams or team.is_complete:
                    teams.append(team)
                # Consume used players for the next team (B, C, …)
                used_ids = {p.id for p in selected_players}
                remaining = [p for p in remaining if p.id not in used_ids]
                if label == 'Z':
                    break
        self._sort_teams(teams)
        return teams

    @override
    def validate_options(self) -> None:
        super().validate_options()
        ranking_round = self._get_option(RoundPrintOption)
        if ranking_round.value is None:
            if self.tournament.max_ranking_round < 1:
                raise OptionError(
                    _('The tournament has not yet started.'),
                    ranking_round,
                )
            return
        if ranking_round.value > self.tournament.rounds:
            raise OptionError(
                _(
                    'This round is not valid (the tournament has {rounds} rounds).'
                ).format(rounds=self.tournament.rounds),
                ranking_round,
            )
        if ranking_round.value > self.tournament.max_ranking_round:
            raise OptionError(
                _('This round is not finished (last finished: #{round}).').format(
                    round=self.tournament.max_ranking_round
                ),
                ranking_round,
            )

    @property
    def player_columns(self) -> list[TournamentPlayerTableColumn]:
        tournament = self.tournament
        column_types: list[Callable[[ColumnUsage], TournamentPlayerTableColumn]] = [
            columns.RankColumn,
            columns.NameColumn,
            columns.CategoryColumn,
            columns.GenderColumn,
        ]
        column_types.extend(
            partial(
                columns.TeamRankingTieBreakColumn,
                tournament=tournament,
                index=index,
            )
            for index in range(len(tournament.team_ranking_tie_breaks))
        )
        return PlayerColumnHandler(self.get_event(), ColumnUsage.PRINT).get_columns(
            column_types
        )

    @property
    def template_context(self) -> dict[str, Any]:
        return {
            'tournament': self.tournament,
            'subtitle': self.tournament.name,
            'ordered_teams': self.ordered_teams,
            'player_columns': self.player_columns,
            'ordinal_integer': ordinal_integer,
            'localized_number': Utils.localized_number,
            'points_str': Utils.points_str,
        }
