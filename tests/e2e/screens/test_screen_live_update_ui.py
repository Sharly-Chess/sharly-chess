"""The live update of the layout of a screen, between its edit modal and a
device that shows it."""

import re

import pytest
from playwright.sync_api import APIRequestContext, Page, expect

from database.sqlite.event.event_database import EventDatabase
from tests.test_config import ScreenType, TestUtils

EVENT_ID = 'event-test-screen-live-update'
SCREEN_NAME = 'Live'


@pytest.fixture(autouse=True)
def tournament(api_request_context: APIRequestContext):
    TestUtils.create_event(
        EVENT_ID,
        via_api_request_context=api_request_context,
        overrides={'public': True},
    )
    yield TestUtils.create_tournament(
        EVENT_ID,
        'Open',
        json_file='test-screens',
        via_api_request_context=api_request_context,
    )
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api_request_context)


@pytest.fixture
def screen(api_request_context: APIRequestContext, tournament):
    return TestUtils.create_screen(
        api_request_context,
        EVENT_ID,
        SCREEN_NAME,
        ScreenType.BOARDS,
        {'init_set_tournament_ids': [tournament.id], 'public': True},
    )


@pytest.mark.e2e
class TestScreenLiveUpdate:
    def test_the_modal_and_the_screen_follow_each_other(
        self, page: Page, lan_page: Page, screen
    ):
        lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        content = lan_page.locator('#user-screen-content')
        expect(content).to_be_attached()
        expect(lan_page.locator('#screen-control-panel')).to_have_count(0)

        page.goto(f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true')
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        toggle = modal.locator('[name="live_update"]')
        notes = modal.locator('.screen-live-update-notes')
        expect(notes).to_be_hidden()
        button = modal.locator('label[for="live-update"]')
        expect(button).to_have_css('animation-name', 'none')
        off_tooltip = button.get_attribute('data-bs-title')

        # Turned on, the button blinks and the screen shows its controls.
        button.click()
        expect(toggle).to_be_checked()
        expect(notes).to_be_visible()
        assert (
            notes.bounding_box()['y'] < modal.locator('#modal-form').bounding_box()['y']
        )
        expect(button).to_have_css('animation-name', 'btn-ongoing-blink')
        expect(button).not_to_have_attribute('data-bs-title', off_tooltip)
        panel = lan_page.locator('#screen-control-panel')
        expect(panel).to_be_visible()

        # The font size of the modal is shown at once by the screen.
        modal.locator('[name="font_size"]').fill('150')
        expect(content).to_have_attribute('style', re.compile('--font-size: 150;'))

        # The columns set on the screen are shown by the modal.
        columns = modal.locator('[name="columns"]')
        before = int(columns.input_value())
        lan_page.locator('#screen-controls-toggle').click()
        lan_page.locator('#screen-columns-toggle').click()
        lan_page.locator('#screen-columns-plus').click()
        expect(columns).to_have_value(str(before + 1))

        # Nothing is stored until saved, from the screen here.
        with EventDatabase(EVENT_ID) as database:
            stored = next(
                s for s in database.load_stored_screens() if s.id == screen.id
            )
        assert stored.font_size is None
        lan_page.locator('#screen-live-save').click()
        expect(toggle).not_to_be_checked()
        expect(notes).to_be_hidden()
        expect(button).to_have_attribute('data-bs-title', off_tooltip)
        expect(lan_page.locator('#screen-control-panel')).to_have_count(0)
        with EventDatabase(EVENT_ID) as database:
            stored = next(
                s for s in database.load_stored_screens() if s.id == screen.id
            )
        assert (stored.font_size, stored.columns) == (150, before + 1)

    def test_closing_the_modal_brings_the_stored_layout_back(
        self, page: Page, lan_page: Page, screen
    ):
        lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        content = lan_page.locator('#user-screen-content')
        expect(content).to_be_attached()
        page.goto(f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true')
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        modal.locator('label[for="live-update"]').click()
        expect(lan_page.locator('#screen-control-panel')).to_be_visible()
        modal.locator('[name="font_size"]').fill('200')
        expect(content).to_have_attribute('style', re.compile('--font-size: 200;'))
        page.keyboard.press('Escape')
        expect(modal).to_be_hidden()
        expect(lan_page.locator('#screen-control-panel')).to_have_count(0)
        expect(content).not_to_have_attribute('style', re.compile('--font-size: 200;'))

    def test_the_alert_message_follows_the_modal(
        self, page: Page, lan_page: Page, screen
    ):
        lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        expect(lan_page.locator('#user-screen-content')).to_be_attached()
        url = f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
        page.goto(url)
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        other_page = page.context.new_page()
        other_page.goto(url)
        other_modal = other_page.locator('.modal-dialog')
        expect(other_modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(other_page)

        modal.locator('label[for="live-update"]').click()
        expect(other_modal.locator('[name="live_update"]')).to_be_checked()
        use_default = modal.locator('[name="message_text_checkbox"]')
        if use_default.is_checked():
            use_default.uncheck()
        modal.locator('[name="message_text"]').fill('Silence please')
        expect(lan_page.locator('#alert-message-text')).to_have_text('Silence please')
        expect(other_modal.locator('[name="message_text"]')).to_have_value(
            'Silence please'
        )
        other_page.close()

    def test_the_fields_of_a_players_screen_follow_the_modal(
        self,
        page: Page,
        lan_page: Page,
        api_request_context: APIRequestContext,
        tournament,
    ):
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Live players',
            ScreenType.PLAYERS,
            {'init_set_tournament_ids': [tournament.id], 'public': True},
        )
        lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        expect(lan_page.locator('#user-screen-content')).to_be_attached()
        url = f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
        page.goto(url)
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        other_page = page.context.new_page()
        other_page.goto(url)
        other_modal = other_page.locator('.modal-dialog')
        expect(other_modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(other_page)

        modal.locator('label[for="live-update"]').click()
        expect(lan_page.locator('#screen-control-panel')).to_be_visible()
        modal.locator('[name="players_board_format"]').select_option('4', force=True)
        expect(other_modal.locator('[name="players_board_format"]')).to_have_value('4')
        expect(lan_page.locator('#user-screen-content')).to_contain_text(
            'Board and Colour'
        )
        other_page.close()

    def test_the_fields_of_a_results_screen_follow_the_modal(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament,
    ):
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Live results',
            ScreenType.RESULTS,
            {'init_set_tournament_ids': [tournament.id], 'public': True},
        )
        url = f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
        page.goto(url)
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        other_page = page.context.new_page()
        other_page.goto(url)
        other_modal = other_page.locator('.modal-dialog')
        expect(other_modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(other_page)

        modal.locator('label[for="live-update"]').click()
        modal.locator('[name="results_limit"]').fill('12')
        modal.locator('[name="results_max_age"]').fill('25')
        expect(other_modal.locator('[name="results_limit"]')).to_have_value('12')
        expect(other_modal.locator('[name="results_max_age"]')).to_have_value('25')
        modal.locator('[name="results_limit"]').fill('')
        expect(other_modal.locator('[name="results_limit"]')).to_have_value('')
        other_page.close()

    def test_the_fields_of_a_ranking_screen_follow_the_modal(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament,
    ):
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Live ranking',
            ScreenType.RANKING,
            {'init_set_tournament_ids': [tournament.id], 'public': True},
        )
        url = f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
        page.goto(url)
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        other_page = page.context.new_page()
        other_page.goto(url)
        other_modal = other_page.locator('.modal-dialog')
        expect(other_modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(other_page)

        modal.locator('label[for="live-update"]').click()
        modal.locator('[name="ranking_min_points"]').fill('1.5')
        modal.locator('[name="ranking_max_points"]').fill('3')
        expect(other_modal.locator('[name="ranking_min_points"]')).to_have_value('1.5')
        expect(other_modal.locator('[name="ranking_max_points"]')).to_have_value('3')
        column = modal.locator('input[type="checkbox"][name^="ranking_column_"]').first
        name = column.get_attribute('name')
        expect(other_modal.locator(f'[name="{name}"]')).to_be_checked()
        column.uncheck(force=True)
        expect(other_modal.locator(f'[name="{name}"]')).not_to_be_checked()
        # The other tie-breaks need the first one.
        first = '[name="ranking_column_tie_break_first"]'
        others = '[name="ranking_column_tie_break_others"]'
        expect(modal.locator(others)).to_be_enabled()
        modal.locator(first).uncheck(force=True)
        expect(modal.locator(others)).to_be_disabled()
        expect(modal.locator(others)).not_to_be_checked()
        expect(other_modal.locator(first)).not_to_be_checked()
        expect(other_modal.locator(others)).to_be_disabled()
        expect(other_modal.locator(others)).not_to_be_checked()
        modal.locator(first).check(force=True)
        expect(modal.locator(others)).to_be_enabled()
        expect(modal.locator(others)).to_be_checked()
        expect(other_modal.locator(others)).to_be_enabled()
        expect(other_modal.locator(others)).to_be_checked()
        # The other tie-breaks can still be hidden alone.
        modal.locator(others).uncheck(force=True)
        expect(other_modal.locator(others)).not_to_be_checked()
        expect(other_modal.locator(first)).to_be_checked()
        other_page.close()

    def test_the_alert_message_of_an_image_screen_follows_the_modal(
        self, page: Page, lan_page: Page, api_request_context: APIRequestContext
    ):
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Live image',
            ScreenType.IMAGE,
            {
                'public': True,
                'background_image_upload': (
                    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAf'
                    'FcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=='
                ),
            },
        )
        lan_page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        expect(lan_page.locator('#user-screen-content')).to_be_attached()
        url = f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
        page.goto(url)
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        other_page = page.context.new_page()
        other_page.goto(url)
        other_modal = other_page.locator('.modal-dialog')
        expect(other_modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(other_page)

        modal.locator('label[for="live-update"]').click()
        expect(other_modal.locator('[name="live_update"]')).to_be_checked()
        # The colour read from the image is shown at once.
        color = modal.locator('[name="background_color"]')
        before = color.input_value()
        modal.locator('[name="slideshow_background"][value="images"]').check(force=True)
        expect(color).not_to_have_value(before)
        read = color.input_value()
        expect(other_modal.locator('[name="background_color"]')).to_have_value(read)
        expect(
            other_modal.locator('[name="slideshow_background"][value="images"]')
        ).to_be_checked()
        use_default = modal.locator('[name="message_text_checkbox"]')
        if use_default.is_checked():
            use_default.uncheck()
        modal.locator('[name="message_text"]').fill('Image please')
        expect(lan_page.locator('#alert-message-text')).to_have_text('Image please')
        expect(other_modal.locator('[name="message_text"]')).to_have_value(
            'Image please'
        )
        modal.locator('[name="slideshow_background"][value="blur"]').check(force=True)
        expect(
            other_modal.locator('[name="slideshow_background"][value="blur"]')
        ).to_be_checked()
        other_page.close()

    def test_the_fields_of_a_round_robin_grid_screen_follow_the_modal(
        self, page: Page, api_request_context: APIRequestContext
    ):
        round_robin = TestUtils.create_tournament(
            EVENT_ID,
            'Closed',
            json_file='tec-round-robin',
            via_api_request_context=api_request_context,
        )
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Live grid',
            ScreenType.ROUND_ROBIN_GRID,
            {'init_set_tournament_ids': [round_robin.id], 'public': True},
        )
        url = f'/event/{EVENT_ID}/screens?scroll_to={screen.id}&edit=true'
        page.goto(url)
        modal = page.locator('.modal-dialog')
        expect(modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(page)
        other_page = page.context.new_page()
        other_page.goto(url)
        other_modal = other_page.locator('.modal-dialog')
        expect(other_modal).to_be_visible()
        TestUtils.wait_for_htmx_idle(other_page)

        modal.locator('label[for="live-update"]').click()
        expect(other_modal.locator('[name="live_update"]')).to_be_checked()
        rank = 'input[type="checkbox"][name="ranking_column_grid_rank"]'
        expect(modal.locator(rank)).to_be_disabled()
        expect(modal.locator(rank)).to_be_checked()
        modal.locator('[name="round_robin_grid_by_rank"]').select_option(
            'on', force=True
        )
        expect(other_modal.locator('[name="round_robin_grid_by_rank"]')).to_have_value(
            'on'
        )
        # The rank checkbox, always disabled, tells whether the grid shows
        # the rank column: not when ordered by rank.
        for shown in (modal, other_modal):
            expect(shown.locator(rank)).to_be_disabled()
            expect(shown.locator(rank)).not_to_be_checked()
        first = '[name="ranking_column_tie_break_first"]'
        others = '[name="ranking_column_tie_break_others"]'
        modal.locator(first).uncheck(force=True)
        expect(modal.locator(others)).to_be_disabled()
        expect(modal.locator(others)).not_to_be_checked()
        expect(other_modal.locator(others)).to_be_disabled()
        modal.locator(first).check(force=True)
        expect(modal.locator(others)).to_be_checked()
        expect(other_modal.locator(others)).to_be_checked()
        TestUtils.submit_modal(
            page, page.get_by_role('button', name='Save', exact=True)
        )
        expect(modal).to_be_hidden()
        TestUtils.wait_for_htmx_idle(page)
        with EventDatabase(EVENT_ID) as database:
            stored = next(
                s for s in database.load_stored_screens() if s.id == screen.id
            )
        assert stored.round_robin_grid_by_rank
        assert 'grid_rank' in stored.ranking_hidden_columns
        other_page.close()
