"""The PDF documents shown by the image screens: stored with their screen in the
event like the uploaded images, and sent to the browsers as images, one for each
page."""

import hashlib
import io
import re
import threading
from dataclasses import dataclass, field
from functools import cached_property, lru_cache

import pypdfium2
import pypdfium2.raw

from common.background import color_behind_image, inline_image_data
from common.exception import SharlyChessException
from common.i18n import _, ngettext

#: How the data: URI of an uploaded document starts.
PDF_DATA_URI_PREFIX: str = 'data:application/pdf'
#: The size of the largest document, stored in the event and read with it.
MAX_PDF_BYTES: int = 2 * 1024 * 1024
#: The largest side of the images of the pages, in pixels.
MAX_PAGE_SIDE: int = 2560
JPEG_QUALITY: int = 90
#: The pages kept in memory once drawn, for all the devices that show them.
CACHED_PAGES: int = 64
#: The largest side of a page drawn to read its colour, and the colours kept.
COLOR_PAGE_SIDE: int = 256
CACHED_COLORS: int = 1024

_PAGES_RE: re.Pattern[str] = re.compile(r'(\d{1,6})|(\d{1,6})?\s*-\s*(\d{1,6})?')
#: The PDF library must not be called by several threads at a time.
_library_lock: threading.Lock = threading.Lock()


class PdfError(SharlyChessException):
    """Raised when a document cannot be shown, with a message for the user."""


@dataclass(frozen=True)
class PdfDocument:
    """A PDF document, told from the others by its contents."""

    data: bytes = field(compare=False, repr=False)

    digest: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'digest', hashlib.sha256(self.data).hexdigest())

    @property
    def version(self) -> str:
        """Changes with the document, for the browsers to keep its pages until
        then."""
        return self.digest[:16]

    @cached_property
    def page_count(self) -> int:
        """Raises a ``PdfError`` when the document cannot be read."""
        with _library_lock:
            return _page_count(self)

    def page_image(self, page: int, largest_side: int = MAX_PAGE_SIDE) -> bytes:
        """The page number *page*, counted from 1, as a JPEG image whose largest
        side has *largest_side* pixels. Raises a ``PdfError`` when it cannot be
        drawn."""
        with _library_lock:
            return _page_image(self, page, largest_side)

    def page_color(self, page: int) -> str:
        """The colour that the page number *page* is laid on, that of its
        edges, in #rrggbb format."""
        with _library_lock:
            return _page_color(self, page)


def is_uploaded_pdf(image: str | None) -> bool:
    """Whether what an image screen shows was uploaded as a PDF document."""
    return bool(image and image.startswith(PDF_DATA_URI_PREFIX))


def uploaded_pdf(image: str) -> PdfDocument:
    """The document held by the data: URI *image*, which can be shown. Raises
    a ``PdfError`` when it cannot."""
    document = PdfDocument(inline_image_data(image) or b'')
    if len(document.data) > MAX_PDF_BYTES:
        raise PdfError(_('The PDF document is too large (max 2 MB).'))
    # Reading the number of pages tells whether the document can be opened.
    if not document.page_count:
        raise PdfError(_('This PDF document has no page.'))
    return document


def _open(document: PdfDocument) -> pypdfium2.PdfDocument:
    try:
        return pypdfium2.PdfDocument(document.data)
    except pypdfium2.PdfiumError as error:
        if getattr(error, 'err_code', None) == pypdfium2.raw.FPDF_ERR_PASSWORD:
            raise PdfError(
                _('This PDF document is protected by a password.')
            ) from error
        raise PdfError(_('This file is not a PDF document.')) from error


# These are called with the lock held.
@lru_cache(maxsize=CACHED_PAGES)
def _page_count(document: PdfDocument) -> int:
    pdf = _open(document)
    try:
        count = len(pdf)
    finally:
        pdf.close()
    if not count:
        raise PdfError(_('This PDF document has no page.'))
    return count


@lru_cache(maxsize=CACHED_PAGES)
def _page_image(document: PdfDocument, page: int, largest_side: int) -> bytes:
    return _drawn_page(document, page, largest_side)


@lru_cache(maxsize=CACHED_COLORS)
def _page_color(document: PdfDocument, page: int) -> str:
    try:
        return color_behind_image(_drawn_page(document, page, COLOR_PAGE_SIDE))
    except PdfError:
        return color_behind_image(b'')


def _drawn_page(document: PdfDocument, page: int, largest_side: int) -> bytes:
    pdf = _open(document)
    try:
        # What was typed in the fields of a form is drawn too.
        pdf.init_forms()
        pdf_page = pdf[page - 1]
        side = max(pdf_page.get_size())
        if side <= 0:
            raise PdfError(_('This page cannot be shown.'))
        image = pdf_page.render(scale=largest_side / side).to_pil().convert('RGB')
    except (pypdfium2.PdfiumError, IndexError) as error:
        raise PdfError(_('This page cannot be shown.')) from error
    finally:
        pdf.close()
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=JPEG_QUALITY)
    return buffer.getvalue()


def parse_pages(text: str | None) -> list[tuple[int, int | None]]:
    """The ranges of pages written in *text* (``1-3, 5``), none when it is
    empty. A range may leave out its first page (``-3``) or its last one
    (``5-``), then ``None``: it goes from the start, or to the end.
    Raises a ``ValueError`` when it cannot be read."""
    ranges: list[tuple[int, int | None]] = []
    for part in (text or '').split(','):
        if not (part := part.strip()):
            continue
        match = _PAGES_RE.fullmatch(part)
        if not match or part == '-':
            raise ValueError(part)
        first = int(match[1] or match[2] or 1)
        last = int(match[1] or match[3]) if match[1] or match[3] else None
        if first < 1 or (last is not None and last < first):
            raise ValueError(part)
        ranges.append((first, last))
    return ranges


def check_pages(text: str | None, page_count: int) -> str | None:
    """What is wrong with the pages chosen by *text* among those of a
    document, ``None`` when they can all be shown."""
    try:
        ranges = parse_pages(text)
    except ValueError:
        return _('Invalid pages (expected format: -3, 5, 8-).')
    if any((last or first) > page_count for first, last in ranges):
        return ngettext(
            'The document only has {count} page.',
            'The document only has {count} pages.',
            page_count,
        ).format(count=page_count)
    return None


def shown_pages(text: str | None, page_count: int) -> list[int]:
    """The pages chosen by *text* among those of a document, in the order they
    are shown and once each: all of them when *text* chooses none."""
    ranges = parse_pages(text) or [(1, None)]
    return list(
        dict.fromkeys(
            page
            for first, last in ranges
            for page in range(first, min(last or page_count, page_count) + 1)
        )
    )
