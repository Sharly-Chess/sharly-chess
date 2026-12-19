"""The licence numbers a Papi file is given.

A Papi file takes six characters, and no two players with the same one.
"""

import contextlib
from pathlib import Path

import pytest

from common.tool_installer import PapiConverterInstaller
from data.loader import EventLoader
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredPlayer, StoredTournamentPlayer
from plugins.ffe.papi_converter import PapiConverter
from tests.test_config import TestUtils

EVENT_ID = 'test-papi-licence-numbers'
TOURNAMENT_NAME = 'tournament'
NATIONAL_IDS = {
    'ALPHA': 'A12345',
    'BETA': ' ab1234 ',
    'GAMMA': 'Francaise',
    'DELTA': 'francaise',
    'EPSILON': '190626351788',
    'ZETA': None,
}


@pytest.mark.unit
class TestPapiLicenceNumbers:
    def teardown_method(self):
        TestUtils.delete_event(EVENT_ID)

    def _setup(self):
        TestUtils.create_event(EVENT_ID, overrides={'federation': 'FRA'})
        TestUtils.create_tournament(EVENT_ID, TOURNAMENT_NAME)
        with EventDatabase(EVENT_ID, write=True) as database:
            tournament_id = next(
                stored.id
                for stored in database.load_stored_tournaments()
                if stored.name == TOURNAMENT_NAME
            )
            assert tournament_id is not None
            for name, national_id in NATIONAL_IDS.items():
                player_id = database.add_stored_player(
                    StoredPlayer(
                        id=None,
                        last_name=name,
                        national_id=national_id,
                        plugin_data={'ffe': {'ffe_licence': 'A'}},
                    )
                )
                database.add_stored_tournament_player(
                    StoredTournamentPlayer(
                        tournament_id=tournament_id, player_id=player_id
                    )
                )
        with contextlib.suppress(KeyError):
            EventLoader.unload_event(EVENT_ID)
        self._event = EventLoader().load_event(EVENT_ID)
        return self._event.tournaments_by_name[TOURNAMENT_NAME]

    def test_only_well_formed_licence_numbers_are_given(self):
        papi = PapiConverter().tournament_to_papi_data(self._setup())
        assert {
            player.lastName: (player.nrFFE, player.licenceType)
            for player in papi.players
            if player.lastName in NATIONAL_IDS
        } == {
            'ALPHA': ('A12345', 'A'),
            'BETA': ('AB1234', 'A'),
            'GAMMA': (None, 'N'),
            'DELTA': (None, 'N'),
            'EPSILON': (None, 'N'),
            'ZETA': (None, 'N'),
        }

    def test_the_papi_file_is_written(self, tmp_path: Path):
        if not PapiConverterInstaller().executable_path.exists():
            pytest.skip('papi-converter binary not installed')
        target = tmp_path / 'export.papi'
        PapiConverter().write_papi_file(self._setup(), target)
        assert target.exists()
