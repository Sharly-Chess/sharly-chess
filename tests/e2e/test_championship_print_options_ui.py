"""The documents of the championships, chosen in the documents of an event."""

import re

import pytest
from playwright.sync_api import APIRequestContext, Page, expect

from data.championship.championship_loader import ChampionshipLoader
from database.sqlite.championship.championship_database import ChampionshipDatabase
from database.sqlite.championship.championship_store import StoredChampionshipCategory
from tests.test_config import TestUtils

EVENT_ID = 'test-championship-print-options-e2e'
CATEGORIES = {
    'test-championship-print-options-a': ('Alpine Circuit', ['Veterans', 'Women']),
    'test-championship-print-options-b': ('Coastal Circuit', ['Juniors']),
}
FIRST_ID, SECOND_ID = CATEGORIES


@pytest.fixture(scope='module', autouse=True)
def setup(api_request_context: APIRequestContext):
    TestUtils.create_event(EVENT_ID, via_api_request_context=api_request_context)
    tournament = TestUtils.create_tournament(
        EVENT_ID, 'Open', via_api_request_context=api_request_context
    )
    loader = ChampionshipLoader()
    for uniq_id, (name, categories) in CATEGORIES.items():
        ChampionshipDatabase(uniq_id).file.unlink(missing_ok=True)
        ChampionshipDatabase(uniq_id).create()
        loader.set_name(uniq_id, name)
        loader.set_championship_rules(uniq_id, [('TOTAL_POINTS', None)])
        for category in categories:
            loader.add_championship_category(
                uniq_id, StoredChampionshipCategory(id=None, name=category)
            )
        loader.add_source(uniq_id, EVENT_ID, tournament.id)

    yield

    for uniq_id in CATEGORIES:
        loader.delete_championship(uniq_id)
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api_request_context)


@pytest.mark.e2e
def test_the_rankings_follow_the_championship(page: Page):
    page.goto(f'/event/{EVENT_ID}')
    TestUtils.wait_for_htmx_bound(page, '#print-button button')
    page.locator('#print-button button').click()
    expect(page.locator('.print-modal #document')).to_be_attached()
    TestUtils.wait_for_htmx_idle(page)

    championship = page.locator('#championship')
    container = page.locator('#championship_container')
    rankings = page.locator('#championship-ranking-sets option')
    naming = page.locator('#championship-tournament-name_container')
    expect(container).to_be_hidden()

    TestUtils.select_and_confirm(page.locator('#document'), 'championship-rankings')
    expect(container).to_be_visible()
    expect(championship).to_have_value(FIRST_ID)
    expect(rankings).to_have_text(['Overall', 'Veterans', 'Women'])
    expect(page.get_by_placeholder('All rankings')).to_have_attribute(
        'style', re.compile('width: 100%')
    )
    expect(naming).to_be_hidden()

    TestUtils.select_and_confirm(championship, SECOND_ID)
    expect(rankings).to_have_text(['Overall', 'Juniors'])

    TestUtils.select_and_confirm(page.locator('#document'), 'championship-tournaments')
    expect(championship).to_have_value(SECOND_ID)
    expect(naming).to_be_visible()

    TestUtils.select_and_confirm(page.locator('#document'), 'championship-rankings')
    page.locator('#championship-ranking-sets_container .select2-selection').click()
    page.get_by_role('option', name='Juniors').click()
    with page.context.expect_page() as opened:
        page.get_by_role('button', name='Generate').click()
    document = opened.value
    expect(document.locator('.page-title')).to_have_text('Coastal Circuit — Rankings')
    expect(document.locator('.championship-set-title')).to_have_text(['Juniors'])
