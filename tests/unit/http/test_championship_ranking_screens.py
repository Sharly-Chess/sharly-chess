"""The rankings of a championship, shown on the screens of one of its events.

Two events count for the championship. The screens belong to the first one, and
show what both have played.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from litestar.testing import TestClient

from data.championship.championship_loader import ChampionshipLoader
from data.loader import EventLoader
from data.screens.screen_types import ChampionshipRankingScreenType
from database.sqlite.championship.championship_database import ChampionshipDatabase
from database.sqlite.championship.championship_store import StoredChampionshipCategory
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredBoard,
    StoredFamily,
    StoredPairing,
    StoredPlayer,
    StoredScreen,
    StoredTournamentPlayer,
)
from tests.test_config import ScreenType, TestUtils
from tests.unit.http.client import ApiClient
from tests.unit import test_championship_teams as teams
from tests.unit.http.test_ws_channels import receive, wait_until_subscribed
from utils.enum import Result

EVENT_ID = 'test-championship-screens-event'
SOURCE_EVENT_ID = 'test-championship-screens-source'
LONE_EVENT_ID = 'test-championship-screens-lone'
CHAMPIONSHIP_ID = 'test-championship-screens'
RENAMED_ID = 'test-championship-screens-renamed'
CHAMPIONSHIP_NAME = 'City Circuit'
PLAYERS = ('Ash', 'Birch', 'Cedar', 'Elm', 'Fir', 'Oak')
UNAVAILABLE = 'This championship ranking is not available.'
TYPE = ScreenType.CHAMPIONSHIP_RANKING
GENERAL = f'{CHAMPIONSHIP_ID}|'


def seed_event(event_id: str) -> dict[str, int]:
    """An event where each player beats the one that follows them, in pairs;
    returns the ids of its players by name."""
    TestUtils.create_event(event_id, overrides={'public': True})
    tournament = TestUtils.create_tournament(event_id, 'Stage', overrides={'rounds': 3})
    ids: dict[str, int] = {}
    with EventDatabase(event_id, write=True) as database:
        for number, name in enumerate(PLAYERS, start=1):
            player_id = database.add_stored_player(
                StoredPlayer(
                    id=None, last_name=name, first_name='Sam', fide_id=1000 + number
                )
            )
            database.add_stored_tournament_player(
                StoredTournamentPlayer(
                    tournament_id=tournament.id,
                    player_id=player_id,
                    pairing_number=number,
                )
            )
            ids[name] = player_id
        for index in range(0, len(PLAYERS), 2):
            winner, loser = ids[PLAYERS[index]], ids[PLAYERS[index + 1]]
            board_id = database.add_stored_board(
                StoredBoard(
                    id=None,
                    white_player_id=winner,
                    black_player_id=loser,
                    index=index // 2,
                )
            )
            for player_id, result in ((winner, Result.WIN), (loser, Result.LOSS)):
                database.add_stored_pairing(
                    StoredPairing(
                        tournament_id=tournament.id,
                        player_id=player_id,
                        round_=1,
                        result=result,
                        board_id=board_id,
                    )
                )
    ChampionshipLoader().add_source(CHAMPIONSHIP_ID, event_id, tournament.id)
    return ids


@dataclass
class Championship:
    category_id: int
    source_player_ids: dict[str, int]


@pytest.fixture
def championship() -> Iterator[Championship]:
    for uniq_id in (CHAMPIONSHIP_ID, RENAMED_ID):
        ChampionshipDatabase(uniq_id).file.unlink(missing_ok=True)
    ChampionshipDatabase(CHAMPIONSHIP_ID).create()
    loader = ChampionshipLoader()
    loader.set_name(CHAMPIONSHIP_ID, CHAMPIONSHIP_NAME)
    loader.set_championship_rules(CHAMPIONSHIP_ID, [('TOTAL_POINTS', None)])
    seed_event(EVENT_ID)
    source_player_ids = seed_event(SOURCE_EVENT_ID)
    category = loader.add_championship_category(
        CHAMPIONSHIP_ID, StoredChampionshipCategory(id=None, name='Veterans')
    )
    assert category.id is not None
    yield Championship(category.id, source_player_ids)
    for uniq_id in (CHAMPIONSHIP_ID, RENAMED_ID):
        ChampionshipLoader().delete_championship(uniq_id)
    for event_id in (EVENT_ID, SOURCE_EVENT_ID):
        EventLoader.unload_event(event_id)
        TestUtils.delete_event(event_id)


def create_screen(api: ApiClient, ranking: str = GENERAL, **values) -> StoredScreen:
    return TestUtils.create_screen(
        api, EVENT_ID, 'Standings', TYPE, {'championship_ranking': ranking} | values
    )


def create_family(http: TestClient, **values) -> StoredFamily:
    response = http.post(
        f'/family-create/{EVENT_ID}/{TYPE.value}',
        data={'public': 'on', 'championship_ranking': GENERAL} | values,
    )
    assert response.is_success
    (family,) = stored_families()
    return family


def stored_families() -> list[StoredFamily]:
    with EventDatabase(EVENT_ID) as database:
        return list(database.load_stored_families())


def stored_screens() -> list[StoredScreen]:
    with EventDatabase(EVENT_ID) as database:
        return list(database.load_stored_screens())


def view(client: TestClient, uniq_id: str) -> str:
    response = client.get(f'/view/screen/{EVENT_ID}/{uniq_id}')
    assert response.status_code == 200
    return response.text


def rows(markup: str) -> list[list[str]]:
    """The cells of every line of the ranking shown."""
    return [
        [
            re.sub(r'<[^>]+>', '', cell).strip()
            for cell in re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
        ]
        for row in re.findall(
            r'<tr[^>]*data-testid="championship-ranking-row"[^>]*>(.*?)</tr>',
            markup,
            re.DOTALL,
        )
    ]


def names(markup: str) -> list[str]:
    return [cells[1] for cells in rows(markup)]


def points(markup: str) -> dict[str, str]:
    return {cells[1]: cells[-2] for cells in rows(markup)}


def reverse_first_result(championship: Championship) -> None:
    """Birch is given the game won by Ash in the other event."""
    with EventDatabase(SOURCE_EVENT_ID, write=True) as database:
        for name, result in (('Ash', Result.LOSS), ('Birch', Result.WIN)):
            database.execute(
                'UPDATE `pairing` SET `result` = ? WHERE `player_id` = ?',
                (result.value, championship.source_player_ids[name]),
            )


@pytest.mark.unit
def test_a_screen_shows_the_points_of_every_event(
    http: TestClient, api: ApiClient, championship: Championship
):
    shown = view(http, create_screen(api).uniq_id)
    assert 'General ranking' in shown
    assert len(rows(shown)) == len(PLAYERS)
    assert points(shown)['ASH Sam'] == '2'


@pytest.mark.unit
def test_a_screen_shows_the_ranking_of_a_category(
    http: TestClient, api: ApiClient, championship: Championship
):
    screen = create_screen(api, f'{CHAMPIONSHIP_ID}|{championship.category_id}')
    assert screen.championship_category_id == championship.category_id
    assert 'Veterans' in view(http, screen.uniq_id)


@pytest.mark.unit
def test_a_paged_screen_splits_the_ranking(
    http: TestClient, championship: Championship
):
    family = create_family(http, number='4')
    assert family.tournament_id is None
    first = names(view(http, f'{family.uniq_id}:001'))
    second = names(view(http, f'{family.uniq_id}:002'))
    assert (len(first), len(second)) == (4, 2)
    assert len({*first, *second}) == len(PLAYERS)

    tab = http.get(f'/event/{EVENT_ID}/screens').text
    assert CHAMPIONSHIP_NAME in tab


@pytest.mark.unit
def test_a_paged_screen_shows_a_range_of_the_ranking(
    http: TestClient, championship: Championship
):
    family = create_family(http, first='2', last='4', parts='3')
    pages = [names(view(http, f'{family.uniq_id}:{page:03}')) for page in (1, 2, 3)]
    assert [len(page) for page in pages] == [1, 1, 1]
    whole = names(view(http, create_screen(ApiClient(http)).uniq_id))
    assert [name for page in pages for name in page] == whole[1:4]


@pytest.mark.unit
def test_the_hidden_columns_are_left_out(
    http: TestClient, api: ApiClient, championship: Championship
):
    screen = create_screen(
        api, ranking_columns='on', ranking_column_stages='on', columns=2
    )
    assert screen.ranking_hidden_columns == [
        'category',
        'gender',
        'birth-year',
        'federation',
        'club',
        'other-criteria',
    ]
    shown = view(http, screen.uniq_id)
    # The rank, the name, the points and the stages.
    assert {len(cells) for cells in rows(shown)} == {4}
    assert shown.count('<table') == 2


@pytest.mark.unit
def test_the_screen_is_drawn_again_once_another_event_changes(
    http: TestClient, api: ApiClient, championship: Championship
):
    screen = create_screen(api)
    url = f'/view/screen/{EVENT_ID}/{screen.uniq_id}'
    drawn = http.get(url).text
    since = re.search(r'"X-Sharly-Chess-If-Modified-Since": "([^"]+)"', drawn)
    assert since is not None
    http_date = re.search(r'"If-Modified-Since": "([^"]+)"', drawn)
    assert http_date is not None
    headers = {
        'If-Modified-Since': http_date.group(1),
        'X-Sharly-Chess-If-Modified-Since': since.group(1),
    }
    assert http.get(url, headers=headers).status_code == 304

    reverse_first_result(championship)
    again = http.get(url, headers=headers)
    assert again.status_code == 200
    assert points(again.text)['BIRCH Sam'] == '1'


@pytest.mark.unit
def test_the_screens_are_told_about_the_changes_of_another_event(
    http: TestClient, api: ApiClient, championship: Championship
):
    view(http, create_screen(api).uniq_id)
    with http.websocket_connect(f'/ws/event/{EVENT_ID}/screens') as socket:
        wait_until_subscribed(http, socket, EVENT_ID)
        reverse_first_result(championship)
        assert receive(socket)['event'] == f'screens-changed|{EVENT_ID}'


@pytest.mark.unit
def test_the_form_offers_the_rankings_of_the_championships_of_the_event(
    http: TestClient, championship: Championship
):
    ChampionshipDatabase(RENAMED_ID).create()
    ChampionshipLoader().set_name(RENAMED_ID, 'Elsewhere')
    for kind in ('screen', 'family'):
        form = http.get(f'/{kind}-modal/create/{EVENT_ID}/{TYPE.value}')
        assert form.status_code == 200
        assert f'{CHAMPIONSHIP_NAME} - General ranking' in form.text
        assert f'{CHAMPIONSHIP_NAME} - Veterans' in form.text
        assert 'Elsewhere' not in form.text
        assert 'name="tournament_id"' not in form.text


@pytest.mark.unit
def test_a_ranking_has_to_be_chosen(http: TestClient, championship: Championship):
    for kind in ('screen', 'family'):
        response = http.post(
            f'/{kind}-create/{EVENT_ID}/{TYPE.value}', data={'public': 'on'}
        )
        assert 'Please choose the ranking.' in response.text
    assert not stored_screens()
    assert not stored_families()


@pytest.mark.unit
def test_an_event_outside_any_championship_has_no_such_screens(
    http: TestClient, championship: Championship
):
    TestUtils.create_event(LONE_EVENT_ID)
    try:
        screen_type = ChampionshipRankingScreenType()
        lone = EventLoader().load_event(LONE_EVENT_ID)
        assert screen_type.creation_obstacle(lone) is not None
        assert screen_type.creation_obstacle(EventLoader().load_event(EVENT_ID)) is None
        tab = http.get(f'/event/{LONE_EVENT_ID}/screens')
        assert 'This event is not part of any championship.' in tab.text
    finally:
        EventLoader.unload_event(LONE_EVENT_ID)
        TestUtils.delete_event(LONE_EVENT_ID)


@pytest.mark.unit
def test_the_screens_follow_a_renamed_championship(
    http: TestClient, api: ApiClient, championship: Championship
):
    screen = create_screen(api)
    create_family(http)
    ChampionshipLoader().rename_championship(CHAMPIONSHIP_ID, RENAMED_ID)
    assert [stored.championship_uniq_id for stored in stored_screens()] == [RENAMED_ID]
    assert [stored.championship_uniq_id for stored in stored_families()] == [RENAMED_ID]
    assert len(rows(view(http, screen.uniq_id))) == len(PLAYERS)


@pytest.mark.unit
def test_a_screen_says_that_its_ranking_is_gone(
    http: TestClient, api: ApiClient, championship: Championship
):
    category = f'{CHAMPIONSHIP_ID}|{championship.category_id}'
    screen = create_screen(api, category)
    ChampionshipLoader().delete_championship_category(
        CHAMPIONSHIP_ID, championship.category_id
    )
    assert UNAVAILABLE in view(http, screen.uniq_id)

    family = create_family(http, number='4')
    ChampionshipLoader().delete_championship(CHAMPIONSHIP_ID)
    assert UNAVAILABLE in view(http, screen.uniq_id)
    assert UNAVAILABLE in view(http, f'{family.uniq_id}:001')
    assert http.get(f'/event/{EVENT_ID}/screens').status_code == 200
    form = http.get(f'/screen-modal/update/{EVENT_ID}/{screen.id}')
    assert f'value="{category}"' in form.text
    assert http.get(f'/family-modal/update/{EVENT_ID}/{family.id}').status_code == 200


@pytest.mark.unit
def test_a_screen_is_paged_and_put_back_on_one_page(
    http: TestClient, api: ApiClient, championship: Championship
):
    screen = create_screen(api, f'{CHAMPIONSHIP_ID}|{championship.category_id}')
    values = {
        'public': 'on',
        'championship_ranking': f'{CHAMPIONSHIP_ID}|{championship.category_id}',
    }
    form = http.get(f'/family-convert-modal/{EVENT_ID}/{screen.id}')
    assert form.status_code == 200
    assert 'The ranking over several pages' in form.text
    assert http.post(
        f'/family-convert/{EVENT_ID}/{screen.id}', data=values | {'parts': '2'}
    ).is_success
    assert not stored_screens()
    (family,) = stored_families()
    assert family.championship_category_id == championship.category_id
    assert family.tournament_id is None

    assert http.get(f'/screen-convert-modal/{EVENT_ID}/{family.id}').status_code == 200
    assert http.post(f'/screen-convert/{EVENT_ID}/{family.id}', data=values).is_success
    assert not stored_families()
    (converted,) = stored_screens()
    assert converted.championship_category_id == championship.category_id
    assert converted.stored_screen_sets == []


@pytest.mark.unit
def test_a_channel_shows_the_ranking(
    http: TestClient, api: ApiClient, championship: Championship
):
    screen = create_screen(api)
    channel = TestUtils.create_display_controller(
        api, EVENT_ID, 'Hall', screen_uniq_id=screen.uniq_id
    )
    shown = http.get(f'/view/display-controller/{EVENT_ID}/{channel.id}')
    assert shown.status_code == 200
    assert len(rows(shown.text)) == len(PLAYERS)


team_championship = teams.team_championship


@pytest.mark.unit
def test_the_ranking_of_a_team_championship_shows_the_teams(
    http: TestClient, team_championship: str
):
    ChampionshipLoader().set_championship_rules(
        team_championship, [('TOTAL_POINTS', None), ('DIRECT_ENCOUNTER', None)]
    )
    form = http.get(f'/family-modal/create/{teams.EVENT_A}/{TYPE.value}')
    assert 'ranking_column_federation' in form.text
    assert 'ranking_column_club' not in form.text

    response = http.post(
        f'/family-create/{teams.EVENT_A}/{TYPE.value}',
        data={
            'public': 'on',
            'championship_ranking': f'{team_championship}|',
            'number': '1',
        },
    )
    assert response.is_success
    with EventDatabase(teams.EVENT_A) as database:
        (family,) = database.load_stored_families()
    pages = [
        rows(http.get(f'/view/screen/{teams.EVENT_A}/{family.uniq_id}:{page:03}').text)
        for page in (1, 2)
    ]
    # The rank, the name, the federation, the two criteria and the stages.
    assert pages[0] == [['1', 'Alpha', 'FRA', '3', '—', '2/2']]
    assert pages[1] == [['2', 'Bravo', 'FRA', '0', '—', '2/2']]


@pytest.mark.unit
def test_a_screen_shows_nothing_once_its_event_left_the_championship(
    http: TestClient, api: ApiClient, championship: Championship
):
    left = 'This event does not count for the championship any more.'
    screen_ids = [
        create_screen(api).uniq_id,
        f'{create_family(http, number="4").uniq_id}:001',
    ]
    for screen_id in screen_ids:
        assert rows(view(http, screen_id))
    assert left not in http.get(f'/event/{EVENT_ID}/screens').text

    loader = ChampionshipLoader()
    source = next(
        source
        for source in loader.load_championship(CHAMPIONSHIP_ID).sources
        if source.event_uniq_id == EVENT_ID
    )
    with http.websocket_connect(f'/ws/event/{EVENT_ID}/screens') as socket:
        wait_until_subscribed(http, socket, EVENT_ID)
        loader.delete_source(CHAMPIONSHIP_ID, source.id)
        assert receive(socket)['event'] == f'screens-changed|{EVENT_ID}'
    for screen_id in screen_ids:
        shown = view(http, screen_id)
        assert UNAVAILABLE in shown
        assert not rows(shown)
    assert left in http.get(f'/event/{EVENT_ID}/screens').text

    loader.add_source(CHAMPIONSHIP_ID, EVENT_ID, source.tournament_id)
    for screen_id in screen_ids:
        assert rows(view(http, screen_id))
