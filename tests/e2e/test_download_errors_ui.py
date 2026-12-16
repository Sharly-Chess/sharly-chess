"""A file that cannot be downloaded is reported on the page itself."""

from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect

from tests.test_config import TestUtils

EVENT_ID = 'test-download-errors-e2e'


@pytest.fixture(scope='module', autouse=True)
def event() -> Iterator[None]:
    TestUtils.create_event(EVENT_ID)
    TestUtils.create_tournament(EVENT_ID, 'Open', json_file='tec-swiss-unpaired')
    yield
    TestUtils.delete_event(EVENT_ID)


@pytest.mark.e2e
def test_a_failed_export_is_shown_among_the_messages(page: Page):
    page.goto(f'/event/{EVENT_ID}/tournaments')
    TestUtils.wait_for_htmx_idle(page)
    export = page.locator('[data-export-url]').first
    export_url = export.get_attribute('data-export-url')
    assert export_url
    page.route(f'**{export_url}*', lambda route: route.abort())

    export.evaluate('element => downloadFile(element)')

    message = page.locator('#messages .message-error')
    expect(message).to_be_visible()
    expect(message).to_contain_text('The file could not be downloaded.')
    message.locator('.btn-close').click()
    expect(message).to_have_count(0)


@pytest.mark.e2e
def test_a_failed_document_export_is_shown_in_the_toolbar(page: Page):
    page.route('**/document-word/**', lambda route: route.fulfill(status=500))
    # Any document can be exported to Word once its page asks for it.
    page.add_init_script(
        """document.addEventListener('DOMContentLoaded', () => {
            document.body.dataset.wordExport = '';
        })"""
    )
    page.goto(f'/document-view/{EVENT_ID}/player-list')
    error = page.locator('.document-export-error')
    expect(error).to_be_hidden()

    page.locator('[data-export="word"]').click()

    expect(error).to_be_visible()
    expect(error).to_contain_text('The Word file could not be generated.')
    expect(error).to_contain_text('500')
