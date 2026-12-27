"""The text beside a checkbox is its label: clicking it changes the state of
the checkbox, as clicking the box itself does."""

import pytest
from playwright.sync_api import APIRequestContext, Locator, Page, expect

from data.loader import EventLoader
from database.sqlite.event.event_store import StoredPlayer
from tests.test_config import TestUtils

EVENT_ID = 'checkbox-labels-ui'
TOURNAMENT_NAME = 'Labels'
OTHER_TOURNAMENT_NAME = 'Other labels'


@pytest.fixture(scope='module', autouse=True)
def setup(api_request_context: APIRequestContext):
    TestUtils.create_event(EVENT_ID, via_api_request_context=api_request_context)
    TestUtils.create_tournament(EVENT_ID, TOURNAMENT_NAME)
    # The distribution takes a player and two tournaments.
    TestUtils.create_tournament(EVENT_ID, OTHER_TOURNAMENT_NAME)
    event = EventLoader().load_event(EVENT_ID)
    event.add_player(
        StoredPlayer(id=None, last_name='LABEL', first_name='Anna'),
        [event.tournaments_by_name[TOURNAMENT_NAME]],
    )
    yield
    TestUtils.delete_event(EVENT_ID)


def _tournament_id() -> int:
    return EventLoader().load_event(EVENT_ID).tournaments_by_name[TOURNAMENT_NAME].id


def _open_modal(page: Page, tab_url: str, modal_url: str) -> Locator:
    """Open a modal from its button, which may wait in a closed menu."""
    page.goto(tab_url)
    page.locator(f'[hx-get^="{modal_url}"]').first.dispatch_event('click')
    modal = page.locator('.modal-dialog')
    expect(modal).to_be_visible()
    TestUtils.wait_for_htmx_idle(page)
    return modal


def _expect_the_text_to_confirm(modal: Locator, text: str) -> None:
    checkbox = modal.get_by_role('checkbox', name=text)
    button = modal.locator('#delete-button')
    expect(checkbox).not_to_be_checked()
    expect(button).to_be_disabled()
    modal.get_by_text(text).click()
    expect(checkbox).to_be_checked()
    expect(button).to_be_enabled()
    modal.get_by_text(text).click()
    expect(checkbox).not_to_be_checked()
    expect(button).to_be_disabled()


@pytest.mark.e2e
class TestCheckboxLabels:
    def test_archiving_an_event_is_confirmed_by_the_text(self, page: Page):
        modal = _open_modal(
            page,
            '/current_events',
            f'/current_events/event-modal/delete/{EVENT_ID}',
        )
        _expect_the_text_to_confirm(
            modal, 'I confirm that I want to archive this event.'
        )

    def test_deleting_a_tournament_is_confirmed_by_the_text(self, page: Page):
        modal = _open_modal(
            page,
            f'/event/{EVENT_ID}/tournaments',
            f'/tournament-delete-modal/{EVENT_ID}/{_tournament_id()}',
        )
        _expect_the_text_to_confirm(
            modal, 'I confirm that I want to delete this tournament.'
        )

    def test_the_name_of_a_tournament_selects_it_only_by_criteria(self, page: Page):
        """The checkboxes of the distribution are hidden when it goes by
        rating: the names must then leave them as they are."""
        modal = _open_modal(
            page,
            f'/event/{EVENT_ID}/tournaments',
            f'/distribute-players-modal/{EVENT_ID}',
        )
        checkbox = modal.get_by_role(
            'checkbox', name=TOURNAMENT_NAME, exact=True, include_hidden=True
        )
        name = modal.get_by_text(TOURNAMENT_NAME, exact=True)
        distribution_type = modal.locator('#distribution-type')

        distribution_type.select_option('criteria', force=True)
        expect(checkbox).to_be_visible()
        expect(checkbox).to_be_checked()
        name.click()
        expect(checkbox).not_to_be_checked()
        name.click()
        expect(checkbox).to_be_checked()

        distribution_type.select_option('rating', force=True)
        expect(checkbox).to_be_hidden()
        name.click(force=True)
        expect(checkbox).to_be_checked()
