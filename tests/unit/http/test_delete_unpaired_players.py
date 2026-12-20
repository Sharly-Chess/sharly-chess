"""Deleting the unpaired players of a tournament, over HTTP: the modal lists
them and asks for a confirmation, the deletion removes them."""

from collections.abc import Iterator

import pytest
from litestar.testing import TestClient

from database.sqlite.event.event_store import StoredPlayer
from data.tournament import Tournament
from tests.unit.http.events import EventUnderTest

EVENT_ID = 'test-delete-unpaired-players-http'
TOURNAMENT_NAME = 'test-delete-unpaired-players-http-tournament'

EVENT = EventUnderTest(EVENT_ID, TOURNAMENT_NAME)

LATECOMERS = ('LATECOMER', 'STRAGGLER')


@pytest.fixture
def tournament(http: TestClient) -> Iterator[Tournament]:
    """A tournament paired in round 1, two players added afterwards."""
    EVENT.create(json_file='tec-swiss-unpaired')
    tournament = EVENT.tournament()
    http.post(f'/pairings/generate/{EVENT_ID}/{tournament.id}/1')
    for last_name in LATECOMERS:
        event = EVENT.load()
        event.add_player(
            StoredPlayer(id=None, last_name=last_name),
            [event.tournaments_by_name[TOURNAMENT_NAME]],
        )
    yield EVENT.tournament()
    EVENT.delete()


def last_names(tournament: Tournament) -> set[str]:
    return {player.last_name for player in tournament.tournament_players}


@pytest.mark.unit
def test_the_modal_lists_the_unpaired_players_and_deletes_nothing(
    http: TestClient, tournament: Tournament
):
    player_count = len(tournament.tournament_players)

    response = http.get(
        f'/delete-unpaired-players-modal/{EVENT_ID}/{tournament.id}',
        headers={'HX-Request': 'true'},
    )

    assert response.status_code == 200
    assert all(last_name in response.text for last_name in LATECOMERS)
    assert 'ALYX' not in response.text
    assert len(EVENT.tournament().tournament_players) == player_count


@pytest.mark.unit
def test_the_confirmation_deletes_the_unpaired_players(
    http: TestClient, tournament: Tournament
):
    player_count = len(tournament.tournament_players)

    response = http.delete(
        f'/delete-unpaired-players/{EVENT_ID}/{tournament.id}',
        headers={'HX-Request': 'true'},
    )

    assert response.status_code == 200
    tournament = EVENT.tournament()
    assert len(tournament.tournament_players) == player_count - len(LATECOMERS)
    assert not last_names(tournament) & set(LATECOMERS)


@pytest.mark.unit
def test_the_deletion_is_no_longer_a_get(http: TestClient, tournament: Tournament):
    player_count = len(tournament.tournament_players)

    response = http.get(f'/delete-unpaired-players/{EVENT_ID}/{tournament.id}')

    assert response.status_code == 405
    assert len(EVENT.tournament().tournament_players) == player_count
