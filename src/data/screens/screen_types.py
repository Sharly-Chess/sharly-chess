from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, override, cast

from common.i18n import _, ngettext
from common.logger import get_logger
from data.wizard import (
    WizardOption,
    WizardQuestion,
    WizardRadioQuestion,
    WizardIntQuestion,
    WizardTournamentQuestion,
    WizardTournamentsQuestion,
)
from common.sharly_chess_config import SharlyChessConfig
from data.screens.live_layout import live_key, live_value
from data.screens.pdf import parse_pages
from data.screens.slider import (
    SliderBackground,
    SliderLibrary,
    SliderSettings,
    SliderTransition,
)
from plugins.manager import plugin_manager
from utils.entity import IdentifiableEntity
from utils.enum import (
    BoardSelectionMode,
    EventType,
    PlayersScreenBoardFormat,
    PlayersScreenOpponentFormat,
    PlayersScreenPlayerFormat,
    ScoreType,
)

logger = get_logger()

if TYPE_CHECKING:
    from data.access_levels.client import Client
    from data.board import Board
    from data.championship.shown_standings import (
        ChampionshipStandings,
        ShownChampionship,
    )
    from data.columns.board_table import BoardColumn
    from data.columns.player_table import TournamentPlayerTableColumn
    from data.event import Event
    from data.screens.family import Family
    from data.player import TournamentPlayer
    from data.screens.screen import Screen
    from data.screens.screen_set import ScreenSet
    from data.tournament import Tournament
    from database.sqlite.event.event_store import StoredFamily, StoredScreen
    from plugins.utils import PluginData


def tournaments_screen_name(
    event: Event,
    tournament_ids: list[int],
    showable_tournament_ids: list[int],
    fallback: str,
) -> str:
    """The automatic name of a screen showing *tournament_ids*: their names
    for one or two, "All tournaments" when they are all the tournaments the
    screen could show (*showable_tournament_ids*), else the first one and
    how many others. *fallback* when there is none."""
    names = [
        event.tournaments_by_id[tournament_id].name
        for tournament_id in tournament_ids
        if event.tournaments_by_id[tournament_id].name
    ]
    if not names:
        return fallback
    if len(names) <= 2:
        return ' / '.join(names)
    if set(tournament_ids) >= set(showable_tournament_ids):
        return _('All tournaments')
    others = len(names) - 1
    return ngettext(
        '{name} and {count} other tournament',
        '{name} and {count} other tournaments',
        others,
    ).format(name=names[0], count=others)


# How the screens created by the assistant are laid out: 'single' for one
# screen showing the tournaments, 'paged' for one tournament over several
# pages, 'split' for a screen per tournament.
AssistantLayoutKind = Literal['single', 'paged', 'split']
# How people move between the pages of a paged screen, or between the
# screens of a split layout: they turn by themselves ('rotate', through a
# rotator for a split layout), or people pick them in a menu ('menu').
AssistantNav = Literal['rotate', 'menu']


@dataclass
class AssistantLayout:
    """The screens the answers to the setup assistant describe (see
    ``ScreenType.assistant_layout()``)."""

    kind: AssistantLayoutKind
    # The tournaments shown (a single one for a paged layout)
    tournament_ids: list[int]
    # None for a single layout
    nav: AssistantNav | None
    # The type of the screens created (a standings goal can create
    # round-robin grids)
    screen_type: ScreenType
    # The fields of the stored screens and families set by the answers
    fields: dict[str, Any] = field(default_factory=dict)
    # A short noun for what is put up, when it is not the goal's
    item_name: str | None = None
    # The name of the menu or rotator gathering the screens, when it is not
    # the item name
    group_name: str | None = None


def _build_board_columns(
    tournament: Tournament, show_illegal_moves: bool
) -> list[BoardColumn] | None:
    """Pairings-by-board columns for *tournament*, or ``None`` before the
    first round is paired."""
    from data.columns.board_table import ScreenResultColumn
    from data.columns.handlers import BoardColumnHandler
    from data.columns.column import ColumnUsage

    tournament.set_for_round()
    if tournament.current_round == 0:
        return None
    return BoardColumnHandler(ColumnUsage.SCREEN).get_pairings_columns(
        tournament,
        tournament.current_round,
        ScreenResultColumn,
        show_illegal_moves=show_illegal_moves,
    )


def _board_range_bounds(screen_set: ScreenSet) -> tuple[str, str]:
    """First/last display values for a boards/input set that has a paired
    round: match table numbers in team mode, board numbers otherwise."""
    dash = '-'
    if screen_set.shows_team_matches:
        first = screen_set.first_team_match
        last = screen_set.last_team_match
        return (
            str(first.display_number)
            if first is not None and first.display_number is not None
            else dash,
            str(last.display_number)
            if last is not None and last.display_number is not None
            else dash,
        )
    first_board = screen_set.first_board
    last_board = screen_set.last_board
    return (
        str(first_board.standard_number) if first_board else dash,
        str(last_board.standard_number) if last_board else dash,
    )


def _board_numbers_str(screen_set: ScreenSet) -> str:
    """Human-readable range label for a boards/input set."""
    if screen_set.fixed_board_numbers:
        return _('boards {board_numbers}').format(
            board_numbers=', '.join(map(str, screen_set.fixed_board_numbers))
        )
    first, last = screen_set.first, screen_set.last
    if screen_set.shows_team_matches:
        match (first, last):
            case (0, 0):
                return _('all the matches')
            case (first, 0):
                return _('matches from #{first} to end').format(first=first)
            case (0, last):
                return _('matches from start to #{last}').format(last=last)
            case _:
                return _('matches from #{first} to #{last}').format(
                    first=first, last=last
                )
    if screen_set.board_selection_mode == BoardSelectionMode.PAIRING:
        # ``first``/``last`` are pairing positions, shown as-is.
        match (first, last):
            case (0, 0):
                return _('all the pairings')
            case (first, 0):
                return _('pairings from #{first} to end').format(first=first)
            case (0, last):
                return _('pairings from start to #{last}').format(last=last)
            case _:
                return _('pairings from #{first} to #{last}').format(
                    first=first, last=last
                )
    offset = screen_set.tournament.first_board_number - 1
    match (first, last):
        case (0, 0):
            return _('all the boards')
        case (first, 0):
            return _('boards from #{first} to end').format(first=first + offset)
        case (0, last):
            return _('boards from start to #{last}').format(last=last + offset)
        case _:
            return _('boards from #{first} to #{last}').format(
                first=first + offset, last=last + offset
            )


def _players_numbers_str(screen_set: ScreenSet) -> str:
    """Human-readable range label for a players/check-in set (players in an
    individual event, teams in a team event)."""
    first, last = screen_set.first, screen_set.last
    if screen_set.tournament.is_team_tournament:
        match (first, last):
            case (0, 0):
                return _('all the teams')
            case (first, 0):
                return _('teams from #{first} to end').format(first=first)
            case (0, last):
                return _('teams from start to #{last}').format(last=last)
            case _:
                return _('teams from #{first} to #{last}').format(
                    first=first, last=last
                )
    match (first, last):
        case (0, 0):
            return _('all the players')
        case (first, 0):
            return _('players from #{first} to end').format(first=first)
        case (0, last):
            return _('players from start to #{last}').format(last=last)
        case _:
            return _('players from #{first} to #{last}').format(first=first, last=last)


class FamilyItemRange(NamedTuple):
    """How a family of a given type splits into screens: the first/last item
    numbers it spans, the item count, and two flags driving the per-screen
    sizing (a boards family counts boards, so two players each, even while it
    is split by players before the first pairings; team-match ``number``
    counts matches per column)."""

    first: int
    last: int
    item_count: int
    players_instead_of_boards: bool
    number_per_column: bool


def _family_range_from_total(family: Family, total: int) -> tuple[int, int, int]:
    """First/last/count for a family that honours its ``first``/``last`` window
    over *total* items."""
    if not total:
        return 0, 0, 0
    first = max(1, min(family.first, total)) if family.first else 1
    last = max(first, min(family.last, total)) if family.last else total
    return first, last, last - first + 1


def _board_family_item_range(family: Family) -> FamilyItemRange:
    """Family item range for a boards/input family: matches or boards once a
    round is paired, otherwise the registered players."""
    tournament = family.tournament
    if tournament.current_round:
        if family.shows_team_matches:
            total = len(
                [
                    team_board
                    for team_board in tournament.get_round_team_boards(
                        tournament.current_round
                    )
                    if team_board.display_number is not None
                ]
            )
            first, last, count = _family_range_from_total(family, total)
            return FamilyItemRange(first, last, count, False, True)
        total = len(tournament.boards or [])
        first, last, count = _family_range_from_total(family, total)
        return FamilyItemRange(first, last, count, False, False)
    count = len(tournament.sorted_tournament_players)
    return FamilyItemRange(1 if count else 0, count, count, True, False)


def _board_family_screen_label(screen_set: ScreenSet) -> str:
    """Per-screen range label shown on a boards/input family card."""
    tournament = screen_set.tournament
    if tournament.current_round and screen_set.shows_team_matches:
        first_match = screen_set.first_team_match
        last_match = screen_set.last_team_match
        if first_match is not None and last_match is not None:
            return _('Matches from #%(first)d to #%(last)d') % {
                'first': first_match.display_number,
                'last': last_match.display_number,
            }
        return _('Teams (none now)')
    if tournament.current_round:
        first_board = screen_set.first_board
        last_board = screen_set.last_board
        assert first_board is not None and last_board is not None
        if screen_set.board_selection_mode == BoardSelectionMode.PAIRING:
            return _('Pairings from #%(first)d to #%(last)d') % {
                'first': first_board.position,
                'last': last_board.position,
            }
        return _('Boards from #%(first)d to #%(last)d') % {
            'first': first_board.standard_number,
            'last': last_board.standard_number,
        }
    return _players_family_screen_label(screen_set)


def _players_family_screen_label(screen_set: ScreenSet) -> str:
    """Per-screen range label shown on a players/check-in family card (also
    the round-0 fallback for boards/input)."""
    if screen_set.tournament.is_team_tournament:
        first_team = screen_set.first_team_by_name
        last_team = screen_set.last_team_by_name
        if first_team is not None and last_team is not None:
            return _('Teams from %(first)s to %(last)s') % {
                'first': first_team.name[:12],
                'last': last_team.name[:12],
            }
        return _('Teams (none now)')
    first_player = screen_set.first_tournament_player_by_name
    last_player = screen_set.last_tournament_player_by_name
    if first_player is not None and last_player is not None:
        return _('Players from %(first)s to %(last)s') % {
            'first': first_player.last_name[:8],
            'last': last_player.last_name[:8],
        }
    return _('Players (none now)')


def _competitor_number_strings(is_team: bool) -> dict[str, str]:
    """Family selection-label strings for a family of teams (*is_team*) or of
    players."""
    if is_team:
        return {
            'all': _('all the teams'),
            'from': _('teams from #{first} to end'),
            'to': _('teams from start to #{last}'),
            'range': _('teams from #{first} to #{last}'),
            'number': _('pages of {number} teams'),
            'number_from': _('pages of {number} teams from #{first} to end'),
            'number_to': _('pages of {number} teams from start to #{last}'),
            'number_range': _('pages of {number} teams from #{first} to #{last}'),
            'parts': _('teams on {parts} pages'),
            'parts_from': _('teams from #{first} to end, on {parts} pages'),
            'parts_to': _('teams from start to #{last}, on {parts} pages'),
            'parts_range': _('teams from #{first} to #{last}, on {parts} pages'),
        }
    return {
        'all': _('all the players'),
        'from': _('players from #{first} to end'),
        'to': _('players from start to #{last}'),
        'range': _('players from #{first} to #{last}'),
        'number': _('pages of {number} players'),
        'number_from': _('pages of {number} players from #{first} to end'),
        'number_to': _('pages of {number} players from start to #{last}'),
        'number_range': _('pages of {number} players from #{first} to #{last}'),
        'parts': _('players on {parts} pages'),
        'parts_from': _('players from #{first} to end, on {parts} pages'),
        'parts_to': _('players from start to #{last}, on {parts} pages'),
        'parts_range': _('players from #{first} to #{last}, on {parts} pages'),
    }


def _players_family_number_strings(
    family: Family,
) -> tuple[dict[str, str], int]:
    """Family selection-label strings for a players/check-in/ranking family
    (teams in a team event, players otherwise)."""
    return _competitor_number_strings(family.tournament.is_team_tournament), 0


def _board_family_number_strings(family: Family) -> tuple[dict[str, str], int]:
    """Family selection-label strings for a boards/input family (matches in
    team-vs-team mode, boards otherwise)."""
    if family.shows_team_matches:
        return (
            {
                'all': _('all the matches'),
                'from': _('matches from #{first} to end'),
                'to': _('matches from start to #{last}'),
                'range': _('matches from #{first} to #{last}'),
                'number': _('pages of {number} matches per column'),
                'number_from': _(
                    'pages of {number} matches per column from #{first} to end'
                ),
                'number_to': _(
                    'pages of {number} matches per column from start to #{last}'
                ),
                'number_range': _(
                    'pages of {number} matches per column from #{first} to #{last}'
                ),
                'parts': _('matches on {parts} pages'),
                'parts_from': _('matches from #{first} to end, on {parts} pages'),
                'parts_to': _('matches from start to #{last}, on {parts} pages'),
                'parts_range': _('matches from #{first} to #{last}, on {parts} pages'),
            },
            0,
        )
    if family.fixed_board_order != BoardSelectionMode.BOARD_NUMBER:
        # PAIRING (default): first/last are pairing positions, no offset.
        return (
            {
                'all': _('all the pairings'),
                'from': _('pairings from #{first} to end'),
                'to': _('pairings from start to #{last}'),
                'range': _('pairings from #{first} to #{last}'),
                'number': _('pages of {number} pairings'),
                'number_from': _('pages of {number} pairings from #{first} to end'),
                'number_to': _('pages of {number} pairings from start to #{last}'),
                'number_range': _(
                    'pages of {number} pairings from #{first} to #{last}'
                ),
                'parts': _('pairings on {parts} pages'),
                'parts_from': _('pairings from #{first} to end, on {parts} pages'),
                'parts_to': _('pairings from start to #{last}, on {parts} pages'),
                'parts_range': _('pairings from #{first} to #{last}, on {parts} pages'),
            },
            0,
        )
    return (
        {
            'all': _('all the boards'),
            'from': _('boards from #{first} to end'),
            'to': _('boards from start to #{last}'),
            'range': _('boards from #{first} to #{last}'),
            'number': _('pages of {number} boards'),
            'number_from': _('pages of {number} boards from #{first} to end'),
            'number_to': _('pages of {number} boards from start to #{last}'),
            'number_range': _('pages of {number} boards from #{first} to #{last}'),
            'parts': _('boards on {parts} pages'),
            'parts_from': _('boards from #{first} to end, on {parts} pages'),
            'parts_to': _('boards from start to #{last}, on {parts} pages'),
            'parts_range': _('boards from #{first} to #{last}, on {parts} pages'),
        },
        family.tournament.first_board_number - 1,
    )


def _board_selection_labels(is_team_matches: bool) -> dict:
    """Family create/edit selection wording for a boards/input family."""
    if is_team_matches:
        return {
            'header': _('Match selection (by table number)'),
            'first_label': _('First match:'),
            'last_label': _('Last match:'),
            'first_tooltip': _('The table number of the first match to select.'),
            'last_tooltip': _('The table number of the last match to select.'),
            'parts_placeholder': _('E.g.: 4 (split matches over 4 pages)'),
            'parts_tooltip': _(
                'The number of pages on which the matches will be distributed, optional (the number of pages is always the same and the number of matches per page adapts to the number of matches).'
            ),
            'number_label': _('Matches per column:'),
            'number_placeholder': _('E.g.: 4 (matches per column)'),
            'number_tooltip': _(
                'The number of team matches per column, optional (the number of pages adapts to the number of matches; a match spans one row per board).'
            ),
        }
    return {
        'header': _('Board selection (by number)'),
        'first_label': _('First board:'),
        'last_label': _('Last board:'),
        'first_tooltip': _('The number of the first board to select.'),
        'last_tooltip': _('The number of the last board to select.'),
        'parts_placeholder': _('E.g.: 4 (split boards over 4 pages)'),
        'parts_tooltip': _(
            'The number of pages on which the boards will be distributed, optional (the number of pages is always the same and the number of boards per page adapts to the number of boards).'
        ),
        'number_label': _('Rows per page:'),
        'number_placeholder': _('E.g.: 20 (boards per page)'),
        'number_tooltip': _(
            'The number of boards per page, optional (the number of pages adapts to the number of boards).'
        ),
    }


def _name_or_rank_selection_labels(is_team: bool, header: str) -> dict:
    """Family selection wording for the player/team types (players, check-in,
    ranking): teams in a team event, players otherwise. *header* differs per
    ordering (alphabetical vs rank); the ``first``/``last`` tooltips are set by
    the caller."""
    unit_placeholder = _('E.g.: 20 (players per page)')
    number_tooltip = _(
        'The number of players per page, optional (the number of pages adapts to the number of players).'
    )
    if is_team:
        return {
            'header': header,
            'first_label': _('First team:'),
            'last_label': _('Last team:'),
            'parts_placeholder': _('E.g.: 4 (split teams over 4 pages)'),
            'parts_tooltip': _(
                'The number of pages on which the teams will be distributed, optional (the number of pages is always the same and the number of teams per page adapts to the number of teams).'
            ),
            'number_label': _('Rows per page:'),
            'number_placeholder': unit_placeholder,
            'number_tooltip': number_tooltip,
        }
    return {
        'header': header,
        'first_label': _('First player:'),
        'last_label': _('Last player:'),
        'parts_placeholder': _('E.g.: 4 (split players over 4 pages)'),
        'parts_tooltip': _(
            'The number of pages on which the players will be distributed, optional (the number of pages is always the same and the number of players per page adapts to the number of players.'
        ),
        'number_label': _('Rows per page:'),
        'number_placeholder': unit_placeholder,
        'number_tooltip': number_tooltip,
    }


def _rank_selection_labels(is_team: bool) -> dict:
    """Family selection wording for the types ordered by rank."""
    header = (
        _('Team selection (by rank)') if is_team else _('Player selection (by rank)')
    )
    selection = _name_or_rank_selection_labels(is_team, header)
    selection['first_tooltip'] = (
        _('The rank of the first team to select.')
        if is_team
        else _('The rank of the first player to select.')
    )
    selection['last_tooltip'] = (
        _('The rank of the last team to select.')
        if is_team
        else _('The rank of the last player to select.')
    )
    return selection


def _config_record(screen: Screen) -> StoredScreen | StoredFamily:
    """The stored record carrying *screen*'s configuration: the page's own
    record, or its family's for a family-generated screen."""
    if screen.stored_screen is not None:
        return screen.stored_screen
    if screen.family is None:
        raise RuntimeError('Family reference unexpectedly None')
    return screen.family.stored_family


def _config_value[T](screen: Screen, field: str, stored: T) -> T:
    """The value of the configuration *field* of *screen*: the one shown by the
    live update it follows while that is on, *stored* otherwise."""
    return live_value(
        screen.event.uniq_id, live_key(*screen.live_target), field, stored
    )


def _family_config_value[T](family: Family, field: str, stored: T) -> T:
    """The value of the configuration *field* of *family*: the one shown by
    its live update while that is on, *stored* otherwise."""
    return live_value(
        family.event.uniq_id, live_key('family', family.uniq_id), field, stored
    )


class ScreenType(IdentifiableEntity, ABC):
    """A kind of screen (pairings, results, ranking, ...).

    Carries the type's UI metadata. ``static_id`` is the value persisted in
    ``StoredScreen.type``. Plugins can contribute new types through the
    ``insert_screen_types`` hook."""

    @property
    def value(self) -> str:
        """Alias of ``id`` mirroring the ``ScreenType`` enum member, so screen
        types read the same way as the enum in templates during the
        migration."""
        return self.id

    @property
    @abstractmethod
    def icon_str(self) -> str:
        """Bootstrap icon class representing the type."""

    @property
    @abstractmethod
    def tooltip_text(self) -> str:
        """Help text describing the type."""

    @property
    def families_allowed(self) -> bool:
        """Whether the type can back a family (a multi-screen)."""
        return True

    @property
    def multi_column_allowed(self) -> bool:
        """Whether multi-column layout is allowed."""
        return True

    def default_screen_name(self, screen: Screen) -> str:
        """The screen's automatic name when it has no stored name. A plugin
        type overrides this (or ``default_family_screen_name``) to name its
        screens."""
        if screen.stored_screen is not None:
            # Basic screen: the tournament name(s) of its sets, deduplicated.
            tournament_ids = list(
                dict.fromkeys(
                    screen_set.tournament.id for screen_set in screen.sorted_screen_sets
                )
            )
            return tournaments_screen_name(
                screen.event,
                tournament_ids,
                [
                    tournament.id
                    for tournament in self.assistant_tournaments(screen.event)
                ],
                _('Screen'),
            )
        return self.default_family_screen_name(screen)

    def default_family_screen_name(self, screen: Screen) -> str:
        """The automatic name for a family-generated screen of this type."""
        return self.name

    def shows_unpaired_players(self, screen: Screen) -> bool:
        """Whether unpaired players are shown for a screen of this type."""
        return False

    @property
    def supports_fixed_boards(self) -> bool:
        """Whether a set of this type can pin specific board (table) numbers."""
        return False

    def board_selection_options(self, include_specific: bool) -> dict[str, str]:
        """Labels for the board-selection mode select. ``include_specific`` is
        True for screen sets (which have a board-numbers field) and False for
        families."""
        return BoardSelectionMode.options(include_specific=include_specific)

    @property
    def allows_result_input(self) -> bool:
        """Whether a screen of this type that accepts input lets people enter
        results (and illegal moves)."""
        return False

    @property
    def font_size_adjustable(self) -> bool:
        """Whether the managers of the screens can set the font size of a
        screen of this type live, from the screen itself."""
        return True

    @property
    def columns_adjustable(self) -> bool:
        """Whether the managers of the screens can set the number of columns
        of a screen of this type live, from the screen itself: when the
        edit form offers it."""
        return self.has_config_fields and self.multi_column_allowed

    @property
    def allows_check_in(self) -> bool:
        """Whether a screen of this type that accepts input lets people check
        players/teams in or out."""
        return False

    @property
    def input_option(self) -> bool:
        """Whether a screen of this type can be set to accept input."""
        return self.allows_result_input or self.allows_check_in

    @property
    def input_label(self) -> str:
        """The label of the switch making a screen of this type accept input."""
        if self.allows_check_in:
            return _('Players can check in on this screen')
        return _('Results can be entered on this screen')

    @property
    def input_badge(self) -> str:
        """The short label marking a screen of this type that accepts input."""
        if self.allows_check_in:
            return _('Check-in')
        return _('Result entry')

    def client_can_input(self, client: Client, tournament_id: int) -> bool:
        """Whether *client* may use a screen of this type that accepts input
        for the tournament *tournament_id*."""
        if self.allows_check_in:
            return client.can_check_in_players(tournament_id)
        return client.can_enter_results(tournament_id) or client.can_update_results(
            tournament_id
        )

    def input_form_values(self, data: dict[str, str]) -> dict:
        """The input switches read from the submitted form *data*."""
        from web.controllers.base_controller import WebContext

        if not self.input_option:
            return {}
        return {
            'accepts_input': WebContext.form_data_to_bool(data, 'accepts_input'),
            'input_exit_button': WebContext.form_data_to_bool(
                data, 'input_exit_button'
            ),
        }

    def input_defaults(self, record: StoredScreen | StoredFamily) -> dict:
        """The input switches of a stored screen or family, as form values."""
        if not self.input_option:
            return {}
        return {
            'accepts_input': record.accepts_input,
            'input_exit_button': record.input_exit_button,
        }

    @property
    def has_config_fields(self) -> bool:
        """Whether the create/edit form shows the general configuration fields
        (menu label, columns, font size, alert message). ``False`` for the
        standalone image type."""
        return True

    @property
    def board_based(self) -> bool:
        """Whether the screen is organised by board/match (rather than by
        player/team). Drives the board-vs-player wording in the admin UI."""
        return False

    @property
    def shows_copyright(self) -> bool:
        """Whether the live screen shows the copyright notice (hidden on the
        full-screen image type)."""
        return True

    @property
    def allowed_in_rotators(self) -> bool:
        """Whether the screens of this type can go through a rotator."""
        return True

    @property
    def default_background_color(self) -> str | None:
        """The background colour of the screens of this type which have none,
        ``None`` for that of the event."""
        return None

    def type_str(self, screen: Screen) -> str:
        """Human-readable label for the screen's type (may depend on the
        screen's own configuration)."""
        return self.name

    def range_bounds(
        self, screen_set: ScreenSet, abbreviated: bool = False
    ) -> tuple[str, str]:
        """First (``%f``) and last (``%l``) display values shown by *screen_set*.
        The default is the players-by-name range; set-based types override.
        When *abbreviated* (menu navigation) player names are cut to 3 upper-case
        characters, otherwise to 8."""
        dash = '-'
        first = screen_set.first_tournament_player_by_name
        last = screen_set.last_tournament_player_by_name

        def player_label(player: TournamentPlayer | None) -> str:
            if player is None:
                return dash
            return player.last_name[:3].upper() if abbreviated else player.last_name[:8]

        return player_label(first), player_label(last)

    def numbers_str(self, screen_set: ScreenSet) -> str:
        """Human-readable range label for *screen_set*. The default is the
        ranking wording; set-based types override."""
        match (screen_set.first, screen_set.last):
            case (0, 0):
                return _('the whole ranking')
            case (first, 0):
                return _('ranking from #{first} to end').format(first=first)
            case (0, last):
                return _('ranking from start to #{last}').format(last=last)
            case _:
                return _('ranking from #{first} to #{last}').format(
                    first=screen_set.first, last=screen_set.last
                )

    def screen_subject(self, screen: Screen) -> str | None:
        """The name of what *screen* shows, for the ``%t`` token of its labels:
        its first tournament, for the set-based types. ``None`` when the
        labels of this type carry no token."""
        if not screen.sorted_screen_sets:
            return None
        return screen.sorted_screen_sets[0].tournament.name

    def page_bounds(self, screen: Screen, abbreviated: bool = False) -> tuple[str, str]:
        """First (``%f``) and last (``%l``) display values shown by *screen*
        (see ``range_bounds()``)."""
        return screen.sorted_screen_sets[0].range_bounds(abbreviated)

    def family_subject(self, family: Family) -> str:
        """The name of what the pages of *family* show."""
        return family.tournament.name

    def family_subject_label(self, family: Family) -> str:
        """What the pages of *family* show, for the details of its card."""
        return _('Tournament: %(tournament_name)s') % {
            'tournament_name': self.family_subject(family)
        }

    def build_columns(
        self, screen: Screen, tournament: Tournament, event: Event, client: Client
    ) -> list[TournamentPlayerTableColumn] | list[BoardColumn] | None:
        """Table columns rendered for *tournament* in this screen, or ``None``
        when the type has no per-tournament column table. Also performs any
        per-tournament setup the type's view needs."""
        tournament.set_for_round()
        return None

    def set_refresh_needed(self, screen_set: ScreenSet, since: datetime) -> bool:
        """Whether one of the screen's sets changed since *since* and needs a
        refresh."""
        tournament = screen_set.tournament
        return max(tournament.last_update, tournament.last_player_update) > since

    def refresh_needed(self, screen: Screen, since: datetime) -> bool:
        """Whether the screen changed since *since* (the caller already checks
        the event/screen/family timestamps)."""
        return any(
            self.set_refresh_needed(screen_set, since)
            for screen_set in screen.screen_sets
        )

    def supports_event_type(self, event_type: EventType) -> bool:
        """Whether screens of this type can be created in an event of
        *event_type*."""
        return True

    def shows_tournament(self, tournament: Tournament) -> bool:
        """Whether a screen of this type can show *tournament*."""
        return True

    @property
    def no_tournament_reason(self) -> str:
        """Why a set-based screen of this type cannot be created while the
        event has no tournament it can show."""
        return _('You must create a tournament before creating these screens.')

    def creation_obstacle(self, event: Event) -> str | None:
        """Why no screen of this type can be created in *event*, ``None`` when
        one can: by default, the set-based types need a tournament they can
        show."""
        if self.has_screen_sets and not self.assistant_tournaments(event):
            return self.no_tournament_reason
        return None

    @property
    def single_page_label(self) -> str:
        """What a screen of this type on one page shows, for the switch
        between the two kinds of screens."""
        return _('One or more tournaments, on one page')

    @property
    def paged_label(self) -> str:
        """What a paged screen of this type shows, for the same switch."""
        return _('One tournament, over several pages')

    @property
    def set_template(self) -> str | None:
        """Template rendering one of the screen's sets (for set-based types
        that iterate ``screen.sorted_screen_sets``). ``None`` for standalone
        types (see ``content_template``)."""
        return None

    @property
    def live_update_template(self) -> str | None:
        """Template rendering, for one of the screen's sets, the elements that
        the boards ``live_board_ids`` and the players ``live_player_ids`` bring
        a change to, each carrying the ``data-live-key`` of the element it
        replaces on the screen. ``None`` when the screen is only refreshed as a
        whole."""
        return None

    @property
    def live_update_messages(self) -> tuple[str, ...]:
        """The websocket events naming boards or players whose changes the
        ``live_update_template`` brings to the screen. Any other change
        refreshes the screen as a whole."""
        return ()

    @property
    def has_screen_sets(self) -> bool:
        """Whether a screen of this type is built from per-tournament screen
        sets (rather than a single standalone view)."""
        return self.set_template is not None

    @property
    def shows_fake_data(self) -> bool:
        """Whether a screen of this type shows the results made up for the
        event while the fake data is on, whatever its sets."""
        return not self.has_screen_sets

    @property
    def content_template(self) -> str | None:
        """Template rendering the whole screen content for a standalone type
        (no per-set iteration). ``None`` for set-based types."""
        return None

    @property
    def form_template(self) -> str | None:
        """Extra fields rendered in the screen create/edit modal for this
        type. ``None`` for the built-in types (their fields are inline in the
        modal); a plugin type points this at its own form partial."""
        return None

    @property
    def multiple_edit_form_template(self) -> str | None:
        """The extra fields of this type in the modal editing several screens
        at once, ``None`` to leave them out."""
        return self.form_template

    @property
    def layout_form_template(self) -> str | None:
        """Extra fields of this type shown at the top of the Layout section of
        the screen modals, ``None`` for none."""
        return None

    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        """Extract this type's ``StoredScreen`` fields from the submitted form
        *data*, adding any validation messages to *errors*."""
        return {}

    @property
    def plugin_data_classes(self) -> dict[str, type[PluginData]]:
        """The plugin data stored on the screens of this type
        (``StoredScreen.plugin_data``), by plugin id."""
        return {}

    def default_form_data(self, screen: Screen) -> dict:
        """This type's stored fields as form values, to pre-fill the edit
        form."""
        return {}

    def default_family_form_data(self, family: Family) -> dict:
        """This type's stored fields as form values, to pre-fill the family
        edit form."""
        return {}

    def create_form_data(self, event: Event) -> dict:
        """This type's default field values for a new screen/family."""
        return {}

    def set_context(self, screen_set: ScreenSet) -> dict:
        """The data injected into ``set_template`` for one of the screen's
        sets. The type owns what its template needs, so the template reads
        ``data.*`` rather than reaching into the screen."""
        return {}

    def content_context(self, screen: Screen) -> dict:
        """The data injected into ``content_template`` for a standalone
        type."""
        return {}

    @property
    def card_config_template(self) -> str | None:
        """The general-configuration fragment of the admin card (type line,
        columns, menu label, timer, exit button). Shared by the configurable
        types; ``None`` for the standalone image type."""
        return '/admin/screens/cards/config_card.html'

    @property
    def card_template(self) -> str | None:
        """The always-shown summary fragment for the admin screen card (the
        screen's tournament sets for set-based types). ``None`` when the type
        has no compact summary of its own."""
        return '/admin/screens/cards/sets_card.html' if self.has_screen_sets else None

    @property
    def card_detail_template(self) -> str | None:
        """The expanded admin-card fragment (shown with the details) rendering
        this type's configuration. ``None`` when the type shows no
        type-specific detail."""
        return None

    @property
    def card_action_button_template(self) -> str | None:
        """A fragment rendering type-specific action buttons in the admin
        screen card's button row (alongside edit/clone/delete). ``None`` when
        the type contributes no extra buttons."""
        return None

    def card_context(self, screen: Screen) -> dict | None:
        """The data injected into ``card_detail_template`` for a screen card,
        ``None`` to leave the detail out."""
        return {}

    def family_card_context(self, family: Family) -> dict | None:
        """The data injected into ``card_detail_template`` for a family card
        (same fragment as ``card_context``, read from the family's record),
        ``None`` to leave the detail out."""
        return {}

    def family_type_str(self, family: Family) -> str:
        """Human-readable label for a family's type (may depend on the
        family's configuration)."""
        return self.name

    def family_item_range(self, family: Family) -> FamilyItemRange:
        """How a family of this type splits into screens. Only the
        family-capable types implement this."""
        raise NotImplementedError(f'{type(self).__name__} does not back a family')

    def family_screen_label(self, screen_set: ScreenSet) -> str:
        """The range label for one generated screen of a family, shown on the
        family card. Only the family-capable types implement this."""
        raise NotImplementedError(f'{type(self).__name__} does not back a family')

    def page_label(self, screen: Screen) -> str:
        """The range label of *screen*, a page of a family of this type."""
        return self.family_screen_label(screen.sorted_screen_sets[0])

    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict | None:
        """The create/edit-form selection wording (section header, first/last
        and screens/rows labels and tooltips) for a set or family of this
        type, None when its sets always show the whole tournament. Only the
        set-based types implement this."""
        raise NotImplementedError(f'{type(self).__name__} does not select a range')

    def family_number_strings(self, family: Family) -> tuple[dict[str, str], int]:
        """The selection-label string table and board-number offset for a
        family of this type (see ``Family.numbers_str``)."""
        return _players_family_number_strings(family)

    def depends_on_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        """Whether the screen is a dedicated view of *tournament* (used to
        decide which screens a tournament change must refresh)."""
        return all(
            screen_set.tournament.id == tournament.id
            for screen_set in screen.screen_sets
        )

    def relates_to_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        """Whether the screen shows *tournament* among others."""
        return any(
            screen_set.tournament.id == tournament.id
            for screen_set in screen.sorted_screen_sets
        )

    def assistant_questions(
        self, event: Event, accepts_input: bool
    ) -> dict[str, WizardQuestion] | None:
        """The questions the setup assistant asks to create a screen of this
        type, showing the items or — when *accepts_input* — taking the
        players' input. The chain ends on the assistant's 'channel'
        question. None when the assistant does not create such screens."""
        return None

    def assistant_layout(
        self, event: Event, answers: dict[str, Any], accepts_input: bool
    ) -> AssistantLayout:
        """The screens the assistant *answers* (by question ID) describe,
        for the types that provide ``assistant_questions()``."""
        tournaments = self.assistant_tournaments(event)
        if accepts_input:
            kind, tournament_ids, nav = self._read_assistant_input_layout(
                answers, tournaments
            )
        else:
            kind, tournament_ids, nav = self._read_assistant_layout(
                answers, tournaments
            )
        return AssistantLayout(
            kind=kind,
            tournament_ids=tournament_ids,
            nav=nav,
            screen_type=self,
            fields=self.assistant_fields(event, answers, accepts_input),
        )

    def assistant_fields(
        self, event: Event, answers: dict[str, Any], accepts_input: bool
    ) -> dict[str, Any]:
        """The fields of the type set by the assistant *answers*, on the
        stored screens and families created."""
        return {}

    def assistant_covered_type_ids(self, event: Event) -> list[str]:
        """The IDs of the screen types the assistant creates through the
        goals of this type, so that the others can be pointed at the
        standard forms."""
        return [self.id]

    def assistant_tournaments(self, event: Event) -> list[Tournament]:
        """The tournaments a screen of this type can show."""
        return [
            tournament
            for tournament in event.sorted_tournaments
            if self.shows_tournament(tournament)
        ]

    def _assistant_number_per_column(self, event: Event, tournament_id: int) -> bool:
        """Whether the item count stored for a paged screen of
        *tournament_id* counts its items per column rather than per page
        (see Family._calculate_screens)."""
        return False

    @staticmethod
    def _assistant_tournament_layout_questions(
        tournaments: list[Tournament],
        after: str,
        prefix: str = '',
        pageable: bool = True,
    ) -> dict[str, WizardQuestion]:
        """The questions of the assistant on how *tournaments* are laid
        out, asked first so that every layout is seen before the tournaments
        are picked: one or more tournaments on one page, one tournament over
        several pages (when *pageable*; the pages then turn by themselves or
        are picked in a menu, and the paging questions follow), or a page
        per tournament (shown in turn by a rotator or picked in a menu).
        With a single tournament, the tournament picks answer themselves;
        with a single layout left, the layout question too. The questions
        are named after *prefix*, the first one being '{prefix}layout', and
        lead on to *after*; see ``_read_assistant_layout()``."""
        single = len(tournaments) == 1
        options = [
            WizardOption(
                value='single',
                text=_('On one page')
                if single
                else _('One or more tournaments, on one page'),
                help=None
                if single
                else _('A single screen, showing the tournaments one after the other.'),
                next=f'{prefix}tournaments',
            )
        ]
        if pageable:
            options.append(
                WizardOption(
                    value='paged',
                    text=_('Over several pages')
                    if single
                    else _('One tournament, over several pages'),
                    help=_(
                        'Pages can be selected manually (via a clickable menu) '
                        'or set to scroll automatically.'
                    ),
                    next=f'{prefix}paged_tournament',
                )
            )
        if not single:
            options.append(
                WizardOption(
                    value='split',
                    text=_('Several tournaments, one page each'),
                    help=_(
                        'Tournaments can be selected manually (via a clickable menu)'
                        ' or set to scroll automatically.'
                    ),
                    next=f'{prefix}split_tournaments',
                )
            )
        questions: dict[str, WizardQuestion] = {
            f'{prefix}layout': WizardRadioQuestion(
                stage='content',
                disabled=len(options) < 2,
                text=_('On one page, or over several pages?')
                if single
                else _('How do you want to show the tournaments?'),
                options=options,
                default_value='single',
                # Where the skip lands with a single layout.
                next=f'{prefix}tournaments',
            ),
            f'{prefix}tournaments': WizardTournamentsQuestion(
                tournaments,
                stage='content',
                disabled=single,
                next=after,
            ),
            f'{prefix}split_tournaments': WizardTournamentsQuestion(
                tournaments,
                stage='content',
                disabled=single,
                min_count=2,
                next=f'{prefix}split_nav',
            ),
            f'{prefix}split_nav': WizardRadioQuestion(
                stage='content',
                disabled=single,
                text=_('How do people move between the tournaments?'),
                options=[
                    WizardOption(
                        value='rotate',
                        text=_('The pages turn by themselves'),
                        help=_(
                            'A rotator is created to show the screens in turn, '
                            'named after what they show.'
                        ),
                    ),
                    WizardOption(
                        value='menu',
                        text=_('With a menu — people pick their tournament'),
                    ),
                ],
                default_value='rotate',
                next=after,
            ),
        }
        if pageable:
            questions |= {
                f'{prefix}paged_tournament': WizardTournamentQuestion(
                    tournaments,
                    stage='content',
                    disabled=single,
                    next=f'{prefix}paged_nav',
                ),
                f'{prefix}paged_nav': WizardRadioQuestion(
                    stage='content',
                    text=_('How do people move between the pages?'),
                    options=[
                        WizardOption(
                            value='rotate',
                            text=_('The pages turn by themselves'),
                        ),
                        WizardOption(
                            value='menu',
                            text=_('With a menu — people pick their page'),
                        ),
                    ],
                    default_value='rotate',
                    next='paged_method',
                ),
            }
        return questions

    @staticmethod
    def _read_assistant_layout(
        answers: dict[str, Any], tournaments: list[Tournament], prefix: str = ''
    ) -> tuple[AssistantLayoutKind, list[int], AssistantNav | None]:
        """The layout, the tournaments and the navigation answered to the
        questions of ``_assistant_tournament_layout_questions()`` (the
        questions skipped standing for all of *tournaments*)."""
        all_ids = [tournament.id for tournament in tournaments]
        layout = answers.get(f'{prefix}layout', 'single')
        if layout == 'paged':
            return (
                'paged',
                [answers.get(f'{prefix}paged_tournament') or all_ids[0]],
                answers.get(f'{prefix}paged_nav', 'rotate'),
            )
        if layout == 'split':
            return (
                'split',
                answers.get(f'{prefix}split_tournaments') or all_ids,
                answers.get(f'{prefix}split_nav', 'rotate'),
            )
        return 'single', answers.get(f'{prefix}tournaments') or all_ids, None

    @staticmethod
    def _read_assistant_input_layout(
        answers: dict[str, Any], tournaments: list[Tournament]
    ) -> tuple[AssistantLayoutKind, list[int], AssistantNav | None]:
        """The layout, the tournaments and the navigation answered to the
        questions of ``_assistant_input_questions()``: the pages and the
        screens of an input screen are always picked in a menu."""
        tournament_ids: list[int] = answers.get('tournaments') or [
            tournament.id for tournament in tournaments
        ]
        if answers.get('paged') == 'menu':
            return 'paged', tournament_ids[:1], 'menu'
        if answers.get('nav') == 'single' or len(tournament_ids) == 1:
            return 'single', tournament_ids, None
        return 'split', tournament_ids, 'menu'

    def _assistant_layout_questions(
        self,
        event: Event,
        columns_default: int | None = None,
    ) -> dict[str, WizardQuestion]:
        """The questions of the assistant on the layout of a screen showing
        the items (players, boards...) of tournaments (see
        ``_assistant_tournament_layout_questions()``), then the columns and
        the timer. The number of columns is *columns_default* by default (1
        if None). The first question is 'layout'."""
        return {
            **self._assistant_tournament_layout_questions(
                self.assistant_tournaments(event), after='columns'
            ),
            **self._assistant_paging_questions(),
            **self._assistant_final_questions(event, columns_default),
        }

    def _assistant_input_questions(self, event: Event) -> dict[str, WizardQuestion]:
        """The questions of the assistant for the screens taking the
        players' input: the tournaments covered, how the players reach
        theirs when several are chosen (a menu of one screen per
        tournament, or a single screen they scroll through) and — for a
        single tournament — whether the screen fits on one page or runs
        over several, picked in a menu (the pages of an input screen never
        turn by themselves), then the columns and the timer. The first
        question is 'tournaments'; the answers are turned into screens,
        paged screens and a menu by
        ``data.screens.assistant.create_from_assistant()``."""
        tournaments = self.assistant_tournaments(event)
        return {
            'tournaments': WizardTournamentsQuestion(
                tournaments,
                stage='content',
                # A single tournament answers itself (the navigation
                # question below is then skipped too).
                disabled=len(tournaments) < 2,
                next='nav',
                next_single='paged',
            ),
            'nav': WizardRadioQuestion(
                stage='content',
                disabled=len(tournaments) < 2,
                text=_('How should the players reach their tournament?'),
                options=[
                    WizardOption(
                        value='menu',
                        text=_('With a menu — the players pick their tournament first'),
                        help=_(
                            'One page per tournament, with a menu to switch between them.'
                        ),
                        next='columns',
                    ),
                    WizardOption(
                        value='single',
                        text=_('Everything on one page'),
                        help=_(
                            'All the tournaments on a single page the players scroll through.'
                        ),
                        next='columns',
                    ),
                ],
                default_value='menu',
                # Where the skip lands with a single tournament.
                next='paged',
            ),
            'paged': WizardRadioQuestion(
                stage='content',
                text=_('On one page, or over several pages?'),
                options=[
                    WizardOption(
                        value=False,
                        text=_('On one page'),
                        help=_('The players scroll if everything does not fit.'),
                        next='columns',
                    ),
                    WizardOption(
                        value='menu',
                        text=_('Over several pages, with a menu to pick the page'),
                        next='paged_method',
                    ),
                ],
                default_value=False,
            ),
            **self._assistant_paging_questions(),
            **self._assistant_final_questions(event, None),
        }

    @staticmethod
    def _assistant_paging_questions() -> dict[str, WizardQuestion]:
        """The questions splitting a paged screen into pages: by a number
        of rows on each page (each column holding that many rows) or by a
        number of pages."""
        return {
            'paged_method': WizardRadioQuestion(
                text=_('How do you want to split it into pages?'),
                options=[
                    WizardOption(
                        value='number',
                        text=_('A fixed number of rows on each page'),
                        help=_(
                            'Sharly Chess will calculate the number of pages for you.'
                        ),
                        next='paged_number',
                    ),
                    WizardOption(
                        value='pages',
                        text=_('A fixed number of pages'),
                        help=_(
                            'Sharly Chess will calculate the number of rows per page.'
                        ),
                        next='paged_pages',
                    ),
                ],
                default_value='number',
            ),
            'paged_number': WizardIntQuestion(
                text=_('How many rows per page?'),
                summary=_('{answer} rows per page'),
                help=_(
                    'Each column holds this many rows: with 20 rows and 2 '
                    'columns, 40 entries fit on each page.'
                ),
                min=1,
                next='columns',
            ),
            'paged_pages': WizardIntQuestion(
                text=_('How many pages?'),
                summary=_('{answer} pages'),
                min=1,
                next='columns',
            ),
        }

    def _assistant_final_questions(
        self, event: Event, columns_default: int | None
    ) -> dict[str, WizardQuestion]:
        """The questions ending every assistant chain: the columns and the
        timer, leading on to the assistant's 'channel' question."""
        return {
            'columns': WizardRadioQuestion(
                text=_('How many columns?'),
                options=[
                    WizardOption(
                        value=value,
                        text=ngettext(
                            '{count} column', '{count} columns', value
                        ).format(count=value),
                    )
                    for value in range(1, 5)
                ],
                default_value=columns_default or 1,
                next='timer',
            ),
            'timer': WizardRadioQuestion(
                # Not asked when the event has no timer.
                disabled=not event.timers_by_id,
                text=_('Do you want to display a timer?'),
                options=[
                    WizardOption(value=None, text=_('No timer')),
                    *(
                        WizardOption(
                            value=timer.id,
                            text=timer.name,
                            summary=_('Timer: {name}').format(name=timer.name),
                        )
                        for timer in event.timers_by_id.values()
                    ),
                ],
                default_value=None,
                next='channel',
            ),
        }

    def assistant_stored_family(
        self,
        event: Event,
        answers: dict[str, Any],
        accepts_input: bool,
        tournament_id: int,
        uniq_id: str,
        **fields: Any,
    ) -> StoredFamily:
        """A stored family (a screen over several pages) for
        *tournament_id*, built from the assistant answers: split either by
        a number of rows on each page or by a number of pages. The rows
        answered become the stored item count: one item per row and
        column, except where the family counts its items per column."""
        from database.sqlite.event.event_store import StoredFamily

        rows: int | None = answers.get('paged_number')
        number: int | None = None
        if rows is not None:
            number = (
                rows
                if self._assistant_number_per_column(event, tournament_id)
                else rows * answers['columns']
            )
        return StoredFamily(
            id=None,
            uniq_id=uniq_id,
            name=None,
            type=self.id,
            tournament_id=tournament_id,
            columns=answers['columns'],
            font_size=None,
            menu_text='',
            # Not answered when the event has no timer.
            timer_id=answers.get('timer'),
            accepts_input=accepts_input,
            input_exit_button=False,
            number=number,
            parts=answers.get('paged_pages'),
            **fields,
        )

    def assistant_stored_screen(
        self,
        event: Event,
        answers: dict[str, Any],
        accepts_input: bool,
        tournament_ids: list[int],
        uniq_id: str,
        **fields: Any,
    ) -> StoredScreen:
        """A stored screen on one page, with a set for each of
        *tournament_ids*, built from the assistant answers."""
        from database.sqlite.event.event_store import StoredScreen

        return StoredScreen(
            id=None,
            uniq_id=uniq_id,
            name=None,
            type=self.id,
            # Not asked for the types on a single column.
            columns=answers.get('columns', 1),
            font_size=None,
            menu_text=None,
            # Not answered when the event has no timer.
            timer_id=answers.get('timer'),
            accepts_input=accepts_input,
            input_exit_button=False,
            init_set_tournament_ids=tournament_ids,
            **fields,
        )


class CheckInScreenType(ScreenType):
    @staticmethod
    def static_id() -> str:
        return 'check-in'

    @staticmethod
    def static_name() -> str:
        return _('Check-in')

    @property
    def icon_str(self) -> str:
        return 'bi-check-square'

    @property
    def tooltip_text(self) -> str:
        return _('Check-in screens allow players to check-in or out.')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        return self.input_form_values(data) | {
            'check_in_show_members': event.is_team_event
            and WebContext.form_data_to_bool(data, 'check_in_show_members')
        }

    @override
    def default_form_data(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return self.input_defaults(screen.stored_screen) | {
            'check_in_show_members': screen.stored_screen.check_in_show_members
        }

    @override
    def default_family_form_data(self, family: Family) -> dict:
        return self.input_defaults(family.stored_family) | {
            'check_in_show_members': family.stored_family.check_in_show_members
        }

    @override
    def set_context(self, screen_set: ScreenSet) -> dict:
        return {'show_members': _config_record(screen_set.screen).check_in_show_members}

    @override
    def default_family_screen_name(self, screen: Screen) -> str:
        first_set = screen.sorted_screen_sets[0]
        if first_set.tournament.is_team_tournament:
            return first_set.name_for_teams
        return first_set.name_for_players

    @override
    def shows_unpaired_players(self, screen: Screen) -> bool:
        return True

    @override
    def set_refresh_needed(self, screen_set: ScreenSet, since: datetime) -> bool:
        # The byes shown beside the players are stored with the pairings.
        return (
            super().set_refresh_needed(screen_set, since)
            or screen_set.tournament.last_pairing_update > since
        )

    @property
    @override
    def set_template(self) -> str | None:
        return '/user/screen/sets/check_in_set.html'

    @property
    @override
    def live_update_template(self) -> str | None:
        return '/user/screen/sets/check_in_set_live_update.html'

    @property
    @override
    def live_update_messages(self) -> tuple[str, ...]:
        return ('new-checkins',)

    @property
    @override
    def allows_check_in(self) -> bool:
        return True

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/check_in_form.html'

    @override
    def create_form_data(self, event: Event) -> dict:
        return {'accepts_input': True, 'input_exit_button': False}

    @override
    def range_bounds(
        self, screen_set: ScreenSet, abbreviated: bool = False
    ) -> tuple[str, str]:
        if screen_set.tournament.is_team_tournament:
            dash = '-'
            first = screen_set.first_team_by_name
            last = screen_set.last_team_by_name
            return (
                first.name[:12] if first is not None else dash,
                last.name[:12] if last is not None else dash,
            )
        return super().range_bounds(screen_set, abbreviated)

    @override
    def numbers_str(self, screen_set: ScreenSet) -> str:
        return _players_numbers_str(screen_set)

    @override
    def family_item_range(self, family: Family) -> FamilyItemRange:
        tournament = family.tournament
        if tournament.is_team_tournament:
            total = len(
                [
                    team
                    for team in family.event.teams_by_id.values()
                    if team.tournament_id == tournament.id
                ]
            )
        else:
            total = len(tournament.sorted_tournament_players)
        first, last, count = _family_range_from_total(family, total)
        return FamilyItemRange(first, last, count, False, False)

    @override
    def family_screen_label(self, screen_set: ScreenSet) -> str:
        return _players_family_screen_label(screen_set)

    @override
    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict:
        header = (
            _('Team selection (by alphabetical order)')
            if is_team
            else _('Player selection (by alphabetical order)')
        )
        selection = _name_or_rank_selection_labels(is_team, header)
        selection['first_tooltip'] = (
            _('The number of the first team to select.')
            if is_team
            else _('The number of the first player to select.')
        )
        selection['last_tooltip'] = (
            _('The number of the last team to select.')
            if is_team
            else _('The number of the last player to select.')
        )
        return selection

    @override
    def assistant_questions(
        self, event: Event, accepts_input: bool
    ) -> dict[str, WizardQuestion]:
        if accepts_input:
            return self._assistant_input_questions(event)
        return self._assistant_layout_questions(event)


class BoardsScreenType(ScreenType):
    @staticmethod
    def static_id() -> str:
        return 'boards'

    @staticmethod
    def static_name() -> str:
        return _('Pairings by board')

    @property
    def icon_str(self) -> str:
        return 'bi-card-list'

    @property
    def tooltip_text(self) -> str:
        return _('Boards screens show pairings by board number.')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        input_values = self.input_form_values(data)
        return {
            'boards_hide_players': WebContext.form_data_to_bool(
                data, 'boards_hide_players'
            )
            and not input_values.get('accepts_input', False)
        } | input_values

    @override
    def default_form_data(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return {
            'boards_hide_players': screen.stored_screen.boards_hide_players
        } | self.input_defaults(screen.stored_screen)

    @override
    def default_family_form_data(self, family: Family) -> dict:
        return {
            'boards_hide_players': family.stored_family.boards_hide_players
        } | self.input_defaults(family.stored_family)

    @override
    def default_family_screen_name(self, screen: Screen) -> str:
        return screen.sorted_screen_sets[0].name_for_boards

    @override
    def shows_unpaired_players(self, screen: Screen) -> bool:
        # Shown so players appear before the first round is paired.
        return True

    def hides_players(self, screen: Screen) -> bool:
        """Whether the matches of team tournaments are shown without the
        players of their boards: never on a screen taking results, which are
        entered on the boards."""
        record = _config_record(screen)
        return bool(record.boards_hide_players) and not record.accepts_input

    @property
    @override
    def set_template(self) -> str | None:
        return '/user/screen/sets/boards_set.html'

    @property
    @override
    def live_update_template(self) -> str | None:
        return '/user/screen/sets/boards_set_live_update.html'

    @property
    @override
    def live_update_messages(self) -> tuple[str, ...]:
        return ('new-user-results',)

    @property
    @override
    def allows_result_input(self) -> bool:
        return True

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/boards_form.html'

    @override
    def set_context(self, screen_set: ScreenSet) -> dict:
        return {'hide_players': self.hides_players(screen_set.screen)}

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/boards_card.html'

    @override
    def card_context(self, screen: Screen) -> dict | None:
        if not screen.event.is_team_event:
            return None
        return {'hide_players': self.hides_players(screen)}

    @override
    def family_card_context(self, family: Family) -> dict | None:
        if not family.event.is_team_event:
            return None
        stored = family.stored_family
        return {
            'hide_players': bool(stored.boards_hide_players)
            and not stored.accepts_input
        }

    @property
    @override
    def supports_fixed_boards(self) -> bool:
        return True

    @property
    @override
    def board_based(self) -> bool:
        return True

    @override
    def build_columns(
        self, screen: Screen, tournament: Tournament, event: Event, client: Client
    ) -> list[TournamentPlayerTableColumn] | list[BoardColumn] | None:
        return _build_board_columns(
            tournament,
            show_illegal_moves=screen.accepts_input
            and not tournament.is_fake
            and tournament.record_illegal_moves > 0
            and client.can_set_illegal_moves(tournament.id),
        )

    @override
    def set_refresh_needed(self, screen_set: ScreenSet, since: datetime) -> bool:
        return (
            super().set_refresh_needed(screen_set, since)
            or screen_set.tournament.last_pairing_update > since
        )

    @override
    def range_bounds(
        self, screen_set: ScreenSet, abbreviated: bool = False
    ) -> tuple[str, str]:
        if not screen_set.tournament.current_round:
            return super().range_bounds(screen_set, abbreviated)
        return _board_range_bounds(screen_set)

    @override
    def numbers_str(self, screen_set: ScreenSet) -> str:
        return _board_numbers_str(screen_set)

    @override
    def family_item_range(self, family: Family) -> FamilyItemRange:
        return _board_family_item_range(family)

    @override
    def family_screen_label(self, screen_set: ScreenSet) -> str:
        return _board_family_screen_label(screen_set)

    @override
    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict:
        return _board_selection_labels(is_team_matches)

    @override
    def family_number_strings(self, family: Family) -> tuple[dict[str, str], int]:
        return _board_family_number_strings(family)

    @override
    def assistant_questions(
        self, event: Event, accepts_input: bool
    ) -> dict[str, WizardQuestion]:
        if accepts_input:
            return self._assistant_input_questions(event)
        return {
            'hide_players': WizardRadioQuestion(
                # Only the matches of team tournaments can be shown without
                # their players.
                disabled=not event.is_team_event,
                stage='content',
                text=_('What do you want to show?'),
                options=[
                    WizardOption(
                        value=False,
                        text=_('The team matches and the boards'),
                    ),
                    WizardOption(
                        value=True,
                        text=_('The team matches only'),
                    ),
                ],
                default_value=False,
                next='layout',
            ),
            **self._assistant_layout_questions(event),
        }

    @override
    def _assistant_number_per_column(self, event: Event, tournament_id: int) -> bool:
        # A team-paired tournament counts its matches per column (a match
        # spans one row per board).
        tournament = event.tournaments_by_id[tournament_id]
        return (
            tournament.is_team_tournament and tournament.pairing_system.paired_by_team
        )

    @override
    def assistant_fields(
        self, event: Event, answers: dict[str, Any], accepts_input: bool
    ) -> dict[str, Any]:
        return {
            # Not asked when the results are entered, nor in an individual
            # event.
            'boards_hide_players': bool(answers.get('hide_players'))
            and not accepts_input,
        }


class PlayersScreenType(ScreenType):
    @staticmethod
    def static_id() -> str:
        return 'players'

    @staticmethod
    def static_name() -> str:
        return _('Pairings by player')

    @property
    def icon_str(self) -> str:
        return 'bi-people'

    @property
    def tooltip_text(self) -> str:
        return _('Players screens show pairings by alphabetical order.')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        return {
            'players_show_unpaired': WebContext.form_data_to_bool(
                data, 'players_show_unpaired'
            ),
            'players_player_format': WebContext.form_data_to_int(
                data, 'players_player_format'
            ),
            'players_board_format': WebContext.form_data_to_int(
                data, 'players_board_format'
            ),
            'players_opponent_format': WebContext.form_data_to_int(
                data, 'players_opponent_format'
            ),
        } | self.input_form_values(data)

    @override
    def default_form_data(self, screen: Screen) -> dict:
        stored = screen.stored_screen
        assert stored is not None
        return self._players_form_data(
            stored.players_show_unpaired,
            stored.players_player_format,
            stored.players_board_format,
            stored.players_opponent_format,
        ) | self.input_defaults(stored)

    @override
    def default_family_form_data(self, family: Family) -> dict:
        stored = family.stored_family
        return self._players_form_data(
            stored.players_show_unpaired,
            stored.players_player_format,
            stored.players_board_format,
            stored.players_opponent_format,
        ) | self.input_defaults(stored)

    @staticmethod
    def _players_form_data(
        show_unpaired: bool | None,
        player_format: int | None,
        board_format: int | None,
        opponent_format: int | None,
    ) -> dict:
        return {
            'players_show_unpaired': show_unpaired or False,
            'players_player_format': player_format,
            'players_board_format': board_format,
            'players_opponent_format': opponent_format,
        }

    @staticmethod
    def default_player_format(event: Event) -> PlayersScreenPlayerFormat:
        return (
            plugin_manager.hook_for_event(
                event, 'get_default_players_screen_player_format'
            )(event=event)
            or PlayersScreenPlayerFormat.NAME_RATING_TYPE_POINTS
        )

    @staticmethod
    def default_board_format(event: Event) -> PlayersScreenBoardFormat:
        return (
            plugin_manager.hook_for_event(
                event, 'get_default_players_screen_board_format'
            )(event=event)
            or PlayersScreenBoardFormat.FULL
        )

    @staticmethod
    def default_opponent_format(event: Event) -> PlayersScreenOpponentFormat:
        return (
            plugin_manager.hook_for_event(
                event, 'get_default_players_screen_opponent_format'
            )(event=event)
            or PlayersScreenOpponentFormat.NAME_RATING_TYPE_POINTS
        )

    @staticmethod
    def default_columns(event: Event) -> int | None:
        return cast(
            int | None,
            plugin_manager.hook_for_event(event, 'get_default_players_screen_columns')(
                event=event
            ),
        )

    @override
    def create_form_data(self, event: Event) -> dict:
        return {
            'players_show_unpaired': True,
            'columns': self.default_columns(event),
            'players_player_format': self.default_player_format(event).value,
            'players_board_format': self.default_board_format(event).value,
            'players_opponent_format': self.default_opponent_format(event).value,
        }

    @override
    def default_family_screen_name(self, screen: Screen) -> str:
        return screen.sorted_screen_sets[0].name_for_players

    @override
    def shows_unpaired_players(self, screen: Screen) -> bool:
        value = _config_value(
            screen,
            'players_show_unpaired',
            _config_record(screen).players_show_unpaired,
        )
        assert value is not None
        return value

    @property
    @override
    def set_template(self) -> str | None:
        return '/user/screen/sets/players_set.html'

    @property
    @override
    def live_update_template(self) -> str | None:
        return '/user/screen/sets/players_set_live_update.html'

    @property
    @override
    def live_update_messages(self) -> tuple[str, ...]:
        return ('new-user-results',)

    @override
    def set_refresh_needed(self, screen_set: ScreenSet, since: datetime) -> bool:
        # Each player is shown with their board, opponent and result.
        return (
            super().set_refresh_needed(screen_set, since)
            or screen_set.tournament.last_pairing_update > since
        )

    @property
    @override
    def allows_result_input(self) -> bool:
        return True

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/players_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/players_layout_form.html'

    @override
    def supports_event_type(self, event_type: EventType) -> bool:
        # Pairings-by-player has no team counterpart (team events pair
        # matches, not individual players).
        return event_type == EventType.INDIVIDUAL

    @override
    def numbers_str(self, screen_set: ScreenSet) -> str:
        return _players_numbers_str(screen_set)

    def player_format(self, screen: Screen) -> PlayersScreenPlayerFormat:
        value = _config_value(
            screen,
            'players_player_format',
            _config_record(screen).players_player_format,
        )
        assert value is not None
        return PlayersScreenPlayerFormat(value)

    def board_format(self, screen: Screen) -> PlayersScreenBoardFormat:
        value = _config_value(
            screen, 'players_board_format', _config_record(screen).players_board_format
        )
        assert value is not None
        return PlayersScreenBoardFormat(value)

    def opponent_format(self, screen: Screen) -> PlayersScreenOpponentFormat:
        value = _config_value(
            screen,
            'players_opponent_format',
            _config_record(screen).players_opponent_format,
        )
        assert value is not None
        return PlayersScreenOpponentFormat(value)

    @override
    def set_context(self, screen_set: ScreenSet) -> dict:
        screen = screen_set.screen
        return {
            'player_format': self.player_format(screen),
            'board_format': self.board_format(screen),
            'opponent_format': self.opponent_format(screen),
        }

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/players_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        return {
            'show_unpaired': self.shows_unpaired_players(screen),
            'player_format': self.player_format(screen),
            'board_format': self.board_format(screen),
            'opponent_format': self.opponent_format(screen),
            'tournament': screen.sorted_screen_sets[0].tournament,
        }

    @override
    def family_card_context(self, family: Family) -> dict:
        stored = family.stored_family
        player_format = stored.players_player_format
        board_format = stored.players_board_format
        opponent_format = stored.players_opponent_format
        assert (
            player_format is not None
            and board_format is not None
            and opponent_format is not None
        )
        return {
            'show_unpaired': stored.players_show_unpaired,
            'player_format': PlayersScreenPlayerFormat(player_format),
            'board_format': PlayersScreenBoardFormat(board_format),
            'opponent_format': PlayersScreenOpponentFormat(opponent_format),
            'tournament': family.tournament,
        }

    @override
    def family_item_range(self, family: Family) -> FamilyItemRange:
        tournament = family.tournament
        if tournament.current_round:
            if family.stored_family.players_show_unpaired:
                total = len(tournament.sorted_tournament_players)
            else:
                total = len(tournament.sorted_tournament_players_without_unpaired)
        else:
            total = len(tournament.sorted_tournament_players)
        first, last, count = _family_range_from_total(family, total)
        return FamilyItemRange(first, last, count, False, False)

    @override
    def family_screen_label(self, screen_set: ScreenSet) -> str:
        return _players_family_screen_label(screen_set)

    @override
    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict:
        header = (
            _('Team selection (by alphabetical order)')
            if is_team
            else _('Player selection (by alphabetical order)')
        )
        selection = _name_or_rank_selection_labels(is_team, header)
        selection['first_tooltip'] = (
            _('The number of the first team to select.')
            if is_team
            else _('The number of the first player to select.')
        )
        selection['last_tooltip'] = (
            _('The number of the last team to select.')
            if is_team
            else _('The number of the last player to select.')
        )
        return selection

    @staticmethod
    def _assistant_format_option(
        text: str,
        player_format: PlayersScreenPlayerFormat,
        board_format: PlayersScreenBoardFormat,
        opponent_format: PlayersScreenOpponentFormat,
    ) -> WizardOption:
        """An option of the format question of the assistant, setting the
        three formats, with an example as help."""
        examples = [player_format.example, board_format.example]
        if opponent_format != PlayersScreenOpponentFormat.NONE:
            examples.append(opponent_format.example)
        return WizardOption(
            value=(player_format, board_format, opponent_format),
            text=text,
            help=' — '.join(examples),
            summary=_('Format: {name}').format(name=text),
        )

    @override
    def assistant_questions(
        self, event: Event, accepts_input: bool
    ) -> dict[str, WizardQuestion] | None:
        if accepts_input:
            return None
        full_format = self._assistant_format_option(
            _('Full'),
            PlayersScreenPlayerFormat.NAME_RATING_TYPE_POINTS,
            PlayersScreenBoardFormat.FULL,
            PlayersScreenOpponentFormat.NAME_RATING_TYPE_POINTS,
        )
        return {
            'show_unpaired': WizardRadioQuestion(
                stage='content',
                text=_('Do you want to show the unpaired players?'),
                options=[
                    WizardOption(
                        value=True,
                        text=_('Yes'),
                        summary=_('Unpaired players shown'),
                    ),
                    WizardOption(
                        value=False,
                        text=_('No'),
                        summary=_('Unpaired players hidden'),
                    ),
                ],
                default_value=True,
                next='format',
            ),
            'format': WizardRadioQuestion(
                text=_('Which display format do you want?'),
                options=[
                    full_format,
                    self._assistant_format_option(
                        _('Intermediate'),
                        PlayersScreenPlayerFormat.NAME_RATING,
                        PlayersScreenBoardFormat.MEDIUM_2,
                        PlayersScreenOpponentFormat.NAME_RATING,
                    ),
                    self._assistant_format_option(
                        _('Minimal'),
                        PlayersScreenPlayerFormat.NAME,
                        PlayersScreenBoardFormat.MINIMAL,
                        PlayersScreenOpponentFormat.NONE,
                    ),
                ],
                default_value=full_format.value,
                next='layout',
            ),
            **self._assistant_layout_questions(
                event,
                columns_default=self.default_columns(event),
            ),
        }

    @override
    def assistant_fields(
        self, event: Event, answers: dict[str, Any], accepts_input: bool
    ) -> dict[str, Any]:
        player_format, board_format, opponent_format = answers['format']
        return {
            'players_show_unpaired': answers['show_unpaired'],
            'players_player_format': player_format.value,
            'players_board_format': board_format.value,
            'players_opponent_format': opponent_format.value,
        }


class ResultsScreenType(ScreenType):
    @staticmethod
    def static_id() -> str:
        return 'results'

    @staticmethod
    def static_name() -> str:
        return _('Last results')

    @property
    def icon_str(self) -> str:
        return 'bi-1-square'

    @property
    def tooltip_text(self) -> str:
        return _('Results screens show the last results (most recent first).')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        values: dict = {}
        try:
            values['results_limit'] = WebContext.form_data_to_int(data, 'results_limit')
        except ValueError:
            errors['results_limit'] = _('A positive integer is expected.')
        try:
            values['results_max_age'] = WebContext.form_data_to_int(
                data, 'results_max_age'
            )
        except ValueError:
            errors['results_max_age'] = _('A positive integer is expected.')
        values['results_tournament_ids'] = [
            tournament_id
            for tournament_id in WebContext.form_data_to_list_int(
                data, 'results_tournament_ids'
            )
            if tournament_id in event.tournaments_by_id
        ]
        return values

    @override
    def default_form_data(self, screen: Screen) -> dict:
        stored = screen.stored_screen
        assert stored is not None
        return {
            'results_limit': stored.results_limit,
            'results_max_age': stored.results_max_age,
            'results_tournament_ids': stored.results_tournament_ids,
        }

    @override
    def default_screen_name(self, screen: Screen) -> str:
        return tournaments_screen_name(
            screen.event,
            list(dict.fromkeys(self.tournament_ids(screen))),
            list(screen.event.tournaments_by_id),
            _('Last results'),
        )

    @property
    @override
    def families_allowed(self) -> bool:
        return False

    @property
    @override
    def content_template(self) -> str | None:
        return '/user/screen/results_content.html'

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/results_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/results_layout_form.html'

    def limit(self, screen: Screen) -> int:
        assert screen.stored_screen is not None
        columns = screen.columns
        stored_limit = _config_value(
            screen, 'results_limit', screen.stored_screen.results_limit
        )
        if not stored_limit:
            return SharlyChessConfig.default_results_screen_limit
        if stored_limit % columns > 0:
            results_limit = columns * (stored_limit // columns + 1)
            logger.info(
                f'Screen [{screen.uniq_id}]: Maximum number of results set to '
                f'[{results_limit}] to fit on [{columns}] columns.'
            )
            return results_limit
        return stored_limit

    def max_age(self, screen: Screen) -> int:
        assert screen.stored_screen is not None
        return (
            _config_value(
                screen, 'results_max_age', screen.stored_screen.results_max_age
            )
            or SharlyChessConfig.default_results_screen_max_age
        )

    def tournament_ids(self, screen: Screen) -> list[int]:
        assert screen.stored_screen is not None
        return [
            tournament_id
            for tournament_id in screen.stored_screen.results_tournament_ids
            if tournament_id in screen.event.tournaments_by_id
        ]

    def tournament_names(self, screen: Screen) -> str:
        from common.i18n.utils import normalized_key

        return ', '.join(
            sorted(
                (
                    screen.event.tournaments_by_id[tournament_id].name
                    for tournament_id in self.tournament_ids(screen)
                ),
                key=normalized_key,
            )
        )

    def _results(self, screen: Screen) -> list[Board]:
        boards: list[Board] = []
        oldest = datetime.now() - timedelta(minutes=self.max_age(screen))
        tournament_ids = self.tournament_ids(screen)
        for tournament in screen.event.tournaments:
            if tournament_ids and tournament.id not in tournament_ids:
                continue
            boards.extend(
                board
                for board in tournament.get_round_boards(tournament.current_round)
                if board.last_result_update and board.last_result_update >= oldest
            )
        boards.sort(key=lambda b: b.last_result_update or datetime.min, reverse=True)
        return boards

    def results_lists(self, screen: Screen) -> list[list[Board]]:
        results = self._results(screen)
        limit = self.limit(screen)
        column_size: int = (limit if limit else len(results)) // screen.columns
        return [
            results[i * column_size : (i + 1) * column_size]
            for i in range(screen.columns)
        ]

    @override
    def content_context(self, screen: Screen) -> dict:
        return {
            'title': screen.name,
            'results_lists': self.results_lists(screen),
            'print_tournament': len(
                self.tournament_ids(screen)
                or list(screen.event.tournaments_by_id.keys())
            )
            > 1,
        }

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/results_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return {
            'results_limit': self.limit(screen),
            'results_max_age': self.max_age(screen),
            'results_max_age_default': not _config_value(
                screen, 'results_max_age', screen.stored_screen.results_max_age
            ),
            'tournament_ids': self.tournament_ids(screen),
            'tournament_names': self.tournament_names(screen),
        }

    @override
    def depends_on_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return self.tournament_ids(screen) == [tournament.id]

    @override
    def relates_to_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        tournament_ids = self.tournament_ids(screen)
        return not tournament_ids or tournament.id in tournament_ids

    @override
    def refresh_needed(self, screen: Screen, since: datetime) -> bool:
        event = screen.event
        tournament_ids = self.tournament_ids(screen) or list(
            event.tournaments_by_id.keys()
        )
        for tournament_id in tournament_ids:
            with suppress(KeyError):
                tournament = event.tournaments_by_id[tournament_id]
                if max(tournament.last_update, tournament.last_pairing_update) > since:
                    return True
        return False


class ColumnTogglesScreenType(ScreenType, ABC):
    """A screen type whose columns can be shown or hidden one by one, with a
    checkbox each in its form."""

    # Sent with the column checkboxes, so that an absent checkbox reads as
    # unchecked only when the checkboxes were part of the form.
    ranking_columns_marker = 'ranking_columns'

    @abstractmethod
    def ranking_column_toggles(self, event: Event) -> dict[str, str]:
        """The labels of the columns that can be hidden, by toggle id."""

    @staticmethod
    def ranking_column_field(toggle_id: str) -> str:
        """The form field of the checkbox showing the column *toggle_id*."""
        return f'ranking_column_{toggle_id}'

    @staticmethod
    def ranking_column_dependency(toggle_id: str) -> str | None:
        """The column without which the column *toggle_id* is hidden (the
        other tie-breaks are only shown with the first one), ``None`` for
        none."""
        from data.columns.player_table import (
            FIRST_TIE_BREAK_TOGGLE_ID,
            OTHER_TIE_BREAKS_TOGGLE_ID,
        )

        if toggle_id == OTHER_TIE_BREAKS_TOGGLE_ID:
            return FIRST_TIE_BREAK_TOGGLE_ID
        return None

    def hidden_columns_form_value(
        self, data: dict[str, str], event: Event
    ) -> list[str]:
        """The toggle ids of the columns left unchecked in the form *data*, and
        of those that depend on them."""
        from web.controllers.base_controller import WebContext

        if self.ranking_columns_marker not in data:
            return []
        toggle_ids = list(self.ranking_column_toggles(event))
        hidden = [
            toggle_id
            for toggle_id in toggle_ids
            if not WebContext.form_data_to_bool(
                data, self.ranking_column_field(toggle_id)
            )
        ]
        return [
            toggle_id
            for toggle_id in toggle_ids
            if toggle_id in hidden
            or self.ranking_column_dependency(toggle_id) in hidden
        ]

    def column_form_data(
        self, stored: StoredScreen | StoredFamily, event: Event
    ) -> dict:
        """The column checkboxes of a stored screen or family, as form
        values."""
        return {
            self.ranking_column_field(toggle_id): (
                toggle_id not in stored.ranking_hidden_columns
            )
            for toggle_id in self.ranking_column_toggles(event)
        }

    def ranking_hidden_columns(self, screen: Screen) -> list[str]:
        return _config_value(
            screen,
            'ranking_hidden_columns',
            _config_record(screen).ranking_hidden_columns,
        )


class RankingScreenType(ColumnTogglesScreenType):
    @staticmethod
    def static_id() -> str:
        return 'ranking'

    @staticmethod
    def static_name() -> str:
        return _('Ranking')

    @property
    def icon_str(self) -> str:
        return 'bi-trophy'

    @property
    def tooltip_text(self) -> str:
        return _('Ranking screens show the players by rank.')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        values: dict = {
            'ranking_crosstable': WebContext.form_data_to_bool(
                data, 'ranking_crosstable'
            )
        }
        try:
            values['ranking_round'] = WebContext.form_data_to_int(data, 'ranking_round')
        except ValueError:
            errors['ranking_round'] = _('A positive integer is expected.')
        try:
            values['ranking_min_points'] = WebContext.form_data_to_float(
                data, 'ranking_min_points'
            )
        except ValueError:
            errors['ranking_min_points'] = _('A positive integer is expected.')
        try:
            values['ranking_max_points'] = WebContext.form_data_to_float(
                data, 'ranking_max_points'
            )
        except ValueError:
            errors['ranking_max_points'] = _('A positive integer is expected.')
        values['ranking_hidden_columns'] = self.hidden_columns_form_value(data, event)
        return values

    @override
    def default_form_data(self, screen: Screen) -> dict:
        stored = screen.stored_screen
        assert stored is not None
        return self._ranking_form_data(stored, screen.event)

    @override
    def default_family_form_data(self, family: Family) -> dict:
        return self._ranking_form_data(family.stored_family, family.event)

    def _ranking_form_data(
        self, stored: StoredScreen | StoredFamily, event: Event
    ) -> dict:
        return {
            'ranking_crosstable': stored.ranking_crosstable,
            'ranking_round': stored.ranking_round,
            'ranking_min_points': stored.ranking_min_points,
            'ranking_max_points': stored.ranking_max_points,
        } | self.column_form_data(stored, event)

    @override
    def create_form_data(self, event: Event) -> dict:
        return {'ranking_crosstable': False}

    @override
    def ranking_column_toggles(self, event: Event) -> dict[str, str]:
        """The labels of the columns that can be hidden, by toggle id. Team
        standings only have tie-break columns to hide."""
        from data.columns.column import ColumnUsage
        from data.columns.handlers import PlayerColumnHandler
        from data.columns.player_table import tie_break_toggle_labels

        if event.is_team_event:
            return tie_break_toggle_labels()
        return PlayerColumnHandler(
            event, ColumnUsage.SCREEN
        ).get_ranking_column_toggles()

    @override
    def default_family_screen_name(self, screen: Screen) -> str:
        return screen.sorted_screen_sets[0].name_for_ranking

    @property
    @override
    def set_template(self) -> str | None:
        return '/user/screen/sets/ranking_set.html'

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/ranking_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/ranking_layout_form.html'

    @override
    def type_str(self, screen: Screen) -> str:
        return _('Crosstable') if self.ranking_crosstable(screen) else _('Ranking')

    @override
    def family_type_str(self, family: Family) -> str:
        return (
            _('Crosstable') if family.stored_family.ranking_crosstable else _('Ranking')
        )

    def ranking_crosstable(self, screen: Screen) -> bool:
        return _config_record(screen).ranking_crosstable

    def ranking_round(self, screen: Screen) -> int | None:
        return _config_record(screen).ranking_round

    def ranking_min_points(self, screen: Screen) -> float | None:
        return _config_value(
            screen, 'ranking_min_points', _config_record(screen).ranking_min_points
        )

    def ranking_max_points(self, screen: Screen) -> float | None:
        return _config_value(
            screen, 'ranking_max_points', _config_record(screen).ranking_max_points
        )

    @override
    def build_columns(
        self, screen: Screen, tournament: Tournament, event: Event, client: Client
    ) -> list[TournamentPlayerTableColumn] | list[BoardColumn] | None:
        from data.columns.handlers import PlayerColumnHandler
        from data.columns.column import ColumnUsage

        ranking_round = tournament.ranking.correct_round(self.ranking_round(screen))
        tournament.compute_tournament_player_ranks(after_round=ranking_round)
        column_handler = PlayerColumnHandler(event, ColumnUsage.SCREEN)
        hidden = self.ranking_hidden_columns(screen)
        if self.ranking_crosstable(screen):
            return column_handler.get_player_crosstable_columns(
                tournament, ranking_round, hidden
            )
        return column_handler.get_player_ranking_columns(tournament, hidden)

    @override
    def set_refresh_needed(self, screen_set: ScreenSet, since: datetime) -> bool:
        return (
            super().set_refresh_needed(screen_set, since)
            or screen_set.tournament.last_pairing_update > since
        )

    @override
    def set_context(self, screen_set: ScreenSet) -> dict:
        from data.columns.player_table import tie_break_toggle_id

        hidden = self.ranking_hidden_columns(screen_set.screen)
        team_tie_break_count = sum(
            tie_break.supports_team_mode
            for tie_break in screen_set.tournament.tie_breaks
        )
        return {
            'ranking_round': screen_set.tournament.ranking.correct_round(
                self.ranking_round(screen_set.screen)
            ),
            'shown_team_tie_break_indexes': [
                index
                for index in range(team_tie_break_count)
                if tie_break_toggle_id(index) not in hidden
            ],
        }

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/ranking_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        return self._card_context(
            self.ranking_round(screen),
            self.ranking_min_points(screen),
            self.ranking_max_points(screen),
        )

    @override
    def family_card_context(self, family: Family) -> dict:
        stored = family.stored_family
        return self._card_context(
            stored.ranking_round,
            _family_config_value(
                family, 'ranking_min_points', stored.ranking_min_points
            ),
            _family_config_value(
                family, 'ranking_max_points', stored.ranking_max_points
            ),
            # A family generates several ranking screens; the round is not
            # shown on the family card (only on each screen).
            hide_round=True,
        )

    @staticmethod
    def _card_context(
        ranking_round: int | None,
        min_points: float | None,
        max_points: float | None,
        hide_round: bool = False,
    ) -> dict:
        return {
            'ranking_round': ranking_round,
            'ranking_min_points': min_points,
            'ranking_max_points': max_points,
            'hide_round': hide_round,
        }

    @override
    def family_item_range(self, family: Family) -> FamilyItemRange:
        tournament = family.tournament
        stored = family.stored_family
        ranking_round = tournament.ranking.correct_round(stored.ranking_round)
        min_points = _family_config_value(
            family, 'ranking_min_points', stored.ranking_min_points
        )
        max_points = _family_config_value(
            family, 'ranking_max_points', stored.ranking_max_points
        )
        if tournament.is_team_tournament:
            from utils.enum import ScoreType

            score_type = (
                tournament.primary_score
                if tournament.pairing_system.paired_by_team
                else ScoreType.GAME_POINTS
            )
            total = len(
                [
                    row
                    for row in tournament.team_standings(after_round=ranking_round)
                    if not row.team.is_excluded_from_standings
                    and (min_points is None or row.score(score_type) >= min_points)
                    and (max_points is None or row.score(score_type) <= max_points)
                ]
            )
        else:
            tournament.compute_tournament_player_ranks(after_round=ranking_round)
            total = len(
                [
                    player
                    for player in tournament.tournament_players_by_rank.values()
                    if not player.is_excluded_from_standings
                    and (min_points is None or (player.points or 0) >= min_points)
                    and (max_points is None or (player.points or 0) <= max_points)
                ]
            )
        first, last, count = _family_range_from_total(family, total)
        return FamilyItemRange(first, last, count, False, False)

    @override
    def family_screen_label(self, screen_set: ScreenSet) -> str:
        if screen_set.tournament.is_team_tournament:
            first_standing = screen_set.first_team_standing
            last_standing = screen_set.last_team_standing
            if first_standing is not None and last_standing is not None:
                return _('Teams from #%(first)d to #%(last)d') % {
                    'first': first_standing.rank,
                    'last': last_standing.rank,
                }
            return _('Teams (none now)')
        first_player = screen_set.first_tournament_player_by_rank
        last_player = screen_set.last_tournament_player_by_rank
        if first_player is not None and last_player is not None:
            return _('Players from #%(first)d to #%(last)d') % {
                'first': first_player.rank,
                'last': last_player.rank,
            }
        return _('Players (none now)')

    @override
    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict:
        return _rank_selection_labels(is_team)

    @override
    def range_bounds(
        self, screen_set: ScreenSet, abbreviated: bool = False
    ) -> tuple[str, str]:
        dash = '-'
        if screen_set.tournament.is_team_tournament:
            first_standing = screen_set.first_team_standing
            last_standing = screen_set.last_team_standing
            return (
                str(first_standing.rank) if first_standing is not None else dash,
                str(last_standing.rank) if last_standing is not None else dash,
            )
        first = screen_set.first_tournament_player_by_rank
        last = screen_set.last_tournament_player_by_rank
        return (
            str(first.rank) if first else dash,
            str(last.rank) if last else dash,
        )

    @override
    def assistant_questions(
        self, event: Event, accepts_input: bool
    ) -> dict[str, WizardQuestion] | None:
        if accepts_input:
            return None
        grid_type = RoundRobinGridScreenType()
        grid_tournaments = grid_type.assistant_tournaments(event)
        options = [
            WizardOption(
                value='ranking',
                text=_('The ranking'),
                help=_('The players by rank, with their points and tie-breaks.'),
                next='layout',
            ),
            WizardOption(
                value='crosstable',
                text=_('The cross-table'),
                help=_(
                    'The ranking, with the result of every game against each opponent.'
                ),
                next='layout',
            ),
        ]
        grid_questions: dict[str, WizardQuestion] = {}
        if grid_tournaments:
            # The grid is a screen type of its own, offered here as it shows
            # the standings of the round robins. A grid never runs over
            # several pages.
            options.append(
                WizardOption(
                    value='grid',
                    text=_('The round-robin grid'),
                    help=_('Every player against every other, for the round robins.'),
                    next='grid_layout',
                )
            )
            grid_questions = {
                **self._assistant_tournament_layout_questions(
                    grid_tournaments,
                    after='grid_order',
                    prefix='grid_',
                    pageable=False,
                ),
                'grid_order': WizardRadioQuestion(
                    text=_('In which order?'),
                    options=[
                        WizardOption(
                            value=False,
                            text=_('By pairing number'),
                            help=_(
                                'Every player keeps their row all through the tournament.'
                            ),
                            summary=_('Ordered by pairing number'),
                        ),
                        WizardOption(
                            value=True,
                            text=_('By rank'),
                            help=_('The leaders at the top.'),
                            summary=_('Ordered by rank'),
                        ),
                    ],
                    default_value=False,
                    next='timer',
                ),
            }
        return {
            'ranking_kind': WizardRadioQuestion(
                stage='content',
                text=_('What do you want to show?'),
                options=options,
                default_value='ranking',
            ),
            **grid_questions,
            **self._assistant_layout_questions(event),
        }

    @override
    def assistant_covered_type_ids(self, event: Event) -> list[str]:
        if RoundRobinGridScreenType().assistant_tournaments(event):
            return [self.id, RoundRobinGridScreenType.static_id()]
        return [self.id]

    @override
    def assistant_layout(
        self, event: Event, answers: dict[str, Any], accepts_input: bool
    ) -> AssistantLayout:
        kind = answers.get('ranking_kind')
        if kind == 'grid':
            grid_type = RoundRobinGridScreenType()
            layout, tournament_ids, nav = self._read_assistant_layout(
                answers, grid_type.assistant_tournaments(event), prefix='grid_'
            )
            return AssistantLayout(
                kind=layout,
                tournament_ids=tournament_ids,
                nav=nav,
                screen_type=grid_type,
                fields={
                    'round_robin_grid_by_rank': bool(answers.get('grid_order')),
                    'round_robin_grid_players': False,
                },
                item_name=_('Round-robin grid'),
                group_name=_('Round-robin grids'),
            )
        layout_read = super().assistant_layout(event, answers, accepts_input)
        if kind == 'crosstable':
            layout_read.item_name = _('Cross-table')
        return layout_read

    @override
    def assistant_fields(
        self, event: Event, answers: dict[str, Any], accepts_input: bool
    ) -> dict[str, Any]:
        return {'ranking_crosstable': answers.get('ranking_kind') == 'crosstable'}


class RoundRobinGridScreenType(ColumnTogglesScreenType):
    """Every player of a round robin against every other, or every team: the
    results of the games played, and the rounds of those still to come."""

    @staticmethod
    def static_id() -> str:
        return 'round-robin-grid'

    @staticmethod
    def static_name() -> str:
        return _('Round-robin grid')

    @property
    def icon_str(self) -> str:
        return 'bi-grid-3x3'

    @property
    def tooltip_text(self) -> str:
        return _(
            'Round-robin grid screens show every player of a round robin '
            'against every other, with the results and the rounds still to play.'
        )

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        return {
            'round_robin_grid_by_rank': WebContext.form_data_to_bool(
                data, 'round_robin_grid_by_rank'
            ),
            'round_robin_grid_players': event.is_team_event
            and WebContext.form_data_to_bool(data, 'round_robin_grid_players'),
            'ranking_hidden_columns': self.hidden_columns_form_value(data, event),
        } | self.input_form_values(data)

    @override
    def default_form_data(self, screen: Screen) -> dict:
        stored = screen.stored_screen
        assert stored is not None
        return (
            {
                'round_robin_grid_by_rank': stored.round_robin_grid_by_rank,
                'round_robin_grid_players': stored.round_robin_grid_players,
            }
            | self.column_form_data(stored, screen.event)
            | self.input_defaults(stored)
        )

    @override
    def create_form_data(self, event: Event) -> dict:
        return {'round_robin_grid_by_rank': False, 'round_robin_grid_players': False}

    @override
    def ranking_column_toggles(self, event: Event) -> dict[str, str]:
        """The labels of the columns that can be hidden, by toggle id. A team
        grid detailed by player can hide the table column too, and has no rank
        column; otherwise only tie-break columns."""
        from data.columns.column import ColumnUsage
        from data.columns.handlers import PlayerColumnHandler
        from data.columns.player_table import (
            grid_table_number_toggle,
            tie_break_toggle_labels,
        )

        if event.is_team_event:
            return dict((grid_table_number_toggle(),)) | tie_break_toggle_labels()
        return PlayerColumnHandler(
            event, ColumnUsage.SCREEN
        ).get_round_robin_grid_column_toggles()

    @override
    def hidden_columns_form_value(
        self, data: dict[str, str], event: Event
    ) -> list[str]:
        """The rank is not chosen with its checkbox, always disabled: it is
        hidden when the grid is ordered by rank, and shown otherwise."""
        from data.columns.player_table import GRID_RANK_TOGGLE
        from web.controllers.base_controller import WebContext

        if self.ranking_columns_marker not in data:
            return []
        hidden = [
            toggle_id
            for toggle_id in super().hidden_columns_form_value(data, event)
            if toggle_id != GRID_RANK_TOGGLE
        ]
        if GRID_RANK_TOGGLE in self.ranking_column_toggles(
            event
        ) and WebContext.form_data_to_bool(data, 'round_robin_grid_by_rank'):
            hidden.append(GRID_RANK_TOGGLE)
        return hidden

    @property
    @override
    def families_allowed(self) -> bool:
        return False

    @property
    @override
    def multi_column_allowed(self) -> bool:
        return False

    @property
    @override
    def allows_result_input(self) -> bool:
        return True

    @override
    def shows_tournament(self, tournament: Tournament) -> bool:
        from data.pairings.round_robin_grid import round_robin_engine

        return round_robin_engine(tournament) is not None

    @property
    @override
    def no_tournament_reason(self) -> str:
        return _('These screens show round-robin tournaments only.')

    @property
    @override
    def set_template(self) -> str | None:
        return '/user/screen/sets/round_robin_grid_set.html'

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/round_robin_grid_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/round_robin_grid_layout_form.html'

    @override
    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict | None:
        return None

    @override
    def numbers_str(self, screen_set: ScreenSet) -> str:
        if screen_set.tournament.is_team_tournament:
            return _('All the teams')
        return _('All the players')

    def by_rank(self, screen: Screen) -> bool:
        """Whether the grid orders its members by rank rather than by pairing
        number."""
        stored = screen.stored_screen
        return stored is not None and bool(
            _config_value(
                screen, 'round_robin_grid_by_rank', stored.round_robin_grid_by_rank
            )
        )

    def grid_hidden_columns(self, screen: Screen) -> list[str]:
        """The toggle ids of the columns hidden on the grid: the rank is
        hidden when the members are ordered by rank, their row telling it
        already, and shown otherwise."""
        from data.columns.player_table import GRID_RANK_TOGGLE

        hidden = [
            toggle_id
            for toggle_id in self.ranking_hidden_columns(screen)
            if toggle_id != GRID_RANK_TOGGLE
        ]
        return [*hidden, GRID_RANK_TOGGLE] if self.by_rank(screen) else hidden

    def by_player(self, screen: Screen) -> bool:
        """Whether a team grid shows a row per player rather than per team."""
        stored = screen.stored_screen
        return stored is not None and stored.round_robin_grid_players

    def member_order(self, screen: Screen, tournament: Tournament) -> list[int]:
        """The ids of the players, or teams, of *tournament* in the order of
        the grid."""
        from data.pairings.round_robin_grid import members_by_pairing_number

        ranking_round = tournament.ranking.correct_round()
        if tournament.is_team_tournament:
            members = [team.id for team in tournament.teams]
            ordered = (
                [
                    row.team.id
                    for row in tournament.team_standings(after_round=ranking_round)
                ]
                if self.by_rank(screen)
                else members_by_pairing_number(tournament)
            )
        else:
            # A round robin is played between seats: a player and the
            # replacements who took their seat in turn share one row.
            members = tournament.seat_ids
            if self.by_rank(screen):
                ordered = []
                for tournament_player in tournament.compute_tournament_player_ranks(
                    after_round=ranking_round
                ).values():
                    seat = tournament.seat_of(tournament_player.id)
                    if seat not in ordered:
                        ordered.append(seat)
            else:
                ordered = members_by_pairing_number(tournament)
        return [member for member in ordered if member in members] + [
            member for member in members if member not in ordered
        ]

    @override
    def build_columns(
        self, screen: Screen, tournament: Tournament, event: Event, client: Client
    ) -> list[TournamentPlayerTableColumn] | list[BoardColumn] | None:
        from data.columns.column import ColumnUsage
        from data.columns.handlers import PlayerColumnHandler
        from data.pairings.round_robin_grid import player_grid

        tournament.set_for_round()
        tournament.compute_tournament_player_ranks(
            after_round=tournament.ranking.correct_round()
        )
        if tournament.is_team_tournament:
            return None
        cells = player_grid(
            tournament, lambda round_: not tournament.hides_round_results(round_)
        )
        return PlayerColumnHandler(
            event, ColumnUsage.SCREEN
        ).get_player_round_robin_grid_columns(
            tournament,
            self.member_order(screen, tournament),
            cells,
            self.grid_hidden_columns(screen),
            accepts_input=screen.accepts_input,
        )

    @override
    def set_refresh_needed(self, screen_set: ScreenSet, since: datetime) -> bool:
        return (
            super().set_refresh_needed(screen_set, since)
            or screen_set.tournament.last_pairing_update > since
        )

    @override
    def set_context(self, screen_set: ScreenSet) -> dict:
        from data.columns.player_table import GRID_TABLE_NUMBER_TOGGLE
        from data.columns.player_table import tie_break_toggle_id
        from data.columns.player_table import grid_encounters_markup as drawn
        from data.pairings.round_robin_grid import team_grid, team_player_grid

        screen = screen_set.screen
        tournament = screen_set.tournament
        order = self.member_order(screen, tournament)
        stored_screen_set = screen_set.stored_screen_set
        title = (
            stored_screen_set.name
            if stored_screen_set is not None and stored_screen_set.name
            else tournament.name
        )
        input_boards: dict[int, Board] = {}
        if screen.accepts_input and not tournament.is_fake:
            for board in tournament.get_round_boards(tournament.current_round):
                for tournament_player in (
                    board.optional_white_tournament_player,
                    board.black_tournament_player,
                ):
                    if tournament_player is not None:
                        input_boards[tournament_player.id] = board
        if not tournament.is_team_tournament:
            return {
                'title': title,
                'input_boards': input_boards,
                'players': [
                    tournament.tournament_players_by_id[player_id]
                    for player_id in order
                ],
            }
        ranking_round = tournament.ranking.correct_round()
        teams_by_id = {team.id: team for team in tournament.teams}
        if self.by_player(screen):
            player_rows, player_cells = team_player_grid(
                tournament,
                [teams_by_id[team_id] for team_id in order],
                lambda round_: not tournament.hides_round_results(round_),
            )
            return {
                'title': title,
                'input_boards': input_boards,
                'show_table_number': GRID_TABLE_NUMBER_TOGGLE
                not in self.ranking_hidden_columns(screen),
                'player_rows': [
                    {
                        'row': row,
                        'cells': [
                            None
                            if opponent.team.id == row.team.id
                            else drawn(
                                player_cells[row.tournament_player.id][
                                    opponent.tournament_player.id
                                ],
                                tournament.current_round,
                            )
                            for opponent in player_rows
                        ],
                    }
                    for row in player_rows
                ],
                'opponents': player_rows,
            }
        cells = team_grid(
            tournament, lambda round_: not tournament.hides_round_results(round_)
        )
        standings_by_team_id = {
            row.team.id: row
            for row in tournament.team_standings(after_round=ranking_round)
        }
        hidden = self.ranking_hidden_columns(screen)
        team_tie_breaks = tournament.team_tie_breaks
        return {
            'title': title,
            'rows': [
                {
                    'number': number,
                    'team': teams_by_id[team_id],
                    'standing': standings_by_team_id.get(team_id),
                    'cells': [
                        None
                        if opponent_id == team_id
                        else drawn(
                            cells[team_id][opponent_id], tournament.current_round
                        )
                        for opponent_id in order
                    ],
                }
                for number, team_id in enumerate(order, 1)
            ],
            'primary_is_mp': (
                tournament.pairing_system.paired_by_team
                and tournament.primary_score == ScoreType.MATCH_POINTS
            ),
            'team_tie_breaks': team_tie_breaks,
            'show_rank': not self.by_rank(screen),
            'shown_team_tie_break_indexes': [
                index
                for index in range(len(team_tie_breaks))
                if tie_break_toggle_id(index) not in hidden
            ],
        }

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/round_robin_grid_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        return {'by_rank': self.by_rank(screen), 'by_player': self.by_player(screen)}


class ChampionshipRankingScreenType(ColumnTogglesScreenType):
    """A ranking of a championship the event is part of: the general one, or
    that of a category."""

    FORM_FIELD = 'championship_ranking'

    CATEGORY_TOGGLE = 'category'
    GENDER_TOGGLE = 'gender'
    BIRTH_YEAR_TOGGLE = 'birth-year'
    FEDERATION_TOGGLE = 'federation'
    CLUB_TOGGLE = 'club'
    OTHER_CRITERIA_TOGGLE = 'other-criteria'
    STAGES_TOGGLE = 'stages'
    PLAYER_TOGGLES = (CATEGORY_TOGGLE, GENDER_TOGGLE, BIRTH_YEAR_TOGGLE, CLUB_TOGGLE)

    @staticmethod
    def static_id() -> str:
        return 'championship-ranking'

    @staticmethod
    def static_name() -> str:
        return _('Championship ranking')

    @property
    def icon_str(self) -> str:
        return 'bi-award'

    @property
    def tooltip_text(self) -> str:
        return _(
            'Championship ranking screens show the ranking of a championship '
            'the event is part of.'
        )

    @override
    def creation_obstacle(self, event: Event) -> str | None:
        from data.championship.shown_standings import ShownChampionship

        if ShownChampionship.all_including(event.uniq_id):
            return None
        return _('This event is not part of any championship.')

    @property
    @override
    def single_page_label(self) -> str:
        return _('The ranking on one page')

    @property
    @override
    def paged_label(self) -> str:
        return _('The ranking over several pages')

    @staticmethod
    def _championship(record: StoredScreen | StoredFamily) -> ShownChampionship:
        from data.championship.shown_standings import ShownChampionship

        assert record.championship_uniq_id is not None
        return ShownChampionship(record.championship_uniq_id)

    @classmethod
    def _standings(
        cls, record: StoredScreen | StoredFamily, event: Event
    ) -> ChampionshipStandings | None:
        """The ranking shown on a screen of *event*, ``None`` when it is not
        there or when the event does not count for the championship."""
        championship = cls._championship(record)
        if event.uniq_id not in championship.event_uniq_ids:
            return None
        return championship.standings(record.championship_category_id)

    @staticmethod
    def _ranking_name(championship: ShownChampionship, category_id: int | None) -> str:
        """The name of one of the rankings of *championship*."""
        if category_id is None:
            return _('General ranking')
        return championship.category_names.get(category_id) or _('Unknown category')

    @classmethod
    def _subject(cls, record: StoredScreen | StoredFamily) -> str:
        championship = cls._championship(record)
        if record.championship_category_id is None:
            return championship.name
        ranking_name = cls._ranking_name(championship, record.championship_category_id)
        return f'{championship.name} ({ranking_name})'

    @staticmethod
    def _form_value(championship_uniq_id: str, category_id: int | None) -> str:
        return f'{championship_uniq_id}|{"" if category_id is None else category_id}'

    def ranking_options(self, event: Event, selected: str | None) -> dict[str, str]:
        """The rankings a screen of *event* can show, by form value, with the
        one *selected* even when it is not there any more."""
        from data.championship.shown_standings import ShownChampionship

        options = {
            self._form_value(championship.uniq_id, category_id): (
                f'{championship.name} - {self._ranking_name(championship, category_id)}'
            )
            for championship in ShownChampionship.all_including(event.uniq_id)
            for category_id in (None, *championship.category_names)
        }
        if selected and selected not in options:
            with suppress(ValueError):
                uniq_id, category_id = self._parse_form_value(selected)
                championship = ShownChampionship(uniq_id)
                options[selected] = (
                    f'{championship.name} - '
                    f'{self._ranking_name(championship, category_id)}'
                )
        return options

    @staticmethod
    def _parse_form_value(value: str) -> tuple[str, int | None]:
        """The championship and the category of a form value. Raises
        ``ValueError`` when it is not one."""
        from data.championship.championship_loader import ChampionshipLoader

        uniq_id, separator, category_id = value.partition('|')
        if not separator or not uniq_id:
            raise ValueError(value)
        if uniq_id != ChampionshipLoader.format_uniq_id(uniq_id):
            raise ValueError(value)
        return uniq_id, int(category_id) if category_id else None

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        values: dict = {
            'ranking_hidden_columns': self.hidden_columns_form_value(data, event)
        }
        try:
            uniq_id, category_id = self._parse_form_value(
                data.get(self.FORM_FIELD) or ''
            )
        except ValueError:
            errors[self.FORM_FIELD] = _('Please choose the ranking.')
        else:
            values['championship_uniq_id'] = uniq_id
            values['championship_category_id'] = category_id
        return values

    def _form_data(self, record: StoredScreen | StoredFamily, event: Event) -> dict:
        assert record.championship_uniq_id is not None
        return {
            self.FORM_FIELD: self._form_value(
                record.championship_uniq_id, record.championship_category_id
            )
        } | self.column_form_data(record, event)

    @override
    def default_form_data(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return self._form_data(screen.stored_screen, screen.event)

    @override
    def default_family_form_data(self, family: Family) -> dict:
        return self._form_data(family.stored_family, family.event)

    @override
    def create_form_data(self, event: Event) -> dict:
        toggles = self.ranking_column_toggles(event)
        return {
            self.FORM_FIELD: next(iter(self.ranking_options(event, None)), None)
        } | {
            self.ranking_column_field(toggle_id): (
                toggle_id not in (self.GENDER_TOGGLE, self.BIRTH_YEAR_TOGGLE)
            )
            for toggle_id in toggles
        }

    @override
    def ranking_column_toggles(self, event: Event) -> dict[str, str]:
        """The labels of the columns that can be hidden, by toggle id. The
        championships of team events rank teams, which have neither the
        category, the gender, the year of birth nor the club."""
        toggles = {
            self.CATEGORY_TOGGLE: _('Category'),
            self.GENDER_TOGGLE: _('Gender'),
            self.BIRTH_YEAR_TOGGLE: _('Year of birth'),
            self.FEDERATION_TOGGLE: _('Federation'),
            self.CLUB_TOGGLE: _('Club'),
            self.OTHER_CRITERIA_TOGGLE: _('Criteria after the first'),
            self.STAGES_TOGGLE: _('Stages'),
        }
        if event.is_team_event:
            for toggle_id in self.PLAYER_TOGGLES:
                del toggles[toggle_id]
        return toggles

    @override
    def default_screen_name(self, screen: Screen) -> str:
        return self._subject(_config_record(screen))

    @override
    def screen_subject(self, screen: Screen) -> str | None:
        return self._subject(_config_record(screen))

    @override
    def family_subject(self, family: Family) -> str:
        return self._subject(family.stored_family)

    @override
    def family_subject_label(self, family: Family) -> str:
        return _('Championship: {championship}').format(
            championship=self.family_subject(family)
        )

    @property
    @override
    def shows_fake_data(self) -> bool:
        return False

    @property
    @override
    def content_template(self) -> str | None:
        return '/user/screen/championship_ranking_content.html'

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/championship_ranking_form.html'

    @property
    @override
    def multiple_edit_form_template(self) -> str | None:
        # The ranking of each screen is its own.
        return None

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/championship_ranking_layout_form.html'

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/championship_ranking_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        return self._card_context(_config_record(screen), screen.event)

    @override
    def family_card_context(self, family: Family) -> dict:
        return self._card_context(family.stored_family, family.event)

    def _card_context(self, record: StoredScreen | StoredFamily, event: Event) -> dict:
        championship = self._championship(record)
        return {
            'championship_name': championship.name,
            'ranking_name': self._ranking_name(
                championship, record.championship_category_id
            ),
            'available': self._standings(record, event) is not None,
            'event_left': (
                championship.exists and event.uniq_id not in championship.event_uniq_ids
            ),
        }

    def _rows(self, screen: Screen) -> list[dict[str, Any]]:
        """The lines of the ranking shown by *screen*, a page of a family or
        the whole ranking."""
        standings = self._standings(_config_record(screen), screen.event)
        if standings is None:
            return []
        family = screen.family
        if family is None or screen.family_part is None:
            return standings.rows
        if not family.calculated_number:
            return []
        first = (
            family.calculated_first
            - 1
            + (screen.family_part - 1) * family.calculated_number
        )
        return standings.rows[
            first : min(first + family.calculated_number, family.calculated_last)
        ]

    @staticmethod
    def _split_in_columns(
        rows: list[dict[str, Any]], columns: int
    ) -> list[list[dict[str, Any]]]:
        """*rows* over *columns* columns, the first ones taking one more line
        when they do not share out evenly."""
        quotient, remainder = divmod(len(rows), columns)
        lists = []
        start = 0
        for index in range(columns):
            end = start + quotient + (index < remainder)
            lists.append(rows[start:end])
            start = end
        return lists

    def _title(self, screen: Screen) -> str:
        """The name given to the screen or else that of the championship."""
        from data.screens.screen_set import format_range

        record = _config_record(screen)
        if not record.name:
            return self._championship(record).name
        if screen.family is None:
            return record.name
        first, last = self.page_bounds(screen)
        return (
            record.name.replace('%t', self._subject(record))
            .replace('%r', format_range(first, last))
            .replace('%f', first)
            .replace('%l', last)
        )

    @override
    def content_context(self, screen: Screen) -> dict:
        from data.championship.standings import format_score

        record = _config_record(screen)
        championship = self._championship(record)
        championship.followed_by(screen.event.uniq_id)
        standings = self._standings(record, screen.event)
        hidden = self.ranking_hidden_columns(screen)
        is_team = standings is not None and standings.is_team
        rule_headers = standings.rule_headers if standings is not None else []
        if self.OTHER_CRITERIA_TOGGLE in hidden:
            rule_headers = rule_headers[:1]
        return {
            'title': self._title(screen),
            'details': (
                self._ranking_name(championship, record.championship_category_id)
                if standings is not None
                else ''
            ),
            'available': standings is not None,
            'is_team': is_team,
            'rule_headers': rule_headers,
            'shown_columns': {
                column
                for column in (
                    *(() if is_team else self.PLAYER_TOGGLES),
                    self.FEDERATION_TOGGLE,
                    self.STAGES_TOGGLE,
                )
                if column not in hidden
            },
            'format_score': format_score,
            'rows_lists': self._split_in_columns(self._rows(screen), screen.columns),
        }

    @override
    def page_bounds(self, screen: Screen, abbreviated: bool = False) -> tuple[str, str]:
        rows = self._rows(screen)
        if not rows:
            return '-', '-'
        return str(rows[0]['rank']), str(rows[-1]['rank'])

    @override
    def page_label(self, screen: Screen) -> str:
        rows = self._rows(screen)
        is_team = self._championship(_config_record(screen)).is_team
        if not rows:
            return _('Teams (none now)') if is_team else _('Players (none now)')
        bounds = {'first': rows[0]['rank'], 'last': rows[-1]['rank']}
        if is_team:
            return _('Teams from #%(first)d to #%(last)d') % bounds
        return _('Players from #%(first)d to #%(last)d') % bounds

    @override
    def family_item_range(self, family: Family) -> FamilyItemRange:
        standings = self._standings(family.stored_family, family.event)
        first, last, count = _family_range_from_total(
            family, len(standings.rows) if standings is not None else 0
        )
        return FamilyItemRange(first, last, count, False, False)

    @override
    def family_number_strings(self, family: Family) -> tuple[dict[str, str], int]:
        return _competitor_number_strings(
            self._championship(family.stored_family).is_team
        ), 0

    @override
    def selection_labels(self, is_team: bool, is_team_matches: bool) -> dict:
        return _rank_selection_labels(is_team)

    @override
    def refresh_needed(self, screen: Screen, since: datetime) -> bool:
        championship = self._championship(_config_record(screen))
        championship.followed_by(screen.event.uniq_id)
        return championship.changed_at > since

    @override
    def depends_on_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False

    @override
    def relates_to_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False


class ImageScreenType(ScreenType):
    @staticmethod
    def static_id() -> str:
        return 'image'

    @staticmethod
    def static_name() -> str:
        return _('Image')

    @property
    def icon_str(self) -> str:
        return 'bi-image'

    @property
    @override
    def font_size_adjustable(self) -> bool:
        # An image screen shows no text.
        return False

    @property
    def tooltip_text(self) -> str:
        return _('Image screens show an image (local or remote).')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        # An uploaded image (base64 data URI in ``background_image_upload``)
        # takes precedence over a typed URL. The value's format/size is
        # validated web-side (network I/O for URLs) once the controller sees it,
        # which is also where the colour of an image is read for the form.
        uploaded = WebContext.form_data_to_str(data, 'background_image_upload', '')
        url = WebContext.form_data_to_str(data, 'background_image', '')
        values: dict = {
            'background_image': uploaded or url,
            'background_blurred': WebContext.form_data_to_bool(
                data, 'background_blurred'
            ),
        }
        # A blurred background makes no use of a colour, and the form disables
        # the fields of the colour, which are then not submitted at all.
        if not WebContext.form_data_to_bool(data, 'background_color_checkbox'):
            field = 'background_color'
            try:
                values['background_color'] = WebContext.form_data_to_rgb(data, field)
            except ValueError:
                errors[field] = _(
                    'Invalid colour [{color}] ([#RRGGBB] expected).'
                ).format(color={data[field]})
        return values

    @override
    def default_form_data(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        stored_image = screen.stored_screen.background_image or ''
        is_upload = stored_image.startswith('data:')
        return {
            # Keep an uploaded image in the hidden upload field so the URL box
            # stays clean; a plain URL stays in the URL box.
            'background_image': '' if is_upload else stored_image,
            'background_image_upload': stored_image if is_upload else '',
            'background_color': screen.background_color,
            'background_blurred': screen.stored_screen.background_blurred,
        }

    @override
    def create_form_data(self, event: Event) -> dict:
        return {'background_blurred': False}

    @override
    def default_screen_name(self, screen: Screen) -> str:
        return _('Image')

    @property
    @override
    def families_allowed(self) -> bool:
        return False

    @property
    @override
    def content_template(self) -> str | None:
        return '/user/screen/image_content.html'

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/image_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/image_layout_form.html'

    @property
    @override
    def multiple_edit_form_template(self) -> str | None:
        # The image of each screen is its own.
        return None

    @property
    @override
    def has_config_fields(self) -> bool:
        return False

    @property
    @override
    def card_config_template(self) -> str | None:
        return None

    @property
    @override
    def shows_copyright(self) -> bool:
        return False

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/image_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return {
            'image': screen.stored_screen.background_image,
            'css_image': screen.background_css_image,
            'background_color': screen.background_color,
            'background_color_default': not screen.stored_screen.background_color,
            'background_blurred': screen.stored_screen.background_blurred,
        }

    @override
    def refresh_needed(self, screen: Screen, since: datetime) -> bool:
        return False

    @override
    def depends_on_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False

    @override
    def relates_to_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False


class SliderScreenType(ScreenType):
    @staticmethod
    def static_id() -> str:
        return 'slider'

    @staticmethod
    def static_name() -> str:
        return _('Slider')

    @property
    def icon_str(self) -> str:
        return 'bi-images'

    @property
    @override
    def font_size_adjustable(self) -> bool:
        # A slider screen shows no text.
        return False

    @property
    def tooltip_text(self) -> str:
        return _('Slider screens show a series of images one after the other.')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        from web.controllers.base_controller import WebContext

        field = 'slider_id'
        slider_id = WebContext.form_data_to_str(data, field)
        slider = SliderLibrary.find(slider_id)
        if not slider_id:
            errors[field] = _('Please choose a slider.')
        elif slider is None:
            errors[field] = _('Slider [{id}] not found.').format(id=slider_id)
        if slider and not data.keys() & slider.settings.fields.keys():
            # No settings are given: those of the slider.
            return {field: slider_id} | slider.settings.fields
        return {field: slider_id} | self.read_settings(data, errors)

    @staticmethod
    def read_settings(data: dict[str, str], errors: dict[str, str]) -> dict[str, Any]:
        """How the form *data* of a slider screen, or of a slider, has the
        images shown (see ``SliderSettings.fields``)."""
        from web.controllers.base_controller import WebContext

        values: dict[str, Any] = {}
        for number, minimum, maximum, default in (
            (
                'slider_delay',
                SliderSettings.MIN_DELAY,
                SliderSettings.MAX_DELAY,
                SliderSettings.DEFAULT_DELAY,
            ),
            ('slider_rows', 1, SliderSettings.MAX_CELLS, 1),
            ('slider_columns', 1, SliderSettings.MAX_CELLS, 1),
        ):
            values[number] = WebContext.read_int_field(
                data,
                number,
                errors,
                empty_value=default,
                minimum=minimum,
                maximum=maximum,
                message=_('An integer between {min} and {max} is expected.').format(
                    min=minimum, max=maximum
                ),
            )
        values['slider_random'] = WebContext.form_data_to_bool(data, 'slider_random')
        field = 'slider_background'
        background = data.get(field) or SliderSettings.DEFAULT_BACKGROUND
        if background not in SliderBackground:
            errors[field] = _('Please choose a background.')
        values[field] = str(background)
        field = 'slider_transition'
        transition = data.get(field) or SliderSettings.DEFAULT_TRANSITION
        if transition not in SliderTransition:
            errors[field] = _('Please choose a transition.')
        values[field] = str(transition)
        field = 'background_color'
        try:
            values[field] = WebContext.form_data_to_rgb(
                data, field, SliderSettings.DEFAULT_BACKGROUND_COLOR
            )
        except ValueError:
            errors[field] = _('Invalid colour [{color}] ([#RRGGBB] expected).').format(
                color=data[field]
            )
        return values

    @override
    def default_form_data(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return {
            'slider_id': screen.stored_screen.slider_id
        } | screen.slider_settings.fields

    @override
    def create_form_data(self, event: Event) -> dict:
        return SliderSettings().fields

    @override
    def default_screen_name(self, screen: Screen) -> str:
        return screen.slider.name if screen.slider else self.name

    @property
    @override
    def families_allowed(self) -> bool:
        return False

    @property
    @override
    def allowed_in_rotators(self) -> bool:
        # A slider turns its images by itself, at its own pace.
        return False

    @property
    @override
    def default_background_color(self) -> str | None:
        return SliderSettings.DEFAULT_BACKGROUND_COLOR

    @property
    @override
    def shows_fake_data(self) -> bool:
        return False

    @property
    @override
    def content_template(self) -> str | None:
        return '/user/screen/slider_content.html'

    @override
    def content_context(self, screen: Screen) -> dict:
        return {'slider': screen.slider, 'settings': screen.slider_settings}

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/slider_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/slider_layout_form.html'

    @property
    @override
    def multiple_edit_form_template(self) -> str | None:
        # The slider of each screen is its own.
        return None

    @property
    @override
    def has_config_fields(self) -> bool:
        return False

    @property
    @override
    def card_config_template(self) -> str | None:
        return None

    @property
    @override
    def shows_copyright(self) -> bool:
        return False

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/slider_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return {
            'slider': screen.slider,
            'slider_id': screen.stored_screen.slider_id,
            'settings': screen.slider_settings,
        }

    @override
    def refresh_needed(self, screen: Screen, since: datetime) -> bool:
        assert screen.stored_screen is not None
        last_update = SliderLibrary.last_update(screen.stored_screen.slider_id)
        return last_update is not None and last_update > since

    @override
    def depends_on_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False

    @override
    def relates_to_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False


class PdfScreenType(ScreenType):
    """Shows the pages of a PDF document the way a slider shows its images,
    with the same settings but the random order and the background."""

    #: The settings shared with the slider screens.
    SETTINGS_FIELDS: tuple[str, ...] = (
        'slider_delay',
        'slider_rows',
        'slider_columns',
        'slider_transition',
        'background_color',
    )

    @staticmethod
    def static_id() -> str:
        return 'pdf'

    @staticmethod
    def static_name() -> str:
        return _('PDF')

    @property
    def icon_str(self) -> str:
        return 'bi-file-earmark-pdf'

    @property
    @override
    def font_size_adjustable(self) -> bool:
        # The text of a document has its own size.
        return False

    @property
    def tooltip_text(self) -> str:
        return _('PDF screens show the pages of a PDF document one after the other.')

    @override
    def read_form_data(
        self, data: dict[str, str], errors: dict[str, str], event: Event
    ) -> dict:
        # The document itself is read by the controller, as it may have to be
        # downloaded.
        return self.read_settings(data, errors)

    @classmethod
    def read_settings(
        cls, data: dict[str, str], errors: dict[str, str]
    ) -> dict[str, Any]:
        """How the form *data* of a PDF screen has the pages shown."""
        from web.controllers.base_controller import WebContext

        settings = SliderScreenType.read_settings(data, errors)
        values = {
            field: settings[field] for field in cls.SETTINGS_FIELDS if field in settings
        }
        field = 'pdf_pages'
        values[field] = WebContext.form_data_to_str(data, field)
        try:
            parse_pages(values[field])
        except ValueError:
            errors[field] = _('Invalid pages (expected format: 1-3, 5, 8-).')
        return values

    @override
    def default_form_data(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        settings = screen.slider_settings.fields
        return {field: settings[field] for field in self.SETTINGS_FIELDS} | {
            'pdf_pages': screen.stored_screen.pdf_pages
        }

    @override
    def create_form_data(self, event: Event) -> dict:
        settings = SliderSettings().fields
        return {field: settings[field] for field in self.SETTINGS_FIELDS}

    @override
    def default_screen_name(self, screen: Screen) -> str:
        name = screen.stored_screen.pdf_name if screen.stored_screen else None
        return Path(name).stem if name else self.name

    @property
    @override
    def families_allowed(self) -> bool:
        return False

    @property
    @override
    def default_background_color(self) -> str | None:
        return SliderSettings.DEFAULT_BACKGROUND_COLOR

    @property
    @override
    def shows_fake_data(self) -> bool:
        return False

    @property
    @override
    def content_template(self) -> str | None:
        return '/user/screen/pdf_content.html'

    @override
    def content_context(self, screen: Screen) -> dict:
        return {
            'document': screen.pdf_document,
            'pages': screen.pdf_pages,
            'settings': screen.slider_settings,
        }

    @property
    @override
    def form_template(self) -> str | None:
        return '/admin/screens/forms/pdf_form.html'

    @property
    @override
    def layout_form_template(self) -> str | None:
        return '/admin/screens/forms/pdf_layout_form.html'

    @property
    @override
    def multiple_edit_form_template(self) -> str | None:
        # The document of each screen is its own.
        return None

    @property
    @override
    def has_config_fields(self) -> bool:
        return False

    @property
    @override
    def card_config_template(self) -> str | None:
        return None

    @property
    @override
    def shows_copyright(self) -> bool:
        return False

    @property
    @override
    def card_detail_template(self) -> str | None:
        return '/admin/screens/cards/pdf_card.html'

    @override
    def card_context(self, screen: Screen) -> dict:
        assert screen.stored_screen is not None
        return {
            'name': screen.stored_screen.pdf_name,
            'document': screen.pdf_document,
            'pages': screen.pdf_pages,
            'settings': screen.slider_settings,
        }

    @override
    def refresh_needed(self, screen: Screen, since: datetime) -> bool:
        return False

    @override
    def depends_on_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False

    @override
    def relates_to_tournament(self, screen: Screen, tournament: Tournament) -> bool:
        return False
