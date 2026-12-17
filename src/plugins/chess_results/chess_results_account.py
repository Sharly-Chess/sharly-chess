"""What Sharly-Chess.com keeps of the tournaments uploaded to Chess-Results.

The site hands out the creator IDs, so that no two owners share one, and keeps
the list of the tournaments each owner has uploaded, so that they can still be
reached after the event or the computer is gone. The tournaments themselves
are uploaded from here, as before.

An event is connected once, for an owner (the person who connects it, or one of
their organisers), and keeps the key the site gives back. The key acts for that
owner only, and only to upload: it is all the event needs afterwards, and no
account's sign-in is kept on the computer.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from collections.abc import Callable
from threading import Lock, Thread
from typing import Any, ClassVar

from common.logger import get_logger
from web.sharly_chess_account import (
    AccountRefusedError,
    AccountSiteUnreachableError,
    site_request,
)

logger = get_logger()

#: What a sign-in is asked for to connect an event.
SCOPE: str = 'chess-results:write'


@dataclass(frozen=True)
class CROwner:
    """A person or an organiser Chess-Results tournaments are uploaded for."""

    type: str
    id: str
    name: str
    creator_id: str | None = None
    #: The organiser's address on the site, to recognise the organiser of an
    #: event connected to it.
    slug: str | None = None

    @property
    def key(self) -> str:
        return f'{self.type}:{self.id}'

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> CROwner:
        creator_id = data.get('creator_id')
        return cls(
            type=data['type'],
            id=data['id'],
            name=data['name'],
            creator_id=str(creator_id) if creator_id else None,
            slug=data.get('slug'),
        )


@dataclass(frozen=True)
class CRConnection:
    """What the site gives back when an event is connected."""

    key: str
    owner: CROwner

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> CRConnection:
        return cls(
            key=data['key'],
            owner=CROwner.from_api(
                data['owner'] | {'creator_id': data.get('creator_id')}
            ),
        )


@dataclass(frozen=True)
class CRTournamentRecord:
    """A tournament uploaded to Chess-Results, as the site records it."""

    tnr: str
    creator_id: str
    name: str
    start_date: date | None = None
    end_date: date | None = None
    source_key: str | None = None

    def to_api(self) -> dict[str, Any]:
        return {
            'tnr': int(self.tnr),
            'creator_id': int(self.creator_id),
            'name': self.name[:160],
            'start_date': self.start_date.isoformat() if self.start_date else None,
            'end_date': self.end_date.isoformat() if self.end_date else None,
            'source_key': self.source_key,
        }


@dataclass(frozen=True)
class CRClaim:
    """What the site answers when asked about a tournament not yet uploaded.

    Either the tournament is already on Chess-Results (uploaded from another
    computer), or the site has reserved it for this computer, which then asks
    Chess-Results for a number and records it.
    """

    tnr: str | None
    creator_id: str | None
    reservation: str | None


@dataclass(frozen=True)
class CRRecordedTournament:
    """A tournament of the event's owner, as the site recorded it."""

    tnr: str
    creator_id: str
    name: str
    owner_type: str
    owner_name: str
    start_date: date | None = None

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> CRRecordedTournament:
        start = data.get('start_date')
        return cls(
            tnr=str(data['tnr']),
            creator_id=str(data['creator_id']),
            name=data['name'],
            owner_type=data['owner']['type'],
            owner_name=data['owner']['name'],
            start_date=date.fromisoformat(start) if start else None,
        )


class CRClaimConflictError(Exception):
    """Another computer is creating the same tournament on Chess-Results."""


class CRKeyRefusedError(AccountRefusedError):
    """The event's key is unknown to the site, or was revoked there: the event
    has to be connected again."""


#: How long the list of the owner's tournaments is shown before it is asked
#: for again.
_TOURNAMENTS_CACHE_TTL = timedelta(minutes=2)


def _key_request(
    key: str, method: str, path: str, json: dict[str, Any] | None = None
) -> dict[str, Any]:
    try:
        return site_request(method, '/api/chess-results' + path, key, json)
    except AccountRefusedError as e:
        if e.status_code == 401:
            raise CRKeyRefusedError(str(e), e.status_code, e.data) from e
        raise


class CRAccount:
    """The calls an event makes to the site, with its key or, to connect, with
    a sign-in held for the moment."""

    #: The tournaments of each key's owner, with when they were read.
    _tournaments_cache: ClassVar[
        dict[str, tuple[datetime, list[CRRecordedTournament]]]
    ] = {}
    #: When each list was last asked for, whether the site answered or not, so
    #: that a site that cannot be reached is not asked again at every page.
    _tournaments_asked_at: ClassVar[dict[str, datetime]] = {}
    _refresh_lock: ClassVar[Lock] = Lock()
    _refreshing: ClassVar[set[str]] = set()

    # -----------------------------------------------------------------------------
    # Connecting, with a sign-in
    # -----------------------------------------------------------------------------

    @staticmethod
    def owners(access_token: str) -> list[CROwner]:
        """The person signed in, and the organisers they may upload for."""
        data = site_request('GET', '/api/v1/chess-results/owners', access_token)
        return [CROwner.from_api(item) for item in data['data']]

    @staticmethod
    def connect(access_token: str, owner: CROwner, event_name: str) -> CRConnection:
        """Connects an event for an owner the person signed in may upload for."""
        data = site_request(
            'POST',
            '/api/v1/chess-results/connections',
            access_token,
            {
                'owner_type': owner.type,
                'owner_id': owner.id,
                'event_name': event_name[:160],
            },
        )
        return CRConnection.from_api(data['data'])

    # -----------------------------------------------------------------------------
    # Uploading, with the event's key
    # -----------------------------------------------------------------------------

    @classmethod
    def claim(
        cls,
        key: str,
        source_key: str,
        name: str,
        legacy_creator_id: str | None,
    ) -> CRClaim:
        """Asked before a tournament is created on Chess-Results.

        The ID this computer uploaded under before the site handed them out is
        offered, and is kept as the owner's when nobody has claimed it yet, so
        that their earlier tournaments stay under one ID.
        """
        body: dict[str, Any] = {'source_key': source_key, 'name': name[:160]}
        if legacy_creator_id and legacy_creator_id.isdigit():
            body['legacy_creator_id'] = int(legacy_creator_id)
        try:
            data = _key_request(key, 'POST', '/claim', body)['data']
        except AccountRefusedError as e:
            if e.status_code == 409:
                raise CRClaimConflictError(str(e)) from e
            raise
        cls.refresh_tournaments(key)
        return CRClaim(
            tnr=str(data['tnr']) if data.get('tnr') else None,
            creator_id=str(data['creator_id']) if data.get('creator_id') else None,
            reservation=data.get('reservation'),
        )

    @classmethod
    def record(
        cls,
        key: str,
        tournaments: list[CRTournamentRecord],
        reservation: str | None = None,
    ) -> set[str]:
        """Adds the tournaments to the owner's list, and returns the numbers
        left out because they belong to another owner."""
        body: dict[str, Any] = {
            'tournaments': [record.to_api() for record in tournaments],
        }
        if reservation:
            body['reservation'] = reservation
        result = _key_request(key, 'POST', '/tournaments', body)['data']
        cls.refresh_tournaments(key)
        return {str(tnr) for tnr in result.get('skippedTnrs', [])}

    @staticmethod
    def lookup(key: str, tnr: str) -> CRRecordedTournament | None:
        """The owner's tournament under this number, if the site knows it."""
        data = _key_request(key, 'POST', '/tournaments/lookup', {'tnr': int(tnr)})[
            'data'
        ]
        return CRRecordedTournament.from_api(data) if data else None

    @classmethod
    def tournaments(cls, key: str, refresh: bool = False) -> list[CRRecordedTournament]:
        """The tournaments of the key's owner.

        Kept for a couple of minutes, so that the pages showing who each
        tournament belongs to do not ask the site every time they are drawn.
        """
        cached = cls._tournaments_cache.get(key)
        if (
            not refresh
            and cached
            and datetime.now() - cached[0] < _TOURNAMENTS_CACHE_TTL
        ):
            return cached[1]
        cls._tournaments_asked_at[key] = datetime.now()
        data = _key_request(key, 'GET', '/tournaments')['data']
        tournaments = [CRRecordedTournament.from_api(item) for item in data]
        cls._tournaments_cache[key] = (datetime.now(), tournaments)
        return tournaments

    @classmethod
    def cached_tournaments_by_tnr(
        cls, key: str
    ) -> dict[str, CRRecordedTournament] | None:
        """The tournaments last read from the site, without asking it again;
        None when they have not been read."""
        cached = cls._tournaments_cache.get(key)
        if cached is None:
            return None
        return {tournament.tnr: tournament for tournament in cached[1]}

    @classmethod
    def refresh_tournaments_if_stale(
        cls, key: str, on_refreshed: Callable[[], None]
    ) -> None:
        """Reads the list again in the background once it is a couple of
        minutes old, so that a tournament recorded meanwhile from another
        computer shows its owner without the page waiting for the site.

        `on_refreshed` is called once the list has been read, to draw the page
        again.
        """
        asked_at = cls._tournaments_asked_at.get(key)
        if asked_at and datetime.now() - asked_at < _TOURNAMENTS_CACHE_TTL:
            return
        with cls._refresh_lock:
            if key in cls._refreshing:
                return
            cls._refreshing.add(key)
            cls._tournaments_asked_at[key] = datetime.now()

        def _refresh() -> None:
            try:
                cls.refresh_tournaments(key)
                on_refreshed()
            finally:
                cls._refreshing.discard(key)

        Thread(target=_refresh, daemon=True).start()

    @classmethod
    def refresh_tournaments(cls, key: str) -> None:
        """Reads the list again after it changed on the site, so that the pages
        drawn next show the change; forgets it when the site cannot be asked,
        so that nothing out of date is shown."""
        try:
            cls.tournaments(key, refresh=True)
        except (AccountSiteUnreachableError, AccountRefusedError) as e:
            logger.info('The tournaments could not be read again: %s', e)
            cls._tournaments_cache.pop(key, None)

    @classmethod
    def mark_deleted(cls, key: str, tnr: str) -> None:
        _key_request(key, 'POST', '/tournaments/deleted', {'tnr': int(tnr)})
        cls.refresh_tournaments(key)
