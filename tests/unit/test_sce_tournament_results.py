"""The tournament results payload uploaded to the SCE platform."""

from contextlib import suppress
from itertools import pairwise
from unittest import TestCase

import pytest

from data.event import Event
from data.loader import EventLoader
from data.pairings.settings import (
    KeizerAbsenceFractionSetting,
    KeizerRounding,
    KeizerRoundingSetting,
)
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import (
    StoredPlayer,
    StoredTournamentPlayer,
    set_stored_fields,
)
from plugins.sce.sce_tournament_results_builder import build_tournament_results
from tests.test_config import TestUtils
from utils.enum import Result

EVENT_ID = 'test-sce-tournament-results-event'
TOURNAMENT_ID = 'test-sce-tournament-results-tournament'


@pytest.mark.unit
class SCETournamentResultsTestCase(TestCase):
    def setUp(self) -> None:
        TestUtils.create_event(EVENT_ID)
        TestUtils.create_tournament(
            EVENT_ID, TOURNAMENT_ID, json_file='median-buchholz-byes'
        )

    def tearDown(self) -> None:
        TestUtils.delete_event(EVENT_ID)

    def test_requested_byes_are_sent_as_unpaired_rows(self) -> None:
        self._event: Event = EventLoader().load_event(EVENT_ID)
        tournament = self._event.tournaments_by_name[TOURNAMENT_ID]
        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')

        expected = {
            (round_, player.pairing_number, pairing.result.value)
            for player in tournament.tournament_players
            for round_, pairing in player.pairings.items()
            if pairing.board is None and pairing.result != Result.NO_RESULT
        }
        self.assertTrue(expected)
        self.assertEqual(
            expected,
            {
                (
                    pairing['round'],
                    pairing['whitePairingNumber'],
                    pairing['whiteResult'],
                )
                for pairing in payload['pairings']
                if pairing['blackPairingNumber'] == -2
            },
        )

    def test_standings_show_the_ranking_criteria_with_the_first_in_bold(self) -> None:
        self._event = EventLoader().load_event(EVENT_ID)
        tournament = self._event.tournaments_by_name[TOURNAMENT_ID]
        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')

        columns = payload['tournament']['displayConfig']['rankingColumns']
        keys = [column['key'] for column in columns]
        self.assertNotIn('points', keys)
        tie_break_columns = [
            column for column in columns if column['key'].startswith('tb:')
        ]
        self.assertEqual(
            [f'tb:{i}' for i in range(len(tournament.tie_breaks))],
            [column['key'] for column in tie_break_columns],
        )
        self.assertEqual(
            [True] + [False] * (len(tie_break_columns) - 1),
            [column.get('bold', False) for column in tie_break_columns],
        )

    def test_tied_players_share_a_rank(self) -> None:
        self._event = EventLoader().load_event(EVENT_ID)
        tournament_id = self._event.tournaments_by_name[TOURNAMENT_ID].id
        # Ranked on the points alone, players on the same score are tied.
        with EventDatabase(EVENT_ID, write=True) as database:
            database.delete_all_tournament_stored_tie_breaks(tournament_id)
        EventLoader.unload_event(EVENT_ID)
        self._event = EventLoader().load_event(EVENT_ID)
        tournament = self._event.tournaments_by_name[TOURNAMENT_ID]
        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')

        standings = payload['rankings'][0]['standings']
        self.assertEqual(1, standings[0]['rank'])
        for position, (previous, standing) in enumerate(pairwise(standings), start=2):
            if standing['points'] == previous['points']:
                self.assertEqual(previous['rank'], standing['rank'])
            else:
                self.assertEqual(position, standing['rank'])
        self.assertLess(len({s['rank'] for s in standings}), len(standings))

    def test_each_board_is_sent_with_the_table_number_shown(self) -> None:
        for leave_holes in (False, True):
            with self.subTest(leave_holes=leave_holes):
                with suppress(KeyError):
                    EventLoader.unload_event(EVENT_ID)
                self._event = EventLoader().load_event(EVENT_ID)
                tournament = self._event.tournaments_by_name[TOURNAMENT_ID]
                tournament.__dict__['leave_fixed_board_holes'] = leave_holes
                fixed_board = tournament.get_round_boards(1)[2]
                set_stored_fields(fixed_board.stored_board, fixed_number=1)
                tournament._round_board_numbers_cache.clear()
                self.assertNotEqual(fixed_board.standard_number, fixed_board.number)
                payload = build_tournament_results(
                    tournament, 'sce-event', 'sce-tournament'
                )

                tables = {
                    pairing['board']: pairing['table']
                    for pairing in payload['pairings']
                    if pairing['round'] == 1 and pairing['board'] > 0
                }
                self.assertEqual(
                    {
                        board.position: board.number
                        for board in tournament.get_round_boards(1)
                    },
                    tables,
                )


KEIZER_EVENT_ID = 'test-sce-keizer-results-event'
KEIZER_TOURNAMENT_NAME = 'keizer'
KEIZER_PLAYER_COUNT = 5


@pytest.mark.unit
class SCEKeizerResultsTestCase(TestCase):
    def setUp(self) -> None:
        TestUtils.create_event(KEIZER_EVENT_ID)
        TestUtils.create_tournament(
            KEIZER_EVENT_ID,
            KEIZER_TOURNAMENT_NAME,
            overrides={'rounds': 5, 'pairing': 'KEIZER_STANDARD'},
        )
        with EventDatabase(KEIZER_EVENT_ID, write=True) as database:
            tournament_id = next(
                stored.id
                for stored in database.load_stored_tournaments()
                if stored.name == KEIZER_TOURNAMENT_NAME
            )
            assert tournament_id is not None
            self._tournament_id = tournament_id
        self._add_players(KEIZER_PLAYER_COUNT)

    def _add_players(self, count: int) -> None:
        with EventDatabase(KEIZER_EVENT_ID, write=True) as database:
            first = len(database.load_stored_players())
            for index in range(first, first + count):
                player_id = database.add_stored_player(
                    StoredPlayer(
                        id=None,
                        last_name=f'P{index}',
                        ratings={1: {'standard': 2000 - index * 100}},
                        check_in=True,
                    )
                )
                database.add_stored_tournament_player(
                    StoredTournamentPlayer(
                        tournament_id=self._tournament_id, player_id=player_id
                    )
                )

    def tearDown(self) -> None:
        TestUtils.delete_event(KEIZER_EVENT_ID)

    def _load(self) -> Tournament:
        with suppress(KeyError):
            EventLoader.unload_event(KEIZER_EVENT_ID)
        self._event = EventLoader().load_event(KEIZER_EVENT_ID)
        return self._event.tournaments_by_name[KEIZER_TOURNAMENT_NAME]

    def _play_rounds(self, rounds: int = 2) -> Tournament:
        for round_ in range(1, rounds + 1):
            tournament = self._load()
            self.assertEqual('', tournament.generate_round_pairings(round_))
            tournament = self._load()
            for board in tournament.get_round_boards(round_):
                if board.black_tournament_player is not None:
                    tournament.add_result(board, Result.WIN)
        return self._load()

    def test_keizer_tournaments_are_sent_as_keizer(self) -> None:
        tournament = self._play_rounds()
        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')
        self.assertEqual('keizer', payload['tournament']['type'])

    def test_each_board_carries_the_keizer_scores_before_the_round(self) -> None:
        tournament = self._play_rounds()
        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')
        players_by_pairing_number = tournament.tournament_players_by_pairing_number

        boards = [pairing for pairing in payload['pairings'] if pairing['board'] > 0]
        self.assertTrue(boards)
        for pairing in boards:
            totals = tournament.keizer_scorer.totals_after(pairing['round'] - 1)
            white = players_by_pairing_number[pairing['whitePairingNumber']]
            self.assertEqual(round(totals[white.id], 2), pairing['whitePoints'])
            if pairing['blackPairingNumber'] > 0:
                black = players_by_pairing_number[pairing['blackPairingNumber']]
                self.assertEqual(round(totals[black.id], 2), pairing['blackPoints'])
            else:
                self.assertNotIn('blackPoints', pairing)

    def test_standings_points_are_the_keizer_totals(self) -> None:
        tournament = self._play_rounds()
        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')
        players_by_pairing_number = tournament.tournament_players_by_pairing_number
        totals = tournament.keizer_scorer.totals_after(2)

        standings = payload['rankings'][0]['standings']
        self.assertEqual(KEIZER_PLAYER_COUNT, len(standings))
        for standing in standings:
            player = players_by_pairing_number[standing['pairingNumber']]
            self.assertEqual(round(totals[player.id], 2), standing['points'])

    def test_fractional_totals_are_sent_to_two_decimals(self) -> None:
        with EventDatabase(KEIZER_EVENT_ID, write=True) as database:
            database.set_tournament_pairing_settings(
                self._tournament_id,
                {
                    KeizerAbsenceFractionSetting.static_id(): 0.33,
                    KeizerRoundingSetting.static_id(): KeizerRounding.NONE.value,
                },
            )
        # With an odd field, each round's pairing-allocated bye counts as an
        # absence worth a fraction of the player's own value; nine players
        # over five rounds give totals such as 17.310000000000002.
        self._add_players(4)
        tournament = self._play_rounds(5)
        totals = [
            total
            for round_ in range(1, 6)
            for total in tournament.keizer_scorer.totals_after(round_).values()
        ]
        self.assertTrue(any(total != round(total, 2) for total in totals))

        payload = build_tournament_results(tournament, 'sce-event', 'sce-tournament')

        sent = [standing['points'] for standing in payload['rankings'][0]['standings']]
        for pairing in payload['pairings']:
            sent += [
                pairing[key] for key in ('whitePoints', 'blackPoints') if key in pairing
            ]
        self.assertTrue(sent)
        for points in sent:
            self.assertIsInstance(points, float)
            self.assertEqual(round(points, 2), points)
