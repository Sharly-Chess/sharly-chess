"""The players tab shows the players added to the event from elsewhere, such
as another computer or a synchronisation with an online platform, without
being reloaded."""

import pytest
from playwright.sync_api import APIRequestContext, Page, expect

from tests.test_config import TestUtils
from web.uploads import store_upload

EVENT_ID = 'test-players-live-update-e2e'


@pytest.fixture(autouse=True)
def tournament(api_request_context: APIRequestContext):
    TestUtils.create_event(EVENT_ID, via_api_request_context=api_request_context)
    yield TestUtils.create_tournament(
        EVENT_ID, 'Open', via_api_request_context=api_request_context
    )
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api_request_context)


@pytest.mark.e2e
class TestPlayersLiveUpdate:
    def test_a_player_added_elsewhere_appears_in_the_players_tab(
        self, page: Page, api_request_context: APIRequestContext, tournament
    ):
        page.goto(f'/event/{EVENT_ID}/players')
        expect(page.locator('#players-table')).to_be_attached()
        TestUtils.wait_for_htmx_idle(page)
        expect(page.locator('#players-table tr[id^="player-"]')).to_have_count(0)

        csv_file = store_upload('players.csv', b'last_name,first_name\nDOE,John\n')
        response = api_request_context.post(
            f'/import-players/{EVENT_ID}/{tournament.id}',
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            data=TestUtils.prepare_form_data(
                {'file_path': str(csv_file), 'row_indexes': [0]}
            ),
        )
        assert response.ok

        expect(page.locator('#players-table tr[id^="player-"]')).to_contain_text('DOE')
