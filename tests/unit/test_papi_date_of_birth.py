"""The Papi export and the FFE upload wait for the full date of birth of
every player with an FFE licence number; the others are sent with their
year of birth."""

from datetime import date
from unittest import TestCase

import pytest

from data.loader import EventLoader
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredPlayer, StoredTournamentPlayer
from plugins.ffe import NATIONAL_SOURCE_ID, PLUGIN_NAME as FFE_PLUGIN_NAME
from plugins.ffe.papi_converter import PapiConverter
from plugins.ffe.utils import FfePlayerPluginData, PlayerFFELicence
from tests.test_config import TestUtils

EVENT_ID = 'test-papi-date-of-birth'


@pytest.mark.unit
class PapiDateOfBirthTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        TestUtils.create_event(EVENT_ID)
        self.tournament_id = TestUtils.create_tournament(EVENT_ID, 'Open').id
        with EventDatabase(EVENT_ID, write=True) as database:
            stored_event = database.load_stored_event()
            if FFE_PLUGIN_NAME not in stored_event.enabled_plugins:
                stored_event.enabled_plugins = [
                    *stored_event.enabled_plugins,
                    FFE_PLUGIN_NAME,
                ]
            database.update_stored_event(stored_event)

    def tearDown(self) -> None:
        TestUtils.delete_event(EVENT_ID)
        super().tearDown()

    def add_player(
        self,
        last_name: str,
        licence_number: str | None,
        date_of_birth: date | None = None,
        year_of_birth: int | None = None,
    ) -> None:
        with EventDatabase(EVENT_ID, write=True) as database:
            player_id = database.add_stored_player(
                StoredPlayer(
                    id=None,
                    last_name=last_name,
                    first_name='Player',
                    date_of_birth=date_of_birth,
                    year_of_birth=year_of_birth,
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
                StoredTournamentPlayer(
                    tournament_id=self.tournament_id, player_id=player_id
                )
            )

    @property
    def tournament(self) -> Tournament:
        # Tournaments only hold a weak reference to their event.
        self.event = EventLoader().load_event(EVENT_ID)
        return self.event.tournaments_by_id[self.tournament_id]

    def test_licensed_players_with_a_full_date_can_be_exported(self) -> None:
        self.add_player('ALPHA', 'A12345', date_of_birth=date(1990, 5, 17))
        self.add_player('BRAVO', 'B12345', date_of_birth=date(2012, 1, 3))

        assert PapiConverter.papi_export_unavailable_message(self.tournament) is None

    def test_players_without_licence_number_need_no_full_date(self) -> None:
        self.add_player('ALPHA', None, year_of_birth=1990)
        self.add_player('BRAVO', None)
        # Typed in freely on registration: not a licence number
        self.add_player('CHARLIE', 'unknown', year_of_birth=1990)

        assert PapiConverter.papi_export_unavailable_message(self.tournament) is None

    def test_licensed_players_with_a_year_only_block_the_export(self) -> None:
        self.add_player('ALPHA', 'A12345', date_of_birth=date(1990, 5, 17))
        self.add_player('BRAVO', 'B12345', year_of_birth=1990)
        self.add_player('CHARLIE', 'C12345')

        message = PapiConverter.papi_export_unavailable_message(self.tournament)

        assert message is not None
        assert 'BRAVO' in message
        assert 'CHARLIE' in message
        assert 'ALPHA' not in message

    def test_message_names_a_few_players_only(self) -> None:
        for index in range(PapiConverter.MAX_NAMED_PLAYERS + 2):
            self.add_player(f'P{index}', f'A1234{index}', year_of_birth=1990)

        message = PapiConverter.papi_export_unavailable_message(self.tournament)

        assert message is not None
        assert str(PapiConverter.MAX_NAMED_PLAYERS + 2) in message
        assert f'P{PapiConverter.MAX_NAMED_PLAYERS + 1}' not in message
