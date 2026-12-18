from data import journal
from data.journal import JournalAction
from data.screens.live_layout import stop_event_live_layouts
import re
import shutil
import sqlite3
from time import monotonic, perf_counter, time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property
from logging import Logger
from pathlib import Path
from threading import RLock
from typing import Literal, Self, cast, ClassVar
from urllib.parse import quote

from litestar.plugins.htmx import HTMXRequest
from packaging.version import Version

from common import (
    SHARLY_CHESS_VERSION,
    EVENTS_DIR,
    ARCHIVES_DIR,
    BACKUP_BASE_DIR,
)
from common.exception import (
    SharlyChessException,
    DatabaseCorruptedException,
    DatabaseInaccessibleException,
)
from common.i18n.utils import normalized_key
from common.logger import get_logger
from data.event import Event
from data.event_metadata import EventMetadata
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredEvent
from plugins.manager import plugin_manager
from utils import Utils
from utils.date_time import get_date_timestamp, format_datetime
from utils.enum import EventOrigin, Extension
from utils.file import file_in

logger: Logger = get_logger()

# Seconds during which a scan of the events does not try again an event file
# that could not be opened.
INACCESSIBLE_EVENT_RETRY_DELAY: float = 30


class EventLoader:
    _valid_event_ids: ClassVar[set[str]] = set()
    _invalid_uniq_ids: ClassVar[set[str]] = set()
    # Event files present on disk but that could not be opened (locked by another
    # program, file sync such as OneDrive, permissions…). Kept apart from
    # _invalid_uniq_ids so they are retried on each scan and recover once the file
    # becomes accessible again.
    _inaccessible_uniq_ids: ClassVar[set[str]] = set()
    # When each inaccessible event was last tried. On Windows, SQLite insists
    # for about 1.5 seconds before giving up on a file it is refused, and a page
    # scans the events several times: retrying on every scan would make each
    # page wait that long for every inaccessible event, again and again.
    _inaccessible_tried_at: ClassVar[dict[str, float]] = {}
    # Event files present on disk holding something that is not a readable
    # database any more. Kept apart from _invalid_uniq_ids so that they are
    # listed rather than quietly dropped: a damaged event is the one whose
    # snapshots are wanted.
    _corrupted_uniq_ids: ClassVar[set[str]] = set()
    # Last metadata successfully read for each event, reused to display an event
    # that has become inaccessible with its real name and dates.
    _last_known_metadata: ClassVar[dict[str, EventMetadata]] = {}
    # The sets above are shared by the request threads and the background
    # uploaders, which scan the events concurrently.
    _ids_lock: ClassVar[RLock] = RLock()

    @classmethod
    def get(cls, request: HTMXRequest | None) -> Self:
        if not request:
            return cls()
        event_loader: EventLoader = request.state.get('event_loader', None)
        if not event_loader:
            request.state['event_loader'] = cls()
        return cast(Self, request.state['event_loader'])

    @classmethod
    def unload_event(cls, uniq_id: str) -> None:
        """Forgets everything known about an event, so that the next scan reads
        its file afresh.

        The event is dropped from the invalid, inaccessible and corrupted ids
        as well as from the valid ones: an event whose file has just been
        replaced — deleted, or restored from a snapshot — is checked again,
        whichever of them it was in.
        """
        with cls._ids_lock:
            cls._valid_event_ids.discard(uniq_id)
            cls._invalid_uniq_ids.discard(uniq_id)
            cls._inaccessible_uniq_ids.discard(uniq_id)
            cls._inaccessible_tried_at.pop(uniq_id, None)
            cls._corrupted_uniq_ids.discard(uniq_id)
            cls.load_event_ids()
        # The live updates of its screens are forgotten with it.
        stop_event_live_layouts(uniq_id)

    @classmethod
    def load_event_ids(cls, uniq_id: str | None = None) -> dict[str, EventMetadata]:
        with cls._ids_lock:
            return cls._load_event_ids(uniq_id)

    @classmethod
    def _load_event_ids(cls, uniq_id: str | None) -> dict[str, EventMetadata]:
        if uniq_id is not None:
            # Refused before it is recorded as an invalid event, which the next
            # scans would look for again.
            cls.event_file_path(uniq_id)
        event_ids = [uniq_id] if uniq_id is not None else cls.all_event_ids()
        cls._clean_not_existing_event_database_files(cls._valid_event_ids)
        cls._clean_not_existing_event_database_files(cls._invalid_uniq_ids)
        cls._clean_not_existing_event_database_files(cls._inaccessible_uniq_ids)
        for event_id in cls._inaccessible_tried_at.keys() - cls._inaccessible_uniq_ids:
            del cls._inaccessible_tried_at[event_id]
        cls._clean_not_existing_event_database_files(cls._corrupted_uniq_ids)
        # Inaccessible and corrupted ids are deliberately excluded so they are
        # retried: a locked file may become readable again once the lock is
        # released, and a damaged one once a snapshot has been restored over it.
        known_event_ids = cls._valid_event_ids | cls._invalid_uniq_ids
        if uniq_id is None:
            now = monotonic()
            known_event_ids |= {
                event_id
                for event_id, tried_at in cls._inaccessible_tried_at.items()
                if now - tried_at < INACCESSIBLE_EVENT_RETRY_DELAY
            }
        metadata_by_event_id: dict[str, EventMetadata] = {}
        for event_id in event_ids:
            if event_id in known_event_ids:
                continue
            try:
                metadata_by_event_id[event_id] = cls.check_event_database(event_id)
                cls._valid_event_ids.add(event_id)
                cls._inaccessible_uniq_ids.discard(event_id)
                cls._inaccessible_tried_at.pop(event_id, None)
                cls._corrupted_uniq_ids.discard(event_id)
                cls._last_known_metadata[event_id] = metadata_by_event_id[event_id]
            except DatabaseInaccessibleException as e:
                logger.warning('Event [%s] could not be opened: %s', event_id, e)
                cls._inaccessible_uniq_ids.add(event_id)
                cls._inaccessible_tried_at[event_id] = monotonic()
            except DatabaseCorruptedException as e:
                logger.warning('Event [%s] could not be read: %s', event_id, e)
                cls._corrupted_uniq_ids.add(event_id)
            except SharlyChessException as e:
                logger.warning('Event [%s] could not be loaded: %s', event_id, e)
                cls._invalid_uniq_ids.add(event_id)
        return metadata_by_event_id

    @classmethod
    def damaged_event_ids(cls) -> set[str]:
        """The events whose file is there but which could not be read: locked
        by another program, or holding something that is not a database any
        more. They are the ones a snapshot is restored over."""
        with cls._ids_lock:
            cls.load_event_ids()
            return cls._corrupted_uniq_ids | cls._inaccessible_uniq_ids

    @classmethod
    def inaccessible_events_metadata(cls) -> list[EventMetadata]:
        """Placeholder metadata for event files that exist but could not be read
        — locked by another program or by file synchronisation (OneDrive, Google
        Drive, DropBox…), or holding something that is not a database any more.
        They are listed but flagged as not accessible so the user can see that they
        exist and have not been lost, and reach the snapshots that bring them back.
        As the database can't be read, only the id is
        known; the file modification date is used to place them in the right list."""
        cls.load_event_ids()
        events_metadata: list[EventMetadata] = []
        for uniq_id in sorted(cls.damaged_event_ids()):
            known = cls._last_known_metadata.get(uniq_id)
            if known is not None:
                # Reuse the real name and dates so the event stays in its section.
                events_metadata.append(replace(known, accessible=False))
                continue
            # Never read successfully: fall back to the file modification date.
            try:
                modified = date.fromtimestamp(
                    EventDatabase.event_database_path(uniq_id).stat().st_mtime
                )
            except OSError:
                modified = date.today()
            events_metadata.append(
                EventMetadata(
                    uniq_id=uniq_id,
                    name=uniq_id,
                    federation='',
                    start_date=modified,
                    stop_date=modified,
                    accessible=False,
                )
            )
        return events_metadata

    @classmethod
    def check_event_database(cls, event_uniq_id: str) -> EventMetadata:
        """Check the validity of an event database, raises a SharlyChessError if it is not."""
        database = EventDatabase(event_uniq_id)
        if not database.is_sqlite_file():
            raise DatabaseCorruptedException(
                f'File {database.file} is not a SQLite database.'
            )
        # Every read of the file is guarded, not only the status: SQLite
        # reports a page it cannot make sense of when that page is read, so a
        # file whose header and metadata are intact still raises later, and a
        # raw error here reaches the request and answers it with a 500.
        try:
            needs_upgrade = not database.check_status()
            if needs_upgrade:
                database.upgrade()
            with EventDatabase(event_uniq_id) as database:
                stored_event = database.load_stored_event_metadata()
        except sqlite3.DatabaseError as e:
            raise DatabaseCorruptedException(
                f'File {database.file} is a corrupted SQLite database: {e}'
            ) from e
        for plugin_id in stored_event.enabled_plugins:
            if plugin_id not in plugin_manager.plugins_by_id:
                raise SharlyChessException(
                    f'Event [{event_uniq_id}] - Unknown plugin [{plugin_id}]'
                )
        return stored_event

    def import_event(self, file_path: Path) -> str:
        """Import an event. Raise a SharlyChessException if it fails,
        the event's uniq_id otherwise."""
        uniq_id = self.get_unused_event_uniq_id(self.format_uniq_id(file_path.stem))
        new_path = EventDatabase.event_database_path(uniq_id)
        # Copied rather than moved: a moved file keeps the permissions of the
        # folder it was uploaded to, which on Windows only open it to whoever
        # created it. Uploaded by Sharly Chess run as administrator, the event
        # could then no longer be opened once Sharly Chess is run normally.
        shutil.copyfile(file_path, new_path)
        file_path.unlink(missing_ok=True)
        try:
            EventLoader.check_event_database(uniq_id)
            # Tag ids are only meaningful within the installation that
            # defined them, so an imported event starts with no tags.
            with EventDatabase(uniq_id, write=True) as database:
                database.delete_all_tags()
                database.set_origin(EventOrigin.IMPORTED_FILE)
                journal.record(uniq_id, JournalAction.EVENT_IMPORTED)
            return uniq_id
        except Exception as e:
            new_path.unlink(missing_ok=True)
            raise e

    @staticmethod
    def event_file_path(uniq_id: str) -> Path:
        return EventDatabase.event_database_path(uniq_id)

    @classmethod
    def _clean_not_existing_event_database_files(cls, event_uniq_ids: set[str]) -> None:
        to_remove = [
            uniq_id
            for uniq_id in event_uniq_ids
            if not EventDatabase.event_database_path(uniq_id).exists()
        ]
        for uniq_id in to_remove:
            event_uniq_ids.remove(uniq_id)

    @cached_property
    def event_uniq_ids(self) -> list[str]:
        with self._ids_lock:
            self.load_event_ids()
            return list(self._valid_event_ids)

    @classmethod
    def format_uniq_id(cls, uniq_id: str) -> str:
        return re.sub(r'[^a-zA-Z0-9_\-]', '_', uniq_id)

    @classmethod
    def all_event_ids(cls) -> list[str]:
        ids: list[str] = []
        for file in EVENTS_DIR.glob(f'*.{Extension.EVENT_DB}'):
            uniq_id = cls.format_uniq_id(file.stem)
            if uniq_id != file.stem:
                target_id: str = uniq_id
                index: int = 1
                while cls.event_file_path(target_id).exists():
                    index += 1
                    target_id = f'{uniq_id}-{index}'
                new_file = cls.event_file_path(target_id)
                shutil.move(file, new_file)
                logger.warning(
                    'File [%s] has been renamed [%s]', file.name, new_file.name
                )
                uniq_id = target_id
            ids.append(uniq_id)
        return ids

    def get_unused_event_uniq_id(self, base_uniq_id: str) -> str:
        return Utils.get_unused_item_uniq_id(base_uniq_id, self.all_event_ids())

    def get_unused_event_name(self, base_name: str) -> str:
        return Utils.get_unused_item_name(
            base_name, [event.name for event in self.get_events_metadata()]
        )

    def load_event(self, uniq_id: str, public_view: bool = False) -> Event:
        from web.performance import current_request_performance, record_event_load

        if current_request_performance() is None:
            self.load_event_ids(uniq_id)
            read_at = time()
            return Event(self._load_stored_event(uniq_id), public_view, read_at)
        start = perf_counter()
        try:
            self.load_event_ids(uniq_id)
            read_at = time()
            return Event(self._load_stored_event(uniq_id), public_view, read_at)
        finally:
            record_event_load(perf_counter() - start)

    @classmethod
    def _load_stored_event(cls, uniq_id: str) -> StoredEvent:
        """Reads an event, turning a file that is not a readable database into
        a `DatabaseCorruptedException`.

        SQLite only reports the damage when the rows are read, so the raw error
        would otherwise reach the request and answer it with a 500 — for every
        page carrying the uniq_id of a damaged event, the way back to its
        snapshots included.
        """
        try:
            with EventDatabase(uniq_id) as database:
                return database.load_stored_event()
        except sqlite3.DatabaseError as e:
            raise DatabaseCorruptedException(
                f'Event [{uniq_id}] could not be read: {e}'
            ) from e

    @classmethod
    def load_event_metadata(cls, uniq_id: str) -> EventMetadata:
        try:
            with EventDatabase(uniq_id) as database:
                return database.load_stored_event_metadata()
        except sqlite3.DatabaseError as e:
            raise DatabaseCorruptedException(
                f'Event [{uniq_id}] could not be read: {e}'
            ) from e

    @classmethod
    def get_events_metadata(
        cls,
        status: Literal['passed', 'current', 'coming'] | None = None,
        public_only: bool = False,
    ) -> list[EventMetadata]:
        return cls.select_events_metadata(
            cls._filter_events_metadata([]), status, public_only=public_only
        )

    @staticmethod
    def select_events_metadata(
        events_metadata: list[EventMetadata],
        status: Literal['passed', 'current', 'coming'] | None = None,
        *,
        public_only: bool = False,
    ) -> list[EventMetadata]:
        """Filter and sort already-loaded metadata without reopening databases."""
        conditions: list[Callable[[EventMetadata], bool]] = []
        if public_only:
            conditions.append(lambda event: event.public)
        today = date.today()
        sort_order = 1
        match status:
            case 'passed':
                conditions.append(lambda event: event.stop_date < today)
                sort_order = -1
            case 'current':
                conditions.append(
                    lambda event: event.start_date <= today <= event.stop_date
                )
            case 'coming':
                conditions.append(lambda event: today < event.start_date)
        return sorted(
            (
                event_metadata
                for event_metadata in events_metadata
                if all(condition(event_metadata) for condition in conditions)
            ),
            key=lambda event: (
                get_date_timestamp(event.stop_date) * sort_order,
                get_date_timestamp(event.start_date) * sort_order,
                normalized_key(event.name),
            ),
        )

    @classmethod
    def _filter_events_metadata(
        cls, conditions: list[Callable[[EventMetadata], bool]]
    ) -> list[EventMetadata]:
        with cls._ids_lock:
            metadata_by_event_id = cls.load_event_ids()
            events_metadata: list[EventMetadata] = []
            # sorted() copies the set so it can be mutated while iterating below.
            for uniq_id in sorted(cls._valid_event_ids):
                metadata = metadata_by_event_id.get(uniq_id)
                if metadata is None:
                    try:
                        metadata = cls.load_event_metadata(uniq_id)
                    except DatabaseInaccessibleException as e:
                        # An event that was valid but has since become unreadable
                        # (locked, file sync…) is demoted so it is listed as
                        # inaccessible rather than crashing the page.
                        logger.debug('Event [%s] could not be opened: %s', uniq_id, e)
                        cls._valid_event_ids.discard(uniq_id)
                        cls._inaccessible_uniq_ids.add(uniq_id)
                        continue
                    except DatabaseCorruptedException as e:
                        # An event that was valid and whose file has since been
                        # damaged is demoted so it is listed with the way back to
                        # its snapshots rather than dropped from the page.
                        logger.debug('Event [%s] could not be read: %s', uniq_id, e)
                        cls._valid_event_ids.discard(uniq_id)
                        cls._corrupted_uniq_ids.add(uniq_id)
                        continue
                    except SharlyChessException as e:
                        logger.debug('Event [%s] could not be loaded: %s', uniq_id, e)
                        cls._valid_event_ids.discard(uniq_id)
                        cls._invalid_uniq_ids.add(uniq_id)
                        continue
                cls._last_known_metadata[uniq_id] = metadata
                events_metadata.append(metadata)
        return [
            event_metadata
            for event_metadata in events_metadata
            if all(condition(event_metadata) for condition in conditions)
        ]


@dataclass
class Archive:
    """This class implements archives (deleted events)."""

    file: Path
    name: str
    date: datetime

    @property
    def date_str(self) -> str:
        return format_datetime(self.date)

    @property
    def url_name(self) -> str:
        return quote(self.name)

    def restore(self) -> str | None:
        from data.snapshot import restore_archived_snapshots

        event_uniq_id = EventLoader().get_unused_event_uniq_id(self.name.split('#')[0])
        new_path = EventDatabase.event_database_path(event_uniq_id)
        shutil.copy(self.file, new_path)
        try:
            EventLoader.check_event_database(event_uniq_id)
            self.file.unlink()
            restore_archived_snapshots(self.name, event_uniq_id)
            return event_uniq_id
        except SharlyChessException as exception:
            logger.exception(exception)
            new_path.unlink()
            return None


class ArchiveLoader:
    """This class help loading archives (deleted events) efficiently."""

    @staticmethod
    def get_sorted_archives() -> list[Archive]:
        return sorted(
            [
                Archive(file, file.stem, datetime.fromtimestamp(file.lstat().st_mtime))
                for file in ARCHIVES_DIR.glob(f'*.{Extension.ARCHIVE}')
            ],
            key=lambda archive: archive.date,
            reverse=True,
        )

    @classmethod
    def get_archive(cls, archive_name: str) -> Archive | None:
        """Get an archive by its name if it exists, None if it does not."""
        arch_file = cls.get_archive_path(archive_name)
        if not arch_file.exists():
            return None
        return Archive(
            arch_file,
            arch_file.stem,
            datetime.fromtimestamp(arch_file.lstat().st_mtime),
        )

    @staticmethod
    def get_archive_path(archive_name: str) -> Path:
        return file_in(ARCHIVES_DIR, archive_name, Extension.ARCHIVE)


@dataclass
class EventBackup:
    """This class implements backups (copies of event databases)."""

    name: str
    version: Version

    @property
    def file(self) -> Path:
        return BACKUP_BASE_DIR / self.version.public / f'{self.name}.{Extension.BACKUP}'

    @property
    def exists(self) -> bool:
        return self.file.exists()

    def restore(self) -> None:
        """Restores the backup of the event. If another event
        with the same name exists, overwrites it"""
        assert self.exists
        shutil.copy(self.file, EventDatabase.event_database_path(self.name))


class EventBackupLoader:
    """This class helps loading backups (copied events)."""

    def __init__(self) -> None:
        BACKUP_BASE_DIR.mkdir(exist_ok=True, parents=True)

    @staticmethod
    def event_backups(event_id: str) -> list[EventBackup]:
        backups: list[EventBackup] = []
        for version_dir in BACKUP_BASE_DIR.iterdir():
            if not version_dir.is_dir():
                continue
            backup = EventBackup(event_id, Version(version_dir.name))
            if backup.exists:
                backups.append(backup)
        return backups

    @staticmethod
    def version_backups(version: Version) -> list[EventBackup]:
        version_dir = BACKUP_BASE_DIR / version.public
        return [
            EventBackup(file.stem, version)
            for file in version_dir.glob(f'*.{Extension.BACKUP}')
        ]

    def versions(self, event_id: str | None = None) -> list[Version]:
        if not BACKUP_BASE_DIR.exists():
            return []
        if event_id:
            return [backup.version for backup in self.event_backups(event_id)]
        return [
            Version(version_dir.name)
            for version_dir in BACKUP_BASE_DIR.iterdir()
            if version_dir.is_dir()
        ]

    def latest_compatible_version(self, event_id: str | None = None) -> Version | None:
        compatible_versions = [
            version
            for version in self.versions(event_id)
            if version <= SHARLY_CHESS_VERSION
        ]
        if not compatible_versions:
            return None
        return max(compatible_versions)
