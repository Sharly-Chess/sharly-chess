"""The form of an image screen: the background of the image, chosen as that of
the slideshows, and where the image comes from."""

import base64
import re

import pytest
from playwright.sync_api import APIRequestContext, Page, expect

from tests.test_config import TestUtils

EVENT_ID = 'event-test-image-screen-form'
IMAGE_URL = 'https://my.club.us/poster.jpg'
ONE_PIXEL_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4'
    'nGP4z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=='
)


@pytest.fixture(scope='module', autouse=True)
def setup(api_request_context: APIRequestContext):
    TestUtils.create_event(EVENT_ID, via_api_request_context=api_request_context)
    yield
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api_request_context)


# A file given the extension of an image and holding something else: the
# header of a database, as a file renamed poster.jpg would hand over.
NOT_AN_IMAGE = b'\x00\x01\x00\x00Standard Jet DB\x00'


@pytest.mark.e2e
class TestImageScreenFormBackground:
    @staticmethod
    def _open_creation_form(page: Page, create_a_screen: str = 'Create a screen'):
        page.goto(f'/event/{EVENT_ID}/screens')
        page.get_by_text(create_a_screen).first.click()
        page.locator('[data-testid="create-screen-type-image"]').click()
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        # The form arrives with the swap the click started.
        TestUtils.wait_for_htmx_idle(page)
        return modal

    def test_the_background_is_chosen(self, page: Page):
        """The colour field is that of the single colour: the colour read from
        the image takes its place, and gives it back."""
        page.route(
            '**/screen-image-color/**', lambda route: route.fulfill(body='#102030')
        )
        modal = self._open_creation_form(page)
        modal.locator('[name="background_image"]').fill(IMAGE_URL)
        color = modal.locator('[name="background_color"]')
        preview = modal.locator('.slideshow-preview-screen')
        expect(
            modal.locator('[name="slideshow_background"][value="blur"]')
        ).to_be_checked()
        expect(color).to_be_hidden()
        image = preview.locator('.slideshow-cell')
        expect(image).to_have_attribute('data-image', IMAGE_URL)
        expect(image).to_have_class(re.compile('blurred-image-background'))
        modal.locator('[name="slideshow_background"][value="color"]').check(force=True)
        expect(color).to_be_visible()
        expect(image).not_to_have_class(re.compile('blurred-image-background'))
        # Only a PDF document has several pages to lay out.
        expect(modal.locator('[name="slideshow_columns"]')).to_be_hidden()
        color.fill('#abcdef')
        modal.locator('[name="slideshow_background"][value="images"]').check(force=True)
        expect(color).to_be_hidden()
        expect(color).to_have_value('#102030')
        expect(image).to_have_css('background-color', 'rgb(16, 32, 48)')
        modal.locator('[name="slideshow_background"][value="color"]').check(force=True)
        expect(color).to_have_value('#abcdef')

    def test_a_file_that_is_no_image_is_refused(self, page: Page):
        """A file renamed with the extension of an image is handed over as an
        image by the browser: the form says so on the modal."""
        modal = self._open_creation_form(page)
        modal.locator('#background-image-file').set_input_files(
            files=[
                {
                    'name': 'challenger.jpg',
                    'mimeType': 'image/jpeg',
                    'buffer': NOT_AN_IMAGE,
                }
            ]
        )
        alert = modal.locator('#background-image-alert')
        expect(alert).to_be_visible()
        expect(alert).to_contain_text('not an image')
        expect(modal.locator('.slideshow-preview-screen')).to_be_hidden()
        # An image chosen afterwards leaves nothing of the error.
        modal.locator('#background-image-file').set_input_files(
            files=[
                {
                    'name': 'poster.png',
                    'mimeType': 'image/png',
                    'buffer': ONE_PIXEL_PNG,
                }
            ]
        )
        expect(alert).to_be_hidden()

    def test_the_error_is_closed_by_its_cross_and_shown_again(self, page: Page):
        """The cross of the banner hides it; the next file that is no image
        shows it again, which taking it out of the form would not."""
        modal = self._open_creation_form(page)
        alert = modal.locator('#background-image-alert')
        for _closed in range(2):
            modal.locator('#background-image-file').set_input_files(
                files=[
                    {
                        'name': 'challenger.jpg',
                        'mimeType': 'image/jpeg',
                        'buffer': NOT_AN_IMAGE,
                    }
                ]
            )
            expect(alert).to_be_visible()
            alert.locator('.btn-close').click()
            expect(alert).to_be_hidden()

    def test_a_url_error_is_said_once_in_the_language_of_the_user(self, page: Page):
        """The URL is checked in a worker thread, which is given the
        language of the user: the error is in French for a user who chose
        French, and is shown once, under the URL, not again under the
        upload."""
        page.goto('/?locale=fr')
        modal = self._open_creation_form(page, 'Créer un écran')
        modal.locator('[name="background_image"]').fill('not a URL')
        TestUtils.submit_modal(
            page, page.get_by_role('button', name='Créer', exact=True)
        )
        TestUtils.wait_for_htmx_idle(page)
        errors = page.locator('.modal-dialog .invalid-feedback:visible')
        expect(errors).to_have_count(1)
        expect(errors).to_have_text('URL [not a URL] non valide.')


POSTER = {'name': 'poster.png', 'mimeType': 'image/png', 'buffer': ONE_PIXEL_PNG}


@pytest.mark.e2e
class TestImageScreenFormSource:
    """The image comes from one source only, an uploaded file or a URL: the
    server keeps the file when both are given, so setting one empties the
    other, and the image can be taken away to start again."""

    def test_a_url_typed_replaces_the_uploaded_image(self, page: Page):
        modal = TestImageScreenFormBackground._open_creation_form(page)
        upload = modal.locator('[name="background_image_upload"]')
        note = modal.locator('#background-image-uploaded')
        modal.locator('#background-image-file').set_input_files(files=[POSTER])
        expect(upload).not_to_have_value('')
        expect(note).to_be_visible()
        modal.locator('[name="background_image"]').fill(IMAGE_URL)
        expect(upload).to_have_value('')
        expect(note).to_be_hidden()
        expect(modal.locator('.slideshow-preview-screen')).to_be_visible()

    def test_the_image_is_removed(self, page: Page):
        modal = TestImageScreenFormBackground._open_creation_form(page)
        upload = modal.locator('[name="background_image_upload"]')
        modal.locator('#background-image-file').set_input_files(files=[POSTER])
        expect(upload).not_to_have_value('')
        modal.locator('#background-image-remove').click()
        expect(upload).to_have_value('')
        expect(modal.locator('[name="background_image"]')).to_have_value('')
        expect(modal.locator('.slideshow-preview-screen')).to_be_hidden()
        expect(modal.locator('#background-image-uploaded')).to_be_hidden()

    def test_no_preview_is_left_when_saving_without_an_image(self, page: Page):
        """The form comes back with its error, and the message in the place of
        the preview: the frame of the preview is not shown above it."""
        modal = TestImageScreenFormBackground._open_creation_form(page)
        upload = modal.locator('[name="background_image_upload"]')
        modal.locator('#background-image-file').set_input_files(files=[POSTER])
        expect(modal.locator('.slideshow-preview-screen')).to_be_visible()
        modal.locator('#background-image-remove').click()
        expect(upload).to_have_value('')
        TestUtils.submit_modal(
            page, page.get_by_role('button', name='Create', exact=True)
        )
        TestUtils.wait_for_htmx_idle(page)
        expect(modal.locator('.invalid-feedback:visible')).to_have_count(1)
        expect(modal.locator('.image-preview-empty')).to_be_visible()
        expect(modal.locator('.slideshow-preview-screen')).to_be_hidden()

    def test_the_same_file_is_uploaded_again(self, page: Page):
        """The file input forgets the file once read: choosing the same file
        again after the image was taken away uploads it again."""
        modal = TestImageScreenFormBackground._open_creation_form(page)
        upload = modal.locator('[name="background_image_upload"]')
        file_input = modal.locator('#background-image-file')
        file_input.set_input_files(files=[POSTER])
        expect(upload).not_to_have_value('')
        expect(file_input).to_have_value('')
        modal.locator('#background-image-remove').click()
        expect(upload).to_have_value('')
        file_input.set_input_files(files=[POSTER])
        expect(upload).not_to_have_value('')
        expect(modal.locator('.slideshow-preview-screen')).to_be_visible()
