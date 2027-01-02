"""The PDF documents shown by the image screens, over HTTP."""

import html
import json
import re
from collections.abc import Iterator
from io import BytesIO
from typing import Any

import pytest
import requests
from litestar.testing import TestClient
from PIL import Image

from data.screens.live_layout import live_key, stop_live_layout
from data.screens.pdf import MAX_PDF_BYTES
from data.screens.screen import Screen
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredDisplayController,
    StoredMenu,
    StoredMenuItem,
)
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
CREATE_URL = f'/screen-create/{PUBLIC_EVENT_ID}/image'
PREVIEW_URL = f'/screen-pdf-preview/{PUBLIC_EVENT_ID}'
ONE_PIXEL_PNG = (
    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4'
    '2mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=='
)
BUTTONS = 'id="slideshow-navigation"'


@pytest.fixture(autouse=True)
def event() -> Iterator[None]:
    EVENT.create(event={'public': True})
    yield
    EVENT.delete()


def the_screen() -> Screen:
    (screen,) = EVENT.load().basic_screens_by_id.values()
    return screen


def create_screen(
    api: ApiClient, public: bool = True, pages: str = '', **fields: str
) -> Screen:
    TestUtils.create_screen(
        api,
        PUBLIC_EVENT_ID,
        'Rules',
        ScreenType.IMAGE,
        {
            'background_image_upload': data_uri(DOCUMENT),
            'pdf_pages': pages,
            'public': 'on' if public else 'off',
        }
        | fields,
    )
    return the_screen()


def settings_at(client: TestClient, url: str) -> dict:
    """What the script of the screen is given at *url*, with whether buttons lead
    from one page to another."""
    response = client.get(url)
    assert response.status_code == 200
    match = re.search(r'data-slideshow="([^"]*)"', response.text)
    assert match, response.text
    # The document itself is not sent to the screens.
    assert 'application/pdf' not in response.text
    return json.loads(html.unescape(match[1])) | {'arrows': BUTTONS in response.text}


def shown_at(client: TestClient, url: str) -> tuple[list[str], bool]:
    """The pages shown at *url*, and whether arrows lead from one to another."""
    settings = settings_at(client, url)
    return settings['images'], settings['arrows']


def shown(client: TestClient, screen: Screen) -> tuple[list[str], bool]:
    return shown_at(client, f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}')


def numbers(pages: list[str]) -> list[int]:
    return [int(url.partition('?')[0].rpartition('/')[2]) for url in pages]


def test_the_arrows_lead_through_the_pages(api: ApiClient, http: TestClient) -> None:
    pages, arrows = shown(http, create_screen(api))
    assert (numbers(pages), arrows) == ([1, 2, 3, 4], True)
    response = http.get(pages[1])
    assert response.headers['content-type'] == 'image/jpeg'
    assert 'max-age' in response.headers['cache-control']
    width, height = Image.open(BytesIO(response.content)).size
    assert height == 2 * width
    # The card of the screen shows the first page.
    assert html.escape(pages[0]) in http.get(f'/event/{PUBLIC_EVENT_ID}/screens').text


@pytest.mark.parametrize(
    ('chosen', 'expected'),
    [('3-4, 1', [3, 4, 1]), ('-2, 4-', [1, 2, 4]), ('2', [2])],
)
def test_only_the_pages_chosen_are_shown(
    api: ApiClient, http: TestClient, chosen: str, expected: list[int]
) -> None:
    pages, arrows = shown(http, create_screen(api, pages=chosen))
    assert (numbers(pages), arrows) == (expected, len(expected) > 1)
    (other,) = {1, 2, 3, 4}.difference(expected, {1, 4}) or {3}
    if other not in expected:
        url = re.sub(r'/\d+\?', f'/{other}?', pages[0])
        response = http.get(url, follow_redirects=False)
        assert response.headers['location'].endswith('/error/404')


def test_several_pages_are_shown_at_a_time(api: ApiClient, http: TestClient) -> None:
    screen = create_screen(api, slideshow_rows='1', slideshow_columns='3')
    url = f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}'
    settings = settings_at(http, url)
    assert (settings['rows'], settings['columns']) == (1, 3)
    assert settings['arrows']
    # All the pages are shown: the arrows lead nowhere.
    http.patch(
        f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}',
        data={
            'name': 'Rules',
            'public': 'on',
            'background_image_upload': data_uri(DOCUMENT),
            'slideshow_rows': '2',
            'slideshow_columns': '2',
        },
    )
    EVENT.load()
    settings = settings_at(http, url)
    assert (settings['rows'], settings['columns']) == (2, 2)
    assert not settings['arrows']


def test_how_the_pages_follow_one_another(api: ApiClient, http: TestClient) -> None:
    def sequence() -> tuple[Any, ...]:
        settings = settings_at(http, url)
        names = 'delay', 'transition', 'columnsTransition', 'arrows'
        return tuple(settings[name] for name in names)

    # Only when asked to, by a column, unless told otherwise.
    screen = create_screen(api)
    url = f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}'
    assert sequence() == (0, 'slide', 'shift', True)
    fields = {
        'name': 'Rules',
        'public': 'on',
        'background_image_upload': data_uri(DOCUMENT),
        'slideshow_delay': '7',
        'slideshow_transition': 'zoom',
        'slideshow_columns_transition': 'replace',
    }
    update = f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}'
    http.patch(update, data=fields)
    EVENT.load()
    assert sequence() == (7, 'zoom', 'replace', False)
    modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
    assert 'Page sequence' in modal
    assert 'name="slideshow_random"' not in modal
    live = f'/screen-live/{PUBLIC_EVENT_ID}/screen/{screen.uniq_id}'
    values = {
        'slideshow_delay': '3',
        'slideshow_transition': 'none',
        'slideshow_columns_transition': 'shift',
        'slideshow_navigation': 'on',
    }
    try:
        assert http.post(f'{live}/start', data=values).is_success
        assert sequence() == (3, 'none', 'shift', True)
    finally:
        stop_live_layout(PUBLIC_EVENT_ID, live_key('screen', screen.uniq_id))
    # Those of an image are ready for a document.
    http.patch(update, data=fields | {'background_image_upload': ONE_PIXEL_PNG})
    stored = the_screen().stored_screen
    assert stored is not None
    assert (stored.slideshow_delay, stored.slideshow_transition) == (0, 'slide')
    assert stored.slideshow_navigation


@pytest.mark.parametrize(
    'wrong',
    [
        {'slideshow_delay': '-1'},
        {'slideshow_transition': 'nope'},
        {'slideshow_columns_transition': 'nope'},
    ],
)
def test_a_wrong_sequence_is_refused(http: TestClient, wrong: dict[str, str]) -> None:
    fields = {'name': 'Rules', 'background_image_upload': data_uri(DOCUMENT)}
    assert http.post(CREATE_URL, data=fields | wrong).is_success
    assert not EVENT.load().basic_screens_by_id


def test_the_background_of_the_pages(api: ApiClient, http: TestClient) -> None:
    screen = create_screen(api, slideshow_background='images')
    url = f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}'
    settings = settings_at(http, url)
    assert not settings['blurred']
    assert settings['colors'] == ['#FFFFFF'] * 4
    live = f'/screen-live/{PUBLIC_EVENT_ID}/screen/{screen.uniq_id}'
    values = {
        'slideshow_background': 'color',
        'background_color': '#102030',
        'slideshow_columns': '2',
    }
    try:
        assert http.post(f'{live}/start', data=values).is_success
        settings = settings_at(http, url)
        assert settings['colors'] == ['#102030'] * 4
        assert settings['columns'] == 2
        http.post(f'{live}/update', data={'slideshow_background': 'blur'})
        assert settings_at(http, url)['blurred']
    finally:
        stop_live_layout(PUBLIC_EVENT_ID, live_key('screen', screen.uniq_id))


@pytest.mark.parametrize(
    ('rows', 'columns', 'change', 'delay', 'duration'),
    [
        (1, 1, 'shift', 5, 20),
        (1, 2, 'shift', 5, 15),
        (1, 2, 'replace', 5, 10),
        (3, 1, 'shift', 5, 10),
        (1, 3, 'replace', 5, 10),
        # Nothing follows: the delay of the rotator.
        (2, 2, 'shift', 5, 0),
        (1, 2, 'shift', 0, 0),
    ],
)
def test_a_rotator_shows_all_the_pages(
    api: ApiClient,
    lan: TestClient,
    rows: int,
    columns: int,
    change: str,
    delay: int,
    duration: int,
) -> None:
    create_screen(
        api,
        slideshow_rows=str(rows),
        slideshow_columns=str(columns),
        slideshow_columns_transition=change,
        slideshow_delay=str(delay),
    )
    screen = the_screen()
    assert screen.pdf_duration == duration
    rotator_id = TestUtils.create_rotator(
        api, PUBLIC_EVENT_ID, 'Hall', {'delay': '7'}, screen_ids=[screen.id]
    )
    EVENT.load()
    url = f'/view/rotator/{PUBLIC_EVENT_ID}/{rotator_id}/0'
    settings = settings_at(lan, url)
    assert numbers(settings['images']) == [1, 2, 3, 4]
    assert (settings['rows'], settings['columns']) == (rows, columns)
    assert settings['once'] and settings['restart']
    assert not settings['arrows']
    # The refreshes leave the pages where they are.
    redrawn = lan.get(url, headers={'X-Sharly-Chess-Redraw': 'true'}).text
    assert '&#34;restart&#34;: false' in redrawn
    page = lan.get(url).text
    assert 'slideshow-pages-shown[' in page
    assert f'every {2 * duration + 7}s[' in page


def test_a_public_rotator_shows_the_pages_of_a_private_screen(
    api: ApiClient, http: TestClient, lan: TestClient
) -> None:
    screen = create_screen(api, public=False, pages='2-4')
    (url, *_others), _arrows = shown(http, screen)
    assert_reaches(lan, url, False)
    TestUtils.create_rotator(api, PUBLIC_EVENT_ID, 'Hall', screen_ids=[screen.id])
    EVENT.load()
    assert_reaches(lan, url, True)


def test_a_menu_and_a_channel_have_the_arrows(
    api: ApiClient, http: TestClient, lan: TestClient
) -> None:
    screen = create_screen(api)
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        controller = database.add_stored_display_controller(
            StoredDisplayController(
                id=None, name='Hall', public=True, screen_id=screen.id
            )
        )
        menu_id = database.add_stored_menu(
            StoredMenu(id=None, name='Menu', submenu_mode='dropdown')
        )
        database.add_stored_menu_item(
            StoredMenuItem(id=None, menu_id=menu_id, screen_id=screen.id)
        )
    EVENT.load()
    for url in (
        f'/view/display-controller/{PUBLIC_EVENT_ID}/{controller.id}',
        f'/view/menu/{PUBLIC_EVENT_ID}/{menu_id}',
    ):
        pages, arrows = shown_at(lan, url)
        assert (numbers(pages), arrows) == ([1, 2, 3, 4], True)
        assert_reaches(lan, pages[3], True)


@pytest.mark.parametrize(
    'fields',
    [
        {'background_image_upload': data_uri(b'nope')},
        {'background_image_upload': 'data:application/pdf;base64,??'},
        {'background_image_upload': data_uri(protected_pdf())},
        {'background_image_upload': data_uri(DOCUMENT + b' ' * MAX_PDF_BYTES)},
        {'background_image_upload': data_uri(DOCUMENT), 'pdf_pages': '5'},
        {'background_image_upload': data_uri(DOCUMENT), 'pdf_pages': '5-'},
        {'background_image_upload': data_uri(DOCUMENT), 'pdf_pages': 'all'},
        {'background_image_upload': data_uri(DOCUMENT), 'slideshow_rows': '11'},
    ],
    ids=['no PDF', 'unreadable', 'password', 'size', 'page', 'range', 'text', 'rows'],
)
def test_a_document_or_pages_refused(http: TestClient, fields: dict[str, str]) -> None:
    response = http.post(CREATE_URL, data={'name': 'Rules'} | fields)
    assert response.is_success
    assert 'invalid-feedback d-block' in response.text or 'is-invalid' in response.text
    assert not EVENT.load().basic_screens_by_id


def test_the_url_of_a_document_is_refused(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = requests.Response()
    answer.status_code = 200
    answer._content = DOCUMENT
    monkeypatch.setattr(screen_admin_controller, 'get_remote_file', lambda url: answer)
    response = http.post(
        CREATE_URL,
        data={'name': 'Rules', 'background_image': 'https://club.example/rules.pdf'},
    )
    assert 'is-invalid' in response.text
    assert not EVENT.load().basic_screens_by_id


def test_the_form_previews_the_document(http: TestClient) -> None:
    def preview(content: bytes, pages: str = '', **fields: str) -> dict[str, Any]:
        response = http.post(
            PREVIEW_URL,
            data={
                'background_image_upload': data_uri(content),
                'pdf_pages': pages,
            }
            | fields,
        )
        assert response.status_code == 200
        return response.json()

    shown_first = preview(DOCUMENT)
    assert shown_first['numbers'] == [1, 2, 3, 4]
    assert preview(DOCUMENT, '3, 1')['numbers'] == [3, 1]
    (first,) = shown_first['images']
    assert first['url'].startswith('data:image/jpeg;base64,')
    assert first['color'] == '#FFFFFF'
    assert '4' in shown_first['pages']
    assert preview(DOCUMENT, '2')['images'] != [first]
    assert preview(DOCUMENT, 'nope')['images'] == [first]
    grid = {'slideshow_rows': '2', 'slideshow_columns': '2'}
    assert len(preview(DOCUMENT, **grid)['images']) == 4
    assert len(preview(DOCUMENT, '2-', **grid)['images']) == 3
    assert preview(DOCUMENT, slideshow_rows='x')['images'] == [first]
    assert set(preview(b'nope')) == {'error'}
    assert set(preview(protected_pdf())) == {'error'}


def test_the_colour_is_read_from_the_page_shown(http: TestClient) -> None:
    response = http.post(
        f'/screen-image-color/{PUBLIC_EVENT_ID}',
        data={'background_image_upload': data_uri(DOCUMENT), 'pdf_pages': '2-'},
    )
    assert response.text.lower() == '#ffffff'


def test_a_document_is_replaced_by_an_image(api: ApiClient, http: TestClient) -> None:
    screen = create_screen(api, pages='2-3')
    url = f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}'
    http.patch(
        url,
        data={
            'name': 'Rules',
            'background_image_upload': ONE_PIXEL_PNG,
            'pdf_pages': '2-3',
        },
    )
    stored = the_screen().stored_screen
    assert stored is not None
    assert (stored.background_image, stored.pdf_pages) == (ONE_PIXEL_PNG, None)
    page = http.get(f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}').text
    assert ONE_PIXEL_PNG in html.unescape(page)
    assert BUTTONS not in page


def test_the_name_of_the_file_is_that_of_the_screen(
    api: ApiClient, http: TestClient
) -> None:
    screen = create_screen(api, background_image_name='Club rules')
    url = f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}'
    fields = {
        'background_image_upload': data_uri(DOCUMENT),
        'background_image_name': 'Club rules',
    }
    http.patch(url, data={'name': ''} | fields)
    assert the_screen().name == 'Club rules'
    modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
    assert re.search(r'name="background_image_name"\s+value="Club rules"', modal)
    # The name given is the one shown, and a URL has no file.
    http.patch(url, data={'name': 'Rules'} | fields)
    assert the_screen().name == 'Rules'
    http.patch(url, data=fields | {'name': '', 'background_image_upload': ''})
    http.patch(
        url,
        data={
            'name': '',
            'background_image_upload': ONE_PIXEL_PNG,
            'background_image_name': '',
        },
    )
    assert the_screen().name == 'Image'


def test_the_live_update_shows_the_pages(api: ApiClient, http: TestClient) -> None:
    screen = create_screen(api)
    url = f'/screen-live/{PUBLIC_EVENT_ID}/screen/{screen.uniq_id}'
    other = data_uri(pdf((100, 100), (100, 100)))
    try:
        assert http.post(f'{url}/start', data={'pdf_pages': '2-3'}).is_success
        assert numbers(shown(http, screen)[0]) == [2, 3]
        modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
        assert 'value="2-3"' in modal
        values = {'background_image': other, 'pdf_pages': ''}
        assert http.post(f'{url}/update', data=values).is_success
        assert numbers(shown(http, screen)[0]) == [1, 2]
        for wrong in (
            {'background_image': data_uri(b'nope')},
            {'pdf_pages': 'all'},
        ):
            http.post(f'{url}/update', data=wrong)
        assert numbers(shown(http, screen)[0]) == [1, 2]
        http.post(f'{url}/stop')
        assert numbers(shown(http, screen)[0]) == [1, 2, 3, 4]
        http.post(f'{url}/start', data={'pdf_pages': '4'})
        http.post(f'{url}/save')
        stored = the_screen().stored_screen
        assert stored is not None
        assert stored.pdf_pages == '4'
        assert stored.background_image == data_uri(DOCUMENT)
    finally:
        stop_live_layout(PUBLIC_EVENT_ID, live_key('screen', screen.uniq_id))
