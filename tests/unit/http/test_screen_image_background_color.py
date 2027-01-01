"""The background of an image screen, chosen as that of the slideshows: a
blurred copy of the image, a single colour, or the colour of the image itself,
which is read from it (see `common.background.color_behind_image`).
"""

import base64
import re
from collections.abc import Iterator
from io import BytesIO
from random import Random

import pytest
from PIL import Image, ImageDraw

from common import hexa_to_rgb
from common.background import (
    inline_image_data,
    uploaded_image_is_an_image,
)
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredScreen
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.client import ApiClient
from tests.unit.http.events import EventUnderTest

EVENT_ID = 'test-screen-image-color-http'
EVENT = EventUnderTest(EVENT_ID)
BORDER = (31, 61, 122)
BORDER_HEXA = '#1F3D7A'
OTHER_BORDER = (255, 255, 255)
# The colour a photograph of its own averages out to, its pixels being drawn
# at random over the whole range of each channel.
MID_GREY = (128, 128, 128)


def _bordered(color: tuple[int, int, int] = BORDER, format_: str = 'PNG') -> bytes:
    """A poster: a white sheet laid on a flat *color*, as every image
    screen the colour is read from."""
    image = Image.new('RGB', (400, 300), color)
    ImageDraw.Draw(image).rectangle((60, 40, 340, 260), fill=(255, 255, 255))
    return _data(image, format_)


def _photograph(size: tuple[int, int] = (200, 200)) -> bytes:
    """A photograph bleeding to its edges, which is laid on no colour."""
    return _data(_photograph_image(size))


def _photograph_image(size: tuple[int, int] = (200, 200)) -> Image.Image:
    random = Random(0)
    image = Image.new('RGB', size)
    image.putdata(
        [
            (random.randrange(256), random.randrange(256), random.randrange(256))
            for _ in range(size[0] * size[1])
        ]
    )
    return image


def _data(image: Image.Image, format_: str = 'PNG') -> bytes:
    buffer = BytesIO()
    image.save(buffer, format_)
    return buffer.getvalue()


def _uploaded(image_data: bytes, media_type: str = 'image/png') -> str:
    """The image as the browser hands it to the form."""
    return f'data:{media_type};base64,{base64.b64encode(image_data).decode()}'


def _field_error(page: str, field_id: str) -> str | None:
    """The message shown under a field of the form."""
    match = re.search(rf'id="{field_id}-error"[^>]*>\s*([^<]*)', page)
    return match.group(1).strip() if match else None


def _distance(hexa: str | None, color: tuple[int, int, int]) -> int:
    """How far a read colour is from the one the image was drawn with."""
    assert hexa is not None
    rgb = hexa_to_rgb(hexa)
    assert rgb is not None
    return max(abs(read - drawn) for read, drawn in zip(rgb, color, strict=True))


@pytest.mark.unit
class TestUploadedImage:
    def test_a_file_renamed_with_the_extension_of_an_image_is_no_image(self):
        """The browser hands a file over on its extension alone, so a
        database renamed poster.jpg arrives as an image/jpeg upload."""
        assert uploaded_image_is_an_image(_uploaded(_bordered())) is True
        assert uploaded_image_is_an_image(_uploaded(b'Standard Jet DB')) is False
        assert uploaded_image_is_an_image(_uploaded(b'', 'application/pdf')) is False
        # A drawing is not opened by the imaging library and is an image all
        # the same.
        assert (
            uploaded_image_is_an_image(
                _uploaded(b'<svg xmlns="http://www.w3.org/2000/svg"/>', 'image/svg+xml')
            )
            is True
        )

    def test_an_uploaded_image_is_decoded(self):
        image_data = _bordered()
        assert inline_image_data(_uploaded(image_data)) == image_data

    def test_an_upload_that_is_not_base64_is_not_decoded(self):
        assert inline_image_data('data:image/png;base64,not base64 at all') is None


@pytest.fixture
def event() -> Iterator[str]:
    EVENT.create()
    yield EVENT_ID
    EVENT.delete()


def _create(api: ApiClient, name: str, **overrides: str) -> StoredScreen:
    return TestUtils.create_screen(api, EVENT_ID, name, ScreenType.IMAGE, overrides)


def _update(api: ApiClient, screen: StoredScreen, **overrides: str) -> StoredScreen:
    """The screen's form, submitted again with *overrides*."""
    assert screen.id is not None
    data: dict[str, object] = {'name': screen.name, 'public': True}
    data |= overrides
    response = api.patch(
        f'/screen-update/{EVENT_ID}/{screen.id}',
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
        data=TestUtils.prepare_form_data(data),
    )
    TestUtils.check_api_response(response)
    with EventDatabase(EVENT_ID) as database:
        stored_screen = database.get_stored_screen(screen.id)
    assert stored_screen is not None
    return stored_screen


def _read_color(api: ApiClient, **image: str) -> str:
    """What the button of the form reads from the image it is given."""
    response = api.post(
        f'/screen-image-color/{EVENT_ID}',
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
        data=TestUtils.prepare_form_data(dict(image)),
    )
    TestUtils.check_api_response(response)
    return response.text()


@pytest.mark.unit
class TestImageScreenBackgroundColor:
    def test_the_colour_of_an_uploaded_image_is_read(self, api: ApiClient, event: str):
        assert _read_color(api, background_image_upload=_uploaded(_bordered())) == (
            BORDER_HEXA
        )

    def test_a_photograph_reads_as_a_colour_of_its_own(
        self, api: ApiClient, event: str
    ):
        """A photograph bleeding to its edges is laid on no colour, and the
        form is answered with a colour all the same."""
        read = _read_color(api, background_image_upload=_uploaded(_photograph()))
        assert _distance(read, MID_GREY) <= 30

    def test_an_image_that_cannot_be_read_reads_as_nothing(
        self, api: ApiClient, event: str
    ):
        """Nothing is answered only when there is no image to read."""
        assert (
            _read_color(api, background_image_upload='data:image/png;base64,??') == ''
        )
        assert _read_color(api, background_image='not a URL') == ''
        assert _read_color(api) == ''

    def test_a_file_that_is_no_image_is_not_saved(self, api: ApiClient, event: str):
        """The form keeps a file that is no image from being uploaded; a
        form sent all the same is answered with the error of the field."""
        response = api.post(
            f'/screen-create/{EVENT_ID}/{ScreenType.IMAGE.value}',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data=TestUtils.prepare_form_data(
                {
                    'name': 'Poster',
                    'public': True,
                    'background_image_upload': _uploaded(b'Standard Jet DB'),
                }
            ),
        )
        assert response.ok
        error = _field_error(response.text(), 'background-image')
        assert error is not None
        assert 'not an image' in error

    def test_a_single_colour_is_kept(self, api: ApiClient, event: str):
        stored_screen = _create(
            api,
            'Poster',
            background_image_upload=_uploaded(_bordered()),
            slideshow_background='color',
            background_color='#ABCDEF',
        )
        assert stored_screen.slideshow_background == 'color'
        assert stored_screen.background_color == '#ABCDEF'

    def test_the_colour_of_the_image_is_stored_with_it(
        self, api: ApiClient, event: str
    ):
        """Whatever the form says: it may be sent before the colour is read."""
        stored_screen = _create(
            api,
            'Poster',
            background_image_upload=_uploaded(_bordered()),
            slideshow_background='images',
            background_color='#ABCDEF',
        )
        assert stored_screen.slideshow_background == 'images'
        assert stored_screen.background_color == BORDER_HEXA
        stored_screen = _update(
            api,
            stored_screen,
            background_image_upload=_uploaded(_bordered(OTHER_BORDER)),
            slideshow_background='images',
        )
        assert stored_screen.background_color == '#FFFFFF'

    def test_the_background_is_blurred_by_default(self, api: ApiClient, event: str):
        """As that of a slideshow."""
        stored_screen = _create(
            api, 'Poster', background_image_upload=_uploaded(_bordered())
        )
        assert stored_screen.slideshow_background == 'blur'
