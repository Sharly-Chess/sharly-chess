"""The PDF screens, over HTTP."""

import html
import json
import re
from collections.abc import Iterator
from io import BytesIO

import pytest
import requests
from litestar.testing import TestClient
from PIL import Image

from data.screens.live_layout import live_key, stop_live_layout
from data.screens.pdf import MAX_PDF_BYTES
from data.screens.screen import Screen
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredDisplayController
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.client import ApiClient
from tests.unit.http.events import EventUnderTest
from tests.unit.http.test_access_levels import assert_reaches
from tests.unit.pdf_documents import data_uri, pdf, protected_pdf
from web.controllers.admin import screen_admin_controller

pytestmark = pytest.mark.unit
EVENT = EventUnderTest(PUBLIC_EVENT_ID)
DOCUMENT = pdf((200, 100), (100, 200), (200, 100), (200, 100))
CREATE_URL = f'/screen-create/{PUBLIC_EVENT_ID}/pdf'


@pytest.fixture(autouse=True)
def event() -> Iterator[None]:
    EVENT.create(event={'public': True})
    yield
    EVENT.delete()


def the_screen() -> Screen:
    (screen,) = EVENT.load().basic_screens_by_id.values()
    return screen


def create_screen(
    api: ApiClient, public: bool = True, fields: dict[str, str] | None = None
) -> Screen:
    TestUtils.create_screen(
        api,
        PUBLIC_EVENT_ID,
        'Rules',
        ScreenType.PDF,
        {
            'pdf_upload': data_uri(DOCUMENT),
            'pdf_upload_name': r'C:\fakepath\rules.pdf',
            'public': 'on' if public else 'off',
        }
        | (fields or {}),
    )
    return the_screen()


def shown_at(client: TestClient, url: str) -> dict:
    response = client.get(url)
    assert response.status_code == 200
    match = re.search(r'data-slider="([^"]*)"', response.text)
    assert match, response.text
    return json.loads(html.unescape(match[1]))


def shown(client: TestClient, screen: Screen) -> dict:
    return shown_at(client, f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}')


def page_numbers(settings: dict) -> list[int]:
    return [int(url.partition('?')[0].rpartition('/')[2]) for url in settings['images']]


def test_a_screen_shows_the_pages_of_its_document(
    api: ApiClient, http: TestClient
) -> None:
    screen = create_screen(api)
    assert screen.stored_screen is not None
    assert screen.stored_screen.pdf_data == DOCUMENT
    assert screen.stored_screen.pdf_name == 'rules.pdf'
    settings = shown(http, screen)
    assert page_numbers(settings) == [1, 2, 3, 4]
    assert (settings['delay'], settings['transition']) == (15, 'fade')
    assert (settings['rows'], settings['columns']) == (1, 1)
    assert not settings['random'] and not settings['blurred']
    response = http.get(settings['images'][1])
    assert response.headers['content-type'] == 'image/jpeg'
    assert 'max-age' in response.headers['cache-control']
    width, height = Image.open(BytesIO(response.content)).size
    assert height == 2 * width
    assert 'rules.pdf' in http.get(f'/event/{PUBLIC_EVENT_ID}/screens').text


def test_only_the_pages_chosen_are_shown(api: ApiClient, http: TestClient) -> None:
    screen = create_screen(
        api,
        fields={
            'pdf_pages': '3-4, 1',
            'slider_delay': '7',
            'slider_rows': '1',
            'slider_columns': '2',
            'slider_transition': 'wipe',
            'background_color': '#102030',
        },
    )
    settings = shown(http, screen)
    assert page_numbers(settings) == [3, 4, 1]
    assert (settings['delay'], settings['transition']) == (7, 'wipe')
    assert (settings['rows'], settings['columns']) == (1, 2)
    assert settings['colors'] == ['#102030'] * 3
    other_page = http.get(
        settings['images'][0].replace('/3?', '/2?'), follow_redirects=False
    )
    assert other_page.headers['location'].endswith('/error/404')


@pytest.mark.parametrize(('pages', 'numbers'), [('-3', [1, 2, 3]), ('2-', [2, 3, 4])])
def test_a_range_may_be_open(
    api: ApiClient, http: TestClient, pages: str, numbers: list[int]
) -> None:
    screen = create_screen(api, fields={'pdf_pages': pages})
    assert page_numbers(shown(http, screen)) == numbers


def test_a_rotator_only_shows_the_first_page(
    api: ApiClient, http: TestClient, lan: TestClient
) -> None:
    screen = create_screen(
        api, public=False, fields={'pdf_pages': '2-4', 'slider_columns': '3'}
    )
    assert screen.allowed_in_rotators
    (url, *_others) = shown(http, screen)['images']
    assert_reaches(lan, url, False)
    rotator_id = TestUtils.create_rotator(
        api, PUBLIC_EVENT_ID, 'Hall', screen_ids=[screen.id]
    )
    EVENT.load()
    settings = shown_at(lan, f'/view/rotator/{PUBLIC_EVENT_ID}/{rotator_id}/0')
    assert page_numbers(settings) == [2]
    assert (settings['rows'], settings['columns']) == (1, 1)
    # A public rotator shows a private screen, its page included.
    assert_reaches(lan, url, True)


def test_a_channel_shows_the_pages_of_a_private_screen(
    api: ApiClient, http: TestClient, lan: TestClient
) -> None:
    screen = create_screen(api, public=False)
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        controller = database.add_stored_display_controller(
            StoredDisplayController(
                id=None, name='Hall', public=True, screen_id=screen.id
            )
        )
    EVENT.load()
    settings = shown_at(
        lan, f'/view/display-controller/{PUBLIC_EVENT_ID}/{controller.id}'
    )
    assert page_numbers(settings) == [1, 2, 3, 4]
    assert_reaches(lan, settings['images'][3], True)


def test_the_document_is_kept_unless_another_is_given(
    api: ApiClient, http: TestClient
) -> None:
    screen = create_screen(api)
    modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
    assert 'rules.pdf' in modal
    assert data_uri(DOCUMENT) not in modal
    url = f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}'
    http.patch(url, data={'name': 'Rules', 'pdf_pages': '2'})
    stored = the_screen().stored_screen
    assert stored is not None
    assert (stored.pdf_data, stored.pdf_name) == (DOCUMENT, 'rules.pdf')
    assert stored.pdf_pages == '2'

    http.post(
        f'/screen-clone/{PUBLIC_EVENT_ID}/{screen.id}', data={'name': 'Rules again'}
    )
    clones = [
        clone.stored_screen
        for clone in EVENT.load().basic_screens_by_id.values()
        if clone.id != screen.id
    ]
    assert [clone.pdf_data for clone in clones if clone] == [DOCUMENT]

    other = pdf((100, 100))
    # The pages chosen are checked against the new document.
    new_document = {'pdf_upload': data_uri(other), 'pdf_upload_name': 'other.pdf'}
    http.patch(url, data={'name': 'Rules', 'pdf_pages': '2'} | new_document)
    stored = EVENT.load().basic_screens_by_id[screen.id].stored_screen
    assert stored is not None and stored.pdf_data == DOCUMENT
    http.patch(url, data={'name': 'Rules', 'pdf_pages': ''} | new_document)
    stored = EVENT.load().basic_screens_by_id[screen.id].stored_screen
    assert stored is not None
    assert (stored.pdf_data, stored.pdf_name) == (other, 'other.pdf')


@pytest.mark.parametrize(
    'fields',
    [
        {},
        {'pdf_upload': data_uri(b'nope')},
        {'pdf_upload': 'nope'},
        {'pdf_upload': data_uri(protected_pdf())},
        {'pdf_upload': data_uri(DOCUMENT + b' ' * MAX_PDF_BYTES)},
        {'pdf_upload': data_uri(DOCUMENT), 'pdf_pages': '5'},
        {'pdf_upload': data_uri(DOCUMENT), 'pdf_pages': '5-'},
        {'pdf_upload': data_uri(DOCUMENT), 'pdf_pages': '-5'},
        {'pdf_upload': data_uri(DOCUMENT), 'pdf_pages': 'all'},
        {'pdf_url': 'nope'},
        {'pdf_url': 'file:///rules.pdf'},
    ],
)
def test_a_document_or_pages_refused(http: TestClient, fields: dict[str, str]) -> None:
    response = http.post(CREATE_URL, data={'name': 'Rules'} | fields)
    assert response.is_success
    assert 'is-invalid' in response.text
    assert not EVENT.load().basic_screens_by_id


@pytest.mark.parametrize(
    ('status', 'content', 'stored'),
    [(200, DOCUMENT, True), (200, b'<html>', False), (404, DOCUMENT, False)],
    ids=['document', 'web page', 'not found'],
)
def test_the_document_of_a_url_is_downloaded(
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    content: bytes,
    stored: bool,
) -> None:
    def answer(url: str) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response._content = content
        return response

    monkeypatch.setattr(screen_admin_controller, 'get_remote_file', answer)
    http.post(
        CREATE_URL,
        data={'name': 'Rules', 'pdf_url': 'https://club.example/a/r%C3%A8gles.pdf?x=1'},
    )
    screens = [
        screen.stored_screen for screen in EVENT.load().basic_screens_by_id.values()
    ]
    assert [(screen.pdf_data, screen.pdf_name) for screen in screens if screen] == (
        [(DOCUMENT, 'règles.pdf')] if stored else []
    )


def test_the_live_update_shows_the_settings(api: ApiClient, http: TestClient) -> None:
    screen = create_screen(api)
    url = f'/screen-live/{PUBLIC_EVENT_ID}/screen/{screen.uniq_id}'
    values = {
        'pdf_pages': '2-3',
        'slider_delay': '3',
        'slider_rows': '2',
        'slider_columns': '1',
        'slider_transition': 'zoom',
        'background_color': '#ffffff',
    }
    try:
        assert http.post(f'{url}/start', data=values).is_success
        settings = shown(http, screen)
        assert page_numbers(settings) == [2, 3]
        assert (settings['delay'], settings['rows']) == (3, 2)
        modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
        assert re.search(r'value="2-3"', modal)
        http.post(f'{url}/stop')
        assert page_numbers(shown(http, screen)) == [1, 2, 3, 4]
        http.post(f'{url}/start', data=values)
        http.post(f'{url}/save')
        stored = the_screen().stored_screen
        assert stored is not None
        assert (stored.pdf_pages, stored.slider_delay) == ('2-3', 3)
        assert stored.pdf_data == DOCUMENT
    finally:
        stop_live_layout(PUBLIC_EVENT_ID, live_key('screen', screen.uniq_id))
