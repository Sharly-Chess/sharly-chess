"""Reordering tied players by hand, over HTTP."""

from collections.abc import Iterator

import pytest
from litestar.testing import TestClient

from data.loader import EventLoader
from data.tournament import Tournament
from tests.unit.http.events import EventUnderTest

EVENT_ID = 'test-manual-tie-breaks-http'
TOURNAMENT_NAME = 'test-manual-tie-breaks-http-tournament'

EVENT = EventUnderTest(EVENT_ID, TOURNAMENT_NAME)


@pytest.fixture(params=['tec-swiss', 'tec-swiss-unpaired'])
def tournament(request: pytest.FixtureRequest) -> Iterator[Tournament]:
    EVENT.create(json_file=request.param)
    yield EVENT.tournament()
    EVENT.delete()


@pytest.mark.unit
def test_reordering_without_showing_the_standings_first(
    http: TestClient, tournament: Tournament
):
    """The standings the update reorders are computed by the update
    itself, not left over from a page that showed them before."""
    EventLoader.unload_event(EVENT_ID)
    player_ids = [str(player.id) for player in tournament.tournament_players]
    response = http.patch(
        f'/manual-tiebreak/update/{EVENT_ID}/{tournament.id}',
        data={'player': player_ids},
    )
    # A server error redirects to the error page, which answers 200.
    assert response.status_code == 200
    assert not response.history, response.history
