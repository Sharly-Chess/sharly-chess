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
    reachable: bool,
    network: bool = True,
) -> None:
    monkeypatch.setattr(
        FfeLocalDataSource, 'is_available', property(lambda _self: installed)
    )
    monkeypatch.setattr(FfeOnlineDataSource, 'is_active', property(lambda _self: True))
    monkeypatch.setattr(FfeOnlineDataSource, 'connection_status', reachable)
    monkeypatch.setattr(NetworkMonitor, 'connected_status', network)


@pytest.mark.unit
def test_the_update_reads_the_online_database_and_falls_back_on_the_installed_copy(
    http: TestClient, tournament_id: int, monkeypatch: pytest.MonkeyPatch
):
    set_data_sources(monkeypatch, installed=True, reachable=True)
    add_player(tournament_id, 'A12345', None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    online, local = FfeOnlineDataSource.static_id(), FfeLocalDataSource.static_id()
    assert (
        f'/event-players-diff-modal/{EVENT_ID}/{online}/players'
        f'?fallback_data_source_id={local}'
    ) in response.text


@pytest.mark.unit
def test_the_update_reads_the_installed_copy_when_the_server_is_unreachable(
    http: TestClient, tournament_id: int, monkeypatch: pytest.MonkeyPatch
):
    set_data_sources(monkeypatch, installed=True, reachable=False)
    add_player(tournament_id, 'A12345', None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    local = FfeLocalDataSource.static_id()
    assert f'/event-players-diff-modal/{EVENT_ID}/{local}/players"' in response.text
    assert 'fallback_data_source_id' not in response.text


@pytest.mark.unit
def test_the_update_falls_back_on_the_installed_copy_without_a_network(
    http: TestClient, tournament_id: int, monkeypatch: pytest.MonkeyPatch
):
    set_data_sources(monkeypatch, installed=True, reachable=True, network=False)
    add_player(tournament_id, 'A12345', None)

    response = http.get(f'/event-player-data-banners/{EVENT_ID}')

    online, local = FfeOnlineDataSource.static_id(), FfeLocalDataSource.static_id()
    assert (
        f'/event-players-diff-modal/{EVENT_ID}/{online}/players'
        f'?fallback_data_source_id={local}'
    ) in response.text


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

    response = http.get(f'{url}/{online}/players?fallback_data_source_id={local}')

    assert response.status_code == 200
    assert 'id="player-diff-modal"' in response.text
    assert response.text.count('Could not connect to data source') == 1
    assert (
        'Could not connect to data source'
        not in http.get(f'{url}/{local}/players').text
    )
