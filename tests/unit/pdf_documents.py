"""PDF documents for the tests."""

import base64
import io

import pypdfium2


def pdf(*sizes: tuple[int, int]) -> bytes:
    """A document with a blank page of each size, in points."""
    document = pypdfium2.PdfDocument.new()
    for width, height in sizes:
        document.new_page(width, height)
    buffer = io.BytesIO()
    document.save(buffer)
    document.close()
    return buffer.getvalue()


def protected_pdf() -> bytes:
    """A document that asks for a password."""
    objects = [
        b'<</Type/Catalog/Pages 2 0 R>>',
        b'<</Type/Pages/Kids[3 0 R]/Count 1>>',
        b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 100 100]>>',
        b'<</Filter/Standard/V 1/R 2/P -4/O<%s>/U<%s>>>' % (b'11' * 32, b'22' * 32),
    ]
    content = b'%PDF-1.4\n'
    offsets = []
    for number, value in enumerate(objects, start=1):
        offsets.append(len(content))
        content += b'%d 0 obj%s endobj\n' % (number, value)
    table = len(content)
    content += b'xref\n0 5\n0000000000 65535 f \n'
    content += b''.join(b'%010d 00000 n \n' % offset for offset in offsets)
    identifier = b'33' * 16
    content += (
        b'trailer<</Size 5/Root 1 0 R/Encrypt 4 0 R/ID[<%s><%s>]>>\n'
        b'startxref\n%d\n%%%%EOF' % (identifier, identifier, table)
    )
    return content


def data_uri(content: bytes) -> str:
    return f'data:application/pdf;base64,{base64.b64encode(content).decode()}'
