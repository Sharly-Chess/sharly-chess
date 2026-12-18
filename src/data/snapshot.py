"""Snapshots of the event databases.

A snapshot is a consistent, compacted copy of an event database, written by
`VACUUM INTO` on a read-only connection: the copy holds the committed state of
the event whatever a concurrent writer is doing, and the event is never locked
for it.

Snapshots live in one directory per event, and the file name carries what the
listing and the retention need of it, so neither has to open the databases:

    <snapshots dir>/<event uniq_id>/
        <timestamp>__<version>__<reason>[-<round>[-<tournament>]][__<comment>].scs

The comment is the one the user wrote when they asked for the backup, kept
escaped so that whatever they typed stays a name every filesystem accepts and
nothing on the way decodes further: it travels in a URL, and the databases are
opened through a `file:` URI, which would read a percent sign as an escape of
its own and look for a file that is not there — hence `~` and not `%`.

What a snapshot *holds* is read from the snapshot itself, not from its name —
see `read_snapshot_content`.
"""

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from errno import EACCES, ENOSPC
from pathlib import Path
from sqlite3 import connect
from string import ascii_letters, digits
from tempfile import TemporaryDirectory
from threading import Lock, get_ident
from typing import TYPE_CHECKING
from urllib.parse import unquote
from uuid import uuid4

from packaging.version import InvalidVersion, Version

from common import SHARLY_CHESS_VERSION, TEMPFILE_DIR
from common.exception import SharlyChessException
from common.i18n import _, pgettext
from common.logger import get_logger
from common.sharly_chess_config import SharlyChessConfig
from utils import Utils
from plugins.manager import plugin_manager
from utils.date_time import format_datetime
from utils.enum import EventOrigin, Extension, Result
from utils.file import child_path, sqlite_file_uri

if TYPE_CHECKING:
    from database.sqlite.event.event_store import StoredEvent

logger = get_logger()

#: Holds the snapshots of the events that have been deleted, under the stem of
#: their archive rather than their uniq_id: deleting an event twice archives it
#: under a suffixed name.
ARCHIVED_DIR_NAME = '.archived'

#: How long a temporary file is left alone before it counts as a leftover
#: rather than a snapshot still being written.
LEFTOVER_MIN_AGE = timedelta(hours=1)

_TIMESTAMP_FORMAT = '%Y%m%d-%H%M%S-%f'
_FIELD_SEPARATOR = '__'
_ROUND_SEPARATOR = '-'

#: The longest comment kept with a backup, in characters typed. Long enough to
#: tell two backups of a test apart, short enough to read in the panel.
COMMENT_MAX_LENGTH = 60

#: The longest the comment may be once escaped, which is the form that has to
#: fit in a file name: an accented character takes six characters there, and the
#: rest of the name, the folder it sits in and the limits of the filesystem all
#: come on top.
_ENCODED_COMMENT_MAX_LENGTH = 120

#: What a comment keeps as it is in a file name. Everything else is escaped,
#: including the space: the name travels in a URL and in the `file:` URI the
#: databases are opened through, and what either of them may read as something
#: else has no business in it.
_COMMENT_SAFE = frozenset(ascii_letters + digits + "-._,()'")

#: Introduces the two hexadecimal digits of an escaped byte. Not the percent
#: sign a URL would use: SQLite decodes the percent escapes of the `file:` URI
#: it opens a database with, and would look for a file whose name no longer
#: matches. `~` is left alone by both, and is escaped itself.
_COMMENT_ESCAPE = '~'


def encode_comment(comment: str) -> str:
    """The comment as it is written into the file name.

    Escaped, so that a comment holding a separator, a space, a path character
    or anything else a filesystem refuses still makes a legal name that is read
    back as it was typed, and shortened until it is short enough to be one.
    """
    text = ' '.join(comment.split())[:COMMENT_MAX_LENGTH]
    while text:
        encoded = ''.join(
            character
            if character in _COMMENT_SAFE
            else ''.join(
                f'{_COMMENT_ESCAPE}{byte:02X}' for byte in character.encode('utf-8')
            )
            for character in text
        )
        if len(encoded) <= _ENCODED_COMMENT_MAX_LENGTH:
            return encoded
        text = text[:-1]
    return ''


def decode_comment(field: str) -> str | None:
    """The comment a file name carries, None when it carries none.

    Read with `unquote`, the escapes being percent escapes under another sign:
    it leaves alone what does not follow one, so a name written by hand or by
    another version is read as far as it makes sense rather than refused.
    """
    comment = unquote(
        field.replace('%', '%25').replace(_COMMENT_ESCAPE, '%'), errors='replace'
    ).strip()
    return comment or None


class SnapshotReason(StrEnum):
    """Why a snapshot was taken.

    The value is a stable key written into the file name, never a translated
    string: the label is resolved when the snapshot is displayed.
    """

    AUTO = 'auto'
    MANUAL = 'manual'
    BEFORE_PAIRING = 'before_pairing'
    BEFORE_UNPAIRING = 'before_unpairing'
    BEFORE_NEXT_ROUND = 'before_next_round'
    BEFORE_PLAYERS_IMPORT = 'before_players_import'
    BEFORE_PLAYERS_DISTRIBUTION = 'before_players_distribution'
    BEFORE_RESULT_CHANGE = 'before_result_change'
    BEFORE_COLOUR_SWAP = 'before_colour_swap'
    BEFORE_BYE_CHANGE = 'before_bye_change'
    BEFORE_MANUAL_PAIRING = 'before_manual_pairing'
    BEFORE_RENUMBERING = 'before_renumbering'
    BEFORE_ROUNDS_CHANGE = 'before_rounds_change'
    BEFORE_TIE_BREAKS_CHANGE = 'before_tie_breaks_change'
    BEFORE_TOURNAMENT_DELETION = 'before_tournament_deletion'
    BEFORE_TEAM_DELETION = 'before_team_deletion'
    BEFORE_PLAYER_REPLACEMENT = 'before_player_replacement'
    BEFORE_RESTORE = 'before_restore'
    BEFORE_UPGRADE = 'before_upgrade'

    def label(
        self,
        round_: int | None = None,
        tournament: str | None = None,
        version: Version | None = None,
    ) -> str:
        """How the reason reads, naming the round, the tournament and the
        version it was about when they are known.

        "Before round 3 of Main was paired" tells the arbiter which snapshot
        they are looking at; "before a round was paired" does not, and a round
        on its own says nothing in an event holding several tournaments. Both
        are unknown for the steps taking a whole tournament at once and for the
        snapshots taken before this was recorded.
        """
        match self:
            case SnapshotReason.AUTO:
                return _('Automatic')
            case SnapshotReason.MANUAL:
                return pgettext('backup', 'Manual')
            case SnapshotReason.BEFORE_PAIRING:
                if round_ and tournament:
                    return _(
                        'Before round {round} of [{tournament}] was paired'
                    ).format(round=round_, tournament=tournament)
                if round_:
                    return _('Before round {round} was paired').format(round=round_)
                if tournament:
                    return _('Before [{tournament}] was paired').format(
                        tournament=tournament
                    )
                return _('Before the rounds were paired')
            case SnapshotReason.BEFORE_UNPAIRING:
                if round_ and tournament:
                    return _(
                        'Before round {round} of [{tournament}] was unpaired'
                    ).format(round=round_, tournament=tournament)
                if round_:
                    return _('Before round {round} was unpaired').format(round=round_)
                if tournament:
                    return _('Before [{tournament}] was unpaired').format(
                        tournament=tournament
                    )
                return _('Before the tournament was unpaired')
            case SnapshotReason.BEFORE_NEXT_ROUND:
                if round_ and tournament:
                    return _('Before [{tournament}] moved to round {round}').format(
                        round=round_, tournament=tournament
                    )
                if round_:
                    return _('Before moving to round {round}').format(round=round_)
                return _('Before moving to another round')
            case SnapshotReason.BEFORE_PLAYERS_IMPORT:
                if tournament:
                    return _('Before players were imported into [{tournament}]').format(
                        tournament=tournament
                    )
                return _('Before players were imported')
            case SnapshotReason.BEFORE_PLAYERS_DISTRIBUTION:
                # Players move between the tournaments, so this belongs to none
                # of them in particular.
                return _('Before players were distributed')
            case SnapshotReason.BEFORE_RESULT_CHANGE:
                if round_ and tournament:
                    return _(
                        'Before a result of round {round} of [{tournament}] was changed'
                    ).format(round=round_, tournament=tournament)
                if round_:
                    return _('Before a result of round {round} was changed').format(
                        round=round_
                    )
                return _('Before a result was changed')
            case SnapshotReason.BEFORE_COLOUR_SWAP:
                if round_ and tournament:
                    return _(
                        'Before the colours of a board of round {round} of '
                        '[{tournament}] were swapped'
                    ).format(round=round_, tournament=tournament)
                if round_:
                    return _(
                        'Before the colours of a board of round {round} were swapped'
                    ).format(round=round_)
                return _('Before the colours of a board were swapped')
            case SnapshotReason.BEFORE_BYE_CHANGE:
                if round_ and tournament:
                    return _(
                        'Before a bye of round {round} of [{tournament}] was changed'
                    ).format(round=round_, tournament=tournament)
                if round_:
                    return _('Before a bye of round {round} was changed').format(
                        round=round_
                    )
                return _('Before a bye was changed')
            case SnapshotReason.BEFORE_MANUAL_PAIRING:
                if round_ and tournament:
                    return _(
                        'Before round {round} of [{tournament}] was paired by hand'
                    ).format(round=round_, tournament=tournament)
                if round_:
                    return _('Before round {round} was paired by hand').format(
                        round=round_
                    )
                return _('Before the pairings were edited by hand')
            case SnapshotReason.BEFORE_RENUMBERING:
                if tournament:
                    return _(
                        'Before the players of [{tournament}] were renumbered'
                    ).format(tournament=tournament)
                return _('Before the players were renumbered')
            case SnapshotReason.BEFORE_ROUNDS_CHANGE:
                if tournament:
                    return _(
                        'Before the number of rounds of [{tournament}] was changed'
                    ).format(tournament=tournament)
                return _('Before the number of rounds was changed')
            case SnapshotReason.BEFORE_TIE_BREAKS_CHANGE:
                if tournament:
                    return _(
                        'Before the tie-breaks of [{tournament}] were changed'
                    ).format(tournament=tournament)
                return _('Before the tie-breaks were changed')
            case SnapshotReason.BEFORE_PLAYER_REPLACEMENT:
                if round_ and tournament:
                    return _(
                        'Before a player of [{tournament}] was replaced '
                        'from round {round}'
                    ).format(tournament=tournament, round=round_)
                if tournament:
                    return _('Before a player of [{tournament}] was replaced').format(
                        tournament=tournament
                    )
                return _('Before a player was replaced')
            case SnapshotReason.BEFORE_TOURNAMENT_DELETION:
                if tournament:
                    return _('Before [{tournament}] was deleted').format(
                        tournament=tournament
                    )
                return _('Before a tournament was deleted')
            case SnapshotReason.BEFORE_TEAM_DELETION:
                if tournament:
                    return _('Before a team of [{tournament}] was deleted').format(
                        tournament=tournament
                    )
                return _('Before a team was deleted')
            case SnapshotReason.BEFORE_RESTORE:
                return _('Before a restoration')
            case SnapshotReason.BEFORE_UPGRADE:
                if version:
                    # The snapshot is taken by the version doing the upgrading,
                    # so its own version is the one being upgraded to.
                    return _('Before upgrading to {version}').format(version=version)
                return _('Before an upgrade')
            case _:
                raise ValueError(f'{self=}')

    @property
    def tier(self) -> int:
        """How well the snapshot is protected from the retention, the lower the
        better. A tier never makes room for itself by removing a lower one."""
        match self:
            case SnapshotReason.BEFORE_RESTORE | SnapshotReason.BEFORE_UPGRADE:
                return 0
            case SnapshotReason.AUTO:
                return 2
            case _:
                return 1

    @property
    def is_milestone(self) -> bool:
        """Whether the snapshot was asked for — by a step of the event, or by
        the user — rather than caught from the changes as they paused.

        A milestone taken before a step holds the state that came before it:
        what a mistaken pairing or import is undone with is never the state it
        produced.
        """
        return self != SnapshotReason.AUTO


class SnapshotFailure(StrEnum):
    """What kind of failure a snapshot met, which decides what is done about
    it: a retry, a fallback, or a message to the user."""

    #: The target is momentarily unavailable (locked, being synchronised…).
    TRANSIENT = 'transient'
    #: No room left. The retention is worth running before giving up.
    DISK_FULL = 'disk_full'
    #: The target cannot be written to at all (gone, read-only, no rights).
    PERSISTENT = 'persistent'
    #: The event database itself cannot be read: the event is damaged, which is
    #: not a snapshot problem and must not be reported as one.
    SOURCE_UNREADABLE = 'source_unreadable'


class SnapshotException(SharlyChessException):
    """Error raised when a snapshot cannot be written."""

    def __init__(self, message: str, failure: SnapshotFailure):
        super().__init__(message)
        self.failure = failure


class RestoreException(SharlyChessException):
    """Error raised when a snapshot cannot be restored."""


_restore_lock = Lock()
#: The events being restored, against the thread doing the restoring.
_restoring: dict[str, int] = {}


@contextmanager
def _restoring_event(uniq_id: str) -> Iterator[None]:
    """Holds an event while its file is being replaced.

    Restoring swaps the database file, so a write that runs while it happens
    would land in the file being replaced and be lost without a word. The
    writes of the *other* threads are refused instead, for the moment the swap
    takes.

    The thread doing the restoring keeps its own access: it has to migrate the
    event it has just put in place, and a migration opens it for writing.
    """
    thread_id = get_ident()
    with _restore_lock:
        if uniq_id in _restoring:
            raise RestoreException(f'Event [{uniq_id}] is already being restored')
        _restoring[uniq_id] = thread_id
    try:
        yield
    finally:
        with _restore_lock:
            _restoring.pop(uniq_id, None)


def is_being_restored(uniq_id: str) -> bool:
    """Whether the file of an event is being replaced right now."""
    with _restore_lock:
        return uniq_id in _restoring


def is_restored_by_another_thread(uniq_id: str) -> bool:
    """Whether another thread is replacing the file of an event, which is what
    a write has to be refused for."""
    with _restore_lock:
        restoring_thread = _restoring.get(uniq_id)
    return restoring_thread is not None and restoring_thread != get_ident()


@dataclass(frozen=True)
class Snapshot:
    """A snapshot of an event database."""

    file: Path
    uniq_id: str
    taken_at: datetime
    version: Version
    #: None when the file name holds a reason this version does not know, which
    #: a more recent version of the application wrote.
    reason: SnapshotReason | None
    #: The round the step the snapshot precedes was about, when there is one.
    reason_round: int | None = None
    #: The tournament that step was about, when there is one. The id, resolved
    #: to a name from the snapshot's own content, so that it is the name the
    #: tournament had then and it can be read from a damaged event.
    reason_tournament_id: int | None = None
    #: What the user wrote when they asked for the backup, when they wrote
    #: something: it is what the backup reads as, in place of its reason.
    comment: str | None = None

    @classmethod
    def from_file(cls, file: Path, uniq_id: str) -> Snapshot | None:
        """Reads a snapshot from its file name, None if the name does not
        follow the convention."""
        # The comment is the last field and holds whatever the user typed,
        # percent-encoded — including the separator itself, which is why the
        # split stops once the fields before it have been taken.
        fields = file.stem.split(_FIELD_SEPARATOR, 3)
        if not 3 <= len(fields) <= 4:
            return None
        timestamp, version, reason = fields[:3]
        comment = decode_comment(fields[3]) if len(fields) == 4 else None
        try:
            taken_at = datetime.strptime(timestamp, _TIMESTAMP_FORMAT)
            parsed_version = Version(version)
        except ValueError, InvalidVersion:
            return None
        # What the step was about rides along with the reason, as
        # `before_pairing-3-7`: the round, then the tournament. The reasons
        # themselves never hold a dash, and a name written before either was
        # recorded simply carries fewer of them.
        reason_name, *details = reason.split(_ROUND_SEPARATOR)
        try:
            parsed_reason: SnapshotReason | None = SnapshotReason(reason_name)
        except ValueError:
            parsed_reason = None
        # The details are positional, so a step about a whole tournament holds
        # a zero where the round would be. Zero means unknown either way.
        numbers = [int(detail) if detail.isdigit() else 0 for detail in details]
        reason_round = (numbers[0] or None) if numbers else None
        reason_tournament_id = (numbers[1] or None) if len(numbers) > 1 else None
        return cls(
            file,
            uniq_id,
            taken_at,
            parsed_version,
            parsed_reason,
            reason_round,
            reason_tournament_id,
            comment,
        )

    @property
    def size(self) -> int:
        """Zero once the file is gone: the retention runs on its own thread and
        may have removed it between the listing and here."""
        try:
            return self.file.stat().st_size
        except OSError:
            return 0

    @property
    def taken_at_str(self) -> str:
        return format_datetime(self.taken_at)

    @property
    def tournaments(self) -> list[SnapshotTournament] | None:
        """The state of each tournament the snapshot holds, None when it could
        not be read.

        Restoring gives back the whole event, so what is worth showing is every
        tournament in it, not only the one whose change brought the snapshot
        about.
        """
        return read_snapshot_content(self.file)

    @property
    def tier(self) -> int:
        # An unknown reason is protected no better than an automatic snapshot:
        # the tiers exist to keep the steps of the event, and this version
        # cannot tell whether the snapshot marks one.
        return self.reason.tier if self.reason else SnapshotReason.AUTO.tier

    @property
    def is_milestone(self) -> bool:
        return self.reason.is_milestone if self.reason else False

    @property
    def reason_tournament(self) -> str | None:
        """The name the tournament the step was about had in this snapshot."""
        if self.reason_tournament_id is None:
            return None
        return next(
            (
                tournament.name
                for tournament in self.tournaments or []
                if tournament.id == self.reason_tournament_id
            ),
            None,
        )

    @property
    def reason_label(self) -> str:
        """Why the snapshot was taken, in the words of its reason."""
        if not self.reason:
            return _('Unknown')
        return self.reason.label(
            self.reason_round, self.reason_tournament, self.version
        )

    @property
    def label(self) -> str:
        """How the snapshot reads in the panel.

        A backup the user asked for and wrote a comment on reads as its
        reason and that comment: "Manual" is what every one of them would
        otherwise read as, and telling them apart is the whole point of asking
        for one. The comment is shown beside the reason rather than in place of
        it, a tooltip on it being something only a mouse would have opened.
        """
        return (
            pgettext('backup label', 'Manual ({reason})').format(reason=self.comment)
            if self.comment
            else self.reason_label
        )

    @property
    def stored_event(self) -> StoredEvent | None:
        """The event the backup holds, when it can be read as it stands."""
        from database.sqlite.event.event_database import EventDatabase

        try:
            with EventDatabase(file_path=self.file) as database:
                return database.load_stored_event()
        except Exception as e:
            logger.debug('Snapshot [%s] could not be read: %s', self.file.name, e)
            return None

    @property
    def is_restorable(self) -> bool:
        """Whether the snapshot can be restored into this version.

        A snapshot from an older version is migrated when it is restored, but
        one from a more recent version holds a schema this version does not
        know and could not be read back.
        """
        return self.version <= SHARLY_CHESS_VERSION

    def restore_in_place(self) -> Snapshot | None:
        """Replaces the event with this snapshot, keeping its uniq_id, and
        returns the snapshot taken of the state that was replaced.

        The uniq_id is what the screens, the input pages and the plugin
        configurations all point at, so a rollback keeps it: restoring under
        another one would leave a correct event nothing refers to.

        The state being replaced is snapshotted first, which is both what makes
        the rollback reversible and what the failure of a migration is undone
        with. Returns None when there was nothing left to snapshot, the event
        being damaged.
        """
        from data.loader import EventLoader
        from data.snapshot_worker import SnapshotScheduler
        from database.sqlite.event.event_database import EventDatabase

        if not self.is_restorable:
            raise RestoreException(
                f'Snapshot [{self.file.name}] was taken by version '
                f'{self.version}, more recent than this one '
                f'({SHARLY_CHESS_VERSION}), and cannot be restored.'
            )

        event_file = EventDatabase.event_database_path(self.uniq_id)
        with _restoring_event(self.uniq_id):
            previous = read_stored_event(self.uniq_id)
            replaced: Snapshot | None = None
            if event_file.is_file():
                try:
                    replaced = SnapshotScheduler.snapshot_now(
                        self.uniq_id, SnapshotReason.BEFORE_RESTORE
                    )
                except SnapshotException as e:
                    if e.failure != SnapshotFailure.SOURCE_UNREADABLE:
                        # Without a snapshot of what is about to be replaced
                        # there is no way back, so the restoration does not
                        # start. A damaged event is the exception: there is
                        # nothing to keep, and restoring is the way out.
                        raise RestoreException(
                            'The current state of the event could not be saved, '
                            f'so it has not been replaced: {e}'
                        ) from e
                    logger.warning(
                        'Event [%s] could not be snapshotted before being restored: %s',
                        self.uniq_id,
                        e,
                    )
            self._replace_event_file(event_file)
            EventLoader.unload_event(self.uniq_id)
            try:
                EventLoader.check_event_database(self.uniq_id)
            except SharlyChessException as e:
                logger.exception(
                    'Restoring event [%s] from [%s] failed',
                    self.uniq_id,
                    self.file.name,
                )
                if replaced:
                    replaced._replace_event_file(event_file)
                    EventLoader.unload_event(self.uniq_id)
                raise RestoreException(
                    f'Snapshot [{self.file.name}] could not be restored: {e}'
                ) from e
            self._carry_over_plugin_data(previous)
            self._record_restoration(self.uniq_id)
            EventLoader().load_event(self.uniq_id)
        logger.info(
            'Event [%s] restored from snapshot [%s]', self.uniq_id, self.file.name
        )
        self._publish_event_restored()
        return replaced

    def _carry_over_plugin_data(self, previous: StoredEvent | None) -> None:
        """Hands the plugins what the event held before it was replaced.

        A backup holds what they had recorded when it was taken, which is
        behind what they have since told the outside world. Whatever they fail
        to carry over, the event is restored all the same: the restoration is
        the way out of an event that cannot be read, and it is not given up
        for the bookkeeping of what it is connected to.
        """
        from database.sqlite.event.event_database import EventDatabase

        try:
            with EventDatabase(self.uniq_id, write=True) as database:
                plugin_manager.hook.on_event_restored(
                    event_database=database, previous_stored_event=previous
                )
        except Exception:
            logger.exception(
                'Event [%s] was restored, but what it is connected to could '
                'not be carried over',
                self.uniq_id,
            )

    def _record_restoration(self, uniq_id: str) -> None:
        """Journal the restoration in the event restored: the entries of
        what the backup does not hold are gone with it, and this one says
        why."""
        from data import journal
        from data.journal import JournalAction

        journal.record(
            uniq_id,
            JournalAction.SNAPSHOT_RESTORED,
            data={'snapshot': self.taken_at_str},
        )

    def restore_as_copy(self) -> str:
        """Restores the snapshot as a new event and returns its uniq_id.

        Leaves the event alone, for looking at a past state rather than
        rolling back to it.
        """
        from data.loader import EventLoader
        from database.sqlite.event.event_database import EventDatabase

        if not self.is_restorable:
            raise RestoreException(
                f'Snapshot [{self.file.name}] was taken by version '
                f'{self.version}, more recent than this one '
                f'({SHARLY_CHESS_VERSION}), and cannot be restored.'
            )

        uniq_id = EventLoader().get_unused_event_uniq_id(self.uniq_id)
        file = EventDatabase.event_database_path(uniq_id)
        shutil.copy(self.file, file)
        try:
            EventLoader.check_event_database(uniq_id)
            with EventDatabase(uniq_id, write=True) as database:
                # What an event is connected to belongs to the event, not to
                # its copies: a second event carrying the same connections
                # would send its own state to what the first one feeds.
                plugin_manager.hook.on_event_duplicated(event_database=database)
                database.set_origin(EventOrigin.RESTORED)
                self._record_restoration(uniq_id)
        except SharlyChessException as e:
            file.unlink(missing_ok=True)
            raise RestoreException(
                f'Snapshot [{self.file.name}] could not be restored: {e}'
            ) from e
        logger.info('Snapshot [%s] restored as event [%s]', self.file.name, uniq_id)
        return uniq_id

    def _replace_event_file(self, event_file: Path) -> None:
        """Puts this snapshot in place of the event's database file.

        The copy is written beside the event and renamed onto it, so that the
        file the rest of the application opens is either the whole of the old
        one or the whole of the new one.
        """
        temp_file = event_file.parent / f'.restoring-{uuid4().hex}.{Extension.EVENT_DB}'
        try:
            shutil.copy(self.file, temp_file)
            temp_file.replace(event_file)
        except OSError as e:
            temp_file.unlink(missing_ok=True)
            raise RestoreException(
                f'Snapshot [{self.file.name}] could not be put in place: {e}'
            ) from e

    def _publish_event_restored(self) -> None:
        from web.channels import channels_plugin, event_channel, notify_changes

        # The restored timestamps may be older than those they replace: the
        # screens are drawn again whatever they show.
        notify_changes(self.uniq_id, (), screens=True)
        # A restoration can happen before the channels plugin is initialized.
        if not channels_plugin or channels_plugin._pub_queue is None:
            return
        # The screens and the input pages listen for the results of the event
        # changing, which a restoration does wholesale.
        channels_plugin.publish(
            {
                'event': f'new-user-results|{self.uniq_id}',
                'data': '',
            },
            [event_channel(self.uniq_id)],
        )


@dataclass(frozen=True)
class SnapshotTournament:
    """The state one tournament was in when a snapshot was taken."""

    id: int | None
    name: str
    current_round: int | None
    rounds: int
    #: Boards of the current round holding a result, out of the boards paired.
    results: int
    boards: int

    #: Longest name shown in the state of a snapshot; beyond it the middle is
    #: taken out, and the whole name stays available as a tooltip.
    NAME_MAX_LENGTH = 28

    @property
    def has_results(self) -> bool:
        return self.boards > 0

    @property
    def short_name(self) -> str:
        return Utils.truncate_middle(self.name, self.NAME_MAX_LENGTH)

    @property
    def is_name_truncated(self) -> bool:
        return self.short_name != self.name


#: The state read out of the snapshots, by file. A snapshot file is written
#: once and never modified, so what is read from it can be kept for as long as
#: the application runs.
_content_cache: dict[Path, list[SnapshotTournament] | None] = {}
_content_lock = Lock()


def read_stored_event(uniq_id: str) -> StoredEvent | None:
    """The event as it stands, or None when it cannot be read — which is one
    of the reasons to restore a backup over it."""
    from database.sqlite.event.event_database import EventDatabase

    if not EventDatabase.event_database_path(uniq_id).is_file():
        return None
    try:
        with EventDatabase(uniq_id) as database:
            return database.load_stored_event()
    except Exception as e:
        logger.debug(
            'Event [%s] could not be read before being replaced: %s', uniq_id, e
        )
        return None


def read_snapshot_content(file: Path) -> list[SnapshotTournament] | None:
    """The tournaments a snapshot holds, None when it could not be read.

    Read from the snapshot itself rather than kept beside it: a snapshot is a
    whole event database, so what is listed is what restoring it would give
    back, and the two cannot come to disagree.

    A snapshot taken by an older version holds an older schema, which this
    version may not be able to read. That is reported as None — no state rather
    than a wrong one.
    """
    with _content_lock:
        if file in _content_cache:
            return _content_cache[file]
    content = _read_snapshot_content(file)
    with _content_lock:
        _content_cache[file] = content
    return content


def _read_snapshot_content(file: Path) -> list[SnapshotTournament] | None:
    """Reads the state of a snapshot, migrating a copy of it when its schema is
    older than this version.

    A snapshot taken before an upgrade holds the schema of the version being
    left behind, which is the one state this version cannot read as it stands —
    and it is also the state the user most wants to see. Restoring it migrates
    it, so the state is read the same way: off a migrated copy, the snapshot
    itself being left exactly as it was taken.
    """
    content = _read_event_content(file)
    if content is not None:
        return content
    return _read_migrated_event_content(file)


def _read_migrated_event_content(file: Path) -> list[SnapshotTournament] | None:
    """The state of a snapshot held in an older schema, read off a migrated
    copy in a temporary directory.

    The copy is what the migration is run on: a snapshot is never written to,
    and the event it belongs to is not touched either.
    """
    from database.sqlite.event.event_database import EventDatabase
    from database.sqlite.migration_database import MigrationDatabase

    with TemporaryDirectory(dir=TEMPFILE_DIR) as directory:
        copy = Path(directory) / f'{file.stem}.{Extension.EVENT_DB}'
        try:
            shutil.copy(file, copy)
            database = EventDatabase(
                file_path=copy,
                write=True,
                check_dirty_tournaments=False,
                snapshot_on_commit=False,
            )
            if not database.check_status():
                # The migration of an event also keeps a copy of it for the
                # developers and snapshots it beforehand, neither of which a
                # throwaway copy is worth.
                MigrationDatabase.upgrade(database)
        except Exception as e:
            # Whatever an older schema meets on its way up — a migration this
            # version no longer knows, a plugin it cannot resolve — is a
            # snapshot whose state is not shown, never a panel that fails.
            logger.warning(
                'Snapshot [%s] could not be migrated to be read: %s: %s',
                file.name,
                type(e).__name__,
                e,
            )
            return None
        return _read_event_content(copy)


def _read_event_content(file: Path) -> list[SnapshotTournament] | None:
    """Reads the state through the event itself rather than off its rows.

    The round a tournament is on is not simply the `current_round` column: it
    is null until the arbiter sets it by hand, and the pairing system fills it
    in — from the last paired round, or for a round-robin from the last round
    with played results. Reading the column alone reports a tournament in its
    third round as not started, and reproducing the fall-back in SQL would
    drift from the systems that decide it, so the state is asked of the event.
    Loading one costs a few milliseconds, which the cache pays once.
    """
    from data.event import Event
    from database.sqlite.event.event_database import EventDatabase

    try:
        with EventDatabase(file_path=file) as database:
            stored_event = database.load_stored_event()
        event = Event(stored_event)
        tournaments: list[SnapshotTournament] = []
        for tournament in sorted(event.tournaments, key=lambda t: t.name):
            current_round = tournament.current_round
            boards = tournament.get_round_boards(current_round) if current_round else []
            # A board with a hole on either side is a forfeit, not a result
            # still to come — the same count the pairings screen shows.
            pending = [
                board
                for board in boards
                if board.result == Result.NO_RESULT
                and board.stored_board.white_player_id is not None
                and board.stored_board.black_player_id is not None
            ]
            tournaments.append(
                SnapshotTournament(
                    id=tournament.id,
                    name=tournament.name,
                    current_round=current_round or None,
                    rounds=tournament.rounds,
                    results=len(boards) - len(pending),
                    boards=len(boards),
                )
            )
        return tournaments
    except (sqlite3.Error, SharlyChessException, KeyError, TypeError) as e:
        logger.debug(
            'Snapshot [%s] could not be read: %s: %s', file.name, type(e).__name__, e
        )
        return None


def holds_snapshots(directory: Path) -> bool:
    """Whether a directory holds snapshots, at any depth.

    The snapshots share the folder the user named with whatever else they keep
    there, so this is what tells our directories from theirs.
    """
    return any(directory.glob(f'**/*.{Extension.SNAPSHOT}'))


def snapshots_dir(uniq_id: str) -> Path:
    """The directory holding the snapshots of an event."""
    return child_path(SharlyChessConfig().snapshot_dir, uniq_id)


def archived_snapshots_dir(archive_stem: str) -> Path:
    """The directory holding the snapshots of a deleted event, named after its
    archive."""
    return child_path(
        SharlyChessConfig().snapshot_dir / ARCHIVED_DIR_NAME, archive_stem
    )


def archive_snapshots(uniq_id: str, archive_stem: str) -> None:
    """Follows a deleted event: its snapshots are set aside under the name of
    its archive.

    Deleting an event archives it and it can be brought back, so its snapshots
    are kept as well — deleting an event by mistake and restoring it is the
    very moment they are wanted.
    """
    from data.snapshot_worker import SnapshotScheduler

    SnapshotScheduler.forget(uniq_id)
    _move_snapshots(snapshots_dir(uniq_id), archived_snapshots_dir(archive_stem))


def move_snapshots_root(source: Path, destination: Path) -> bool:
    """Moves every snapshot to a new folder, when the setting changes.

    Returns whether they made it: a folder that cannot be moved out of is not
    worth refusing the new one for, the snapshots taken from then on go to it
    either way.
    """
    if not source.is_dir() or source == destination:
        return True
    if not _move_snapshots(source, destination):
        return False
    logger.info('Snapshots moved from [%s] to [%s]', source, destination)
    return True


def rename_snapshots(uniq_id: str, new_uniq_id: str) -> None:
    """Follows a renamed event: its snapshots are listed under its uniq_id, so
    they move with it."""
    from data.snapshot_worker import SnapshotScheduler

    SnapshotScheduler.forget(uniq_id)
    _move_snapshots(snapshots_dir(uniq_id), snapshots_dir(new_uniq_id))


def restore_archived_snapshots(archive_stem: str, uniq_id: str) -> None:
    """Follows an event brought back from its archive: its snapshots come back
    with it, under the uniq_id it has been given."""
    _move_snapshots(archived_snapshots_dir(archive_stem), snapshots_dir(uniq_id))


def delete_archived_snapshots(archive_stem: str) -> None:
    """Gives up the snapshots of an event whose archive has been deleted for
    good. The only place snapshots are removed for anything but the retention."""
    directory = archived_snapshots_dir(archive_stem)
    if not directory.is_dir():
        return
    shutil.rmtree(directory, ignore_errors=True)
    logger.info('Snapshots of the archive [%s] deleted', archive_stem)


def _move_snapshots(source: Path, destination: Path) -> bool:
    """Moves everything under `source` into `destination`, and says whether it
    made it.

    `shutil.move` rather than a rename: the folder the user chooses is very
    often on another disk — that is the point of choosing one — and a rename
    cannot cross filesystems, where this falls back to copying.

    The walk goes all the way down, and a directory is only removed once it
    holds nothing: the snapshots of the deleted events sit two levels deep,
    under `.archived/<archive>/`.

    Only the snapshots move, and only the directories holding them are walked:
    the folder is the user's, and what else they keep in it stays where it is.
    """
    if not source.is_dir():
        return True
    try:
        destination.mkdir(parents=True, exist_ok=True)
        for entry in sorted(source.iterdir()):
            target = destination / entry.name
            if entry.is_dir():
                if holds_snapshots(entry) and not _move_snapshots(entry, target):
                    return False
            elif entry.suffix == f'.{Extension.SNAPSHOT}':
                shutil.move(entry, target)
        if not any(source.iterdir()):
            # The snapshots are what the move is about; an emptied directory
            # that will not go (a synchronisation client or an antivirus
            # holding it open) is left where it is rather than reported as a
            # failure to move them.
            with suppress(OSError):
                source.rmdir()
    except OSError as e:
        logger.warning(
            'Snapshots could not be moved from [%s] to [%s]: %s',
            source,
            destination,
            e,
        )
        return False
    logger.debug('Snapshots moved from [%s] to [%s]', source, destination)
    return True


def snapshot_file(
    directory: Path,
    reason: SnapshotReason,
    round_: int | None = None,
    tournament_id: int | None = None,
    comment: str | None = None,
) -> Path:
    """The file a snapshot taken now for `reason` is written to."""
    timestamp = datetime.now().strftime(_TIMESTAMP_FORMAT)
    reason_field = reason.value
    if tournament_id:
        # Positional, so the round keeps its place even when it is unknown.
        reason_field = (
            f'{reason_field}{_ROUND_SEPARATOR}{round_ or 0}'
            f'{_ROUND_SEPARATOR}{tournament_id}'
        )
    elif round_:
        reason_field = f'{reason_field}{_ROUND_SEPARATOR}{round_}'
    fields = [timestamp, f'{SHARLY_CHESS_VERSION}', reason_field]
    # A comment made of nothing but spaces encodes to nothing and is left out:
    # the field only exists when there is something to read in it.
    encoded_comment = encode_comment(comment) if comment else ''
    if encoded_comment:
        fields.append(encoded_comment)
    return directory / f'{_FIELD_SEPARATOR.join(fields)}.{Extension.SNAPSHOT}'


def _source_failure(error: Exception) -> SnapshotFailure:
    """Classifies a failure met while reading the event database."""
    if isinstance(error, sqlite3.OperationalError):
        # `unable to open database file` also lands here when the file is gone,
        # which the caller checks for before opening it.
        return SnapshotFailure.TRANSIENT
    if isinstance(error, sqlite3.DatabaseError):
        return SnapshotFailure.SOURCE_UNREADABLE
    return SnapshotFailure.PERSISTENT


def _target_failure(error: Exception) -> SnapshotFailure:
    """Classifies a failure met while writing the snapshot."""
    if isinstance(error, OSError) and not isinstance(error, sqlite3.Error):
        if error.errno == ENOSPC:
            return SnapshotFailure.DISK_FULL
        if error.errno == EACCES or isinstance(error, PermissionError):
            # A file synchronisation client holding the file for a moment is
            # the usual cause, and it is worth retrying.
            return SnapshotFailure.TRANSIENT
        return SnapshotFailure.PERSISTENT
    message = f'{error}'.lower()
    if 'full' in message:
        return SnapshotFailure.DISK_FULL
    if 'locked' in message or 'busy' in message:
        return SnapshotFailure.TRANSIENT
    if isinstance(error, sqlite3.OperationalError):
        # `unable to open database file`, `attempt to write a readonly
        # database`, `disk I/O error`: the target is not usable as it is.
        return SnapshotFailure.PERSISTENT
    if isinstance(error, sqlite3.DatabaseError):
        # `VACUUM INTO` reads the whole source, so a database error raised
        # while it runs is the source being damaged, not the target.
        return SnapshotFailure.SOURCE_UNREADABLE
    return SnapshotFailure.PERSISTENT


def write_snapshot(
    uniq_id: str,
    reason: SnapshotReason,
    round_: int | None = None,
    tournament_id: int | None = None,
    comment: str | None = None,
) -> Snapshot:
    """Writes a snapshot of the event `uniq_id` and returns it.

    Raises a `SnapshotException` carrying the kind of failure met.
    """
    from database.sqlite.event.event_database import EventDatabase

    source = EventDatabase.event_database_path(uniq_id)
    if not source.is_file():
        raise SnapshotException(
            f'Event database [{source}] does not exist',
            SnapshotFailure.SOURCE_UNREADABLE,
        )

    directory = snapshots_dir(uniq_id)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise SnapshotException(
            f'Snapshot directory [{directory}] is not usable: {e}',
            _target_failure(e),
        ) from e

    try:
        database = connect(sqlite_file_uri(source, 'ro'), uri=True)
    except sqlite3.Error as e:
        raise SnapshotException(
            f'Event database [{source}] could not be read: {e}',
            _source_failure(e),
        ) from e

    # `VACUUM INTO` refuses to write over a file that exists, and the target
    # must sit in the destination directory for the rename below to stay on one
    # filesystem.
    temp_file = directory / f'.tmp-{uuid4().hex}.{Extension.SNAPSHOT}'
    try:
        database.execute('PRAGMA busy_timeout=5000')
        database.execute('VACUUM INTO ?', (f'{temp_file}',))
    except (sqlite3.Error, OSError) as e:
        temp_file.unlink(missing_ok=True)
        raise SnapshotException(
            f'Snapshot of event [{uniq_id}] failed: {e}',
            _target_failure(e),
        ) from e
    finally:
        database.close()

    file = snapshot_file(directory, reason, round_, tournament_id, comment)
    try:
        temp_file.replace(file)
    except OSError as e:
        temp_file.unlink(missing_ok=True)
        raise SnapshotException(
            f'Snapshot of event [{uniq_id}] could not be renamed to [{file}]: {e}',
            _target_failure(e),
        ) from e

    snapshot = Snapshot.from_file(file, uniq_id)
    assert snapshot is not None
    logger.info(
        'Snapshot of event [%s] written to [%s] (%s bytes)',
        uniq_id,
        file.name,
        snapshot.size,
    )
    return snapshot


def snapshots_to_prune(
    snapshots: list[Snapshot],
    keep_milestones: int,
    keep_auto: int,
    max_age: timedelta | None = None,
    now: datetime | None = None,
) -> list[Snapshot]:
    """Which of the snapshots of one event the retention gives up.

    `snapshots` comes in with the most recent first, as the loader lists them.

    The reasons are ranked, and a snapshot never makes room for itself by
    giving up a better ranked one: pairing a round and then entering fifty
    results gives up the older result snapshots, never the pairing.

    The automatic snapshots are counted over the whole event rather than since
    its last step. Counting them per step would give up everything preceding a
    step, and a step is snapshotted *before* it is known to be possible — a
    pairing the engine then refuses would take an hour of result snapshots
    with it.
    """
    now = now or datetime.now()
    if len(snapshots) <= 1:
        # The most recent snapshot of an event is the one that would be
        # restored, and it is kept whatever the settings say.
        return []
    newest, older = snapshots[0], snapshots[1:]
    pruned: list[Snapshot] = []

    milestones_kept = 0
    autos_kept = 0
    for snapshot in older:
        if snapshot.tier == 0:
            continue
        if snapshot.tier == 1:
            milestones_kept += 1
            if milestones_kept > keep_milestones:
                pruned.append(snapshot)
            continue
        autos_kept += 1
        if autos_kept > keep_auto:
            pruned.append(snapshot)

    if max_age is not None:
        # An event nobody has touched for a long time keeps its last steps and
        # nothing else.
        kept_milestones = [
            snapshot
            for snapshot in snapshots
            if snapshot.tier <= 1 and snapshot not in pruned
        ][:2]
        for snapshot in older:
            if snapshot in pruned or snapshot in kept_milestones:
                continue
            if now - snapshot.taken_at > max_age:
                pruned.append(snapshot)

    assert newest not in pruned
    return pruned


class SnapshotLoader:
    """Lists the snapshots of the events."""

    @staticmethod
    def snapshots(uniq_id: str) -> list[Snapshot]:
        """The snapshots of an event, the most recent first."""
        directory = snapshots_dir(uniq_id)
        if not directory.is_dir():
            return []
        snapshots: list[Snapshot] = [
            snapshot
            for file in directory.glob(f'*.{Extension.SNAPSHOT}')
            if (snapshot := Snapshot.from_file(file, uniq_id))
        ]
        return sorted(snapshots, key=lambda snapshot: snapshot.taken_at, reverse=True)

    @classmethod
    def snapshot(cls, uniq_id: str, name: str) -> Snapshot | None:
        """A snapshot of an event by file name, None if it does not exist."""
        directory = snapshots_dir(uniq_id)
        file = (directory / name).resolve()
        # `name` reaches this from a URL: a snapshot is only ever looked up in
        # the directory of its own event.
        if file.parent != directory.resolve() or not file.is_file():
            return None
        return Snapshot.from_file(file, uniq_id)

    @staticmethod
    def last_snapshot_at(uniq_id: str) -> datetime | None:
        """When the event was last snapshotted, None if it never was."""
        snapshots = SnapshotLoader.snapshots(uniq_id)
        return snapshots[0].taken_at if snapshots else None

    @staticmethod
    def snapshotted_event_ids() -> list[str]:
        """The events a snapshot directory exists for, deleted ones aside.

        A directory holding no snapshot is none of our business: the folder
        belongs to the user and may hold anything else.
        """
        root = SharlyChessConfig().snapshot_dir
        if not root.is_dir():
            return []
        return sorted(
            directory.name
            for directory in root.iterdir()
            if directory.is_dir()
            and directory.name != ARCHIVED_DIR_NAME
            and holds_snapshots(directory)
        )

    @staticmethod
    def archived_snapshot_directories() -> list[Path]:
        """The directories holding the snapshots of the deleted events."""
        root = SharlyChessConfig().snapshot_dir / ARCHIVED_DIR_NAME
        if not root.is_dir():
            return []
        return sorted(
            directory
            for directory in root.iterdir()
            if directory.is_dir() and holds_snapshots(directory)
        )

    @staticmethod
    def snapshots_in(directory: Path, uniq_id: str) -> list[Snapshot]:
        """The snapshots held in a directory, the most recent first."""
        if not directory.is_dir():
            return []
        snapshots: list[Snapshot] = [
            snapshot
            for file in directory.glob(f'*.{Extension.SNAPSHOT}')
            if (snapshot := Snapshot.from_file(file, uniq_id))
        ]
        return sorted(snapshots, key=lambda snapshot: snapshot.taken_at, reverse=True)


class SnapshotRetention:
    """Keeps the size of the snapshot directory in hand.

    Snapshots are driven by the changes and are on by default, so what they
    take up grows out of sight of the user: what follows is not optional.
    """

    @classmethod
    def apply_to_event(cls, uniq_id: str) -> None:
        """Applies the retention to one event, after it has been snapshotted."""
        config = SharlyChessConfig()
        cls._prune(
            snapshots_to_prune(
                SnapshotLoader.snapshots(uniq_id),
                keep_milestones=config.snapshot_keep_milestones,
                keep_auto=config.snapshot_keep_auto,
            )
        )

    @classmethod
    def sweep(cls) -> None:
        """Applies everything the retention covers, over all the events.

        Run at startup: what it takes care of beyond the per-event retention —
        the age, the leftovers, the total size — is not worth doing on every
        snapshot.
        """
        config = SharlyChessConfig()
        max_age = timedelta(days=config.snapshot_max_age_days)
        for uniq_id in SnapshotLoader.snapshotted_event_ids():
            cls._prune(
                snapshots_to_prune(
                    SnapshotLoader.snapshots(uniq_id),
                    keep_milestones=config.snapshot_keep_milestones,
                    keep_auto=config.snapshot_keep_auto,
                    max_age=max_age,
                )
            )
        for directory in SnapshotLoader.archived_snapshot_directories():
            cls._prune(
                snapshots_to_prune(
                    SnapshotLoader.snapshots_in(directory, directory.name),
                    keep_milestones=config.snapshot_keep_milestones,
                    keep_auto=config.snapshot_keep_auto,
                    max_age=max_age,
                )
            )
        cls._remove_leftovers()
        cls._remove_orphans()
        cls._remove_emptied_directories()
        cls._enforce_total_size()

    @classmethod
    def _prune(cls, snapshots: list[Snapshot]) -> None:
        for snapshot in snapshots:
            try:
                snapshot.file.unlink(missing_ok=True)
            except OSError as e:
                logger.warning(
                    'Snapshot [%s] could not be removed: %s', snapshot.file, e
                )
                continue
            with _content_lock:
                _content_cache.pop(snapshot.file, None)
            logger.debug('Snapshot [%s] removed by the retention', snapshot.file.name)

    @classmethod
    def _remove_leftovers(cls) -> None:
        """Removes the temporary files a snapshot interrupted halfway leaves.

        Only the ones old enough to be leftovers: a snapshot being written at
        this moment has a temporary file of its own, indistinguishable from a
        leftover by name, and removing it makes the snapshot fail as it is
        renamed into place. This runs on its own thread, so that is not a
        remote possibility.
        """
        root = SharlyChessConfig().snapshot_dir
        if not root.is_dir():
            return
        oldest_in_use = datetime.now() - LEFTOVER_MIN_AGE
        for file in root.glob(f'*/.tmp-*.{Extension.SNAPSHOT}'):
            try:
                written_at = datetime.fromtimestamp(file.stat().st_mtime)
            except OSError:
                continue
            if written_at > oldest_in_use:
                continue
            file.unlink(missing_ok=True)
            logger.debug('Leftover snapshot file [%s] removed', file.name)

    @classmethod
    def _remove_orphans(cls) -> None:
        """Removes the snapshots of the events that are neither there nor
        archived: their files have been taken away by hand."""
        from data.loader import ArchiveLoader
        from database.sqlite.event.event_database import EventDatabase

        for uniq_id in SnapshotLoader.snapshotted_event_ids():
            if EventDatabase.event_database_path(uniq_id).is_file():
                continue
            if ArchiveLoader.get_archive(uniq_id):
                continue
            directory = snapshots_dir(uniq_id)
            cls._prune(SnapshotLoader.snapshots(uniq_id))
            # Whatever else is in there is the user's, and stays.
            with suppress(OSError):
                directory.rmdir()
            logger.info(
                'Snapshots of the unknown event [%s] removed (%s)', uniq_id, directory
            )

    @classmethod
    def _remove_emptied_directories(cls) -> None:
        """Removes the directories of the events whose snapshots have gone.

        A directory is emptied when the event is archived or renamed, and
        removing it there can be refused — a synchronisation client or an
        antivirus holding it open — which is no reason to fail the move. The
        ones named after an event this installation knows are ours to take
        away later; the others belong to whoever put them in the folder.

        Only the ones left untouched for a while: a snapshot being written
        creates its directory before the copy lands in it, and taking that
        one away makes the snapshot fail.
        """
        from data.loader import ArchiveLoader
        from database.sqlite.event.event_database import EventDatabase

        root = SharlyChessConfig().snapshot_dir
        if not root.is_dir():
            return
        oldest_in_use = datetime.now() - LEFTOVER_MIN_AGE
        for directory in root.iterdir():
            if not directory.is_dir() or directory.name == ARCHIVED_DIR_NAME:
                continue
            if not (
                EventDatabase.event_database_path(directory.name).is_file()
                or ArchiveLoader.get_archive(directory.name)
            ):
                continue
            try:
                if any(directory.iterdir()):
                    continue
                if datetime.fromtimestamp(directory.stat().st_mtime) > oldest_in_use:
                    continue
                directory.rmdir()
            except OSError:
                continue
            logger.debug('Emptied snapshot directory [%s] removed', directory.name)

    @classmethod
    def _enforce_total_size(cls) -> None:
        """Brings the whole snapshot directory back under the size allowed,
        giving up the least well ranked and oldest snapshots first."""
        max_total_bytes = SharlyChessConfig().snapshot_max_total_mb * 1024 * 1024
        snapshots: list[Snapshot] = []
        newest_by_event: set[Path] = set()
        listings = [
            SnapshotLoader.snapshots(uniq_id)
            for uniq_id in SnapshotLoader.snapshotted_event_ids()
        ] + [
            # The deleted events count towards the size as well.
            SnapshotLoader.snapshots_in(directory, directory.name)
            for directory in SnapshotLoader.archived_snapshot_directories()
        ]
        for event_snapshots in listings:
            if event_snapshots:
                newest_by_event.add(event_snapshots[0].file)
            snapshots.extend(event_snapshots)
        total = sum(snapshot.size for snapshot in snapshots)
        if total <= max_total_bytes:
            return
        logger.info(
            'Snapshots take up %s bytes for %s allowed, applying the retention',
            total,
            max_total_bytes,
        )
        # The worst ranked first, and the oldest of those first: what is given
        # up is the automatic snapshots of the events left alone the longest.
        candidates = sorted(
            (
                snapshot
                for snapshot in snapshots
                if snapshot.file not in newest_by_event
            ),
            key=lambda snapshot: (-snapshot.tier, snapshot.taken_at),
        )
        for snapshot in candidates:
            if total <= max_total_bytes:
                return
            size = snapshot.size
            cls._prune([snapshot])
            total -= size
