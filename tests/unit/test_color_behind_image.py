"""The colour an image is laid on, whatever the image."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from common.background import color_behind_image

pytestmark = pytest.mark.unit

CLEAR = (0, 0, 0, 0)
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">{}</svg>'


def png(background, ink=None, box=(60, 30, 140, 70)) -> bytes:
    image = Image.new('RGBA', (200, 100), background)
    if ink:
        ImageDraw.Draw(image).rectangle(box, fill=ink)
    buffer = BytesIO()
    image.save(buffer, 'PNG')
    return buffer.getvalue()


@pytest.mark.parametrize(
    ('image', 'color'),
    [
        # The border, when there is one.
        (png('red', 'blue'), '#FF0000'),
        # A shade of the ink that it stands out on, however little ink.
        (png(CLEAR, (0, 0, 160, 255)), '#E6E6F6'),
        (png(CLEAR, 'white'), '#262626'),
        (png(CLEAR, (0, 0, 160, 255), box=(1, 1, 3, 3)), '#E6E6F6'),
        (png(CLEAR, (0, 0, 160, 40)), '#E6E6F6'),
        (png(CLEAR), '#FFFFFF'),
    ],
)
def test_images(image: bytes, color: str) -> None:
    assert color_behind_image(image) == color


@pytest.mark.parametrize(
    ('content', 'color'),
    [
        ('<rect width="100%" height="100%" fill="#123456"/><circle/>', '#123456'),
        ('<rect width="10" height="10" style="fill: navy"/>', '#000080'),
        ('<path fill="#0a0"/>', '#E6F6E6'),
        ('<path fill="white"/>', '#262626'),
        ('<circle fill="blue"/><rect width="10" height="10" fill="red"/>', None),
        ('<path/>', '#E6E6E6'),
        ('<<', '#E6E6E6'),
    ],
)
def test_drawings(content: str, color: str | None) -> None:
    found = color_behind_image(SVG.format(content).encode())
    assert found == color if color else found != '#FF0000'


def test_unreadable_file() -> None:
    assert color_behind_image(b'nothing') == '#FFFFFF'
