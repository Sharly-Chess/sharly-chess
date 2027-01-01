"""The PDF documents of the image screens: uploaded in the form of the screen,
then gone through with the arrows of the screen."""

import re
from io import BytesIO

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import APIRequestContext, FilePayload, Page, expect

from tests.test_config import ScreenType, TestUtils
from tests.unit.pdf_documents import data_uri, protected_pdf

EVENT_ID = 'event-test-image-screen-pdf'
PAGES = 5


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
    expect(pages).to_be_visible()
    expect(modal.locator('#pdf-page-count')).to_contain_text(str(PAGES))
    # The preview shows the first pages, laid out as the fields say.
    shown = preview.locator('.slideshow-cell')
    expect(shown).to_have_count(1)
    expect(shown).to_have_attribute('data-image', re.compile('^data:image/jpeg'))
    first = shown.get_attribute('data-image') or ''
    columns = modal.locator('[name="slideshow_columns"]')
    expect(columns).to_be_visible()
    columns.fill('3')
    expect(shown).to_have_count(3)
    pages.fill('2, 4-')
    pages.blur()
    expect(shown.first).not_to_have_attribute('data-image', first)
    columns.fill('1')
    expect(shown).to_have_count(1)
    # It has a button of its own.
    expect(modal.locator('#background-image-remove')).to_be_hidden()
    remove = modal.get_by_role('button', name='Remove the PDF')
    remove.click()
    expect(upload).to_have_value('')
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
    expect_pages(page, [2], first=True)
    page.get_by_test_id('image-screen-next').click()
    expect_pages(page, [4])
    # The page is kept when the screen is drawn again.
    page.evaluate("htmx.ajax('GET', location.pathname, {target: 'body'})")
    TestUtils.wait_for_htmx_idle(page)
    # Once the refresh has settled.
    page.wait_for_timeout(200)
    expect_pages(page, [4])
    page.get_by_test_id('image-screen-next').click()
    expect_pages(page, [5], last=True)
    page.get_by_test_id('image-screen-previous').click()
    expect_pages(page, [4])


def expect_pages(
    page: Page, numbers: list[int], first: bool = False, last: bool = False
) -> None:
    """The pages shown once they have slid, and whether the arrows lead on."""
    cells = page.locator('.pdf-strip > .slideshow-cell')
    expect(cells).to_have_count(len(numbers))
    for index, number in enumerate(numbers):
        expect(cells.nth(index)).to_have_attribute(
            'data-image', re.compile(rf'/{number}\?v=')
        )
    previous = page.get_by_test_id('image-screen-previous')
    following = page.get_by_test_id('image-screen-next')
    expect(previous).to_be_enabled(enabled=not first)
    expect(following).to_be_enabled(enabled=not last)


def expect_grid(page: Page, columns: list[list[int]]) -> None:
    """The pages in view once they have slid, from top to bottom in each
    column."""
    cells = page.locator('.pdf-strip > .slideshow-cell')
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


@pytest.mark.e2e
@pytest.mark.parametrize(
    ('rows', 'columns', 'steps'),
    [
        (1, 2, [[1, 2], [2, 3], [3, 4], [4, 5]]),
        (2, 2, [[1, 2, 3, 4], [3, 4, 5]]),
        (2, 1, [[1, 2], [3, 4], [5]]),
        (3, 1, [[1, 2, 3], [4, 5]]),
    ],
)
def test_the_arrows_move_on_by_one_column(
    page: Page,
    api_request_context: APIRequestContext,
    rows: int,
    columns: int,
    steps: list[list[int]],
) -> None:
    TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        'Rules',
        ScreenType.IMAGE,
        {
            'public': True,
            'background_image_upload': data_uri(document()),
            'slideshow_rows': str(rows),
            'slideshow_columns': str(columns),
        },
    )
    page.goto(f'/view/screen/{EVENT_ID}/rules')
    expect_pages(page, steps[0], first=True)
    for step, numbers in enumerate(steps[1:], start=2):
        page.get_by_test_id('image-screen-next').click()
        expect_pages(page, numbers, last=step == len(steps))
        # A column that is not full does not change the grid.
        expect_grid(
            page,
            [numbers[start : start + rows] for start in range(0, len(numbers), rows)],
        )
    # Several clicks in a row, without waiting for the pages to slide.
    for _step in steps[1:]:
        page.get_by_test_id('image-screen-previous').click()
    expect_pages(page, steps[0], first=True)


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
    screen = TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        'Rules',
        ScreenType.IMAGE,
        {
            'public': True,
            'background_image_upload': data_uri(document()),
            'slideshow_rows': str(rows),
            'slideshow_columns': str(columns),
        },
    )
    page.goto(f'/view/screen/{EVENT_ID}/rules')
    expect_grid(page, grid)
    size = page.viewport_size
    box = page.locator('.pdf-strip > .slideshow-cell').first.bounding_box()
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
