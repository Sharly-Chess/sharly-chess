import re

import pytest
from playwright.sync_api import APIRequestContext, Page, Route, expect

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredTournament
from tests.test_config import ScreenType, TestUtils

EVENT_ID = 'display-controller-test-event'
TOURNAMENT_NAME = 'Club tournament'


@pytest.fixture(autouse=True)
def tournament(api_request_context: APIRequestContext):
    TestUtils.create_event(EVENT_ID, via_api_request_context=api_request_context)
    yield TestUtils.create_tournament(
        EVENT_ID,
        TOURNAMENT_NAME,
        via_api_request_context=api_request_context,
    )
    TestUtils.delete_event(EVENT_ID, via_api_request_context=api_request_context)


@pytest.mark.e2e
class TestDisplayControllers:
    def test_a_waiting_device_picks_up_the_first_screen_sent_to_it(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament: StoredTournament,
    ):
        controller = TestUtils.create_display_controller(
            api_request_context, EVENT_ID, 'Projector'
        )
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Check-in',
            ScreenType.CHECK_IN,
            {'init_set_tournament_ids': [tournament.id]},
        )
        page.goto(f'/view/display-controller/{EVENT_ID}/{controller.id}')
        waiting = page.get_by_test_id('display-controller-waiting')
        expect(waiting).to_be_visible()

        response = api_request_context.patch(
            f'/display-controller-assign/{EVENT_ID}/{controller.id}'
            f'/screen/{screen.uniq_id}',
        )
        TestUtils.check_api_response(response)

        expect(waiting).to_have_count(0, timeout=20_000)

    def test_a_screen_designed_for_a_feed_shows_its_badge(
        self,
        page: Page,
        api_request_context: APIRequestContext,
    ):
        TestUtils.create_display_controller(api_request_context, EVENT_ID, 'iPad')
        projector = TestUtils.create_display_controller(
            api_request_context, EVENT_ID, 'Projector'
        )
        page.goto(f'/event/{EVENT_ID}/screens')
        page.get_by_role('button', name='Create a screen').click()
        page.get_by_test_id(f'create-screen-type-{ScreenType.CHECK_IN.value}').click()
        destinations = page.locator('#modal-form select[name="display_controller_ids"]')
        expect(destinations).to_be_attached()

        TestUtils.wait_for_htmx_idle(page)
        destinations.evaluate(
            "(select, id) => $(select).val([id]).trigger('change')", str(projector.id)
        )
        page.locator('#modal-form').evaluate('form => form.requestSubmit()')

        expect(destinations).to_have_count(0)
        row = page.get_by_test_id('screens-item').filter(has_text=TOURNAMENT_NAME)
        expect(row.locator('.badge', has_text='Projector')).to_be_visible()

        TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Results',
            ScreenType.RESULTS,
            {'display_controller_ids': [projector.id]},
        )
        page.goto(f'/event/{EVENT_ID}/display_controllers')
        row = page.locator(f'#collection-display-controllers-item-{projector.id}')
        row.get_by_role('button', name='Connect a device').click()
        expect(page.locator('.modal-dialog img').first).to_be_visible()
        page.get_by_role('button', name='Close').click()
        expect(page.locator('#modal-wrapper')).to_be_hidden()
        TestUtils.wait_for_htmx_idle(page)
        row.get_by_role('button', name='Edit the properties').last.click()
        expect(page.locator('#modal-form input[name="name"]')).to_have_value(
            'Projector'
        )
        page.get_by_role('button', name='Cancel').click()
        expect(row.get_by_test_id('screens-count')).to_contain_text('2')

    def test_a_submenu_stays_open_while_the_pointer_moves_slowly_into_it(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament: StoredTournament,
    ):
        controller = TestUtils.create_display_controller(
            api_request_context, EVENT_ID, 'Projector'
        )
        TestUtils.create_family(
            api_request_context,
            EVENT_ID,
            tournament,
            'boards',
            ScreenType.BOARDS,
            {'display_controller_ids': [controller.id]},
        )
        page.goto(f'/event/{EVENT_ID}/display_controllers')
        page.get_by_role('button', name='Send a screen to this channel.').click()
        item = page.locator('.dropdown-menu.show li.dropdown-submenu').first
        toggle = item.locator('.sc-submenu-toggle')
        toggle.hover()
        submenu = item.locator(':scope > .dropdown-menu')
        entry = submenu.locator('.dropdown-item').first
        expect(entry).to_be_visible()

        start = toggle.bounding_box()
        end = entry.bounding_box()
        assert start is not None and end is not None
        x, y = start['x'] + 10, start['y'] + start['height'] / 2
        to_x, to_y = end['x'] + end['width'] / 2, end['y'] + end['height'] / 2
        steps = 60
        for step in range(1, steps + 1):
            page.mouse.move(
                x + (to_x - x) * step / steps, y + (to_y - y) * step / steps
            )
            page.wait_for_timeout(16)
        expect(entry).to_be_visible()

    @pytest.mark.parametrize('set_up_for_the_channel', [False, True])
    def test_every_screen_can_be_reached_in_a_long_menu(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament: StoredTournament,
        set_up_for_the_channel: bool,
    ):
        api = api_request_context
        controller = TestUtils.create_display_controller(api, EVENT_ID, 'Projector')
        assert controller.id is not None
        overrides: dict[str, object] = {
            'display_controller_ids': [controller.id] if set_up_for_the_channel else []
        }
        for number in range(20):
            TestUtils.create_screen(
                api,
                EVENT_ID,
                f'Screen {number:02}',
                ScreenType.BOARDS,
                {'init_set_tournament_ids': [tournament.id], **overrides},
            )
        family = TestUtils.create_family(
            api, EVENT_ID, tournament, 'boards', ScreenType.BOARDS, overrides
        )
        page.set_viewport_size({'width': 1200, 'height': 500})
        page.goto(f'/event/{EVENT_ID}/display_controllers')
        page.get_by_role('button', name='Send a screen to this channel.').click()
        menu = page.locator('.dropdown-menu.show')
        expect(menu).to_be_in_viewport(ratio=1)
        if not set_up_for_the_channel:
            kind = menu.locator(':scope > .dropdown-submenu')
            kind.locator(':scope > .sc-submenu-toggle').hover()
            menu = kind.locator(':scope > .dropdown-menu')
            expect(menu).to_be_in_viewport(ratio=1)

        menu.hover()
        page.mouse.wheel(0, 5000)
        paged = menu.locator(':scope > .dropdown-submenu')
        expect(paged).to_be_in_viewport(ratio=1)
        paged.locator(':scope > .sc-submenu-toggle').hover()
        pages = paged.locator(':scope > .dropdown-menu')
        expect(pages).to_be_in_viewport(ratio=1)
        with page.expect_response(re.compile('/display-controller-assign/')):
            pages.locator('.dropdown-item').first.click()
        with EventDatabase(EVENT_ID) as database:
            stored = database.get_stored_display_controller(controller.id)
        assert stored is not None
        assert stored.family_id == family.id

    def test_tapping_a_menu_on_a_destination_keeps_the_device_on_it(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament: StoredTournament,
    ):
        api = api_request_context
        results = TestUtils.create_screen(api, EVENT_ID, 'Results', ScreenType.RESULTS)
        check_in = TestUtils.create_screen(
            api,
            EVENT_ID,
            'Check-in',
            ScreenType.CHECK_IN,
            {'init_set_tournament_ids': [tournament.id]},
        )
        controller = TestUtils.create_display_controller(api, EVENT_ID, 'iPad')
        form_headers = {'Content-Type': 'application/x-www-form-urlencoded'}
        TestUtils.check_api_response(
            api.post(
                f'/menu-create/{EVENT_ID}',
                headers=form_headers,
                data=TestUtils.prepare_form_data({'name': 'Tablets'}),
            )
        )
        with EventDatabase(EVENT_ID) as database:
            menu_id = next(iter(database.load_stored_menus())).id
        for screen in (results, check_in):
            TestUtils.check_api_response(
                api.post(
                    f'/menu-items/create/{EVENT_ID}/{menu_id}',
                    headers=form_headers,
                    data=TestUtils.prepare_form_data(
                        {'item_id': f'screen:{screen.id}'}
                    ),
                )
            )
        TestUtils.check_api_response(
            api.patch(
                f'/display-controller-assign/{EVENT_ID}/{controller.id}/menu/{menu_id}',
                headers=form_headers,
            )
        )

        url = f'/view/display-controller/{EVENT_ID}/{controller.id}'
        page.goto(url)
        page.locator('#screen-menu').get_by_text('Check-in').click()
        expect(page.locator('#user-screen-header')).to_have_attribute(
            'data-page-title', 'Check-in'
        )
        expect(page).to_have_url(re.compile(f'{url}/1$'))

        TestUtils.check_api_response(
            api.patch(
                f'/display-controller-assign/{EVENT_ID}/{controller.id}'
                f'/screen/{results.uniq_id}',
                headers=form_headers,
            )
        )
        expect(page.locator('#screen-menu')).to_have_count(0, timeout=20_000)
        expect(page.locator('#user-screen-header')).to_have_attribute(
            'data-page-title', 'Results'
        )

    def test_a_multi_screen_on_a_destination_cycles_through_its_pages(
        self,
        page: Page,
        api_request_context: APIRequestContext,
    ):
        api = api_request_context
        tournament = TestUtils.create_tournament(
            EVENT_ID,
            'Split tournament',
            json_file='test-screens',
            via_api_request_context=api,
        )
        family = TestUtils.create_family(
            api,
            EVENT_ID,
            tournament,
            'split-players',
            ScreenType.PLAYERS,
            {'parts': 2},
        )
        controller = TestUtils.create_display_controller(api, EVENT_ID, 'Projector')
        TestUtils.check_api_response(
            api.patch(
                f'/display-controller-assign/{EVENT_ID}/{controller.id}'
                f'/family/{family.uniq_id}',
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
            )
        )
        refresher = page.locator('.display-controller-refresher')
        url = f'/view/display-controller/{EVENT_ID}/{controller.id}'
        page.goto(url)
        showing = f'?showing=family:{family.id}'
        expect(refresher).to_have_attribute('hx-get', f'{url}/1{showing}')
        expect(refresher).to_have_attribute(
            'hx-get', f'{url}/2{showing}', timeout=20_000
        )

    def test_a_refresh_left_unanswered_is_given_up_and_said_on_the_screen(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament: StoredTournament,
    ):
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Check-in',
            ScreenType.CHECK_IN,
            {'init_set_tournament_ids': [tournament.id]},
        )
        page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        page.evaluate(
            "document.body.addEventListener('htmx:timeout',"
            ' () => { window.refreshGivenUp = true; })'
        )
        held: list[Route] = []

        def hold(route: Route) -> None:
            # Playwright tags its handler, which a builtin such as list.append
            # cannot take.
            held.append(route)

        page.route(f'**/view/screen/{EVENT_ID}/**', hold)
        refresher = page.locator('.screen-refresher')
        expect(refresher).to_have_class(re.compile('htmx-request'), timeout=20_000)
        expect(page.locator('#please-wait')).not_to_have_class(
            re.compile('htmx-request')
        )
        notice = page.get_by_test_id('late-notice')
        expect(notice).to_be_hidden()
        page.wait_for_function('window.refreshGivenUp === true', timeout=20_000)
        expect(notice).to_be_visible()
        with page.expect_request(f'**/view/screen/{EVENT_ID}/**', timeout=20_000):
            pass
        with page.expect_request(
            lambda request: 'refreshes-given-up' in (request.post_data or ''),
            timeout=20_000,
        ) as report:
            page.unroute_all(behavior='ignoreErrors')
        payload = report.value.post_data_json
        assert payload is not None
        assert payload['given_up'] >= 1
        expect(notice).to_be_hidden()

    def test_the_refreshes_leave_the_scrolling_message_to_run(
        self,
        page: Page,
        api_request_context: APIRequestContext,
        tournament: StoredTournament,
    ):
        screen = TestUtils.create_screen(
            api_request_context,
            EVENT_ID,
            'Check-in',
            ScreenType.CHECK_IN,
            {
                'init_set_tournament_ids': [tournament.id],
                'message_text': 'Silence please while the games are played. ' * 8,
            },
        )
        page.goto(f'/view/screen/{EVENT_ID}/{screen.uniq_id}')
        expect(page.locator('html')).to_have_class(
            re.compile('alert-message-scrolling')
        )
        page.wait_for_load_state('networkidle')
        page.evaluate("""() => {
            window.refreshes = 0;
            window.moves = 0;
            const property = Object.getOwnPropertyDescriptor(
                Animation.prototype, 'currentTime'
            );
            Object.defineProperty(Animation.prototype, 'currentTime', {
                get: property.get,
                set(value) { window.moves += 1; property.set.call(this, value); },
            });
            document.addEventListener('htmx:afterSettle', () => { window.refreshes += 1; });
        }""")
        page.wait_for_function('window.refreshes >= 3', timeout=20_000)
        assert page.evaluate('window.moves') == 0

        # The text put back by a refresh goes on from where it was.
        page.evaluate("""() => {
            const text = document.getElementById('alert-message-text');
            text.replaceWith(text.cloneNode(true));
            document.dispatchEvent(new Event('htmx:afterSettle'));
        }""")
        assert page.evaluate('window.moves') == 1

    def test_an_empty_tab_leads_to_the_guide(self, page: Page):
        page.goto(f'/event/{EVENT_ID}/rotators')
        page.get_by_test_id('display-guide-link').click()
        expect(page).to_have_url(re.compile(f'/event/{EVENT_ID}/display_guide$'))
        expect(page.get_by_test_id('display-switcher-guide')).to_have_attribute(
            'aria-current', 'page'
        )
