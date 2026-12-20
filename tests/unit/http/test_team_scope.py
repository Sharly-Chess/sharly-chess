"""The teams are acted on through the tournament they play in, which is the one
the rights are checked for."""

import pytest
from litestar.testing import TestClient

from database.sqlite.event.event_database import EventDatabase
from tests.test_config import TestUtils
from tests.unit.http.conftest import TEAM_EVENT_ID


@pytest.mark.unit
def test_a_team_is_only_acted_on_through_its_tournament(
    http: TestClient, team_round_robin: int
):
    other = TestUtils.create_tournament(
        TEAM_EVENT_ID, 'Other', overrides={'pairing': 'TEAM_ROUND_ROBIN_BERGER'}
    )
    with EventDatabase(TEAM_EVENT_ID) as database:
        team = database.load_stored_event().stored_teams[0]

    def toggle(tournament_id: int | None):
        return http.patch(
            f'/pairings/team-toggle-check-in/{TEAM_EVENT_ID}/{tournament_id}/1/{team.id}',
            follow_redirects=False,
        )

    assert toggle(other.id).headers['location'].endswith('/error/404')
    assert toggle(team_round_robin).status_code == 200
