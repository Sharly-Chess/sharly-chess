from dataclasses import dataclass

from data.loader import EventLoader
from data.tournament import Tournament
from database.sqlite.event.event_store import StoredScreen

PUBLIC_EVENT_ID = 'test-access-levels-public'
PRIVATE_EVENT_ID = 'test-access-levels-private'
TOURNAMENT_NAME = 'test-access-levels-tournament'
UNPAIRED_TOURNAMENT_NAME = 'test-access-levels-unpaired'
PASSWORD = 'test-password'


def record_an_illegal_move_on_the_second_board(
    event_id: str, tournament_id: int
) -> None:
    EventLoader.unload_event(event_id)
    event = EventLoader().load_event(event_id)
    tournament: Tournament = event.tournaments_by_id[tournament_id]
    tournament.set_for_round()
    board = sorted(tournament.get_round_boards(1), key=lambda one: one.index)[1]
    tournament.store_illegal_move(board.white_tournament_player)
    EventLoader.unload_event(event_id)


@dataclass
class Fixtures:
    public_screen: StoredScreen
    private_screen: StoredScreen
    check_in_screen: StoredScreen
    tournament_id: int
    unpaired_tournament_id: int
