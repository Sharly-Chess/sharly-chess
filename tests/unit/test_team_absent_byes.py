"""The zero-point byes of the absent teams of a team Swiss are not
pairings: a round holding nothing else reads as not paired, so it can be
paired again once it has been unpaired, and the team pairings leave them
out.
"""

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from common.exception import OptionError
from data.access_levels.client import Client
from data.event import Event
from data.loader import EventLoader
from data.print_documents.documents import TeamPairingsPrintDocument
from data.print_documents.options import RoundPrintOption, TournamentPrintOption
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredPlayer,
    StoredTeam,
    StoredTournamentPlayer,
)
from tests.test_config import TestUtils
from utils.enum import EventType, TeamByeType

EVENT_ID = 'test-team-absent-byes'
TOURNAMENT_NAME = 'swiss'
TEAM_COUNT = 6
TEAM_SIZE = 2
ABSENT_TEAMS = 2


_loaded: list[Event] = []


def _load() -> Tournament:
    """The tournament, read again from the database. The tournament only
    holds a weak reference to its event, which is kept here."""
    with contextlib.suppress(KeyError):
        EventLoader.unload_event(EVENT_ID)
    _loaded[:] = [EventLoader().load_event(EVENT_ID)]
    return _loaded[0].tournaments_by_name[TOURNAMENT_NAME]


@pytest.fixture
def tournament() -> Iterator[Tournament]:
    """A team Swiss of six teams, the last two not checked in."""
    TestUtils.create_event(EVENT_ID, overrides={'event_type': EventType.TEAM})
    stored_tournament = TestUtils.create_tournament(
        EVENT_ID,
        TOURNAMENT_NAME,
        overrides={
            'rounds': 3,
            'team_player_count': TEAM_SIZE,
            'pairing': 'TEAM_SWISS_STANDARD',
        },
    )
    tournament_id = stored_tournament.id
    assert tournament_id is not None
    with EventDatabase(EVENT_ID, write=True) as database:
        for team_index in range(TEAM_COUNT):
            team_id = database.add_stored_team(
                StoredTeam(
                    id=None,
                    name=f'Team {team_index + 1}',
                    tournament_id=tournament_id,
                    pairing_number=team_index + 1,
                    check_in=team_index < TEAM_COUNT - ABSENT_TEAMS,
                )
            )
            for board_index in range(TEAM_SIZE):
                player_id = database.add_stored_player(
                    StoredPlayer(
                        id=None,
                        last_name=f'Player {team_index + 1}.{board_index + 1}',
                        team_id=team_id,
                        team_index=board_index,
                        check_in=True,
                    )
                )
                database.add_stored_tournament_player(
                    StoredTournamentPlayer(
                        tournament_id=tournament_id,
                        player_id=player_id,
                        pairing_number=team_index * TEAM_SIZE + board_index + 1,
                    )
                )
    yield _load()
    _loaded.clear()
    with contextlib.suppress(KeyError):
        EventLoader.unload_event(EVENT_ID)
    TestUtils.delete_event(EVENT_ID)


def _byes(tournament: Tournament, round_: int) -> set[str]:
    return {
        team_board.team_a.name
        for team_board in tournament.get_round_team_boards(round_)
        if team_board.is_manual_bye
    }


def _pair_and_unpair(tournament: Tournament) -> Tournament:
    assert tournament.generate_round_pairings(1) == ''
    tournament = _load()
    tournament.board_operations.unpair(tournament.get_round_boards(1))
    return _load()


@pytest.mark.unit
def test_the_absent_teams_get_a_zero_point_bye(tournament: Tournament):
    assert tournament.generate_round_pairings(1) == ''
    tournament = _load()
    assert _byes(tournament, 1) == {'Team 5', 'Team 6'}
    assert all(
        team_board.bye_type == TeamByeType.ZPB
        for team_board in tournament.get_round_team_boards(1)
        if team_board.is_manual_bye
    )
    assert tournament.round_has_pairings(1)


@pytest.mark.unit
def test_an_unpaired_round_keeps_the_byes_and_reads_as_not_paired(
    tournament: Tournament,
):
    tournament = _pair_and_unpair(tournament)
    assert _byes(tournament, 1) == {'Team 5', 'Team 6'}
    assert not tournament.round_has_pairings(1)
    assert tournament.current_round == 0


@pytest.mark.unit
def test_an_unpaired_round_can_be_paired_again(tournament: Tournament):
    tournament = _pair_and_unpair(tournament)
    assert tournament.generate_round_pairings(1) == ''
    tournament = _load()
    assert tournament.round_has_pairings(1)
    assert _byes(tournament, 1) == {'Team 5', 'Team 6'}
    matches = [
        team_board
        for team_board in tournament.get_round_team_boards(1)
        if not team_board.is_bye
    ]
    assert len(matches) == (TEAM_COUNT - ABSENT_TEAMS) // 2


@pytest.mark.unit
def test_a_bye_given_ahead_does_not_pair_the_round(tournament: Tournament):
    team = next(team for team in tournament.teams if team.name == 'Team 1')
    with EventDatabase(EVENT_ID, write=True) as database:
        team.set_round_bye(2, TeamByeType.HPB, database)
    tournament = _load()
    assert _byes(tournament, 2) == {'Team 1'}
    assert not tournament.round_has_pairings(2)


def _team_pairings(tournament: Tournament) -> TeamPairingsPrintDocument:
    event = tournament.event
    client = Client.for_event_administrator(event)
    values: dict[str, Any] = {
        TournamentPrintOption.static_id(): tournament.id,
        RoundPrintOption.static_id(): 1,
    }
    document_options = [
        type(option)(event, values.get(option.id, option.default_value))
        for option in TeamPairingsPrintDocument(client).default_options()
    ]
    document = TeamPairingsPrintDocument(client, document_options)
    document.validate_options()
    return document


@pytest.mark.unit
def test_the_team_pairings_leave_out_the_byes_of_the_absent_teams(
    tournament: Tournament,
):
    assert tournament.generate_round_pairings(1) == ''
    tournament = _load()
    team_boards = _team_pairings(tournament).team_boards
    assert len(team_boards) == (TEAM_COUNT - ABSENT_TEAMS) // 2
    assert all(not team_board.is_bye for team_board in team_boards)


@pytest.mark.unit
def test_the_team_pairings_of_an_unpaired_round_are_refused(
    tournament: Tournament,
):
    tournament = _pair_and_unpair(tournament)
    with pytest.raises(OptionError):
        _team_pairings(tournament)
