"""The players tab and the records of one player, over HTTP."""

import json
import re
from collections.abc import Iterator
from datetime import date
from unittest.mock import AsyncMock

import pytest
from litestar.testing import TestClient

from data.player import TournamentPlayer
from data.rating_check import RatingCheck, RatingCheckRow
from utils.types import PlayerRating
from data.tournament import Tournament
from tests.unit.http.events import EventUnderTest
from utils.enum import CheckInStatus, PlayerGender, PlayerTitle, Cadence

EVENT_ID = 'test-players-http'
TOURNAMENT_NAME = 'test-players-http-tournament'

EVENT = EventUnderTest(EVENT_ID, TOURNAMENT_NAME)


@pytest.fixture
def tournament() -> Iterator[Tournament]:
    EVENT.create(json_file='tec-swiss')
    yield EVENT.tournament()
    EVENT.delete()


def first_player(tournament: Tournament) -> TournamentPlayer:
    return sorted(tournament.tournament_players, key=lambda player: player.id)[0]


@pytest.mark.unit
def test_the_search_box_narrows_the_table_to_one_player(
    http: TestClient, tournament: Tournament
):
    """What is typed in the box is kept in the session, so the table
    comes back narrowed on every later render too."""
    player = first_player(tournament)
    response = http.get(
        f'/event/{EVENT_ID}/players/search', params={'search': player.last_name}
    )
    assert response.status_code == 200
    assert player.last_name in response.text
    others = [
        other
        for other in tournament.tournament_players
        if other.last_name != player.last_name
    ]
    assert others
    assert not any(other.last_name in response.text for other in others)
    cleared = http.get(f'/event/{EVENT_ID}/players/clear-filters')
    assert cleared.status_code == 200
    assert others[0].last_name in cleared.text


@pytest.mark.unit
def test_the_tab_offers_an_export_per_format(http: TestClient, tournament: Tournament):
    response = http.get(f'/event/{EVENT_ID}/players')
    assert response.status_code == 200
    assert f'/event-export-players/{EVENT_ID}/' in response.text


@pytest.mark.unit
def test_the_table_is_sorted_by_a_column(http: TestClient, tournament: Tournament):
    response = http.get(f'/event/{EVENT_ID}/players/sort/last_name')
    assert response.status_code == 200


@pytest.mark.unit
def test_a_withdrawn_player_is_taken_off_the_list(
    http: TestClient, tournament: Tournament
):
    """Withdrawing is the arbiter's answer to a player who leaves during
    the tournament: they stop counting as present, and any round still to
    come becomes a bye. Returning puts them back."""
    player = first_player(tournament)
    response = http.patch(f'/records/withdraw-player/{EVENT_ID}/{player.id}')
    assert response.status_code == 200
    assert not first_player(EVENT.tournament()).check_in

    returned = http.patch(f'/records/return-player/{EVENT_ID}/{player.id}')
    assert returned.status_code == 200
    assert first_player(EVENT.tournament()).check_in


@pytest.mark.unit
def test_a_player_who_has_played_is_not_deleted(
    http: TestClient, tournament: Tournament
):
    """Deleting them would leave their opponents' games pointing at
    nobody, so the arbiter is told to withdraw them instead."""
    player = first_player(tournament)
    before = len(tournament.tournament_players)
    response = http.delete(f'/player-delete/{EVENT_ID}/{player.id}')
    assert response.status_code == 200
    assert 'has pairings in tournament' in response.text
    assert len(EVENT.tournament().tournament_players) == before


@pytest.mark.unit
def test_a_player_who_has_not_played_is_deleted(
    http: TestClient, tournament: Tournament
):
    before = len(tournament.tournament_players)
    created = http.post(
        f'/player-create/{EVENT_ID}',
        data={
            'federation': 'FRA',
            'gender': '',
            'title': '',
            'tournament_id': str(tournament.id),
            'last_name': 'Latecomer',
        },
    )
    assert created.status_code == 200
    entered = EVENT.tournament().tournament_players
    assert len(entered) == before + 1
    latecomer = next(player for player in entered if player.last_name == 'Latecomer')
    response = http.delete(f'/player-delete/{EVENT_ID}/{latecomer.id}')
    assert response.status_code == 200
    assert len(EVENT.tournament().tournament_players) == before


@pytest.mark.unit
@pytest.mark.parametrize('action', ['update', 'clone'])
def test_the_player_modal_opens_for_every_action(
    http: TestClient, tournament: Tournament, action: str
):
    response = http.get(
        f'/player-modal/{action}/{EVENT_ID}/{first_player(tournament).id}'
    )
    assert response.status_code == 200


@pytest.mark.unit
def test_the_player_modal_script_carries_a_club_criterion_with_special_characters(
    http: TestClient,
):
    club = 'L\'Echiquier \\ "Romanais" </script>'
    EVENT.create(json_file='tec-swiss', tournament={'criteria': {'club': club}})
    try:
        tournament = EVENT.tournament()
        response = http.get(f'/player-modal/create/{EVENT_ID}')
    finally:
        EVENT.delete()

    assert response.status_code == 200
    declaration = re.search(r'var FILTERS_BY_TOURNAMENT = (.*);\n', response.text)
    assert declaration is not None
    assert json.loads(declaration.group(1))[str(tournament.id)] == [
        ['club_filter', club]
    ]
    assert '</script>' not in declaration.group(1)


@pytest.mark.unit
def test_a_player_who_is_not_there_has_no_row(http: TestClient, tournament: Tournament):
    response = http.get(f'/player-row/{EVENT_ID}/9999', follow_redirects=False)
    assert response.status_code == 302
    assert response.headers['location'].endswith('/error/404')


FULL_PLAYER = {
    'last_name': 'doe',
    'first_name': 'john',
    'date_of_birth': '2000-10-30',
    'gender': str(PlayerGender.MAN.value),
    'club': 'SC Club',
    'federation': 'FRA',
    'fixed': '100',
    'tournament_rating': '1000',
    'title': str(PlayerTitle.GRANDMASTER.value),
    'mail': 'john.doe@sharly-chess.com',
    'owed': '10',
    'paid': '20',
    'comment': 'Comment',
}


@pytest.mark.unit
def test_a_player_is_stored_as_the_form_was_filled_in(
    http: TestClient, tournament: Tournament
):
    """Every field of the entry form, read back from the event it was
    written to."""
    response = http.post(
        f'/player-create/{EVENT_ID}',
        data=FULL_PLAYER | {'tournament_id': str(tournament.id)},
    )
    assert response.status_code == 200

    entered = next(
        player
        for player in EVENT.tournament().tournament_players
        if player.last_name == 'doe'
    )
    assert entered.first_name == 'john'
    assert entered.date_of_birth == date(2000, 10, 30)
    assert entered.gender == PlayerGender.MAN
    assert entered.club.name == 'SC Club'
    assert entered.federation.name == 'FRA'
    assert entered.fixed == 100
    assert entered.ratings == {
        Cadence.STANDARD: PlayerRating(manual=1000),
        Cadence.RAPID: PlayerRating(),
        Cadence.BLITZ: PlayerRating(),
    }
    assert entered.title == PlayerTitle.GRANDMASTER
    assert entered.mail == 'john.doe@sharly-chess.com'
    assert entered.owed == 10
    assert entered.paid == 20
    assert entered.comment == 'Comment'


@pytest.mark.unit
def test_a_player_is_renamed_and_then_removed(http: TestClient, tournament: Tournament):
    created = http.post(
        f'/player-create/{EVENT_ID}',
        data=FULL_PLAYER | {'tournament_id': str(tournament.id)},
    )
    assert created.status_code == 200
    entered = next(
        player
        for player in EVENT.tournament().tournament_players
        if player.last_name == 'doe'
    )

    renamed = http.patch(
        f'/player-update/{EVENT_ID}/{entered.id}',
        data=FULL_PLAYER | {'tournament_id': str(tournament.id), 'last_name': 'hoe'},
    )
    assert renamed.status_code == 200
    assert [
        player.last_name
        for player in EVENT.tournament().tournament_players
        if player.id == entered.id
    ] == ['hoe']

    removed = http.delete(f'/player-delete/{EVENT_ID}/{entered.id}')
    assert removed.status_code == 200
    assert entered.id not in {
        player.id for player in EVENT.tournament().tournament_players
    }


@pytest.mark.unit
def test_the_ratings_update_lists_what_the_lists_would_change(
    http: TestClient, tournament: Tournament
):
    response = http.get(
        f'/event-ratings-check-modal/{EVENT_ID}/players',
        params={'tournament_id': tournament.id},
    )
    assert response.status_code == 200
    assert 'ratings-check-modal' in response.text
    assert 'Rating lists used' in response.text

    updated = http.patch(
        f'/event-ratings-update/{EVENT_ID}/players',
        data={'tournament_id': str(tournament.id)},
        follow_redirects=False,
    )
    assert updated.status_code == 303


@pytest.mark.unit
@pytest.mark.parametrize(
    'proposed, disabled',
    [
        ({'version': '2026-10-01'}, True),
        ({'version': '2026-10-01', 'k': 20}, False),
        ({'version': '2026-10-01', 'fide': 1820}, False),
    ],
)
def test_the_ratings_update_is_disabled_when_the_ratings_are_up_to_date(
    http: TestClient,
    tournament: Tournament,
    monkeypatch: pytest.MonkeyPatch,
    proposed: dict,
    disabled: bool,
):
    def ratings(version: str, fide: int = 1800, k: int = 40):
        rating = PlayerRating.from_stored_value(
            {
                'fide': fide,
                'k': k,
                'origins': {'f': {'source': 'fide', 'version': version}},
            }
        )
        return dict.fromkeys(Cadence, rating)

    player = first_player(tournament)
    cadence, preference, sequence = player.event.rating_resolution(tournament)
    listed = ratings(**proposed)
    row = RatingCheckRow(
        player=player,
        period=None,
        cadence=cadence,
        preference=preference,
        sequence=sequence,
        current=ratings('2026-09-01'),
        listed=listed,
        kept=listed,
    )
    monkeypatch.setattr(
        'web.controllers.admin.player_admin_controller.check_ratings',
        AsyncMock(return_value=RatingCheck(rows=[row], not_found=[], lists=[])),
    )
    response = http.get(
        f'/event-ratings-check-modal/{EVENT_ID}/players',
        params={'tournament_id': tournament.id},
    )
    assert response.status_code == 200
    button = re.search(r'<button[^>]*update-ratings-button[^>]*>', response.text)
    assert button is not None
    assert bool(re.search(r'\sdisabled\b', button[0])) == disabled
    assert ('enterKeypressFromModal' in response.text) != disabled
    assert ('new coefficient (K)' in response.text) == ('k' in proposed)


@pytest.mark.unit
def test_the_ratings_check_banner_can_be_dismissed(
    http: TestClient, tournament: Tournament
):
    banner = http.get(f'/event-ratings-check-banner/{EVENT_ID}')
    assert banner.status_code == 200
    dismissed = http.patch(f'/event-ratings-check-dismiss/{EVENT_ID}')
    assert dismissed.status_code == 200
    assert (
        'ratings-check-banner'
        not in http.get(f'/event-ratings-check-banner/{EVENT_ID}').text
    )


@pytest.mark.unit
def test_a_fide_rating_cannot_be_corrected_below_the_fide_floor(
    http: TestClient, tournament: Tournament
):
    response = http.post(
        f'/player-create/{EVENT_ID}',
        data={
            'last_name': 'floor',
            'first_name': 'fide',
            'gender': str(PlayerGender.MAN.value),
            'tournament_id': str(tournament.id),
            'ratings': '{"1": {"fide": 1800, "origins": {"f": {"source": "fide"}}}}',
            'tournament_rating': '1000',
        },
    )
    assert 'Invalid rating [1000]' in response.text


@pytest.mark.unit
def test_the_form_shows_the_prescribed_rating_of_a_player_no_list_rates(
    http: TestClient, tournament: Tournament
):
    """The estimate the federation prescribes follows the date of birth the
    form holds, before the player is saved."""
    response = http.post(
        f'/player-create/{EVENT_ID}',
        data={
            'first_name': 'young',
            'gender': str(PlayerGender.MAN.value),
            'date_of_birth': '2015-01-01',
            'tournament_id': str(tournament.id),
        },
    )
    assert 'placeholder="1299"' in response.text


@pytest.mark.unit
def test_the_prescribed_rating_follows_the_date_of_birth(
    http: TestClient, tournament: Tournament
):
    def placeholder(date_of_birth: str) -> str:
        response = http.get(
            f'/player-prescribed-rating/{EVENT_ID}',
            params={'tournament_id': tournament.id, 'date_of_birth': date_of_birth},
        )
        assert response.status_code == 200
        return response.json()['placeholder']

    assert placeholder('2015-01-01') == '1299'
    assert placeholder('1990') == '1399'


def _live_update(http: TestClient, shown: list[int], changed: list[int] | None):
    response = http.post(
        f'/event/{EVENT_ID}/players/live-update',
        json={
            'shown_player_ids': shown,
            'changed_player_ids': changed,
            'loaded_pages': 1,
            'complete': True,
        },
    )
    assert response.status_code == 200
    order = re.search(
        r'<script type="application/json" id="players-live-order">(.*?)</script>',
        response.text,
    )
    assert order
    rendered = [
        int(player_id)
        for player_id in re.findall(r'<tr id="player-(\d+)"', response.text)
    ]
    return json.loads(order.group(1)), rendered


@pytest.mark.unit
def test_a_live_update_renders_only_the_rows_the_page_lacks_or_that_changed(
    http: TestClient, tournament: Tournament
):
    """A page showing every row but one gets that one, and the row of the
    player named as changed; the others it already shows are not sent."""
    order, rendered = _live_update(http, [], None)
    assert sorted(order) == sorted(
        player.id for player in tournament.tournament_players
    )
    assert rendered == order
    missing, changed = order[3], order[5]
    shown = [player_id for player_id in order if player_id != missing]
    order_again, rendered = _live_update(http, shown, [changed])
    assert order_again == order
    assert rendered == sorted([missing, changed], key=order.index)


@pytest.mark.unit
def test_a_live_update_drops_the_players_the_filters_no_longer_keep(
    http: TestClient, tournament: Tournament
):
    """Under a filter on the players not checked in, a player who checks in
    leaves the order the page is told to show."""
    player = first_player(tournament)
    http.get(f'/event/{EVENT_ID}/players')
    http.get(
        f'/event/{EVENT_ID}/players/set-filter/check_in',
        params={'filters': ['', str(CheckInStatus.ABSENT.value)]},
    )
    if player.check_in:
        http.patch(f'/player-table/check-in-player/{EVENT_ID}/{player.id}')
    order, _ = _live_update(http, [], None)
    assert player.id in order
    http.patch(f'/player-table/check-in-player/{EVENT_ID}/{player.id}')
    order_after, rendered = _live_update(http, order, [player.id])
    assert order_after == [player_id for player_id in order if player_id != player.id]
    assert rendered == []
