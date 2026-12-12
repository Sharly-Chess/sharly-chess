"""The rankings of the championships as the screens show them.

A championship is read from all the events it is made of, which takes far too
long to be done each time a screen asks whether it changed. The rankings are
kept in memory and computed again once the file of the championship, or of one
of its events, changes.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from threading import RLock
from typing import Any

from common.i18n import get_locale
from common.logger import get_logger
from common.sharly_chess_config import SharlyChessConfig
from data.championship.championship import Championship
from data.championship.championship_loader import ChampionshipLoader
from data.championship.options import ChampionshipCompetitorType
from data.championship.standings import ranking_rows, rule_header
from database.sqlite.championship.championship_database import ChampionshipDatabase
from database.sqlite.championship.championship_store import StoredChampionship
from database.sqlite.event.event_database import EventDatabase

logger = get_logger()

FileStamp = tuple[int, int] | None
"""What tells two states of a file apart, ``None`` for a missing file."""


@dataclass(frozen=True)
class ChampionshipStandings:
    """One ranking of a championship: the general one, or that of a category."""

    is_team: bool
    rule_headers: list[dict[str, str]]
    rows: list[dict[str, Any]]


@dataclass
class _Entry:
    """What is kept in memory of one championship."""

    stored_championship: StoredChampionship | None = None
    championship_stamp: FileStamp = None
    event_stamps: dict[str, FileStamp] = field(default_factory=dict)
    changed_at: datetime = field(default_factory=datetime.now)
    championship: Championship | None = None
    standings: dict[tuple, ChampionshipStandings | None] = field(default_factory=dict)
    #: When to read the events again although their files did not change, one
    #: of them having been unreadable.
    retry_at: datetime | None = None


class ShownChampionship:
    """A championship as the screens show it: the results its tournaments have
    published, and nothing when the championship is not there."""

    RETRY_DELAY = timedelta(seconds=30)

    _entries: dict[str, _Entry] = {}  # noqa: RUF012
    _lock = RLock()

    def __init__(self, uniq_id: str):
        self.uniq_id: str = uniq_id

    @staticmethod
    def _stamp(uniq_id: str, database_path: Any) -> FileStamp:
        try:
            stat = database_path(uniq_id).stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    @classmethod
    def _event_stamp(cls, event_uniq_id: str) -> FileStamp:
        return cls._stamp(event_uniq_id, EventDatabase.event_database_path)

    def _read_stored_championship(self) -> StoredChampionship | None:
        try:
            database = ChampionshipDatabase(self.uniq_id)
            if not database.check_status():
                database.upgrade()
            with ChampionshipDatabase(self.uniq_id) as database:
                return database.load_stored_championship()
        except Exception as error:
            logger.warning('Could not read championship [%s]: %s', self.uniq_id, error)
            return None

    def _refresh(self) -> _Entry:
        """The entry of the championship, emptied when a file it was read from
        changed since. Called with the lock held."""
        stamp = self._stamp(
            self.uniq_id, ChampionshipDatabase.championship_database_path
        )
        entry = self._entries.get(self.uniq_id)
        if entry is not None and entry.championship_stamp == stamp:
            stored_championship = entry.stored_championship
        else:
            stored_championship = (
                self._read_stored_championship() if stamp is not None else None
            )
        event_stamps = (
            {
                stored_source.event_uniq_id: self._event_stamp(
                    stored_source.event_uniq_id
                )
                for stored_source in stored_championship.stored_sources
            }
            if stored_championship is not None
            else {}
        )
        if (
            entry is None
            or entry.championship_stamp != stamp
            or entry.event_stamps != event_stamps
            or (entry.retry_at is not None and entry.retry_at <= datetime.now())
        ):
            entry = _Entry(
                stored_championship=stored_championship,
                championship_stamp=stamp,
                event_stamps=event_stamps,
            )
            self._entries[self.uniq_id] = entry
        return entry

    @cached_property
    def stored_championship(self) -> StoredChampionship | None:
        with self._lock:
            return self._refresh().stored_championship

    @property
    def exists(self) -> bool:
        return self.stored_championship is not None

    @property
    def name(self) -> str:
        """The name of the championship, or its unique id when it is not there."""
        stored_championship = self.stored_championship
        return stored_championship.name if stored_championship else self.uniq_id

    @property
    def is_team(self) -> bool:
        stored_championship = self.stored_championship
        return (
            stored_championship is not None
            and stored_championship.competitor_type == ChampionshipCompetitorType.TEAM
        )

    @property
    def event_uniq_ids(self) -> set[str]:
        """The events the championship is made of."""
        stored_championship = self.stored_championship
        if stored_championship is None:
            return set()
        return {
            stored_source.event_uniq_id
            for stored_source in stored_championship.stored_sources
        }

    @property
    def category_names(self) -> dict[int, str]:
        """The names of the categories of the championship by id, in order."""
        stored_championship = self.stored_championship
        if stored_championship is None or self.is_team:
            return {}
        return {
            category.id: category.name
            for category in sorted(
                stored_championship.stored_championship_categories,
                key=lambda category: category.index,
            )
            if category.id is not None
        }

    @property
    def changed_at(self) -> datetime:
        """When the championship or one of its events was last seen changing."""
        with self._lock:
            return self._refresh().changed_at

    def standings(self, category_id: int | None = None) -> ChampionshipStandings | None:
        """The ranking of the category *category_id*, the general ranking when
        ``None``, or ``None`` when the championship or the category is not
        there."""
        name_formatter = SharlyChessConfig().name_formatter
        key = (
            category_id,
            get_locale(),
            name_formatter.id,
            name_formatter.capitalise_last_name,
        )
        with self._lock:
            entry = self._refresh()
            if key not in entry.standings:
                entry.standings[key] = self._compute(entry, category_id)
            return entry.standings[key]

    def _compute(
        self, entry: _Entry, category_id: int | None
    ) -> ChampionshipStandings | None:
        if entry.stored_championship is None:
            return None
        if entry.championship is None:
            entry.championship = Championship(
                entry.stored_championship, self.uniq_id, public_view=True
            )
            if any(
                source.event is None
                and entry.event_stamps.get(source.event_uniq_id) is not None
                for source in entry.championship.sources
            ):
                entry.retry_at = datetime.now() + self.RETRY_DELAY
        championship = entry.championship
        if category_id is None:
            ranking = championship.ranking
        else:
            category = next(
                (
                    category
                    for category in championship.categories
                    if category.id == category_id
                ),
                None,
            )
            if category is None:
                return None
            ranking = category.ranking
        return ChampionshipStandings(
            is_team=self.is_team,
            rule_headers=[rule_header(rule) for rule in championship.rules],
            rows=ranking_rows(championship, ranking),
        )

    def followed_by(self, event_uniq_id: str) -> None:
        """Have the screens of *event_uniq_id* told when the championship
        changes."""
        from web.channels import follow_championship

        follow_championship(event_uniq_id, self.uniq_id, self.event_uniq_ids)

    @classmethod
    def all_including(cls, event_uniq_id: str) -> list[ShownChampionship]:
        """The championships that count a tournament of *event_uniq_id*, by
        name."""
        return sorted(
            (
                championship
                for championship in map(cls, ChampionshipLoader.all_championship_ids())
                if event_uniq_id in championship.event_uniq_ids
            ),
            key=lambda championship: championship.name.casefold(),
        )
