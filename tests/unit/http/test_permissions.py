"""The actions an account may not perform, whatever the page offers."""

import pytest
from litestar.testing import TestClient

from data.access_levels.access_levels import DeputyChiefArbitrationAccessLevel
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import sign_in


URLENCODED = {'Content-Type': 'application/x-www-form-urlencoded'}


def forbidden(response) -> None:
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/403')


@pytest.mark.unit
@pytest.mark.parametrize(
    ('method', 'path'),
    [
        ('PATCH', '/locale-update/fr'),
        ('GET', '/fra-schools/search/{event}?fra_schools_search=x'),
        ('DELETE', '/fra-schools/delete-school/{event}/1'),
        ('GET', '/display-controller-modal/create/{event}'),
        ('POST', '/display-controller-create/{event}'),
        ('POST', '/screen-live/{event}/screen/{private_screen}/update'),
        ('POST', '/screen-live/{event}/screen/{private_screen}/save'),
        ('DELETE', '/delete-unpaired-players/{event}/{tournament}'),
        ('POST', '/distribute-players/{event}'),
    ],
)
def test_what_a_visitor_may_not_do(lan: TestClient, events, method: str, path: str):
    url = path.format(
        event=PUBLIC_EVENT_ID,
        tournament=events.tournament_id,
        private_screen=events.private_screen.uniq_id,
    )
    forbidden(lan.request(method, url, headers=URLENCODED, follow_redirects=False))


@pytest.mark.unit
def test_a_deputy_arbiter_does_not_distribute_the_players(
    http: TestClient, lan: TestClient, events
):
    sign_in(http, lan, [DeputyChiefArbitrationAccessLevel])
    forbidden(
        lan.post(
            f'/distribute-players/{PUBLIC_EVENT_ID}',
            data={'distribution_type': 'criteria'},
            follow_redirects=False,
        )
    )
