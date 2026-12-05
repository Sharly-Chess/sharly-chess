"""Adding the tournaments uploaded from this computer to an account.

Tournaments uploaded before uploads were tied to a Sharly-Chess.com account
carry on uploading as they are. Once someone signs in, they are offered to be
added to the list of a person or an organiser on the site, event by event,
since an arbiter may have uploaded for several organisers from the same
computer. Each tournament keeps the creator ID it was uploaded with, so that it
can still be reached when the event or the computer is gone.
"""

from dataclasses import dataclass
from logging import Logger

from common.logger import get_logger
from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from plugins.chess_results import PLUGIN_NAME
from plugins.chess_results.chess_results_account import CRAccount, CROwner
from plugins.chess_results.utils import (
    ChessResultsEventPluginData,
    ChessResultsTournamentPluginData,
    CRUtils,
)

logger: Logger = get_logger()


@dataclass(frozen=True)
class AdoptionEvent:
    """An event of this computer with tournaments in no account's list yet."""

    uniq_id: str
    name: str
    tournament_ids: tuple[int, ...]
    #: The organiser of the event on Sharly-Chess.com, when it is linked to it.
    linked_slug: str | None
    #: The owner chosen on the event, if any.
    owner_key: str | None

    def default_owner_key(self, owners: list[CROwner]) -> str | None:
        """The owner offered first: the event's organiser on Sharly-Chess.com,
        else the owner chosen on the event, else the person signed in."""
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


def adoption_events() -> list[AdoptionEvent]:
    events: list[AdoptionEvent] = []
    for event_uniq_id in EventLoader().event_uniq_ids:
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
        owner = ChessResultsEventPluginData.from_stored_value(
            stored_event.plugin_data.get(PLUGIN_NAME) or {}
        ).owner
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


def adoption_count() -> int:
    """The number of tournaments uploaded from this computer that are in no
    account's list yet."""
    return sum(len(event.tournament_ids) for event in adoption_events())


def adopt(owner_by_event: dict[str, CROwner]) -> int:
    """Adds the tournaments of each event to the list of the owner chosen for
    it, and returns how many were added.

    Each event is sent on its own, so that what was added is marked as such
    even when the site stops answering part of the way through.
    """
    added = 0
    loader = EventLoader()
    for adoption_event in adoption_events():
        owner = owner_by_event.get(adoption_event.uniq_id)
        if owner is None:
            continue
        event = loader.load_event(adoption_event.uniq_id)
        tournaments = [
            event.tournaments_by_id[tournament_id]
            for tournament_id in adoption_event.tournament_ids
            if tournament_id in event.tournaments_by_id
        ]
        if not tournaments:
            continue
        skipped = CRAccount.record(
            owner, [CRUtils.tournament_record(tournament) for tournament in tournaments]
        )
        for tournament in tournaments:
            plugin_data = CRUtils.get_tournament_plugin_data(tournament)
            if plugin_data.tnr in skipped:
                logger.warning(
                    'Tournament %s belongs on Sharly-Chess.com to an owner this '
                    'account may not act for: it is not added to %s.',
                    plugin_data.tnr,
                    owner.name,
                )
                continue
            plugin_data.account_recorded = True
            CRUtils.update_tournament_plugin_data(tournament, plugin_data)
            added += 1
    return added
