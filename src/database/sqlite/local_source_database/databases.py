import atexit
from contextlib import suppress
import base64
import json
import shutil
import tempfile
import threading
import zipfile
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from math import floor
from pathlib import Path
from sqlite3 import connect, DatabaseError
from time import time
from typing import override, ClassVar

from packaging.version import Version
from requests import RequestException, Response, get, head

from common import (
    DEVEL_ENV,
    REQUEST_TIMEOUT,
    SHARLY_CHESS_VERSION,
    TEMPFILE_DIR,
    DATA_SOURCES_DIR,
    TEST_ENV,
)
from common.exception import SharlyChessException
from common.i18n import _, set_locale
from common.logger import get_logger
from common.network import NetworkMonitor
from common.sharly_chess_config import SharlyChessConfig
from database.sqlite.config.config_database import ConfigDatabase
from database.sqlite.config.config_store import StoredLocalSourceDatabase
from database.sqlite.event.event_store import StoredPlayer
from utils.types import RatingOrigin
from database.sqlite.local_source_database.actions import (
    OutdatedAction,
    NotifOutdatedAction,
)
from database.sqlite.local_source_database.aes_ecb import AesEcb
from database.sqlite.local_source_database.delays import (
    OutdatedDelay,
    DisabledOutdatedDelay,
)
from database.sqlite.sqlite_database import SQLiteDatabase
from utils import Utils
from utils.entity import IdentifiableEntity
from utils.enum import Extension
from web.channels import channels_plugin

logger = get_logger()


class FileCredentials:
    def __init__(
        self,
        file: Path,
    ):
        """Reads credentials from the given file, raises SharlyChessException on error."""
        self.password: str
        try:
            with open(file) as f:
                (self.password,) = json.loads(
                    base64.b64decode(f.read().encode('ascii')).decode('ascii')
                )
        except FileNotFoundError as e:
            if DEVEL_ENV:
                raise SharlyChessException(
                    f'Could not read file credentials [{file}] ({e}), '
                    'please run generate_xxx_credentials.py.'
                ) from e
            raise SharlyChessException('Could not read file credentials.') from None

    @staticmethod
    def dump(
        credentials_file: Path,
        password: str,
    ) -> None:
        """Dumps credentials to the given file.
        The credentials can be read by `creds = FileCredentials(file)`."""
        credentials_file.parent.mkdir(exist_ok=True, parents=True)
        with open(credentials_file, 'w') as f:
            f.write(
                base64.b64encode(json.dumps((password,)).encode('ascii')).decode(
                    'ascii'
                )
            )


class DatabaseLoaderProgress:
    """A utility class to display the progress of database operations."""

    def __init__(
        self,
        log_prefix: str,
        total_count: int,
        delay: int = 10,
    ):
        self.log_prefix = log_prefix
        self.total_count = total_count
        assert self.total_count > 0
        self.delay: int = delay
        assert self.delay > 0
        self.start_time: float = time()
        self.last_message_time: float = self.start_time
        self.last_message_count: int = 0

    def log(
        self,
        count: int,
    ) -> None:
        now: float = time()
        if now - self.last_message_time < self.delay:
            return
        remaining_count: int = self.total_count - count
        items_per_second: float = (
            (count - self.last_message_count) / (now - self.last_message_time)
            + count / (now - self.start_time)
        ) / 2
        eta: int = floor(remaining_count / items_per_second)
        logger.info(
            self.log_prefix + '%d%% ETA: %02d:%02d',
            floor(count / self.total_count * 100),
            eta // 60,
            eta % 60,
        )
        self.last_message_count = count
        self.last_message_time = now


class LocalSourceDatabase(SQLiteDatabase, IdentifiableEntity, ABC):
    """Represents the local databases used as data sources.
    These databases are downloaded and stored locally as SQLite databases.
    They can be periodically updated, or notify the user when outdated."""

    UPDATE_TIMEOUT = 10
    #: Some federations' sites refuse the default agent of the HTTP library.
    _HEADERS: ClassVar[dict[str, str]] = {
        'User-Agent': f'SharlyChess/{SHARLY_CHESS_VERSION}'
    }

    #: The federation whose events activate the database, None for a
    #: database activated another way.
    federation: ClassVar[str | None] = None

    is_updating: bool = False
    update_status: bool | None = None
    #: Whether the outcome of the ongoing update is told to the user, which
    #: only an update they asked for is.
    notify_update: bool = True
    max_update_time: datetime | None = None
    #: What the ongoing update is doing, shown next to its button.
    progress: str = ''
    _progress_published_at: float = 0.0
    _content_count: tuple[float, int] | None = None
    _stored_source_database: StoredLocalSourceDatabase | None = None
    previous_version_update_started: bool = False

    def __init__(self, write: bool = False):
        super().__init__(self.file_path(), write)
        self.stop_event = threading.Event()
        self.outdated_warning: bool = False
        if self.max_update_time and datetime.now() > self.max_update_time:
            logger.error(self.log_prefix + 'Update failed (timeout).')
            self.stop_update(False)

    @property
    def stored_source_database(self) -> StoredLocalSourceDatabase:
        cls = self.__class__
        if cls._stored_source_database is None:
            self._load_stored_source_database()
        assert cls._stored_source_database is not None
        return cls._stored_source_database

    def _load_stored_source_database(self) -> None:
        cls = self.__class__
        with ConfigDatabase() as database:
            cls._stored_source_database = database.load_stored_local_source_database(
                self.id
            )
        if not cls._stored_source_database:
            # A copy installed without a record is kept: `check` dates it
            # from the file
            self.update_stored_source_database(
                self.default_stored_database, exists=False
            )

    @classmethod
    def update_stored_source_database(
        cls,
        stored_source_database: StoredLocalSourceDatabase,
        exists: bool = True,
    ) -> None:
        with ConfigDatabase(write=True) as database:
            if exists:
                database.update_stored_local_source_database(stored_source_database)
            else:
                database.insert_stored_local_source_database(stored_source_database)
        cls._stored_source_database = stored_source_database

    @staticmethod
    @abstractmethod
    def version() -> Version:
        """The version of the database. Change to force an update."""
        # TODO (Molrn) Add matching GH releases versioning
        # to allow source structure changes (if ever required)

    @classmethod
    def file_path(cls) -> Path:
        id_ = cls.static_id()
        return DATA_SOURCES_DIR / id_ / f'{id_}-{cls.version()}.{Extension.SOURCE_DB}'

    @classmethod
    def previous_version_file_paths(cls) -> list[Path]:
        """The files of the previous versions of the database still installed."""
        id_ = cls.static_id()
        return [
            file
            for file in cls.file_path().parent.glob(f'{id_}-*.{Extension.SOURCE_DB}')
            if file != cls.file_path()
        ]

    @staticmethod
    def _legacy_dir() -> Path:
        """LEGACY: Dir of the SQlite file in versions < 5."""
        return Path('tmp')

    @classmethod
    def legacy_file_path(cls) -> Path:
        """LEGACY: Path to the SQlite file in versions < 5."""
        return cls._legacy_dir() / f'{cls.static_id()}.db'

    @property
    def legacy_min_recovery_version(self) -> Version | None:
        """LEGACY: Only used to recover < 5 versions.
        Increase the `version` property instead.
        If < version 5 databases can't be recovered, set to None."""
        return None

    @property
    def _schema(self) -> str:
        """SQL script creating the schema of the database."""
        # Default implementation - subclasses should override this if they don't use external generation
        raise NotImplementedError(
            'Subclass must implement _schema if _use_external_generator returns False'
        )

    @property
    @abstractmethod
    def _source_file_name(self) -> str:
        """Name of the file containing the sources."""

    @abstractmethod
    def _download_source_file(self, source_file_dir: Path) -> bool:
        """Download the source file to *source_file_dir*.
        Returns True if it succeeds and False if it fails."""

    @property
    def is_manual(self) -> bool:
        """Whether the source file cannot be downloaded by the application
        (a login is needed): the user gets it and installs it by hand."""
        return False

    @property
    def source_file_help(self) -> str:
        """Where the user gets the source file of a manual database."""
        return ''

    @property
    def source_file_accept(self) -> str | None:
        """The extensions of the source file the user can install, for the
        file input, or None if the database cannot be installed from a file."""
        return ''

    def _use_external_generator(self) -> bool:
        """Determines of the database in generated by an external tool.
        If not, the database structure will be created then populated."""
        # Default implementation - subclasses can override this
        return False

    def _generate_from_source_file(
        self, source_file_path: Path, tmp_file: Path
    ) -> bool:
        """Creates the database at *tmp_file* from *source_file_path*."""
        # Default implementation - subclasses should override this if they use external generation
        raise NotImplementedError(
            'Subclass must implement _generate_from_source_file if _use_external_generator returns True'
        )

    def _populate_from_source_file(
        self, source_file_path: Path, database: SQLiteDatabase
    ) -> bool:
        """Populate the database from the source file at *source_file_path*.
        Database matches the schema of `_schema`."""
        # Default implementation - subclasses should override this if they don't use external generation
        raise NotImplementedError(
            'Subclass must implement _populate_from_source_file if _use_external_generator returns False'
        )

    def _post_generation(self, tmp_file: Path) -> bool:
        """Perform post operations after the database has been populated."""
        # Default implementation - subclasses should override this if needed
        return True

    @classmethod
    @abstractmethod
    def _create_indexes(cls, database: SQLiteDatabase) -> None:
        """Create the indexes for the databases."""

    @property
    def outdate_delay(self) -> OutdatedDelay:
        from database.sqlite.local_source_database import OutdatedDelayManager

        return OutdatedDelayManager().get_object(
            self.stored_source_database.outdate_delay
        )

    @property
    def outdate_action(self) -> OutdatedAction:
        from database.sqlite.local_source_database import OutdatedActionManager

        return OutdatedActionManager().get_object(
            self.stored_source_database.outdate_action
        )

    @property
    def updated_at_timestamp(self) -> float | None:
        return self.stored_source_database.updated_at

    @property
    def updated_at(self) -> datetime | None:
        if self.updated_at_timestamp:
            return datetime.fromtimestamp(self.updated_at_timestamp)
        return None

    @property
    def is_outdated(self) -> bool:
        if not self.updated_at:
            return False
        return self.outdate_delay.is_expired(self.updated_at)

    @property
    def default_stored_database(self) -> StoredLocalSourceDatabase:
        return StoredLocalSourceDatabase(
            name=self.id,
            outdate_delay=DisabledOutdatedDelay.static_id(),
            outdate_action=NotifOutdatedAction.static_id(),
        )

    @property
    def sorts_first(self) -> bool:
        """Whether the database comes before the others whatever its name:
        the FIDE list is the one every event uses."""
        return False

    @property
    def sort_key(self) -> tuple[int, str]:
        return 0 if self.sorts_first else 1, self.name

    @property
    def log_prefix(self) -> str:
        return f'Database [{self.name}] - '

    # --------------------------------------------------------------------------
    # Activation
    # --------------------------------------------------------------------------

    @property
    def default_is_active(self) -> bool:
        """Whether the database is active until the user says otherwise."""
        return False

    @property
    def is_forced_active(self) -> bool:
        """Whether the database is active whatever the user says (a plugin
        needs it)."""
        return False

    @property
    def is_active_by_choice(self) -> bool:
        """Whether the database is active by the user's or a federation's
        choice, or by default: what gets it installed unasked, unlike a
        plugin's need for it."""
        stored_is_active = self.stored_source_database.is_active
        if stored_is_active is None:
            return self.default_is_active
        return stored_is_active

    @property
    def is_active(self) -> bool:
        return self.is_forced_active or self.is_active_by_choice

    def _set_is_active(self, is_active: bool) -> None:
        stored_source_database = self.stored_source_database
        stored_source_database.is_active = is_active
        self.update_stored_source_database(stored_source_database)

    def activate(self) -> None:
        """Offers the database in the application, installing it when
        possible."""
        self._set_is_active(True)
        self.install_if_missing(notify=True)

    def deactivate(self) -> None:
        """Withdraws the database from the application, deleting its file."""
        self._set_is_active(False)
        self.delete()

    def activate_for_federation(self, federation: str) -> None:
        """Activates the database of a federation the first time it is
        needed; a database the user has removed stays removed.

        The installation is left to the background check: this runs while
        the application starts, and nobody is waiting in front of a
        database they have not asked for."""
        if self.federation != federation:
            return
        if self.stored_source_database.is_active is not None:
            return
        self._set_is_active(True)

    def install_if_missing(self, notify: bool = False) -> None:
        """Installs an active database whose file is missing (never
        installed, or a failed installation). *notify* is True when the user
        asked for it and is waiting for the outcome."""
        if TEST_ENV or self.is_manual or not self.is_active_by_choice:
            return
        if self.is_updating:
            return
        if self.exists():
            return
        # Tested rather than taken from the monitor, which has not probed
        # anything yet when the application starts and assumes a connection.
        if not NetworkMonitor.connected(use_cached=False):
            logger.info(self.log_prefix + 'Not connected, installation postponed.')
            return
        self.update(notify=notify)

    @classmethod
    def publish_database_status_updated(cls) -> None:
        # The auto-update can start before the channels plugin is initialized,
        # so we check if it exists before trying to publish.
        if channels_plugin and channels_plugin._pub_queue is not None:
            channels_plugin.publish(
                {
                    'event': 'database-status-updated',
                    'data': '',
                },
                ['ws'],
            )
            channels_plugin.publish(
                {
                    'event': f'database-status-updated|{cls.static_id()}',
                    'data': '',
                },
                ['ws'],
            )

    def on_outdated(self) -> None:
        self.outdate_action.on_outdated(self)
        self.publish_database_status_updated()

    def _report_progress(self, message: str) -> None:
        """Tells what the update is doing, once a second at most on the
        screens."""
        cls = self.__class__
        cls.progress = message
        now = time()
        if now - cls._progress_published_at < 1:
            return
        cls._progress_published_at = now
        if NetworkMonitor.connected():
            self.publish_database_status_updated()

    # --------------------------------------------------------------------------
    # Contents
    # --------------------------------------------------------------------------

    @property
    def content_description(self) -> str:
        """What the installed database holds, e.g. its number of players."""
        return ''

    def _count_rows(self, table: str) -> int | None:
        """The rows of a table of the installed database, remembered until
        the file changes."""
        cls = self.__class__
        if not self.exists():
            return None
        modified_at = self.file.stat().st_mtime
        if cls._content_count is None or cls._content_count[0] != modified_at:
            try:
                with self:
                    self.execute(f'SELECT COUNT(*) AS `count` FROM `{table}`')
                    count = int(self.fetchone()['count'])
            except DatabaseError:
                return None
            cls._content_count = (modified_at, count)
        return cls._content_count[1]

    @property
    def updated_at_str(self) -> str:
        if self.is_updating:
            return _('Ongoing')
        if not self.updated_at:
            return ''

        days_since_update = (datetime.now() - self.updated_at).days
        match days_since_update:
            case 0:
                return _('Today')
            case 1:
                return _('Yesterday')
            case _:
                return _('{days} days ago').format(days=days_since_update)

    def stop_update(self, status: bool, notify: bool | None = None) -> None:
        """Ends the update, telling the user how it went when they asked for
        it. *notify* overrides that, for an outcome worth no message."""
        cls = self.__class__
        cls.is_updating = False
        if notify is None:
            notify = cls.notify_update
        cls.update_status = status if notify else None
        cls.max_update_time = None
        cls.progress = ''
        logger.debug(self.log_prefix + f'Update stopped with status {int(status)}')
        # Only push the SSE event if the server is connected, otherwise we enter a loop where the client gets the SSE event,
        # re-requests the updated badge, fails dues to the lack of internet, and so on.
        if NetworkMonitor.connected():
            self.publish_database_status_updated()

    @override
    def delete(self) -> None:
        super().delete()
        stored_source_database = self.default_stored_database
        stored_source_database.is_active = self.stored_source_database.is_active
        self.update_stored_source_database(stored_source_database)
        self.publish_database_status_updated()

    def check(self) -> bool:
        """Checks if the database exists and is up-to-date.
        If it exists and is outdated, execute the 'on_outdated' process.
        Returns True if the database is available after the call."""
        if not self.exists():
            if self.previous_version_file_paths():
                # The previous version is replaced once the current one is installed,
                # which is attempted once per run, then left to the user.
                if not self.previous_version_update_started and not self.is_updating:
                    self.__class__.previous_version_update_started = True
                    logger.info(
                        self.log_prefix + 'New version %s, updating…', self.version()
                    )
                    self.update()
                return False
            if self.updated_at:
                logger.error(
                    'Database [%s] unexpectedly not found at path [%s].',
                    self.name,
                    self.file,
                )
                self.delete()
            return False
        if not self.updated_at:
            # An interrupted update can leave the file in place without its
            # date, which would show no update ever and never expire.
            self.stored_source_database.updated_at = self.file.stat().st_mtime
            self.update_stored_source_database(self.stored_source_database)
        if self.is_outdated:
            self.outdate_action.on_outdated(self)
        return True

    def _source_published_at(self) -> datetime | None:
        """When the source published what it offers now, None when there
        is no way to tell."""
        return None

    def _source_changed_since(self, updated_at: datetime) -> bool | None:
        """Whether the source published something newer than the copy taken
        at *updated_at*, None when there is no way to tell and the update
        has to go ahead."""
        published_at = self._source_published_at()
        if published_at is None:
            return None
        return published_at.timestamp() > updated_at.timestamp()

    def is_behind_source(self) -> bool:
        """Whether the source offers a newer list than the installed copy,
        which asks the source (TEC Manual 3.9.5.11.f)."""
        updated_at = self.updated_at
        return (
            self.exists()
            and updated_at is not None
            and self._source_changed_since(updated_at) is True
        )

    def _source_last_modified(self, url: str) -> datetime | None:
        """The date the server gives for *url*, None when it gives none or
        cannot be reached."""
        try:
            response: Response = head(
                url,
                headers=self._HEADERS,
                allow_redirects=True,
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
        except RequestException as ex:
            logger.debug(self.log_prefix + 'Could not read [%s]: %s.', url, ex)
            return None
        last_modified = response.headers.get('Last-Modified')
        if not last_modified:
            return None
        try:
            return parsedate_to_datetime(last_modified)
        except TypeError, ValueError:
            logger.debug(
                self.log_prefix + 'Unreadable date [%s] for [%s].', last_modified, url
            )
            return None

    def _download_file(self, url: str, target: Path) -> bool:
        """Downloads *url* to *target*, returns False on failure."""
        logger.info(self.log_prefix + 'Downloading [%s]...', url)
        start = time()
        try:
            response: Response = get(
                url,
                headers=self._HEADERS,
                allow_redirects=True,
                timeout=60,
                stream=True,
            )
            if response.status_code != 200:
                logger.error(
                    self.log_prefix + 'Could not download [%s], error code [%d].',
                    url,
                    response.status_code,
                )
                return False
            total = int(response.headers.get('content-length', 0))
            logger.info(self.log_prefix + 'Receiving %.1f MB...', total / 1_048_576)
            received = 0
            with open(target, 'wb') as f:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    f.write(chunk)
                    received += len(chunk)
                    logger.debug(
                        self.log_prefix + 'Downloaded %d / %d bytes.', received, total
                    )
                    self._report_progress(
                        _('Downloading… {received} / {total} MB').format(
                            received=received // 1_048_576, total=total // 1_048_576
                        )
                        if total
                        else _('Downloading… {received} MB').format(
                            received=received // 1_048_576
                        )
                    )
        except (ConnectionError, OSError) as ex:
            logger.exception(
                self.log_prefix + 'Could not download [%s]: %s.',
                url,
                ex,
            )
            return False
        logger.info(
            self.log_prefix + 'Download complete (%.1f MB in %.1f s).',
            received / 1_048_576,
            time() - start,
        )
        return True

    def _fetch_page(self, url: str) -> str | None:
        """The text of a page of the federation's site, to find the link of
        a list published under a dated name; None on failure."""
        logger.info(self.log_prefix + 'Reading [%s]...', url)
        try:
            response: Response = get(
                url, headers=self._HEADERS, allow_redirects=True, timeout=60
            )
        except (ConnectionError, OSError) as ex:
            logger.exception(self.log_prefix + 'Could not read [%s]: %s.', url, ex)
            return None
        if response.status_code != 200:
            logger.error(
                self.log_prefix + 'Could not read [%s], error code [%d].',
                url,
                response.status_code,
            )
            return None
        return response.text

    def _download_and_unzip(self, url: str, source_file_dir: Path) -> bool:
        """Downloads the archive at *url* and extracts it in
        *source_file_dir*, returns False on failure."""
        zip_target = source_file_dir / 'download.zip'
        if not self._download_file(url, zip_target):
            return False
        try:
            with zipfile.ZipFile(zip_target, 'r') as zf:
                zf.extractall(source_file_dir)
        except (zipfile.BadZipFile, OSError) as ex:
            logger.exception(self.log_prefix + 'Could not extract [%s]: %s.', url, ex)
            return False
        finally:
            zip_target.unlink(missing_ok=True)
        return True

    def update(
        self,
        source_file: Path | None = None,
        notify: bool = True,
        force: bool = False,
    ) -> None:
        """Start a thread updating the database, from a source file the
        user provides (deleted once used) instead of a download when given.

        *notify* is False for an update the user did not ask for, whose
        failure belongs in the log rather than on their screen: a site that
        cannot be reached would otherwise report itself at every check.

        *force* rebuilds the database even when the source has published
        nothing newer than the installed copy."""
        self.__class__.notify_update = notify
        update_thread = threading.Thread(
            target=self._run_update, args=(source_file, force), daemon=True
        )
        update_thread.start()
        atexit.register(self._stop_background_thread, update_thread)

    def _run_update(self, source_file: Path | None = None, force: bool = False) -> None:
        """Runs the update, making sure that it ends however it goes: an
        exception reaching the thread would otherwise leave the database
        updating for good, with the window saying so."""
        try:
            self._update(source_file, force)
        except Exception as e:
            logger.exception(self.log_prefix + 'Update failed: %s.', e)
            self.stop_update(False)

    def _stop_background_thread(self, thread: threading.Thread) -> None:
        self.stop_event.set()
        thread.join()

    def _update(self, source_file: Path | None = None, force: bool = False) -> None:
        """Update the source database:
        1. Download the source file (or take the one the user provides)
        2. Create a temp database
        3. Populate the temp database from the source file
        4. Copy the temp file to the correct file location"""

        # Set the locale (called in a new thread)
        set_locale(SharlyChessConfig().locale)

        self.__class__.is_updating = True
        self.__class__.max_update_time = datetime.now() + timedelta(
            minutes=self.UPDATE_TIMEOUT
        )
        start = time()

        if source_file is None and not NetworkMonitor.connected():
            logger.warning(self.log_prefix + 'Not connected, impossible to update.')
            return self.stop_update(False)
        published_at = self._source_published_at() if source_file is None else None
        if (
            not force
            and published_at is not None
            and self.exists()
            and (copy_published_at := self.stored_source_database.published_at)
            is not None
            and published_at.timestamp() <= copy_published_at
        ):
            logger.info(self.log_prefix + 'Source unchanged, kept as it is.')
            self._mark_updated(published_at)
            # Nothing was rebuilt, so the user is not told that it was.
            return self.stop_update(True, notify=False)
        self.publish_database_status_updated()
        with tempfile.TemporaryDirectory(dir=TEMPFILE_DIR) as tmpdir:
            tmp_dir: Path = Path(tmpdir)
            if source_file is not None:
                logger.info(self.log_prefix + 'Installing [%s]…', source_file.name)
                try:
                    shutil.move(source_file, tmp_dir / self._source_file_name)
                    with suppress(OSError):
                        source_file.parent.rmdir()
                except OSError as e:
                    logger.exception(
                        self.log_prefix + 'Could not read [%s]: %s.', source_file, e
                    )
                    return self.stop_update(False)
            else:
                logger.info(self.log_prefix + 'Downloading source file…')
                if not self._download_source_file(tmp_dir):
                    return self.stop_update(False)
            if self.stop_event.is_set():
                return self.stop_update(False)
            logger.info(self.log_prefix + 'Storing data…')
            self._report_progress(_('Storing…'))
            tmp_file = tmp_dir / 'db.tmp'
            new_database = SQLiteDatabase(tmp_file, write=True)
            source_file_path: Path = tmp_dir / self._source_file_name

            try:
                success: bool
                if self._use_external_generator():
                    success = self._generate_from_source_file(
                        source_file_path, tmp_file
                    )
                else:
                    new_database._create(self._schema)
                    with SQLiteDatabase(tmp_file, True) as database:
                        success = self._populate_from_source_file(
                            source_file_path, database
                        )
                if not success:
                    return self.stop_update(False)
            except (DatabaseError, SharlyChessException) as ex:
                logger.exception(
                    self.log_prefix + 'Error while creating the database: %s.', ex
                )
                return self.stop_update(False)

            # Validate that the database file is actually a SQLite database before creating indexes
            try:
                # Test if we can open the database
                test_conn = connect(tmp_file)
                test_conn.execute('SELECT 1')  # Simple test query
                test_conn.close()
            except DatabaseError as e:
                logger.exception(
                    self.log_prefix
                    + 'Generated database file is not a valid SQLite database: %s.',
                    e,
                )
                self.file.unlink(missing_ok=True)
                return self.stop_update(False)

            try:
                if not self._post_generation(tmp_file):
                    return self.stop_update(False)
            except (DatabaseError, SharlyChessException) as e:
                logger.exception(
                    self.log_prefix + 'Could not perform post operations: %s.',
                    e,
                )
                return self.stop_update(False)

            try:
                logger.debug(self.log_prefix + 'Creating indices…')
                self._report_progress(_('Indexing…'))
                with SQLiteDatabase(tmp_file, True) as database:
                    self._create_indexes(database)
            except DatabaseError as e:
                logger.exception(
                    self.log_prefix + 'Could not create database indices: %s.',
                    e,
                )
                return self.stop_update(False)

            try:
                # Copy the new database to its proper location
                self.file.unlink(missing_ok=True)
                self.file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(tmp_file, self.file)
                logger.debug(self.log_prefix + f'file copied to [{self.file}].')
            except OSError as e:
                logger.exception(
                    self.log_prefix
                    + 'Could not copy generated database file to [%s]: %s.',
                    self.file,
                    e,
                )
                return self.stop_update(False)

        for previous_file in self.previous_version_file_paths():
            previous_file.unlink(missing_ok=True)
            logger.info(
                self.log_prefix + 'Previous version [%s] removed.', previous_file.name
            )
        self._mark_updated(published_at)
        logger.info(
            self.log_prefix + 'Database successfully updated in %.1f s.',
            time() - start,
        )
        return self.stop_update(True)

    def _mark_updated(self, published_at: datetime | None) -> None:
        """Records that the copy is the source's current state, so that the
        outdate delay runs again from now, and when the source published
        it."""
        self.stored_source_database.updated_at = time()
        self.stored_source_database.published_at = (
            published_at.timestamp() if published_at is not None else None
        )
        self.update_stored_source_database(self.stored_source_database)


class GitHubLocalSourceDatabase(LocalSourceDatabase, ABC):
    @classmethod
    @abstractmethod
    def credentials_file(cls) -> Path:
        pass

    @classmethod
    def dump_credentials(
        cls,
        password: str,
    ) -> None:
        FileCredentials.dump(
            cls.credentials_file(),
            password,
        )

    @classmethod
    @abstractmethod
    def github_tag(cls) -> str:
        pass

    def _download_from_github(
        self,
        source_file_dir: Path,
        remote_filename: str,
    ) -> bool:
        url: str = f'https://github.com/Sharly-Chess/databases/releases/download/{self.github_tag()}/{remote_filename}'
        return self._download_file(url, source_file_dir / remote_filename)

    def _download_zip_source_file(self, source_file_dir: Path) -> bool:
        zip_filename = self._source_file_name.replace('.db', '.zip')
        if not self._download_from_github(source_file_dir, zip_filename):
            return False
        zip_target: Path = source_file_dir / zip_filename
        credentials: FileCredentials = FileCredentials(self.credentials_file())
        logger.info(self.log_prefix + 'Extracting zip archive...')
        self._report_progress(_('Extracting…'))
        try:
            with zipfile.ZipFile(zip_target, 'r') as zf:
                zf.extractall(source_file_dir, pwd=credentials.password.encode())
        except Exception as ex:
            logger.exception(self.log_prefix + 'Could not extract zip archive: %s.', ex)
            return False
        finally:
            zip_target.unlink(missing_ok=True)
        logger.info(self.log_prefix + 'Extraction complete.')
        return True

    def _download_enc_source_file(self, source_file_dir: Path) -> bool:
        enc_filename = self._source_file_name.replace('.db', '.enc')
        if not self._download_from_github(source_file_dir, enc_filename):
            return False
        enc_target: Path = source_file_dir / enc_filename
        credentials: FileCredentials = FileCredentials(self.credentials_file())
        logger.info(self.log_prefix + 'Decrypting archive...')
        self._report_progress(_('Decrypting…'))
        try:
            AesEcb.decrypt_file(
                enc_target,
                source_file_dir / self._source_file_name,
                credentials.password,
            )
        except Exception as ex:
            logger.exception(self.log_prefix + 'Could not decrypt archive: %s.', ex)
            return False
        finally:
            enc_target.unlink(missing_ok=True)
        logger.info(self.log_prefix + 'Decryption complete.')
        return True

    def _use_external_generator(self) -> bool:
        return True

    def _generate_from_source_file(
        self, source_file_path: Path, tmp_file: Path
    ) -> bool:
        logger.info(self.log_prefix + 'Copying downloaded database to temp file...')
        self._report_progress(_('Installing…'))
        shutil.copy(source_file_path, tmp_file)
        logger.info(self.log_prefix + 'Copy done.')
        return True

    @classmethod
    def _create_indexes(cls, database: SQLiteDatabase) -> None:
        # Indices are created by GitHub.
        pass


class LocalSourcePlayerDatabase(LocalSourceDatabase, ABC):
    """Represents a local database that provides player search functionality."""

    @property
    def rating_source_id(self) -> str:
        """The source recorded against the ratings read from the list."""
        return self.id

    @property
    def rating_list_version(self) -> str | None:
        """The snapshot of the list the ratings are read from: the day the
        source published it where it tells, the day it was fetched
        otherwise."""
        published_at = self.stored_source_database.published_at
        if published_at is not None:
            return datetime.fromtimestamp(published_at).date().isoformat()
        if self.updated_at is None:
            return None
        return self.updated_at.date().isoformat()

    def rating_origin(self) -> RatingOrigin:
        return RatingOrigin(
            source=self.rating_source_id, version=self.rating_list_version
        )

    @property
    def content_description(self) -> str:
        count = self._count_rows('player')
        if count is None:
            return ''
        return _('{count} players').format(count=Utils.localized_number(count))

    def _report_players_stored(self, count: int) -> None:
        self._report_progress(
            _('{count} players stored…').format(count=Utils.localized_number(count))
        )

    @abstractmethod
    def search_player(
        self,
        string: str,
        federation: str,
        page: int = 0,
        limit: int | None = None,
        filters: dict | None = None,
    ) -> list[StoredPlayer]:
        """Search a player in the database.
        Returns maximum *limit* results (no limit if *limit* is None)."""

    @staticmethod
    def _name_rank(tokens: list[str], federation: str) -> tuple[str, list[str]]:
        """The number of points of a player of the `last_name`, `first_name`
        and `federation` columns for the words of a search, the lower the
        better, and its parameters."""
        # We build one CASE block that sorts best → worst
        order_clauses: list[str] = []
        params: list[str] = []
        for index, token in enumerate(tokens):
            # A word continuing the last name the previous words start ranks
            # as one starting it (LE HER for "le her"), the start of a later
            # word of the last name as a first name (LE HER for "her")
            starts: list[str] = [f'{token}%']
            if index:
                starts.append(f'{" ".join(tokens[: index + 1])}%')
            inner_starts: list[str] = [f'% {token}%'] if len(token) >= 3 else []
            start_matches = ' OR '.join(['last_name LIKE ?'] * len(starts))
            first_name_matches = ' OR '.join(
                ['first_name LIKE ?'] + ['last_name LIKE ?'] * len(inner_starts)
            )
            order_clauses.append(f"""
                CASE
                    WHEN ({start_matches}) AND federation = ? THEN 0
                    WHEN ({first_name_matches}) AND federation = ? THEN 1
                    WHEN (last_name LIKE ? OR first_name LIKE ?) THEN 2
                    WHEN federation = ? THEN 3
                    ELSE 4
                END
            """)

            # Params for this token in the same order
            params += [
                *starts,
                federation,
                f'{token}%',
                *inner_starts,
                federation,
                f'{token}%',
                f'{token}%',
                federation,
            ]
        return ' + '.join(order_clauses), params


class GitHubLocalSourcePlayerDatabase(
    GitHubLocalSourceDatabase, LocalSourcePlayerDatabase, ABC
):
    """A player database generated on GitHub."""
