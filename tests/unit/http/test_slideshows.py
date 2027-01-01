"""The slideshow screens and the editor of the slideshows, over HTTP."""

import asyncio
import html
import json
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import pytest
import requests
from litestar.testing import TestClient
from PIL import Image

from common.i18n import get_locale, locale_set_to
from data.access_levels.access_levels import (
    OrganizationAccessLevel,
    ScreenManagementAccessLevel,
)
from data.screens import slideshow as slideshow_module
from data.screens.live_layout import live_key, stop_live_layout
from data.screens.slideshow import (
    Slideshow,
    SlideshowBackground,
    SlideshowLibrary,
    SlideshowSettings,
    SlideshowColumnsTransition,
    SlideshowTransition,
)
from data.screens.screen import Screen
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredDisplayController
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.client import ApiClient
from tests.unit.http.events import EventUnderTest
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import assert_reaches, sign_in
from web.controllers.admin import slideshow_admin_controller
from web.controllers.admin.slideshow_admin_controller import SlideshowAdminController

pytestmark = pytest.mark.unit
EVENT = EventUnderTest(PUBLIC_EVENT_ID)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>'


SETTINGS = SlideshowSettings(
    delay=7,
    random=True,
    rows=2,
    columns=3,
    background=SlideshowBackground.IMAGES,
    background_color='#102030',
    transition=SlideshowTransition.WIPE,
    columns_transition=SlideshowColumnsTransition.SHIFT,
)
SETTINGS_FORM = {
    'slideshow_delay': '7',
    'slideshow_random': 'on',
    'slideshow_rows': '2',
    'slideshow_columns': '3',
    'slideshow_background': 'images',
    'slideshow_transition': 'wipe',
    'slideshow_columns_transition': 'shift',
    'background_color': '#102030',
}


def png() -> bytes:
    buffer = BytesIO()
    Image.new('RGB', (8, 6), 'red').save(buffer, 'PNG')
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        slideshow_module, 'CUSTOM_SLIDESHOWS_DIR', tmp_path / 'slideshows'
    )
    EVENT.create(event={'public': True})
    yield
    EVENT.delete()


@pytest.fixture
def slideshow(tmp_path: Path) -> Slideshow:
    created = SlideshowLibrary.create('Sponsors')
    files = []
    for name, data in (('a.png', png()), ('b.svg', SVG)):
        (tmp_path / name).write_bytes(data)
        files.append(tmp_path / name)
    SlideshowLibrary.add_files(created.id, files)
    return Slideshow.load(created.id)


def create_screen(
    api: ApiClient,
    slideshow: Slideshow,
    public: bool = True,
    settings: dict[str, str] | None = None,
) -> Screen:
    TestUtils.create_screen(
        api,
        PUBLIC_EVENT_ID,
        'Slideshow',
        ScreenType.SLIDESHOW,
        {'slideshow_id': slideshow.id, 'public': 'on' if public else 'off'}
        | (settings or {}),
    )
    (screen,) = EVENT.load().basic_screens_by_id.values()
    assert screen.public == public
    return screen


def shown(client: TestClient, screen: Screen) -> dict:
    response = client.get(f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}')
    assert response.status_code == 200
    match = re.search(r'data-slideshow="([^"]*)"', response.text)
    assert match, response.text
    return json.loads(html.unescape(match[1]))


def test_a_screen_shows_the_images_of_its_slideshow(
    api: ApiClient, http: TestClient, slideshow: Slideshow
) -> None:
    SlideshowLibrary.add_image(slideshow.id, 'c.png', png())
    screen = create_screen(api, slideshow)
    settings = shown(http, screen)
    assert settings['delay'] == 15
    assert settings['transition'] == 'fade'
    assert settings['columnsTransition'] == 'replace'
    assert settings['colors'] == ['#FFFFFF'] * 3 and settings['blurred']
    assert len(settings['images']) == len(Slideshow.load(slideshow.id).images)
    for url, media_type in zip(
        settings['images'][:2], ('image/png', 'image/svg+xml'), strict=True
    ):
        response = http.get(url)
        assert response.status_code == 200
        assert response.headers['content-type'].startswith(media_type)
        assert 'sandbox' in response.headers['content-security-policy']
        assert 'max-age' in response.headers['cache-control']
        assert 'no-store' not in response.headers['cache-control']


def test_a_screen_whose_slideshow_is_deleted_says_so(
    api: ApiClient, http: TestClient, slideshow: Slideshow
) -> None:
    screen = create_screen(api, slideshow)
    SlideshowLibrary.delete(slideshow.id)
    response = http.get(f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}')
    assert response.status_code == 200
    assert 'slideshow-screen-empty' in response.text
    for path in ('screens', 'slideshows'):
        assert http.get(f'/event/{PUBLIC_EVENT_ID}/{path}').status_code == 200
    modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}')
    assert slideshow.id in modal.text


def test_the_images_of_a_private_screen(
    api: ApiClient, http: TestClient, lan: TestClient, slideshow: Slideshow
) -> None:
    screen = create_screen(api, slideshow, public=False)
    (url, _other) = shown(http, screen)['images']
    assert_reaches(lan, url, False)
    # A public channel shows it to everyone, images included.
    with EventDatabase(PUBLIC_EVENT_ID, write=True) as database:
        database.add_stored_display_controller(
            StoredDisplayController(
                id=None, name='Hall', public=True, screen_id=screen.id
            )
        )
    EVENT.load()
    assert_reaches(lan, url, True)


def test_each_screen_shows_the_images_its_own_way(
    api: ApiClient, http: TestClient, slideshow: Slideshow
) -> None:
    screen = create_screen(api, slideshow, settings=SETTINGS_FORM)
    assert screen.slideshow_settings == SETTINGS
    assert Slideshow.load(slideshow.id).settings == SlideshowSettings()
    settings = shown(http, screen)
    assert (settings['delay'], settings['transition']) == (7, 'wipe')
    assert settings['columnsTransition'] == 'shift'
    assert settings['random']
    assert (settings['rows'], settings['columns']) == (2, 3)
    # The drawing has no colour of its own.
    assert settings['colors'] == ['#FF0000', '#E6E6E6']
    url = f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}'
    for refused in (
        {'slideshow_delay': '-1'},
        {'slideshow_rows': '0'},
        {'slideshow_columns': '11'},
        {'slideshow_background': 'nope'},
        {'slideshow_transition': 'nope'},
        {'slideshow_columns_transition': 'nope'},
        {'background_color': 'red'},
    ):
        http.patch(url, data={'name': 'x', 'slideshow_id': slideshow.id} | refused)
        (kept,) = EVENT.load().basic_screens_by_id.values()
        assert kept.slideshow_settings == screen.slideshow_settings, refused
    http.patch(
        url,
        data={
            'name': 'x',
            'slideshow_id': slideshow.id,
            'slideshow_background': 'blur',
        },
    )
    (updated,) = EVENT.load().basic_screens_by_id.values()
    assert updated.slideshow_settings == SlideshowSettings(
        background=SlideshowBackground.BLUR
    )


def test_a_new_screen_takes_the_settings_of_its_slideshow(
    api: ApiClient, http: TestClient, slideshow: Slideshow
) -> None:
    SlideshowLibrary.update(slideshow.id, slideshow.name, SETTINGS)
    # The window fills its fields in with them.
    form = http.get(f'/screen-modal/create/{PUBLIC_EVENT_ID}/slideshow').text
    assert json.dumps(SETTINGS.fields['slideshow_transition']) in form
    screen = create_screen(api, slideshow)
    assert screen.slideshow_settings == SETTINGS
    # They are its own from then on.
    SlideshowLibrary.update(slideshow.id, slideshow.name, SlideshowSettings())
    (kept,) = EVENT.load().basic_screens_by_id.values()
    assert kept.slideshow_settings == SETTINGS


def test_the_window_gives_the_settings_of_the_slideshow_back(
    api: ApiClient, http: TestClient, slideshow: Slideshow
) -> None:
    screen = create_screen(api, slideshow)
    SlideshowLibrary.update(slideshow.id, slideshow.name, SETTINGS)
    form = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
    assert 'data-slideshow-defaults' in form
    assert json.dumps(SETTINGS.fields['slideshow_transition']) in form
    # The other screens have no such button.
    other = http.get(f'/screen-modal/create/{PUBLIC_EVENT_ID}/image').text
    assert 'data-slideshow-defaults' not in other


def test_the_live_update_shows_the_settings(
    api: ApiClient, http: TestClient, slideshow: Slideshow
) -> None:
    screen = create_screen(api, slideshow)
    url = f'/screen-live/{PUBLIC_EVENT_ID}/screen/{screen.uniq_id}'
    values = {
        'slideshow_delay': '3',
        'slideshow_random': 'on',
        'slideshow_rows': '1',
        'slideshow_columns': '2',
        'slideshow_background': 'color',
        'slideshow_transition': 'zoom',
        'slideshow_columns_transition': 'shift',
        'slideshow_navigation': '',
        'background_color': '#ffffff',
    }
    page = f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}'
    assert 'id="slideshow-navigation"' in http.get(page).text
    try:
        assert http.post(f'{url}/start', data=values).is_success
        settings = shown(http, screen)
        assert (settings['delay'], settings['transition']) == (3, 'zoom')
        assert settings['columnsTransition'] == 'shift'
        assert 'id="slideshow-navigation"' not in http.get(page).text
        assert (settings['rows'], settings['columns']) == (1, 2)
        assert settings['random'] and settings['colors'] == ['#FFFFFF'] * 2
        modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
        assert re.search(r'value="zoom"\s+selected', modal)
        assert re.search(r'value="shift"\s+selected', modal)
        refused = http.post(
            f'{url}/update', data={'slideshow_delay': '-1'}, follow_redirects=False
        )
        assert refused.status_code == 302
        # Without a delay, the images only change when asked to.
        assert http.post(f'{url}/update', data={'slideshow_delay': '0'}).is_success
        assert shown(http, screen)['delay'] == 0
        modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
        assert re.search(r'name="slideshow_delay"[^>]*value="0"', modal)
        # Nothing is stored before it is saved.
        http.post(f'{url}/stop')
        assert shown(http, screen)['delay'] == 15
        http.post(f'{url}/start', data=values)
        http.post(f'{url}/save')
        assert screen.stored_screen is not None
        (saved,) = EVENT.load().basic_screens_by_id.values()
        assert saved.stored_screen is not None
        assert saved.stored_screen.slideshow_delay == 3
        assert saved.stored_screen.slideshow_columns_transition == 'shift'
        assert not saved.stored_screen.slideshow_navigation
        assert saved.stored_screen.background_color == '#FFFFFF'
    finally:
        stop_live_layout(PUBLIC_EVENT_ID, live_key('screen', screen.uniq_id))


def test_a_screen_needs_a_slideshow(http: TestClient, slideshow: Slideshow) -> None:
    for slideshow_id in ('', 'nope'):
        http.post(
            f'/screen-create/{PUBLIC_EVENT_ID}/slideshow',
            data={'name': 'x', 'slideshow_id': slideshow_id},
        )
    assert not EVENT.load().basic_screens_by_id


def test_a_slideshow_screen_is_not_offered_to_the_rotators(
    api: ApiClient, slideshow: Slideshow
) -> None:
    assert not create_screen(api, slideshow).allowed_in_rotators


def test_the_editor(http: TestClient) -> None:
    base = PUBLIC_EVENT_ID
    created = http.post(f'/slideshow-create/{base}', data={'name': 'Club'})
    assert created.headers['hx-push-url'].endswith(f'/event/{base}/slideshows/Club')
    assert 'required' in http.post(f'/slideshow-create/{base}', data={'name': ''}).text
    added = http.post(
        f'/slideshow-images-add/{base}/Club',
        files=[
            ('files', ('b.png', png(), 'image/png')),
            ('files', ('a.png', png(), 'image/png')),
            ('files', ('c.txt', b'x', 'text/plain')),
        ],
    )
    assert added.status_code == 200
    assert 'c.txt' in added.text
    b, a = Slideshow.load('Club').images
    assert (b.file, a.file) == ('b.png', 'a.png')
    assert http.get(f'/slideshow-image/{base}/Club/{a.id}').content == png()
    assert (
        http.get(
            f'/slideshow-image/{base}/Club/nope', follow_redirects=False
        ).status_code
        != 200
    )
    http.patch(
        f'/slideshow-images-reorder/{base}/Club', data={'image_ids': [a.id, b.id]}
    )
    assert Slideshow.load('Club').images == [a, b]
    http.patch(
        f'/slideshow-images-reorder/{base}/Club', data={'image_ids': [b.id, a.id]}
    )
    http.patch(f'/slideshow-images-sort/{base}/Club')
    assert Slideshow.load('Club').images == [a, b]
    for removed in ([a, b], [b]):
        text = http.post(
            f'/slideshow-images-remove-modal/{base}/Club',
            data={'selected_ids': [image.id for image in removed]},
        ).text
        assert re.findall(r'name="removed_ids" value="(\w+)"', text) == [
            image.id for image in removed
        ]
    response = http.post(
        f'/slideshow-images-remove/{base}/Club', data={'removed_ids': b.id}
    )
    assert response.headers['hx-trigger'] == 'close_modal'
    assert Slideshow.load('Club').images == [a]
    refused = http.post(f'/slideshow-url-add/{base}/Club', data={'url': 'ftp://x'})
    assert 'invalid-feedback' in refused.text
    for invalid in (
        {'name': ' '},
        {'slideshow_delay': '-1'},
        {'slideshow_background': 'x'},
    ):
        text = http.patch(
            f'/slideshow-update/{base}/Club',
            data={'name': 'New', 'slideshow_random': 'on'} | invalid,
        ).text
        assert 'invalid-feedback' in text
        club = Slideshow.load('Club')
        assert (club.name, club.settings) == ('Club', SlideshowSettings())
    still = http.patch(
        f'/slideshow-update/{base}/Club', data={'name': 'Club', 'slideshow_delay': '0'}
    )
    assert re.search(r'name="slideshow_delay"[^>]*value="0"', still.text)
    assert Slideshow.load('Club').settings == SlideshowSettings(delay=0)
    texts = {'name': 'New', 'description': 'One <b>\r\ntwo', 'creator': 'Zoé'}
    editor = http.patch(f'/slideshow-update/{base}/Club', data=texts | SETTINGS_FORM)
    club = Slideshow.load('Club')
    assert (club.name, club.settings) == ('New', SETTINGS)
    assert (club.description, club.creator) == ('One <b>\ntwo', 'Zoé')
    for page in (editor, http.get(f'/event/{base}/slideshows')):
        assert 'One &lt;b&gt;\ntwo' in page.text
        assert 'Zoé' in page.text
    exported = http.get(f'/slideshow-export/{base}/Club')
    http.post(
        f'/slideshow-import/{base}',
        files={'file': ('Club.zip', exported.content, 'application/zip')},
    )
    http.post(f'/slideshow-duplicate/{base}/Club', data={'name': 'Copy'})
    assert len(SlideshowLibrary.slideshows()) == 3
    for modal in ('create-modal', 'duplicate-modal', 'delete-modal'):
        suffix = '' if modal.startswith('create') else '/Club'
        assert http.get(f'/slideshow-{modal}/{base}{suffix}').status_code == 200
    http.delete(f'/slideshow-delete/{base}/Club')
    assert len(SlideshowLibrary.slideshows()) == 2


@pytest.mark.parametrize('event_id', [None, PUBLIC_EVENT_ID])
def test_the_pages_of_the_slideshows_in_an_event_or_not(
    http: TestClient, slideshow: Slideshow, event_id: str | None
) -> None:
    home = http.get(f'/event/{event_id}/screens' if event_id else '/plugins').text
    prefix, suffix = (f'/event/{event_id}', f'/{event_id}') if event_id else ('', '')
    assert 'data-testid="library-place_card_templates"' in home
    assert f'hx-get="{prefix}/slideshows"' in home
    library = http.get(f'{prefix}/slideshows').text
    assert f'hx-get="{prefix}/slideshows/{slideshow.id}"' in library
    editor = http.get(f'{prefix}/slideshows/{slideshow.id}').text
    assert f'hx-patch="/slideshow-update{suffix}/{slideshow.id}"' in editor
    image = re.search(r'src="(/slideshow-image[^"?]*)', editor)
    assert image and http.get(image[1]).content == png()
    image_id = slideshow.images[0].id
    viewer = f'/slideshow-image-modal{suffix}/{slideshow.id}'
    assert f'hx-get="{viewer}/{image_id}"' in editor
    assert image[1] in http.get(f'{viewer}/{image_id}').text
    assert http.get(f'{viewer}/nope', follow_redirects=False).status_code != 200
    for modal in ('create', 'duplicate', 'delete'):
        path = f'/slideshow-{modal}-modal{suffix}'
        shown_modal = http.get(
            path if modal == 'create' else f'{path}/{slideshow.id}'
        ).text
        assert f'"/slideshow-{modal}{suffix}' in shown_modal
    created = http.post(f'/slideshow-create{suffix}', data={'name': 'New'})
    assert created.headers['hx-push-url'].endswith(f'{prefix}/slideshows/New')
    http.delete(f'/slideshow-delete{suffix}/New')
    assert SlideshowLibrary.find('New') is None


@pytest.mark.parametrize(
    ('url', 'media_type', 'content', 'file'),
    [
        ('https://example.com/My%20photo.jpg?x=1', 'image/png', png(), 'My-photo.png'),
        ('https://example.com/logo', 'image/svg+xml', SVG, 'logo.svg'),
        ('https://example.com/', 'image/png', png(), 'image.png'),
        ('https://example.com/page', 'text/html', b'<html></html>', None),
    ],
)
def test_the_image_of_a_url_is_downloaded(
    http: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    media_type: str,
    content: bytes,
    file: str | None,
) -> None:
    response = requests.Response()
    response.status_code = 200
    response.headers['Content-Type'] = media_type
    response._content = content
    monkeypatch.setattr(
        slideshow_admin_controller, 'get_remote_file', lambda _url: response
    )
    club = SlideshowLibrary.create('Club')
    page = http.post(
        f'/slideshow-url-add/{PUBLIC_EVENT_ID}/Club', data={'url': url}
    ).text
    images = Slideshow.load('Club').images
    assert ('invalid-feedback' in page) == (file is None)
    assert [image.file for image in images] == ([file] if file else [])
    if file:
        assert (club.images_folder / file).read_bytes() == content
        assert 'example.com' not in club.file.read_text(encoding='utf-8')


def test_the_errors_are_in_the_language_of_the_request() -> None:
    def request() -> str:
        with locale_set_to('fr'):
            return asyncio.run(SlideshowAdminController._in_thread(get_locale))

    # The end-to-end tests may leave an event loop running in this thread.
    with ThreadPoolExecutor() as executor:
        assert executor.submit(request).result() == 'fr'


@pytest.mark.parametrize(
    ('access_level', 'manages'),
    [(OrganizationAccessLevel, True), (ScreenManagementAccessLevel, False)],
)
def test_only_an_organiser_edits_the_slideshows(
    http: TestClient, lan: TestClient, slideshow: Slideshow, access_level, manages: bool
) -> None:
    sign_in(http, lan, [access_level])
    base = f'/event/{PUBLIC_EVENT_ID}/slideshows'
    for url in (
        base,
        f'{base}/{slideshow.id}',
        f'/slideshow-create-modal/{PUBLIC_EVENT_ID}',
        f'/slideshow-export/{PUBLIC_EVENT_ID}/{slideshow.id}',
    ):
        assert_reaches(lan, url, manages)
    # The form of the slideshow screens shows the images to both.
    assert_reaches(
        lan,
        f'/slideshow-image/{PUBLIC_EVENT_ID}/{slideshow.id}/{slideshow.images[0].id}',
        True,
    )
    # The sidebar of the event leads to the slideshows.
    sidebar = lan.get(f'/event/{PUBLIC_EVENT_ID}/screens').text
    assert ('data-testid="library-slideshows"' in sidebar) == manages
    assert 'data-testid="library-place_card_templates"' not in sidebar
    # The pages outside the events are those of the administrator.
    assert_reaches(lan, '/slideshows', False)
    assert_reaches(
        lan, f'/slideshow-image/{slideshow.id}/{slideshow.images[0].id}', False
    )
    lan.delete(f'/slideshow-delete/{PUBLIC_EVENT_ID}/{slideshow.id}')
    assert (SlideshowLibrary.find(slideshow.id) is None) == manages
    # Whoever edits the screens chooses among the slideshows.
    form = lan.get(f'/screen-modal/create/{PUBLIC_EVENT_ID}/slideshow')
    assert 'name="slideshow_id"' in form.text
    assert ('id="slideshows-button"' in form.text) == manages


def test_a_file_being_read_is_written_all_the_same(
    slideshow: Slideshow, monkeypatch: pytest.MonkeyPatch
) -> None:
    write, refusals = Path.replace, [PermissionError(), PermissionError()]

    def refuse_twice(path: Path, target: Path) -> Path:
        if refusals:
            raise refusals.pop()
        return write(path, target)

    monkeypatch.setattr(Path, 'replace', refuse_twice)
    images = [image.id for image in slideshow.images]
    SlideshowLibrary.reorder_images(slideshow.id, images[::-1])
    assert not refusals
    assert [image.id for image in Slideshow.load(slideshow.id).images] == images[::-1]
