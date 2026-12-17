"""What a device of the network, or a file it sends, may not do."""

from pathlib import Path

import pytest
from litestar.testing import TestClient

from common.exception import InvalidFileNameException
from database.sqlite.event.event_database import EventDatabase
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


@pytest.mark.unit
def test_a_form_cannot_name_a_file_of_the_computer(
    http: TestClient, events, tmp_path: Path
):
    file = tmp_path / 'document.txt'
    file.write_text('kept')
    http.post(
        f'/ffe/upload-modal/upload-rules/{PUBLIC_EVENT_ID}',
        data={'rules_file': str(file)},
        files={'other': ('other.txt', b'', 'text/plain')},
    )
    assert file.read_text() == 'kept'


@pytest.mark.unit
@pytest.mark.parametrize(
    'event_id', ['../events/x', r'..\events\x', r'\\host\share\x', 'C:x']
)
def test_an_event_is_not_looked_for_in_another_folder(http: TestClient, event_id: str):
    with pytest.raises(InvalidFileNameException):
        EventDatabase.event_database_path(event_id)
    response = http.get(
        '/profile-modal', params={'event_uniq_id': event_id}, follow_redirects=False
    )
    assert response.headers['location'].endswith('/error/404')
    assert http.get('/').status_code == 200


@pytest.mark.unit
def test_an_archive_is_not_looked_for_in_another_folder(http: TestClient):
    response = http.delete(r'/delete-archive/..%5Cevents%5Cx', follow_redirects=False)
    assert response.headers['location'].endswith('/error/404')
