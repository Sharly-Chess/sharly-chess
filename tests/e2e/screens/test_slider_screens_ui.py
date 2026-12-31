"""The slider screens, as the devices show them."""

from io import BytesIO
from urllib.parse import urlsplit

import pytest
from PIL import Image
from playwright.sync_api import APIRequestContext, Page, Route, expect

from tests.test_config import ScreenType, TestUtils

EVENT_ID = 'event-test-slider-screens'
SLIDER_ID = 'Test-slider-screens'
IMAGES = 5
SETTINGS = {
    'slider_id': SLIDER_ID,
    'slider_delay': '1',
    'slider_rows': '1',
    'slider_columns': '1',
    'slider_background': 'color',
    'slider_transition': 'none',
    'background_color': '#000000',
    'public': True,
}


def png(colour: int) -> bytes:
    buffer = BytesIO()
    Image.new('RGB', (8, 6), (colour, 0, 0)).save(buffer, 'PNG')
    return buffer.getvalue()


@pytest.fixture
def screen(api_request_context: APIRequestContext):
    api = api_request_context
    TestUtils.create_event(
        EVENT_ID, via_api_request_context=api, overrides={'public': True}
    )
    api.post(f'/slider-create/{EVENT_ID}', form={'name': SLIDER_ID})
    for index in range(IMAGES):
        added = api.post(
            f'/slider-images-add/{EVENT_ID}/{SLIDER_ID}',
            multipart={
                'files': {
                    'name': f'{index}.png',
                    'mimeType': 'image/png',
                    'buffer': png(index * 40),
                }
            },
        )
        assert added.ok
    yield TestUtils.create_screen(
        api,
        EVENT_ID,
        'Slider',
        ScreenType.SLIDER,
        SETTINGS,
    )
    api.delete(f'/slider-delete/{EVENT_ID}/{SLIDER_ID}')
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api)


@pytest.mark.e2e
def test_no_image_is_skipped_when_the_screen_is_drawn_again(
    api_request_context: APIRequestContext, lan_page: Page, screen
):
    lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
    lan_page.wait_for_selector('.slider-cell')
    lan_page.evaluate("""() => {
        window.shownImages = [];
        const images = JSON.parse(
            document.getElementById('slider-screen').dataset.slider
        ).images;
        setInterval(() => {
            const cell = document.querySelector('.slider-cell');
            const image = cell ? images.indexOf(cell.dataset.image) : -1;
            if (image >= 0 && image !== window.shownImages.at(-1)) {
                window.shownImages.push(image);
            }
        }, 20);
    }""")
    # Any change of the event draws its screens again.
    for index in range(3):
        TestUtils.create_screen(
            api_request_context, EVENT_ID, f'Other {index}', ScreenType.RESULTS
        )
        lan_page.wait_for_timeout(1200)
    lan_page.wait_for_function('window.shownImages.length > 5')
    shown = lan_page.evaluate('window.shownImages')
    assert shown == [(shown[0] + step) % IMAGES for step in range(len(shown))]


@pytest.mark.e2e
@pytest.mark.parametrize('rows', [1, IMAGES])
@pytest.mark.usefixtures('screen')
def test_an_image_that_did_not_load_is_tried_again(
    api_request_context: APIRequestContext, lan_page: Page, rows: int
):
    slider_screen = TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        f'{rows} rows',
        ScreenType.SLIDER,
        SETTINGS | {'slider_rows': str(rows)},
    )
    refused: list[str] = []
    network = {'down': True}

    def answer(route: Route) -> None:
        # The first image asked for is refused until the network is back.
        url = urlsplit(route.request.url).path
        if not refused:
            refused.append(url)
        if network['down'] and url == refused[0]:
            route.abort()
        else:
            route.continue_()

    lan_page.route('**/slider-image/**', answer)
    lan_page.goto(f'/view/screen/{EVENT_ID}/{slider_screen.uniq_id}')
    expect(lan_page.locator('.slider-cell')).to_have_count(min(rows, IMAGES - 1))
    missing = lan_page.locator(f'.slider-cell[data-image^="{refused[0]}"]')
    expect(missing).to_have_count(0)
    network['down'] = False
    expect(missing).to_have_count(1)
    expect(lan_page.locator('.slider-cell')).to_have_count(rows)


@pytest.mark.e2e
@pytest.mark.usefixtures('screen')
def test_the_editor_previews_the_fields_and_the_images(page: Page):
    page.goto(f'/event/{EVENT_ID}/sliders/{SLIDER_ID}')
    preview = page.get_by_test_id('slider-preview-screen')
    cells = preview.locator('.slider-layer:last-child .slider-cell')
    expect(cells).to_have_count(1)
    # The time left is shown while there are other images to come.
    countdown = page.get_by_test_id('slider-preview-countdown')
    expect(countdown).to_be_visible()
    page.fill('[name="slider_rows"]', str(IMAGES))
    expect(cells).to_have_count(IMAGES)
    expect(countdown).to_be_hidden()
    page.fill('[name="slider_rows"]', '3')
    expect(cells).to_have_count(3)
    page.evaluate("$('[name=slider_format]').val('9/16').trigger('change')")
    page.check('[name="slider_background"][value="images"]')
    expect(cells.first).not_to_have_css('background-color', 'rgb(255, 255, 255)')

    def is_portrait() -> bool:
        box = preview.bounding_box()
        assert box
        return box['height'] > box['width']

    assert is_portrait()
    # The images change without the fields nor the format being lost.
    with page.expect_response('**/slider-images-sort/**'):
        page.get_by_test_id('slider-images-sort').click()
    expect(cells).to_have_count(3)
    assert is_portrait()
    page.get_by_test_id('slider-image-preview').first.click()
    expect(page.get_by_test_id('slider-image-modal')).to_be_visible()
    expect(page.get_by_test_id('slider-image')).to_have_count(IMAGES)
