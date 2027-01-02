"""The slideshow screens, as the devices show them."""

import re
from io import BytesIO
from itertools import pairwise
from urllib.parse import urlsplit

import pytest
from PIL import Image
from playwright.sync_api import APIRequestContext, Locator, Page, Route, expect

from tests.test_config import ScreenType, TestUtils

EVENT_ID = 'event-test-slideshow-screens'
SLIDESHOW_ID = 'Test-slideshow-screens'
IMAGES = 5
SETTINGS = {
    'slideshow_id': SLIDESHOW_ID,
    'slideshow_delay': '1',
    'slideshow_rows': '1',
    'slideshow_columns': '1',
    'slideshow_background': 'color',
    'slideshow_transition': 'none',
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
    api.post(f'/slideshow-create/{EVENT_ID}', form={'name': SLIDESHOW_ID})
    for index in range(IMAGES):
        added = api.post(
            f'/slideshow-images-add/{EVENT_ID}/{SLIDESHOW_ID}',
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
        'Slideshow',
        ScreenType.SLIDESHOW,
        SETTINGS,
    )
    api.delete(f'/slideshow-delete/{EVENT_ID}/{SLIDESHOW_ID}')
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api)


@pytest.mark.e2e
def test_no_image_is_skipped_when_the_screen_is_drawn_again(
    api_request_context: APIRequestContext, lan_page: Page, screen
):
    lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
    lan_page.wait_for_selector('.slideshow-cell')
    lan_page.evaluate("""() => {
        window.shownImages = [];
        const images = JSON.parse(
            document.getElementById('slideshow-screen').dataset.slideshow
        ).images;
        setInterval(() => {
            const cell = document.querySelector('.slideshow-cell');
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
    slideshow_screen = TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        f'{rows} rows',
        ScreenType.SLIDESHOW,
        SETTINGS | {'slideshow_rows': str(rows)},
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

    lan_page.route('**/slideshow-image/**', answer)
    lan_page.goto(f'/view/screen/{EVENT_ID}/{slideshow_screen.uniq_id}')
    expect(lan_page.locator('.slideshow-cell')).to_have_count(min(rows, IMAGES - 1))
    missing = lan_page.locator(f'.slideshow-cell[data-image^="{refused[0]}"]')
    expect(missing).to_have_count(0)
    network['down'] = False
    expect(missing).to_have_count(1)
    expect(lan_page.locator('.slideshow-cell')).to_have_count(rows)


@pytest.mark.e2e
@pytest.mark.usefixtures('screen')
def test_the_editor_previews_the_fields_and_the_images(page: Page):
    page.goto(f'/event/{EVENT_ID}/slideshows/{SLIDESHOW_ID}')
    preview = page.get_by_test_id('slideshow-preview-screen')
    cells = preview.locator('.slideshow-layer:last-child .slideshow-cell')
    expect(cells).to_have_count(1)
    # The time left is shown while there are other images to come.
    countdown = page.get_by_test_id('slideshow-preview-countdown')
    expect(countdown).to_be_visible()
    page.fill('[name="slideshow_rows"]', str(IMAGES))
    expect(cells).to_have_count(IMAGES)
    expect(countdown).to_be_hidden()
    page.fill('[name="slideshow_rows"]', '3')
    expect(cells).to_have_count(3)
    page.evaluate("$('[name=slideshow_format]').val('9/16').trigger('change')")
    page.check('[name="slideshow_background"][value="images"]')
    expect(cells.first).not_to_have_css('background-color', 'rgb(255, 255, 255)')

    def is_portrait() -> bool:
        box = preview.bounding_box()
        assert box
        return box['height'] > box['width']

    assert is_portrait()
    # The images change without the fields nor the format being lost.
    with page.expect_response('**/slideshow-images-sort/**'):
        page.get_by_test_id('slideshow-images-sort').click()
    expect(cells).to_have_count(3)
    assert is_portrait()
    page.get_by_test_id('slideshow-image-preview').first.click()
    expect(page.get_by_test_id('slideshow-image-modal')).to_be_visible()
    expect(page.get_by_test_id('slideshow-image')).to_have_count(IMAGES)


@pytest.mark.e2e
@pytest.mark.usefixtures('screen')
def test_the_images_are_gone_through_in_their_window(page: Page):
    page.goto(f'/event/{EVENT_ID}/slideshows/{SLIDESHOW_ID}')
    thumbnails = page.get_by_test_id('slideshow-image-preview')
    image = page.get_by_test_id('slideshow-image-modal').locator('img').last
    following = page.get_by_test_id('slideshow-image-next')

    def expect_image(index: int) -> None:
        expect(image).to_have_attribute('alt', f'{index}.png')
        expect(page.locator('.modal-title')).to_have_text(f'{index}.png')
        source = thumbnails.nth(index).locator('img').last.get_attribute('src')
        assert image.get_attribute('src') == source

    thumbnails.nth(IMAGES - 2).click()
    expect_image(IMAGES - 2)
    following.click()
    expect_image(IMAGES - 1)
    # The first image comes after the last one.
    following.click()
    expect_image(0)
    page.get_by_test_id('slideshow-image-previous').click()
    expect_image(IMAGES - 1)
    page.keyboard.press('ArrowLeft')
    expect_image(IMAGES - 2)
    page.keyboard.press('ArrowRight')
    expect_image(IMAGES - 1)
    page.keyboard.press('Escape')
    expect(following).to_be_hidden()
    # Another image opens on its own.
    thumbnails.nth(1).click()
    expect_image(1)
    following.click()
    expect_image(2)


@pytest.mark.e2e
@pytest.mark.usefixtures('screen')
def test_the_images_are_removed_from_their_window(page: Page):
    page.goto(f'/event/{EVENT_ID}/slideshows/{SLIDESHOW_ID}')
    thumbnails = page.get_by_test_id('slideshow-image-preview')
    title = page.locator('.modal-title')
    remove = page.get_by_test_id('slideshow-image-remove')
    following = page.get_by_test_id('slideshow-image-next')
    thumbnails.nth(IMAGES - 2).click()
    expect(title).to_have_text(f'{IMAGES - 2}.png')
    # The next image takes the place of the one removed, the first one after
    # the last one.
    left = list(range(IMAGES))
    for removed, shown in ((3, 4), (4, 0), (0, 1)):
        remove.click()
        expect(title).to_have_text(f'{shown}.png')
        left.remove(removed)
        expect(thumbnails.locator('img:last-child')).to_have_count(len(left))
        names = thumbnails.locator('img:last-child').evaluate_all(
            '(images) => images.map((image) => image.alt)'
        )
        assert names == [f'{index}.png' for index in left]
    page.keyboard.press('ArrowRight')
    expect(title).to_have_text('2.png')
    remove.click()
    expect(title).to_have_text('1.png')
    # The image left is alone.
    expect(following).to_be_hidden()
    remove.click()
    expect(page.locator('#modal-wrapper')).to_be_hidden()
    expect(thumbnails).to_have_count(0)


@pytest.mark.e2e
def test_the_window_of_the_screen_previews_its_fields(page: Page, screen):
    page.goto(f'/event/{EVENT_ID}/screens')
    page.locator(
        f'[hx-get="/screen-modal/update/{EVENT_ID}/{screen.id}"]'
    ).first.click()
    preview = page.get_by_test_id('slideshow-preview-screen')
    cells = preview.locator('.slideshow-layer:last-child .slideshow-cell')
    expect(cells).to_have_count(1)
    page.fill('[name="slideshow_columns"]', str(IMAGES))
    expect(cells).to_have_count(IMAGES)
    # The rows and the columns do not depend on each other, nor on the number
    # of images.
    layer = preview.locator('.slideshow-layer:last-child')
    for rows, columns in ((1, IMAGES + 1), (3, IMAGES + 1), (3, 4), (3, 2), (4, 2)):
        page.fill('[name="slideshow_rows"]', str(rows))
        page.fill('[name="slideshow_columns"]', str(columns))
        expect(cells).to_have_count(min(rows * columns, IMAGES))
        for tracks, count in (('rows', rows), ('columns', columns)):
            expect(layer).to_have_css(
                f'grid-template-{tracks}', re.compile(rf'^\S+( \S+){{{count - 1}}}$')
            )
    # The images fill the columns one after the other, from top to bottom.
    page.fill('[name="slideshow_rows"]', '2')
    page.fill('[name="slideshow_columns"]', '4')
    expect(layer).to_have_css('grid-template-rows', re.compile(r'^\S+ \S+$'))
    places = layer.evaluate("""(layer) => {
        const grid = layer.getBoundingClientRect();
        return Array.from(layer.children, (cell) => {
            const {left, top, width, height} = cell.getBoundingClientRect();
            return [
                Math.round((top - grid.top) / height),
                Math.round((left - grid.left) / width),
            ];
        });
    }""")
    assert places == [[0, 0], [1, 0], [0, 1], [1, 1], [0, 2]]
    # Without a slideshow, there is nothing to preview.
    page.evaluate("$('#modal-form [name=slideshow_id]').val('').trigger('change')")
    expect(preview).to_be_hidden()


@pytest.mark.e2e
@pytest.mark.parametrize('random', [False, True])
@pytest.mark.usefixtures('screen')
def test_the_buttons_of_the_preview_change_its_images(page: Page, random: bool):
    page.goto(f'/event/{EVENT_ID}/slideshows/{SLIDESHOW_ID}')
    page.set_checked('[name="slideshow_random"]', random)
    page.fill('[name="slideshow_delay"]', '0')
    page.fill('[name="slideshow_rows"]', '2')
    images = page.evaluate("""() => JSON.parse(
        document.getElementById('slideshow-preview-images').dataset.slideshow
    ).images.map(({url}) => url)""")
    previous = page.get_by_test_id('slideshow-preview-previous')
    following = page.get_by_test_id('slideshow-preview-next')
    layer = page.get_by_test_id('slideshow-preview-screen').locator(
        '.slideshow-layer:last-child'
    )
    expect(layer.locator('.slideshow-cell')).to_have_count(2)

    def shown() -> list[int]:
        cells = layer.evaluate(
            '(layer) => Array.from(layer.children, (cell) => cell.dataset.image)'
        )
        return [images.index(image) for image in cells]

    def click(button: Locator) -> list[int]:
        before = shown()
        button.click()
        # The same images are drawn again before the other ones are loaded.
        for _attempt in range(100):
            if (after := shown()) != before:
                return after
            page.wait_for_timeout(100)
        raise AssertionError(f'The images {before} did not change')

    pages = [shown()]
    # Without a delay, nothing changes by itself and no time is left.
    expect(page.get_by_test_id('slideshow-preview-countdown')).to_be_hidden()
    pages += [click(following) for _ in range(3)]
    if not random:
        first = pages[0][0]
        assert pages == [
            [(first + 2 * turn + cell) % IMAGES for cell in range(2)]
            for turn in range(4)
        ]
    assert [click(previous) for _ in range(3)] == pages[-2::-1]
    assert [click(following) for _ in range(3)] == pages[1:]
    # All the images are shown: there are no others to go to.
    page.fill('[name="slideshow_rows"]', str(IMAGES))
    expect(following).to_be_disabled()
    expect(previous).to_be_disabled()


@pytest.mark.e2e
@pytest.mark.usefixtures('screen')
def test_the_images_of_a_screen_without_a_delay_do_not_change(
    api_request_context: APIRequestContext, lan_page: Page
):
    still = TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        'Still',
        ScreenType.SLIDESHOW,
        SETTINGS | {'slideshow_delay': '0'},
    )
    lan_page.goto(f'/view/screen/{EVENT_ID}/{still.uniq_id}')
    cell = lan_page.locator('.slideshow-cell')
    expect(cell).to_have_count(1)
    image = cell.get_attribute('data-image')
    lan_page.wait_for_timeout(2500)
    expect(cell).to_have_count(1)
    assert cell.get_attribute('data-image') == image


@pytest.mark.e2e
@pytest.mark.parametrize('random', [False, True])
@pytest.mark.usefixtures('screen')
def test_the_columns_of_the_preview_shift(page: Page, random: bool):
    page.goto(f'/event/{EVENT_ID}/slideshows/{SLIDESHOW_ID}')
    page.set_checked('[name="slideshow_random"]', random)
    page.fill('[name="slideshow_delay"]', '0')
    page.fill('[name="slideshow_rows"]', '2')
    page.fill('[name="slideshow_columns"]', '2')
    stage = page.get_by_test_id('slideshow-preview-screen')
    layer = stage.locator('.slideshow-layer:last-child')
    expect(layer.locator('.slideshow-cell')).to_have_count(4)
    page.evaluate(
        "$('[name=slideshow_columns_transition]').val('shift').trigger('change')"
    )

    def images() -> list[str]:
        return layer.evaluate(
            '(layer) => Array.from(layer.children, (cell) => cell.dataset.image)'
        )

    def click(name: str) -> list[str]:
        # Once the previous transition is over.
        expect(stage.locator('.slideshow-layer')).to_have_count(1)
        before = images()
        page.get_by_test_id(f'slideshow-preview-{name}').click()
        # The same images are drawn again before the other ones are loaded.
        expect(layer.locator('.slideshow-cell').first).not_to_have_attribute(
            'data-image', before[0]
        )
        return images()

    pages = [click('next') for _ in range(4)]
    for left, right in pairwise(pages):
        # The second column becomes the first one.
        assert right[:2] == left[2:]
        assert len(set(right)) == 4
    assert [click('previous') for _ in range(3)] == pages[-2::-1]


@pytest.mark.e2e
@pytest.mark.parametrize('editor', [False, True])
def test_a_single_column_has_no_multi_column_transition(
    page: Page, screen, editor: bool
):
    url = (
        f'/event/{EVENT_ID}/slideshows/{SLIDESHOW_ID}'
        if editor
        else f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
    )
    page.goto(url)
    form = page.locator('form:has([name="slideshow_columns"])')
    columns = form.locator('[name="slideshow_columns"]')
    change = form.locator('[name="slideshow_columns_transition"]')
    columns.fill('2')
    expect(change).to_be_enabled()
    change.evaluate("(select) => $(select).val('shift').trigger('change')")
    columns.fill('1')
    expect(change).to_be_disabled()
    with page.expect_response(
        lambda response: response.request.method in ('POST', 'PATCH')
    ):
        page.get_by_role('button', name='Save').click()
    TestUtils.wait_for_htmx_idle(page)
    # The choice made is kept.
    page.goto(url)
    expect(change).to_be_disabled()
    expect(change).to_have_value('shift')


@pytest.mark.e2e
def test_the_buttons_of_a_screen_change_its_images(page: Page, screen):
    page.goto(f'/event/{EVENT_ID}/screens')
    edit = page.locator(f'[hx-get="/screen-modal/update/{EVENT_ID}/{screen.id}"]').first
    url = f'/view/screen/{EVENT_ID}/{screen.uniq_id}'

    def save(navigation: bool) -> None:
        edit.click()
        # The images still change with the buttons.
        page.fill('#modal-form [name="slideshow_delay"]', '0')
        expect(
            page.locator('#modal-form [name="slideshow_transition"]')
        ).to_be_enabled()
        page.set_checked('#modal-form [name="slideshow_navigation"]', navigation)
        with page.expect_response(f'**/screen-update/{EVENT_ID}/{screen.id}'):
            page.locator('[type="submit"][form="modal-form"]').click()
        expect(page.locator('#modal-form')).to_be_hidden()

    save(True)
    page.goto(url)
    image = page.locator(
        '#slideshow-screen .slideshow-layer:last-child .slideshow-cell'
    )
    first = image.get_attribute('data-image')
    assert first is not None
    page.locator('#slideshow-navigation [data-step="1"]').click()
    expect(image).not_to_have_attribute('data-image', first)
    page.locator('#slideshow-navigation [data-step="-1"]').click()
    expect(image).to_have_attribute('data-image', first)
    page.goto(f'/event/{EVENT_ID}/screens')
    save(False)
    page.goto(url)
    expect(image).to_have_count(1)
    expect(page.locator('#slideshow-navigation')).to_have_count(0)
