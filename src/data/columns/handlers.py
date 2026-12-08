from functools import partial
from typing import TYPE_CHECKING
from collections.abc import Callable, Collection

from data.columns import player_table as pt, board_table as bt
from data.columns.board_table import BoardColumn
from data.columns.column import ColumnUsage
from data.columns.player_table import TournamentPlayerTableColumn
from data.columns.player_datasheet import DatasheetColumn
from data.pairings.round_robin_grid import GridCells
import data.columns.player_datasheet as pds
from data.columns.players_tab import (
    PlayersTabColumn,
    NamePlayersTabColumn,
    CheckInPlayersTabColumn,
    RatingPlayersTabColumn,
    FederationPlayersTabColumn,
    ClubPlayersTabColumn,
    DateOfBirthPlayersTabColumn,
    CategoryPlayersTabColumn,
    MailPlayersTabColumn,
    PhonePlayersTabColumn,
    GenderPlayersTabColumn,
    FixedPlayersTabColumn,
    FideIdPlayersTabColumn,
    NationalIdPlayersTabColumn,
    PaymentPlayersTabColumn,
    TournamentPlayersTabColumn,
    TeamPlayersTabColumn,
    CommentPlayersTabColumn,
    RecordPlayersTabColumn,
)
from data.event import Event
from data.tournament import Tournament
from plugins.manager import plugin_manager
from utils.enum import Cadence, PlayerRatingType

if TYPE_CHECKING:
    from data.input_output import DataSource


RANKING_BASE_COLUMNS: tuple[type[TournamentPlayerTableColumn], ...] = (
    pt.ExAequoRankColumn,
    pt.TitleColumn,
    pt.NameColumn,
    pt.RatingColumn,
    pt.CategoryColumn,
    pt.GenderColumn,
    pt.FederationColumn,
    pt.ClubColumn,
)


# Who the players of a round-robin grid are, before their games.
ROUND_ROBIN_GRID_PLAYER_COLUMNS: tuple[type[TournamentPlayerTableColumn], ...] = (
    pt.TitleColumn,
    pt.NameColumn,
    pt.RatingColumn,
    pt.FederationColumn,
)


class PlayerColumnHandler:
    def __init__(self, event: Event, usage: ColumnUsage):
        self.event = event
        self.usage = usage

    def get_columns(
        self,
        column_types: list[Callable[[ColumnUsage], TournamentPlayerTableColumn]],
    ) -> list[TournamentPlayerTableColumn]:
        columns = [column_type(self.usage) for column_type in column_types]
        plugin_manager.hook_for_event(
            self.event, 'alter_print_and_screen_player_columns'
        )(event=self.event, usage=self.usage, player_columns=columns)
        return columns

    def get_player_list_columns(
        self, multiple_tournaments: bool
    ) -> list[TournamentPlayerTableColumn]:
        column_types: list[Callable[[ColumnUsage], TournamentPlayerTableColumn]] = [
            pt.NumberColumn,
            pt.PairingNumberColumn,
            pt.TitleColumn,
            pt.NameColumn,
            pt.RatingColumn,
            pt.CategoryColumn,
            pt.GenderColumn,
            pt.FederationColumn,
            pt.FideIdColumn,
            pt.NationalIdColumn,
            pt.ClubColumn,
        ]
        if multiple_tournaments:
            column_types.append(pt.TournamentColumn)
        return self.get_columns(column_types)

    def get_player_checkin_list_columns(
        self, multiple_tournaments: bool
    ) -> list[TournamentPlayerTableColumn]:
        column_types: list[Callable[[ColumnUsage], TournamentPlayerTableColumn]] = [
            pt.CheckinColumn,
            pt.PairingNumberColumn,
            pt.TitleColumn,
            pt.NameColumn,
            pt.RatingColumn,
            pt.CategoryColumn,
            pt.GenderColumn,
            pt.FederationColumn,
            pt.FideIdColumn,
            pt.NationalIdColumn,
            pt.ClubColumn,
        ]
        if multiple_tournaments:
            column_types.append(pt.TournamentColumn)
        column_types += [
            pt.PaidColumn,
            pt.OwedColumn,
            pt.CommentsColumn,
        ]
        return self.get_columns(column_types)

    @staticmethod
    def _without_hidden(
        columns: list[TournamentPlayerTableColumn], hidden: Collection[str]
    ) -> list[TournamentPlayerTableColumn]:
        return [column for column in columns if column.toggle_id not in hidden]

    def get_ranking_column_toggles(self) -> dict[str, str]:
        """The labels of the columns that can be hidden on the ranking
        screens, by toggle id."""
        toggles = {
            column.toggle_id: column.toggle_label
            for column in self.get_columns(list(RANKING_BASE_COLUMNS))
            if column.toggle_id is not None
        }
        return toggles | pt.tie_break_toggle_labels()

    def get_player_ranking_columns(
        self, tournament: Tournament, hidden: Collection[str] = ()
    ) -> list[TournamentPlayerTableColumn]:
        base: list[Callable[[ColumnUsage], TournamentPlayerTableColumn]] = list(
            RANKING_BASE_COLUMNS
        )
        if tournament.pairing_system.eliminates_participants:
            # A knock-out ranks by the round reached: a plain-language result,
            # not a score or standings tie-breaks.
            columns = self.get_columns(
                [*base, partial(pt.KnockoutResultColumn, tournament=tournament)]
            )
        else:
            columns = self.get_columns(
                base
                + [
                    partial(pt.TieBreakColumn, tournament=tournament, index=index)
                    for index in range(len(tournament.tie_breaks))
                ]
            )
        return self._without_hidden(columns, hidden)

    def get_round_robin_grid_column_toggles(self) -> dict[str, str]:
        """The labels of the columns that can be hidden on the round-robin grid
        screens, by toggle id."""
        toggles = {
            column.toggle_id: column.toggle_label
            for column in self.get_columns(
                [
                    *ROUND_ROBIN_GRID_PLAYER_COLUMNS,
                    pt.GridTableNumberColumn,
                    pt.GridRankColumn,
                ]
            )
            if column.toggle_id is not None
        }
        toggles |= pt.tie_break_toggle_labels()
        # The rank comes last: it is disabled when the grid is ordered by rank.
        if pt.GRID_RANK_TOGGLE in toggles:
            toggles[pt.GRID_RANK_TOGGLE] = toggles.pop(pt.GRID_RANK_TOGGLE)
        return toggles

    def get_player_round_robin_grid_columns(
        self,
        tournament: Tournament,
        order: list[int],
        cells: GridCells,
        hidden: Collection[str] = (),
        accepts_input: bool = False,
    ) -> list[TournamentPlayerTableColumn]:
        """The columns of the round-robin grid of *tournament*, its players in
        *order*: who they are, the table they play at (hideable) and a
        result-entry button when asked, their games against each of them, then
        their score and rank (hideable)."""
        number_by_player_id = {
            player_id: number for number, player_id in enumerate(order, 1)
        }
        Column = Callable[[ColumnUsage], TournamentPlayerTableColumn]
        before_grid: list[Column] = [
            partial(pt.GridTableNumberColumn, current_round=tournament.current_round)
        ]
        if accepts_input:
            before_grid.append(pt.GridInputColumn)
        column_types: list[Column] = [
            partial(pt.GridNumberColumn, number_by_player_id=number_by_player_id),
            *ROUND_ROBIN_GRID_PLAYER_COLUMNS,
            *before_grid,
            *(
                partial(
                    pt.GridOpponentColumn,
                    opponent_id=player_id,
                    number=number,
                    cells=cells,
                    current_round=tournament.current_round,
                )
                for player_id, number in number_by_player_id.items()
            ),
            *(
                partial(pt.TieBreakColumn, tournament=tournament, index=index)
                for index in range(len(tournament.tie_breaks))
            ),
            pt.GridRankColumn,
        ]
        return self._without_hidden(self.get_columns(column_types), hidden)

    def get_player_crosstable_columns(
        self, tournament: Tournament, ranking_round: int, hidden: Collection[str] = ()
    ) -> list[TournamentPlayerTableColumn]:
        Column = Callable[[ColumnUsage], TournamentPlayerTableColumn]
        rounds: list[Column] = [
            partial(pt.RoundColumn, round_=round_)
            for round_ in range(1, ranking_round + 1)
        ]
        # A knock-out ranks by the round reached: a plain-language result,
        # not a score or standings tie-breaks.
        score_columns: list[Column]
        if tournament.pairing_system.eliminates_participants:
            score_columns = [partial(pt.KnockoutResultColumn, tournament=tournament)]
        else:
            score_columns = [
                partial(pt.TieBreakColumn, tournament=tournament, index=index)
                for index in range(len(tournament.tie_breaks))
            ]
        column_types: list[Column] = [
            pt.RankColumn,
            pt.TitleColumn,
            pt.NameColumn,
            pt.RatingColumn,
            pt.CategoryColumn,
            pt.GenderColumn,
            pt.FederationColumn,
        ]
        return self._without_hidden(
            self.get_columns(column_types + rounds + score_columns), hidden
        )

    def get_alpha_board_player_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.get_columns(
            [
                pt.TitleColumn,
                pt.PlayerColumn,
                pt.RatingColumn,
                pt.AlphaPointsColumn,
            ]
        )

    def get_alpha_board_opponent_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.get_columns(
            [
                pt.TitleColumn,
                pt.OpponentColumn,
                pt.RatingColumn,
                pt.AlphaPointsColumn,
            ]
        )

    def get_prize_assignment_columns(self) -> list[TournamentPlayerTableColumn]:
        return self.get_columns(
            [
                pt.RankOverallColumn,
                pt.TitleColumn,
                pt.NameColumn,
                pt.RatingColumn,
                pt.CategoryColumn,
                pt.GenderColumn,
                pt.FederationColumn,
                pt.ClubColumn,
                pt.PrizeMetricColumn,
            ]
        )


class BoardColumnHandler:
    def __init__(self, usage: ColumnUsage):
        self.usage = usage

    def get_columns(
        self,
        column_types: list[Callable[[ColumnUsage], BoardColumn]],
        tournament: Tournament,
    ) -> list[BoardColumn]:
        columns = [column_type(self.usage) for column_type in column_types]
        plugin_manager.hook_for_event(
            tournament.event, 'alter_print_and_screen_board_columns'
        )(usage=self.usage, board_columns=columns, tournament=tournament)
        return columns

    def get_pairings_columns(
        self,
        tournament: Tournament,
        round_: int,
        result_column_type: type[BoardColumn],
        show_illegal_moves: bool = False,
        show_federation: bool = False,
    ) -> list[BoardColumn]:
        show_real_points = tournament.print_real_points(round_)
        column_types: list[Callable[[ColumnUsage], BoardColumn]] = [
            bt.NumberColumn,
            bt.WhitePointsColumn,
        ]
        if show_real_points:
            column_types.append(bt.WhiteRealPointsColumn)
        if show_illegal_moves:
            column_types.append(bt.WhiteIllegalMovesColumn)
        column_types += [
            bt.WhiteTitleColumn,
            bt.WhiteNameColumn,
            bt.WhiteRatingColumn,
        ]
        if show_federation:
            column_types.append(bt.WhiteFederationColumn)
        column_types.append(result_column_type)
        if show_illegal_moves:
            column_types.append(bt.BlackIllegalMovesColumn)
        column_types += [
            bt.BlackTitleColumn,
            bt.BlackNameColumn,
            bt.BlackRatingColumn,
        ]
        if show_federation:
            column_types.append(bt.BlackFederationColumn)
        if show_real_points:
            column_types.append(bt.BlackRealPointsColumn)
        column_types.append(bt.BlackPointsColumn)
        return self.get_columns(column_types, tournament)

    def get_print_pairings_columns(
        self,
        tournament: Tournament,
        round_: int,
        result_column_type: type[BoardColumn],
        show_federation: bool = False,
    ) -> list[BoardColumn]:
        """The columns of the printed pairings and results, mirrored around
        the result: each player's name and rating beside it, and their
        points at the edge."""
        show_real_points = tournament.print_real_points(round_)
        column_types: list[Callable[[ColumnUsage], BoardColumn]] = [
            bt.NumberColumn,
            bt.WhitePointsColumn,
        ]
        if show_real_points:
            column_types.append(bt.WhiteRealPointsColumn)
        column_types += [
            bt.WhiteTitleColumn,
            bt.WhiteNameColumn,
            bt.WhiteRatingColumn,
        ]
        if show_federation:
            column_types.append(bt.WhiteFederationColumn)
        column_types += [
            result_column_type,
            bt.BlackTitleColumn,
            bt.BlackNameColumn,
            bt.BlackRatingColumn,
        ]
        if show_federation:
            column_types.append(bt.BlackFederationColumn)
        if show_real_points:
            column_types.append(bt.BlackRealPointsColumn)
        column_types.append(bt.BlackPointsColumn)
        return self.get_columns(column_types, tournament)


class PlayersTabColumnHandler:
    def __init__(self, event: Event):
        self._columns_by_id = self._get_columns_by_id(event)

    @staticmethod
    def _get_columns_by_id(event: Event) -> dict[str, PlayersTabColumn]:
        columns: list[PlayersTabColumn] = [
            NamePlayersTabColumn(),
            CheckInPlayersTabColumn(),
            RatingPlayersTabColumn(),
            FederationPlayersTabColumn(),
            ClubPlayersTabColumn(),
            DateOfBirthPlayersTabColumn(),
            CategoryPlayersTabColumn(),
            MailPlayersTabColumn(),
            PhonePlayersTabColumn(),
            GenderPlayersTabColumn(),
            FixedPlayersTabColumn(),
            FideIdPlayersTabColumn(),
            NationalIdPlayersTabColumn(),
            PaymentPlayersTabColumn(),
            TournamentPlayersTabColumn(),
            TeamPlayersTabColumn(),
            CommentPlayersTabColumn(),
            RecordPlayersTabColumn(),
        ]
        plugin_manager.hook_for_event(event, 'alter_players_tab_columns')(
            event=event, columns=columns
        )
        return {column.id: column for column in columns}

    def set_column_states(
        self,
        disabled_column_ids: list[str],
        hidden_column_ids: list[str] | None = None,
        empty_column_ids: list[str] | None = None,
    ) -> None:
        for column in self.columns:
            column.is_enabled = column.id not in disabled_column_ids
            column.is_visible = (
                column.id not in hidden_column_ids
                if hidden_column_ids is not None
                else column.is_default_visible
                and column.id not in (empty_column_ids or [])
            )

    @property
    def columns(self) -> Collection[PlayersTabColumn]:
        return self._columns_by_id.values()

    @property
    def visible_columns(self) -> list[PlayersTabColumn]:
        return [
            column for column in self.columns if column.is_visible and column.is_enabled
        ]

    @property
    def enabled_columns(self) -> list[PlayersTabColumn]:
        return [column for column in self.columns if column.is_enabled]

    @property
    def searchable_columns(self) -> list[PlayersTabColumn]:
        return [
            column
            for column in self.columns
            if column.is_searchable and column.is_visible
        ]

    def get_column(self, column_id: str) -> PlayersTabColumn | None:
        return self._columns_by_id.get(column_id, None)


class PlayerDatasheetColumnHandler:
    def __init__(self, event: Event, data_source: DataSource | None = None):
        self._event = event
        columns = self._base_columns
        plugin_manager.hook_for_event(event, 'insert_player_datasheet_columns')(
            datasheet_columns=columns
        )
        if data_source:
            identifier_column = data_source.import_identifier_column
            source_column_ids = [
                column.id for column in data_source.imported_datasheet_columns
            ]
            pop_index = 0
            for index, column in enumerate(columns):
                if column.id in source_column_ids:
                    column.is_informative = True
                    column.is_required = False
                if column.id == identifier_column.id:
                    pop_index = index
            if pop_index:
                columns.pop(pop_index)
            identifier_column.is_required = True
            columns.insert(0, identifier_column)
        self.columns = columns

    @property
    def _base_columns(self) -> list[DatasheetColumn]:
        columns: list[DatasheetColumn] = [
            pds.TitleColumn(),
            pds.WomenTitleColumn(),
            pds.LastNameColumn(),
            pds.FirstNameColumn(),
            pds.DateOfBirthColumn(),
            pds.YearOfBirthColumn(),
            pds.MailColumn(),
            pds.PhoneColumn(),
            pds.GenderColumn(),
            pds.FideIDColumn(),
            pds.NationalIdColumn(),
            # Team events list a team column (export + import) instead of
            # the export-only tournament column.
            pds.TeamColumn() if self._event.is_team_event else pds.TournamentColumn(),
            pds.FederationColumn(),
            pds.ClubColumn(),
            pds.OwedColumn(),
            pds.PaidColumn(),
            pds.CheckInColumn(),
            pds.CommentColumn(),
        ]
        columns += self.get_rating_columns()
        return columns

    @staticmethod
    def get_rating_columns(
        rating_types: list[PlayerRatingType] | None = None,
    ) -> list[DatasheetColumn]:
        if rating_types is None:
            rating_types = list(PlayerRatingType)
        columns: list[DatasheetColumn] = [pds.RatingColumn(), pds.RatingTypeColumn()]
        columns.extend(
            pds.TypedRatingColumn(tournament_type, rating_type)
            for tournament_type in Cadence
            for rating_type in rating_types
        )
        return columns

    @property
    def import_columns(self) -> Collection[DatasheetColumn]:
        return [column for column in self.columns if not column.export_only]

    @property
    def export_columns(self) -> Collection[DatasheetColumn]:
        return [column for column in self.columns if not column.import_only]
