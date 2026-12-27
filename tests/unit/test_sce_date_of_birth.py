"""Sharly-Chess.com only knows the year of birth of a player: a full date of
birth held locally is kept as long as the years agree."""

from datetime import date

import pytest

from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredPlayer
from plugins.sce.sce_data import SCEPlayerSyncData
from tests.unit.test_sce_multi_computer_sync import (
    EVENT_UNIQ_ID,
    LOCAL_SCE_TOURNAMENT_ID,
    MultiComputerSyncTestCase,
    OTHER_LOCAL_SCE_TOURNAMENT_ID,
    event_data,
    registration,
)

DATE_OF_BIRTH = date(1990, 5, 17)


@pytest.mark.unit
class TestDateOfBirthFromSCE(MultiComputerSyncTestCase):
    def augment(
        self, stored_player: StoredPlayer, year_of_birth: int | None
    ) -> StoredPlayer:
        sync_data = SCEPlayerSyncData(
            tournament_id=LOCAL_SCE_TOURNAMENT_ID,
            last_name='LOCAL',
            year_of_birth=year_of_birth,
        )
        tournament = self.load_event().tournaments_by_id[self.t1_id]
        sync_data.augment_stored_player(stored_player, tournament)
        return stored_player

    def test_full_date_of_the_same_year_is_kept(self) -> None:
        player = self.augment(StoredPlayer(id=None, date_of_birth=DATE_OF_BIRTH), 1990)

        assert player.date_of_birth == DATE_OF_BIRTH

    def test_full_date_of_another_year_is_replaced_by_the_year(self) -> None:
        player = self.augment(StoredPlayer(id=None, date_of_birth=DATE_OF_BIRTH), 1991)

        assert player.date_of_birth is None
        assert player.year_of_birth == 1991

    def test_year_is_set_when_no_date_is_known(self) -> None:
        player = self.augment(StoredPlayer(id=None, year_of_birth=1989), 1990)

        assert player.date_of_birth is None
        assert player.year_of_birth == 1990

    def test_no_year_from_sce_leaves_the_date(self) -> None:
        player = self.augment(StoredPlayer(id=None, date_of_birth=DATE_OF_BIRTH), None)

        assert player.date_of_birth == DATE_OF_BIRTH

    def add_player_born_on(self, date_of_birth: date) -> int:
        player_id = self.add_player('SCE-A')
        with EventDatabase(EVENT_UNIQ_ID, write=True) as database:
            database.execute(
                'UPDATE `player` SET `date_of_birth` = ?, `year_of_birth` = NULL '
                'WHERE `id` = ?',
                (date_of_birth.isoformat(), player_id),
            )
        return player_id

    @staticmethod
    def sce(**changes: object) -> dict:
        reg = registration('SCE-A')
        reg.update(changes)
        return event_data(
            {LOCAL_SCE_TOURNAMENT_ID: [reg], OTHER_LOCAL_SCE_TOURNAMENT_ID: []}
        )

    def test_check_in_pulled_from_sce_keeps_the_full_date(self) -> None:
        player_id = self.add_player_born_on(DATE_OF_BIRTH)

        self.harness.run(self.sce(checked_in=True))

        player = self.player(player_id)
        assert player.check_in
        assert player.date_of_birth == DATE_OF_BIRTH
        assert self.harness.ops == []

    def test_year_changed_on_sce_replaces_the_full_date(self) -> None:
        player_id = self.add_player_born_on(DATE_OF_BIRTH)

        self.harness.run(self.sce(year_of_birth=1991))

        player = self.player(player_id)
        assert player.date_of_birth is None
        assert player.year_of_birth == 1991
