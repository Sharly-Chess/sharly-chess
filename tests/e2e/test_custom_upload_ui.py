"""The documents of the custom upload window in the browser."""

from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect

from data.loader import EventLoader
from plugins.custom_upload.utils import (
    ConfiguredDocument,
    CustomUploadUtils,
)
from tests.test_config import TestUtils

EVENT_ID = 'test-custom-upload-e2e'


@pytest.fixture
def event() -> Iterator[str]:
    TestUtils.create_event(EVENT_ID, overrides={'enabled_plugins': ['custom_upload']})
    TestUtils.create_tournament(EVENT_ID, 'Open')
    EventLoader.unload_event(EVENT_ID)
    loaded = EventLoader().load_event(EVENT_ID)
    plugin_data = CustomUploadUtils.get_event_plugin_data(loaded)
    plugin_data.documents = [
        ConfiguredDocument(document_id='player-list', target_filename='first.html'),
        ConfiguredDocument(document_id='player-list', target_filename='second.html'),
    ]
    CustomUploadUtils.save_event_plugin_data(loaded, plugin_data)
    EventLoader.unload_event(EVENT_ID)
    yield EVENT_ID
    EventLoader.unload_event(EVENT_ID)
    TestUtils.delete_event(EVENT_ID)


@pytest.mark.e2e
def test_a_document_is_removed_once_confirmed(page: Page, event: str):
    page.goto(f'/event/{event}/tournaments')
    TestUtils.wait_for_htmx_idle(page)
    page.locator(f'[hx-get$="/custom-upload/modal/{event}"]').first.evaluate(
        'element => element.click()'
    )
    results = page.locator('#upload-results')
    modal = page.locator('#delete-modal')
    remove_buttons = results.get_by_role('button', name='Remove document')
    expect(remove_buttons).to_have_count(2)
    TestUtils.wait_for_htmx_idle(page)

    remove_buttons.first.click()
    expect(modal).to_be_visible()
    TestUtils.wait_for_htmx_idle(page)
    modal.get_by_role('button', name='Back').click()
    expect(remove_buttons).to_have_count(2)
    TestUtils.wait_for_htmx_idle(page)

    remove_buttons.first.click()
    expect(modal).to_be_visible()
    TestUtils.wait_for_htmx_idle(page)
    modal.locator('#delete-button').click()
    expect(remove_buttons).to_have_count(1)
    expect(results).to_be_visible()
    expect(results).to_contain_text('second.html')
    expect(results).not_to_contain_text('first.html')
