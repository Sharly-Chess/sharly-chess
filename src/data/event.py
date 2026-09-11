import copy
import itertools
import time
from collections import defaultdict
from contextlib import suppress
from datetime import date
from functools import total_ordering, cached_property
from logging import Logger
from operator import attrgetter
from types import NotImplementedType
from typing import TYPE_CHECKING, cast
from collections.abc import Collection

from common.exception import PairedDeletionError
from common.i18n import _, pgettext
from common.i18n.utils import by, normalized_key
from common.logger import get_logger
from common.sharly_chess_config import SharlyChessConfig
from data import journal
from data.account import Account, Permission
from data.journal import JournalAction
from data.rating_sequences import (
    DEFAULT_UNRATED_RATING,
    PrescribedRatingRule,
    RatingSequence,
    sequence_options,
)
from data.screens.display_controller import DisplayController
from data.screens.family import Family
from data.player import Player, TournamentPlayer
from data.player_categories import (
    PlayerCategory,
    NoCategory,
    JuniorCategory,
    SeniorCategory,
)
from data.screens.rotator import Rotator
from data.screens.menu import Menu
from data.screens.screen import Screen
from data.teams.team import Team, TeamGroup
from data.screens.timer import Timer
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from plugins.manager import plugin_manager
from plugins.utils import PluginData, Plugin
from utils import Utils
from utils.date_time import format_date, format_date_range
from utils.types import RatingOrigin
from utils.enum import (
    EventType,
    RatingPreference,
    RoleType,
    Cadence,
)
from database.sqlite.event.event_store import (
    StoredEvent,
    StoredPlayer,
    StoredAccount,
    StoredRotator,
    StoredMenu,
    StoredPermission,
    StoredRole,
    StoredTeam,
    StoredTeamGroup,
    StoredTimer,
)

if TYPE_CHECKING:
    from data.input_output.data_source import DataSource
    from data.tag import Tag
    from data.teams.team_affiliation import TeamAffiliationSource
    from data.screens.screen_types import ScreenType

logger: Logger = get_logger()


@total_ordering
class Event:
    """A data wrapper around a StoredEvent."""

    def __init__(
        self,
        stored_event: StoredEvent,
        public_view: bool = False,
        read_at: float | None = None,
    ):
        self.stored_event: StoredEvent = stored_event
        #: When the event was read from its database: the changes committed
        #: after that are not in it.
        self.read_at: float = time.time() if read_at is None else read_at
        # Seen as the public sees it, on the screens and the online services:
        # a round paired but not published yet is not there.
        self.public_view: bool = public_view
        # The tournaments shown with made-up data (see data.screens.fake_data).
        self.fake_tournament_ids: set[int] = set()

    @staticmethod
    def plugin_data_class_by_plugin_id() -> dict[str, type[PluginData]]:
        return dict(plugin_manager.hook.get_event_plugin_data_class())

    @property
    def uniq_id(self) -> str:
        return self.stored_event.uniq_id

    @property
    def name(self) -> str:
        return self.stored_event.name

    @cached_property
    def start_date(self) -> date:
        if not self.tournaments:
            return date.today()
        return min(tournament.start_date for tournament in self.tournaments)

    @cached_property
    def stop_date(self) -> date:
        if not self.tournaments:
            return date.today()
        return max(tournament.stop_date for tournament in self.tournaments)

    @property
    def start_date_str(self) -> str:
        return format_date(self.start_date)

    @property
    def stop_date_str(self) -> str:
        return format_date(self.stop_date)

    @property
    def date_range_str(self) -> str:
        return format_date_range(self.start_date, self.stop_date)

    @property
    def passed(self) -> bool:
        return self.stop_date < date.today()

    @property
    def coming(self) -> bool:
        return self.start_date > date.today()

    @property
    def current(self) -> bool:
        return self.start_date <= date.today() <= self.stop_date

    @property
    def federation(self) -> str:
        return self.stored_event.federation

    @property
    def event_type(self) -> EventType:
        return self.stored_event.event_type

    @property
    def is_team_event(self) -> bool:
        return self.event_type == EventType.TEAM

    @cached_property
    def forced_rating_preference(self) -> RatingPreference | None:
        """The rating preference a plugin imposes on the event's
        tournaments, if any."""
        return cast(
            RatingPreference | None,
            plugin_manager.hook_for_event(self, 'get_forced_rating_preference')(
                event=self
            ),
        )

    @cached_property
    def rating_preference(self) -> RatingPreference:
        """The rating preference of the tournaments that set none, and
        of the players outside any tournament."""
        if (forced := self.forced_rating_preference) is not None:
            return forced
        if self.stored_event.rating_preference is not None:
            return RatingPreference(self.stored_event.rating_preference)
        return RatingPreference.FIDE

    @cached_property
    def national_rating_source(self) -> DataSource | None:
        """The installed list the national ratings of the event's
        federation come from."""
        from data.input_output import DataSourceManager

        return DataSourceManager().national_source_for_federation(self.federation)

    def national_identity(self, stored_player: StoredPlayer) -> tuple[str, str] | None:
        """The national identifier of a player with the source it belongs
        to. An identifier without a source (typed in, or imported from a
        datasheet) is taken as one of the event's federation; None when the
        player has none, or when that federation has no national source."""
        if not stored_player.national_id:
            return None
        source = stored_player.national_source
        if not source and (data_source := self.national_rating_source) is not None:
            source = data_source.national_source_id
        if not source:
            return None
        return source, stored_player.national_id

    @property
    def national_rating_cadences(self) -> frozenset[Cadence]:
        if (data_source := self.national_rating_source) is None:
            return frozenset(Cadence)
        return data_source.national_cadences

    @property
    def national_fide_cadences(self) -> frozenset[Cadence]:
        """The cadences the national list of the event's federation gives
        the FIDE rating of its players for."""
        if (data_source := self.national_rating_source) is None:
            return frozenset()
        return data_source.fide_cadences

    def is_single_national_rating(self, origin: RatingOrigin | None) -> bool:
        """Whether the national list a value came from publishes a
        single rating, which then rates every cadence."""
        from data.input_output import DataSourceManager

        data_source = (
            DataSourceManager().national_source(origin.source)
            if origin is not None and origin.source
            else None
        ) or self.national_rating_source
        return data_source is not None and data_source.national_cadences == {
            Cadence.STANDARD
        }

    def rating_sequence_options(
        self, cadence: Cadence, preference: RatingPreference
    ) -> list[RatingSequence]:
        """The prebuilt sequences a tournament can choose from, its
        default first, or the one a plugin imposes alone."""
        if (forced := self.forced_rating_sequence(cadence)) is not None:
            return [forced]
        return sequence_options(
            cadence,
            preference,
            self.national_rating_cadences,
            self.national_fide_cadences,
        )

    def forced_rating_sequence(self, cadence: Cadence) -> RatingSequence | None:
        """The sequence a plugin imposes on the tournaments of a cadence,
        if any."""
        if cadence not in self._forced_rating_sequences:
            self._forced_rating_sequences[cadence] = cast(
                RatingSequence | None,
                plugin_manager.hook_for_event(self, 'get_forced_rating_sequence')(
                    event=self, cadence=cadence
                ),
            )
        return self._forced_rating_sequences[cadence]

    @cached_property
    def _forced_rating_sequences(self) -> dict[Cadence, RatingSequence | None]:
        return {}

    @property
    def rating_sequence_locked(self) -> bool:
        """Whether a plugin imposes the sequence of every cadence."""
        return all(
            self.forced_rating_sequence(cadence) is not None for cadence in Cadence
        )

    @cached_property
    def prescribed_rating_rule(self) -> PrescribedRatingRule | None:
        """How a plugin prescribes the rating of the players no list rates,
        None when the event sets it."""
        return cast(
            PrescribedRatingRule | None,
            plugin_manager.hook_for_event(self, 'get_prescribed_rating_rule')(
                event=self
            ),
        )

    @property
    def unrated_rating(self) -> int:
        """The rating of the players no list rates, in the tournaments
        that set none and outside any tournament."""
        if self.stored_event.unrated_rating is not None:
            return self.stored_event.unrated_rating
        return DEFAULT_UNRATED_RATING

    def plugin_prescribed_rating(
        self, cadence: Cadence, player: Player, category: PlayerCategory
    ) -> int | None:
        """The rating a plugin prescribes for a player no list rates."""
        return cast(
            int | None,
            plugin_manager.hook_for_event(self, 'get_prescribed_rating')(
                tournament_rating=cadence, player=player, category=category
            ),
        )

    def prescribed_rating(
        self,
        cadence: Cadence,
        player: Player,
        category: PlayerCategory,
        tournament: Tournament | None,
    ) -> int:
        """The rating a player no list rates is ranked on when the arbiter
        typed none: the one a plugin prescribes, else the tournament's, else
        the event's."""
        prescribed = self.plugin_prescribed_rating(cadence, player, category)
        if prescribed is not None:
            return prescribed
        if tournament is not None:
            return tournament.unrated_rating
        return self.unrated_rating

    def rating_resolution(
        self, tournament: Tournament | None
    ) -> tuple[Cadence, RatingPreference, RatingSequence]:
        """How the rating of a player of *tournament* is chosen, or of a
        player outside any tournament: the cadence, the rating preference
        and the sequence of lists."""
        if tournament is not None:
            return (
                tournament.cadence,
                tournament.rating_preference,
                tournament.rating_sequence,
            )
        cadence = self.default_cadence
        preference = self.rating_preference
        return cadence, preference, self.default_rating_sequence(cadence, preference)

    def default_rating_sequence(
        self, cadence: Cadence, preference: RatingPreference
    ) -> RatingSequence:
        return self.rating_sequence_options(cadence, preference)[0]

    @property
    def default_cadence(self) -> Cadence:
        """Time-control cadence used for ratings outside any tournament
        context (unassigned players / teams): the shared cadence when
        every tournament of the event uses the same one, Standard
        otherwise (multiple cadences or no tournament yet)."""
        cadences = {tournament.cadence for tournament in self.tournaments}
        if len(cadences) == 1:
            return next(iter(cadences))
        return Cadence.STANDARD

    @property
    def check_ratings(self) -> bool:
        """Whether the ratings of the players are checked against the
        rating lists unasked (VCL Q138–140)."""
        return self.stored_event.check_ratings

    @property
    def tournaments_for_fake_data(self) -> list[Tournament]:
        """The tournaments the screens can show fake data for."""
        from data.screens.fake_data import tournaments_for_fake_data

        return tournaments_for_fake_data(self)

    @property
    def screens_fake_data(self) -> bool:
        """Whether the screens show made-up pairings and results for the
        tournaments that have not started, to set them up."""
        return self.stored_event.screens_fake_data

    @property
    def allow_multi_tournament_players(self) -> bool:
        return (
            self.stored_event.allow_multi_tournament_players
            or self.has_multi_tournament_players
        )

    @cached_property
    def prize_currency(self) -> str:
        if stored := self.stored_event.prize_currency:
            return stored
        if federation := Utils.get_country_currency(self.federation):
            return federation
        if plugin := plugin_manager.hook_for_event(
            self, 'get_default_prize_currency'
        )():
            return cast(str, plugin)
        return SharlyChessConfig.default_prize_currency

    @cached_property
    def player_categories(self) -> list[PlayerCategory]:
        categories: list[PlayerCategory]
        if self.stored_event.age_categories:
            categories = sorted(
                PlayerCategory.from_id(category_id)
                for category_id in self.stored_event.age_categories
            )

        else:
            categories = copy.copy(
                SharlyChessConfig().default_player_category_set.categories
            )
        # Insert a category as filler for all the players not represented in the categories
        index: int = 0
        while index < len(categories) and isinstance(categories[index], JuniorCategory):
            index += 1
        if index == 0:  # No youth category
            # Add a youth category matching the min senior category's limit
            categories.insert(0, JuniorCategory(categories[0].age_limit))
        else:
            # Add a senior category matching the max youth category's limit
            categories.insert(index, SeniorCategory(categories[index - 1].age_limit))
        categories.insert(0, NoCategory())
        return categories

    @cached_property
    def junior_categories(self) -> list[JuniorCategory]:
        return [
            category
            for category in self.player_categories
            if isinstance(category, JuniorCategory)
        ]

    @cached_property
    def senior_categories(self) -> list[SeniorCategory]:
        return [
            category
            for category in self.player_categories
            if isinstance(category, SeniorCategory)
        ]

    @property
    def tag_ids(self) -> list[int]:
        return self.stored_event.tag_ids

    @property
    def tags(self) -> list[Tag]:
        """The tags of the event; unknown ids are ignored (see data.tag)."""
        return SharlyChessConfig().resolve_tags(self.stored_event.tag_ids)

    @property
    def age_category_base_date(self) -> date | None:
        return self.stored_event.age_category_base_date

    @property
    def age_category_change_month(self) -> int:
        return self.stored_event.age_category_change_month

    @property
    def enabled_plugins(self) -> list[Plugin]:
        """The event's enabled plugins, excluding any that don't support
        the event's type (e.g. enabled before the type was set, or stored
        by an older version that didn't enforce type support)."""
        return [
            plugin
            for plugin_id in self.stored_event.enabled_plugins
            if (plugin := plugin_manager.plugins_by_id[plugin_id]).supports_event_type(
                self.event_type
            )
        ]

    @property
    def location(self) -> str | None:
        return self.stored_event.location

    @property
    def organiser_name(self) -> str | None:
        return self.stored_event.organiser_name

    @property
    def organiser_home_page(self) -> str | None:
        return self.stored_event.organiser_home_page

    @property
    def organiser_email(self) -> str | None:
        return self.stored_event.organiser_email

    @property
    def organiser_director(self) -> str | None:
        return self.stored_event.organiser_director

    @property
    def background_color(self) -> str:
        return (
            self.stored_event.background_color
            or SharlyChessConfig.default_background_color
        )

    @property
    def timer_colors(self) -> dict[int, str]:
        return dict(SharlyChessConfig.timer_colors)

    @cached_property
    def timer_delays(self) -> dict[int, int]:
        delays = dict(SharlyChessConfig.default_timer_delays)
        stored_delays = self.stored_event.timer_delays
        if stored_delays is not None:
            for i in range(1, 4):
                if i in stored_delays and (delay := stored_delays[i]) is not None:
                    delays[i] = delay
        return delays

    @property
    def public(self) -> bool:
        return self.stored_event.public

    @property
    def message_text(self) -> str | None:
        return self.stored_event.message_text

    @property
    def message_color(self) -> str:
        return SharlyChessConfig.message_color

    @property
    def message_background_color(self) -> str:
        return SharlyChessConfig.message_background_color

    @property
    def screens(self) -> Collection[Screen]:
        return self.screens_by_uniq_id.values()

    @property
    def sorted_screens(self) -> list[Screen]:
        return sorted(self.screens, key=by('name'))

    @property
    def sorted_screens_by_screen_type(
        self,
    ) -> defaultdict[str, list[Screen]]:
        sorted_screens_by_screen_type: defaultdict[str, list[Screen]] = defaultdict(
            list[Screen]
        )
        for screen in self.sorted_screens:
            sorted_screens_by_screen_type[screen.type].append(screen)
        return sorted_screens_by_screen_type

    @property
    def sorted_public_screens(self) -> list[Screen]:
        return [screen for screen in self.sorted_screens if screen.public]

    @property
    def sorted_public_screens_by_screen_type(
        self,
    ) -> defaultdict[str, list[Screen]]:
        sorted_public_screens_by_screen_type: defaultdict[str, list[Screen]] = (
            defaultdict(list[Screen])
        )
        for screen in self.sorted_public_screens:
            sorted_public_screens_by_screen_type[screen.type].append(screen)
        return sorted_public_screens_by_screen_type

    @property
    def rotators(self) -> Collection[Rotator]:
        return self.rotators_by_id.values()

    @cached_property
    def sorted_rotators(self) -> list[Rotator]:
        return sorted(self.rotators, key=by('name'))

    @cached_property
    def public_sorted_rotators(self) -> list[Rotator]:
        return [rotator for rotator in self.sorted_rotators if rotator.public]

    @cached_property
    def timers_by_id(self) -> dict[int, Timer]:
        timers_by_id: dict[int, Timer] = {
            stored_timer.id: Timer(self, stored_timer)
            for stored_timer in self.stored_event.stored_timers
            if stored_timer.id is not None
        }
        return timers_by_id

    @property
    def timers(self) -> Collection[Timer]:
        return self.timers_by_id.values()

    @property
    def timers_by_name(self) -> dict[str, Timer]:
        return {timer.name: timer for timer in self.timers}

    def get_unused_timer_name(self, base_name: str | None = None) -> str:
        """Returns the first unused timer name looking like base_name:
        base_name, or base_name (2), or base_name (n+1)..."""
        return Utils.get_unused_item_name(base_name or _('Timer'), self.timers_by_name)

    def create_timer(self, stored_timer: StoredTimer) -> Timer:
        with EventDatabase(self.uniq_id, True) as database:
            timer_id = database.add_stored_timer(stored_timer)
            stored_timer.id = timer_id
            for stored_timer_hour in stored_timer.stored_timer_hours:
                stored_timer_hour.timer_id = timer_id
                stored_timer_hour.id = database.add_stored_timer_hour(stored_timer_hour)
        self.stored_event.stored_timers.append(stored_timer)
        timer = Timer(self, stored_timer)
        self.timers_by_id[timer.id] = timer
        return timer

    def delete_timer(self, timer: Timer) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_timer(timer.id)
        with suppress(ValueError):
            self.stored_event.stored_timers.remove(timer.stored_timer)
        if timer.id in self.timers_by_id:
            del self.timers_by_id[timer.id]

    @property
    def tournaments(self) -> Collection[Tournament]:
        return self.tournaments_by_id.values()

    @cached_property
    def tournaments_by_id(self) -> dict[int, Tournament]:
        tournaments_by_id: dict[int, Tournament] = {
            stored_tournament.id: Tournament(self, stored_tournament)
            for stored_tournament in self.stored_event.stored_tournaments
            if stored_tournament.id is not None
        }
        return tournaments_by_id

    @cached_property
    def tournaments_by_name(self) -> dict[str, Tournament]:
        return {tournament.name: tournament for tournament in self.tournaments}

    @cached_property
    def sorted_tournaments(self) -> list[Tournament]:
        return sorted(self.tournaments, key=attrgetter('index'))

    @cached_property
    def sorted_not_finished_tournaments(self) -> list[Tournament]:
        return [
            tournament
            for tournament in self.sorted_tournaments
            if not tournament.finished
        ]

    @cached_property
    def player_distribution_error_message(self) -> str | None:
        """Returns an error message if distributing the player among the tournaments is not allowed, None otherwise."""
        if self.is_team_event:
            # Players belong to teams — distributing them individually
            # would tear the rosters apart.
            return _('Players cannot be distributed in a team event.')
        if not self.tournaments:
            return _('Can not distribute the players (no tournaments found).')
        if not self.player_count:
            return _('Can not distribute the players (no players found).')
        if len(self.tournaments) == 1:
            return _('Can not distribute the players (only one tournament).')
        if any(tournament.started for tournament in self.tournaments):
            return _(
                'Distributing the players is not allowed once one tournament is started.'
            )
        if any(
            tournament.cadence != self.sorted_tournaments[0].cadence
            for tournament in self.sorted_tournaments[1:]
        ):
            return _(
                'Distributing the players is allowed only if all the tournaments use the same rating.'
            )
        if error_message := plugin_manager.hook_for_event(
            self, 'player_distribution_error_message'
        )(event=self):
            return cast(str | None, error_message)
        return None

    @cached_property
    def plugin_data(self) -> dict[str, PluginData]:
        return {
            plugin_id: plugin_data_class.from_stored_value(
                self.stored_event.plugin_data.get(plugin_id, {})
            )
            for plugin_id, plugin_data_class in self.plugin_data_class_by_plugin_id().items()
        }

    # --------------------------------------------------------------------------
    # Players
    # --------------------------------------------------------------------------

    def clear_player_cache(self) -> None:
        Utils.reset_cached_properties(
            self,
            'player_count',
            'players_by_id',
            'sorted_players',
        )

    def add_player(
        self,
        stored_player: StoredPlayer,
        tournaments: list[Tournament],
        replaced_player_id: int | None = None,
        replaced_from_round: int | None = None,
    ) -> int:
        """Add *stored_player* to the event and to *tournaments*; with
        *replaced_player_id*, to take the seat of that player of the single
        tournament given from the round *replaced_from_round* on."""
        assert replaced_player_id is None or len(tournaments) == 1
        with EventDatabase(self.uniq_id, True) as database:
            player_id = self._insert_player(
                database,
                stored_player,
                tournaments,
                replaced_player_id=replaced_player_id,
                replaced_from_round=replaced_from_round,
            )
        for tournament in tournaments:
            tournament.pairing_system.players_joined(tournament)
        return player_id

    def add_players(
        self, stored_players: list[StoredPlayer], tournaments: list[Tournament]
    ) -> list[int]:
        """Add *stored_players* to the event and to *tournaments* at once."""
        with EventDatabase(self.uniq_id, True) as database:
            player_ids = [
                self._insert_player(database, stored_player, tournaments)
                for stored_player in stored_players
            ]
        if player_ids:
            for tournament in tournaments:
                tournament.pairing_system.players_joined(tournament)
        return player_ids

    def _insert_player(
        self,
        database: EventDatabase,
        stored_player: StoredPlayer,
        tournaments: list[Tournament],
        replaced_player_id: int | None = None,
        replaced_from_round: int | None = None,
    ) -> int:
        stored_player.id = database.add_stored_player(stored_player)
        self.stored_event.stored_players.append(stored_player)
        self.clear_player_cache()
        for tournament in tournaments:
            tournament.add_player_to_tournament(
                stored_player,
                database,
                replaced_player_id=replaced_player_id,
                replaced_from_round=replaced_from_round,
            )
        name = Player.player_full_name(
            stored_player.first_name, stored_player.last_name
        )
        if replaced_player_id is not None:
            [tournament] = tournaments
            replaced = tournament.tournament_players_by_id[replaced_player_id]
            journal.record(
                self.uniq_id,
                JournalAction.PLAYER_REPLACED,
                tournament=tournament,
                round_=replaced_from_round,
                player_id=stored_player.id,
                data={'player': name, 'replaced': replaced.full_name},
            )
        else:
            journal.record(
                self.uniq_id,
                JournalAction.PLAYER_ADDED,
                tournament=tournaments[0] if len(tournaments) == 1 else None,
                player_id=stored_player.id,
                data={'player': name},
            )
        assert stored_player.id is not None
        return stored_player.id

    def delete_player(self, player: Player) -> None:
        """Raises :class:`PairedDeletionError` when the player has been
        paired in a tournament of the event."""
        if player.paired_tournament is not None:
            raise PairedDeletionError(
                f'Player [{player.full_name}] has pairings and cannot be deleted.'
            )
        for entered_tournament in self.tournaments:
            tournament_player = entered_tournament.tournament_players_by_id.get(
                player.id
            )
            if (
                tournament_player is not None
                and tournament_player.is_withdrawable_replacement
            ):
                entered_tournament.withdraw_replacement(tournament_player)
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_player(player.id)
            journal.record(
                self.uniq_id,
                JournalAction.PLAYER_DELETED,
                tournament=player.optional_single_tournament,
                player_id=player.id,
                data={'player': player.full_name},
            )
        del self.players_by_id[player.id]
        tournament = player.optional_single_tournament
        if tournament is not None:
            tournament.unregister_rostered_player(player.id)
        self.notify_players_deleted([player])

    def players_replaced_by_import(self, tournament: Tournament | None) -> list[Player]:
        """The players an import deleting the existing ones removes from the
        event: those only *tournament* holds, or all of them when the import
        is made at the event level."""
        if tournament is None:
            return list(self.players)
        return [
            player
            for player in tournament.tournament_players
            if not any(
                player.id in other.tournament_players_by_id
                for other in self.tournaments
                if other.id != tournament.id
            )
        ]

    def carry_over_reimported_players(
        self, replaced_players: list[Player], stored_players: list[StoredPlayer]
    ) -> list[Player]:
        """Give each imported player the plugin data of the replaced player
        identified as the same person, so that the links to external services
        survive the import. Returns the replaced players the import drops."""
        unmatched_by_id = {player.id: player for player in replaced_players}
        keys_by_player_id = {
            player.id: self.get_player_identity_keys(player.stored_player)
            for player in replaced_players
        }
        for stored_player in stored_players:
            keys = self.get_player_identity_keys(stored_player)
            match_id = next(
                (
                    player_id
                    for player_id in unmatched_by_id
                    if keys & keys_by_player_id[player_id]
                ),
                None,
            )
            if match_id is None:
                continue
            match = unmatched_by_id.pop(match_id)
            for plugin_id, value in match.stored_player.plugin_data.items():
                stored_player.plugin_data.setdefault(plugin_id, value)
        return list(unmatched_by_id.values())

    def notify_players_deleted(self, players: list[Player]) -> None:
        for player in players:
            plugin_manager.hook_for_event(self, 'on_player_deleted')(player=player)

    def update_player(self, player: Player, new_stored_player: StoredPlayer) -> None:
        new_stored_player.id = player.id
        new_stored_player.check_in = player.check_in
        old_stored_player = player.stored_player
        old_name = Player.player_full_name(
            old_stored_player.first_name, old_stored_player.last_name
        )
        new_name = Player.player_full_name(
            new_stored_player.first_name, new_stored_player.last_name
        )
        player.replace_stored_player(new_stored_player)
        with EventDatabase(self.uniq_id, True) as database:
            database.update_stored_player(player.stored_player)
            tournament = player.optional_single_tournament
            if new_name != old_name:
                journal.record(
                    self.uniq_id,
                    JournalAction.PLAYER_RENAMED,
                    tournament=tournament,
                    player_id=player.id,
                    data={'old': old_name, 'new': new_name},
                )
            elif old_stored_player != new_stored_player:
                journal.record(
                    self.uniq_id,
                    JournalAction.PLAYER_EDITED,
                    tournament=tournament,
                    player_id=player.id,
                    data={'player': new_name},
                )

    def update_players(self, players: list[Player], source: str | None = None) -> None:
        """Save *players*, updated from *source* (a rating list, a data
        source)."""
        with EventDatabase(self.uniq_id, True) as database:
            for player in players:
                database.update_stored_player(player.stored_player)
            if players:
                journal.record(
                    self.uniq_id,
                    JournalAction.PLAYERS_UPDATED,
                    data={'count': len(players), 'source': source},
                )

    def _are_player_duplicates(
        self, stored_player: StoredPlayer, player: Player
    ) -> bool:
        if player.id == stored_player.id:
            return False
        if stored_player.date_of_birth and (
            stored_player.last_name,
            stored_player.first_name,
            stored_player.date_of_birth,
        ) == (player.last_name, player.first_name, player.date_of_birth):
            return True
        if stored_player.fide_id and stored_player.fide_id == player.fide_id:
            return True
        if (
            national_identity := self.national_identity(stored_player)
        ) and national_identity == self.national_identity(player.stored_player):
            return True
        duplicate_key_hook = plugin_manager.hook_for_event(
            self, 'get_player_duplicate_key'
        )
        stored_player_keys = set(duplicate_key_hook(stored_player=stored_player))
        return not stored_player_keys.isdisjoint(
            duplicate_key_hook(stored_player=player.stored_player)
        )

    def get_player_duplicate(
        self,
        stored_player: StoredPlayer,
        tournament: Tournament,
        player_id: int | None = None,
    ) -> Player | None:
        players = (
            tournament.tournament_players
            if self.allow_multi_tournament_players
            else self.players
        )
        return next(
            (
                player
                for player in players
                if player.id != player_id
                and self._are_player_duplicates(stored_player, player)
            ),
            None,
        )

    def get_player_identity_keys(self, stored_player: StoredPlayer) -> set[tuple]:
        """The keys identifying a player as the same person elsewhere —
        in another tournament, or in another event, where they are stored
        as a distinct player with a different id."""
        keys: set[tuple] = set()
        if stored_player.date_of_birth and stored_player.first_name:
            keys.add(
                (
                    'name',
                    stored_player.last_name,
                    stored_player.first_name,
                    stored_player.date_of_birth,
                )
            )
        if stored_player.fide_id:
            keys.add(('fide', stored_player.fide_id))
        if national_identity := self.national_identity(stored_player):
            keys.add(('national', *national_identity))
        keys.update(
            ('plugin', key)
            for key in plugin_manager.hook_for_event(self, 'get_player_duplicate_key')(
                stored_player=stored_player
            )
        )
        return keys

    @property
    def has_multi_tournament_players(self) -> bool:
        duplicate_key_hook = plugin_manager.hook_for_event(
            self, 'get_player_duplicate_key'
        )

        # None and '' remain distinct despite Player normalizing both to ''.
        seen_birth_identities: dict[tuple[str, str, date], bool] = {}
        seen_fide_ids: set[int] = set()
        seen_national_identities: set[tuple[str, str]] = set()
        seen_plugin_keys: set[object] = set()

        for player in self.players:
            stored_player = player.stored_player
            if stored_player.date_of_birth:
                birth_identity = (
                    stored_player.last_name,
                    stored_player.first_name or '',
                    stored_player.date_of_birth,
                )
                if seen_non_null_name := seen_birth_identities.get(birth_identity):
                    return True
                if (
                    birth_identity in seen_birth_identities
                    and stored_player.first_name is not None
                ):
                    return True
                seen_birth_identities[birth_identity] = (
                    seen_non_null_name or stored_player.first_name is not None
                )
            if stored_player.fide_id:
                if stored_player.fide_id in seen_fide_ids:
                    return True
                seen_fide_ids.add(stored_player.fide_id)
            if national_identity := self.national_identity(stored_player):
                if national_identity in seen_national_identities:
                    return True
                seen_national_identities.add(national_identity)
            for key in duplicate_key_hook(stored_player=stored_player):
                if key in seen_plugin_keys:
                    return True
                seen_plugin_keys.add(key)
        return False

    @property
    def player_count(self) -> int:
        return len(self.players_by_id)

    @property
    def team_count(self) -> int:
        return len(self.stored_event.stored_teams)

    @cached_property
    def players_by_id(self) -> dict[int, Player]:
        return {
            stored_player.id: Player(self, stored_player)
            for stored_player in self.stored_event.stored_players
            if stored_player.id is not None
        }

    @property
    def players(self) -> Collection[Player]:
        return self.players_by_id.values()

    @cached_property
    def sorted_players(self) -> list[Player]:
        return sorted(self.players, key=attrgetter('name_sort_key'))

    @property
    def tournament_players(self) -> list[TournamentPlayer]:
        return list(
            itertools.chain.from_iterable(
                [tournament.tournament_players for tournament in self.tournaments]
            )
        )

    def get_unused_tournament_name(
        self,
        base_name: str | None = None,
    ) -> str:
        """Returns the first unused tournament name looking like base_name:
        base_name, or base_name (2), or base_name (n+1)..."""
        return Utils.get_unused_item_name(
            base_name or _('New tournament'),
            [tournament.name for tournament in self.tournaments],
        )

    def move_player_to_tournament(
        self, player: Player, destination_tournament: Tournament
    ) -> None:
        """Moves the given player from its current tournament to *destination_tournament*."""
        source_tournament = player.single_tournament
        with EventDatabase(self.uniq_id, write=True) as database:
            destination_tournament.add_player_to_tournament(
                player.stored_player, database
            )
            database.delete_stored_tournament_player(source_tournament.id, player.id)
            del source_tournament.tournament_players_by_id[player.id]
            journal.record(
                self.uniq_id,
                JournalAction.PLAYER_MOVED,
                tournament=destination_tournament,
                player_id=player.id,
                data={
                    'player': player.full_name,
                    'old': source_tournament.name,
                    'new': destination_tournament.name,
                },
            )
        player.optional_single_tournament_id = destination_tournament.id
        self.clear_player_cache()
        destination_tournament.pairing_system.players_joined(destination_tournament)

    def move_players_to_tournaments(
        self,
        target_tournament_ids_by_player_id: dict[int, int],
    ) -> None:
        """Moves the given players to the target tournaments."""
        with EventDatabase(self.uniq_id, write=True) as database:
            for (
                player_id,
                target_tournament_id,
            ) in target_tournament_ids_by_player_id.items():
                player = self.players_by_id[player_id]
                source_tournament: Tournament = player.single_tournament
                target_tournament: Tournament = self.tournaments_by_id[
                    target_tournament_id
                ]
                target_tournament.add_player_to_tournament(
                    player.stored_player, database
                )
                database.delete_stored_tournament_player(
                    source_tournament.id, player.id
                )
                del source_tournament.tournament_players_by_id[player.id]
                player.optional_single_tournament_id = target_tournament.id
            journal.record(
                self.uniq_id,
                JournalAction.PLAYERS_DISTRIBUTED,
                data={'count': len(target_tournament_ids_by_player_id)},
            )
        self.clear_player_cache()
        for target_tournament_id in set(target_tournament_ids_by_player_id.values()):
            target_tournament = self.tournaments_by_id[target_tournament_id]
            target_tournament.pairing_system.players_joined(target_tournament)

    # --------------------------------------------------------------------------
    # Teams
    # --------------------------------------------------------------------------

    @cached_property
    def teams_by_id(self) -> dict[int, Team]:
        return {
            stored_team.id: Team(self, stored_team)
            for stored_team in self.stored_event.stored_teams
            if stored_team.id is not None
        }

    @property
    def teams(self) -> Collection[Team]:
        return self.teams_by_id.values()

    @cached_property
    def sorted_teams(self) -> list[Team]:
        return sorted(self.teams, key=by('name'))

    def clear_team_cache(self) -> None:
        Utils.reset_cached_properties(
            self, 'teams_by_id', 'sorted_teams', 'team_groups_by_id'
        )

    @cached_property
    def team_groups_by_id(self) -> dict[int, TeamGroup]:
        return {
            stored_team_group.id: TeamGroup(self, stored_team_group)
            for stored_team_group in self.stored_event.stored_team_groups
            if stored_team_group.id is not None
        }

    @property
    def team_groups(self) -> Collection[TeamGroup]:
        return self.team_groups_by_id.values()

    def team_group_team_counts(self) -> dict[int, int]:
        """How many teams reference each group id."""
        counts: dict[int, int] = {}
        for team in self.teams:
            if team.group_id is not None:
                counts[team.group_id] = counts.get(team.group_id, 0) + 1
        return counts

    def add_team_group(self, name: str) -> TeamGroup:
        with EventDatabase(self.uniq_id, True) as database:
            group_id = database.add_stored_team_group(name)
            self.stored_event.stored_team_groups.append(
                StoredTeamGroup(id=group_id, name=name)
            )
        self.clear_team_cache()
        return self.team_groups_by_id[group_id]

    def find_or_create_team_group(self, name: str) -> TeamGroup:
        """Reuse the team group with this name (case-insensitive) or create
        one. Used when filling affiliations in bulk."""
        for group in self.team_groups:
            if group.name.lower() == name.lower():
                return group
        return self.add_team_group(name)

    def team_affiliation_sources(self) -> list[TeamAffiliationSource]:
        """The ways a team's affiliation can be derived from its players —
        core (the players' common club) plus any contributed by plugins."""
        from data.teams.team_affiliation import core_team_affiliation_sources
        from plugins.manager import plugin_manager

        sources = list(core_team_affiliation_sources())
        for plugin_result in plugin_manager.hook_for_event(
            self, 'get_team_affiliation_sources'
        )():
            if plugin_result:
                sources.extend(plugin_result)
        return sources

    def update_team_group(self, group_id: int, name: str) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.update_stored_team_group(group_id, name)
        for stored_team_group in self.stored_event.stored_team_groups:
            if stored_team_group.id == group_id:
                stored_team_group.name = name
        self.clear_team_cache()

    def delete_team_group(self, group_id: int) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_team_group(group_id)
        self.stored_event.stored_team_groups = [
            stored_team_group
            for stored_team_group in self.stored_event.stored_team_groups
            if stored_team_group.id != group_id
        ]
        # Detach the group from any team that referenced it (the DB FK
        # already set those to NULL via ON DELETE SET NULL).
        for stored_team in self.stored_event.stored_teams:
            if stored_team.group_id == group_id:
                stored_team.group_id = None
        self.clear_team_cache()

    def add_team(self, stored_team: StoredTeam) -> Team:
        with EventDatabase(self.uniq_id, True) as database:
            stored_team.id = database.add_stored_team(stored_team)
            self.stored_event.stored_teams.append(stored_team)
            journal.record(
                self.uniq_id,
                JournalAction.TEAM_ADDED,
                tournament=(
                    self.tournaments_by_id.get(stored_team.tournament_id)
                    if stored_team.tournament_id is not None
                    else None
                ),
                team_id=stored_team.id,
                data={'team': stored_team.name},
            )
        self.clear_team_cache()
        for tournament in self.tournaments:
            tournament.clear_team_cache()
        assert stored_team.id is not None
        return self.teams_by_id[stored_team.id]

    def delete_team(self, team: Team) -> None:
        """Raises :class:`PairedDeletionError` when the team has been
        paired."""
        if team.has_been_paired:
            raise PairedDeletionError(
                f'Team [{team.name}] has been paired and cannot be deleted.'
            )
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_team(team.id)
            journal.record(
                self.uniq_id,
                JournalAction.TEAM_DELETED,
                tournament=team.tournament,
                team_id=team.id,
                data={'team': team.name},
            )
        self.stored_event.stored_teams = [
            stored_team
            for stored_team in self.stored_event.stored_teams
            if stored_team.id != team.id
        ]
        self.clear_team_cache()
        for tournament in self.tournaments:
            tournament.clear_team_cache()

    @cached_property
    def basic_screens_by_id(self) -> dict[int, Screen]:
        screens_by_id: dict[int, Screen] = {
            stored_screen.id: Screen(self, stored_screen=stored_screen)
            for stored_screen in self.stored_event.stored_screens
            if stored_screen.id is not None
        }
        return screens_by_id

    @property
    def basic_screens(self) -> Collection[Screen]:
        return self.basic_screens_by_id.values()

    @cached_property
    def basic_screens_by_uniq_id(self) -> dict[str, Screen]:
        return {screen.uniq_id: screen for screen in self.basic_screens}

    @cached_property
    def sorted_basic_screens(self) -> list[Screen]:
        return sorted(self.basic_screens, key=by('name'))

    def get_unused_screen_uniq_id(
        self,
        screen_type: ScreenType | None = None,
        base_uniq_id: str | None = None,
    ) -> str:
        """Returns the first unused screen uniq_id looking like base_uniq_id:
        base_uniq_id, or base_uniq_id-2, or base_uniq_id-n+1...
        screen_type is used when the given ID is empty to set an ID that corresponds to the screen type."""
        screen_uniq_id = base_uniq_id
        if screen_uniq_id is None:
            if screen_type is None:
                raise ValueError('Either screen_type or base_uniq_id must be provided.')
            screen_uniq_id = _('{screen_type}-screen').format(
                screen_type=screen_type.value
            )

        return Utils.get_unused_item_uniq_id(
            screen_uniq_id,
            self.basic_screens_by_uniq_id,
        )

    def get_unused_screen_name(
        self,
        screen_type: ScreenType,
        base_name: str | None = None,
    ) -> str:
        """Returns the first unused screen name looking like base_name:
        base_name, or base_name (2), or base_name (n+1)...
        screen_type is used when the given name is empty to set a default name that corresponds to the screen type."""
        return Utils.get_unused_item_name(
            base_name or screen_type.name,
            [
                str(screen.name)
                for screen in self.basic_screens
                if screen.name is not None
            ],
        )

    @property
    def basic_screens_by_screen_type_by_id(
        self,
    ) -> defaultdict[str, dict[int, Screen]]:
        basic_screens_by_screen_type_by_id: defaultdict[str, dict[int, Screen]] = (
            defaultdict(dict[int, Screen])
        )
        for screen in self.basic_screens:
            basic_screens_by_screen_type_by_id[screen.type][screen.id] = screen
        return basic_screens_by_screen_type_by_id

    @property
    def sorted_basic_screens_by_screen_type(
        self,
    ) -> defaultdict[str, list[Screen]]:
        sorted_basic_screens_by_screen_type: defaultdict[str, list[Screen]] = (
            defaultdict(list[Screen])
        )

        for screen_type in self.basic_screens_by_screen_type_by_id:
            sorted_basic_screens_by_screen_type[screen_type] = sorted(
                self.basic_screens_by_screen_type_by_id[screen_type].values(),
                key=by('name'),
            )
        return sorted_basic_screens_by_screen_type

    @cached_property
    def families_by_id(self) -> dict[int, Family]:
        families_by_id: dict[int, Family] = {
            stored_family.id: Family(self, stored_family=stored_family)
            for stored_family in self.stored_event.stored_families
            if stored_family.id is not None
        }
        return families_by_id

    @property
    def families(self) -> Collection[Family]:
        return self.families_by_id.values()

    @cached_property
    def sorted_families(self) -> list[Family]:
        return sorted(self.families, key=by('name'))

    @cached_property
    def families_by_uniq_id(self) -> dict[str, Family]:
        return {family.uniq_id: family for family in self.families}

    @property
    def families_by_screen_type(self) -> dict[str, list[Family]]:
        families_by_screen_type: dict[str, list[Family]] = defaultdict(list)
        for family in self.sorted_families:
            families_by_screen_type[family.type].append(family)
        return families_by_screen_type

    def get_unused_family_uniq_id(
        self,
        family_type: ScreenType | None = None,
        base_uniq_id: str | None = None,
    ) -> str:
        """Returns the first unused family uniq_id looking like base_uniq_id:
        base_uniq_id, or base_uniq_id-2, or base_uniq_id-n+1...
        family_type is used when the given ID is empty to set an ID that corresponds to the family type."""
        family_uniq_id = base_uniq_id
        if family_uniq_id is None:
            if family_type is None:
                raise ValueError('Either family_type or base_uniq_id must be provided.')
            family_uniq_id = _('{family_type}-screen').format(
                family_type=family_type.value
            )
        return Utils.get_unused_item_uniq_id(
            family_uniq_id,
            self.families_by_uniq_id,
        )

    def get_unused_family_name(
        self,
        family_type: ScreenType,
        base_name: str | None = None,
    ) -> str:
        """Returns the first unused family name looking like base_name:
        base_name, or base_name (2), or base_name (n+1)...
        family_type is used when the given name is empty to set a name that corresponds to the family type."""
        return Utils.get_unused_item_name(
            base_name or family_type.name,
            [family.name for family in self.families],
        )

    @property
    def screens_by_uniq_id(self) -> dict[str, Screen]:
        screens_by_uniq_id: dict[str, Screen] = copy.copy(self.basic_screens_by_uniq_id)
        for family in self.families:
            screens_by_uniq_id |= family.screens_by_uniq_id
        return screens_by_uniq_id

    @property
    def family_screens_by_uniq_id(self) -> dict[str, Screen]:
        family_screens_by_uniq_id: dict[str, Screen] = {}
        for family in self.families:
            family_screens_by_uniq_id |= family.screens_by_uniq_id
        return family_screens_by_uniq_id

    @cached_property
    def rotators_by_id(self) -> dict[int, Rotator]:
        rotators_by_id: dict[int, Rotator] = {
            stored_rotator.id: Rotator(self, stored_rotator)
            for stored_rotator in self.stored_event.stored_rotators
            if stored_rotator.id is not None
        }
        return rotators_by_id

    @cached_property
    def rotators_by_name(self) -> dict[str, Rotator]:
        return {rotator.name: rotator for rotator in self.rotators}

    def get_unused_rotator_name(self, base_name: str | None = None) -> str:
        """Returns the first unused rotator name looking like base_name:
        base_name, or base_name (2), or base_name (n+1)..."""
        return Utils.get_unused_item_name(
            base_name or pgettext('one rotator', 'Rotator'), self.rotators_by_name
        )

    def create_rotator(self, stored_rotator: StoredRotator) -> Rotator:
        with EventDatabase(self.uniq_id, True) as database:
            rotator_id = database.add_stored_rotator(stored_rotator)
            stored_rotator.id = rotator_id
            for rotating_screen in stored_rotator.stored_rotating_screens:
                rotating_screen.rotator_id = rotator_id
                rotating_screen.id = database.add_stored_rotating_screen(
                    rotating_screen
                )
        self.stored_event.stored_rotators.append(stored_rotator)
        rotator = Rotator(self, stored_rotator)
        self.rotators_by_id[rotator.id] = rotator
        return rotator

    def update_rotator(self, stored_rotator: StoredRotator) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.update_stored_rotator(stored_rotator)

    def set_rotator_display_controllers(
        self, rotator_id: int, display_controller_ids: list[int]
    ) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.set_stored_rotator_display_controllers(
                rotator_id, display_controller_ids
            )
        for display_controller in self.display_controllers:
            stored = display_controller.stored_display_controller
            stored.item_rotator_ids = [
                item_id for item_id in stored.item_rotator_ids if item_id != rotator_id
            ]
            if display_controller.id in display_controller_ids:
                stored.item_rotator_ids.append(rotator_id)

    def delete_rotator(self, rotator: Rotator) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_rotator(rotator.id)
        with suppress(ValueError):
            self.stored_event.stored_rotators.remove(rotator.stored_rotator)
        if rotator.id in self.rotators_by_id:
            del self.rotators_by_id[rotator.id]

    @cached_property
    def menus_by_id(self) -> dict[int, Menu]:
        return {
            stored_menu.id: Menu(self, stored_menu)
            for stored_menu in self.stored_event.stored_menus
            if stored_menu.id is not None
        }

    @cached_property
    def menus_by_name(self) -> dict[str, Menu]:
        return {menu.name: menu for menu in self.menus_by_id.values()}

    @property
    def sorted_menus(self) -> list[Menu]:
        return sorted(self.menus_by_id.values(), key=by('name'))

    def get_unused_menu_name(self, base_name: str | None = None) -> str:
        """Returns the first unused menu name looking like base_name:
        base_name, or base_name (2), or base_name (n+1)..."""
        return Utils.get_unused_item_name(
            base_name or pgettext('one menu', 'Menu'), self.menus_by_name
        )

    def create_menu(self, stored_menu: StoredMenu) -> Menu:
        with EventDatabase(self.uniq_id, True) as database:
            menu_id = database.add_stored_menu(stored_menu)
            stored_menu.id = menu_id
            for menu_item in stored_menu.stored_menu_items:
                menu_item.menu_id = menu_id
                menu_item.id = database.add_stored_menu_item(menu_item)
        self.stored_event.stored_menus.append(stored_menu)
        menu = Menu(self, stored_menu)
        self.menus_by_id[menu.id] = menu
        return menu

    def update_menu(self, stored_menu: StoredMenu) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.update_stored_menu(stored_menu)

    def set_menu_display_controllers(
        self, menu_id: int, display_controller_ids: list[int]
    ) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.set_stored_menu_display_controllers(
                menu_id, display_controller_ids
            )
        for display_controller in self.display_controllers:
            stored = display_controller.stored_display_controller
            stored.item_menu_ids = [
                item_id for item_id in stored.item_menu_ids if item_id != menu_id
            ]
            if display_controller.id in display_controller_ids:
                stored.item_menu_ids.append(menu_id)

    def delete_menu(self, menu: Menu) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_menu(menu.id)
        with suppress(ValueError):
            self.stored_event.stored_menus.remove(menu.stored_menu)
        if menu.id in self.menus_by_id:
            del self.menus_by_id[menu.id]

    def menus_for(self, include_private: bool, *, remote: bool) -> list[Menu]:
        """The menus with something a viewer can reach."""
        return [
            menu
            for menu in self.sorted_menus
            if menu.screens_for(include_private, remote=remote)
        ]

    @cached_property
    def display_controllers_by_id(self) -> dict[int, DisplayController]:
        display_controllers_by_id: dict[int, DisplayController] = {
            stored_display_controller.id: DisplayController(
                self, stored_display_controller
            )
            for stored_display_controller in self.stored_event.stored_display_controllers
            if stored_display_controller.id is not None
        }
        return display_controllers_by_id

    @property
    def display_controllers(self) -> Collection[DisplayController]:
        return self.display_controllers_by_id.values()

    @cached_property
    def display_controllers_by_name(self) -> dict[str, DisplayController]:
        return {
            display_controller.name: display_controller
            for display_controller in self.display_controllers
        }

    @cached_property
    def sorted_display_controllers(self) -> list[DisplayController]:
        return sorted(self.display_controllers, key=by('name'))

    @cached_property
    def sorted_public_display_controllers(self) -> list[DisplayController]:
        return [
            controller
            for controller in self.sorted_display_controllers
            if controller.public
        ]

    # -------------------------------------------------------------------------
    # Accounts
    # -------------------------------------------------------------------------

    @property
    def predefined_accounts(self) -> bool:
        """Returns True if predefined accounts, False otherwise."""
        return not self.stored_event.stored_accounts

    @cached_property
    def accounts_by_id(self) -> dict[int, Account]:
        if self.predefined_accounts:
            return {
                account.id: account
                for account in [
                    Account.predefined_administrator_account(),
                    Account.predefined_anonymous_account(),
                ]
            }
        return {
            stored_account.id: Account(stored_account)
            for stored_account in self.stored_event.stored_accounts
            if stored_account.id is not None
        }

    @property
    def accounts(self) -> Collection[Account]:
        return self.accounts_by_id.values()

    def create_predefined_accounts(self) -> None:
        """Sets own accounts if not already done"""
        if not self.predefined_accounts:
            raise ValueError('Default accounts already exist.')
        with (
            journal.not_journaled(
                'the default accounts, already in effect, written down'
            ),
            EventDatabase(self.uniq_id, True) as database,
        ):
            for account in self.accounts:
                stored_account = account.stored_account
                database.add_stored_account(stored_account)
                for stored_permission in stored_account.stored_permissions:
                    database.add_stored_permission(stored_permission)
                self.stored_event.stored_accounts.append(stored_account)

    def create_account(self, stored_account: StoredAccount) -> Account:
        if self.predefined_accounts:
            self.create_predefined_accounts()
        with EventDatabase(self.uniq_id, True) as database:
            account_id = database.add_stored_account(stored_account)
            stored_account.id = account_id
            for stored_permission in stored_account.stored_permissions:
                stored_permission.account_id = account_id
                database.add_stored_permission(stored_permission)
            for stored_role in stored_account.stored_roles:
                stored_role.account_id = account_id
                self.set_account_role(database, stored_role)
            self._record_account(JournalAction.ACCOUNT_CREATED, Account(stored_account))
        self.stored_event.stored_accounts.append(stored_account)
        account = Account(stored_account)
        self.accounts_by_id[account.id] = account
        return account

    def update_account(self, stored_account: StoredAccount) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.update_stored_account(stored_account)
            database.delete_stored_roles(account_id=stored_account.id)
            for stored_role in stored_account.stored_roles:
                stored_role.account_id = stored_account.id
                self.set_account_role(database, stored_role)
            self._record_account(JournalAction.ACCOUNT_UPDATED, Account(stored_account))

    def _record_account(
        self,
        action: JournalAction,
        account: Account,
        permission: Permission | None = None,
    ) -> None:
        journal.record(
            self.uniq_id,
            action,
            data={'account': account.full_name, 'account_id': account.id}
            | (
                {'level': permission.access_level.localized_name()}
                if permission is not None
                else {}
            ),
        )

    def delete_account(self, account: Account) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_account(account.id)
            self._record_account(JournalAction.ACCOUNT_DELETED, account)
            database.commit()
        with suppress(ValueError):
            self.stored_event.stored_accounts.remove(account.stored_account)
        if account.id in self.accounts_by_id:
            del self.accounts_by_id[account.id]

    def set_account_role(
        self,
        database: EventDatabase,
        stored_role: StoredRole,
    ) -> None:
        assert stored_role.account_id is not None
        if stored_role.role == RoleType.CHIEF_ARBITER.value:
            # Delete any previous chief arbiter roles for these tournaments
            database.delete_stored_roles(
                role=RoleType.CHIEF_ARBITER.value,
                tournament_ids=stored_role.tournament_ids,
            )
        database.add_stored_roles(
            stored_role.account_id, stored_role.role, stored_role.tournament_ids
        )

    @staticmethod
    def _delete_redundant_account_permissions(
        account: Account, database: EventDatabase
    ) -> None:
        redundant_stored_permissions = [
            permission.stored_permission
            for permission in account.permissions
            if account.is_permission_redundant(permission)
        ]
        for stored_permission in redundant_stored_permissions:
            database.delete_stored_permission(stored_permission)
            account.stored_account.stored_permissions.remove(stored_permission)

    def add_account_permission(
        self, account: Account, stored_permission: StoredPermission
    ) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.add_stored_permission(stored_permission)
            account.stored_account.stored_permissions.append(stored_permission)
            self._delete_redundant_account_permissions(account, database)
            self._record_account(
                JournalAction.PERMISSION_GRANTED, account, Permission(stored_permission)
            )

    def update_account_permission(
        self,
        account: Account,
        permission: Permission,
        stored_permission: StoredPermission,
    ) -> None:
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_permission(permission.stored_permission)
            database.add_stored_permission(stored_permission)
            stored_permissions = account.stored_account.stored_permissions
            stored_permissions.remove(permission.stored_permission)
            stored_permissions.append(stored_permission)
            self._delete_redundant_account_permissions(account, database)
            self._record_account(
                JournalAction.PERMISSION_CHANGED, account, Permission(stored_permission)
            )

    def delete_account_permission(
        self, account: Account, permission: Permission
    ) -> None:
        stored_permission = permission.stored_permission
        with EventDatabase(self.uniq_id, True) as database:
            database.delete_stored_permission(stored_permission)
            self._record_account(JournalAction.PERMISSION_REVOKED, account, permission)
        account.stored_account.stored_permissions.remove(stored_permission)

    @property
    def sorted_accounts(self) -> list[Account]:
        return sorted(
            self.accounts,
            key=lambda account: (
                not account.administrator,
                account.anonymous,
                normalized_key(account.full_name),
            ),
        )

    @property
    def user_accounts_by_id(self) -> dict[int, Account]:
        return {
            account.id: account for account in self.accounts if account.user_account
        }

    @property
    def active_user_accounts_by_id(self) -> dict[int, Account]:
        return {
            account.id: account
            for account in self.accounts
            if account.user_account and account.active
        }

    @property
    def user_accounts_by_name(self) -> dict[str, Account]:
        return {
            account.full_name: account
            for account in self.accounts
            if account.user_account
        }

    @property
    def sorted_user_accounts(self) -> list[Account]:
        return sorted(
            self.user_accounts_by_name.values(),
            key=by('full_name'),
        )

    @property
    def active_user_accounts_by_name(self) -> dict[str, Account]:
        return {
            account.full_name: account
            for account in self.accounts
            if account.user_account and account.active
        }

    @property
    def sorted_active_user_accounts(self) -> list[Account]:
        return sorted(
            self.active_user_accounts_by_name.values(),
            key=by('full_name'),
        )

    @property
    def sorted_loginable_user_accounts(self) -> list[Account]:
        """The active user accounts that have a password, i.e. that can be used
        to log in."""
        return [
            account
            for account in self.sorted_active_user_accounts
            if account.password_hash
        ]

    @property
    def administrator_account(self) -> Account:
        return self.accounts_by_id[Account.ADMINISTRATOR_ID]

    @property
    def anonymous_account(self) -> Account:
        return self.accounts_by_id[Account.ANONYMOUS_ID]

    # -------------------------------------------------------------------------
    # Plugins
    # -------------------------------------------------------------------------

    def __lt__(self, other: Event) -> bool:
        # p1 < p2 calls p1.__lt__(p2)
        return self.uniq_id > other.uniq_id

    def __eq__(self, other: object) -> bool | NotImplementedType:
        # p1 == p2 calls p1.__eq__(p2)
        if not isinstance(other, self.__class__):
            return NotImplemented
        return self.uniq_id == other.uniq_id

    def __hash__(self) -> int:
        return hash(self.uniq_id)
