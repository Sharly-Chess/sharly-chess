"""What an exported event holds of the connections and personal data."""

import pytest
from litestar.testing import TestClient

from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredAccount, StoredPlayer
from plugins.ffe import PLUGIN_NAME as FFE_PLUGIN_NAME
from tests.test_config import TestUtils

EVENT_ID = 'test-event-export-contents'

PASSWORD_HASH = 'the-hash-of-the-account'
FFE_PASSWORD = 'the-ffe-password'
PERIOD_FFE_PASSWORD = 'the-ffe-password-of-the-period'
MAIL = 'player@example.org'


@pytest.fixture
def event():
    if EventDatabase(EVENT_ID).exists():
        TestUtils.delete_event(EVENT_ID)
    TestUtils.create_event(EVENT_ID)
    TestUtils.create_tournament(EVENT_ID, 'A tournament')
    EventLoader().load_event(EVENT_ID).create_predefined_accounts()
    with EventDatabase(EVENT_ID, write=True) as database:
        database.add_stored_account(
            StoredAccount(
                id=None,
                active=True,
                first_name='Ann',
                last_name='Arbiter',
                password_hash=PASSWORD_HASH,
            )
        )
        database.add_stored_player(StoredPlayer(id=None, last_name='PLAYER', mail=MAIL))
        [stored_tournament] = database.load_stored_tournaments()
        assert stored_tournament.id is not None
        stored_tournament.plugin_data[FFE_PLUGIN_NAME] = {
            'ffe_id': 1,
            'password': FFE_PASSWORD,
        }
        database.update_stored_tournament(stored_tournament)
        for period in database.load_tournament_stored_periods(stored_tournament.id):
            assert period.id is not None
            database.set_tournament_period_plugin_data(
                period.id,
                {FFE_PLUGIN_NAME: {'ffe_id': 2, 'password': PERIOD_FFE_PASSWORD}},
            )
    yield
    TestUtils.delete_event(EVENT_ID)


def holds(content: bytes, text: str) -> bool:
    return text.encode() in content


@pytest.mark.unit
def test_an_export_leaves_out_what_was_not_asked_for(http: TestClient, event):
    content = http.get(
        f'/event-export/{EVENT_ID}', params={'include_players': 'on'}
    ).content
    assert holds(content, 'PLAYER')
    for text in (PASSWORD_HASH, FFE_PASSWORD, PERIOD_FFE_PASSWORD, MAIL):
        assert not holds(content, text), text


@pytest.mark.unit
def test_an_export_holds_the_connections_asked_for(http: TestClient, event):
    content = http.get(
        f'/event-export/{EVENT_ID}',
        params={
            'include_players': 'on',
            'include_private_player_data': 'on',
            'include_connection_data': 'on',
        },
    ).content
    for text in (PASSWORD_HASH, FFE_PASSWORD, PERIOD_FFE_PASSWORD, MAIL):
        assert holds(content, text), text
