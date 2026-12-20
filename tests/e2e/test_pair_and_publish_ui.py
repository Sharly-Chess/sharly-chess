"""The Pair button of a Swiss tournament is a split button offering to pair
alone or to pair and publish at once, pairing and publishing by default; the
browser keeps the last choice made for each event."""

import contextlib

import pytest
from playwright.sync_api import APIRequestContext, Page, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from data.loader import EventLoader
from database.sqlite.event.event_store import StoredPlayer
from tests.test_config import TestUtils

EVENT_ID = 'pair-and-publish-ui'
OTHER_EVENT_ID = 'pair-and-publish-other-ui'
TOURNAMENT_NAME = 'Swiss'

# Pairing a round starts the pairing engine, which a busy computer can take
# many seconds to do.
PAIRING_TIMEOUT = 30_000


@pytest.fixture(scope='module', autouse=True)
def setup(api_request_context: APIRequestContext):
    TestUtils.create_event(EVENT_ID, via_api_request_context=api_request_context)
    TestUtils.create_tournament(EVENT_ID, TOURNAMENT_NAME, overrides={'rounds': 3})
    TestUtils.create_event(OTHER_EVENT_ID, via_api_request_context=api_request_context)
    TestUtils.create_tournament(OTHER_EVENT_ID, TOURNAMENT_NAME)
    event = EventLoader().load_event(EVENT_ID)
    tournament = event.tournaments_by_name[TOURNAMENT_NAME]
    for index in range(4):
        event.add_player(
            StoredPlayer(id=None, last_name=f'PLAYER{index + 1}'), [tournament]
        )
    yield
    TestUtils.delete_event(EVENT_ID)
    TestUtils.delete_event(OTHER_EVENT_ID)


def _published_round() -> int:
    event = EventLoader().load_event(EVENT_ID)
    return event.tournaments_by_name[TOURNAMENT_NAME].published_round


def _pair_from_menu(page: Page, item: str) -> None:
    tournament_id = (
        EventLoader().load_event(EVENT_ID).tournaments_by_name[TOURNAMENT_NAME].id
    )
    page.goto(f'/event/{EVENT_ID}/pairings/{tournament_id}/1')
    mark_present = page.get_by_role('button', name='Mark all players as "Present"')
    if mark_present.count():
        mark_present.click()
    split = page.locator('#pairing-buttons .sc-split-button')
    menu_item = split.locator('.dropdown-menu').get_by_role(
        'button', name=item, exact=True
    )
    # Marking the players present draws the buttons again, and so can the
    # live update that follows: a menu opened on buttons being replaced
    # closes with them, so it is opened again until its item is clicked.
    for _ in range(10):
        TestUtils.wait_for_htmx_idle(page)
        split.locator('.dropdown-toggle-split').click()
        with contextlib.suppress(PlaywrightTimeoutError):
            menu_item.click(timeout=2000)
            break
    else:
        pytest.fail(f'The item [{item}] of the menu could not be clicked.')
    # The modals shown before pairing (ratings reminder, settings) are
    # confirmed until the round is paired.
    unpair = page.get_by_role('button', name='Unpair')
    modal = page.locator('#modal-wrapper .modal-footer')
    # A confirmation swaps the next modal in, so a button is only clicked once
    # nothing is in flight, and a click on one torn down under it is retried.
    for _ in range(10):
        TestUtils.wait_for_htmx_idle(page, timeout=PAIRING_TIMEOUT)
        if unpair.is_visible():
            break
        confirm = modal.locator('button:not([data-bs-dismiss])').last
        if confirm.is_visible() and confirm.is_enabled():
            with contextlib.suppress(PlaywrightTimeoutError):
                confirm.click(timeout=2000)
        page.wait_for_timeout(500)
    expect(unpair).to_be_visible()
    expect(page.locator('#pairings-table')).to_be_visible()


def _split_button(page: Page, name: str):
    return page.locator('#pairing-buttons .sc-split-button').get_by_role(
        'button', name=name, exact=True
    )


@pytest.mark.e2e
def test_pair_and_publish_is_the_default_and_the_choice_is_remembered(page: Page):
    # An event where no choice was made yet pairs and publishes.
    page.goto(f'/event/{EVENT_ID}/pairings')
    expect(_split_button(page, 'Pair and publish')).to_be_visible()

    _pair_from_menu(page, 'Pair')
    assert _published_round() == 0
    expect(page.get_by_role('button', name='Publish', exact=True)).to_be_visible()

    page.get_by_role('button', name='Unpair').click()
    proceed = page.locator('#modal-wrapper').get_by_role('button', name='Proceed')
    with contextlib.suppress(PlaywrightTimeoutError):
        proceed.click(timeout=2000)
    expect(_split_button(page, 'Pair')).to_be_visible()

    # Another event keeps its own choice.
    page.goto(f'/event/{OTHER_EVENT_ID}/pairings')
    expect(_split_button(page, 'Pair and publish')).to_be_visible()

    _pair_from_menu(page, 'Pair and publish')
    assert _published_round() == 1
    expect(page.get_by_role('button', name='Unpublish')).to_be_visible()
