import io
import re
import xml.etree.ElementTree as ET
from datetime import date
from sqlite3 import IntegrityError
from unittest import TestCase
from unittest.mock import PropertyMock, patch

import pytest

from data.event import Event
from data.input_output.tournament_exporters import (
    PgnAllRoundsTournamentExporter,
    PgnTournamentExporter,
)
from data.loader import EventLoader
from data.player import TournamentPlayer
from data.tie_breaks import TieBreakManager, TieBreak
from data.tie_breaks.tie_breaks import (
    PointsTieBreak,
    StandardBuchholzTieBreak,
    WinsTieBreak,
)
from data.tournament import Tournament
from database.sqlite.event.event_database import EventDatabase
from database.sqlite.event.event_store import StoredAccount, StoredRole
from plugins.chess_results.chess_results_mappers import ChessResultsTieBreak
from plugins.chess_results.chess_results_session import ChessResultsSession
from plugins.chess_results.utils import CRUtils
from plugins.ffe.ffe_tie_breaks import PapiPerformanceTieBreak
from plugins.ffe.papi_converter import PapiConverter
from plugins.fra_schools import PLUGIN_NAME as FRA_SCHOOLS_PLUGIN_NAME
from plugins.fra_schools.utils import FRASchool, FRASchoolsUtils
from tests.test_config import TestUtils
from utils.enum import Result, RoleType
from utils.time_control import trf25_to_pgn


EVENT_ID = 'test-tournament-exporters-event'
TOURNAMENT_ID = 'tournament-test-exporters'


@pytest.mark.unit
class TournamentExporterTestCase(TestCase):
    event: Event
    tournament: Tournament

    def setUp(self):
        super().setUp()
        TestUtils.create_event(EVENT_ID)
        TestUtils.create_tournament(EVENT_ID, TOURNAMENT_ID, json_file='tec-swiss')
        self.event = EventLoader().load_event(EVENT_ID)
        self.tournament = self.event.tournaments_by_name[TOURNAMENT_ID]

    def tearDown(self):
        TestUtils.delete_event(EVENT_ID)
        super().tearDown()

    # -------------------------------------------------------------------------
    # TRF
    # -------------------------------------------------------------------------

    def test_trf_players_level_on_every_criterion_share_the_rank(self):
        """Ranked on the points alone, the four players on 3.5 are level
        (C.07 Art. 4.2) and the rank field, which allows ties, says so."""
        self._set_tie_breaks([])
        rank_by_name = {
            player.name: player.rank for player in self.tournament.to_trf().players
        }
        self.assertEqual(rank_by_name['BRUNO'], 1)
        for name in ('ALYX', 'CHARLINE', 'DAVID', 'STEPHAN'):
            self.assertEqual(rank_by_name[name], 2, name)
        self.assertEqual(rank_by_name['FRANCK'], 6)
        self.assertEqual(rank_by_name['LAIS'], 16)

    # -------------------------------------------------------------------------
    # Chess-Results
    # -------------------------------------------------------------------------

    def test_chess_results_all_tie_breaks_implemented(self):
        for tie_break in TieBreakManager(self.event).objects():
            try:
                ChessResultsTieBreak.from_tie_break(self.tournament, tie_break)
            except NotImplementedError:
                self.fail(f'Tie-break [{tie_break.id}] not handled.')

    def test_chess_results_exports_each_arbiter_role(self):
        assert self.tournament.id is not None

        account_by_role = {}
        for role_type, first_name in (
            (RoleType.CHIEF_ARBITER, 'Chief'),
            (RoleType.DEPUTY_ARBITER, 'Deputy'),
            (RoleType.ARBITER, 'Simple'),
        ):
            account_by_role[role_type] = self.event.create_account(
                StoredAccount(
                    id=None,
                    active=True,
                    first_name=first_name,
                    last_name='Arbiter',
                    stored_roles=[
                        StoredRole(
                            account_id=None,
                            role=role_type.value,
                            tournament_ids=[self.tournament.id],
                        )
                    ],
                )
            )

        with patch.object(CRUtils, 'encrypt', return_value='encrypted-test-sid'):
            xml = ChessResultsSession(self.tournament).build_tournament_xml(
                self.tournament,
                sid='test-sid',
                tnr='test-key',
                creator_id='test-creator',
                state=None,
            )
        tournament_data = ET.fromstring(xml).find('./tournamentdata/tournament')
        assert tournament_data is not None
        assert tournament_data.attrib['chiefarbiter'] == 'Arbiter, Chief'
        assert tournament_data.attrib['deputyarbiter'] == 'Arbiter, Deputy'
        assert tournament_data.attrib['arbiter'] == 'Arbiter, Simple'
        assert self.tournament.arbiters == [account_by_role[RoleType.ARBITER]]

        simple_arbiter = account_by_role[RoleType.ARBITER]
        with (
            EventDatabase(EVENT_ID, write=True) as database,
            self.assertRaises(IntegrityError),
        ):
            database.add_stored_roles(
                simple_arbiter.id,
                RoleType.DEPUTY_ARBITER.value,
                [self.tournament.id],
            )

    def test_chess_results_uploads_the_official_k_factor_only(self):
        """The coefficient (k) reaches Chess-Results in the ``kfaktor``
        attribute when it is the player's official one; an estimate is not
        uploaded, as it would make the site show wrong rating changes."""
        tournament_players = list(
            self.tournament.tournament_players_by_pairing_number.values()
        )
        with_k_factor = tournament_players[0]
        ratings = dict(with_k_factor.ratings)
        ratings[self.tournament.cadence].k_factor = 20
        with_k_factor.update_ratings(ratings)

        with patch.object(CRUtils, 'encrypt', return_value='encrypted-test-sid'):
            xml = ChessResultsSession(self.tournament).build_tournament_xml(
                self.tournament,
                sid='test-sid',
                tnr='test-key',
                creator_id='test-creator',
                state=None,
            )
        k_factors_by_id = {
            player.attrib['id']: player.attrib['kfaktor']
            for player in ET.fromstring(xml).findall('./players/player')
        }
        assert k_factors_by_id[str(with_k_factor.id)] == '20'
        assert k_factors_by_id[str(tournament_players[1].id)] == ''

    def test_chess_results_uploads_the_rating_change(self):
        """Chess-Results displays the rating change it is given rather than
        computing one, so the player's change over the tournament is
        uploaded in ``rtgdifference`` — only when it rests on the official
        coefficient (k)."""
        tournament_players = list(
            self.tournament.tournament_players_by_pairing_number.values()
        )
        with_k_factor = tournament_players[0]
        ratings = dict(with_k_factor.ratings)
        ratings[self.tournament.cadence].k_factor = 20
        with_k_factor.update_ratings(ratings)

        with patch.object(CRUtils, 'encrypt', return_value='encrypted-test-sid'):
            xml = ChessResultsSession(self.tournament).build_tournament_xml(
                self.tournament,
                sid='test-sid',
                tnr='test-key',
                creator_id='test-creator',
                state=None,
            )
        changes_by_id = {
            player.attrib['id']: player.attrib['rtgdifference']
            for player in ET.fromstring(xml).findall('./players/player')
        }
        assert changes_by_id[str(with_k_factor.id)] == str(
            with_k_factor.fide_rating_change
        )
        assert changes_by_id[str(with_k_factor.id)] not in ('', '0')
        assert changes_by_id[str(tournament_players[1].id)] == ''

    def test_chess_results_uploads_the_date_of_birth(self):
        """``dob`` carries the year of birth alone as ``yyyy0000``, even
        when the full date is known, and is empty when it is unknown."""
        with_date, with_year, without = list(
            self.tournament.tournament_players_by_pairing_number.values()
        )[:3]
        with_date.stored_player.date_of_birth = date(2009, 3, 7)
        with_year.stored_player.date_of_birth = None
        with_year.stored_player.year_of_birth = 1994
        without.stored_player.date_of_birth = None
        without.stored_player.year_of_birth = None

        with patch.object(CRUtils, 'encrypt', return_value='encrypted-test-sid'):
            xml = ChessResultsSession(self.tournament).build_tournament_xml(
                self.tournament,
                sid='test-sid',
                tnr='test-key',
                creator_id='test-creator',
                state=None,
            )
        dob_by_id = {
            player.attrib['id']: player.attrib['dob']
            for player in ET.fromstring(xml).findall('./players/player')
        }
        assert dob_by_id[str(with_date.id)] == '20090000'
        assert dob_by_id[str(with_year.id)] == '19940000'
        assert dob_by_id[str(without.id)] == ''

    def _chess_results_club_names_by_id(self) -> dict[str, str]:
        with patch.object(CRUtils, 'encrypt', return_value='encrypted-test-sid'):
            xml = ChessResultsSession(self.tournament).build_tournament_xml(
                self.tournament,
                sid='test-sid',
                tnr='test-key',
                creator_id='test-creator',
                state=None,
            )
        return {
            player.attrib['id']: player.attrib['clubname']
            for player in ET.fromstring(xml).findall('./players/player')
        }

    def test_chess_results_uploads_the_club(self):
        player = next(
            iter(self.tournament.tournament_players_by_pairing_number.values())
        )
        player.stored_player.club = 'Echiquier Brestois'
        club_names_by_id = self._chess_results_club_names_by_id()
        assert club_names_by_id[str(player.id)] == 'Echiquier Brestois'

    def _enable_fra_schools(
        self, school_competition: bool
    ) -> tuple[TournamentPlayer, TournamentPlayer]:
        """Enable the French schools for the event and return two players of
        the club Echiquier Brestois, the first of them at school."""
        self.event.stored_event.enabled_plugins = ['ffe', FRA_SCHOOLS_PLUGIN_NAME]
        FRASchoolsUtils.get_event_plugin_data(
            self.event
        ).school_competition = school_competition
        school = FRASchool(code='0291869Z', name='LA CROIX ROUGE', city='BREST')
        school_id = FRASchoolsUtils.add_event_school(self.event, school, save=False)
        with_school, without_school = list(
            self.tournament.tournament_players_by_pairing_number.values()
        )[:2]
        with_school.stored_player.club = 'Echiquier Brestois'
        without_school.stored_player.club = 'Echiquier Brestois'
        FRASchoolsUtils.get_player_plugin_data(with_school).fra_school_id = school_id
        return with_school, without_school

    def _papi_clubs_by_last_name(self) -> dict[str, str | None]:
        papi_data = PapiConverter().tournament_to_papi_data(
            self.tournament, is_ffe_upload=True
        )
        return {player.lastName: player.club for player in papi_data.players}

    def test_school_competition_uploads_the_school_in_place_of_the_club(self):
        """In a school competition, the club uploaded to Chess-Results and to
        the FFE is the school of the player, and is empty for a player without
        a school."""
        with_school, without_school = self._enable_fra_schools(True)

        club_names_by_id = self._chess_results_club_names_by_id()
        assert club_names_by_id[str(with_school.id)] == 'LA CROIX ROUGE, BREST'
        assert club_names_by_id[str(without_school.id)] == ''

        papi_clubs = self._papi_clubs_by_last_name()
        assert papi_clubs[with_school.last_name] == '0291869Z LA CROIX ROUGE, BREST'
        assert papi_clubs[without_school.last_name] == ''

    def test_recorded_school_leaves_the_uploaded_club(self):
        """Outside school competitions, the school is recorded for statistics
        only: the club uploaded to Chess-Results and to the FFE stays the club
        of the player."""
        with_school, without_school = self._enable_fra_schools(False)

        club_names_by_id = self._chess_results_club_names_by_id()
        assert club_names_by_id[str(with_school.id)] == 'Echiquier Brestois'
        assert club_names_by_id[str(without_school.id)] == 'Echiquier Brestois'

        papi_clubs = self._papi_clubs_by_last_name()
        assert papi_clubs[with_school.last_name] == 'Echiquier Brestois'
        assert papi_clubs[without_school.last_name] == 'Echiquier Brestois'

    def test_chess_results_getkey_escapes_tournament_name(self):
        """A tournament name with XML metacharacters (e.g. ``R&B``) must be
        escaped in the GETKEY payload, otherwise Chess-Results rejects the
        request with an XML parse error."""

        class FakeResponse:
            text = (
                '<?xml version="1.0"?><chessresults>'
                '<result status="OK" key="new-key" /></chessresults>'
            )

            def raise_for_status(self):
                pass

        captured: dict = {}

        def fake_post(url, params=None, data=None, headers=None):
            captured['data'] = data
            return FakeResponse()

        with (
            patch.object(
                type(self.tournament),
                'full_name',
                new_callable=PropertyMock,
                return_value='Internationaux R&B - <Blitz>',
            ),
            patch.object(CRUtils, 'encrypt', return_value='enc'),
            patch(
                'plugins.chess_results.chess_results_session.requests.post',
                side_effect=fake_post,
            ),
        ):
            key = ChessResultsSession(self.tournament).get_new_tournament_key(
                13, 'sid', 'creator', self.tournament
            )

        assert key == 'new-key'
        # The payload must be well-formed XML with the name preserved.
        root = ET.fromstring(captured['data'])
        getkey = root.find('getkey')
        assert getkey is not None
        assert getkey.attrib['tournament'] == 'Internationaux R&B - <Blitz>'

    # -------------------------------------------------------------------------
    # Papi
    # -------------------------------------------------------------------------

    def _set_tie_breaks(self, tie_breaks: list[TieBreak]):
        """Rank on the points, then on *tie_breaks* — the points being a
        criterion of their own now, they are stated rather than implied."""
        ordered = [PointsTieBreak(), *tie_breaks]
        self.tournament.tie_break_configuration.by_id = {
            index + 1: tie_break for index, tie_break in enumerate(ordered)
        }

    def test_papi_manual_tie_break_pairing_number(self):
        """Check that the pairing number is added as a tie-break if a spot is available."""
        self._set_tie_breaks([PapiPerformanceTieBreak()])
        papi_data = PapiConverter().tournament_to_papi_data(self.tournament)
        self.assertEqual(papi_data.variables.tiebreak2, 'Manuel')
        expected_fixed_by_player = {
            'ALYX': 1016,
            'BRUNO': 1015,
            'CHARLINE': 1014,
            'DAVID': 1013,
            'HELENE': 1012,
            'FRANCK': 1011,
            'GENEVIEVE': 1010,
            'IRINA': 1009,
            'JESSICA': 1008,
            'LAIS': 1007,
            'MARIA': 1006,
            'NICK': 1005,
            'OPAL': 1004,
            'PAUL': 1003,
            'REINE': 1002,
            'STEPHAN': 1001,
        }
        for player in papi_data.players:
            self.assertIn(player.lastName, expected_fixed_by_player)
            self.assertEqual(
                expected_fixed_by_player[player.lastName], player.fixedBoard
            )

    def test_papi_incompatible_tie_breaks_replaced(self):
        """Check that the rankings replaces the first incompatible tie-break."""
        self._set_tie_breaks(
            [
                WinsTieBreak(),
                StandardBuchholzTieBreak(),
                PapiPerformanceTieBreak(),
            ]
        )
        papi_data = PapiConverter().tournament_to_papi_data(self.tournament)

        self.assertEqual(papi_data.variables.tiebreak1, 'Nombre de Victoires')
        self.assertEqual(papi_data.variables.tiebreak2, 'Manuel')
        self.assertEqual(papi_data.variables.tiebreak3, None)
        expected_fixed_by_player = {
            'BRUNO': 1016,
            'STEPHAN': 1015,
            'CHARLINE': 1014,
            'DAVID': 1013,
            'ALYX': 1012,
            'FRANCK': 1011,
            # Maria / Irina swapped from 03/2026 FIDE tie-breaks dummy update
            # Maria BH -1 --> Forfeit win R4 - 1 * (dummy capped to opponent score 1.5 instead of 2.5)
            'IRINA': 1010,
            'MARIA': 1009,
            'HELENE': 1008,
            'REINE': 1007,
            'NICK': 1006,
            'PAUL': 1005,
            'GENEVIEVE': 1004,
            'OPAL': 1003,
            'JESSICA': 1002,
            'LAIS': 1001,
        }
        for player in papi_data.players:
            self.assertIn(player.lastName, expected_fixed_by_player)
            self.assertEqual(
                expected_fixed_by_player[player.lastName], player.fixedBoard
            )

    def test_papi_tie_break_warning_ignores_leading_points(self):
        """A leading PTS takes no Papi slot, so it must not trigger the
        'values will not appear' warning when the real tie-breaks all fit."""
        warning = PapiConverter.check_tiebreaks_warning(
            [
                PointsTieBreak(),
                WinsTieBreak(),
                PapiPerformanceTieBreak(),
            ]
        )
        self.assertIsNone(warning)

    def test_papi_tie_break_warning_when_points_not_first(self):
        """PTS anywhere but first cannot be expressed in Papi, so warn."""
        warning = PapiConverter.check_tiebreaks_warning(
            [WinsTieBreak(), PointsTieBreak()]
        )
        self.assertIsNotNone(warning)

    # -------------------------------------------------------------------------
    # PGN
    # -------------------------------------------------------------------------

    def _pgn_games(self, exporter: PgnTournamentExporter) -> list[str]:
        file = io.StringIO()
        exporter.dump_to_file(file, self.tournament)
        return [
            game.strip()
            for game in re.split(r'^(?=\[Event )', file.getvalue(), flags=re.MULTILINE)
            if game.strip()
        ]

    def test_pgn_all_rounds_exports_every_game_with_its_result(self):
        games = self._pgn_games(PgnAllRoundsTournamentExporter())
        expected_games = sum(
            1
            for round_ in range(1, self.tournament.last_paired_round + 1)
            for board in self.tournament.get_round_boards(round_)
            if board.optional_white_tournament_player and board.black_tournament_player
        )
        self.assertEqual(len(games), expected_games)
        rounds = set()
        for game in games:
            headers, movetext = game.split('\n\n')
            tags = re.findall(r'^\[(\w+) "(.*)"\]$', headers, re.MULTILINE)
            self.assertEqual(
                [name for name, _value in tags[:7]],
                ['Event', 'Site', 'Date', 'Round', 'White', 'Black', 'Result'],
            )
            result = dict(tags)['Result']
            self.assertNotEqual(result, '*')
            self.assertTrue(movetext.strip().endswith(result))
            rounds.add(dict(tags)['Round'].split('.')[0])
        self.assertEqual(len(rounds), self.tournament.last_paired_round)

    def test_pgn_last_round_exports_the_current_round_only(self):
        current_round = str(self.tournament.current_round)
        for game in self._pgn_games(PgnTournamentExporter()):
            round_ = re.search(r'^\[Round "(\d+)\.\d+"\]$', game, re.MULTILINE)
            assert round_ is not None
            self.assertEqual(round_.group(1), current_round)


@pytest.mark.unit
@pytest.mark.parametrize('result', list(Result))
def test_pgn_result_has_a_tag_value(result: Result):
    assert result.to_pgn in ('1-0', '0-1', '1/2-1/2', '*')


@pytest.mark.unit
@pytest.mark.parametrize(
    'result, pgn, termination',
    [
        (Result.FORFEIT_WIN, '1-0', 'abandoned'),
        (Result.FORFEIT_LOSS, '0-1', 'abandoned'),
        (Result.DOUBLE_FORFEIT, '*', 'abandoned'),
        (Result.PENALTY_DL, '*', 'rules infraction'),
        (Result.ADJOURNED, '*', 'unterminated'),
        (Result.NO_RESULT, '*', None),
    ],
)
def test_pgn_result_without_a_played_outcome_is_explained(
    result: Result, pgn: str, termination: str | None
):
    assert result.to_pgn == pgn
    assert result.pgn_termination == termination
    assert (result.pgn_comment is None) == (termination is None)


@pytest.mark.unit
@pytest.mark.parametrize(
    'trf25, pgn',
    [
        ('5400+30', '5400+30'),
        ('40/6000+30:900+30', '40/6000+30:900+30'),
        ('300', '300'),
        ('W300-B240', None),
        ('', None),
        ('abc', None),
    ],
)
def test_pgn_time_control(trf25: str, pgn: str | None):
    assert trf25_to_pgn(trf25) == pgn
