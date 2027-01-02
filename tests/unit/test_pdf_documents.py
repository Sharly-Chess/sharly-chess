"""The documents of the PDF screens: their pages, drawn and chosen."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from PIL import Image

from common.i18n import locale_set_to
from data.screens.pdf import MAX_PAGE_SIDE, PdfDocument, PdfError, shown_pages
from tests.unit.pdf_documents import pdf, protected_pdf

pytestmark = pytest.mark.unit


def test_the_pages_are_drawn_as_images() -> None:
    document = PdfDocument(pdf((200, 100), (100, 400)))
    assert document.page_count == 2
    # The library is only called by one thread at a time.
    with ThreadPoolExecutor(4) as pool:
        images = list(pool.map(document.page_image, [1, 2] * 4))
    sizes = [Image.open(BytesIO(image)).size for image in images[:2]]
    assert sizes == [
        (MAX_PAGE_SIDE, MAX_PAGE_SIDE // 2),
        (MAX_PAGE_SIDE // 4, MAX_PAGE_SIDE),
    ]
    with pytest.raises(PdfError):
        document.page_image(3)


def test_a_document_that_cannot_be_read_says_why() -> None:
    with locale_set_to('en'):
        with pytest.raises(PdfError, match='not a PDF'):
            _ = PdfDocument(b'nope').page_count
        with pytest.raises(PdfError, match='password'):
            _ = PdfDocument(protected_pdf()).page_count


@pytest.mark.parametrize(
    ('text', 'pages'),
    [
        (None, [1, 2, 3, 4, 5]),
        (' ', [1, 2, 3, 4, 5]),
        ('1-3, 5', [1, 2, 3, 5]),
        ('4,1 - 2,', [4, 1, 2]),
        ('2,1-3', [2, 1, 3]),
        ('-3', [1, 2, 3]),
        ('2-', [2, 3, 4, 5]),
        ('4 -, - 2', [4, 5, 1, 2]),
        ('7-', []),
        # The pages that a live update asks for in vain.
        ('4-9', [4, 5]),
        ('7', []),
    ],
)
def test_the_pages_chosen(text: str | None, pages: list[int]) -> None:
    assert shown_pages(text, 5) == pages


@pytest.mark.parametrize(
    'text', ['0', '3-1', '-', '-0', '0-', '1--2', 'a', '1;2', '1-2-3']
)
def test_pages_that_cannot_be_read(text: str) -> None:
    with pytest.raises(ValueError):
        shown_pages(text, 5)
