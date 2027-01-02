"""The PDF documents of the image screens: uploaded in the form of the screen,
then gone through with the buttons of the screen."""

import re
from io import BytesIO

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import APIRequestContext, FilePayload, Page, expect

from tests.test_config import ScreenType, TestUtils
from tests.unit.pdf_documents import data_uri, protected_pdf

EVENT_ID = 'event-test-image-screen-pdf'
PAGES = 5
ONE_PIXEL_PNG = (
    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4'
    '2mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=='
)


def document() -> bytes:
    """A document whose pages show their numbers, portrait then landscape."""
    pages = []
    for number in range(1, PAGES + 1):
        page = Image.new('RGB', (600, 850) if number % 2 else (850, 600), 'white')
        ImageDraw.Draw(page).text((250, 250), str(number), 'black', font_size=200)
        pages.append(page)
    buffer = BytesIO()
    pages[0].save(buffer, 'PDF', save_all=True, append_images=pages[1:])
    return buffer.getvalue()


def file(name: str, content: bytes) -> FilePayload:
    return FilePayload(name=name, mimeType='application/pdf', buffer=content)


@pytest.fixture(autouse=True)
def event(api_request_context: APIRequestContext):
    TestUtils.create_event(
        EVENT_ID,
        via_api_request_context=api_request_context,
        overrides={'public': True},
    )
    yield
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api_request_context)


@pytest.mark.e2e
def test_a_document_is_uploaded_and_gone_through(page: Page) -> None:
    page.goto(f'/event/{EVENT_ID}/screens')
    page.get_by_text('Create a screen').first.click()
    page.locator('[data-testid="create-screen-type-image"]').click()
    modal = page.locator('.modal-dialog')
    expect(modal).to_be_visible()
    TestUtils.wait_for_htmx_idle(page)
    upload = modal.locator('[name="background_image_upload"]')
    file_input = modal.locator('#background-image-file')
    alert = modal.locator('#background-image-alert')
    pages = modal.locator('[name="pdf_pages"]')
    preview = modal.locator('.slideshow-preview-screen')
    expect(pages).to_be_hidden()

    for name, content, message in (
        ('rules.pdf', b'nope', 'not a PDF'),
        ('locked.pdf', protected_pdf(), 'password'),
        ('large.pdf', b'%PDF' + b' ' * 2 * 1024 * 1024, 'too large'),
    ):
        file_input.set_input_files(files=[file(name, content)])
        expect(alert).to_contain_text(message)
        expect(upload).to_have_value('')
    expect(pages).to_be_hidden()

    file_input.set_input_files(files=[file('rules.pdf', document())])
    expect(upload).to_have_value(re.compile('^data:application/pdf;base64,'))
    expect(alert).to_be_hidden()
    file_name = modal.locator('[name="background_image_name"]')
    expect(file_name).to_have_value('rules')
    expect(pages).to_be_visible()
    expect(modal.locator('#pdf-page-count')).to_contain_text(str(PAGES))
    # The preview shows the first pages, laid out as the fields say.
    shown = preview.locator('.slideshow-layer:last-child > .slideshow-cell')
    expect(shown).to_have_count(1)
    expect(shown).to_have_attribute('data-image', 'page 1')
    expect(shown).to_have_attribute('style', re.compile('data:image/jpeg'))
    columns = modal.locator('[name="slideshow_columns"]')
    expect(columns).to_be_visible()
    columns.fill('3')
    expect(shown).to_have_count(3)
    pages.fill('2, 4-')
    pages.blur()
    expect(shown.first).to_have_attribute('data-image', 'page 2')
    columns.fill('1')
    expect(shown).to_have_count(1)
    # It has a button of its own.
    expect(modal.locator('#background-image-remove')).to_be_hidden()
    remove = modal.get_by_role('button', name='Remove the PDF')
    remove.click()
    expect(upload).to_have_value('')
    expect(file_name).to_have_value('')
    expect(remove).to_be_hidden()
    expect(pages).to_be_hidden()
    file_input.set_input_files(files=[file('rules.pdf', document())])
    expect(pages).to_be_visible()
    pages.fill('2, 4-')

    modal.locator('[name="name"]').fill('Rules')
    modal.locator('button[type="submit"]').first.click()
    expect(modal).to_be_hidden()
    card = page.locator('.screen-image-thumbnail').first
    expect(card).to_have_attribute('style', re.compile(r'/pdf-page/.*/2\?v='))

    page.goto(f'/view/screen/{EVENT_ID}/rules')
    expect_pages(page, [2])
    click(page, 1)
    expect_pages(page, [4])
    # The page is kept when the screen is drawn again.
    page.evaluate("htmx.ajax('GET', location.pathname, {target: 'body'})")
    TestUtils.wait_for_htmx_idle(page)
    # Once the refresh has settled.
    page.wait_for_timeout(200)
    expect_pages(page, [4])
    click(page, 1)
    expect_pages(page, [5])
    click(page, -1)
    expect_pages(page, [4])


CELLS = '#slideshow-screen > .slideshow-layer:last-child > .slideshow-cell'


def click(page: Page, step: int) -> None:
    page.locator(f'#slideshow-navigation [data-step="{step}"]').click()


def expect_pages(page: Page, numbers: list[int]) -> None:
    """The pages shown, once the previous ones have left."""
    cells = page.locator(CELLS)
    expect(cells).to_have_count(len(numbers))
    for index, number in enumerate(numbers):
        expect(cells.nth(index)).to_have_attribute(
            'data-image', re.compile(rf'/{number}\?v=')
        )
    expect(page.locator('#slideshow-screen > .slideshow-layer')).to_have_count(1)


def expect_grid(page: Page, columns: list[list[int]]) -> None:
    """The pages in view once they have slid, from top to bottom in each
    column."""
    cells = page.locator(CELLS)
    expect(cells).to_have_count(sum(map(len, columns)))
    found: dict[int, dict[int, int]] = {}
    for cell in cells.all():
        box = cell.bounding_box()
        match = re.search(r'/(\d+)\?v=', cell.get_attribute('data-image') or '')
        assert box and match
        found.setdefault(round(box['x']), {})[round(box['y'])] = int(match[1])
    assert [
        [pages[y] for y in sorted(pages)] for _x, pages in sorted(found.items())
    ] == columns


def create_screen(
    api_request_context: APIRequestContext, rows: int, columns: int, **fields: str
):
    return TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        'Rules',
        ScreenType.IMAGE,
        {
            'public': True,
            'background_image_upload': data_uri(document()),
            'slideshow_rows': str(rows),
            'slideshow_columns': str(columns),
        }
        | fields,
    )


@pytest.mark.e2e
@pytest.mark.parametrize(
    ('rows', 'columns', 'change', 'steps'),
    [
        (1, 2, 'shift', [[1, 2], [2, 3], [3, 4], [4, 5]]),
        (2, 2, 'shift', [[1, 2, 3, 4], [3, 4, 5]]),
        (2, 1, 'shift', [[1, 2], [3, 4], [5]]),
        (1, 2, 'replace', [[1, 2], [3, 4], [5]]),
        (2, 2, 'replace', [[1, 2, 3, 4], [5]]),
    ],
)
def test_the_buttons_change_the_pages(
    page: Page,
    api_request_context: APIRequestContext,
    rows: int,
    columns: int,
    change: str,
    steps: list[list[int]],
) -> None:
    create_screen(
        api_request_context,
        rows,
        columns,
        slideshow_delay='0',
        slideshow_transition='slide',
        slideshow_columns_transition=change,
        slideshow_navigation='on',
    )
    page.goto(f'/view/screen/{EVENT_ID}/rules')
    expect_pages(page, steps[0])
    # The first pages come after the last ones, and the other way round.
    for numbers in [*steps[1:], steps[0]]:
        click(page, 1)
        expect_pages(page, numbers)
        # A column that is not full does not change the grid.
        expect_grid(
            page,
            [numbers[start : start + rows] for start in range(0, len(numbers), rows)],
        )
    for numbers in reversed(steps):
        click(page, -1)
        expect_pages(page, numbers)


@pytest.mark.e2e
def test_the_pages_follow_one_another_with_a_delay(
    page: Page, api_request_context: APIRequestContext
) -> None:
    create_screen(
        api_request_context,
        1,
        3,
        slideshow_delay='1',
        slideshow_transition='none',
        slideshow_columns_transition='replace',
    )
    page.goto(f'/view/screen/{EVENT_ID}/rules')
    expect(page.locator('#slideshow-navigation')).to_have_count(0)
    for numbers in ([1, 2, 3], [4, 5], [1, 2, 3]):
        expect_pages(page, numbers)


@pytest.mark.e2e
def test_a_rotator_shows_all_the_pages_before_its_next_screen(
    page: Page, api_request_context: APIRequestContext
) -> None:
    rules = create_screen(
        api_request_context,
        1,
        2,
        slideshow_delay='1',
        slideshow_transition='none',
        slideshow_columns_transition='replace',
    )
    poster = TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        'Poster',
        ScreenType.IMAGE,
        {'public': True, 'background_image_upload': ONE_PIXEL_PNG},
    )
    rotator_id = TestUtils.create_rotator(
        api_request_context,
        EVENT_ID,
        'Hall',
        {'delay': '2'},
        screen_ids=[rules.id, poster.id],
    )
    page.goto(f'/view/rotator/{EVENT_ID}/{rotator_id}')
    # The pages start from the first ones each time the screen comes back.
    for _turn in range(2):
        for numbers in ([1, 2], [3, 4], [5]):
            expect_pages(page, numbers)
        expect(page.locator('.image-screen')).to_be_visible()


@pytest.mark.e2e
def test_the_window_sets_how_the_pages_change(
    page: Page, api_request_context: APIRequestContext
) -> None:
    screen = create_screen(api_request_context, 1, 2)
    page.goto(f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true')
    sequence = page.get_by_test_id('pdf-sequence')
    expect(sequence).to_be_visible()
    shown = page.locator('.slideshow-preview-screen .slideshow-layer:last-child')

    def expect_preview(*numbers: int) -> None:
        for index, number in enumerate(numbers):
            expect(shown.locator('.slideshow-cell').nth(index)).to_have_attribute(
                'data-image', f'page {number}'
            )

    expect_preview(1, 2)
    page.get_by_test_id('slideshow-preview-next').click()
    expect_preview(2, 3)
    columns = page.locator('[name="slideshow_columns"]')
    change = page.locator('[name="slideshow_columns_transition"]')
    expect(change).to_be_enabled()
    columns.fill('1')
    expect(change).to_be_disabled()
    page.fill('[name="slideshow_delay"]', '30')
    with page.expect_response(f'**/screen-update/{EVENT_ID}/{screen.id}'):
        page.locator('[type="submit"][form="modal-form"]').click()
    expect(page.locator('#modal-form')).to_be_hidden()
    # What a single column does not use is kept.
    page.goto(f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true')
    expect(change).to_be_disabled()
    expect(change).to_have_value('shift')
    expect(page.locator('[name="slideshow_delay"]')).to_have_value('30')
    # An image has no pages.
    page.get_by_role('button', name='Remove the PDF').click()
    expect(sequence).to_be_hidden()
    expect(page.get_by_test_id('slideshow-preview-next')).to_be_hidden()


@pytest.mark.e2e
@pytest.mark.parametrize(
    ('rows', 'columns', 'grid'),
    [
        (3, 3, [[1, 2, 3], [4, 5]]),
        (2, 6, [[1, 2], [3, 4], [5]]),
        (1, 6, [[1], [2], [3], [4], [5]]),
        (6, 1, [[1, 2, 3, 4, 5]]),
    ],
)
def test_a_short_document_keeps_the_grid(
    page: Page,
    api_request_context: APIRequestContext,
    rows: int,
    columns: int,
    grid: list[list[int]],
) -> None:
    """The rows do not depend on the columns, nor the columns on the rows: the
    room of the pages that the document does not have is left empty."""
    screen = create_screen(api_request_context, rows, columns)
    page.goto(f'/view/screen/{EVENT_ID}/rules')
    expect_grid(page, grid)
    size = page.viewport_size
    box = page.locator(CELLS).first.bounding_box()
    assert size and box
    assert box['width'] == pytest.approx(size['width'] / columns, abs=1)
    assert box['height'] == pytest.approx(size['height'] / rows, abs=1)

    page.goto(f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true')
    cells = page.locator('.slideshow-preview-screen .slideshow-cell')
    expect(cells).to_have_count(PAGES)
    preview = page.locator('.slideshow-preview-screen').bounding_box()
    box = cells.first.bounding_box()
    assert preview and box
    assert box['width'] == pytest.approx(preview['width'] / columns, abs=2)
    assert box['height'] == pytest.approx(preview['height'] / rows, abs=2)
