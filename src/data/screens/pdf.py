"""The PDF documents shown by the PDF screens: stored with their screen in the
event, and sent to the browsers as images, one for each page."""

import hashlib
import io
import re
import threading
from dataclasses import dataclass, field
from functools import cached_property, lru_cache

import pypdfium2
import pypdfium2.raw

from common.exception import SharlyChessException
from common.i18n import _

#: The size of the largest document, stored in the event and read with it.
MAX_PDF_BYTES: int = 2 * 1024 * 1024
#: The largest side of the images of the pages, in pixels.
MAX_PAGE_SIDE: int = 2560
JPEG_QUALITY: int = 90
#: The pages kept in memory once drawn, for all the devices that show them.
CACHED_PAGES: int = 64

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

    def page_image(self, page: int) -> bytes:
        """The page number *page*, counted from 1, as a JPEG image. Raises a
        ``PdfError`` when it cannot be drawn."""
        with _library_lock:
            return _page_image(self, page)


def _open(document: PdfDocument) -> pypdfium2.PdfDocument:
    try:
        return pypdfium2.PdfDocument(document.data)
    except pypdfium2.PdfiumError as error:
        if getattr(error, 'err_code', None) == pypdfium2.raw.FPDF_ERR_PASSWORD:
            raise PdfError(
                _('This PDF document is protected by a password.')
            ) from error
        raise PdfError(_('This file is not a PDF document.')) from error


# Both are called with the lock held.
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
def _page_image(document: PdfDocument, page: int) -> bytes:
    pdf = _open(document)
    try:
        # What was typed in the fields of a form is drawn too.
        pdf.init_forms()
        pdf_page = pdf[page - 1]
        side = max(pdf_page.get_size())
        if side <= 0:
            raise PdfError(_('This page cannot be shown.'))
        image = pdf_page.render(scale=MAX_PAGE_SIDE / side).to_pil().convert('RGB')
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
