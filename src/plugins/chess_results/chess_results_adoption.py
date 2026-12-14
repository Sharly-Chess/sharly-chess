"""Adding the tournaments uploaded from this computer to an owner's list.

Tournaments uploaded before uploads were tied to Sharly-Chess.com carry on
uploading as they are. While someone is signed in to connect an event, the
other events of the computer with such tournaments are offered to be connected
too, each for the person or the organiser chosen for it, since an arbiter may
have uploaded for several organisers from the same computer. Each tournament
keeps the creator ID it was uploaded with, so that it can still be reached when
the event or the computer is gone.
"""

from dataclasses import dataclass
from logging import Logger

from common.logger import get_logger
from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from plugins.chess_results import PLUGIN_NAME
from data.event import Event
from plugins.chess_results.chess_results_account import CRAccount, CROwner
from plugins.chess_results.utils import (
    ChessResultsEventPluginData,
    ChessResultsTournamentPluginData,
    CRUtils,
)

logger: Logger = get_logger()


@dataclass(frozen=True)
class AdoptionEvent:
    """An event of this computer, not connected yet, with tournaments in no
    owner's list."""

    uniq_id: str
    name: str
    tournament_ids: tuple[int, ...]
    #: The organiser of the event on Sharly-Chess.com, when it is linked to it.
    linked_slug: str | None
    #: The owner chosen on the event, if any.
    owner_key: str | None

    def default_owner_key(self, owners: list[CROwner]) -> str | None:
        """The owner offered first: the event's organiser on Sharly-Chess.com,
        else the owner the event was last connected for, else the person
        signed in."""
        if self.linked_slug:
            for owner in owners:
                if owner.type == 'organizer' and owner.slug == self.linked_slug:
                    return owner.key
        if self.owner_key in {owner.key for owner in owners}:
            return self.owner_key
        return next((owner.key for owner in owners if owner.type == 'user'), None)


def _waiting_tournament_ids(stored_tournaments: list) -> tuple[int, ...]:
    waiting: list[int] = []
    for stored_tournament in stored_tournaments:
        plugin_data = ChessResultsTournamentPluginData.from_stored_value(
            stored_tournament.plugin_data.get(PLUGIN_NAME, {})
        )
        if (
            stored_tournament.id is not None
            and plugin_data.tnr
            and plugin_data.creator_id
            and not plugin_data.account_recorded
        ):
            waiting.append(stored_tournament.id)
    return tuple(waiting)


def adoption_events(except_event_uniq_id: str) -> list[AdoptionEvent]:
    events: list[AdoptionEvent] = []
    for event_uniq_id in EventLoader().event_uniq_ids:
        if event_uniq_id == except_event_uniq_id:
            continue
        try:
            with EventDatabase(event_uniq_id) as database:
                stored_event = database.load_stored_event()
        except Exception as e:
            logger.warning('Event [%s] could not be read: %s', event_uniq_id, e)
            continue
        tournament_ids = _waiting_tournament_ids(stored_event.stored_tournaments)
        if not tournament_ids:
            continue
        sce_data = stored_event.plugin_data.get('sce') or {}
        event_plugin_data = ChessResultsEventPluginData.from_stored_value(
            stored_event.plugin_data.get(PLUGIN_NAME) or {}
        )
        if event_plugin_data.upload_key:
            continue
        owner = event_plugin_data.owner
        events.append(
            AdoptionEvent(
                uniq_id=event_uniq_id,
                name=stored_event.name,
                tournament_ids=tournament_ids,
                linked_slug=(
                    sce_data.get('organiser_slug') if sce_data.get('id') else None
                ),
                owner_key=owner.key if owner else None,
            )
        )
    return events


def record_waiting(event: Event) -> int:
    """Adds the tournaments of a connected event uploaded before it was
    connected to its owner's list, and returns how many were added."""
    key = CRUtils.get_event_plugin_data(event).upload_key
    if not key:
        return 0
    tournaments = [
        tournament
        for tournament in event.tournaments
        if (plugin_data := CRUtils.get_tournament_plugin_data(tournament)).tnr
        and plugin_data.creator_id
        and not plugin_data.account_recorded
    ]
    if not tournaments:
        return 0
    skipped = CRAccount.record(
        key, [CRUtils.tournament_record(tournament) for tournament in tournaments]
    )
    added = 0
    for tournament in tournaments:
        plugin_data = CRUtils.get_tournament_plugin_data(tournament)
        if plugin_data.tnr in skipped:
            logger.warning(
                'Tournament %s belongs on Sharly-Chess.com to another owner than '
                'the event: it is not added to its list.',
                plugin_data.tnr,
            )
            continue
        plugin_data.account_recorded = True
        CRUtils.update_tournament_plugin_data(tournament, plugin_data)
        added += 1
    return added


def adopt(
    access_token: str, owner_by_event: dict[str, CROwner], except_event_uniq_id: str
) -> int:
    """Connects each event for the owner chosen for it, adds its tournaments
    to that owner's list, and returns how many were added.

    Each event is sent on its own, so that what was added is marked as such
    even when the site stops answering part of the way through.
    """
    added = 0
    loader = EventLoader()
    for adoption_event in adoption_events(except_event_uniq_id):
        owner = owner_by_event.get(adoption_event.uniq_id)
        if owner is None:
            continue
        event = loader.load_event(adoption_event.uniq_id)
        CRUtils.store_connection(
            event, CRAccount.connect(access_token, owner, event.name)
        )
        added += record_waiting(event)
    return added
