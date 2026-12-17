import logging
from datetime import date, datetime

from common.i18n import _, pgettext
from common.logger import get_logger

from plugins.manager import plugin_manager

from data.board import Board
from data.event import Event
from data.player import TournamentPlayer
from data.tournament import Tournament
from utils import Utils
from utils.date_time import format_date, format_time
from utils.enum import BoardColor, PlayerGender

logger: logging.Logger = get_logger()


class PlaceCardPlayer:
    """A utility class to pass unmodifiable players' data to print documents."""

    def __init__(
        self,
        tournament_player: TournamentPlayer | None = None,
        color: str = '',
        after_round: int | None = None,
    ):
        self.rating: str = ''
        self.rating_type: str = ''
        self.full_name: str = ''
        self.first_name: str = ''
        self.last_name: str = ''
        self.year_of_birth: str = ''
        self.gender: str = ''
        self.gender_value: PlayerGender = PlayerGender.NONE
        self.title: str = ''
        self.federation: str = ''
        self.national_id: str = ''
        self.club: str = ''
        self.category: str = ''
        self.color: str = ''
        # Swatch colours for the colour marker: the player's actual
        # piece colour (the marker text may be a seat letter on team
        # cards, where colours alternate from board to board).
        self.color_background: str = '#fff'
        self.color_text: str = '#000'
        self.team_name: str = ''
        self.points: str = ''
        self.rank: str = ''
        self.prize: PlaceCardPrize | None = None
        if tournament_player:
            team = tournament_player.team
            if team is not None:
                self.team_name = team.name
            if tournament_player.rating:
                self.rating = str(tournament_player.rating)
            self.rating_type = tournament_player.rating_type.short_name
            self.full_name = tournament_player.full_name
            self.first_name = tournament_player.display_first_name
            self.last_name = tournament_player.display_last_name
            if tournament_player.year_of_birth:
                self.year_of_birth = str(tournament_player.year_of_birth)
            self.set_gender(tournament_player.gender)
            self.title = tournament_player.display_title
            self.federation = tournament_player.federation.name
            self.national_id = tournament_player.national_id or ''
            self.club = tournament_player.club.name
            self.category = tournament_player.category.name
            self.color = color
            self.points = Utils.points_str(
                tournament_player.standings_points(
                    tournament_player.tournament.rounds
                    if after_round is None
                    else after_round
                )
            )
            plugin_manager.hook_for_event(
                tournament_player.event, 'augment_place_card_player'
            )(tournament_player=tournament_player, place_card_player=self)

    def set_gender(self, gender: PlayerGender) -> None:
        self.gender_value = gender
        self.gender = gender.short_name

    def gendered(self, man: str = '', woman: str = '', unknown: str = '') -> str:
        """The one of the words that agrees with the player's gender. Without
        a gender, *unknown*, or both words ('he/she') when it is left out."""
        match self.gender_value:
            case PlayerGender.MAN:
                return man
            case PlayerGender.WOMAN:
                return woman
        if unknown:
            return unknown
        return '/'.join(word for word in (man, woman) if word)

    @property
    def federation_flag(self) -> str:
        # The flag itself is a CSS background-image on this element; the img needs
        # a (transparent 1x1) src so the browser does not draw a broken-image
        # icon over the flag.
        if not self.federation:
            return ''
        blank = (
            'data:image/gif;base64,'
            'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'
        )
        return f'<img class="federation-flag {self.federation}" src="{blank}" alt="" />'


class PlaceCardPrize:
    """A utility class to pass a player's standing in a prize category, and the
    prize the player won in it, to print documents."""

    def __init__(
        self,
        group: str = '',
        category: str = '',
        category_rank: str = '',
        category_player_count: str = '',
        performance: str = '',
        place: str = '',
        name: str = '',
    ):
        self.group: str = group
        self.category: str = category
        # Tied players share the rank of the first of them.
        self.category_rank: str = category_rank
        self.category_player_count: str = category_player_count
        # Empty when the category ranks by the final standing.
        self.performance: str = performance
        # Empty when the player won no prize in the category.
        self.place: str = place
        self.name: str = name


class PlaceCardColour:
    """The colour of one of the two players of a board. Without a colour, every
    attribute is empty."""

    def __init__(self, colour: BoardColor | None = None):
        self.color: str = ''
        self.color_background: str = ''
        self.color_text: str = ''
        match colour:
            case BoardColor.WHITE:
                self.color = pgettext('white color for place cards', 'W')
                self.color_background = '#fff'
                self.color_text = '#000'
            case BoardColor.BLACK:
                self.color = pgettext('black color for place cards', 'B')
                self.color_background = '#000'
                self.color_text = '#fff'


# The table of the team matches shown in the previews.
SAMPLE_TABLE: int = 3


def _full_number(number: int, table: int | str) -> str:
    """'3.1' for the first board of table 3, '12' for a board outside a team
    match."""
    return f'{table}.{number}' if table else str(number)


class PlaceCardBoard:
    """A utility class to pass unmodifiable boards' data to print documents."""

    def __init__(
        self,
        number: int,
        table: int | None = None,
        first_colour: BoardColor | None = None,
    ):
        """*first_colour* is the colour of the first player, the one of the
        first team in a team match. None when it changes between rounds."""
        self.number: int = number
        # Team events: the match table the board belongs to. Empty for
        # individual events.
        self.table: int | str = table if table is not None else ''
        second_colour: BoardColor | None = None
        if first_colour:
            second_colour = (
                BoardColor.BLACK
                if first_colour == BoardColor.WHITE
                else BoardColor.WHITE
            )
        self.first: PlaceCardColour = PlaceCardColour(first_colour)
        self.second: PlaceCardColour = PlaceCardColour(second_colour)

    @property
    def full_number(self) -> str:
        return _full_number(self.number, self.table)


class PlaceCardTeam:
    """A utility class to pass unmodifiable teams' data to print documents."""

    def __init__(
        self,
        name: str = '',
        captain: str = '',
    ):
        self.name: str = name
        self.captain: str = captain


class PlaceCardPairing:
    """A utility class to pass unmodifiable pairings' data to print documents."""

    def __init__(
        self,
        board: Board | None = None,
        round_: int = 0,
        round_start: datetime | None = None,
    ):
        self.number: int
        # Team matches: the table of the match. Empty otherwise.
        self.table: int | str = ''
        self.round: int = round_
        # Empty when the round is not scheduled.
        self.round_date: str = format_date(round_start.date()) if round_start else ''
        self.round_time: str = format_time(round_start) if round_start else ''
        self.white_player: PlaceCardPlayer
        self.black_player: PlaceCardPlayer
        if board:
            self.number = board.number
            team_board = board.team_board
            if team_board is not None:
                self.number = board.index + 1
                self.table = team_board.display_number or ''
                # Team events: the card shows the table seats — team A's
                # player on the left, team B's on the right, like the
                # pairings table. The colour marker shows each player's
                # actual colour (colours alternate from board to board).
                w_team_id, _b_team_id = team_board.board_team_ids(board)
                white_is_team_a = w_team_id == team_board.stored_team_board.team_a_id
                left_tp = (
                    board.optional_white_tournament_player
                    if white_is_team_a
                    else board.black_tournament_player
                )
                right_tp = (
                    board.black_tournament_player
                    if white_is_team_a
                    else board.optional_white_tournament_player
                )
                white_marker = pgettext('white color for place cards', 'W')
                black_marker = pgettext('black color for place cards', 'B')
                self.white_player = PlaceCardPlayer(
                    left_tp,
                    color=white_marker if white_is_team_a else black_marker,
                    after_round=round_ - 1,
                )
                self.black_player = PlaceCardPlayer(
                    right_tp,
                    color=black_marker if white_is_team_a else white_marker,
                    after_round=round_ - 1,
                )
                self.white_player.color_background = (
                    '#fff' if white_is_team_a else '#000'
                )
                self.white_player.color_text = '#000' if white_is_team_a else '#fff'
                self.black_player.color_background = (
                    '#000' if white_is_team_a else '#fff'
                )
                self.black_player.color_text = '#fff' if white_is_team_a else '#000'
            else:
                self.white_player = PlaceCardPlayer(
                    board.optional_white_tournament_player,
                    color=pgettext('white color for place cards', 'W'),
                    after_round=round_ - 1,
                )
                self.black_player = PlaceCardPlayer(
                    board.black_tournament_player,
                    color=pgettext('black color for place cards', 'B'),
                    after_round=round_ - 1,
                )
                self.black_player.color_background = '#000'
                self.black_player.color_text = '#fff'
        else:
            self.number = 0
            self.white_player = PlaceCardPlayer()
            self.black_player = PlaceCardPlayer()

    @property
    def full_number(self) -> str:
        return _full_number(self.number, self.table)


class PlaceCardDate:
    """A utility class to pass unmodifiable dates to print documents."""

    def __init__(self, date_: date):
        self.year: int = date_.year
        self.month: int = date_.month
        self.day: int = date_.day


class PlaceCardTournament:
    """A utility class to pass unmodifiable tournaments' data to print documents."""

    def __init__(
        self,
        tournament: Tournament | None = None,
    ):
        self.name: str
        self.start: PlaceCardDate
        self.stop: PlaceCardDate
        self.rounds: int
        self.player_count: int
        self.max_points: str
        if tournament:
            self.name = tournament.name
            self.start = PlaceCardDate(tournament.start_date)
            self.stop = PlaceCardDate(tournament.stop_date)
            self.rounds = tournament.rounds
            self.player_count = tournament.player_count
            self.max_points = Utils.points_str(
                tournament.rounds * tournament.win_points
            )
        else:
            self.name = _('Tournament name')
            today = date.today()
            self.start = PlaceCardDate(today)
            self.stop = PlaceCardDate(today)
            self.rounds = 9
            self.player_count = 99
            self.max_points = Utils.points_str(9)


class PlaceCardEvent:
    """A utility class to pass unmodifiable tournaments' data to print documents."""

    def __init__(
        self,
        event: Event | None = None,
    ):
        self.name: str
        self.start: PlaceCardDate
        self.stop: PlaceCardDate
        if event:
            self.name = event.name
            self.start = PlaceCardDate(event.start_date)
            self.stop = PlaceCardDate(event.stop_date)
        else:
            self.name = _('Event name')
            today = date.today()
            self.start = PlaceCardDate(today)
            self.stop = PlaceCardDate(today)
