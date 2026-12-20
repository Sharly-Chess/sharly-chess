from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict, is_dataclass
from logging import Logger
from typing import Any, ClassVar, cast, get_args, get_origin

from litestar.exceptions import ImproperlyConfiguredException
from litestar.plugins.htmx import HTMXRequest

from common.i18n import locales, DEFAULT_LOCALE
from common.logger import get_logger
from common.sharly_chess_config import SharlyChessConfig
from data.event import Event
from data.input_output.dict_reader import dict_to_dataclass
from data.permissions import WarningLevel
from data.tournament import Tournament

logger: Logger = get_logger()


class SessionVariable[T](ABC):
    def __init__(self, request: HTMXRequest):
        self.request = request

    @property
    @abstractmethod
    def key(self) -> str:
        """Key used to store and retrieve the variable from the session.
        Has to be unique amongst all session variables."""

    @property
    @abstractmethod
    def default_value(self) -> T:
        """Default value used for the variable when nothing's stored in the session."""

    def get(self) -> T:
        try:
            session = self.request.session
        except ImproperlyConfiguredException:
            # The error page of an address no route answers is drawn before
            # the session is opened.
            return self.default_value
        return cast(T, session.get(self.key, self.default_value))

    def set(self, value: T) -> None:
        self.request.session[self.key] = value

    def unset(self) -> None:
        self.request.session.pop(self.key, None)


class NoneSessionVariable[T](SessionVariable[T | None], ABC):
    @property
    def default_value(self) -> T | None:
        return None


class BoolSessionVariable(SessionVariable[bool], ABC):
    @property
    def default_value(self) -> bool:
        return False


class StrSessionVariable(SessionVariable[str], ABC):
    @property
    def default_value(self) -> str:
        return ''


class ListSessionVariable[T](SessionVariable[list[T]], ABC):
    @property
    def default_value(self) -> list[T]:
        return []


class WrapperListSessionVariable[T](ListSessionVariable[T], ABC):
    @abstractmethod
    def from_session_value(self, value: Any) -> T:
        """Initialize an object of type T from the session value."""

    @abstractmethod
    def to_session_value(self, element: T) -> Any:
        """Get the value stored in the session for an element."""

    def get(self) -> list[T]:
        return [
            self.from_session_value(value)
            for value in self.request.session.get(self.key, self.default_value)
        ]

    def set(self, value: list[T]) -> None:
        self.request.session[self.key] = [
            self.to_session_value(element) for element in value
        ]


class SubKeySessionVariable[T](SessionVariable[T], ABC):
    def __init__(self, request: HTMXRequest, sub_key: str):
        super().__init__(request)
        self.sub_key = sub_key

    def set(self, value: T) -> None:
        if self.key not in self.request.session:
            self.request.session[self.key] = {}
        self.request.session[self.key][self.sub_key] = value

    def get(self) -> T:
        if self.key not in self.request.session:
            return self.default_value
        return cast(
            T, self.request.session[self.key].get(self.sub_key, self.default_value)
        )

    def unset(self) -> None:
        if self.key not in self.request.session:
            return
        self.request.session[self.key].pop(self.sub_key, None)


class EventSessionVariable[T](SubKeySessionVariable[T], ABC):
    def __init__(self, request: HTMXRequest, event: Event):
        super().__init__(request, event.uniq_id)


class EventNoneSessionVariable[T](EventSessionVariable[T | None], ABC):
    @property
    def default_value(self) -> T | None:
        return None


class TournamentSessionVariable[T](SubKeySessionVariable[T], ABC):
    def __init__(self, request: HTMXRequest, tournament: Tournament):
        super().__init__(request, f'{tournament.event.uniq_id}|{tournament.id}')


class DataclassSessionVariable[T](SessionVariable[T], ABC):
    _data_class: ClassVar[type[Any]]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)

        for base in getattr(cls, '__orig_bases__', ()):
            if get_origin(base) is DataclassSessionVariable:
                (dc,) = get_args(base)

                if not isinstance(dc, type):
                    raise TypeError(
                        f'{cls.__name__} must be parametrized with a dataclass *type*, '
                        f'got {dc!r}'
                    )

                if not is_dataclass(dc):
                    raise TypeError(
                        f'{cls.__name__} must be parametrized with a dataclass type, '
                        f'got {dc.__name__}'
                    )

                cls._data_class = dc
                return

        raise TypeError(
            f'{cls.__name__} must inherit as DataclassSessionVariable[SomeDataclass]'
        )

    @property
    def data_class(self) -> type[T]:
        return self.__class__._data_class

    @property
    def default_value(self) -> T:
        return self.data_class()

    def get(self) -> T:
        if self.key not in self.request.session:
            return self.default_value
        return dict_to_dataclass(self.data_class, self.request.session[self.key])

    def set(self, value: T) -> None:
        self.request.session[self.key] = asdict(cast(Any, value))


class SessionUserAccountId(EventNoneSessionVariable[int]):
    @property
    def key(self) -> str:
        return 'account_id'


class SessionUserAccountPasswordHash(EventNoneSessionVariable[str]):
    @property
    def key(self) -> str:
        return 'account_password_hash'


@dataclass
class LastBoardUpdated:
    tournament_id: int = 0
    round: int = 0
    board_id: int = 0
    expiration: float = 0.0


class SessionLastResultUpdated(DataclassSessionVariable[LastBoardUpdated]):
    @property
    def key(self) -> str:
        return 'last_result_updated'


@dataclass
class LastPlayerUpdated:
    tournament_id: int = 0
    player_id: int = 0
    expiration: float = 0.0


class SessionLastIllegalMoveUpdated(DataclassSessionVariable[LastPlayerUpdated]):
    @property
    def key(self) -> str:
        return 'last_illegal_move_updated'


class SessionLastCheckInUpdated(DataclassSessionVariable[LastPlayerUpdated]):
    @property
    def key(self) -> str:
        return 'last_check_in_updated'


class SessionScreensShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'screens_show_details'


class SessionRotatorsShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'rotators_show_details'


class SessionMenusShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'menus_show_details'


class SessionAccountsShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'accounts_show_details'


class SessionPrizesShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'prizes_show_details'


class SessionTournamentsShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'tournaments_show_details'


class SessionEventsShowDetails(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'events_show_details'


class SessionAdminCollectionViewMode(SubKeySessionVariable[str | None]):
    """The preferred projection for each card-based admin collection."""

    @property
    def key(self) -> str:
        return 'admin_collection_view_modes'

    @property
    def default_value(self) -> str | None:
        return None


class SessionAdminCollectionShowDetails(SubKeySessionVariable[bool]):
    """Whether every item in an admin collection should expose its details."""

    @property
    def key(self) -> str:
        return 'admin_collection_show_details'

    @property
    def default_value(self) -> bool:
        return False


class SessionTeamsShowRoster(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'teams_show_roster'

    @property
    def default_value(self) -> bool:
        return True


class SessionTeamsShowLineup(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'teams_show_lineup'

    @property
    def default_value(self) -> bool:
        return True


class SessionTeamsSearch(EventNoneSessionVariable[str]):
    @property
    def key(self) -> str:
        return 'teams_search'


class SessionTimersAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'timers_add_other_active'


class SessionTournamentCriteriaAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'tournament_criteria_add_other_active'


class SessionTieBreakAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'tie_break_add_other_active'


class SessionTagsAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'tags_add_other_active'


class SessionChampionshipSourcesAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'championship_sources_add_other_active'


class SessionChampionshipCategoriesAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'championship_categories_add_other_active'


class SessionChampionshipCriteriaAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'championship_criteria_add_other_active'


class SessionPairingsShowWithoutResults(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'pairings_show_without_results'


class SessionPairingsPairAndPublish(EventSessionVariable[bool]):
    """Whether the Pair button of the pairings tab of an event publishes the
    round as soon as it is paired: it does by default, for the players to see
    the round on the screens as soon as it is paired."""

    @property
    def key(self) -> str:
        return 'pairings_pair_and_publish'

    @property
    def default_value(self) -> bool:
        return True


class SessionPairingsAllUnselectedTournaments(EventSessionVariable[list[int]]):
    """The tournaments left out the last time all the tournaments of an event
    were paired or published at once, left out again the next time."""

    @property
    def key(self) -> str:
        return 'pairings_all_unselected_tournaments'

    @property
    def default_value(self) -> list[int]:
        return []


class SessionPairingsBoardSort(SessionVariable[str]):
    """Board column ordering on the pairings tab when a tournament has fixed
    boards and is numbered compactly: ``'board'`` (by display number, default)
    or ``'natural'`` (pairing order)."""

    @property
    def key(self) -> str:
        return 'pairings_board_sort'

    @property
    def default_value(self) -> str:
        return 'board'


class SessionScreensTypeFilter(StrSessionVariable):
    """The id of the screen type the single screens are filtered on. Empty
    shows every type."""

    @property
    def key(self) -> str:
        return 'screens_type_filter'


class SessionEventsTags(SessionVariable[set[int]]):
    """The ids of the tags the event lists are filtered on. An empty set
    shows every event."""

    @property
    def key(self) -> str:
        return 'events_tags'

    @property
    def default_value(self) -> set[int]:
        return set()

    def get(self) -> set[int]:
        return set(super().get())

    def set(self, value: set[int]) -> None:
        self.request.session[self.key] = list(value)


class SessionLocale(SessionVariable[str]):
    @property
    def key(self) -> str:
        return 'locale'

    @property
    def default_value(self) -> str:
        return SharlyChessConfig().locale

    def get(self) -> str:
        locale = super().get()
        if locale not in locales:
            locale = DEFAULT_LOCALE
            self.set(locale)
        return locale


class SessionAdminTheme(SessionVariable[str]):
    """The theme of the administration chosen by a client connected over the
    network: `auto` (its system's appearance), `dark` or `light`."""

    THEMES = ('auto', 'dark', 'light')

    @property
    def key(self) -> str:
        return 'admin_theme'

    @property
    def default_value(self) -> str:
        return 'auto'

    def get(self) -> str:
        theme = super().get()
        return theme if theme in self.THEMES else self.default_value


class SessionPlayersSearch(EventNoneSessionVariable[str]):
    @property
    def key(self) -> str:
        return 'players_table_search'


class SessionPlayersHiddenColumns(EventNoneSessionVariable[list[str]]):
    @property
    def key(self) -> str:
        return 'players_hidden_columns'


class SessionPlayersDisabledColumns(EventSessionVariable[list[str]]):
    @property
    def key(self) -> str:
        return 'players_disabled_columns'

    @property
    def default_value(self) -> list[str]:
        return []


class SessionPlayersEmptyColumns(EventSessionVariable[list[str]]):
    @property
    def key(self) -> str:
        return 'players_empty_columns'

    @property
    def default_value(self) -> list[str]:
        return []


class SessionPlayersSort(EventSessionVariable[tuple[str, bool]]):
    @property
    def key(self) -> str:
        return 'players_sorting'

    @property
    def default_value(self) -> tuple[str, bool]:
        return '', True


class SessionPlayersFilters(EventSessionVariable[dict[str, list[str]]]):
    @property
    def key(self) -> str:
        return 'players_filters'

    @property
    def default_value(self) -> dict[str, list[str]]:
        return {}

    def set_column_filters(self, column_id: str, filter_keys: list[str]) -> None:
        filters = self.get()
        if not filter_keys:
            if column_id in filters:
                del filters[column_id]
        else:
            filters[column_id] = filter_keys
        self.set(filters)


class SessionPlayersEvent(NoneSessionVariable[str]):
    @property
    def key(self) -> str:
        return 'players_event'


class SessionPlayersSearchResultsId(NoneSessionVariable[int]):
    @property
    def key(self) -> str:
        return 'players_search_results_id'


class SessionPlayersActiveDataSource(SessionVariable[str]):
    @property
    def key(self) -> str:
        return 'players_active_data_source'

    @property
    def default_value(self) -> str:
        from data.input_output import DataSourceManager

        data_sources = DataSourceManager().active_objects()
        return data_sources[0].id if data_sources else ''


class SessionPlayersAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'players_add_other_active'


class SessionTeamsAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'teams_add_other_active'


class SessionPlayersImportUseDataSource(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'players_import_use_data_source'


class SessionPairingsUnlockedWarningLevel(SessionVariable[WarningLevel]):
    """The highest warning level already confirmed on the pairings page
    shown: actions up to it run without asking again."""

    @property
    def key(self) -> str:
        return 'pairings_unlocked_warning_level'

    @property
    def default_value(self) -> WarningLevel:
        return WarningLevel.NONE

    def get(self) -> WarningLevel:
        try:
            return WarningLevel(super().get())
        except ValueError:
            return self.default_value

    def set(self, level: WarningLevel) -> None:
        self.request.session[self.key] = int(level)


class SessionTieBreaksUnlocked(SessionVariable[list[str]]):
    """The tournaments whose fixed tie-breaks the user confirmed changing,
    until their tie-breaks modal is opened again."""

    @property
    def key(self) -> str:
        return 'tie_breaks_unlocked'

    @property
    def default_value(self) -> list[str]:
        return []

    @staticmethod
    def _tournament_key(tournament: Tournament) -> str:
        return f'{tournament.event.uniq_id}/{tournament.id}'

    def contains(self, tournament: Tournament) -> bool:
        return self._tournament_key(tournament) in self.get()

    def add(self, tournament: Tournament) -> None:
        if not self.contains(tournament):
            self.set([*self.get(), self._tournament_key(tournament)])

    def discard(self, tournament: Tournament) -> None:
        key = self._tournament_key(tournament)
        self.set([value for value in self.get() if value != key])


@dataclass
class PairingsPageIdentifier:
    event_uniq_id: str = ''
    tournament_id: int = 0
    round: int = 0


class SessionPairingsPageIdentifier(DataclassSessionVariable[PairingsPageIdentifier]):
    @property
    def key(self) -> str:
        return 'pairings_page_identifier'


class SessionPairingsSelectedTournament(EventNoneSessionVariable[int]):
    @property
    def key(self) -> str:
        return 'pairings_selected_tournament'


class SessionPairingsSelectedRound(TournamentSessionVariable[list[int] | None]):
    """The round of a tournament last shown on the pairings tab, with the
    round the tournament had reached then: the tab shows it again when coming
    back to the tournament, unless the tournament has moved on since."""

    def __init__(self, request: HTMXRequest, tournament: Tournament):
        super().__init__(request, tournament)
        self.tournament = tournament

    @property
    def key(self) -> str:
        return 'pairings_selected_round'

    @property
    def default_value(self) -> list[int] | None:
        return None

    def set_shown(self, round_: int) -> None:
        self.set([round_, self.tournament.current_round])

    def round_to_show(self) -> int | None:
        value = self.get()
        if not isinstance(value, list) or len(value) != 2:
            return None
        round_, current_round = value
        return round_ if current_round == self.tournament.current_round else None


class SessionSchedulePlayedGamesUnlocked(TournamentSessionVariable[bool]):
    """Whether the games already played can be changed in the round-robin
    schedule being edited, to set them as they were really played."""

    @property
    def key(self) -> str:
        return 'schedule_played_games_unlocked'

    @property
    def default_value(self) -> bool:
        return False


class SessionPrizeCategoriesAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'prize_categories_add_other_active'


class SessionPrizeCriteriaAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'prize_criteria_add_other_active'


class SessionPrizesAddOtherActive(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'prizes_add_other_active'


class SessionLastDisplayTab(EventNoneSessionVariable[str]):
    """The display tab last opened in an event, which the Display entry of
    the side menu goes back to."""

    @property
    def key(self) -> str:
        return 'last_display_tab'


class SessionPrintLastTournaments(EventSessionVariable[list[int]]):
    @property
    def key(self) -> str:
        return 'print_last_tournaments'

    @property
    def default_value(self) -> list[int]:
        return []


class SessionDistributeType(StrSessionVariable):
    @property
    def key(self) -> str:
        return 'distribute_type'

    @property
    def default_value(self) -> str:
        return 'rating'


class SessionDistributeUseBalanceGroups(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'distribute_use_balance_groups'


class SessionDistributeSplitClubs(BoolSessionVariable):
    @property
    def key(self) -> str:
        return 'distribute_split_clubs'


class SessionDistributeUnselectedTournaments(EventSessionVariable[list[int]]):
    @property
    def key(self) -> str:
        return 'distribute_unselected_tournaments'

    @property
    def default_value(self) -> list[int]:
        return []


class SessionDistributePlayerCountByTournamentId(EventSessionVariable[dict[str, str]]):
    @property
    def key(self) -> str:
        return 'distribute_player_count_by_tournament_id'

    @property
    def default_value(self) -> dict[str, str]:
        return {}


class SessionDistributeGroupsById(EventSessionVariable[dict[str, list[int]]]):
    @property
    def key(self) -> str:
        return 'distribute_groups_by_id'

    @property
    def default_value(self) -> dict[str, list[int]]:
        return {}
