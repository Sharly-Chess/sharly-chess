from collections import defaultdict
from contextvars import ContextVar, Token
from datetime import datetime
from collections.abc import Collection, Iterable, Iterator
from functools import cached_property
from logging import Logger
from pathlib import Path
import re
import sqlite3
from typing import Any, ClassVar, Self, TYPE_CHECKING, override, cast
from collections.abc import Sequence

from packaging.version import Version

from common import (
    DEVEL_ENV,
    EVENTS_DIR,
)
from common.exception import SharlyChessException
from common.logger import get_logger
from data.event_metadata import EventMetadata
from database.sqlite.event.event_store import (
    StoredDisplayController,
    StoredTournament,
    StoredEvent,
    StoredTimer,
    StoredTimerHour,
    StoredFamily,
    StoredRotator,
    StoredMenu,
    StoredMenuItem,
    StoredScreenSet,
    StoredScreen,
    StoredPrizeGroup,
    StoredProhibitedPairingGroup,
    StoredPlayerPeriod,
    StoredTournamentPeriod,
    StoredPrizeCategory,
    StoredPrizeCriterion,
    StoredPrize,
    StoredPlayer,
    StoredTournamentPlayer,
    StoredPairing,
    StoredBoard,
    StoredExtraGame,
    StoredAccount,
    StoredRotatingScreen,
    StoredPermission,
    StoredRole,
    StoredTieBreak,
    StoredTeam,
    StoredTeamBoard,
    StoredTeamGroup,
    StoredTeamPairingBlock,
    StoredTeamPointAdjustment,
    StoredJournalEntry,
    StoredPibe,
    StoredRatingCorrection,
    StoredPlayerPointAdjustment,
    StoredTeamRoundLineupEntry,
)
from database.sqlite.event import migrations
from database.sqlite.migration_database import MigrationDatabase
from plugins.manager import plugin_manager
from utils.enum import Extension, EventOrigin, EventType
from utils.file import file_in, rename_when_released

if TYPE_CHECKING:
    from data.loader import EventBackup
    from database.sqlite.migration import DatabaseMigrationManager

logger: Logger = get_logger()

_open_writers: ContextVar[tuple[EventDatabase, ...]] = ContextVar(
    'sharly_chess_open_event_writers', default=()
)


class EventDatabase(MigrationDatabase):
    """The SQLite database class for Sharly Chess events."""

    def __init__(
        self,
        uniq_id: str | None = None,
        write: bool = False,
        *,
        file_path: Path | None = None,
        check_dirty_tournaments: bool = True,
        enable_foreign_keys: bool = True,
        snapshot_on_commit: bool = True,
    ):
        """Initialize EventDatabase with either a unique ID or a file path."""
        if uniq_id is not None and file_path is not None:
            raise ValueError('Cannot specify both uniq_id and file_path')
        if uniq_id is None and file_path is None:
            raise ValueError('Must specify either uniq_id or file_path')
        self.check_dirty_tournaments = check_dirty_tournaments
        self.snapshot_on_commit = snapshot_on_commit

        if file_path is not None:
            # Initialize with file path
            self.uniq_id = file_path.stem
        else:
            # Traditional initialization with uniq_id
            assert uniq_id is not None
            self.uniq_id = uniq_id
            file_path = self.event_database_path(self.uniq_id)
        super().__init__(file_path, write, enable_foreign_keys=enable_foreign_keys)

    @override
    def __enter__(self) -> Self:
        from data.snapshot import is_restored_by_another_thread

        if self.write and is_restored_by_another_thread(self.uniq_id):
            # The file of the event is being replaced: a write would land in
            # the file on its way out and be lost silently.
            raise SharlyChessException(
                f'Event [{self.uniq_id}] is being restored and cannot be '
                f'modified right now.'
            )
        super().__enter__()
        self.screens_changed = False
        self.written: set[tuple[str, str | None]] = set()
        self._watching_changes = False
        self._watched_tables: set[str] = set()
        self.journal_written = False
        self._writer_token: Token[tuple[EventDatabase, ...]] | None = None
        if self.write and self.database is not None:
            self.database.set_authorizer(self._note_screens_change)
            self._writer_token = _open_writers.set((*_open_writers.get(), self))
            from data.journal import watches_writes

            # The migrations change the tables the watch is made of.
            self._watching_changes = (
                watches_writes() and self.snapshot_on_commit and self.is_event_file
            )
        return self

    @property
    def is_event_file(self) -> bool:
        """Whether this instance holds the file of the event itself, rather
        than a copy (the uploads and the exports work on one)."""
        return self.event_database_path(self.uniq_id).resolve() == self.file.resolve()

    _watching_changes = False

    #: The table a statement writes to directly.
    _WRITTEN_TABLE: ClassVar[re.Pattern[str]] = re.compile(
        r'^\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO'
        r'|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+[`"]?(\w+)',
        re.IGNORECASE,
    )
    _change_triggers: ClassVar[dict[tuple[str, str], list[str]]] = {}

    @override
    def execute(self, query: str, params: tuple | dict[str, Any] = ()) -> None:
        if self._watching_changes:
            self._watch_statement(query)
        super().execute(query, params)

    @override
    def executemany(
        self, query: str, params: Iterable[tuple | dict[str, Any]] = ()
    ) -> None:
        if self._watching_changes:
            self._watch_statement(query)
        super().executemany(query, params)

    def _watch_statement(self, query: str) -> None:
        """Notes, for the journal, what the write changes: a row inserted or
        deleted, a column given another value. Temporary triggers do it,
        added to a table the first time the connection writes to it and gone
        with the connection; a column written again with the value it had is
        no change. What follows from a write (a cascade, the triggers of the
        file) follows from what the write is journaled as."""
        from data.journal import UNJOURNALED_COLUMNS, UNJOURNALED_TABLES

        if (match := self._WRITTEN_TABLE.match(query)) is None:
            return
        table = match.group(1)
        if (
            table in self._watched_tables
            or table in UNJOURNALED_TABLES
            or table.startswith('sqlite_')
        ):
            return
        self._watched_tables.add(table)
        assert self.cursor is not None
        self.cursor.execute(
            "SELECT `sql` FROM `sqlite_master` WHERE `type` = 'table' AND `name` = ?",
            (table,),
        )
        if (row := self.cursor.fetchone()) is None:
            return
        key = (table, row[0] or '')
        if (statements := self._change_triggers.get(key)) is None:
            self.cursor.execute(f'PRAGMA main.table_info(`{table}`)')
            columns = [
                column[1]
                for column in self.cursor.fetchall()
                if (table, column[1]) not in UNJOURNALED_COLUMNS
            ]
            statements = [
                f'CREATE TEMP TRIGGER `journal_{event.lower()}_{table}` '
                f'AFTER {event} ON main.`{table}` BEGIN '
                f"INSERT INTO `journal_change` VALUES ('{table}', NULL); END"
                for event in ('INSERT', 'DELETE')
            ]
            if columns:
                statements.append(
                    f'CREATE TEMP TRIGGER `journal_update_{table}` '
                    f'AFTER UPDATE ON main.`{table}` BEGIN '
                    + ' '.join(
                        'INSERT INTO `journal_change` '
                        f"SELECT '{table}', '{column}' "
                        f'WHERE OLD.`{column}` IS NOT NEW.`{column}`;'
                        for column in columns
                    )
                    + ' END'
                )
            self._change_triggers[key] = statements
        if len(self._watched_tables) == 1:
            self.cursor.execute(
                'CREATE TEMP TABLE `journal_change` (`tbl` TEXT, `col` TEXT)'
            )
        for statement in statements:
            self.cursor.execute(statement)

    def _read_changes(self) -> None:
        if not self._watched_tables:
            return
        assert self.cursor is not None
        self.cursor.execute('SELECT DISTINCT `tbl`, `col` FROM temp.`journal_change`')
        self.written = set(self.cursor.fetchall())

    @classmethod
    def open_writer(cls, uniq_id: str) -> EventDatabase | None:
        """The write to the file of the event in progress in the current
        context, which what goes with it is written through: a second write
        would wait for the first one to end, which it never does."""
        for database in reversed(_open_writers.get()):
            if (
                database.uniq_id == uniq_id
                and database.database is not None
                and database.file.resolve()
                == cls.event_database_path(uniq_id).resolve()
            ):
                return database
        return None

    def _forget_writer(self) -> None:
        if self._writer_token is None:
            return
        try:
            _open_writers.reset(self._writer_token)
        except ValueError:
            _open_writers.set(
                tuple(
                    database for database in _open_writers.get() if database is not self
                )
            )
        self._writer_token = None

    # The writes that cannot change what a screen shows beyond the data of
    # the tournaments, either because the timestamps of the tournaments follow
    # them or because no screen shows what they write. Any other write may, and
    # the screens of the event are then drawn again: what is not listed here is
    # never missed, at worst drawn again for nothing.
    TABLES_FOLLOWED_BY_TOURNAMENTS: ClassVar[frozenset[str]] = frozenset(
        {'pairing', 'player', 'tournament_player', 'extra_game'}
    )
    TABLES_OFF_SCREENS: ClassVar[frozenset[str]] = frozenset(
        {'metadata', 'plugin_metadata', 'journal'}
    )
    UPDATED_COLUMNS_OFF_SCREENS: ClassVar[dict[str, frozenset[str]]] = {
        'tournament': frozenset(
            {'last_update', 'last_player_update', 'last_pairing_update', 'dirty'}
        ),
        'board': frozenset({'last_result_update'}),
        'team_board': frozenset({'last_result_update'}),
        'info': frozenset(
            {
                'plugin_data',
                'ratings_check_dismissed',
                'origin',
                'origin_date',
                'tag_ids',
            }
        ),
    }

    def _note_screens_change(
        self,
        action: int,
        table: str | None,
        column: str | None,
        database_name: str | None,
        _source: str | None,
    ) -> int:
        """Notes, as SQLite prepares each statement, whether it writes what
        the screens may show beyond the data of the tournaments."""
        if (
            self.screens_changed
            or database_name == 'temp'
            or (table is not None and table.startswith('sqlite_'))
            or table is None
            or action
            not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_UPDATE)
            or table in self.TABLES_FOLLOWED_BY_TOURNAMENTS
            or table in self.TABLES_OFF_SCREENS
            or (
                action == sqlite3.SQLITE_UPDATE
                and column in self.UPDATED_COLUMNS_OFF_SCREENS.get(table, ())
            )
        ):
            return sqlite3.SQLITE_OK
        self.screens_changed = True
        logger.debug(
            '%sThe screens may change: write to [%s%s]',
            self.log_prefix,
            table,
            f'.{column}' if column else '',
        )
        return sqlite3.SQLITE_OK

    @override
    def __exit__(self, exc_type: Any, exc_value: Any, tb: Any) -> None:
        dirty_tournaments: list[StoredTournament] = []
        stored_event: StoredEvent | None = None
        # The event is the one the snapshots follow only when this instance
        # holds the file of the event itself: the uploads and the exports work
        # on a copy in a temporary directory.
        is_event_file = self.is_event_file
        changed = (
            self.write
            and exc_type is None
            and self.database is not None
            # Read before the connection is closed below, and only counts the
            # changes of this connection: an event opened for writing and left
            # untouched is not worth a snapshot.
            and self.database.total_changes > 0
        )

        try:
            if (
                self.write
                and exc_type is None
                and self.check_dirty_tournaments
                # When auto-uploading to the FFE website, the database is copied to
                # tmpdir/event.sce. Not taking the database path into account will make the hook below
                # try to load the wrong event (which will error out or load an unrelated event).
                and is_event_file
            ):
                try:
                    self.execute('SELECT * FROM tournament WHERE dirty = 1;')
                    dirty_tournaments = [
                        self._row_to_stored_tournament(row) for row in self.fetchall()
                    ]
                    if dirty_tournaments:
                        self.execute('SELECT * FROM `info`')
                        stored_event = self._row_to_base_stored_event(
                            self.fetchone(), StoredEvent
                        )
                        self.execute('UPDATE tournament SET dirty = 0 WHERE dirty = 1;')
                except Exception as e:
                    # Log but don’t block cleanup
                    logger.exception(
                        'Error in EventDatabase.__exit__ pre-cleanup: %s',
                        e,
                    )
            if exc_type is None:
                self._read_changes()
        finally:
            self._forget_writer()
            # Always release DB
            super().__exit__(exc_type, exc_value, tb)

        # We need to call the hook on all dirty tournaments after committing the changes above
        for stored_tournament in dirty_tournaments:
            plugin_manager.hook.on_tournament_data_updated(
                stored_event=stored_event,
                stored_tournament=stored_tournament,
            )

        if changed and is_event_file:
            from web.channels import notify_changes

            notify_changes(
                self.uniq_id,
                (
                    stored_tournament.id
                    for stored_tournament in dirty_tournaments
                    if stored_tournament.id is not None
                ),
                self.screens_changed,
            )

        if changed and is_event_file:
            from data.journal import note_writes

            note_writes(self.uniq_id, self.written)

        if changed and is_event_file and self.journal_written:
            from web.channels import notify_journal_changed

            notify_journal_changed(self.uniq_id)

        if changed and is_event_file and self.snapshot_on_commit:
            from data.snapshot_worker import SnapshotScheduler

            SnapshotScheduler.notify_changed(self.uniq_id)

    @cached_property
    def migration_managers(self) -> list[DatabaseMigrationManager]:
        from database.sqlite.migration import DatabaseMigrationManager

        return cast(
            list[DatabaseMigrationManager],
            [
                DatabaseMigrationManager(self, migrations),
                *plugin_manager.hook.get_event_migration_manager(event_database=self),
            ],
        )

    @property
    def migration_by_legacy_version(self) -> dict[Version, str]:
        return {
            Version('2.4.0'): 'm001_create_database',
            Version('2.4.2'): 'm002_alter_screens',
            Version('2.4.4'): 'm003_add_input_exit_buttons',
            Version('2.4.5'): 'm004_drop_rotator_show_menu',
            Version('2.4.8'): 'm005_add_hide_background_image',
            Version('2.4.12'): 'm006_add_rules',
            Version('2.4.13'): 'm007_add_last_ffe_rules_upload',
            Version('2.4.16'): 'm008_add_messages',
            Version('2.4.20'): 'm009_add_tournament_check_in_open',
            Version('2.4.21'): 'm010_refactor_chessevent',
            Version('2.4.22'): 'm011_add_tournament_byes',
            Version('2.4.23'): 'm012_add_tournament_tie_breaks',
            Version('2.4.24'): 'm013_replace_tournament_paired_bye_points',
            Version('2.4.25'): 'm014_mark_plugin_columns_as_deprecated',
            Version('2.4.26'): 'm015_add_screen_ranking',
            Version('2.4.27'): 'm016_add_family_ranking',
        }

    @property
    def migration_instance_kwargs(self) -> dict[str, Any]:
        return {
            'file_path': self.file,
            'check_dirty_tournaments': False,
            # A migration commits at every step, and the snapshot worth keeping
            # is the one taken of the event before the upgrade started.
            'snapshot_on_commit': False,
        }

    @property
    def log_prefix(self) -> str:
        return f'Database [{self.uniq_id}] - '

    @override
    def upgrade(self) -> None:
        from common.sharly_chess_config import SharlyChessConfig
        from data.snapshot import SnapshotException, SnapshotReason
        from data.snapshot_worker import SnapshotScheduler, suppress_snapshots

        if DEVEL_ENV:
            with self.get_migration_instance() as database:
                if database.is_metadata_table_installed():
                    database.create_backup()
        is_event_file = (
            self.event_database_path(self.uniq_id).resolve() == self.file.resolve()
        )
        if is_event_file and SharlyChessConfig().snapshot_enabled:
            try:
                SnapshotScheduler.snapshot_now(
                    self.uniq_id, SnapshotReason.BEFORE_UPGRADE
                )
            except SnapshotException as e:
                # An event that cannot be snapshotted is still an event to
                # upgrade, and the upgrade is what the user is waiting for.
                logger.warning(
                    '%sNo snapshot taken before the upgrade: %s', self.log_prefix, e
                )
        from data.journal import not_journaled

        with suppress_snapshots(self.uniq_id), not_journaled('the file upgraded'):
            super().upgrade()

    @staticmethod
    def event_database_path(uniq_id: str) -> Path:
        return file_in(EVENTS_DIR, uniq_id, Extension.EVENT_DB)

    def delete(self) -> Path:
        """Soft-deletes the event database file by archiving it."""
        from data.loader import ArchiveLoader, EventLoader
        from data.snapshot import archive_snapshots

        index = 0
        arch_file = ArchiveLoader.get_archive_path(self.uniq_id)
        while arch_file.exists():
            index += 1
            arch_file = ArchiveLoader.get_archive_path(f'{self.uniq_id}#{index}')
        arch_file.parent.mkdir(parents=True, exist_ok=True)
        rename_when_released(self.file, arch_file)
        arch_file.touch()
        logger.info('Database has been archived (%s).', arch_file)
        archive_snapshots(self.uniq_id, arch_file.stem)
        EventLoader.unload_event(self.uniq_id)
        return arch_file

    def rename(self, new_uniq_id: str) -> None:
        """Changes the event file database to the one associated to the
        provided `new_uniq_id`."""

        from data.loader import EventLoader
        from data.snapshot import rename_snapshots

        rename_when_released(self.file, EventDatabase(new_uniq_id).file)
        rename_snapshots(self.uniq_id, new_uniq_id)
        EventLoader.unload_event(self.uniq_id)

    def clone(self, new_uniq_id: str) -> None:
        """Create a copy of the event database file corresponding to an event
        with name `new_uniq_id`."""

        self.copy_to(EventDatabase(new_uniq_id).file)

    def create_backup(self) -> EventBackup:
        """Creates a backup of the event database.
        If a backup already exists for the same version, overwrite it."""
        from data.loader import EventBackup

        backup = EventBackup(self.uniq_id, self.get_version())
        backup.file.parent.mkdir(parents=True, exist_ok=True)
        self.copy_to(backup.file)
        return backup

    # ---------------------------------------------------------------------------------
    # Utils
    # ---------------------------------------------------------------------------------

    @classmethod
    def dump_to_json_database_timer_colors(cls, colors: Any) -> str | None:
        """Serializes the timer colors into JSON.
        By default, returns a serialization of {i: None} (i in (1, 2, 3))."""
        return cls.dump_to_json_database_field(colors, dict.fromkeys(range(1, 4)))

    @classmethod
    def dump_to_json_database_timer_delays(cls, delays: Any) -> str | None:
        """Serializes the timer delays into JSON.
        By default, returns a serialization of {i: None} (i in (1, 2, 3))."""
        return cls.dump_to_json_database_field(delays, dict.fromkeys(range(1, 4)))

    # ---------------------------------------------------------------------------------
    # Plugin metadata
    # ---------------------------------------------------------------------------------

    def create_plugin_metadata_table(self) -> None:
        self.execute(
            'CREATE TABLE IF NOT EXISTS `plugin_metadata` ('
            '   `name` TEXT NOT NULL,'
            '   `version` TEXT NOT NULL,'
            "   `migration` TEXT NOT NULL DEFAULT 'm000_no_migration',"
            '    PRIMARY KEY(`name`)'
            ')'
        )

    def is_plugin_in_metadata_table(self, plugin_id: str) -> bool:
        self.execute('SELECT 1 FROM `plugin_metadata` WHERE `name` = ?', (plugin_id,))
        return '1' in self.fetchone()

    def insert_plugin_metadata(self, plugin_id: str, version: Version) -> None:
        self.execute(
            'INSERT INTO `plugin_metadata` (`name`, `version`) VALUES (?, ?)',
            (plugin_id, str(version)),
        )

    def get_plugin_migration(self, plugin_id: str) -> str:
        self.execute(
            'SELECT `migration` FROM `plugin_metadata` WHERE `name` = ?', (plugin_id,)
        )
        return cast(str, self.fetchone()['migration'])

    def set_plugin_migration(self, plugin_id: str, migration: str) -> None:
        self.execute(
            'UPDATE `plugin_metadata` SET `migration` = ? WHERE `name` = ?',
            (migration, plugin_id),
        )

    def get_plugin_version(self, plugin_id: str) -> Version:
        self.execute(
            'SELECT `version` FROM `plugin_metadata` WHERE `name` = ?', (plugin_id,)
        )
        return Version(self.fetchone()['version'])

    def set_plugin_version(self, plugin_id: str, version: Version) -> None:
        self.execute(
            'UPDATE `plugin_metadata` SET `version` = ? WHERE `name` = ?',
            (str(version), plugin_id),
        )

    # ---------------------------------------------------------------------------------
    # StoredEvent
    # ---------------------------------------------------------------------------------

    def _row_to_base_stored_event[T: StoredEvent | EventMetadata](
        self, row: dict[str, Any], stored_event_type: type[T]
    ) -> T:
        """Convert a row to a StoredEvent record."""
        return stored_event_type(
            uniq_id=self.uniq_id,
            name=row['name'],
            federation=row.get('federation', ''),
            rating_preference=row.get('rating_preference'),
            unrated_rating=row.get('unrated_rating'),
            public=self.load_bool_from_database_field(row['public']),
            location=row['location'],
            background_color=row['background_color'],
            timer_colors=self.set_dict_int_keys(
                self.load_json_from_database_field(row['timer_colors'], {})
            ),
            timer_delays=self.set_dict_int_keys(
                self.load_json_from_database_field(row['timer_delays'], {})
            ),
            message_text=row['message_text'],
            message_color=row['message_color'],
            message_background_color=row['message_background_color'],
            prize_currency=row['prize_currency'],
            age_categories=self.load_json_from_database_field(row['age_categories']),
            age_category_base_date=self.load_optional_date_from_database_field(
                row['age_category_base_date']
            ),
            age_category_change_month=row['age_category_change_month'],
            organiser_name=row['organiser_name'],
            organiser_home_page=row['organiser_home_page'],
            organiser_email=row['organiser_email'],
            organiser_director=row['organiser_director'],
            allow_multi_tournament_players=self.load_bool_from_database_field(
                row['allow_multi_tournament_players']
            ),
            event_type=EventType(row['event_type']),
            check_ratings=self.load_bool_from_database_field(
                row.get('check_ratings', 1)
            ),
            screens_fake_data=self.load_bool_from_database_field(
                row.get('screens_fake_data', 0)
            ),
            ratings_check_dismissed=self.load_json_from_database_field(
                row.get('ratings_check_dismissed') or None, {}
            ),
            origin=EventOrigin(row['origin']) if row['origin'] else None,
            origin_date=self.load_optional_timestamp_from_database_field(
                row['origin_date']
            ),
            tag_ids=self.load_json_from_database_field(row['tag_ids'], []),
            plugin_data=self.load_json_from_database_field(row['plugin_data'], {}),
            enabled_plugins=self.load_json_from_database_field(
                row['enabled_plugins'], []
            ),
        )

    def load_stored_event(self) -> StoredEvent:
        self.execute('SELECT * FROM `info`')
        stored_event: StoredEvent = self._row_to_base_stored_event(
            self.fetchone(), StoredEvent
        )
        stored_event.stored_players = self.load_stored_players()
        stored_event.stored_tournaments = self.load_stored_tournaments()
        stored_event.stored_teams = self.load_stored_teams()
        stored_event.stored_team_groups = self.load_stored_team_groups()
        stored_event.stored_timers = list(self.load_stored_timers())
        stored_event.stored_families = list(self.load_stored_families())
        stored_event.stored_screens = list(self.load_stored_screens())
        stored_event.stored_rotators = self.load_stored_rotators()
        stored_event.stored_menus = self.load_stored_menus()
        stored_event.stored_display_controllers = list(
            self.load_stored_display_controllers()
        )
        stored_event.stored_accounts = self.load_stored_accounts()
        return stored_event

    def load_stored_event_metadata(self) -> EventMetadata:
        self.execute('SELECT * FROM `info`')
        metadata: EventMetadata = self._row_to_base_stored_event(
            self.fetchone(), EventMetadata
        )
        metadata.tournament_count = self._get_table_count('tournament')
        if metadata.tournament_count:
            self.execute(
                'SELECT MIN(start_date) AS start_date, '
                'MAX(stop_date) AS stop_date FROM `tournament`'
            )
            row = self.fetchone()
            metadata.start_date = self.load_date_from_database_field(row['start_date'])
            metadata.stop_date = self.load_date_from_database_field(row['stop_date'])
        metadata.player_count = self._get_table_count('player')
        metadata.team_count = self._get_table_count('team')
        metadata.timer_count = self._get_table_count('timer')
        metadata.screen_count = self._get_table_count('screen')
        metadata.family_count = self._get_table_count('family')
        metadata.rotator_count = self._get_table_count('rotator')
        return metadata

    def set_screens_fake_data(self, screens_fake_data: bool) -> None:
        self.execute(
            'UPDATE `info` SET `screens_fake_data` = ?',
            (int(screens_fake_data),),
        )

    def set_ratings_check_dismissed(self, list_versions: dict[str, float]) -> None:
        self.execute(
            'UPDATE `info` SET `ratings_check_dismissed` = ?',
            (self.dump_to_json_database_field(list_versions),),
        )

    def update_stored_event(
        self,
        stored_event: StoredEvent,
    ) -> None:
        """Updates the event database with the information in the provided `stored_event`."""
        fields = self._get_fields_dict(
            stored_event,
            [
                'name',
                'public',
                'federation',
                'location',
                'rating_preference',
                'unrated_rating',
                'background_color',
                'message_text',
                'message_color',
                'message_background_color',
                'prize_currency',
                'age_category_change_month',
                'organiser_name',
                'organiser_home_page',
                'organiser_email',
                'organiser_director',
                'allow_multi_tournament_players',
                'check_ratings',
            ],
        ) | {
            'event_type': stored_event.event_type.value,
            'origin': stored_event.origin.value if stored_event.origin else None,
            'origin_date': (
                self.dump_datetime_to_database_field(stored_event.origin_date)
                if stored_event.origin_date
                else None
            ),
            'age_category_base_date': self.dump_date_to_database_field(
                stored_event.age_category_base_date
            ),
            'age_categories': self.dump_to_json_database_field(
                stored_event.age_categories
            ),
            'timer_colors': self.dump_to_json_database_timer_colors(
                stored_event.timer_colors
            ),
            'timer_delays': self.dump_to_json_database_timer_delays(
                stored_event.timer_delays
            ),
            'plugin_data': self.dump_to_json_database_field(
                stored_event.plugin_data, {}
            ),
            'enabled_plugins': self.dump_to_json_database_field(
                stored_event.enabled_plugins, []
            ),
            'tag_ids': self.dump_to_json_database_field(stored_event.tag_ids, []),
        }

        field_sets = (f'`{f}` = ?' for f in fields)
        self.execute(
            f'UPDATE `info` SET {", ".join(field_sets)}', tuple(fields.values())
        )

    def set_origin(self, origin: EventOrigin) -> None:
        """Records where the event came from, and when.

        Written when it happens rather than worked out later: an event holds
        the origin of whatever it was made from — the event it is a copy of,
        the one that was exported — until it is told its own.
        """
        self.execute(
            'UPDATE `info` SET `origin` = ?, `origin_date` = ?',
            (origin.value, self.dump_datetime_to_database_field(datetime.now())),
        )

    def delete_all_tags(self) -> None:
        """Drops the tags of the event. Tag ids only mean something within
        the installation that defined them, so they are stripped whenever
        the event database leaves it (export) or enters it (import)."""
        self.execute("UPDATE `info` SET `tag_ids` = '[]'")

    # ---------------------------------------------------------------------------------
    # StoredTimerHour
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_timer_hour(cls, row: dict[str, Any]) -> StoredTimerHour:
        return StoredTimerHour(
            id=row['id'],
            timer_id=row['timer_id'],
            triggered_at=cls.load_datetime_from_database_field(row['triggered_at']),
            round=row['round'],
            label=row['label'],
            text_before=row['text_before'],
            text_after=row['text_after'],
        )

    def get_stored_timer_hour(self, timer_hour_id: int) -> StoredTimerHour | None:
        self.execute(
            'SELECT * FROM `timer_hour` WHERE `id` = ?',
            (timer_hour_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_timer_hour(row)
        return None

    def load_stored_timer_hours(self, timer_id: int) -> Iterator[StoredTimerHour]:
        self.execute(
            'SELECT * FROM `timer_hour` WHERE `timer_id` = ? ORDER BY `triggered_at`',
            (timer_id,),
        )
        yield from map(self._row_to_stored_timer_hour, self.fetchall())

    def _get_stored_timer_hour_fields(
        self, stored_timer_hour: StoredTimerHour
    ) -> dict[str, Any]:
        return self._get_fields_dict(
            stored_timer_hour,
            [
                'timer_id',
                'round',
                'label',
                'triggered_at',
                'text_before',
                'text_after',
            ],
        ) | {
            'triggered_at': self.dump_datetime_to_database_field(
                stored_timer_hour.triggered_at
            ),
        }

    def update_stored_timer_hour(self, stored_timer_hour: StoredTimerHour) -> None:
        fields = self._get_stored_timer_hour_fields(stored_timer_hour)
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_timer_hour.id is not None
        self.execute(
            f'UPDATE `timer_hour` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_timer_hour.id),
        )

    def add_stored_timer_hour(self, stored_timer_hour: StoredTimerHour) -> int:
        fields = self._get_stored_timer_hour_fields(stored_timer_hour)
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `timer_hour`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        id_ = self._last_inserted_id()
        if id_ is None:
            raise RuntimeError('Timer hour insertion failed')
        return id_

    def delete_stored_timer_hour(self, timer_hour_id: int) -> None:
        self.execute('DELETE FROM `timer_hour` WHERE `id` = ?', (timer_hour_id,))

    # ---------------------------------------------------------------------------------
    # StoredTimer
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_timer(cls, row: dict[str, Any]) -> StoredTimer:
        return StoredTimer(
            id=row['id'],
            name=row['name'],
            colors=cls.set_dict_int_keys(
                cls.load_json_from_database_field(row['colors'])
            ),
            delays=cls.set_dict_int_keys(
                cls.load_json_from_database_field(row['delays'])
            ),
        )

    def get_stored_timer(self, timer_id: int) -> StoredTimer:
        self.execute(
            'SELECT * FROM `timer` WHERE `id` = ?',
            (timer_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_timer(row)
        raise RuntimeError('Unable to fetch timer to load')

    def get_stored_timer_ids(self) -> Iterator[int]:
        self.execute('SELECT `id` FROM `timer` ORDER BY `name`')
        for row in self.fetchall():
            yield row['id']

    def load_stored_timers(self) -> Iterator[StoredTimer]:
        for stored_timer_id in self.get_stored_timer_ids():
            stored_timer: StoredTimer = self.get_stored_timer(stored_timer_id)
            assert stored_timer.id is not None
            stored_timer.stored_timer_hours = list(
                self.load_stored_timer_hours(stored_timer.id)
            )
            yield stored_timer

    def add_stored_timer(self, stored_timer: StoredTimer) -> int:
        fields = {
            'name': stored_timer.name,
            'colors': self.dump_to_json_database_timer_colors(stored_timer.colors),
            'delays': self.dump_to_json_database_timer_delays(stored_timer.delays),
        }
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `timer`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        timer_id = self._last_inserted_id()
        if timer_id is None:
            raise RuntimeError('Timer insertion failed')
        return timer_id

    def update_stored_timer(self, stored_timer: StoredTimer) -> None:
        fields = {
            'name': stored_timer.name,
            'colors': self.dump_to_json_database_timer_colors(stored_timer.colors),
            'delays': self.dump_to_json_database_timer_delays(stored_timer.delays),
        }
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_timer.id is not None
        self.execute(
            f'UPDATE `timer` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_timer.id),
        )

    def delete_stored_timer(self, timer_id: int) -> None:
        self.execute('DELETE FROM `timer` WHERE id = ?;', (timer_id,))

    # ---------------------------------------------------------------------------------
    # StoredTournament
    # ---------------------------------------------------------------------------------

    @classmethod
    def _load_round_datetimes_from_database_field(
        cls, value: str | None
    ) -> dict[int, datetime | None]:
        """Load round_datetimes from a JSON database field."""
        raw: dict[str, str | None] = cls.load_json_from_database_field(value, {})
        result: dict[int, datetime | None] = {}
        for k, v in raw.items():
            result[int(k)] = datetime.fromisoformat(v) if v else None
        return result

    @classmethod
    def _dump_round_datetimes_to_database_field(
        cls, round_datetimes: dict[int, datetime | None]
    ) -> str | None:
        """Serialize round_datetimes to a JSON string for storage."""
        if not round_datetimes:
            return None
        raw: dict[str, str | None] = {
            str(k): v.isoformat() if v is not None else None
            for k, v in round_datetimes.items()
        }
        return cls.dump_to_json_database_field(raw)

    @classmethod
    def _row_to_stored_tournament(cls, row: dict[str, Any]) -> StoredTournament:
        return StoredTournament(
            id=row['id'],
            name=row['name'],
            index=row['index'],
            time_control_trf25=row['time_control_trf25'],
            record_illegal_moves=row['record_illegal_moves'],
            first_board_number=row['first_board_number'],
            paired_bye_result=row['paired_bye_result'],
            max_byes=row['max_byes'],
            last_rounds_no_byes=row['last_rounds_no_byes'],
            pairing=row['pairing'],
            pairing_settings=cls.load_json_from_database_field(
                row['pairing_settings'], {}
            ),
            published_round=row['published_round'] or 0,
            check_in_open=cls.load_bool_from_database_field(row['check_in_open']),
            rounds=row['rounds'],
            cadence=row['cadence'],
            last_update=cls.load_datetime_from_database_field(row['last_update']),
            last_player_update=cls.load_optional_timestamp_from_database_field(
                row['last_player_update']
            ),
            last_pairing_update=cls.load_optional_timestamp_from_database_field(
                row['last_pairing_update']
            ),
            start_date=cls.load_date_from_database_field(row['start_date']),
            stop_date=cls.load_date_from_database_field(row['stop_date']),
            location=row['location'],
            rating_preference=row['rating_preference'],
            rating_sequence=cls.load_json_from_database_field(
                row['rating_sequence'] or None, []
            ),
            unrated_rating=row['unrated_rating'],
            game_points=cls._load_int_keyed_float_dict_from_db(row['game_points']),
            plugin_data=cls.load_json_from_database_field(row['plugin_data'], {}),
            round_datetimes=cls._load_round_datetimes_from_database_field(
                row['round_datetimes']
            ),
            criteria=cls.load_json_from_database_field(row['criteria'], {}),
            team_player_count=row['team_player_count'],
            roster_max_size=row['roster_max_size'],
            match_points=cls._load_int_keyed_float_dict_from_db(row['match_points']),
            color_pattern=row['color_pattern'],
            primary_score=row['primary_score'],
            secondary_score_for_colours=cls.load_bool_from_database_field(
                row['secondary_score_for_colours']
            ),
            team_colour_type=row['team_colour_type'],
            enforce_roster_order=cls.load_bool_from_database_field(
                row['enforce_roster_order']
            ),
            team_sort_mode=row['team_sort_mode'],
            rule_set=row['rule_set'],
            rule_set_config=cls.load_json_from_database_field(
                row['rule_set_config'], {}
            ),
            prohibited_pairing_dimension=row['prohibited_pairing_dimension'],
            prohibited_pairing_dimension_constraint=row[
                'prohibited_pairing_dimension_constraint'
            ],
            round_robin_participation_rule=cls.load_bool_from_database_field(
                row['round_robin_participation_rule']
            ),
            starting_rank_tie_order=row['starting_rank_tie_order'],
            starting_rank_lot_seed=row['starting_rank_lot_seed'],
            fide_mode=cls.load_bool_from_database_field(row['fide_mode']),
            fide_mode_exit_round=row['fide_mode_exit_round'],
            manual_pairing_round=row['manual_pairing_round'],
            manual_pairing_boards=cls.load_json_from_database_field(
                row['manual_pairing_boards'], []
            ),
            multi_period=cls.load_bool_from_database_field(row['multi_period']),
            tie_break_rating=row['tie_break_rating'],
            round_robin_schedule=cls.load_json_from_database_field(
                row['round_robin_schedule']
            ),
            round_robin_schedule_draft=cls.load_json_from_database_field(
                row['round_robin_schedule_draft']
            ),
        )

    @staticmethod
    def _load_int_keyed_float_dict_from_db(
        value: str | None,
    ) -> dict[int, float] | None:
        if value is None:
            return None
        raw = EventDatabase.load_json_from_database_field(value)
        if raw is None:
            return None
        return {int(k): float(v) for k, v in raw.items()}

    def get_stored_tournament(self, tournament_id: int) -> StoredTournament | None:
        self.execute(
            'SELECT * FROM `tournament` WHERE `id` = ?',
            (tournament_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_tournament(row)
        return None

    def load_stored_tournaments(self) -> list[StoredTournament]:
        self.execute('SELECT * FROM `tournament` ORDER BY `name`')
        stored_tournaments: list[StoredTournament] = []
        for row in self.fetchall():
            stored_tournament = self._row_to_stored_tournament(row)
            id_ = stored_tournament.id
            assert id_ is not None
            stored_tournament.stored_tie_breaks = (
                self.load_tournament_stored_tie_breaks(id_)
            )
            stored_tournament.stored_prize_groups = (
                self.load_tournament_stored_prize_groups(id_)
            )
            stored_tournament.stored_tournament_players = (
                self.load_stored_tournament_players(id_)
            )
            stored_tournament.stored_boards_by_round = (
                self.load_tournament_stored_boards_by_round(id_)
            )
            stored_tournament.stored_team_boards_by_round = (
                self.load_tournament_stored_team_boards_by_round(id_)
            )
            stored_tournament.stored_team_pairing_blocks = (
                self.load_tournament_stored_team_pairing_blocks(id_)
            )
            stored_tournament.stored_team_point_adjustments = (
                self.load_tournament_stored_team_point_adjustments(id_)
            )
            stored_tournament.stored_player_point_adjustments = (
                self.load_tournament_stored_player_point_adjustments(id_)
            )
            stored_tournament.stored_extra_games = (
                self.load_tournament_stored_extra_games(id_)
            )
            stored_tournament.stored_prohibited_pairing_groups = (
                self.load_tournament_stored_prohibited_pairing_groups(id_)
            )
            stored_tournament.stored_pibes = self.load_tournament_stored_pibes(id_)
            stored_tournament.stored_rating_corrections = (
                self.load_tournament_stored_rating_corrections(id_)
            )
            stored_tournament.stored_tournament_periods = (
                self.load_tournament_stored_periods(id_)
            )
            stored_tournaments.append(stored_tournament)
        return stored_tournaments

    @classmethod
    def _get_tournament_fields_dict(
        cls, stored_tournament: StoredTournament
    ) -> dict[str, Any]:
        return cls._get_fields_dict(
            stored_tournament,
            [
                'name',
                'index',
                'time_control_trf25',
                'record_illegal_moves',
                'first_board_number',
                'paired_bye_result',
                'max_byes',
                'rounds',
                'cadence',
                'pairing',
                'location',
                'rating_preference',
                'unrated_rating',
                'last_rounds_no_byes',
                'team_player_count',
                'roster_max_size',
                'color_pattern',
                'primary_score',
                'secondary_score_for_colours',
                'team_colour_type',
                'enforce_roster_order',
                'team_sort_mode',
                'rule_set',
                'prohibited_pairing_dimension',
                'prohibited_pairing_dimension_constraint',
                'round_robin_participation_rule',
                'starting_rank_tie_order',
                'starting_rank_lot_seed',
                'fide_mode',
                'fide_mode_exit_round',
                'multi_period',
                'tie_break_rating',
            ],
        ) | {
            'start_date': cls.dump_date_to_database_field(stored_tournament.start_date),
            'stop_date': cls.dump_date_to_database_field(stored_tournament.stop_date),
            'last_update': cls.now_as_database_timestamp(),
            'plugin_data': cls.dump_to_json_database_field(
                stored_tournament.plugin_data, {}
            ),
            'round_datetimes': cls._dump_round_datetimes_to_database_field(
                stored_tournament.round_datetimes
            ),
            'criteria': cls.dump_to_json_database_field(stored_tournament.criteria),
            'rating_sequence': cls.dump_to_json_database_field(
                stored_tournament.rating_sequence or None
            )
            or '',
            'rule_set_config': cls.dump_to_json_database_field(
                stored_tournament.rule_set_config, {}
            ),
            'game_points': cls.dump_to_json_database_field(
                stored_tournament.game_points
            ),
            'match_points': cls.dump_to_json_database_field(
                stored_tournament.match_points
            ),
            'round_robin_schedule': cls.dump_to_json_database_field(
                stored_tournament.round_robin_schedule
            ),
        }

    def add_stored_tournament(self, stored_tournament: StoredTournament) -> int:
        fields = self._get_tournament_fields_dict(stored_tournament)
        fields |= {'check_in_open': True}
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `tournament`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        tournament_id: int | None = self._last_inserted_id()
        if tournament_id is None:
            raise RuntimeError('Tournament insertion failed')
        self.seed_default_tie_breaks(tournament_id, stored_tournament.pairing)
        self.set_tournament_periods(
            tournament_id,
            [
                stored_period.first_round
                for stored_period in stored_tournament.stored_tournament_periods
            ],
        )
        return tournament_id

    @staticmethod
    def _pairing_eliminates_participants(pairing: str | None) -> bool:
        """Whether a stored pairing variation id names a knock-out (every
        variant: single/double elimination, one- or two-game matches)."""
        from data.pairings.knockout import (
            KnockoutPairingSystem,
            TeamKnockoutPairingSystem,
        )

        return (pairing or '').startswith(
            (
                KnockoutPairingSystem.static_id() + '_',
                TeamKnockoutPairingSystem.static_id() + '_',
            )
        )

    def seed_default_tie_breaks(self, tournament_id: int, pairing: str | None) -> None:
        """Give a tournament the tie-break list its pairing system starts
        from."""
        from data.tie_breaks.tie_breaks import ManualTieBreak, PointsTieBreak

        if self._pairing_eliminates_participants(pairing):
            # A knock-out configures advancement tie-breaks, and its standings
            # are fixed to the round reached — so no Points criterion. A level
            # match nothing computed separates is settled by a play-off, so
            # seed the manual marker: the pairing tab can then designate a
            # winner.
            manual = ManualTieBreak().to_stored_value()
            manual.tournament_id = tournament_id
            manual.index = 0
            self.add_stored_tie_break(manual)
        else:
            self.add_stored_tie_break(
                StoredTieBreak(
                    id=None,
                    tournament_id=tournament_id,
                    type=PointsTieBreak.static_id(),
                    options={},
                    index=0,
                )
            )

    def reseed_tie_breaks_on_pairing_change(
        self, tournament_id: int, previous_pairing: str | None, pairing: str | None
    ) -> None:
        """Start the tie-break list over when a tournament moves between a
        knock-out and a scored system. The two lists mean different things — a
        knock-out stores the advancement criteria, everything else the standings
        criteria — so carrying one over leaves the other empty: a Swiss with no
        Points criterion ranks everybody first, a knock-out with no Manual
        marker cannot settle a level match."""
        if self._pairing_eliminates_participants(
            previous_pairing
        ) == self._pairing_eliminates_participants(pairing):
            return
        self.delete_all_tournament_stored_tie_breaks(tournament_id)
        self.seed_default_tie_breaks(tournament_id, pairing)

    def update_stored_tournament(self, stored_tournament: StoredTournament) -> None:
        fields = self._get_tournament_fields_dict(stored_tournament)
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_tournament.id is not None
        self.execute(
            f'UPDATE `tournament` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_tournament.id),
        )

    def _delete_exclusive_players(self, tournament_id: int) -> None:
        """Delete the players a tournament holds that no other tournament
        holds too. Players belong to the event, so one entered in several
        tournaments has to survive losing this one.

        A player is held either by a `tournament_player` row or by
        belonging to one of the tournament's teams. Team tournaments
        store no `tournament_player` rows at all — the loader synthesises
        them from team membership — so for a team roster only the second
        branch finds anything.
        """
        self.execute(
            'DELETE FROM `player` WHERE `id` IN ('
            '   SELECT `player_id` FROM `tournament_player` WHERE `tournament_id` = ? '
            '   UNION '
            '   SELECT `player`.`id` FROM `player` '
            '   JOIN `team` ON `team`.`id` = `player`.`team_id` '
            '   WHERE `team`.`tournament_id` = ?'
            ') AND `id` NOT IN ('
            '   SELECT `player_id` FROM `tournament_player` WHERE `tournament_id` <> ?'
            ') AND `id` NOT IN ('
            '   SELECT `player`.`id` FROM `player` '
            '   JOIN `team` ON `team`.`id` = `player`.`team_id` '
            '   WHERE `team`.`tournament_id` IS NOT NULL '
            '   AND `team`.`tournament_id` <> ?'
            ')',
            (tournament_id, tournament_id, tournament_id, tournament_id),
        )

    def delete_stored_tournament(self, tournament_id: int) -> None:
        # Teams cascade with the tournament (see the `team` foreign key).
        # The players have to be found first, while the rows tying them
        # to the tournament still exist.
        self._delete_exclusive_players(tournament_id)
        self.execute('DELETE FROM `tournament` WHERE `id` = ?;', (tournament_id,))

    def set_tournament_check_in_open(
        self, tournament_id: int, check_in_open: bool
    ) -> None:
        self.execute(
            'UPDATE `tournament` SET `check_in_open` = ? WHERE `id` = ?',
            (check_in_open, tournament_id),
        )

    def set_tournament_pairing_settings(
        self, tournament_id: int, pairing_settings: dict[str, Any]
    ) -> None:
        self.execute(
            'UPDATE `tournament` SET '
            '`pairing_settings` = ?, `last_update` = ? '
            'WHERE `id` = ?',
            (
                self.dump_to_json_database_field(pairing_settings),
                self.now_as_database_timestamp(),
                tournament_id,
            ),
        )

    def set_tournament_published_round(
        self, tournament_id: int, published_round: int
    ) -> None:
        now = self.now_as_database_timestamp()
        self.execute(
            'UPDATE `tournament` SET `published_round` = ?, '
            '`last_update` = ?, `last_pairing_update` = ? WHERE `id` = ?',
            (published_round, now, now, tournament_id),
        )

    # ---------------------------------------------------------------------------------
    # StoredTieBreak
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_tie_break(cls, row: dict[str, Any]) -> StoredTieBreak:
        return StoredTieBreak(
            id=row['id'],
            tournament_id=row['tournament_id'],
            type=row['type'],
            options=cls.load_json_from_database_field(row['options']),
            index=row['index'],
        )

    def load_tournament_stored_tie_breaks(
        self, tournament_id: int
    ) -> list[StoredTieBreak]:
        self.execute(
            'SELECT * FROM `tie_break` WHERE `tournament_id` = ? ORDER BY `index`',
            (tournament_id,),
        )
        return [self._row_to_stored_tie_break(row) for row in self.fetchall()]

    def add_stored_tie_break(
        self,
        stored_tie_break: StoredTieBreak,
    ) -> int:
        fields = self._get_fields_dict(
            stored_tie_break, ['tournament_id', 'type', 'index']
        ) | {'options': self.dump_to_json_database_field(stored_tie_break.options)}
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `tie_break`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (tie_break_id := self._last_inserted_id()):
            raise RuntimeError('Tie break insertion failed')
        return tie_break_id

    def update_stored_tie_break(
        self,
        stored_tie_break: StoredTieBreak,
    ) -> None:
        fields = self._get_fields_dict(
            stored_tie_break, ['tournament_id', 'type', 'index']
        ) | {'options': self.dump_to_json_database_field(stored_tie_break.options)}
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_tie_break.id is not None
        self.execute(
            f'UPDATE `tie_break` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_tie_break.id),
        )

    def delete_stored_tie_break(self, tie_break_id: int) -> None:
        self.execute(
            'DELETE FROM `tie_break` WHERE `id` = ?;',
            (tie_break_id,),
        )

    def delete_all_tournament_stored_tie_breaks(self, tournament_id: int) -> None:
        self.execute(
            'DELETE FROM `tie_break` WHERE `tournament_id` = ?;',
            (tournament_id,),
        )

    # ---------------------------------------------------------------------------------
    # StoredPlayer
    # ---------------------------------------------------------------------------------

    def load_stored_players(self) -> list[StoredPlayer]:
        self.execute(
            'SELECT `id`, `last_name`, `ratings`, `first_name`, '
            '`date_of_birth`, `year_of_birth`, `gender`, `mail`, `phone`, '
            '`comment`, `owed`, `paid`, `title`, `women_title`, `fide_id`, '
            '`national_id`, `national_source`, '
            '`federation`, `club`, `fixed`, `byes_allowed`, `check_in`, `team_id`, '
            '`team_index`, `plugin_data` FROM `player`'
        )
        assert self.cursor is not None
        stored_players: list[StoredPlayer] = []
        for (
            player_id,
            last_name,
            ratings,
            first_name,
            date_of_birth,
            year_of_birth,
            gender,
            mail,
            phone,
            comment,
            owed,
            paid,
            title,
            women_title,
            fide_id,
            national_id,
            national_source,
            federation,
            club,
            fixed,
            byes_allowed,
            check_in,
            team_id,
            team_index,
            plugin_data,
        ) in self.cursor.fetchall():
            stored_players.append(
                StoredPlayer(
                    id=player_id,
                    last_name=last_name,
                    ratings=self.set_dict_int_keys(
                        self.load_json_from_database_field(ratings)
                    ),
                    first_name=first_name,
                    date_of_birth=self.load_optional_date_from_database_field(
                        date_of_birth
                    ),
                    year_of_birth=year_of_birth,
                    gender=gender,
                    mail=mail,
                    phone=phone,
                    comment=comment,
                    owed=owed,
                    paid=paid,
                    title=title,
                    women_title=women_title,
                    fide_id=fide_id,
                    national_id=national_id,
                    national_source=national_source,
                    federation=federation,
                    club=club,
                    fixed=fixed,
                    byes_allowed=self.load_bool_from_database_field(byes_allowed),
                    check_in=self.load_bool_from_database_field(check_in),
                    team_id=team_id,
                    team_index=team_index,
                    plugin_data=self.load_json_from_database_field(plugin_data, {}),
                )
            )
        player_periods = self.load_player_periods()
        for stored_player in stored_players:
            stored_player.periods = player_periods.get(stored_player.id or 0, {})
        return stored_players

    def load_player_periods(self) -> dict[int, dict[int, StoredPlayerPeriod]]:
        """Every player as the periods that differ from their own columns
        knew them, keyed by player then by period."""
        self.execute(
            'SELECT `player_id`, `period_id`, `ratings`, `title`, `women_title` '
            'FROM `player_period`'
        )
        player_periods: dict[int, dict[int, StoredPlayerPeriod]] = {}
        for row in self.fetchall():
            player_periods.setdefault(row['player_id'], {})[row['period_id']] = (
                StoredPlayerPeriod(
                    ratings=self.set_dict_int_keys(
                        self.load_json_from_database_field(row['ratings'])
                    ),
                    title=row['title'],
                    women_title=row['women_title'],
                )
            )
        return player_periods

    def set_player_period(
        self,
        player_id: int,
        period_id: int,
        stored_player_period: StoredPlayerPeriod,
    ) -> None:
        """Upsert what one period knew of a player. A period with nothing
        to record is removed, so the player reads as unchanged there."""
        if not stored_player_period.ratings:
            self.execute(
                'DELETE FROM `player_period` WHERE `player_id` = ? AND `period_id` = ?',
                (player_id, period_id),
            )
            return
        self.execute(
            'INSERT INTO `player_period` '
            '(`player_id`, `period_id`, `ratings`, `title`, `women_title`) '
            'VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(`player_id`, `period_id`) DO UPDATE SET '
            '`ratings` = excluded.`ratings`, '
            '`title` = excluded.`title`, '
            '`women_title` = excluded.`women_title`',
            (
                player_id,
                period_id,
                self.dump_to_json_database_field(stored_player_period.ratings),
                stored_player_period.title,
                stored_player_period.women_title,
            ),
        )

    @classmethod
    def _get_player_fields_dict(cls, stored_player: StoredPlayer) -> dict[str, Any]:
        return cls._get_fields_dict(
            stored_player,
            [
                'first_name',
                'last_name',
                'gender',
                'mail',
                'phone',
                'comment',
                'owed',
                'paid',
                'title',
                'women_title',
                'fide_id',
                'national_id',
                'national_source',
                'federation',
                'club',
                'fixed',
                'byes_allowed',
                'check_in',
                'year_of_birth',
                'team_id',
                'team_index',
            ],
        ) | {
            'date_of_birth': cls.dump_date_to_database_field(
                stored_player.date_of_birth
            ),
            'ratings': cls.dump_to_json_database_field(stored_player.ratings),
            'plugin_data': cls.dump_to_json_database_field(stored_player.plugin_data),
        }

    def add_stored_player(
        self,
        stored_player: StoredPlayer,
    ) -> int:
        fields = self._get_player_fields_dict(stored_player)
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `player`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (player_id := self._last_inserted_id()):
            raise RuntimeError('Player insertion failed')
        return player_id

    def update_stored_player(self, stored_player: StoredPlayer) -> None:
        fields = self._get_player_fields_dict(stored_player)
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_player.id is not None
        self.execute(
            f'UPDATE `player` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_player.id),
        )
        self._update_player_periods(stored_player)

    def _update_player_periods(self, stored_player: StoredPlayer) -> None:
        """Persist the periods that knew the player differently, so that
        every path that saves a player saves them with it."""
        assert stored_player.id is not None
        period_ids = list(stored_player.periods)
        self.execute(
            'DELETE FROM `player_period` WHERE `player_id` = ?'
            + (
                f' AND `period_id` NOT IN ({",".join("?" * len(period_ids))})'
                if period_ids
                else ''
            ),
            (stored_player.id, *period_ids),
        )
        for period_id, stored_player_period in stored_player.periods.items():
            self.set_player_period(stored_player.id, period_id, stored_player_period)

    def delete_stored_player(self, player_id: int) -> None:
        self.execute('DELETE FROM `player` WHERE `id` = ?;', (player_id,))

    def set_player_check_in(self, player_id: int, check_in: bool) -> None:
        self.execute(
            'UPDATE `player` SET `check_in` = ? WHERE `id` = ?',
            (check_in, player_id),
        )

    def set_players_check_in(self, player_ids: list[int], check_in: bool) -> None:
        list_set = ', '.join(['?'] * len(player_ids))
        self.execute(
            f'UPDATE `player` SET `check_in` = ? WHERE `id` IN ({list_set})',
            (check_in, *tuple(player_ids)),
        )

    def delete_players_personal_data(self) -> None:
        """Delete all personal data (email and phone number) from the database."""
        self.execute(
            'UPDATE `player` SET `phone` = ?, `mail`= ?',
            (
                '',
                '',
            ),
        )

    def delete_all_stored_players(self) -> None:
        self.execute('DELETE FROM `player`')

    # ---------------------------------------------------------------------------------
    # StoredTournamentPlayer
    # ---------------------------------------------------------------------------------

    def load_stored_tournament_players(
        self, tournament_id: int
    ) -> list[StoredTournamentPlayer]:
        self.execute(
            (
                'SELECT `tournament_id`, `player_id`, `pairing_number`, '
                '`manual_tiebreak`, `replaces_player_id`, `replaced_from_round` '
                'FROM `tournament_player` WHERE `tournament_id` = ?'
            ),
            (tournament_id,),
        )
        assert self.cursor is not None
        tournament_player_rows = self.cursor.fetchall()
        pairings_by_player = self.load_tournament_stored_pairings_by_player(
            tournament_id
        )
        stored_tournament_players: list[StoredTournamentPlayer] = []
        seen_player_ids: set[int] = set()
        for (
            stored_tournament_id,
            player_id,
            pairing_number,
            manual_tiebreak,
            replaces_player_id,
            replaced_from_round,
        ) in tournament_player_rows:
            stored_tournament_player = StoredTournamentPlayer(
                tournament_id=stored_tournament_id,
                player_id=player_id,
                pairing_number=pairing_number,
                manual_tiebreak=manual_tiebreak,
                stored_pairings=pairings_by_player.get(player_id, []),
                replaces_player_id=replaces_player_id,
                replaced_from_round=replaced_from_round,
            )

            assert stored_tournament_player.player_id is not None
            seen_player_ids.add(stored_tournament_player.player_id)
            stored_tournament_players.append(stored_tournament_player)

        # In team events, players linked to a team assigned to this tournament
        # do not get a tournament_player row; synthesize one in-memory so the
        # rest of the codebase sees them.
        self.execute(
            'SELECT `player`.`id` FROM `player` '
            'JOIN `team` ON `player`.`team_id` = `team`.`id` '
            'WHERE `team`.`tournament_id` = ?',
            (tournament_id,),
        )
        assert self.cursor is not None
        for (player_id,) in self.cursor.fetchall():
            if player_id in seen_player_ids:
                continue
            synthetic = StoredTournamentPlayer(
                tournament_id=tournament_id,
                player_id=player_id,
                pairing_number=None,
                manual_tiebreak=None,
                stored_pairings=pairings_by_player.get(player_id, []),
            )
            seen_player_ids.add(player_id)
            stored_tournament_players.append(synthetic)
        return stored_tournament_players

    def add_stored_tournament_player(
        self,
        stored_tournament_player: StoredTournamentPlayer,
        persist_player_row: bool = True,
    ) -> None:
        """Persist a tournament player's pairings, and (unless
        *persist_player_row* is False) its ``tournament_player`` row.

        Team tournaments don't store ``tournament_player`` rows for
        rostered players — they're synthesised in-memory from team
        membership at load time — so team imports pass
        ``persist_player_row=False`` to keep only the pairings (the
        ``pairing`` table has no foreign key to ``tournament_player``)."""
        if persist_player_row:
            fields = self._get_fields_dict(
                stored_tournament_player,
                [
                    'tournament_id',
                    'player_id',
                    'pairing_number',
                    'manual_tiebreak',
                    'replaces_player_id',
                    'replaced_from_round',
                ],
            )
            fields_str = ', '.join(f'`{f}`' for f in fields)
            values_str = ', '.join(['?'] * len(fields))
            self.execute(
                f'INSERT INTO `tournament_player`({fields_str}) VALUES ({values_str})',
                tuple(fields.values()),
            )
        for stored_pairing in stored_tournament_player.stored_pairings:
            self.add_stored_pairing(stored_pairing)

    def set_tournament_player_pairing_number(
        self, stored_tournament_player: StoredTournamentPlayer
    ) -> None:
        self.execute(
            (
                'UPDATE `tournament_player` SET `pairing_number` = ? '
                'WHERE `tournament_id` = ? AND `player_id` = ?'
            ),
            (
                stored_tournament_player.pairing_number,
                stored_tournament_player.tournament_id,
                stored_tournament_player.player_id,
            ),
        )

    def set_tournament_players_manual_tiebreak(
        self,
        tournament_id: int,
        updates: dict[int, int | None],
    ) -> None:
        """
        Bulk-update manual_tiebreak for many players in a tournament.
        updates: { player_id: int | None }  (None -> set NULL)
        """
        if not updates:
            return

        params = [(mtb, tournament_id, pid) for pid, mtb in updates.items()]
        sql = (
            'UPDATE `tournament_player` '
            'SET `manual_tiebreak` = ? '
            'WHERE `tournament_id` = ? AND `player_id` = ?'
        )

        self.executemany(sql, params)

    def delete_stored_tournament_player(
        self, tournament_id: int, player_id: int
    ) -> None:
        self.execute(
            (
                'DELETE FROM `tournament_player` '
                'WHERE `tournament_id` = ? AND `player_id` = ?'
            ),
            (tournament_id, player_id),
        )
        self.execute(
            'DELETE FROM `pairing` WHERE `tournament_id` = ? AND `player_id` = ?',
            (tournament_id, player_id),
        )

    def delete_players_in_tournament(self, tournament_id: int) -> None:
        """Empty a tournament of its players, keeping its teams — what
        importing "and delete the existing players" asks for.

        Dropping the `tournament_player` rows alone wouldn't do it: it
        leaves the player records in the event, and a team tournament has
        no such rows to drop in the first place. So the players it alone
        holds are deleted outright, and any it shares with another
        tournament merely lose their place in this one.
        """
        self._delete_exclusive_players(tournament_id)
        self.execute(
            'DELETE FROM `tournament_player` WHERE `tournament_id` = ?',
            (tournament_id,),
        )

    # ---------------------------------------------------------------------------------
    # StoredPairings
    # ---------------------------------------------------------------------------------

    def load_tournament_stored_pairings_by_player(
        self, tournament_id: int
    ) -> dict[int, list[StoredPairing]]:
        """Load and group every pairing of a tournament."""
        self.execute(
            (
                'SELECT `tournament_id`, `player_id`, `round`, `result`, '
                '`board_id`, `illegal_moves`, `effective_points` FROM `pairing` '
                'WHERE `tournament_id` = ? '
                'ORDER BY `player_id`, `round`'
            ),
            (tournament_id,),
        )
        pairings_by_player: dict[int, list[StoredPairing]] = {}
        assert self.cursor is not None
        for (
            stored_tournament_id,
            player_id,
            round_,
            result,
            board_id,
            illegal_moves,
            effective_points,
        ) in self.cursor.fetchall():
            stored_pairing = StoredPairing(
                tournament_id=stored_tournament_id,
                player_id=player_id,
                round_=round_,
                result=result,
                board_id=board_id,
                illegal_moves=illegal_moves,
                effective_points=effective_points,
            )
            pairings_by_player.setdefault(stored_pairing.player_id, []).append(
                stored_pairing
            )
        return pairings_by_player

    def add_stored_pairing(
        self,
        stored_pairing: StoredPairing,
    ) -> None:
        fields = self._get_fields_dict(
            stored_pairing,
            [
                'tournament_id',
                'player_id',
                'result',
                'board_id',
                'illegal_moves',
                'effective_points',
            ],
        ) | {'round': stored_pairing.round_}
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `pairing`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )

    def update_stored_pairing(self, stored_pairing: StoredPairing) -> None:
        fields = self._get_fields_dict(
            stored_pairing,
            ['result', 'board_id', 'illegal_moves', 'effective_points'],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        self.execute(
            (
                f'UPDATE `pairing` SET {field_sets} '
                'WHERE `tournament_id` = ? AND `player_id` = ? AND `round` = ?'
            ),
            (
                *tuple(fields.values()),
                stored_pairing.tournament_id,
                stored_pairing.player_id,
                stored_pairing.round_,
            ),
        )

    def delete_stored_pairing(self, stored_pairing: StoredPairing) -> None:
        self.execute(
            (
                'DELETE FROM `pairing` '
                'WHERE `tournament_id` = ? AND `player_id` = ? AND `round` = ?'
            ),
            (
                stored_pairing.tournament_id,
                stored_pairing.player_id,
                stored_pairing.round_,
            ),
        )

    def delete_stored_pairings_after_round(
        self, tournament_id: int, round_: int
    ) -> None:
        self.execute(
            'DELETE FROM `pairing` WHERE `tournament_id` = ? and `round` > ?',
            (tournament_id, round_),
        )
        self.execute(
            'DELETE FROM `extra_game` WHERE `tournament_id` = ? and `round` > ?',
            (tournament_id, round_),
        )

    def delete_all_stored_pairings(self) -> None:
        """Undo every round: the pairings and the boards they were played
        on, the team matches those boards sit in, the lineups fielded for
        them, the adjustments made to them and the integrity breaches logged
        against them. A pairing left without its board — or a board without
        its pairing — is an event no round can be drawn in."""
        self.execute('DELETE FROM `pairing`')
        self.execute('DELETE FROM `board`')
        self.execute('DELETE FROM `team_board`')
        self.execute('DELETE FROM `team_round_lineup`')
        self.execute('DELETE FROM `extra_game`')
        self.execute('DELETE FROM `player_point_adjustment`')
        self.execute('DELETE FROM `team_point_adjustment`')
        self.execute('DELETE FROM `pibe`')
        self.execute('DELETE FROM `rating_correction`')

    # ---------------------------------------------------------------------------------
    # StoredBoard
    # ---------------------------------------------------------------------------------

    def load_tournament_stored_boards_by_round(
        self, tournament_id: int
    ) -> dict[int, list[StoredBoard]]:
        # Start from pairing's tournament index; the UNION adds unpaired team boards.
        self.execute(
            (
                'SELECT `board`.`id`, `board`.`white_player_id`, '
                '`board`.`black_player_id`, `board`.`index`, '
                '`board`.`last_result_update`, `board`.`team_board_id`, '
                '`board`.`fixed_number`, `board`.`knockout_winner_player_id`, '
                '`paired_board`.`round` '
                'FROM ('
                '  SELECT `board_id`, MIN(`round`) AS `round` '
                '  FROM `pairing` '
                '  WHERE `tournament_id` = ? AND `board_id` IS NOT NULL '
                '  GROUP BY `board_id`'
                ') AS `paired_board` '
                'JOIN `board` ON `board`.`id` = `paired_board`.`board_id` '
                'UNION ALL '
                'SELECT `board`.`id`, `board`.`white_player_id`, '
                '`board`.`black_player_id`, `board`.`index`, '
                '`board`.`last_result_update`, `board`.`team_board_id`, '
                '`board`.`fixed_number`, `board`.`knockout_winner_player_id`, '
                '`team_board`.`round` '
                'FROM `team_board` '
                'JOIN `board` ON `board`.`team_board_id` = `team_board`.`id` '
                'WHERE `team_board`.`tournament_id` = ? '
                'AND NOT EXISTS ('
                '  SELECT 1 FROM `pairing` '
                '  WHERE `pairing`.`tournament_id` = ? '
                '  AND `pairing`.`board_id` = `board`.`id`'
                ') '
                'ORDER BY `round`, `index`'
            ),
            (tournament_id, tournament_id, tournament_id),
        )
        stored_boards_by_round: dict[int, list[StoredBoard]] = {}
        assert self.cursor is not None
        for (
            board_id,
            white_player_id,
            black_player_id,
            index,
            last_result_update,
            team_board_id,
            fixed_number,
            knockout_winner_player_id,
            round_,
        ) in self.cursor.fetchall():
            board = StoredBoard(
                id=board_id,
                white_player_id=white_player_id,
                black_player_id=black_player_id,
                index=index,
                last_result_update=self.load_optional_timestamp_from_database_field(
                    last_result_update
                ),
                team_board_id=team_board_id,
                fixed_number=fixed_number,
                knockout_winner_player_id=knockout_winner_player_id,
            )
            if round_ in stored_boards_by_round:
                stored_boards_by_round[round_].append(board)
            else:
                stored_boards_by_round[round_] = [board]
        return stored_boards_by_round

    def add_stored_board(self, stored_board: StoredBoard) -> int:
        fields = self._get_fields_dict(
            stored_board,
            [
                'white_player_id',
                'black_player_id',
                'index',
                'team_board_id',
                'fixed_number',
                'knockout_winner_player_id',
            ],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `board`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (board_id := self._last_inserted_id()):
            raise RuntimeError('Board insertion failed')
        return board_id

    def update_stored_board(self, stored_board: StoredBoard) -> None:
        fields = self._get_fields_dict(
            stored_board,
            [
                'white_player_id',
                'black_player_id',
                'index',
                'team_board_id',
                'fixed_number',
                'knockout_winner_player_id',
            ],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_board.id is not None
        self.execute(
            f'UPDATE `board` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_board.id),
        )

    def delete_stored_board(self, board_id: int) -> None:
        self.execute('DELETE FROM `board` WHERE `id` = ?;', (board_id,))

    def update_board_last_result_update(
        self, board_id: int, clear: bool = False
    ) -> datetime | None:
        """Updates board timestamp"""

        if clear:
            self.execute(
                'UPDATE `board` SET `last_result_update` = NULL WHERE `id` = ?',
                (board_id,),
            )
            return None
        now = datetime.now()
        self.execute(
            'UPDATE `board` SET `last_result_update` = ? WHERE `id` = ?',
            (self.dump_optional_datetime_to_timestamp_field(now), board_id),
        )
        return now

    # ---------------------------------------------------------------------------------
    # StoredTeam
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_team(cls, row: dict[str, Any]) -> StoredTeam:
        return StoredTeam(
            id=row['id'],
            name=row['name'],
            tournament_id=row['tournament_id'],
            pairing_number=row['pairing_number'],
            captain_id=row['captain_id'],
            captain_name=row['captain_name'],
            group_id=row['group_id'],
            federation=row['federation'],
            check_in=cls.load_bool_from_database_field(row['check_in']),
            fixed=row['fixed'],
        )

    def load_stored_teams(self) -> list[StoredTeam]:
        self.execute('SELECT * FROM `team` ORDER BY `name`')
        teams: list[StoredTeam] = [
            self._row_to_stored_team(row) for row in self.fetchall()
        ]
        teams_by_id: dict[int, StoredTeam] = {
            team.id: team for team in teams if team.id is not None
        }
        if teams_by_id:
            placeholders = ', '.join('?' for _ in teams_by_id)
            self.execute(
                'SELECT * FROM `team_round_lineup` '
                f'WHERE `team_id` IN ({placeholders}) '
                'ORDER BY `team_id`, `round`, `index`',
                tuple(teams_by_id.keys()),
            )
            for row in self.fetchall():
                entry = StoredTeamRoundLineupEntry(
                    team_id=row['team_id'],
                    round_=row['round'],
                    player_id=row['player_id'],
                    index=row['index'],
                )
                team = teams_by_id[entry.team_id]
                team.stored_round_lineups.setdefault(entry.round_, []).append(entry)
        return teams

    def add_stored_team(self, stored_team: StoredTeam) -> int:
        fields = self._get_fields_dict(
            stored_team,
            [
                'tournament_id',
                'name',
                'pairing_number',
                'captain_id',
                'captain_name',
                'group_id',
                'federation',
                'check_in',
                'fixed',
            ],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `team`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (team_id := self._last_inserted_id()):
            raise RuntimeError('Team insertion failed')
        return team_id

    def update_stored_team(self, stored_team: StoredTeam) -> None:
        fields = self._get_fields_dict(
            stored_team,
            [
                'tournament_id',
                'name',
                'pairing_number',
                'captain_id',
                'captain_name',
                'group_id',
                'federation',
                'check_in',
                'fixed',
            ],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_team.id is not None
        self.execute(
            f'UPDATE `team` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_team.id),
        )

    def set_team_captain(
        self, team_id: int, captain_id: int | None, captain_name: str | None
    ) -> None:
        self.execute(
            'UPDATE `team` SET `captain_id` = ?, `captain_name` = ? WHERE `id` = ?',
            (captain_id, captain_name, team_id),
        )

    def set_team_check_in(self, team_id: int, check_in: bool) -> None:
        self.execute(
            'UPDATE `team` SET `check_in` = ? WHERE `id` = ?',
            (check_in, team_id),
        )

    def set_team_check_in_for_tournament(
        self, tournament_id: int, check_in: bool
    ) -> None:
        self.execute(
            'UPDATE `team` SET `check_in` = ? WHERE `tournament_id` = ?',
            (check_in, tournament_id),
        )

    def delete_stored_team(self, team_id: int) -> None:
        self.execute('DELETE FROM `team` WHERE `id` = ?', (team_id,))

    def delete_all_stored_teams(self) -> None:
        self.execute('DELETE FROM `team`')

    def delete_all_stored_team_groups(self) -> None:
        self.execute('DELETE FROM `team_group`')

    def set_team_tournament(self, team_id: int, tournament_id: int | None) -> None:
        self.execute(
            'UPDATE `team` SET `tournament_id` = ? WHERE `id` = ?',
            (tournament_id, team_id),
        )

    def set_team_pairing_number(self, team_id: int, pairing_number: int | None) -> None:
        self.execute(
            'UPDATE `team` SET `pairing_number` = ? WHERE `id` = ?',
            (pairing_number, team_id),
        )

    def set_team_group(self, team_id: int, group_id: int | None) -> None:
        self.execute(
            'UPDATE `team` SET `group_id` = ? WHERE `id` = ?',
            (group_id, team_id),
        )

    @staticmethod
    def _row_to_stored_team_group(row: dict[str, Any]) -> StoredTeamGroup:
        return StoredTeamGroup(id=row['id'], name=row['name'])

    def load_stored_team_groups(self) -> list[StoredTeamGroup]:
        self.execute('SELECT * FROM `team_group` ORDER BY `name`')
        return [self._row_to_stored_team_group(row) for row in self.fetchall()]

    def add_stored_team_group(self, name: str) -> int:
        self.execute('INSERT INTO `team_group`(`name`) VALUES (?)', (name,))
        if not (group_id := self._last_inserted_id()):
            raise RuntimeError('Team group insertion failed')
        return group_id

    def update_stored_team_group(self, group_id: int, name: str) -> None:
        self.execute(
            'UPDATE `team_group` SET `name` = ? WHERE `id` = ?',
            (name, group_id),
        )

    def delete_stored_team_group(self, group_id: int) -> None:
        # Detach the group from any team first, so deletion is correct
        # even on databases whose ``team.group_id`` FK isn't enforced
        # (e.g. manually-migrated files without the ON DELETE SET NULL).
        self.execute(
            'UPDATE `team` SET `group_id` = NULL WHERE `group_id` = ?',
            (group_id,),
        )
        self.execute('DELETE FROM `team_group` WHERE `id` = ?', (group_id,))

    def set_player_team(
        self, player_id: int, team_id: int | None, team_index: int | None
    ) -> None:
        """Set a player's team membership and within-team order index."""
        self.execute(
            'UPDATE `player` SET `team_id` = ?, `team_index` = ? WHERE `id` = ?',
            (team_id, team_index, player_id),
        )

    def reorder_team_players(self, team_id: int, ordered_player_ids: list[int]) -> None:
        """Renumber team_index for the given team's players in supplied order."""
        rows = [
            (team_id, index, player_id)
            for index, player_id in enumerate(ordered_player_ids)
        ]
        self.executemany(
            'UPDATE `player` SET `team_id` = ?, `team_index` = ? WHERE `id` = ?',
            rows,
        )

    # ---------------------------------------------------------------------------------
    # StoredTeamRoundLineupEntry
    # ---------------------------------------------------------------------------------

    def replace_team_round_lineup(
        self,
        team_id: int,
        round_: int,
        entries: list[StoredTeamRoundLineupEntry],
    ) -> None:
        """Replace the entire lineup of a team for a round."""
        self.execute(
            'DELETE FROM `team_round_lineup` WHERE `team_id` = ? AND `round` = ?',
            (team_id, round_),
        )
        if not entries:
            return
        self.executemany(
            'INSERT INTO `team_round_lineup`'
            '(`team_id`, `round`, `player_id`, `index`) VALUES (?, ?, ?, ?)',
            [(team_id, round_, entry.player_id, entry.index) for entry in entries],
        )

    def delete_team_round_lineup(self, team_id: int, round_: int) -> None:
        self.execute(
            'DELETE FROM `team_round_lineup` WHERE `team_id` = ? AND `round` = ?',
            (team_id, round_),
        )

    # ---------------------------------------------------------------------------------
    # StoredTeamBoard
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_team_board(cls, row: dict[str, Any]) -> StoredTeamBoard:
        return StoredTeamBoard(
            id=row['id'],
            tournament_id=row['tournament_id'],
            round_=row['round'],
            team_a_id=row['team_a_id'],
            team_b_id=row['team_b_id'],
            index=row['index'],
            last_result_update=cls.load_optional_timestamp_from_database_field(
                row['last_result_update']
            ),
            bye_type=row['bye_type'],
            knockout_winner_team_id=row.get('knockout_winner_team_id'),
        )

    def load_tournament_stored_team_boards_by_round(
        self, tournament_id: int
    ) -> dict[int, list[StoredTeamBoard]]:
        self.execute(
            'SELECT * FROM `team_board` WHERE `tournament_id` = ? '
            'ORDER BY `round`, `index` IS NULL, `index`',
            (tournament_id,),
        )
        result: dict[int, list[StoredTeamBoard]] = {}
        for row in self.fetchall():
            team_board = self._row_to_stored_team_board(row)
            result.setdefault(team_board.round_, []).append(team_board)
        return result

    def add_stored_team_board(self, stored_team_board: StoredTeamBoard) -> int:
        fields = self._get_fields_dict(
            stored_team_board,
            [
                'tournament_id',
                'team_a_id',
                'team_b_id',
                'index',
                'bye_type',
                'knockout_winner_team_id',
            ],
        ) | {'round': stored_team_board.round_}
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `team_board`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (team_board_id := self._last_inserted_id()):
            raise RuntimeError('Team board insertion failed')
        return team_board_id

    def update_stored_team_board(self, stored_team_board: StoredTeamBoard) -> None:
        fields = self._get_fields_dict(
            stored_team_board,
            [
                'tournament_id',
                'team_a_id',
                'team_b_id',
                'index',
                'bye_type',
                'knockout_winner_team_id',
            ],
        ) | {'round': stored_team_board.round_}
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_team_board.id is not None
        self.execute(
            f'UPDATE `team_board` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_team_board.id),
        )

    def delete_stored_team_board(self, team_board_id: int) -> None:
        self.execute('DELETE FROM `team_board` WHERE `id` = ?', (team_board_id,))

    def find_stored_team_bye(self, team_id: int, round_: int) -> StoredTeamBoard | None:
        """Return the bye ``team_board`` row (``team_b_id`` ``None``)
        for the given team and round, or ``None`` if the team isn't
        currently flagged for a bye that round."""
        self.execute(
            'SELECT * FROM `team_board` WHERE `team_a_id` = ? AND '
            '`round` = ? AND `team_b_id` IS NULL',
            (team_id, round_),
        )
        row = self.fetchone()
        return self._row_to_stored_team_board(row) if row else None

    def delete_stored_team_boards_for_round(
        self, tournament_id: int, round_: int
    ) -> None:
        self.execute(
            'DELETE FROM `team_board` WHERE `tournament_id` = ? AND `round` = ?',
            (tournament_id, round_),
        )

    def update_team_board_last_result_update(
        self, team_board_id: int, clear: bool = False
    ) -> datetime | None:
        if clear:
            self.execute(
                'UPDATE `team_board` SET `last_result_update` = NULL WHERE `id` = ?',
                (team_board_id,),
            )
            return None
        now = datetime.now()
        self.execute(
            'UPDATE `team_board` SET `last_result_update` = ? WHERE `id` = ?',
            (self.dump_optional_datetime_to_timestamp_field(now), team_board_id),
        )
        return now

    # ---------------------------------------------------------------------------------
    # StoredTeamPairingBlock
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_team_pairing_block(
        cls, row: dict[str, Any]
    ) -> StoredTeamPairingBlock:
        return StoredTeamPairingBlock(
            id=row['id'],
            tournament_id=row['tournament_id'],
            round_=row['round'],
            team_a_id=row['team_a_id'],
            team_b_id=row['team_b_id'],
            reason=row['reason'],
        )

    def load_tournament_stored_team_pairing_blocks(
        self, tournament_id: int
    ) -> list[StoredTeamPairingBlock]:
        self.execute(
            'SELECT * FROM `team_pairing_block` WHERE `tournament_id` = ?',
            (tournament_id,),
        )
        return [self._row_to_stored_team_pairing_block(row) for row in self.fetchall()]

    def add_stored_team_pairing_block(
        self, stored_block: StoredTeamPairingBlock
    ) -> int:
        fields = self._get_fields_dict(
            stored_block,
            ['tournament_id', 'team_a_id', 'team_b_id', 'reason'],
        ) | {'round': stored_block.round_}
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `team_pairing_block`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (block_id := self._last_inserted_id()):
            raise RuntimeError('Team pairing block insertion failed')
        return block_id

    def delete_stored_team_pairing_block(self, block_id: int) -> None:
        self.execute('DELETE FROM `team_pairing_block` WHERE `id` = ?', (block_id,))

    def delete_tournament_stored_team_pairing_blocks(
        self, tournament_id: int, round_: int | None = None
    ) -> None:
        if round_ is None:
            self.execute(
                'DELETE FROM `team_pairing_block` WHERE `tournament_id` = ?',
                (tournament_id,),
            )
        else:
            self.execute(
                'DELETE FROM `team_pairing_block` '
                'WHERE `tournament_id` = ? AND `round` = ?',
                (tournament_id, round_),
            )

    # ---------------------------------------------------------------------------------
    # StoredTeamPointAdjustment
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_team_point_adjustment(
        cls, row: dict[str, Any]
    ) -> StoredTeamPointAdjustment:
        return StoredTeamPointAdjustment(
            id=row['id'],
            tournament_id=row['tournament_id'],
            team_id=row['team_id'],
            round_=row['round'],
            mp_delta=row['mp_delta'],
            gp_delta=row['gp_delta'],
            reason=row['reason'],
        )

    def load_tournament_stored_team_point_adjustments(
        self, tournament_id: int
    ) -> list[StoredTeamPointAdjustment]:
        self.execute(
            'SELECT * FROM `team_point_adjustment` WHERE `tournament_id` = ?',
            (tournament_id,),
        )
        return [
            self._row_to_stored_team_point_adjustment(row) for row in self.fetchall()
        ]

    def set_stored_team_point_adjustment(
        self,
        tournament_id: int,
        team_id: int,
        round_: int,
        mp_delta: float,
        gp_delta: float,
        reason: str | None,
    ) -> None:
        """Upsert a (team, round) manual adjustment. A row with nothing
        to record (both deltas zero and no reason) is removed."""
        if not mp_delta and not gp_delta and not reason:
            self.execute(
                'DELETE FROM `team_point_adjustment` '
                'WHERE `tournament_id` = ? AND `team_id` = ? AND `round` = ?',
                (tournament_id, team_id, round_),
            )
            return
        self.execute(
            'INSERT INTO `team_point_adjustment` '
            '(`tournament_id`, `team_id`, `round`, `mp_delta`, `gp_delta`, `reason`) '
            'VALUES (?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(`tournament_id`, `team_id`, `round`) DO UPDATE SET '
            '`mp_delta` = excluded.`mp_delta`, '
            '`gp_delta` = excluded.`gp_delta`, '
            '`reason` = excluded.`reason`',
            (tournament_id, team_id, round_, mp_delta, gp_delta, reason),
        )

    @classmethod
    def _row_to_stored_player_point_adjustment(
        cls, row: dict[str, Any]
    ) -> StoredPlayerPointAdjustment:
        return StoredPlayerPointAdjustment(
            id=row['id'],
            tournament_id=row['tournament_id'],
            player_id=row['player_id'],
            round_=row['round'],
            delta=row['delta'],
            reason=row['reason'],
        )

    def load_tournament_stored_player_point_adjustments(
        self, tournament_id: int
    ) -> list[StoredPlayerPointAdjustment]:
        self.execute(
            'SELECT * FROM `player_point_adjustment` WHERE `tournament_id` = ?',
            (tournament_id,),
        )
        return [
            self._row_to_stored_player_point_adjustment(row) for row in self.fetchall()
        ]

    def set_stored_player_point_adjustment(
        self,
        tournament_id: int,
        player_id: int,
        round_: int,
        delta: float,
        reason: str | None,
    ) -> None:
        """Upsert a (player, round) manual adjustment. A row with nothing
        to record (no delta and no reason) is removed."""
        if not delta and not reason:
            self.execute(
                'DELETE FROM `player_point_adjustment` '
                'WHERE `tournament_id` = ? AND `player_id` = ? AND `round` = ?',
                (tournament_id, player_id, round_),
            )
            return
        self.execute(
            'INSERT INTO `player_point_adjustment` '
            '(`tournament_id`, `player_id`, `round`, `delta`, `reason`) '
            'VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(`tournament_id`, `player_id`, `round`) DO UPDATE SET '
            '`delta` = excluded.`delta`, '
            '`reason` = excluded.`reason`',
            (tournament_id, player_id, round_, delta, reason),
        )

    # ---------------------------------------------------------------------------------
    # StoredPibe
    # ---------------------------------------------------------------------------------

    def load_tournament_stored_pibes(self, tournament_id: int) -> list[StoredPibe]:
        self.execute(
            'SELECT * FROM `pibe` WHERE `tournament_id` = ? ORDER BY `id`',
            (tournament_id,),
        )
        return [
            StoredPibe(
                id=row['id'],
                tournament_id=row['tournament_id'],
                round_=row['round'],
                type=row['type'],
                description=row['description'],
                date=self.load_datetime_from_database_field(row['date']),
                members={
                    int(number): member_id
                    for number, member_id in (
                        self.load_json_from_database_field(row['members'], {}) or {}
                    ).items()
                },
            )
            for row in self.fetchall()
        ]

    def add_stored_pibe(self, stored_pibe: StoredPibe) -> None:
        self.execute(
            'INSERT INTO `pibe` '
            '(`tournament_id`, `round`, `type`, `description`, `date`, `members`) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (
                stored_pibe.tournament_id,
                stored_pibe.round_,
                stored_pibe.type,
                stored_pibe.description,
                self.dump_datetime_to_database_field(stored_pibe.date),
                self.dump_to_json_database_field(
                    {
                        str(number): member
                        for number, member in stored_pibe.members.items()
                    },
                    {},
                ),
            ),
        )

    def delete_tournament_stored_pibes(
        self, tournament_id: int, type_: str, round_: int
    ) -> None:
        self.execute(
            'DELETE FROM `pibe` '
            'WHERE `tournament_id` = ? AND `type` = ? AND `round` = ?',
            (tournament_id, type_, round_),
        )

    # ---------------------------------------------------------------------------------
    # Journal
    # ---------------------------------------------------------------------------------

    def add_stored_journal_entry(self, entry: StoredJournalEntry) -> int:
        self.execute(
            'INSERT INTO `journal` (`at`, `action`, `tournament_id`, `round`, '
            '`board_id`, `player_id`, `team_id`, `author_kind`, `account_id`, '
            '`source_kind`, `source_name`, `host`, `data`, `text`) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                self.dump_datetime_to_database_field(entry.at),
                entry.action,
                entry.tournament_id,
                entry.round_,
                entry.board_id,
                entry.player_id,
                entry.team_id,
                entry.author_kind,
                entry.account_id,
                entry.source_kind,
                entry.source_name,
                entry.host,
                self.dump_to_json_database_field(entry.data or None),
                entry.text,
            ),
        )
        entry_id = self._last_inserted_id()
        assert entry_id is not None
        self.journal_written = True
        return entry_id

    @staticmethod
    def _journal_filter(
        tournament_id: int | None,
        actions: Collection[str] | None,
        author: tuple[str | None, int | str | None, str | None] | None,
        source: tuple[str | None, int | str | None, str | None] | None,
        after_id: int | None = None,
        before_id: int | None = None,
    ) -> tuple[str, list[Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if after_id is not None:
            conditions.append('`id` > ?')
            params.append(after_id)
        if before_id is not None:
            conditions.append('`id` < ?')
            params.append(before_id)
        if tournament_id is not None:
            conditions.append('`tournament_id` = ?')
            params.append(tournament_id)
        if actions is not None:
            conditions.append(
                f'`action` IN ({", ".join("?" * len(actions))})' if actions else '0'
            )
            params.extend(actions)
        if author is not None:
            kind, account_id, _name = author
            conditions.append('`author_kind` IS ? AND `account_id` IS ?')
            params.extend((kind, account_id))
        if source is not None:
            kind, name, host = source
            conditions.append('`source_kind` IS ? AND `source_name` IS ?')
            params.extend((kind, name))
            # The devices of the network are told apart by their address; a
            # screen is the same screen on whichever device it is open.
            if host is not None:
                conditions.append('`host` = ?')
                params.append(host)
        where = f' WHERE {" AND ".join(conditions)}' if conditions else ''
        return where, params

    def load_stored_journal_entries(
        self,
        *,
        tournament_id: int | None = None,
        actions: Collection[str] | None = None,
        author: tuple[str | None, int | str | None, str | None] | None = None,
        source: tuple[str | None, int | str | None, str | None] | None = None,
        limit: int | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
    ) -> list[StoredJournalEntry]:
        """The entries of the journal matching the filters, the most recent
        first, *limit* of them at most, and only those written after the entry
        *after_id*, or before the entry *before_id*, when given."""
        where, params = self._journal_filter(
            tournament_id, actions, author, source, after_id, before_id
        )
        query = f'SELECT * FROM `journal`{where} ORDER BY `id` DESC'
        if limit is not None:
            query += ' LIMIT ?'
            params.append(limit)
        self.execute(query, tuple(params))
        return [self._row_to_stored_journal_entry(row) for row in self.fetchall()]

    def load_stored_journal_entry(self, entry_id: int) -> StoredJournalEntry | None:
        self.execute('SELECT * FROM `journal` WHERE `id` = ?', (entry_id,))
        row = self.fetchone()
        return self._row_to_stored_journal_entry(row) if row else None

    def _row_to_stored_journal_entry(self, row: dict[str, Any]) -> StoredJournalEntry:
        return StoredJournalEntry(
            id=row['id'],
            at=self.load_datetime_from_database_field(row['at']),
            action=row['action'],
            author_kind=row['author_kind'],
            account_id=row['account_id'],
            source_kind=row['source_kind'],
            source_name=row['source_name'],
            host=row['host'],
            tournament_id=row['tournament_id'],
            round_=row['round'],
            board_id=row['board_id'],
            player_id=row['player_id'],
            team_id=row['team_id'],
            data=self.load_json_from_database_field(row['data'], {}) or {},
            text=row['text'],
        )

    def has_journal_entries(self) -> bool:
        self.execute('SELECT EXISTS (SELECT 1 FROM `journal`) AS `found`')
        return bool(self.fetchone()['found'])

    def load_journal_tournament_names(self) -> dict[int, str | None]:
        """The tournaments the journal talks about, each with the name it
        had in its last entry."""
        self.execute(
            'SELECT `tournament_id`, '
            "json_extract(`data`, '$.tournament') AS `name` FROM `journal` "
            'WHERE `id` IN (SELECT MAX(`id`) FROM `journal` '
            'WHERE `tournament_id` IS NOT NULL GROUP BY `tournament_id`)'
        )
        return {row['tournament_id']: row['name'] for row in self.fetchall()}

    def load_journal_actions(self) -> set[str]:
        self.execute('SELECT DISTINCT `action` FROM `journal`')
        return {row['action'] for row in self.fetchall()}

    def load_journal_authors(
        self,
    ) -> list[tuple[str | None, int | str | None, str | None]]:
        self.execute('SELECT DISTINCT `author_kind`, `account_id` FROM `journal`')
        return [
            (row['author_kind'], row['account_id'], None) for row in self.fetchall()
        ]

    def load_journal_deleted_account_names(self) -> dict[int, str]:
        """The names the staff accounts deleted had, as the entries of their
        deletion give them."""
        self.execute(
            "SELECT json_extract(`data`, '$.account_id') AS `account_id`, "
            "json_extract(`data`, '$.account') AS `name` FROM `journal` "
            "WHERE `action` = 'account_deleted'"
        )
        return {
            row['account_id']: row['name']
            for row in self.fetchall()
            if row['account_id'] is not None
        }

    def load_journal_sources(
        self,
    ) -> list[tuple[str | None, int | str | None, str | None]]:
        self.execute(
            'SELECT DISTINCT `source_kind`, `source_name`, '
            "CASE `source_kind` WHEN 'network' THEN `host` END AS `device` "
            'FROM `journal`'
        )
        return [
            (row['source_kind'], row['source_name'], row['device'])
            for row in self.fetchall()
        ]

    def delete_stored_journal_entry(self, entry_id: int) -> None:
        self.execute('DELETE FROM `journal` WHERE `id` = ?', (entry_id,))

    def delete_all_stored_journal_entries(self) -> None:
        self.execute('DELETE FROM `journal`')

    # ---------------------------------------------------------------------------------
    # StoredRatingCorrection
    # ---------------------------------------------------------------------------------

    def load_tournament_stored_rating_corrections(
        self, tournament_id: int
    ) -> list[StoredRatingCorrection]:
        self.execute(
            'SELECT * FROM `rating_correction` WHERE `tournament_id` = ? '
            'ORDER BY `round`, `id`',
            (tournament_id,),
        )
        return [
            StoredRatingCorrection(
                id=row['id'],
                tournament_id=row['tournament_id'],
                round_=row['round'],
                white_player_id=row['white_player_id'],
                black_player_id=row['black_player_id'],
                result=row['result'],
                date=self.load_datetime_from_database_field(row['date']),
            )
            for row in self.fetchall()
        ]

    def add_stored_rating_correction(
        self, stored_rating_correction: StoredRatingCorrection
    ) -> None:
        self.execute(
            'INSERT INTO `rating_correction` (`tournament_id`, `round`, '
            '`white_player_id`, `black_player_id`, `result`, `date`) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (
                stored_rating_correction.tournament_id,
                stored_rating_correction.round_,
                stored_rating_correction.white_player_id,
                stored_rating_correction.black_player_id,
                stored_rating_correction.result,
                self.dump_datetime_to_database_field(stored_rating_correction.date),
            ),
        )

    def delete_stored_rating_correction(
        self, tournament_id: int, round_: int, player_ids: tuple[int, int]
    ) -> None:
        """Delete the correction of the game the two players played in
        *round_*, whichever had white."""
        self.execute(
            'DELETE FROM `rating_correction` '
            'WHERE `tournament_id` = ? AND `round` = ? '
            'AND `white_player_id` IN (?, ?) AND `black_player_id` IN (?, ?)',
            (tournament_id, round_, *player_ids, *player_ids),
        )

    # ---------------------------------------------------------------------------------
    # StoredExtraGame
    # ---------------------------------------------------------------------------------

    def load_tournament_stored_extra_games(
        self, tournament_id: int
    ) -> list[StoredExtraGame]:
        self.execute(
            'SELECT * FROM `extra_game` WHERE `tournament_id` = ? '
            'ORDER BY `round`, `id`',
            (tournament_id,),
        )
        return [
            StoredExtraGame(
                id=row['id'],
                tournament_id=row['tournament_id'],
                round_=row['round'],
                white_player_id=row['white_player_id'],
                black_player_id=row['black_player_id'],
                result=row['result'],
            )
            for row in self.fetchall()
        ]

    def set_stored_extra_game(self, stored_extra_game: StoredExtraGame) -> None:
        """Record the result of the game its round and players name,
        replacing the one it had."""
        self.execute(
            'INSERT INTO `extra_game` (`tournament_id`, `round`, '
            '`white_player_id`, `black_player_id`, `result`) '
            'VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(`tournament_id`, `round`, `white_player_id`, '
            '`black_player_id`) DO UPDATE SET `result` = excluded.`result`',
            (
                stored_extra_game.tournament_id,
                stored_extra_game.round_,
                stored_extra_game.white_player_id,
                stored_extra_game.black_player_id,
                stored_extra_game.result,
            ),
        )

    def delete_stored_extra_game(
        self,
        tournament_id: int,
        round_: int,
        white_player_id: int,
        black_player_id: int,
    ) -> None:
        self.execute(
            'DELETE FROM `extra_game` '
            'WHERE `tournament_id` = ? AND `round` = ? '
            'AND `white_player_id` = ? AND `black_player_id` = ?',
            (tournament_id, round_, white_player_id, black_player_id),
        )

    def delete_stored_extra_games_of_round(
        self,
        tournament_id: int,
        round_: int,
        player_ids: Collection[int] | None = None,
    ) -> None:
        """Forget the results of the extra games of a round: all of them,
        or those any of *player_ids* plays in."""
        if player_ids is None:
            self.execute(
                'DELETE FROM `extra_game` WHERE `tournament_id` = ? AND `round` = ?',
                (tournament_id, round_),
            )
            return
        for player_id in player_ids:
            self.execute(
                'DELETE FROM `extra_game` '
                'WHERE `tournament_id` = ? AND `round` = ? '
                'AND (`white_player_id` = ? OR `black_player_id` = ?)',
                (tournament_id, round_, player_id, player_id),
            )

    def set_tournament_manual_pairing(
        self,
        tournament_id: int,
        round_: int | None,
        boards: list[dict[str, Any]],
    ) -> None:
        self.execute(
            'UPDATE `tournament` SET `manual_pairing_round` = ?, '
            '`manual_pairing_boards` = ?, `last_update` = ? WHERE `id` = ?',
            (
                round_,
                self.dump_to_json_database_field(boards, []),
                self.now_as_database_timestamp(),
                tournament_id,
            ),
        )

    def set_tournament_round_robin_schedule(
        self,
        tournament_id: int,
        schedule: dict[str, Any] | None,
        draft: dict[str, Any] | None,
    ) -> None:
        self.execute(
            'UPDATE `tournament` SET `round_robin_schedule` = ?, '
            '`round_robin_schedule_draft` = ?, `last_update` = ? WHERE `id` = ?',
            (
                self.dump_to_json_database_field(schedule),
                self.dump_to_json_database_field(draft),
                self.now_as_database_timestamp(),
                tournament_id,
            ),
        )

    def leave_tournament_fide_mode(
        self, tournament_id: int, exit_round: int | None
    ) -> None:
        self.execute(
            'UPDATE `tournament` SET '
            '`fide_mode` = 0, `fide_mode_exit_round` = ?, `last_update` = ? '
            'WHERE `id` = ?',
            (exit_round, self.now_as_database_timestamp(), tournament_id),
        )

    # ---------------------------------------------------------------------------------
    # StoredTournamentPeriod
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_tournament_period(
        cls, row: dict[str, Any]
    ) -> StoredTournamentPeriod:
        return StoredTournamentPeriod(
            id=row['id'],
            tournament_id=row['tournament_id'],
            first_round=row['first_round'],
            plugin_data=cls.load_json_from_database_field(row['plugin_data'], {}),
        )

    def load_tournament_stored_periods(
        self, tournament_id: int
    ) -> list[StoredTournamentPeriod]:
        self.execute(
            'SELECT * FROM `tournament_period` WHERE `tournament_id` = ? '
            'ORDER BY `first_round`',
            (tournament_id,),
        )
        return [self._row_to_stored_tournament_period(row) for row in self.fetchall()]

    def set_tournament_period_plugin_data(
        self, period_id: int, plugin_data: dict[str, dict[str, Any]]
    ) -> None:
        """Store what the plugins keep about one period — the identifiers
        of the registration it is submitted under."""
        self.execute(
            'UPDATE `tournament_period` SET `plugin_data` = ? WHERE `id` = ?',
            (self.dump_to_json_database_field(plugin_data, {}), period_id),
        )

    def set_tournament_periods(
        self, tournament_id: int, first_rounds: list[int]
    ) -> None:
        """Set the rounds the tournament's periods start at. Round 1 always
        starts one, so it is added whatever the caller passes.

        A period keeps its row, and with it the ratings its players were
        prepared with, as long as the tournament still has a period in its
        place: moving a boundary re-bounds the period rather than replacing
        it. Only a period the tournament no longer has — one merged into
        its neighbour — loses its rows."""
        wanted = sorted({1} | set(first_rounds))
        current = [
            stored_period.id
            for stored_period in self.load_tournament_stored_periods(tournament_id)
        ]
        # The rounds are rewritten in three steps: the periods that stay are
        # parked out of the way, the surplus ones are dropped, and only then
        # do the survivors take their new rounds — a period moved onto a round
        # another is leaving would otherwise collide with it in passing.
        kept = current[: len(wanted)]
        for index, period_id in enumerate(kept):
            self.execute(
                'UPDATE `tournament_period` SET `first_round` = ? WHERE `id` = ?',
                (-1 - index, period_id),
            )
        self.execute(
            'DELETE FROM `tournament_period` WHERE `tournament_id` = ? '
            'AND `first_round` >= 0',
            (tournament_id,),
        )
        for index, period_id in enumerate(kept):
            self.execute(
                'UPDATE `tournament_period` SET `first_round` = ? WHERE `id` = ?',
                (wanted[index], period_id),
            )
        for first_round in wanted:
            self.execute(
                'INSERT INTO `tournament_period` (`tournament_id`, `first_round`) '
                'VALUES (?, ?) '
                'ON CONFLICT(`tournament_id`, `first_round`) DO NOTHING',
                (tournament_id, first_round),
            )

    # ---------------------------------------------------------------------------------
    # StoredProhibitedPairingGroup
    # ---------------------------------------------------------------------------------

    def load_tournament_stored_prohibited_pairing_groups(
        self, tournament_id: int
    ) -> list[StoredProhibitedPairingGroup]:
        self.execute(
            'SELECT * FROM `prohibited_pairing_group` WHERE `tournament_id` = ? '
            'ORDER BY `round` IS NOT NULL, `round`, `id`',
            (tournament_id,),
        )
        groups: list[StoredProhibitedPairingGroup] = []
        groups_by_id: dict[int, StoredProhibitedPairingGroup] = {}
        for row in self.fetchall():
            group = StoredProhibitedPairingGroup(
                id=row['id'],
                tournament_id=row['tournament_id'],
                round_=row['round'],
                constraint=row['constraint_type'],
                protect_rank=row['protect_rank'],
            )
            groups.append(group)
            if group.id is not None:
                groups_by_id[group.id] = group
        if groups_by_id:
            placeholders = ', '.join('?' for _ in groups_by_id)
            self.execute(
                'SELECT * FROM `prohibited_pairing_group_member` '
                f'WHERE `group_id` IN ({placeholders})',
                tuple(groups_by_id.keys()),
            )
            for row in self.fetchall():
                groups_by_id[row['group_id']].member_ids.append(row['member_id'])
        return groups

    def _add_stored_prohibited_pairing_group(
        self,
        tournament_id: int,
        round_: int | None,
        constraint: str,
        member_ids: list[int],
        protect_rank: int | None = None,
    ) -> int:
        self.execute(
            'INSERT INTO `prohibited_pairing_group` '
            '(`tournament_id`, `round`, `constraint_type`, `protect_rank`) '
            'VALUES (?, ?, ?, ?)',
            (tournament_id, round_, constraint, protect_rank),
        )
        group_id = self._last_inserted_id()
        if not group_id:
            raise RuntimeError('Prohibited pairing group insertion failed')
        for member_id in member_ids:
            self.execute(
                'INSERT OR IGNORE INTO `prohibited_pairing_group_member` '
                '(`group_id`, `member_id`) VALUES (?, ?)',
                (group_id, member_id),
            )
        return group_id

    def replace_manual_prohibited_pairing_groups(
        self,
        tournament_id: int,
        groups: list[tuple[str, list[int]]],
    ) -> None:
        """Replace the tournament's manual template groups (``round``
        NULL). Each group is ``(constraint, member_ids)``."""
        self.execute(
            'DELETE FROM `prohibited_pairing_group` '
            'WHERE `tournament_id` = ? AND `round` IS NULL',
            (tournament_id,),
        )
        for constraint, member_ids in groups:
            self._add_stored_prohibited_pairing_group(
                tournament_id, None, constraint, member_ids
            )

    def replace_round_prohibited_pairing_snapshot(
        self,
        tournament_id: int,
        round_: int,
        groups: list[tuple[str, list[int]]],
        protect_rank: int | None = None,
    ) -> None:
        """Replace the immutable per-round snapshot for ``round_``.
        ``protect_rank`` is the soft-relaxation cutoff for the round,
        stored on every row so the export can regenerate the applied set."""
        self.delete_round_prohibited_pairing_snapshot(tournament_id, round_)
        for constraint, member_ids in groups:
            self._add_stored_prohibited_pairing_group(
                tournament_id, round_, constraint, member_ids, protect_rank
            )

    def delete_round_prohibited_pairing_snapshot(
        self, tournament_id: int, round_: int
    ) -> None:
        self.execute(
            'DELETE FROM `prohibited_pairing_group` '
            'WHERE `tournament_id` = ? AND `round` = ?',
            (tournament_id, round_),
        )

    def delete_all_prohibited_pairing_groups(self) -> None:
        self.execute('DELETE FROM `prohibited_pairing_group`')

    def delete_all_round_prohibited_pairing_snapshots(self) -> None:
        self.execute('DELETE FROM `prohibited_pairing_group` WHERE `round` IS NOT NULL')

    # ---------------------------------------------------------------------------------
    # StoredFamily
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_family(cls, row: dict[str, Any]) -> StoredFamily:
        return StoredFamily(
            id=row['id'],
            uniq_id=row['uniq_id'],
            name=row['name'],
            type=row['type'],
            public=cls.load_bool_from_database_field(row['public']),
            tournament_id=row['tournament_id'],
            championship_uniq_id=row['championship_uniq_id'],
            championship_category_id=row['championship_category_id'],
            input_exit_button=cls.load_bool_or_none_from_database_field(
                row['input_exit_button']
            ),
            accepts_input=cls.load_bool_from_database_field(row['accepts_input']),
            boards_hide_players=cls.load_bool_or_none_from_database_field(
                row['boards_hide_players']
            ),
            check_in_show_members=cls.load_bool_from_database_field(
                row['check_in_show_members']
            ),
            players_show_unpaired=cls.load_bool_or_none_from_database_field(
                row['players_show_unpaired']
            ),
            players_player_format=row.get('players_player_format'),
            players_board_format=row.get('players_board_format'),
            players_opponent_format=row.get('players_opponent_format'),
            ranking_crosstable=cls.load_bool_from_database_field(
                row['ranking_crosstable']
            ),
            ranking_round=row['ranking_round'],
            ranking_min_points=row['ranking_min_points'],
            ranking_max_points=row['ranking_max_points'],
            ranking_hidden_columns=cls.load_json_from_database_field(
                row['ranking_hidden_columns'], []
            ),
            columns=row['columns'],
            font_size=row['font_size'],
            menu_text=row['menu_text'],
            timer_id=row['timer_id'],
            first=row['first'],
            last=row['last'],
            parts=row['parts'],
            page_delay=row['page_delay'],
            number=row['number'],
            fixed_board_order=row.get('fixed_board_order'),
            message_default=cls.load_bool_from_database_field(row['message_default']),
            message_text=row['message_text'],
            last_update=cls.load_datetime_from_database_field(row['last_update']),
        )

    def get_stored_family(self, family_id: int) -> StoredFamily | None:
        self.execute(
            'SELECT * FROM `family` WHERE `id` = ?',
            (family_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_family(row)
        return None

    def load_stored_families(self) -> Iterator[StoredFamily]:
        self.execute(
            'SELECT * FROM `family` ORDER BY `uniq_id`',
            (),
        )
        yield from map(self._row_to_stored_family, self.fetchall())

    def _write_stored_family(
        self,
        stored_family: StoredFamily,
    ) -> StoredFamily:
        fields: list[str] = [
            'uniq_id',
            'name',
            'type',
            'public',
            'tournament_id',
            'championship_uniq_id',
            'championship_category_id',
            'columns',
            'font_size',
            'menu_text',
            'timer_id',
            'input_exit_button',
            'accepts_input',
            'boards_hide_players',
            'check_in_show_members',
            'players_show_unpaired',
            'players_player_format',
            'players_board_format',
            'players_opponent_format',
            'ranking_crosstable',
            'ranking_round',
            'ranking_min_points',
            'ranking_max_points',
            'ranking_hidden_columns',
            'first',
            'last',
            'parts',
            'page_delay',
            'number',
            'fixed_board_order',
            'message_default',
            'message_text',
            'last_update',
        ]
        params: list = [
            stored_family.uniq_id,
            stored_family.name,
            stored_family.type,
            stored_family.public,
            stored_family.tournament_id,
            stored_family.championship_uniq_id,
            stored_family.championship_category_id,
            stored_family.columns,
            stored_family.font_size,
            stored_family.menu_text,
            stored_family.timer_id,
            stored_family.input_exit_button,
            stored_family.accepts_input,
            stored_family.boards_hide_players,
            stored_family.check_in_show_members,
            stored_family.players_show_unpaired,
            stored_family.players_player_format,
            stored_family.players_board_format,
            stored_family.players_opponent_format,
            stored_family.ranking_crosstable,
            stored_family.ranking_round,
            stored_family.ranking_min_points,
            stored_family.ranking_max_points,
            self.dump_to_json_database_field(stored_family.ranking_hidden_columns, []),
            stored_family.first,
            stored_family.last,
            stored_family.parts,
            stored_family.page_delay,
            stored_family.number,
            stored_family.fixed_board_order,
            stored_family.message_default,
            stored_family.message_text,
            self.now_as_database_timestamp(),
        ]
        if stored_family.id is None:
            protected_fields = [f'`{f}`' for f in fields]
            self.execute(
                f'INSERT INTO `family`({", ".join(protected_fields)}) VALUES ({", ".join(["?"] * len(fields))})',
                tuple(params),
            )
            family_id: int | None = self._last_inserted_id()
            if family_id is None:
                raise RuntimeError('Family insertion failed')
            fetched_stored_family = self.get_stored_family(family_id)
        else:
            field_sets = [f'`{f}` = ?' for f in fields]
            params += [stored_family.id]
            self.execute(
                f'UPDATE `family` SET {", ".join(field_sets)} WHERE `id` = ?',
                tuple(params),
            )
            fetched_stored_family = self.get_stored_family(stored_family.id)
        if fetched_stored_family is None:
            raise RuntimeError('Family write failed')
        return fetched_stored_family

    def add_stored_family(
        self,
        stored_family: StoredFamily,
    ) -> StoredFamily:
        assert stored_family.id is None, f'stored_family.id={stored_family.id}'
        return self._write_stored_family(stored_family)

    def update_stored_family(
        self,
        stored_family: StoredFamily,
    ) -> StoredFamily:
        assert stored_family.id is not None
        return self._write_stored_family(stored_family)

    def shows_championship(self, championship_uniq_id: str) -> bool:
        """Whether a screen or a paged screen shows the championship."""
        self.execute(
            'SELECT 1 AS `found` FROM `screen` WHERE `championship_uniq_id` = ? '
            'UNION ALL '
            'SELECT 1 FROM `family` WHERE `championship_uniq_id` = ?',
            (championship_uniq_id, championship_uniq_id),
        )
        return self.fetchone() is not None

    def rename_championship_references(
        self, old_uniq_id: str, new_uniq_id: str
    ) -> None:
        """Repoint the screens and the paged screens of a renamed
        championship."""
        for table in ('screen', 'family'):
            self.execute(
                f'UPDATE `{table}` SET `championship_uniq_id` = ?, `last_update` = ? '
                'WHERE `championship_uniq_id` = ?',
                (new_uniq_id, self.now_as_database_timestamp(), old_uniq_id),
            )

    def set_stored_family_timer_id(self, family_id: int, timer_id: int | None) -> None:
        self.execute(
            'UPDATE `family` SET `timer_id` = ?, `last_update` = ? WHERE `id` = ?',
            (timer_id, self.now_as_database_timestamp(), family_id),
        )

    def delete_stored_family(self, family_id: int) -> None:
        self.execute('DELETE FROM `family` WHERE `id` = ?;', (family_id,))

    # ---------------------------------------------------------------------------------
    # StoredScreen
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_screen(cls, row: dict[str, Any]) -> StoredScreen:
        return StoredScreen(
            id=row['id'],
            uniq_id=row['uniq_id'],
            name=row['name'],
            type=row['type'],
            public=cls.load_bool_from_database_field(row['public']),
            columns=row['columns'],
            font_size=row['font_size'],
            menu_text=row['menu_text'],
            timer_id=row['timer_id'],
            input_exit_button=cls.load_bool_or_none_from_database_field(
                row['input_exit_button']
            ),
            accepts_input=cls.load_bool_from_database_field(row['accepts_input']),
            boards_hide_players=cls.load_bool_or_none_from_database_field(
                row['boards_hide_players']
            ),
            check_in_show_members=cls.load_bool_from_database_field(
                row['check_in_show_members']
            ),
            players_show_unpaired=cls.load_bool_or_none_from_database_field(
                row['players_show_unpaired']
            ),
            players_player_format=row['players_player_format'],
            players_board_format=row['players_board_format'],
            players_opponent_format=row['players_opponent_format'],
            results_limit=row['results_limit'],
            results_max_age=row['results_max_age'],
            results_tournament_ids=cls.load_json_from_database_field(
                row['results_tournament_ids']
            ),
            ranking_crosstable=cls.load_bool_from_database_field(
                row['ranking_crosstable']
            ),
            ranking_round=row['ranking_round'],
            ranking_min_points=row['ranking_min_points'],
            ranking_max_points=row['ranking_max_points'],
            ranking_hidden_columns=cls.load_json_from_database_field(
                row['ranking_hidden_columns'], []
            ),
            round_robin_grid_by_rank=cls.load_bool_from_database_field(
                row['round_robin_grid_by_rank']
            ),
            round_robin_grid_players=cls.load_bool_from_database_field(
                row['round_robin_grid_players']
            ),
            championship_uniq_id=row['championship_uniq_id'],
            championship_category_id=row['championship_category_id'],
            background_image=row['background_image'],
            background_color=row['background_color'],
            background_blurred=cls.load_bool_from_database_field(
                row['background_blurred']
            ),
            message_default=cls.load_bool_from_database_field(row['message_default']),
            message_text=row['message_text'],
            plugin_data=cls.load_json_from_database_field(row['plugin_data'], {}),
            last_update=cls.load_datetime_from_database_field(row['last_update']),
        )

    def get_stored_screen(self, screen_id: int) -> StoredScreen | None:
        self.execute(
            'SELECT * FROM `screen` WHERE `id` = ?',
            (screen_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_screen(row)
        return None

    def load_stored_screens(self) -> Iterator[StoredScreen]:
        self.execute(
            'SELECT * FROM `screen` ORDER BY `uniq_id`',
            (),
        )
        stored_screens = [self._row_to_stored_screen(row) for row in self.fetchall()]
        if not stored_screens:
            return

        self.execute('SELECT * FROM `screen_set` ORDER BY `screen_id`, `order`')
        stored_screen_sets_by_screen_id: dict[int, list[StoredScreenSet]] = defaultdict(
            list
        )
        for row in self.fetchall():
            stored_screen_set = self._row_to_stored_screen_set(row)
            stored_screen_sets_by_screen_id[stored_screen_set.screen_id].append(
                stored_screen_set
            )

        for stored_screen in stored_screens:
            assert stored_screen.id is not None
            stored_screen.stored_screen_sets = stored_screen_sets_by_screen_id.get(
                stored_screen.id, []
            )
            yield stored_screen

    def _set_stored_screen_last_update(self, screen_id: int) -> None:
        self.execute(
            'UPDATE `screen` SET `last_update` = ? WHERE `id` = ?',
            (
                self.now_as_database_timestamp(),
                screen_id,
            ),
        )

    def _get_stored_screen_background_image(self, screen_id: int) -> str | None:
        self.execute(
            'SELECT `background_image` FROM `screen` WHERE `id` = ?', (screen_id,)
        )
        return self.fetchone().get('background_image')

    def _write_stored_screen(
        self,
        stored_screen: StoredScreen,
    ) -> StoredScreen:
        background_image = (
            stored_screen.background_image if stored_screen.type == 'image' else None
        )
        previous_background_image = (
            self._get_stored_screen_background_image(stored_screen.id)
            if stored_screen.id is not None
            else None
        )
        if background_image != previous_background_image:
            # An uploaded image weighs up to 2 MB, which the file keeps once
            # the image is replaced or removed.
            self.vacuum_after_commit()
        fields: list[str] = [
            'uniq_id',
            'name',
            'type',
            'public',
            'input_exit_button',
            'accepts_input',
            'boards_hide_players',
            'check_in_show_members',
            'players_show_unpaired',
            'players_player_format',
            'players_board_format',
            'players_opponent_format',
            'columns',
            'font_size',
            'menu_text',
            'timer_id',
            'results_limit',
            'results_max_age',
            'results_tournament_ids',
            'ranking_crosstable',
            'ranking_round',
            'ranking_min_points',
            'ranking_max_points',
            'ranking_hidden_columns',
            'round_robin_grid_by_rank',
            'round_robin_grid_players',
            'championship_uniq_id',
            'championship_category_id',
            'background_image',
            'background_color',
            'background_blurred',
            'message_default',
            'message_text',
            'plugin_data',
            'last_update',
        ]
        params: list = [
            stored_screen.uniq_id,
            stored_screen.name,
            stored_screen.type,
            stored_screen.public,
            stored_screen.input_exit_button
            if stored_screen.type
            in ('boards', 'players', 'check-in', 'round-robin-grid')
            else None,
            stored_screen.accepts_input,
            stored_screen.boards_hide_players
            if stored_screen.type == 'boards'
            else None,
            stored_screen.check_in_show_members
            if stored_screen.type == 'check-in'
            else False,
            stored_screen.players_show_unpaired
            if stored_screen.type == 'players'
            else None,
            stored_screen.players_player_format
            if stored_screen.type == 'players'
            else None,
            stored_screen.players_board_format
            if stored_screen.type == 'players'
            else None,
            stored_screen.players_opponent_format
            if stored_screen.type == 'players'
            else None,
            stored_screen.columns,
            stored_screen.font_size,
            stored_screen.menu_text if stored_screen.type != 'image' else None,
            stored_screen.timer_id,
            stored_screen.results_limit if stored_screen.type == 'results' else None,
            stored_screen.results_max_age if stored_screen.type == 'results' else None,
            self.dump_to_json_database_field(stored_screen.results_tournament_ids, [])
            if stored_screen.type == 'results'
            else None,
            stored_screen.ranking_crosstable
            if stored_screen.type == 'ranking'
            else False,
            stored_screen.ranking_round if stored_screen.type == 'ranking' else None,
            stored_screen.ranking_min_points
            if stored_screen.type == 'ranking'
            else None,
            stored_screen.ranking_max_points
            if stored_screen.type == 'ranking'
            else None,
            self.dump_to_json_database_field(stored_screen.ranking_hidden_columns, [])
            if stored_screen.type
            in ('ranking', 'round-robin-grid', 'championship-ranking')
            else None,
            stored_screen.round_robin_grid_by_rank
            if stored_screen.type == 'round-robin-grid'
            else False,
            stored_screen.round_robin_grid_players
            if stored_screen.type == 'round-robin-grid'
            else False,
            stored_screen.championship_uniq_id,
            stored_screen.championship_category_id,
            background_image,
            stored_screen.background_color if stored_screen.type == 'image' else None,
            stored_screen.background_blurred
            if stored_screen.type == 'image'
            else False,
            stored_screen.message_default,
            stored_screen.message_text,
            self.dump_to_json_database_field(stored_screen.plugin_data, {}),
            self.now_as_database_timestamp(),
        ]
        if stored_screen.id is None:
            protected_fields = [f'`{f}`' for f in fields]
            self.execute(
                f'INSERT INTO `screen`({", ".join(protected_fields)}) VALUES ({", ".join(["?"] * len(fields))})',
                tuple(params),
            )
            screen_id = self._last_inserted_id()
            if screen_id is None:
                raise RuntimeError('Screen insertion failed')
            fetched_stored_screen = self.get_stored_screen(screen_id=screen_id)
        else:
            field_sets = [f'`{f}` = ?' for f in fields]
            params += [stored_screen.id]
            self.execute(
                f'UPDATE `screen` SET {", ".join(field_sets)} WHERE `id` = ?',
                tuple(params),
            )
            fetched_stored_screen = self.get_stored_screen(screen_id=stored_screen.id)
        if fetched_stored_screen is None:
            raise RuntimeError('Screen write failed')
        return fetched_stored_screen

    def add_stored_screen(
        self,
        stored_screen: StoredScreen,
    ) -> StoredScreen:
        assert stored_screen.id is None, f'stored_screen.id={stored_screen.id}'
        return self._write_stored_screen(stored_screen)

    def update_stored_screen(
        self,
        stored_screen: StoredScreen,
    ) -> StoredScreen:
        assert stored_screen.id is not None
        return self._write_stored_screen(stored_screen)

    def set_stored_screen_timer_id(self, screen_id: int, timer_id: int | None) -> None:
        self.execute(
            'UPDATE `screen` SET `timer_id` = ?, `last_update` = ? WHERE `id` = ?',
            (timer_id, self.now_as_database_timestamp(), screen_id),
        )

    def delete_stored_screen(self, screen_id: int) -> None:
        if self._get_stored_screen_background_image(screen_id):
            self.vacuum_after_commit()
        self.execute('DELETE FROM `screen` WHERE `id` = ?;', (screen_id,))

    # ---------------------------------------------------------------------------------
    # StoredScreenSet
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_screen_set(cls, row: dict[str, Any]) -> StoredScreenSet:
        return StoredScreenSet(
            id=row['id'],
            screen_id=row['screen_id'],
            tournament_id=row['tournament_id'],
            order=row['order'],
            name=row['name'],
            fixed_boards_str=row['fixed_boards_str'],
            first=row['first'],
            last=row['last'],
            fixed_board_order=row.get('fixed_board_order'),
            last_update=cls.load_datetime_from_database_field(row['last_update']),
        )

    def get_stored_screen_set(self, screen_set_id: int) -> StoredScreenSet | None:
        self.execute(
            'SELECT * FROM `screen_set` WHERE `id` = ?',
            (screen_set_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_screen_set(row)
        return None

    def get_stored_screen_next_set_order(self, screen_id: int) -> int:
        self.execute(
            'SELECT MAX(`order`) AS order_max FROM `screen_set` WHERE `screen_id` = ?',
            (screen_id,),
        )
        row: dict[str, Any] = self.fetchone()
        return (row['order_max'] if row['order_max'] else 0) + 1

    def load_stored_screen_sets(self, screen_id: int) -> Iterator[StoredScreenSet]:
        self.execute(
            'SELECT * FROM `screen_set` WHERE `screen_id` = ? ORDER BY `order`',
            (screen_id,),
        )
        yield from map(self._row_to_stored_screen_set, self.fetchall())

    def reorder_stored_screen_sets(
        self,
        screen_id: int,
        screen_set_ids: list[int],
    ) -> None:
        order: int = 1
        for screen_set_id in screen_set_ids:
            self.execute(
                'UPDATE `screen_set` SET `order` = ?, `last_update` = ? WHERE `id` = ?',
                (
                    order,
                    self.now_as_database_timestamp(),
                    screen_set_id,
                ),
            )
            order += 1
        self._set_stored_screen_last_update(screen_id)

    def _write_stored_screen_set(
        self,
        stored_screen_set: StoredScreenSet,
    ) -> StoredScreenSet:
        fields: list[str] = [
            'screen_id',
            'tournament_id',
            'name',
            'order',
            'fixed_boards_str',
            'first',
            'last',
            'fixed_board_order',
            'last_update',
        ]
        params: list = [
            stored_screen_set.screen_id,
            stored_screen_set.tournament_id,
            stored_screen_set.name,
            stored_screen_set.order,
            stored_screen_set.fixed_boards_str,
            stored_screen_set.first,
            stored_screen_set.last,
            stored_screen_set.fixed_board_order,
            self.now_as_database_timestamp(),
        ]
        if stored_screen_set.id is None:
            protected_fields = [f'`{f}`' for f in fields]
            self.execute(
                f'INSERT INTO `screen_set`({", ".join(protected_fields)}) VALUES ({", ".join(["?"] * len(fields))})',
                tuple(params),
            )
            screen_set_id: int | None = self._last_inserted_id()
            if screen_set_id is None:
                raise RuntimeError('Screen set insertion failed')
            fetched_stored_screen_set = self.get_stored_screen_set(
                screen_set_id=screen_set_id
            )
        else:
            field_sets = [f'`{f}` = ?' for f in fields]
            params += [stored_screen_set.id]
            self.execute(
                f'UPDATE `screen_set` SET {", ".join(field_sets)} WHERE `id` = ?',
                tuple(params),
            )
            fetched_stored_screen_set = self.get_stored_screen_set(
                screen_set_id=stored_screen_set.id
            )
        if fetched_stored_screen_set is None:
            raise RuntimeError('Screen set write failed')
        return fetched_stored_screen_set

    def clone_stored_screen_set(
        self,
        screen_set_id: int,
        screen_id: int,
    ) -> StoredScreenSet:
        stored_screen_set = self.get_stored_screen_set(screen_set_id)
        assert stored_screen_set is not None
        stored_screen_set.id = None
        stored_screen_set.screen_id = screen_id
        stored_screen_set.order = self.get_stored_screen_next_set_order(
            stored_screen_set.screen_id
        )
        new_stored_screen_set: StoredScreenSet = self._write_stored_screen_set(
            stored_screen_set
        )
        return new_stored_screen_set

    def add_stored_screen_set(
        self,
        screen_id: int,
        tournament_id: int,
    ) -> StoredScreenSet:
        stored_screen_set: StoredScreenSet = StoredScreenSet(
            id=None,
            screen_id=screen_id,
            tournament_id=tournament_id,
            order=self.get_stored_screen_next_set_order(screen_id),
            name=None,
            fixed_boards_str=None,
            first=None,
            last=None,
        )
        return self._write_stored_screen_set(stored_screen_set)

    def update_stored_screen_set(
        self,
        stored_screen_set: StoredScreenSet,
    ) -> StoredScreenSet:
        assert stored_screen_set.id is not None
        return self._write_stored_screen_set(stored_screen_set)

    def delete_stored_screen_set(self, screen_set_id: int, screen_id: int) -> None:
        order: int = 1
        for stored_screen_set in self.load_stored_screen_sets(screen_id):
            self.execute(
                'UPDATE `screen_set` SET `order` = ?, `last_update` = ? WHERE `id` = ?',
                (
                    order,
                    self.now_as_database_timestamp(),
                    stored_screen_set.id,
                ),
            )
            order += 1
        self._set_stored_screen_last_update(screen_id)
        self.execute('DELETE FROM `screen_set` WHERE `id` = ?;', (screen_set_id,))

    # ---------------------------------------------------------------------------------
    # StoredRotator
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_rotator(cls, row: dict[str, Any]) -> StoredRotator:
        return StoredRotator(
            id=row['id'],
            name=row['name'],
            public=cls.load_bool_from_database_field(row['public']),
            delay=row['delay'],
            message_default=cls.load_bool_from_database_field(row['message_default']),
            message_text=row['message_text'],
            timer_id=row['timer_id'],
        )

    def load_stored_rotators(self) -> list[StoredRotator]:
        self.execute('SELECT * FROM `rotator` ORDER BY `name`')
        stored_rotators: list[StoredRotator] = []
        for row in self.fetchall():
            stored_rotator = self._row_to_stored_rotator(row)
            stored_rotator.stored_rotating_screens = (
                self.load_rotator_stored_rotating_screens(row['id'])
            )
            stored_rotators.append(stored_rotator)
        return stored_rotators

    def add_stored_rotator(self, stored_rotator: StoredRotator) -> int:
        fields: dict[str, Any] = self._get_fields_dict(
            stored_rotator,
            [
                'name',
                'public',
                'delay',
                'message_default',
                'message_text',
                'timer_id',
            ],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `rotator`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (rotator_id := self._last_inserted_id()):
            raise RuntimeError('Insertion failed')
        return rotator_id

    def update_stored_rotator(self, stored_rotator: StoredRotator) -> None:
        fields: dict[str, Any] = self._get_fields_dict(
            stored_rotator,
            [
                'name',
                'public',
                'delay',
                'message_default',
                'message_text',
                'timer_id',
            ],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_rotator.id is not None
        self.execute(
            f'UPDATE `rotator` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_rotator.id),
        )

    def set_stored_rotator_timer_id(
        self, rotator_id: int, timer_id: int | None
    ) -> None:
        self.execute(
            'UPDATE `rotator` SET `timer_id` = ? WHERE `id` = ?',
            (timer_id, rotator_id),
        )

    def delete_stored_rotator(self, rotator_id: int) -> None:
        self.execute('DELETE FROM `rotator` WHERE `id` = ?;', (rotator_id,))

    # ---------------------------------------------------------------------------------
    # StoredRotatingScreen
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_rotating_screen(
        cls, row: dict[str, Any]
    ) -> StoredRotatingScreen:
        return StoredRotatingScreen(
            id=row['id'],
            rotator_id=row['rotator_id'],
            screen_id=row['screen_id'],
            family_id=row['family_id'],
            index=row['index'],
        )

    def load_rotator_stored_rotating_screens(
        self, rotator_id: int
    ) -> list[StoredRotatingScreen]:
        self.execute(
            'SELECT * FROM `rotating_screen` WHERE `rotator_id` = ? ORDER BY `index`',
            (rotator_id,),
        )
        return [self._row_to_stored_rotating_screen(row) for row in self.fetchall()]

    def add_stored_rotating_screen(
        self,
        stored_rotating_screen: StoredRotatingScreen,
    ) -> int:
        fields = self._get_fields_dict(
            stored_rotating_screen,
            [
                'rotator_id',
                'screen_id',
                'family_id',
                'index',
            ],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `rotating_screen`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (rotating_screen_id := self._last_inserted_id()):
            raise RuntimeError('Insertion failed')
        return rotating_screen_id

    def update_stored_rotating_screen(
        self, stored_rotating_screen: StoredRotatingScreen
    ) -> None:
        self.execute(
            'UPDATE `rotating_screen` SET `index` = ? WHERE `id` = ?',
            (stored_rotating_screen.index, stored_rotating_screen.id),
        )

    def delete_stored_rotating_screen(self, rotating_screen_id: int) -> None:
        self.execute(
            'DELETE FROM `rotating_screen` WHERE `id` = ?',
            (rotating_screen_id,),
        )

    # ---------------------------------------------------------------------------------
    # StoredMenu
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_menu(cls, row: dict[str, Any]) -> StoredMenu:
        return StoredMenu(
            id=row['id'],
            name=row['name'],
            default_type=row['default_type'],
            submenu_mode=row['submenu_mode'],
        )

    def load_stored_menus(self) -> list[StoredMenu]:
        self.execute('SELECT * FROM `menu` ORDER BY `name`')
        stored_menus: list[StoredMenu] = []
        for row in self.fetchall():
            stored_menu = self._row_to_stored_menu(row)
            stored_menu.stored_menu_items = self.load_menu_stored_menu_items(row['id'])
            stored_menus.append(stored_menu)
        return stored_menus

    def add_stored_menu(self, stored_menu: StoredMenu) -> int:
        fields: dict[str, Any] = self._get_fields_dict(
            stored_menu,
            ['name', 'default_type', 'submenu_mode'],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `menu`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (menu_id := self._last_inserted_id()):
            raise RuntimeError('Insertion failed')
        return menu_id

    def update_stored_menu(self, stored_menu: StoredMenu) -> None:
        fields: dict[str, Any] = self._get_fields_dict(
            stored_menu,
            ['name', 'default_type', 'submenu_mode'],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_menu.id is not None
        self.execute(
            f'UPDATE `menu` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_menu.id),
        )

    def delete_stored_menu(self, menu_id: int) -> None:
        self.execute('DELETE FROM `menu` WHERE `id` = ?;', (menu_id,))

    # ---------------------------------------------------------------------------------
    # StoredMenuItem
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_menu_item(cls, row: dict[str, Any]) -> StoredMenuItem:
        return StoredMenuItem(
            id=row['id'],
            menu_id=row['menu_id'],
            screen_id=row['screen_id'],
            family_id=row['family_id'],
            screen_type=row['screen_type'],
            index=row['index'],
        )

    def load_menu_stored_menu_items(self, menu_id: int) -> list[StoredMenuItem]:
        self.execute(
            'SELECT * FROM `menu_item` WHERE `menu_id` = ? ORDER BY `index`',
            (menu_id,),
        )
        return [self._row_to_stored_menu_item(row) for row in self.fetchall()]

    def add_stored_menu_item(self, stored_menu_item: StoredMenuItem) -> int:
        fields = self._get_fields_dict(
            stored_menu_item,
            ['menu_id', 'screen_id', 'family_id', 'screen_type', 'index'],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `menu_item`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (menu_item_id := self._last_inserted_id()):
            raise RuntimeError('Insertion failed')
        return menu_item_id

    def update_stored_menu_item(self, stored_menu_item: StoredMenuItem) -> None:
        self.execute(
            'UPDATE `menu_item` SET `index` = ? WHERE `id` = ?',
            (stored_menu_item.index, stored_menu_item.id),
        )

    def delete_stored_menu_item(self, menu_item_id: int) -> None:
        self.execute(
            'DELETE FROM `menu_item` WHERE `id` = ?',
            (menu_item_id,),
        )

    # ---------------------------------------------------------------------------------
    # StoredDisplayController
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_display_controller(
        cls, row: dict[str, Any]
    ) -> StoredDisplayController:
        return StoredDisplayController(
            id=row['id'],
            name=row['name'],
            screen_id=row['screen_id'],
            rotator_id=row['rotator_id'],
            family_id=row['family_id'],
            family_page=row['family_page'],
            menu_id=row['menu_id'],
            public=cls.load_bool_from_database_field(row['public']),
        )

    def _load_display_controller_items(
        self, stored_display_controller: StoredDisplayController
    ) -> StoredDisplayController:
        self.execute(
            'SELECT `screen_id`, `family_id`, `rotator_id`, `menu_id` '
            'FROM `display_controller_item` '
            'WHERE `display_controller_id` = ? ORDER BY `id`',
            (stored_display_controller.id,),
        )
        rows = list(self.fetchall())
        stored_display_controller.item_screen_ids = [
            row['screen_id'] for row in rows if row['screen_id'] is not None
        ]
        stored_display_controller.item_family_ids = [
            row['family_id'] for row in rows if row['family_id'] is not None
        ]
        stored_display_controller.item_rotator_ids = [
            row['rotator_id'] for row in rows if row['rotator_id'] is not None
        ]
        stored_display_controller.item_menu_ids = [
            row['menu_id'] for row in rows if row['menu_id'] is not None
        ]
        return stored_display_controller

    def get_stored_display_controller(
        self, display_controller_id: int
    ) -> StoredDisplayController | None:
        self.execute(
            'SELECT * FROM `display_controller` WHERE `id` = ?',
            (display_controller_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._load_display_controller_items(
                self._row_to_stored_display_controller(row)
            )
        return None

    def load_stored_display_controllers(
        self,
    ) -> Iterator[StoredDisplayController]:
        self.execute(
            'SELECT * FROM `display_controller` ORDER BY `name`',
            (),
        )
        stored_display_controllers = list(
            map(self._row_to_stored_display_controller, self.fetchall())
        )
        for stored_display_controller in stored_display_controllers:
            yield self._load_display_controller_items(stored_display_controller)

    def set_stored_display_controller_items(
        self,
        display_controller_id: int,
        screen_ids: list[int],
        family_ids: list[int],
        rotator_ids: list[int],
        menu_ids: list[int],
    ) -> None:
        self.execute(
            'DELETE FROM `display_controller_item` WHERE `display_controller_id` = ?',
            (display_controller_id,),
        )
        for rotator_id in rotator_ids:
            self.add_stored_display_controller_rotator(
                display_controller_id, rotator_id
            )
        for menu_id in menu_ids:
            self.execute(
                'INSERT INTO `display_controller_item`'
                '(`display_controller_id`, `menu_id`) VALUES (?, ?)',
                (display_controller_id, menu_id),
            )
        for screen_id in screen_ids:
            self.execute(
                'INSERT INTO `display_controller_item`'
                '(`display_controller_id`, `screen_id`) VALUES (?, ?)',
                (display_controller_id, screen_id),
            )
        for family_id in family_ids:
            self.execute(
                'INSERT INTO `display_controller_item`'
                '(`display_controller_id`, `family_id`) VALUES (?, ?)',
                (display_controller_id, family_id),
            )

    def add_stored_display_controller_rotator(
        self, display_controller_id: int, rotator_id: int
    ) -> None:
        self.execute(
            'INSERT OR IGNORE INTO `display_controller_item`'
            '(`display_controller_id`, `rotator_id`) VALUES (?, ?)',
            (display_controller_id, rotator_id),
        )

    def set_stored_rotator_display_controllers(
        self, rotator_id: int, display_controller_ids: list[int]
    ) -> None:
        self.execute(
            'DELETE FROM `display_controller_item` WHERE `rotator_id` = ?',
            (rotator_id,),
        )
        for display_controller_id in display_controller_ids:
            self.add_stored_display_controller_rotator(
                display_controller_id, rotator_id
            )

    def set_stored_menu_display_controllers(
        self, menu_id: int, display_controller_ids: list[int]
    ) -> None:
        self.execute(
            'DELETE FROM `display_controller_item` WHERE `menu_id` = ?',
            (menu_id,),
        )
        for display_controller_id in display_controller_ids:
            self.execute(
                'INSERT INTO `display_controller_item`'
                '(`display_controller_id`, `menu_id`) VALUES (?, ?)',
                (display_controller_id, menu_id),
            )

    def set_stored_screen_display_controllers(
        self, screen_id: int, display_controller_ids: list[int]
    ) -> None:
        self.execute(
            'DELETE FROM `display_controller_item` WHERE `screen_id` = ?',
            (screen_id,),
        )
        for display_controller_id in display_controller_ids:
            self.execute(
                'INSERT INTO `display_controller_item`'
                '(`display_controller_id`, `screen_id`) VALUES (?, ?)',
                (display_controller_id, screen_id),
            )

    def set_stored_family_display_controllers(
        self, family_id: int, display_controller_ids: list[int]
    ) -> None:
        self.execute(
            'DELETE FROM `display_controller_item` WHERE `family_id` = ?',
            (family_id,),
        )
        for display_controller_id in display_controller_ids:
            self.execute(
                'INSERT INTO `display_controller_item`'
                '(`display_controller_id`, `family_id`) VALUES (?, ?)',
                (display_controller_id, family_id),
            )

    def move_stored_screen_references_to_family(
        self, screen_id: int, family_id: int
    ) -> None:
        """Makes the rotators, the menus and the channels that show the screen
        *screen_id* show the paged screen *family_id* instead (a channel then
        goes through all its pages). The channels the screen is set up for
        are not moved: they come with the edit form."""
        self.execute(
            'UPDATE `rotating_screen` SET `screen_id` = NULL, `family_id` = ? '
            'WHERE `screen_id` = ?',
            (family_id, screen_id),
        )
        self.execute(
            'UPDATE `menu_item` SET `screen_id` = NULL, `family_id` = ? '
            'WHERE `screen_id` = ?',
            (family_id, screen_id),
        )
        self.execute(
            'UPDATE `display_controller` SET `screen_id` = NULL, `family_id` = ?, '
            '`family_page` = NULL, `last_update` = ? WHERE `screen_id` = ?',
            (family_id, self.now_as_database_timestamp(), screen_id),
        )

    def move_stored_family_references_to_screen(
        self, family_id: int, screen_id: int
    ) -> None:
        """Makes the rotators, the menus and the channels that show the paged
        screen *family_id* show the screen *screen_id* instead (a channel held
        on one of its pages then shows the whole screen). The channels the
        paged screen is set up for are not moved: they come with the edit
        form."""
        self.execute(
            'UPDATE `rotating_screen` SET `family_id` = NULL, `screen_id` = ? '
            'WHERE `family_id` = ?',
            (screen_id, family_id),
        )
        self.execute(
            'UPDATE `menu_item` SET `family_id` = NULL, `screen_id` = ? '
            'WHERE `family_id` = ?',
            (screen_id, family_id),
        )
        self.execute(
            'UPDATE `display_controller` SET `family_id` = NULL, '
            '`family_page` = NULL, `screen_id` = ?, `last_update` = ? '
            'WHERE `family_id` = ?',
            (screen_id, self.now_as_database_timestamp(), family_id),
        )

    def _write_stored_display_controller(
        self,
        stored_display_controller: StoredDisplayController,
    ) -> StoredDisplayController:
        fields: list[str] = [
            'name',
            'public',
            'screen_id',
            'rotator_id',
            'family_id',
            'family_page',
            'menu_id',
            'last_update',
        ]
        params: list = [
            stored_display_controller.name,
            stored_display_controller.public,
            stored_display_controller.screen_id,
            stored_display_controller.rotator_id,
            stored_display_controller.family_id,
            stored_display_controller.family_page,
            stored_display_controller.menu_id,
            self.now_as_database_timestamp(),
        ]
        if stored_display_controller.id is None:
            protected_fields = [f'`{f}`' for f in fields]
            self.execute(
                f'INSERT INTO `display_controller`({", ".join(protected_fields)}) VALUES ({", ".join(["?"] * len(fields))})',
                tuple(params),
            )
            display_controller_id: int | None = self._last_inserted_id()
            if display_controller_id is None:
                raise RuntimeError('Display controller insertion failed')
            fetched_stored_display_controller = self.get_stored_display_controller(
                display_controller_id
            )
        else:
            field_sets = [f'`{f}` = ?' for f in fields]
            params += [stored_display_controller.id]
            self.execute(
                f'UPDATE `display_controller` SET {", ".join(field_sets)} WHERE `id` = ?',
                tuple(params),
            )
            fetched_stored_display_controller = self.get_stored_display_controller(
                stored_display_controller.id
            )
        if fetched_stored_display_controller is None:
            raise RuntimeError('Display controller write failed')
        return fetched_stored_display_controller

    def add_stored_display_controller(
        self,
        stored_display_controller: StoredDisplayController,
    ) -> StoredDisplayController:
        assert stored_display_controller.id is None
        return self._write_stored_display_controller(stored_display_controller)

    def update_stored_display_controller(
        self,
        stored_display_controller: StoredDisplayController,
    ) -> StoredDisplayController:
        assert stored_display_controller.id is not None
        return self._write_stored_display_controller(stored_display_controller)

    def delete_stored_display_controller(self, display_controller_id: int) -> None:
        self.execute(
            'DELETE FROM `display_controller` WHERE `id` = ?;', (display_controller_id,)
        )

    # ---------------------------------------------------------------------------------
    # StoredPrizeGroup
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_prize_group(cls, row: dict[str, Any]) -> StoredPrizeGroup:
        return StoredPrizeGroup(
            id=row['id'],
            tournament_id=row['tournament_id'],
            name=row['name'],
        )

    def load_tournament_stored_prize_groups(
        self, tournament_id: int
    ) -> list[StoredPrizeGroup]:
        self.execute(
            'SELECT * FROM `prize_group` WHERE `tournament_id` = ? ORDER BY `id`',
            (tournament_id,),
        )
        stored_prize_groups = [
            self._row_to_stored_prize_group(row) for row in self.fetchall()
        ]
        if not stored_prize_groups:
            return []

        self.execute(
            'SELECT `prize_category`.* FROM `prize_category` '
            'JOIN `prize_group` '
            'ON `prize_category`.`prize_group_id` = `prize_group`.`id` '
            'WHERE `prize_group`.`tournament_id` = ? '
            'ORDER BY `prize_category`.`id`',
            (tournament_id,),
        )
        stored_prize_categories = [
            self._row_to_stored_prize_category(row) for row in self.fetchall()
        ]

        self.execute(
            'SELECT `prize_criterion`.* FROM `prize_criterion` '
            'JOIN `prize_category` '
            'ON `prize_criterion`.`prize_category_id` = `prize_category`.`id` '
            'JOIN `prize_group` '
            'ON `prize_category`.`prize_group_id` = `prize_group`.`id` '
            'WHERE `prize_group`.`tournament_id` = ? '
            'ORDER BY `prize_criterion`.`id`',
            (tournament_id,),
        )
        criteria_by_category: dict[int, list[StoredPrizeCriterion]] = {}
        for row in self.fetchall():
            criterion = self._row_to_stored_prize_criterion(row)
            criteria_by_category.setdefault(criterion.prize_category_id, []).append(
                criterion
            )

        self.execute(
            'SELECT `prize`.* FROM `prize` '
            'JOIN `prize_category` '
            'ON `prize`.`prize_category_id` = `prize_category`.`id` '
            'JOIN `prize_group` '
            'ON `prize_category`.`prize_group_id` = `prize_group`.`id` '
            'WHERE `prize_group`.`tournament_id` = ? '
            'ORDER BY `prize`.`id`',
            (tournament_id,),
        )
        prizes_by_category: dict[int, list[StoredPrize]] = {}
        for row in self.fetchall():
            prize = self._row_to_stored_prize(row)
            prizes_by_category.setdefault(prize.prize_category_id, []).append(prize)

        categories_by_group: dict[int, list[StoredPrizeCategory]] = {}
        for category in stored_prize_categories:
            assert category.id is not None
            category.stored_prize_criteria = criteria_by_category.get(category.id, [])
            category.stored_prizes = prizes_by_category.get(category.id, [])
            categories_by_group.setdefault(category.prize_group_id, []).append(category)

        for prize_group in stored_prize_groups:
            assert prize_group.id is not None
            prize_group.stored_prize_categories = categories_by_group.get(
                prize_group.id, []
            )
        return stored_prize_groups

    def add_stored_prize_group(self, stored_prize_group: StoredPrizeGroup) -> int:
        fields = self._get_fields_dict(stored_prize_group, ['tournament_id', 'name'])
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `prize_group`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (prize_group_id := self._last_inserted_id()):
            raise RuntimeError('Prize group insertion failed')
        return prize_group_id

    def update_stored_prize_group(self, stored_prize_group: StoredPrizeGroup) -> None:
        fields = self._get_fields_dict(stored_prize_group, ['tournament_id', 'name'])
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_prize_group.id is not None
        self.execute(
            f'UPDATE `prize_group` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_prize_group.id),
        )

    def delete_stored_prize_group(self, prize_group_id: int) -> None:
        self.execute('DELETE FROM `prize_group` WHERE `id` = ?;', (prize_group_id,))

    # ---------------------------------------------------------------------------------
    # StoredPrizeCategory
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_prize_category(cls, row: dict[str, Any]) -> StoredPrizeCategory:
        return StoredPrizeCategory(
            id=row['id'],
            prize_group_id=row['prize_group_id'],
            name=row['name'],
            prize_sharing=row['prize_sharing'],
            sharing_threshold=row['sharing_threshold'],
            is_main=cls.load_bool_from_database_field(row['is_main']),
            index=row['index'],
            ranking_basis=row['ranking_basis'],
        )

    def load_prize_group_stored_prize_categories(
        self, prize_group_id: int
    ) -> list[StoredPrizeCategory]:
        self.execute(
            'SELECT * FROM `prize_category` WHERE `prize_group_id` = ?',
            (prize_group_id,),
        )
        stored_prize_categories: list[StoredPrizeCategory] = []
        for row in self.fetchall():
            prize_category = self._row_to_stored_prize_category(row)
            assert prize_category.id is not None
            prize_category.stored_prize_criteria = (
                self.load_prize_category_stored_prize_criteria(prize_category.id)
            )
            prize_category.stored_prizes = self.load_prize_category_stored_prizes(
                prize_category.id
            )
            stored_prize_categories.append(prize_category)
        return stored_prize_categories

    def add_stored_prize_category(
        self,
        stored_prize_category: StoredPrizeCategory,
    ) -> int:
        fields = self._get_fields_dict(
            stored_prize_category,
            [
                'prize_group_id',
                'name',
                'prize_sharing',
                'sharing_threshold',
                'is_main',
                'index',
                'ranking_basis',
            ],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `prize_category`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (prize_category_id := self._last_inserted_id()):
            raise RuntimeError('Prize category insertion failed')
        return prize_category_id

    def update_stored_prize_category(
        self,
        stored_prize_category: StoredPrizeCategory,
    ) -> None:
        fields = self._get_fields_dict(
            stored_prize_category,
            [
                'prize_group_id',
                'name',
                'prize_sharing',
                'sharing_threshold',
                'is_main',
                'ranking_basis',
            ],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_prize_category.id is not None
        self.execute(
            f'UPDATE `prize_category` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_prize_category.id),
        )

    def update_stored_prize_category_index(
        self, prize_category_id: int, index: int
    ) -> None:
        self.execute(
            'UPDATE `prize_category` SET `index` = ? WHERE `id` = ?',
            (index, prize_category_id),
        )

    def delete_stored_prize_category(self, prize_category_id: int) -> None:
        self.execute(
            'DELETE FROM `prize_category` WHERE `id` = ?;', (prize_category_id,)
        )

    # ---------------------------------------------------------------------------------
    # StoredPrizeCriterion
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_prize_criterion(
        cls, row: dict[str, Any]
    ) -> StoredPrizeCriterion:
        return StoredPrizeCriterion(
            id=row['id'],
            prize_category_id=row['prize_category_id'],
            type=row['type'],
            options=cls.load_json_from_database_field(row['options']),
        )

    def load_prize_category_stored_prize_criteria(
        self, prize_category_id: int
    ) -> list[StoredPrizeCriterion]:
        self.execute(
            'SELECT * FROM `prize_criterion` WHERE `prize_category_id` = ?',
            (prize_category_id,),
        )
        return [self._row_to_stored_prize_criterion(row) for row in self.fetchall()]

    def add_stored_prize_criterion(
        self,
        stored_prize_criterion: StoredPrizeCriterion,
    ) -> int:
        fields = self._get_fields_dict(
            stored_prize_criterion, ['prize_category_id', 'type']
        ) | {
            'options': self.dump_to_json_database_field(stored_prize_criterion.options)
        }
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `prize_criterion`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (prize_criterion_id := self._last_inserted_id()):
            raise RuntimeError('Prize criterion insertion failed')
        return prize_criterion_id

    def update_stored_prize_criterion(
        self,
        stored_prize_criterion: StoredPrizeCriterion,
    ) -> None:
        fields = self._get_fields_dict(
            stored_prize_criterion, ['prize_category_id', 'type']
        ) | {
            'options': self.dump_to_json_database_field(stored_prize_criterion.options)
        }
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_prize_criterion.id is not None
        self.execute(
            f'UPDATE `prize_criterion` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_prize_criterion.id),
        )

    def delete_stored_prize_criterion(self, prize_criterion_id: int) -> None:
        self.execute(
            'DELETE FROM `prize_criterion` WHERE `id` = ?;', (prize_criterion_id,)
        )

    # ---------------------------------------------------------------------------------
    # StoredPrize
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_prize(cls, row: dict[str, Any]) -> StoredPrize:
        return StoredPrize(
            id=row['id'],
            prize_category_id=row['prize_category_id'],
            type=row['type'],
            value=row['value'],
            description=row['description'],
            complementary_value=row['complementary_value'],
        )

    def load_prize_category_stored_prizes(
        self, prize_category_id: int
    ) -> list[StoredPrize]:
        self.execute(
            'SELECT * FROM `prize` WHERE `prize_category_id` = ?',
            (prize_category_id,),
        )
        return [self._row_to_stored_prize(row) for row in self.fetchall()]

    def add_stored_prize(
        self,
        stored_prize: StoredPrize,
    ) -> int:
        fields = self._get_fields_dict(
            stored_prize,
            [
                'prize_category_id',
                'type',
                'value',
                'description',
                'complementary_value',
            ],
        )
        fields_str = ', '.join(f'`{f}`' for f in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `prize`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        if not (prize_id := self._last_inserted_id()):
            raise RuntimeError('Prize entry insertion failed')
        return prize_id

    def update_stored_prize(
        self,
        stored_prize: StoredPrize,
    ) -> None:
        fields = self._get_fields_dict(
            stored_prize,
            [
                'prize_category_id',
                'type',
                'value',
                'description',
                'complementary_value',
            ],
        )
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_prize.id is not None
        self.execute(
            f'UPDATE `prize` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_prize.id),
        )

    def delete_stored_prize(self, prize_id: int) -> None:
        self.execute('DELETE FROM `prize` WHERE `id` = ?;', (prize_id,))

    # ---------------------------------------------------------------------------------
    # StoredAccount
    # ---------------------------------------------------------------------------------

    @classmethod
    def _row_to_stored_account(cls, row: dict[str, Any]) -> StoredAccount:
        return StoredAccount(
            id=row['id'],
            active=cls.load_bool_from_database_field(row['active']),
            first_name=row['first_name'],
            last_name=row['last_name'],
            fide_id=row['fide_id'],
            fide_arbiter_title=row['fide_arbiter_title'],
            password_hash=row['password_hash'],
            mail=row['mail'],
            phone=row['phone'],
            plugin_data=cls.load_json_from_database_field(row['plugin_data'], {}),
        )

    def get_stored_account(self, account_id: int) -> StoredAccount | None:
        self.execute(
            'SELECT * FROM `account` WHERE `id` = ?',
            (account_id,),
        )
        row: dict[str, Any]
        if row := self.fetchone():
            return self._row_to_stored_account(row)
        return None

    def load_stored_accounts(self) -> list[StoredAccount]:
        self.execute('SELECT * FROM `account`')
        stored_accounts = [self._row_to_stored_account(row) for row in self.fetchall()]
        if not stored_accounts:
            return []

        self.execute(
            'SELECT * FROM `account_permission` '
            'ORDER BY `account_id`, `access_level`, `tournament_id`'
        )
        permission_ids: dict[tuple[int, str], list[int] | None] = {}
        for row in self.fetchall():
            key = (row['account_id'], row['access_level'])
            if row['tournament_id'] is None:
                permission_ids[key] = None
            elif (tournament_ids := permission_ids.setdefault(key, [])) is not None:
                tournament_ids.append(row['tournament_id'])
        permissions_by_account: dict[int, list[StoredPermission]] = defaultdict(list)
        for (account_id, access_level), tournament_ids in permission_ids.items():
            permissions_by_account[account_id].append(
                StoredPermission(account_id, access_level, tournament_ids)
            )

        self.execute(
            'SELECT * FROM `account_role` '
            'ORDER BY `account_id`, `role`, `tournament_id`'
        )
        role_ids: dict[tuple[int, str], list[int] | None] = {}
        for row in self.fetchall():
            key = (row['account_id'], row['role'])
            if row['tournament_id'] is None:
                role_ids[key] = None
            elif (tournament_ids := role_ids.setdefault(key, [])) is not None:
                tournament_ids.append(row['tournament_id'])
        roles_by_account: dict[int, list[StoredRole]] = defaultdict(list)
        for (account_id, role), tournament_ids in role_ids.items():
            roles_by_account[account_id].append(
                StoredRole(account_id, role, tournament_ids)
            )

        for stored_account in stored_accounts:
            assert stored_account.id is not None
            stored_account.stored_permissions = permissions_by_account.get(
                stored_account.id, []
            )
            stored_account.stored_roles = roles_by_account.get(stored_account.id, [])
        return stored_accounts

    def add_stored_account(self, stored_account: StoredAccount) -> int:
        fields = self._get_fields_dict(
            stored_account,
            [
                'active',
                'first_name',
                'last_name',
                'fide_id',
                'fide_arbiter_title',
                'password_hash',
                'mail',
                'phone',
            ],
        ) | {
            'plugin_data': self.dump_to_json_database_field(
                stored_account.plugin_data, {}
            ),
        }
        if stored_account.id:
            fields |= {'id': stored_account.id}
        fields_str = ', '.join(f'`{field}`' for field in fields)
        values_str = ', '.join(['?'] * len(fields))
        self.execute(
            f'INSERT INTO `account`({fields_str}) VALUES ({values_str})',
            tuple(fields.values()),
        )
        account_id: int | None = self._last_inserted_id()
        if account_id is None:
            raise RuntimeError('Account insertion failed')
        return account_id

    def delete_account_passwords(self) -> None:
        self.execute('UPDATE `account` SET `password_hash` = NULL')

    def update_stored_account(self, stored_account: StoredAccount) -> StoredAccount:
        fields = self._get_fields_dict(
            stored_account,
            [
                'active',
                'first_name',
                'last_name',
                'fide_id',
                'fide_arbiter_title',
                'password_hash',
                'mail',
                'phone',
            ],
        ) | {
            'plugin_data': self.dump_to_json_database_field(
                stored_account.plugin_data, {}
            ),
        }
        field_sets = ', '.join(f'`{f}` = ?' for f in fields)
        assert stored_account.id is not None
        self.execute(
            f'UPDATE `account` SET {field_sets} WHERE `id` = ?',
            (*tuple(fields.values()), stored_account.id),
        )
        fetched_stored_account = self.get_stored_account(account_id=stored_account.id)
        if fetched_stored_account is None:
            raise RuntimeError('Account write failed')
        return fetched_stored_account

    def delete_stored_account(self, account_id: int) -> None:
        self.execute('DELETE FROM `account` WHERE `id` = ?;', (account_id,))

    # ---------------------------------------------------------------------------------
    # StoredRole
    # ---------------------------------------------------------------------------------

    def load_account_stored_roles(self, account_id: int) -> list[StoredRole]:
        self.execute(
            'SELECT * from `account_role` WHERE `account_id` = ?',
            (account_id,),
        )
        tournament_ids_by_role: dict[str, list[int]] = defaultdict(list)
        for row in self.fetchall():
            role = row['role']
            tournament_id = row['tournament_id']
            tournament_ids_by_role[role].append(tournament_id)
        return [
            StoredRole(account_id, role, tournament_ids or None)
            for role, tournament_ids in tournament_ids_by_role.items()
        ]

    def delete_stored_roles(
        self,
        account_id: int | None = None,
        role: str | None = None,
        tournament_ids: list[int] | None = None,
    ) -> None:
        """Delete stored roles, optionally filtered by account, role, and/or tournaments."""
        conditions: list[str] = []
        params: list = []

        if account_id is not None:
            conditions.append('`account_id` = ?')
            params.append(account_id)

        if role is not None:
            conditions.append('`role` = ?')
            params.append(role)

        if tournament_ids:
            placeholders = ', '.join('?' for _ in tournament_ids)
            conditions.append(f'`tournament_id` IN ({placeholders})')
            params.extend(tournament_ids)

        # Don’t allow deleting everything by mistake
        if not conditions:
            raise ValueError('At least one condition must be provided to delete roles.')

        sql = f'DELETE FROM `account_role` WHERE {" AND ".join(conditions)}'
        self.execute(sql, tuple(params))

    def add_stored_roles(
        self,
        account_id: int,
        role: str,
        tournament_ids: Sequence[int] | None = None,
    ) -> None:
        # For roles that aren't bound to a tournament
        ids: Sequence[int | None]
        ids = [None] if tournament_ids is None else tournament_ids

        rows = [(account_id, role, tid) for tid in ids]
        self.executemany(
            'INSERT INTO `account_role` (`account_id`, `role`, `tournament_id`) '
            'VALUES (?, ?, ?)',
            rows,
        )

    # ---------------------------------------------------------------------------------
    # StoredPermission
    # ---------------------------------------------------------------------------------

    def load_account_stored_permissions(
        self, account_id: int
    ) -> list[StoredPermission]:
        self.execute(
            'SELECT * from `account_permission` WHERE `account_id` = ?',
            (account_id,),
        )
        tournament_ids_by_access_level: dict[str, list[int]] = defaultdict(list)
        for row in self.fetchall():
            access_level = row['access_level']
            tournament_id = row['tournament_id']
            if not tournament_id:
                tournament_ids_by_access_level[access_level] = []
                continue
            tournament_ids_by_access_level[access_level].append(tournament_id)
        return [
            StoredPermission(account_id, access_level, tournament_ids or None)
            for access_level, tournament_ids in tournament_ids_by_access_level.items()
        ]

    def delete_stored_permission(self, stored_permission: StoredPermission) -> None:
        self.execute(
            'DELETE FROM `account_permission` '
            'WHERE `account_id` = ? AND `access_level` = ?',
            (stored_permission.account_id, stored_permission.access_level),
        )

    def add_stored_permission(self, stored_permission: StoredPermission) -> None:
        inserted_values: list[int] | list[None]
        inserted_values = stored_permission.tournament_ids or [None]
        for tournament_id in inserted_values:
            fields = {
                'account_id': stored_permission.account_id,
                'access_level': stored_permission.access_level,
                'tournament_id': tournament_id,
            }
            fields_str = ', '.join(f'`{f}`' for f in fields)
            values_str = ', '.join(['?'] * len(fields))
            self.execute(
                f'INSERT INTO `account_permission`({fields_str}) VALUES ({values_str})',
                tuple(fields.values()),
            )
