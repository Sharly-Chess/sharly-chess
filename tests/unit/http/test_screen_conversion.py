"""A screen turned into a paged screen, and a paged screen turned into a
screen, from their edit modals.

The screen (or the paged screen) is replaced by one of the other kind, with
the same address: the rotators, the menus and the channels that showed it
show the new one, and the old address leads to it.
"""

from collections.abc import Iterator
from typing import Any

import pytest
from litestar.testing import TestClient

from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredMenu,
    StoredMenuItem,
    StoredScreen,
    StoredTournament,
)
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.client import ApiClient

EVENT_ID = 'test-screen-conversion-http'
TOURNAMENT_NAME = 'test-screen-conversion-http-tournament'
SCREEN_NAME = 'Converted screen'


@pytest.fixture
def tournament(api: ApiClient) -> Iterator[StoredTournament]:
    TestUtils.create_event(EVENT_ID)
    stored = TestUtils.create_tournament(
        EVENT_ID, TOURNAMENT_NAME, json_file='test-screens'
    )
    yield stored
    EventLoader.unload_event(EVENT_ID)
    TestUtils.delete_event(EVENT_ID)


def query(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with EventDatabase(EVENT_ID) as event_database:
        event_database.execute(sql, params)
        return [dict(row) for row in event_database.fetchall()]


def boards_screen(api: ApiClient, tournament: StoredTournament) -> StoredScreen:
    """A boards screen showing the boards 2 to 7 of the tournament."""
    stored_screen = TestUtils.create_screen(
        api,
        EVENT_ID,
        SCREEN_NAME,
        ScreenType.BOARDS,
        {'init_set_tournament_ids': [tournament.id]},
    )
    assert stored_screen.id is not None
    with EventDatabase(EVENT_ID, True) as event_database:
        (stored_screen_set,) = event_database.load_stored_screen_sets(stored_screen.id)
        stored_screen_set.first = 2
        stored_screen_set.last = 7
        event_database.update_stored_screen_set(stored_screen_set)
    return stored_screen


def show_everywhere(
    api: ApiClient, screen_id: int | None = None, family_id: int | None = None
) -> tuple[int, int, int]:
    """A rotator, a menu and a channel showing the screen or the paged
    screen, by their ids."""
    if screen_id is not None:
        rotator_id = TestUtils.create_rotator(
            api, EVENT_ID, 'Rotator', screen_ids=[screen_id]
        )
    else:
        rotator_id = TestUtils.create_rotator(
            api, EVENT_ID, 'Rotator', family_ids=[family_id]
        )
    with EventDatabase(EVENT_ID, True) as event_database:
        menu_id = event_database.add_stored_menu(StoredMenu(id=None, name='Menu'))
        event_database.add_stored_menu_item(
            StoredMenuItem(
                id=None, menu_id=menu_id, screen_id=screen_id, family_id=family_id
            )
        )
    display_controller = TestUtils.create_display_controller(api, EVENT_ID, 'Channel')
    assert display_controller.id is not None
    with EventDatabase(EVENT_ID, True) as event_database:
        event_database.execute(
            'UPDATE `display_controller` SET `screen_id` = ?, `family_id` = ?, '
            '`family_page` = ? WHERE `id` = ?',
            (
                screen_id,
                family_id,
                2 if family_id is not None else None,
                display_controller.id,
            ),
        )
    EventLoader.unload_event(EVENT_ID)
    return rotator_id, menu_id, display_controller.id


def family_form(tournament: StoredTournament, **values: Any) -> dict[str, Any]:
    return {
        'public': 'on',
        'name': SCREEN_NAME,
        'tournament_id': str(tournament.id),
        'message_text_checkbox': 'on',
    } | values


@pytest.mark.unit
def test_the_edit_modal_of_a_screen_offers_to_page_it(
    http: TestClient, api: ApiClient, tournament: StoredTournament
):
    stored_screen = boards_screen(api, tournament)
    response = http.get(f'/screen-modal/update/{EVENT_ID}/{stored_screen.id}')
    assert response.status_code == 200
    assert 'screen-kind-paged' in response.text

    converting = http.get(f'/family-convert-modal/{EVENT_ID}/{stored_screen.id}')
    assert converting.status_code == 200
    # The form of the paged screen comes filled with the range of the screen.
    assert 'value="2"' in converting.text
    assert 'value="7"' in converting.text
    assert 'screen-kind-single' in converting.text


@pytest.mark.unit
@pytest.mark.parametrize(
    ('obstacle', 'reason'),
    [
        ('several sets', 'it shows several sets'),
        ('specific boards', 'it shows specific board numbers'),
    ],
)
def test_a_screen_that_cannot_be_paged_says_why(
    http: TestClient,
    api: ApiClient,
    tournament: StoredTournament,
    obstacle: str,
    reason: str,
):
    """The switch is shown, its paged choice unavailable, with a tooltip
    that says why."""
    stored_screen = boards_screen(api, tournament)
    assert stored_screen.id is not None
    if obstacle == 'several sets':
        assert (
            http.post(f'/screen-set-create/{EVENT_ID}/{stored_screen.id}').status_code
            == 200
        )
    else:
        with EventDatabase(EVENT_ID, True) as event_database:
            (stored_screen_set,) = event_database.load_stored_screen_sets(
                stored_screen.id
            )
            stored_screen_set.fixed_board_order = 'specific'
            stored_screen_set.fixed_boards_str = '1, 3'
            event_database.update_stored_screen_set(stored_screen_set)
        EventLoader.unload_event(EVENT_ID)
    response = http.get(f'/screen-modal/update/{EVENT_ID}/{stored_screen.id}')
    assert response.status_code == 200
    assert 'screen-kind-paged' in response.text
    assert 'sc-segment-unavailable' in response.text
    assert 'aria-disabled="true"' in response.text
    assert reason in response.text
    assert '/family-convert-modal/' not in response.text
    converting = http.get(
        f'/family-convert-modal/{EVENT_ID}/{stored_screen.id}',
        follow_redirects=False,
    )
    assert converting.headers['location'].endswith('/error/400')


@pytest.mark.unit
def test_a_screen_turned_into_a_paged_screen_keeps_its_place_and_address(
    http: TestClient, api: ApiClient, tournament: StoredTournament
):
    stored_screen = boards_screen(api, tournament)
    assert stored_screen.id is not None
    uniq_id = stored_screen.uniq_id
    rotator_id, menu_id, display_controller_id = show_everywhere(
        api, screen_id=stored_screen.id
    )

    response = http.post(
        f'/family-convert/{EVENT_ID}/{stored_screen.id}',
        data=family_form(
            tournament,
            first='2',
            last='7',
            parts='2',
            display_controller_ids=str(display_controller_id),
        ),
    )
    assert response.status_code == 200

    assert not query('SELECT * FROM `screen` WHERE `id` = ?', (stored_screen.id,))
    (family,) = query('SELECT * FROM `family`')
    assert family['uniq_id'] == uniq_id
    assert (family['first'], family['last'], family['parts']) == (2, 7, 2)
    assert query(
        'SELECT * FROM `rotating_screen` WHERE `rotator_id` = ? AND `family_id` = ?',
        (rotator_id, family['id']),
    )
    assert query(
        'SELECT * FROM `menu_item` WHERE `menu_id` = ? AND `family_id` = ?',
        (menu_id, family['id']),
    )
    (display_controller,) = query(
        'SELECT * FROM `display_controller` WHERE `id` = ?', (display_controller_id,)
    )
    assert display_controller['screen_id'] is None
    assert display_controller['family_id'] == family['id']
    assert display_controller['family_page'] is None
    assert query(
        'SELECT * FROM `display_controller_item` WHERE `family_id` = ?',
        (family['id'],),
    )

    # The address of the screen leads to the paged screen.
    moved = http.get(f'/view/screen/{EVENT_ID}/{uniq_id}', follow_redirects=False)
    assert moved.status_code in (302, 303, 307)
    assert moved.headers['location'].endswith(
        f'/view/paged-screen/{EVENT_ID}/{uniq_id}'
    )
    refreshed = http.get(
        f'/view/screen/{EVENT_ID}/{uniq_id}',
        headers={'HX-Request': 'true'},
        follow_redirects=False,
    )
    assert refreshed.headers['HX-Redirect'].endswith(
        f'/view/paged-screen/{EVENT_ID}/{uniq_id}'
    )


@pytest.mark.unit
def test_a_screen_takes_another_address_when_a_paged_screen_has_its_own(
    http: TestClient, api: ApiClient, tournament: StoredTournament
):
    stored_screen = boards_screen(api, tournament)
    TestUtils.create_family(
        api, EVENT_ID, tournament, stored_screen.uniq_id, ScreenType.BOARDS
    )
    response = http.post(
        f'/family-convert/{EVENT_ID}/{stored_screen.id}',
        data=family_form(tournament, name='Paged copy'),
    )
    assert response.status_code == 200
    uniq_ids = {family['uniq_id'] for family in query('SELECT * FROM `family`')}
    assert uniq_ids == {stored_screen.uniq_id, f'{stored_screen.uniq_id}-2'}


@pytest.mark.unit
def test_a_paged_screen_turned_into_a_screen_keeps_its_place_and_address(
    http: TestClient, api: ApiClient, tournament: StoredTournament
):
    stored_family = TestUtils.create_family(
        api,
        EVENT_ID,
        tournament,
        'paged-boards',
        ScreenType.BOARDS,
        {'first': 2, 'last': 7, 'parts': 2},
    )
    assert stored_family.id is not None
    rotator_id, menu_id, display_controller_id = show_everywhere(
        api, family_id=stored_family.id
    )

    edited = http.get(f'/family-modal/update/{EVENT_ID}/{stored_family.id}')
    assert 'screen-kind-single' in edited.text
    assert (
        http.get(f'/screen-convert-modal/{EVENT_ID}/{stored_family.id}').status_code
        == 200
    )

    response = http.post(
        f'/screen-convert/{EVENT_ID}/{stored_family.id}',
        data={
            'public': 'on',
            'name': 'Boards on one page',
            'message_text_checkbox': 'on',
        },
    )
    assert response.status_code == 200

    assert not query('SELECT * FROM `family`')
    (screen,) = query('SELECT * FROM `screen`')
    assert screen['uniq_id'] == 'paged-boards'
    (screen_set,) = query(
        'SELECT * FROM `screen_set` WHERE `screen_id` = ?', (screen['id'],)
    )
    assert screen_set['tournament_id'] == tournament.id
    assert (screen_set['first'], screen_set['last']) == (2, 7)
    assert query(
        'SELECT * FROM `rotating_screen` WHERE `rotator_id` = ? AND `screen_id` = ?',
        (rotator_id, screen['id']),
    )
    assert query(
        'SELECT * FROM `menu_item` WHERE `menu_id` = ? AND `screen_id` = ?',
        (menu_id, screen['id']),
    )
    # The channel held on the second page shows the whole screen.
    (display_controller,) = query(
        'SELECT * FROM `display_controller` WHERE `id` = ?', (display_controller_id,)
    )
    assert display_controller['family_id'] is None
    assert display_controller['family_page'] is None
    assert display_controller['screen_id'] == screen['id']

    # The addresses of the paged screen and of its pages lead to the screen.
    for path in (
        f'/view/paged-screen/{EVENT_ID}/paged-boards',
        f'/view/screen/{EVENT_ID}/paged-boards:002',
    ):
        moved = http.get(path, follow_redirects=False)
        assert moved.status_code in (302, 303, 307)
        assert moved.headers['location'].endswith(
            f'/view/screen/{EVENT_ID}/paged-boards'
        )
    assert http.get(f'/view/screen/{EVENT_ID}/paged-boards').status_code == 200
