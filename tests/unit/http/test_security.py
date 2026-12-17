"""What a device of the network, or a file it sends, may not do."""

import pytest
from litestar.testing import TestClient

from tests.unit.http.access_level_fixtures import PRIVATE_EVENT_ID, PUBLIC_EVENT_ID


def forbidden(response) -> None:
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/403')


@pytest.mark.unit
@pytest.mark.parametrize('event_id', [PUBLIC_EVENT_ID, PRIVATE_EVENT_ID])
def test_a_visitor_cannot_export_an_event(lan: TestClient, events, event_id: str):
    forbidden(lan.get(f'/event-export/{event_id}', follow_redirects=False))


@pytest.mark.unit
def test_the_administrator_exports_an_event(http: TestClient, events):
    response = http.get(f'/event-export/{PUBLIC_EVENT_ID}')
    assert response.status_code == 200
    assert response.content.startswith(b'SQLite format 3')
