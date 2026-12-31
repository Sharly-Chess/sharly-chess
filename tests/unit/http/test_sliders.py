"""The slider screens and the editor of the sliders, over HTTP."""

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
from data.screens import slider as slider_module
from data.screens.live_layout import live_key, stop_live_layout
from data.screens.slider import (
    Slider,
    SliderBackground,
    SliderLibrary,
    SliderSettings,
    SliderTransition,
)
from data.screens.screen import Screen
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredDisplayController
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.client import ApiClient
from tests.unit.http.events import EventUnderTest
from tests.unit.http.access_level_fixtures import PUBLIC_EVENT_ID
from tests.unit.http.test_access_levels import assert_reaches, sign_in
from web.controllers.admin import slider_admin_controller
from web.controllers.admin.slider_admin_controller import SliderAdminController

pytestmark = pytest.mark.unit
EVENT = EventUnderTest(PUBLIC_EVENT_ID)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>'


SETTINGS = SliderSettings(
    delay=7,
    random=True,
    rows=2,
    columns=3,
    background=SliderBackground.IMAGES,
    background_color='#102030',
    transition=SliderTransition.WIPE,
)
SETTINGS_FORM = {
    'slider_delay': '7',
    'slider_random': 'on',
    'slider_rows': '2',
    'slider_columns': '3',
    'slider_background': 'images',
    'slider_transition': 'wipe',
    'background_color': '#102030',
}


def png() -> bytes:
    buffer = BytesIO()
    Image.new('RGB', (8, 6), 'red').save(buffer, 'PNG')
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(slider_module, 'CUSTOM_SLIDERS_DIR', tmp_path / 'sliders')
    EVENT.create(event={'public': True})
    yield
    EVENT.delete()


@pytest.fixture
def slider(tmp_path: Path) -> Slider:
    created = SliderLibrary.create('Sponsors')
    files = []
    for name, data in (('a.png', png()), ('b.svg', SVG)):
        (tmp_path / name).write_bytes(data)
        files.append(tmp_path / name)
    SliderLibrary.add_files(created.id, files)
    return Slider.load(created.id)


def create_screen(
    api: ApiClient,
    slider: Slider,
    public: bool = True,
    settings: dict[str, str] | None = None,
) -> Screen:
    TestUtils.create_screen(
        api,
        PUBLIC_EVENT_ID,
        'Slider',
        ScreenType.SLIDER,
        {'slider_id': slider.id, 'public': 'on' if public else 'off'}
        | (settings or {}),
    )
    (screen,) = EVENT.load().basic_screens_by_id.values()
    assert screen.public == public
    return screen


def shown(client: TestClient, screen: Screen) -> dict:
    response = client.get(f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}')
    assert response.status_code == 200
    match = re.search(r'data-slider="([^"]*)"', response.text)
    assert match, response.text
    return json.loads(html.unescape(match[1]))


def test_a_screen_shows_the_images_of_its_slider(
    api: ApiClient, http: TestClient, slider: Slider
) -> None:
    SliderLibrary.add_image(slider.id, 'c.png', png())
    screen = create_screen(api, slider)
    settings = shown(http, screen)
    assert settings['delay'] == 15
    assert settings['transition'] == 'fade'
    assert settings['colors'] == ['#000000'] * 3 and not settings['blurred']
    assert len(settings['images']) == len(Slider.load(slider.id).images)
    for url, media_type in zip(
        settings['images'][:2], ('image/png', 'image/svg+xml'), strict=True
    ):
        response = http.get(url)
        assert response.status_code == 200
        assert response.headers['content-type'].startswith(media_type)
        assert 'sandbox' in response.headers['content-security-policy']
        assert 'max-age' in response.headers['cache-control']
        assert 'no-store' not in response.headers['cache-control']


def test_a_screen_whose_slider_is_deleted_says_so(
    api: ApiClient, http: TestClient, slider: Slider
) -> None:
    screen = create_screen(api, slider)
    SliderLibrary.delete(slider.id)
    response = http.get(f'/view/screen/{PUBLIC_EVENT_ID}/{screen.uniq_id}')
    assert response.status_code == 200
    assert 'slider-screen-empty' in response.text
    for path in ('screens', 'sliders'):
        assert http.get(f'/event/{PUBLIC_EVENT_ID}/{path}').status_code == 200
    modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}')
    assert slider.id in modal.text


def test_the_images_of_a_private_screen(
    api: ApiClient, http: TestClient, lan: TestClient, slider: Slider
) -> None:
    screen = create_screen(api, slider, public=False)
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
    api: ApiClient, http: TestClient, slider: Slider
) -> None:
    screen = create_screen(api, slider, settings=SETTINGS_FORM)
    assert screen.slider_settings == SETTINGS
    assert Slider.load(slider.id).settings == SliderSettings()
    settings = shown(http, screen)
    assert (settings['delay'], settings['transition']) == (7, 'wipe')
    assert settings['random']
    assert (settings['rows'], settings['columns']) == (2, 3)
    # The drawing has no colour of its own.
    assert settings['colors'] == ['#FF0000', '#102030']
    url = f'/screen-update/{PUBLIC_EVENT_ID}/{screen.id}'
    for refused in (
        {'slider_delay': '0'},
        {'slider_rows': '0'},
        {'slider_columns': '11'},
        {'slider_background': 'nope'},
        {'slider_transition': 'nope'},
        {'background_color': 'red'},
    ):
        http.patch(url, data={'name': 'x', 'slider_id': slider.id} | refused)
        (kept,) = EVENT.load().basic_screens_by_id.values()
        assert kept.slider_settings == screen.slider_settings, refused
    http.patch(
        url, data={'name': 'x', 'slider_id': slider.id, 'slider_background': 'blur'}
    )
    (updated,) = EVENT.load().basic_screens_by_id.values()
    assert updated.slider_settings == SliderSettings(background=SliderBackground.BLUR)


def test_a_new_screen_takes_the_settings_of_its_slider(
    api: ApiClient, http: TestClient, slider: Slider
) -> None:
    SliderLibrary.update(slider.id, slider.name, SETTINGS)
    # The window fills its fields in with them.
    form = http.get(f'/screen-modal/create/{PUBLIC_EVENT_ID}/slider').text
    assert json.dumps(SETTINGS.fields['slider_transition']) in form
    screen = create_screen(api, slider)
    assert screen.slider_settings == SETTINGS
    # They are its own from then on.
    SliderLibrary.update(slider.id, slider.name, SliderSettings())
    (kept,) = EVENT.load().basic_screens_by_id.values()
    assert kept.slider_settings == SETTINGS


def test_the_window_gives_the_settings_of_the_slider_back(
    api: ApiClient, http: TestClient, slider: Slider
) -> None:
    screen = create_screen(api, slider)
    SliderLibrary.update(slider.id, slider.name, SETTINGS)
    form = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
    assert 'data-slider-defaults' in form
    assert json.dumps(SETTINGS.fields['slider_transition']) in form
    # The other screens have no such button.
    other = http.get(f'/screen-modal/create/{PUBLIC_EVENT_ID}/image').text
    assert 'data-slider-defaults' not in other


def test_the_live_update_shows_the_settings(
    api: ApiClient, http: TestClient, slider: Slider
) -> None:
    screen = create_screen(api, slider)
    url = f'/screen-live/{PUBLIC_EVENT_ID}/screen/{screen.uniq_id}'
    values = {
        'slider_delay': '3',
        'slider_random': 'on',
        'slider_rows': '1',
        'slider_columns': '2',
        'slider_background': 'color',
        'slider_transition': 'zoom',
        'background_color': '#ffffff',
    }
    try:
        assert http.post(f'{url}/start', data=values).is_success
        settings = shown(http, screen)
        assert (settings['delay'], settings['transition']) == (3, 'zoom')
        assert (settings['rows'], settings['columns']) == (1, 2)
        assert settings['random'] and settings['colors'] == ['#FFFFFF'] * 2
        modal = http.get(f'/screen-modal/update/{PUBLIC_EVENT_ID}/{screen.id}').text
        assert re.search(r'value="zoom"\s+selected', modal)
        refused = http.post(
            f'{url}/update', data={'slider_delay': '0'}, follow_redirects=False
        )
        assert refused.status_code == 302
        # Nothing is stored before it is saved.
        http.post(f'{url}/stop')
        assert shown(http, screen)['delay'] == 15
        http.post(f'{url}/start', data=values)
        http.post(f'{url}/save')
        assert screen.stored_screen is not None
        (saved,) = EVENT.load().basic_screens_by_id.values()
        assert saved.stored_screen is not None
        assert saved.stored_screen.slider_delay == 3
        assert saved.stored_screen.background_color == '#FFFFFF'
    finally:
        stop_live_layout(PUBLIC_EVENT_ID, live_key('screen', screen.uniq_id))


def test_a_screen_needs_a_slider(http: TestClient, slider: Slider) -> None:
    for slider_id in ('', 'nope'):
        http.post(
            f'/screen-create/{PUBLIC_EVENT_ID}/slider',
            data={'name': 'x', 'slider_id': slider_id},
        )
    assert not EVENT.load().basic_screens_by_id


def test_a_slider_screen_is_not_offered_to_the_rotators(
    api: ApiClient, slider: Slider
) -> None:
    assert not create_screen(api, slider).allowed_in_rotators


def test_the_editor(http: TestClient) -> None:
    base = PUBLIC_EVENT_ID
    created = http.post(f'/slider-create/{base}', data={'name': 'Club'})
    assert created.headers['hx-push-url'].endswith(f'/event/{base}/sliders/Club')
    assert 'required' in http.post(f'/slider-create/{base}', data={'name': ''}).text
    added = http.post(
        f'/slider-images-add/{base}/Club',
        files=[
            ('files', ('b.png', png(), 'image/png')),
            ('files', ('a.png', png(), 'image/png')),
            ('files', ('c.txt', b'x', 'text/plain')),
        ],
    )
    assert added.status_code == 200
    assert 'c.txt' in added.text
    b, a = Slider.load('Club').images
    assert (b.file, a.file) == ('b.png', 'a.png')
    assert http.get(f'/slider-image/{base}/Club/{a.id}').content == png()
    assert (
        http.get(f'/slider-image/{base}/Club/nope', follow_redirects=False).status_code
        != 200
    )
    http.patch(f'/slider-images-reorder/{base}/Club', data={'image_ids': [a.id, b.id]})
    assert Slider.load('Club').images == [a, b]
    http.patch(f'/slider-images-reorder/{base}/Club', data={'image_ids': [b.id, a.id]})
    http.patch(f'/slider-images-sort/{base}/Club')
    assert Slider.load('Club').images == [a, b]
    for removed in ([a, b], [b]):
        text = http.post(
            f'/slider-images-remove-modal/{base}/Club',
            data={'selected_ids': [image.id for image in removed]},
        ).text
        assert re.findall(r'name="removed_ids" value="(\w+)"', text) == [
            image.id for image in removed
        ]
    response = http.post(
        f'/slider-images-remove/{base}/Club', data={'removed_ids': b.id}
    )
    assert response.headers['hx-trigger'] == 'close_modal'
    assert Slider.load('Club').images == [a]
    refused = http.post(f'/slider-url-add/{base}/Club', data={'url': 'ftp://x'})
    assert 'invalid-feedback' in refused.text
    for invalid in ({'name': ' '}, {'slider_delay': '0'}, {'slider_background': 'x'}):
        text = http.patch(
            f'/slider-update/{base}/Club',
            data={'name': 'New', 'slider_random': 'on'} | invalid,
        ).text
        assert 'invalid-feedback' in text
        club = Slider.load('Club')
        assert (club.name, club.settings) == ('Club', SliderSettings())
    texts = {'name': 'New', 'description': 'One <b>\r\ntwo', 'creator': 'Zoé'}
    editor = http.patch(f'/slider-update/{base}/Club', data=texts | SETTINGS_FORM)
    club = Slider.load('Club')
    assert (club.name, club.settings) == ('New', SETTINGS)
    assert (club.description, club.creator) == ('One <b>\ntwo', 'Zoé')
    for page in (editor, http.get(f'/event/{base}/sliders')):
        assert 'One &lt;b&gt;\ntwo' in page.text
        assert 'Zoé' in page.text
    exported = http.get(f'/slider-export/{base}/Club')
    http.post(
        f'/slider-import/{base}',
        files={'file': ('Club.zip', exported.content, 'application/zip')},
    )
    http.post(f'/slider-duplicate/{base}/Club', data={'name': 'Copy'})
    assert len(SliderLibrary.sliders()) == 3
    for modal in ('create-modal', 'duplicate-modal', 'delete-modal'):
        suffix = '' if modal.startswith('create') else '/Club'
        assert http.get(f'/slider-{modal}/{base}{suffix}').status_code == 200
    http.delete(f'/slider-delete/{base}/Club')
    assert len(SliderLibrary.sliders()) == 2


@pytest.mark.parametrize('event_id', [None, PUBLIC_EVENT_ID])
def test_the_pages_of_the_sliders_in_an_event_or_not(
    http: TestClient, slider: Slider, event_id: str | None
) -> None:
    home = http.get(f'/event/{event_id}/screens' if event_id else '/plugins').text
    prefix, suffix = (f'/event/{event_id}', f'/{event_id}') if event_id else ('', '')
    assert 'data-testid="library-place_card_templates"' in home
    assert f'hx-get="{prefix}/sliders"' in home
    library = http.get(f'{prefix}/sliders').text
    assert f'hx-get="{prefix}/sliders/{slider.id}"' in library
    editor = http.get(f'{prefix}/sliders/{slider.id}').text
    assert f'hx-patch="/slider-update{suffix}/{slider.id}"' in editor
    image = re.search(r'src="(/slider-image[^"?]*)', editor)
    assert image and http.get(image[1]).content == png()
    image_id = slider.images[0].id
    viewer = f'/slider-image-modal{suffix}/{slider.id}'
    assert f'hx-get="{viewer}/{image_id}"' in editor
    assert image[1] in http.get(f'{viewer}/{image_id}').text
    assert http.get(f'{viewer}/nope', follow_redirects=False).status_code != 200
    for modal in ('create', 'duplicate', 'delete'):
        path = f'/slider-{modal}-modal{suffix}'
        shown_modal = http.get(
            path if modal == 'create' else f'{path}/{slider.id}'
        ).text
        assert f'"/slider-{modal}{suffix}' in shown_modal
    created = http.post(f'/slider-create{suffix}', data={'name': 'New'})
    assert created.headers['hx-push-url'].endswith(f'{prefix}/sliders/New')
    http.delete(f'/slider-delete{suffix}/New')
    assert SliderLibrary.find('New') is None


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
        slider_admin_controller, 'get_remote_file', lambda _url: response
    )
    club = SliderLibrary.create('Club')
    page = http.post(f'/slider-url-add/{PUBLIC_EVENT_ID}/Club', data={'url': url}).text
    images = Slider.load('Club').images
    assert ('invalid-feedback' in page) == (file is None)
    assert [image.file for image in images] == ([file] if file else [])
    if file:
        assert (club.images_folder / file).read_bytes() == content
        assert 'example.com' not in club.file.read_text(encoding='utf-8')


def test_the_errors_are_in_the_language_of_the_request() -> None:
    def request() -> str:
        with locale_set_to('fr'):
            return asyncio.run(SliderAdminController._in_thread(get_locale))

    # The end-to-end tests may leave an event loop running in this thread.
    with ThreadPoolExecutor() as executor:
        assert executor.submit(request).result() == 'fr'


@pytest.mark.parametrize(
    ('access_level', 'manages'),
    [(OrganizationAccessLevel, True), (ScreenManagementAccessLevel, False)],
)
def test_only_an_organiser_edits_the_sliders(
    http: TestClient, lan: TestClient, slider: Slider, access_level, manages: bool
) -> None:
    sign_in(http, lan, [access_level])
    base = f'/event/{PUBLIC_EVENT_ID}/sliders'
    for url in (
        base,
        f'{base}/{slider.id}',
        f'/slider-create-modal/{PUBLIC_EVENT_ID}',
        f'/slider-export/{PUBLIC_EVENT_ID}/{slider.id}',
    ):
        assert_reaches(lan, url, manages)
    # The form of the slider screens shows the images to both.
    assert_reaches(
        lan, f'/slider-image/{PUBLIC_EVENT_ID}/{slider.id}/{slider.images[0].id}', True
    )
    # The sidebar of the event leads to the sliders.
    sidebar = lan.get(f'/event/{PUBLIC_EVENT_ID}/screens').text
    assert ('data-testid="library-sliders"' in sidebar) == manages
    assert 'data-testid="library-place_card_templates"' not in sidebar
    # The pages outside the events are those of the administrator.
    assert_reaches(lan, '/sliders', False)
    assert_reaches(lan, f'/slider-image/{slider.id}/{slider.images[0].id}', False)
    lan.delete(f'/slider-delete/{PUBLIC_EVENT_ID}/{slider.id}')
    assert (SliderLibrary.find(slider.id) is None) == manages
    # Whoever edits the screens chooses among the sliders.
    form = lan.get(f'/screen-modal/create/{PUBLIC_EVENT_ID}/slider')
    assert 'name="slider_id"' in form.text
    assert ('id="sliders-button"' in form.text) == manages
