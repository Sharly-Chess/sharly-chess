from datetime import date, datetime
import hashlib
import weakref
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from functools import cached_property
from logging import Logger
from operator import attrgetter
from typing import TYPE_CHECKING, Any, cast
from _weakref import ReferenceType

from markupsafe import Markup

from common.i18n import _
from common.sharly_chess_config import SharlyChessConfig
from common.logger import get_logger

from data.account import Account
from data.board import Board, compute_round_board_numbers
from data.board_operations import BoardOperations
from data import journal
from data.criteria.managers import TournamentCriterionManager
from data.journal import JournalAction
from data.screens.family import Family
from data.pairing_numbers import PairingNumbers
from data.pairings.round_robin_schedule import RoundRobinSchedule, ScheduleBreach
from data.pibes import FullPointBye, Pibe, PibeType, RatingCorrection
from data.player import Player, TournamentPlayer
from data.player_ranking import PlayerRanking
from data.player_categories import PlayerCategory
from data.point_adjustments import PointAdjustments
from data.point_system import PointSystem
from data.rating_sequences import (
    RatingSequence,
    sequence_from_keys,
    sequence_html,
    sequence_preference,
)
from data.prize.assigned_prize import AssignedPrize
from data.prize.prize_category import PrizeCategory
from data.prize.prize_group import PrizeGroup
from data.prohibited_pairings import ProhibitedPairings
from data.screens.screen import Screen
from data.teams.extra_game import EXTRA_GAME_RESULTS, ExtraGame
from data.teams.team_board import TeamBoard
from data.teams.team_pairing_block import TeamPairingBlock
from data.tournament_period import (
    TIE_BREAK_RATING_BY_ROUND,
    TournamentPeriod,
    dates_exceed_period,
)
from data.tie_breaks.configuration import TieBreakConfiguration
from data.tie_breaks import (
    TieBreak,
    TieBreakPurpose,
)
from data.criteria.tournament_criteria import TournamentCriterion
from database.sqlite.event.event_store import (
    StoredPlayer,
    StoredTournamentPeriod,
    StoredTournamentPlayer,
    StoredPairing,
)
from plugins.utils import PluginData
from plugins.manager import plugin_manager
from utils import Utils
from utils.date_time import format_date_range, format_date, format_datetime
from utils.enum import (
    BoardColor,
    PlayerGender,
    Result,
    ScoreType,
    StartingRankTieOrder,
    TeamColourType,
    TeamSortMode,
    Cadence,
    PlayerRatingType,
    RatingPreference,
    RoleType,
    PlayerTitle,
    CheckInStatus,
    TitleNorm,
    TeamByeType,
)

from utils.types import BigTournamentExemption
from data.norms import (
    compute_big_tournament_exemption,
    compute_high_level_tournament,
)
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredBoard,
    StoredExtraGame,
    StoredPibe,
    StoredRatingCorrection,
    StoredPrizeGroup,
    StoredTournament,
)

if TYPE_CHECKING:
    from data.event import Event
    from data.input_output.trf.trf_data import (
        TrfProhibitedPairing,
        TrfTournament,
    )
    from data.rule_sets import RuleSet
    from data.pairing import Pairing
    from data.pairing_dimensions import PairingDimension
    from data.pairings import PairingVariation, PairingSystem
    from data.pairings.keizer import KeizerScorer
    from data.pairings.knockout_helpers.view import KnockoutView
    from data.teams.team import Team
    from data.teams.team_scoring import TeamScoring, TeamStanding
    from data.tie_breaks.team_records import TeamRecord
    from data.tie_breaks.team_tie_breaks import TeamTieBreakContext

logger: Logger = get_logger()


class BoardsById(dict[int, Board]):
    """Board mapping with a version counter for numbering caches."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.version: int = 0

    def __setitem__(self, key: int, value: Board) -> None:
        super().__setitem__(key, value)
        self.version += 1

    def __delitem__(self, key: int) -> None:
        super().__delitem__(key)
        self.version += 1

    def pop(self, *args: Any) -> Any:
        result = super().pop(*args)
        self.version += 1
        return result

    def clear(self) -> None:
        super().clear()
        self.version += 1


class Tournament:
    """A data wrapper around a stored tournament."""

    def __init__(
        self,
        event: Event,
        stored_tournament: StoredTournament,
    ):
        self._event_ref: ReferenceType[Event] = weakref.ref(event)
        self.stored_tournament: StoredTournament = stored_tournament
        # Per-player caches are valid only while pairings are stable.
        self._compute_caching_enabled: bool = False
        self._round_board_numbers_cache: dict[tuple[int, int], dict[int, int]] = {}
        # Whole-table Keizer scorer, rebuilt whenever the per-player caches
        # are cleared (see ``set_for_round`` / ``_compute_tournament_player_ranks``).
        self._keizer_scorer: KeizerScorer | None = None

    # -------------------------------------------------------------------------
    # Plugin
    # -------------------------------------------------------------------------

    @staticmethod
    def plugin_data_class_by_plugin_id() -> dict[str, type[PluginData]]:
        return dict(plugin_manager.hook.get_tournament_plugin_data_class())

    @cached_property
    def plugin_data(self) -> dict[str, PluginData]:
        return {
            plugin_id: plugin_data_class.from_stored_value(
                self.stored_tournament.plugin_data.get(plugin_id, {})
            )
            for plugin_id, plugin_data_class in self.plugin_data_class_by_plugin_id().items()
        }

    # -------------------------------------------------------------------------
    # Stored properties
    # -------------------------------------------------------------------------

    @property
    def event(self) -> Event:
        event = self._event_ref()
        if event is None:
            raise RuntimeError('Event reference has been garbage collected')
        return event

    @property
    def id(self) -> int:
        assert self.stored_tournament.id is not None
        return self.stored_tournament.id

    @property
    def index(self) -> int:
        return self.stored_tournament.index

    @property
    def name(self) -> str:
        return self.stored_tournament.name

    @property
    def sanitized_name(self) -> str:
        return Utils.name_to_uniq_id(self.name)

    @property
    def full_name(self) -> str:
        return (
            f'{self.event.name} - {self.name}'
            if len(self.event.tournaments_by_id.values()) > 1
            else self.event.name
        )

    @property
    def log_prefix(self) -> str:
        return f'Event [{self.event.uniq_id}] - Tournament [{self.name}] - '

    @property
    def start_date(self) -> date:
        return self.stored_tournament.start_date

    @property
    def stop_date(self) -> date:
        return self.stored_tournament.stop_date

    @property
    def date_range_str(self) -> str:
        return format_date_range(self.start_date, self.stop_date)

    @property
    def start_date_str(self) -> str:
        return format_date(self.start_date)

    @property
    def stop_date_str(self) -> str:
        return format_date(self.stop_date)

    # Round schedule

    @property
    def round_datetimes(self) -> dict[int, datetime | None]:
        """Return the per-round scheduled datetimes: {round_number: datetime | None}."""
        return self.stored_tournament.round_datetimes

    @property
    def has_schedule(self) -> bool:
        """True if at least one round has a scheduled datetime."""
        return any(v is not None for v in self.round_datetimes.values())

    # Rating periods

    @property
    def multi_period(self) -> bool:
        """Whether the tournament lasts more than 30 days and is therefore
        reported to FIDE one period at a time (VCL Q210)."""
        return bool(self.stored_tournament.multi_period)

    @cached_property
    def periods(self) -> list[TournamentPeriod]:
        """The tournament's rating periods, in order. A tournament that is
        not multi-period has the single period covering all its rounds, so
        callers never branch on the number of periods."""
        first_rounds: list[int] = [1]
        if self.multi_period:
            first_rounds = sorted(
                {1}
                | {
                    stored_period.first_round
                    for stored_period in self.stored_tournament.stored_tournament_periods
                    if 1 < stored_period.first_round <= self.rounds
                }
            )
        stored_periods_by_first_round = {
            stored_period.first_round: stored_period
            for stored_period in self.stored_tournament.stored_tournament_periods
        }
        periods: list[TournamentPeriod] = []
        for index, first_round in enumerate(first_rounds):
            last_round = (
                first_rounds[index + 1] - 1
                if index + 1 < len(first_rounds)
                else self.rounds
            )
            periods.append(
                TournamentPeriod(
                    self,
                    stored_periods_by_first_round.get(
                        first_round, StoredTournamentPeriod(None, self.id, first_round)
                    ),
                    index,
                    last_round,
                )
            )
        return periods

    @cached_property
    def period_by_round(self) -> dict[int, TournamentPeriod]:
        return {
            round_nb: period for period in self.periods for round_nb in period.rounds
        }

    @property
    def tie_break_rating(self) -> str:
        """Which of a player's ratings a rating-based tie-break reads:
        their first (C.07:10's default), the one of each game's own period,
        or the one of a period the arbiter names.

        Stored as '' for the first rating, 'round' for each game's period,
        or the id of a period."""
        return self.stored_tournament.tie_break_rating or ''

    def set_tie_break_rating(self, tie_break_rating: str) -> None:
        changed = self.stored_tournament.tie_break_rating != tie_break_rating
        self.stored_tournament.tie_break_rating = tie_break_rating
        with EventDatabase(self.event.uniq_id, True) as database:
            database.update_stored_tournament(self.stored_tournament)
            if changed:
                self.record(
                    JournalAction.TIE_BREAKS_CHANGED, self.current_round or None
                )

    def tie_break_period(self, round_: int) -> TournamentPeriod | None:
        """The period whose ratings a tie-break reads for a game of this
        round.

        None when the tournament is rated in one go and the question does
        not arise; otherwise the first period unless the arbiter said
        otherwise, which is the first rating C.07:10 takes by default."""
        if len(self.periods) < 2:
            return None
        setting = self.tie_break_rating
        if not setting:
            return self.periods[0]
        if setting == TIE_BREAK_RATING_BY_ROUND:
            return self.period_by_round.get(round_)
        return next(
            (period for period in self.periods if str(period.id) == setting),
            self.periods[0],
        )

    def round_starts_period(self, round_: int) -> bool:
        """Whether a round opens a period of a tournament reported in
        periods — the moment its ratings are refreshed, and the only one
        at which the arbiter has to be reminded of it."""
        return len(self.periods) > 1 and any(
            period.first_round == round_ for period in self.periods
        )

    @property
    def current_period(self) -> TournamentPeriod:
        """The period being played: the one holding the round the
        tournament has reached.

        Where it has reached is what the arbiter has paired, not what the
        calendar says — a period can be played early or late, and pairing
        its first round is the act that starts it. Before any round is
        paired there is nothing to read, so the dates answer instead: the
        period today falls in, the last one once they have all passed."""
        period = self.period_by_round.get(self.current_round)
        if period is not None:
            return period
        today = date.today()
        for period in self.periods:
            stop_date = period.stop_date
            if stop_date is None or today <= stop_date:
                return period
        return self.periods[-1]

    @property
    def schedule_first_datetime(self) -> datetime | None:
        """Return the earliest scheduled round datetime, or None if no schedule."""
        datetimes = [v for v in self.round_datetimes.values() if v is not None]
        return min(datetimes) if datetimes else None

    @property
    def schedule_last_datetime(self) -> datetime | None:
        """Return the latest scheduled round datetime, or None if no schedule."""
        datetimes = [v for v in self.round_datetimes.values() if v is not None]
        return max(datetimes) if datetimes else None

    @property
    def round_schedule_tooltip_str(self) -> str:
        """Return a multi-line string listing each round with its scheduled time, grouped by date."""
        from utils.date_time import format_time

        rounds_by_date = defaultdict(list)
        for round_num in sorted(self.round_datetimes.keys()):
            dt = self.round_datetimes[round_num]
            if dt is not None:
                rounds_by_date[format_date(dt.date())].append((round_num, dt))

        lines: list[str] = ['<div class="text-start text-nowrap d-flex flex-column">']
        for date_str, rounds in rounds_by_date.items():
            if len(rounds) == 1:
                round_num, dt = rounds[0]
                round_str = _('Round #{round}').format(round=round_num)
                lines.append(f'<div><b>{format_datetime(dt)}</b> {round_str}</div>')
            else:
                lines.append(f'<div><b>{date_str}</b></div>')
                for round_num, dt in rounds:
                    round_str = _('Round #{round}').format(round=round_num)
                    lines.append(
                        f'<div class="d-flex gap-2 ms-2"><b class="text-end" style="min-width: 45px">{format_time(dt)}</b><span>{round_str}</span></div>'
                    )
        lines.append('</div>')
        return ''.join(lines)

    @property
    def multiple_fide_periods(self) -> bool:
        """Whether the tournament runs longer than FIDE rates as a single
        tournament, and is therefore reported in periods."""
        return dates_exceed_period(self.start_date, self.stop_date)

    @property
    def location(self) -> str | None:
        return self.stored_tournament.location or self.event.location

    @property
    def time_control_trf25(self) -> str:
        return self.stored_tournament.time_control_trf25 or ''

    @property
    def record_illegal_moves(self) -> int:
        if self.stored_tournament.record_illegal_moves is not None:
            return self.stored_tournament.record_illegal_moves
        return SharlyChessConfig.default_record_illegal_moves

    @property
    def check_in_open(self) -> bool:
        return self.stored_tournament.check_in_open

    @property
    def default_player_check_in(self) -> bool:
        return self.started

    @property
    def first_board_number(self) -> int:
        return (
            self.stored_tournament.first_board_number
            or SharlyChessConfig.default_first_board_number
        )

    @property
    def paired_bye_result(self) -> Result:
        if self.stored_tournament.paired_bye_result is None:
            return SharlyChessConfig.default_paired_bye_result
        return Result(self.stored_tournament.paired_bye_result)

    @property
    def max_byes(self) -> int:
        if self.stored_tournament.max_byes is None:
            return SharlyChessConfig.default_max_byes
        return self.stored_tournament.max_byes

    @property
    def last_rounds_no_byes(self) -> int:
        if self.stored_tournament.last_rounds_no_byes is None:
            return SharlyChessConfig.default_last_rounds_no_byes
        return self.stored_tournament.last_rounds_no_byes

    @property
    def last_update(self) -> datetime:
        return self.stored_tournament.last_update

    @property
    def last_player_update(self) -> datetime:
        return self.stored_tournament.last_player_update or self.last_update

    @property
    def last_pairing_update(self) -> datetime:
        return self.stored_tournament.last_pairing_update or self.last_update

    @property
    def rounds(self) -> int:
        """The number of rounds this tournament is played over.
        A stored 0 means the pairing system works it out from its entrants"""
        stored_rounds = self.stored_tournament.rounds
        if self.pairing_variation.sets_its_own_round_count:
            # The system's answer wins over whatever is stored. A
            # tournament saved before it could work this out — or before
            # its boards or its entrants changed — would otherwise be
            # stuck with a count that no longer describes it, and could
            # not be paired at all.
            return self.automatic_rounds or stored_rounds or 1
        return stored_rounds or 1

    @property
    def rounds_are_automatic(self) -> bool:
        """Whether the pairing system settles the round count itself."""
        return self.pairing_variation.automatic_round_count(self) is not None or (
            not self.stored_tournament.rounds
        )

    @property
    def automatic_rounds(self) -> int | None:
        if getattr(self, '_computing_automatic_rounds', False):
            return None
        self._computing_automatic_rounds = True
        try:
            return self.pairing_variation.automatic_round_count(self)
        finally:
            self._computing_automatic_rounds = False

    @cached_property
    def pairing_variation(self) -> PairingVariation:
        """The stored variation, or until the tournament is paired, the
        one its rule set picks for the teams entered."""
        from data.pairings import PairingVariationManager

        manager = PairingVariationManager(self.event)
        variation = manager.get_object(self.stored_tournament.pairing)
        if self.rule_set is not None and not self._has_stored_pairings:
            variation_id = self.rule_set.pairing_variation_for(
                variation.system().id, self.team_count
            )
            if variation_id is not None:
                return manager.get_object(variation_id)
        return variation

    @property
    def pairing_variation_is_automatic(self) -> bool:
        """Whether the rule set still picks the variation: until the
        tournament is paired."""
        return (
            self.rule_set is not None
            and not self._has_stored_pairings
            and self.rule_set.pairing_variation_for(
                self.pairing_system.id, self.team_count
            )
            is not None
        )

    @property
    def rounds_are_unsettled(self) -> bool:
        """Whether the pairing system will still work the round count
        out: until the tournament is paired."""
        return (
            self.pairing_variation.sets_its_own_round_count
            and not self._has_stored_pairings
        )

    @cached_property
    def pairing_system(self) -> PairingSystem:
        return self.pairing_variation.system()

    @cached_property
    def cadence(self) -> Cadence:
        return Cadence(self.stored_tournament.cadence)

    @cached_property
    def rating_preference(self) -> RatingPreference:
        """Which kind of rating the players are ranked on, and which is
        fallen back on: the one a plugin imposes, else the one the
        tournament's sequence amounts to, else the event's."""
        if (forced := self.event.forced_rating_preference) is not None:
            return forced
        stored = (
            None
            if self.stored_tournament.rating_preference is None
            else RatingPreference(self.stored_tournament.rating_preference)
        )
        if self.stored_tournament.rating_sequence:
            return sequence_preference(
                sequence_from_keys(self.stored_tournament.rating_sequence), stored
            )
        return stored or self.event.rating_preference

    @cached_property
    def chosen_rating_sequence(self) -> RatingSequence | None:
        """The sequence chosen for the tournament, None for the default
        or when a plugin imposes it."""
        if not self.stored_tournament.rating_sequence or (
            self.event.forced_rating_sequence(self.cadence) is not None
        ):
            return None
        return sequence_from_keys(self.stored_tournament.rating_sequence)

    @cached_property
    def rating_sequence(self) -> RatingSequence:
        """The ratings tried, in order (TEC Manual 3.9.5.7), the default
        of the cadence when none was chosen."""
        return self.chosen_rating_sequence or self.event.default_rating_sequence(
            self.cadence, self.rating_preference
        )

    @property
    def rating_sequence_html(self) -> Markup:
        source = self.event.national_rating_source
        return sequence_html(
            self.rating_sequence,
            source.national_source_name if source else None,
            self.rating_preference,
        )

    @property
    def unrated_rating(self) -> int:
        """The rating of the players no list rates, when no plugin
        prescribes one."""
        if self.stored_tournament.unrated_rating is not None:
            return self.stored_tournament.unrated_rating
        return self.event.unrated_rating

    @property
    def uses_fide_ratings(self) -> bool:
        return PlayerRatingType.FIDE in self.rating_preference.kinds

    # -------------------------------------------------------------------------
    # Team tournament settings
    # -------------------------------------------------------------------------

    @property
    def is_team_tournament(self) -> bool:
        return self.stored_tournament.team_player_count is not None

    @property
    def team_player_count(self) -> int | None:
        return self.stored_tournament.team_player_count

    @property
    def rule_set_id(self) -> str | None:
        return self.stored_tournament.rule_set

    @cached_property
    def rule_set(self) -> RuleSet | None:
        """Resolved :class:`RuleSet` object for this tournament, or
        ``None`` when no rule set is set or the stored id no longer
        maps to a registered rule set (plugin disabled, etc.)."""
        from data.rule_sets import RuleSetManager

        rule_set_id = self.stored_tournament.rule_set
        if not rule_set_id:
            return None
        try:
            rule_set_type = RuleSetManager(self.event).get_type(rule_set_id)
        except KeyError:
            return None
        return rule_set_type(self.stored_tournament.rule_set_config)

    @property
    def exports_forbidden_message(self) -> str | None:
        """Why the tournament is neither exported nor published, or
        ``None`` when it is."""
        rule_set = self.rule_set
        if rule_set is not None and rule_set.forbids_exports:
            return _(
                'Not available with the rule set of this tournament, whose games '
                'this format cannot hold.'
            )
        if rule_set is None and self.stored_tournament.stored_extra_games:
            return _(
                'Not available: this tournament holds games of a rule set that '
                'is no longer there, which this format cannot hold.'
            )
        return None

    @property
    def rule_set_is_locked(self) -> bool:
        """Whether the rule set can no longer be changed."""
        rule_set = self.rule_set
        return (
            rule_set is not None and rule_set.locked_once_paired and self.has_pairings
        )

    @property
    def roster_max_size(self) -> int | None:
        """Maximum team-roster size, or ``None`` for no cap. Set on the
        tournament directly; a rule set writes (and locks) it via
        ``apply_defaults`` when attached."""
        return self.stored_tournament.roster_max_size

    @property
    def warn_lineup_order(self) -> bool:
        """True iff the lineup editor warns when a round's board order
        differs from the team roster order. Lineups can still be
        reordered freely. Set manually on the tournament, or forced on
        by a rule set."""
        return bool(self.stored_tournament.enforce_roster_order)

    @property
    def rule_set_forced_team_sort_mode(self) -> str | None:
        """The team-sort mode the rule set imposes for the tournament's
        pairing system, or ``None`` when it leaves the choice free."""
        rule_set = self.rule_set
        if rule_set is None:
            return None
        try:
            system_id = self.pairing_system.id
        except KeyError:
            system_id = None
        return rule_set.forced_team_sort_mode(system_id)

    @property
    def team_sort_mode(self) -> TeamSortMode:
        """Effective team-ordering mode. A rule set may force a value
        (locking the choice); otherwise the stored mode applies."""
        forced = self.rule_set_forced_team_sort_mode
        if forced is not None:
            try:
                return TeamSortMode(forced)
            except ValueError:
                pass
        try:
            return TeamSortMode(self.stored_tournament.team_sort_mode)
        except ValueError:
            return TeamSortMode.MANUAL

    @property
    def _has_stored_pairings(self) -> bool:
        """Cheap, shape-agnostic "already paired?" check read straight
        from the stored board collections — no Board objects built
        (so it can't trip over a mid-rebuild player cache). Covers both
        team-board envelopes (Swiss / Berger) and flat fixed-table
        boards (Molter).

        Bye-only envelopes (``team_b_id`` ``None`` — manual HPB / FPB /
        ZPB / PAB pre-marks set before pairing) don't count: a team
        parked on a bye must not freeze team ordering or the sort mode.
        Only a real match (opponent present) or flat boards mean the
        round was actually paired."""
        stored = self.stored_tournament
        if any(
            stb.team_b_id is not None
            for boards in stored.stored_team_boards_by_round.values()
            for stb in boards
        ):
            return True
        return bool(stored.stored_boards_by_round)

    @property
    def team_sort_mode_locked(self) -> bool:
        """True iff a rule set forces the team-sort mode (UI read-only),
        or the tournament is already paired (mode can no longer change)."""
        return (
            self.rule_set_forced_team_sort_mode is not None or self._has_stored_pairings
        )

    def resort_teams(self, database: EventDatabase) -> None:
        """Re-assign team pairing numbers per the effective sort mode.
        No-op once any round is paired. MANUAL keeps the existing order and
        only fills in sequential numbers — appending teams that have none yet
        (e.g. just created) at the end — so every assigned team always has a
        pairing number. RANDOM keeps the existing relative order and drops
        newly-added teams into random positions; the rating modes fully
        re-sort."""
        if self._has_stored_pairings:
            return
        teams = list(self.teams)
        if not teams:
            return
        mode = self.team_sort_mode
        if mode == TeamSortMode.MANUAL:
            # Preserve the current order; unnumbered (new) teams sort last.
            ordered = sorted(
                teams,
                key=lambda t: (
                    t.pairing_number if t.pairing_number is not None else float('inf'),
                    t.name.lower(),
                ),
            )
        elif mode == TeamSortMode.TEAM_AVERAGE_RATING:
            ordered = sorted(
                teams,
                key=lambda t: (-(t.average_rating or 0), t.name.lower()),
            )
        elif mode == TeamSortMode.LINEUP_AVERAGE_RATING:
            ordered = sorted(
                teams,
                key=lambda t: (
                    -(t.lineup_average_rating(1) or 0),
                    t.name.lower(),
                ),
            )
        else:  # RANDOM
            ordered = self._random_team_order(teams)
        for index, team in enumerate(ordered, start=1):
            if team.pairing_number != index:
                team.set_pairing_number(index, database)

    @staticmethod
    def _random_team_order(teams: list[Team]) -> list[Team]:
        import random

        placed = sorted(
            (t for t in teams if t.pairing_number is not None),
            key=lambda t: t.pairing_number or 0,
        )
        newcomers = [t for t in teams if t.pairing_number is None]
        if not placed:
            # Fresh shuffle (mode just switched to random).
            order = list(teams)
            random.shuffle(order)
            return order
        # Insert each newcomer at a random position among the existing
        # order; existing teams keep their relative order.
        order = list(placed)
        for team in newcomers:
            order.insert(random.randint(0, len(order)), team)
        return order

    @property
    def rule_set_managed_tie_breaks(self) -> bool:
        """True iff the tournament has a rule set that imposes a
        tie-break list for the current pairing system. The tie-break
        editor renders read-only in that case."""
        rule_set = self.rule_set
        if rule_set is None or not rule_set.imposes_tie_breaks:
            return False
        try:
            system_id = self.pairing_system.id
        except KeyError:
            return False
        return bool(rule_set.tie_breaks_for_pairing(system_id))

    @cached_property
    def point_system(self) -> PointSystem:
        """What the results are worth, once the defaults are filled in."""
        from data.pairings.systems import TeamSwissPairingSystem

        return PointSystem(
            game_point_overrides=self.stored_tournament.game_points or {},
            match_point_overrides=self.stored_tournament.match_points or {},
            is_team=self.is_team_tournament,
            boards=self.team_player_count or 0,
            pab_is_draw=self.pairing_system == TeamSwissPairingSystem(),
            bye_is_rest=self.pairing_variation.engine.pab_result == Result.REST_GAME,
            primary_score=self._primary_score,
        )

    @property
    def _primary_score(self) -> ScoreType:
        """The score the teams rank on: game points where the system has
        no match points (a flat fixed table), otherwise whichever the
        tournament stores, match points by default."""
        if not self.pairing_system.supports_match_points:
            return ScoreType.GAME_POINTS
        if self.stored_tournament.primary_score:
            return ScoreType(self.stored_tournament.primary_score)
        return ScoreType.MATCH_POINTS

    @property
    def match_points(self) -> dict[Result, float]:
        return self.point_system.match_points

    @property
    def primary_score(self) -> ScoreType:
        """Score basis used as primary (FIDE 1.2.1). Default: match points
        for team tournaments; not used for individual tournaments."""
        return self.point_system.primary_score

    @property
    def secondary_score(self) -> ScoreType:
        return self.point_system.secondary_score

    @property
    def round_robin_participation_rule(self) -> bool:
        """FIDE 6.6: whether round-robin participants who completed less than
        50% of their games are dropped from the final standings and their
        games annulled (not counted in the opponents' scores and
        tie-breaks). Set by the arbiter in the tournament form, and off for
        tournaments created before the rule existed so their standings stay
        unchanged."""
        return bool(self.stored_tournament.round_robin_participation_rule)

    @property
    def starting_rank_tie_order(self) -> StartingRankTieOrder:
        """How the players with the same rating and title are ordered in
        the starting rank."""
        if not self.pairing_system.supports_starting_rank_tie_order:
            return StartingRankTieOrder.ALPHABETICAL
        try:
            return StartingRankTieOrder(self.stored_tournament.starting_rank_tie_order)
        except ValueError:
            return StartingRankTieOrder.ALPHABETICAL

    def starting_rank_tie_key(self, player: Player) -> tuple:
        """The key that orders a player among those with the same rating
        and title. A drawn lot is derived from the tournament's seed and the
        player, so the draw holds however often the field is renumbered,
        and a player entering later draws their own lot."""
        match self.starting_rank_tie_order:
            case StartingRankTieOrder.LOTS:
                lot = hashlib.blake2b(
                    f'{self.stored_tournament.starting_rank_lot_seed}:{player.id}'.encode(),
                    digest_size=8,
                ).digest()
                return lot, player.id
            case _:
                return *player.name_sort_key, player.id

    @property
    def fide_mode(self) -> bool:
        """Whether the tournament runs in FIDE mode: the actions the FIDE
        regulations prohibit are refused, and the pairing integrity breaching
        events are logged. Only for the systems that support it."""
        return (
            self.pairing_system.supports_fide_mode and self.stored_tournament.fide_mode
        )

    @property
    def logs_pairing_breaches(self) -> bool:
        """Whether the pairing integrity breaching events are logged: in
        FIDE mode, and always for the systems that log them without it."""
        pairing_system = self.pairing_system
        return pairing_system.logs_pairing_breaches and (
            self.fide_mode or not pairing_system.supports_fide_mode
        )

    @property
    def left_fide_mode(self) -> bool:
        """Whether the tournament could run in FIDE mode but does not."""
        return self.pairing_system.supports_fide_mode and not self.fide_mode

    @property
    def fide_mode_exit_round(self) -> int | None:
        """The first round played outside FIDE mode: the round it was left
        at, or the first one if it was left before any pairing."""
        if not self.left_fide_mode or not self.has_pairings:
            return None
        return self.stored_tournament.fide_mode_exit_round or 1

    @property
    def leaving_fide_mode_is_final(self) -> bool:
        """Whether leaving FIDE mode can no longer be undone: once the first
        round is paired, a tournament that leaves FIDE mode never re-enters
        it."""
        return self.has_pairings

    def leave_fide_mode(self) -> None:
        exit_round = self.current_round if self.has_pairings else None
        with EventDatabase(self.event.uniq_id, True) as database:
            database.leave_tournament_fide_mode(self.id, exit_round)
            self.record(JournalAction.FIDE_MODE_LEFT, exit_round)
        self.stored_tournament.fide_mode = False
        self.stored_tournament.fide_mode_exit_round = exit_round

    @property
    def manual_pairing_round(self) -> int | None:
        """The round whose pairings are being edited by hand in FIDE mode:
        from the first change until they are checked against the pairing
        engine's."""
        if not self.fide_mode:
            return None
        return self.stored_tournament.manual_pairing_round

    def start_manual_pairing(self, round_: int) -> None:
        """Start editing the pairings of *round_*, keeping its boards to put
        them back if the editing is cancelled: the breach logged the last time
        they were edited no longer stands."""
        self._delete_pibes(PibeType.MPA, round_)
        self._set_manual_pairing(
            round_,
            [
                {
                    'white': board.stored_board.white_player_id,
                    'black': board.stored_board.black_player_id,
                    'index': board.index,
                    'fixed_number': board.stored_board.fixed_number,
                    'result': board.result.value,
                }
                for board in self.get_round_boards(round_)
                if board.stored_board.white_player_id is not None
            ],
        )
        self.record(JournalAction.MANUAL_PAIRING_STARTED, round_)

    @property
    def manual_pairing_start_boards(self) -> list[tuple[StoredBoard, Result]]:
        """The boards of the round being edited as they were when the
        editing started, each with its result from white's side."""
        return [
            (
                StoredBoard(
                    id=None,
                    white_player_id=board['white'],
                    black_player_id=board['black'],
                    index=board['index'],
                    fixed_number=board['fixed_number'],
                ),
                Result(board['result']),
            )
            for board in self.stored_tournament.manual_pairing_boards
        ]

    @property
    def manual_pairing_start_pairs(self) -> set[tuple[int, int | None]] | None:
        """The pairs of the round being edited when the editing started, by
        player id; unknown in a team tournament, whose matches are not
        kept."""
        if self.is_team_tournament:
            return None
        return {
            (stored_board.white_player_id, stored_board.black_player_id)
            for stored_board, _result in self.manual_pairing_start_boards
            if stored_board.white_player_id is not None
        }

    @property
    def can_restore_manual_pairing(self) -> bool:
        """Whether the boards of the round being edited can be put back as
        they were: a team match also has its lineups, which are not kept."""
        return self.manual_pairing_round is not None and not self.is_team_tournament

    def end_manual_pairing(self, pibe: Pibe | None = None) -> None:
        """Stop editing the pairings, logging the breach *pibe* when they
        differ from the pairing engine's."""
        if pibe is not None:
            self.log_pibe(pibe)
        round_ = self.stored_tournament.manual_pairing_round
        self._set_manual_pairing(None, [])
        self.record(JournalAction.MANUAL_PAIRING_ENDED, round_)

    def cancel_manual_pairing(self, round_: int) -> None:
        """*round_* has been unpaired: nothing is left to check, and its
        pairings no longer breach anything."""
        self._delete_pibes(PibeType.MPA, round_)
        if self.stored_tournament.manual_pairing_round == round_:
            self._set_manual_pairing(None, [])

    def _set_manual_pairing(
        self, round_: int | None, boards: list[dict[str, Any]]
    ) -> None:
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_tournament_manual_pairing(self.id, round_, boards)
        self.stored_tournament.manual_pairing_round = round_
        self.stored_tournament.manual_pairing_boards = boards

    @property
    def round_robin_schedule(self) -> RoundRobinSchedule | None:
        """The saved schedule of a round-robin, which its pairings are made
        from."""
        if (data := self.stored_tournament.round_robin_schedule) is None:
            return None
        return RoundRobinSchedule.from_json(data)

    @property
    def round_robin_schedule_draft(self) -> RoundRobinSchedule | None:
        """The schedule being edited, until it is saved or the editing is
        cancelled."""
        if (data := self.stored_tournament.round_robin_schedule_draft) is None:
            return None
        return RoundRobinSchedule.from_json(data)

    def set_round_robin_schedule(
        self,
        schedule: RoundRobinSchedule | None,
        draft: RoundRobinSchedule | None,
    ) -> None:
        schedule_data = schedule.to_json() if schedule is not None else None
        draft_data = draft.to_json() if draft is not None else None
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_tournament_round_robin_schedule(
                self.id, schedule_data, draft_data
            )
        self.stored_tournament.round_robin_schedule = schedule_data
        self.stored_tournament.round_robin_schedule_draft = draft_data

    def _delete_pibes(self, type_: PibeType, round_: int) -> None:
        with EventDatabase(self.event.uniq_id, True) as database:
            database.delete_tournament_stored_pibes(self.id, type_, round_)
        self.stored_tournament.stored_pibes = [
            stored_pibe
            for stored_pibe in self.stored_tournament.stored_pibes
            if (stored_pibe.type, stored_pibe.round_) != (type_, round_)
        ]

    @property
    def pairing_number_members(self) -> dict[int, int]:
        """The player (the team, when teams are paired) each pairing number
        stands for."""
        if self.is_team_tournament and self.pairing_system.paired_by_team:
            return {
                team.pairing_number: team.id
                for team in self.teams
                if team.pairing_number is not None and team.id is not None
            }
        return {
            number: player.id
            for number, player in self.tournament_players_by_pairing_number.items()
            if player.id is not None
        }

    @property
    def pibes(self) -> list[Pibe]:
        """The pairing integrity breaching events, in the order they
        occurred."""
        return [
            Pibe(
                PibeType(stored_pibe.type),
                stored_pibe.round_,
                stored_pibe.description,
                stored_pibe.date,
                stored_pibe.members,
            )
            for stored_pibe in self.stored_tournament.stored_pibes
        ]

    def log_pibe(self, pibe: Pibe) -> None:
        """Log *pibe*, with the player (or team) each pairing number stands
        for now unless it says otherwise."""
        stored_pibe = StoredPibe(
            id=None,
            tournament_id=self.id,
            round_=pibe.round_,
            type=pibe.type,
            description=pibe.description,
            members=pibe.members or self.pairing_number_members,
        )
        with EventDatabase(self.event.uniq_id, True) as database:
            database.add_stored_pibe(stored_pibe)
        self.stored_tournament.stored_pibes.append(stored_pibe)

    @property
    def rating_corrections(self) -> list[RatingCorrection]:
        """The games corrected for the rating report only, by round."""
        return [
            RatingCorrection(
                stored.round_,
                stored.white_player_id,
                stored.black_player_id,
                Result(stored.result),
                stored.date,
            )
            for stored in self.stored_tournament.stored_rating_corrections
        ]

    def rating_correction_for(self, board: Board) -> RatingCorrection | None:
        """The correction of the game on *board* for the rating report."""
        players = {board.white_player_id, board.black_player_id}
        return next(
            (
                correction
                for correction in self.rating_corrections
                if correction.round_ == board.round and correction.player_ids == players
            ),
            None,
        )

    def correct_for_rating(
        self, board: Board, white_player_id: int, result: Result
    ) -> None:
        """Record the game on *board* in the rating report with
        *white_player_id* as white, and the *result* of white, leaving the
        board as the pairings and the standings used it; a game recorded as
        it was played needs no correction."""
        white_id, black_id = board.white_player_id, board.black_player_id
        assert white_id is not None and black_id is not None
        if white_player_id == white_id and result == board.result:
            self.remove_rating_correction(board)
            return
        with journal.not_journaled('replaced by the correction that follows'):
            self.remove_rating_correction(board)
        stored = StoredRatingCorrection(
            id=None,
            tournament_id=self.id,
            round_=board.round,
            white_player_id=white_player_id,
            black_player_id=black_id if white_player_id == white_id else white_id,
            result=result.value,
        )
        with EventDatabase(self.event.uniq_id, True) as database:
            database.add_stored_rating_correction(stored)
            players = self.tournament_players_by_id
            self.record(
                JournalAction.RATING_CORRECTION_SET,
                board.round,
                board_id=board.id,
                data={
                    'white': players[stored.white_player_id].full_name,
                    'black': players[stored.black_player_id].full_name,
                    'result': int(result),
                },
            )
        self.stored_tournament.stored_rating_corrections.append(stored)
        self.stored_tournament.stored_rating_corrections.sort(
            key=lambda correction: correction.round_
        )

    def remove_rating_correction(self, board: Board) -> None:
        white_id, black_id = board.white_player_id, board.black_player_id
        assert white_id is not None and black_id is not None
        corrected = any(
            stored.round_ == board.round
            and {stored.white_player_id, stored.black_player_id} == {white_id, black_id}
            for stored in self.stored_tournament.stored_rating_corrections
        )
        with EventDatabase(self.event.uniq_id, True) as database:
            database.delete_stored_rating_correction(
                self.id, board.round, (white_id, black_id)
            )
            if corrected:
                white, black = self.journal_game(board)
                self.record(
                    JournalAction.RATING_CORRECTION_REMOVED,
                    board.round,
                    board_id=board.id,
                    data={'white': white, 'black': black},
                )
        self.stored_tournament.stored_rating_corrections = [
            stored
            for stored in self.stored_tournament.stored_rating_corrections
            if stored.round_ != board.round
            or {stored.white_player_id, stored.black_player_id} != {white_id, black_id}
        ]

    @property
    def log_entries(
        self,
    ) -> list[Pibe | RatingCorrection | FullPointBye | ScheduleBreach]:
        """What the log lists: the pairing integrity breaching events, the
        games corrected for the rating report, the full-point byes, then the
        rules the saved round-robin schedule breaks."""
        return [
            *self.pibes,
            *self.rating_corrections,
            *self.full_point_byes,
            *self.schedule_breaches,
        ]

    @property
    def schedule_breaches(self) -> list[ScheduleBreach]:
        """The rules the saved schedule of a custom round-robin breaks, for
        the participants as they are."""
        from data.pairings.engines import ScheduledRoundRobin

        engine = self.pairing_variation.engine
        if not isinstance(engine, ScheduledRoundRobin) or engine.follows_berger_tables:
            return []
        schedule = self.round_robin_schedule
        if schedule is None or not engine.schedule_fits(self, schedule):
            return []
        return [
            ScheduleBreach(violation, engine.encounters)
            for violation in engine.schedule_violations(self, schedule)
            if violation.forceable
        ]

    @property
    def full_point_byes(self) -> list[FullPointBye]:
        if self.is_team_tournament and self.pairing_system.paired_by_team:
            return [
                FullPointBye(round_, team_id=team_board.stored_team_board.team_a_id)
                for round_ in range(1, self.rounds + 1)
                for team_board in self.get_round_team_boards(round_)
                if team_board.stored_team_board.team_b_id is None
                and team_board.stored_team_board.bye_type == TeamByeType.FPB
            ]
        return [
            FullPointBye(round_, player_id=player.id)
            for round_ in range(1, self.rounds + 1)
            for player in self.sorted_tournament_players
            if (pairing := player.pairings.get(round_)) is not None
            and pairing.full_point_bye
        ]

    @property
    def secondary_score_for_colours(self) -> bool:
        """Whether the secondary score breaks ties when deciding which
        team is the "first team" for colour allocation (§1.2.1, §4.3).
        Default: on, per §1.2.2."""
        return bool(self.stored_tournament.secondary_score_for_colours)

    @property
    def team_colour_type(self) -> TeamColourType:
        """FIDE C.04.6 §1.7 colour-allocation rule. Default: Type A
        (board-by-board flip)."""
        raw = self.stored_tournament.team_colour_type
        if raw:
            return TeamColourType(raw)
        return TeamColourType.A

    @property
    def color_pattern(self) -> str | None:
        return self.stored_tournament.color_pattern

    def team_a_colour(self, board_index: int) -> BoardColor:
        """The colour team A takes on the 0-based *board_index* of its
        matches: the one of the colour pattern, alternating from White past
        its end."""
        pattern = self.color_pattern or ''
        if 0 <= board_index < len(pattern):
            team_a_is_white = pattern[board_index] == BoardColor.WHITE.value
        else:
            team_a_is_white = board_index % 2 == 0
        return BoardColor.WHITE if team_a_is_white else BoardColor.BLACK

    @cached_property
    def point_adjustments(self) -> PointAdjustments:
        return PointAdjustments(self)

    @cached_property
    def team_scoring(self) -> TeamScoring:
        from data.teams.team_scoring import TeamScoring

        return TeamScoring(self)

    def team_standings(self, *, after_round: int | None = None) -> list[TeamStanding]:
        return self.team_scoring.standings(after_round=after_round)

    def team_records(self, *, after_round: int | None = None) -> list[TeamRecord]:
        return self.team_scoring.records(after_round=after_round)

    def team_tie_break_context(self) -> TeamTieBreakContext:
        return self.team_scoring.tie_break_context()

    def team_totals_after(self, after_round: int) -> dict[int, tuple[float, float]]:
        return self.team_scoring.totals_after(after_round)

    def team_totals_in(self, rounds: range) -> dict[int, tuple[float, float]]:
        return self.team_scoring.totals_in(rounds)

    @cached_property
    def teams_by_id(self) -> dict[int, Team]:
        return {
            team.id: team
            for team in self.event.teams_by_id.values()
            if team.tournament_id == self.id
        }

    @property
    def teams(self) -> Collection[Team]:
        return self.teams_by_id.values()

    @cached_property
    def team_count(self) -> int:
        return len(self.teams_by_id)

    @cached_property
    def sorted_teams(self) -> list[Team]:
        return sorted(self.teams, key=attrgetter('name'))

    @property
    def teams_in_pairing_order(self) -> list[Team]:
        """Teams ordered by pairing number then id — the same order the
        fixed-table letters (A, B, …) follow, so a letter-labelled list
        reads in sequence."""
        return sorted(
            self.teams,
            key=lambda team: (
                team.pairing_number
                if team.pairing_number is not None
                else float('inf'),
                team.id,
            ),
        )

    @cached_property
    def teams_by_pairing_number(self) -> dict[int, Team]:
        return {
            team.pairing_number: team
            for team in self.teams
            if team.pairing_number is not None
        }

    # -------------------------------------------------------------------------
    # Prohibited pairings
    # -------------------------------------------------------------------------

    @cached_property
    def prohibited_pairings(self) -> ProhibitedPairings:
        return ProhibitedPairings(self)

    def pairing_dimensions(self) -> list[PairingDimension]:
        """All grouping dimensions applicable to this tournament: the
        core ones plus any contributed by enabled plugins, filtered to
        match this tournament's individual/team nature."""
        from data.pairing_dimensions import core_pairing_dimensions
        from plugins.manager import plugin_manager

        dimensions = list(core_pairing_dimensions())
        for plugin_result in plugin_manager.hook_for_event(
            self.event, 'get_prohibited_pairing_dimensions'
        )():
            if plugin_result:
                dimensions.extend(plugin_result)
        return [d for d in dimensions if d.is_team == self.is_team_tournament]

    # -------------------------------------------------------------------------
    # Team boards and records
    # -------------------------------------------------------------------------

    def clear_team_cache(self) -> None:
        Utils.reset_cached_properties(
            self,
            'teams_by_id',
            'sorted_teams',
            'teams_by_pairing_number',
            'team_boards_by_id',
            'team_boards_by_round',
            'team_match_by_team_and_round',
            'team_pairing_blocks',
        )

    @cached_property
    def team_boards_by_id(self) -> dict[int, TeamBoard]:
        return {
            stored_team_board.id: TeamBoard(self, stored_team_board)
            for stored_team_boards in (
                self.stored_tournament.stored_team_boards_by_round.values()
            )
            for stored_team_board in stored_team_boards
            if stored_team_board.id is not None
        }

    @cached_property
    def team_boards_by_round(self) -> dict[int, list[TeamBoard]]:
        result: dict[int, list[TeamBoard]] = {}
        for team_board in self.team_boards_by_id.values():
            result.setdefault(team_board.round, []).append(team_board)
        for round_team_boards in result.values():
            round_team_boards.sort(key=lambda tb: (tb.index is None, tb.index or 0))
        return result

    def get_round_team_boards(self, round_: int) -> list[TeamBoard]:
        return self.team_boards_by_round.get(round_, [])

    @cached_property
    def team_match_by_team_and_round(self) -> dict[tuple[int, int], TeamBoard]:
        """``(team_id, round)`` → the team's match that round, byes left
        out: a bye envelope has no opponent and no boards to read a
        lineup from. Both of a match's teams are keyed to it.

        Looking a team's match up runs on every lineup read, so it is an
        index rather than a scan of the round's matches. What it keys on
        is fixed when a match is created, and the paths that pair, unpair
        or bye a team all clear the team cache."""
        matches: dict[tuple[int, int], TeamBoard] = {}
        for team_board in self.team_boards_by_id.values():
            stb = team_board.stored_team_board
            if stb.team_b_id is None:
                continue
            matches.setdefault((stb.team_a_id, team_board.round), team_board)
            matches.setdefault((stb.team_b_id, team_board.round), team_board)
        return matches

    @cached_property
    def team_pairing_blocks(self) -> list[TeamPairingBlock]:
        return [
            TeamPairingBlock(self, stored_block)
            for stored_block in self.stored_tournament.stored_team_pairing_blocks
        ]

    def get_round_team_pairing_blocks(self, round_: int) -> list[TeamPairingBlock]:
        return [
            block
            for block in self.team_pairing_blocks
            if block.applies_to_round(round_)
        ]

    def is_team_pair_blocked(self, team_a_id: int, team_b_id: int, round_: int) -> bool:
        return any(
            block.involves(team_a_id, team_b_id)
            for block in self.get_round_team_pairing_blocks(round_)
        )

    # -------------------------------------------------------------------------
    # Pairing settings
    # -------------------------------------------------------------------------

    @property
    def stored_pairing_settings(self) -> dict[str, Any]:
        return self.stored_tournament.pairing_settings

    @cached_property
    def pairing_settings(self) -> dict[str, Any]:
        return {
            setting.id: setting.get_value(self)
            for setting in self.pairing_variation.settings
        }

    @property
    def pairing_warning_message(self) -> str | None:
        """Warning to display at global pairing level."""
        plugin_warning = plugin_manager.hook_for_event(
            self.event, 'get_tournament_pairing_warning_message'
        )(tournament=self)
        if plugin_warning:
            return cast(str | None, plugin_warning)
        return None

    def set_valid_pairing_settings(self) -> None:
        modified_settings: dict[str, Any] = {}
        for setting in self.pairing_variation.settings:
            if setting.is_valid(self):
                continue
            modified_settings[setting.id] = setting.to_stored_value(
                setting.default_value(self)
            )
        if modified_settings:
            with journal.not_journaled('settings given their default value'):
                self.update_pairing_settings(
                    self.stored_pairing_settings | modified_settings
                )

    def update_pairing_settings(self, pairing_settings: dict[str, Any]) -> None:
        changed = self.stored_pairing_settings != pairing_settings
        with EventDatabase(self.event.uniq_id, write=True) as database:
            database.set_tournament_pairing_settings(self.id, pairing_settings)
            if changed:
                self.record(
                    JournalAction.PAIRING_SETTINGS_CHANGED, self.current_round or None
                )
        self.stored_tournament.pairing_settings = pairing_settings
        Utils.reset_cached_properties(self, 'pairing_settings')

    @contextmanager
    def previewing_pairing_settings(
        self, pairing_settings: dict[str, Any]
    ) -> Iterator[None]:
        """Read the tournament with *pairing_settings* in place of the
        stored ones, without saving them. The block must not await: the
        loaded tournament is shared by every request."""
        stored_pairing_settings = self.stored_tournament.pairing_settings
        self.stored_tournament.pairing_settings = pairing_settings
        Utils.reset_cached_properties(self, 'pairing_settings')
        try:
            yield
        finally:
            self.stored_tournament.pairing_settings = stored_pairing_settings
            Utils.reset_cached_properties(self, 'pairing_settings')

    def get_pairing_settings_data_errors(self, data: dict[str, str]) -> dict[str, Any]:
        return self.pairing_variation.get_settings_data_errors(self, data)

    # -------------------------------------------------------------------------
    # Tie-breaks
    # -------------------------------------------------------------------------

    @cached_property
    def tie_break_configuration(self) -> TieBreakConfiguration:
        return TieBreakConfiguration(self)

    @property
    def tie_breaks(self) -> list[TieBreak]:
        """The ranking criteria in force, in order."""
        return self.tie_break_configuration.ranking

    @property
    def tie_breaks_by_id(self) -> dict[int, TieBreak]:
        """Every stored tie-break, keyed by id, in order."""
        return self.tie_break_configuration.by_id

    @property
    def team_tie_breaks(self) -> list[TieBreak]:
        return self.tie_break_configuration.team

    @property
    def team_ranking_tie_breaks(self) -> list[TieBreak]:
        return self.tie_break_configuration.team_ranking

    @property
    def advancement_tie_breaks(self) -> list[TieBreak]:
        return self.tie_break_configuration.advancement

    @property
    def leading_tie_break(self) -> TieBreak:
        return self.tie_break_configuration.leading

    @property
    def tie_break_config_purpose(self) -> TieBreakPurpose:
        return self.tie_break_configuration.purpose

    def tie_break_acronym(self, tie_break: TieBreak) -> str:
        return self.tie_break_configuration.acronym(tie_break)

    # -------------------------------------------------------------------------
    # Criteria
    # -------------------------------------------------------------------------

    @cached_property
    def criteria(self) -> list[TournamentCriterion]:
        criteria: list[TournamentCriterion] = []
        for criteria_id, stored_value in self.stored_tournament.criteria.items():
            try:
                criterion = TournamentCriterionManager(self.event).get_object(
                    criteria_id
                )
                value = criterion.value_from_stored_value(stored_value)
                criterion.set_value(value)
                criteria.append(criterion)
            except KeyError:
                logger.exception(f'Unknown criterion [{criteria_id}].')
        return criteria

    @cached_property
    def num_players_not_matching_criteria(self) -> int:
        """Return the number of players matching all criteria of this tournament."""
        return sum(
            not player.matches_tournament_criteria for player in self.tournament_players
        )

    def player_matches_criteria(self, tournament_player: TournamentPlayer) -> bool:
        """Check if the player matches all criteria of this tournament."""
        return all(
            criterion.is_player_included_function(tournament_player)
            for criterion in self.criteria
        )

    @property
    def sorted_criteria(self) -> list[TournamentCriterion]:
        return sorted(self.criteria, key=lambda criteria: criteria.id)

    @property
    def criteria_string(self) -> str:
        return ', '.join(criterion.full_name for criterion in self.criteria)

    # -------------------------------------------------------------------------
    # Prize groups
    # -------------------------------------------------------------------------

    @property
    def prize_groups(self) -> Collection[PrizeGroup]:
        return self.prize_groups_by_id.values()

    @property
    def sorted_prize_groups(self) -> list[PrizeGroup]:
        return sorted(
            self.prize_groups,
            key=lambda group: (
                group.main_category is None,
                -len(group.categories),
                group.id,
            ),
        )

    def get_prizes_assigned_to_players_by_group_id_by_category_id(
        self,
        monetary_only: bool,
    ) -> dict[int, dict[int, list[AssignedPrize]]]:
        result: dict[int, dict[int, list[AssignedPrize]]] = {}
        for prize_group in self.sorted_prize_groups:
            prizes_assigned_to_players_by_category_id: dict[
                int, list[AssignedPrize]
            ] = prize_group.get_prizes_assigned_to_players_by_category_id(monetary_only)
            if prizes_assigned_to_players_by_category_id:
                result[prize_group.id] = prizes_assigned_to_players_by_category_id
        return result

    @property
    def main_prize_category(self) -> PrizeCategory | None:
        return next(
            (
                prize_group.main_category
                for prize_group in self.prize_groups
                if prize_group.main_category
            ),
            None,
        )

    @cached_property
    def prize_groups_by_id(self) -> dict[int, PrizeGroup]:
        prize_groups_by_id = {}
        for stored_prize_group in self.stored_tournament.stored_prize_groups:
            assert stored_prize_group.id is not None
            prize_groups_by_id[stored_prize_group.id] = PrizeGroup(
                self, stored_prize_group
            )
        return prize_groups_by_id

    def add_prize_group(self, stored_prize_group: StoredPrizeGroup) -> PrizeGroup:
        with EventDatabase(self.event.uniq_id, True) as database:
            object_id = database.add_stored_prize_group(stored_prize_group)
        stored_prize_group.id = object_id
        prize_group = PrizeGroup(self, stored_prize_group)
        self.prize_groups_by_id[object_id] = prize_group
        return prize_group

    def delete_prize_group(self, prize_group_id: int) -> None:
        with EventDatabase(self.event.uniq_id, True) as database:
            database.delete_stored_prize_group(prize_group_id)

        if prize_group_id in self.prize_groups_by_id:
            del self.prize_groups_by_id[prize_group_id]

    def get_unused_prize_group_name(self, base_name: str | None = None) -> str:
        return Utils.get_unused_item_name(
            base_name or _('New group'),
            (group.name for group in self.prize_groups),
        )

    def copy_prize_group(self, source: PrizeGroup) -> PrizeGroup:
        """Add a copy of a prize group of this tournament or of another one,
        with its categories."""
        prize_group = self.add_prize_group(
            StoredPrizeGroup(
                id=None,
                tournament_id=self.id,
                name=self.get_unused_prize_group_name(source.name),
            )
        )
        for category in source.sorted_categories:
            prize_group.copy_category(category)
        return prize_group

    @property
    def total_monetary_prize_value(self) -> float:
        return sum(group.total_monetary_value for group in self.prize_groups)

    @property
    def total_non_monetary_prize_value(self) -> float:
        return sum(group.total_non_monetary_value for group in self.prize_groups)

    def format_total_monetary_prize_value(self, currency: str) -> str:
        return Utils.currency_value_str(self.total_monetary_prize_value, currency)

    def format_total_non_monetary_prize_value(self, currency: str) -> str:
        return Utils.currency_value_str(self.total_non_monetary_prize_value, currency)

    # -------------------------------------------------------------------------
    # Players
    # -------------------------------------------------------------------------

    @property
    def tournament_players(self) -> Collection[TournamentPlayer]:
        return self.tournament_players_by_id.values()

    @cached_property
    def player_count(self) -> int:
        return len(self.tournament_players_by_id)

    # -------------------------------------------------------------------------
    # Seats
    # -------------------------------------------------------------------------
    # A round-robin is played seat by seat: a player who leaves can be
    # replaced, the newcomer taking over the seat, its Berger number and its
    # opponents. A seat is known by the id of the player who held it first.

    @cached_property
    def replacements_by_replaced_id(self) -> dict[int, TournamentPlayer]:
        """The players who replaced another, by the id of the one replaced."""
        players = self.tournament_players_by_id
        return {
            replaced_id: player
            for player in players.values()
            if (replaced_id := player.stored_tournament_player.replaces_player_id)
            in players
        }

    @cached_property
    def seat_ids(self) -> list[int]:
        """The seats of the tournament, by the id of their first holder."""
        return [
            player.id
            for player in self.tournament_players
            if player.replaced_player is None
        ]

    @cached_property
    def seat_count(self) -> int:
        """The participants a round-robin is played between: its players,
        a replacement taking the seat of the player they replaced."""
        return len(self.seat_ids)

    @property
    def has_replacements(self) -> bool:
        return bool(self.replacements_by_replaced_id)

    def seat_of(self, player_id: int) -> int:
        """The seat of the player *player_id*."""
        players = self.tournament_players_by_id
        seat = player_id
        while (player := players.get(seat)) is not None and (
            replaced := player.replaced_player
        ) is not None:
            seat = replaced.id
        return seat

    def seat_players(self, seat: int) -> list[TournamentPlayer]:
        """The players who held the seat *seat*, in the order they took it."""
        player = self.tournament_players_by_id.get(seat)
        players: list[TournamentPlayer] = []
        while player is not None:
            players.append(player)
            player = self.replacements_by_replaced_id.get(player.id)
        return players

    def seat_holder(self, seat: int, round_: int) -> int:
        """The id of the player holding the seat *seat* in *round_*."""
        holder = seat
        for player in self.seat_players(seat)[1:]:
            if (player.replaced_from_round or 0) > round_:
                break
            holder = player.id
        return holder

    @cached_property
    def exclusive_player_ids(self) -> set[int]:
        """The players this tournament would take with it if deleted:
        those it holds and no other tournament of the event does. Players
        are event-level, so one entered in several tournaments stays.

        Team rosters count: a team tournament stores no
        ``tournament_player`` rows, but the loader synthesises them from
        team membership, so ``tournament_players_by_id`` holds them all.
        """
        other_player_ids: set[int] = set()
        for tournament in self.event.tournaments_by_id.values():
            if tournament.id != self.id:
                other_player_ids |= set(tournament.tournament_players_by_id)
        return set(self.tournament_players_by_id) - other_player_ids

    @cached_property
    def tournament_players_by_fide_id(self) -> dict[int, TournamentPlayer]:
        return {
            tournament_player.fide_id: tournament_player
            for tournament_player in self.tournament_players
            if tournament_player.fide_id
        }

    @cached_property
    def tournament_players_by_starting_rank(self) -> dict[int, TournamentPlayer]:
        ordered_players = sorted(
            self.tournament_players,
            key=lambda player: player.starting_rank_sort_key,
        )
        return dict(enumerate(ordered_players, start=1))

    @cached_property
    def pairing_numbers(self) -> PairingNumbers:
        return PairingNumbers(self)

    @property
    def tournament_players_by_pairing_number(self) -> dict[int, TournamentPlayer]:
        return self.pairing_numbers.by_number

    def set_tournament_players_pairing_numbers(self) -> None:
        self.pairing_numbers.assign()

    @cached_property
    def sorted_tournament_players(self) -> list[TournamentPlayer]:
        return sorted(
            self.tournament_players,
            key=attrgetter('name_sort_key'),
        )

    @cached_property
    def sorted_tournament_players_without_unpaired(self) -> list[TournamentPlayer]:
        unpaired_ids = [
            tournament_player.id
            for tournament_player in self.get_unpaired_tournament_players(self.boards)
        ]
        return [
            player
            for player in self.sorted_tournament_players
            if player.id not in unpaired_ids
        ]

    @property
    def ex_aequo_rank_by_player_id(self) -> dict[int, int]:
        self.ranking.ensure_computed()
        return self.ranking.ex_aequo_rank_by_player_id

    @property
    def min_player_rating(self) -> int | None:
        if not self.tournament_players:
            return None
        return min(player.rating for player in self.tournament_players)

    @property
    def max_player_rating(self) -> int | None:
        if not self.tournament_players:
            return None
        return max(player.rating for player in self.tournament_players)

    @property
    def average_player_rating(self) -> float:
        if not self.tournament_players:
            return 0
        return sum(player.rating for player in self.tournament_players) / len(
            self.tournament_players
        )

    # -------------------------------------------------------------------------
    # Counters
    # -------------------------------------------------------------------------

    @cached_property
    def gender_counts(self) -> Counter[PlayerGender]:
        """Returns the number of players by gender."""
        counter: Counter[PlayerGender] = Counter[PlayerGender]()
        for player in self.tournament_players:
            counter[player.gender] += 1
        return counter

    @cached_property
    def federation_counts(self) -> Counter[str]:
        """Returns the number of players by federation."""
        counter: Counter[str] = Counter[str]()
        for player in self.tournament_players:
            counter[player.federation.name] += 1
        return counter

    @cached_property
    def club_counts(self) -> Counter[str]:
        """Returns the number of players by club."""
        counter: Counter[str] = Counter[str]()
        for player in self.tournament_players:
            counter[player.club.name] += 1
        return counter

    @cached_property
    def category_counts(self) -> Counter[PlayerCategory]:
        counter = Counter[PlayerCategory]()
        for player in self.tournament_players:
            counter[player.category] += 1
        return counter

    @cached_property
    def rating_type_counts(self) -> Counter[PlayerRatingType]:
        counter = Counter[PlayerRatingType]()
        for player in self.tournament_players:
            counter[player.rating_type] += 1
        return counter

    @cached_property
    def check_in_status_grouped_counts(self) -> Counter[CheckInStatus]:
        return self.check_in_status_grouped_counts_for_round(
            self.arbiter_current_round + 1
        )

    def check_in_status_grouped_counts_for_round(
        self, round_: int
    ) -> Counter[CheckInStatus]:
        counter = Counter[CheckInStatus]()
        for player in self.tournament_players:
            status = player.check_in_status_for_round(round_)
            if status not in (CheckInStatus.ABSENT, CheckInStatus.PRESENT):
                status = CheckInStatus.NEXT_ROUND_BYE
            counter[status] += 1
        return counter

    @cached_property
    def unrated_count(self) -> int:
        return sum(player.rating == 0 for player in self.tournament_players)

    @cached_property
    def estimated_count(self) -> int:
        return sum(player.estimated for player in self.tournament_players)

    # -------------------------------------------------------------------------
    # Arbiters
    # -------------------------------------------------------------------------

    @property
    def chief_arbiter(self) -> Account | None:
        for account in self.event.accounts_by_id.values():
            role = account.get_role(RoleType.CHIEF_ARBITER)
            if role and role.tournament_ids and self.id in role.tournament_ids:
                return account
        return None

    @property
    def deputy_arbiters(self) -> list[Account]:
        return [
            account
            for account in self.event.accounts_by_id.values()
            if (
                (role := account.get_role(RoleType.DEPUTY_ARBITER))
                and role.tournament_ids
                and self.id in role.tournament_ids
            )
        ]

    @property
    def arbiters(self) -> list[Account]:
        return [
            account
            for account in self.event.accounts_by_id.values()
            if (
                (role := account.get_role(RoleType.ARBITER))
                and role.tournament_ids
                and self.id in role.tournament_ids
            )
        ]

    # -------------------------------------------------------------------------
    # Points
    # -------------------------------------------------------------------------

    @property
    def point_values(self) -> dict[Result, float]:
        return self.point_system.game_points

    @property
    def team_game_points(self) -> dict[Result, float]:
        return self.point_system.team_game_points

    @property
    def is_standard_point_system_used(self) -> bool:
        return self.point_system.is_standard

    @property
    def pab_equivalent_result(self) -> Result:
        return self.point_system.pab_equivalent_result

    @property
    def win_points(self) -> float:
        return self.point_system.win

    @property
    def draw_points(self) -> float:
        return self.point_system.draw

    @property
    def loss_points(self) -> float:
        return self.point_system.loss

    @property
    def pab_points(self) -> float:
        return self.point_system.pab

    @property
    def zpb_points(self) -> float:
        return self.point_system.zpb

    @property
    def team_bye_is_rest(self) -> bool:
        return self.point_system.bye_is_rest

    @property
    def team_pab_game_points(self) -> float:
        return self.point_system.team_pab_game_points

    def print_real_points(self, round_: int | None = None) -> bool:
        if round_ is None:
            round_ = self.current_round
        return self.pairing_variation.print_real_points(self, round_)

    @property
    def hide_pairing_points(self) -> bool:
        """Whether the pairing table hides the running points columns. Team
        systems that pair whole teams keep points on the team block, not the
        board rows; and a knock-out ranks by the round reached, not points, so
        its pairing table has no points to show for players or teams."""
        return (
            self.event.is_team_event and self.pairing_system.paired_by_team
        ) or self.pairing_system.eliminates_participants

    @property
    def hide_team_block_points(self) -> bool:
        """Whether the team blocks of the pairing table hide the running score
        of each team. A knock-out ranks by the round reached, not points, so it
        has no score to show; every other team system does."""
        return self.pairing_system.eliminates_participants

    def set_tournament_player_points(
        self, tournament_player: TournamentPlayer, *, before_round: int
    ) -> None:
        """Sets the points of a player before round *before_round*."""
        if self.pairing_system.id == 'KEIZER':
            # A Keizer total is not a game-point count; it comes from the
            # whole-table scorer. Points and board-ordering points are the
            # same figure — board 1 is the leader.
            total = self.keizer_scorer.total(
                tournament_player, after_round=before_round - 1
            )
            tournament_player.points = total
            tournament_player.vpoints = total
            return
        vpoints = self.player_virtual_points(tournament_player, at_round=before_round)
        tournament_player.compute_points(before_round=before_round)
        assert tournament_player.points is not None
        tournament_player.vpoints = tournament_player.points + vpoints

    @property
    def keizer_scorer(self) -> KeizerScorer:
        """The whole-table Keizer scorer, rebuilt after the per-player
        compute caches are cleared so it always reflects current results."""
        if self._keizer_scorer is None:
            from data.pairings.keizer import KeizerScorer

            self._keizer_scorer = KeizerScorer(self)
        return self._keizer_scorer

    def reset_keizer_scorer(self) -> None:
        """Forget the Keizer scorer, so the next read rebuilds it from the
        current results."""
        self._keizer_scorer = None

    def player_virtual_points(
        self, tournament_player: TournamentPlayer, *, at_round: int
    ) -> float:
        if self.pairing_variation.vpoints_use_pairing_numbers:
            self.set_tournament_players_pairing_numbers()
        return self.pairing_variation.compute_virtual_points(
            self, tournament_player, at_round
        )

    def team_primary_score_before_round(self, team_id: int, round_: int) -> float:
        """The team's cumulative primary score (match points or game
        points, per :attr:`primary_score`) at the start of ``round_``
        — i.e. after rounds 1..``round_``−1 have been accounted for.
        Returns ``0.0`` for teams with no prior team_board entries."""
        totals = self.team_totals_after(round_ - 1)
        mp, gp = totals.get(team_id, (0.0, 0.0))
        return mp if self.primary_score == ScoreType.MATCH_POINTS else gp

    # -------------------------------------------------------------------------
    # Progress
    # -------------------------------------------------------------------------

    @cached_property
    def arbiter_current_round(self) -> int:
        """The round in play for the arbiter, published or not."""
        return self.pairing_system.current_round(self)

    @cached_property
    def current_round(self) -> int:
        if self.event.public_view:
            return min(self.arbiter_current_round, self.published_round)
        return self.arbiter_current_round

    @property
    def published_round(self) -> int:
        """The last round shown on the screens and whose results are sent to
        the online services."""
        return min(self.stored_tournament.published_round, self.last_paired_round)

    @property
    def last_shown_round(self) -> int:
        """The last round whose pairings are shown. Predetermined pairings
        are known in advance, so every paired round is, published or not."""
        if self.pairing_system.predetermined_pairings:
            return self.last_paired_round
        return self.current_round

    def hides_round_results(self, round_: int) -> bool:
        """Whether the results of ``round_`` are kept from the public: those
        of the rounds after the last published one."""
        return (
            self.event.public_view and round_ > self.stored_tournament.published_round
        )

    def unfinished_round_before(self, round_: int) -> int | None:
        """The first round before ``round_`` still waiting for results."""
        return next(
            (r for r in range(1, round_) if not self.is_round_finished(r)), None
        )

    def can_publish_round(self, round_: int) -> bool:
        """Publishing a round publishes the rounds before it too, once every
        round before it is finished."""
        rounds = range(self.published_round + 1, round_ + 1)
        return (
            bool(rounds)
            and all(self.round_has_pairings(r) for r in rounds)
            and self.manual_pairing_round not in rounds
            and self.unfinished_round_before(round_) is None
        )

    def awaits_publication(self, round_: int) -> bool:
        """Whether ``round_`` has to be published before its results are
        entered, the screens or the online services showing the tournament."""
        return round_ > self.published_round and (
            self.shown_on_screens or self.uploaded_online
        )

    def can_unpublish_round(self, round_: int) -> bool:
        return (
            round_ > 0
            and round_ == self.published_round
            and not self.round_has_played_result(round_)
        )

    @property
    def imported_published_round(self) -> int:
        """The rounds of an imported tournament were public where they come
        from: up to the last one paired, or, for a system pairing every
        round at once, up to the last one with a result."""
        if self.pairing_system.round_per_round_pairing_generation:
            return self.last_paired_round
        return next(
            (
                round_
                for round_ in reversed(range(1, self.rounds + 1))
                if self.round_has_played_result(round_)
            ),
            1 if self.has_pairings else 0,
        )

    @cached_property
    def shown_on_screens(self) -> bool:
        return any(
            family.tournament_id == self.id for family in self.event.families
        ) or any(
            screen_set.tournament_id == self.id
            for screen in self.event.basic_screens
            for screen_set in screen.screen_sets
        )

    @cached_property
    def uploaded_online(self) -> bool:
        """Whether the tournament is set up to be uploaded to an online
        service."""
        return any(
            plugin_manager.hook_for_event(self.event, 'is_tournament_uploaded')(
                tournament=self
            )
        )

    def set_published_round(self, round_: int) -> None:
        old_round = self.stored_tournament.published_round
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_tournament_published_round(self.id, round_)
            if round_ > old_round:
                self.record(JournalAction.ROUND_PUBLISHED, round_)
            elif round_ < old_round:
                self.record(JournalAction.ROUND_UNPUBLISHED, old_round)
        self.stored_tournament.published_round = round_

    @property
    def max_ranking_round(self) -> int:
        if not self.started:
            return 0
        if self.finished:
            # A tournament that ends before its last reserved round (a double
            # elimination whose grand final needs no reset) still ranks as of
            # that last round — it is finished, just never paired, so its
            # standings are the final ones.
            return self.rounds
        if self.playing:
            return self.current_round - 1
        return self.current_round

    @property
    def started(self) -> bool:
        return self.current_round != 0

    @property
    def finished(self) -> bool:
        if self.current_round == self.rounds and not self.playing:
            return True
        # A system may end early: a double elimination whose grand final the
        # winners' champion wins skips its reserved reset round, so the last
        # round is played but never reached. The pairing system decides.
        return self.pairing_system.tournament_is_over(self)

    @property
    def is_last_round(self) -> bool:
        return self.current_round == self.rounds

    def is_round_in_tournament(self, round_: int) -> bool:
        return 1 <= round_ <= self.rounds

    def round_label(self, round_: int) -> str | None:
        """The name of a whole round for the round navigation — a knock-out's
        stage ('Semifinals', 'Upper Bracket Final', …). ``None`` for a system
        whose rounds have no name of their own."""
        label = getattr(self.pairing_variation.engine, 'round_label', None)
        return label(self, round_) if label is not None else None

    @cached_property
    def has_results(self) -> bool:
        return any(
            self.round_has_result(round_) for round_ in range(1, self.rounds + 1)
        )

    @cached_property
    def has_pairings(self) -> bool:
        return any(
            self.round_has_pairings(round_) for round_ in range(1, self.rounds + 1)
        )

    @cached_property
    def is_fully_paired(self) -> bool:
        return all(self.is_round_paired(round_) for round_ in range(1, self.rounds + 1))

    @cached_property
    def last_paired_round(self) -> int:
        return next(
            (
                round_
                for round_ in reversed(range(1, self.rounds + 1))
                if self.round_has_pairings(round_)
            ),
            0,
        )

    @cached_property
    def playing(self) -> bool:
        return self.is_round_in_tournament(
            self.current_round
        ) and not self.is_round_finished(self.current_round)

    @cached_property
    def knockout(self) -> KnockoutView:
        """The knock-out-specific facet of this tournament — advancement, the
        round-reached standings, the bracket tie-resolution display and the
        manual-winner writers. See
        :class:`~data.pairings.knockout_helpers.view.KnockoutView`."""
        from data.pairings.knockout_helpers.view import KnockoutView

        return KnockoutView(self)

    @cached_property
    def big_tournament_exemption(self) -> BigTournamentExemption:
        """1.4.3d Swiss exception — see data.norms for the calculation.

        Cached on the Tournament instance so the per-applicant searcher
        can read it cheaply for every player.
        """
        return compute_big_tournament_exemption(self)

    @cached_property
    def high_level_tournament(self) -> bool:
        """1.5.6a — see data.norms for the calculation.

        Cached on the Tournament instance for per-applicant lookup.
        """
        return compute_high_level_tournament(self)

    @property
    def has_titled_players(self) -> bool:
        return any(
            player.strongest_title != PlayerTitle.NONE
            for player in self.tournament_players
        )

    @property
    def has_norm_eligible_titled_players(self) -> bool:
        return any(
            not player.held_titles.isdisjoint(TitleNorm.TITLE_HOLDERS)
            for player in self.tournament_players
        )

    # -------------------------------------------------------------------------
    # Rounds
    # -------------------------------------------------------------------------

    def set_for_round(
        self,
        round_: int | None = None,
        *,
        only_players: list[TournamentPlayer] | None = None,
    ) -> None:
        """Prepare a round, optionally limiting point calculation to *only_players*.

        A full-page render must recompute the full field after a limited pass.
        """
        if round_ is None:
            round_ = self.current_round
        self._compute_caching_enabled = True
        try:
            self.reset_keizer_scorer()
            for player in self.tournament_players:
                player.clear_compute_caches()
            players_to_compute = (
                self.tournament_players if only_players is None else only_players
            )
            for player in players_to_compute:
                self.set_tournament_player_points(player, before_round=round_)
            board_numbers = self._round_board_numbers(round_)
            for board in self.get_round_boards(round_):
                if board.stored_board.id is not None:
                    number = board_numbers[board.id]
                else:
                    number = board.fixed_number or board.standard_number
                white_tp = board.optional_white_tournament_player
                if white_tp is not None:
                    white_tp.set_board(board.index, number, BoardColor.WHITE)
                if board.black_tournament_player:
                    board.black_tournament_player.set_board(
                        board.index, number, BoardColor.BLACK
                    )
            plugin_manager.hook_for_event(self.event, 'set_for_round')(
                tournament=self, round_=round_
            )
        finally:
            self._compute_caching_enabled = False

    def generate_round_pairings(
        self, at_round: int, partial_pairings: bool = False
    ) -> str:
        if not partial_pairings and self.round_has_pairings(at_round):
            return _(
                'Round {round} is already paired. Unpair it before pairing it again.'
            ).format(round=at_round)
        with journal.not_journaled('fixed by the pairing of the round'):
            self.persist_pairing_variation()
            self.persist_automatic_rounds()
        error = self.pairing_variation.engine.generate_pairings(
            self, at_round, partial_pairings
        )
        if not error:
            self.record_round_paired(at_round, partial_pairings)
        return error

    def record(
        self,
        action: JournalAction,
        round_: int | None = None,
        *,
        board_id: int | None = None,
        player_id: int | None = None,
        team_id: int | None = None,
        data: dict[str, Any] | None = None,
        text: str | None = None,
    ) -> None:
        """Journal *action*, done to this tournament."""
        journal.record(
            self.event.uniq_id,
            action,
            tournament=self,
            round_=round_,
            board_id=board_id,
            player_id=player_id,
            team_id=team_id,
            data=data,
            text=text,
        )

    @staticmethod
    def journal_game(board: Board | TeamBoard) -> list[str | None]:
        """The two sides of *board* by name, for the journal."""
        if isinstance(board, TeamBoard):
            team_b = board.team_b
            return [board.team_a.name, team_b.name if team_b else None]
        white = board.optional_white_tournament_player
        black = board.black_tournament_player
        return [
            white.full_name if white else None,
            black.full_name if black else None,
        ]

    def record_games(
        self,
        action: JournalAction,
        round_: int,
        boards: list[Board] | list[TeamBoard],
    ) -> None:
        self.record(
            action,
            round_,
            board_id=(
                boards[0].id
                if len(boards) == 1 and isinstance(boards[0], Board)
                else None
            ),
            data={'games': [self.journal_game(board) for board in boards]},
        )

    def record_round_paired(self, round_: int, partial: bool = False) -> None:
        self.record(
            JournalAction.ROUND_PAIRED,
            round_,
            data={'partial': True} if partial else None,
        )

    def persist_pairing_variation(self) -> None:
        """Write down the variation the rule set picked, which the
        tournament keeps once paired whatever its teams become."""
        if self.pairing_variation.id == self.stored_tournament.pairing:
            return
        self.stored_tournament.pairing = self.pairing_variation.id
        with EventDatabase(self.event.uniq_id, True) as database:
            database.update_stored_tournament(self.stored_tournament)

    def set_pairing_variation(self, variation_id: str) -> None:
        self.stored_tournament.pairing = variation_id
        with EventDatabase(self.event.uniq_id, True) as database:
            database.update_stored_tournament(self.stored_tournament)
        Utils.reset_cached_properties(self, 'pairing_variation', 'pairing_settings')

    def persist_automatic_rounds(self) -> None:
        """Write down the round count a system works out for itself.

        ``rounds`` already answers with it, but the stored value is what
        the schedule, the exports and every other reader of the record
        see. Settling it as the pairings are generated keeps them in
        step — including after an unpairing, when the field may have
        changed size and the count with it.
        """
        if not self.pairing_variation.sets_its_own_round_count:
            return
        automatic_rounds = self.automatic_rounds
        if automatic_rounds is None or automatic_rounds == (
            self.stored_tournament.rounds
        ):
            return
        self.stored_tournament.rounds = automatic_rounds
        with EventDatabase(self.event.uniq_id, True) as database:
            database.update_stored_tournament(self.stored_tournament)

    def pairings_generation_disabled_message(self, at_round: int) -> str | None:
        return self.pairing_variation.engine.pairings_generation_disabled_message(
            self, at_round
        )

    def is_round_finished(self, round_: int) -> bool:
        # In team events, reserve players (not in the round's lineup)
        # have no pairing for this round; players punched out of the
        # lineup mid-round retain a row but with ``board_id = None``.
        # Both cases mean "no game to finish". In team-paired systems
        # the round additionally isn't finished until every team has an
        # envelope (real match or any bye) — a team with no envelope is
        # still waiting. Flat systems pair boards without envelopes.
        if self.event.is_team_event:
            if (
                self.pairing_system.paired_by_team
                and not self.pairing_system.eliminates_participants
            ):
                # A knocked-out team plays no more matches, so it has no
                # envelope this round and must not hold it open — only a
                # non-elimination system waits on every team being paired.
                envelope_team_ids: set[int] = set()
                for tb in self.get_round_team_boards(round_):
                    stb = tb.stored_team_board
                    envelope_team_ids.add(stb.team_a_id)
                    if stb.team_b_id is not None:
                        envelope_team_ids.add(stb.team_b_id)
                if any(team.id not in envelope_team_ids for team in self.teams):
                    return False
            return self.team_round_results_complete(round_)
        if self.pairing_system.eliminates_participants:
            # Knock-out: a knocked-out player has no board and no result
            # this round, and must not hold it open. Only the players
            # still boarded this round have a game to finish. A drawn game
            # is still "finished" — an unresolved final simply ends in a
            # shared title until the arbiter designates a winner, and a
            # mid-bracket tie is caught separately by the pairing gate.
            return all(
                player.pairings[round_].result != Result.NO_RESULT
                for player in self.tournament_players
                if player.pairings[round_].exists
                and player.pairings[round_].stored_pairing.board_id is not None
            )
        return all(
            player.pairings[round_].result != Result.NO_RESULT
            for player in self.tournament_players
            if player.holds_seat_in(round_)
        )

    def round_sections(self, boards: list) -> list[tuple[str | None, list]]:
        """Group a round's *boards* (individual boards or team matches) into
        the sections the pairing tab heads with a title — for a knock-out the
        round names ('Upper Bracket Semifinals' / 'Final' / 'Grand Final' /
        …), the engine deciding each board's section. Returns
        ``[(name, boards)]`` in board order. A system with no sections (Swiss,
        round-robin, …) returns a single ``(None, boards)`` group, so the
        caller renders as before."""
        section_label = getattr(
            self.pairing_variation.engine, 'board_section_label', None
        )
        if section_label is None or not boards:
            return [(None, boards)]
        grouped: dict[str | None, list] = {}
        order: list[str | None] = []
        for board in boards:
            label = section_label(self, board)
            if label not in grouped:
                grouped[label] = []
                order.append(label)
            grouped[label].append(board)
        return [(label, grouped[label]) for label in order]

    def round_is_locked(self, round_: int) -> bool:
        """Whether a round's results are read-only. The pairing system owns
        the rule (a knock-out locks a round once the next is paired from it);
        most systems never lock."""
        return self.pairing_system.round_is_locked(self, round_)

    def team_round_results_complete(self, round_: int) -> bool:
        """All entered results for the round's real boards (team events).
        Unlike :meth:`is_round_finished`, doesn't require every team to
        have an envelope — used to decide how far a late-joining team's
        Zero-Point Byes extend."""
        return all(
            player.pairings[round_].result != Result.NO_RESULT
            for player in self.tournament_players
            if player.pairings[round_].exists
            and player.pairings[round_].stored_pairing.board_id is not None
            # A board whose opponent slot is a hole has no game to
            # play (it's a forfeit), so it never holds up the round.
            and player.pairings[round_].opponent_id is not None
        ) and not self.extra_games_without_result(round_)

    def adjourned_boards(self, before_round: int | None = None) -> list[Board]:
        """The boards of the adjourned games, of the rounds before
        *before_round* if given."""
        return [
            board
            for board in self._boards_by_round_and_index
            if board.result.is_adjourned
            and (before_round is None or board.round < before_round)
        ]

    def boards_without_final_result(self) -> list[Board]:
        """The games of the tournament whose result is not known yet:
        adjourned, or not played yet."""
        return [
            board
            for board in self._boards_by_round_and_index
            if board.result.is_adjourned
            or (
                board.no_result
                and board.stored_board.white_player_id is not None
                and board.stored_board.black_player_id is not None
            )
        ]

    @property
    def _boards_by_round_and_index(self) -> list[Board]:
        return sorted(
            self.boards_by_id.values(), key=lambda board: (board.round, board.index)
        )

    @property
    def has_provisional_results(self) -> bool:
        """Whether the standings count adjourned games as draws."""
        return bool(self.adjourned_boards())

    def breaches_adjournment(self, board: Board, result: Result) -> bool:
        """Whether entering *result* for the adjourned game of *board*
        breaches the integrity of the pairings: the next round was paired
        with the game counting as a draw, and *result* is not one."""
        return (
            self.logs_pairing_breaches
            and board.result.is_adjourned
            and result
            not in (
                Result.DRAW,
                Result.UNRATED_DRAW,
                Result.ADJOURNED,
                Result.NO_RESULT,
            )
            and self.round_has_pairings(board.round + 1)
        )

    def is_round_paired(self, round_: int) -> bool:
        return all(
            player.pairings[round_].opponent_id is not None
            or player.pairings[round_].result.is_bye
            for player in self.tournament_players
            if player.holds_seat_in(round_)
        )

    def is_round_partially_paired(self, round_: int) -> bool:
        if self.event.is_team_event and self.pairing_system.paired_by_team:
            # Team mode: there's something to complement if at least
            # one team has no envelope (real match / manual bye / PAB)
            # for the round.
            envelope_team_ids: set[int] = set()
            for tb in self.get_round_team_boards(round_):
                stb = tb.stored_team_board
                envelope_team_ids.add(stb.team_a_id)
                if stb.team_b_id is not None:
                    envelope_team_ids.add(stb.team_b_id)
            # "Partially" paired means some teams are paired and some aren't —
            # a fully unpaired round (no envelopes at all) is not partial, so
            # the complementary-pairing button stays hidden.
            return bool(envelope_team_ids) and any(
                team.id not in envelope_team_ids for team in self.teams
            )
        return self.round_has_pairings(round_) and not self.is_round_paired(round_)

    def round_has_result(self, round_: int) -> bool:
        return any(
            player.pairings[round_].result != Result.NO_RESULT
            and player.pairings[round_].opponent_id is not None
            for player in self.tournament_players
        )

    def round_has_played_result(self, round_: int) -> bool:
        return any(player.pairings[round_].played for player in self.tournament_players)

    def round_has_pairings(self, round_: int) -> bool:
        # Team matches are stored as team-board envelopes; the per-player
        # pairings are derived from the lineups. A round with team
        # matches but empty/partial rosters may have no seated players at
        # all, so the envelope is the source of truth for team modes —
        # otherwise the round wrongly reads as unpaired (pair button
        # stays, no unpair button). The byes of the absent teams are not
        # pairings, as the byes of the absent players are not.
        if any(
            not team_board.is_manual_bye
            for team_board in self.get_round_team_boards(round_)
        ):
            return True
        # A round beyond the current count (e.g. after a double elimination's
        # reset round is toggled off) has no pairing entry, so read defensively.
        return any(
            (pairing := player.pairings.get(round_)) is not None
            and (pairing.opponent_id is not None or pairing.exempt)
            for player in self.tournament_players
        )

    def round_has_pab(self, round_: int) -> bool:
        return any(
            (pairing := player.pairings.get(round_)) is not None and pairing.exempt
            for player in self.tournament_players
        )

    def has_acceleration_beyond_last_round(self) -> bool:
        """Whether an acceleration entry would reach past the final round.

        bbpPairings stores one acceleration entry per round up to the entry's
        last round and rejects a player holding more entries than the
        tournament has rounds. This happens when a rule's last round outlives
        a later reduction of the round count (the settings form only validates
        the range at save time)."""
        from data.input_output.trf.trf_export import TrfExport

        return any(
            accelerated_round.last_round > self.rounds
            for accelerated_round in TrfExport(self).accelerated_rounds()
        )

    # -------------------------------------------------------------------------
    # Boards
    # -------------------------------------------------------------------------

    @property
    def is_fake(self) -> bool:
        """Whether the tournament is shown with made-up data (see
        data.screens.fake_data)."""
        return self.id in self.event.fake_tournament_ids

    @property
    def boards(self) -> list[Board]:
        return self.get_round_boards(self.current_round)

    @cached_property
    def boards_by_id(self) -> BoardsById:
        boards_by_id: BoardsById = BoardsById()
        for (
            round_,
            stored_boards,
        ) in self.stored_tournament.stored_boards_by_round.items():
            for stored_board in stored_boards:
                board = Board(self, round_, stored_board)
                boards_by_id[board.id] = board
        return boards_by_id

    def boards_without_result(self, at_round: int) -> list[Board]:
        boards = self.get_round_boards(at_round)
        return [
            board
            for board in boards
            if board.result == Result.NO_RESULT
            and (
                board.stored_board.white_player_id is not None
                or board.stored_board.black_player_id is not None
            )
        ]

    def games_without_result_count(self, at_round: int) -> int:
        """How many games of the round still wait for their result, those
        the team matches count beyond their boards included."""
        return len(self.boards_without_result(at_round)) + len(
            self.extra_games_without_result(at_round)
        )

    def get_round_boards(self, round_: int) -> list[Board]:
        return sorted(
            (board for board in self.boards_by_id.values() if board.round == round_),
            key=lambda board: board.index,
        )

    def invalidate_board_layout(self) -> None:
        """Invalidate board-number caches after an in-place board change."""
        if 'boards_by_id' in self.__dict__:
            self.boards_by_id.version += 1

    @cached_property
    def leave_fixed_board_holes(self) -> bool:
        """Whether a fixed board number leaves the table it displaces empty
        and duplicates the number it lands on, reproducing the numbering of
        the reference file format. When false the round is numbered compactly:
        fixed players keep their number and every other board fills the
        remaining numbers in order."""
        return bool(
            plugin_manager.hook_for_event(self.event, 'leave_fixed_board_holes')(
                tournament=self
            )
        )

    def _round_board_numbers(self, round_: int) -> dict[int, int]:
        cache_key = (round_, self.boards_by_id.version)
        cached = self._round_board_numbers_cache.get(cache_key)
        if cached is not None:
            return cached
        entries = [
            (board.id, board.fixed_number, board.standard_number)
            for board in self.get_round_boards(round_)
        ]
        board_numbers = compute_round_board_numbers(
            entries, self.first_board_number, self.leave_fixed_board_holes
        )
        self._round_board_numbers_cache[cache_key] = board_numbers
        return board_numbers

    def board_number(self, board: Board) -> int:
        if board.stored_board.id is None:
            return board.fixed_number or board.standard_number
        return self._round_board_numbers(board.round)[board.id]

    @cached_property
    def board_operations(self) -> BoardOperations:
        return BoardOperations(self)

    def get_unpaired_tournament_players(
        self, boards: list[Board], round_: int | None = None
    ) -> list[TournamentPlayer]:
        """The players not on *boards*; of *round_*, when given, only
        those holding their seat in it."""
        # Knock-out: the bracket seats every player still in, so an
        # unboarded player is knocked out, not waiting to be paired. There
        # is nothing to hand-pair, so the "to pair" list stays empty.
        if self.pairing_system.eliminates_participants:
            return []
        paired_player_ids: list[int] = []
        for board in boards:
            if board.optional_white_tournament_player:
                paired_player_ids.append(board.optional_white_tournament_player.id)
            if board.black_tournament_player:
                paired_player_ids.append(board.black_tournament_player.id)
        return [
            tournament_player
            for tournament_player in self.tournament_players
            if tournament_player.id not in paired_player_ids
            and (round_ is None or tournament_player.holds_seat_in(round_))
        ]

    @property
    def has_never_paired_players(self) -> bool:
        return any(not player.has_real_pairings for player in self.tournament_players)

    # -------------------------------------------------------------------------
    # Results
    # -------------------------------------------------------------------------

    def add_result(self, board: Board, white_result: Result) -> None:
        """Stores the given result for the given `board` in the current round.
        Stores the `white_result` directly, and uses the opposite result
        as the black's result.
        Assumes that no asymmetric result was entered."""
        if (hole_pairing := board.team_forfeit_hole_pairing) is not None:
            self._add_team_forfeit_hole_result(board, hole_pairing, white_result)
            return
        if board.optional_white_tournament_player is None:
            raise ValueError(
                f'Board [{board.stored_board.id}] has a forfeit hole, '
                'its result cannot be changed.'
            )
        assert board.black_tournament_player is not None

        old_result = board.white_pairing.result
        with EventDatabase(self.event.uniq_id, write=True) as event_database:
            board.white_pairing.update_result(event_database, white_result)
            board.black_pairing.update_result(
                event_database, white_result.opposite_result
            )

            board.set_last_result_update(board.white_pairing.result, event_database)
            self._record_result(board, old_result, white_result)

        self.knockout.forget_settled_winners(board)

        logger.info(
            'Added result: %s %s %d.%d %s %s %d %s %s %s %d.',
            self.event.uniq_id,
            self.name,
            board.round,
            board.position,
            board.white_tournament_player.last_name,
            board.white_tournament_player.first_name or '',
            board.white_tournament_player.rating,
            white_result,
            board.black_tournament_player.last_name,
            board.black_tournament_player.first_name or '',
            board.black_tournament_player.rating,
        )

        # Remove the cached 'playing' value so that the pairing tab updates correctly
        self.__dict__.pop('playing', None)

    def _add_team_forfeit_hole_result(
        self, board: Board, pairing: Pairing, white_result: Result
    ) -> None:
        """Stores the result of the present player of a team-match board
        whose other side is empty: a forfeit win, or a double forfeit when
        the player did not show up either."""
        player_result = (
            white_result
            if board.optional_white_tournament_player is not None
            else white_result.opposite_result
        )
        if player_result not in (Result.FORFEIT_WIN, Result.DOUBLE_FORFEIT):
            raise ValueError(
                f'Board [{board.stored_board.id}] has a forfeit hole, '
                f'it cannot take the result [{white_result}].'
            )
        old_result = pairing.result
        with EventDatabase(self.event.uniq_id, write=True) as event_database:
            pairing.update_result(event_database, player_result)
            board.set_last_result_update(player_result, event_database)
            if board.optional_white_tournament_player is not None:
                self._record_result(board, old_result, player_result)
            else:
                self._record_result(
                    board, old_result.opposite_result, player_result.opposite_result
                )

        self.knockout.forget_settled_winners(board)

        logger.info(
            'Added result: %s %s %d.%d %s %s %d %s.',
            self.event.uniq_id,
            self.name,
            board.round,
            board.position,
            pairing.tournament_player.last_name,
            pairing.tournament_player.first_name or '',
            pairing.tournament_player.rating,
            player_result,
        )

        self.__dict__.pop('playing', None)

    def delete_result(self, board: Board) -> None:
        """Deletes the result for the given `board`."""
        assert board.black_tournament_player is not None
        old_result = board.white_pairing.result
        with EventDatabase(self.event.uniq_id, write=True) as event_database:
            board.white_pairing.update_result(event_database, Result.NO_RESULT)
            board.black_pairing.update_result(event_database, Result.NO_RESULT)
            board.set_last_result_update(board.white_pairing.result, event_database)
            self._record_result(board, old_result, Result.NO_RESULT)

        self.knockout.forget_settled_winners(board)

        logger.info(
            'Removed result: %s %s %d.%d.',
            self.event.uniq_id,
            self.name,
            board.round,
            board.position,
        )

        # Remove the cached 'playing' value so that the pairing tab updates correctly
        self.__dict__.pop('playing', None)

    def _record_result(self, board: Board, old: Result, new: Result) -> None:
        """Journal the result of *board* going from *old* to *new*, both
        given from white's side."""
        if old == new:
            return
        if old == Result.NO_RESULT:
            action = JournalAction.RESULT_ENTERED
        elif new == Result.NO_RESULT:
            action = JournalAction.RESULT_CLEARED
        else:
            action = JournalAction.RESULT_CHANGED
        white, black = self.journal_game(board)
        self.record(
            action,
            board.round,
            board_id=board.id,
            data={
                'board': board.number,
                'white': white or '—',
                'black': black or '—',
                'old': int(old),
                'new': int(new),
            },
        )

    @cached_property
    def extra_game_results(self) -> dict[tuple[int, int, int], Result]:
        """The result of white in the games played beyond the boards of the
        team matches, by round, white player and black player."""
        return {
            (
                stored.round_,
                stored.white_player_id,
                stored.black_player_id,
            ): Result(stored.result)
            for stored in self.stored_tournament.stored_extra_games
        }

    def extra_games_without_result(self, at_round: int) -> list[ExtraGame]:
        return [
            extra_game
            for team_board in self.get_round_team_boards(at_round)
            for extra_game in team_board.extra_games
            if extra_game.pending
        ]

    def forget_extra_game_results(
        self,
        round_: int,
        database: EventDatabase,
        team_ids: Collection[int] | None = None,
    ) -> None:
        """Forget the results of the extra games of a round whose matches
        are unpaired: all of them, or those of the players of *team_ids*.
        A match paired again starts with every game to play."""
        player_ids = (
            None
            if team_ids is None
            else {
                player.id
                for player in self.tournament_players
                if player.team_id in team_ids
            }
        )
        database.delete_stored_extra_games_of_round(self.id, round_, player_ids)
        self.stored_tournament.stored_extra_games = [
            stored
            for stored in self.stored_tournament.stored_extra_games
            if stored.round_ != round_
            or (
                player_ids is not None
                and stored.white_player_id not in player_ids
                and stored.black_player_id not in player_ids
            )
        ]
        Utils.reset_cached_properties(self, 'extra_game_results')

    def set_extra_game_result(
        self, extra_game: ExtraGame, white_result: Result
    ) -> None:
        """Record *white_result* for *extra_game*, or forget the result it
        had when given ``NO_RESULT``. Only a game both teams field takes a
        result: the other ones are forfeits already."""
        if white_result not in EXTRA_GAME_RESULTS:
            raise ValueError(f'An extra game cannot take the result [{white_result}].')
        white_id = extra_game.seat.white_player_id
        black_id = extra_game.seat.black_player_id
        if white_id is None or black_id is None or not extra_game.has_both_players:
            raise ValueError(
                f'The extra game [{extra_game.key}] has a player missing, '
                f'it cannot take a result.'
            )
        round_ = extra_game.round
        old_result = extra_game.stored_result
        if white_result == old_result:
            return
        clear = white_result == Result.NO_RESULT
        with EventDatabase(self.event.uniq_id, write=True) as event_database:
            if clear:
                event_database.delete_stored_extra_game(
                    self.id, round_, white_id, black_id
                )
            else:
                event_database.set_stored_extra_game(
                    StoredExtraGame(
                        id=None,
                        tournament_id=self.id,
                        round_=round_,
                        white_player_id=white_id,
                        black_player_id=black_id,
                        result=white_result.value,
                    )
                )
            extra_game.team_board.set_last_result_update(clear, event_database)
            white = extra_game.white_tournament_player
            black = extra_game.black_tournament_player
            assert white is not None and black is not None
            if old_result == Result.NO_RESULT:
                action = JournalAction.RESULT_ENTERED
            elif clear:
                action = JournalAction.RESULT_CLEARED
            else:
                action = JournalAction.RESULT_CHANGED
            self.record(
                action,
                round_,
                data={
                    'board': extra_game.label,
                    'white': white.full_name,
                    'black': black.full_name,
                    'old': int(old_result),
                    'new': int(white_result),
                },
            )
        self.stored_tournament.stored_extra_games = [
            stored
            for stored in self.stored_tournament.stored_extra_games
            if (stored.round_, stored.white_player_id, stored.black_player_id)
            != (round_, white_id, black_id)
        ]
        if not clear:
            self.stored_tournament.stored_extra_games.append(
                StoredExtraGame(
                    id=None,
                    tournament_id=self.id,
                    round_=round_,
                    white_player_id=white_id,
                    black_player_id=black_id,
                    result=white_result.value,
                )
            )
        Utils.reset_cached_properties(self, 'extra_game_results', 'playing')

        logger.info(
            'Set extra game result: %s %s %d %s %s.',
            self.event.uniq_id,
            self.name,
            round_,
            extra_game.key,
            white_result,
        )

    def store_illegal_move(self, tournament_player: TournamentPlayer) -> bool:
        """Store an illegal move for the given `tournament_player`, for the current
        round, unless they have all those the tournament records."""
        pairing = tournament_player.pairings[self.current_round]
        with EventDatabase(self.event.uniq_id, write=True) as database:
            if stored := pairing.add_illegal_move(database):
                self._record_illegal_moves(
                    JournalAction.ILLEGAL_MOVE_ADDED, tournament_player
                )
            return stored

    def delete_illegal_move(self, tournament_player: TournamentPlayer) -> bool:
        """Deletes one illegal move for the given `tournament_player` for the current round."""
        pairing = tournament_player.pairings[self.current_round]
        with EventDatabase(self.event.uniq_id, write=True) as database:
            if deleted := pairing.delete_illegal_move(database):
                self._record_illegal_moves(
                    JournalAction.ILLEGAL_MOVE_REMOVED, tournament_player
                )
            return deleted

    def _record_illegal_moves(
        self, action: JournalAction, tournament_player: TournamentPlayer
    ) -> None:
        self.record(
            action,
            self.current_round,
            player_id=tournament_player.id,
            data={
                'player': tournament_player.full_name,
                'count': tournament_player.pairings[
                    self.current_round
                ].stored_pairing.illegal_moves,
            },
        )

    # -------------------------------------------------------------------------
    # Ranking
    # -------------------------------------------------------------------------

    @cached_property
    def ranking(self) -> PlayerRanking:
        return PlayerRanking(self)

    def compute_tournament_player_ranks(
        self, *, after_round: int | None = None
    ) -> dict[int, TournamentPlayer]:
        """Compute and return the ranks of all the players after round
        *after_round*."""
        return self.ranking.compute(after_round=after_round)

    @property
    def tournament_players_by_rank(self) -> dict[int, TournamentPlayer]:
        return self.ranking.players_by_rank

    def ensure_tournament_player_ranks_computed(self) -> None:
        self.ranking.ensure_computed()

    # -------------------------------------------------------------------------
    # Roster and check-in
    # -------------------------------------------------------------------------

    @cached_property
    def tournament_players_by_id(self) -> dict[int, TournamentPlayer]:
        players_by_id: dict[int, TournamentPlayer] = {}
        event_players_by_id = self.event.players_by_id
        for (
            stored_tournament_player
        ) in self.stored_tournament.stored_tournament_players:
            if stored_tournament_player.player_id not in event_players_by_id:
                # The event was read while its player was being deleted:
                # the entry is dropped rather than raised on, and the
                # next load reads the two consistently.
                logger.warning(
                    '%sPlayer [%d] entered but not found in the event.',
                    self.log_prefix,
                    stored_tournament_player.player_id,
                )
                continue
            tournament_player = TournamentPlayer(self, stored_tournament_player)
            players_by_id[tournament_player.id] = tournament_player
        return players_by_id

    @property
    def players_by_id(self) -> dict[int, TournamentPlayer]:
        return self.tournament_players_by_id

    @property
    def players(self) -> Collection[TournamentPlayer]:
        return self.tournament_players

    @cached_property
    def can_add_players(self) -> bool:
        """Determines if players can be added to the tournament."""
        return not self.finished and self.pairing_system.allows_player_addition(self)

    @cached_property
    def can_add_teams(self) -> bool:
        """Determines if teams can be added to the tournament."""
        return not self.finished and (
            not self.has_pairings or self.pairing_system.allow_team_addition_once_paired
        )

    @cached_property
    def can_add_replacements(self) -> bool:
        """Whether players can join the tournament to replace a player who
        leaves, the field being closed to newcomers."""
        return (
            not self.finished
            and self.pairing_system.new_players_replace(self)
            and bool(self.replaceable_rounds_by_player_id)
        )

    @cached_property
    def replaceable_rounds_by_player_id(self) -> dict[int, list[int]]:
        """The players who can be replaced, with the rounds the replacement
        can take their seat from: those after the last game they played,
        while they hold the seat."""
        rounds_by_player_id: dict[int, list[int]] = {}
        for player in self.tournament_players:
            if player.replacement is not None:
                continue
            first_round = max(
                (
                    round_ + 1
                    for round_, pairing in player.pairings_by_round.items()
                    if pairing.result not in (Result.NO_RESULT, Result.REST_GAME)
                ),
                default=1,
            )
            first_round = max(first_round, (player.replaced_from_round or 0) + 1)
            if rounds := list(range(first_round, self.rounds + 1)):
                rounds_by_player_id[player.id] = rounds
        return rounds_by_player_id

    def add_player_to_tournament(
        self,
        stored_player: StoredPlayer,
        event_database: EventDatabase | None = None,
        replaced_player_id: int | None = None,
        replaced_from_round: int | None = None,
    ) -> None:
        """Enter *stored_player* in the tournament; with
        *replaced_player_id*, to take the seat of that player from the round
        *replaced_from_round* on."""
        assert stored_player.id is not None
        if replaced_player_id is not None:
            assert replaced_from_round in self.replaceable_rounds_by_player_id.get(
                replaced_player_id, []
            )
            # The rounds before are not theirs to play: they leave no trace.
            last_zpb_round = 0
        else:
            current_round = self.current_round
            last_zpb_round = (
                current_round
                if current_round == 0 or self.is_round_finished(current_round)
                else current_round - 1
            )
        stored_tournament_player = StoredTournamentPlayer(
            tournament_id=self.id,
            player_id=stored_player.id,
            pairing_number=None,
            manual_tiebreak=None,
            stored_pairings=[
                StoredPairing(
                    tournament_id=self.id,
                    player_id=stored_player.id,
                    round_=round_,
                    result=Result.ZERO_POINT_BYE,
                    board_id=None,
                )
                for round_ in range(1, last_zpb_round + 1)
            ],
            replaces_player_id=replaced_player_id,
            replaced_from_round=(
                replaced_from_round if replaced_player_id is not None else None
            ),
        )
        if event_database:
            event_database.add_stored_tournament_player(stored_tournament_player)
        else:
            with EventDatabase(self.event.uniq_id, True) as database:
                database.add_stored_tournament_player(stored_tournament_player)
        self.tournament_players_by_id[stored_player.id] = TournamentPlayer(
            self, stored_tournament_player
        )
        if replaced_player_id is not None:
            self.reset_player_derived_cache()

    def withdraw_replacement(self, player: TournamentPlayer) -> None:
        """Take back *player*, who replaced another without playing in the
        seat yet: the player replaced gets their seat back."""
        from data.pairings.round_robin_editor import RoundRobinScheduleEditor

        assert player.is_withdrawable_replacement
        replaced = player.replaced_player
        self.record(
            JournalAction.REPLACEMENT_WITHDRAWN,
            player.replaced_from_round,
            player_id=player.id,
            data={
                'player': player.full_name,
                'replaced': replaced.full_name if replaced else None,
            },
        )
        self.board_operations.unpair(
            [
                pairing.board
                for pairing in player.pairings_by_round.values()
                if pairing.board is not None
            ]
        )
        with EventDatabase(self.event.uniq_id, True) as database:
            database.delete_stored_tournament_player(self.id, player.id)
        del self.tournament_players_by_id[player.id]
        if player.stored_tournament_player in (
            stored_players := self.stored_tournament.stored_tournament_players
        ):
            stored_players.remove(player.stored_tournament_player)
        self.reset_player_derived_cache()
        RoundRobinScheduleEditor(self).follow_seats()

    def register_rostered_player(self, player_id: int) -> None:
        """Take note that a player has joined a team of this tournament.

        A team tournament stores no ``tournament_player`` rows — the
        loader synthesises them from team membership (see
        ``load_stored_tournament_players``) — so a player added to a team
        after the event was loaded is absent from this tournament until
        the next reload, and the players tab shows them with no
        tournament of their own.
        """
        if player_id in self.tournament_players_by_id:
            return
        stored_tournament_player = StoredTournamentPlayer(
            tournament_id=self.id,
            player_id=player_id,
            pairing_number=None,
            manual_tiebreak=None,
            stored_pairings=[],
        )
        self.stored_tournament.stored_tournament_players.append(
            stored_tournament_player
        )
        self.tournament_players_by_id[player_id] = TournamentPlayer(
            self, stored_tournament_player
        )
        self.reset_player_derived_cache()

    def unregister_rostered_player(self, player_id: int) -> None:
        """The reverse: a player has left a team of this tournament."""
        if player_id not in self.tournament_players_by_id:
            return
        del self.tournament_players_by_id[player_id]
        self.stored_tournament.stored_tournament_players = [
            stored_tournament_player
            for stored_tournament_player in (
                self.stored_tournament.stored_tournament_players
            )
            if stored_tournament_player.player_id != player_id
        ]
        self.reset_player_derived_cache()

    def reset_player_derived_cache(self) -> None:
        """Drop what is computed from the tournament's player list."""
        Utils.reset_cached_properties(
            self,
            'player_count',
            'replacements_by_replaced_id',
            'replaceable_rounds_by_player_id',
            'can_add_replacements',
            'seat_ids',
            'seat_count',
            'exclusive_player_ids',
            'tournament_players_by_fide_id',
            'tournament_players_by_starting_rank',
            'pairing_numbers',
            'sorted_tournament_players',
            'sorted_tournament_players_without_unpaired',
        )
        # A knock-out resolves its whole match graph from the field's size
        # and holds on to it.
        self.knockout.invalidate_engine_cache()

    def set_player_participation(
        self, player: TournamentPlayer, withdraw: bool = False
    ) -> None:
        # If there aren't any pairings, then the round for the bye is the first round
        round_for_participation = self.current_round or 1
        if not withdraw and self.round_has_pairings(round_for_participation):
            # If returning to tournament and pairings for this round, then start setting removing ZPBs from the next round only
            round_for_participation += 1
        result = Result.ZERO_POINT_BYE if withdraw else Result.NO_RESULT
        new_byes = {
            round_: result
            for round_ in range(
                round_for_participation,
                self.rounds + 1,
            )
            if player.pairings[round_].unpaired
        }
        with journal.not_journaled('the steps of the withdrawal, journaled as one'):
            self.set_player_byes(player, new_byes)
            self.check_in_player(player, not withdraw)
        self.record(
            JournalAction.PLAYER_WITHDRAWN
            if withdraw
            else JournalAction.PLAYER_RETURNED,
            round_for_participation,
            player_id=player.id,
            data={'player': player.full_name},
        )
        player.__dict__.pop('has_withdrawn', None)
        player.__dict__.pop('check_in_status', None)

    def set_player_byes(
        self, player: TournamentPlayer, byes: dict[int, Result]
    ) -> None:
        """Updates a player's pairings with ZPB, HPB, FPB or not-paired values."""
        with EventDatabase(self.event.uniq_id, write=True) as database:
            for round_, result in byes.items():
                pairing = player.pairings_by_round[round_]
                if pairing.unpaired:
                    old_result = pairing.result
                    pairing.update_result(database, result)
                    if old_result == result:
                        continue
                    if result == Result.NO_RESULT:
                        action, bye = JournalAction.BYE_REMOVED, old_result
                    else:
                        action, bye = JournalAction.BYE_SET, result
                    self.record(
                        action,
                        round_,
                        player_id=player.id,
                        data={'player': player.full_name, 'bye': int(bye)},
                    )

    def check_in_player(self, player: Player, check_in: bool) -> None:
        """Stores the `check_in` status for the given `player`."""
        changed = player.stored_player.check_in != check_in
        with EventDatabase(self.event.uniq_id, write=True) as database:
            database.set_player_check_in(player.id, check_in)
            if changed:
                self.record(
                    JournalAction.PLAYER_CHECKED_IN
                    if check_in
                    else JournalAction.PLAYER_CHECKED_OUT,
                    player_id=player.id,
                    data={'player': player.full_name},
                )
        player.stored_player.check_in = check_in
        player.__dict__.pop('check_in_status', None)

    def check_in_team(self, team: Team, check_in: bool) -> None:
        """Stores the per-team check-in status."""
        with EventDatabase(self.event.uniq_id, write=True) as database:
            team.set_check_in(check_in, database)

    def check_in_all_teams(self, check_in: bool) -> None:
        teams = [team for team in self.teams if team.check_in != check_in]
        if not teams:
            return
        with EventDatabase(self.event.uniq_id, write=True) as database:
            database.set_team_check_in_for_tournament(self.id, check_in)
            self.record(
                JournalAction.TEAMS_CHECKED_IN
                if check_in
                else JournalAction.TEAMS_CHECKED_OUT,
                data={'count': len(teams)},
            )
            for team in teams:
                team.stored_team.check_in = check_in

    def check_in_all_players(self, check_in: bool) -> None:
        player_ids = []
        for player in self.players:
            if player.check_in != check_in:
                player_ids.append(player.id)
                player.stored_player.check_in = check_in
        with EventDatabase(self.event.uniq_id, write=True) as database:
            database.set_players_check_in(player_ids, check_in)
            if player_ids:
                self.record(
                    JournalAction.PLAYERS_CHECKED_IN
                    if check_in
                    else JournalAction.PLAYERS_CHECKED_OUT,
                    data={'count': len(player_ids)},
                )

    @property
    def absent_teams(self) -> list[Team]:
        return [team for team in self.teams if not team.check_in]

    @property
    def team_check_in_status_grouped_counts(self) -> Counter[CheckInStatus]:
        counter: Counter[CheckInStatus] = Counter()
        for team in self.teams:
            counter[
                CheckInStatus.PRESENT if team.check_in else CheckInStatus.ABSENT
            ] += 1
        return counter

    def toggle_check_in_open(self) -> None:
        check_in_open = not self.check_in_open
        with EventDatabase(self.event.uniq_id, True) as database:
            database.set_tournament_check_in_open(self.id, check_in_open)
            self.record(
                JournalAction.CHECK_IN_OPENED
                if check_in_open
                else JournalAction.CHECK_IN_CLOSED
            )
        self.stored_tournament.check_in_open = check_in_open

    # -------------------------------------------------------------------------
    # Exports and dependants
    # -------------------------------------------------------------------------

    def to_trf(
        self,
        after_round: int | None = None,
        next_round_pairings_as_zpb: bool = False,
        prohibited_pairing_override: list[TrfProhibitedPairing] | None = None,
        rating_report: bool = False,
        for_engine: bool = False,
        period: TournamentPeriod | None = None,
    ) -> TrfTournament:
        """The tournament's TRF, or — given a *period* — the file for
        that period of it alone (see ``trf_window``)."""
        from data.input_output.trf.trf_export import TrfExport

        return TrfExport(self).build(
            after_round=after_round,
            next_round_pairings_as_zpb=next_round_pairings_as_zpb,
            prohibited_pairing_override=prohibited_pairing_override,
            rating_report=rating_report,
            for_engine=for_engine,
            period=period,
        )

    @property
    def dependent_families(self) -> list[Family]:
        return [
            family
            for family in self.event.families_by_id.values()
            if family.tournament_id == self.id
        ]

    @property
    def dependent_screens(self) -> list[Screen]:
        return [
            screen
            for screen in self.event.basic_screens_by_id.values()
            if screen.screen_type.depends_on_tournament(screen, self)
        ]

    @property
    def related_screens(self) -> list[Screen]:
        return [
            screen
            for screen in self.event.basic_screens_by_id.values()
            if screen.screen_type.relates_to_tournament(screen, self)
        ]
