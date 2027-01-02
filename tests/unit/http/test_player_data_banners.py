"""The banners of the players tab asking to update players from a data
source, over HTTP."""

import re
from collections.abc import Iterator
from datetime import date

import pytest
from litestar.testing import TestClient

from common.network import NetworkMonitor
from data.player import Player
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredPlayer, StoredTournamentPlayer
from plugins.ffe import NATIONAL_SOURCE_ID, PLUGIN_NAME as FFE_PLUGIN_NAME
from plugins.ffe.ffe_data_sources import FfeLocalDataSource, FfeOnlineDataSource
from plugins.ffe.utils import FfePlayerPluginData, PlayerFFELicence
from tests.test_config import TestUtils

EVENT_ID = 'test-player-data-banners-http'


@pytest.fixture
def tournament_id() -> Iterator[int]:
    TestUtils.create_event(EVENT_ID)
    tournament_id = TestUtils.create_tournament(EVENT_ID, 'Open').id
    with EventDatabase(EVENT_ID, write=True) as database:
        stored_event = database.load_stored_event()
        if FFE_PLUGIN_NAME not in stored_event.enabled_plugins:
            stored_event.enabled_plugins = [
                *stored_event.enabled_plugins,
                FFE_PLUGIN_NAME,
            ]
        database.update_stored_event(stored_event)
    yield tournament_id
    TestUtils.delete_event(EVENT_ID)


def add_player(
    tournament_id: int, licence_number: str | None, date_of_birth: date | None
) -> None:
    with EventDatabase(EVENT_ID, write=True) as database:
        player_id = database.add_stored_player(
            StoredPlayer(
                id=None,
                last_name='PLAYER',
                first_name='Player',
                date_of_birth=date_of_birth,
                year_of_birth=None if date_of_birth else 1990,
                national_id=licence_number,
                national_source=NATIONAL_SOURCE_ID if licence_number else None,
                plugin_data={
                    FFE_PLUGIN_NAME: FfePlayerPluginData(
                        ffe_licence=PlayerFFELicence.A
                        if licence_number
                        else PlayerFFELicence.NONE,
                        league=None,
                    ).to_stored_value()
                },
            )
        )
        database.add_stored_tournament_player(
            StoredTournamentPlayer(tournament_id=tournament_id, player_id=player_id)
        )


@pytest.mark.unit
def test_licensed_players_with_a_year_only_are_to_be_updated(
    http: TestClient, tournament_id: int
):
    add_player(tournament_id, 'A12345', None)
    add_player(tournament_id, 'B12345', None)
    add_player(tournament_id, 'C12345', date(1990, 5, 17))
    add_player(tournament_id, None, None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    assert response.status_code == 200
    assert 'table-status-bar' in response.text
    assert '2 licensed players' in response.text
    assert f'/event-players-diff-modal/{EVENT_ID}/ffe-' in response.text


@pytest.mark.unit
def test_no_banner_when_the_dates_of_birth_are_known(
    http: TestClient, tournament_id: int
):
    add_player(tournament_id, 'A12345', date(1990, 5, 17))
    add_player(tournament_id, None, None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    assert response.status_code == 200
    assert 'table-status-bar' not in response.text


@pytest.mark.unit
def test_the_data_transfer_menu_follows_the_changes_of_the_players(
    http: TestClient, tournament_id: int
):
    response = http.get(f'/event/{EVENT_ID}/players')

    assert response.status_code == 200
    wrapper = re.search(
        r'<div\s+id="nav-admin-data-transfer-item-wrapper"[^>]*>', response.text
    )
    assert wrapper is not None
    assert 'renumber_players from:body' in wrapper[0]


def set_data_sources(
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
    reachable: bool | None,
    network: bool = True,
) -> None:
    monkeypatch.setattr(
        FfeLocalDataSource, 'is_available', property(lambda _self: installed)
    )
    monkeypatch.setattr(FfeOnlineDataSource, 'is_active', property(lambda _self: True))
    monkeypatch.setattr(FfeOnlineDataSource, 'connection_status', reachable)
    monkeypatch.setattr(NetworkMonitor, 'connected_status', network)


@pytest.mark.unit
@pytest.mark.parametrize('network', [True, False])
@pytest.mark.parametrize('reachable', [True, False, None])
def test_the_update_reads_the_online_database(
    http: TestClient,
    tournament_id: int,
    monkeypatch: pytest.MonkeyPatch,
    reachable: bool | None,
    network: bool,
):
    """Whatever the last known status of the online database, which may be out
    of date: the update window tries it."""
    set_data_sources(monkeypatch, installed=True, reachable=reachable, network=network)
    add_player(tournament_id, 'A12345', None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    online = FfeOnlineDataSource.static_id()
    assert f'/event-players-diff-modal/{EVENT_ID}/{online}/players"' in response.text


@pytest.mark.unit
def test_the_update_reads_the_installed_copy_when_the_online_database_is_inactive(
    http: TestClient, tournament_id: int, monkeypatch: pytest.MonkeyPatch
):
    set_data_sources(monkeypatch, installed=True, reachable=True)
    monkeypatch.setattr(FfeOnlineDataSource, 'is_active', property(lambda _self: False))
    add_player(tournament_id, 'A12345', None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    local = FfeLocalDataSource.static_id()
    assert f'/event-players-diff-modal/{EVENT_ID}/{local}/players"' in response.text


@pytest.mark.unit
@pytest.mark.parametrize('network', [True, False])
def test_the_update_window_warns_that_it_reads_the_installed_copy(
    http: TestClient,
    tournament_id: int,
    monkeypatch: pytest.MonkeyPatch,
    network: bool,
):
    async def no_match(_self, _players: list[Player]) -> list[StoredPlayer]:
        return []

    async def unreachable(_self, _players: list[Player]) -> None:
        return None

    set_data_sources(monkeypatch, installed=True, reachable=True, network=network)
    monkeypatch.setattr(FfeLocalDataSource, 'get_match_stored_players', no_match)
    monkeypatch.setattr(FfeOnlineDataSource, 'get_match_stored_players', unreachable)
    add_player(tournament_id, 'A12345', None)
    online, local = FfeOnlineDataSource.static_id(), FfeLocalDataSource.static_id()
    url = f'/event-players-diff-modal/{EVENT_ID}'

    response = http.get(f'{url}/{online}/players')

    assert response.status_code == 200
    assert 'id="player-diff-modal"' in response.text
    assert response.text.count('Could not connect to data source') == 1
    assert (
        'Could not connect to data source'
        not in http.get(f'{url}/{local}/players').text
    )


def menu_data_source_ids(http: TestClient) -> list[str]:
    response = http.get(f'/event/{EVENT_ID}/players')
    assert response.status_code == 200
    return re.findall(
        rf'/event-players-diff-modal/{EVENT_ID}/([^/"]+)/players', response.text
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ('installed', 'online_first', 'expected'),
    [
        (True, True, FfeOnlineDataSource),
        (True, False, FfeLocalDataSource),
        (False, False, FfeOnlineDataSource),
    ],
)
def test_the_update_menu_has_one_entry_for_both_versions_of_a_list(
    http: TestClient,
    tournament_id: int,
    monkeypatch: pytest.MonkeyPatch,
    installed: bool,
    online_first: bool,
    expected: type[FfeLocalDataSource | FfeOnlineDataSource],
):
    """It opens the version read first, or the online one when the list is
    not installed."""
    set_data_sources(monkeypatch, installed=installed, reachable=True)
    monkeypatch.setattr(FfeLocalDataSource, 'is_active', property(lambda _self: True))
    monkeypatch.setattr(
        FfeLocalDataSource, 'tries_online_first', property(lambda _self: online_first)
    )

    ffe_ids = [id_ for id_ in menu_data_source_ids(http) if id_.startswith('ffe-')]

    assert ffe_ids == [expected.static_id()]


@pytest.mark.unit
@pytest.mark.parametrize('shown', [FfeOnlineDataSource, FfeLocalDataSource])
def test_the_update_window_switches_between_the_versions_of_a_list(
    http: TestClient,
    tournament_id: int,
    monkeypatch: pytest.MonkeyPatch,
    shown: type[FfeLocalDataSource | FfeOnlineDataSource],
):
    async def no_match(_self, _players: list[Player]) -> list[StoredPlayer]:
        return []

    set_data_sources(monkeypatch, installed=True, reachable=True)
    for data_source_type in (FfeOnlineDataSource, FfeLocalDataSource):
        monkeypatch.setattr(data_source_type, 'is_active', property(lambda _self: True))
        monkeypatch.setattr(data_source_type, 'get_match_stored_players', no_match)
    add_player(tournament_id, 'A12345', None)

    response = http.get(
        f'/event-players-diff-modal/{EVENT_ID}/{shown.static_id()}/players'
        f'?tournament_id={tournament_id}'
    )

    assert response.status_code == 200
    buttons = {
        match['id']: match[0]
        for match in re.finditer(
            r'<button[^>]*data-testid="players-update-from-(?P<id>[^"]+)"[^>]*>',
            response.text,
        )
    }
    assert set(buttons) == {
        FfeOnlineDataSource.static_id(),
        FfeLocalDataSource.static_id(),
    }
    for data_source_id, button in buttons.items():
        is_shown = data_source_id == shown.static_id()
        assert f'aria-pressed="{str(is_shown).lower()}"' in button
        assert f'/{EVENT_ID}/{data_source_id}/players"' in button
        assert str(tournament_id) in button.split('hx-vals=')[1]
